"""Perf-environment snapshots, isolation checks, and stop-command orchestration."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import yaml

from mem_eval.common.contracts.perf import PerfGatewayProfile

_CONFIG_KEYS = frozenset({"enabled", "lock_path", "allowed_container_patterns", "stop_commands"})


@dataclass(frozen=True)
class IsolationConfig:
    """Declarative isolation policy for one perf run on a shared machine."""

    enabled: bool = False
    lock_path: str = ""
    allowed_container_patterns: tuple[str, ...] = ()
    stop_commands: tuple[tuple[str, ...], ...] = ()


def _string_list(value: Any, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a list of strings")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"{name} must contain non-empty strings")
    return tuple(value)


def load_isolation_config(
    path: str | Path | None,
    *,
    default_lock_path: str | Path,
) -> IsolationConfig:
    """Load ``isolation.yml`` or JSON; an absent file disables isolation checks."""
    default_lock = str(default_lock_path)
    if path is None:
        return IsolationConfig(lock_path=default_lock)
    config_path = Path(path)
    if not config_path.is_file():
        raise ValueError(f"isolation config does not exist: {config_path}")
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise ValueError("isolation config must be a mapping")
    unknown = sorted(set(raw) - _CONFIG_KEYS)
    if unknown:
        raise ValueError(f"unknown isolation config keys: {unknown}")
    commands_raw = raw.get("stop_commands") or []
    if not isinstance(commands_raw, (list, tuple)):
        raise ValueError("stop_commands must be a list of argv lists")
    commands: list[tuple[str, ...]] = []
    for item in commands_raw:
        if isinstance(item, str) or not isinstance(item, (list, tuple)) or not item:
            raise ValueError("each stop command must be a non-empty list of strings")
        if any(not isinstance(part, str) or not part for part in item):
            raise ValueError("each stop command must contain non-empty strings")
        commands.append(tuple(item))
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be boolean")
    lock_path = raw.get("lock_path") or default_lock
    if not isinstance(lock_path, str) or not lock_path.strip():
        raise ValueError("lock_path must be a non-empty string")
    return IsolationConfig(
        enabled=enabled,
        lock_path=lock_path,
        allowed_container_patterns=_string_list(
            raw.get("allowed_container_patterns"),
            "allowed_container_patterns",
        ),
        stop_commands=tuple(commands),
    )


def isolation_problems(
    containers: Sequence[Mapping[str, Any]],
    config: IsolationConfig,
) -> list[str]:
    """Return containers that are running although isolation forbids them."""
    if not config.enabled:
        return []
    problems: list[str] = []
    for container in containers:
        if not isinstance(container, Mapping):
            problems.append("docker snapshot contains a non-object entry")
            continue
        name = str(container.get("name", ""))
        if not name:
            problems.append("docker snapshot entry is missing a container name")
            continue
        if not any(re.search(pattern, name) for pattern in config.allowed_container_patterns):
            problems.append(f"container not allowed by isolation config: {name}")
    return problems


def gateway_health_problems(
    health: Mapping[str, Any],
    profile: PerfGatewayProfile,
) -> list[str]:
    """Compare a gateway ``/health`` payload with the frozen gateway profile."""
    expected = {
        "model": profile.model,
        "dim": profile.dimensions,
        "digest": profile.digest,
        "workers": profile.workers,
        "batch_max": profile.batch_max,
        "batch_window_s": profile.batch_window_s,
        "max_length": profile.max_length,
        "backlog": profile.backlog,
    }
    problems: list[str] = []
    if health.get("ok") is not True:
        problems.append(f"gateway is not healthy: {health.get('error') or 'ok != true'}")
    for key, value in expected.items():
        if key not in health:
            problems.append(f"gateway health missing {key}")
        elif health[key] != value:
            problems.append(f"gateway {key} differs: health={health[key]!r} profile={value!r}")
    return problems


def run_stop_commands(config: IsolationConfig) -> list[dict[str, Any]]:
    """Execute declared argv-only stop commands before taking the snapshot."""
    if not config.enabled:
        return []
    results: list[dict[str, Any]] = []
    for argv in config.stop_commands:
        try:
            completed = subprocess.run(
                list(argv),
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            output = (completed.stdout or "") + (completed.stderr or "")
            results.append(
                {
                    "argv": list(argv),
                    "returncode": completed.returncode,
                    "ok": completed.returncode == 0,
                    "output": output[:300],
                }
            )
        except Exception as exc:  # noqa: BLE001 - evidence records execution failures
            results.append(
                {
                    "argv": list(argv),
                    "returncode": -1,
                    "ok": False,
                    "output": f"{type(exc).__name__}: {exc}"[:300],
                }
            )
    return results


def _docker_ps() -> tuple[list[dict[str, str]], str | None]:
    if shutil.which("docker") is None:
        return [], "docker executable unavailable"
    try:
        completed = subprocess.run(
            ["docker", "ps", "--format", "{{json .}}"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except Exception as exc:  # noqa: BLE001
        return [], f"{type(exc).__name__}: {exc}"[:300]
    if completed.returncode != 0:
        return [], f"docker ps failed: {(completed.stderr or '')[:300]}"
    containers: list[dict[str, str]] = []
    for line in completed.stdout.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, Mapping):
            continue
        containers.append(
            {
                "name": str(row.get("Names", "")),
                "image": str(row.get("Image", "")),
                "status": str(row.get("Status", "")),
                "state": str(row.get("State", "")),
            }
        )
    return containers, None


def _gateway_json(gateway_url: str, path: str) -> tuple[dict[str, Any], str | None]:
    url = gateway_url.rstrip("/") + path
    try:
        response = httpx.get(url, timeout=10.0, trust_env=False)
        data = response.json()
    except Exception as exc:  # noqa: BLE001 - later checks report the failure
        return {}, f"{type(exc).__name__}: {exc}"[:300]
    if not isinstance(data, Mapping):
        return {}, "gateway response is not a JSON object"
    if response.status_code != 200:
        return dict(data), f"HTTP {response.status_code}"
    return dict(data), None


def capture_gateway_health(gateway_url: str) -> dict[str, Any]:
    """Fetch and normalize ``/health``; failures keep the snapshot shape."""
    data, error = _gateway_json(gateway_url, "/health")
    if error:
        return {"ok": False, "error": error, **data}
    return data


def capture_gateway_stats(gateway_url: str) -> dict[str, Any]:
    """Fetch and normalize ``/stats``."""
    data, error = _gateway_json(gateway_url, "/stats")
    if error:
        return {"error": error, **data}
    return data


def capture_docker_ps() -> tuple[list[dict[str, str]], str | None]:
    """Return the running-container snapshot and an optional error."""
    return _docker_ps()


def _mem_total_mb() -> int | None:
    try:
        with open("/proc/meminfo", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    return int(int(line.split()[1]) / 1024)
    except (OSError, ValueError, IndexError):
        return None
    return None


def _disk_snapshot() -> dict[str, float] | None:
    try:
        usage = shutil.disk_usage("/")
    except OSError:
        return None
    return {
        "total_gb": round(usage.total / 1e9, 2),
        "free_gb": round(usage.free / 1e9, 2),
    }


def capture_environment(gateway_url: str) -> dict[str, Any]:
    """Capture start-of-run machine, isolation, and gateway evidence."""
    containers, docker_error = capture_docker_ps()
    disk = _disk_snapshot()
    payload: dict[str, Any] = {
        "platform": platform.system().lower(),
        "machine": platform.machine(),
        "release": platform.release(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "mem_total_mb": _mem_total_mb(),
        "disk": disk,
        "docker_ps": containers,
        "docker_ps_error": docker_error,
        "gateway_health": capture_gateway_health(gateway_url),
        "gateway_stats_start": capture_gateway_stats(gateway_url),
        "captured_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
    }
    return payload


__all__ = [
    "IsolationConfig",
    "capture_docker_ps",
    "capture_environment",
    "capture_gateway_health",
    "capture_gateway_stats",
    "gateway_health_problems",
    "isolation_problems",
    "load_isolation_config",
    "run_stop_commands",
]
