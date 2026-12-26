"""``mem-bench`` CLI: bench run supervisor child plus backend exec wrapper.

``mem-bench run`` is spawned by the workbench scheduler as its own session.
It is the process that holds the exclusive non-blocking flock on
``/opt/bench/bench.lock`` for the whole run (the workbench process never holds
it, so a ``systemctl restart`` cannot drop the lock while a child is alive);
all child processes are spawned with ``close_fds=True`` so the lock fd is
never inherited. ``mem-bench supervise ...`` is used as the executor's
``--backend-cmd`` prefix: ``--bench-run-dir`` names the run directory where it
records the backend pid and progress (the backend's own ``--run-dir`` is passed
through untouched), isolates the object stacks, then execs the real backend
(same pid).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mem_eval.common.errors import ExitCode
from mem_eval_workbench.bench.env_defaults import configured_gateway_url, configured_run_root
from mem_eval_workbench.bench.executor import RUN_ID_RE, TARGETS
from mem_eval_workbench.bench.executor_process import BACKEND_SPECS
from mem_eval_workbench.bench.executor_stats import (
    DEFAULT_BUDGET_S,
    DEFAULT_LEVELS,
    DEFAULT_VISIBILITY_CAP_S,
    SLA_MS,
)
from mem_eval_workbench.cli import bench_child
from mem_eval_workbench.cli.terminal import CliParser, failure
from mem_eval_workbench.server.services import bench_runtime as runtime
from mem_eval_workbench.server.services import bench_stacks as stacks

KIT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_RUN_ROOT = Path(configured_run_root())
DEFAULT_GATEWAY_URL = configured_gateway_url()
STOP_POLL_S = 0.2
ARM_RERANK_CHOICES = ("rerank_off", "rerank_on")
ARM_ASYNC_CHOICES = ("sync_add", "async_add")
ARM_USER_CHOICES = ("same_user", "per_worker_user")


def _add_run_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "run",
        description="作为 bench run 子进程持有独占锁并驱动 executor",
        allow_abbrev=False,
    )
    p.add_argument("--run-id", required=True)
    p.add_argument("--run-root", type=Path, default=Path(configured_run_root()))
    p.add_argument("--targets", default=",".join(TARGETS))
    p.add_argument("--levels", default=",".join(str(x) for x in DEFAULT_LEVELS))
    p.add_argument("--search-seconds", type=float, default=60.0)
    p.add_argument("--add-multiplier", type=int, default=10)
    p.add_argument("--sla-ms", type=float, default=SLA_MS)
    p.add_argument("--warmup-turns", type=int, default=2)
    p.add_argument("--top-k", type=int, default=10)
    p.add_argument("--rounds", type=int, default=1)
    p.add_argument("--arm-rerank", choices=ARM_RERANK_CHOICES, default="rerank_off")
    p.add_argument("--arm-async", choices=ARM_ASYNC_CHOICES, default="sync_add")
    p.add_argument("--arm-user", choices=ARM_USER_CHOICES, default="same_user")
    p.add_argument("--corpus", type=Path, default=None)
    p.add_argument("--gateway-url", default=configured_gateway_url())
    p.add_argument("--visibility-cap-s", type=float, default=DEFAULT_VISIBILITY_CAP_S)
    p.add_argument("--budget-seconds", type=float, default=DEFAULT_BUDGET_S)
    p.add_argument("--backend-start-timeout", type=float, default=600.0)
    p.add_argument("--kit-root", type=Path, default=KIT_ROOT)


def _add_supervise_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "supervise",
        description="记录 SUT pid、隔离对象栈后 exec 真实 backend",
        allow_abbrev=False,
    )
    p.add_argument("--system", required=True)
    p.add_argument("--bench-run-dir", type=Path, required=True)
    p.add_argument("--kit-root", type=Path, default=KIT_ROOT)


def _build_parser() -> argparse.ArgumentParser:
    parser = CliParser(
        prog="mem-bench",
        description="bench 并发梯度调度与执行入口",
    )
    sub = parser.add_subparsers(dest="action", required=True)
    _add_run_parser(sub)
    _add_supervise_parser(sub)
    return parser


def _options_from_ns(ns: argparse.Namespace) -> bench_child.RunOptions:
    run_id = str(ns.run_id)
    if not RUN_ID_RE.fullmatch(run_id):
        raise ValueError(f"run_id 非法: {run_id!r}")
    run_root = Path(ns.run_root)
    targets = tuple(t.strip() for t in str(ns.targets).split(",") if t.strip())
    levels = tuple(int(x) for x in str(ns.levels).split(",") if x.strip())
    if not targets or not levels:
        raise ValueError("targets 与 levels 不能为空")
    corpus = Path(ns.corpus) if ns.corpus is not None else run_root / "_corpus" / "corpus.json"
    return bench_child.RunOptions(
        run_id=run_id,
        run_root=run_root,
        targets=targets,
        levels=levels,
        search_seconds=float(ns.search_seconds),
        add_multiplier=int(ns.add_multiplier),
        sla_ms=float(ns.sla_ms),
        warmup_turns=int(ns.warmup_turns),
        top_k=int(ns.top_k),
        rounds=int(ns.rounds),
        arm_rerank=str(ns.arm_rerank),
        arm_async=str(ns.arm_async),
        arm_user=str(ns.arm_user),
        gateway_url=str(ns.gateway_url),
        corpus=corpus,
        visibility_cap_s=float(ns.visibility_cap_s),
        budget_seconds=float(ns.budget_seconds),
        backend_start_timeout=float(ns.backend_start_timeout),
        kit_root=Path(ns.kit_root),
    )


def _install_stop_handlers(stop: threading.Event) -> None:
    def _on_signal(signum: int, frame: Any) -> None:
        del signum, frame
        stop.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)


def _fail_state(run_dir: Path, error: str, exit_code: int) -> int:
    runtime.update_state(
        run_dir,
        status="failed",
        phase="failed",
        stage="failed",
        error=error,
        exit_code=exit_code,
        finished_at=runtime.now_iso(),
    )
    return exit_code


def _cmd_run(ns: argparse.Namespace) -> int:
    opts = _options_from_ns(ns)
    run_dir = opts.run_root / opts.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    bench_child.mark_running(run_dir, opts)
    lock_fd: int | None = None
    recovered = False
    try:
        try:
            lock_fd = runtime.acquire_bench_lock()
        except BlockingIOError as exc:
            return _fail_state(
                run_dir,
                f"bench.lock 被占用: {exc}",
                int(ExitCode.LOCK_CONFLICT),
            )
        legacy = runtime.legacy_bench_pids()
        if legacy:
            return _fail_state(
                run_dir,
                f"检测到遗留 bench 进程正在运行: pid {legacy}",
                int(ExitCode.LOCK_CONFLICT),
            )
        runtime.update_state(run_dir, stage="preparing")
        gateway = bench_child.ensure_gateway(run_dir, opts)
        runtime.update_state(
            run_dir,
            gateway_owned=bool(gateway["started"]),
            gateway_pid=gateway.get("pid"),
            stage="starting_executor",
        )
        cmd = bench_child.build_executor_cmd(opts, run_dir)
        proc = runtime.spawn_process(
            cmd,
            cwd=opts.kit_root,
            env=bench_child.executor_env(opts.kit_root),
            log_path=run_dir / "executor.log",
        )
        runtime.update_state(run_dir, executor_pid=proc.pid)
        stop = threading.Event()
        _install_stop_handlers(stop)
        monitor_stop = threading.Event()
        monitor = threading.Thread(
            target=bench_child.progress_loop,
            args=(run_dir, opts, monitor_stop),
            daemon=True,
            name="bench-progress",
        )
        monitor.start()
        while proc.poll() is None:
            if stop.is_set():
                bench_child.terminate_executor(proc)
                break
            time.sleep(STOP_POLL_S)
        if proc.poll() is None:
            with contextlib.suppress(Exception):
                proc.wait(timeout=10)
        monitor_stop.set()
        monitor.join(timeout=3)
        exit_code = proc.returncode if isinstance(proc.returncode, int) else 1
        state = runtime.read_state(run_dir)
        gateway_owned = bool(state.get("gateway_owned")) or (run_dir / "gateway.pid").exists()
        recovery = bench_child.cleanup_run(
            run_dir, gateway_owned=gateway_owned, kit_root=opts.kit_root
        )
        recovered = True
        final_status = "stopped" if stop.is_set() else ("succeeded" if exit_code == 0 else "failed")
        progress = bench_child.derive_progress(run_dir, state, opts)
        done = final_status == "succeeded"
        runtime.update_state(
            run_dir,
            status=final_status,
            phase=final_status,
            stage="done",
            exit_code=exit_code,
            finished_at=runtime.now_iso(),
            object_index=len(opts.targets) if done else progress["object_index"],
            object_total=len(opts.targets),
            level_index=len(opts.levels) if done else progress["level_index"],
            level_total=len(opts.levels),
            recovery=recovery,
        )
        return 0 if stop.is_set() else exit_code
    except Exception as exc:  # noqa: BLE001 - persist failure then exit nonzero
        error = f"{type(exc).__name__}: {exc}"
        if not recovered:
            state = runtime.read_state(run_dir)
            gateway_owned = bool(state.get("gateway_owned")) or (run_dir / "gateway.pid").exists()
            try:
                recovery = bench_child.cleanup_run(
                    run_dir, gateway_owned=gateway_owned, kit_root=opts.kit_root
                )
                recovered = True
                runtime.update_state(run_dir, recovery=recovery)
            except Exception as cleanup_exc:  # noqa: BLE001 - report both errors
                error = f"{error}; cleanup failed: {type(cleanup_exc).__name__}: {cleanup_exc}"
        runtime.update_state(
            run_dir,
            status="failed",
            phase="failed",
            stage="error",
            error=error,
            exit_code=int(ExitCode.RUNTIME_ERROR),
            finished_at=runtime.now_iso(),
        )
        print(f"[mem-bench] {error}", file=sys.stderr, flush=True)
        return int(ExitCode.RUNTIME_ERROR)
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _cmd_supervise(ns: argparse.Namespace, extras: list[str]) -> int:
    system = str(ns.system)
    if system not in BACKEND_SPECS:
        print(f"[mem-bench] 未知 system: {system!r}", file=sys.stderr, flush=True)
        return int(ExitCode.CONFIG_ERROR)
    run_dir = Path(ns.bench_run_dir)
    kit_root = Path(ns.kit_root)
    runtime.write_pid_file(run_dir / "pids" / f"{system}.pid", os.getpid())
    plan = _read_json(run_dir / "plan.json")
    plan_map = plan if isinstance(plan, dict) else {}
    raw_targets = plan_map.get("targets")
    targets = [str(item) for item in raw_targets] if isinstance(raw_targets, list) else [system]
    raw_params = plan_map.get("params")
    raw_levels = raw_params.get("levels") if isinstance(raw_params, dict) else None
    level_total = len(raw_levels) if isinstance(raw_levels, list) else 0
    index = targets.index(system) + 1 if system in targets else 1
    runtime.update_state(
        run_dir,
        current_system=system,
        object_index=index,
        object_total=len(targets),
        level_index=0,
        level_total=level_total,
        stage="isolating",
    )
    try:
        stacks.isolate_for_object(system, run_dir, kit_root=kit_root)
    except Exception as exc:  # noqa: BLE001 - report stack error to executor
        runtime.update_state(
            run_dir,
            stage="object_error",
            error=f"stack isolation failed: {type(exc).__name__}: {exc}",
        )
        print(f"[mem-bench] {system} stack isolation failed: {exc}", file=sys.stderr, flush=True)
        return int(ExitCode.RUNTIME_ERROR)
    runtime.update_state(run_dir, stage="starting_object")
    spec = BACKEND_SPECS[system]
    os.execv(spec.python, [spec.python, "-m", spec.module, *extras])
    return int(ExitCode.RUNTIME_ERROR)


def main(argv: Sequence[str] | None = None) -> int:
    """Parse ``mem-bench`` arguments and run either the child or supervise wrapper."""
    raw = list(argv) if argv is not None else list(sys.argv[1:])
    parser = _build_parser()
    try:
        if raw and raw[0] == "supervise":
            # Wrapper options are namespaced; backend args (incl. --run-dir) stay in extras.
            ns, extras = parser.parse_known_args(raw)
        else:
            ns = parser.parse_args(raw)
            extras = []
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else int(ExitCode.CONFIG_ERROR)
    try:
        if ns.action == "run":
            return _cmd_run(ns)
        if ns.action == "supervise":
            return _cmd_supervise(ns, list(extras))
        return int(ExitCode.CONFIG_ERROR)
    except Exception as exc:  # noqa: BLE001 - CLI boundary maps to exit codes
        return failure(f"{parser.prog} {ns.action}", exc)


if __name__ == "__main__":
    raise SystemExit(main())
