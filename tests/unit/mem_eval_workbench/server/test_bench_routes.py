"""HTTP route tests for /api/bench/*, daily mutex guards, and startup reconciliation."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mem_eval_workbench.server import WorkbenchConfig, create_app
from mem_eval_workbench.server.services import (
    bench_runtime as runtime,
)
from mem_eval_workbench.server.services import (
    bench_stacks as stacks,
)
from mem_eval_workbench.server.services import (
    bench_trigger,
    daily_trigger_service,
    routine_plans,
    task_store,
)


class FakeProc:
    def __init__(self, pid: int = 5151, returncode: int | None = 0) -> None:
        self.pid = pid
        self.returncode = returncode

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int | None:
        del timeout
        return self.returncode


def _make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Path, Path]:
    root = tmp_path / "runs"
    root.mkdir()
    monkeypatch.setattr(bench_trigger, "RUN_ROOT", root)
    monkeypatch.setattr(runtime, "BENCH_LOCK_PATH", tmp_path / "bench.lock")
    bench = tmp_path / "bench"
    tasks = tmp_path / "tasks"
    reports = bench / "reports"
    sut = tmp_path / "sut"
    for folder in (bench, tasks, reports, sut):
        folder.mkdir(parents=True, exist_ok=True)
    cfg = WorkbenchConfig(
        bench=bench,
        sut=sut,
        root=tasks,
        daily_reports=reports,
        enable_scheduler=False,
    )
    app = create_app(cfg)
    client = TestClient(app, base_url="http://127.0.0.1:8744")
    client.headers.update({"Origin": "http://127.0.0.1:8744"})
    return client, root, reports


def _write_state(root: Path, run_id: str, **fields: Any) -> Path:
    run_dir = root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    state: dict[str, Any] = {
        "run_id": run_id,
        "status": "running",
        "pid": None,
        "pid_start": "",
        "started_at": "2026-12-26T00:00:00+00:00",
        "targets": ["agent_memory"],
        "object_index": 0,
        "object_total": 1,
        "level_index": 0,
        "level_total": 6,
        "stage": "starting",
    }
    state.update(fields)
    (run_dir / "run-state.json").write_text(json.dumps(state), encoding="utf-8")
    return run_dir


def _live_state(root: Path, run_id: str = "live-1", **fields: Any) -> Path:
    pid = os.getpid()
    return _write_state(root, run_id, pid=pid, pid_start=task_store.process_stamp(pid), **fields)


def test_bench_defaults_and_active_idle(tmp_path: Path, monkeypatch) -> None:
    client, _root, _reports = _make_client(tmp_path, monkeypatch)
    defaults = client.get("/api/bench/defaults")
    assert defaults.status_code == 200
    body = defaults.json()
    assert body["targets"] == ["agent_memory", "mem0", "hy_memory", "memos"]
    assert body["levels"] == [1, 4, 8, 16, 32, 64]
    assert body["arm_choices"] == {
        "rerank": ["rerank_off", "rerank_on"],
        "async": ["sync_add", "async_add"],
        "user": ["same_user", "per_worker_user"],
    }
    for key in ("search_seconds", "add_multiplier", "sla_ms", "warmup_turns", "top_k", "rounds"):
        assert key in body
    active = client.get("/api/bench/runs/active")
    assert active.status_code == 200
    payload = active.json()
    assert payload["active"] is False
    assert payload["can_stop"] is False
    for key in ("object_index", "object_total", "level_index", "level_total", "stage"):
        assert key in payload


def test_post_runs_202_state_file_active_and_invalid_id(tmp_path: Path, monkeypatch) -> None:
    client, root, _reports = _make_client(tmp_path, monkeypatch)
    monkeypatch.setattr(runtime, "legacy_bench_pids", list)
    monkeypatch.setattr(runtime, "bench_lock_held", lambda path=None: False)
    monkeypatch.setattr(runtime, "process_stamp", lambda pid: "stamp-9")
    monkeypatch.setattr(runtime, "process_matches", lambda doc: doc.get("pid") == 5151)
    monkeypatch.setattr(
        stacks,
        "docker_ps",
        lambda: [{"name": "agent-memory-evaluation-elasticsearch-1", "status": "Up 2 weeks"}],
    )
    spawn: list[list[str]] = []

    def fake_spawn(argv: list[str], **kwargs: Any) -> FakeProc:
        del kwargs
        spawn.append(list(argv))
        return FakeProc(pid=5151)

    monkeypatch.setattr(runtime, "spawn_process", fake_spawn)
    response = client.post(
        "/api/bench/runs",
        json={
            "run_id": "route-run-1",
            "targets": ["mem0", "hy_memory"],
            "levels": [1, 4, 8],
            "arm_rerank": "rerank_on",
            "arm_async": "async_add",
            "arm_user": "per_worker_user",
            "search_seconds": 12.5,
            "add_multiplier": 3,
            "rounds": 2,
        },
    )
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "running"
    assert body["pid"] == 5151
    assert body["pid_start"] == "stamp-9"
    assert body["targets"] == ["mem0", "hy_memory"]
    assert body["arm"]["rerank"] == "rerank_on"
    state_file = json.loads((root / "route-run-1" / "run-state.json").read_text("utf-8"))
    assert state_file["pid"] == 5151
    assert state_file["pid_start"] == "stamp-9"
    assert state_file["status"] == "running"
    assert state_file["object_total"] == 2
    assert state_file["level_total"] == 3
    assert state_file["params"]["search_seconds"] == 12.5
    assert state_file["params"]["rounds"] == 2
    assert (root / "route-run-1" / "container-state-before.json").is_file()
    assert spawn and "mem_eval_workbench.cli.bench_cli" in spawn[0]

    active = client.get("/api/bench/runs/active").json()
    assert active["active"] is True
    assert active["can_stop"] is True
    assert active["object_index"] == 0
    assert active["object_total"] == 2
    assert active["level_index"] == 0
    assert active["level_total"] == 3
    assert active["stage"] == "starting"
    runtime.update_state(
        root / "route-run-1",
        object_index=1,
        level_index=2,
        current_system="mem0",
        stage="concurrency",
    )
    active2 = client.get("/api/bench/runs/active").json()
    assert active2["object_index"] == 1
    assert active2["level_index"] == 2
    assert active2["stage"] == "concurrency"

    bad = client.post("/api/bench/runs", json={"run_id": ".."})
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "invalid_path"


def test_list_detail_summary_effect_etag_routes(tmp_path: Path, monkeypatch) -> None:
    client, root, _reports = _make_client(tmp_path, monkeypatch)
    run_dir = _write_state(root, "multi-1", status="succeeded", targets=["agent_memory", "mem0"])
    (run_dir / "plan.json").write_text(
        json.dumps({"run_id": "multi-1", "targets": ["agent_memory", "mem0"]}), encoding="utf-8"
    )
    for system in ("agent_memory", "mem0"):
        target = run_dir / system
        target.mkdir()
        summary = {"system": system, "effect": {"recall@10": 0.5}}
        if system == "agent_memory":
            summary["caveats"] = [{"code": "A", "message": "m"}]
        (target / "summary.json").write_text(json.dumps(summary), encoding="utf-8")

    listed = client.get("/api/bench/runs")
    assert listed.status_code == 200
    assert listed.headers.get("etag")
    payload = listed.json()
    assert payload["count"] == 1
    assert payload["runs"][0]["run_id"] == "multi-1"
    cached = client.get("/api/bench/runs", headers={"If-None-Match": listed.headers["etag"]})
    assert cached.status_code == 304

    detail = client.get("/api/bench/runs/multi-1")
    assert detail.status_code == 200
    assert detail.json()["run_id"] == "multi-1"

    summary = client.get("/api/bench/runs/multi-1/summary")
    assert summary.status_code == 200
    summary_json = summary.json()
    assert set(summary_json["systems"]) == {"agent_memory", "mem0"}
    assert summary_json["caveats"] == [{"code": "A", "message": "m"}]
    cached_summary = client.get(
        "/api/bench/runs/multi-1/summary", headers={"If-None-Match": summary.headers["etag"]}
    )
    assert cached_summary.status_code == 304

    effect = client.get("/api/bench/runs/multi-1/effect")
    assert effect.status_code == 200
    assert effect.json()["systems"]["agent_memory"] == {"recall@10": 0.5}
    assert client.get("/api/bench/runs/missing/summary").status_code == 404
    assert client.get("/api/bench/runs/missing").status_code == 404


def test_stop_and_delete_routes(tmp_path: Path, monkeypatch) -> None:
    client, root, _reports = _make_client(tmp_path, monkeypatch)
    _write_state(root, "done-1", status="succeeded")
    deleted = client.delete("/api/bench/runs/done-1")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "run_id": "done-1"}
    assert not (root / "done-1").exists()

    _write_state(root, "live-del", status="running", pid=os.getpid(), pid_start="stale")
    assert client.delete("/api/bench/runs/live-del").status_code == 409

    flag = {"live": True}
    state_file = _write_state(root, "to-stop", status="running", pid=999, pid_start="s")
    monkeypatch.setattr(runtime, "process_matches", lambda doc: flag["live"])
    monkeypatch.setattr(runtime, "sleep", lambda seconds: None)

    def fake_kill(pid: int, sig: int) -> None:
        del pid, sig
        flag["live"] = False
        doc = json.loads((state_file / "run-state.json").read_text(encoding="utf-8"))
        doc["status"] = "stopped"
        (state_file / "run-state.json").write_text(json.dumps(doc), encoding="utf-8")

    monkeypatch.setattr(runtime, "kill_process_group", fake_kill)
    stopped = client.post("/api/bench/runs/to-stop/stop")
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "stopped"
    assert client.delete("/api/bench/runs/to-stop").status_code == 200


def test_delete_invalid_run_ids_return_400_without_touching_fs(tmp_path: Path, monkeypatch) -> None:
    client, root, _reports = _make_client(tmp_path, monkeypatch)
    sentinel = root / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    before = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    for encoded in ("%2e%2e", "%2e", "%2e%2e%2f%2e%2e", "a" * 65):
        response = client.delete(f"/api/bench/runs/{encoded}")
        assert response.status_code == 400, (encoded, response.status_code, response.text)
        assert response.json()["error"]["code"] == "invalid_path"
    assert sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*")) == before


def test_daily_http_entries_rejected_while_bench_active(tmp_path: Path, monkeypatch) -> None:
    client, root, _reports = _make_client(tmp_path, monkeypatch)
    _live_state(root, "active-bench", status="running")

    daily = client.post("/api/daily/runs", json={})
    assert daily.status_code == 409
    assert daily.json()["error"]["code"] == "conflict"
    assert "bench" in daily.json()["error"]["message"]

    routine = client.post("/api/routine-plans/daily_locomo/run")
    assert routine.status_code == 409

    launch = client.post("/api/launch", json={"profile_ids": ["p1"], "sample": {}})
    assert launch.status_code == 409

    task_start = client.post(f"/api/tasks/{'0' * 32}/start", json={})
    assert task_start.status_code == 409


def test_daily_entries_unchanged_without_bench_state(tmp_path: Path, monkeypatch) -> None:
    client, root, _reports = _make_client(tmp_path, monkeypatch)
    assert [p.name for p in root.iterdir() if not p.name.startswith(".")] == []
    calls: list[str] = []

    def fake_start(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        calls.append("start")
        return {"started": True}

    monkeypatch.setattr(daily_trigger_service, "start_daily_run", fake_start)
    daily = client.post("/api/daily/runs", json={})
    assert daily.status_code == 202
    assert calls == ["start"]

    monkeypatch.setattr(bench_trigger, "reconcile_or_conflict", lambda: {"recovered": []})
    monkeypatch.setattr(routine_plans, "manual_run_payload", lambda *a, **k: {})
    monkeypatch.setattr(
        "mem_eval_workbench.server.routes.routines.daily_suite_builder.available_daily_targets",
        lambda *a, **k: [],
    )
    routine = client.post("/api/routine-plans/daily_locomo/run")
    assert routine.status_code == 202
    launch = client.post("/api/launch", json={"profile_ids": ["p1"], "sample": {}})
    assert launch.status_code != 409
    task_start = client.post(f"/api/tasks/{'0' * 32}/start", json={})
    assert task_start.status_code != 409


def test_stale_recovery_runs_before_daily_start_and_failure_refuses(
    tmp_path: Path, monkeypatch
) -> None:
    client, root, _reports = _make_client(tmp_path, monkeypatch)
    _write_state(root, "stale-1", status="running", pid=99999999, pid_start="old")
    order: list[str] = []
    monkeypatch.setattr(runtime, "kill_run_processes", lambda run_dir: order.append("kill") or [1])
    monkeypatch.setattr(
        stacks,
        "verify_ports_released",
        lambda run_dir, *, gateway_owned: order.append("ports") or [8101],
    )
    monkeypatch.setattr(
        stacks,
        "restore_containers",
        lambda run_dir, *, kit_root: order.append("restore") or ["up:agent_memory"],
    )
    monkeypatch.setattr(
        stacks,
        "delete_bench_template",
        lambda *a, **k: order.append("template") or True,
    )

    def fake_start(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        order.append("start")
        return {"started": True}

    monkeypatch.setattr(daily_trigger_service, "start_daily_run", fake_start)
    response = client.post("/api/daily/runs", json={})
    assert response.status_code == 202
    assert order == ["kill", "ports", "restore", "template", "start"]

    _write_state(root, "stale-2", status="running", pid=99999999, pid_start="old")
    fail_order: list[str] = []
    monkeypatch.setattr(
        runtime, "kill_run_processes", lambda run_dir: fail_order.append("kill") or []
    )
    monkeypatch.setattr(
        stacks,
        "verify_ports_released",
        lambda run_dir, *, gateway_owned: (_ for _ in ()).throw(RuntimeError("端口未释放")),
    )
    monkeypatch.setattr(
        daily_trigger_service, "start_daily_run", lambda *a, **k: fail_order.append("start")
    )

    refused = client.post("/api/daily/runs", json={})
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "conflict"
    assert "start" not in fail_order


def test_workbench_startup_calls_reconcile_and_recovers_stale(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    monkeypatch.setattr(bench_trigger, "RUN_ROOT", root)
    calls: list[str] = []
    real = bench_trigger.reconcile_or_conflict

    def recording(run_root: Path | None = None) -> dict[str, Any]:
        calls.append("reconcile")
        return real(run_root)

    monkeypatch.setattr(bench_trigger, "reconcile_or_conflict", recording)
    bench = tmp_path / "bench"
    tasks = tmp_path / "tasks"
    reports = bench / "reports"
    sut = tmp_path / "sut"
    for folder in (bench, tasks, reports, sut):
        folder.mkdir(parents=True, exist_ok=True)
    cfg = WorkbenchConfig(
        bench=bench, sut=sut, root=tasks, daily_reports=reports, enable_scheduler=False
    )
    app = create_app(cfg)
    with TestClient(app, base_url="http://127.0.0.1:8744") as client:
        assert client.get("/api/bench/defaults").status_code == 200
    assert calls == ["reconcile"]

    _write_state(root, "stale-start", status="running", pid=99999999, pid_start="old")
    order: list[str] = []
    monkeypatch.setattr(runtime, "kill_run_processes", lambda run_dir: order.append("kill") or [])
    monkeypatch.setattr(
        stacks,
        "verify_ports_released",
        lambda run_dir, *, gateway_owned: order.append("ports") or [],
    )
    monkeypatch.setattr(
        stacks, "restore_containers", lambda run_dir, *, kit_root: order.append("restore") or []
    )
    monkeypatch.setattr(
        stacks, "delete_bench_template", lambda *a, **k: order.append("template") or True
    )
    app2 = create_app(cfg)
    with TestClient(app2, base_url="http://127.0.0.1:8744") as client:
        assert client.get("/api/bench/runs/active").json()["active"] is False
    assert order == ["kill", "ports", "restore", "template"]
    doc = json.loads((root / "stale-start" / "run-state.json").read_text(encoding="utf-8"))
    assert doc["status"] == "failed" and doc["stage"] == "recovered"
