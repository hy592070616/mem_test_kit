"""Unit tests for the bench effect metrics (session/event/rank distribution)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mem_eval.common.contracts.benchmark import TaskFamily
from mem_eval.metrics.report_scoring import event_metrics
from mem_eval_workbench.bench import effect, executor, executor_cli

REQUIRED_EFFECT_KEYS = {
    "recall@10",
    "precision@10",
    "hit@10",
    "ndcg@10",
    "mrr",
    "session_recall@10",
    "first_relevant_session_rank",
    "rank_distribution",
    "graded_events",
    "graded_sessions",
}


def _corpus() -> dict[str, Any]:
    turns = [
        {
            "dia_id": f"D{session}:{idx}",
            "session": f"session_{session}",
            "speaker": "Alice",
            "text": f"turn content {session}-{idx}",
            "event_time": "2023-05-08T13:56:00+00:00",
        }
        for session in range(1, 7)
        for idx in range(1, 19)
    ]
    qa = [
        {
            "conv_id": 0,
            "qa_idx": idx,
            "category": 1,
            "question": f"question {idx}",
            "question_sha256": f"{idx:064d}",
            "evidence_dia_ids": [f"D{(idx % 6) + 1}:{(idx % 5) + 1}"],
        }
        for idx in range(12)
    ]
    return {
        "source": "fake-corpus",
        "dataset_sha256": "0" * 64,
        "conv_id": 0,
        "sample_id": "fake",
        "selection_sha256": "0" * 64,
        "turns": turns,
        "qa": qa,
    }


def _all_ids() -> list[str]:
    return [f"D{session}:{idx}" for session in range(1, 7) for idx in range(1, 19)]


def _happy_rows(corpus: dict[str, Any]) -> list[dict[str, Any]]:
    all_ids = _all_ids()
    rows: list[dict[str, Any]] = []
    for qa in corpus["qa"]:
        gold = qa["evidence_dia_ids"][0]
        ranked = [gold] + [dia for dia in all_ids if dia != gold][:9]
        rows.append({"qa_idx": qa["qa_idx"], "top10_event_ids": ranked})
    return rows


def _acceptance_errors(effect_block: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    missing = sorted(REQUIRED_EFFECT_KEYS - set(effect_block))
    if missing:
        errors.append(f"missing effect keys: {missing}")
    if effect_block.get("ndcg@10") is None:
        errors.append("ndcg@10 must not be None (events_by_item must stay None)")
    if effect_block.get("graded_events") != 12:
        errors.append(f"graded_events must be 12, got {effect_block.get('graded_events')!r}")
    if effect_block.get("graded_sessions") != 12:
        errors.append(f"graded_sessions must be 12, got {effect_block.get('graded_sessions')!r}")
    if effect_block.get("precision_denominator") != "cutoff":
        errors.append("precision_denominator must be 'cutoff'")
    if effect_block.get("precision_cutoff") != 10:
        errors.append("precision_cutoff must be 10")
    return errors


def test_effect_happy_path_fields_and_metrics() -> None:
    corpus = _corpus()
    result = effect.compute_effect(corpus, _happy_rows(corpus))

    assert result["effect_unavailable"] is False
    assert _acceptance_errors(result) == []
    assert set(result) >= REQUIRED_EFFECT_KEYS
    assert result["ndcg@10"] == pytest.approx(1.0)
    assert result["recall@10"] == pytest.approx(1.0)
    assert result["precision@10"] == pytest.approx(0.1)  # 1 hit / cutoff 10
    assert result["hit@10"] == pytest.approx(1.0)
    assert result["mrr"] == pytest.approx(1.0)
    assert result["session_recall@10"] == pytest.approx(1.0)
    assert result["graded_events"] == 12
    assert result["graded_sessions"] == 12
    assert result["rank_distribution"]["1"] == 12
    assert result["first_relevant_session_rank"]["count"] == 12
    assert result["first_relevant_session_rank"]["avg"] == pytest.approx(1.0)
    assert result["qa_count"] == 12
    assert result["restored_qa_count"] == 12
    assert result["event_id_coverage"] == pytest.approx(1.0)
    assert result["precision_denominator"] == "cutoff"
    assert result["precision_cutoff"] == 10
    assert "cutoff" in result["precision_denominator_note"]


def test_precision_uses_cutoff_denominator_not_returned_count() -> None:
    corpus = _corpus()
    rows = []
    for qa in corpus["qa"]:
        gold = qa["evidence_dia_ids"][0]
        other = "D6:18" if gold != "D6:18" else "D6:17"
        rows.append({"qa_idx": qa["qa_idx"], "top10_event_ids": [gold, other]})
    result = effect.compute_effect(corpus, rows)

    assert result["precision@10"] == pytest.approx(0.1)
    assert result["precision@10"] != pytest.approx(0.5)  # not 1 hit / 2 returned
    assert result["precision_denominator"] == "cutoff"
    assert result["precision_cutoff"] == 10


def test_build_evaluations_contract_shape() -> None:
    corpus = _corpus()
    rows = _happy_rows(corpus)
    evaluations = effect.build_evaluations(corpus, rows)

    assert len(evaluations) == 12
    first = evaluations[0]
    assert first.query_id == "qa-0"
    assert first.top_k == 10
    assert first.canonical_family is TaskFamily.SINGLE_FACT_RECALL
    assert first.relevant_event_ids == ("D1:1",)
    assert first.ranked_event_ids == tuple(rows[0]["top10_event_ids"])
    assert first.gold_session_ids == ("session_1",)
    assert len(first.returned_session_ids) == len(first.ranked_event_ids)
    assert all(
        len(sessions) == 1 and sessions[0].startswith("session_")
        for sessions in first.returned_session_ids
    )
    assert all(item.events_by_item is None for item in evaluations)
    assert all(item.sessions_by_item is None for item in evaluations)


def test_duplicate_returned_ids_collapse_to_first_rank() -> None:
    corpus = _corpus()
    rows = _happy_rows(corpus)
    gold = corpus["qa"][0]["evidence_dia_ids"][0]
    rows[0]["top10_event_ids"] = [gold, gold, "D2:1", gold, "D2:2"]
    evaluations = effect.build_evaluations(corpus, rows)

    assert evaluations[0].ranked_event_ids == (gold, "D2:1", "D2:2")
    assert len(evaluations[0].returned_session_ids) == 3


def test_failure_injection_events_by_item_not_none_nulls_ndcg() -> None:
    corpus = _corpus()
    rows = _happy_rows(corpus)
    good = effect.compute_effect(corpus, rows)
    assert _acceptance_errors(good) == []
    evaluations = effect.build_evaluations(corpus, rows)
    bad_evaluations = [
        replace(item, events_by_item=tuple((event_id,) for event_id in item.ranked_event_ids))
        for item in evaluations
    ]
    bad_metrics = event_metrics(bad_evaluations, cutoff=10)

    assert bad_metrics["ndcg@10"] is None
    bad_effect = {**good, **bad_metrics}
    errors = _acceptance_errors(bad_effect)
    assert any("ndcg@10" in error for error in errors)


def test_failure_injection_empty_source_event_ids_marks_effect_unavailable() -> None:
    corpus = _corpus()
    all_empty = [{"qa_idx": qa["qa_idx"], "top10_event_ids": []} for qa in corpus["qa"]]
    missing_key = [{"qa_idx": qa["qa_idx"]} for qa in corpus["qa"]]

    for rows in (all_empty, missing_key, []):
        result = effect.compute_effect(corpus, rows)
        assert result["effect_unavailable"] is True
        assert isinstance(result["reason"], str) and result["reason"]
        assert result["restored_qa_count"] == 0
        assert "recall@10" not in result
        assert "precision@10" not in result
        assert "ndcg@10" not in result


def test_partial_restore_reports_coverage() -> None:
    corpus = _corpus()
    rows = _happy_rows(corpus)
    qa_idx = rows[3]["qa_idx"]
    rows[3] = {"qa_idx": qa_idx, "top10_event_ids": []}
    result = effect.compute_effect(corpus, rows)

    assert result["effect_unavailable"] is False
    assert result["qa_count"] == 12
    assert result["restored_qa_count"] == 11
    assert result["unrestored_qa_indices"] == [qa_idx]
    assert result["event_id_coverage"] == pytest.approx(11 / 12)
    assert result["graded_events"] == 12
    assert result["ndcg@10"] is not None
    assert result["recall@10"] == pytest.approx(11 / 12)


def test_aborted_summary_path_unchanged(tmp_path: Path) -> None:
    params = executor.BenchParams(run_id="t20-unit", system="agent_memory")
    harness = SimpleNamespace(out_dir=tmp_path, rss_sampler=None)
    executor_cli._write_aborted_summary(params, harness, "boom", budget=False)

    payload = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert payload["error"] == "boom"
    assert payload["budget_exceeded"] is False
    assert payload["warnings"] == ["run aborted: boom"]
