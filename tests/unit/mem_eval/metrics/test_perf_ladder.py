"""Unit tests for perf ladder statistics, safety valve helpers, and knee detection."""

from __future__ import annotations

from mem_eval.common.contracts.perf_results import PerfSample
from mem_eval.metrics.perf_ladder import (
    LevelSummaryOptions,
    compute_knee,
    describe_latency,
    failure_ratio,
    is_bimodal,
    summarize_level,
    update_consecutive_failures,
)


def _sample(
    *,
    seq: int = 0,
    status: str = "ok",
    latency_ms: float = 10.0,
    items: int = 1,
    kind: str = "search",
    level: int = 1,
) -> PerfSample:
    return PerfSample(
        seq=seq,
        thread=0,
        kind=kind,
        level=level,
        status=status,
        latency_ms=latency_ms,
        items=items,
        planned_offset_ms=0.0,
        started_offset_ms=0.0,
    )


def test_describe_latency_requires_sample_floor_for_p999() -> None:
    small = describe_latency([10.0, 20.0, 30.0])
    assert small["n"] == 3
    assert small["p50"] == 20.0
    assert small["p999"] is None
    large = describe_latency([float(i) for i in range(1000)])
    assert large["p999"] is not None


def test_summarize_level_separates_failures_and_sla_timeouts() -> None:
    samples = [
        _sample(seq=1, latency_ms=10.0, items=2),
        _sample(seq=2, latency_ms=20.0, items=1),
        _sample(seq=3, status="failed", latency_ms=30.0, items=0),
        _sample(seq=4, latency_ms=150.0, items=1),
    ]
    result = summarize_level(
        "search",
        1,
        samples,
        LevelSummaryOptions(wall_s=2.0, stragglers=0, sla_ms=100.0, round_label="r1"),
    )
    payload = result.to_dict()
    assert payload["requests"] == 4
    assert payload["ok"] == 3
    assert payload["failed"] == 1
    assert payload["failed_timeout"] == 1
    assert payload["sample_count"] == 3
    assert payload["latency"]["n"] == 3
    assert payload["latency"]["p99"] is not None
    assert payload["throughput"] == 1.5
    assert payload["empty_rate"] == 0.0
    assert payload["invalid"] is False


def test_summarize_level_invalidates_empty_search_and_stragglers() -> None:
    empty = summarize_level(
        "search",
        1,
        [_sample(seq=1, items=0), _sample(seq=2, items=2)],
        LevelSummaryOptions(wall_s=1.0, stragglers=0, sla_ms=100.0),
    )
    assert empty.invalid is True
    assert empty.empty_rate == 0.5
    assert any("empty_rate" in reason for reason in empty.invalid_reasons)
    straggled = summarize_level(
        "search",
        1,
        [_sample(seq=1, items=1)],
        LevelSummaryOptions(wall_s=1.0, stragglers=1, sla_ms=100.0),
    )
    assert straggled.invalid is True
    assert any("stragglers" in reason for reason in straggled.invalid_reasons)


def test_add_level_does_not_use_empty_rate_invalidation() -> None:
    result = summarize_level(
        "add",
        4,
        [_sample(seq=1, kind="add", level=4, items=1)],
        LevelSummaryOptions(wall_s=1.0, stragglers=0, sla_ms=100.0),
    )
    assert result.empty_rate == 0.0
    assert result.invalid is False
    assert result.throughput == 1.0


def test_compute_knee_finds_three_values_and_ignores_invalid_levels() -> None:
    series = [
        {"level": 1, "throughput": 10.0, "failed": 0, "failed_timeout": 0, "invalid": False},
        {"level": 4, "throughput": 20.0, "failed": 0, "failed_timeout": 0, "invalid": False},
        {"level": 8, "throughput": 20.9, "failed": 0, "failed_timeout": 0, "invalid": False},
        {"level": 16, "throughput": 16.0, "failed": 0, "failed_timeout": 0, "invalid": False},
        {"level": 32, "throughput": 99.0, "failed": 0, "failed_timeout": 0, "invalid": True},
    ]
    knee = compute_knee(series)
    assert knee["saturation_level"] == 8
    assert knee["peak_level"] == 8
    assert knee["peak_throughput"] == 20.9
    assert knee["cliff_level"] == 16
    assert 32 not in knee["levels"]


def test_compute_knee_cliff_on_failures_after_peak() -> None:
    series = [
        {"level": 1, "throughput": 10.0, "failed": 0, "failed_timeout": 0, "invalid": False},
        {"level": 4, "throughput": 20.0, "failed": 0, "failed_timeout": 0, "invalid": False},
        {"level": 8, "throughput": 19.9, "failed": 1, "failed_timeout": 0, "invalid": False},
    ]
    knee = compute_knee(series)
    assert knee["peak_level"] == 4
    assert knee["cliff_level"] == 8


def test_failure_ratio_and_consecutive_valve_counter() -> None:
    entry = {"requests": 10, "failed": 3, "failed_timeout": 3}
    assert failure_ratio(entry) == 0.6
    count = update_consecutive_failures(0, entry, threshold=0.5)
    assert count == 1
    count = update_consecutive_failures(count, entry, threshold=0.5)
    assert count == 2
    healthy = {"requests": 10, "failed": 1, "failed_timeout": 0}
    assert update_consecutive_failures(count, healthy, threshold=0.5) == 0


def test_bimodal_write_detection() -> None:
    fast = [10.0] * 18 + [1000.0] * 2
    assert is_bimodal(fast) is True
    assert is_bimodal([10.0, 11.0, 12.0, 13.0]) is False
