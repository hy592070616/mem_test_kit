"""Unit tests for budget default, abort cleanup/summary, and resource aggregation."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest
from test_executor import FakeCollector as _BaseFakeCollector
from test_executor import FakeSUT, fake_corpus, make_harness, make_params

from mem_eval_workbench.bench import executor, executor_cli, executor_stats


class ResourceFakeCollector(_BaseFakeCollector):
    """FakeCollector plus the aggregate/gateway/csv surface used by executor_cli."""

    def __init__(self) -> None:
        super().__init__()
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True

    def aggregate(self) -> dict[str, Any]:
        return {
            "process": {
                "warmup": {"rss_bytes": {"n": 1, "mean": 1.0, "p50": 1.0, "p95": 1.0, "max": 1.0}}
            },
            "container": {
                "warmup": {
                    "mem_current_bytes": {
                        "n": 1,
                        "mean": 5.0,
                        "p50": 5.0,
                        "p95": 5.0,
                        "max": 5.0,
                    }
                }
            },
            "system": {
                "warmup": {"cpu_pct": {"n": 1, "mean": 2.0, "p50": 2.0, "p95": 2.0, "max": 2.0}}
            },
        }

    def gateway_aggregate(self) -> dict[str, Any]:
        return {"warmup": {"rss_bytes": {"n": 1, "mean": 9.0, "p50": 9.0, "p95": 9.0, "max": 9.0}}}

    def csv_rows(self, system: str) -> list[tuple[str, str, int, str, float]]:
        return [
            (system, "warmup", 1, "process.rss_bytes.p95", 1.0),
            ("gateway", "warmup", 1, "gateway.rss_bytes.p95", 9.0),
        ]


class FakeEnvRecorder:
    """Minimal EnvironmentRecorder double for _finish_object tests."""

    def __init__(self) -> None:
        self.ended = False

    def snapshot_end(self) -> None:
        self.ended = True

    def payload(self, info: dict[str, Any]) -> dict[str, Any]:
        return {"info": info}


def test_default_budget_permits_measured_full_run() -> None:
    full = executor_stats.build_duration_estimate(
        executor_stats.EstimateInput(
            write_mean_ms=831.47,
            turns=108,
            levels=(1, 4, 8, 16, 32, 64),
            objects=4,
            search_seconds=60.0,
            add_multiplier=10,
            purge_s_per_level=executor.AM_PURGE_S_PER_LEVEL,
            visibility_cap_s=15.0,
            budget_s=executor_stats.DEFAULT_BUDGET_S,
        )
    )
    assert executor.AM_PURGE_S_PER_LEVEL == 400.0
    assert executor_stats.DEFAULT_BUDGET_S == 28800.0
    assert full["estimated_total_s"] == pytest.approx(18071.715, abs=0.01)
    assert full["within_budget"] is True
    assert executor_stats.DEFAULT_BUDGET_S - full["estimated_total_s"] > 4 * 264.0
    tiny = executor_stats.build_duration_estimate(
        executor_stats.EstimateInput(
            write_mean_ms=831.47,
            turns=108,
            levels=(1, 4, 8, 16, 32, 64),
            objects=4,
            search_seconds=60.0,
            add_multiplier=10,
            purge_s_per_level=executor.AM_PURGE_S_PER_LEVEL,
            visibility_cap_s=15.0,
            budget_s=10.0,
        )
    )
    assert tiny["within_budget"] is False
    parser = executor_cli._build_arg_parser()
    assert parser.parse_args(["--run-id", "x"]).budget_seconds == 28800.0


def test_budget_exceeded_cleans_store_and_exposes_aborted_summary(tmp_path: Path) -> None:
    sut = FakeSUT()
    collector = ResourceFakeCollector()
    params = make_params(levels=(1,), budget_s=0.001)
    harness = make_harness(sut, tmp_path, collector=collector)
    with pytest.raises(executor_stats.BudgetExceeded) as excinfo:
        executor.run_object(params, fake_corpus(), harness)
    assert (tmp_path / "raw" / "add.jsonl").exists()
    assert not (tmp_path / "raw" / "concurrency.jsonl").exists()
    assert sut.stores == {}
    summary = excinfo.value.summary
    assert summary is not None
    assert summary["budget_exceeded"] is True
    assert summary["cleanup"]["final_delete_ok"] is True
    assert summary["duration_estimate"]["within_budget"] is False
    assert summary["effect"]["effect_unavailable"] is False
    assert summary["caveats"]
    assert summary["concurrency_limits"]
    assert set(summary["resources"]) == {"process", "container", "system"}


def test_run_object_success_summary_has_separate_gateway_resources(tmp_path: Path) -> None:
    sut = FakeSUT()
    collector = ResourceFakeCollector()
    harness = make_harness(sut, tmp_path, collector=collector)
    summary = executor.run_object(make_params(levels=(1,)), fake_corpus(), harness)
    assert set(summary["resources"]) == {"process", "container", "system"}
    assert "gateway" not in summary["resources"]
    assert summary["resources_gateway"]["warmup"]["rss_bytes"]["mean"] == 9.0


def test_finish_object_budget_abort_writes_summary_and_csv(tmp_path: Path) -> None:
    sut = FakeSUT()
    collector = ResourceFakeCollector()
    params = make_params(levels=(1,), budget_s=0.001)
    harness = make_harness(sut, tmp_path, collector=collector)
    code = executor_cli._finish_object(
        params, fake_corpus(), harness, FakeEnvRecorder(), "agent_memory"
    )
    assert code == 2
    payload = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert payload["budget_exceeded"] is True
    assert payload["duration_estimate"]["within_budget"] is False
    assert payload["effect"]["effect_unavailable"] is False
    assert payload["cleanup"]["final_delete_ok"] is True
    assert payload["caveats"]
    assert payload["concurrency_limits"]
    assert set(payload["resources"]) == {"process", "container", "system"}
    assert "gateway" not in payload["resources"]
    assert payload["resources_gateway"]["warmup"]["rss_bytes"]["mean"] == 9.0
    csv_text = (tmp_path / "summary.csv").read_text(encoding="utf-8")
    assert "agent_memory" in csv_text
    assert "gateway" in csv_text
    assert "effect" in csv_text
    assert (tmp_path / "raw" / "resources.jsonl").exists()
    assert not (tmp_path / "raw" / "concurrency.jsonl").exists()
    assert collector.stopped is True


class AbortOnThirdDeleteSUT(FakeSUT):
    """Fails level-2 reset after level 1 completed (delete calls: warmup, seq, level-1)."""

    def __init__(self) -> None:
        super().__init__()
        self.deletes = 0

    def delete(self, store_id: str) -> None:
        self.deletes += 1
        if self.deletes == 3:
            raise RuntimeError("delete boom")
        super().delete(store_id)


def test_finish_object_runtime_abort_preserves_progress_and_estimate(tmp_path: Path) -> None:
    sut = AbortOnThirdDeleteSUT()
    collector = ResourceFakeCollector()
    params = make_params(levels=(1, 2), budget_s=10**9)
    harness = make_harness(sut, tmp_path, collector=collector)
    code = executor_cli._finish_object(
        params, fake_corpus(), harness, FakeEnvRecorder(), "agent_memory"
    )
    assert code == 3
    payload = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert payload["error"] == "RuntimeError: delete boom"
    assert payload["budget_exceeded"] is False
    assert len(payload["concurrency"]) == 2
    assert {entry["kind"] for entry in payload["concurrency"]} == {"search", "add"}
    assert payload["duration_estimate"]["estimated_total_s"] > 0
    assert payload["duration_estimate"]["within_budget"] is True
    assert payload["cleanup"]["final_delete_ok"] is True
    assert set(payload["resources"]) == {"process", "container", "system"}
    csv_text = (tmp_path / "summary.csv").read_text(encoding="utf-8")
    assert "search_ladder" in csv_text
    assert "add_ladder" in csv_text
    assert collector.stopped is True


def test_run_target_wires_sut_timeout_over_600s(tmp_path: Path, monkeypatch) -> None:
    captured: dict[str, Any] = {}

    class FakeHTTP:
        def __init__(self, base_url: str, *, timeout_seconds: float = 300.0) -> None:
            captured["base_url"] = base_url
            captured["timeout_seconds"] = timeout_seconds

    class FakeProcess:
        pid = 4242

        def __init__(
            self, argv: list[str], *, log_path: Path, ready_timeout_s: float = 600.0
        ) -> None:
            del argv, log_path, ready_timeout_s

        def start(self) -> int:
            return 9001

        def stop(self) -> None:
            captured["stopped"] = True

        def kill(self) -> None:
            captured["killed"] = True

    class FakeEnvRecorder:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs
            self.backend_pid: int | None = None
            self.backend_port: int | None = None
            self.stats_start: dict[str, Any] | None = None

        def snapshot_start(self) -> None:
            pass

    class FakeCollector:
        running = False

        def start(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs

    class FakeSampler:
        def __init__(self, root_pids: Any) -> None:
            del root_pids
            self.stop_flag = threading.Event()

        def start(self) -> None:
            pass

    def fake_finish(
        params: executor.BenchParams,
        corpus_data: Any,
        harness: executor.ObjectHarness,
        env_recorder: Any,
        system: str,
    ) -> int:
        del params, corpus_data, env_recorder, system
        captured["sut"] = harness.sut
        return 0

    monkeypatch.setattr(executor_cli, "HTTPMemorySUT", FakeHTTP)
    monkeypatch.setattr(executor_cli, "BackendProcess", FakeProcess)
    monkeypatch.setattr(executor_cli, "EnvironmentRecorder", FakeEnvRecorder)
    monkeypatch.setattr(executor_cli, "ResourceCollector", FakeCollector)
    monkeypatch.setattr(executor_cli, "RssSampler", FakeSampler)
    monkeypatch.setattr(executor_cli, "_finish_object", fake_finish)
    args = executor_cli._build_arg_parser().parse_args(
        ["--run-id", "t-timeout", "--targets", "agent_memory"]
    )
    rc = executor_cli._run_target("agent_memory", args, fake_corpus(), tmp_path, {})
    assert rc == 0
    assert executor_cli.SUT_TIMEOUT_S >= 1200.0
    assert captured["timeout_seconds"] == executor_cli.SUT_TIMEOUT_S
    assert captured["timeout_seconds"] > 600.0
    assert captured["base_url"] == "http://127.0.0.1:9001"
    assert isinstance(captured["sut"], FakeHTTP)
    assert captured["stopped"] is True


def test_finish_object_success_writes_resources_and_gateway_separately(tmp_path: Path) -> None:
    sut = FakeSUT()
    collector = ResourceFakeCollector()
    params = make_params(levels=(1,), budget_s=10**9)
    harness = make_harness(sut, tmp_path, collector=collector)
    env = FakeEnvRecorder()
    code = executor_cli._finish_object(params, fake_corpus(), harness, env, "agent_memory")
    assert code == 0
    payload = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert set(payload["resources"]) == {"process", "container", "system"}
    assert "gateway" not in payload["resources"]
    for layer in payload["resources"].values():
        for stage in layer.values():
            for stats in stage.values():
                assert set(stats) == {"n", "mean", "p50", "p95", "max"}
    assert payload["resources_gateway"]["warmup"]["rss_bytes"]["mean"] == 9.0
    csv_text = (tmp_path / "summary.csv").read_text(encoding="utf-8")
    assert "agent_memory" in csv_text
    assert "gateway" in csv_text
    assert "process.rss_bytes.p95" in csv_text
    assert (tmp_path / "raw" / "resources.jsonl").exists()
    assert (tmp_path / "environment.json").exists()
    assert env.ended is True
    assert collector.stopped is True
