"""Environment/config override tests for the workbench bench trigger surface."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from mem_eval_workbench.bench import env_defaults, gateway
from mem_eval_workbench.cli import bench_child, bench_cli
from mem_eval_workbench.server.services import bench_runtime as runtime
from mem_eval_workbench.server.services import bench_trigger

REPO_ROOT = Path(__file__).resolve().parents[4]


def _clean_env(**updates: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "BENCH_RUN_ROOT",
            "RUN_ROOT",
            "BENCH_GATEWAY_URL",
            "GATEWAY_PORT",
            "PYTHONPATH",
        }
    }
    env["PYTHONPATH"] = str(REPO_ROOT)
    env.update(updates)
    return env


def _probe(env: dict[str, str]) -> dict[str, Any]:
    script = """
import json
from mem_eval_workbench.bench import env_defaults, executor_cli, executor_process, gateway
from mem_eval_workbench.cli import bench_cli
from mem_eval_workbench.server.services import bench_params, bench_runtime, bench_trigger
print(json.dumps({
    "trigger_root": str(bench_trigger.RUN_ROOT),
    "defaults_root": bench_trigger.get_bench_defaults()["run_root"],
    "params_default": bench_params.DEFAULT_GATEWAY_URL,
    "params_gateway": bench_params.normalize_params({})["gateway_url"],
    "trigger_gateway": bench_trigger.normalize_params({})["gateway_url"],
    "runtime_port": bench_runtime.GATEWAY_PORT,
    "cli_root": str(bench_cli.DEFAULT_RUN_ROOT),
    "cli_gateway": bench_cli.DEFAULT_GATEWAY_URL,
    "executor_cli_root": str(executor_cli.DEFAULT_RUN_ROOT),
    "executor_cli_gateway": executor_cli.DEFAULT_GATEWAY_URL,
    "executor_process_gateway": executor_process.DEFAULT_GATEWAY_URL,
    "configured_root": env_defaults.configured_run_root(),
    "configured_port": env_defaults.configured_gateway_port(),
    "gateway_port": gateway.GatewayConfig.from_env(env=__import__("os").environ).port,
}))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_env_overrides_before_import_reach_every_layer(tmp_path: Path) -> None:
    custom_root = tmp_path / "custom-runs"
    other_root = tmp_path / "ignored-runs"
    data = _probe(
        _clean_env(
            BENCH_RUN_ROOT=str(custom_root),
            RUN_ROOT=str(other_root),
            GATEWAY_PORT="8205",
        )
    )
    assert data == {
        "trigger_root": str(custom_root),
        "defaults_root": str(custom_root),
        "params_default": "http://127.0.0.1:8205/v1",
        "params_gateway": "http://127.0.0.1:8205/v1",
        "trigger_gateway": "http://127.0.0.1:8205/v1",
        "runtime_port": 8205,
        "cli_root": str(custom_root),
        "cli_gateway": "http://127.0.0.1:8205/v1",
        "executor_cli_root": str(custom_root),
        "executor_cli_gateway": "http://127.0.0.1:8205/v1",
        "executor_process_gateway": "http://127.0.0.1:8205/v1",
        "configured_root": str(custom_root),
        "configured_port": 8205,
        "gateway_port": 8205,
    }


def test_defaults_unchanged_when_env_unset() -> None:
    data = _probe(_clean_env())
    assert data == {
        "trigger_root": "/opt/mem-eval-workbench/bench-runs",
        "defaults_root": "/opt/mem-eval-workbench/bench-runs",
        "params_default": "http://127.0.0.1:8101/v1",
        "params_gateway": "http://127.0.0.1:8101/v1",
        "trigger_gateway": "http://127.0.0.1:8101/v1",
        "runtime_port": 8101,
        "cli_root": "/opt/mem-eval-workbench/bench-runs",
        "cli_gateway": "http://127.0.0.1:8101/v1",
        "executor_cli_root": "/opt/mem-eval-workbench/bench-runs",
        "executor_cli_gateway": "http://127.0.0.1:8101/v1",
        "executor_process_gateway": "http://127.0.0.1:8101/v1",
        "configured_root": "/opt/mem-eval-workbench/bench-runs",
        "configured_port": 8101,
        "gateway_port": 8101,
    }


def test_run_root_env_precedence_and_fallback() -> None:
    assert env_defaults.configured_run_root({}) == "/opt/mem-eval-workbench/bench-runs"
    assert env_defaults.configured_run_root({"RUN_ROOT": "/tmp/r1"}) == "/tmp/r1"
    assert (
        env_defaults.configured_run_root({"BENCH_RUN_ROOT": "/tmp/b1", "RUN_ROOT": "/tmp/r1"})
        == "/tmp/b1"
    )


def test_gateway_env_url_and_port_resolution() -> None:
    assert env_defaults.configured_gateway_url({}) == "http://127.0.0.1:8101/v1"
    assert env_defaults.configured_gateway_url({"GATEWAY_PORT": "8205"}) == (
        "http://127.0.0.1:8205/v1"
    )
    assert (
        env_defaults.configured_gateway_url(
            {"BENCH_GATEWAY_URL": "http://127.0.0.1:8301/v1", "GATEWAY_PORT": "8205"}
        )
        == "http://127.0.0.1:8301/v1"
    )
    assert env_defaults.configured_gateway_port({"GATEWAY_PORT": "8205"}) == 8205
    assert (
        env_defaults.configured_gateway_port({"BENCH_GATEWAY_URL": "http://127.0.0.1:8301/v1"})
        == 8301
    )
    assert (
        gateway.GatewayConfig.from_env(
            env={"BENCH_GATEWAY_URL": "http://127.0.0.1:8301/v1", "GATEWAY_PORT": "8205"}
        ).port
        == 8301
    )


def test_gateway_port_alone_keeps_trigger_executor_and_gateway_aligned(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("BENCH_GATEWAY_URL", raising=False)
    monkeypatch.setenv("GATEWAY_PORT", "8205")
    params = bench_trigger.normalize_params({"targets": ["mem0"], "levels": [1]})
    assert params["gateway_url"] == "http://127.0.0.1:8205/v1"

    child_cmd = bench_trigger._build_child_cmd("env-1", tmp_path, params, bench_trigger.KIT_ROOT)
    assert child_cmd[child_cmd.index("--gateway-url") + 1] == "http://127.0.0.1:8205/v1"

    ns = bench_cli._build_parser().parse_args(["run", "--run-id", "env-1"])
    opts = bench_cli._options_from_ns(ns)
    assert opts.gateway_url == "http://127.0.0.1:8205/v1"
    executor_cmd = bench_child.build_executor_cmd(opts, tmp_path / "env-1")
    assert executor_cmd[executor_cmd.index("--gateway-url") + 1] == "http://127.0.0.1:8205/v1"

    spawn_calls: list[dict[str, Any]] = []

    class FakeProc:
        pid = 901
        returncode = None

        def poll(self) -> int | None:
            return None

    def fake_spawn(argv: list[str], **kwargs: Any) -> FakeProc:
        spawn_calls.append({"argv": list(argv), "kwargs": kwargs})
        return FakeProc()

    monkeypatch.setattr(runtime, "gateway_health_ok", lambda url, timeout=2.0: False)
    monkeypatch.setattr(runtime, "port_is_open", lambda port: False)
    monkeypatch.setattr(runtime, "spawn_process", fake_spawn)
    health = iter([False, True])
    monkeypatch.setattr(runtime, "gateway_health_ok", lambda url, timeout=2.0: next(health, True))
    monkeypatch.setattr(runtime, "monotonic", lambda: 0.0)
    started = bench_child.ensure_gateway(tmp_path, opts)
    assert started == {"started": True, "pid": 901}
    argv = spawn_calls[0]["argv"]
    assert argv[argv.index("--port") + 1] == "8205"
    gateway_cfg = gateway.GatewayConfig.from_env(env=spawn_calls[0]["kwargs"]["env"], port=8205)
    assert gateway_cfg.port == 8205
    assert runtime.gateway_port(opts.gateway_url) == 8205
