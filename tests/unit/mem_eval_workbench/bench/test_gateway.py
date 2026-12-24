"""Unit tests for the bench gateway pure helpers (run in the kit venv).

Only the venv-independent helpers are exercised: config resolution (including
the port-8100 refusal), the chat stub payload, embeddings input parsing and
response shape, stats snapshot, pid file handling and capacity summaries.
No torch, no sockets, no model.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from mem_eval_workbench.bench import gateway, gateway_capacity

STATS_KEYS = {
    "embed_calls",
    "embed_texts",
    "embed_batches",
    "embed_s",
    "chat_calls",
    "uptime_s",
    "pid",
    "embed_queue",
}


def test_module_imports_without_torch() -> None:
    """torch/FlagEmbedding must be lazy: the kit venv has neither installed."""
    assert gateway.BIND_HOST == "127.0.0.1"
    assert "torch" not in sys.modules
    assert "FlagEmbedding" not in sys.modules


def test_config_defaults() -> None:
    cfg = gateway.GatewayConfig.from_env(env={})
    assert cfg.embed_model == "/opt/models/bge-m3"
    assert cfg.port == 8101
    assert cfg.max_len == 1024
    assert cfg.batch_max == 16
    assert cfg.batch_window == pytest.approx(0.02)
    assert cfg.workers == 8
    assert cfg.torch_threads == 2
    assert cfg.pid_file == gateway.DEFAULT_PID_FILE


def test_config_env_overrides() -> None:
    cfg = gateway.GatewayConfig.from_env(
        env={
            "EMBED_MODEL": "/tmp/other-model",
            "GATEWAY_PORT": "8205",
            "GATEWAY_MAX_LEN": "512",
            "GATEWAY_BATCH_MAX": "8",
            "GATEWAY_BATCH_WINDOW": "0.05",
            "GATEWAY_WORKERS": "3",
            "GATEWAY_TORCH_THREADS": "1",
            "GATEWAY_PID_FILE": "/tmp/zz.pid",
        }
    )
    assert cfg.embed_model == "/tmp/other-model"
    assert cfg.port == 8205
    assert cfg.max_len == 512
    assert cfg.batch_max == 8
    assert cfg.batch_window == pytest.approx(0.05)
    assert cfg.workers == 3
    assert cfg.torch_threads == 1
    assert cfg.pid_file == "/tmp/zz.pid"


def test_config_cli_port_overrides_env() -> None:
    cfg = gateway.GatewayConfig.from_env(env={"GATEWAY_PORT": "8205"}, port=8301)
    assert cfg.port == 8301


def test_config_cli_pid_file_overrides_env() -> None:
    cfg = gateway.GatewayConfig.from_env(
        env={"GATEWAY_PID_FILE": "/tmp/a.pid"}, pid_file="/tmp/b.pid"
    )
    assert cfg.pid_file == "/tmp/b.pid"


def test_config_refuses_port_8100_from_env() -> None:
    with pytest.raises(gateway.ConfigError, match="8100"):
        gateway.GatewayConfig.from_env(env={"GATEWAY_PORT": "8100"})


def test_config_refuses_port_8100_from_cli() -> None:
    with pytest.raises(gateway.ConfigError, match="8100"):
        gateway.GatewayConfig.from_env(env={}, port=8100)


def test_config_refuses_out_of_range_port() -> None:
    with pytest.raises(gateway.ConfigError, match="out of range"):
        gateway.GatewayConfig.from_env(env={"GATEWAY_PORT": "70000"})


def test_config_refuses_non_numeric_port() -> None:
    with pytest.raises(ValueError):
        gateway.GatewayConfig.from_env(env={"GATEWAY_PORT": "http"})


def test_config_refuses_zero_workers() -> None:
    with pytest.raises(gateway.ConfigError, match=">= 1"):
        gateway.GatewayConfig.from_env(env={"GATEWAY_WORKERS": "0"})


def test_chat_stub_payload_is_fixed() -> None:
    resp = gateway.chat_stub_response(None, 1700000000)
    assert resp["id"] == "chatcmpl-stub"
    assert resp["object"] == "chat.completion"
    assert resp["created"] == 1700000000
    choice = resp["choices"][0]
    assert choice["index"] == 0
    assert choice["finish_reason"] == "stop"
    message = choice["message"]
    assert message["role"] == "assistant"
    assert message["content"] == '{"facts": [], "ok": true}'
    assert resp["usage"] == {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}


def test_chat_stub_model_echo() -> None:
    assert gateway.chat_stub_response("m1", 0)["model"] == "m1"
    assert gateway.chat_stub_response(None, 0)["model"] == "stub"


def test_parse_embedding_input_string() -> None:
    assert gateway.parse_embedding_input({"input": "hello"}) == ["hello"]


def test_parse_embedding_input_list_of_strings() -> None:
    assert gateway.parse_embedding_input({"input": ["a", "b"]}) == ["a", "b"]


def test_parse_embedding_input_list_of_objects() -> None:
    body = {"input": [{"text": "x"}, {"text": "y"}]}
    assert gateway.parse_embedding_input(body) == ["x", "y"]


def test_parse_embedding_input_object_without_text_becomes_empty() -> None:
    assert gateway.parse_embedding_input({"input": [{"other": 1}]}) == [""]


def test_parse_embedding_input_rejects_missing_input() -> None:
    with pytest.raises(ValueError, match="bad input"):
        gateway.parse_embedding_input({})


def test_parse_embedding_input_rejects_empty_list() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        gateway.parse_embedding_input({"input": []})


def test_parse_embedding_input_rejects_non_list_input() -> None:
    with pytest.raises(ValueError, match="bad input"):
        gateway.parse_embedding_input({"input": 42})


def test_parse_embedding_input_rejects_bad_list_item() -> None:
    with pytest.raises(ValueError, match="strings or"):
        gateway.parse_embedding_input({"input": ["ok", 7]})


def test_embeddings_response_shape() -> None:
    resp = gateway.embeddings_response(None, ["abcd", "ef"], [[0.1, 0.2], [0.3]])
    assert resp["object"] == "list"
    assert resp["model"] == "bge-m3"
    assert [item["index"] for item in resp["data"]] == [0, 1]
    assert resp["data"][0]["object"] == "embedding"
    assert resp["data"][0]["embedding"] == [0.1, 0.2]
    assert resp["data"][1]["embedding"] == [0.3]
    # len("abcd") // 4 + 1 == 2 and len("ef") // 4 + 1 == 1
    assert resp["usage"] == {"prompt_tokens": 3, "total_tokens": 3}


def test_embeddings_response_model_echo() -> None:
    resp = gateway.embeddings_response("zz", ["t"], [[0.0]])
    assert resp["model"] == "zz"


def test_stats_snapshot_keys_and_values() -> None:
    counters = {
        "embed_calls": 2,
        "embed_texts": 5,
        "embed_batches": 2,
        "embed_s": 1.5,
        "chat_calls": 7,
    }
    snap = gateway.stats_snapshot(counters, started=100.0, now=112.5, pid=4242, queue_depth=3)
    assert set(snap) == STATS_KEYS
    assert snap["embed_calls"] == 2
    assert snap["embed_texts"] == 5
    assert snap["embed_batches"] == 2
    assert snap["embed_s"] == 1.5
    assert snap["chat_calls"] == 7
    assert snap["uptime_s"] == pytest.approx(12.5)
    assert snap["pid"] == 4242
    assert snap["embed_queue"] == 3


def test_stats_snapshot_copies_counters() -> None:
    counters = {
        "embed_calls": 1,
        "embed_texts": 1,
        "embed_batches": 1,
        "embed_s": 0.0,
        "chat_calls": 0,
    }
    snap = gateway.stats_snapshot(counters, 0.0, 1.0, 1, 0)
    counters["embed_calls"] = 99
    assert snap["embed_calls"] == 1


def test_health_response_reports_dim_1024() -> None:
    cfg = gateway.GatewayConfig.from_env(env={})
    ready = gateway.health_response(True, cfg, None)
    assert ready["ok"] is True
    assert ready["dim"] == 1024
    assert ready["error"] is None
    failed = gateway.health_response(False, cfg, "OSError: boom")
    assert failed["ok"] is False
    assert failed["dim"] == 1024
    assert failed["error"] == "OSError: boom"


def test_percentile_summary_empty() -> None:
    assert gateway_capacity.percentile_summary([]) == {"p50": None, "p95": None, "max": None}


def test_percentile_summary_known_values() -> None:
    summary = gateway_capacity.percentile_summary([50.0, 10.0, 30.0, 20.0, 40.0])
    assert summary["p50"] == 30.0
    assert summary["p95"] == 50.0
    assert summary["max"] == 50.0


def test_summarize_level_computes_derived_metrics() -> None:
    entry = gateway_capacity.summarize_level(
        8,
        [100.0, 200.0, 300.0, 400.0, 500.0],
        [0, 1, 2, 3],
        2.0,
        {"failures": 1, "server_embed_calls": 40, "server_embed_batches": 9},
    )
    assert entry["concurrency"] == 8
    assert entry["requests"] == 5
    assert entry["failures"] == 1
    assert entry["duration_s"] == 2.0
    assert entry["throughput_rps"] == 2.5
    assert entry["latency_ms"] == {"p50": 300.0, "p95": 500.0, "max": 500.0}
    assert entry["queue_depth"] == {"avg": 1.5, "max": 3, "samples": 4}
    assert entry["server_embed_calls"] == 40
    assert entry["server_embed_batches"] == 9


def test_summarize_level_without_samples() -> None:
    entry = gateway_capacity.summarize_level(1, [], [], 0.0, {})
    assert entry["requests"] == 0
    assert entry["throughput_rps"] == 0.0
    assert entry["latency_ms"] == {"p50": None, "p95": None, "max": None}
    assert entry["queue_depth"] == {"avg": None, "max": None, "samples": 0}


def test_measure_gateway_capacity_rejects_invalid_arguments() -> None:
    with pytest.raises(ValueError, match="levels"):
        gateway_capacity.measure_gateway_capacity("http://127.0.0.1:1", levels=())
    with pytest.raises(ValueError, match="levels"):
        gateway_capacity.measure_gateway_capacity("http://127.0.0.1:1", levels=(0, 8))
    with pytest.raises(ValueError, match="positive"):
        gateway_capacity.measure_gateway_capacity("http://127.0.0.1:1", duration_s=0.0)


def test_pid_file_roundtrip(tmp_path: Path) -> None:
    pid_file = tmp_path / "gw.pid"
    gateway.write_pid_file(str(pid_file), 4242)
    assert gateway.read_pid_file(str(pid_file)) == 4242


def test_read_pid_file_missing_returns_none(tmp_path: Path) -> None:
    assert gateway.read_pid_file(str(tmp_path / "nope.pid")) is None


def test_read_pid_file_junk_returns_none(tmp_path: Path) -> None:
    pid_file = tmp_path / "junk.pid"
    pid_file.write_text("not-a-pid", encoding="utf-8")
    assert gateway.read_pid_file(str(pid_file)) is None


def test_stop_gateway_without_pid_file_is_a_noop(tmp_path: Path) -> None:
    assert gateway.stop_gateway(str(tmp_path / "missing.pid")) is True


def test_stop_gateway_terminates_recorded_process(tmp_path: Path) -> None:
    # the -c script carries the module marker so the pid-reuse guard accepts it
    script = "import time; time.sleep(300)  # mem_eval_workbench.bench.gateway"
    proc = subprocess.Popen([sys.executable, "-c", script])
    pid_file = tmp_path / "gw.pid"
    gateway.write_pid_file(str(pid_file), proc.pid)
    assert gateway.stop_gateway(str(pid_file), timeout_s=10.0) is True
    assert gateway.read_pid_file(str(pid_file)) is None
    assert proc.poll() is not None


def test_stop_gateway_cleans_stale_pid_file(tmp_path: Path) -> None:
    pid_file = tmp_path / "stale.pid"
    gateway.write_pid_file(str(pid_file), 999999)
    assert gateway.stop_gateway(str(pid_file), timeout_s=5.0) is True
    assert gateway.read_pid_file(str(pid_file)) is None
