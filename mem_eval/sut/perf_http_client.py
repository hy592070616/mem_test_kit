"""Thread-safe HTTP client for the mem-eval-perf-sut-v1 protocol."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

import httpx

from mem_eval.common.contracts.perf import PERF_PROTOCOL


class PerfHTTPError(RuntimeError):
    """Protocol or transport failure raised by ``HttpPerfSUT``."""

    def __init__(self, method: str, path: str, status: int, detail: str) -> None:
        super().__init__(f"{method} {path} failed with HTTP {status}: {detail}")
        self.status = status


def _strict_nonnegative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise PerfHTTPError("POST", "response", 200, f"{name} must be a non-negative integer")
    return int(value)


def _store_name(store: str) -> str:
    if not isinstance(store, str) or not store.strip():
        raise PerfHTTPError("POST", "request", 0, "store must be a non-empty string")
    return store


class HttpPerfSUT:
    """Client with one keep-alive ``httpx`` client per worker thread."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str = "",
        timeout_s: float = 300.0,
        expected_protocol: str = PERF_PROTOCOL,
    ) -> None:
        if not isinstance(base_url, str) or not base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must be an http(s) URL")
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._timeout_s = float(timeout_s)
        self._expected_protocol = expected_protocol
        self._local = threading.local()
        self._clients: list[httpx.Client] = []
        self._clients_lock = threading.Lock()
        self._closed = False

    def _new_client(self) -> httpx.Client:
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return httpx.Client(
            base_url=self._base_url,
            timeout=self._timeout_s,
            headers=headers,
            trust_env=False,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=4),
        )

    def _client(self) -> httpx.Client:
        if self._closed:
            raise PerfHTTPError("POST", "request", 0, "client is closed")
        client = getattr(self._local, "client", None)
        if client is None:
            client = self._new_client()
            self._local.client = client
            with self._clients_lock:
                self._clients.append(client)
        return client

    def _post(self, path: str, payload: Mapping[str, Any]) -> Any:
        body = {"protocol": self._expected_protocol, **dict(payload)}
        try:
            response = self._client().post(path, json=body)
        except httpx.HTTPError as error:
            raise PerfHTTPError("POST", path, 0, type(error).__name__) from error
        try:
            data = response.json()
        except ValueError as error:
            raise PerfHTTPError(
                "POST", path, response.status_code, "invalid JSON response"
            ) from error
        if not isinstance(data, Mapping):
            raise PerfHTTPError("POST", path, response.status_code, "response must be an object")
        if response.status_code != 200 or "error" in data:
            detail = data.get("error") or f"HTTP {response.status_code}"
            raise PerfHTTPError("POST", path, response.status_code, str(detail))
        if data.get("protocol") != self._expected_protocol:
            raise PerfHTTPError("POST", path, response.status_code, "protocol mismatch")
        return data.get("result")

    def describe(self) -> dict[str, Any]:
        result = self._post("/v1/identity", {})
        if not isinstance(result, Mapping):
            raise PerfHTTPError("POST", "/v1/identity", 200, "identity must be an object")
        if result.get("protocol") != self._expected_protocol:
            raise PerfHTTPError("POST", "/v1/identity", 200, "identity protocol mismatch")
        return dict(result)

    def reset(self, store: str) -> dict[str, int]:
        store = _store_name(store)
        result = self._post("/v1/reset", {"store": store})
        if not isinstance(result, Mapping):
            raise PerfHTTPError("POST", "/v1/reset", 200, "reset result must be an object")
        return {
            "count_before": _strict_nonnegative_int(result.get("count_before"), "count_before"),
            "count_after": _strict_nonnegative_int(result.get("count_after"), "count_after"),
        }

    def add(self, store: str, turn: Mapping[str, Any]) -> None:
        store = _store_name(store)
        if not isinstance(turn, Mapping):
            raise PerfHTTPError("POST", "/v1/memories/add", 0, "turn must be a mapping")
        self._post("/v1/memories/add", {"store": store, "turn": dict(turn)})

    def search(self, store: str, question: str, top_k: int) -> list[str]:
        store = _store_name(store)
        if not isinstance(question, str):
            raise PerfHTTPError("POST", "/v1/memories/search", 0, "question must be a string")
        if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k <= 0:
            raise PerfHTTPError("POST", "/v1/memories/search", 0, "top_k must be positive")
        result = self._post(
            "/v1/memories/search",
            {"store": store, "question": question, "top_k": top_k},
        )
        if not isinstance(result, Mapping):
            raise PerfHTTPError("POST", "/v1/memories/search", 200, "result must be an object")
        items = result.get("items")
        if not isinstance(items, list) or any(not isinstance(item, str) for item in items):
            raise PerfHTTPError("POST", "/v1/memories/search", 200, "items must be strings")
        return list(items)

    def count(self, store: str) -> int:
        store = _store_name(store)
        result = self._post("/v1/count", {"store": store})
        if not isinstance(result, Mapping):
            raise PerfHTTPError("POST", "/v1/count", 200, "count result must be an object")
        return _strict_nonnegative_int(result.get("count"), "count")

    def close(self) -> None:
        self._closed = True
        with self._clients_lock:
            clients = list(self._clients)
            self._clients.clear()
        for client in clients:
            with suppress(Exception):
                client.close()


__all__ = ["HttpPerfSUT", "PerfHTTPError"]
