"""Integration tests for the perf-profile runner, persistence, and verification."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mem_eval.common.contracts.perf import (
    PerfCorpus,
    PerfGatewayProfile,
    PerfLoadProfile,
    PerfPlan,
    PerfQA,
    PerfSUTTarget,
    PerfTurn,
    compute_selection_sha256,
)
from mem_eval.engine.perf.runner import PerfRunContext, PerfRunError, run_perf
from mem_eval.engine.perf.verify import verify_perf_run
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.perf_store import PerfRunStore
from mem_eval.sut.perf_selftest import SelfTestPerfSUT


def _plan(tmp_path: Path, **load_overrides: object) -> PerfPlan:
    turns = (
        PerfTurn("D1:1", "session_1", "Caroline", "Caroline likes fish"),
        PerfTurn("D1:2", "session_1", "Melanie", "Melanie likes tea"),
    )
    qa = (
        PerfQA(0, 1, 1, "what does Caroline like", "a" * 64, ("D1:1",)),
        PerfQA(0, 2, 2, "what does Melanie like", "b" * 64, ("D1:2",)),
    )
    corpus = PerfCorpus(
        0,
        "sample_0",
        turns,
        qa,
        "c" * 64,
        compute_selection_sha256(turns, qa),
    )
    load_values = {
        "levels": (1, 2),
        "search_duration_s": 0.05,
        "add_multiplier": 2,
        "sla_ms": 1000.0,
        "join_grace_s": 0.05,
        "rss_limit_mb": 999999.0,
        "valve_fail_ratio": 0.5,
        "warmup_turns": 1,
        "rounds": 1,
        "top_k": 2,
        "visibility_timeout_s": 1.0,
    }
    load_values.update(load_overrides)
    return PerfPlan(
        run_id="perf-run-1",
        system="selftest",
        corpus=corpus,
        load=PerfLoadProfile(**load_values),
        gateway=PerfGatewayProfile(
            base_url="http://127.0.0.1:8100",
            model="bge-m3",
            dimensions=1024,
            digest="local-bge-m3",
        ),
        sut=PerfSUTTarget(kind="selftest", base_url="http://127.0.0.1:8200"),
    )


def _context(tmp_path: Path) -> PerfRunContext:
    store = PerfRunStore(tmp_path / "perf_runstore.sqlite")
    return PerfRunContext(
        perf_root=tmp_path,
        store=store,
        artifacts=ArtifactStore(tmp_path / "artifacts"),
        environment={
            "platform": "linux",
            "machine": "x86_64",
            "cpu_count": 16,
            "mem_total_mb": 30720,
            "docker_ps": [],
            "gateway_health": {
                "ok": True,
                "model": "bge-m3",
                "dim": 1024,
                "digest": "local-bge-m3",
            },
            "gateway_stats_start": {"embed_calls": 0, "chat_calls": 0},
            "gateway_stats_end": {"embed_calls": 0, "chat_calls": 0},
        },
    )


def test_runner_writes_summary_artifacts_and_verifies(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    summary = run_perf(plan, SelfTestPerfSUT(), _context(tmp_path))
    run_dir = tmp_path / "runs" / plan.run_id
    assert summary["run_id"] == plan.run_id
    assert summary["system"] == "selftest"
    assert len(summary["concurrency"]) == 4
    assert {(row["kind"], row["level"]) for row in summary["concurrency"]} == {
        ("search", 1),
        ("search", 2),
        ("add", 1),
        ("add", 2),
    }
    assert summary["visibility"]["hit"] is True
    assert summary["write"]["n"] == 2
    assert summary["search"]["n"] == 2
    assert summary["cleanup"]["errors"] == []
    assert all(item["count_after"] == 0 for item in summary["cleanup"]["stores"])
    assert (run_dir / "plan.json").is_file()
    assert (run_dir / "summary.json").is_file()
    assert (run_dir / "summary.csv").is_file()
    assert (run_dir / "environment.json").is_file()
    result = verify_perf_run(run_dir, perf_root=tmp_path, require_report=False)
    assert result.ok is True, result.problems
    assert result.problems == ()
    assert "schema_version" in json.loads((run_dir / "summary.json").read_text("utf-8"))


def test_runner_rejects_nonzero_cleanup_or_bad_comparability(tmp_path: Path) -> None:
    plan = _plan(tmp_path)

    class BadCacheSUT(SelfTestPerfSUT):
        def describe(self) -> dict[str, object]:
            identity = dict(super().describe())
            comparability = dict(identity["comparability"])
            comparability["cache_disabled"] = False
            return {**identity, "comparability": comparability}

    with pytest.raises(PerfRunError):
        run_perf(plan, BadCacheSUT(), _context(tmp_path))


def test_runner_stops_ladder_after_two_failed_levels(tmp_path: Path) -> None:
    class FailingSearchSUT(SelfTestPerfSUT):
        def search(self, store: str, question: str, top_k: int) -> list[str]:
            del store, question, top_k
            raise RuntimeError("fixture search failure")

    plan = _plan(
        tmp_path,
        levels=(1, 2, 4),
        search_duration_s=0.02,
        add_multiplier=1,
    )
    summary = run_perf(plan, FailingSearchSUT(), _context(tmp_path))
    assert summary["ladder_stop"] is not None
    assert summary["ladder_stop"]["after_level"] == 2
    assert summary["ladder_stop"]["reason"]
    levels = {(row["kind"], row["level"]) for row in summary["concurrency"]}
    assert ("search", 4) not in levels
    assert ("add", 4) not in levels


def test_runner_rejects_existing_run_directory(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    ctx = _context(tmp_path)
    run_perf(plan, SelfTestPerfSUT(), ctx)
    with pytest.raises(PerfRunError):
        run_perf(plan, SelfTestPerfSUT(), ctx)
