"""Deterministic readiness tests for bench stack port and HTTP waits."""

from __future__ import annotations

import urllib.error
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from mem_eval_workbench.server.services import bench_runtime as runtime
from mem_eval_workbench.server.services import bench_stacks as stacks


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _Response:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


def _patch_clock(monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
    clock = _FakeClock()
    monkeypatch.setattr(runtime, "monotonic", clock.monotonic)
    monkeypatch.setattr(runtime, "sleep", clock.sleep)
    return clock


def test_wait_http_retries_connection_reset_until_2xx(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _patch_clock(monkeypatch)
    outcomes: list[object] = [
        ConnectionResetError(104, "Connection reset by peer"),
        ConnectionResetError(104, "Connection reset by peer"),
        _Response(200),
    ]
    seen: list[tuple[str, float]] = []

    def fake_urlopen(url: str, timeout: float = 0.0) -> Any:
        seen.append((url, timeout))
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(stacks.urllib.request, "urlopen", fake_urlopen)
    stacks.wait_http(["http://127.0.0.1:6333/collections"], timeout=30.0)
    assert seen == [("http://127.0.0.1:6333/collections", 5.0)] * 3
    assert clock.sleeps == [1.0, 1.0]


def test_wait_http_retries_url_error_until_2xx(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _patch_clock(monkeypatch)
    attempts = {"count": 0}

    def fake_urlopen(url: str, timeout: float = 0.0) -> _Response:
        del url, timeout
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise urllib.error.URLError("connection refused")
        return _Response(200)

    monkeypatch.setattr(stacks.urllib.request, "urlopen", fake_urlopen)
    stacks.wait_http(["http://127.0.0.1:8000/health"], timeout=10.0)
    assert attempts["count"] == 2
    assert clock.sleeps == [1.0]


def test_wait_http_raises_on_timeout_with_http_and_url(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _patch_clock(monkeypatch)
    calls: list[str] = []

    def fake_urlopen(url: str, timeout: float = 0.0) -> _Response:
        del timeout
        calls.append(url)
        return _Response(503)

    monkeypatch.setattr(stacks.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="HTTP") as excinfo:
        stacks.wait_http(["http://127.0.0.1:6333/collections"], timeout=2.0)
    message = str(excinfo.value)
    assert "http://127.0.0.1:6333/collections" in message
    assert len(calls) == 3
    assert clock.sleeps == [1.0, 1.0]


def _patch_isolation(monkeypatch: pytest.MonkeyPatch, events: list[tuple[object, ...]]) -> None:
    monkeypatch.setattr(stacks, "docker_ps", list)

    def fake_compose(
        stack: str,
        action: str,
        *,
        kit_root: Path,
        memos_data_dir: str | None = None,
    ) -> None:
        del kit_root, memos_data_dir
        events.append(("compose", stack, action))

    def fake_wait_ports(ports: Sequence[int], *, timeout: float = 300.0) -> None:
        del timeout
        events.append(("ports", tuple(ports)))

    def fake_wait_http(urls: Sequence[str], *, timeout: float = 300.0) -> None:
        del timeout
        events.append(("http", tuple(urls)))

    monkeypatch.setattr(stacks, "run_compose", fake_compose)
    monkeypatch.setattr(stacks, "wait_ports", fake_wait_ports)
    monkeypatch.setattr(stacks, "wait_http", fake_wait_http)


def test_isolate_for_object_mem0_waits_http_collections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    events: list[tuple[object, ...]] = []
    _patch_isolation(monkeypatch, events)
    actions = stacks.isolate_for_object("mem0", run_dir, kit_root=tmp_path)
    assert actions == ["up:mem0", "ready:mem0"]
    assert events == [
        ("compose", "mem0", "up"),
        ("ports", (6333,)),
        ("http", ("http://127.0.0.1:6333/collections",)),
    ]


def test_isolate_for_object_memos_waits_http_health_and_collections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    events: list[tuple[object, ...]] = []
    _patch_isolation(monkeypatch, events)
    actions = stacks.isolate_for_object("memos", run_dir, kit_root=tmp_path)
    assert actions == ["up:memos", "ready:memos"]
    assert events == [
        ("compose", "memos", "up"),
        ("ports", (8000, 6335)),
        ("http", ("http://127.0.0.1:8000/health", "http://127.0.0.1:6335/collections")),
    ]


def test_isolate_for_object_agent_memory_skips_http_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    events: list[tuple[object, ...]] = []
    _patch_isolation(monkeypatch, events)
    actions = stacks.isolate_for_object("agent_memory", run_dir, kit_root=tmp_path)
    assert actions == ["up:agent_memory", "ready:agent_memory"]
    assert events == [
        ("compose", "agent_memory", "up"),
        ("ports", (6379, 9200, 19530)),
    ]


def test_isolate_for_object_hy_memory_skips_stack_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    events: list[tuple[object, ...]] = []
    _patch_isolation(monkeypatch, events)
    rows = [
        {"name": "agent-memory-evaluation-redis-1", "status": "Up 1h"},
        {"name": "memkit-bench-mem0-qdrant", "status": "Up 1h"},
    ]
    monkeypatch.setattr(stacks, "docker_ps", lambda: rows)
    actions = stacks.isolate_for_object("hy_memory", run_dir, kit_root=tmp_path)
    assert actions == ["stop:agent_memory", "stop:mem0"]
    assert events == [
        ("compose", "agent_memory", "stop"),
        ("compose", "mem0", "stop"),
    ]
