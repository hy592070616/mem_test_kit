"""Capacity measurement helper for the bench gateway (stdlib-only, stdout-only).

``measure_gateway_capacity`` drives closed-loop pure-embed load at several
concurrency levels (default 1/8/32/64) against a running gateway and reports
throughput plus the server-side queue depth (sampled from ``/stats``). The
returned dict is the ``gateway_capacity`` section for ``environment.json``;
it lets the bench judge whether throughput plateaus at high concurrency are
the gateway's own ceiling or the system under test. Uses only urllib and
threads, so it runs in any venv (torch is never imported here).
"""

from __future__ import annotations

import copy
import json
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

MODEL_ID = "bge-m3"  # served model id; gateway.py re-exports it for /v1/models
CAPACITY_LEVELS = (1, 8, 32, 64)
CAPACITY_TEXT = "Alice met Bob at the coffee shop on Tuesday to discuss their trip plans."

# Measured baseline from todo 11 (kit venv measure_gateway_capacity, levels
# 1/8/32/64, 15 s per level, 2026-12-24T17:26:25Z). This is the single source
# for environment.json's gateway_capacity section and the executor's RPS ladder.
GATEWAY_CAPACITY_BASELINE: dict[str, Any] = {
    "base_url": "http://127.0.0.1:8101",
    "model": MODEL_ID,
    "measured_at": "2026-12-24T17:26:25.871128+00:00",
    "levels": {
        "1": {
            "concurrency": 1,
            "requests": 48,
            "failures": 0,
            "duration_s": 15.111,
            "throughput_rps": 3.177,
            "latency_ms": {"p50": 314.275, "p95": 320.396, "max": 325.377},
            "queue_depth": {"avg": 0.0, "max": 0, "samples": 60},
            "server_embed_calls": 48,
            "server_embed_batches": 48,
        },
        "8": {
            "concurrency": 8,
            "requests": 123,
            "failures": 0,
            "duration_s": 15.369,
            "throughput_rps": 8.003,
            "latency_ms": {"p50": 1015.752, "p95": 1158.421, "max": 1223.868},
            "queue_depth": {"avg": 0.0, "max": 0, "samples": 60},
            "server_embed_calls": 114,
            "server_embed_batches": 114,
        },
        "32": {
            "concurrency": 32,
            "requests": 300,
            "failures": 0,
            "duration_s": 16.142,
            "throughput_rps": 18.585,
            "latency_ms": {"p50": 1712.771, "p95": 2598.01, "max": 2679.337},
            "queue_depth": {"avg": 0.017, "max": 1, "samples": 59},
            "server_embed_calls": 92,
            "server_embed_batches": 92,
        },
        "64": {
            "concurrency": 64,
            "requests": 440,
            "failures": 0,
            "duration_s": 16.295,
            "throughput_rps": 27.002,
            "latency_ms": {"p50": 2237.798, "p95": 3294.188, "max": 3340.173},
            "queue_depth": {"avg": 0.0, "max": 0, "samples": 59},
            "server_embed_calls": 61,
            "server_embed_batches": 61,
        },
    },
}


def gateway_capacity_baseline() -> dict[str, Any]:
    """Deep copy of the measured gateway saturation baseline for environment.json."""
    return copy.deepcopy(GATEWAY_CAPACITY_BASELINE)


def _http_json(url: str, payload: bytes | None = None, timeout: float = 30.0) -> tuple[int, Any]:
    """POST (with body) or GET a JSON endpoint; HTTPError becomes (code, body)."""
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST" if payload is not None else "GET",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            parsed: Any = json.loads(exc.read() or b"{}")
        except (OSError, ValueError):
            parsed = {}
        return exc.code, parsed


def percentile_summary(values_ms: list[float]) -> dict[str, float | None]:
    """p50/p95/max of latency samples; all None when there are no samples."""
    if not values_ms:
        return {"p50": None, "p95": None, "max": None}
    ordered = sorted(values_ms)

    def at(quantile: float) -> float:
        idx = min(len(ordered) - 1, round(quantile * (len(ordered) - 1)))
        return round(ordered[idx], 3)

    return {"p50": at(0.5), "p95": at(0.95), "max": round(ordered[-1], 3)}


def summarize_level(
    concurrency: int,
    latencies_ms: list[float],
    queue_samples: list[int],
    wall_s: float,
    extras: Mapping[str, int],
) -> dict[str, Any]:
    """Build one ``gateway_capacity`` level entry from raw measurement samples."""
    requests = len(latencies_ms)
    queue_avg = round(sum(queue_samples) / len(queue_samples), 3) if queue_samples else None
    return {
        "concurrency": concurrency,
        "requests": requests,
        "failures": extras.get("failures", 0),
        "duration_s": round(wall_s, 3),
        "throughput_rps": round(requests / wall_s, 3) if wall_s > 0 else 0.0,
        "latency_ms": percentile_summary(latencies_ms),
        "queue_depth": {
            "avg": queue_avg,
            "max": max(queue_samples) if queue_samples else None,
            "samples": len(queue_samples),
        },
        "server_embed_calls": extras.get("server_embed_calls", 0),
        "server_embed_batches": extras.get("server_embed_batches", 0),
    }


def _fetch_stats(stats_url: str) -> dict[str, Any]:
    """Best-effort /stats fetch; an empty dict keeps the measurement running."""
    try:
        _status, stats = _http_json(stats_url, timeout=10.0)
        return stats if isinstance(stats, dict) else {}
    except Exception:
        return {}


def _run_level(
    base_url: str,
    level: int,
    duration_s: float,
    timeout: float,
    poll_interval: float,
) -> dict[str, Any]:
    """Run one closed-loop level: ``level`` threads embedding for ``duration_s``."""
    stop = threading.Event()
    stats_url = base_url.rstrip("/") + "/stats"
    embed_url = base_url.rstrip("/") + "/v1/embeddings"
    payload = json.dumps({"model": MODEL_ID, "input": CAPACITY_TEXT}).encode()
    per_thread_lat: list[list[float]] = [[] for _ in range(level)]
    per_thread_fail: list[list[int]] = [[0] for _ in range(level)]
    queue_samples: list[int] = []

    def embed_loop(idx: int) -> None:
        while not stop.is_set():
            started = time.monotonic()
            try:
                status, _body = _http_json(embed_url, payload, timeout)
            except Exception:  # connection error/timeout: count and back off briefly
                status = 0
            if status != 200:
                per_thread_fail[idx][0] += 1
                stop.wait(0.1)
                continue
            per_thread_lat[idx].append((time.monotonic() - started) * 1000.0)

    def sample_queue() -> None:
        while not stop.is_set():
            try:
                status, stats = _http_json(stats_url, timeout=10.0)
            except Exception:  # best-effort sampling must never kill the measurement
                status, stats = 0, {}
            if status == 200:
                queue_samples.append(int(stats.get("embed_queue") or 0))
            stop.wait(poll_interval)

    before = _fetch_stats(stats_url)
    started = time.monotonic()
    threads = [
        threading.Thread(target=embed_loop, args=(idx,), daemon=True) for idx in range(level)
    ]
    sampler = threading.Thread(target=sample_queue, daemon=True)
    for thread in threads:
        thread.start()
    sampler.start()
    time.sleep(duration_s)  # the measurement window itself
    stop.set()
    join_deadline = time.monotonic() + timeout + 30.0
    for thread in [*threads, sampler]:
        thread.join(timeout=max(0.0, join_deadline - time.monotonic()))
    wall = time.monotonic() - started
    after = _fetch_stats(stats_url)
    latencies = [lat for samples in per_thread_lat for lat in samples]
    extras = {
        "failures": sum(fails[0] for fails in per_thread_fail),
        "server_embed_calls": int(after.get("embed_calls") or 0)
        - int(before.get("embed_calls") or 0),
        "server_embed_batches": int(after.get("embed_batches") or 0)
        - int(before.get("embed_batches") or 0),
    }
    return summarize_level(level, latencies, queue_samples, wall, extras)


def measure_gateway_capacity(
    base_url: str,
    levels: tuple[int, ...] = CAPACITY_LEVELS,
    duration_s: float = 15.0,
    timeout: float = 60.0,
    poll_interval: float = 0.25,
) -> dict[str, Any]:
    """Measure the gateway's own saturation baseline for ``environment.json``.

    For each concurrency level, keeps exactly that many threads issuing pure
    embed requests in a closed loop for ``duration_s`` seconds and reports
    throughput plus the server-side queue depth (sampled from /stats). Progress
    goes to stdout only; the caller decides where the returned dict lands.
    """
    if not levels or any(lvl < 1 for lvl in levels):
        raise ValueError("levels must be non-empty positive integers")
    if duration_s <= 0 or timeout <= 0 or poll_interval <= 0:
        raise ValueError("duration_s, timeout and poll_interval must be positive")
    try:
        status, health = _http_json(base_url.rstrip("/") + "/health", timeout=10.0)
    except Exception as exc:
        raise RuntimeError(f"gateway unreachable at {base_url}: {exc}") from exc
    if status != 200:
        raise RuntimeError(f"gateway not healthy at {base_url}: HTTP {status} {health}")
    result: dict[str, Any] = {
        "base_url": base_url,
        "model": MODEL_ID,
        "measured_at": datetime.now(UTC).isoformat(),
        "levels": {},
    }
    for level in levels:
        entry = _run_level(base_url, level, duration_s, timeout, poll_interval)
        result["levels"][str(level)] = entry
        print(
            f"[capacity] level={level} requests={entry['requests']} "
            f"throughput_rps={entry['throughput_rps']} "
            f"queue_avg={entry['queue_depth']['avg']}",
            flush=True,
        )
    return result
