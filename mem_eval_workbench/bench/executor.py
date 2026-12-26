"""Stdlib-only concurrency-gradient bench executor (todo 19), core flow.

Runs in the kit venv and drives every backend through ``HTTPMemorySUT``
(``mem_eval.sut.http_client``) — the same protocol client the four todo 13-16
backends are hosted behind, which is the fairness premise of the plan. Only
the backends run in their own venvs as child processes
(``executor_process.BackendProcess``); request plumbing lives in
``executor_sut``, level drivers in ``executor_levels``, reporting rules in
``executor_stats`` and the CLI in ``executor_cli``.

Per-object flow: plan.json -> warmup (visibility probe + warmup adds in a
scratch store, then reset) -> sequential writes -> sequential searches (top-10
event ids recorded for todo 20) -> concurrency ladder (per level: delete the
previous store, create a fresh one, backend-asserted full-scan reset, full
re-ingest untimed, 12-QA gold visibility gate, then search and add levels).
Timeout samples stay in the latency statistics; visibility timeouts mark the
level invalid without triggering the ladder stop. Outputs live under
``RUN_ROOT/<run_id>/`` (single object) or ``RUN_ROOT/<run_id>/<system>/``
(multi object).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mem_eval_workbench.bench.caveats import caveats_for, concurrency_limits
from mem_eval_workbench.bench.effect import compute_effect
from mem_eval_workbench.bench.executor_levels import run_add_level, run_search_level
from mem_eval_workbench.bench.executor_process import arm_counter_delta
from mem_eval_workbench.bench.executor_stats import (
    DEFAULT_BUDGET_S,
    DEFAULT_LEVELS,
    DEFAULT_VISIBILITY_CAP_S,
    SLA_MS,
    BudgetExceeded,
    EstimateInput,
    build_duration_estimate,
    comparability_from,
    gateway_saturated,
    knee_of,
    ladder_stop_reason,
    sequential_stats,
    update_fail_streaks,
    write_bimodal,
)
from mem_eval_workbench.bench.executor_sut import (
    make_scope,
    reingest,
    reset_store,
    store_id_for,
    timed_add,
    timed_search,
    visibility_gate,
)
from mem_eval_workbench.bench.resources import STAGES

RUN_ID_RE = re.compile(r"^(?!\.+$)[A-Za-z0-9._-]{1,64}$")
TARGETS = ("agent_memory", "mem0", "hy_memory", "memos")
# AM delete_space(PURGE) 实测 ~93s@108、~170s@268、~562s@428 docs；6 次删除
# （118/148/188/268/428/748 docs，含末档 748 docs 清理）按 400s/档均值估算。
AM_PURGE_S_PER_LEVEL = 400.0

__all__ = [
    "AM_PURGE_S_PER_LEVEL",
    "BenchParams",
    "ObjectHarness",
    "ObjectReport",
    "Recorder",
    "RUN_ID_RE",
    "TARGETS",
    "build_summary",
    "make_scope",
    "run_object",
    "store_id_for",
]


@dataclass(frozen=True)
class BenchParams:
    """Every tunable the plan requires to be configurable."""

    run_id: str
    system: str
    levels: tuple[int, ...] = DEFAULT_LEVELS
    search_seconds: float = 60.0
    add_multiplier: int = 10
    sla_ms: float = SLA_MS
    warmup_turns: int = 2
    top_k: int = 10
    rounds: int = 1
    round_label: str = "r1"
    arm_rerank: str = "rerank_off"
    arm_async: str = "sync_add"
    arm_user: str = "same_user"
    visibility_cap_s: float = DEFAULT_VISIBILITY_CAP_S
    visibility_top_k: int = 200
    budget_s: float = DEFAULT_BUDGET_S
    objects_total: int = 1


@dataclass
class ObjectHarness:
    """Per-object IO injection point (fakes plug in here for unit tests)."""

    sut: Any
    out_dir: Path
    read_arm_counters: Callable[[str], dict[str, Any] | None]
    gateway_stats: Callable[[], dict[str, Any] | None]
    collector: Any = None
    rss_sampler: Any = None


@dataclass
class Recorder:
    """JSONL appender for raw/ files (five mandatory + ladder_stop on trigger)."""

    out_dir: Path
    counters: dict[str, int] = field(default_factory=dict)

    def jl(self, name: str, rows: Sequence[Mapping[str, Any]]) -> None:
        if not rows:
            return
        path = self.out_dir / "raw" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.counters[name] = self.counters.get(name, 0) + len(rows)


@dataclass
class ObjectReport:
    """Everything build_summary needs after the object flow has run."""

    info: dict[str, Any]
    corpus_summary: dict[str, Any]
    write_stats: dict[str, Any]
    search_stats: dict[str, Any]
    search_rows: list[dict[str, Any]]
    entries: list[dict[str, Any]]
    ladder_stops: list[dict[str, Any]]
    warnings: list[str]
    cleanup: dict[str, Any]
    estimate: dict[str, Any]
    warmup_vis_ms: float
    warmup_vis_hit: bool
    rss_peak: float
    raw_files: dict[str, int]
    effect: dict[str, Any]
    resources: dict[str, Any] = field(default_factory=dict)
    resources_gateway: dict[str, Any] = field(default_factory=dict)


def _set_stage(harness: ObjectHarness, stage: str) -> None:
    if harness.collector is not None and stage in STAGES:
        harness.collector.set_stage(stage)


def _rss_peak(harness: ObjectHarness) -> float:
    sampler = harness.rss_sampler
    return float(getattr(sampler, "peak", 0.0) or 0.0) if sampler is not None else 0.0


def _final_delete(sut: Any, store_id: str | None) -> dict[str, Any]:
    """Delete one store best-effort; the result is recorded in summary.cleanup."""
    cleanup: dict[str, Any] = {"final_delete_ok": False, "error": None}
    if not store_id:
        cleanup["final_delete_ok"] = True
        return cleanup
    try:
        sut.delete(store_id)
        cleanup["final_delete_ok"] = True
    except Exception as exc:  # noqa: BLE001 - recorded, never re-raised
        cleanup["error"] = f"{type(exc).__name__}: {exc}"
    return cleanup


def _aggregate_resources(
    harness: ObjectHarness,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Snapshot collector aggregates (resources excludes the shared gateway)."""
    collector = getattr(harness, "collector", None)
    if collector is None:
        return {}, {}
    aggregate = getattr(collector, "aggregate", None)
    gateway = getattr(collector, "gateway_aggregate", None)
    resources = aggregate() if callable(aggregate) else {}
    gateway_res = gateway() if callable(gateway) else {}
    return resources, gateway_res


# ---------------------------------------------------------------- object flow
def run_object(
    params: BenchParams,
    corpus_data: Mapping[str, Any],
    harness: ObjectHarness,
) -> dict[str, Any]:
    """Single-object flow; returns the summary dict (caller writes it)."""
    turns: list[dict[str, Any]] = list(corpus_data["turns"])
    qa_list: list[dict[str, Any]] = list(corpus_data["qa"])
    questions = [str(qa["question"]) for qa in qa_list]
    recorder = Recorder(harness.out_dir)
    warnings: list[str] = []
    entries: list[dict[str, Any]] = []
    estimate: dict[str, Any] = {}
    sut = harness.sut
    info = dict(sut.describe() or {})
    corpus_summary = {
        "path": corpus_data.get("source"),
        "turns": len(turns),
        "qa": len(qa_list),
        "conv_id": corpus_data.get("conv_id"),
        "sample_id": corpus_data.get("sample_id"),
        "dataset_sha256": corpus_data.get("dataset_sha256"),
        "selection_sha256": corpus_data.get("selection_sha256"),
    }

    active_store: str | None = None
    try:
        _set_stage(harness, "warmup")
        warm_store = store_id_for(params, "warmup")
        sut.create(make_scope(params, warm_store))
        active_store = warm_store
        probe = turns[0]
        probe_add = timed_add(sut, make_scope(params, warm_store), "warm-probe", probe)
        warmup_vis_ms, warmup_vis_hit = _probe_until_visible(sut, warm_store, probe, params)
        warm_rows = [
            {
                "kind": "visibility_probe",
                "dia_id": probe["dia_id"],
                "ms": probe_add["ms"],
                "visible_after_ms": warmup_vis_ms,
                "hit": warmup_vis_hit,
                "probe_top_k": params.visibility_top_k,
            }
        ]
        for warm_idx, turn in enumerate(turns[1 : 1 + params.warmup_turns], start=1):
            row = timed_add(sut, make_scope(params, warm_store), f"warm-{warm_idx}", turn)
            warm_rows.append({"kind": "warmup_add", "dia_id": turn["dia_id"], **row})
        recorder.jl("warmup.jsonl", warm_rows)
        sut.delete(warm_store)
        active_store = None

        _set_stage(harness, "sequential_write")
        seq_store = store_id_for(params, "sequential")
        seq_scope = make_scope(params, seq_store)
        sut.create(seq_scope)
        active_store = seq_store
        write_rows = []
        for idx, turn in enumerate(turns):
            row = timed_add(sut, seq_scope, f"seq-{idx}", turn)
            write_rows.append({"dia_id": turn["dia_id"], **row})
        recorder.jl("add.jsonl", write_rows)
        write_stats = sequential_stats(write_rows)

        _set_stage(harness, "sequential_search")
        search_rows = []
        for qa in qa_list:
            row = timed_search(
                sut, seq_store, f"seq-qa-{qa['qa_idx']}", str(qa["question"]), params.top_k
            )
            search_rows.append({"qa_idx": qa["qa_idx"], **row})
        recorder.jl("search.jsonl", search_rows)
        search_stats = sequential_stats(search_rows)
        effect = compute_effect(corpus_data, search_rows)

        estimate = build_duration_estimate(
            EstimateInput(
                write_mean_ms=write_stats["mean"],
                turns=len(turns),
                levels=params.levels,
                objects=params.objects_total,
                search_seconds=params.search_seconds,
                add_multiplier=params.add_multiplier,
                purge_s_per_level=AM_PURGE_S_PER_LEVEL,
                visibility_cap_s=params.visibility_cap_s,
                budget_s=params.budget_s,
            )
        )
        if not estimate["within_budget"]:
            message = (
                f"预估总时长 {estimate['estimated_total_s']:.0f}s 超出预算 "
                f"{params.budget_s:.0f}s（duration_estimate 见 summary）"
            )
            _set_stage(harness, "maintenance")
            cleanup = _final_delete(sut, seq_store)
            active_store = None
            resources, resources_gateway = _aggregate_resources(harness)
            aborted = build_summary(
                params,
                ObjectReport(
                    info=info,
                    corpus_summary=corpus_summary,
                    write_stats=write_stats,
                    search_stats=search_stats,
                    search_rows=search_rows,
                    entries=[],
                    ladder_stops=[],
                    warnings=list(warnings),
                    cleanup=cleanup,
                    estimate=estimate,
                    warmup_vis_ms=warmup_vis_ms,
                    warmup_vis_hit=warmup_vis_hit,
                    rss_peak=_rss_peak(harness),
                    raw_files=dict(recorder.counters),
                    effect=effect,
                    resources=resources,
                    resources_gateway=resources_gateway,
                ),
            )
            aborted["error"] = message
            aborted["budget_exceeded"] = True
            raise BudgetExceeded(message, summary=aborted)

        _set_stage(harness, "concurrency")
        ladder_stops: list[dict[str, Any]] = []
        streaks: dict[str, int] = {}
        prev_store: str | None = seq_store
        for level in params.levels:
            cur_store = store_id_for(params, f"level-{level}")
            reset_info = reset_store(sut, params, prev_store, cur_store)
            active_store = cur_store
            reingest_info = reingest(sut, params, cur_store, turns)
            vis_level_ms, vis_hit, vis_missing = visibility_gate(
                sut, cur_store, qa_list, params.visibility_top_k, params.visibility_cap_s
            )

            gw_before = harness.gateway_stats()
            s_entry, _ = run_search_level(sut, params, cur_store, level, questions)
            gw_after = harness.gateway_stats()
            s_entry["reset"] = reset_info
            s_entry["reingest"] = reingest_info
            s_entry["visibility_ms"] = vis_level_ms
            s_entry["gateway_saturated"] = gateway_saturated(
                gw_before, gw_after, level, s_entry["wall_s"]
            )
            if not vis_hit:
                s_entry["invalid"] = True
                warnings.append(
                    f"C={level} visibility_timeout missing={vis_missing} 该档标 invalid"
                )
            entries.append(s_entry)
            recorder.jl("concurrency.jsonl", [s_entry])

            arm_before = harness.read_arm_counters(cur_store)
            a_entry, _ = run_add_level(sut, params, cur_store, level, turns)
            arm_after = harness.read_arm_counters(cur_store)
            a_entry["reset"] = reset_info
            a_entry["arm_counters_delta"] = arm_counter_delta(arm_before, arm_after)
            entries.append(a_entry)
            recorder.jl("concurrency.jsonl", [a_entry])

            update_fail_streaks(streaks, {"search": s_entry, "add": a_entry})
            reason = ladder_stop_reason(_rss_peak(harness), streaks)
            if reason:
                stop = {
                    "kind": "ladder_stop",
                    "after_level": level,
                    "reason": reason,
                    "rss_mb": _rss_peak(harness),
                    "consecutive_fail_levels": dict(streaks),
                }
                ladder_stops.append(stop)
                recorder.jl("ladder_stop.jsonl", [stop])
                prev_store = cur_store
                break
            prev_store = cur_store

        _set_stage(harness, "maintenance")
        cleanup = _final_delete(sut, prev_store)
        active_store = None
        resources, resources_gateway = _aggregate_resources(harness)
        report = ObjectReport(
            info=info,
            corpus_summary=corpus_summary,
            write_stats=write_stats,
            search_stats=search_stats,
            search_rows=search_rows,
            entries=entries,
            ladder_stops=ladder_stops,
            warnings=warnings,
            cleanup=cleanup,
            estimate=estimate,
            warmup_vis_ms=warmup_vis_ms,
            warmup_vis_hit=warmup_vis_hit,
            rss_peak=_rss_peak(harness),
            raw_files=dict(recorder.counters),
            effect=effect,
            resources=resources,
            resources_gateway=resources_gateway,
        )
        return build_summary(params, report)
    except BudgetExceeded:
        raise
    except Exception as exc:
        abort_cleanup = _final_delete(sut, active_store) if active_store is not None else None
        if abort_cleanup is not None:
            exc.__dict__["bench_cleanup"] = abort_cleanup
        partial: dict[str, Any] = {
            "concurrency": [dict(entry) for entry in entries],
            "duration_estimate": dict(estimate),
        }
        if abort_cleanup is not None:
            partial["cleanup"] = abort_cleanup
        exc.__dict__["bench_partial"] = partial
        raise


def _probe_until_visible(
    sut: Any,
    store_id: str,
    probe: Mapping[str, Any],
    params: BenchParams,
) -> tuple[float, bool]:
    qa_like = [
        {
            "qa_idx": 0,
            "question": str(probe["text"])[:120],
            "evidence_dia_ids": [probe["dia_id"]],
        }
    ]
    vis_ms, hit, _ = visibility_gate(
        sut, store_id, qa_like, params.visibility_top_k, params.visibility_cap_s
    )
    return vis_ms, hit


def build_summary(params: BenchParams, report: ObjectReport) -> dict[str, Any]:
    """Assemble the summary.json payload (SUMMARY_KEYS + effect + caveats + limits)."""
    bimodal = write_bimodal(report.write_stats)
    search_entries = [e for e in report.entries if e["kind"] == "search"]
    add_entries = [e for e in report.entries if e["kind"] == "add"]
    warnings = list(report.warnings)
    for entry in report.entries:
        if entry["stragglers"] > 0:
            warnings.append(
                f"C={entry['level']} {entry['kind']} stragglers={entry['stragglers']} 该档作废"
            )
        if entry.get("empty_rate", 0) > 0:
            warnings.append(
                f"C={entry['level']} search empty_rate={entry['empty_rate']:.3f} 该档作废"
            )
    if bimodal:
        warnings.append("写入时延疑似双峰：主口径用 mean，禁止单点引用 p50")
    if params.rounds < 2:
        warnings.append("单轮数据：<10% 的差异不构成结论")
    per_qa = [
        {"qa_idx": row.get("qa_idx"), "top10_event_ids": row.get("top10_event_ids", [])}
        for row in report.search_rows
    ]
    ws, ss = report.write_stats, report.search_stats
    return {
        "system": params.system,
        "version": str(report.info.get("version") or report.info.get("commit") or "unknown"),
        "run_id": params.run_id,
        "rounds": params.rounds,
        "round_label": params.round_label,
        "comparability": comparability_from(
            report.info, arm_rerank=params.arm_rerank, arm_async=params.arm_async
        ),
        "corpus": dict(report.corpus_summary),
        "reset": {
            "warmup_store_deleted": True,
            "final_delete_ok": report.cleanup["final_delete_ok"],
            "full_scan_count": 0,
            "error": report.cleanup["error"],
        },
        "visibility": {
            "visible_after_ms": report.warmup_vis_ms,
            "hit": report.warmup_vis_hit,
            "cap_s": params.visibility_cap_s,
        },
        "write": {
            "n": ws["n"],
            "mean": ws["mean"],
            "p50": ws["p50"],
            "p95": ws["p95"],
            "p99": ws["p99"],
            "min": ws["min"],
            "max": ws["max"],
            "stdev": ws["stdev"],
            "failed": ws["failed"],
            "bimodal": bimodal,
            "latency": dict(ws),
        },
        "search": {
            "n": ss["n"],
            "mean": ss["mean"],
            "p50": ss["p50"],
            "p95": ss["p95"],
            "p99": ss["p99"],
            "min": ss["min"],
            "max": ss["max"],
            "stdev": ss["stdev"],
            "empty_rate": ss["empty_rate"],
            "degraded_rate": 0.0,
            "failed": ss["failed"],
            "per_qa": per_qa,
            "latency": dict(ss),
        },
        "effect": dict(report.effect),
        "caveats": caveats_for(rounds=params.rounds, qa_count=report.corpus_summary.get("qa")),
        "concurrency_limits": concurrency_limits(),
        "concurrency": [dict(e) for e in report.entries],
        "overview": {
            "series": {
                "search": [
                    {
                        k: e[k]
                        for k in (
                            "level",
                            "throughput",
                            "latency",
                            "failed",
                            "failed_timeout",
                            "stragglers",
                            "empty_rate",
                            "requests",
                            "visibility_ms",
                        )
                        if k in e
                    }
                    for e in search_entries
                ],
                "add": [
                    {
                        k: e[k]
                        for k in (
                            "level",
                            "throughput",
                            "latency",
                            "failed",
                            "failed_timeout",
                            "stragglers",
                            "requests",
                        )
                        if k in e
                    }
                    for e in add_entries
                ],
            },
            "knee": {"search": knee_of(search_entries), "add": knee_of(add_entries)},
        },
        "ladder_stop": dict(report.ladder_stops[0]) if report.ladder_stops else None,
        "rss_mb_peak": report.rss_peak,
        "warnings": warnings,
        "cleanup": dict(report.cleanup),
        "duration_estimate": dict(report.estimate),
        "resources": dict(report.resources),
        "resources_gateway": dict(report.resources_gateway),
        "params": {
            "levels": list(params.levels),
            "search_seconds": params.search_seconds,
            "add_multiplier": params.add_multiplier,
            "sla_ms": params.sla_ms,
            "warmup_turns": params.warmup_turns,
            "top_k": params.top_k,
            "visibility_top_k": params.visibility_top_k,
            "visibility_cap_s": params.visibility_cap_s,
            "arm": {
                "rerank": params.arm_rerank,
                "async": params.arm_async,
                "user": params.arm_user,
            },
        },
        "raw_files": dict(report.raw_files),
    }


if __name__ == "__main__":
    from mem_eval_workbench.bench.executor_cli import main

    raise SystemExit(main())
