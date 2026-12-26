"""Numeric and reporting rules for the bench executor (todo 19).

Pure stdlib, no IO: percentile/latency statistics, level-entry assembly,
validity, knee attribution, ladder-stop rules, duration estimation and the
summary.csv long-form rows. The executor module owns timing and persistence;
keeping the rules here makes them unit-testable without any backend.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Any

from mem_eval_workbench.bench.gateway_capacity import GATEWAY_CAPACITY_BASELINE

SLA_MS = 60000.0
JOIN_GRACE_S = 10.0
RSS_LIMIT_MB = 12288.0
VALVE_FAIL_RATIO = 0.5
P999_MIN_N = 1000
DEFAULT_LEVELS = (1, 4, 8, 16, 32, 64)
DEFAULT_VISIBILITY_CAP_S = 15.0
# 全量默认预算 8h：第 26 项复跑实测 AM delete_space(PURGE) 约 93s@108、170s@268、
# 562s@428 docs（300s 客户端超时导致 level-64 前中止），6 次删除（118/148/188/268/428/748 docs）
# 按 400s/档均值重估 -> 4×(2006×0.83147+6×(60+400+15))=18072s(5.02h)，余量 ~10728s 覆盖
# 4 对象 warmup（实测约 264s/对象）与波动；旧值 14400s 在实测 PURGE 耗时下不足。
DEFAULT_BUDGET_S = 28800.0
GATEWAY_CAPACITY_RPS: dict[int, float] = {
    int(level): float(entry["throughput_rps"])
    for level, entry in GATEWAY_CAPACITY_BASELINE["levels"].items()
}
GATEWAY_SATURATION_RATIO = 0.85
COMPARABILITY_FIELDS = (
    "embedding",
    "llm",
    "rerank",
    "process_model",
    "async_index",
    "vector_store",
    "retrieval_api",
    "write_api",
)
SUMMARY_KEYS = (
    "system",
    "version",
    "run_id",
    "rounds",
    "round_label",
    "comparability",
    "corpus",
    "reset",
    "visibility",
    "write",
    "search",
    "concurrency",
    "overview",
    "ladder_stop",
    "rss_mb_peak",
    "warnings",
    "cleanup",
    "duration_estimate",
)


class BudgetExceeded(RuntimeError):
    """Raised before the ladder when the estimated duration busts the budget."""

    def __init__(self, message: str, *, summary: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.summary = summary


def pct(values: list[float], p: float) -> float | None:
    """Linear-interpolation percentile (empty input -> None)."""
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(s) - 1)
    if f == c:
        return s[f]
    return s[f] + (s[c] - s[f]) * (k - f)


def latency_block(ms_values: list[float]) -> dict[str, Any]:
    """n/mean/min/p50/p90/p95/p99/p999(n>=1000)/max/stdev latency block."""
    values = [v for v in ms_values if v is not None]
    n = len(values)
    block: dict[str, Any] = {
        "n": n,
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
    if not n:
        return block
    block.update(
        {
            "mean": statistics.fmean(values),
            "min": min(values),
            "p50": pct(values, 50),
            "p90": pct(values, 90),
            "p95": pct(values, 95),
            "p99": pct(values, 99),
            "p999": pct(values, 99.9) if n >= P999_MIN_N else None,
            "max": max(values),
            "stdev": statistics.stdev(values) if n > 1 else 0.0,
        }
    )
    return block


@dataclass(frozen=True)
class LevelOutcome:
    """Measured inputs for one concurrency level (driven by executor_levels)."""

    kind: str
    level: int
    samples: list[dict[str, Any]]
    wall_s: float
    stragglers: int
    sla_ms: float


@dataclass(frozen=True)
class EstimateInput:
    """Inputs of the todo 9 duration estimate (measured + configured)."""

    write_mean_ms: float | None
    turns: int
    levels: tuple[int, ...]
    objects: int
    search_seconds: float
    add_multiplier: int
    purge_s_per_level: float
    visibility_cap_s: float
    budget_s: float


def level_entry(outcome: LevelOutcome) -> dict[str, Any]:
    """One concurrency level entry; timeout samples stay in the latency stats."""
    ok = [s for s in outcome.samples if s["status"] == "ok"]
    failed = [s for s in outcome.samples if s["status"] != "ok"]
    timeouts = [s for s in ok if s["ms"] > outcome.sla_ms]
    lat = latency_block([s["ms"] for s in ok])
    empty = sum(1 for s in ok if not s["items"])
    entry: dict[str, Any] = {
        "kind": outcome.kind,
        "level": outcome.level,
        "wall_s": outcome.wall_s,
        "requests": len(outcome.samples),
        "ok": len(ok),
        "failed": len(failed),
        "failed_timeout": len(timeouts),
        "stragglers": outcome.stragglers,
        "sample_count": len(ok),
        "latency": lat,
        "p999_reliable": lat["n"] >= P999_MIN_N,
        "sla_ms": outcome.sla_ms,
        "throughput": (len(ok) / outcome.wall_s) if outcome.wall_s > 0 else 0.0,
    }
    if outcome.kind == "search":
        entry["qps"] = entry["throughput"]
        entry["empty_rate"] = (empty / len(ok)) if ok else 1.0
        entry["empty_count"] = empty
        entry["items_p50"] = pct([s["items"] for s in ok], 50) if ok else None
    else:
        entry["tps"] = entry["throughput"]
    entry["errors"] = [s["error"] for s in failed[:5]]
    entry["invalid"] = not valid(entry)
    return entry


def valid(entry: dict[str, Any]) -> bool:
    """A level is valid with no stragglers, no empty search results and ok>0."""
    return entry["stragglers"] == 0 and entry.get("empty_rate", 0) == 0 and entry["ok"] > 0


def fail_ratio(entry: dict[str, Any]) -> float:
    denom = max(entry["requests"], 1)
    return (entry["failed"] + entry["failed_timeout"]) / denom


def update_fail_streaks(streaks: dict[str, int], entries: dict[str, dict[str, Any]]) -> None:
    """Per kind: +1 while fail ratio > 50%, reset otherwise."""
    for kind, entry in entries.items():
        if entry is None:
            continue
        if fail_ratio(entry) > VALVE_FAIL_RATIO:
            streaks[kind] = streaks.get(kind, 0) + 1
        else:
            streaks[kind] = 0


def ladder_stop_reason(rss_mb: float, streaks: dict[str, int]) -> str | None:
    """Ladder-stop rules: RSS over limit or two consecutive levels over 50% failed."""
    if rss_mb > RSS_LIMIT_MB:
        return f"进程 RSS {rss_mb:.0f} MB > {RSS_LIMIT_MB:.0f} MB"
    for kind in ("search", "add"):
        if streaks.get(kind, 0) >= 2:
            return f"连续两档失败率>50%（{kind}）"
    return None


def capacity_for_level(level: int) -> float:
    """Linear interpolation of the todo 11 gateway capacity baseline (rps)."""
    keys = sorted(GATEWAY_CAPACITY_RPS)
    if level <= keys[0]:
        return GATEWAY_CAPACITY_RPS[keys[0]]
    if level >= keys[-1]:
        return GATEWAY_CAPACITY_RPS[keys[-1]]
    for low, high in zip(keys, keys[1:], strict=False):
        if low <= level <= high:
            frac = (level - low) / (high - low)
            base = GATEWAY_CAPACITY_RPS[low]
            return base + frac * (GATEWAY_CAPACITY_RPS[high] - base)
    return GATEWAY_CAPACITY_RPS[keys[-1]]


def gateway_saturated(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    level: int,
    wall_s: float,
) -> bool:
    """True when the window's embed rps reaches the gateway capacity for this level."""
    if not before or not after or wall_s <= 0:
        return False
    delta = (after.get("embed_calls") or 0) - (before.get("embed_calls") or 0)
    if delta <= 0:
        return False
    return (delta / wall_s) >= GATEWAY_SATURATION_RATIO * capacity_for_level(level)


def knee_of(series: list[dict[str, Any]]) -> dict[str, Any]:
    """Saturation/peak/cliff over ascending concurrency; unattributable levels."""
    if not series:
        return {
            "saturation_level": None,
            "peak_level": None,
            "cliff_level": None,
            "unattributable_levels": [],
            "note": "no levels",
        }
    thr = [(e["level"], e["throughput"]) for e in series]
    sat = None
    for i in range(1, len(thr)):
        prev, cur = thr[i - 1][1], thr[i][1]
        if prev > 0 and (cur - prev) / prev < 0.05:
            sat = thr[i][0]
            break
    peak_lvl, peak_val = max(thr, key=lambda x: x[1])
    peak_idx = next(i for i, x in enumerate(thr) if x[0] == peak_lvl)
    cliff = None
    for lvl, val in thr[peak_idx + 1 :]:
        entry = next(e for e in series if e["level"] == lvl)
        fails = entry["failed"] + entry["failed_timeout"]
        if fails > 0 or (peak_val > 0 and val < 0.8 * peak_val):
            cliff = lvl
            break
    unattributable = [e["level"] for e in series if e.get("gateway_saturated")]
    return {
        "saturation_level": sat,
        "saturation_rule": "first level whose throughput gain over previous level < 5%",
        "peak_level": peak_lvl,
        "peak_throughput": peak_val,
        "cliff_level": cliff,
        "cliff_rule": "first level after peak with failures>0 or throughput < 80% of peak",
        "unattributable_levels": unattributable,
        "unattributable_rule": (
            "levels whose window reached gateway capacity are not attributable to the system"
        ),
        "levels": [e["level"] for e in series],
    }


def build_duration_estimate(data: EstimateInput) -> dict[str, Any]:
    """Estimate total run time from measured per-turn write latency (todo 9 shape)."""
    per_turn_s = (data.write_mean_ms or 0.0) / 1000.0
    sequential_write_s = per_turn_s * data.turns
    reingest_s = per_turn_s * data.turns
    add_ladder_s = [per_turn_s * lvl * data.add_multiplier for lvl in data.levels]
    per_level_extra = [
        data.search_seconds + data.purge_s_per_level + data.visibility_cap_s for _ in data.levels
    ]
    ladder_total = sum(add_ladder_s) + sum(per_level_extra) + reingest_s * len(data.levels)
    estimate_s = data.objects * (sequential_write_s + ladder_total)
    return {
        "write_mean_ms": data.write_mean_ms,
        "turns": data.turns,
        "levels": list(data.levels),
        "objects": data.objects,
        "sequential_write_s": sequential_write_s,
        "reingest_s_per_level": reingest_s,
        "purge_s_per_level": data.purge_s_per_level,
        "search_s_per_level": data.search_seconds,
        "add_ladder_s_per_level": add_ladder_s,
        "visibility_cap_s_per_level": data.visibility_cap_s,
        "estimated_total_s": estimate_s,
        "budget_s": data.budget_s,
        "within_budget": estimate_s <= data.budget_s,
    }


def comparability_from(
    info: dict[str, Any],
    *,
    arm_rerank: str,
    arm_async: str,
) -> dict[str, Any]:
    """8-field comparability object (reference shape; unknown when unreported)."""
    fields = {key: info.get(key, "unknown") for key in COMPARABILITY_FIELDS}
    fields["rerank"] = arm_rerank == "rerank_on"
    fields["async_index"] = arm_async == "async_add"
    return fields


def sequential_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Latency block for sequential add/search rows plus failure/empty counts."""
    ok = [r for r in rows if r["status"] == "ok"]
    block = latency_block([r["ms"] for r in ok])
    empty = sum(1 for r in ok if not r["items"])
    block["empty_rate"] = (empty / len(ok)) if ok else 1.0
    block["failed"] = len(rows) - len(ok)
    return block


def write_bimodal(write_stats: dict[str, Any]) -> bool:
    """Second cluster >= 2.5x the median on >= 20 samples."""
    vals = write_stats.get("n", 0)
    if not isinstance(vals, int) or vals < 20:
        return False
    med = write_stats.get("p50")
    hi = write_stats.get("p90")
    if med is None or hi is None or med <= 0:
        return False
    return hi > 2.5 * med


def summary_csv_rows(
    system: str,
    summary: dict[str, Any],
    resource_rows: list[tuple[str, str, int, str, float | int]],
) -> list[list[Any]]:
    """Long-form rows (system, stage, level, metric, value) for summary.csv."""
    rows: list[list[Any]] = [["system", "stage", "level", "metric", "value"]]
    for stage, entries in (
        ("search_ladder", _entries_of(summary, "search")),
        ("add_ladder", _entries_of(summary, "add")),
    ):
        for entry in entries:
            for key in (
                "requests",
                "ok",
                "failed",
                "failed_timeout",
                "stragglers",
                "sample_count",
                "throughput",
                "qps",
                "tps",
                "empty_rate",
                "wall_s",
                "visibility_ms",
            ):
                if key in entry and entry[key] is not None:
                    rows.append([system, stage, entry["level"], key, entry[key]])
            reset = entry.get("reset") or {}
            if reset.get("full_scan_count") is not None:
                rows.append(
                    [
                        system,
                        stage,
                        entry["level"],
                        "reset_full_scan_count",
                        reset["full_scan_count"],
                    ]
                )
            for key, val in (entry.get("latency") or {}).items():
                if val is not None:
                    rows.append([system, stage, entry["level"], f"latency_{key}", val])
    for key, source in (
        ("write_p50", (summary.get("write") or {}).get("p50")),
        ("write_p95", (summary.get("write") or {}).get("p95")),
        ("write_mean", (summary.get("write") or {}).get("mean")),
        ("write_n", (summary.get("write") or {}).get("n")),
        ("search_p50", (summary.get("search") or {}).get("p50")),
        ("search_p95", (summary.get("search") or {}).get("p95")),
        ("search_n", (summary.get("search") or {}).get("n")),
        ("search_empty_rate", (summary.get("search") or {}).get("empty_rate")),
    ):
        if source is not None:
            rows.append([system, "single", 1, key, source])
    _append_effect_rows(rows, system, summary.get("effect"))
    rows.extend(list(row) for row in resource_rows)
    return rows


def _append_effect_rows(
    rows: list[list[Any]],
    system: str,
    effect: Any,
    prefix: str = "",
) -> None:
    """Flatten the effect block into (system, effect, 1, metric, value) rows."""
    if not isinstance(effect, dict):
        return
    for key, value in effect.items():
        name = f"{prefix}{key}"
        if isinstance(value, bool):
            rows.append([system, "effect", 1, name, int(value)])
        elif isinstance(value, (int, float)):
            rows.append([system, "effect", 1, name, value])
        elif isinstance(value, dict):
            _append_effect_rows(rows, system, value, prefix=f"{name}_")


def _entries_of(summary: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [e for e in summary.get("concurrency", []) if e.get("kind") == kind]


__all__ = [
    "BudgetExceeded",
    "DEFAULT_BUDGET_S",
    "DEFAULT_LEVELS",
    "DEFAULT_VISIBILITY_CAP_S",
    "EstimateInput",
    "JOIN_GRACE_S",
    "LevelOutcome",
    "P999_MIN_N",
    "RSS_LIMIT_MB",
    "SLA_MS",
    "VALVE_FAIL_RATIO",
    "build_duration_estimate",
    "comparability_from",
    "fail_ratio",
    "gateway_saturated",
    "knee_of",
    "ladder_stop_reason",
    "latency_block",
    "level_entry",
    "pct",
    "sequential_stats",
    "summary_csv_rows",
    "update_fail_streaks",
    "valid",
    "write_bimodal",
]
