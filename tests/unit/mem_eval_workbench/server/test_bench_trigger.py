"""Unit tests for bench trigger/reconciliation service, stacks runtime, and queries."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from mem_eval_workbench.server.errors import ConflictError, InvalidPathError, NotFoundError
from mem_eval_workbench.server.services import (
    bench_queries,
    bench_trigger,
    task_store,
)
from mem_eval_workbench.server.services import (
    bench_runtime as runtime,
)
from mem_eval_workbench.server.services import (
    bench_stacks as stacks,
)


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


class FakeProc:
    def __init__(self, pid: int = 4242, returncode: int | None = 0) -> None:
        self.pid = pid
        self.returncode = returncode

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int | None:
        del timeout
        return self.returncode


def _patch_start_env(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bench_trigger, "RUN_ROOT", root)
    monkeypatch.setattr(runtime, "legacy_bench_pids", list)
    monkeypatch.setattr(runtime, "bench_lock_held", lambda path=None: False)


def test_run_id_validation_and_delete_path_safety(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "runs"
    keep = root / "keep"
    keep.mkdir(parents=True)
    (keep / "sentinel.txt").write_text("keep", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    monkeypatch.setattr(bench_trigger, "RUN_ROOT", root)

    def tree() -> list[str]:
        return sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))

    before = tree()
    for bad in ("../..", "..", ".", "a" * 65, "bad/id", "bad\\id"):
        with pytest.raises(InvalidPathError):
            bench_trigger.delete_bench_run(bad, run_root=root)
        with pytest.raises(InvalidPathError):
            bench_trigger.get_bench_run(bad, run_root=root)
    assert tree() == before

    link = root / "linkrun"
    os.symlink(outside, link)
    with pytest.raises(InvalidPathError):
        bench_trigger.delete_bench_run("linkrun", run_root=root)
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "secret"

    done = _write_state(root, "done-1", status="succeeded")
    assert bench_trigger.delete_bench_run("done-1", run_root=root) == {
        "deleted": True,
        "run_id": "done-1",
    }
    assert not done.exists()
    assert (keep / "sentinel.txt").is_file()

    _live_state(root, "active-1")
    with pytest.raises(ConflictError):
        bench_trigger.delete_bench_run("active-1", run_root=root)
    _write_state(root, "stale-1", status="running", pid=99999999, pid_start="dead")
    with pytest.raises(ConflictError):
        bench_trigger.delete_bench_run("stale-1", run_root=root)
    with pytest.raises(NotFoundError):
        bench_trigger.delete_bench_run("missing-1", run_root=root)


def test_params_validation_and_defaults(monkeypatch) -> None:
    start = bench_trigger.normalize_params({})
    assert start["targets"] == ["agent_memory", "mem0", "hy_memory", "memos"]
    assert start["levels"] == [1, 4, 8, 16, 32, 64]
    assert start["arm_rerank"] == "rerank_off"
    assert start["arm_async"] == "sync_add"
    assert start["arm_user"] == "same_user"
    assert start["budget_seconds"] == 28800.0
    nested = bench_trigger.normalize_params(
        {
            "targets": "mem0",
            "levels": "1,4",
            "arm": {"rerank": "rerank_on", "async": "async_add", "user": "per_worker_user"},
            "warmup_turns": 0,
        }
    )
    assert nested["targets"] == ["mem0"]
    assert nested["levels"] == [1, 4]
    assert nested["arm_rerank"] == "rerank_on"
    assert nested["arm_async"] == "async_add"
    assert nested["arm_user"] == "per_worker_user"
    for bad in (
        {"targets": ["unknown"]},
        {"targets": []},
        {"levels": [0]},
        {"levels": []},
        {"rounds": 0},
        {"top_k": 0},
        {"add_multiplier": 0},
        {"arm_rerank": "bad"},
        {"arm": {"user": "bad"}},
        {"search_seconds": 0},
        {"add_multiplier": 1.5},
    ):
        with pytest.raises(ValueError):
            bench_trigger.normalize_params(bad)

    monkeypatch.setattr(bench_trigger, "RUN_ROOT", Path("/tmp/example-runs"))
    defaults = bench_trigger.get_bench_defaults()
    assert defaults["targets"] == ["agent_memory", "mem0", "hy_memory", "memos"]
    assert defaults["levels"] == [1, 4, 8, 16, 32, 64]
    assert defaults["arm_choices"] == {
        "rerank": ["rerank_off", "rerank_on"],
        "async": ["sync_add", "async_add"],
        "user": ["same_user", "per_worker_user"],
    }
    assert defaults["run_root"] == "/tmp/example-runs"


def test_docker_ps_format_and_capture_snapshot(tmp_path: Path, monkeypatch) -> None:
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "agent-memory-evaluation-redis-1\tUp 1h\n", "")

    monkeypatch.setattr(runtime, "run_cmd", fake_run)
    rows = stacks.docker_ps()
    assert seen == [["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"]]
    assert rows == [{"name": "agent-memory-evaluation-redis-1", "status": "Up 1h"}]

    rows = [
        {"name": "agent-memory-evaluation-redis-1", "status": "Up 2 weeks (healthy)"},
        {"name": "other", "status": "Up 1h"},
    ]
    monkeypatch.setattr(stacks, "docker_ps", lambda: rows)
    run_dir = tmp_path / "run"
    snapshot = stacks.capture_containers(run_dir)
    saved = json.loads((run_dir / "container-state-before.json").read_text(encoding="utf-8"))
    assert saved["containers"] == rows
    assert saved["stacks_running"] == {"agent_memory": True, "mem0": False, "memos": False}
    assert saved["captured_at"] == snapshot["captured_at"]
    assert saved["memos_data_dir"] == ""


def test_start_snapshot_state_and_spawn(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    _patch_start_env(root, monkeypatch)
    monkeypatch.setattr(runtime, "process_stamp", lambda pid: f"stamp-{pid}")
    monkeypatch.setattr(runtime, "process_matches", lambda doc: doc.get("pid") == 4242)
    monkeypatch.setattr(
        stacks,
        "docker_ps",
        lambda: [{"name": "agent-memory-evaluation-redis-1", "status": "Up 2 weeks (healthy)"}],
    )
    spawn_calls: list[dict[str, Any]] = []

    def fake_spawn(argv: list[str], **kwargs: Any) -> FakeProc:
        spawn_calls.append({"argv": list(argv), "kwargs": kwargs})
        return FakeProc(pid=4242)

    monkeypatch.setattr(runtime, "spawn_process", fake_spawn)
    payload = {
        "run_id": "r1",
        "targets": ["mem0"],
        "levels": [1, 4],
        "search_seconds": 5,
        "add_multiplier": 2,
        "sla_ms": 1000,
        "warmup_turns": 1,
        "top_k": 5,
        "rounds": 2,
        "arm": {"rerank": "rerank_on", "async": "async_add", "user": "per_worker_user"},
    }
    state = bench_trigger.start_bench_run(payload, triggered_by="tester", run_root=root)
    assert state["started"] is True
    assert state["status"] == "running"
    assert state["pid"] == 4242
    assert state["pid_start"] == "stamp-4242"
    assert state["triggered_by"] == "tester"
    assert state["targets"] == ["mem0"]
    assert state["arm"] == {"rerank": "rerank_on", "async": "async_add", "user": "per_worker_user"}
    saved = json.loads((root / "r1" / "run-state.json").read_text(encoding="utf-8"))
    assert saved["pid"] == 4242
    assert saved["pid_start"] == "stamp-4242"
    assert saved["status"] == "running"
    assert saved["object_total"] == 1
    assert saved["level_total"] == 2
    assert saved["stage"] == "starting"
    assert (root / "r1" / "container-state-before.json").is_file()
    call = spawn_calls[0]
    argv = call["argv"]
    assert "mem_eval_workbench.cli.bench_cli" in argv
    assert argv[argv.index("--run-id") + 1] == "r1"
    assert argv[argv.index("--arm-rerank") + 1] == "rerank_on"
    assert argv[argv.index("--arm-async") + 1] == "async_add"
    assert argv[argv.index("--arm-user") + 1] == "per_worker_user"
    assert argv[argv.index("--levels") + 1] == "1,4"
    assert call["kwargs"]["cwd"] == bench_trigger.KIT_ROOT
    assert call["kwargs"]["env"]["PYTHONPATH"].split(os.pathsep)[0] == str(bench_trigger.KIT_ROOT)
    assert call["kwargs"]["log_path"] == root / "r1" / "bench-trigger.log"

    root2 = tmp_path / "runs2"
    root2.mkdir()
    _write_state(root2, "dup-1", status="succeeded")
    monkeypatch.setattr(runtime, "process_matches", lambda doc: False)
    monkeypatch.setattr(stacks, "capture_containers", lambda run_dir: pytest.fail("no capture"))
    with pytest.raises(ConflictError, match="已存在"):
        bench_trigger.start_bench_run({"run_id": "dup-1"}, run_root=root2)


def test_start_rejections_legacy_lock_snapshot_and_spawn(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    _patch_start_env(root, monkeypatch)
    monkeypatch.setattr(runtime, "legacy_bench_pids", lambda: [1234, 5678])
    with pytest.raises(ConflictError, match="1234"):
        bench_trigger.start_bench_run({}, run_root=root)
    assert [p.name for p in root.iterdir() if not p.name.startswith(".")] == []

    monkeypatch.setattr(runtime, "legacy_bench_pids", list)
    monkeypatch.setattr(runtime, "bench_lock_held", lambda path=None: True)
    with pytest.raises(ConflictError, match="bench.lock"):
        bench_trigger.start_bench_run({}, run_root=root)

    monkeypatch.setattr(runtime, "bench_lock_held", lambda path=None: False)
    monkeypatch.setattr(
        stacks, "capture_containers", lambda run_dir: (_ for _ in ()).throw(RuntimeError("down"))
    )
    with pytest.raises(ConflictError, match="快照"):
        bench_trigger.start_bench_run({"run_id": "snapfail"}, run_root=root)
    saved = json.loads((root / "snapfail" / "run-state.json").read_text(encoding="utf-8"))
    assert saved["status"] == "failed"
    assert "快照" in saved["error"]

    monkeypatch.setattr(stacks, "capture_containers", lambda run_dir: {"containers": []})
    monkeypatch.setattr(
        runtime, "spawn_process", lambda *a, **k: (_ for _ in ()).throw(OSError("boom"))
    )
    with pytest.raises(OSError, match="boom"):
        bench_trigger.start_bench_run({"run_id": "spawnfail"}, run_root=root)
    saved = json.loads((root / "spawnfail" / "run-state.json").read_text(encoding="utf-8"))
    assert saved["status"] == "failed"
    assert "boom" in saved["error"]


def test_active_progress_and_stale_queries_do_not_recover(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    monkeypatch.setattr(bench_trigger, "RUN_ROOT", root)
    idle = bench_trigger.get_active_bench_run(root)
    assert idle["active"] is False and idle["can_stop"] is False
    for key in ("object_index", "object_total", "level_index", "level_total", "stage"):
        assert key in idle and idle[key] in (0, "idle")

    _live_state(
        root,
        "live-1",
        targets=["agent_memory", "mem0", "hy_memory", "memos"],
        object_index=2,
        object_total=4,
        level_index=3,
        level_total=6,
        stage="concurrency",
        current_system="mem0",
        arm={"rerank": "rerank_on", "async": "async_add", "user": "per_worker_user"},
    )
    active = bench_trigger.get_active_bench_run(root)
    assert active["active"] is True
    assert active["can_stop"] is True
    assert active["stale"] is False
    assert active["run_id"] == "live-1"
    assert active["object_index"] == 2
    assert active["object_total"] == 4
    assert active["level_index"] == 3
    assert active["level_total"] == 6
    assert active["stage"] == "concurrency"
    assert active["current_system"] == "mem0"
    assert active["pid"] == os.getpid()
    assert active["pid_start"] == task_store.process_stamp(os.getpid())
    listed = bench_trigger.list_bench_runs(root)
    assert listed["count"] == 1 and listed["active_run_id"] == "live-1"
    assert listed["runs"][0]["active"] is True
    detail = bench_trigger.get_bench_run("live-1", root)
    assert detail["active"] is True and detail["can_stop"] is True
    assert detail["object_index"] == 2 and detail["level_index"] == 3

    root2 = tmp_path / "runs2"
    root2.mkdir()
    _write_state(
        root2,
        "stale-1",
        status="running",
        pid=os.getpid(),
        pid_start="deliberately-wrong-stamp",
        object_total=4,
        level_total=6,
        stage="warmup",
    )
    assert runtime.process_matches(runtime.read_state(root2 / "stale-1")) is False
    monkeypatch.setattr(
        runtime,
        "kill_run_processes",
        lambda *a, **k: pytest.fail("GET must not recover"),
    )
    stale = bench_trigger.get_active_bench_run(root2)
    assert stale["active"] is False and stale["can_stop"] is False
    assert stale["stale"] is True and stale["status"] == "stale"
    stale_detail = bench_trigger.get_bench_run("stale-1", root2)
    assert stale_detail["stale"] is True and stale_detail["active"] is False
    assert bench_trigger.list_bench_runs(root2)["runs"][0]["stale"] is True
    assert bench_queries.active_payload(root2)["stale"] is True


def test_stop_graceful_and_forced_recovery(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    monkeypatch.setattr(bench_trigger, "RUN_ROOT", root)
    monkeypatch.setattr(runtime, "sleep", lambda seconds: None)
    monkeypatch.setattr(runtime, "monotonic", lambda: 100.0)

    flag = {"live": True}
    state = _write_state(root, "g1", status="running", pid=777, pid_start="s")
    state_file = state / "run-state.json"
    monkeypatch.setattr(runtime, "process_matches", lambda doc: flag["live"])
    calls: list[tuple[int, int]] = []

    def graceful_kill(pid: int, sig: int) -> None:
        calls.append((pid, sig))
        flag["live"] = False
        doc = json.loads(state_file.read_text(encoding="utf-8"))
        doc["status"] = "stopped"
        state_file.write_text(json.dumps(doc), encoding="utf-8")

    monkeypatch.setattr(runtime, "kill_process_group", graceful_kill)
    monkeypatch.setattr(
        runtime, "kill_run_processes", lambda *a, **k: pytest.fail("graceful stop no recovery")
    )
    result = bench_trigger.stop_bench_run("g1", root)
    assert result["status"] == "stopped" and result["stopping"] is False
    assert calls == [(777, signal.SIGTERM)]

    order: list[str] = []
    _write_state(
        root, "f1", status="running", pid=888, pid_start="s", gateway_owned=True, targets=["mem0"]
    )
    flag["live"] = True

    def forced_kill(pid: int, sig: int) -> None:
        order.append(f"signal:{pid}:{sig}")
        flag["live"] = False

    monkeypatch.setattr(runtime, "kill_process_group", forced_kill)
    monkeypatch.setattr(runtime, "kill_run_processes", lambda run_dir: order.append("kill") or [7])
    monkeypatch.setattr(
        stacks,
        "verify_ports_released",
        lambda run_dir, *, gateway_owned: order.append(f"ports:{gateway_owned}") or [8101],
    )
    monkeypatch.setattr(
        stacks,
        "restore_containers",
        lambda run_dir, *, kit_root: order.append("restore") or ["up:agent_memory"],
    )
    monkeypatch.setattr(
        stacks, "delete_bench_template", lambda *a, **k: order.append("template") or True
    )
    forced = bench_trigger.stop_bench_run("f1", root)
    assert forced["status"] == "stopped"
    assert forced["recovery"]["killed_pids"] == [7]
    assert forced["recovery"]["bench_template_deleted"] is True
    assert order == [
        f"signal:888:{int(signal.SIGTERM)}",
        "kill",
        "ports:True",
        "restore",
        "template",
    ]

    _write_state(root, "done-1", status="succeeded")
    with pytest.raises(ConflictError):
        bench_trigger.stop_bench_run("done-1", root)
    with pytest.raises(NotFoundError):
        bench_trigger.stop_bench_run("missing", root)


def test_reconcile_active_refusal_and_stale_recovery_order(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    monkeypatch.setattr(bench_trigger, "RUN_ROOT", root)
    _live_state(root, "active-1")
    monkeypatch.setattr(
        runtime, "kill_run_processes", lambda *a, **k: pytest.fail("active run must not recover")
    )
    with pytest.raises(ConflictError, match="正在运行"):
        bench_trigger.reconcile_or_conflict(root)
    assert bench_trigger.get_bench_run("active-1", root)["active"] is True

    root2 = tmp_path / "runs2"
    root2.mkdir()
    _write_state(root2, "s1", status="running", pid=99999999, pid_start="old", gateway_owned=True)
    order: list[Any] = []
    monkeypatch.setattr(
        runtime, "kill_run_processes", lambda run_dir: order.append("kill") or [11, 12]
    )
    monkeypatch.setattr(
        stacks,
        "verify_ports_released",
        lambda run_dir, *, gateway_owned: order.append(("ports", gateway_owned)) or [8101],
    )
    monkeypatch.setattr(
        stacks,
        "restore_containers",
        lambda run_dir, *, kit_root: order.append(("restore", kit_root)) or ["up:agent_memory"],
    )
    monkeypatch.setattr(
        stacks, "delete_bench_template", lambda *a, **k: order.append("template") or True
    )
    result = bench_trigger.reconcile_or_conflict(root2)
    assert result == {"recovered": ["s1"], "active": None}
    assert [entry if isinstance(entry, str) else entry[0] for entry in order] == [
        "kill",
        "ports",
        "restore",
        "template",
    ]
    assert order[1] == ("ports", True)
    doc = json.loads((root2 / "s1" / "run-state.json").read_text(encoding="utf-8"))
    assert doc["status"] == "failed" and doc["stage"] == "recovered"
    assert doc["recovery"]["killed_pids"] == [11, 12]
    assert doc["recovery"]["container_actions"] == ["up:agent_memory"]
    assert doc["recovery"]["bench_template_deleted"] is True
    order.clear()
    assert bench_trigger.reconcile_or_conflict(root2)["recovered"] == []
    assert order == []

    root3 = tmp_path / "runs3"
    root3.mkdir()
    _write_state(root3, "fail-1", status="running", pid=99999999, pid_start="old")
    fail_log: list[str] = []
    monkeypatch.setattr(
        runtime, "kill_run_processes", lambda run_dir: fail_log.append("kill") or []
    )
    monkeypatch.setattr(
        stacks,
        "verify_ports_released",
        lambda run_dir, *, gateway_owned: (_ for _ in ()).throw(RuntimeError("端口未释放: [8101]")),
    )
    monkeypatch.setattr(
        stacks, "restore_containers", lambda *a, **k: pytest.fail("must not restore")
    )
    with pytest.raises(ConflictError, match="恢复失败"):
        bench_trigger.reconcile_or_conflict(root3)
    assert fail_log == ["kill"]
    doc3 = json.loads((root3 / "fail-1" / "run-state.json").read_text(encoding="utf-8"))
    assert doc3["status"] == "running" and "端口未释放" in doc3["recovery_error"]
    with pytest.raises(ConflictError):
        bench_trigger.reconcile_or_conflict(root3)

    root4 = tmp_path / "runs4"
    root4.mkdir()
    _write_state(root4, "recycled", status="running", pid=os.getpid(), pid_start="mismatched-stamp")
    mismatch: list[str] = []
    monkeypatch.setattr(
        runtime, "kill_run_processes", lambda run_dir: mismatch.append("kill") or []
    )
    monkeypatch.setattr(stacks, "verify_ports_released", lambda run_dir, *, gateway_owned: [])
    monkeypatch.setattr(stacks, "restore_containers", lambda run_dir, *, kit_root: [])
    monkeypatch.setattr(stacks, "delete_bench_template", lambda *a, **k: False)
    assert bench_trigger.reconcile_or_conflict(root4)["recovered"] == ["recycled"]
    assert mismatch == ["kill"]


def test_flock_exclusive_stays_held_until_fd_closed(tmp_path: Path) -> None:
    lock = tmp_path / "bench.lock"
    fd = runtime.acquire_bench_lock(lock)
    try:
        assert runtime.bench_lock_held(lock) is True
        with pytest.raises(BlockingIOError):
            runtime.acquire_bench_lock(lock)
        denied = subprocess.run(["flock", "-n", str(lock), "true"], check=False)
        assert denied.returncode != 0
    finally:
        os.close(fd)
    assert runtime.bench_lock_held(lock) is False
    allowed = subprocess.run(["flock", "-n", str(lock), "true"], check=False)
    assert allowed.returncode == 0
    fd2 = runtime.acquire_bench_lock(lock)
    os.close(fd2)


def test_spawn_process_uses_close_fds_and_new_session(tmp_path: Path, monkeypatch) -> None:
    captured: dict[str, Any] = {}

    class FakePopen:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured["args"] = args
            captured["kwargs"] = kwargs

    monkeypatch.setattr(runtime.subprocess, "Popen", FakePopen)
    log = tmp_path / "child.log"
    runtime.spawn_process(["echo", "x"], log_path=log)
    assert captured["kwargs"]["close_fds"] is True
    assert captured["kwargs"]["start_new_session"] is True
    assert log.is_file()


def test_compose_argv_restore_isolation_and_es_template(tmp_path: Path, monkeypatch) -> None:
    argv, env = stacks.compose_invocation("agent_memory", "up", kit_root=tmp_path)
    assert argv == [
        "docker",
        "compose",
        "-p",
        "agent-memory-evaluation",
        "-f",
        "/opt/agent-memory/evaluation/environment/docker-compose.yml",
        "up",
        "-d",
    ]
    assert isinstance(env, dict)
    with pytest.raises(ValueError):
        stacks.compose_invocation("memos", "up", kit_root=tmp_path)
    memos_argv, memos_env = stacks.compose_invocation(
        "memos", "up", kit_root=tmp_path, memos_data_dir="/tmp/run/memos-data"
    )
    assert memos_argv[1:5] == ["compose", "-p", "memkit-bench-memos", "-f"]
    assert memos_env["BENCH_MEMOS_DATA_DIR"] == "/tmp/run/memos-data"

    monkeypatch.setattr(
        runtime,
        "run_cmd",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "compose failed"),
    )
    with pytest.raises(RuntimeError, match="compose failed"):
        stacks.run_compose("mem0", "down", kit_root=tmp_path)

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "container-state-before.json").write_text(
        json.dumps(
            {
                "captured_at": "t",
                "containers": [],
                "stacks_running": {"agent_memory": True, "mem0": False, "memos": False},
                "memos_data_dir": "",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(stacks, "docker_ps", list)
    monkeypatch.setattr(stacks, "docker_names", lambda **kw: ["memkit-bench-mem0-qdrant"])
    calls: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        stacks,
        "run_compose",
        lambda stack, action, *, kit_root, memos_data_dir=None: calls.append(
            (stack, action, memos_data_dir)
        ),
    )
    actions = stacks.restore_containers(run_dir, kit_root=tmp_path)
    assert calls == [("agent_memory", "up", None), ("mem0", "down", None)]
    assert actions == ["up:agent_memory", "down:mem0"]

    calls.clear()
    monkeypatch.setattr(
        stacks,
        "docker_ps",
        lambda: [{"name": "agent-memory-evaluation-redis-1", "status": "Up 1h"}],
    )
    monkeypatch.setattr(stacks, "docker_names", lambda **kw: [])
    assert stacks.restore_containers(run_dir, kit_root=tmp_path) == []
    assert calls == []

    (tmp_path / "empty").mkdir()
    with pytest.raises(RuntimeError, match="快照"):
        stacks.restore_containers(tmp_path / "empty", kit_root=tmp_path)

    rows = [
        {"name": "agent-memory-evaluation-redis-1", "status": "Up 1h"},
        {"name": "memkit-bench-memos-api", "status": "Up 1h"},
    ]
    monkeypatch.setattr(stacks, "docker_ps", lambda: rows)
    monkeypatch.setattr(stacks, "docker_names", lambda **kw: [])
    waits: list[tuple[int, ...]] = []
    http_waits: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        stacks, "wait_ports", lambda ports, timeout=300.0: waits.append(tuple(ports))
    )
    monkeypatch.setattr(stacks, "wait_http", lambda urls, timeout=300.0: http_waits.append(urls))
    calls.clear()
    actions = stacks.isolate_for_object("mem0", run_dir, kit_root=tmp_path)
    assert calls == [
        ("agent_memory", "stop", None),
        ("memos", "stop", str(run_dir / "memos-data")),
        ("mem0", "up", None),
    ]
    assert waits == [(6333,)]
    assert http_waits == [("http://127.0.0.1:6333/collections",)]
    assert actions == ["stop:agent_memory", "stop:memos", "up:mem0", "ready:mem0"]

    calls.clear()
    monkeypatch.setattr(
        stacks,
        "docker_ps",
        lambda: [
            {"name": "agent-memory-evaluation-redis-1", "status": "Up 1h"},
            {"name": "memkit-bench-mem0-qdrant", "status": "Up 1h"},
            {"name": "memkit-bench-memos-api", "status": "Up 1h"},
        ],
    )
    actions = stacks.isolate_for_object("hy_memory", run_dir, kit_root=tmp_path)
    assert [c[0] for c in calls] == ["agent_memory", "mem0", "memos"]
    assert all(c[1] == "stop" for c in calls)
    assert actions == ["stop:agent_memory", "stop:mem0", "stop:memos"]

    captured_requests: list[tuple[str, str]] = []

    class FakeResponse:
        status = 200

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    def fake_urlopen(request: Any, timeout: float = 0) -> FakeResponse:
        del timeout
        captured_requests.append((request.full_url, request.get_method()))
        return FakeResponse()

    monkeypatch.setattr(stacks.urllib.request, "urlopen", fake_urlopen)
    assert stacks.delete_bench_template("http://es:9200") is True
    assert captured_requests == [("http://es:9200/_template/bench_perf_no_replica", "DELETE")]
    assert "/_template/perf_no_replica" not in captured_requests[0][0]

    def raise_404(request: Any, timeout: float = 0) -> Any:
        del timeout
        raise urllib.error.HTTPError(request.full_url, 404, "not found", {}, None)

    monkeypatch.setattr(stacks.urllib.request, "urlopen", raise_404)
    assert stacks.delete_bench_template("http://es:9200") is False

    def raise_500(request: Any, timeout: float = 0) -> Any:
        del timeout
        raise urllib.error.HTTPError(request.full_url, 500, "boom", {}, None)

    monkeypatch.setattr(stacks.urllib.request, "urlopen", raise_500)
    with pytest.raises(RuntimeError, match="HTTP 500"):
        stacks.delete_bench_template("http://es:9200")


def test_verify_ports_released_and_backend_port_discovery(tmp_path: Path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    (run_dir / "mem0").mkdir(parents=True)
    (run_dir / "environment.json").write_text(
        json.dumps({"backend": {"pid": 1, "port": 8301}}), encoding="utf-8"
    )
    (run_dir / "mem0" / "backend.log").write_text(
        '{"port": 0}\nready 127.0.0.1:8302\n', encoding="utf-8"
    )
    assert stacks.discover_backend_ports(run_dir) == [8301, 8302]
    open_ports = {8101: True, 8301: False, 8302: False}
    monkeypatch.setattr(runtime, "port_is_open", lambda port: open_ports.get(port, False))
    with pytest.raises(RuntimeError, match="8101"):
        stacks.verify_ports_released(run_dir, gateway_owned=True)
    assert stacks.verify_ports_released(run_dir, gateway_owned=False) == [8301, 8302]
    open_ports[8101] = False
    assert stacks.verify_ports_released(run_dir, gateway_owned=True) == [8101, 8301, 8302]
    open_ports[8302] = True
    with pytest.raises(RuntimeError, match="8302"):
        stacks.verify_ports_released(run_dir, gateway_owned=False)


def test_discover_backend_ports_ignores_gateway_url_in_error_log(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    (run_dir / "memos").mkdir(parents=True)
    (run_dir / "environment.json").write_text(
        json.dumps({"backend": {"pid": 1, "port": 8411}}), encoding="utf-8"
    )
    (run_dir / "memos" / "backend.log").write_text(
        "python -m mem_eval_workbench.bench.backends.memos: error: "
        "unrecognized arguments: --gateway-url http://127.0.0.1:8101/v1\n"
        "memos backend listening on http://127.0.0.1:8412 cube=c\n",
        encoding="utf-8",
    )
    ports = stacks.discover_backend_ports(run_dir)
    assert ports == [8411, 8412]
    assert 8101 not in ports


def test_summary_effect_queries_and_legacy_single_layout(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "runs"
    monkeypatch.setattr(bench_trigger, "RUN_ROOT", root)
    run_dir = root / "multi-1"
    run_dir.mkdir(parents=True)
    (run_dir / "plan.json").write_text(
        json.dumps({"targets": ["agent_memory", "mem0", "memos"], "run_id": "multi-1"}),
        encoding="utf-8",
    )
    _write_state(root, "multi-1", status="succeeded", targets=["agent_memory", "mem0", "memos"])
    for system in ("agent_memory", "mem0"):
        target = run_dir / system
        target.mkdir()
        summary: dict[str, Any] = {
            "system": system,
            "caveats": [{"code": "A", "message": "x"}],
            "concurrency_limits": [{"system": system, "source": "s", "evidence": "e"}],
        }
        if system == "agent_memory":
            summary["effect"] = {"recall@10": 0.5, "ndcg@10": 0.4}
        else:
            summary["caveats"].append({"code": "A", "message": "dup"})
            summary["caveats"].append({"code": "B", "message": "y"})
        (target / "summary.json").write_text(json.dumps(summary), encoding="utf-8")

    summary = bench_trigger.get_bench_summary("multi-1", root)
    assert summary["run_id"] == "multi-1"
    assert set(summary["systems"]) == {"agent_memory", "mem0"}
    assert summary["missing"] == ["memos"]
    assert [c["code"] for c in summary["caveats"]] == ["A", "B"]
    assert len(summary["concurrency_limits"]) == 2
    assert summary["plan"]["targets"] == ["agent_memory", "mem0", "memos"]
    effect = bench_trigger.get_bench_effect("multi-1", root)
    assert effect["systems"]["agent_memory"] == {"recall@10": 0.5, "ndcg@10": 0.4}
    assert effect["systems"]["mem0"]["effect_unavailable"] is True
    assert "缺少 effect" in effect["systems"]["mem0"]["reason"]
    assert effect["systems"]["memos"]["effect_unavailable"] is True
    assert effect["missing"] == ["memos"]

    single = root / "single-1"
    single.mkdir()
    (single / "plan.json").write_text(
        json.dumps({"targets": ["agent_memory"], "run_id": "single-1"}), encoding="utf-8"
    )
    _write_state(root, "single-1", status="succeeded", targets=["agent_memory"])
    (single / "summary.json").write_text(
        json.dumps({"system": "agent_memory", "effect": {"hit@10": 1.0}}), encoding="utf-8"
    )
    assert "agent_memory" in bench_trigger.get_bench_summary("single-1", root)["systems"]
    assert bench_trigger.get_bench_effect("single-1", root)["systems"]["agent_memory"] == {
        "hit@10": 1.0
    }
    with pytest.raises(NotFoundError):
        bench_trigger.get_bench_summary("missing", root)
    with pytest.raises(NotFoundError):
        bench_trigger.get_bench_run("missing", root)
