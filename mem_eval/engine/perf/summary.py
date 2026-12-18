"""Perf-profile summary helpers: sequential stats, round merging, and CSV rows."""

from __future__ import annotations

import csv
import statistics
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mem_eval.common.contracts.perf_results import PerfLevelResult
from mem_eval.metrics.perf_ladder import describe_latency, is_bimodal

_LATENCY_KEYS = ("n", "mean", "min", "p50", "p90", "p95", "p99", "p999", "max", "stdev")
_INT_FIELDS = (
    "requests",
    "ok",
    "failed",
    "failed_timeout",
    "stragglers",
    "sample_count",
    "empty_count",
)
_FLOAT_FIELDS = ("wall_s", "throughput", "empty_rate", "sla_ms")


def summarize_sequential(rows: Sequence[Mapping[str, Any]], kind: str) -> dict[str, Any]:
    """Summarize the single-thread write or search phase."""
    ok = [row for row in rows if row.get("status") == "ok"]
    latencies = [float(row.get("latency_ms", 0.0)) for row in ok]
    latency = describe_latency(latencies)
    empty = sum(1 for row in ok if kind == "search" and int(row.get("items") or 0) == 0)
    empty_rate = (empty / len(ok)) if ok and kind == "search" else 0.0
    block: dict[str, Any] = {
        "n": len(ok),
        "failed": len(rows) - len(ok),
        "latency": latency,
        "empty_rate": round(empty_rate, 6),
        "degraded_rate": 0.0,
        "mean": latency["mean"],
        "p50": latency["p50"],
        "p95": latency["p95"],
        "p99": latency["p99"],
    }
    if kind == "write":
        block.update(
            {
                "min": latency["min"],
                "max": latency["max"],
                "stdev": latency["stdev"],
                "bimodal": is_bimodal(latencies),
            }
        )
    return block


def _median_int(values: Sequence[int]) -> int:
    return int(round(statistics.median(int(value) for value in values)))


def _median_float(values: Sequence[float | None], digits: int = 6) -> float | None:
    present = [float(value) for value in values if value is not None]
    if not present:
        return None
    return round(statistics.median(present), digits)


def _merge_latency(entries: Sequence[PerfLevelResult]) -> dict[str, Any]:
    latency: dict[str, Any] = {}
    for key in _LATENCY_KEYS:
        values = [entry.latency.get(key) for entry in entries]
        if key == "n":
            latency[key] = _median_int([int(value or 0) for value in values])
        else:
            latency[key] = _median_float(values, 4)
    return latency


def _unique(items: Sequence[str]) -> list[str]:
    output: list[str] = []
    for item in items:
        if item not in output:
            output.append(item)
    return output


def _merge_group(entries: Sequence[PerfLevelResult]) -> PerfLevelResult:
    first = entries[0]
    latency = _merge_latency(entries)
    reasons = _unique([reason for entry in entries for reason in entry.invalid_reasons])
    errors = _unique([error for entry in entries for error in entry.errors])[:5]
    values: dict[str, Any] = {}
    for field in _INT_FIELDS:
        values[field] = _median_int([int(getattr(entry, field)) for entry in entries])
    for field in _FLOAT_FIELDS:
        values[field] = _median_float([float(getattr(entry, field)) for entry in entries])
        if field in {"wall_s", "throughput"}:
            values[field] = round(float(values[field]), 4)
    return PerfLevelResult(
        kind=first.kind,
        level=first.level,
        round_label="median",
        wall_s=float(values["wall_s"]),
        requests=int(values["requests"]),
        ok=int(values["ok"]),
        failed=int(values["failed"]),
        failed_timeout=int(values["failed_timeout"]),
        stragglers=int(values["stragglers"]),
        sample_count=int(values["sample_count"]),
        latency=latency,
        throughput=float(values["throughput"]),
        empty_rate=float(values["empty_rate"]),
        empty_count=int(values["empty_count"]),
        invalid=any(entry.invalid for entry in entries),
        invalid_reasons=tuple(reasons),
        sla_ms=float(values["sla_ms"]),
        errors=tuple(errors),
        p999_reliable=any(entry.p999_reliable for entry in entries),
    )


def merge_round_levels(
    rounds: Sequence[Sequence[PerfLevelResult]],
) -> list[PerfLevelResult]:
    """Merge repeated rounds per (kind, level) with medians."""
    if not rounds:
        return []
    groups: dict[tuple[str, int], list[PerfLevelResult]] = {}
    for round_levels in rounds:
        for entry in round_levels:
            groups.setdefault((entry.kind, entry.level), []).append(entry)
    merged = [_merge_group(entries) for entries in groups.values()]
    return sorted(merged, key=lambda entry: (entry.kind, entry.level))


def write_summary_csv(summary: Mapping[str, Any], path: str | Path) -> None:
    """Write the long-form ``system,stage,level,metric,value`` CSV."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    system = str(summary.get("system", ""))
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["system", "stage", "level", "metric", "value"])
        for entry in summary.get("concurrency", []):
            stage = f"{entry['kind']}_ladder"
            level = entry["level"]
            for key in (
                "requests",
                "ok",
                "failed",
                "failed_timeout",
                "stragglers",
                "sample_count",
                "throughput",
                "empty_rate",
                "wall_s",
            ):
                writer.writerow([system, stage, level, key, entry.get(key)])
            for key, value in entry.get("latency", {}).items():
                writer.writerow([system, stage, level, f"latency_{key}", value])
        for stage, block in (
            ("sequential_write", summary.get("write", {})),
            ("sequential_search", summary.get("search", {})),
        ):
            for key in ("n", "failed", "mean", "p50", "p95", "p99", "empty_rate"):
                if key in block:
                    writer.writerow([system, stage, 0, key, block[key]])
        for kind, knee in summary.get("overview", {}).get("knee", {}).items():
            for key in ("saturation_level", "peak_level", "cliff_level"):
                writer.writerow([system, "knee", 0, f"{kind}_{key}", knee.get(key)])


__all__ = [
    "merge_round_levels",
    "summarize_sequential",
    "write_summary_csv",
]
