"""Serializable result contracts for perf-profile request and level samples."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from mem_eval.common.contracts.serialization import (
    ContractError,
    require_mapping,
    require_nonnegative_int,
    require_optional_text,
    require_positive_int,
    require_text,
)

_SAMPLE_KINDS = frozenset({"add", "search"})
_SAMPLE_STATUSES = frozenset({"ok", "failed"})


def _require_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ContractError(f"{name} must be a non-negative number")
    return float(value)


@dataclass(frozen=True)
class PerfSample:
    """One timed request in a perf level."""

    seq: int
    thread: int
    kind: str
    level: int
    status: str
    latency_ms: float
    items: int = 0
    error_type: str = ""
    error: str = ""
    planned_offset_ms: float = 0.0
    started_offset_ms: float = 0.0

    def __post_init__(self) -> None:
        require_nonnegative_int(self.seq, "sample seq")
        require_nonnegative_int(self.thread, "sample thread")
        if self.kind not in _SAMPLE_KINDS:
            raise ContractError("sample kind must be 'add' or 'search'")
        require_positive_int(self.level, "sample level")
        if self.status not in _SAMPLE_STATUSES:
            raise ContractError("sample status must be 'ok' or 'failed'")
        _require_number(self.latency_ms, "sample latency_ms")
        require_nonnegative_int(self.items, "sample items")
        require_optional_text(self.error_type, "sample error_type")
        require_optional_text(self.error, "sample error")
        _require_number(self.planned_offset_ms, "sample planned_offset_ms")
        _require_number(self.started_offset_ms, "sample started_offset_ms")

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "thread": self.thread,
            "kind": self.kind,
            "level": self.level,
            "status": self.status,
            "latency_ms": self.latency_ms,
            "items": self.items,
            "error_type": self.error_type,
            "error": self.error,
            "planned_offset_ms": self.planned_offset_ms,
            "started_offset_ms": self.started_offset_ms,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PerfSample:
        data = require_mapping(payload, "sample")
        return cls(
            seq=int(data["seq"]),
            thread=int(data.get("thread", 0)),
            kind=str(data["kind"]),
            level=int(data["level"]),
            status=str(data["status"]),
            latency_ms=float(data["latency_ms"]),
            items=int(data.get("items", 0)),
            error_type=str(data.get("error_type", "")),
            error=str(data.get("error", "")),
            planned_offset_ms=float(data.get("planned_offset_ms", 0.0)),
            started_offset_ms=float(data.get("started_offset_ms", 0.0)),
        )


@dataclass(frozen=True)
class PerfLevelResult:
    """Aggregate statistics for one concurrency level."""

    kind: str
    level: int
    round_label: str
    wall_s: float
    requests: int
    ok: int
    failed: int
    failed_timeout: int
    stragglers: int
    sample_count: int
    latency: Mapping[str, Any]
    throughput: float
    empty_rate: float
    empty_count: int
    invalid: bool
    invalid_reasons: tuple[str, ...]
    sla_ms: float
    errors: tuple[str, ...] = ()
    p999_reliable: bool = False

    def __post_init__(self) -> None:
        if self.kind not in _SAMPLE_KINDS:
            raise ContractError("level kind must be 'add' or 'search'")
        require_positive_int(self.level, "level")
        require_text(self.round_label, "round_label")
        _require_number(self.wall_s, "wall_s")
        for name, value in (
            ("requests", self.requests),
            ("ok", self.ok),
            ("failed", self.failed),
            ("failed_timeout", self.failed_timeout),
            ("stragglers", self.stragglers),
            ("sample_count", self.sample_count),
            ("empty_count", self.empty_count),
        ):
            require_nonnegative_int(value, name)
        require_mapping(self.latency, "latency")
        _require_number(self.throughput, "throughput")
        if not 0.0 <= self.empty_rate <= 1.0:
            raise ContractError("empty_rate must be between 0 and 1")
        if not isinstance(self.invalid, bool):
            raise ContractError("invalid must be boolean")
        if not isinstance(self.p999_reliable, bool):
            raise ContractError("p999_reliable must be boolean")
        if any(not isinstance(reason, str) for reason in self.invalid_reasons):
            raise ContractError("invalid_reasons must contain strings")
        if any(not isinstance(message, str) for message in self.errors):
            raise ContractError("errors must contain strings")
        _require_number(self.sla_ms, "sla_ms")

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "level": self.level,
            "round_label": self.round_label,
            "wall_s": self.wall_s,
            "requests": self.requests,
            "ok": self.ok,
            "failed": self.failed,
            "failed_timeout": self.failed_timeout,
            "stragglers": self.stragglers,
            "sample_count": self.sample_count,
            "latency": dict(self.latency),
            "throughput": self.throughput,
            "empty_rate": self.empty_rate,
            "empty_count": self.empty_count,
            "invalid": self.invalid,
            "invalid_reasons": list(self.invalid_reasons),
            "sla_ms": self.sla_ms,
            "errors": list(self.errors),
            "p999_reliable": self.p999_reliable,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PerfLevelResult:
        data = require_mapping(payload, "level")
        reasons = tuple(str(item) for item in data.get("invalid_reasons", ()))
        errors = tuple(str(item) for item in data.get("errors", ()))
        latency = data.get("latency")
        if not isinstance(latency, Mapping):
            raise ContractError("latency must be a mapping")
        return cls(
            kind=str(data["kind"]),
            level=int(data["level"]),
            round_label=str(data["round_label"]),
            wall_s=float(data["wall_s"]),
            requests=int(data["requests"]),
            ok=int(data["ok"]),
            failed=int(data["failed"]),
            failed_timeout=int(data["failed_timeout"]),
            stragglers=int(data["stragglers"]),
            sample_count=int(data["sample_count"]),
            latency=latency,
            throughput=float(data["throughput"]),
            empty_rate=float(data["empty_rate"]),
            empty_count=int(data["empty_count"]),
            invalid=bool(data["invalid"]),
            invalid_reasons=reasons,
            sla_ms=float(data["sla_ms"]),
            errors=errors,
            p999_reliable=bool(data.get("p999_reliable", False)),
        )


@dataclass(frozen=True)
class PerfLadderStop:
    """Safety-valve record written when ascending levels are aborted."""

    after_level: int
    reason: str
    rss_mb: float
    kind: str
    consecutive_fail_levels: Mapping[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "ladder_stop",
            "after_level": self.after_level,
            "reason": self.reason,
            "rss_mb": self.rss_mb,
            "consecutive_fail_levels": dict(self.consecutive_fail_levels),
        }
