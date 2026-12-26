"""Unit tests for bench pid-file kill collection and marker guards."""

from __future__ import annotations

import json
from pathlib import Path

from mem_eval_workbench.server.services import bench_runtime as runtime


def test_kill_run_processes_reads_pid_files_with_markers(tmp_path: Path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    pids = run_dir / "pids"
    pids.mkdir(parents=True)
    (run_dir / "gateway.pid").write_text("501", encoding="utf-8")
    (run_dir / "executor.pid").write_text(json.dumps({"pid": 502}), encoding="utf-8")
    (pids / "agent_memory.pid").write_text("503\n", encoding="utf-8")
    (pids / "mem0.pid").write_text("504", encoding="utf-8")
    calls: list[tuple[int, str | None]] = []

    def fake_terminate(pid: int, *, marker: str | None = None, timeout: float = 10.0) -> bool:
        del timeout
        calls.append((pid, marker))
        return True

    monkeypatch.setattr(runtime, "terminate_pid", fake_terminate)
    killed = runtime.kill_run_processes(run_dir)
    assert killed == [503, 504, 502, 501]
    assert calls == [
        (503, runtime.BACKEND_MARKER),
        (504, runtime.BACKEND_MARKER),
        (502, runtime.EXECUTOR_MARKER),
        (501, runtime.GATEWAY_MARKER),
    ]
    for path in (
        run_dir / "gateway.pid",
        run_dir / "executor.pid",
        pids / "agent_memory.pid",
        pids / "mem0.pid",
    ):
        assert not path.exists()

    (run_dir / "gateway.pid").write_text("601", encoding="utf-8")
    calls.clear()
    assert runtime.kill_run_processes(run_dir, include_gateway=False) == []
    assert calls == []
    assert (run_dir / "gateway.pid").read_text(encoding="utf-8") == "601"


def test_terminate_pid_skips_marker_mismatch_and_dead_pid(monkeypatch) -> None:
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 700)
    monkeypatch.setattr(runtime, "_cmdline_contains", lambda pid, marker: False)
    called: list[tuple[int, int]] = []
    monkeypatch.setattr(runtime.os, "kill", lambda pid, sig: called.append((pid, sig)))
    assert runtime.terminate_pid(700, marker="expected-marker") is False
    assert runtime.terminate_pid(701, marker=None) is False
    assert called == []
