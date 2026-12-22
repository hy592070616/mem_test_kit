"""Regression tests for propagating history-build failures into case outcomes and task status."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from mem_eval_workbench.daily.run_target_exec import _classify_run_outcome
from mem_eval_workbench.daily.runner_index import is_target_report_terminal_ok
from mem_eval_workbench.reporting.daily_report import (
    build_daily_report,
    collect_agent_memory_run,
    render_daily_report_html,
)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _init_run_store(db_path: Path, jobs: list[tuple[str, str, str, str, str]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.execute(
        """
        CREATE TABLE evaluation_jobs (
            job_id TEXT PRIMARY KEY,
            run_id TEXT,
            kind TEXT,
            history_id TEXT,
            query_id TEXT,
            status TEXT,
            updated_at TEXT
        )
        """
    )
    for jid, kind, hid, qid, status in jobs:
        con.execute(
            "INSERT INTO evaluation_jobs VALUES "
            "(?, 'run-1', ?, ?, ?, ?, '2026-12-18T10:00:00+00:00')",
            (jid, kind, hid, qid, status),
        )
    con.commit()
    con.close()


def _create_fixture_run(root: Path) -> None:
    canonical = root / "artifacts" / "canonical"
    histories = [
        ("h_ok", "q_ok", "What did I buy?"),
        ("h_policy", "q_policy", "What necklace did I sell?"),
        ("h_proto", "q_proto", "How much did car wash cost?"),
        ("h_sut", "q_sut", "What chord progression?"),
    ]
    for hid, qid, question in histories:
        _write_json(
            canonical / "histories" / f"{hid}.json",
            {
                "source_id": "longmemeval",
                "history": {
                    "history_id": hid,
                    "events": [{"event_id": f"{hid}#0", "text": "hello"}],
                },
            },
        )
        _write_json(
            canonical / "queries" / f"{qid}.json",
            {
                "source_id": "longmemeval",
                "query": {
                    "query_id": qid,
                    "history_id": hid,
                    "canonical_family": "single_fact_recall",
                    "raw_family": "single-session-user",
                    "question": question,
                    "reference_answers": ["answer"],
                },
            },
        )
    _write_json(
        canonical / "query-results" / "q_ok.json",
        {
            "cutoffs": {
                "50": {
                    "evaluation": {
                        "query_id": "q_ok",
                        "history_id": "h_ok",
                        "source_id": "longmemeval",
                        "status": "succeeded",
                        "primary_metric_name": "longmemeval_accuracy",
                        "primary_metric_value": 1.0,
                        "metrics": {"retrieved_context_count": 5},
                    },
                    "judge": {"passed": True, "rationale": "correct"},
                    "answer": {"answer": "answer"},
                }
            }
        },
    )
    _write_json(
        root / "run-spec.json",
        {
            "subject": {"subject_id": "agent_memory", "subject_name": "Agent Memory"},
            "config_group": {"name": "baseline_top50", "cutoffs": [50], "primary_cutoff": 50},
        },
    )
    _init_run_store(
        root / "runtime" / "run_store.sqlite3",
        [
            ("hb_ok", "history_build", "h_ok", "", "succeeded"),
            ("qe_ok", "query_eval", "h_ok", "q_ok", "succeeded"),
            ("hb_policy", "history_build", "h_policy", "", "blocked"),
            ("qe_policy", "query_eval", "h_policy", "q_policy", "blocked"),
            ("hb_proto", "history_build", "h_proto", "", "failed"),
            ("qe_proto", "query_eval", "h_proto", "q_proto", "blocked"),
            ("hb_sut", "history_build", "h_sut", "", "failed"),
            ("qe_sut", "query_eval", "h_sut", "q_sut", "blocked"),
        ],
    )
    hb_root = root / "canonical-worker" / "history_build"
    _write_json(
        hb_root / "hb_policy" / "outcome.json",
        {
            "status": "blocked",
            "failure_class": "content_policy",
            "error": "upstream content policy blocked the sample",
        },
    )
    (hb_root / "hb_policy" / "api_audit.jsonl").write_text(
        json.dumps(
            {
                "stage": "dedup.single",
                "status": "error",
                "failure_class": "content_policy_rejected",
                "http_status": 400,
                "session": "sess_pol",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    _write_json(
        hb_root / "hb_proto" / "outcome.json",
        {
            "status": "failed",
            "failure_class": "AgentMemoryError",
            "error": "unexpected write failure",
        },
    )
    (hb_root / "hb_proto" / "api_audit.jsonl").write_text(
        json.dumps(
            {
                "stage": "extract",
                "status": "error",
                "failure_class": "protocol_invalid",
                "http_status": 200,
                "session": "sess_es",
                "protocol_issue": "expected_json_object_items",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    _write_json(
        hb_root / "hb_sut" / "outcome.json",
        {
            "status": "failed",
            "failure_class": "InvalidDialogueAction",
            "error": "Unverified dialogue action",
        },
    )
    (hb_root / "hb_sut" / "api_audit.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "stage": "extract",
                        "status": "error",
                        "failure_class": "protocol_invalid",
                        "protocol_issue": "stale_recovered_issue",
                        "session": "sess_old",
                    }
                ),
                json.dumps(
                    {
                        "stage": "extract",
                        "status": "success",
                        "http_status": 200,
                        "session": "sess_ty",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def test_history_build_failures_propagate_real_status_and_reason_to_report(tmp_path: Path) -> None:
    _create_fixture_run(tmp_path)
    run_data = collect_agent_memory_run(tmp_path)
    report = build_daily_report(run_data, generated_at="2026-12-18T13:00:00+08:00")
    s3 = report["3_question_results_and_accuracy"]
    acc = s3["overall_accuracy"]

    assert acc["planned_questions"] == 4
    assert acc["succeeded_questions"] == 1
    assert acc["failed_questions"] == 2
    assert acc["blocked_questions"] == 1
    assert acc["incomplete_questions"] == 3

    by_qid = {row["query_id"]: row for row in s3["questions"]}

    pol = by_qid["q_policy"]
    assert pol["status"] == "blocked"
    assert pol["result_label"] == "不通过(阻塞)"
    assert pol["diagnosis"]["code"] == "content_policy_blocked"
    assert pol["diagnosis"]["label"] == "内容安全拦截"
    assert "dedup.single @ sess_pol" in pol["error"]
    assert "upstream content policy blocked the sample" in pol["diagnosis"]["reason"]

    proto = by_qid["q_proto"]
    assert proto["status"] == "failed"
    assert proto["result_label"] == "不通过(失败)"
    assert proto["diagnosis"]["code"] == "runtime_error"
    assert "expected_json_object_items" in proto["error"]
    assert "sess_es" in proto["error"]

    sut = by_qid["q_sut"]
    assert sut["status"] == "failed"
    assert sut["result_label"] == "不通过(失败)"
    assert sut["diagnosis"]["code"] == "runtime_error"
    assert "InvalidDialogueAction @ sess_ty" in sut["error"]
    assert "Unverified dialogue action" in sut["error"]
    assert "stale_recovered_issue" not in sut["error"]

    html = render_daily_report_html(report)
    assert "missing outcome artifact" not in html
    assert "不通过(阻塞)" in html
    assert "不通过(失败)" in html
    assert "内容安全拦截" in html
    assert "Unverified dialogue action" in html
    assert "expected_json_object_items" in html


def _dummy_target() -> Any:
    return SimpleNamespace(cutoffs=(50,))


def test_classify_run_outcome_treats_terminal_case_failures_as_completed_task(
    tmp_path: Path,
) -> None:
    sources = {"longmemeval": {"query_count": 4}}
    target = _dummy_target()

    # Case A: full scope finished cleanly, 3 succeeded + 1 case blocked -> task succeeds (rc=0)
    run_a = tmp_path / "run_a"
    _write_json(
        run_a / "report.json",
        {
            "query_count": 4,
            "query_cutoff_count": 4,
            "source_ids": ["longmemeval"],
            "status_counts": {"succeeded": 3, "blocked": 1},
        },
    )
    _write_json(
        run_a / "runtime" / "canonical-launcher.json",
        {
            "jobs": {
                "queued": 0,
                "running": 0,
                "succeeded": 6,
                "failed": 1,
                "blocked": 1,
                "cancelled": 0,
            }
        },
    )
    state_a: dict[str, Any] = {}
    rc_a = _classify_run_outcome(
        run_a,
        sources=sources,
        target=target,
        outcome={"launcher_rc": 1, "time_boxed": False, "time_limit_seconds": None},
        state=state_a,
    )
    assert rc_a == 0
    assert state_a["state"] == "completed"
    assert state_a["completion_reason"] == "completed_with_case_failures"

    # Case A2: missing scope (query_count < expected) must fail closed (rc=1)
    run_partial = tmp_path / "run_partial"
    _write_json(
        run_partial / "report.json",
        {
            "query_count": 3,
            "query_cutoff_count": 3,
            "source_ids": ["longmemeval"],
            "status_counts": {"succeeded": 3},
        },
    )
    _write_json(
        run_partial / "runtime" / "canonical-launcher.json",
        {
            "jobs": {
                "queued": 0,
                "running": 0,
                "succeeded": 6,
                "failed": 0,
                "blocked": 0,
                "cancelled": 0,
            }
        },
    )
    state_partial: dict[str, Any] = {}
    assert (
        _classify_run_outcome(
            run_partial,
            sources=sources,
            target=target,
            outcome={"launcher_rc": 1, "time_boxed": False, "time_limit_seconds": None},
            state=state_partial,
        )
        == 1
    )

    # Case A3: queued=None must fail closed (rc=1)
    run_null = tmp_path / "run_null"
    _write_json(
        run_null / "report.json",
        {
            "query_count": 4,
            "query_cutoff_count": 4,
            "source_ids": ["longmemeval"],
            "status_counts": {"succeeded": 3, "blocked": 1},
        },
    )
    _write_json(
        run_null / "runtime" / "canonical-launcher.json",
        {"jobs": {"queued": None, "running": 0, "cancelled": 0}},
    )
    assert (
        _classify_run_outcome(
            run_null,
            sources=sources,
            target=target,
            outcome={"launcher_rc": 1, "time_boxed": False, "time_limit_seconds": None},
            state={},
        )
        == 1
    )

    # Case B: unfinished jobs (queued > 0) -> task failed (rc=1)
    run_b = tmp_path / "run_b"
    _write_json(
        run_b / "report.json",
        {
            "query_count": 2,
            "query_cutoff_count": 2,
            "source_ids": ["longmemeval"],
            "status_counts": {"succeeded": 2},
        },
    )
    _write_json(
        run_b / "runtime" / "canonical-launcher.json",
        {
            "jobs": {
                "queued": 2,
                "running": 0,
                "succeeded": 4,
                "failed": 0,
                "blocked": 0,
                "cancelled": 0,
            }
        },
    )
    state_b: dict[str, Any] = {}
    rc_b = _classify_run_outcome(
        run_b,
        sources=sources,
        target=target,
        outcome={"launcher_rc": 1, "time_boxed": False, "time_limit_seconds": None},
        state=state_b,
    )
    assert rc_b == 1
    assert state_b["state"] == "completed_with_errors"

    # Case C: zero succeeded -> systemic failure (rc=1)
    run_c = tmp_path / "run_c"
    _write_json(
        run_c / "report.json",
        {"query_count": 0, "query_cutoff_count": 0, "source_ids": [], "status_counts": {}},
    )
    _write_json(
        run_c / "runtime" / "canonical-launcher.json",
        {
            "jobs": {
                "queued": 0,
                "running": 0,
                "succeeded": 0,
                "failed": 4,
                "blocked": 4,
                "cancelled": 0,
            }
        },
    )
    state_c: dict[str, Any] = {}
    rc_c = _classify_run_outcome(
        run_c,
        sources=sources,
        target=target,
        outcome={"launcher_rc": 1, "time_boxed": False, "time_limit_seconds": None},
        state=state_c,
    )
    assert rc_c == 1

    # Case D: time_boxed -> rc=3
    state_d: dict[str, Any] = {}
    rc_d = _classify_run_outcome(
        run_a,
        sources=sources,
        target=target,
        outcome={"launcher_rc": 3, "time_boxed": True, "time_limit_seconds": 28800.0},
        state=state_d,
    )
    assert rc_d == 3
    assert state_d["state"] == "time_boxed"


def test_is_target_report_terminal_ok_distinguishes_terminal_vs_incomplete(
    tmp_path: Path,
) -> None:
    acc_terminal = {
        "planned_questions": 422,
        "succeeded_questions": 416,
        "failed_questions": 2,
        "blocked_questions": 4,
    }
    ok_dir = tmp_path / "ok"
    _write_json(ok_dir / "run-status.json", {"state": "completed_with_errors"})
    assert is_target_report_terminal_ok(acc_terminal, ok_dir) is True

    tb_dir = tmp_path / "tb"
    _write_json(
        tb_dir / "run-status.json",
        {"state": "time_boxed", "completion_reason": "time_boxed"},
    )
    assert is_target_report_terminal_ok(acc_terminal, tb_dir) is False

    acc_missing = {
        "planned_questions": 422,
        "succeeded_questions": 397,
        "failed_questions": 1,
        "blocked_questions": 3,
    }
    assert is_target_report_terminal_ok(acc_missing, ok_dir) is False

    acc_zero = {
        "planned_questions": 422,
        "succeeded_questions": 0,
        "failed_questions": 422,
        "blocked_questions": 0,
    }
    assert is_target_report_terminal_ok(acc_zero, ok_dir) is False
