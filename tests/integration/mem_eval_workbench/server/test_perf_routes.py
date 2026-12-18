"""Read-only perf API tests for the workbench server."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from mem_eval.storage.perf_store import (
    PerfLevelRecord,
    PerfRunRegistration,
    PerfRunStore,
)
from mem_eval_workbench.server.app import create_app
from mem_eval_workbench.server.config import WorkbenchConfig


def _seed(root: Path) -> tuple[Path, Path]:
    perf_root = root / "perf"
    run_dir = perf_root / "runs" / "perf-api-1"
    run_dir.mkdir(parents=True)
    (run_dir / "summary.json").write_text(
        '{"run_id": "perf-api-1", "system": "selftest", "concurrency": []}',
        encoding="utf-8",
    )
    (run_dir / "report.md").write_text("# perf report\n", encoding="utf-8")
    store = PerfRunStore(perf_root / "perf_runstore.sqlite")
    store.register_run(
        PerfRunRegistration(
            run_id="perf-api-1",
            system="selftest",
            sut_kind="selftest",
            method_fingerprint="a" * 64,
            deployment_fingerprint="b" * 64,
            measurement_fingerprint="c" * 64,
            plan_path="runs/perf-api-1/plan.json",
            plan_sha256="d" * 64,
        )
    )
    store.upsert_level(
        PerfLevelRecord(
            "perf-api-1",
            "r1",
            "search",
            1,
            {"kind": "search", "level": 1, "invalid": False},
        )
    )
    store.finish_run(
        "perf-api-1",
        "completed",
        summary_path="runs/perf-api-1/summary.json",
        summary_sha256="e" * 64,
    )
    return perf_root, run_dir


def _client(tmp_path: Path) -> tuple[TestClient, Path]:
    perf_root, _ = _seed(tmp_path)
    config = WorkbenchConfig(
        bench=tmp_path / "bench",
        sut=tmp_path / "sut",
        root=tmp_path / "tasks",
        perf_root=perf_root,
    )
    return TestClient(create_app(config)), perf_root


def test_perf_runs_list_detail_and_report(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    with client:
        listed = client.get("/api/perf/runs")
        assert listed.status_code == 200
        assert listed.json()["runs"][0]["run_id"] == "perf-api-1"
        detail = client.get("/api/perf/runs/perf-api-1")
        assert detail.status_code == 200
        assert detail.json()["levels"][0]["result"]["level"] == 1
        assert detail.json()["summary"]["run_id"] == "perf-api-1"
        report = client.get("/api/perf/runs/perf-api-1/report")
        assert report.status_code == 200
        assert "perf report" in report.text
        missing = client.get("/api/perf/runs/missing")
        assert missing.status_code == 404
