"""Concurrency level drivers for the bench executor (todo 19).

Stdlib only. ``run_search_level`` spins ``level`` threads that loop the 12 QA
questions against the deadline (``search_seconds``); ``run_add_level`` drains
``level x add_multiplier`` add requests over ``level`` workers. Both honour
the JOIN_GRACE_S + SLA join budget, count stragglers, and let the caller
assemble the level entry (``executor_stats.level_entry``). Worker identity
rides the add ``request_id`` as ``w<idx>:`` when the ``per_worker_user`` arm
is active — the todo 13 AM backend derives per-worker users from that tag.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any

from mem_eval_workbench.bench.executor_stats import JOIN_GRACE_S, LevelOutcome, level_entry
from mem_eval_workbench.bench.executor_sut import make_scope, timed_add, timed_search


def run_search_level(
    sut: Any,
    params: Any,
    store_id: str,
    level: int,
    questions: Sequence[str],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Closed-loop search at one concurrency level until the deadline."""
    deadline = time.monotonic() + params.search_seconds
    samples: list[dict[str, Any]] = []
    lock = threading.Lock()
    seq = [0]

    def worker(idx: int) -> None:
        local: list[dict[str, Any]] = []
        i = idx
        while time.monotonic() < deadline:
            question = questions[i % len(questions)]
            i += 1
            with lock:
                seq[0] += 1
                query_id = f"s-l{level}-q{seq[0]}"
            local.append(timed_search(sut, store_id, query_id, question, params.top_k))
        with lock:
            samples.extend(local)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(level)]
    wall0 = time.time()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(JOIN_GRACE_S + params.search_seconds + params.sla_ms / 1000.0)
    stragglers = sum(1 for thread in threads if thread.is_alive())
    outcome = LevelOutcome(
        kind="search",
        level=level,
        samples=samples,
        wall_s=time.time() - wall0,
        stragglers=stragglers,
        sla_ms=params.sla_ms,
    )
    return level_entry(outcome), samples


def run_add_level(
    sut: Any,
    params: Any,
    store_id: str,
    level: int,
    turns: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Drain ``level x add_multiplier`` requests over ``level`` workers."""
    total = level * params.add_multiplier
    counter = [0]
    samples: list[dict[str, Any]] = []
    lock = threading.Lock()
    scope = make_scope(params, store_id)

    def worker(widx: int) -> None:
        local: list[dict[str, Any]] = []
        tag = f"w{widx}:" if params.arm_user == "per_worker_user" else ""
        while True:
            with lock:
                idx = counter[0]
                if idx >= total:
                    break
                counter[0] += 1
            turn = turns[idx % len(turns)]
            request_id = f"{tag}add-l{level}-{idx}"
            local.append(timed_add(sut, scope, request_id, turn))
        with lock:
            samples.extend(local)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(level)]
    wall0 = time.time()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(JOIN_GRACE_S + params.sla_ms / 1000.0 * 3)
    stragglers = sum(1 for thread in threads if thread.is_alive())
    outcome = LevelOutcome(
        kind="add",
        level=level,
        samples=samples,
        wall_s=time.time() - wall0,
        stragglers=stragglers,
        sla_ms=params.sla_ms,
    )
    return level_entry(outcome), samples


__all__ = ["run_add_level", "run_search_level"]
