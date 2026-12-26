"""Runtime hooks for bench state files, child processes, locks, and gateway probes.

Every external side effect (PID signals, port probes, clock/sleep) passes
through a module-level function so unit tests can replace it without a live
daemon. Container/stack/ES operations live in ``bench_stacks``; parameter
validation lives in ``bench_params``.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json, file_lock
from mem_eval_workbench.bench.env_defaults import configured_gateway_port
from mem_eval_workbench.server.services import task_store
from mem_eval_workbench.server.services.bench_params import RUN_ID_RE

KIT_ROOT = Path(__file__).resolve().parents[3]
STATE_FILENAME = "run-state.json"
STATE_LOCK_FILENAME = ".run-state.lock"
CONTAINER_SNAPSHOT_FILENAME = "container-state-before.json"
BENCH_LOCK_PATH = Path(os.environ.get("BENCH_LOCK_PATH", "/opt/bench/bench.lock"))

GATEWAY_PORT = configured_gateway_port()
GATEWAY_MARKER = "mem_eval_workbench.bench.gateway"
EXECUTOR_MARKER = "mem_eval_workbench.bench.executor"
BACKEND_MARKER = "mem_eval_workbench.bench.backends."
LEGACY_PATTERNS = ("bench_runner.py", "run_evaluation.py")
ACTIVE_STATUSES = frozenset({"starting", "running", "stopping"})


# ------------------------------------------------------------------ hooks


def now_iso() -> str:
    """Current UTC ISO timestamp (same format as task_store)."""
    return task_store.now_iso()


def monotonic() -> float:
    """Monotonic clock hook for bounded waits."""
    return time.monotonic()


def sleep(seconds: float) -> None:
    """Sleep hook for bounded waits."""
    time.sleep(seconds)


def process_matches(doc: Mapping[str, Any]) -> bool:
    """Return True when recorded ``pid`` + ``pid_start`` still identify a live run."""
    return task_store.process_matches(doc)


def process_stamp(pid: int) -> str:
    """Linux process start stamp used to distinguish a reused PID."""
    return task_store.process_stamp(pid)


def pid_alive(pid: int) -> bool:
    """True for a live non-zombie local process."""
    if not task_store.pid_alive(pid):
        return False
    return task_store.process_stamp(pid) != "zombie"


def port_is_open(port: int) -> bool:
    """Return True when localhost TCP ``port`` accepts connections."""
    return task_store.port_is_open(port)


def run_cmd(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = 300.0,
) -> subprocess.CompletedProcess[str]:
    """Run an external command capturing text output."""
    return subprocess.run(
        list(argv),
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
        env=dict(env) if env is not None else None,
        close_fds=True,
    )


# ------------------------------------------------------------- state files


def state_path(run_dir: Path) -> Path:
    """Path of the per-run status file."""
    return Path(run_dir) / STATE_FILENAME


def read_state(run_dir: Path) -> dict[str, Any]:
    """Read ``run-state.json``; empty dict when missing or malformed."""
    path = state_path(run_dir)
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def write_state(run_dir: Path, state: Mapping[str, Any]) -> None:
    """Persist ``run-state.json`` atomically."""
    atomic_write_json(state_path(run_dir), dict(state))


def update_state(
    run_dir: Path,
    changes: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Merge positional mapping and/or keyword changes under the per-run state lock."""
    run_dir = Path(run_dir)
    merged: dict[str, Any] = dict(changes or {})
    merged.update(kwargs)
    with file_lock(run_dir / STATE_LOCK_FILENAME):
        state = read_state(run_dir)
        state.update(merged)
        write_state(run_dir, state)
        return state


def iter_run_states(root: Path) -> list[tuple[Path, dict[str, Any]]]:
    """All run directories with a readable state file under ``root``."""
    root = Path(root)
    if not root.is_dir():
        return []
    items: list[tuple[Path, dict[str, Any]]] = []
    for child in root.iterdir():
        if not child.is_dir() or child.is_symlink() or not RUN_ID_RE.fullmatch(child.name):
            continue
        state = read_state(child)
        if state:
            items.append((child, state))
    return items


def run_liveness(state: Mapping[str, Any]) -> tuple[bool, bool]:
    """Return ``(live, stale)`` for a persisted run state."""
    if str(state.get("status") or "") not in ACTIVE_STATUSES:
        return False, False
    live = process_matches(state)
    return live, not live


# --------------------------------------------------------------- processes


def spawn_process(
    argv: Sequence[str],
    *,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    log_path: Path | None = None,
) -> subprocess.Popen[bytes]:
    """Spawn a detached child with ``close_fds=True`` (never inherit the lock fd)."""
    handle = None
    if log_path is not None:
        log_path = Path(log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handle = log_path.open("ab")
    try:
        return subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            list(argv),
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            stdin=subprocess.DEVNULL,
            stdout=handle if handle is not None else subprocess.DEVNULL,
            stderr=subprocess.STDOUT if handle is not None else subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        if handle is not None:
            handle.close()


def kill_process_group(pid: int, sig: int) -> None:
    """Signal the process group led by ``pid`` (bench children run in own sessions)."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


def read_pid_file(path: Path) -> int | None:
    """Read a plain-int pid file or JSON ``{"pid": N}``."""
    try:
        text = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text:
        return None
    if text.startswith("{"):
        try:
            doc = json.loads(text)
        except ValueError:
            return None
        pid = doc.get("pid") if isinstance(doc, dict) else None
        return pid if isinstance(pid, int) and pid > 0 else None
    try:
        return int(text.split()[0])
    except (ValueError, IndexError):
        return None


def write_pid_file(path: Path, pid: int) -> None:
    """Write a plain-int pid file (``kill "$(cat <pidfile>)"`` compatible)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(str(int(pid)), encoding="utf-8")


def _cmdline_contains(pid: int, marker: str) -> bool:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return marker.encode("utf-8") in raw


def terminate_pid(pid: int, *, marker: str | None = None, timeout: float = 10.0) -> bool:
    """SIGTERM -> wait -> SIGKILL one pid; ``marker`` guards against PID reuse."""
    if not pid_alive(pid):
        return False
    if marker and Path("/proc").is_dir() and not _cmdline_contains(pid, marker):
        return False
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
    deadline = monotonic() + timeout
    while monotonic() < deadline and pid_alive(pid):
        sleep(0.1)
    if pid_alive(pid):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        kill_deadline = monotonic() + 5.0
        while monotonic() < kill_deadline and pid_alive(pid):
            sleep(0.1)
    return True


def kill_run_processes(run_dir: Path, *, include_gateway: bool = True) -> list[int]:
    """Kill gateway, executor, and every SUT pid recorded under ``run_dir``."""
    run_dir = Path(run_dir)
    candidates: list[tuple[Path, str | None]] = []
    for pid_file in sorted((run_dir / "pids").glob("*.pid")):
        candidates.append((pid_file, BACKEND_MARKER))
    candidates.append((run_dir / "executor.pid", EXECUTOR_MARKER))
    if include_gateway:
        candidates.append((run_dir / "gateway.pid", GATEWAY_MARKER))
    killed: list[int] = []
    for path, marker in candidates:
        pid = read_pid_file(path)
        if pid is not None and terminate_pid(pid, marker=marker):
            killed.append(pid)
        with contextlib.suppress(OSError):
            path.unlink()
    return killed


def legacy_bench_pids() -> list[int]:
    """PIDs of pre-existing ``bench_runner.py`` / ``run_evaluation.py`` processes."""
    pids: list[int] = []
    for pattern in LEGACY_PATTERNS:
        try:
            result = subprocess.run(  # noqa: S603 - fixed pgrep argv, no shell
                ["pgrep", "-f", pattern],
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
                close_fds=True,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        for line in result.stdout.splitlines():
            text = line.strip()
            if text.isdigit():
                pid = int(text)
                if pid != os.getpid():
                    pids.append(pid)
    return sorted(set(pids))


def acquire_bench_lock(path: Path | str | None = None) -> int:
    """Open ``path`` and take an exclusive non-blocking flock; fd stays open."""
    lock_path = Path(path) if path is not None else BENCH_LOCK_PATH
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise
    return fd


def bench_lock_held(path: Path | str | None = None) -> bool:
    """True when an exclusive flock is currently held on the bench lock file."""
    lock_path = Path(path) if path is not None else BENCH_LOCK_PATH
    return task_store.is_file_locked_ro(lock_path)


# ---------------------------------------------------------- gateway helpers


def gateway_port(gateway_url: str) -> int:
    """Port from the gateway base URL (default 8101)."""
    parts = urllib.parse.urlsplit(gateway_url)
    return int(parts.port) if parts.port else GATEWAY_PORT


def gateway_health_ok(gateway_url: str, *, timeout: float = 2.0) -> bool:
    """True when the gateway ``/health`` endpoint answers 200."""
    parts = urllib.parse.urlsplit(gateway_url)
    root = f"{parts.scheme or 'http'}://{parts.netloc}"
    try:
        with urllib.request.urlopen(f"{root}/health", timeout=timeout) as response:
            return 200 <= int(response.status) < 300
    except (OSError, urllib.error.URLError):
        return False
