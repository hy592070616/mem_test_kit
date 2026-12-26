"""Self-hosted bge-m3 embedding gateway with a deterministic chat stub.

Serves an OpenAI-compatible HTTP API on 127.0.0.1 for bench runs:

- ``GET /health`` — 503 until the model is loaded, then 200 (dim 1024)
- ``GET /stats`` — embed_calls / embed_texts / embed_batches / embed_s /
  chat_calls / uptime_s / pid (+ embed_queue)
- ``GET /v1/models`` — id ``bge-m3``
- ``POST /v1/embeddings`` — real bge-m3 dense vectors (OpenAI shape)
- ``POST /v1/chat/completions`` and ``/chat/completions`` — deterministic
  stub: fixed ``{"facts": [], "ok": true}``, usage 1/1/2

Self-contained: nothing is imported from ``/opt/bench/gateway`` (whose semantics
this replicates for the bench worktree). torch and FlagEmbedding are imported
lazily inside the model loader, so the module also imports cleanly in venvs
without torch (pure-helper tests, capacity measurement).

Serving requires ``/opt/agent-memory/.venv/bin/python`` (the only venv with
torch 2.8.0+cpu + FlagEmbedding 1.4.2). The encoder pool is multi-worker on
purpose: a single serialized encoder capped every system at ~18 req/s and
flattened the concurrency curves; WORKERS encoder threads with TORCH_THREADS
torch threads each use the 16 vCPU properly while the per-request CPU cost
stays identical for every system. bge-m3 is the only model loaded here (the
reranker is deliberately not loaded).

Process management: pid file + kill by pid (never ``pkill -f``); ``--stop``
SIGTERMs the pid recorded in the pid file and the in-process SIGTERM handler
removes the pid file before exiting. Port 8100 belongs to ``/opt/bench/gateway``
and is refused by a config assertion before any socket is opened. The server
binds 127.0.0.1 only.

CLI::

    python -m mem_eval_workbench.bench.gateway                 # serve (default 127.0.0.1:8101)
    python -m mem_eval_workbench.bench.gateway --stop          # stop via pid file
    python -m mem_eval_workbench.bench.gateway --measure-capacity [BASE_URL] [--duration S]
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import queue
import signal
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from mem_eval_workbench.bench.env_defaults import configured_gateway_port
from mem_eval_workbench.bench.gateway_capacity import MODEL_ID, measure_gateway_capacity

BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 8101
FORBIDDEN_PORT = 8100  # /opt/bench/gateway owns 8100 on this host
DIM = 1024
CHAT_STUB_CONTENT = '{"facts": [], "ok": true}'
DEFAULT_PID_FILE = "/tmp/mem_eval_bench_gateway.pid"
GATEWAY_CMDLINE_MARKER = "mem_eval_workbench.bench.gateway"


class ConfigError(Exception):
    """Invalid gateway configuration; refused before any socket is opened."""


@dataclass(frozen=True)
class GatewayConfig:
    """Resolved runtime configuration, validated on construction."""

    embed_model: str
    port: int
    max_len: int
    batch_max: int
    batch_window: float
    workers: int
    torch_threads: int
    pid_file: str

    def __post_init__(self) -> None:
        if self.port == FORBIDDEN_PORT:
            raise ConfigError(
                f"port {FORBIDDEN_PORT} is reserved for /opt/bench/gateway; "
                f"this gateway defaults to {DEFAULT_PORT}"
            )
        if not 1 <= self.port <= 65535:
            raise ConfigError(f"port {self.port} is out of range 1-65535")
        if self.workers < 1 or self.torch_threads < 1 or self.batch_max < 1:
            raise ConfigError("workers, torch_threads and batch_max must be >= 1")
        if self.batch_window < 0:
            raise ConfigError("batch_window must be >= 0")

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        port: int | None = None,
        pid_file: str | None = None,
    ) -> GatewayConfig:
        """Resolve config from ``env`` (default os.environ) with explicit overrides."""
        source = os.environ if env is None else env
        return cls(
            embed_model=source.get("EMBED_MODEL", "/opt/models/bge-m3"),
            port=port if port is not None else configured_gateway_port(source),
            max_len=int(source.get("GATEWAY_MAX_LEN", "1024")),
            batch_max=int(source.get("GATEWAY_BATCH_MAX", "16")),
            batch_window=float(source.get("GATEWAY_BATCH_WINDOW", "0.02")),
            workers=int(source.get("GATEWAY_WORKERS", "8")),
            torch_threads=int(source.get("GATEWAY_TORCH_THREADS", "2")),
            pid_file=pid_file or source.get("GATEWAY_PID_FILE", DEFAULT_PID_FILE),
        )


def parse_embedding_input(body: Mapping[str, Any]) -> list[str]:
    """Parse the OpenAI ``input`` field of /v1/embeddings into a flat list of texts."""
    inp = body.get("input")
    if isinstance(inp, str):
        return [inp]
    if isinstance(inp, list) and inp:
        texts: list[str] = []
        for item in inp:
            if isinstance(item, str):
                texts.append(item)
            elif isinstance(item, Mapping):
                texts.append(str(item.get("text") or ""))
            else:
                raise ValueError("bad input: list items must be strings or {text: ...}")
        return texts
    raise ValueError("bad input: 'input' must be a string or a non-empty list")


def embeddings_response(
    model: str | None,
    texts: list[str],
    vectors: list[list[float]],
) -> dict[str, Any]:
    """OpenAI-shaped /v1/embeddings response body."""
    tokens = sum(len(text) // 4 + 1 for text in texts)
    return {
        "object": "list",
        "model": model or MODEL_ID,
        "data": [
            {"object": "embedding", "index": i, "embedding": vector}
            for i, vector in enumerate(vectors)
        ],
        "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
    }


def chat_stub_response(model: str | None, created: int) -> dict[str, Any]:
    """Deterministic /v1/chat/completions stub response."""
    return {
        "id": "chatcmpl-stub",
        "object": "chat.completion",
        "created": created,
        "model": model or "stub",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": CHAT_STUB_CONTENT},
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def health_response(ok: bool, cfg: GatewayConfig, error: str | None) -> dict[str, Any]:
    """/health body (503 while loading or failed, 200 once the model is ready)."""
    return {
        "ok": ok,
        "model": cfg.embed_model,
        "dim": DIM,
        "max_len": cfg.max_len,
        "batch_max": cfg.batch_max,
        "error": error,
    }


def stats_snapshot(
    counters: Mapping[str, Any],
    started: float,
    now: float,
    pid: int,
    queue_depth: int,
) -> dict[str, Any]:
    """/stats body: counter copy plus uptime, pid and current queue depth."""
    snapshot = dict(counters)
    snapshot["uptime_s"] = now - started
    snapshot["pid"] = pid
    snapshot["embed_queue"] = queue_depth
    return snapshot


class _Job:
    """One embed request flowing through the micro-batching queue."""

    __slots__ = ("texts", "done", "vectors", "error")

    def __init__(self, texts: list[str]) -> None:
        self.texts = texts
        self.done = threading.Event()
        self.vectors: list[list[float]] | None = None
        self.error: str | None = None


class EmbedGateway:
    """Encoder pool plus shared state; one instance per gateway process."""

    def __init__(self, cfg: GatewayConfig) -> None:
        self.cfg = cfg
        self.lock = threading.Lock()
        self.counters: dict[str, Any] = {
            "embed_calls": 0,
            "embed_texts": 0,
            "embed_batches": 0,
            "embed_s": 0.0,
            "chat_calls": 0,
        }
        self.started = time.time()
        self.jobs: queue.Queue[_Job] = queue.Queue()
        self.model: Any | None = None  # BGEM3FlagModel, set by the loader thread
        self.model_error: str | None = None

    def load_model(self) -> None:
        """Load bge-m3; torch/FlagEmbedding are imported lazily HERE so that the
        module imports cleanly in venvs without torch (helpers/tests/metrics)."""
        try:
            import torch
            from FlagEmbedding import BGEM3FlagModel

            torch.set_num_threads(self.cfg.torch_threads)
            t0 = time.time()
            model = BGEM3FlagModel(self.cfg.embed_model, use_fp16=False)
            model.encode(["warmup"], max_length=16)  # eat lazy init before real traffic
            self.model = model
            print(
                f"[gateway] model loaded in {time.time() - t0:.1f}s "
                f"(workers={self.cfg.workers} torch_threads={self.cfg.torch_threads})",
                flush=True,
            )
            self._dispatch_workers()
        except Exception as exc:  # surfaced via /health; the server must not crash
            self.model_error = f"{type(exc).__name__}: {exc}"
            print(f"[gateway] model load FAILED: {self.model_error}", flush=True)

    def _dispatch_workers(self) -> None:
        model = self.model
        if model is None:
            return
        for _ in range(self.cfg.workers):
            threading.Thread(target=self._worker, args=(model,), daemon=True).start()

    def _worker(self, model: Any) -> None:
        """Micro-batch queued jobs (up to batch_max texts within batch_window)."""
        while True:
            first = self.jobs.get()
            batch = [first]
            size = len(first.texts)
            deadline = time.monotonic() + self.cfg.batch_window
            while size < self.cfg.batch_max:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    nxt = self.jobs.get(timeout=remaining)
                except queue.Empty:
                    break
                batch.append(nxt)
                size += len(nxt.texts)
                deadline = time.monotonic() + self.cfg.batch_window
            flat = [text for job in batch for text in job.texts]
            t0 = time.time()
            try:
                vecs = model.encode(flat, max_length=self.cfg.max_len)["dense_vecs"]
                vectors: list[list[float]] | None = [[float(x) for x in v] for v in vecs]
                error: str | None = None
            except Exception as exc:
                vectors, error = None, f"{type(exc).__name__}: {exc}"
            elapsed = time.time() - t0
            with self.lock:
                self.counters["embed_calls"] += 1
                self.counters["embed_texts"] += len(flat)
                self.counters["embed_batches"] += 1
                self.counters["embed_s"] += elapsed
            offset = 0
            for job in batch:
                count = len(job.texts)
                job.vectors = vectors[offset : offset + count] if vectors is not None else None
                job.error = error
                offset += count
                job.done.set()

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Enqueue one embed request and block until its vectors are ready."""
        job = _Job(texts)
        self.jobs.put(job)
        job.done.wait()
        if job.vectors is None or job.error is not None:
            raise RuntimeError(job.error or "embedding failed")
        return job.vectors


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # socketserver's default accept backlog of 5 resets connections under load
    request_queue_size = 256


_gateway: EmbedGateway | None = None  # installed by serve() before serving starts


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # silence per-request logs
        pass

    def gw(self) -> EmbedGateway:
        runtime = _gateway
        if runtime is None:
            raise RuntimeError("gateway runtime not initialized")
        return runtime

    def _send(self, code: int, obj: Mapping[str, Any]) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return {}

    def do_GET(self) -> None:
        runtime = self.gw()
        if self.path in ("/health", "/"):
            ok = runtime.model is not None and runtime.model_error is None
            self._send(200 if ok else 503, health_response(ok, runtime.cfg, runtime.model_error))
        elif self.path == "/stats":
            with runtime.lock:
                snapshot = stats_snapshot(
                    runtime.counters,
                    runtime.started,
                    time.time(),
                    os.getpid(),
                    runtime.jobs.qsize(),
                )
            self._send(200, snapshot)
        elif self.path == "/v1/models":
            self._send(
                200,
                {
                    "object": "list",
                    "data": [{"id": MODEL_ID, "object": "model", "owned_by": "local"}],
                },
            )
        else:
            self._send(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        runtime = self.gw()
        body = self._read()
        if self.path == "/v1/embeddings":
            try:
                texts = parse_embedding_input(body)
            except ValueError as exc:
                self._send(400, {"error": {"message": str(exc)}})
                return
            if runtime.model is None:
                self._send(503, {"error": {"message": runtime.model_error or "model loading"}})
                return
            try:
                vectors = runtime.embed(texts)
            except Exception as exc:
                self._send(500, {"error": {"message": str(exc)}})
                return
            self._send(200, embeddings_response(body.get("model"), texts, vectors))
        elif self.path in ("/v1/chat/completions", "/chat/completions"):
            with runtime.lock:
                runtime.counters["chat_calls"] += 1
            self._send(200, chat_stub_response(body.get("model"), int(time.time())))
        else:
            self._send(404, {"error": {"message": "not found"}})


def write_pid_file(path: str, pid: int) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"{pid}\n")


def read_pid_file(path: str) -> int | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def remove_pid_file(path: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(path)


def _pid_is_gateway(pid: int) -> bool:
    """True when /proc/<pid>/cmdline mentions this module (guards against pid reuse)."""
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace")
    except OSError:
        return False
    return GATEWAY_CMDLINE_MARKER in cmdline or "mem_eval_workbench/bench/gateway.py" in cmdline


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # an unreaped zombie has already exited even though kill(pid, 0) succeeds
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        return stat.split(") ", 1)[1].split(maxsplit=1)[0] != "Z"
    except (OSError, IndexError):
        return True


def stop_gateway(pid_file: str, timeout_s: float = 20.0) -> bool:
    """SIGTERM the gateway pid recorded in ``pid_file``; True once it is gone."""
    pid = read_pid_file(pid_file)
    if pid is None:
        print(f"[gateway] no pid file at {pid_file}; nothing to stop", flush=True)
        return True
    if not _pid_is_gateway(pid):
        print(
            f"[gateway] pid {pid} in {pid_file} is not this gateway; removing stale pid file",
            flush=True,
        )
        remove_pid_file(pid_file)
        return True
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        remove_pid_file(pid_file)
        print(f"[gateway] pid {pid} already gone", flush=True)
        return True
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            remove_pid_file(pid_file)  # normally the SIGTERM handler removed it already
            print(f"[gateway] pid {pid} stopped", flush=True)
            return True
        time.sleep(0.1)
    print(f"[gateway] pid {pid} did not exit within {timeout_s}s", flush=True)
    return False


def install_sigterm_handler(pid_file: str) -> None:
    """SIGTERM: remove the pid file, then exit (``--stop`` depends on this order)."""

    def _on_sigterm(signum: int, frame: Any) -> None:
        remove_pid_file(pid_file)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _on_sigterm)


def serve(cfg: GatewayConfig) -> int:
    """Run the HTTP server until SIGTERM; returns 0 after a clean shutdown."""
    global _gateway
    old_pid = read_pid_file(cfg.pid_file)
    if old_pid is not None:
        try:
            os.kill(old_pid, 0)
        except ProcessLookupError:
            pass  # stale pid file from a crashed run
        else:
            if _pid_is_gateway(old_pid):
                print(f"[gateway] already running pid {old_pid} ({cfg.pid_file})", flush=True)
                return 1
    runtime = EmbedGateway(cfg)
    _gateway = runtime
    try:
        server = Server((BIND_HOST, cfg.port), Handler)
    except OSError as exc:
        print(f"[gateway] cannot bind {BIND_HOST}:{cfg.port}: {exc}", file=sys.stderr, flush=True)
        return 1
    write_pid_file(cfg.pid_file, os.getpid())
    install_sigterm_handler(cfg.pid_file)
    threading.Thread(target=runtime.load_model, daemon=True).start()
    print(
        f"[gateway] pid {os.getpid()} listening on {BIND_HOST}:{cfg.port} "
        f"(model={cfg.embed_model} workers={cfg.workers})",
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        remove_pid_file(cfg.pid_file)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Self-hosted bge-m3 gateway (embeddings + deterministic chat stub)."
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="override GATEWAY_PORT (default 8101; 8100 is refused)",
    )
    parser.add_argument("--pid-file", default=None, help="override GATEWAY_PID_FILE")
    parser.add_argument(
        "--stop", action="store_true", help="SIGTERM the gateway recorded in the pid file"
    )
    parser.add_argument(
        "--measure-capacity",
        action="store_true",
        help="measure saturation (throughput + queue depth) and dump JSON",
    )
    parser.add_argument(
        "base_url", nargs="?", default=None, help="gateway base URL for --measure-capacity"
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=15.0,
        help="seconds per concurrency level for --measure-capacity",
    )
    parser.add_argument(
        "--levels",
        default="1,8,32,64",
        help="comma-separated concurrency levels for --measure-capacity",
    )
    args = parser.parse_args(argv)
    try:
        cfg = GatewayConfig.from_env(port=args.port, pid_file=args.pid_file)
    except (ConfigError, ValueError) as exc:
        print(f"[gateway] config error: {exc}", file=sys.stderr, flush=True)
        return 2

    if args.stop:
        return 0 if stop_gateway(cfg.pid_file) else 1
    if args.measure_capacity:
        base_url = args.base_url or f"http://{BIND_HOST}:{cfg.port}"
        try:
            levels = tuple(int(part) for part in args.levels.split(",") if part.strip())
            capacity = measure_gateway_capacity(base_url, levels=levels, duration_s=args.duration)
        except (RuntimeError, ValueError) as exc:
            print(f"[gateway] capacity measurement failed: {exc}", file=sys.stderr, flush=True)
            return 1
        print(json.dumps(capacity, indent=2))
        return 0
    return serve(cfg)


if __name__ == "__main__":
    raise SystemExit(main())
