"""Backend subprocess management and host probes for the bench executor (todo 19).

Stdlib only. Owns: the per-system backend launch table (each backend runs in
its own venv as an HTTP child process), ready-line detection, arm counter
reads over the raw ``/v1/stores/status`` JSON (the typed client drops the
extra keys, todo 4), gateway ``/stats`` snapshots, environment.json content
and the process-tree RSS sampler backing the ladder-stop RSS rule.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

from mem_eval.common.contracts.sut import PROTOCOL
from mem_eval_workbench.bench.env_defaults import configured_gateway_url
from mem_eval_workbench.bench.gateway_capacity import gateway_capacity_baseline

KIT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_GATEWAY_URL = configured_gateway_url()
AM_CONTAINERS = (
    "agent-memory-evaluation-redis-1",
    "agent-memory-evaluation-elasticsearch-1",
    "agent-memory-evaluation-milvus-1",
    "agent-memory-evaluation-etcd-1",
    "agent-memory-evaluation-minio-1",
)
MEM0_CONTAINERS = ("memkit-bench-mem0-qdrant",)
MEMOS_CONTAINERS = (
    "memkit-bench-memos-api",
    "memkit-bench-memos-neo4j",
    "memkit-bench-memos-qdrant",
)
_HY_READY_RE = re.compile(r"^HY_BACKEND_READY\b.*?\bport=(\d+)\b")
_MEMOS_READY_RE = re.compile(r"^memos backend listening on http://127\.0\.0\.1:(\d+)\b")
_EXPLICIT_READY_RE = re.compile(r"^ready\b.*?\b127\.0\.0\.1:(\d+)\b")
_ARM_COUNTER_KEYS = ("add", "add_async", "add_max_inflight")


@dataclass(frozen=True)
class BackendSpec:
    """Launch recipe for one bench backend child process."""

    python: str
    module: str
    containers: tuple[str, ...] = ()
    extra_args: tuple[str, ...] = ()
    needs_gateway_url: bool = True


def _unique_suffix(run_id: str, system: str) -> str:
    return f"{run_id}-{system}".replace(" ", "-")


def _system_args(spec: BackendSpec, ctx: LaunchContext) -> list[str]:
    """System-specific CLI arguments every backend accepts (port 0 = ephemeral)."""
    args = ["--port", "0"]
    if spec.needs_gateway_url:
        args += ["--gateway-url", ctx.gateway_url]
    module = spec.module
    if module.endswith("agent_memory"):
        args += [
            "--run-dir",
            str(ctx.object_dir),
            "--run-id",
            ctx.run_id,
            "--arm-rerank",
            ctx.arm_rerank,
            "--arm-async",
            ctx.arm_async,
            "--arm-user",
            ctx.arm_user,
        ]
    elif module.endswith("mem0"):
        suffix = _unique_suffix(ctx.run_id, "mem0")
        args += [
            "--collection",
            f"bench_{suffix}",
            "--user-id",
            f"bench-{suffix}",
            "--run-dir",
            str(ctx.object_dir),
        ]
    elif module.endswith("hy_memory"):
        suffix = _unique_suffix(ctx.run_id, "hy")
        args += [
            "--data-dir",
            str(ctx.object_dir / "hy_data"),
            "--user-id",
            f"bench-{suffix}",
        ]
    elif module.endswith("memos"):
        suffix = _unique_suffix(ctx.run_id, "memos")
        args += [
            "--api-base",
            "http://127.0.0.1:8000",
            "--qdrant-base",
            "http://127.0.0.1:6335",
            "--cube",
            f"bench_{suffix}",
            "--user-id",
            f"bench-{suffix}",
        ]
    return args


def backend_argv(
    spec: BackendSpec,
    ctx: LaunchContext,
    override: str | None = None,
) -> list[str]:
    """Full child argv: [python, -m, module, ...system args].

    ``override`` replaces the [python, -m, module] prefix (shlex-split) while
    keeping the system arguments, so tests can point a system at a fake
    backend command while the executor still passes ports/arms/run dirs.
    """
    prefix = shlex.split(override) if override else [spec.python, "-m", spec.module]
    return prefix + _system_args(spec, ctx)


@dataclass
class LaunchContext:
    """Everything the launch table needs to build one backend argv."""

    run_id: str
    gateway_url: str
    object_dir: Path
    arm_rerank: str
    arm_async: str
    arm_user: str


BACKEND_SPECS: dict[str, BackendSpec] = {
    "agent_memory": BackendSpec(
        python="/opt/agent-memory/.venv/bin/python",
        module="mem_eval_workbench.bench.backends.agent_memory",
        containers=AM_CONTAINERS,
    ),
    "mem0": BackendSpec(
        python="/opt/bench/mem0/venv/bin/python",
        module="mem_eval_workbench.bench.backends.mem0",
        containers=MEM0_CONTAINERS,
    ),
    "hy_memory": BackendSpec(
        python="/opt/bench/hy_memory/venv/bin/python",
        module="mem_eval_workbench.bench.backends.hy_memory",
        containers=(),
    ),
    "memos": BackendSpec(
        python="/opt/mem_test_kit_venv/bin/python",
        module="mem_eval_workbench.bench.backends.memos",
        containers=MEMOS_CONTAINERS,
        needs_gateway_url=False,
    ),
}


def _valid_port(port: int) -> int | None:
    return port if 0 < port < 65536 else None


def parse_ready_port(line: str) -> int | None:
    """Extract the bound port from an explicit backend ready output.

    Accepted forms: JSON object with a positive integer ``port`` (agent_memory
    and mem0), ``HY_BACKEND_READY ... port=N``, ``memos backend listening on
    http://127.0.0.1:N ...``, and an explicit ``ready ... 127.0.0.1:N`` line.
    Arbitrary lines that only embed a URL (such as an argparse error quoting
    ``--gateway-url``) yield ``None``.
    """
    text = line.strip()
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            port = payload.get("port")
            if isinstance(port, int) and not isinstance(port, bool):
                return _valid_port(port)
        return None
    for pattern in (_HY_READY_RE, _MEMOS_READY_RE, _EXPLICIT_READY_RE):
        match = pattern.search(text)
        if match:
            return _valid_port(int(match.group(1)))
    return None


class BackendProcess:
    """One backend child process: launch, wait for the ready line, stop."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        log_path: Path,
        ready_timeout_s: float = 600.0,
    ) -> None:
        self.argv = list(argv)
        self.log_path = log_path
        self.ready_timeout_s = float(ready_timeout_s)
        self.proc: subprocess.Popen[bytes] | None = None
        self.port: int | None = None
        self._drain: threading.Thread | None = None

    def start(self) -> int:
        """Start the child and block until it prints its ready port."""
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(KIT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        log = self.log_path.open("wb")
        try:
            self.proc = subprocess.Popen(
                self.argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                cwd=str(KIT_ROOT),
                env=env,
                start_new_session=True,
            )
        finally:
            log.close()
        proc = self.proc
        stdout = proc.stdout if proc is not None else None
        deadline = time.monotonic() + self.ready_timeout_s
        while time.monotonic() < deadline:
            if stdout is None:
                break
            line = stdout.readline()
            if not line:
                code = proc.poll() if proc is not None else None
                if code is not None:
                    raise RuntimeError(
                        f"backend exited before ready (code {code}); log: {self.log_path}"
                    )
                continue
            self._append_log(line)
            port = parse_ready_port(line.decode("utf-8", errors="replace"))
            if port is not None:
                self.port = port
                self._start_drain()
                return port
        self.kill()
        raise RuntimeError(
            f"backend not ready within {self.ready_timeout_s}s; log: {self.log_path}"
        )

    def _append_log(self, line: bytes) -> None:
        with self.log_path.open("ab") as handle:
            handle.write(line)

    def _start_drain(self) -> None:
        proc = self.proc
        stdout = proc.stdout if proc is not None else None

        def _drain() -> None:
            if stdout is None:
                return
            with self.log_path.open("ab") as handle:
                for chunk in iter(lambda: stdout.readline(), b""):
                    handle.write(chunk)
            if proc is not None:
                proc.wait(timeout=60)

        self._drain = threading.Thread(target=_drain, daemon=True, name="backend-log-drain")
        self._drain.start()

    @property
    def pid(self) -> int | None:
        proc = self.proc
        return None if proc is None else proc.pid

    def stop(self, grace_s: float = 15.0) -> int | None:
        """SIGTERM the child group, then SIGKILL after the grace period."""
        proc = self.proc
        self.proc = None
        if self._drain is not None:
            self._drain.join(timeout=grace_s + 5)
        if proc is None:
            return None
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        try:
            proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)
        return proc.returncode

    def kill(self) -> None:
        """Hard kill without grace (failure paths only)."""
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=10)


def _http_json(
    url: str,
    payload: Mapping[str, Any] | None,
    *,
    method: str = "POST",
    timeout: float = 30.0,
) -> dict[str, Any]:
    body = None if payload is None else json.dumps(dict(payload)).encode("utf-8")
    request = Request(url, data=body, headers={"Content-Type": "application/json"}, method=method)
    with urlopen(request, timeout=timeout) as response:
        decoded = json.loads(response.read())
    if not isinstance(decoded, dict):
        raise ValueError(f"non-object response from {url}")
    return decoded


def read_arm_counters(
    base_url: str,
    store_id: str,
    *,
    fallback_dir: Path | None = None,
    timeout: float = 30.0,
) -> dict[str, Any] | None:
    """Raw /v1/stores/status counters; None when the backend exposes none.

    The typed ``HTTPMemorySUT.status()`` drops the extra keys (todo 4), so the
    executor reads the raw envelope; ``<run-dir>/arm-counters.json`` (todo 13)
    is the documented fallback.
    """
    try:
        payload = _http_json(
            base_url.rstrip("/") + "/v1/stores/status",
            {"protocol": PROTOCOL, "store_id": store_id},
            timeout=timeout,
        )
        result = payload.get("result")
        if isinstance(result, dict):
            counters = {key: result.get(key) for key in _ARM_COUNTER_KEYS}
            if all(value is not None for value in counters.values()):
                return counters
    except (OSError, ValueError, URLError):
        pass
    if fallback_dir is not None:
        path = Path(fallback_dir) / "arm-counters.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(payload, dict):
            counters = {key: payload.get(key) for key in _ARM_COUNTER_KEYS}
            if all(value is not None for value in counters.values()):
                return counters
    return None


def arm_counter_delta(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> dict[str, Any]:
    """Post-minus-pre difference; None fields when counters are unavailable."""
    if before is None or after is None:
        return {key: None for key in _ARM_COUNTER_KEYS} | {"available": False}
    return {key: (after.get(key) or 0) - (before.get(key) or 0) for key in _ARM_COUNTER_KEYS} | {
        "available": True
    }


def gateway_stats(gateway_url: str, timeout: float = 10.0) -> dict[str, Any] | None:
    """GET <gateway>/stats (embed counters, pid, queue depth)."""
    try:
        return _http_json(
            gateway_url.rstrip("/").rsplit("/v1", 1)[0] + "/stats",
            None,
            method="GET",
            timeout=timeout,
        )
    except (OSError, ValueError, URLError):
        return None


def gateway_pid_from_stats(stats: dict[str, Any] | None) -> int | None:
    pid = (stats or {}).get("pid")
    return pid if isinstance(pid, int) and pid > 0 else None


def docker_ps(timeout: float = 30.0) -> list[list[str]]:
    """docker ps rows [names, image, status]; error marker row on failure."""
    try:
        out = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}\t{{.Image}}\t{{.Status}}"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        ).stdout
        return [line.split("\t") for line in out.strip().splitlines() if line.strip()]
    except (OSError, subprocess.SubprocessError) as exc:
        return [["<docker ps failed>", str(exc), ""]]


def host_info() -> dict[str, Any]:
    """uname / cpu / memory / disk snapshot from /proc (stdlib only)."""
    uname = os.uname()
    info: dict[str, Any] = {
        "uname": {
            "sysname": uname.sysname,
            "nodename": uname.nodename,
            "release": uname.release,
            "version": uname.version,
            "machine": uname.machine,
        },
        "cpu_count": os.cpu_count(),
    }
    try:
        with open("/proc/meminfo", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    info["mem_total_mb"] = int(line.split()[1]) / 1024.0
                    break
        usage = shutil.disk_usage("/")
        info["disk"] = {"total_gb": usage.total / 1e9, "free_gb": usage.free / 1e9}
    except OSError:
        pass
    return info


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@dataclass
class EnvironmentRecorder:
    """Collects the run-scoped environment.json payload (todo 19 spec)."""

    system: str
    run_id: str
    backend_argv: list[str]
    gateway_url: str = DEFAULT_GATEWAY_URL
    docker_start: list[list[str]] = field(default_factory=list, init=False)
    docker_end: list[list[str]] = field(default_factory=list, init=False)
    stats_start: dict[str, Any] | None = field(default=None, init=False)
    stats_end: dict[str, Any] | None = field(default=None, init=False)
    extra: dict[str, Any] = field(default_factory=dict, init=False)
    backend_pid: int | None = field(default=None, init=False)
    backend_port: int | None = field(default=None, init=False)

    def snapshot_start(self) -> None:
        self.docker_start = docker_ps()
        self.stats_start = gateway_stats(self.gateway_url)

    def snapshot_end(self) -> None:
        self.docker_end = docker_ps()
        self.stats_end = gateway_stats(self.gateway_url)

    def payload(self, adapter_info: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "system": self.system,
            "run_id": self.run_id,
            "started_at": _now_iso(),
            "host": host_info(),
            "docker_ps_start": self.docker_start,
            "docker_ps_end": self.docker_end,
            "gateway_url": self.gateway_url,
            "gateway_stats_start": self.stats_start,
            "gateway_stats_end": self.stats_end,
            "gateway_capacity": gateway_capacity_baseline(),
            "adapter_info": dict(adapter_info),
            "backend": {
                "argv": list(self.backend_argv),
                "pid": self.backend_pid,
                "port": self.backend_port,
            },
            "python_version": sys.version,
        }


def _proc_stat_ppid(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
            text = handle.read()
    except OSError:
        return None
    tail = text[text.rfind(")") + 2 :].split()
    return int(tail[1]) if len(tail) > 1 else None


def _proc_rss_kb(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/status", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return 0


def tree_rss_mb(root_pids: Sequence[int]) -> float:
    """Sum VmRSS over the executor process and each root's child tree."""
    ppid_of: dict[int, int] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        ppid = _proc_stat_ppid(int(entry.name))
        if ppid is not None:
            ppid_of[int(entry.name)] = ppid
    wanted: set[int] = set()
    frontier = [pid for pid in root_pids if pid > 0]
    while frontier:
        pid = frontier.pop()
        if pid in wanted:
            continue
        wanted.add(pid)
        frontier.extend(child for child, parent in ppid_of.items() if parent == pid)
    return sum(_proc_rss_kb(pid) for pid in wanted) / 1024.0


class RssSampler(threading.Thread):
    """Peak sampler of the executor + backend process-tree RSS (daemon)."""

    def __init__(self, root_pids: Callable[[], list[int]], interval_s: float = 1.0) -> None:
        super().__init__(daemon=True, name="bench-rss-sampler")
        self._root_pids = root_pids
        self.interval_s = float(interval_s)
        self.peak = 0.0
        self.stop_flag = threading.Event()

    def run(self) -> None:
        while not self.stop_flag.is_set():
            self.peak = max(self.peak, tree_rss_mb([os.getpid(), *self._root_pids()]))
            self.stop_flag.wait(self.interval_s)


def write_pid_file(path: Path, pids: Mapping[str, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(pids), indent=1), encoding="utf-8")


__all__ = [
    "AM_CONTAINERS",
    "BACKEND_SPECS",
    "BackendProcess",
    "BackendSpec",
    "EnvironmentRecorder",
    "LaunchContext",
    "RssSampler",
    "arm_counter_delta",
    "backend_argv",
    "docker_ps",
    "gateway_pid_from_stats",
    "gateway_stats",
    "host_info",
    "parse_ready_port",
    "read_arm_counters",
    "tree_rss_mb",
    "write_pid_file",
]
