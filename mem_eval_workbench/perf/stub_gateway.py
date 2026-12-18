"""Standalone perf-stub gateway: local embeddings plus a deterministic chat stub."""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

_Encoder = Callable[[list[str]], list[list[float]]]
_CHAT_STUB = '{"facts": [], "ok": true}'


@dataclass(frozen=True)
class GatewayConfig:
    """Deployment profile for the perf-stub gateway."""

    model_path: str
    model_name: str = "bge-m3"
    dimensions: int = 1024
    digest: str = "local-bge-m3"
    max_length: int = 1024
    batch_max: int = 16
    batch_window_s: float = 0.02
    workers: int = 1
    torch_threads: int = 16
    host: str = "127.0.0.1"
    port: int = 8100
    backlog: int = 256

    def __post_init__(self) -> None:
        for name in ("dimensions", "max_length", "batch_max", "workers", "torch_threads"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.batch_window_s <= 0 or self.backlog <= 0:
            raise ValueError("batch_window_s and backlog must be positive")
        if not self.model_path or not self.model_name or not self.digest:
            raise ValueError("model_path, model_name, and digest must be non-empty")


def load_bge_m3_encoder(config: GatewayConfig) -> _Encoder:
    """Load the local BGE-M3 model and return a synchronous encode callable."""
    import torch
    from FlagEmbedding import BGEM3FlagModel

    torch.set_num_threads(config.torch_threads)
    model = BGEM3FlagModel(config.model_path, use_fp16=False)
    model.encode(["warmup"], max_length=16)

    def encode(texts: list[str]) -> list[list[float]]:
        vectors = model.encode(texts, max_length=config.max_length)["dense_vecs"]
        output = [[float(value) for value in vector] for vector in vectors]
        if output and len(output[0]) != config.dimensions:
            raise RuntimeError(
                f"model dimensions {len(output[0])} != configured {config.dimensions}"
            )
        return output

    return encode


class _EmbeddingPool:
    def __init__(self, config: GatewayConfig, encoder: _Encoder) -> None:
        self.config = config
        self.encoder = encoder
        self._encode_lock = threading.Lock()
        self._jobs: queue.Queue[tuple[list[str], threading.Event, list[Any]]] = queue.Queue()
        self._stats_lock = threading.Lock()
        self._stats = {
            "embed_calls": 0,
            "embed_texts": 0,
            "embed_batches": 0,
            "embed_s": 0.0,
            "chat_calls": 0,
        }
        self._started = time.monotonic()
        for _ in range(config.workers):
            threading.Thread(target=self._worker, daemon=True).start()

    def _worker(self) -> None:
        while True:
            job = self._jobs.get()
            batch = [job]
            size = len(job[0])
            deadline = time.monotonic() + self.config.batch_window_s
            while size < self.config.batch_max:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    break
                try:
                    nxt = self._jobs.get(timeout=timeout)
                except queue.Empty:
                    break
                batch.append(nxt)
                size += len(nxt[0])
                deadline = time.monotonic() + self.config.batch_window_s
            flat = [text for item in batch for text in item[0]]
            started = time.monotonic()
            try:
                with self._encode_lock:
                    vectors = self.encoder(flat)
                error: str | None = None
            except Exception as exc:  # noqa: BLE001 - forwarded to waiting callers
                vectors = None
                error = f"{type(exc).__name__}: {exc}"
            elapsed = time.monotonic() - started
            with self._stats_lock:
                self._stats["embed_calls"] += 1
                self._stats["embed_texts"] += len(flat)
                self._stats["embed_batches"] += 1
                self._stats["embed_s"] += elapsed
            offset = 0
            for texts, event, output in batch:
                count = len(texts)
                output.append(
                    (None if vectors is None else vectors[offset : offset + count], error)
                )
                offset += count
                event.set()

    def embed(self, texts: list[str]) -> list[list[float]]:
        event = threading.Event()
        output: list[Any] = []
        self._jobs.put((texts, event, output))
        event.wait()
        vectors, error = output[0]
        if error:
            raise RuntimeError(error)
        if not isinstance(vectors, list):
            raise RuntimeError("encoder returned no vectors")
        return vectors

    def record_chat(self) -> None:
        with self._stats_lock:
            self._stats["chat_calls"] += 1

    def stats(self) -> dict[str, Any]:
        with self._stats_lock:
            payload = dict(self._stats)
        payload["uptime_s"] = round(time.monotonic() - self._started, 3)
        payload["pid"] = os.getpid()
        payload["started"] = round(self._started, 3)
        return payload

    def health(self) -> dict[str, Any]:
        config = self.config
        return {
            "ok": True,
            "model": config.model_name,
            "dim": config.dimensions,
            "digest": config.digest,
            "max_len": config.max_length,
            "max_length": config.max_length,
            "batch_max": config.batch_max,
            "batch_window_s": config.batch_window_s,
            "workers": config.workers,
            "backlog": config.backlog,
            "error": None,
            "pid": os.getpid(),
        }


class GatewayRequestHandler(BaseHTTPRequestHandler):
    """OpenAI-compatible local endpoints backed by the perf-stub runtime."""

    config: GatewayConfig
    pool: _EmbeddingPool
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        _ = self
        del format, args

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 1024 * 1024:
                return None
            raw = json.loads(self.rfile.read(length))
        except (ValueError, json.JSONDecodeError):
            return None
        return raw if isinstance(raw, dict) else None

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path in {"/health", "/healthz"}:
            health = self.pool.health()
            self._send(200 if health["ok"] else 503, health)
        elif path == "/stats":
            self._send(200, self.pool.stats())
        elif path == "/v1/models":
            self._send(
                200,
                {
                    "object": "list",
                    "data": [
                        {
                            "id": self.config.model_name,
                            "object": "model",
                            "owned_by": "local",
                        }
                    ],
                },
            )
        else:
            self._send(404, {"error": {"message": "not found"}})

    def _embedding_texts(self, body: dict[str, Any]) -> list[str] | None:
        value = body.get("input")
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            texts: list[str] = []
            for item in value:
                if isinstance(item, str):
                    texts.append(item)
                elif isinstance(item, dict) and isinstance(item.get("text"), str):
                    texts.append(item["text"])
                else:
                    return None
            return texts
        return None

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/")
        body = self._read_json()
        if body is None:
            self._send(400, {"error": {"message": "invalid JSON body"}})
            return
        if path == "/v1/embeddings":
            texts = self._embedding_texts(body)
            if texts is None:
                self._send(400, {"error": {"message": "bad input"}})
                return
            try:
                vectors = self.pool.embed(texts)
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"error": {"message": str(exc)}})
                return
            tokens = sum(max(1, len(text) // 4) for text in texts)
            self._send(
                200,
                {
                    "object": "list",
                    "model": body.get("model") or self.config.model_name,
                    "data": [
                        {"object": "embedding", "index": index, "embedding": vector}
                        for index, vector in enumerate(vectors)
                    ],
                    "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
                },
            )
        elif path in {"/v1/chat/completions", "/chat/completions"}:
            self.pool.record_chat()
            self._send(
                200,
                {
                    "id": "chatcmpl-stub",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": body.get("model") or "stub",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": _CHAT_STUB},
                        }
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                },
            )
        else:
            self._send(404, {"error": {"message": "not found"}})


class _GatewayHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        *,
        backlog: int,
    ) -> None:
        self.request_queue_size = backlog
        super().__init__(server_address, handler)


def make_gateway_server(
    config: GatewayConfig,
    encoder: _Encoder,
) -> ThreadingHTTPServer:
    """Create the gateway HTTP server with an injected synchronous encoder."""
    pool = _EmbeddingPool(config, encoder)
    handler = type(
        "BoundGatewayRequestHandler",
        (GatewayRequestHandler,),
        {"config": config, "pool": pool},
    )
    return _GatewayHTTPServer((config.host, config.port), handler, backlog=config.backlog)


def serve_gateway(config: GatewayConfig) -> None:
    """Load BGE-M3 and serve until interrupted."""
    encoder = load_bge_m3_encoder(config)
    server = make_gateway_server(config, encoder)
    print(
        f"[perf-gateway] listening on http://{config.host}:{server.server_port} "
        f"(model={config.model_name}, dim={config.dimensions})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


__all__ = [
    "GatewayConfig",
    "GatewayRequestHandler",
    "load_bge_m3_encoder",
    "make_gateway_server",
    "serve_gateway",
]
