"""Protocol for memory systems measured by the perf-profile runner."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol


class PerfSUT(Protocol):
    """Minimal synchronous and store-scoped contract used only by perf runs."""

    def describe(self) -> Mapping[str, Any]: ...

    def reset(self, store: str) -> Mapping[str, int]: ...

    def add(self, store: str, turn: Mapping[str, Any]) -> None: ...

    def search(self, store: str, question: str, top_k: int) -> Sequence[str]: ...

    def count(self, store: str) -> int: ...

    def close(self) -> None: ...


__all__ = ["PerfSUT"]
