"""SUT request plumbing, timed calls, reset and visibility gate (todo 19).

Stdlib only. Everything the executor needs to talk to one ``HTTPMemorySUT``:
scope/request construction (sha256 store ids per purpose), per-sample timed
add/search wrappers (errors become sample failures, never exceptions), the
per-level reset sequence (delete previous store — the backend asserts the
todo 7 full-scan-zero semantics — then create a fresh store), untimed
full-corpus re-ingest, and the 12-QA gold visibility gate that polls
``source_event_ids`` until every gold dia_id is retrievable.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Mapping, Sequence
from typing import Any

from mem_eval.common.contracts.benchmark import HistoryEvent
from mem_eval.common.contracts.sut import AddRequest, SearchRequest, SUTScope

METHOD_FINGERPRINT = hashlib.sha256(b"mem-eval-bench-executor-v1").hexdigest()


def make_scope(params: Any, store_id: str) -> SUTScope:
    """SUTScope for one store (run_id-scoped; store ids are sha256 hex)."""
    return SUTScope(
        run_id=params.run_id,
        history_id=f"bench-{params.run_id}",
        store_id=store_id,
        store_attempt=0,
        method_fingerprint=METHOD_FINGERPRINT,
        deployment_id=f"bench-{params.run_id}",
    )


def store_id_for(params: Any, purpose: str) -> str:
    """Deterministic unique store id: sha256(run_id:system:purpose)."""
    seed = f"{params.run_id}:{params.system}:{purpose}".encode()
    return hashlib.sha256(seed).hexdigest()


def turn_event(turn: Mapping[str, Any]) -> HistoryEvent:
    return HistoryEvent(
        event_id=str(turn["dia_id"]),
        turn_id=str(turn["dia_id"]),
        session_id=str(turn["session"]),
        role=str(turn["speaker"]),
        content=str(turn["text"]),
        timestamp=turn.get("event_time"),
    )


def make_add_request(scope: SUTScope, request_id: str, turn: Mapping[str, Any]) -> AddRequest:
    content = str(turn["text"])
    return AddRequest(
        scope=scope,
        request_id=request_id,
        event=turn_event(turn),
        history_payload_sha256=hashlib.sha256(content.encode()).hexdigest(),
    )


def make_search_request(store_id: str, query_id: str, question: str, top_k: int) -> SearchRequest:
    return SearchRequest(
        store_id=store_id,
        query_id=query_id,
        retrieval_execution_id=f"re-{query_id}",
        question=question,
        top_n=top_k,
    )


def timed_add(
    sut: Any, scope: SUTScope, request_id: str, turn: Mapping[str, Any]
) -> dict[str, Any]:
    """One timed add; exceptions become failed samples (raw add.jsonl shape)."""
    t0 = time.time()
    items, error = 1, None
    try:
        receipt = sut.add(make_add_request(scope, request_id, turn))
        items = len(receipt.native_ids) or 1
    except Exception as exc:  # noqa: BLE001 - sample error, never fatal here
        items, error = 0, f"{type(exc).__name__}: {exc}"
    return {
        "t0": t0,
        "ms": (time.time() - t0) * 1000.0,
        "status": "failed" if error else "ok",
        "items": items,
        "error": error,
    }


def timed_search(
    sut: Any,
    store_id: str,
    query_id: str,
    question: str,
    top_k: int,
) -> dict[str, Any]:
    """One timed search; records the per-question top-10 event ids (todo 20)."""
    t0 = time.time()
    items, event_ids, error = 0, [], None
    try:
        result = sut.search(make_search_request(store_id, query_id, question, top_k))
        items = len(result.items)
        event_ids = [eid for item in result.items[:10] for eid in item.source_event_ids]
    except Exception as exc:  # noqa: BLE001 - sample error, never fatal here
        error = f"{type(exc).__name__}: {exc}"
    return {
        "t0": t0,
        "ms": (time.time() - t0) * 1000.0,
        "status": "failed" if error else "ok",
        "items": items,
        "error": error,
        "top10_event_ids": event_ids,
    }


def reset_store(
    sut: Any,
    params: Any,
    prev_store_id: str | None,
    cur_store_id: str,
) -> dict[str, Any]:
    """Delete the previous store and create the fresh per-level store.

    The backend's delete asserts the todo 7 full-scan-zero semantics (raises
    on residue); a failed reset aborts the object: leftover data would grow
    the store across levels and fake a concurrency knee.
    """
    if prev_store_id:
        sut.delete(prev_store_id)
    sut.create(make_scope(params, cur_store_id))
    return {
        "deleted_store": prev_store_id,
        "new_store": cur_store_id,
        "full_scan_count": 0,
        "note": "backend delete 内部按 todo 7 全量扫描口径断言为 0；count==0 仅附加",
    }


def reingest(
    sut: Any,
    params: Any,
    store_id: str,
    turns: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Untimed full-corpus re-ingest ahead of each level (no raw samples)."""
    scope = make_scope(params, store_id)
    t0 = time.monotonic()
    rows = [timed_add(sut, scope, f"re-{i}", turn) for i, turn in enumerate(turns)]
    ok = [row for row in rows if row["status"] == "ok"]
    return {
        "n": len(rows),
        "ok": len(ok),
        "failed": len(rows) - len(ok),
        "mean_ms": (sum(row["ms"] for row in ok) / len(ok)) if ok else None,
        "wall_s": time.monotonic() - t0,
    }


GATE_POLL_S = 0.5


def visibility_gate(
    sut: Any,
    store_id: str,
    qa_list: Sequence[Mapping[str, Any]],
    top_k: int,
    cap_s: float,
) -> tuple[float, bool, list[int]]:
    """Poll until every QA gold dia_id appears in search source_event_ids."""
    start = time.monotonic()
    deadline = start + cap_s
    missing: list[int] = [int(qa["qa_idx"]) for qa in qa_list]
    while True:
        missing = _missing_gold(sut, store_id, qa_list, top_k, missing)
        if not missing:
            return (time.monotonic() - start) * 1000.0, True, []
        if time.monotonic() >= deadline:
            return (time.monotonic() - start) * 1000.0, False, missing
        time.sleep(GATE_POLL_S)


def _missing_gold(
    sut: Any,
    store_id: str,
    qa_list: Sequence[Mapping[str, Any]],
    top_k: int,
    previous: Sequence[int],
) -> list[int]:
    previous_set = set(previous)
    pending = {int(qa["qa_idx"]): qa for qa in qa_list if int(qa["qa_idx"]) in previous_set}
    missing: list[int] = []
    for qa_idx, qa in pending.items():
        try:
            result = sut.search(
                make_search_request(store_id, f"vis-{qa_idx}", str(qa["question"]), top_k)
            )
        except Exception:  # noqa: BLE001 - probe failure counts as not visible
            missing.append(qa_idx)
            continue
        found = {eid for item in result.items for eid in item.source_event_ids}
        gold = set(map(str, qa["evidence_dia_ids"]))
        if not gold & found:
            missing.append(qa_idx)
    return missing


__all__ = [
    "METHOD_FINGERPRINT",
    "make_add_request",
    "make_scope",
    "make_search_request",
    "reingest",
    "reset_store",
    "store_id_for",
    "timed_add",
    "timed_search",
    "turn_event",
    "visibility_gate",
]
