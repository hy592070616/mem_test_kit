"""Thin HTTP mapping around a ``PerfSUT`` backend (mem-eval-perf-sut-v1)."""

from __future__ import annotations

import hmac
import json
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from mem_eval.common.contracts.perf import PERF_PROTOCOL
from mem_eval.sut.perf_protocol import PerfSUT

_MAX_BODY = 16 * 1024 * 1024


def _store(payload: Mapping[str, Any]) -> str:
    value = payload.get("store")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("perf store must be a non-empty string")
    return value


class PerfSUTRequestHandler(BaseHTTPRequestHandler):
    """JSON handler exposing the perf-profile SUT protocol over HTTP."""

    backend: PerfSUT
    token: str = ""

    def log_message(self, format: str, *args: Any) -> None:
        _ = self
        del format, args

    def _send(self, status: int, payload: Mapping[str, Any], *, raw: bool = False) -> None:
        body = json.dumps(dict(payload) if not raw else payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_result(self, result: Any) -> None:
        self._send(200, {"protocol": PERF_PROTOCOL, "result": result})

    def _error(self, status: int, message: str) -> None:
        self._send(status, {"protocol": PERF_PROTOCOL, "status": status, "error": message})

    def _dispatch(self, path: str, payload: Mapping[str, Any]) -> tuple[bool, Any]:
        if path == "/v1/identity":
            return True, self.backend.describe()
        if path == "/v1/reset":
            return True, self.backend.reset(_store(payload))
        if path == "/v1/memories/add":
            turn = payload.get("turn")
            if not isinstance(turn, Mapping):
                raise ValueError("turn must be a mapping")
            self.backend.add(_store(payload), turn)
            return True, {"added": True}
        if path == "/v1/memories/search":
            top_k = payload.get("top_k")
            if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k <= 0:
                raise ValueError("top_k must be a positive integer")
            question = payload.get("question")
            if not isinstance(question, str):
                raise ValueError("question must be a string")
            items = self.backend.search(_store(payload), question, top_k)
            return True, {"items": [str(item) for item in items]}
        if path == "/v1/count":
            return True, {"count": int(self.backend.count(_store(payload)))}
        return False, None

    def do_GET(self) -> None:
        if self.path.rstrip("/") == "/healthz":
            self._send(200, {"ok": True, "protocol": PERF_PROTOCOL})
            return
        self._error(404, "unknown endpoint")

    def do_POST(self) -> None:
        try:
            if self.token and not hmac.compare_digest(
                self.headers.get("Authorization", ""),
                f"Bearer {self.token}",
            ):
                self._error(401, "unauthorized")
                return
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > _MAX_BODY:
                raise ValueError("request body missing or too large")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, Mapping) or payload.get("protocol") != PERF_PROTOCOL:
                raise ValueError("invalid protocol")
            found, result = self._dispatch(self.path.rstrip("/"), payload)
            if not found:
                self._error(404, "unknown endpoint")
                return
            self._send_result(result)
        except (KeyError, TypeError, ValueError) as error:
            self._error(422, f"invalid perf SUT request or operation: {type(error).__name__}")
        except Exception as error:  # pylint: disable=broad-exception-caught
            self._error(500, f"native operation failed: {type(error).__name__}")


class _ConcurrentPerfServer(ThreadingHTTPServer):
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


def make_perf_server(
    backend: PerfSUT,
    host: str = "127.0.0.1",
    port: int = 0,
    *,
    token: str = "",
    backlog: int = 256,
) -> ThreadingHTTPServer:
    """Create a multi-threaded HTTP server hosting one ``PerfSUT`` backend."""
    handler = type(
        "BoundPerfSUTRequestHandler",
        (PerfSUTRequestHandler,),
        {"backend": backend, "token": token},
    )
    return _ConcurrentPerfServer((host, port), handler, backlog=backlog)


__all__ = ["PerfSUTRequestHandler", "make_perf_server"]
