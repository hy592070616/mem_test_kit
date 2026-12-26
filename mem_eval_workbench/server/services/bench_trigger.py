"""Bench run scheduler service: state, trigger/stop/delete, and reconciliation.

Single-active-run guard shared with the daily suite (D26): the bench child
process holds the exclusive ``/opt/bench/bench.lock`` flock for its lifetime,
while this module owns spawning the child, container snapshot capture, stop,
delete, and crash reconciliation (``reconcile_or_conflict``). Daily entrypoints
and the workbench startup path call ``reconcile_or_conflict`` before starting.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from mem_eval.common.atomic_io import file_lock
from mem_eval_workbench.bench.env_defaults import configured_run_root
from mem_eval_workbench.server.errors import ConflictError, InvalidPathError, NotFoundError
from mem_eval_workbench.server.services import bench_queries, bench_stacks
from mem_eval_workbench.server.services import bench_runtime as runtime
from mem_eval_workbench.server.services.bench_params import (
    DEFAULT_ARM,
    defaults_payload,
    normalize_params,
    params_view,
    validate_run_id,
)

RUN_ROOT = Path(configured_run_root())
KIT_ROOT = runtime.KIT_ROOT
LAUNCH_LOCK_FILENAME = ".bench-launch.lock"
STOP_GRACE_S = 20.0
STOP_POLL_S = 0.2


def _root(run_root: Path | None = None) -> Path:
    return Path(run_root) if run_root is not None else Path(RUN_ROOT)


def _run_dir(run_id: str, run_root: Path | None = None) -> Path:
    return _root(run_root) / validate_run_id(run_id)


def _delete_target(run_id: str, run_root: Path | None = None) -> Path:
    ident = validate_run_id(run_id)
    root = _root(run_root).resolve()
    raw = root / ident
    if raw.is_symlink():
        raise InvalidPathError(f"拒绝删除符号链接路径: {ident}")
    resolved = raw.resolve()
    if resolved.parent != root or resolved == root:
        raise InvalidPathError(f"拒绝删除 RUN_ROOT 之外的路径: {ident}")
    if not resolved.is_dir():
        raise NotFoundError(f"bench run 不存在: {ident}")
    return resolved


# ------------------------------------------------------------- reconcile


def _recover_stale_run(run_dir: Path, state: Mapping[str, Any]) -> dict[str, Any]:
    gateway_owned = bool(state.get("gateway_owned")) or (run_dir / "gateway.pid").exists()
    try:
        killed = runtime.kill_run_processes(run_dir)
        checked = bench_stacks.verify_ports_released(run_dir, gateway_owned=gateway_owned)
        actions = bench_stacks.restore_containers(run_dir, kit_root=KIT_ROOT)
        deleted = bench_stacks.delete_bench_template()
    except Exception as exc:
        runtime.update_state(run_dir, recovery_error=f"{type(exc).__name__}: {exc}")
        raise ConflictError(f"bench 陈旧状态恢复失败（{run_dir.name}）: {exc}") from exc
    now = runtime.now_iso()
    return runtime.update_state(
        run_dir,
        status="failed",
        phase="failed",
        stage="recovered",
        finished_at=now,
        recovered_at=now,
        error=str(state.get("error") or "bench 进程已退出，已按启动前快照恢复环境"),
        recovery={
            "killed_pids": killed,
            "ports_checked": checked,
            "container_actions": actions,
            "bench_template_deleted": deleted,
        },
    )


def _reconcile_locked(root: Path) -> dict[str, Any]:
    """Scan run states; callers serialize launches via the launch lock."""
    states = runtime.iter_run_states(root)
    for run_dir, state in states:
        live, _stale = runtime.run_liveness(state)
        if live:
            raise ConflictError(
                "bench 正在运行"
                f"（run_id={state.get('run_id') or run_dir.name}, pid={state.get('pid')}），"
                "与 daily 评测互斥"
            )
    recovered: list[str] = []
    for run_dir, state in sorted(states, key=lambda item: str(item[1].get("started_at") or "")):
        _live, stale = runtime.run_liveness(state)
        if stale:
            _recover_stale_run(run_dir, state)
            recovered.append(run_dir.name)
    return {"recovered": recovered, "active": None}


def reconcile_or_conflict(run_root: Path | None = None) -> dict[str, Any]:
    """Reject when a live/in-flight bench run exists; recover stale runs; else no-op."""
    root = _root(run_root)
    lock_path = root / LAUNCH_LOCK_FILENAME
    if not lock_path.exists():
        return _reconcile_locked(root)
    try:
        with file_lock(lock_path, non_blocking=True):
            return _reconcile_locked(root)
    except BlockingIOError:
        raise ConflictError("bench 正在启动，与 daily 评测互斥") from None


# --------------------------------------------------------------- trigger


def _allocate_run_id(root: Path, requested: Any) -> str:
    if requested is not None and str(requested).strip():
        ident = validate_run_id(str(requested).strip())
        if (root / ident).exists():
            raise ConflictError(f"run_id 目录已存在: {ident}")
        return ident
    for _ in range(8):
        candidate = f"bench-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:6]}"
        if not (root / candidate).exists():
            return candidate
    raise ConflictError("无法分配唯一的 run_id")


def _initial_state(
    run_id: str,
    params: Mapping[str, Any],
    triggered_by: str,
    run_dir: Path,
) -> dict[str, Any]:
    root = run_dir.parent
    return {
        "run_id": run_id,
        "instance_id": uuid4().hex,
        "status": "starting",
        "phase": "starting",
        "stage": "starting",
        "pid": None,
        "pid_start": "",
        "started_at": runtime.now_iso(),
        "finished_at": None,
        "triggered_by": triggered_by,
        "targets": list(params["targets"]),
        "params": params_view(params),
        "arm": {
            "rerank": params["arm_rerank"],
            "async": params["arm_async"],
            "user": params["arm_user"],
        },
        "object_index": 0,
        "object_total": len(params["targets"]),
        "level_index": 0,
        "level_total": len(params["levels"]),
        "current_system": "",
        "gateway_owned": False,
        "gateway_pid": None,
        "executor_pid": None,
        "exit_code": None,
        "error": None,
        "log_path": str(run_dir / "bench-trigger.log"),
        "run_root": str(root),
        "corpus": str(root / "_corpus" / "corpus.json"),
    }


def _child_env(kit_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONPATH"] = str(kit_root) + os.pathsep + env.get("PYTHONPATH", "")
    return env


def _build_child_cmd(
    run_id: str,
    root: Path,
    params: Mapping[str, Any],
    kit_root: Path,
) -> list[str]:
    return [
        sys.executable,
        "-m",
        "mem_eval_workbench.cli.bench_cli",
        "run",
        "--run-id",
        run_id,
        "--run-root",
        str(root),
        "--targets",
        ",".join(params["targets"]),
        "--levels",
        ",".join(str(level) for level in params["levels"]),
        "--search-seconds",
        str(params["search_seconds"]),
        "--add-multiplier",
        str(params["add_multiplier"]),
        "--sla-ms",
        str(params["sla_ms"]),
        "--warmup-turns",
        str(params["warmup_turns"]),
        "--top-k",
        str(params["top_k"]),
        "--rounds",
        str(params["rounds"]),
        "--arm-rerank",
        params["arm_rerank"],
        "--arm-async",
        params["arm_async"],
        "--arm-user",
        params["arm_user"],
        "--corpus",
        str(root / "_corpus" / "corpus.json"),
        "--gateway-url",
        str(params["gateway_url"]),
        "--visibility-cap-s",
        str(params["visibility_cap_s"]),
        "--budget-seconds",
        str(params["budget_seconds"]),
        "--backend-start-timeout",
        str(params["backend_start_timeout"]),
        "--kit-root",
        str(kit_root),
    ]


def _record_spawned(run_dir: Path, pid: int, stamp: str) -> dict[str, Any]:
    with file_lock(run_dir / runtime.STATE_LOCK_FILENAME):
        state = runtime.read_state(run_dir)
        if state.get("status") == "starting" or not state.get("pid"):
            state.update(status="running", phase="running", pid=pid, pid_start=stamp)
            runtime.write_state(run_dir, state)
        return state


def start_bench_run(
    payload: Mapping[str, Any],
    *,
    triggered_by: str = "console",
    run_root: Path | None = None,
) -> dict[str, Any]:
    """Validate, snapshot containers, and spawn the ``mem-bench`` child (single-active)."""
    params = normalize_params(payload)
    requested = payload.get("run_id") if isinstance(payload, Mapping) else None
    if requested not in (None, ""):
        validate_run_id(str(requested).strip())
    root = _root(run_root)
    root.mkdir(parents=True, exist_ok=True)
    with file_lock(root / LAUNCH_LOCK_FILENAME):
        _reconcile_locked(root)
        legacy = runtime.legacy_bench_pids()
        if legacy:
            listed = ", ".join(str(pid) for pid in legacy)
            raise ConflictError(f"检测到遗留 bench 进程正在运行: pid {listed}")
        if runtime.bench_lock_held():
            raise ConflictError("bench.lock 被占用，无法启动新的 bench run")
        run_id = _allocate_run_id(root, requested)
        run_dir = root / run_id
        try:
            run_dir.mkdir(parents=True, exist_ok=False)
        except FileExistsError as exc:
            raise ConflictError(f"run_id 目录已存在: {run_id}") from exc
        state = _initial_state(run_id, params, triggered_by, run_dir)
        runtime.write_state(run_dir, state)
        try:
            bench_stacks.capture_containers(run_dir)
        except Exception as exc:
            runtime.update_state(
                run_dir,
                status="failed",
                phase="failed",
                stage="failed",
                finished_at=runtime.now_iso(),
                error=f"容器状态快照失败: {exc}",
            )
            raise ConflictError(f"无法记录启动前容器状态快照: {exc}") from exc
        cmd = _build_child_cmd(run_id, root, params, KIT_ROOT)
        try:
            proc = runtime.spawn_process(
                cmd,
                cwd=KIT_ROOT,
                env=_child_env(KIT_ROOT),
                log_path=Path(state["log_path"]),
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            runtime.update_state(
                run_dir,
                status="failed",
                phase="failed",
                stage="failed",
                finished_at=runtime.now_iso(),
                error=f"启动 bench 子进程失败: {exc}",
            )
            raise
        stamp = runtime.process_stamp(proc.pid)
        state = _record_spawned(run_dir, proc.pid, stamp)
        return {**state, "started": True}


def _finalize_stopped(run_dir: Path, state: Mapping[str, Any]) -> dict[str, Any]:
    gateway_owned = bool(state.get("gateway_owned")) or (run_dir / "gateway.pid").exists()
    try:
        killed = runtime.kill_run_processes(run_dir)
        checked = bench_stacks.verify_ports_released(run_dir, gateway_owned=gateway_owned)
        actions = bench_stacks.restore_containers(run_dir, kit_root=KIT_ROOT)
        deleted = bench_stacks.delete_bench_template()
    except Exception as exc:
        runtime.update_state(run_dir, recovery_error=f"{type(exc).__name__}: {exc}")
        raise ConflictError(f"停止后恢复环境失败: {exc}") from exc
    return runtime.update_state(
        run_dir,
        status="stopped",
        phase="stopped",
        stage="done",
        finished_at=runtime.now_iso(),
        object_index=int(state.get("object_total") or state.get("object_index") or 0),
        level_index=int(state.get("level_total") or state.get("level_index") or 0),
        recovery={
            "killed_pids": killed,
            "ports_checked": checked,
            "container_actions": actions,
            "bench_template_deleted": deleted,
        },
    )


def stop_bench_run(run_id: str, run_root: Path | None = None) -> dict[str, Any]:
    """SIGTERM the run's process group, wait, then guarantee a restored stopped state."""
    run_dir = _run_dir(run_id, run_root)
    state = runtime.read_state(run_dir)
    if not state:
        raise NotFoundError(f"bench run 不存在: {run_id}")
    status = str(state.get("status") or "")
    if status == "stopped":
        return {**state, "stopping": False}
    if status not in runtime.ACTIVE_STATUSES or not runtime.process_matches(state):
        raise ConflictError("当前 bench run 不处于可停止状态")
    runtime.update_state(
        run_dir,
        status="stopping",
        phase="stopping",
        stop_requested_at=runtime.now_iso(),
    )
    pid = state.get("pid")
    if isinstance(pid, int) and pid > 0:
        runtime.kill_process_group(pid, signal.SIGTERM)
    deadline = runtime.monotonic() + STOP_GRACE_S
    while runtime.monotonic() < deadline and runtime.process_matches(state):
        runtime.sleep(STOP_POLL_S)
    if isinstance(pid, int) and pid > 0 and runtime.process_matches(state):
        runtime.kill_process_group(pid, signal.SIGKILL)
        kill_deadline = runtime.monotonic() + 5.0
        while runtime.monotonic() < kill_deadline and runtime.process_matches(state):
            runtime.sleep(STOP_POLL_S)
    current = runtime.read_state(run_dir)
    if str(current.get("status") or "") != "stopped":
        current = _finalize_stopped(run_dir, current)
    return {**current, "stopping": False}


def delete_bench_run(run_id: str, run_root: Path | None = None) -> dict[str, Any]:
    """Delete a terminal run directory after strict RUN_ROOT containment checks."""
    target = _delete_target(run_id, run_root)
    state = runtime.read_state(target)
    if str(state.get("status") or "") in runtime.ACTIVE_STATUSES:
        raise ConflictError("bench run 尚未结束或存在未恢复状态，不可删除")
    shutil.rmtree(target)
    return {"deleted": True, "run_id": validate_run_id(run_id)}


# --------------------------------------------------------------- queries


def get_active_bench_run(run_root: Path | None = None) -> dict[str, Any]:
    """Live status payload including object/level progress dimensions."""
    return bench_queries.active_payload(_root(run_root))


def list_bench_runs(run_root: Path | None = None) -> dict[str, Any]:
    """Run summaries newest-first for the management list endpoint."""
    return bench_queries.list_runs(_root(run_root))


def get_bench_run(run_id: str, run_root: Path | None = None) -> dict[str, Any]:
    """Detail for one run; reads state only (never triggers recovery)."""
    return bench_queries.run_detail(_root(run_root), run_id)


def get_bench_summary(run_id: str, run_root: Path | None = None) -> dict[str, Any]:
    """Aggregate per-object summary.json documents + merged caveat sections."""
    return bench_queries.summary_payload(_root(run_root), run_id)


def get_bench_effect(run_id: str, run_root: Path | None = None) -> dict[str, Any]:
    """Per-object effect segments (or explicit effect_unavailable reasons)."""
    return bench_queries.effect_payload(_root(run_root), run_id)


def get_bench_defaults() -> dict[str, Any]:
    """Configurable parameter defaults and enum choices for the trigger form."""
    return defaults_payload(Path(RUN_ROOT))


__all__ = [
    "KIT_ROOT",
    "RUN_ROOT",
    "DEFAULT_ARM",
    "delete_bench_run",
    "get_active_bench_run",
    "get_bench_defaults",
    "get_bench_effect",
    "get_bench_run",
    "get_bench_summary",
    "list_bench_runs",
    "normalize_params",
    "reconcile_or_conflict",
    "start_bench_run",
    "stop_bench_run",
    "validate_run_id",
]
