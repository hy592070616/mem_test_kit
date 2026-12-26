"""Child-side helpers for ``mem-bench``: executor argv, progress, gateway, cleanup."""

from __future__ import annotations

import contextlib
import os
import shlex
import signal
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval_workbench.bench.executor_process import BACKEND_SPECS
from mem_eval_workbench.server.services import bench_runtime as runtime
from mem_eval_workbench.server.services import bench_stacks as stacks

KIT_ROOT = Path(__file__).resolve().parents[3]
GATEWAY_READY_TIMEOUT_S = 300.0
MONITOR_INTERVAL_S = 0.5


@dataclass(frozen=True)
class RunOptions:
    """Resolved ``mem-bench run`` options passed to the executor."""

    run_id: str
    run_root: Path
    targets: tuple[str, ...]
    levels: tuple[int, ...]
    search_seconds: float
    add_multiplier: int
    sla_ms: float
    warmup_turns: int
    top_k: int
    rounds: int
    arm_rerank: str
    arm_async: str
    arm_user: str
    gateway_url: str
    corpus: Path
    visibility_cap_s: float
    budget_seconds: float
    backend_start_timeout: float
    kit_root: Path


def executor_env(kit_root: Path) -> dict[str, str]:
    """Child env: worktree PYTHONPATH first so editable dev installs cannot shadow it."""
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONPATH"] = str(kit_root) + os.pathsep + env.get("PYTHONPATH", "")
    return env


def build_executor_cmd(opts: RunOptions, run_dir: Path) -> list[str]:
    """Executor argv with per-object ``--backend-cmd`` supervise wrappers."""
    cmd = [
        sys.executable,
        "-m",
        "mem_eval_workbench.bench.executor",
        "--run-id",
        opts.run_id,
        "--targets",
        ",".join(opts.targets),
        "--levels",
        ",".join(str(level) for level in opts.levels),
        "--search-seconds",
        str(opts.search_seconds),
        "--add-multiplier",
        str(opts.add_multiplier),
        "--sla-ms",
        str(opts.sla_ms),
        "--warmup-turns",
        str(opts.warmup_turns),
        "--top-k",
        str(opts.top_k),
        "--rounds",
        str(opts.rounds),
        "--arm-rerank",
        opts.arm_rerank,
        "--arm-async",
        opts.arm_async,
        "--arm-user",
        opts.arm_user,
        "--run-root",
        str(opts.run_root),
        "--corpus",
        str(opts.corpus),
        "--gateway-url",
        opts.gateway_url,
        "--visibility-cap-s",
        str(opts.visibility_cap_s),
        "--budget-seconds",
        str(opts.budget_seconds),
        "--backend-start-timeout",
        str(opts.backend_start_timeout),
    ]
    for system in opts.targets:
        wrapper = shlex.join(
            [
                sys.executable,
                "-m",
                "mem_eval_workbench.cli.bench_cli",
                "supervise",
                "--system",
                system,
                "--bench-run-dir",
                str(run_dir),
                "--kit-root",
                str(opts.kit_root),
            ]
        )
        cmd.extend(["--backend-cmd", f"{system}={wrapper}"])
    return cmd


def _wait_gateway_health(gateway_url: str, *, timeout: float, proc: Any = None) -> None:
    deadline = runtime.monotonic() + timeout
    while runtime.monotonic() < deadline:
        if runtime.gateway_health_ok(gateway_url):
            return
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"gateway 进程提前退出 code={proc.returncode}")
        runtime.sleep(0.5)
    raise RuntimeError(f"gateway 未在 {timeout:.0f}s 内就绪: {gateway_url}")


def ensure_gateway(run_dir: Path, opts: RunOptions) -> dict[str, Any]:
    """Reuse a healthy gateway on the port, otherwise start one with a run pid file."""
    if runtime.gateway_health_ok(opts.gateway_url):
        return {"started": False, "pid": None}
    port = runtime.gateway_port(opts.gateway_url)
    if runtime.port_is_open(port):
        _wait_gateway_health(opts.gateway_url, timeout=GATEWAY_READY_TIMEOUT_S)
        return {"started": False, "pid": None}
    argv = [
        BACKEND_SPECS["agent_memory"].python,
        "-m",
        runtime.GATEWAY_MARKER,
        "--port",
        str(port),
        "--pid-file",
        str(run_dir / "gateway.pid"),
    ]
    proc = runtime.spawn_process(
        argv,
        cwd=opts.kit_root,
        env=executor_env(opts.kit_root),
        log_path=run_dir / "gateway.log",
    )
    _wait_gateway_health(opts.gateway_url, timeout=GATEWAY_READY_TIMEOUT_S, proc=proc)
    return {"started": True, "pid": proc.pid}


def cleanup_run(run_dir: Path, *, gateway_owned: bool, kit_root: Path) -> dict[str, Any]:
    """Kill run processes, assert ports freed, restore containers, delete bench template."""
    killed = runtime.kill_run_processes(run_dir)
    checked = stacks.verify_ports_released(run_dir, gateway_owned=gateway_owned)
    actions = stacks.restore_containers(run_dir, kit_root=kit_root)
    deleted = stacks.delete_bench_template()
    return {
        "killed_pids": killed,
        "ports_checked": checked,
        "container_actions": actions,
        "bench_template_deleted": deleted,
    }


def terminate_executor(proc: Any) -> None:
    """SIGTERM the executor process group, SIGKILL after 10 s."""
    pid = proc.pid if isinstance(proc.pid, int) and proc.pid > 0 else None
    if pid is not None:
        runtime.kill_process_group(pid, signal.SIGTERM)
    deadline = runtime.monotonic() + 10.0
    while proc.poll() is None and runtime.monotonic() < deadline:
        runtime.sleep(0.2)
    if proc.poll() is None:
        if pid is not None:
            runtime.kill_process_group(pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)


def _line_count(path: Path) -> int:
    try:
        if not path.is_file():
            return 0
        return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    except OSError:
        return 0


def derive_progress(run_dir: Path, state: dict[str, Any], opts: RunOptions) -> dict[str, Any]:
    """Compute object/level/stage progress from state + executor raw files."""
    targets = list(opts.targets)
    level_total = len(opts.levels)
    system = str(state.get("current_system") or "")
    if not system or system not in targets:
        return {
            "object_index": int(state.get("object_index") or 0),
            "object_total": len(targets),
            "level_index": int(state.get("level_index") or 0),
            "level_total": level_total,
            "stage": str(state.get("stage") or "preparing"),
        }
    object_dir = run_dir if len(targets) == 1 else run_dir / system
    raw = object_dir / "raw"
    entries = _line_count(raw / "concurrency.jsonl")
    level_index = min(level_total, entries // 2)
    if (object_dir / "summary.json").is_file():
        stage = "object_done"
    elif entries > 0 or (raw / "concurrency.jsonl").is_file():
        stage = "concurrency"
    elif (raw / "search.jsonl").is_file():
        stage = "sequential_search"
    elif (raw / "add.jsonl").is_file():
        stage = "sequential_write"
    elif (raw / "warmup.jsonl").is_file():
        stage = "warmup"
    else:
        current_stage = str(state.get("stage") or "starting_object")
        stage = (
            current_stage
            if current_stage in {"isolating", "starting_object", "preparing"}
            else "warmup"
        )
    return {
        "object_index": targets.index(system) + 1,
        "object_total": len(targets),
        "level_index": level_index,
        "level_total": level_total,
        "stage": stage,
    }


def progress_loop(run_dir: Path, opts: RunOptions, stop_event: threading.Event) -> None:
    """Poll executor outputs and persist progress fields every 0.5 s."""
    while not stop_event.wait(MONITOR_INTERVAL_S):
        try:
            state = runtime.read_state(run_dir)
            if not state:
                continue
            progress = derive_progress(run_dir, state, opts)
            changed = {key: value for key, value in progress.items() if state.get(key) != value}
            if changed:
                runtime.update_state(run_dir, changed)
        except Exception:  # noqa: BLE001 - progress monitor must never kill the run
            continue


def mark_running(run_dir: Path, opts: RunOptions) -> None:
    """Persist running status, pid, pid_start, and progress totals on the state file."""
    state = runtime.read_state(run_dir)
    changes: dict[str, Any] = {
        "status": "running",
        "phase": "running",
        "pid": os.getpid(),
        "pid_start": runtime.process_stamp(os.getpid()),
        "run_id": opts.run_id,
        "targets": list(opts.targets),
        "object_total": len(opts.targets),
        "level_total": len(opts.levels),
    }
    if not state.get("started_at"):
        changes["started_at"] = runtime.now_iso()
    if not state.get("instance_id"):
        changes["instance_id"] = opts.run_id
    runtime.update_state(run_dir, changes)
