"""Shared value types and small helpers for the perf-profile runner."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mem_eval.common.contracts.perf import PerfLoadProfile
from mem_eval.common.contracts.perf_results import PerfLevelResult
from mem_eval.metrics.perf_ladder import compute_knee
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.perf_store import PerfRunStore
from mem_eval.sut.perf_protocol import PerfSUT


class PerfRunError(RuntimeError):
    """Raised when a perf run cannot complete its protocol."""


class PerfPreflightError(PerfRunError):
    """Raised when a SUT or environment fails perf fairness checks."""


@dataclass(frozen=True)
class PerfRunContext:
    """Perf root, persisted stores, and caller-supplied environment snapshot."""

    perf_root: Path
    store: PerfRunStore
    artifacts: ArtifactStore
    environment: Mapping[str, Any]


def iso_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def artifact_dict(ref: Any) -> dict[str, Any]:
    return {
        "path": ref.path,
        "sha256": ref.sha256,
        "size": ref.size,
        "media_type": ref.media_type,
    }


def jsonl_bytes(rows: Sequence[Mapping[str, Any]]) -> bytes:
    return b"".join(
        (json.dumps(dict(row), ensure_ascii=False) + "\n").encode("utf-8") for row in rows
    )


def timed_add(sut: PerfSUT, store: str, turn: Mapping[str, Any]) -> dict[str, Any]:
    started = time.perf_counter_ns()
    try:
        sut.add(store, turn)
        status = "ok"
        error_type = ""
        error = ""
    except Exception as exc:  # noqa: BLE001 - raw sample retains failure
        status = "failed"
        error_type = type(exc).__name__
        error = str(exc)[:500]
    latency_ms = (time.perf_counter_ns() - started) / 1_000_000.0
    return {
        "dia_id": str(turn.get("dia_id", "")),
        "status": status,
        "latency_ms": latency_ms,
        "items": 1 if status == "ok" else 0,
        "error_type": error_type,
        "error": error,
    }


def timed_search(
    sut: PerfSUT,
    store: str,
    question: str,
    top_k: int,
) -> dict[str, Any]:
    started = time.perf_counter_ns()
    try:
        items = list(sut.search(store, question, top_k) or [])
        status = "ok"
        error_type = ""
        error = ""
    except Exception as exc:  # noqa: BLE001 - raw sample retains failure
        items = []
        status = "failed"
        error_type = type(exc).__name__
        error = str(exc)[:500]
    latency_ms = (time.perf_counter_ns() - started) / 1_000_000.0
    return {
        "status": status,
        "latency_ms": latency_ms,
        "items": len(items) if status == "ok" else 0,
        "error_type": error_type,
        "error": error,
    }


def series_rows(levels: Sequence[PerfLevelResult], kind: str) -> list[dict[str, Any]]:
    rows = [
        {
            "level": entry.level,
            "throughput": entry.throughput,
            "latency": dict(entry.latency),
            "failed": entry.failed,
            "failed_timeout": entry.failed_timeout,
            "stragglers": entry.stragglers,
            "empty_rate": entry.empty_rate,
            "requests": entry.requests,
            "invalid": entry.invalid,
            "invalid_reasons": list(entry.invalid_reasons),
        }
        for entry in levels
        if entry.kind == kind
    ]
    return sorted(rows, key=lambda row: row["level"])


def knee_bundle(levels: Sequence[PerfLevelResult]) -> dict[str, Any]:
    return {
        "search": compute_knee([entry for entry in levels if entry.kind == "search"]),
        "add": compute_knee([entry for entry in levels if entry.kind == "add"]),
    }


def evaluate_valve(
    load: PerfLoadProfile,
    rss_mb: float,
    consecutive: Mapping[str, int],
    search_result: PerfLevelResult,
    add_result: PerfLevelResult,
) -> str | None:
    if rss_mb > load.rss_limit_mb:
        return f"RSS {rss_mb:.1f} MB > {load.rss_limit_mb} MB"
    if search_result.stragglers > 0 or add_result.stragglers > 0:
        return "stragglers>0"
    if consecutive.get("search", 0) >= 2:
        return f"连续两档失败率>{load.valve_fail_ratio}（search）"
    if consecutive.get("add", 0) >= 2:
        return f"连续两档失败率>{load.valve_fail_ratio}（add）"
    return None


def cleanup_round(sut: PerfSUT, round_label: str) -> dict[str, Any]:
    stores: list[dict[str, Any]] = []
    errors: list[str] = []
    for store in ("corpus", "add", "warmup"):
        before = -1
        after = -1
        error = ""
        try:
            result = sut.reset(store)
            if isinstance(result, Mapping):
                before = int(result.get("count_before", -1))
                after = int(result.get("count_after", -1))
            else:
                error = "reset returned no counts"
        except Exception as exc:  # noqa: BLE001 - cleanup evidence records failure
            error = f"{type(exc).__name__}: {exc}"
            errors.append(f"{store}: {error}")
        stores.append(
            {
                "round_label": round_label,
                "store": store,
                "count_before": before,
                "count_after": after,
                "error": error,
            }
        )
    return {"stores": stores, "errors": errors}


__all__ = [
    "PerfPreflightError",
    "PerfRunContext",
    "PerfRunError",
    "artifact_dict",
    "cleanup_round",
    "evaluate_valve",
    "iso_now",
    "jsonl_bytes",
    "knee_bundle",
    "series_rows",
    "timed_add",
    "timed_search",
]
