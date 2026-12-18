"""Integration tests for the perf-stub gateway and embedding-ceiling probe."""

from __future__ import annotations

import json
import threading
from urllib.request import Request, urlopen

from mem_eval_workbench.perf.ceiling_probe import probe_gateway
from mem_eval_workbench.perf.stub_gateway import GatewayConfig, make_gateway_server


def _fake_encoder(texts: list[str]) -> list[list[float]]:
    return [[float(len(text)), 1.0, 2.0, 3.0] for text in texts]


def _config() -> GatewayConfig:
    return GatewayConfig(
        model_path="/nonexistent",
        model_name="bge-m3",
        dimensions=4,
        digest="fixture-digest",
        batch_max=4,
        batch_window_s=0.001,
        workers=1,
        max_length=32,
        backlog=16,
        port=0,
    )


def _start_server():
    server = make_gateway_server(_config(), _fake_encoder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_port}"


def _get_json(url: str) -> dict:
    with urlopen(url, timeout=5) as response:
        return json.loads(response.read())


def _post_json(url: str, payload: dict) -> dict:
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(request, timeout=5) as response:
        return json.loads(response.read())


def test_gateway_serves_health_embedding_chat_and_stats() -> None:
    server, thread, base = _start_server()
    try:
        health = _get_json(f"{base}/health")
        assert health["ok"] is True
        assert health["dim"] == 4
        assert health["digest"] == "fixture-digest"
        assert health["batch_max"] == 4
        embeddings = _post_json(f"{base}/v1/embeddings", {"input": ["a", "bbb"]})
        assert [len(row["embedding"]) for row in embeddings["data"]] == [4, 4]
        chat = _post_json(
            f"{base}/v1/chat/completions",
            {"messages": [{"role": "user", "content": "hi"}]},
        )
        assert chat["choices"][0]["message"]["content"] == '{"facts": [], "ok": true}'
        stats = _get_json(f"{base}/stats")
        assert stats["embed_texts"] >= 2
        assert stats["chat_calls"] == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_ceiling_probe_reports_levels_and_peak() -> None:
    server, thread, base = _start_server()
    try:
        result = probe_gateway(base, levels=(1, 2), seconds=0.05)
        assert len(result["levels"]) == 2
        assert result["peak_qps"] > 0
        assert result["peak_level"] in (1, 2)
        assert result["levels"][0]["qps"] >= 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
