"""Unit tests for gateway_capacity embedding in environment.json."""

from __future__ import annotations

import json
from pathlib import Path

from mem_eval_workbench.bench import executor_stats, gateway_capacity
from mem_eval_workbench.bench.executor_process import EnvironmentRecorder

EXPECTED_THROUGHPUT = {"1": 3.177, "8": 8.003, "32": 18.585, "64": 27.002}
EXPECTED_QUEUE = {
    "1": {"avg": 0.0, "max": 0, "samples": 60},
    "8": {"avg": 0.0, "max": 0, "samples": 60},
    "32": {"avg": 0.017, "max": 1, "samples": 59},
    "64": {"avg": 0.0, "max": 0, "samples": 59},
}


def test_gateway_capacity_baseline_carries_measured_levels() -> None:
    baseline = gateway_capacity.GATEWAY_CAPACITY_BASELINE
    assert baseline["model"] == "bge-m3"
    assert baseline["measured_at"] == "2026-12-24T17:26:25.871128+00:00"
    assert set(baseline["levels"]) == {"1", "8", "32", "64"}
    for level, rps in EXPECTED_THROUGHPUT.items():
        entry = baseline["levels"][level]
        assert entry["concurrency"] == int(level)
        assert entry["throughput_rps"] == rps
        assert entry["queue_depth"] == EXPECTED_QUEUE[level]


def test_environment_recorder_payload_embeds_gateway_capacity(tmp_path: Path) -> None:
    recorder = EnvironmentRecorder(
        system="agent_memory",
        run_id="f1f2-sample",
        backend_argv=["python", "-m", "fake_backend"],
        gateway_url="http://127.0.0.1:8205/v1",
    )
    payload = recorder.payload({"protocol": "mem-eval-sut-v1"})
    capacity = payload["gateway_capacity"]
    assert capacity == gateway_capacity.GATEWAY_CAPACITY_BASELINE
    assert set(capacity["levels"]) == {"1", "8", "32", "64"}
    assert capacity["levels"]["1"]["throughput_rps"] == 3.177
    assert capacity["levels"]["8"]["throughput_rps"] == 8.003
    assert capacity["levels"]["32"]["throughput_rps"] == 18.585
    assert capacity["levels"]["32"]["queue_depth"] == {
        "avg": 0.017,
        "max": 1,
        "samples": 59,
    }
    assert capacity["levels"]["64"]["throughput_rps"] == 27.002
    assert capacity["levels"]["64"]["queue_depth"] == {"avg": 0.0, "max": 0, "samples": 59}

    env_path = tmp_path / "environment.json"
    env_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    written = json.loads(env_path.read_text(encoding="utf-8"))
    assert written["gateway_capacity"] == capacity
    assert written["gateway_url"] == "http://127.0.0.1:8205/v1"

    capacity["levels"]["1"]["throughput_rps"] = 0.0
    assert gateway_capacity.GATEWAY_CAPACITY_BASELINE["levels"]["1"]["throughput_rps"] == 3.177


def test_executor_stats_capacity_rps_derived_from_baseline() -> None:
    assert executor_stats.GATEWAY_CAPACITY_RPS == {
        1: 3.177,
        8: 8.003,
        32: 18.585,
        64: 27.002,
    }
    assert executor_stats.capacity_for_level(32) == 18.585
