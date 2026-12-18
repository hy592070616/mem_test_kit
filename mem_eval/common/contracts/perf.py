"""Vendor-neutral contracts for the perf-profile (concurrency ladder) evaluation."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mem_eval.common.contracts.serialization import (
    ContractError,
    canonical_sha256,
    require_mapping,
    require_nonnegative_int,
    require_optional_text,
    require_positive_int,
    require_sha256,
    require_text,
)

PERF_PROTOCOL = "mem-eval-perf-sut-v1"
PERF_PLAN_VERSION = 1
_LLM_MODES = frozenset({"disabled", "stub"})
_PROCESS_MODELS = frozenset({"in-process", "http"})
_SAFE_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _require_positive_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ContractError(f"{name} must be a positive number")
    return float(value)


def _require_nonnegative_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ContractError(f"{name} must be a non-negative number")
    return float(value)


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ContractError(f"{name} must be boolean")
    return value


def _require_text_list(value: Any, name: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ContractError(f"{name} must be a list of strings")
    items = tuple(value)
    if any(not isinstance(item, str) for item in items):
        raise ContractError(f"{name} must contain strings")
    return items


@dataclass(frozen=True)
class PerfTurn:
    """One corpus turn in the perf protocol's ``speaker / text`` shape."""

    dia_id: str
    session: str
    speaker: str
    text: str
    event_time: str | None = None

    def __post_init__(self) -> None:
        require_text(self.dia_id, "turn dia_id")
        require_text(self.session, "turn session")
        require_text(self.speaker, "turn speaker")
        if not isinstance(self.text, str):
            raise ContractError("turn text must be a string")
        require_optional_text(self.event_time, "turn event_time")

    def to_dict(self) -> dict[str, Any]:
        return {
            "dia_id": self.dia_id,
            "session": self.session,
            "speaker": self.speaker,
            "text": self.text,
            "event_time": self.event_time,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PerfTurn:
        data = require_mapping(payload, "turn")
        return cls(
            dia_id=str(data["dia_id"]),
            session=str(data["session"]),
            speaker=str(data["speaker"]),
            text=data["text"],
            event_time=data.get("event_time"),
        )


@dataclass(frozen=True)
class PerfQA:
    """One retrieval question used for the single-thread guardrail and ladder."""

    conv_id: int
    qa_idx: int
    category: int | str | None
    question: str
    question_sha256: str
    evidence_dia_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        require_nonnegative_int(self.conv_id, "qa conv_id")
        require_nonnegative_int(self.qa_idx, "qa qa_idx")
        if self.category is not None and (
            isinstance(self.category, bool) or not isinstance(self.category, (int, str))
        ):
            raise ContractError("qa category must be an integer, string, or None")
        require_text(self.question, "qa question")
        require_sha256(self.question_sha256, "question_sha256")
        _require_text_list(self.evidence_dia_ids, "evidence_dia_ids")

    def to_dict(self) -> dict[str, Any]:
        return {
            "conv_id": self.conv_id,
            "qa_idx": self.qa_idx,
            "category": self.category,
            "question": self.question,
            "question_sha256": self.question_sha256,
            "evidence_dia_ids": list(self.evidence_dia_ids),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PerfQA:
        data = require_mapping(payload, "qa")
        question = str(data["question"])
        digest = data.get("question_sha256") or hashlib.sha256(question.encode("utf-8")).hexdigest()
        return cls(
            conv_id=int(data["conv_id"]),
            qa_idx=int(data["qa_idx"]),
            category=data.get("category"),
            question=question,
            question_sha256=str(digest),
            evidence_dia_ids=_require_text_list(
                data.get("evidence_dia_ids", []), "evidence_dia_ids"
            ),
        )


def compute_selection_sha256(turns: Sequence[PerfTurn], qa: Sequence[PerfQA]) -> str:
    """Hash the selected turn/QA IDs exactly like the agent-memory perf subset."""
    payload = {
        "turns": [turn.dia_id for turn in turns],
        "qa": [[item.conv_id, item.qa_idx] for item in qa],
    }
    blob = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


@dataclass(frozen=True)
class PerfCorpus:
    """Frozen corpus subset with dataset and selection fingerprints."""

    conv_id: int
    sample_id: str
    turns: tuple[PerfTurn, ...]
    qa: tuple[PerfQA, ...]
    dataset_sha256: str
    selection_sha256: str
    source: str = ""

    def __post_init__(self) -> None:
        require_nonnegative_int(self.conv_id, "corpus conv_id")
        require_text(self.sample_id, "corpus sample_id")
        if not self.turns:
            raise ContractError("corpus must contain turns")
        if not self.qa:
            raise ContractError("corpus must contain qa")
        if any(not isinstance(turn, PerfTurn) for turn in self.turns):
            raise ContractError("corpus turns must be PerfTurn values")
        if any(not isinstance(item, PerfQA) for item in self.qa):
            raise ContractError("corpus qa must be PerfQA values")
        require_sha256(self.dataset_sha256, "dataset_sha256")
        require_sha256(self.selection_sha256, "selection_sha256")
        require_optional_text(self.source, "corpus source")
        actual = compute_selection_sha256(self.turns, self.qa)
        if actual != self.selection_sha256:
            raise ContractError(
                "corpus selection_sha256 does not match turns/qa ("
                f"declared={self.selection_sha256}, computed={actual})"
            )

    @property
    def turns_count(self) -> int:
        return len(self.turns)

    @property
    def qa_count(self) -> int:
        return len(self.qa)

    def to_dict(self) -> dict[str, Any]:
        return {
            "conv_id": self.conv_id,
            "sample_id": self.sample_id,
            "source": self.source,
            "dataset_sha256": self.dataset_sha256,
            "selection_sha256": self.selection_sha256,
            "turns": [turn.to_dict() for turn in self.turns],
            "qa": [item.to_dict() for item in self.qa],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PerfCorpus:
        data = require_mapping(payload, "corpus")
        turns = tuple(PerfTurn.from_dict(item) for item in data["turns"])
        qa = tuple(PerfQA.from_dict(item) for item in data["qa"])
        return cls(
            conv_id=int(data["conv_id"]),
            sample_id=str(data["sample_id"]),
            turns=turns,
            qa=qa,
            dataset_sha256=str(data["dataset_sha256"]),
            selection_sha256=str(data["selection_sha256"]),
            source=str(data.get("source", "")),
        )


@dataclass(frozen=True)
class PerfLoadProfile:
    """Fixed measurement protocol for one perf run (runtime policy, not method)."""

    levels: tuple[int, ...] = (1, 4, 8, 16, 32, 64, 128)
    search_duration_s: float = 60.0
    add_multiplier: int = 10
    sla_ms: float = 60_000.0
    join_grace_s: float = 10.0
    rss_limit_mb: float = 12_288.0
    valve_fail_ratio: float = 0.5
    warmup_turns: int = 2
    rounds: int = 1
    top_k: int = 10
    visibility_timeout_s: float = 30.0

    def __post_init__(self) -> None:
        if not isinstance(self.levels, tuple) or not self.levels:
            raise ContractError("levels must be a non-empty tuple")
        for value in self.levels:
            require_positive_int(value, "level")
        if any(a >= b for a, b in zip(self.levels, self.levels[1:], strict=False)):
            raise ContractError("levels must be strictly increasing")
        _require_positive_number(self.search_duration_s, "search_duration_s")
        require_positive_int(self.add_multiplier, "add_multiplier")
        _require_positive_number(self.sla_ms, "sla_ms")
        _require_nonnegative_number(self.join_grace_s, "join_grace_s")
        _require_positive_number(self.rss_limit_mb, "rss_limit_mb")
        ratio = _require_positive_number(self.valve_fail_ratio, "valve_fail_ratio")
        if ratio > 1.0:
            raise ContractError("valve_fail_ratio must be <= 1")
        require_nonnegative_int(self.warmup_turns, "warmup_turns")
        require_positive_int(self.rounds, "rounds")
        require_positive_int(self.top_k, "top_k")
        if self.top_k > 200:
            raise ContractError("top_k must be between 1 and 200")
        _require_positive_number(self.visibility_timeout_s, "visibility_timeout_s")

    def to_dict(self) -> dict[str, Any]:
        return {
            "levels": list(self.levels),
            "search_duration_s": self.search_duration_s,
            "add_multiplier": self.add_multiplier,
            "sla_ms": self.sla_ms,
            "join_grace_s": self.join_grace_s,
            "rss_limit_mb": self.rss_limit_mb,
            "valve_fail_ratio": self.valve_fail_ratio,
            "warmup_turns": self.warmup_turns,
            "rounds": self.rounds,
            "top_k": self.top_k,
            "visibility_timeout_s": self.visibility_timeout_s,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PerfLoadProfile:
        data = require_mapping(payload, "load")
        levels = data.get("levels", (1, 4, 8, 16, 32, 64, 128))
        if not isinstance(levels, (list, tuple)) or any(
            isinstance(value, bool) or not isinstance(value, int) for value in levels
        ):
            raise ContractError("levels must be a list of integers")
        return cls(
            levels=tuple(levels),
            search_duration_s=float(data.get("search_duration_s", 60.0)),
            add_multiplier=int(data.get("add_multiplier", 10)),
            sla_ms=float(data.get("sla_ms", 60_000.0)),
            join_grace_s=float(data.get("join_grace_s", 10.0)),
            rss_limit_mb=float(data.get("rss_limit_mb", 12_288.0)),
            valve_fail_ratio=float(data.get("valve_fail_ratio", 0.5)),
            warmup_turns=int(data.get("warmup_turns", 2)),
            rounds=int(data.get("rounds", 1)),
            top_k=int(data.get("top_k", 10)),
            visibility_timeout_s=float(data.get("visibility_timeout_s", 30.0)),
        )


@dataclass(frozen=True)
class PerfGatewayProfile:
    """Shared model-gateway deployment profile; endpoint is recorded, not hashed."""

    base_url: str
    model: str
    dimensions: int
    digest: str
    workers: int = 1
    batch_max: int = 16
    batch_window_s: float = 0.02
    max_length: int = 1024
    backlog: int = 256
    chat_stub: bool = True
    cache_disabled: bool = True
    retry_disabled: bool = True

    def __post_init__(self) -> None:
        require_text(self.base_url, "gateway base_url")
        require_text(self.model, "gateway model")
        require_positive_int(self.dimensions, "gateway dimensions")
        require_text(self.digest, "gateway digest")
        require_positive_int(self.workers, "gateway workers")
        require_positive_int(self.batch_max, "gateway batch_max")
        _require_positive_number(self.batch_window_s, "gateway batch_window_s")
        require_positive_int(self.max_length, "gateway max_length")
        require_positive_int(self.backlog, "gateway backlog")
        _require_bool(self.chat_stub, "gateway chat_stub")
        _require_bool(self.cache_disabled, "gateway cache_disabled")
        _require_bool(self.retry_disabled, "gateway retry_disabled")

    @property
    def fingerprint(self) -> str:
        payload = {
            "schema_version": 1,
            **{key: value for key, value in self.to_dict().items() if key != "base_url"},
        }
        return canonical_sha256(payload)

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url,
            "model": self.model,
            "dimensions": self.dimensions,
            "digest": self.digest,
            "workers": self.workers,
            "batch_max": self.batch_max,
            "batch_window_s": self.batch_window_s,
            "max_length": self.max_length,
            "backlog": self.backlog,
            "chat_stub": self.chat_stub,
            "cache_disabled": self.cache_disabled,
            "retry_disabled": self.retry_disabled,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PerfGatewayProfile:
        data = require_mapping(payload, "gateway")
        return cls(
            base_url=str(data["base_url"]),
            model=str(data["model"]),
            dimensions=int(data["dimensions"]),
            digest=str(data["digest"]),
            workers=int(data.get("workers", 1)),
            batch_max=int(data.get("batch_max", 16)),
            batch_window_s=float(data.get("batch_window_s", 0.02)),
            max_length=int(data.get("max_length", 1024)),
            backlog=int(data.get("backlog", 256)),
            chat_stub=bool(data.get("chat_stub", True)),
            cache_disabled=bool(data.get("cache_disabled", True)),
            retry_disabled=bool(data.get("retry_disabled", True)),
        )


@dataclass(frozen=True)
class PerfComparability:
    """Declared fairness dimensions that must be printed before any comparison."""

    version: str
    backend: str
    embedding_model: str
    embedding_dimensions: int
    embedding_digest: str
    llm_mode: str
    rerank_enabled: bool
    process_model: str
    async_index: bool
    retrieval_api: str
    write_api: str
    write_contains_embedding: bool
    cache_disabled: bool
    retry_disabled: bool
    reset_semantics: str
    embedding_via_gateway: bool = True
    thread_model: str = ""
    notes: str = ""

    def __post_init__(self) -> None:
        for name, value in (
            ("version", self.version),
            ("backend", self.backend),
            ("embedding_model", self.embedding_model),
            ("embedding_digest", self.embedding_digest),
            ("retrieval_api", self.retrieval_api),
            ("write_api", self.write_api),
            ("reset_semantics", self.reset_semantics),
        ):
            require_text(value, name)
        require_positive_int(self.embedding_dimensions, "embedding_dimensions")
        if self.llm_mode not in _LLM_MODES:
            raise ContractError("llm_mode must be 'disabled' or 'stub'")
        if self.process_model not in _PROCESS_MODELS:
            raise ContractError("process_model must be 'in-process' or 'http'")
        for flag_name, flag in (
            ("rerank_enabled", self.rerank_enabled),
            ("async_index", self.async_index),
            ("write_contains_embedding", self.write_contains_embedding),
            ("cache_disabled", self.cache_disabled),
            ("retry_disabled", self.retry_disabled),
            ("embedding_via_gateway", self.embedding_via_gateway),
        ):
            _require_bool(flag, flag_name)
        require_optional_text(self.thread_model, "thread_model")
        require_optional_text(self.notes, "notes")

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "backend": self.backend,
            "embedding_model": self.embedding_model,
            "embedding_dimensions": self.embedding_dimensions,
            "embedding_digest": self.embedding_digest,
            "llm_mode": self.llm_mode,
            "rerank_enabled": self.rerank_enabled,
            "process_model": self.process_model,
            "async_index": self.async_index,
            "retrieval_api": self.retrieval_api,
            "write_api": self.write_api,
            "write_contains_embedding": self.write_contains_embedding,
            "cache_disabled": self.cache_disabled,
            "retry_disabled": self.retry_disabled,
            "reset_semantics": self.reset_semantics,
            "embedding_via_gateway": self.embedding_via_gateway,
            "thread_model": self.thread_model,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PerfComparability:
        data = require_mapping(payload, "comparability")
        return cls(
            version=str(data["version"]),
            backend=str(data["backend"]),
            embedding_model=str(data["embedding_model"]),
            embedding_dimensions=int(data["embedding_dimensions"]),
            embedding_digest=str(data["embedding_digest"]),
            llm_mode=str(data["llm_mode"]),
            rerank_enabled=bool(data["rerank_enabled"]),
            process_model=str(data["process_model"]),
            async_index=bool(data["async_index"]),
            retrieval_api=str(data["retrieval_api"]),
            write_api=str(data["write_api"]),
            write_contains_embedding=bool(data["write_contains_embedding"]),
            cache_disabled=bool(data["cache_disabled"]),
            retry_disabled=bool(data["retry_disabled"]),
            reset_semantics=str(data["reset_semantics"]),
            embedding_via_gateway=bool(data.get("embedding_via_gateway", True)),
            thread_model=str(data.get("thread_model", "")),
            notes=str(data.get("notes", "")),
        )


@dataclass(frozen=True)
class PerfSUTTarget:
    """HTTP endpoint of a perf-service SUT."""

    kind: str
    base_url: str
    token_env: str = ""
    timeout_s: float = 300.0
    expected_protocol: str = PERF_PROTOCOL

    def __post_init__(self) -> None:
        require_text(self.kind, "sut kind")
        require_text(self.base_url, "sut base_url")
        if not self.base_url.startswith(("http://", "https://")):
            raise ContractError("sut base_url must start with http:// or https://")
        require_optional_text(self.token_env, "sut token_env")
        _require_positive_number(self.timeout_s, "sut timeout_s")
        if self.expected_protocol != PERF_PROTOCOL:
            raise ContractError(f"sut expected_protocol must be {PERF_PROTOCOL}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "base_url": self.base_url,
            "token_env": self.token_env,
            "timeout_s": self.timeout_s,
            "expected_protocol": self.expected_protocol,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PerfSUTTarget:
        data = require_mapping(payload, "sut")
        return cls(
            kind=str(data["kind"]),
            base_url=str(data["base_url"]),
            token_env=str(data.get("token_env", "")),
            timeout_s=float(data.get("timeout_s", 300.0)),
            expected_protocol=str(data.get("expected_protocol", PERF_PROTOCOL)),
        )


def perf_measurement_fingerprint(
    corpus: PerfCorpus,
    load: PerfLoadProfile,
    gateway: PerfGatewayProfile,
) -> str:
    """Identity of the measurement protocol, corpus, and shared model gateway."""
    return canonical_sha256(
        {
            "schema_version": 1,
            "protocol": PERF_PROTOCOL,
            "corpus": {
                "dataset_sha256": corpus.dataset_sha256,
                "selection_sha256": corpus.selection_sha256,
            },
            "load": load.to_dict(),
            "gateway": gateway.fingerprint,
        }
    )


@dataclass(frozen=True)
class PerfPlan:
    """Complete, serializable plan for one perf-profile run."""

    run_id: str
    system: str
    corpus: PerfCorpus
    load: PerfLoadProfile
    gateway: PerfGatewayProfile
    sut: PerfSUTTarget
    label: str = ""
    plan_version: int = PERF_PLAN_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.run_id, str) or not _SAFE_RUN_ID.fullmatch(self.run_id):
            raise ContractError("run_id must match [A-Za-z0-9][A-Za-z0-9._-]{0,127}")
        require_text(self.system, "system")
        require_optional_text(self.label, "label")
        if self.plan_version != PERF_PLAN_VERSION:
            raise ContractError(f"plan_version must be {PERF_PLAN_VERSION}")

    @property
    def measurement_fingerprint(self) -> str:
        return perf_measurement_fingerprint(self.corpus, self.load, self.gateway)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_version": self.plan_version,
            "run_id": self.run_id,
            "system": self.system,
            "label": self.label,
            "corpus": self.corpus.to_dict(),
            "load": self.load.to_dict(),
            "gateway": self.gateway.to_dict(),
            "sut": self.sut.to_dict(),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PerfPlan:
        data = require_mapping(payload, "plan")
        return cls(
            plan_version=int(data.get("plan_version", PERF_PLAN_VERSION)),
            run_id=str(data["run_id"]),
            system=str(data["system"]),
            label=str(data.get("label", "")),
            corpus=PerfCorpus.from_dict(data["corpus"]),
            load=PerfLoadProfile.from_dict(data["load"]),
            gateway=PerfGatewayProfile.from_dict(data["gateway"]),
            sut=PerfSUTTarget.from_dict(data["sut"]),
        )
