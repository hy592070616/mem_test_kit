"""Read-only perf-profile routes (/api/perf/*)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query, Request, Response

from mem_eval.storage.perf_store import PerfRunStore
from mem_eval_workbench.server.middleware import safe_resolve_subpath, safe_resolve_under
from mem_eval_workbench.server.routes.deps import get_workbench

router = APIRouter(tags=["perf"])


def _perf_root(request: Request) -> Path:
    return get_workbench(request).config.resolved_perf_root()


def _store(root: Path) -> PerfRunStore | None:
    database = root / "perf_runstore.sqlite"
    if not database.is_file():
        return None
    return PerfRunStore(database, read_only=True)


@router.get("/api/perf/runs")
def list_perf_runs(
    request: Request,
    system: str = Query(default=""),
    status: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=1000),
) -> dict[str, Any]:
    """List persisted perf runs without mutating any run state."""
    root = _perf_root(request)
    store = _store(root)
    if store is None:
        return {"runs": []}
    runs = store.list_runs(
        system=system.strip() or None,
        status=status.strip() or None,
        limit=limit,
    )
    return {"runs": runs}


@router.get("/api/perf/runs/{run_id}")
def get_perf_run(request: Request, run_id: str) -> dict[str, Any]:
    """Return one run's persisted record, levels, summary, and report availability."""
    root = _perf_root(request)
    store = _store(root)
    if store is None:
        raise FileNotFoundError(f"perf run not found: {run_id}")
    run = store.get_run(run_id)
    if run is None:
        raise FileNotFoundError(f"perf run not found: {run_id}")
    summary = None
    summary_path = str(run.get("summary_path") or "")
    if summary_path:
        path = safe_resolve_subpath(root, summary_path)
        if path.is_file():
            summary = json.loads(path.read_text(encoding="utf-8"))
    report_path = safe_resolve_under(root, "runs", run_id, "report.md")
    return {
        **run,
        "levels": store.list_levels(run_id),
        "samples": store.list_samples_refs(run_id),
        "summary": summary,
        "report_available": report_path.is_file(),
    }


@router.get("/api/perf/runs/{run_id}/report")
def get_perf_report(request: Request, run_id: str) -> Response:
    """Serve the rendered markdown report for one perf run."""
    root = _perf_root(request)
    path = safe_resolve_subpath(root, f"runs/{run_id}/report.md")
    if not path.is_file():
        raise FileNotFoundError(f"perf report not found: {run_id}")
    return Response(
        content=path.read_text(encoding="utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )
