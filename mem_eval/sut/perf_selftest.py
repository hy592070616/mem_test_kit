"""Deterministic in-memory PerfSUT for smoke tests and CI."""

from __future__ import annotations

import re
import threading
from collections.abc import Mapping, Sequence
from typing import Any

from mem_eval.common.contracts.perf import PERF_PROTOCOL, PerfComparability

_TOKEN = re.compile(r"[0-9a-z]+")
_REQUIRED_TURN_FIELDS = ("dia_id", "session", "speaker", "text")


def _tokens(text: str) -> set[str]:
    return set(_TOKEN.findall(text.lower()))


class SelfTestPerfSUT:
    """Thread-safe in-memory store with deterministic token-overlap scoring."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stores: dict[str, list[tuple[str, str]]] = {}

    def describe(self) -> Mapping[str, Any]:
        comparability = PerfComparability(
            version="selftest-1.0",
            backend="in-memory-dict",
            embedding_model="none",
            embedding_dimensions=1024,
            embedding_digest="none",
            llm_mode="disabled",
            rerank_enabled=False,
            process_model="http",
            async_index=False,
            retrieval_api="selftest.search",
            write_api="selftest.add",
            write_contains_embedding=False,
            cache_disabled=True,
            retry_disabled=True,
            reset_semantics="clear-and-assert-zero",
            embedding_via_gateway=False,
            thread_model="lock-and-snapshot",
            notes="synthetic backend for smoke tests; no embedding or LLM calls",
        )
        return {"protocol": PERF_PROTOCOL, "comparability": comparability.to_dict()}

    @staticmethod
    def _store(store: str) -> str:
        if not isinstance(store, str) or not store.strip():
            raise ValueError("store must be a non-empty string")
        return store

    def reset(self, store: str) -> Mapping[str, int]:
        store = self._store(store)
        with self._lock:
            before = len(self._stores.get(store, []))
            self._stores[store] = []
            return {"count_before": before, "count_after": 0}

    def add(self, store: str, turn: Mapping[str, Any]) -> None:
        store = self._store(store)
        if not isinstance(turn, Mapping):
            raise ValueError("turn must be a mapping")
        missing = [name for name in _REQUIRED_TURN_FIELDS if name not in turn]
        if missing:
            raise ValueError(f"turn is missing required fields: {', '.join(missing)}")
        speaker = str(turn["speaker"])
        text = str(turn["text"])
        entry = (str(turn["dia_id"]), f"{speaker}: {text}")
        with self._lock:
            self._stores.setdefault(store, []).append(entry)

    def search(self, store: str, question: str, top_k: int) -> Sequence[str]:
        store = self._store(store)
        if not isinstance(question, str):
            raise ValueError("question must be a string")
        if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k <= 0:
            raise ValueError("top_k must be a positive integer")
        with self._lock:
            entries = list(self._stores.get(store, []))
        query_tokens = _tokens(question)
        scored = [
            (len(query_tokens & _tokens(text)), index, dia_id, text)
            for index, (dia_id, text) in enumerate(entries)
        ]
        scored.sort(key=lambda row: (-row[0], row[1]))
        return [f"{dia_id}: {text}" for _, _, dia_id, text in scored[:top_k]]

    def count(self, store: str) -> int:
        store = self._store(store)
        with self._lock:
            return len(self._stores.get(store, []))

    def close(self) -> None:
        with self._lock:
            self._stores.clear()


__all__ = ["SelfTestPerfSUT"]
