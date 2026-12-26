"""CLI for the bench executor (todo 19): argument parsing and orchestration.

``python -m mem_eval_workbench.bench.executor`` lands here via the lazy import
in ``executor.__main__``. For every target system this module launches the
backend child process (``executor_process``), wires the ResourceCollector and
RSS sampler, runs ``executor.run_object``, persists summary.json /
summary.csv / environment.json / raw files, and stops the backend. Exit codes:
0 ok, 2 configuration/budget failure, 3 runtime failure.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mem_eval.sut.http_client import HTTPMemorySUT
from mem_eval_workbench.bench import corpus as corpus_module
from mem_eval_workbench.bench.caveats import caveats_for, concurrency_limits
from mem_eval_workbench.bench.env_defaults import configured_gateway_url, configured_run_root
from mem_eval_workbench.bench.executor import (
    RUN_ID_RE,
    TARGETS,
    BenchParams,
    ObjectHarness,
    _aggregate_resources,
    _rss_peak,
    run_object,
)
from mem_eval_workbench.bench.executor_process import (
    BACKEND_SPECS,
    BackendProcess,
    EnvironmentRecorder,
    LaunchContext,
    RssSampler,
    backend_argv,
    gateway_pid_from_stats,
    gateway_stats,
    read_arm_counters,
)
from mem_eval_workbench.bench.executor_stats import (
    COMPARABILITY_FIELDS,
    DEFAULT_BUDGET_S,
    DEFAULT_LEVELS,
    DEFAULT_VISIBILITY_CAP_S,
    SLA_MS,
    BudgetExceeded,
    summary_csv_rows,
)
from mem_eval_workbench.bench.resources import ResourceCollector

DEFAULT_RUN_ROOT = Path(configured_run_root())
DEFAULT_GATEWAY_URL = configured_gateway_url()
# AM delete_space(PURGE) 实测 ~562s@428 docs（300s 客户端超时触发 reset 失败）；
# 末档 748-doc store 删除更久，1800s 留足余量；SLA_MS=60000 仍独立用于逐请求 SLO。
SUT_TIMEOUT_S = 1800.0


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _parse_levels(raw: str) -> tuple[int, ...]:
    try:
        levels = tuple(int(x) for x in raw.split(",") if x.strip())
    except ValueError as exc:
        raise SystemExit(f"--levels 格式错误: {raw!r} ({exc})") from exc
    if not levels or any(lvl < 1 for lvl in levels):
        raise SystemExit("--levels 必须是正整数列表")
    return levels


def _load_or_build_corpus(path: Path) -> dict[str, Any]:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    data = corpus_module.build_corpus(Path(corpus_module.DEFAULT_SOURCE))
    path.parent.mkdir(parents=True, exist_ok=True)
    corpus_module.write_corpus(data, path)
    return data


def _parse_backend_cmd(raw: Sequence[str]) -> dict[str, str]:
    overrides: dict[str, str] = {}
    for item in raw:
        system, _, command = item.partition("=")
        if not system or not command.strip():
            raise SystemExit(f"--backend-cmd 格式错误: {item!r}（应为 system=command）")
        if system not in BACKEND_SPECS:
            raise SystemExit(f"--backend-cmd 未知系统: {system!r}")
        overrides[system] = command
    return overrides


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m mem_eval_workbench.bench.executor",
        description="并发梯度 / 计时 / 统计 / 落盘 executor（stdlib-only, kit venv）",
    )
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--targets", default=",".join(TARGETS))
    parser.add_argument("--levels", default=",".join(str(x) for x in DEFAULT_LEVELS))
    parser.add_argument("--search-seconds", type=float, default=60.0)
    parser.add_argument("--add-multiplier", type=int, default=10)
    parser.add_argument("--sla-ms", type=float, default=SLA_MS)
    parser.add_argument("--warmup-turns", type=int, default=2)
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--round-label", default="r1")
    parser.add_argument("--arm-rerank", choices=["rerank_off", "rerank_on"], default="rerank_off")
    parser.add_argument("--arm-async", choices=["sync_add", "async_add"], default="sync_add")
    parser.add_argument("--arm-user", choices=["same_user", "per_worker_user"], default="same_user")
    run_root = Path(configured_run_root())
    parser.add_argument("--run-root", default=str(run_root))
    parser.add_argument("--corpus", default=str(run_root / "_corpus" / "corpus.json"))
    parser.add_argument("--gateway-url", default=configured_gateway_url())
    parser.add_argument("--visibility-cap-s", type=float, default=DEFAULT_VISIBILITY_CAP_S)
    parser.add_argument("--budget-seconds", type=float, default=DEFAULT_BUDGET_S)
    parser.add_argument("--backend-start-timeout", type=float, default=600.0)
    parser.add_argument(
        "--backend-cmd",
        action="append",
        default=[],
        help="system=command 覆盖 backend 启动命令（可重复）",
    )
    return parser


def _run_target(
    system: str,
    args: argparse.Namespace,
    corpus_data: Mapping[str, Any],
    run_dir: Path,
    overrides: Mapping[str, str],
) -> int:
    """Launch one backend, run the object flow, persist outputs, stop it."""
    levels = _parse_levels(args.levels)
    object_dir = run_dir if _count_targets(args.targets) == 1 else run_dir / system
    (object_dir / "raw").mkdir(parents=True, exist_ok=True)
    spec = BACKEND_SPECS[system]
    ctx = LaunchContext(
        run_id=args.run_id,
        gateway_url=args.gateway_url,
        object_dir=object_dir,
        arm_rerank=args.arm_rerank,
        arm_async=args.arm_async,
        arm_user=args.arm_user,
    )
    argv = backend_argv(spec, ctx, overrides.get(system))
    env_recorder = EnvironmentRecorder(
        system=system, run_id=args.run_id, backend_argv=argv, gateway_url=args.gateway_url
    )
    env_recorder.snapshot_start()
    process = BackendProcess(
        argv, log_path=object_dir / "backend.log", ready_timeout_s=args.backend_start_timeout
    )
    collector: ResourceCollector | None = None
    sampler: RssSampler | None = None
    try:
        try:
            port = process.start()
        except RuntimeError as exc:
            print(f"[executor] backend 启动失败: {exc}", file=sys.stderr)
            process.kill()
            return 3
        env_recorder.backend_pid = process.pid
        env_recorder.backend_port = port
        backend_url = f"http://127.0.0.1:{port}"
        params = BenchParams(
            run_id=args.run_id,
            system=system,
            levels=levels,
            search_seconds=args.search_seconds,
            add_multiplier=args.add_multiplier,
            sla_ms=args.sla_ms,
            warmup_turns=args.warmup_turns,
            top_k=args.top_k,
            rounds=args.rounds,
            round_label=args.round_label,
            arm_rerank=args.arm_rerank,
            arm_async=args.arm_async,
            arm_user=args.arm_user,
            visibility_cap_s=args.visibility_cap_s,
            budget_s=args.budget_seconds,
            objects_total=_count_targets(args.targets),
        )
        sut = HTTPMemorySUT(backend_url, timeout_seconds=SUT_TIMEOUT_S)
        collector = ResourceCollector()
        gw_pid = gateway_pid_from_stats(env_recorder.stats_start)
        collector.start(
            "warmup",
            target_pids={"backend": process.pid or 0},
            containers=spec.containers,
            gateway_pids={"gateway": gw_pid} if gw_pid else {},
        )
        sampler = RssSampler(lambda: [process.pid or 0])
        sampler.start()
        harness = ObjectHarness(
            sut=sut,
            out_dir=object_dir,
            read_arm_counters=lambda store_id: read_arm_counters(
                backend_url, store_id, fallback_dir=object_dir
            ),
            gateway_stats=lambda: gateway_stats(args.gateway_url),
            collector=collector,
            rss_sampler=sampler,
        )
        print(f"[executor] {system} backend ready on {backend_url}", flush=True)
        return _finish_object(params, corpus_data, harness, env_recorder, system)
    finally:
        if sampler is not None:
            sampler.stop_flag.set()
        if collector is not None and getattr(collector, "running", False):
            collector.stop()
            collector.write_raw(object_dir / "raw" / "resources.jsonl")
        process.stop()


def _finalize_resources(harness: ObjectHarness, system: str) -> None:
    """Stop samplers and write raw/resources.jsonl before summary persistence."""
    sampler = getattr(harness, "rss_sampler", None)
    if sampler is not None and hasattr(sampler, "stop_flag"):
        sampler.stop_flag.set()
    collector = getattr(harness, "collector", None)
    if collector is None:
        return
    stop = getattr(collector, "stop", None)
    if callable(stop):
        stop()
    write_raw = getattr(collector, "write_raw", None)
    if callable(write_raw):
        samples = write_raw(harness.out_dir / "raw" / "resources.jsonl")
        print(f"[executor] {system} resources samples={samples}", flush=True)


def _finish_object(
    params: BenchParams,
    corpus_data: Mapping[str, Any],
    harness: ObjectHarness,
    env_recorder: EnvironmentRecorder,
    system: str,
) -> int:
    out_dir = harness.out_dir
    try:
        summary = run_object(params, corpus_data, harness)
    except BudgetExceeded as exc:
        print(f"[executor] {system} {exc}", file=sys.stderr)
        _finalize_resources(harness, system)
        _write_aborted_summary(
            params,
            harness,
            str(exc),
            budget=True,
            partial=getattr(exc, "summary", None),
        )
        return 2
    except Exception as exc:  # noqa: BLE001 - fatal object error -> summary + exit 3
        print(f"[executor] {system} 失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        _finalize_resources(harness, system)
        partial = getattr(exc, "bench_partial", None)
        if partial is None:
            cleanup = getattr(exc, "bench_cleanup", None)
            partial = {"cleanup": cleanup} if cleanup is not None else None
        _write_aborted_summary(
            params,
            harness,
            f"{type(exc).__name__}: {exc}",
            budget=False,
            partial=partial,
        )
        return 3
    _finalize_resources(harness, system)
    if harness.collector is not None:
        summary["resources"], summary["resources_gateway"] = _aggregate_resources(harness)
    env_recorder.snapshot_end()
    info = dict(harness.sut.describe() or {})
    (out_dir / "environment.json").write_text(
        json.dumps(env_recorder.payload(info), ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    resource_rows = harness.collector.csv_rows(system) if harness.collector else []
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    rows = summary_csv_rows(system, summary, resource_rows)
    with (out_dir / "summary.csv").open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerows(rows)
    print(f"[executor] {system} done -> {out_dir}", flush=True)
    return 0


def _write_aborted_summary(
    params: BenchParams,
    harness: ObjectHarness,
    error: str,
    *,
    budget: bool,
    partial: Mapping[str, Any] | None = None,
) -> None:
    warning = f"run aborted: {error}"
    summary: dict[str, Any] = {
        "system": params.system,
        "version": "unknown",
        "run_id": params.run_id,
        "rounds": params.rounds,
        "round_label": params.round_label,
        "comparability": {key: "unknown" for key in COMPARABILITY_FIELDS},
        "corpus": {},
        "reset": {"error": error},
        "visibility": {},
        "write": {},
        "search": {},
        "concurrency": [],
        "overview": {},
        "ladder_stop": None,
        "rss_mb_peak": _rss_peak(harness),
        "warnings": [warning],
        "cleanup": {"final_delete_ok": False, "error": error},
        "duration_estimate": {},
        "caveats": caveats_for(rounds=params.rounds),
        "concurrency_limits": concurrency_limits(),
        "effect": {"effect_unavailable": True, "reason": warning},
        "error": error,
        "budget_exceeded": budget,
    }
    if partial:
        warnings = [warning, *(partial.get("warnings") or [])]
        summary.update(partial)
        summary["warnings"] = warnings
        summary["caveats"] = partial.get("caveats") or summary["caveats"]
        summary["concurrency_limits"] = (
            partial.get("concurrency_limits") or summary["concurrency_limits"]
        )
        summary["error"] = error
        summary["budget_exceeded"] = budget
    collector = getattr(harness, "collector", None)
    if collector is not None and callable(getattr(collector, "aggregate", None)):
        summary["resources"], summary["resources_gateway"] = _aggregate_resources(harness)
    else:
        summary.setdefault("resources", {})
        summary.setdefault("resources_gateway", {})
    out_dir = harness.out_dir
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    resource_rows = (
        collector.csv_rows(params.system)
        if collector is not None and callable(getattr(collector, "csv_rows", None))
        else []
    )
    rows = summary_csv_rows(params.system, summary, resource_rows)
    with (out_dir / "summary.csv").open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerows(rows)


def _count_targets(targets_raw: str) -> int:
    return len([t for t in targets_raw.split(",") if t.strip()])


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    if not RUN_ID_RE.match(args.run_id):
        print(
            f"run_id 非法: {args.run_id!r}（须匹配 ^[A-Za-z0-9._-]{{1,64}}$ 且非全点）",
            file=sys.stderr,
        )
        return 2
    targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    unknown = [t for t in targets if t not in BACKEND_SPECS]
    if unknown or not targets:
        known = ", ".join(sorted(BACKEND_SPECS))
        print(f"targets 非法: {unknown or '(空)'}（可选: {known}）", file=sys.stderr)
        return 2
    try:
        levels = _parse_levels(args.levels)
        overrides = _parse_backend_cmd(args.backend_cmd)
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 2

    run_dir = Path(args.run_root) / args.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "executor.pid").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    corpus_data = _load_or_build_corpus(Path(args.corpus))
    plan = {
        "run_id": args.run_id,
        "started_at": _now_iso(),
        "targets": targets,
        "corpus": {
            "path": str(args.corpus),
            "turns": len(corpus_data["turns"]),
            "qa": len(corpus_data["qa"]),
            "selection_sha256": corpus_data.get("selection_sha256"),
            "dataset_sha256": corpus_data.get("dataset_sha256"),
        },
        "params": {
            "levels": list(levels),
            "search_seconds": args.search_seconds,
            "add_multiplier": args.add_multiplier,
            "sla_ms": args.sla_ms,
            "warmup_turns": args.warmup_turns,
            "top_k": args.top_k,
            "rounds": args.rounds,
            "round_label": args.round_label,
            "visibility_cap_s": args.visibility_cap_s,
            "budget_seconds": args.budget_seconds,
            "arm": {"rerank": args.arm_rerank, "async": args.arm_async, "user": args.arm_user},
        },
        "python": sys.version,
    }
    (run_dir / "plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8"
    )

    exit_code = 0
    for system in targets:
        exit_code = _run_target(system, args, corpus_data, run_dir, overrides)
        if exit_code != 0:
            break
    return exit_code


__all__ = ["DEFAULT_GATEWAY_URL", "DEFAULT_RUN_ROOT", "main"]
