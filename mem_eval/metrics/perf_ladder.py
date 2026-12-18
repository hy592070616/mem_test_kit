"""Pure statistics for the perf-profile concurrency ladder."""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mem_eval.common.contracts.perf_results import PerfLevelResult, PerfSample
from mem_eval.metrics.latency_stats import is_finite_number


@dataclass(frozen=True)
class LevelSummaryOptions:
    """Aggregation parameters shared by every request in one level."""

    wall_s: float
    stragglers: int
    sla_ms: float
    round_label: str = "r1"


def _value(sample: PerfSample | Mapping[str, Any], name: str) -> Any:
    if isinstance(sample, Mapping):
        return sample.get(name, "" if name in {"error_type", "error"} else 0)
    return getattr(sample, name)


def _entry_value(entry: PerfLevelResult | Mapping[str, Any], name: str) -> Any:
    if isinstance(entry, Mapping):
        return entry.get(name, 0)
    return getattr(entry, name)


def _percentile(ordered: Sequence[float], pct: float) -> float:
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (rank - lo)


def _rounded(value: float) -> float:
    return round(value, 4)


def describe_latency(values: Sequence[float]) -> dict[str, Any]:
    """Return the canonical latency distribution; p999 requires n >= 1000."""
    finite = sorted(float(value) for value in values if is_finite_number(value))
    if not finite:
        return {
            "n": 0,
            "mean": None,
            "min": None,
            "p50": None,
            "p90": None,
            "p95": None,
            "p99": None,
            "p999": None,
            "max": None,
            "stdev": None,
        }
    n = len(finite)
    return {
        "n": n,
        "mean": _rounded(statistics.fmean(finite)),
        "min": _rounded(finite[0]),
        "p50": _rounded(_percentile(finite, 50)),
        "p90": _rounded(_percentile(finite, 90)),
        "p95": _rounded(_percentile(finite, 95)),
        "p99": _rounded(_percentile(finite, 99)),
        "p999": _rounded(_percentile(finite, 99.9)) if n >= 1000 else None,
        "max": _rounded(finite[-1]),
        "stdev": _rounded(statistics.stdev(finite)) if n > 1 else 0.0,
    }


def summarize_level(
    kind: str,
    level: int,
    samples: Sequence[PerfSample | Mapping[str, Any]],
    options: LevelSummaryOptions,
) -> PerfLevelResult:
    """Aggregate one ladder level from per-request samples."""
    wall_s = options.wall_s
    stragglers = options.stragglers
    sla_ms = options.sla_ms
    round_label = options.round_label
    ok = [sample for sample in samples if _value(sample, "status") == "ok"]
    failed = len(samples) - len(ok)
    latencies = [float(_value(sample, "latency_ms")) for sample in ok]
    failed_timeout = sum(1 for value in latencies if value > sla_ms)
    latency = describe_latency(latencies)
    empty_count = 0
    if kind == "search":
        empty_count = sum(1 for sample in ok if int(_value(sample, "items") or 0) == 0)
    empty_rate = (empty_count / len(ok)) if ok else (1.0 if kind == "search" else 0.0)
    reasons: list[str] = []
    if stragglers > 0:
        reasons.append("stragglers>0")
    if kind == "search" and empty_rate > 0:
        reasons.append("empty_rate>0")
    if not ok:
        reasons.append("ok==0")
    errors = [
        f"{_value(sample, 'error_type')}: {_value(sample, 'error')}".strip(": ")
        for sample in samples
        if _value(sample, "status") != "ok"
    ][:5]
    rounded_wall = _rounded(wall_s)
    throughput = (len(ok) / rounded_wall) if rounded_wall > 0 else 0.0
    return PerfLevelResult(
        kind=kind,
        level=level,
        round_label=round_label,
        wall_s=rounded_wall,
        requests=len(samples),
        ok=len(ok),
        failed=failed,
        failed_timeout=failed_timeout,
        stragglers=stragglers,
        sample_count=len(ok),
        latency=latency,
        throughput=round(throughput, 6),
        empty_rate=round(empty_rate, 6),
        empty_count=empty_count,
        invalid=bool(reasons),
        invalid_reasons=tuple(reasons),
        sla_ms=sla_ms,
        errors=tuple(errors),
        p999_reliable=latency["n"] >= 1000,
    )


def compute_knee(series: Sequence[PerfLevelResult | Mapping[str, Any]]) -> dict[str, Any]:
    """Compute saturation, peak, and cliff over valid levels only."""
    valid = sorted(
        (entry for entry in series if not bool(_entry_value(entry, "invalid"))),
        key=lambda entry: int(_entry_value(entry, "level")),
    )
    levels = [int(_entry_value(entry, "level")) for entry in valid]
    result: dict[str, Any] = {
        "saturation_level": None,
        "saturation_rule": "first level whose throughput gain over previous valid level < 5%",
        "peak_level": None,
        "peak_throughput": None,
        "cliff_level": None,
        "cliff_rule": ("first valid level after peak with failures>0 or throughput < 80% of peak"),
        "levels": levels,
    }
    if not valid:
        return result
    for index in range(1, len(valid)):
        previous = float(_entry_value(valid[index - 1], "throughput"))
        current = float(_entry_value(valid[index], "throughput"))
        if previous > 0 and (current - previous) / previous < 0.05:
            result["saturation_level"] = levels[index]
            break
    peak_index = max(range(len(valid)), key=lambda i: float(_entry_value(valid[i], "throughput")))
    peak = float(_entry_value(valid[peak_index], "throughput"))
    result["peak_level"] = levels[peak_index]
    result["peak_throughput"] = _rounded(peak)
    for entry in valid[peak_index + 1 :]:
        failures = int(_entry_value(entry, "failed")) + int(_entry_value(entry, "failed_timeout"))
        throughput = float(_entry_value(entry, "throughput"))
        if failures > 0 or (peak > 0 and throughput < 0.8 * peak):
            result["cliff_level"] = int(_entry_value(entry, "level"))
            break
    return result


def failure_ratio(entry: PerfLevelResult | Mapping[str, Any]) -> float:
    """Return (failed + failed_timeout) / requests for one level."""
    requests = int(_entry_value(entry, "requests"))
    if requests <= 0:
        return 0.0
    failures = int(_entry_value(entry, "failed")) + int(_entry_value(entry, "failed_timeout"))
    return failures / requests


def update_consecutive_failures(
    previous: int,
    entry: PerfLevelResult | Mapping[str, Any],
    *,
    threshold: float,
) -> int:
    """Update the consecutive over-threshold counter used by the safety valve."""
    return previous + 1 if failure_ratio(entry) > threshold else 0


def is_bimodal(values: Sequence[float], *, min_samples: int = 20) -> bool:
    """Flag write latency profiles whose p90 is > 2.5x the median."""
    if len(values) < min_samples:
        return False
    ordered = sorted(float(value) for value in values if is_finite_number(value))
    if len(ordered) < min_samples or ordered[0] < 0:
        return False
    median = _percentile(ordered, 50)
    high = _percentile(ordered, 90)
    return bool(median) and median > 0 and high > 2.5 * median


__all__ = [
    "LevelSummaryOptions",
    "compute_knee",
    "describe_latency",
    "failure_ratio",
    "is_bimodal",
    "summarize_level",
    "update_consecutive_failures",
]
