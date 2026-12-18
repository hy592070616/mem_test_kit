"""Integration tests for perf-profile RunStore tables and v1 -> v2 migration."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from mem_eval.storage.perf_store import (
    PerfLevelRecord,
    PerfRunRegistration,
    PerfRunStore,
    PerfSamplesReference,
    PerfStoreError,
)
from mem_eval.storage.run_store import RunStore
from mem_eval.storage.schema import SCHEMA_VERSION


def test_perf_run_levels_and_samples_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "runstore.sqlite3"
    store = PerfRunStore(path)
    store.register_run(
        PerfRunRegistration(
            run_id="perf-1",
            system="selftest",
            sut_kind="selftest",
            method_fingerprint="a" * 64,
            deployment_fingerprint="b" * 64,
            measurement_fingerprint="c" * 64,
            plan_path="runs/perf-1/plan.json",
            plan_sha256="d" * 64,
        )
    )
    assert store.get_run("perf-1")["status"] == "running"
    result = {"kind": "search", "level": 1, "throughput": 2.0, "invalid": False}
    store.upsert_level(PerfLevelRecord("perf-1", "r1", "search", 1, result))
    store.add_samples_ref(
        PerfSamplesReference(
            "perf-1",
            "r1",
            "search",
            1,
            "perf/perf-1/r1/search-C1.jsonl",
            "e" * 64,
            12,
            3,
        )
    )
    store.finish_run(
        "perf-1",
        "completed",
        summary_path="runs/perf-1/summary.json",
        summary_sha256="f" * 64,
    )
    reopened = PerfRunStore(path, read_only=True)
    run = reopened.get_run("perf-1")
    assert run["status"] == "completed"
    assert run["summary_path"] == "runs/perf-1/summary.json"
    levels = reopened.list_levels("perf-1")
    assert levels == [{"round_label": "r1", "result": result, "valid": True}]
    samples = reopened.get_samples_ref("perf-1", "r1", "search", 1)
    assert samples["sha256"] == "e" * 64
    assert samples["sample_count"] == 3


def test_v1_database_migrates_additively(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite3"
    connection = sqlite3.connect(str(path))
    connection.executescript(
        """
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            method_fingerprint TEXT NOT NULL,
            deployment_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO runs VALUES (
            'legacy', 'completed', 'a', 'b', 'attempt-1',
            '2026-10-23T00:00:00+00:00', '2026-10-23T00:00:00+00:00'
        );
        PRAGMA user_version=1;
        """
    )
    connection.commit()
    connection.close()
    store = RunStore(path)
    assert SCHEMA_VERSION == 2
    assert store.get_run("legacy") is not None
    with sqlite3.connect(str(path)) as check:
        tables = {
            row[0]
            for row in check.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"perf_runs", "perf_levels", "perf_samples"} <= tables
        assert check.execute("PRAGMA user_version").fetchone()[0] == 2


def test_perf_store_rejects_missing_run_for_levels(tmp_path: Path) -> None:
    store = PerfRunStore(tmp_path / "runstore.sqlite3")
    with pytest.raises(PerfStoreError):
        store.upsert_level(PerfLevelRecord("missing", "r1", "search", 1, {"invalid": False}))
