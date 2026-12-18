"""JiuwenMemory (agent-memory) PerfSUT adapter; heavy imports stay lazy."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mem_eval.common.contracts.perf import PERF_PROTOCOL, PerfComparability


def _assemble_runtime(config_path: str | Path | None) -> Any:
    from jiuwen_memory.api import assemble_runtime
    from jiuwen_memory.config import Config

    return assemble_runtime(config=Config.from_yaml(str(config_path)))


def _make_scope(org: str, space: str) -> Any:
    from jiuwen_memory.common.type_def import Scope

    return Scope(org=org, space=space, user="u1", agent="a1", session="s1")


def _make_security(scope: Any) -> Any:
    from jiuwen_memory.common.security import new_request_context
    from jiuwen_memory.common.security.types import AuthContext, Role, Surface

    actor = type(scope)(org=scope.org, space=scope.space, user=scope.user)
    return new_request_context(
        AuthContext(
            actor=actor,
            role=Role.USER,
            credential_type="internal",
            auth_method="internal",
            authenticated_at=datetime.now(UTC),
        ),
        surface=Surface.INTERNAL,
    )


def _make_context(scope: Any) -> Any:
    from jiuwen_memory.common.type_def import Context

    return Context(scope)


def _make_delete_selector(unit_ids: list[str], scope: Any) -> Any:
    from jiuwen_memory.control.types import DeleteMode, DeleteSelector

    return DeleteSelector(unit_ids=unit_ids, scope=scope, mode=DeleteMode.PURGE)


@dataclass(frozen=True)
class JiuwenPerfConfig:
    """Configuration and declared comparability for the Jiuwen reference adapter."""

    config_path: str | Path | None
    org_prefix: str = "mem-eval-perf"
    space: str = ""
    version: str = "agent-memory"
    backend: str = "jiuwen_memory"
    embedding_model: str = "bge-m3"
    embedding_dimensions: int = 1024
    embedding_digest: str = "local-bge-m3"
    llm_mode: str = "disabled"
    rerank_enabled: bool = False
    async_index: bool = False
    write_contains_embedding: bool = True
    embedding_via_gateway: bool = False
    process_model: str = "http"
    notes: str = ""


class JiuwenPerfSUT:
    """PerfSUT backed by the public ``jiuwen_memory.api`` runtime."""

    def __init__(self, config: JiuwenPerfConfig) -> None:
        self._config = config
        self._runtime = _assemble_runtime(config.config_path)
        start = getattr(self._runtime, "start", None)
        if callable(start):
            start()
        self._api = self._runtime.api
        self._stores: dict[str, tuple[Any, Any]] = {}
        self._comparability = PerfComparability(
            version=config.version,
            backend=config.backend,
            embedding_model=config.embedding_model,
            embedding_dimensions=config.embedding_dimensions,
            embedding_digest=config.embedding_digest,
            llm_mode=config.llm_mode,
            rerank_enabled=config.rerank_enabled,
            process_model=config.process_model,
            async_index=config.async_index,
            retrieval_api="MemoryAPI.search",
            write_api="MemoryAPI.add(system_metadata={infer:false})",
            write_contains_embedding=config.write_contains_embedding,
            cache_disabled=True,
            retry_disabled=True,
            reset_semantics="scope-list-and-purge-assert-zero",
            embedding_via_gateway=config.embedding_via_gateway,
            thread_model="shared-api",
            notes=config.notes,
        )

    def describe(self) -> Mapping[str, Any]:
        return {
            "protocol": PERF_PROTOCOL,
            "comparability": self._comparability.to_dict(),
        }

    @staticmethod
    def _store_name(store: str) -> str:
        if not isinstance(store, str) or not store.strip():
            raise ValueError("store must be a non-empty string")
        return store

    def _scope(self, store: str) -> tuple[Any, Any]:
        store = self._store_name(store)
        cached = self._stores.get(store)
        if cached is not None:
            return cached
        org = f"{self._config.org_prefix}-{store}"
        scope = _make_scope(org, self._config.space)
        security = _make_security(scope)
        self._stores[store] = (scope, security)
        return scope, security

    def count(self, store: str) -> int:
        scope, security = self._scope(store)
        page = self._api.list(scope=scope, security=security, limit=1)
        return int(getattr(page, "count", 0))

    def _list_unit_ids(self, scope: Any, security: Any) -> list[str]:
        ids: list[str] = []
        page_size = 500
        offset = 0
        while offset < 200_000:
            page = self._api.list(
                scope=scope,
                security=security,
                offset=offset,
                limit=page_size,
            )
            items = list(getattr(page, "items", []) or [])
            ids.extend(str(unit.id) for unit in items)
            if len(items) < page_size:
                break
            offset += page_size
        return ids

    def reset(self, store: str) -> Mapping[str, int]:
        scope, security = self._scope(store)
        before = self.count(store)
        unit_ids = self._list_unit_ids(scope, security)
        if unit_ids:
            self._api.delete(
                _make_delete_selector(unit_ids, scope),
                security=security,
            )
        after = self.count(store)
        if after != 0:
            raise RuntimeError(f"reset left {after} units in store {store!r}")
        return {"count_before": before, "count_after": after}

    def add(self, store: str, turn: Mapping[str, Any]) -> None:
        scope, security = self._scope(store)
        speaker = turn["speaker"]
        text = turn["text"]
        content = f"{speaker}: {text}"
        occurred_at = None
        raw_time = turn.get("event_time")
        if raw_time:
            occurred_at = datetime.fromisoformat(str(raw_time))
            if occurred_at.tzinfo is None:
                occurred_at = occurred_at.replace(tzinfo=UTC)
        self._api.add(
            content,
            scope,
            security=security,
            occurred_at=occurred_at,
            system_metadata={"infer": "false"},
        )

    def search(self, store: str, question: str, top_k: int) -> Sequence[str]:
        scope, security = self._scope(store)
        result = self._api.search(
            question,
            _make_context(scope),
            security=security,
            top_k=top_k,
        )
        items = getattr(result, "items", []) or []
        output: list[str] = []
        for item in items:
            content = getattr(item, "content", None)
            if content is None:
                content = getattr(item, "unit_id", None)
            output.append(str(content if content is not None else item))
        return output

    def close(self) -> None:
        close = getattr(self._runtime, "close", None)
        if callable(close):
            try:
                close(wait=True)
            except TypeError:
                close()


__all__ = ["JiuwenPerfConfig", "JiuwenPerfSUT"]
