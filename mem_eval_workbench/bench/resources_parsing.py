"""Pure constants, parsers and aggregation helpers for the bench resource collector.

Stdlib-only; re-exported from ``resources.py`` so existing imports stay unchanged.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

STAGES = ("warmup", "sequential_write", "sequential_search", "concurrency", "maintenance")
LAYERS = ("process", "container", "system")
STAT_KEYS = ("n", "mean", "p50", "p95", "max")
CSV_HEADER = ("system", "stage", "level", "metric", "value")
HOST_CONTEXT_LABEL = "host_context (non-attributable per system)"
GATEWAY_SYSTEM_LABEL = "gateway"
PROC_ROOT = "/proc"
CGROUP_ROOT = "/sys/fs/cgroup"
DOCKER_BIN = "docker"
DOCKER_TIMEOUT_S = 5.0

MetricStats = dict[str, float | int]
StageSummary = dict[str, MetricStats]
LayerSummary = dict[str, StageSummary]
ResourceSummary = dict[str, LayerSummary]

_STATUS_KEYS = {"VmRSS": "rss_bytes", "VmSize": "vsz_bytes"}


def parse_proc_stat(text: str) -> dict[str, int]:
    """Parse ``/proc/<pid>/stat`` (comm may contain spaces/parens)."""
    rparen = text.rfind(")")
    if rparen < 0:
        raise ValueError("stat line has no closing comm paren")
    rest = text[rparen + 1 :].split()
    if len(rest) < 18:
        raise ValueError("stat line too short")
    return {
        "ppid": int(rest[1]),
        "utime": int(rest[11]),
        "stime": int(rest[12]),
        "num_threads": int(rest[17]),
    }


def parse_proc_status(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        target = _STATUS_KEYS.get(key.strip()) if sep else None
        parts = value.split()
        if target is not None and parts and parts[0].isdigit():
            out[target] = int(parts[0]) * 1024
    return out


def parse_smaps_rollup(text: str) -> dict[str, int]:
    for line in text.splitlines():
        parts = line.partition(":")[2].split() if line.startswith("Pss:") else []
        if parts and parts[0].isdigit():
            return {"pss_bytes": int(parts[0]) * 1024}
    return {}


def parse_cgroup_kv(text: str) -> dict[str, int]:
    """Parse flat ``key value`` counters (cpu.stat usec, memory.stat bytes)."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


def parse_int_file(text: str) -> int:
    return int(text.strip())


def parse_system_cpu_times(text: str) -> tuple[float, float]:
    """Return ``(total, idle)`` jiffies from the aggregate ``cpu`` line."""
    for line in text.splitlines():
        if line.startswith("cpu "):
            fields = [int(item) for item in line.split()[1:]]
            if len(fields) < 4:
                raise ValueError("cpu line too short")
            padded = (fields + [0] * 8)[:8]
            return float(sum(padded)), float(padded[3] + padded[4])
    raise ValueError("no aggregate cpu line in /proc/stat")


def parse_meminfo(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        parts = value.split()
        if sep and parts and parts[0].isdigit():
            out[key.strip()] = int(parts[0]) * 1024
    return out


def system_memory_metrics(meminfo: Mapping[str, int]) -> dict[str, int]:
    """Derive system memory metrics (bytes) from parsed ``/proc/meminfo``."""
    names = {
        "MemTotal": "mem_total_bytes",
        "MemAvailable": "mem_available_bytes",
        "MemFree": "mem_free_bytes",
        "Cached": "mem_cached_bytes",
    }
    metrics = {names[key]: value for key, value in meminfo.items() if key in names}
    available = metrics.get("mem_available_bytes")
    if available is None and {"MemFree", "Buffers", "Cached"} <= meminfo.keys():
        available = meminfo["MemFree"] + meminfo["Buffers"] + meminfo["Cached"]
        metrics["mem_available_bytes"] = available
    if "mem_total_bytes" in metrics and available is not None:
        metrics["mem_used_bytes"] = max(0, metrics["mem_total_bytes"] - available)
    if "SwapTotal" in meminfo and "SwapFree" in meminfo:
        metrics["swap_used_bytes"] = max(0, meminfo["SwapTotal"] - meminfo["SwapFree"])
    return metrics


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile (0..100) over ``values``."""
    ordered = sorted(float(value) for value in values)
    if not ordered:
        raise ValueError("percentile of empty sequence")
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    low, high = math.floor(rank), math.ceil(rank)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def stat_block(values: Sequence[float]) -> MetricStats:
    """Return ``{n, mean, p50, p95, max}`` for one metric's samples."""
    vals = [float(value) for value in values]
    if not vals:
        raise ValueError("stat_block of empty sequence")
    return {
        "n": len(vals),
        "mean": round(statistics.fmean(vals), 6),
        "p50": round(percentile(vals, 50.0), 6),
        "p95": round(percentile(vals, 95.0), 6),
        "max": round(max(vals), 6),
    }


def sample_record(
    t: float,
    layer: str,
    stage: str,
    target: str,
    metrics: Mapping[str, float | int],
) -> dict[str, Any]:
    """Build one raw JSONL record with ``t/layer/stage/target/metrics`` keys."""
    return {
        "t": float(t),
        "layer": layer,
        "stage": stage,
        "target": target,
        "metrics": dict(metrics),
    }


def aggregate_samples(
    samples: Iterable[Mapping[str, Any]],
    *,
    exclude: frozenset[tuple[str, str]] = frozenset(),
) -> ResourceSummary:
    """Aggregate raw samples into ``{layer: {stage: {metric: stats}}}``."""
    buckets: dict[str, dict[str, dict[str, list[float]]]] = {layer: {} for layer in LAYERS}
    for sample in samples:
        layer, target = str(sample.get("layer", "")), str(sample.get("target", ""))
        if layer not in buckets or (layer, target) in exclude:
            continue
        stage_bucket = buckets[layer].setdefault(str(sample.get("stage") or "unknown"), {})
        raw_metrics = sample.get("metrics") or {}
        if not isinstance(raw_metrics, Mapping):
            continue
        for name, value in raw_metrics.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                stage_bucket.setdefault(str(name), []).append(float(value))
    return {
        layer: {
            stage: {name: stat_block(values) for name, values in metrics.items()}
            for stage, metrics in buckets[layer].items()
        }
        for layer in LAYERS
    }


def _normalize_pids(pids: Mapping[str, int] | Sequence[int] | None, prefix: str) -> dict[str, int]:
    if pids is None:
        return {}
    if isinstance(pids, Mapping):
        return {str(label): int(pid) for label, pid in pids.items()}
    return {f"{prefix}:{int(pid)}": int(pid) for pid in pids}
