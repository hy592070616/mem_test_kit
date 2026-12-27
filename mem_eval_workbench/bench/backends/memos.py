"""MemOS ``MemorySUT`` backend for the bench (mem-eval-sut-v1 over HTTP).

Runs as a subprocess in any interpreter that has ``requests`` (the kit venv
qualifies), hosted by ``mem_eval.sut.http_service.make_server``; each call
uses a thread-local ``requests.Session`` against the MemOS product HTTP API
(``bench-memos-api:2.0.36`` container, 127.0.0.1:8000):

- ``add`` -> ``POST /product/add`` (``async_mode="sync"``, ``mode="fast"``)
  with request-level ``info={"dia_id": ...}`` (``MessageDict`` has no metadata
  field). MemOS flattens ``info`` into the memory ``metadata`` top level
  (``graph_dbs/neo4j.py::_flatten_info_fields``), so search restores ``dia_id``
  from ``metadata["dia_id"]`` (``metadata.info`` is null by then; the nested
  read is only a tolerated fallback). ``metadata.sources`` is cleared by
  ``format_memory_item`` and text matching is forbidden: a missing ``dia_id``
  yields ``provenance_status=unavailable`` (the system is then reported
  ``effect_unavailable``), never a fallback.
- ``search`` -> ``POST /product/search`` (``mode="fast"``); items come from
  ``data.text_mem[*].memories[*]`` as ``memory`` + ``id`` + ``dia_id``.
- ``count`` -> ``POST /product/get_memory`` -> ``text_mem[0].total_nodes``
  (an additional check only, never the reset criterion).
- ``reset`` (``delete``) -> ``delete_memory`` in filter mode (``writable_cube_ids``
  + ``user_id``, no id pre-scan), then Qdrant ``points/delete`` for this user
  on ``neo4j_vec_db`` (todo 7: ``delete_memory`` leaves Qdrant points behind,
  so stores would grow across levels otherwise), then full-scan and
  Qdrant exact-count assertions. Cube rows in ``memos_users.db`` live inside
  the container (SQLite) and are best-effort only - see ``describe``.

``async_mode="async"`` is rejected by a config assertion before any request
is issued: it returns a task id and would distort latency accounting.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

import requests

from mem_eval.common.contracts.sut import (
    AddRequest,
    EvidenceItem,
    IngestReceipt,
    ProvenanceStatus,
    SearchRequest,
    SearchResult,
    SUTScope,
)
from mem_eval.common.contracts.sut_observation import SUTObservation
from mem_eval.sut.http_service import make_server
from mem_eval.sut.protocol import MemorySUT

BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 8802
DEFAULT_API_BASE = "http://127.0.0.1:8000"
DEFAULT_QDRANT_BASE = "http://127.0.0.1:6335"
DEFAULT_CUBE = "bench-memos-cube"
DEFAULT_USER_ID = "bench-memos"
OWNER_ID = "root"
SESSION_ID = "bench"
ASYNC_MODE = "sync"
QDRANT_COLLECTION = "neo4j_vec_db"
MEMOS_TIMEOUT_S = 120.0
QDRANT_TIMEOUT_S = 30.0
COMPLETION_SEMANTICS = "sync: add completes in-call (async_mode=sync, mode=fast); seal is a flag"


class ConfigError(Exception):
    """Invalid MemOS backend configuration; refused before any request."""


class MemOSError(RuntimeError):
    """MemOS/Qdrant HTTP transport or contract failure, or failed reset assertion."""


@dataclass(frozen=True)
class MemOSBackendConfig:
    """Resolved runtime configuration, validated on construction."""

    api_base: str = DEFAULT_API_BASE
    qdrant_base: str = DEFAULT_QDRANT_BASE
    cube: str = DEFAULT_CUBE
    user_id: str = DEFAULT_USER_ID
    owner_id: str = OWNER_ID
    session_id: str = SESSION_ID
    async_mode: str = ASYNC_MODE
    timeout_seconds: float = MEMOS_TIMEOUT_S
    qdrant_timeout_seconds: float = QDRANT_TIMEOUT_S

    def __post_init__(self) -> None:
        if self.async_mode != ASYNC_MODE:
            raise ConfigError(
                f"async_mode must be {ASYNC_MODE!r} (got {self.async_mode!r}): "
                "'async' returns a task id and distorts latency accounting"
            )
        for name, value in (("cube", self.cube), ("user_id", self.user_id)):
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(f"{name} must be a non-empty string")
        for name, value in (("api_base", self.api_base), ("qdrant_base", self.qdrant_base)):
            if not isinstance(value, str) or not value.startswith(("http://", "https://")):
                raise ConfigError(f"{name} must be an http(s) URL, got {value!r}")
        if self.timeout_seconds <= 0 or self.qdrant_timeout_seconds <= 0:
            raise ConfigError("timeouts must be positive")


# --------------------------------------------------------------------------
# Pure payload builders and response mappers (unit-testable, no sockets).
# --------------------------------------------------------------------------


def build_add_payload(
    user_id: str, cube: str, text: str, dia_id: str, session_id: str
) -> dict[str, Any]:
    """Build the ``/product/add`` body; ``dia_id`` rides the request-level ``info``."""
    return {
        "user_id": user_id,
        "writable_cube_ids": [cube],
        "messages": [{"role": "user", "content": text}],
        "async_mode": ASYNC_MODE,
        "mode": "fast",
        "session_id": session_id,
        "info": {"dia_id": dia_id},
    }


def build_search_payload(query: str, user_id: str, cube: str, top_k: int) -> dict[str, Any]:
    """Build the ``/product/search`` body (fast mode, no rerank/preference/tool)."""
    return {
        "query": query,
        "user_id": user_id,
        "readable_cube_ids": [cube],
        "top_k": top_k,
        "mode": "fast",
        "relativity": 0,
        "dedup": "no",
        "rerank": False,
        "include_preference": False,
        "search_tool_memory": False,
        "include_skill_memory": False,
    }


def build_get_memory_payload(cube: str, user_id: str) -> dict[str, Any]:
    """Build the ``/product/get_memory`` body (text memories only)."""
    return {
        "mem_cube_id": cube,
        "user_id": user_id,
        "include_preference": False,
        "include_tool_memory": False,
        "include_skill_memory": False,
    }


def build_delete_memory_payload(cube: str, user_id: str) -> dict[str, Any]:
    """Build the ``/product/delete_memory`` filter-mode body (cube + user scope)."""
    return {"writable_cube_ids": [cube], "user_id": user_id}


def build_qdrant_user_filter(cube: str, user_id: str) -> dict[str, Any]:
    """Qdrant filter for this bench user's points (user_name=cube, user_id=user; todo 7)."""
    return {
        "should": [
            {"key": "user_name", "match": {"value": cube}},
            {"key": "user_id", "match": {"value": user_id}},
        ]
    }


def _response_data(body: Mapping[str, Any]) -> Mapping[str, Any]:
    data = body.get("data")
    return data if isinstance(data, Mapping) else {}


def _iter_text_mem_memories(body: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Flatten ``data.text_mem[*].memories[*]`` across ALL buckets."""
    memories: list[dict[str, Any]] = []
    buckets = _response_data(body).get("text_mem") or []
    if not isinstance(buckets, list):
        return memories
    for bucket in buckets:
        if not isinstance(bucket, Mapping):
            continue
        entries = bucket.get("memories") or []
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, Mapping):
                memories.append(dict(entry))
    return memories


def extract_memory_ids(body: Mapping[str, Any]) -> list[str]:
    """All memory ids across ALL ``text_mem`` buckets (the full-scan basis)."""
    ids: list[str] = []
    for entry in _iter_text_mem_memories(body):
        value = entry.get("id")
        if isinstance(value, str) and value:
            ids.append(value)
    return ids


def text_mem_total_nodes(body: Mapping[str, Any]) -> int:
    """``text_mem[0].total_nodes`` - the MemOS count endpoint (additional check only)."""
    buckets = _response_data(body).get("text_mem") or []
    if not isinstance(buckets, list) or not buckets or not isinstance(buckets[0], Mapping):
        return 0
    value = buckets[0].get("total_nodes", 0)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def dia_id_from_metadata(metadata: Mapping[str, Any]) -> str | None:
    """Restore ``dia_id``: top-level (neo4j info flattening) with a tolerated
    ``metadata["info"]["dia_id"]`` fallback. Never ``metadata.sources``
    (cleared by ``format_memory_item``), never text matching - a missing
    ``dia_id`` stays missing.
    """
    value = metadata.get("dia_id")
    if isinstance(value, str) and value:
        return value
    info = metadata.get("info")
    if isinstance(info, Mapping):
        nested = info.get("dia_id")
        if isinstance(nested, str) and nested:
            return nested
    return None


def parse_search_items(body: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Map ``/product/search`` items to ``{"id", "memory", "dia_id"}`` dicts."""
    items: list[dict[str, Any]] = []
    for entry in _iter_text_mem_memories(body):
        memory_id = entry.get("id")
        memory = entry.get("memory")
        if not isinstance(memory_id, str) or not memory_id:
            continue
        if not isinstance(memory, str) or not memory:
            continue
        metadata = entry.get("metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        items.append({"id": memory_id, "memory": memory, "dia_id": dia_id_from_metadata(metadata)})
    return items


@dataclass
class _StoreState:
    accepted_events: int = 0
    completed_operations: int = 0
    failed_tasks: int = 0
    input_closed: bool = False
    add: int = 0
    add_async: int = 0


class MemOSBackend:
    """``MemorySUT`` implementation over the MemOS product HTTP API."""

    name = "memos"

    def __init__(self, config: MemOSBackendConfig) -> None:
        self.config = config
        self._local = threading.local()
        self._lock = threading.Lock()
        self._stores: dict[str, _StoreState] = {}
        self._ensure_cube()

    # -- transport --------------------------------------------------------
    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update({"Content-Type": "application/json"})
            self._local.session = session
        return session

    def _post(self, url: str, payload: Mapping[str, Any], timeout: float) -> dict[str, Any]:
        try:
            response = self._session().post(url, data=json.dumps(dict(payload)), timeout=timeout)
        except requests.RequestException as error:
            raise MemOSError(f"POST {url} failed: {error}") from error
        if response.status_code >= 400:
            raise MemOSError(f"POST {url} -> HTTP {response.status_code}: {response.text[:400]}")
        body = response.json()
        if not isinstance(body, dict):
            raise MemOSError(f"POST {url} -> non-object response body")
        return body

    def _memos_post(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        body = self._post(
            self.config.api_base.rstrip("/") + path, payload, self.config.timeout_seconds
        )
        code = body.get("code")
        if code not in (None, 200):
            raise MemOSError(f"POST {path} -> code {code}: {body.get('message')}")
        return body

    def _qdrant_post(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        url = self.config.qdrant_base.rstrip("/") + path
        return self._post(url, payload, self.config.qdrant_timeout_seconds)

    def _qdrant_count(self, flt: Mapping[str, Any]) -> int:
        body = self._qdrant_post(
            f"/collections/{QDRANT_COLLECTION}/points/count",
            {"filter": dict(flt), "exact": True},
        )
        result = body.get("result")
        value = result.get("count") if isinstance(result, Mapping) else None
        if not isinstance(value, int) or isinstance(value, bool):
            raise MemOSError(f"qdrant count returned malformed body: {body}")
        return value

    def _ensure_cube(self) -> None:
        # The server bootstraps owner "root"; a duplicate create on restart is
        # expected and harmless.
        with contextlib.suppress(MemOSError):
            self._memos_post(
                "/product/create_cube",
                {
                    "cube_name": self.config.cube,
                    "owner_id": self.config.owner_id,
                    "cube_id": self.config.cube,
                },
            )

    # -- MemorySUT --------------------------------------------------------
    def create(self, scope: SUTScope) -> dict[str, Any]:
        self._ensure_cube()
        with self._lock:
            self._stores[scope.store_id] = _StoreState()
            return self._status_payload(scope.store_id, self._stores[scope.store_id], "accepted")

    def describe(self) -> dict[str, Any]:
        cfg = self.config
        return {
            "name": self.name,
            "version": "MemOS 2.0.36 (image bench-memos-api:2.0.36)",
            "backend": "tree_text via product HTTP API (Neo4j 5.26-community + Qdrant v1.12.4)",
            "embedding": "bge-m3 via shared bench gateway, 1024 dims",
            "llm": "gateway deterministic chat stub; fast path issues no chat calls",
            "rerank": "disabled in search request (rerank=false)",
            "process_model": "backend subprocess in kit venv (requests) + MemOS API container",
            "async_index": False,
            "vector_store": "qdrant (neo4j_vec_db, 1024 dims) + neo4j text graph",
            "retrieval_api": "POST /product/search (mode=fast)",
            "write_api": "POST /product/add (async_mode=sync, mode=fast, info.dia_id)",
            "dia_id": "request-level info flattened into metadata; read metadata['dia_id']",
            "reset": (
                "filter delete: delete_memory (writable_cube_ids + user_id; no id scan) -> "
                "qdrant points/delete (user_name/user_id, wait=true) -> assert full-scan 0 "
                "+ qdrant exact 0; total_nodes==0 additional; cube rows in in-container "
                "memos_users.db best-effort left"
            ),
            "extra": {"cube": cfg.cube, "user_id": cfg.user_id},
        }

    def add(self, request: AddRequest) -> IngestReceipt:
        with self._lock:
            state = self._stores.get(request.scope.store_id)
        if state is None:
            raise LookupError(f"unknown store: {request.scope.store_id}")
        body = self._memos_post(
            "/product/add",
            build_add_payload(
                self.config.user_id,
                self.config.cube,
                request.event.content,
                request.event.event_id,
                self.config.session_id,
            ),
        )
        native_ids: list[str] = []
        data = body.get("data")
        for entry in data if isinstance(data, list) else []:
            if isinstance(entry, Mapping):
                value = entry.get("memory_id")
                if isinstance(value, str) and value:
                    native_ids.append(value)
        with self._lock:
            state.accepted_events += 1
            state.completed_operations += 1
            state.add += 1
        return IngestReceipt(
            request_id=request.request_id,
            event_id=request.event.event_id,
            payload_sha256=request.history_payload_sha256,
            accepted=True,
            operation_id=request.request_id,
            state="completed",
            native_ids=tuple(native_ids),
        )

    def seal(self, store_id: str) -> dict[str, Any]:
        with self._lock:
            state = self._stores.get(store_id)
            if state is None:
                raise LookupError(f"unknown store: {store_id}")
            state.input_closed = True
            return self._status_payload(store_id, state, "completed")

    def status(self, store_id: str) -> dict[str, Any]:
        with self._lock:
            state = self._stores.get(store_id)
            if state is None:
                raise LookupError(f"unknown store: {store_id}")
            if state.input_closed:
                build_state = "completed"
            elif state.add or state.failed_tasks:
                build_state = "running"
            else:
                build_state = "accepted"
            return self._status_payload(store_id, state, build_state)

    def search(self, request: SearchRequest) -> SearchResult:
        with self._lock:
            state = self._stores.get(request.store_id)
            if state is None:
                raise LookupError(f"unknown store: {request.store_id}")
            revision = state.add
        started = time.monotonic()
        body = self._memos_post(
            "/product/search",
            build_search_payload(
                request.question, self.config.user_id, self.config.cube, request.top_n
            ),
        )
        wall_ms = (time.monotonic() - started) * 1000.0
        raw_items = parse_search_items(body)
        items: list[EvidenceItem] = []
        for entry in raw_items[: request.top_n]:
            dia_id = entry["dia_id"]
            if dia_id is None:
                # info lost in the search results: no metadata.sources, no text
                # matching - the system is reported effect_unavailable instead.
                provenance = ProvenanceStatus.UNAVAILABLE
                source_event_ids: tuple[str, ...] = ()
            else:
                provenance = ProvenanceStatus.SUPPORTED
                source_event_ids = (dia_id,)
            items.append(
                EvidenceItem(
                    native_id=entry["id"],
                    content=entry["memory"],
                    score=None,
                    source_event_ids=source_event_ids,
                    source_session_ids=(),
                    provenance_status=provenance,
                )
            )
        returned = len(items)
        shortfall = None if returned == request.top_n else f"returned {returned} of {request.top_n}"
        return SearchResult(
            requested_top_n=request.top_n,
            returned_count=returned,
            native_returned_count=len(raw_items),
            items=tuple(items),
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
        _ = self, store_id, after_sequence, limit
        return []

    def delete(self, store_id: str) -> None:
        self._reset_data()
        with self._lock:
            self._stores.pop(store_id, None)

    def close(self) -> None:
        session = getattr(self._local, "session", None)
        if session is not None:
            session.close()
            self._local.session = None

    # -- reset ------------------------------------------------------------
    def _get_memory_body(self) -> dict[str, Any]:
        return self._memos_post(
            "/product/get_memory",
            build_get_memory_payload(self.config.cube, self.config.user_id),
        )

    def _all_memory_ids(self) -> list[str]:
        return extract_memory_ids(self._get_memory_body())

    def _reset_data(self) -> None:
        """Reset: filter-mode delete_memory (cube+user), Qdrant delete, assert 0."""
        # MemOS 2.0.36 filter-mode deletes the graph nodes, then raises
        # NaiveMemCube.pref_mem AttributeError and returns status=failure; the
        # post-delete state assertions below are authoritative.
        self._memos_post(
            "/product/delete_memory",
            build_delete_memory_payload(self.config.cube, self.config.user_id),
        )
        self._qdrant_post(
            f"/collections/{QDRANT_COLLECTION}/points/delete?wait=true",
            {"filter": build_qdrant_user_filter(self.config.cube, self.config.user_id)},
        )
        remaining = self._all_memory_ids()
        if remaining:
            raise MemOSError(
                f"reset incomplete: {len(remaining)} memories remain after delete_memory "
                f"(full scan across ALL text_mem buckets): {remaining[:5]}"
            )
        qdrant_left = self._qdrant_count(
            build_qdrant_user_filter(self.config.cube, self.config.user_id)
        )
        if qdrant_left:
            raise MemOSError(f"reset incomplete: {qdrant_left} qdrant points remain for user")
        # count == 0 is an additional check only (todo 7: get_memory stats can
        # disagree with the actual store contents).
        total = text_mem_total_nodes(self._get_memory_body())
        if total:
            raise MemOSError(f"reset incomplete: text_mem[0].total_nodes == {total}")

    def _status_payload(
        self, store_id: str, state: _StoreState, build_state: str
    ) -> dict[str, Any]:
        return {
            "store_id": store_id,
            "input_closed": state.input_closed,
            "accepted_events": state.accepted_events,
            "completed_operations": state.completed_operations,
            "pending_tasks": 0,
            "running_tasks": 0,
            "failed_tasks": state.failed_tasks,
            "build_state": build_state,
            "completion_semantics": COMPLETION_SEMANTICS,
            "degraded": False,
            "observation_complete": True,
            "observation_watermark": 0,
            "manifest_sha256": None,
            "add": state.add,
            "add_async": state.add_async,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m mem_eval_workbench.bench.backends.memos",
        description="Host the MemOS MemorySUT backend on 127.0.0.1 (mem-eval-sut-v1).",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--api-base", default=DEFAULT_API_BASE)
    parser.add_argument("--qdrant-base", default=DEFAULT_QDRANT_BASE)
    parser.add_argument("--cube", default=DEFAULT_CUBE)
    parser.add_argument("--user-id", default=DEFAULT_USER_ID)
    parser.add_argument("--timeout", type=float, default=MEMOS_TIMEOUT_S)
    args = parser.parse_args(argv)
    try:
        config = MemOSBackendConfig(
            api_base=args.api_base,
            qdrant_base=args.qdrant_base,
            cube=args.cube,
            user_id=args.user_id,
            timeout_seconds=args.timeout,
        )
    except ConfigError as error:
        print(f"config error: {error}", flush=True)
        return 2
    backend = MemOSBackend(config)
    # ``create``/``seal``/``status`` return plain status dicts (not StoreStatus)
    # on purpose: snapshot_value serializes the dict as-is, so the raw
    # /v1/stores/status JSON keeps the ``add`` / ``add_async`` counters todo 19
    # reads; the strict client parser ignores those extra keys (todo 4).
    server = make_server(cast("MemorySUT", backend), BIND_HOST, args.port)
    bound = server.server_address[1]
    print(
        f"memos backend listening on http://{BIND_HOST}:{bound} "
        f"cube={config.cube} user_id={config.user_id} api_base={config.api_base}",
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
    raise SystemExit(main())
