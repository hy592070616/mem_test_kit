"""Unit tests for the bench launch mutex during the starting window."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from mem_eval_workbench.server.errors import ConflictError
from mem_eval_workbench.server.services import (
    bench_runtime as runtime,
)
from mem_eval_workbench.server.services import (
    bench_stacks as stacks,
)
from mem_eval_workbench.server.services import (
    bench_trigger,
)


class FakeProc:
    def __init__(self, pid: int = 777777) -> None:
        self.pid = pid


def test_starting_window_is_not_recovered_and_blocks_concurrent_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    monkeypatch.setattr(bench_trigger, "RUN_ROOT", root)
    monkeypatch.setattr(runtime, "legacy_bench_pids", list)
    monkeypatch.setattr(runtime, "bench_lock_held", lambda path=None: False)
    monkeypatch.setattr(runtime, "process_stamp", lambda pid: f"stamp-{pid}")
    entered = threading.Event()
    release = threading.Event()

    def blocking_capture(run_dir: Path) -> dict[str, Any]:
        del run_dir
        entered.set()
        released = release.wait(timeout=10.0)
        assert released, "test release event was not set"
        return {"containers": [], "stacks_running": {}, "memos_data_dir": ""}

    monkeypatch.setattr(stacks, "capture_containers", blocking_capture)
    monkeypatch.setattr(runtime, "spawn_process", lambda argv, **kw: FakeProc())
    recover_calls: list[str] = []
    monkeypatch.setattr(
        runtime, "kill_run_processes", lambda *a, **k: recover_calls.append("kill") or []
    )
    monkeypatch.setattr(
        stacks, "verify_ports_released", lambda *a, **k: recover_calls.append("ports") or []
    )
    monkeypatch.setattr(
        stacks, "restore_containers", lambda *a, **k: recover_calls.append("restore") or []
    )
    monkeypatch.setattr(
        stacks, "delete_bench_template", lambda *a, **k: recover_calls.append("template") or True
    )
    outcome: dict[str, Any] = {}

    def run_start() -> None:
        try:
            outcome["state"] = bench_trigger.start_bench_run(
                {"run_id": "race-1", "targets": ["mem0"], "levels": [1]}, run_root=root
            )
        except Exception as exc:  # noqa: BLE001 - checked by the main thread below
            outcome["error"] = exc

    worker = threading.Thread(target=run_start, daemon=True)
    worker.start()
    try:
        assert entered.wait(timeout=10.0), "start did not reach capture_containers"
        during = json.loads((root / "race-1" / "run-state.json").read_text(encoding="utf-8"))
        assert during["status"] == "starting" and during["pid"] is None
        with pytest.raises(ConflictError, match="正在启动"):
            bench_trigger.reconcile_or_conflict(root)
        assert recover_calls == []
    finally:
        release.set()
        worker.join(timeout=10.0)
    assert not worker.is_alive()
    assert "error" not in outcome, outcome.get("error")
    final_state = outcome["state"]
    assert final_state["status"] == "running"
    assert final_state["pid"] == 777777
    assert final_state["stage"] == "starting"
    persisted = json.loads((root / "race-1" / "run-state.json").read_text(encoding="utf-8"))
    assert persisted["status"] == "running" and persisted["pid"] == 777777
    assert persisted["stage"] != "recovered"
    assert recover_calls == []
