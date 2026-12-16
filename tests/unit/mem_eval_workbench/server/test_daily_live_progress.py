"""Regression tests for live cache hit stats, queued planned targets, and competitor progress."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from mem_eval_workbench.server.services import (
    daily_index,
    daily_live,
    daily_live_cache,
    job_progress,
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_read_live_cache_stats_incremental_and_partial_lines(tmp_path: Path) -> None:
    daily_live_cache.clear_live_cache_reader()
    target_dir = tmp_path / "agent_memory__baseline_top50"
    worker_log = target_dir / "canonical-worker" / "longmemeval" / "h1" / "cache-events.jsonl"
    score_log = target_dir / "scores" / "q1" / "50" / "cache-events.jsonl"
    worker_log.parent.mkdir(parents=True, exist_ok=True)
    score_log.parent.mkdir(parents=True, exist_ok=True)

    # First write includes one complete embedding row plus an incomplete trailing line.
    worker_log.write_text(
        json.dumps({"stage": "embedding", "lookups": 10, "hits": 8})
        + "\n"
        + '{"stage":"llm","lookups":4,',
        encoding="utf-8",
    )
    score_log.write_text(
        json.dumps({"stage": "answer", "lookups": 5, "hits": 4}) + "\n",
        encoding="utf-8",
    )

    first = daily_live_cache.read_live_cache_stats(target_dir, ttl_seconds=0)
    assert first["embedding"] == {"hits": 8, "total": 10, "hit_rate_percent": 80.0}
    assert first["llm"] == {"hits": 4, "total": 5, "hit_rate_percent": 80.0}

    # Complete the partial line and append one more row; prior lines must not be double-counted.
    with worker_log.open("a", encoding="utf-8") as handle:
        handle.write('"hits":3}\n')
        handle.write(json.dumps({"stage": "embedding", "lookups": 10, "hits": 10}) + "\n")

    second = daily_live_cache.read_live_cache_stats(target_dir, ttl_seconds=0)
    assert second["embedding"] == {"hits": 18, "total": 20, "hit_rate_percent": 90.0}
    assert second["llm"] == {"hits": 7, "total": 9, "hit_rate_percent": 77.8}

    # Truncation/rewrite resets cursor safely instead of keeping stale sums.
    worker_log.write_text(
        json.dumps({"stage": "embedding", "lookups": 2, "hits": 1}) + "\n",
        encoding="utf-8",
    )
    third = daily_live_cache.read_live_cache_stats(target_dir, ttl_seconds=0)
    assert third["embedding"] == {"hits": 1, "total": 2, "hit_rate_percent": 50.0}


def test_merge_planned_queued_targets_orders_dedupes_and_isolates_commit() -> None:
    existing = [
        {
            "id": "agent_memory__baseline_top50",
            "run_name": "agent_memory__baseline_top50",
            "target_id": "agent_memory__baseline_top50",
            "subject_id": "agent_memory",
            "config_group": "baseline_top50",
            "status": "running",
            "is_running": True,
        },
        {
            "id": "resurface__resurface_default_top50",
            "run_name": "resurface__resurface_default_top50",
            "target_id": "resurface__default_top50",
            "subject_id": "resurface",
            "config_group": "resurface_default_top50",
            "status": "succeeded",
            "is_running": False,
        },
    ]
    suite_meta = {
        "sut_source": {"repo_label": "openJiuwen/agent-memory", "short_commit": "ed2677c270ef"},
        "is_official_main": False,
        "question_count": 422,
    }
    merged = daily_live_cache.merge_planned_queued_targets(
        existing,
        planned_ids=[
            "agent_memory__baseline_top50",
            "agent_memory__infer_false_keyword_top50",
            "resurface__resurface_default_top50",
            "mnemotree__mnemotree_default_top50",
        ],
        batch_id="2026-12-14_10-36-00",
        suite_meta=suite_meta,
    )
    assert [t["run_name"] for t in merged] == [
        "agent_memory__baseline_top50",
        "agent_memory__infer_false_keyword_top50",
        "resurface__resurface_default_top50",
        "mnemotree__mnemotree_default_top50",
    ]
    assert not merged[1]["is_smoke"]
    assert merged[1]["status"] == "queued"
    assert merged[1]["commit"] == "ed2677c270ef"
    assert merged[1]["cutoff"] == 50
    assert merged[3]["status"] == "queued"
    assert merged[3]["subject_name"] == "mnemotree"
    assert merged[3]["commit"] == ""


def test_queued_targets_use_actual_question_counts_and_targeted_status() -> None:
    for meta in ({"question_count": 8}, {"question_count": 26, "targeted": True}):
        queued = daily_live_cache.merge_planned_queued_targets(
            [], planned_ids=["agent_memory__baseline_top50"], batch_id="2026-12-14", suite_meta=meta
        )
        assert queued[0]["is_smoke"]


def test_active_batch_status_and_summary_expose_live_cache_and_queued_targets(
    tmp_path: Path,
) -> None:
    daily_live_cache.clear_live_cache_reader()
    reports_root = tmp_path / "daily-reports"
    batch_id = "2026-12-14_10-36-00"
    batch_dir = reports_root / batch_id
    active_target_dir = batch_dir / "agent_memory__baseline_top50"
    active_target_dir.mkdir(parents=True, exist_ok=True)

    _write_json(
        batch_dir / ".console-suite" / "suite.json",
        {
            "batch_id": batch_id,
            "trigger_source": "profile_suite",
            "is_official_main": False,
            "question_count": 422,
            "targets": [
                "agent_memory__baseline_top50",
                "agent_memory__infer_false_keyword_top50",
                "resurface__resurface_default_top50",
                "mnemotree__mnemotree_default_top50",
            ],
            "sut_source": {"ref": "mem2.0", "short_commit": "ed2677c270ef"},
        },
    )
    _write_json(
        reports_root / daily_live.STATE_FILENAME,
        {
            "batch_id": batch_id,
            "status": "running",
            "pid": os.getpid(),
            "started_at": "2026-12-14T10:36:00+08:00",
        },
    )
    event_log = active_target_dir / "canonical-worker" / "locomo" / "h1" / "cache-events.jsonl"
    event_log.parent.mkdir(parents=True, exist_ok=True)
    event_log.write_text(
        "\n".join(
            [
                json.dumps({"stage": "extract", "lookups": 20, "hits": 19}),
                json.dumps({"stage": "embedding", "lookups": 50, "hits": 45}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    live_status = daily_live.get_daily_run_status(reports_root)
    assert live_status["active"] is True
    assert len(live_status["targets"]) == 4
    assert [t["status"] for t in live_status["targets"]] == [
        "running",
        "queued",
        "queued",
        "queued",
    ]
    assert live_status["cache"]["llm"]["hit_rate_percent"] == 95.0
    assert live_status["cache"]["embedding"]["hit_rate_percent"] == 90.0

    # pylint: disable=protected-access
    summary = daily_index._build_batch_summary(
        batch_dir, active_batch_id=batch_id, active_status=live_status
    )
    assert summary["total_targets"] == 4
    assert summary["completed_targets"] == 0
    assert summary["cache"]["llm"]["hit_rate_percent"] == 95.0
    assert summary["cache"]["embedding"]["hit_rate_percent"] == 90.0
    assert [t["status"] for t in summary["targets"]] == ["running", "queued", "queued", "queued"]


def test_competitor_job_progress_reads_manifest_histories_and_scores(tmp_path: Path) -> None:
    frozen_dir = tmp_path / "agent_memory__baseline_top50"
    _write_json(
        frozen_dir / "mini8-selection-manifest.json",
        {
            "sources": {
                "longmemeval": {"history_count": 30, "query_count": 100},
                "personamem": {"history_count": 10, "query_count": 50},
            }
        },
    )
    comp_dir = tmp_path / "mnemotree__mnemotree_default_top50"
    _write_json(
        comp_dir / "run-spec.json",
        {
            "subject": {"subject_id": "mnemotree", "subject_type": "competitor"},
            "frozen_dir": str(frozen_dir),
            "config_group": {"name": "mnemotree_default_top50", "cutoffs": [10, 50]},
        },
    )
    for idx in range(7):
        _write_json(comp_dir / f"history-h{idx}.json", {"status": "complete"})
    for idx in range(12):
        _write_json(comp_dir / "scores" / f"q{idx}" / "50" / "result.json", {"status": "succeeded"})

    progress = job_progress.read_job_progress(comp_dir)
    assert progress["history_build"] == {"total": 40, "succeeded": 7, "running": 0}
    assert progress["query_eval"] == {"total": 300, "succeeded": 12, "running": 0}


def test_competitor_job_progress_falls_back_to_canonical_fixture_dirs(tmp_path: Path) -> None:
    frozen_dir = tmp_path / "frozen"
    for idx in range(3):
        _write_json(frozen_dir / "artifacts" / "canonical" / "histories" / f"h{idx}.json", {})
    for idx in range(5):
        _write_json(frozen_dir / "artifacts" / "canonical" / "queries" / f"q{idx}.json", {})

    comp_dir = tmp_path / "resurface__resurface_default_top50"
    _write_json(
        comp_dir / "run-spec.json",
        {
            "subject": {"subject_id": "resurface", "subject_type": "competitor"},
            "frozen_dir": str(frozen_dir),
            "config_group": {"cutoffs": [50]},
        },
    )
    _write_json(comp_dir / "history-h0.json", {"status": "complete"})

    progress = job_progress.read_job_progress(comp_dir)
    assert progress["history_build"] == {"total": 3, "succeeded": 1, "running": 0}
    assert progress["query_eval"] == {"total": 5, "succeeded": 0, "running": 0}


def test_inactive_time_boxed_batch_retains_unstarted_planned_targets(tmp_path: Path) -> None:
    reports_root = tmp_path / "reports"
    batch_id = "2026-12-15"
    batch_dir = reports_root / batch_id
    first_dir = batch_dir / "agent_memory__baseline_top50"
    _write_json(
        first_dir / "run-spec.json",
        {
            "target_id": "agent_memory__baseline_top50",
            "subject": {"subject_id": "agent_memory", "subject_name": "Agent Memory"},
            "config_group": {"name": "baseline_top50", "primary_cutoff": 50},
        },
    )
    _write_json(first_dir / "run-status.json", {"state": "time_boxed"})
    _write_json(
        batch_dir / ".console-suite" / "suite.json",
        {
            "batch_id": batch_id,
            "question_count": 422,
            "targets": [
                "agent_memory__baseline_top50",
                "agent_memory__infer_false_keyword_top50",
                "resurface__default_top50",
                "mnemotree__default_top50",
            ],
        },
    )
    _write_json(
        batch_dir / "daily-suite-index.json",
        {
            "reports": [
                {
                    "target_id": "agent_memory__baseline_top50",
                    "output_dir": "agent_memory__baseline_top50",
                    "status": "time_boxed",
                },
                {
                    "target_id": "agent_memory__infer_false_keyword_top50",
                    "output_dir": "agent_memory__infer_false_keyword_top50",
                    "status": "skipped_time_boxed",
                },
                {
                    "target_id": "resurface__default_top50",
                    "output_dir": "resurface__resurface_default_top50",
                    "status": "skipped_time_boxed",
                },
            ]
        },
    )
    detail = daily_index.get_daily_run_detail(reports_root, batch_id)
    assert detail["status"] == "time_boxed"
    assert detail["total_targets"] == 4
    assert [t["id"] for t in detail["targets"]] == [
        "agent_memory__baseline_top50",
        "agent_memory__infer_false_keyword_top50",
        "resurface__resurface_default_top50",
        "mnemotree__mnemotree_default_top50",
    ]
    assert [t["status"] for t in detail["targets"]] == [
        "time_boxed",
        "skipped_time_boxed",
        "skipped_time_boxed",
        "incomplete",
    ]


def test_completed_competitor_job_progress_is_cached_by_report_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    comp_dir = tmp_path / "mnemotree__mnemotree_default_top50"
    _write_json(
        comp_dir / "run-spec.json",
        {"subject": {"subject_id": "mnemotree", "subject_type": "competitor"}},
    )
    _write_json(comp_dir / "history-h0.json", {"status": "complete"})
    _write_json(comp_dir / "daily_eval_report.json", {"version": 1})

    calls = 0
    # pylint: disable=protected-access
    orig = job_progress._read_competitor_job_progress

    def counted(path: Path) -> dict[str, dict[str, int]]:
        nonlocal calls
        calls += 1
        return orig(path)

    monkeypatch.setattr(job_progress, "_read_competitor_job_progress", counted)
    # pylint: disable=protected-access
    job_progress._cached_completed_competitor_progress.cache_clear()

    first = job_progress.read_job_progress(comp_dir)
    second = job_progress.read_job_progress(comp_dir)
    assert first == second
    assert first["history_build"]["succeeded"] == 1
    assert calls == 1


def test_resolve_batch_timing_exposes_stable_deadline_iso() -> None:
    timing = daily_live.resolve_batch_timing(
        True,
        {"started_at": "2026-12-15T02:35:05+00:00", "deadline_at": "08:00"},
        [],
        {
            "started_at": "2026-12-15T02:35:05+00:00",
            "deadline_at": "08:00",
            "remaining_seconds": 60,
        },
    )
    assert timing["deadline_iso"] == "2026-12-16T08:00:00+08:00"


def test_list_daily_runs_sorts_by_started_at_desc_with_batch_id_fallback(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    _write_json(
        reports / "2026-12-15_10-35-05" / ".console-suite" / "suite.json",
        {
            "batch_id": "2026-12-15_10-35-05",
            "started_at": "2026-12-15T02:35:05+00:00",
            "targets": ["agent_memory__baseline_top50"],
        },
    )
    _write_json(
        reports / "2026-12-15" / ".console-suite" / "suite.json",
        {
            "batch_id": "2026-12-15",
            "started_at": "2026-12-15T08:17:04+00:00",
            "targets": ["agent_memory__baseline_top50"],
        },
    )
    (reports / "2026-12-14").mkdir(parents=True, exist_ok=True)
    (reports / "2026-12-16").mkdir(parents=True, exist_ok=True)

    listed = daily_index.list_daily_runs(reports)
    assert [row["batch_id"] for row in listed["runs"]] == [
        "2026-12-16",
        "2026-12-15",
        "2026-12-15_10-35-05",
        "2026-12-14",
    ]

    listed_active = daily_index.list_daily_runs(
        reports,
        active_status={
            "active": True,
            "batch_id": "2026-12-14",
            "status": "running",
            "phase": "running",
        },
    )
    assert listed_active["runs"][0]["batch_id"] == "2026-12-14"


def test_build_daily_spawn_env_enables_unbuffered_python_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mem_eval_workbench.server.services import daily_process
    from mem_eval_workbench.server.services.daily_trigger_service import DailyRunLaunchContext

    monkeypatch.delenv("PYTHONUNBUFFERED", raising=False)
    bench = tmp_path / "bench"
    kit = tmp_path / "kit"
    sut = tmp_path / "sut"
    reports = tmp_path / "reports"
    for folder in (bench, kit, sut, reports):
        folder.mkdir(parents=True, exist_ok=True)
    ctx = DailyRunLaunchContext(bench=bench, kit=kit, sut=sut)
    env = daily_process.build_daily_spawn_env(ctx, reports)
    assert env["PYTHONUNBUFFERED"] == "1"
