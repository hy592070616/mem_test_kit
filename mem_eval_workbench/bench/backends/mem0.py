"""Mem0 backend exposing MemorySUT over the mem-eval-sut-v1 HTTP service.

Launched as a subprocess with the mem0 venv interpreter and the worktree on
PYTHONPATH::

    /opt/bench/mem0/venv/bin/python -m mem_eval_workbench.bench.backends.mem0 \
        --port 18231 --gateway-url http://127.0.0.1:8101/v1 \
        --collection <bench_collection> --run-dir <dir>

- A bounded pool of ``Memory.from_config`` clients (capacity
  ``CLIENT_POOL_CAPACITY``) is shared by all handler threads. Each request
  leases one client exclusively and returns it in ``finally``; every client
  targets the same Qdrant collection and the same ``user_id``, so concurrent
  add/search run in parallel on one store with no global operation lock. The
  pool grows lazily up to its cap, reuses clients across the short-lived
  (HTTP/1.0) handler threads and closes all of them on ``close`` — one client
  per request thread used to leak FDs until EMFILE.
- Qdrant at 127.0.0.1:6333 with a bench-dedicated collection. The legacy
  ``bench_mem0`` collection owned by the /opt/bench stack is rejected by a
  config assertion so the two stacks can never be confused.
- Embeddings go to the shared bench gateway (bge-m3, 1024 dims). The llm
  provider points at the same gateway but is never called: ``add`` uses
  ``infer=False`` (the raw message is stored, no extraction) and search is
  plain hybrid retrieval with no rerank.
- Provenance: ``dia_id`` rides in the add metadata payload and is restored
  from ``row["metadata"]["dia_id"]`` on search. Full rows are consumed —
  native id + memory + metadata — never memory text alone; a row whose
  dia_id cannot be restored is a hard error, not a silent degradation.
- ``delete`` = ``delete_all(user_id=...)`` followed by a zero-count
  assertion via ``get_all``. mem0 2.2.1 has no embedding or retrieval
  result cache (todo 6), so there is no cache switch to flip.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from mem_eval.common.contracts.benchmark import HistoryEvent
from mem_eval.common.contracts.sut import (
    AddRequest,
    BuildState,
    EvidenceItem,
    IngestReceipt,
    ProvenanceStatus,
    SearchRequest,
    SearchResult,
    StoreStatus,
    SUTScope,
)
from mem_eval.common.contracts.sut_observation import SUTObservation
from mem_eval.sut.http_service import make_server

os.environ.setdefault("MEM0_TELEMETRY", "false")

logger = logging.getLogger(__name__)

QDRANT_HOST = "127.0.0.1"
QDRANT_PORT = 6333
EMBED_DIM = 1024
DEFAULT_COLLECTION = "bench_mem0_sut"
DEFAULT_USER_ID = "bench_mem0_sut"
"""Collection names owned by the /opt/bench mem0 stack; bench runs must never
write into them (the legacy qdrant volume is not ours to touch)."""
FORBIDDEN_COLLECTIONS = frozenset({"bench_mem0"})
_RESET_RESIDUE_ENV = "MEM0_BENCH_INJECT_RESET_RESIDUE"
GET_ALL_TOP_K = 10000
# Benchmark max concurrency is 64; 96 clients leaves headroom while staying
# far below the service nofile limit (~2 FDs per mem0 client).
CLIENT_POOL_CAPACITY = 96


def validate_collection_name(name: str) -> None:
    """Reject collection names that would collide with the /opt/bench stack."""
    if not name or not name.strip():
        raise ValueError("mem0 backend requires a non-empty bench collection name")
    if name in FORBIDDEN_COLLECTIONS:
        raise ValueError(
            f"collection {name!r} is reserved by the /opt/bench mem0 stack; "
            "bench runs must use a bench-dedicated collection name"
        )


def build_config(
    *,
    collection: str,
    gateway_url: str,
    history_db_path: str | None = None,
) -> dict[str, Any]:
    """Build the mem0 MemoryConfig dict for one bench run.

    Pure function: no mem0 import, so it runs in the kit venv unit tests.
    """
    validate_collection_name(collection)
    config: dict[str, Any] = {
        "vector_store": {
            "provider": "qdrant",
            "config": {
                "host": QDRANT_HOST,
                "port": QDRANT_PORT,
                "collection_name": collection,
                "embedding_model_dims": EMBED_DIM,
                "on_disk": True,
            },
        },
        "embedder": {
            "provider": "openai",
            # No embedding_dims here: mem0 would forward OpenAI's `dimensions`
            # parameter, which bge-m3 on the gateway does not implement.
            "config": {
                "model": "bge-m3",
                "api_key": "sk-bench",
                "openai_base_url": gateway_url,
            },
        },
        # Required by the MemoryConfig schema but never invoked: add(infer=False)
        # and search make no LLM call.
        "llm": {
            "provider": "openai",
            "config": {
                "model": "stub",
                "api_key": "sk-bench",
                "openai_base_url": gateway_url,
            },
        },
    }
    if history_db_path:
        config["history_db_path"] = history_db_path
    return config


def event_metadata(event: HistoryEvent) -> dict[str, str]:
    """Map a protocol event to the mem0 add-metadata payload.

    ``dia_id`` is the provenance key restored on search; ``session_id`` and
    ``turn_id`` feed ``source_session_ids``. Keys colliding with mem0's own
    payload keys (data/hash/role/user_id/run_id/...) are never emitted.
    """
    raw = {
        "dia_id": event.event_id,
        "session_id": event.session_id,
        "turn_id": event.turn_id,
        "event_time": event.timestamp,
    }
    return {key: value for key, value in raw.items() if value is not None}


def rows_from_response(response: Any) -> list[Mapping[str, Any]]:
    """Normalize a mem0 add/search/get_all response to a row list.

    mem0 2.2.1 wraps rows in ``{"results": [...]}``; older call sites also
    returned a bare list. Both shapes are accepted, anything else is an error.
    """
    rows = response.get("results", ()) if isinstance(response, Mapping) else response
    if isinstance(rows, (str, bytes)) or not isinstance(rows, Sequence):
        raise RuntimeError(f"unexpected mem0 row container: {type(rows).__name__}")
    typed: list[Mapping[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise RuntimeError(f"unexpected mem0 row type: {type(row).__name__}")
        typed.append(row)
    return typed


def row_to_evidence(row: Mapping[str, Any]) -> EvidenceItem:
    """Map a raw mem0 search row to an EvidenceItem with dia_id provenance.

    The full row is consumed: native id, memory content, score and the
    ``metadata["dia_id"]`` mapping. A row whose metadata cannot restore the
    dia_id is a contract violation — refusing text-only fallbacks is what
    keeps ``source_event_ids`` trustworthy.
    """
    try:
        native_id = str(row["id"])
        content = str(row["memory"])
    except KeyError as error:
        raise RuntimeError(f"mem0 row missing field {error}") from error
    metadata = row.get("metadata")
    if not isinstance(metadata, Mapping):
        raise RuntimeError(f"mem0 row {native_id} has no metadata mapping; dia_id unrestorable")
    dia_id = metadata.get("dia_id")
    if not isinstance(dia_id, str) or not dia_id:
        raise RuntimeError(
            f"mem0 row {native_id} lost metadata.dia_id; refusing text-only fallback"
        )
    session_id = metadata.get("session_id")
    source_sessions = (str(session_id),) if isinstance(session_id, str) and session_id else ()
    score = row.get("score")
    return EvidenceItem(
        native_id=native_id,
        content=content,
        score=None if score is None else float(score),
        source_event_ids=(dia_id,),
        source_session_ids=source_sessions,
        provenance_status=ProvenanceStatus.SUPPORTED,
    )


def _close_client(client: Any) -> None:
    try:
        client.close()
    except Exception:
        logger.warning("mem0 client close failed for %r", client, exc_info=True)


class _ClientPool:
    """Bounded pool of Memory clients: each request leases one exclusively."""

    def __init__(self, factory: Callable[[], Any], capacity: int) -> None:
        if capacity < 1:
            raise ValueError("mem0 client pool capacity must be positive")
        self._factory = factory
        self._capacity = capacity
        self._idle: list[Any] = []
        self._created = 0
        self._closed = False
        self._cond = threading.Condition()

    @contextmanager
    def lease(self) -> Iterator[Any]:
        client = self._borrow()
        try:
            yield client
        finally:
            self._release(client)

    def _borrow(self) -> Any:
        with self._cond:
            while True:
                if self._closed:
                    raise RuntimeError("mem0 client pool is closed")
                if self._idle:
                    return self._idle.pop()
                if self._created < self._capacity:
                    self._created += 1
                    break
                self._cond.wait()
        try:
            client = self._factory()
        except BaseException:
            with self._cond:
                self._created -= 1
                self._cond.notify()
            raise
        with self._cond:
            closed = self._closed
            if closed:
                self._created -= 1
        if closed:
            _close_client(client)
            raise RuntimeError("mem0 client pool is closed")
        return client

    def _release(self, client: Any) -> None:
        with self._cond:
            if self._closed:
                self._created -= 1
                close_now = True
            else:
                self._idle.append(client)
                self._cond.notify()
                close_now = False
        if close_now:
            _close_client(client)

    def close(self) -> None:
        with self._cond:
            self._closed = True
            idle, self._idle = self._idle, []
            self._created -= len(idle)
            self._cond.notify_all()
        for client in idle:
            _close_client(client)


@dataclass
class _StoreState:
    """Bookkeeping for one protocol store id (aliases the physical store)."""

    store_id: str
    input_closed: bool = False
    accepted_events: int = 0
    completed_operations: int = 0
    mutation_revision: int = 0
    build_state: BuildState = BuildState.RUNNING


class Mem0SUTBackend:
    """MemorySUT over one mem0 collection + user_id, hosted by make_server."""

    def __init__(
        self,
        *,
        collection: str,
        gateway_url: str,
        user_id: str = DEFAULT_USER_ID,
        history_db_path: str | None = None,
    ) -> None:
        self._config = build_config(
            collection=collection,
            gateway_url=gateway_url,
            history_db_path=history_db_path,
        )
        self._collection = collection
        self._gateway_url = gateway_url
        self._user_id = user_id
        self._history_db_path = history_db_path
        self._pool = _ClientPool(self._create_client, CLIENT_POOL_CAPACITY)
        self._stores: dict[str, _StoreState] = {}
        self._state_lock = threading.Lock()
        with self._pool.lease():  # warm one client: create collection + history schema
            pass

    def _create_client(self) -> Any:
        from mem0 import Memory  # lazy: the module must import in the kit venv too

        return Memory.from_config(self._config)

    def _locked_store(self, store_id: str) -> _StoreState:
        """Fetch store state; caller must hold ``_state_lock``."""
        state = self._stores.get(store_id)
        if state is None:
            raise ValueError(f"unknown store {store_id}")
        return state

    def _store(self, store_id: str) -> _StoreState:
        with self._state_lock:
            return self._locked_store(store_id)

    def _status_snapshot(self, state: _StoreState) -> StoreStatus:
        return StoreStatus(
            store_id=state.store_id,
            input_closed=state.input_closed,
            accepted_events=state.accepted_events,
            completed_operations=state.completed_operations,
            pending_tasks=0,
            running_tasks=0,
            failed_tasks=0,
            build_state=state.build_state,
            completion_semantics=(
                "synchronous: add(infer=False) returns after the qdrant insert is "
                "acknowledged; seal is a bookkeeping transition"
            ),
            degraded=False,
            observation_complete=True,
            observation_watermark=0,
        )

    # --- MemorySUT protocol -------------------------------------------------

    def create(self, scope: SUTScope) -> StoreStatus:
        with self._state_lock:
            state = self._stores[scope.store_id] = _StoreState(store_id=scope.store_id)
            return self._status_snapshot(state)

    def describe(self) -> Mapping[str, Any]:
        import mem0  # lazy: the module must import in the kit venv too

        version = str(getattr(mem0, "__version__", "unknown"))
        return {
            "name": "mem0",
            "version": version,
            "backend": (
                f"mem0ai {version} + qdrant ({QDRANT_HOST}:{QDRANT_PORT}, "
                f"collection {self._collection})"
            ),
            "embedding": f"openai-compatible bge-m3 @ {self._gateway_url} (dim {EMBED_DIM})",
            "llm": "none: add(infer=False) and search make no LLM call",
            "rerank": False,
            "process_model": (
                f"bounded pool of Memory.from_config clients (cap {CLIENT_POOL_CAPACITY}), "
                "one client leased per request, "
                f"same collection and user_id={self._user_id}, no global operation lock"
            ),
            "async_index": False,
            "vector_store": (
                f"qdrant @ {QDRANT_HOST}:{QDRANT_PORT}, collection {self._collection}, "
                f"on_disk, dim {EMBED_DIM}"
            ),
            "retrieval_api": "Memory.search(query, top_k=k, filters={'user_id': ...})",
            "write_api": "Memory.add(messages, user_id=..., metadata={dia_id...}, infer=False)",
            "reset_api": "Memory.delete_all(user_id=...) + get_all zero assertion",
            "count_api": "len(get_all(filters=..., top_k=10000)['results'])",
            "user_id": self._user_id,
            "collection": self._collection,
            "history_db_path": self._history_db_path or "default ~/.mem0/history.db",
            "cache": "mem0 2.2.1 has no embedding or retrieval result cache (todo 6)",
        }

    def add(self, request: AddRequest) -> IngestReceipt:
        state = self._store(request.scope.store_id)
        # mem0 silently drops role="system" messages on the infer=False path;
        # the protocol event content must always land in the store.
        role = request.event.role if request.event.role != "system" else "user"
        with self._pool.lease() as client:
            response = client.add(
                [{"role": role, "content": request.event.content}],
                user_id=self._user_id,
                metadata=event_metadata(request.event),
                infer=False,
            )
        native_ids = tuple(str(row["id"]) for row in rows_from_response(response))
        if len(native_ids) != 1:
            raise RuntimeError(
                f"mem0 add(infer=False) returned {len(native_ids)} rows for one message"
            )
        with self._state_lock:
            state.accepted_events += 1
            state.completed_operations += 1
            state.mutation_revision += 1
            operation_id = f"mem0-add-{state.completed_operations}"
        return IngestReceipt(
            request_id=request.request_id,
            event_id=request.event.event_id,
            payload_sha256=request.history_payload_sha256,
            accepted=True,
            operation_id=operation_id,
            state="accepted",
            native_ids=native_ids,
        )

    def seal(self, store_id: str) -> StoreStatus:
        with self._state_lock:
            state = self._locked_store(store_id)
            state.input_closed = True
            state.build_state = BuildState.COMPLETED
            return self._status_snapshot(state)

    def status(self, store_id: str) -> StoreStatus:
        with self._state_lock:
            return self._status_snapshot(self._locked_store(store_id))

    def search(self, request: SearchRequest) -> SearchResult:
        started = time.perf_counter()
        with self._pool.lease() as client:
            response = client.search(
                request.question,
                top_k=request.top_n,
                filters={"user_id": self._user_id},
            )
        rows = rows_from_response(response)
        items = tuple(row_to_evidence(row) for row in rows[: request.top_n])
        wall_ms = (time.perf_counter() - started) * 1000.0
        with self._state_lock:
            revision = self._locked_store(request.store_id).mutation_revision
        shortfall = (
            None
            if len(items) >= request.top_n
            else f"mem0 returned {len(items)} of {request.top_n} requested rows"
        )
        return SearchResult(
            requested_top_n=request.top_n,
            returned_count=len(items),
            native_returned_count=len(rows),
            items=items,
            shortfall_reason=shortfall,
            degraded=None,
            retrieval_wall_ms=round(wall_ms, 3),
            observation_watermark=0,
            mutation_revision=revision,
        )

    def observations(
        self,
        store_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1000,
    ) -> Sequence[SUTObservation]:
        del store_id, after_sequence, limit  # mem0 emits no SUTObservation stream
        return ()

    def delete(self, store_id: str) -> None:
        """Reset: delete_all for the bench user, then assert the store is empty.

        Setting ``MEM0_BENCH_INJECT_RESET_RESIDUE`` skips the delete_all call
        so the zero-count assertion can be exercised on purpose (QA failure
        path: reset leaving count != 0 must fail loudly, never exit 0).
        """
        state = self._store(store_id)
        injected = os.environ.get(_RESET_RESIDUE_ENV, "") not in ("", "0")
        with self._pool.lease() as client:
            if not injected:
                client.delete_all(user_id=self._user_id)
            remaining = rows_from_response(
                client.get_all(filters={"user_id": self._user_id}, top_k=GET_ALL_TOP_K)
            )
        if remaining:
            raise RuntimeError(
                f"reset failed: {len(remaining)} memories left for user {self._user_id!r}"
            )
        with self._state_lock:
            state.input_closed = False
            state.build_state = BuildState.RUNNING
            state.accepted_events = 0
            state.completed_operations = 0
            state.mutation_revision += 1

    def close(self) -> None:
        self._pool.close()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m mem_eval_workbench.bench.backends.mem0",
        description="Host the mem0 MemorySUT backend over mem-eval-sut-v1 HTTP.",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--gateway-url", default="http://127.0.0.1:8101/v1")
    parser.add_argument("--collection", default=DEFAULT_COLLECTION)
    parser.add_argument("--user-id", default=DEFAULT_USER_ID)
    parser.add_argument(
        "--run-dir",
        default=None,
        help="run directory hosting the isolated history.db (never /opt/bench)",
    )
    parser.add_argument("--token", default="")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    history_db_path: str | None = None
    if args.run_dir:
        os.makedirs(args.run_dir, exist_ok=True)
        history_db_path = os.path.join(args.run_dir, "history.db")
    try:
        backend = Mem0SUTBackend(
            collection=args.collection,
            gateway_url=args.gateway_url,
            user_id=args.user_id,
            history_db_path=history_db_path,
        )
    except (ValueError, RuntimeError) as error:
        print(f"mem0 backend startup failed: {error}", file=sys.stderr)
        return 2
    server = make_server(backend, args.host, args.port, token=args.token)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    print(
        json.dumps(
            {
                "host": args.host,
                "port": server.server_address[1],
                "collection": args.collection,
                "user_id": args.user_id,
            }
        ),
        flush=True,
    )
    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        server.server_close()
        backend.close()
    return 0


__all__ = [
    "CLIENT_POOL_CAPACITY",
    "DEFAULT_COLLECTION",
    "DEFAULT_USER_ID",
    "FORBIDDEN_COLLECTIONS",
    "Mem0SUTBackend",
    "build_arg_parser",
    "build_config",
    "event_metadata",
    "main",
    "row_to_evidence",
    "rows_from_response",
    "validate_collection_name",
]


if __name__ == "__main__":
    raise SystemExit(main())
