"""Measure the shared embedding gateway's own throughput ceiling."""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from typing import Any

import httpx

from mem_eval.metrics.perf_ladder import describe_latency

_DEFAULT_TEXT = (
    "Caroline went to a support group yesterday and it was so powerful "
    "that she decided to pursue counseling as a career."
)


def _probe_level(
    base_url: str,
    level: int,
    *,
    seconds: float,
    model: str,
    text: str,
) -> dict[str, Any]:
    client = httpx.Client(
        base_url=base_url.rstrip("/"),
        timeout=120.0,
        trust_env=False,
        limits=httpx.Limits(max_connections=max(8, level), max_keepalive_connections=max(8, level)),
    )
    deadline = time.monotonic() + seconds
    samples: list[float] = []
    failed = 0
    dims: list[int] = []
    lock = threading.Lock()

    def worker() -> None:
        nonlocal failed
        local: list[float] = []
        local_failed = 0
        local_dims: list[int] = []
        while time.monotonic() < deadline:
            started = time.perf_counter_ns()
            try:
                response = client.post(
                    "/v1/embeddings",
                    json={"model": model, "input": text},
                )
                response.raise_for_status()
                data = response.json()["data"]
                local_dims.append(len(data[0]["embedding"]))
            except Exception:  # noqa: BLE001 - probe counts failures
                local_failed += 1
            local.append((time.perf_counter_ns() - started) / 1_000_000.0)
        with lock:
            samples.extend(local)
            failed += local_failed
            dims.extend(local_dims)

    wall0 = time.perf_counter_ns()
    threads = [threading.Thread(target=worker, daemon=True) for _ in range(level)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=seconds + 120.0)
    stragglers = sum(1 for thread in threads if thread.is_alive())
    wall_s = (time.perf_counter_ns() - wall0) / 1_000_000_000.0
    ok = len(samples) - failed
    latency = describe_latency(samples)
    client.close()
    return {
        "level": level,
        "wall_s": round(wall_s, 4),
        "requests": len(samples),
        "ok": ok,
        "failed": failed,
        "stragglers": stragglers,
        "qps": round(ok / wall_s, 6) if wall_s > 0 else 0.0,
        "dim": dims[0] if dims else None,
        "latency": latency,
        "p50": latency["p50"],
        "p95": latency["p95"],
    }


def probe_gateway(
    base_url: str,
    *,
    levels: Sequence[int] = (1, 4, 8, 16, 32, 64, 128),
    seconds: float = 10.0,
    model: str = "bge-m3",
    text: str = _DEFAULT_TEXT,
) -> dict[str, Any]:
    """Probe one embedding gateway and return per-level throughput."""
    if not levels or any(int(level) <= 0 for level in levels):
        raise ValueError("levels must be positive integers")
    rows = [
        _probe_level(base_url, int(level), seconds=seconds, model=model, text=text)
        for level in levels
    ]
    peak = max(rows, key=lambda row: float(row["qps"])) if rows else None
    return {
        "gateway": base_url,
        "model": model,
        "max_len": 1024,
        "seconds_per_level": seconds,
        "levels": rows,
        "peak_qps": peak["qps"] if peak else None,
        "peak_level": peak["level"] if peak else None,
    }


__all__ = ["probe_gateway"]
