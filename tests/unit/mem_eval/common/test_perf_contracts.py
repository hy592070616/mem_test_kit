"""Unit tests for perf-profile contracts and measurement identity."""

from __future__ import annotations

import pytest

from mem_eval.common.contracts.perf import (
    PERF_PROTOCOL,
    PerfComparability,
    PerfCorpus,
    PerfGatewayProfile,
    PerfLoadProfile,
    PerfPlan,
    PerfQA,
    PerfSUTTarget,
    PerfTurn,
    compute_selection_sha256,
)
from mem_eval.common.contracts.serialization import ContractError


def _corpus() -> PerfCorpus:
    turns = (
        PerfTurn("D1:1", "session_1", "Caroline", "hello", "2023-05-08T13:56:00+00:00"),
        PerfTurn("D1:2", "session_1", "Melanie", "hi", None),
    )
    qa = (
        PerfQA(
            conv_id=0,
            qa_idx=1,
            category=1,
            question="what did Caroline say?",
            question_sha256="a" * 64,
            evidence_dia_ids=("D1:1",),
        ),
    )
    return PerfCorpus(
        conv_id=0,
        sample_id="sample_0",
        turns=turns,
        qa=qa,
        dataset_sha256="b" * 64,
        selection_sha256=compute_selection_sha256(turns, qa),
    )


def _gateway() -> PerfGatewayProfile:
    return PerfGatewayProfile(
        base_url="http://127.0.0.1:8100",
        model="bge-m3",
        dimensions=1024,
        digest="local-bge-m3",
        workers=1,
        batch_max=16,
        batch_window_s=0.02,
        max_length=1024,
        backlog=256,
    )


def _plan() -> PerfPlan:
    return PerfPlan(
        run_id="perf-selftest-1",
        system="selftest",
        corpus=_corpus(),
        load=PerfLoadProfile(levels=(1, 4), search_duration_s=1.0, add_multiplier=2),
        gateway=_gateway(),
        sut=PerfSUTTarget(kind="selftest", base_url="http://127.0.0.1:8200"),
    )


def test_corpus_round_trip_and_hash() -> None:
    corpus = _corpus()
    again = PerfCorpus.from_dict(corpus.to_dict())
    assert again == corpus
    assert again.turns_count == 2
    assert again.qa_count == 1


def test_corpus_rejects_selection_hash_mismatch() -> None:
    corpus = _corpus()
    payload = corpus.to_dict()
    payload["selection_sha256"] = "c" * 64
    with pytest.raises(ContractError, match="selection_sha256"):
        PerfCorpus.from_dict(payload)


def test_load_profile_validates_levels_and_ranges() -> None:
    with pytest.raises(ContractError, match="levels"):
        PerfLoadProfile(levels=(4, 1))
    with pytest.raises(ContractError, match="levels"):
        PerfLoadProfile(levels=(1, 1))
    with pytest.raises(ContractError, match="search_duration_s"):
        PerfLoadProfile(search_duration_s=0)
    with pytest.raises(ContractError, match="valve_fail_ratio"):
        PerfLoadProfile(valve_fail_ratio=1.5)


def test_gateway_fingerprint_ignores_endpoint() -> None:
    first = _gateway()
    second = PerfGatewayProfile.from_dict({**first.to_dict(), "base_url": "http://127.0.0.1:9999"})
    assert first.fingerprint == second.fingerprint
    changed = PerfGatewayProfile.from_dict({**first.to_dict(), "batch_max": 32})
    assert changed.fingerprint != first.fingerprint


def test_plan_round_trip_and_measurement_identity() -> None:
    plan = _plan()
    again = PerfPlan.from_dict(plan.to_dict())
    assert again == plan
    assert plan.sut.expected_protocol == PERF_PROTOCOL
    moved = PerfPlan.from_dict(
        {**plan.to_dict(), "sut": {**plan.sut.to_dict(), "base_url": "http://127.0.0.1:9999"}}
    )
    assert moved.measurement_fingerprint == plan.measurement_fingerprint
    changed = PerfPlan.from_dict({**plan.to_dict(), "load": {**plan.load.to_dict(), "top_k": 5}})
    assert changed.measurement_fingerprint != plan.measurement_fingerprint


def test_comparability_requires_declared_fairness_fields() -> None:
    value = PerfComparability(
        version="1.0.0",
        backend="sqlite",
        embedding_model="bge-m3",
        embedding_dimensions=1024,
        embedding_digest="local-bge-m3",
        llm_mode="disabled",
        rerank_enabled=False,
        process_model="in-process",
        async_index=False,
        retrieval_api="search",
        write_api="add",
        write_contains_embedding=True,
        cache_disabled=True,
        retry_disabled=True,
        reset_semantics="clear-and-assert-zero",
    )
    assert PerfComparability.from_dict(value.to_dict()) == value
    with pytest.raises(ContractError, match="llm_mode"):
        PerfComparability.from_dict({**value.to_dict(), "llm_mode": "real"})


def test_turn_and_qa_validate_fields() -> None:
    with pytest.raises(ContractError, match="text"):
        PerfTurn("D1:1", "s", "speaker", 3)
    with pytest.raises(ContractError, match="question_sha256"):
        PerfQA(0, 1, 1, "q", "not-a-sha", ())
