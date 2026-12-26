"""Unit tests for the machine-readable bench caveats and concurrency limits (todo 22)."""

from __future__ import annotations

from typing import Any

from mem_eval_workbench.bench import caveats, executor, executor_stats
from mem_eval_workbench.server.services import bench_queries

REQUIRED_CODES = (
    "ASYNC_WRITE_SEMANTICS_EQUIVALENT",
    "RERANK_ASSEMBLY_TIME_PER_ARM",
    "NO_HISTORICAL_COMPARABILITY",
    "SINGLE_ROUND",
    "CORPUS_EXTENDED_SESSION_1_6",
    "ZERO_LLM_NOT_PRODUCTION",
    "EFFECT_SAMPLE_12_QA",
    "GATEWAY_SHARED_BOTTLENECK",
    "CORPUS_ANSWER_ABSENT",
    "RETRIEVAL_MODE_ASYMMETRY",
    "STORE_GROWS_ACROSS_LEVELS",
)


def _stats() -> dict[str, Any]:
    return {
        "n": 1,
        "mean": 10.0,
        "p50": 10.0,
        "p95": 10.0,
        "p99": 10.0,
        "min": 10.0,
        "max": 10.0,
        "stdev": 0.0,
        "failed": 0,
        "empty_rate": 0.0,
    }


def _report(**overrides: Any) -> executor.ObjectReport:
    fields: dict[str, Any] = {
        "info": {"version": "test"},
        "corpus_summary": {"qa": 12, "turns": 108},
        "write_stats": _stats(),
        "search_stats": _stats(),
        "search_rows": [],
        "entries": [],
        "ladder_stops": [],
        "warnings": [],
        "cleanup": {"final_delete_ok": True, "error": None},
        "estimate": {"within_budget": True},
        "warmup_vis_ms": 1.0,
        "warmup_vis_hit": True,
        "rss_peak": 1.0,
        "raw_files": {},
        "effect": {"effect_unavailable": False},
    }
    fields.update(overrides)
    return executor.ObjectReport(**fields)


# ------------------------------------------------------------------ caveats
def test_caveat_codes_cover_required_set_and_are_unique() -> None:
    assert len(caveats.CAVEAT_CODES) == len(set(caveats.CAVEAT_CODES))
    assert set(REQUIRED_CODES) == set(caveats.CAVEAT_CODES)
    assert len(caveats.CAVEAT_CODES) == 11

    items = caveats.caveats_for(rounds=1, qa_count=12)
    assert [item["code"] for item in items] == list(caveats.CAVEAT_CODES)
    assert set(REQUIRED_CODES) == {item["code"] for item in items}
    for item in items:
        assert item["code"].strip()
        assert item["message"].strip()
    assert caveats.validate_caveats(items) == []


def test_caveats_messages_reflect_rounds_and_qa_count() -> None:
    single = {c["code"]: c["message"] for c in caveats.caveats_for(rounds=1, qa_count=12)}
    multi = {c["code"]: c["message"] for c in caveats.caveats_for(rounds=3, qa_count=12)}
    assert "rounds=1" in single["SINGLE_ROUND"]
    assert "rounds=3" in multi["SINGLE_ROUND"]
    assert "8.3%" in single["EFFECT_SAMPLE_12_QA"]
    three_qa = {c["code"]: c["message"] for c in caveats.caveats_for(rounds=1, qa_count=3)}
    assert "33.3%" in three_qa["EFFECT_SAMPLE_12_QA"]


def test_rerank_assembly_time_caveat_message() -> None:
    messages = {c["code"]: c["message"] for c in caveats.caveats_for(rounds=1, qa_count=12)}
    message = messages["RERANK_ASSEMBLY_TIME_PER_ARM"]
    assert "装配" in message
    assert "每臂" in message
    assert "检索期" in message


def test_validate_caveats_failure_injection() -> None:
    assert caveats.validate_caveats("not-a-list") != []
    assert caveats.validate_caveats([{"code": "", "message": "x"}]) != []
    assert caveats.validate_caveats([{"code": "X", "message": " "}]) != []
    assert caveats.validate_caveats(["not-an-object"]) != []

    items = caveats.caveats_for(rounds=1, qa_count=12)
    duplicated = [*items, dict(items[0])]
    assert any("重复" in err for err in caveats.validate_caveats(duplicated))

    missing = [item for item in items if item["code"] != "SINGLE_ROUND"]
    assert any("SINGLE_ROUND" in err for err in caveats.validate_caveats(missing))

    missing_rerank = [item for item in items if item["code"] != "RERANK_ASSEMBLY_TIME_PER_ARM"]
    assert any(
        "RERANK_ASSEMBLY_TIME_PER_ARM" in err for err in caveats.validate_caveats(missing_rerank)
    )


def test_unknown_caveat_code_is_preserved_and_accepted() -> None:
    items = caveats.caveats_for(rounds=1, qa_count=12)
    items.append({"code": "FUTURE_UNKNOWN_CODE", "message": "future caveat"})
    assert caveats.validate_caveats(items) == []

    merged = bench_queries._merge_items(
        [{"caveats": items}, {"caveats": [{"code": "FUTURE_UNKNOWN_CODE", "message": "future"}]}],
        "caveats",
        key="code",
    )
    by_code = {item["code"]: item for item in merged}
    assert by_code["FUTURE_UNKNOWN_CODE"]["message"] == "future caveat"
    assert len(merged) == len(items)


# ------------------------------------------------------ concurrency limits
def test_concurrency_limits_fields_complete() -> None:
    limits = caveats.concurrency_limits()
    assert limits
    for item in limits:
        assert set(item) == {"system", "source", "evidence"}
        assert item["system"].strip()
        assert item["source"].strip()
        assert item["source"] != caveats.UNVERIFIED
        assert item["evidence"].strip()
    assert caveats.validate_concurrency_limits(limits) == []
    systems = {item["system"] for item in limits}
    assert {"memos", "agent_memory", "mem0", "hy_memory", "gateway"} <= systems
    memos = next(item for item in limits if item["system"] == "memos")
    assert "uvicorn" in memos["evidence"] and "--workers" in memos["evidence"]


def test_unverified_requires_empty_evidence() -> None:
    good = [{"system": "mystery", "source": caveats.UNVERIFIED, "evidence": ""}]
    assert caveats.validate_concurrency_limits(good) == []

    injected = [{"system": "mystery", "source": caveats.UNVERIFIED, "evidence": "fabricated"}]
    errors = caveats.validate_concurrency_limits(injected)
    assert errors and any("未验证" in err for err in errors)


def test_verified_source_requires_non_empty_evidence() -> None:
    injected = [{"system": "mystery", "source": "compose/foo.yml:1", "evidence": ""}]
    errors = caveats.validate_concurrency_limits(injected)
    assert errors and any("evidence" in err for err in errors)

    blank = [{"system": "mystery", "source": "compose/foo.yml:1", "evidence": "   "}]
    assert caveats.validate_concurrency_limits(blank) != []


def test_validate_concurrency_limits_shape_errors() -> None:
    assert caveats.validate_concurrency_limits("nope") != []
    assert (
        caveats.validate_concurrency_limits([{"system": "", "source": "s", "evidence": "e"}]) != []
    )
    assert (
        caveats.validate_concurrency_limits([{"system": "s", "source": "", "evidence": "e"}]) != []
    )
    assert (
        caveats.validate_concurrency_limits([{"system": "s", "source": "s", "evidence": 3}]) != []
    )


# ------------------------------------------------------------ build_summary
def test_build_summary_includes_caveats_and_concurrency_limits() -> None:
    params = executor.BenchParams(run_id="t22-unit", system="agent_memory")
    summary = executor.build_summary(params, _report())

    assert isinstance(summary["caveats"], list)
    assert isinstance(summary["concurrency_limits"], list)
    assert caveats.validate_caveats(summary["caveats"]) == []
    assert caveats.validate_concurrency_limits(summary["concurrency_limits"]) == []
    assert set(REQUIRED_CODES) <= {item["code"] for item in summary["caveats"]}
    assert "rounds=1" in next(
        item["message"] for item in summary["caveats"] if item["code"] == "SINGLE_ROUND"
    )
    for key in executor_stats.SUMMARY_KEYS:
        assert key in summary
    assert "effect" in summary
