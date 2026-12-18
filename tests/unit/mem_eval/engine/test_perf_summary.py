"""Unit tests for perf sequential summaries and multi-round level merging."""

from __future__ import annotations

from mem_eval.common.contracts.perf_results import PerfSample
from mem_eval.engine.perf.summary import merge_round_levels, summarize_sequential
from mem_eval.metrics.perf_ladder import LevelSummaryOptions, summarize_level


def test_summarize_sequential_separates_failures_and_empty_results() -> None:
    rows = [
        {"latency_ms": 10.0, "status": "ok", "items": 2},
        {"latency_ms": 20.0, "status": "ok", "items": 0},
        {"latency_ms": 30.0, "status": "failed", "items": 0, "error": "boom"},
    ]
    search = summarize_sequential(rows, "search")
    assert search["n"] == 2
    assert search["failed"] == 1
    assert search["empty_rate"] == 0.5
    assert search["p50"] == 15.0
    write = summarize_sequential(
        [{"latency_ms": 10.0, "status": "ok", "items": 1}],
        "write",
    )
    assert write["n"] == 1
    assert write["bimodal"] is False


def _level(round_label: str, latency_ms: float) -> object:
    return summarize_level(
        "search",
        1,
        [
            PerfSample(
                seq=0,
                thread=0,
                kind="search",
                level=1,
                status="ok",
                latency_ms=latency_ms,
                items=1,
            )
        ],
        LevelSummaryOptions(
            wall_s=1.0,
            stragglers=0,
            sla_ms=1000.0,
            round_label=round_label,
        ),
    )


def test_merge_round_levels_uses_medians() -> None:
    rounds = [
        [
            _level("r1", 10.0),
            summarize_level(
                "add",
                1,
                [
                    PerfSample(
                        seq=0,
                        thread=0,
                        kind="add",
                        level=1,
                        status="ok",
                        latency_ms=5.0,
                        items=1,
                    )
                ],
                LevelSummaryOptions(wall_s=1.0, stragglers=0, sla_ms=1000.0),
            ),
        ],
        [_level("r2", 30.0)],
    ]
    merged = merge_round_levels(rounds)
    search = [entry for entry in merged if entry.kind == "search"]
    assert len(search) == 1
    assert search[0].latency["p50"] == 20.0
    assert search[0].round_label == "median"
