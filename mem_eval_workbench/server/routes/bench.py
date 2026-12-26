"""Bench scheduler routes: trigger, live status, history, stop, delete, reports."""

from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from mem_eval_workbench.bench.executor import TARGETS
from mem_eval_workbench.bench.executor_stats import DEFAULT_LEVELS, SLA_MS
from mem_eval_workbench.reporting.theme import sanitize_json_value
from mem_eval_workbench.server.errors import ConflictError
from mem_eval_workbench.server.middleware import bytes_etag
from mem_eval_workbench.server.routes.deps import etag_response, get_workbench, remote_user
from mem_eval_workbench.server.services import bench_trigger, daily_live

router = APIRouter(tags=["bench"])


class BenchRunStartRequest(BaseModel):
    """Payload for triggering one bench concurrency-gradient run."""

    model_config = ConfigDict(extra="forbid")

    run_id: str | None = None
    targets: list[str] | str = Field(default_factory=lambda: list(TARGETS))
    levels: list[int] | str = Field(default_factory=lambda: list(DEFAULT_LEVELS))
    search_seconds: float = 60.0
    add_multiplier: int = 10
    sla_ms: float = SLA_MS
    warmup_turns: int = 2
    top_k: int = 10
    rounds: int = 1
    arm: dict[str, str] | None = None
    arm_rerank: Literal["rerank_off", "rerank_on"] | None = None
    arm_async: Literal["sync_add", "async_add"] | None = None
    arm_user: Literal["same_user", "per_worker_user"] | None = None


def _json_etag_response(request: Request, payload: Any) -> Response:
    raw = json.dumps(sanitize_json_value(payload), ensure_ascii=False, allow_nan=False).encode(
        "utf-8"
    )
    return etag_response(request, raw, "application/json; charset=utf-8", etag=bytes_etag(raw))


@router.get("/api/bench/defaults")
def get_bench_defaults() -> dict[str, Any]:
    """Return bench trigger parameter defaults and arm choices."""
    return bench_trigger.get_bench_defaults()


@router.get("/api/bench/runs/active")
def get_bench_runs_active() -> dict[str, Any]:
    """Inspect live bench progress (object/level/stage dimensions always present)."""
    return bench_trigger.get_active_bench_run()


@router.get("/api/bench/runs/{run_id}/summary")
def get_bench_run_summary(request: Request, run_id: str) -> Response:
    """Serve aggregated per-object summaries with caveats/limits and ETag."""
    return _json_etag_response(request, bench_trigger.get_bench_summary(run_id))


@router.get("/api/bench/runs/{run_id}/effect")
def get_bench_run_effect(request: Request, run_id: str) -> Response:
    """Serve per-object effect metrics (or effect_unavailable reasons) with ETag."""
    return _json_etag_response(request, bench_trigger.get_bench_effect(run_id))


@router.post("/api/bench/runs/{run_id}/stop")
def post_bench_run_stop(run_id: str) -> dict[str, Any]:
    """Stop the active bench run and return the restored stopped state."""
    return bench_trigger.stop_bench_run(run_id)


@router.delete("/api/bench/runs/{run_id}")
def delete_bench_run(run_id: str) -> dict[str, Any]:
    """Delete a completed bench run directory (validated run_id only)."""
    return bench_trigger.delete_bench_run(run_id)


@router.get("/api/bench/runs/{run_id}")
def get_bench_run_detail(run_id: str) -> dict[str, Any]:
    """Inspect one bench run's persisted state (reads only, no recovery)."""
    return bench_trigger.get_bench_run(run_id)


@router.delete("/api/bench/runs/{run_id:path}")
def delete_bench_run_path_segment(run_id: str) -> dict[str, Any]:
    """Reject slash/path-like run_id segments (``../..``, ``.``, ``..``) with 400."""
    return bench_trigger.delete_bench_run(run_id)


@router.get("/api/bench/runs")
def get_bench_runs(request: Request) -> Response:
    """List all bench runs newest-first with ETag."""
    return _json_etag_response(request, bench_trigger.list_bench_runs())


@router.post("/api/bench/runs", status_code=status.HTTP_202_ACCEPTED)
def post_bench_runs(request: Request, body: BenchRunStartRequest | None = None) -> dict[str, Any]:
    """Trigger a bench run asynchronously (HTTP 202)."""
    wb = get_workbench(request)
    if daily_live.get_daily_run_status(wb.daily_reports).get("active"):
        raise ConflictError("daily 评测正在运行，与 bench 互斥")
    payload = body.model_dump() if body is not None else {}
    return bench_trigger.start_bench_run(payload, triggered_by=remote_user(request) or "console")
