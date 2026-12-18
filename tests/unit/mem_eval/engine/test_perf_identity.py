"""Unit tests for perf-profile run identity fingerprints."""

from __future__ import annotations

from mem_eval.common.contracts.perf import (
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
from mem_eval.engine.perf.identity import build_perf_run_identity


def _plan(**overrides: object) -> PerfPlan:
    turns = (PerfTurn("D1:1", "s1", "Caroline", "hello"),)
    qa = (PerfQA(0, 1, 1, "hello?", "a" * 64, ("D1:1",)),)
    corpus = PerfCorpus(
        0,
        "sample_0",
        turns,
        qa,
        "b" * 64,
        compute_selection_sha256(turns, qa),
    )
    gateway = PerfGatewayProfile(
        base_url="http://127.0.0.1:8100",
        model="bge-m3",
        dimensions=1024,
        digest="local-bge-m3",
    )
    values = {
        "run_id": "perf-identity-1",
        "system": "selftest",
        "corpus": corpus,
        "load": PerfLoadProfile(levels=(1, 2), search_duration_s=0.1, add_multiplier=1),
        "gateway": gateway,
        "sut": PerfSUTTarget(kind="selftest", base_url="http://127.0.0.1:8200"),
    }
    values.update(overrides)
    return PerfPlan(**values)


def _comparability(**overrides: object) -> PerfComparability:
    values: dict[str, object] = {
        "version": "1.0.0",
        "backend": "memory",
        "embedding_model": "bge-m3",
        "embedding_dimensions": 1024,
        "embedding_digest": "local-bge-m3",
        "llm_mode": "disabled",
        "rerank_enabled": False,
        "process_model": "http",
        "async_index": False,
        "retrieval_api": "search",
        "write_api": "add",
        "write_contains_embedding": True,
        "cache_disabled": True,
        "retry_disabled": True,
        "reset_semantics": "clear-and-assert-zero",
    }
    values.update(overrides)
    return PerfComparability(**values)


_ENVIRONMENT = {
    "platform": "linux",
    "machine": "x86_64",
    "cpu_count": 16,
    "mem_total_mb": 30720,
}


def test_identity_is_stable_and_ignores_sut_endpoint() -> None:
    plan = _plan()
    first = build_perf_run_identity(plan, _comparability(), _ENVIRONMENT)
    moved = build_perf_run_identity(
        _plan(sut=PerfSUTTarget(kind="selftest", base_url="http://127.0.0.1:9999")),
        _comparability(),
        _ENVIRONMENT,
    )
    assert first == moved
    assert first.run_id == "perf-identity-1"
    assert first.measurement_fingerprint == plan.measurement_fingerprint


def test_identity_changes_with_method_deployment_and_measurement() -> None:
    plan = _plan()
    base = build_perf_run_identity(plan, _comparability(), _ENVIRONMENT)
    other_method = build_perf_run_identity(
        plan,
        _comparability(version="2.0.0"),
        _ENVIRONMENT,
    )
    other_deploy = build_perf_run_identity(
        plan,
        _comparability(),
        {**_ENVIRONMENT, "cpu_count": 8},
    )
    other_measure = build_perf_run_identity(
        _plan(load=PerfLoadProfile(levels=(1, 4), search_duration_s=0.1, add_multiplier=1)),
        _comparability(),
        _ENVIRONMENT,
    )
    assert other_method.method_fingerprint != base.method_fingerprint
    assert other_deploy.deployment_fingerprint != base.deployment_fingerprint
    assert other_measure.measurement_fingerprint != base.measurement_fingerprint
