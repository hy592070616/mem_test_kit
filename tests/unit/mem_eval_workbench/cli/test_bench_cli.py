"""Unit tests for mem-bench child CLI, progress, gateway, and daily CLI mutex guard."""

from __future__ import annotations

import json
import os
import sys
import tomllib
from pathlib import Path
from typing import Any

from mem_eval_workbench.bench.backends import agent_memory as am_backend
from mem_eval_workbench.bench.backends import mem0 as mem0_backend
from mem_eval_workbench.bench.executor_process import (
    BACKEND_SPECS,
    LaunchContext,
    backend_argv,
)
from mem_eval_workbench.cli import bench_child, bench_cli, daily_cli
from mem_eval_workbench.server.services import (
    bench_runtime as runtime,
)
from mem_eval_workbench.server.services import (
    bench_stacks as stacks,
)
from mem_eval_workbench.server.services import (
    bench_trigger,
    task_store,
)


class FakeProc:
    def __init__(self, pid: int = 800, returncode: int | None = 0) -> None:
        self.pid = pid
        self.returncode = returncode

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int | None:
        del timeout
        return self.returncode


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


def _opts(tmp_path: Path, **overrides: Any) -> bench_child.RunOptions:
    values: dict[str, Any] = {
        "run_id": "r1",
        "run_root": tmp_path,
        "targets": ("agent_memory", "mem0"),
        "levels": (1, 4, 8),
        "search_seconds": 3.0,
        "add_multiplier": 2,
        "sla_ms": 1000.0,
        "warmup_turns": 1,
        "top_k": 5,
        "rounds": 1,
        "arm_rerank": "rerank_off",
        "arm_async": "sync_add",
        "arm_user": "same_user",
        "gateway_url": "http://127.0.0.1:8101/v1",
        "corpus": tmp_path / "_corpus" / "corpus.json",
        "visibility_cap_s": 15.0,
        "budget_seconds": 28800.0,
        "backend_start_timeout": 10.0,
        "kit_root": bench_trigger.KIT_ROOT,
    }
    values.update(overrides)
    return bench_child.RunOptions(**values)


def test_mem_bench_help_invalid_args_and_console_script() -> None:
    assert bench_cli.main(["--help"]) == 0
    assert bench_cli.main([]) == 2
    assert bench_cli.main(["run", "--run-id", ".."]) == 2
    repo_root = Path(__file__).resolve().parents[4]
    pyproj = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproj["project"]["scripts"]["mem-bench"] == "mem_eval_workbench.cli.bench_cli:main"


def test_child_lock_conflict_and_legacy_rejection(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "runs"
    lock = tmp_path / "bench.lock"
    monkeypatch.setattr(runtime, "BENCH_LOCK_PATH", lock)
    fd = runtime.acquire_bench_lock(lock)
    try:
        rc = bench_cli.main(
            [
                "run",
                "--run-id",
                "locked-1",
                "--run-root",
                str(root),
                "--targets",
                "mem0",
                "--levels",
                "1",
                "--kit-root",
                str(bench_trigger.KIT_ROOT),
            ]
        )
    finally:
        os.close(fd)
    assert rc == 4
    state = json.loads((root / "locked-1" / "run-state.json").read_text(encoding="utf-8"))
    assert state["status"] == "failed"
    assert state["exit_code"] == 4
    assert "bench.lock" in state["error"]

    monkeypatch.setattr(runtime, "legacy_bench_pids", lambda: [4321])
    rc2 = bench_cli.main(
        [
            "run",
            "--run-id",
            "legacy-1",
            "--run-root",
            str(root),
            "--targets",
            "mem0",
            "--levels",
            "1",
            "--kit-root",
            str(bench_trigger.KIT_ROOT),
        ]
    )
    assert rc2 == 4
    state2 = json.loads((root / "legacy-1" / "run-state.json").read_text(encoding="utf-8"))
    assert state2["status"] == "failed"
    assert "4321" in state2["error"]
    assert runtime.bench_lock_held(lock) is False


def test_child_run_happy_path_and_stop_path(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "runs"
    lock = tmp_path / "bench.lock"
    monkeypatch.setattr(runtime, "BENCH_LOCK_PATH", lock)
    monkeypatch.setattr(runtime, "legacy_bench_pids", list)
    monkeypatch.setattr(runtime, "process_stamp", lambda pid: "ps-1")
    monkeypatch.setattr(bench_child, "MONITOR_INTERVAL_S", 0.01)
    gateway_calls: list[str] = []
    monkeypatch.setattr(
        bench_child,
        "ensure_gateway",
        lambda run_dir, opts: gateway_calls.append("gateway") or {"started": True, "pid": 900},
    )
    spawn_calls: list[list[str]] = []

    def fake_spawn(argv: list[str], **kwargs: Any) -> FakeProc:
        del kwargs
        spawn_calls.append(list(argv))
        return FakeProc(pid=801, returncode=0)

    monkeypatch.setattr(runtime, "spawn_process", fake_spawn)
    cleanup_calls: list[dict[str, Any]] = []

    def fake_cleanup(run_dir: Path, *, gateway_owned: bool, kit_root: Path) -> dict[str, Any]:
        cleanup_calls.append(
            {"run_dir": run_dir, "gateway_owned": gateway_owned, "kit_root": kit_root}
        )
        return {
            "killed_pids": [],
            "ports_checked": [8101],
            "container_actions": [],
            "deleted": True,
        }

    monkeypatch.setattr(bench_child, "cleanup_run", fake_cleanup)
    argv = [
        "run",
        "--run-id",
        "ok-1",
        "--run-root",
        str(root),
        "--targets",
        "mem0",
        "--levels",
        "1,4",
        "--search-seconds",
        "3",
        "--add-multiplier",
        "2",
        "--rounds",
        "2",
        "--arm-rerank",
        "rerank_on",
        "--arm-async",
        "async_add",
        "--arm-user",
        "per_worker_user",
        "--kit-root",
        str(bench_trigger.KIT_ROOT),
    ]
    rc = bench_cli.main(argv)
    assert rc == 0
    assert gateway_calls == ["gateway"]
    state = json.loads((root / "ok-1" / "run-state.json").read_text(encoding="utf-8"))
    assert state["status"] == "succeeded"
    assert state["phase"] == "succeeded"
    assert state["stage"] == "done"
    assert state["exit_code"] == 0
    assert state["gateway_owned"] is True
    assert state["executor_pid"] == 801
    assert state["pid_start"] == "ps-1"
    assert state["object_total"] == 1 and state["object_index"] == 1
    assert state["level_total"] == 2 and state["level_index"] == 2
    assert state["recovery"]["ports_checked"] == [8101]
    assert cleanup_calls == [
        {
            "run_dir": root / "ok-1",
            "gateway_owned": True,
            "kit_root": bench_trigger.KIT_ROOT,
        }
    ]
    executor_argv = spawn_calls[0]
    assert "mem_eval_workbench.bench.executor" in executor_argv
    assert executor_argv[executor_argv.index("--run-id") + 1] == "ok-1"
    assert executor_argv[executor_argv.index("--targets") + 1] == "mem0"
    assert executor_argv[executor_argv.index("--arm-rerank") + 1] == "rerank_on"
    assert executor_argv[executor_argv.index("--arm-async") + 1] == "async_add"
    assert executor_argv[executor_argv.index("--arm-user") + 1] == "per_worker_user"
    assert "--backend-cmd" in executor_argv
    assert runtime.bench_lock_held(lock) is False

    monkeypatch.setattr(bench_child, "cleanup_run", fake_cleanup)

    def fake_install(stop: Any) -> None:
        stop.set()

    def fake_terminate(proc: Any) -> None:
        proc.returncode = -15

    monkeypatch.setattr(bench_cli, "_install_stop_handlers", fake_install)
    monkeypatch.setattr(bench_child, "terminate_executor", fake_terminate)
    monkeypatch.setattr(
        runtime, "spawn_process", lambda argv, **kw: FakeProc(pid=802, returncode=None)
    )
    rc_stop = bench_cli.main(
        [
            "run",
            "--run-id",
            "stop-1",
            "--run-root",
            str(root),
            "--targets",
            "mem0",
            "--levels",
            "1",
            "--kit-root",
            str(bench_trigger.KIT_ROOT),
        ]
    )
    assert rc_stop == 0
    stop_state = json.loads((root / "stop-1" / "run-state.json").read_text(encoding="utf-8"))
    assert stop_state["status"] == "stopped"
    assert stop_state["phase"] == "stopped"
    assert stop_state["stage"] == "done"
    assert runtime.bench_lock_held(lock) is False


def test_child_failed_run_preserves_actual_progress(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "runs"
    lock = tmp_path / "bench.lock"
    monkeypatch.setattr(runtime, "BENCH_LOCK_PATH", lock)
    monkeypatch.setattr(runtime, "legacy_bench_pids", list)
    monkeypatch.setattr(runtime, "process_stamp", lambda pid: "ps-1")
    monkeypatch.setattr(bench_child, "MONITOR_INTERVAL_S", 0.01)
    monkeypatch.setattr(
        bench_child, "ensure_gateway", lambda run_dir, opts: {"started": False, "pid": None}
    )

    def fake_spawn(argv: list[str], **kwargs: Any) -> FakeProc:
        del argv, kwargs
        run_dir = root / "fail-1"
        raw = run_dir / "agent_memory" / "raw"
        raw.mkdir(parents=True, exist_ok=True)
        (raw / "concurrency.jsonl").write_text("{}\n" * 10, encoding="utf-8")
        runtime.update_state(run_dir, current_system="agent_memory", stage="concurrency")
        return FakeProc(pid=803, returncode=3)

    monkeypatch.setattr(runtime, "spawn_process", fake_spawn)
    monkeypatch.setattr(
        bench_child,
        "cleanup_run",
        lambda run_dir, *, gateway_owned, kit_root: {
            "killed_pids": [],
            "ports_checked": [],
            "container_actions": [],
            "bench_template_deleted": True,
        },
    )
    rc = bench_cli.main(
        [
            "run",
            "--run-id",
            "fail-1",
            "--run-root",
            str(root),
            "--targets",
            "agent_memory,mem0",
            "--levels",
            "1,4,8,16,32,64",
            "--kit-root",
            str(bench_trigger.KIT_ROOT),
        ]
    )
    assert rc == 3
    state = json.loads((root / "fail-1" / "run-state.json").read_text(encoding="utf-8"))
    assert state["status"] == "failed"
    assert state["object_index"] == 1
    assert state["object_total"] == 2
    assert state["level_index"] == 5
    assert state["level_total"] == 6


def test_supervise_writes_pid_updates_progress_and_execs(tmp_path: Path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "plan.json").write_text(
        json.dumps({"targets": ["agent_memory", "mem0"], "params": {"levels": [1, 4]}}),
        encoding="utf-8",
    )
    order: list[str] = []

    def fake_isolate(
        system: str, rd: Path, *, kit_root: Path, wait_timeout: float = 0
    ) -> list[str]:
        del kit_root, wait_timeout
        order.append(f"isolate:{system}:{rd.name}")
        return ["stop:agent_memory", "up:mem0"]

    monkeypatch.setattr(stacks, "isolate_for_object", fake_isolate)
    execs: list[tuple[str, list[str]]] = []

    def fake_execv(path: str, argv: list[str]) -> None:
        order.append("exec")
        execs.append((path, list(argv)))

    monkeypatch.setattr(bench_cli.os, "execv", fake_execv)
    rc = bench_cli.main(
        [
            "supervise",
            "--system",
            "mem0",
            "--bench-run-dir",
            str(run_dir),
            "--kit-root",
            str(bench_trigger.KIT_ROOT),
            "--port",
            "0",
            "--gateway-url",
            "http://127.0.0.1:8101/v1",
        ]
    )
    assert rc == 1
    assert (run_dir / "pids" / "mem0.pid").read_text(encoding="utf-8") == str(os.getpid())
    state = json.loads((run_dir / "run-state.json").read_text(encoding="utf-8"))
    assert state["current_system"] == "mem0"
    assert state["object_index"] == 2
    assert state["object_total"] == 2
    assert state["level_index"] == 0
    assert state["level_total"] == 2
    assert state["stage"] == "starting_object"
    assert order == ["isolate:mem0:run", "exec"]
    spec = BACKEND_SPECS["mem0"]
    assert execs == [
        (
            spec.python,
            [
                spec.python,
                "-m",
                spec.module,
                "--port",
                "0",
                "--gateway-url",
                "http://127.0.0.1:8101/v1",
            ],
        )
    ]

    monkeypatch.setattr(
        stacks,
        "isolate_for_object",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stack boom")),
    )
    rc_fail = bench_cli.main(
        [
            "supervise",
            "--system",
            "mem0",
            "--bench-run-dir",
            str(run_dir),
            "--kit-root",
            str(bench_trigger.KIT_ROOT),
        ]
    )
    assert rc_fail == 1
    failed = json.loads((run_dir / "run-state.json").read_text(encoding="utf-8"))
    assert failed["stage"] == "object_error"
    assert "stack boom" in failed["error"]


def test_supervise_keeps_backend_run_dir_from_real_executor_argv(
    tmp_path: Path, monkeypatch
) -> None:
    opts = _opts(tmp_path, run_id="argfix-1")
    run_dir = tmp_path / "argfix-1"
    run_dir.mkdir()
    (run_dir / "plan.json").write_text(
        json.dumps({"targets": ["agent_memory", "mem0"], "params": {"levels": [1, 4]}}),
        encoding="utf-8",
    )
    runtime.write_state(run_dir, {"run_id": "argfix-1", "status": "running", "stage": "starting"})
    executor_cmd = bench_child.build_executor_cmd(opts, run_dir)
    overrides: dict[str, str] = {}
    for idx, token in enumerate(executor_cmd):
        if token == "--backend-cmd":
            system, _, command = executor_cmd[idx + 1].partition("=")
            overrides[system] = command
    assert sorted(overrides) == ["agent_memory", "mem0"]

    isolated: list[tuple[str, Path]] = []

    def fake_isolate(
        system: str, rd: Path, *, kit_root: Path, wait_timeout: float = 0
    ) -> list[str]:
        del kit_root, wait_timeout
        isolated.append((system, rd))
        return []

    monkeypatch.setattr(stacks, "isolate_for_object", fake_isolate)
    execs: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(bench_cli.os, "execv", lambda path, argv: execs.append((path, list(argv))))
    expected_index = {"agent_memory": 1, "mem0": 2}
    for system in ("agent_memory", "mem0"):
        spec = BACKEND_SPECS[system]
        object_dir = run_dir / system
        ctx = LaunchContext(
            run_id=opts.run_id,
            gateway_url=opts.gateway_url,
            object_dir=object_dir,
            arm_rerank=opts.arm_rerank,
            arm_async=opts.arm_async,
            arm_user=opts.arm_user,
        )
        argv = backend_argv(spec, ctx, overrides[system])
        assert argv[:4] == [
            sys.executable,
            "-m",
            "mem_eval_workbench.cli.bench_cli",
            "supervise",
        ]
        assert bench_cli.main(argv[3:]) == 1

        exec_path, exec_argv = execs[-1]
        assert exec_path == spec.python
        assert exec_argv[:3] == [spec.python, "-m", spec.module]
        backend_args = exec_argv[3:]
        assert backend_args.count("--run-dir") == 1
        assert backend_args[backend_args.index("--run-dir") + 1] == str(object_dir)
        if system == "agent_memory":
            parsed_am = am_backend._parse_args(backend_args)
            assert parsed_am.run_dir == str(object_dir)
            assert parsed_am.run_id == opts.run_id
        else:
            parsed_mem0 = mem0_backend.build_arg_parser().parse_args(backend_args)
            assert parsed_mem0.run_dir == str(object_dir)
        assert (run_dir / "pids" / f"{system}.pid").read_text(encoding="utf-8") == str(os.getpid())
        assert not (object_dir / "pids").exists()
        assert not (object_dir / "run-state.json").exists()
        state = json.loads((run_dir / "run-state.json").read_text(encoding="utf-8"))
        assert state["current_system"] == system
        assert state["object_index"] == expected_index[system]
        assert state["object_total"] == 2
        assert state["level_total"] == 2
        assert state["stage"] == "starting_object"
        assert isolated[-1] == (system, run_dir)


def test_derive_progress_stage_transitions(tmp_path: Path) -> None:
    opts = _opts(tmp_path)
    run_dir = tmp_path / "r1"
    state = {"current_system": "mem0", "stage": "isolating"}
    prog = bench_child.derive_progress(run_dir, state, opts)
    assert prog == {
        "object_index": 2,
        "object_total": 2,
        "level_index": 0,
        "level_total": 3,
        "stage": "isolating",
    }
    obj = run_dir / "mem0"
    raw = obj / "raw"
    raw.mkdir(parents=True)
    (raw / "warmup.jsonl").write_text("{}\n", encoding="utf-8")
    assert bench_child.derive_progress(run_dir, state, opts)["stage"] == "warmup"
    (raw / "add.jsonl").write_text("{}\n", encoding="utf-8")
    assert bench_child.derive_progress(run_dir, state, opts)["stage"] == "sequential_write"
    (raw / "search.jsonl").write_text("{}\n", encoding="utf-8")
    assert bench_child.derive_progress(run_dir, state, opts)["stage"] == "sequential_search"
    (raw / "concurrency.jsonl").write_text("{}\n{}\n{}\n", encoding="utf-8")
    prog = bench_child.derive_progress(run_dir, state, opts)
    assert prog["stage"] == "concurrency"
    assert prog["level_index"] == 1
    with (raw / "concurrency.jsonl").open("a", encoding="utf-8") as handle:
        handle.write("{}\n{}\n{}\n")
    assert bench_child.derive_progress(run_dir, state, opts)["level_index"] == 3
    (obj / "summary.json").write_text("{}", encoding="utf-8")
    prog = bench_child.derive_progress(run_dir, state, opts)
    assert prog["stage"] == "object_done" and prog["level_index"] == 3

    single = _opts(tmp_path, targets=("mem0",), levels=(1, 4))
    single_dir = tmp_path / "single"
    (single_dir / "raw").mkdir(parents=True)
    (single_dir / "raw" / "warmup.jsonl").write_text("{}\n", encoding="utf-8")
    prog_single = bench_child.derive_progress(
        single_dir, {"current_system": "mem0", "stage": "warmup"}, single
    )
    assert prog_single["object_index"] == 1 and prog_single["stage"] == "warmup"


def test_ensure_gateway_reuses_or_starts_with_pid_file(tmp_path: Path, monkeypatch) -> None:
    opts = _opts(tmp_path)
    monkeypatch.setattr(runtime, "gateway_health_ok", lambda url, timeout=2.0: True)
    reuse = bench_child.ensure_gateway(tmp_path, opts)
    assert reuse == {"started": False, "pid": None}

    monkeypatch.setattr(runtime, "gateway_health_ok", lambda url, timeout=2.0: False)
    monkeypatch.setattr(runtime, "port_is_open", lambda port: True)
    waits = iter([0.0, 1.0, 2.0])
    monkeypatch.setattr(runtime, "monotonic", lambda: next(waits, 10.0))
    monkeypatch.setattr(runtime, "sleep", lambda seconds: None)
    health = iter([True])
    monkeypatch.setattr(runtime, "gateway_health_ok", lambda url, timeout=2.0: next(health, True))
    assert bench_child.ensure_gateway(tmp_path, opts) == {"started": False, "pid": None}

    spawn_calls: list[dict[str, Any]] = []

    def fake_spawn(argv: list[str], **kwargs: Any) -> FakeProc:
        spawn_calls.append({"argv": list(argv), "kwargs": kwargs})
        return FakeProc(pid=901, returncode=None)

    monkeypatch.setattr(runtime, "gateway_health_ok", lambda url, timeout=2.0: False)
    monkeypatch.setattr(runtime, "port_is_open", lambda port: False)
    monkeypatch.setattr(runtime, "spawn_process", fake_spawn)
    health2 = iter([False, True])
    monkeypatch.setattr(runtime, "gateway_health_ok", lambda url, timeout=2.0: next(health2, True))
    monkeypatch.setattr(runtime, "monotonic", lambda: 0.0)
    started = bench_child.ensure_gateway(tmp_path, opts)
    assert started == {"started": True, "pid": 901}
    call = spawn_calls[0]
    assert call["argv"] == [
        BACKEND_SPECS["agent_memory"].python,
        "-m",
        runtime.GATEWAY_MARKER,
        "--port",
        "8101",
        "--pid-file",
        str(tmp_path / "gateway.pid"),
    ]
    assert call["kwargs"]["env"]["PYTHONPATH"].split(os.pathsep)[0] == str(opts.kit_root)


def test_daily_cli_guard_rejects_when_bench_active_and_noop_without_state(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    monkeypatch.setattr(bench_trigger, "RUN_ROOT", root)
    assert bench_trigger.reconcile_or_conflict() == {"recovered": [], "active": None}

    pid = os.getpid()
    _write_state(
        root,
        "active-1",
        status="running",
        pid=pid,
        pid_start=task_store.process_stamp(pid),
    )
    rc = daily_cli.main(["run"])
    assert rc == 4
    captured = capsys.readouterr()
    assert "bench" in captured.err
    rc_target = daily_cli.main(
        [
            "target",
            "--suite-config",
            str(tmp_path / "suite.yml"),
            "--target-id",
            "t1",
            "--run-dir",
            str(tmp_path / "run"),
        ]
    )
    assert rc_target == 4
    state = json.loads((root / "active-1" / "run-state.json").read_text(encoding="utf-8"))
    assert state["status"] == "running"


def test_daily_cli_no_bench_state_reaches_runner(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    monkeypatch.setattr(bench_trigger, "RUN_ROOT", root)
    bench = tmp_path / "bench"
    (bench / "reports").mkdir(parents=True)
    monkeypatch.setenv("DAILY_BENCH_ROOT", str(bench))
    monkeypatch.delenv("MINI8_SAMPLING_CONFIG", raising=False)
    seen: list[str] = []

    def fake_run_suite(suite: Any, *, options: Any) -> tuple[int, dict[str, Any]]:
        del suite, options
        seen.append("run_suite")
        return 0, {}

    monkeypatch.setattr("mem_eval_workbench.daily.runner.run_daily_suite", fake_run_suite)
    rc = daily_cli.main(["run", "--sampling-config", "configs/sampling/selection.yml"])
    assert rc == 0
    assert seen == ["run_suite"]
