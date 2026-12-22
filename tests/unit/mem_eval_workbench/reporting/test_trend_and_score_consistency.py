"""Cross-layer tests for full-scope case-failure completion and planned-score consistency."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mem_eval_workbench.daily.feishu_report_webhook import baseline_fields
from mem_eval_workbench.daily.runner_index import (
    is_target_report_terminal_ok,
    summarize_report_for_index,
)
from mem_eval_workbench.reporting.daily_report import build_daily_report
from mem_eval_workbench.reporting.diff_extract import extract_run_meta
from mem_eval_workbench.reporting.html_sections import (
    render_kpi_cards_html,
    render_section3_summary_html,
)
from mem_eval_workbench.reporting.markdown import render_daily_report_markdown
from mem_eval_workbench.reporting.migrations import (
    effective_mean_score_percent,
    is_report_complete,
)
from mem_eval_workbench.reporting.summary_builder import build_daily_summary
from mem_eval_workbench.reporting.trend_builder import build_daily_trend, build_period_trend
from mem_eval_workbench.reporting.trend_html import render_daily_trend_html
from mem_eval_workbench.server.services.daily_index import (
    daily_reports_catalog,
    match_daily_baseline,
)
from mem_eval_workbench.server.services.report_projection import (
    extract_report_fields,
    task_report_summary,
)
from tests.unit.mem_eval_workbench.reporting.test_daily_report import _sample_run_data


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _make_report_doc(
    *,
    run_date: str,
    config_group: str,
    completion_reason: str,
    acc_overrides: dict[str, Any],
    questions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    doc = build_daily_report(_sample_run_data(), generated_at=f"{run_date}T12:00:00+08:00")
    s1 = doc["1_test_subject"]
    s1.update(
        {
            "subject_id": "agent_memory",
            "subject_name": "Agent Memory",
            "subject_type": "agent_memory",
            "repository": "https://gitcode.com/openJiuwen/agent-memory.git",
            "ref": "mem2.0",
            "commit": "4c83ebac64aee8c40f16e76dd5d63f7f159ac441",
            "is_official_main": True,
            "run_date": run_date,
            "started_at": f"{run_date}T09:00:00+08:00",
            "completion_reason": completion_reason,
            "selection": {"selection_key": "selection-daily-422"},
        }
    )
    doc["2_config_group"]["config_group"] = config_group
    doc["2_config_group"]["primary_cutoff"] = 50
    doc["2_config_group"]["cutoffs"] = [50]
    s3 = doc["3_question_results_and_accuracy"]
    s3["primary_cutoff"] = 50
    s3["overall_accuracy"].update(
        {
            "planned_questions": 422,
            "succeeded_questions": 422,
            "failed_questions": 0,
            "blocked_questions": 0,
            "incomplete_questions": 0,
            "overall_mean_score": 0.56,
            "overall_mean_score_percent": 56.0,
            "overall_mean_score_planned": 0.56,
            "overall_mean_score_planned_percent": 56.0,
            "by_dataset": [
                {
                    "source_id": "longmemeval",
                    "dataset_name": "LongMemEval",
                    "metric_name": "acc",
                    "planned_questions": 70,
                    "succeeded_questions": 70,
                    "binary_correct": 52,
                    "binary_total": 70,
                    "mean_score": 0.7429,
                }
            ],
            **acc_overrides,
        }
    )
    if questions is not None:
        s3["questions"] = questions
    return doc


def test_is_report_complete_and_effective_score_fail_closed(tmp_path: Path) -> None:
    full_acc = {
        "planned_questions": 422,
        "succeeded_questions": 422,
        "failed_questions": 0,
        "blocked_questions": 0,
        "overall_mean_score": 0.6034,
        "overall_mean_score_percent": 60.34,
        "overall_mean_score_planned_percent": 60.34,
    }
    assert is_report_complete(full_acc, {"completion_reason": "completed"}) is True
    assert is_report_complete(full_acc, None) is True
    assert is_report_complete(full_acc, {"completion_reason": "time_boxed"}) is False
    assert is_report_complete(full_acc, {"completion_reason": "timeout"}) is False
    assert effective_mean_score_percent(full_acc) == 60.34
    assert effective_mean_score_percent({**full_acc, "succeeded_questions": 423}) is None

    case_fail_acc = {
        "planned_questions": 422,
        "succeeded_questions": 416,
        "failed_questions": 2,
        "blocked_questions": 4,
        "overall_mean_score": 0.5817,
        "overall_mean_score_percent": 58.17,
        "overall_mean_score_planned_percent": 57.34,
    }
    assert is_report_complete(case_fail_acc, {"completion_reason": "completed_with_case_failures"})
    assert effective_mean_score_percent(case_fail_acc) == 57.34
    legacy_acc = {
        "planned_questions": 422,
        "succeeded_questions": 416,
        "overall_mean_score": 0.5817,
        "overall_mean_score_percent": 58.17,
    }
    assert effective_mean_score_percent(legacy_acc) == 57.34

    bad_reasons = (
        "",
        "time_boxed",
        "stopped",
        "failed",
        "completed_with_errors",
        "aborted",
        "timeout",
    )
    for bad_reason in bad_reasons:
        assert is_report_complete(case_fail_acc, {"completion_reason": bad_reason}) is False
    assert is_report_complete(case_fail_acc, None) is False

    missing_gap = {**case_fail_acc, "failed_questions": 1, "blocked_questions": 2}
    case_fail_s1 = {"completion_reason": "completed_with_case_failures"}
    assert not is_report_complete(missing_gap, case_fail_s1)

    zero_ok = {
        "planned_questions": 422,
        "succeeded_questions": 0,
        "failed_questions": 422,
        "blocked_questions": 0,
        "overall_mean_score": None,
        "overall_mean_score_percent": None,
        "overall_mean_score_planned_percent": 0.0,
    }
    assert not is_report_complete(zero_ok, {"completion_reason": "completed_with_case_failures"})
    assert effective_mean_score_percent(zero_ok) is None

    bool_counts = {
        "planned_questions": True,
        "succeeded_questions": True,
        "failed_questions": False,
        "blocked_questions": False,
    }
    assert is_report_complete(bool_counts, {"completion_reason": "completed"}) is False

    # Corrupted run-status.json or explicit completion_reason=completed_with_errors fails closed.
    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    (corrupt_dir / "run-status.json").write_text("{bad json", encoding="utf-8")
    assert is_target_report_terminal_ok(case_fail_acc, corrupt_dir) is False
    err_dir = tmp_path / "cwe"
    _write_json(
        err_dir / "run-status.json",
        {"state": "completed_with_errors", "completion_reason": "completed_with_errors"},
    )
    assert is_target_report_terminal_ok(case_fail_acc, err_dir) is False


def test_case_failure_run_consistent_across_trend_summary_diff_workbench_and_feishu(
    tmp_path: Path,
) -> None:
    reports = tmp_path / "reports"
    day1_base = reports / "2026-12-17" / "agent_memory__baseline_top50"
    day1_doc = _make_report_doc(
        run_date="2026-12-17",
        config_group="baseline_top50",
        completion_reason="completed",
        acc_overrides={},
    )
    _write_json(day1_base / "daily_eval_report.json", day1_doc)

    day2 = reports / "2026-12-18_09-27-25"
    day2_base = day2 / "agent_memory__baseline_top50"
    sample_qs = [
        {
            "source_id": "longmemeval",
            "query_id": "q1",
            "top_k": 50,
            "is_primary_cutoff": True,
            "canonical_family": "multi_fact",
            "status": "succeeded",
            "score": 1.0,
        },
        {
            "source_id": "longmemeval",
            "query_id": "q2",
            "top_k": 50,
            "is_primary_cutoff": True,
            "canonical_family": "multi_fact",
            "status": "blocked",
            "score": None,
        },
    ]
    base_doc = _make_report_doc(
        run_date="2026-12-18",
        config_group="baseline_top50",
        completion_reason="completed_with_case_failures",
        acc_overrides={
            "succeeded_questions": 416,
            "failed_questions": 2,
            "blocked_questions": 4,
            "incomplete_questions": 6,
            "overall_mean_score": 0.5817,
            "overall_mean_score_percent": 58.17,
            "overall_mean_score_planned": 0.5734,
            "overall_mean_score_planned_percent": 57.34,
            "by_dataset": [
                {
                    "source_id": "longmemeval",
                    "dataset_name": "LongMemEval",
                    "metric_name": "acc",
                    "planned_questions": 70,
                    "succeeded_questions": 64,
                    "binary_correct": 52,
                    "binary_total": 64,
                    "mean_score": 0.8125,
                }
            ],
        },
        questions=sample_qs,
    )
    _write_json(day2_base / "daily_eval_report.json", base_doc)

    day2_infer = day2 / "agent_memory__infer_false_keyword_top50"
    _write_json(
        day2_infer / "daily_eval_report.json",
        _make_report_doc(
            run_date="2026-12-18",
            config_group="infer_false_keyword_top50",
            completion_reason="completed",
            acc_overrides={
                "overall_mean_score": 0.6034,
                "overall_mean_score_percent": 60.34,
                "overall_mean_score_planned": 0.6034,
                "overall_mean_score_planned_percent": 60.34,
            },
            questions=[
                {**sample_qs[0], "score": 1.0},
                {**sample_qs[1], "status": "succeeded", "score": 1.0},
            ],
        ),
    )

    day2_tb = reports / "2026-12-18_01-00-00" / "agent_memory__timeboxed_top50"
    _write_json(
        day2_tb / "daily_eval_report.json",
        _make_report_doc(
            run_date="2026-12-18",
            config_group="timeboxed_top50",
            completion_reason="time_boxed",
            acc_overrides={
                "succeeded_questions": 200,
                "incomplete_questions": 222,
                "overall_mean_score": 0.7,
                "overall_mean_score_percent": 70.0,
                "overall_mean_score_planned": 0.3318,
                "overall_mean_score_planned_percent": 33.18,
            },
        ),
    )

    # 1. Cross-day daily trend & period trend.
    trend = build_daily_trend(reports)
    prim = {(r["run_date"], r["config_group"]): r for r in trend["primary_rows"]}
    assert ("2026-12-18", "baseline_top50") in prim
    assert ("2026-12-18", "infer_false_keyword_top50") in prim
    assert ("2026-12-18", "timeboxed_top50") not in prim
    b_row = prim[("2026-12-18", "baseline_top50")]
    assert b_row["is_complete"] is True
    assert b_row["overall_mean_score_percent"] == 57.34
    assert b_row["succeeded_mean_score_percent"] == 58.17
    assert b_row["delta_mean_score_percent"] == 1.34

    period = build_period_trend(reports, {day1_base: day1_doc, day2_base: base_doc}, weekly=False)
    assert len(period["primary_rows"]) == 2
    assert period["primary_rows"][-1]["overall_mean_score_percent"] == 57.34

    # 2. Daily summary overview, dataset matrix, family matrix, and deltas.
    summary = build_daily_summary(day2, run_date="2026-12-18_09-27-25")
    _write_json(day2 / "daily-summary.json", summary)
    grp = summary["selection_groups"][0]
    overview = {r["config_group"]: r for r in grp["1_overview"]}
    assert overview["baseline_top50"]["is_complete"] is True
    assert overview["baseline_top50"]["overall_mean_score_percent"] == 57.34
    assert overview["baseline_top50"]["delta_vs_prev_percent"] == 1.34
    assert overview["infer_false_keyword_top50"]["delta_vs_baseline_percent"] == 3.0
    ds_cell = grp["2_accuracy_matrix"]["by_dataset"][0]["per_subject"][
        "Agent Memory (baseline_top50)"
    ]
    assert ds_cell["mean_score_percent"] == 74.29
    fam_cell = grp["2_accuracy_matrix"]["by_family"][0]["per_subject"][
        "Agent Memory (baseline_top50)"
    ]
    assert fam_cell["mean_score_percent"] == 50.0

    # 3. Feishu, diff_extract, KPI card, by_cutoff HTML/MD, runner_index, daily_index, projection.
    _commit, feishu_score = baseline_fields(day2)
    assert feishu_score == "57.34%"

    meta = extract_run_meta(day2_base / "daily_eval_report.json", base_doc)
    assert meta["is_complete"] is True
    assert meta["overall_mean_score_percent"] == 57.34

    kpi_html = render_kpi_cards_html(base_doc)
    assert "57.34%" in kpi_html and "已评题 58.17%" in kpi_html and "失败 2 · 阻塞 4" in kpi_html

    multi_doc = json.loads(json.dumps(base_doc))
    multi_doc["3_question_results_and_accuracy"]["questions"] = []
    acc_m = multi_doc["3_question_results_and_accuracy"]["overall_accuracy"]
    acc_m["by_cutoff"] = [{**acc_m, "top_k": 10}, {**acc_m, "top_k": 50}]
    _, cutoff_html, _, _ = render_section3_summary_html(
        multi_doc["3_question_results_and_accuracy"]
    )
    assert "57.34%" in cutoff_html and "58.17%" not in cutoff_html
    assert "| Top 50 | 416/422 | 57.34% |" in render_daily_report_markdown(multi_doc)

    idx_entry = summarize_report_for_index(
        day2_base, date_dir=day2, target_id="baseline_top50", status="succeeded"
    )
    assert idx_entry["overall_mean_score_percent"] == 57.34

    cat = daily_reports_catalog(reports)
    cat_runs = {(d["date"], r["config_group"]): r for d in cat["days"] for r in d["runs"]}
    assert cat_runs[("2026-12-18_09-27-25", "baseline_top50")]["score"] == 57.34
    assert cat_runs[("2026-12-18_09-27-25", "baseline_top50")]["is_complete"] is True

    task_dir = tmp_path / "task_a"
    _write_json(task_dir / "run" / "daily_eval_report.json", base_doc)
    matched = match_daily_baseline(
        task_dir,
        {"id": "t1", "has_report": True, "config": {"subject_id": "agent_memory", "cutoff": 50}},
        cat,
    )
    assert matched is not None
    assert matched["date"] == "2026-12-18_09-27-25"
    assert matched["score"] == 57.34

    assert extract_report_fields(base_doc, {}, "agent_memory__baseline_top50")["score"] == 57.34
    assert task_report_summary(task_dir) == (57.34, 422, 416)


def test_trend_html_defaults_to_most_recent_non_smoke_selection_key() -> None:
    trend = {
        "period": "daily",
        "generated_at": "2026-12-18T17:00:00+08:00",
        "date_count": 3,
        "report_count": 3,
        "primary_rows": [
            {
                "run_date": "2026-12-14",
                "selection_key": "daily-v1-422",
                "subject_id": "agent_memory",
                "config_group": "baseline_top50",
                "overall_mean_score_percent": 59.97,
            },
            {
                "run_date": "2026-12-18",
                "selection_key": "selection-8c9a1d0613ac9578e72c",
                "subject_id": "agent_memory",
                "config_group": "baseline_top50",
                "overall_mean_score_percent": 57.34,
            },
        ],
        "archived_rows": [
            {
                "run_date": "2026-12-19",
                "selection_key": "smoke-mini-8",
                "is_smoke": True,
                "subject_id": "agent_memory",
                "config_group": "baseline_top50",
                "overall_mean_score_percent": 90.0,
            }
        ],
    }
    html = render_daily_trend_html(trend)
    pos_latest = html.index('<option value="selection-8c9a1d0613ac9578e72c">')
    pos_old = html.index('<option value="daily-v1-422">')
    assert pos_latest < pos_old
    assert "selection-8c9a1d0613ac9578e72c（最新 · 截至 2026-12-18）" in html
    assert "daily-v1-422（截至 2026-12-14）" in html
