"""Unit tests for executor_process launch args and strict ready-port parsing."""

from __future__ import annotations

from pathlib import Path

from mem_eval_workbench.bench import executor_process


def test_parse_ready_port_variants() -> None:
    assert (
        executor_process.parse_ready_port(
            '{"event": "listening", "bind": "127.0.0.1", "port": 8301}'
        )
        == 8301
    )
    assert executor_process.parse_ready_port('{"host": "127.0.0.1", "port": 52344}') == 52344
    assert (
        executor_process.parse_ready_port(
            "HY_BACKEND_READY host=127.0.0.1 port=52345 data_dir=/tmp/d user_id=u"
        )
        == 52345
    )
    assert (
        executor_process.parse_ready_port(
            "memos backend listening on http://127.0.0.1:52346 cube=c user_id=u"
        )
        == 52346
    )
    assert executor_process.parse_ready_port("ready 127.0.0.1:52347") == 52347
    assert executor_process.parse_ready_port("unrelated line") is None
    assert executor_process.parse_ready_port('{"port": 0}') is None
    assert executor_process.parse_ready_port('{"port": 70000}') is None
    assert executor_process.parse_ready_port("HY_BACKEND_READY host=h port=0") is None
    assert executor_process.parse_ready_port("ready 127.0.0.1:0") is None


def test_parse_ready_port_rejects_argparse_gateway_url() -> None:
    line = (
        "python -m mem_eval_workbench.bench.backends.memos: error: "
        "unrecognized arguments: --gateway-url http://127.0.0.1:8101/v1"
    )
    assert executor_process.parse_ready_port(line) is None
    assert executor_process.parse_ready_port("http://127.0.0.1:8101/v1") is None
    assert executor_process.parse_ready_port("gateway at http://127.0.0.1:8101/v1") is None


def test_backend_argv_gateway_url_capability() -> None:
    ctx = executor_process.LaunchContext(
        run_id="task19-gw",
        gateway_url="http://127.0.0.1:8101/v1",
        object_dir=Path("/tmp/obj"),
        arm_rerank="rerank_off",
        arm_async="sync_add",
        arm_user="same_user",
    )
    for system in ("agent_memory", "mem0", "hy_memory"):
        argv = executor_process.backend_argv(executor_process.BACKEND_SPECS[system], ctx)
        assert argv[argv.index("--gateway-url") + 1] == "http://127.0.0.1:8101/v1"
    memos = executor_process.backend_argv(executor_process.BACKEND_SPECS["memos"], ctx)
    assert "--gateway-url" not in memos
    assert "http://127.0.0.1:8101/v1" not in memos
