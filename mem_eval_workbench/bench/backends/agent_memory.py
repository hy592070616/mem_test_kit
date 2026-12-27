"""Agent Memory (jiuwen_memory) mem-eval-sut-v1 bench backend.

Hosts a ``MemorySUT`` over an in-process ``jiuwen_memory`` ``MemoryAPI``
assembled with the todo-5 verified bench config and exposed through
``mem_eval.sut.http_service.make_server`` on 127.0.0.1. Must run under
``/opt/agent-memory/.venv/bin/python`` with ``PYTHONPATH`` pointing at the
kit worktree.

Arms (one process per arm; switching arms restarts the process, which
re-assembles — rerank is an assembly-time switch):

- ``--arm-rerank rerank_off|rerank_on`` — the three rerank keys move together,
  reranker target always ``overlap`` (never ``bge_reranker``/``api``)
- ``--arm-async sync_add|async_add`` — ``api.add`` vs ``asyncio.run(api.add_async)``
- ``--arm-user same_user|per_worker_user`` — per-worker users dodge the AM
  per-(org, space, user) write lock; the tag travels in the add
  ``request_id`` as ``"<tag>:<request_id>"`` (declared in ``describe()``)

Server-side ``add``/``add_async``/``add_max_inflight`` counters ride the raw
``/v1/stores/status`` JSON (contract-accepted, dropped by
``HTTPMemorySUT.status()``) and are mirrored to
``<run-dir>/arm-counters.json`` for the executor. Reset = ``delete_space(PURGE)``
on a space this backend created (refused otherwise). The scheduler is never
started (``assemble_runtime`` without ``runtime.start()``), so there is no
background loop.

CLI::

    /opt/agent-memory/.venv/bin/python -m mem_eval_workbench.bench.backends.agent_memory \
        --port 8301 --gateway-url http://127.0.0.1:8101/v1 --run-dir <dir> \
        --run-id <task13-...> --arm-rerank rerank_off --arm-async sync_add \
        [--arm-user same_user|per_worker_user] [--redis-db 15]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any, cast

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
from mem_eval.sut.http_service import make_server
from mem_eval_workbench.bench.backends.am_config import (
    ASYNC_ADD,
    BASE_USER,
    BENCH_TEMPLATE_NAME,
    PER_WORKER_USER,
    PROD_TEMPLATE_NAME,
    ROOT_USER,
    BackendOptions,
    BenchNames,
    assert_bench_config,
    bench_names,
    build_am_config,
    ensure_bench_es_template,
    validate_options,
)
from mem_eval_workbench.bench.backends.am_runtime import (
    AMSymbols,
    am_commit_info,
    load_symbols,
)

COMPLETION_SEMANTICS = "synchronous_ingest"
_TAG_MAX_LEN = 16
_ALLOWED_TAG_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")


@dataclass
class _Store:
    """Per-store bookkeeping: the AM space name, event counter, worker users."""

    space: str
    accepted_events: int = 0
    sealed: bool = False
    users: set[str] = field(default_factory=set)


def _evidence_from_item(item: Any) -> EvidenceItem:
    """Map a jiuwen ``RetrievedItem`` to the contract ``EvidenceItem``."""
    metadata = getattr(item, "user_metadata", None) or {}
    if not hasattr(metadata, "get"):
        metadata = {}
    dia_id = str(metadata.get("dia_id", "") or "")
    session_id = str(metadata.get("session", "") or "")
    score = getattr(item, "score", None)
    return EvidenceItem(
        native_id=str(getattr(item, "unit_id", "") or ""),
        content=str(getattr(item, "content", "") or ""),
        score=None if score is None else float(score),
        source_event_ids=(dia_id,) if dia_id else (),
        source_session_ids=(session_id,) if session_id else (),
        provenance_status=ProvenanceStatus.SUPPORTED if dia_id else ProvenanceStatus.UNAVAILABLE,
    )


def parse_worker_tag(request_id: str) -> tuple[str | None, str]:
    """Split ``"<tag>:<request_id>"``; returns (tag or None, bare request_id)."""
    if ":" in request_id:
        tag, _, rest = request_id.partition(":")
        if tag and len(tag) <= _TAG_MAX_LEN and set(tag) <= _ALLOWED_TAG_CHARS and rest:
            return tag, rest
    return None, request_id


def _parse_event_time(timestamp: str | None) -> Any:
    # AM rejects naive datetimes (_reject_invalid_event_time: "must be a
    # timezone-aware datetime"), so naive ISO strings are pinned to UTC.
    if not timestamp:
        return None
    try:
        parsed = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


class AgentMemoryBackend:
    """``MemorySUT`` over an assembled jiuwen ``MemoryAPI`` (one arm)."""

    def __init__(
        self,
        api: Any,
        symbols: AMSymbols,
        options: BackendOptions,
        names: BenchNames,
        closer: Any = None,
    ) -> None:
        self._api = api
        self._sym = symbols
        self._options = options
        self._names = names
        self._closer = closer
        self._lock = threading.Lock()
        self._stores: dict[str, _Store] = {}
        self._security_cache: dict[tuple[str, str], Any] = {}
        self._add_count = 0
        self._add_async_count = 0
        self._add_inflight = 0
        self._add_max_inflight = 0
        self._operation_seq = 0

    # ---- internal helpers ----

    @property
    def names(self) -> BenchNames:
        return self._names

    def _security(self, space: str, user: str, *, root: bool = False) -> Any:
        key = (space, ROOT_USER if root else user)
        if key not in self._security_cache:
            if root:
                actor = self._sym.Scope(org=self._names.org, user=ROOT_USER)
                role = self._sym.Role.ROOT
            else:
                actor = self._sym.Scope(org=self._names.org, space=space, user=user)
                role = self._sym.Role.ADMIN
            self._security_cache[key] = self._sym.internal_context(
                self._sym.dev_authenticator_cls(actor=actor, role=role)
            )
        return self._security_cache[key]

    def _store(self, store_id: str) -> _Store:
        store = self._stores.get(store_id)
        if store is None:
            raise LookupError(
                f"unknown store {store_id!r}: this backend only manages stores it created"
            )
        return store

    def _space_name(self, store_id: str) -> str:
        return f"{self._names.space_prefix}-{store_id[:8]}"

    def _user_for_add(self, request_id: str, store: _Store) -> str:
        if self._options.arm_user != PER_WORKER_USER:
            return BASE_USER
        tag, _ = parse_worker_tag(request_id)
        if tag is None:
            return BASE_USER
        user = f"{BASE_USER}{tag}"
        with self._lock:
            store.users.add(user)
        return user

    def _search_users(self, store: _Store) -> list[str]:
        if self._options.arm_user != PER_WORKER_USER:
            return [BASE_USER]
        with self._lock:
            users = set(store.users)
        return [BASE_USER, *sorted(users - {BASE_USER})]

    def _counters(self) -> dict[str, int]:
        with self._lock:
            return {
                "add": self._add_count,
                "add_async": self._add_async_count,
                "add_max_inflight": self._add_max_inflight,
            }

    def _write_counters(self) -> None:
        counters = self._counters()
        payload = {
            **counters,
            "arm": {
                "rerank": self._options.arm_rerank,
                "async": self._options.arm_async,
                "user": self._options.arm_user,
            },
            "run_id": self._options.run_id,
            "updated_at": datetime.now().isoformat(),
        }
        path = Path(self._names.counters_path)
        tmp = path.with_suffix(".json.tmp")
        # The write+rename pair must be serialized: concurrent add threads
        # otherwise race on the shared tmp name (FileNotFoundError on the
        # second replace after the first one moved the file).
        with self._lock:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(path)

    def _am_add(self, request: AddRequest, store: _Store, user: str) -> list[Any]:
        scope = self._sym.Scope(org=self._names.org, space=store.space, user=user)
        security = self._security(store.space, user)
        event_time = _parse_event_time(request.event.timestamp)
        kwargs: dict[str, Any] = {
            "security": security,
            "system_metadata": {"infer": "false"},
            "user_metadata": {
                "dia_id": request.event.event_id,
                "session": request.event.session_id,
            },
        }
        if event_time is not None:
            kwargs["event_time"] = event_time
        with self._lock:
            self._add_inflight += 1
            self._add_max_inflight = max(self._add_max_inflight, self._add_inflight)
            use_async = self._options.arm_async == ASYNC_ADD
            if use_async:
                self._add_async_count += 1
            else:
                self._add_count += 1
        try:
            if use_async:
                return asyncio.run(self._api.add_async(request.event.content, scope, **kwargs))
            return self._api.add(request.event.content, scope, **kwargs)
        finally:
            with self._lock:
                self._add_inflight -= 1
            self._write_counters()

    def _am_search(self, question: str, store: _Store, user: str, top_k: int) -> list[Any]:
        context = self._sym.Context(
            scope=self._sym.Scope(org=self._names.org, space=store.space, user=user)
        )
        result = self._api.search(
            question, context, security=self._security(store.space, user), top_k=top_k
        )
        return list(getattr(result, "items", []) or [])

    def _status_payload(self, store: _Store, store_id: str) -> dict[str, Any]:
        with self._lock:
            payload: dict[str, Any] = {
                "store_id": store_id,
                "input_closed": store.sealed,
                "accepted_events": store.accepted_events,
                "completed_operations": store.accepted_events,
                "pending_tasks": 0,
                "running_tasks": 0,
                "failed_tasks": 0,
                "build_state": (
                    BuildState.COMPLETED.value if store.sealed else BuildState.RUNNING.value
                ),
                "completion_semantics": COMPLETION_SEMANTICS,
                "degraded": False,
                "observation_complete": True,
                "observation_watermark": 0,
                "add": self._add_count,
                "add_async": self._add_async_count,
                "add_max_inflight": self._add_max_inflight,
            }
        return payload

    def _typed_status(self, store: _Store, store_id: str) -> StoreStatus:
        payload = self._status_payload(store, store_id)
        return StoreStatus(
            store_id=store_id,
            input_closed=payload["input_closed"],
            accepted_events=payload["accepted_events"],
            completed_operations=payload["completed_operations"],
            pending_tasks=0,
            running_tasks=0,
            failed_tasks=0,
            build_state=BuildState(str(payload["build_state"])),
            completion_semantics=COMPLETION_SEMANTICS,
            degraded=False,
            observation_complete=True,
            observation_watermark=0,
        )

    # ---- MemorySUT protocol ----

    def create(self, scope: SUTScope) -> StoreStatus:
        store_id = scope.store_id
        existing = self._stores.get(store_id)
        if existing is not None:
            return self._typed_status(existing, store_id)
        space = self._space_name(store_id)
        if not space.startswith(self._names.space_prefix):
            raise ValueError(f"refusing to create non-bench space {space!r}")
        root_security = self._security(space, ROOT_USER, root=True)
        known = [
            info.space for info in self._api.list_spaces(self._names.org, security=root_security)
        ]
        if space not in known:
            self._api.create_space(
                self._sym.SpaceSpec(
                    org=self._names.org,
                    space=space,
                    display_name=space,
                    metadata={"run_id": self._options.run_id, "purpose": "mem-eval-bench"},
                ),
                security=self._security(space, BASE_USER),
            )
        with self._lock:
            store = _Store(space=space)
            self._stores[store_id] = store
        return self._typed_status(store, store_id)

    def describe(self) -> Mapping[str, Any]:
        retriever = getattr(getattr(self._api, "_engine", None), "_retriever", None)
        reranker = getattr(retriever, "_reranker", None)
        return {
            "backend": "agent_memory",
            **am_commit_info(),
            "embedding": "bge-m3 via shared bench gateway, 1024 dims",
            "llm": (
                "gateway deterministic chat stub; classifier=keyword, add infer=false, "
                "fast path issues no chat calls"
            ),
            "rerank": self._options.arm_rerank == "rerank_on",
            "process_model": (
                "backend subprocess in AM venv (jiuwen_memory SDK) + redis/elasticsearch/milvus"
            ),
            "async_index": self._options.arm_async == ASYNC_ADD,
            "vector_store": "milvus (3 bench-prefixed collections, COSINE, dim 1024)",
            "retrieval_api": "AgentMemoryApi.search(question, Context(scope), top_k)",
            "write_api": (
                "AgentMemoryApi.add/add_async(content, Scope, "
                "system_metadata={infer:'false'}, user_metadata={dia_id,session})"
            ),
            "arms": {
                "rerank": self._options.arm_rerank,
                "async": self._options.arm_async,
                "user": self._options.arm_user,
            },
            "org": self._names.org,
            "space_prefix": self._names.space_prefix,
            "es": {
                "fulltext": self._names.fulltext_index,
                "fulltext_l0": self._names.fulltext_index_l0,
                "fulltext_l1": self._names.fulltext_index_l1,
                "entity": self._names.entity_index,
                "template": BENCH_TEMPLATE_NAME,
            },
            "milvus": {
                "vectors": self._names.milvus_collection,
                "vectors_l0": self._names.milvus_collection_l0,
                "vectors_l1": self._names.milvus_collection_l1,
            },
            "redis_url": self._names.redis_url,
            "counters_path": self._names.counters_path,
            "retriever_reranker_type": type(reranker).__name__ if reranker is not None else None,
            "per_worker_user_request_id_format": (
                "<user_tag>:<request_id>" if self._options.arm_user == PER_WORKER_USER else None
            ),
            "prod_template_untouched": PROD_TEMPLATE_NAME,
        }

    def add(self, request: AddRequest) -> IngestReceipt:
        store = self._store(request.scope.store_id)
        user = self._user_for_add(request.request_id, store)
        units = self._am_add(request, store, user)
        native_ids = tuple(str(getattr(unit, "id", "") or "") for unit in units)
        with self._lock:
            store.accepted_events += len(units)
            self._operation_seq += 1
            operation_id = f"am-add-{self._operation_seq}"
        return IngestReceipt(
            request_id=request.request_id,
            event_id=request.event.event_id,
            payload_sha256=request.history_payload_sha256,
            accepted=True,
            operation_id=operation_id,
            state="completed",
            native_ids=native_ids,
        )

    def seal(self, store_id: str) -> StoreStatus:
        store = self._store(store_id)
        with self._lock:
            store.sealed = True
        return self._typed_status(store, store_id)

    def status(self, store_id: str) -> StoreStatus:
        # The raw /v1/stores/status JSON carries the extra add/add_async
        # counters (contract-accepted, dropped by HTTPMemorySUT.status());
        # the typed return keeps the protocol shape for make_server callers.
        store = self._store(store_id)
        return cast(StoreStatus, self._status_payload(store, store_id))

    def search(self, request: SearchRequest) -> SearchResult:
        store = self._store(request.store_id)
        started = perf_counter()
        merged: dict[str, EvidenceItem] = {}
        for user in self._search_users(store):
            for item in self._am_search(request.question, store, user, request.top_n):
                evidence = _evidence_from_item(item)
                previous = merged.get(evidence.native_id)
                if previous is None or _score_of(evidence) > _score_of(previous):
                    merged[evidence.native_id] = evidence
        ranked = sorted(merged.values(), key=lambda ev: (-_score_of(ev), ev.native_id))
        top = ranked[: request.top_n]
        counters = self._counters()
        return SearchResult(
            requested_top_n=request.top_n,
            returned_count=len(top),
            native_returned_count=len(top),
            items=tuple(top),
            shortfall_reason=(
                None if len(top) >= request.top_n else "am returned fewer items than requested"
            ),
            degraded=None,
            retrieval_wall_ms=round((perf_counter() - started) * 1000.0, 3),
            observation_watermark=0,
            mutation_revision=counters["add"] + counters["add_async"],
            raw_response={},
        )

    def observations(
        self,
        store_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1000,
    ) -> Sequence[Any]:
        _ = self._store(store_id), after_sequence, limit
        return []

    def delete(self, store_id: str) -> None:
        store = self._store(store_id)
        if not store.space.startswith(self._names.space_prefix):
            raise ValueError(f"refusing to delete non-bench space {store.space!r}")
        self._api.delete_space(
            self._names.org,
            store.space,
            security=self._security(store.space, ROOT_USER, root=True),
            mode=self._sym.DeleteMode.PURGE,
        )
        with self._lock:
            self._stores.pop(store_id, None)
            self._security_cache.pop((store.space, BASE_USER), None)

    def close(self) -> None:
        self._write_counters()
        if self._closer is not None:
            self._closer()


def _score_of(evidence: EvidenceItem) -> float:
    return evidence.score if evidence.score is not None else 0.0


def build_backend(options: BackendOptions) -> AgentMemoryBackend:
    """Assemble the AM runtime and wrap it in the backend (lazy jiuwen import)."""
    validate_options(options)
    Path(options.run_dir).mkdir(parents=True, exist_ok=True)
    names = bench_names(options)
    config = build_am_config(options, names)
    assert_bench_config(config)
    ensure_bench_es_template(options.es_hosts)

    from jiuwen_memory.api import assemble_runtime

    runtime = assemble_runtime(config=config)
    symbols = load_symbols()
    return AgentMemoryBackend(
        api=runtime.api,
        symbols=symbols,
        options=options,
        names=names,
        closer=runtime.close,
    )


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="agent-memory-bench-backend")
    parser.add_argument("--port", type=int, default=8301)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--gateway-url", default="http://127.0.0.1:8101/v1")
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--arm-rerank", choices=["rerank_off", "rerank_on"], default="rerank_off")
    parser.add_argument("--arm-async", choices=["sync_add", "async_add"], default="sync_add")
    parser.add_argument("--arm-user", choices=["same_user", "per_worker_user"], default="same_user")
    parser.add_argument("--redis-db", type=int, default=15)
    parser.add_argument("--es-hosts", default="http://127.0.0.1:9200")
    parser.add_argument("--milvus-uri", default="http://127.0.0.1:19530")
    parser.add_argument("--engine-log", default="")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    options = BackendOptions(
        run_id=args.run_id,
        run_dir=args.run_dir,
        gateway_base_url=args.gateway_url,
        es_hosts=args.es_hosts,
        milvus_uri=args.milvus_uri,
        redis_db=args.redis_db,
        arm_rerank=args.arm_rerank,
        arm_async=args.arm_async,
        arm_user=args.arm_user,
        engine_log_path=args.engine_log,
    )
    Path(options.run_dir).mkdir(parents=True, exist_ok=True)
    backend = build_backend(options)
    server = make_server(backend, args.bind, args.port)

    def _terminate(signum: int, frame: Any) -> None:
        _ = signum, frame
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _terminate)
    host, port = server.server_address[:2]
    print(
        json.dumps(
            {
                "event": "listening",
                "bind": host,
                "port": port,
                "arms": {
                    "rerank": options.arm_rerank,
                    "async": options.arm_async,
                    "user": options.arm_user,
                },
                "org": backend.names.org,
                "counters_path": backend.names.counters_path,
                "time": datetime.now().isoformat(),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        backend.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
