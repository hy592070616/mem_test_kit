"""Close-loop load executors for the perf-profile concurrency ladder."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from mem_eval.common.contracts.perf_results import PerfLevelResult, PerfSample
from mem_eval.metrics.perf_ladder import LevelSummaryOptions, summarize_level
from mem_eval.sut.perf_protocol import PerfSUT


@dataclass(frozen=True)
class VisibilitySpec:
    """Visibility-probe parameters (not part of the measured latency)."""

    timeout_s: float
    top_k: int = 10
    poll_interval_s: float = 0.05


@dataclass(frozen=True)
class SearchLevelSpec:
    """Parameters for one search concurrency level."""

    level: int
    questions: tuple[str, ...]
    seconds: float
    top_k: int
    sla_ms: float
    join_grace_s: float
    round_label: str = "r1"


@dataclass(frozen=True)
class AddLevelSpec:
    """Parameters for one write concurrency level."""

    level: int
    turns: tuple[Mapping[str, Any], ...]
    add_multiplier: int
    sla_ms: float
    join_grace_s: float
    round_label: str = "r1"


def current_rss_mb() -> float:
    """Return the current process RSS in MiB, or 0.0 when unavailable."""
    try:
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except (OSError, ValueError, IndexError):
        return 0.0
    return 0.0


def _error_text(exc: BaseException) -> tuple[str, str]:
    return type(exc).__name__, str(exc)[:500]


def _offset_ms(wall0_ns: int) -> float:
    return (time.perf_counter_ns() - wall0_ns) / 1_000_000.0


def run_visibility_probe(
    sut: PerfSUT,
    store: str,
    turn: Mapping[str, Any],
    spec: VisibilitySpec,
) -> dict[str, Any]:
    """Write one turn and poll until it becomes visible or the timeout expires."""
    needle = str(turn.get("text", "")).strip()[:40]
    started = time.perf_counter_ns()
    sut.add(store, turn)
    items: list[str] = []
    content_match = False
    visible = False
    deadline = time.monotonic() + spec.timeout_s
    while True:
        try:
            items = list(sut.search(store, needle or str(turn.get("dia_id", "")), spec.top_k))
        except Exception:  # noqa: BLE001 - probe retries are not measured samples
            items = []
        visible = bool(items)
        if visible:
            blob = " ".join(str(item) for item in items)
            content_match = bool(needle) and needle[:25] in blob
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(spec.poll_interval_s)
    elapsed_ms = (time.perf_counter_ns() - started) / 1_000_000.0
    return {
        "visible_after_ms": round(elapsed_ms, 3),
        "items": len(items),
        "visible": visible,
        "hit": content_match,
        "content_match": content_match,
    }


def run_search_level(
    sut: PerfSUT,
    store: str,
    spec: SearchLevelSpec,
) -> tuple[PerfLevelResult, list[PerfSample]]:
    """Run one close-loop search level and return the aggregate and raw samples."""
    if spec.level <= 0:
        raise ValueError("level must be positive")
    if not spec.questions:
        raise ValueError("questions must not be empty")
    wall0_ns = time.perf_counter_ns()
    deadline_ns = wall0_ns + int(spec.seconds * 1_000_000_000)
    samples: list[PerfSample] = []
    lock = threading.Lock()
    seq_box = {"next": 0}

    def worker(thread_index: int) -> None:
        index = thread_index
        while time.perf_counter_ns() < deadline_ns:
            question = spec.questions[index % len(spec.questions)]
            index += 1
            planned_offset = _offset_ms(wall0_ns)
            started_ns = time.perf_counter_ns()
            try:
                items = sut.search(store, question, spec.top_k)
                status = "ok"
                error_type = ""
                error = ""
                item_count = len(list(items or []))
            except Exception as exc:  # noqa: BLE001 - failures are raw samples
                status = "failed"
                error_type, error = _error_text(exc)
                item_count = 0
            finished_ns = time.perf_counter_ns()
            latency_ms = (finished_ns - started_ns) / 1_000_000.0
            with lock:
                seq = seq_box["next"]
                seq_box["next"] += 1
                samples.append(
                    PerfSample(
                        seq=seq,
                        thread=thread_index,
                        kind="search",
                        level=spec.level,
                        status=status,
                        latency_ms=latency_ms,
                        items=item_count,
                        error_type=error_type,
                        error=error,
                        planned_offset_ms=planned_offset,
                        started_offset_ms=(started_ns - wall0_ns) / 1_000_000.0,
                    )
                )

    threads = [
        threading.Thread(target=worker, args=(index,), daemon=True) for index in range(spec.level)
    ]
    for thread in threads:
        thread.start()
    join_timeout = spec.join_grace_s + spec.sla_ms / 1000.0
    for thread in threads:
        thread.join(timeout=join_timeout)
    stragglers = sum(1 for thread in threads if thread.is_alive())
    wall_s = (time.perf_counter_ns() - wall0_ns) / 1_000_000_000.0
    result = summarize_level(
        "search",
        spec.level,
        samples,
        LevelSummaryOptions(
            wall_s=wall_s,
            stragglers=stragglers,
            sla_ms=spec.sla_ms,
            round_label=spec.round_label,
        ),
    )
    return result, sorted(samples, key=lambda sample: sample.seq)


def run_add_level(
    sut: PerfSUT,
    store: str,
    spec: AddLevelSpec,
) -> tuple[PerfLevelResult, list[PerfSample]]:
    """Run one write concurrency level with exactly ``level * add_multiplier`` adds."""
    if spec.level <= 0:
        raise ValueError("level must be positive")
    if spec.add_multiplier <= 0:
        raise ValueError("add_multiplier must be positive")
    if not spec.turns:
        raise ValueError("turns must not be empty")
    total = spec.level * spec.add_multiplier
    wall0_ns = time.perf_counter_ns()
    samples: list[PerfSample] = []
    lock = threading.Lock()
    state = {"next_index": 0, "next_seq": 0}

    def claim() -> tuple[int, Mapping[str, Any]] | None:
        with lock:
            index = state["next_index"]
            if index >= total:
                return None
            state["next_index"] = index + 1
        return index, spec.turns[index % len(spec.turns)]

    def worker(thread_index: int) -> None:
        while True:
            claimed = claim()
            if claimed is None:
                return
            index, turn = claimed
            planned_offset = _offset_ms(wall0_ns)
            started_ns = time.perf_counter_ns()
            try:
                sut.add(store, turn)
                status = "ok"
                error_type = ""
                error = ""
            except Exception as exc:  # noqa: BLE001 - failures are raw samples
                status = "failed"
                error_type, error = _error_text(exc)
            finished_ns = time.perf_counter_ns()
            with lock:
                seq = state["next_seq"]
                state["next_seq"] += 1
                samples.append(
                    PerfSample(
                        seq=seq,
                        thread=thread_index,
                        kind="add",
                        level=spec.level,
                        status=status,
                        latency_ms=(finished_ns - started_ns) / 1_000_000.0,
                        items=1 if status == "ok" else 0,
                        error_type=error_type,
                        error=error,
                        planned_offset_ms=planned_offset,
                        started_offset_ms=(started_ns - wall0_ns) / 1_000_000.0,
                    )
                )
            _ = index

    threads = [
        threading.Thread(target=worker, args=(index,), daemon=True) for index in range(spec.level)
    ]
    for thread in threads:
        thread.start()
    join_timeout = spec.join_grace_s + spec.add_multiplier * spec.sla_ms / 1000.0
    for thread in threads:
        thread.join(timeout=join_timeout)
    stragglers = sum(1 for thread in threads if thread.is_alive())
    wall_s = (time.perf_counter_ns() - wall0_ns) / 1_000_000_000.0
    result = summarize_level(
        "add",
        spec.level,
        samples,
        LevelSummaryOptions(
            wall_s=wall_s,
            stragglers=stragglers,
            sla_ms=spec.sla_ms,
            round_label=spec.round_label,
        ),
    )
    return result, sorted(samples, key=lambda sample: sample.seq)


__all__ = [
    "AddLevelSpec",
    "SearchLevelSpec",
    "VisibilitySpec",
    "current_rss_mb",
    "run_add_level",
    "run_search_level",
    "run_visibility_probe",
]
