"""Hy-Memory bench backend for the ``mem-eval-sut-v1`` protocol.

Hosted as a subprocess launched with the hy venv interpreter
(``/opt/bench/hy_memory/venv/bin/python``) and served through
``mem_eval.sut.http_service.make_server``.  ``hy_memory`` is imported lazily
inside ``HyMemorySUT.__init__`` so this module (and its pure helpers) can be
imported and unit-tested in the kit venv, which has no hy_memory install.

Contract mapping (todo 15 of mem-eval-bench-integration):

- ``MEMORY_*`` env is applied BEFORE hy_memory is imported; ``MEMORY_DATA_DIR``
  must be a per-run directory and is asserted to never resolve under
  ``/opt/bench`` (whose ``hy_memory/data`` is read-only shared state).
- ``HyMemoryClient(mode="lite")`` with the SDK embedding LRU cache disabled
  (repeat queries must keep hitting the gateway for comparable embed_calls).
- ``dia_id`` rides ``add(..., meta=...)`` — never ``metadata=``: ``meta`` is
  persisted and returned verbatim, ``metadata`` is legacy processing options.
- lite mode only fills the ``normal`` bucket (L1_RAW); the other buckets stay
  empty and the parser tolerates that.
- search items restore ``dia_id`` from ``custom`` meta first (lite path) and
  also accept top-level ``meta`` (list_memories / pro / ultra shape).
- reset = ``delete_all(user_id)`` followed by a full scan across all eight
  layers plus the explicit ``layers=["l1_raw"]`` count — count endpoints can
  report 0 while ``l1_raw`` still has rows, so the scan must be explicit.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import os
import signal
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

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

DEFAULT_USER_ID = "bench_hy"
FORBIDDEN_DATA_DIR = Path("/opt/bench")
GATEWAY_API_KEY = "stub"
LLM_MODEL = "stub"
EMBEDDER_MODEL = "bge-m3"
EMBEDDING_DIMS = "1024"
LOG_LEVEL = "WARNING"
# lite search only fills `normal` (L1_RAW); the other buckets stay empty but
# are all listed so parsing matches the SDK's public bucket semantics.
SEARCH_BUCKETS = ("profile", "normal", "schema", "proactive")
# Full-scan layer set: count endpoints omit l1_raw, so every layer is scanned
# explicitly after a reset (memory_stats.total can read 0 with l1_raw rows).
ALL_LAYERS = (
    "l0_basic_info",
    "l1_raw",
    "l2_fact",
    "l3_summary",
    "l4_identity",
    "l5_knowledge",
    "l6_schema",
    "l7_intention",
)


class ParsedMemory(NamedTuple):
    """One search hit with the fields the bench contract needs."""

    memory_id: str
    content: str
    score: float | None
    dia_ids: tuple[str, ...]


@dataclass(frozen=True)
class HyBackendConfig:
    """Resolved backend configuration (frozen dataclass keeps argument counts sane)."""

    data_dir: str
    gateway_base_url: str
    user_id: str = DEFAULT_USER_ID
    host: str = "127.0.0.1"
    port: int = 0
    token: str = ""

    def __post_init__(self) -> None:
        if not os.path.isabs(self.data_dir):
            raise ValueError(f"data_dir must be an absolute path, got {self.data_dir!r}")
        resolved = Path(self.data_dir).resolve()
        if resolved == FORBIDDEN_DATA_DIR or FORBIDDEN_DATA_DIR in resolved.parents:
            raise ValueError(
                "MEMORY_DATA_DIR must not point at or under /opt/bench "
                f"(resolved to {resolved}); /opt/bench/hy_memory/data is read-only shared state"
            )
        if not self.gateway_base_url.startswith(("http://", "https://")):
            raise ValueError(
                f"gateway_base_url must be an http(s) URL, got {self.gateway_base_url!r}"
            )


def build_hy_env(config: HyBackendConfig) -> dict[str, str]:
    """Build the MEMORY_* environment that must be set before importing hy_memory."""
    return {
        "MEMORY_DATA_DIR": str(Path(config.data_dir).resolve()),
        "MEMORY_LLM_API_KEY": GATEWAY_API_KEY,
        "MEMORY_LLM_BASE_URL": config.gateway_base_url,
        "MEMORY_LLM_MODEL": LLM_MODEL,
        "MEMORY_EMBEDDER_API_KEY": GATEWAY_API_KEY,
        "MEMORY_EMBEDDER_BASE_URL": config.gateway_base_url,
        "MEMORY_EMBEDDER_MODEL": EMBEDDER_MODEL,
        "MEMORY_EMBEDDING_DIMS": EMBEDDING_DIMS,
        "MEMORY_LOG_LEVEL": LOG_LEVEL,
    }


def extract_dia_ids(item: Mapping[str, Any]) -> tuple[str, ...]:
    """Restore dia_id values: custom meta first (lite), top-level meta also accepted."""
    entries: list[Any] = []
    custom = item.get("custom")
    if isinstance(custom, Mapping):
        custom_meta = custom.get("meta")
        if isinstance(custom_meta, (list, tuple)):
            entries.extend(custom_meta)
    top_meta = item.get("meta")
    if isinstance(top_meta, (list, tuple)):
        entries.extend(top_meta)
    dia_ids: list[str] = []
    for entry in entries:
        if isinstance(entry, Mapping):
            value = entry.get("dia_id")
            if isinstance(value, str) and value and value not in dia_ids:
                dia_ids.append(value)
    return tuple(dia_ids)


def parse_search_memories(memories: Any, top_k: int) -> list[ParsedMemory]:
    """Parse bucketed hy search items; empty or missing buckets are tolerated."""
    parsed: list[ParsedMemory] = []
    if top_k <= 0 or not isinstance(memories, Mapping):
        return parsed
    for bucket in SEARCH_BUCKETS:
        items = memories.get(bucket)
        if not isinstance(items, (list, tuple)):
            continue
        for item in items:
            if not isinstance(item, Mapping):
                continue
            memory_id = item.get("memory_id")
            content = item.get("content")
            if not isinstance(memory_id, str) or not memory_id:
                continue
            if not isinstance(content, str) or not content:
                continue
            score = item.get("score")
            if isinstance(score, bool) or not isinstance(score, (int, float)):
                score = None
            parsed.append(
                ParsedMemory(
                    memory_id=memory_id,
                    content=content,
                    score=float(score) if score is not None else None,
                    dia_ids=extract_dia_ids(item),
                )
            )
            if len(parsed) >= top_k:
                return parsed
    return parsed


def shortfall_reason(returned: int, requested: int) -> str | None:
    """The HTTP client requires a non-empty reason whenever fewer than top_n items return."""
    if returned >= requested:
        return None
    return f"hy_memory lite search returned {returned} item(s) for top_n={requested}"


def _sdk_version() -> str | None:
    try:
        return importlib.metadata.version("hy-memory")
    except importlib.metadata.PackageNotFoundError:
        return None


@dataclass
class _StoreState:
    accepted_events: int = 0
    completed_operations: int = 0
    input_closed: bool = False
    build_state: BuildState = BuildState.ACCEPTED


class HyMemorySUT:
    """MemorySUT implementation over one shared lite-mode HyMemoryClient.

    The SDK client is documented thread-safe and shared across handler threads
    (same process model as /opt/bench/hy_memory/adapter.py); only the per-store
    counter updates take a lock.
    """

    def __init__(self, config: HyBackendConfig) -> None:
        self._config = config
        self._env = build_hy_env(config)
        Path(config.data_dir).mkdir(parents=True, exist_ok=True)
        # hy_memory reads MEMORY_* env at import/construction time, so the
        # environment must be in place BEFORE the lazy import below runs.
        os.environ.update(self._env)
        from hy_memory import HyMemoryClient

        client: Any = HyMemoryClient(mode="lite")
        # SDK embedding LRU cache off: repeat queries must keep hitting the
        # gateway (cache-off -> embed_calls delta +2, matching the other systems).
        client._embed_service._embed_config.enable_cache = False
        self._client = client
        self._stores: dict[str, _StoreState] = {}
        self._lock = threading.Lock()
        self._last_reset_scan: Mapping[str, Any] | None = None

    # -- introspection -------------------------------------------------

    def describe(self) -> dict[str, Any]:
        return {
            "backend": "hy_memory",
            "mode": "lite",
            "sdk_version": _sdk_version(),
            "process_model": (
                "embedded chromadb + sqlite under MEMORY_DATA_DIR (no separate service)"
            ),
            "embedding": (
                f"{EMBEDDER_MODEL} via {self._config.gateway_base_url}, "
                f"dims={EMBEDDING_DIMS}, sdk embedding cache disabled"
            ),
            "llm": "unused in lite mode (LLM env points at the gateway stub)",
            "async_index": False,
            "vector_store": "embedded chromadb under MEMORY_DATA_DIR",
            "data_dir": str(Path(self._config.data_dir).resolve()),
            "user_id": self._config.user_id,
            "write_api": "HyMemoryClient.add(text, user_id=..., meta={'dia_id': ...})",
            "retrieval_api": (
                "HyMemoryClient.search(query, user_ids=[...], limit=top_k, "
                "search_mode='default'); lite returns only the L1_RAW layer in the normal bucket"
            ),
            "dia_id_transport": (
                "add(meta=) -> search item custom.meta (top-level meta also accepted)"
            ),
            "reset": (
                "delete_all(user_id) + full scan over all eight layers incl. explicit l1_raw count"
            ),
            "last_reset_scan": self._last_reset_scan,
        }

    # -- store lifecycle -----------------------------------------------

    def create(self, scope: SUTScope) -> StoreStatus:
        with self._lock:
            self._stores[scope.store_id] = _StoreState()
        return self._status(scope.store_id)

    def seal(self, store_id: str) -> StoreStatus:
        with self._lock:
            state = self._stores.get(store_id)
            if state is None:
                raise KeyError(f"unknown store_id: {store_id}")
            state.input_closed = True
            state.completed_operations = state.accepted_events
            state.build_state = BuildState.COMPLETED
        return self._status(store_id)

    def status(self, store_id: str) -> StoreStatus:
        return self._status(store_id)

    def _status(self, store_id: str) -> StoreStatus:
        with self._lock:
            state = self._stores.get(store_id)
            if state is None:
                raise KeyError(f"unknown store_id: {store_id}")
            return StoreStatus(
                store_id=store_id,
                input_closed=state.input_closed,
                accepted_events=state.accepted_events,
                completed_operations=state.completed_operations,
                pending_tasks=0,
                running_tasks=0,
                failed_tasks=0,
                build_state=state.build_state,
                completion_semantics=(
                    "hy_memory lite writes are synchronous; items are searchable once add returns"
                ),
                degraded=False,
                observation_complete=True,
                observation_watermark=0,
            )

    # -- data plane -----------------------------------------------------

    def add(self, request: AddRequest) -> IngestReceipt:
        with self._lock:
            state = self._stores.get(request.scope.store_id)
            if state is None:
                raise KeyError(f"unknown store_id: {request.scope.store_id}")
        # dia_id MUST ride meta= (persisted, returned verbatim on search);
        # metadata= is legacy processing options and never round-trips.
        res: Mapping[str, Any] = self._client.add(
            request.event.content,
            user_id=self._config.user_id,
            meta={"dia_id": request.event.event_id},
        )
        if not res.get("success"):
            raise RuntimeError(
                f"hy_memory add failed: {res.get('error_code')} {res.get('error_message')}"
            )
        native_id = res.get("memory_id")
        native_ids = (str(native_id),) if isinstance(native_id, str) and native_id else ()
        with self._lock:
            state.accepted_events += 1
            state.completed_operations += 1
        return IngestReceipt(
            request_id=request.request_id,
            event_id=request.event.event_id,
            payload_sha256=request.history_payload_sha256,
            accepted=True,
            operation_id=str(res.get("request_id") or request.request_id),
            state="accepted",
            native_ids=native_ids,
        )

    def search(self, request: SearchRequest) -> SearchResult:
        started = time.perf_counter()
        res: Mapping[str, Any] = self._client.search(
            request.question,
            user_ids=[self._config.user_id],
            limit=request.top_n,
            search_mode="default",
        )
        wall_ms = (time.perf_counter() - started) * 1000.0
        parsed = parse_search_memories(res.get("memories"), request.top_n)
        items = tuple(
            EvidenceItem(
                native_id=memory.memory_id,
                content=memory.content,
                score=memory.score,
                source_event_ids=memory.dia_ids,
                source_session_ids=(),
                provenance_status=(
                    ProvenanceStatus.SUPPORTED if memory.dia_ids else ProvenanceStatus.UNAVAILABLE
                ),
            )
            for memory in parsed
        )
        return SearchResult(
            requested_top_n=request.top_n,
            returned_count=len(items),
            native_returned_count=len(items),
            items=items,
            shortfall_reason=shortfall_reason(len(items), request.top_n),
            degraded=False,
            retrieval_wall_ms=round(wall_ms, 3),
            observation_watermark=0,
            mutation_revision=0,
        )

    def observations(
        self,
        store_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1000,
    ) -> tuple[()]:
        del store_id, after_sequence, limit
        return ()

    def delete(self, store_id: str) -> None:
        """Reset: delete_all + explicit full-layer scan (count endpoints can lie)."""
        res: Mapping[str, Any] = self._client.delete_all(user_id=self._config.user_id)
        if not res.get("success"):
            raise RuntimeError(f"hy_memory delete_all failed: {res}")
        scan = self._reset_scan()
        self._last_reset_scan = scan
        remaining = {layer: total for layer, total in scan["layers"].items() if total}
        if remaining or scan["l1_raw_count"]:
            raise RuntimeError(
                f"hy_memory reset left memories: layers={remaining} "
                f"l1_raw_count={scan['l1_raw_count']}"
            )
        with self._lock:
            self._stores.pop(store_id, None)

    def _reset_scan(self) -> dict[str, Any]:
        layers: dict[str, int] = {}
        for layer in ALL_LAYERS:
            page: Mapping[str, Any] = self._client.list_memories(
                user_id=self._config.user_id, layers=[layer], limit=1
            )
            vdb = page.get("vdb")
            total = vdb.get("total") if isinstance(vdb, Mapping) else None
            layers[layer] = int(total) if isinstance(total, (int, float)) else 0
        return {
            "layers": layers,
            # additional count check: the exact layers=["l1_raw"] recipe the plan pins
            "l1_raw_count": layers["l1_raw"],
            "layer_names": list(ALL_LAYERS),
        }

    def close(self) -> None:
        self._client.close()


def _install_sigterm_shutdown(server: Any) -> None:
    def _handle(signum: int, frame: Any) -> None:
        del signum, frame
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m mem_eval_workbench.bench.backends.hy_memory",
        description="Host the Hy-Memory mem-eval-sut-v1 backend via make_server.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="bind host (loopback by default)")
    parser.add_argument("--port", type=int, default=0, help="bind port (0 = ephemeral)")
    parser.add_argument("--gateway-url", required=True, help="e.g. http://127.0.0.1:8101/v1")
    parser.add_argument(
        "--data-dir",
        required=True,
        help="per-run data dir for MEMORY_DATA_DIR; must NOT resolve under /opt/bench",
    )
    parser.add_argument("--user-id", default=DEFAULT_USER_ID, help="hy user isolation key")
    parser.add_argument("--token", default="", help="optional bearer token for the SUT server")
    args = parser.parse_args(argv)

    try:
        config = HyBackendConfig(
            data_dir=args.data_dir,
            gateway_base_url=args.gateway_url,
            user_id=args.user_id,
            host=args.host,
            port=args.port,
            token=args.token,
        )
    except ValueError as exc:
        print(f"[hy_memory-backend] config error: {exc}", file=sys.stderr, flush=True)
        return 2
    try:
        backend = HyMemorySUT(config)
    except Exception as exc:
        print(f"[hy_memory-backend] init error: {exc}", file=sys.stderr, flush=True)
        return 3

    server = make_server(backend, host=config.host, port=config.port, token=config.token)
    port = int(server.server_address[1])
    print(
        f"HY_BACKEND_READY host={config.host} port={port} data_dir={config.data_dir} "
        f"user_id={config.user_id}",
        flush=True,
    )
    _install_sigterm_shutdown(server)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        backend.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ALL_LAYERS",
    "HyBackendConfig",
    "HyMemorySUT",
    "ParsedMemory",
    "build_hy_env",
    "extract_dia_ids",
    "main",
    "parse_search_memories",
    "shortfall_reason",
]
