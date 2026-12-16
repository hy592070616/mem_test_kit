"""Unit tests for canonical launcher progress heartbeat logging."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from mem_eval.engine.launcher.launcher import CanonicalLauncherConfig
from mem_eval.engine.launcher.progress_heartbeat import (
    DEFAULT_HEARTBEAT_SECONDS,
    ProgressHeartbeat,
    format_byte_delta,
    resolve_heartbeat_seconds,
)
from mem_eval.storage.evaluation_jobs import EvaluationJob


def _fake_job(job_id: str, kind: str, status: str) -> EvaluationJob:
    return EvaluationJob(
        job_id=job_id,
        run_id="run-1",
        kind=kind,
        history_id="h1",
        query_id="" if kind == "history_build" else f"q-{job_id}",
        status=status,
        payload_sha256="a" * 64,
        lease_owner="",
        lease_token="",
        lease_epoch=0,
        lease_expires_at="",
        created_at="",
        updated_at="",
    )


def test_resolve_heartbeat_seconds_handles_explicit_env_and_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert resolve_heartbeat_seconds(15.0) == 15.0
    assert resolve_heartbeat_seconds(0.0) == 0.0
    for bad_explicit in (-1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="heartbeat_seconds"):
            resolve_heartbeat_seconds(bad_explicit)

    monkeypatch.delenv("CANONICAL_PROGRESS_HEARTBEAT_SECONDS", raising=False)
    assert resolve_heartbeat_seconds(None) == DEFAULT_HEARTBEAT_SECONDS

    monkeypatch.setenv("CANONICAL_PROGRESS_HEARTBEAT_SECONDS", "30")
    assert resolve_heartbeat_seconds(None) == 30.0

    monkeypatch.setenv("CANONICAL_PROGRESS_HEARTBEAT_SECONDS", "0")
    assert resolve_heartbeat_seconds(None) == 0.0

    for bad in ("-5", "nan", "inf", "not-a-number"):
        monkeypatch.setenv("CANONICAL_PROGRESS_HEARTBEAT_SECONDS", bad)
        assert resolve_heartbeat_seconds(None) == DEFAULT_HEARTBEAT_SECONDS


def test_format_byte_delta_scales_units() -> None:
    assert format_byte_delta(-10) == "0B"
    assert format_byte_delta(0) == "0B"
    assert format_byte_delta(512) == "512B"
    assert format_byte_delta(2048) == "2.0KB"
    assert format_byte_delta(3 * 1024 * 1024) == "3.0MB"


def test_heartbeat_emits_counts_and_incremental_worker_log_delta(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    hb = ProgressHeartbeat(run_id="run-1", interval_seconds=60.0)
    hb.seed_jobs(
        [
            _fake_job("hb1", "history_build", "succeeded"),
            _fake_job("hb2", "history_build", "queued"),
            _fake_job("qe1", "query_eval", "succeeded"),
            _fake_job("qe2", "query_eval", "queued"),
            _fake_job("qe3", "query_eval", "cancelled"),
        ]
    )

    caplog.set_level(logging.INFO, logger="mem_eval.engine.launcher")
    assert hb.emit_once() is False
    assert not caplog.records

    # Pre-existing stale log from a prior attempt is baselined and not billed as new delta.
    worker_log = tmp_path / "worker.log"
    worker_log.write_bytes(b"old" * 4096)
    hb.mark_started("hb2", "history_build", worker_log, attempt=1)
    assert hb.emit_once() is True
    assert "worker_logs=+0B" in caplog.records[0].getMessage()

    # Worker truncates and writes fresh output -> reports exact fresh size.
    worker_log.write_bytes(b"x" * 2048)
    assert hb.emit_once() is True
    second_msg = caplog.records[1].getMessage()
    assert "history_build running=1 finished=1/2" in second_msg
    assert "query_eval running=0 finished=2/3" in second_msg
    assert "worker_logs=+2.0KB" in second_msg

    # No additional writes -> delta drops to +0B so stalled workers are obvious.
    assert hb.emit_once() is True
    assert "worker_logs=+0B" in caplog.records[2].getMessage()

    # Appending more bytes reports only the newly written bytes.
    with worker_log.open("ab") as handle:
        handle.write(b"y" * 512)
    assert hb.emit_once() is True
    assert "worker_logs=+512B" in caplog.records[3].getMessage()

    hb.mark_finished("hb2", "history_build", completed=True, attempt=1)
    assert hb.emit_once() is False


def test_heartbeat_reads_live_jobs_provider_and_isolates_attempts(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    jobs = [
        _fake_job("hb1", "history_build", "failed"),
        _fake_job("hb2", "history_build", "running"),
        _fake_job("qe1", "query_eval", "blocked"),
        _fake_job("qe2", "query_eval", "queued"),
    ]
    hb = ProgressHeartbeat(
        run_id="run-live",
        interval_seconds=60.0,
        jobs_provider=lambda: jobs,
    )
    log_a = tmp_path / "a.log"
    hb.mark_started("hb2", "history_build", log_a, attempt=1)
    hb.mark_started("hb2", "history_build", log_a, attempt=2)
    # Stale attempt finishing must not clear live attempt=2.
    hb.mark_finished("hb2", "history_build", completed=False, attempt=1)
    log_a.write_bytes(b"z" * 1024)

    caplog.set_level(logging.INFO, logger="mem_eval.engine.launcher")
    assert hb.emit_once() is True
    msg = caplog.records[0].getMessage()
    assert "history_build running=1 finished=1/2" in msg
    assert "query_eval running=0 finished=1/2" in msg
    assert "worker_logs=+1.0KB" in msg


def test_heartbeat_background_loop_handles_large_interval_and_double_start(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for bad in (-1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="heartbeat_seconds"):
            ProgressHeartbeat(run_id="run-bad", interval_seconds=bad)

    huge = ProgressHeartbeat(run_id="run-huge", interval_seconds=1e300)
    huge.start()
    huge.start()
    huge.stop()

    hb = ProgressHeartbeat(run_id="run-bg", interval_seconds=0.05)
    hb.seed_jobs([_fake_job("hb1", "history_build", "queued")])
    worker_log = tmp_path / "worker.log"
    hb.mark_started("hb1", "history_build", worker_log, attempt=1)
    worker_log.write_bytes(b"log-line\n")

    caplog.set_level(logging.INFO, logger="mem_eval.engine.launcher")
    hb.start()
    hb.start()
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not caplog.records:
            time.sleep(0.02)
    finally:
        hb.stop()

    assert caplog.records
    msg = caplog.records[0].getMessage()
    assert "progress heartbeat: history_build running=1 finished=0/1" in msg


def test_launcher_config_rejects_negative_or_non_finite_heartbeat(tmp_path: Path) -> None:
    dummy = SimpleNamespace()
    for bad in (-1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="heartbeat_seconds"):
            CanonicalLauncherConfig(
                identity=dummy,  # type: ignore[arg-type]
                run_store=dummy,  # type: ignore[arg-type]
                artifact_store=dummy,  # type: ignore[arg-type]
                experiment_root=tmp_path,
                selections={},
                frozen_manifest_sha256="a" * 64,
                job_worker_command=("python",),
                workers=1,
                lease_seconds=10.0,
                heartbeat_seconds=bad,
            )
