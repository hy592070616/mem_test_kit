"""Low-frequency progress heartbeat for long-running canonical launcher jobs."""

from __future__ import annotations

import logging
import math
import os
import threading
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path
from time import monotonic

from mem_eval.storage.evaluation_jobs import EvaluationJob

logger = logging.getLogger(__name__)
DEFAULT_HEARTBEAT_SECONDS = 60.0
_MAX_WAIT_SLICE_SECONDS = 3600.0
_TERMINAL_STATUSES = frozenset({"succeeded", "failed", "blocked", "cancelled"})


def _validate_interval(value: float) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        raise ValueError("heartbeat_seconds must be non-negative and finite")
    return parsed


def resolve_heartbeat_seconds(configured: float | None) -> float:
    """Resolve effective heartbeat interval in seconds (``0.0`` disables heartbeat)."""
    if configured is not None:
        return _validate_interval(configured)
    raw = os.getenv("CANONICAL_PROGRESS_HEARTBEAT_SECONDS", "").strip()
    if not raw:
        return DEFAULT_HEARTBEAT_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return DEFAULT_HEARTBEAT_SECONDS
    if not math.isfinite(parsed) or parsed < 0:
        return DEFAULT_HEARTBEAT_SECONDS
    return parsed


def format_byte_delta(byte_count: int) -> str:
    """Format a non-negative byte delta into compact ``B`` / ``KB`` / ``MB`` text."""
    if byte_count >= 1024 * 1024:
        return f"{byte_count / (1024 * 1024):.1f}MB"
    if byte_count >= 1024:
        return f"{byte_count / 1024:.1f}KB"
    return f"{max(0, byte_count)}B"


def _summarize_jobs(jobs: Iterable[EvaluationJob]) -> tuple[Counter[str], Counter[str]]:
    totals: Counter[str] = Counter()
    finished: Counter[str] = Counter()
    for item in jobs:
        totals[item.kind] += 1
        if item.status in _TERMINAL_STATUSES:
            finished[item.kind] += 1
    return totals, finished


class ProgressHeartbeat:
    """Emit periodic INFO summaries when active jobs run without recent completions."""

    def __init__(
        self,
        *,
        run_id: str,
        interval_seconds: float,
        jobs_provider: Callable[[], Iterable[EvaluationJob]] | None = None,
    ) -> None:
        self._run_id = run_id
        self._interval = _validate_interval(interval_seconds)
        self._jobs_provider = jobs_provider
        self._lock = threading.Lock()
        self._active: dict[tuple[str, int], tuple[str, float, Path]] = {}
        self._last_log_bytes: dict[tuple[str, int], int] = {}
        self._totals: Counter[str] = Counter()
        self._finished: Counter[str] = Counter()
        self._last_progress_at = monotonic()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def seed_jobs(self, jobs: Iterable[EvaluationJob]) -> None:
        """Seed per-kind totals and already-terminal counts from persisted DAG jobs."""
        totals, finished = _summarize_jobs(jobs)
        with self._lock:
            self._totals = totals
            self._finished = finished
            self._last_progress_at = monotonic()

    def mark_started(
        self,
        job_id: str,
        kind: str,
        worker_log: Path,
        *,
        attempt: int = 0,
    ) -> None:
        """Record an in-flight worker attempt and baseline any pre-existing worker log size."""
        key = (job_id, attempt)
        try:
            initial_size = worker_log.stat().st_size
        except OSError:
            initial_size = 0
        with self._lock:
            self._active[key] = (kind, monotonic(), worker_log)
            self._last_log_bytes[key] = initial_size

    def mark_finished(
        self,
        job_id: str,
        kind: str,
        *,
        completed: bool,
        attempt: int = 0,
    ) -> None:
        """Remove an in-flight worker attempt and advance fallback counters on completion."""
        key = (job_id, attempt)
        with self._lock:
            self._active.pop(key, None)
            self._last_log_bytes.pop(key, None)
            if completed:
                self._finished[kind] += 1
                self._last_progress_at = monotonic()

    def start(self) -> None:
        """Start the background heartbeat thread when ``interval_seconds > 0``."""
        if self._interval <= 0:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._last_progress_at = monotonic()
            thread = threading.Thread(
                target=self._loop,
                name=f"{self._run_id}:progress-heartbeat",
                daemon=True,
            )
            self._thread = thread
        thread.start()

    def stop(self) -> None:
        """Signal the heartbeat thread to exit and wait briefly for cleanup."""
        self._stop.set()
        with self._lock:
            thread = self._thread
            self._thread = None
        if thread is not None:
            thread.join(timeout=2.0)

    def _read_counts(self) -> tuple[int, int, int, int]:
        if self._jobs_provider is not None:
            try:
                totals, finished = _summarize_jobs(self._jobs_provider())
                return (
                    finished["history_build"],
                    totals["history_build"],
                    finished["query_eval"],
                    totals["query_eval"],
                )
            except Exception:  # noqa: BLE001
                logger.debug("Falling back to cached heartbeat counts", exc_info=True)
        with self._lock:
            return (
                self._finished["history_build"],
                self._totals["history_build"],
                self._finished["query_eval"],
                self._totals["query_eval"],
            )

    def emit_once(self) -> bool:
        """Emit one heartbeat log line if at least one job is active; return True if logged."""
        now = monotonic()
        with self._lock:
            if not self._active:
                self._last_progress_at = now
                return False
            active_snapshot = dict(self._active)
            prev_snapshot = {key: self._last_log_bytes.get(key, 0) for key in active_snapshot}
            self._last_progress_at = now

        sizes: dict[tuple[str, int], int] = {}
        for key, (_, _, log_path) in active_snapshot.items():
            try:
                sizes[key] = log_path.stat().st_size
            except OSError:
                continue

        delta_bytes = 0
        with self._lock:
            for key, size in sizes.items():
                prev = prev_snapshot.get(key, 0)
                delta_bytes += (size - prev) if size >= prev else size
                if key in self._active:
                    self._last_log_bytes[key] = size

        hb_done, hb_total, qe_done, qe_total = self._read_counts()
        hb_running = sum(1 for kind, _, _ in active_snapshot.values() if kind == "history_build")
        qe_running = sum(1 for kind, _, _ in active_snapshot.values() if kind == "query_eval")
        oldest_seconds = max(0, int(now - min(ts for _, ts, _ in active_snapshot.values())))
        logger.info(
            "progress heartbeat: history_build running=%d finished=%d/%d, "
            "query_eval running=%d finished=%d/%d (oldest=%ds, worker_logs=+%s)",
            hb_running,
            hb_done,
            hb_total,
            qe_running,
            qe_done,
            qe_total,
            oldest_seconds,
            format_byte_delta(delta_bytes),
        )
        return True

    def _loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                elapsed = monotonic() - self._last_progress_at
            remaining = self._interval - elapsed
            if remaining > 0:
                if self._stop.wait(min(remaining, _MAX_WAIT_SLICE_SECONDS)):
                    return
                continue
            self.emit_once()


__all__ = [
    "DEFAULT_HEARTBEAT_SECONDS",
    "ProgressHeartbeat",
    "format_byte_delta",
    "resolve_heartbeat_seconds",
]
