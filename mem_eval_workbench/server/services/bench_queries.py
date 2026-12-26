"""Read-only bench queries: active status, history list, detail, summary, effect."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval_workbench.server.errors import NotFoundError
from mem_eval_workbench.server.services import bench_runtime as runtime
from mem_eval_workbench.server.services.bench_params import DEFAULT_ARM, validate_run_id

LOG_TAIL_BYTES = 4000


def _elapsed_seconds(state: Mapping[str, Any], *, active: bool) -> int | None:
    if not active:
        return None
    try:
        started = datetime.fromisoformat(str(state.get("started_at") or ""))
    except ValueError:
        return None
    return max(0, int(time.time() - started.timestamp()))


def _log_tail(run_dir: Path) -> str:
    path = Path(run_dir) / "bench-trigger.log"
    try:
        if not path.is_file():
            return ""
        return path.read_bytes()[-LOG_TAIL_BYTES:].decode("utf-8", errors="replace")
    except OSError:
        return ""


def _idle_payload() -> dict[str, Any]:
    return {
        "active": False,
        "can_stop": False,
        "stale": False,
        "run_id": "",
        "status": "idle",
        "phase": "idle",
        "pid": None,
        "pid_start": "",
        "instance_id": "",
        "started_at": "",
        "elapsed_seconds": None,
        "object_index": 0,
        "object_total": 0,
        "level_index": 0,
        "level_total": 0,
        "stage": "idle",
        "current_system": "",
        "targets": [],
        "arm": dict(DEFAULT_ARM),
        "params": {},
        "triggered_by": "",
        "log_tail": "",
        "error": None,
    }


def _progress_fields(state: Mapping[str, Any]) -> dict[str, Any]:
    raw_targets = state.get("targets")
    targets = raw_targets if isinstance(raw_targets, list) else []
    return {
        "object_index": int(state.get("object_index") or 0),
        "object_total": int(state.get("object_total") or len(targets)),
        "level_index": int(state.get("level_index") or 0),
        "level_total": int(state.get("level_total") or 0),
        "stage": str(state.get("stage") or state.get("status") or ""),
        "current_system": str(state.get("current_system") or ""),
    }


def active_payload(root: Path) -> dict[str, Any]:
    """Live status payload including object/level progress dimensions."""
    states = runtime.iter_run_states(Path(root))
    live = [(d, s) for d, s in states if runtime.run_liveness(s)[0]]
    stale = [(d, s) for d, s in states if runtime.run_liveness(s)[1]]
    if not live and not stale:
        return _idle_payload()
    run_dir, state = live[0] if live else stale[0]
    is_live = bool(live)
    status = str(state.get("status") or "")
    payload = _idle_payload()
    payload.update(
        {
            "active": is_live,
            "can_stop": bool(is_live and status in {"starting", "running"}),
            "stale": not is_live,
            "run_id": str(state.get("run_id") or run_dir.name),
            "status": status if is_live else "stale",
            "phase": status if is_live else "stale",
            "pid": state.get("pid") if is_live else None,
            "pid_start": str(state.get("pid_start") or ""),
            "instance_id": str(state.get("instance_id") or ""),
            "started_at": str(state.get("started_at") or ""),
            "elapsed_seconds": _elapsed_seconds(state, active=is_live),
            "targets": list(state.get("targets") or []),
            "arm": dict(state.get("arm") or DEFAULT_ARM),
            "params": dict(state.get("params") or {}),
            "triggered_by": str(state.get("triggered_by") or ""),
            "error": state.get("error"),
            "log_tail": _log_tail(run_dir),
        }
    )
    payload.update(_progress_fields(state))
    return payload


def list_runs(root: Path) -> dict[str, Any]:
    """Run summaries newest-first for the management list endpoint."""
    rows: list[dict[str, Any]] = []
    for run_dir, state in runtime.iter_run_states(Path(root)):
        live, stale = runtime.run_liveness(state)
        rows.append(
            {
                "run_id": str(state.get("run_id") or run_dir.name),
                "status": str(state.get("status") or ""),
                "active": live,
                "stale": stale,
                "started_at": str(state.get("started_at") or ""),
                "finished_at": state.get("finished_at"),
                "elapsed_seconds": _elapsed_seconds(state, active=live),
                "targets": list(state.get("targets") or []),
                "arm": dict(state.get("arm") or DEFAULT_ARM),
                "params": dict(state.get("params") or {}),
                "triggered_by": str(state.get("triggered_by") or ""),
                "exit_code": state.get("exit_code"),
                "error": state.get("error"),
                **_progress_fields(state),
            }
        )
    rows.sort(key=lambda row: str(row.get("started_at") or ""), reverse=True)
    active_run_id = next((str(row["run_id"]) for row in rows if row["active"]), "")
    return {"runs": rows, "count": len(rows), "active_run_id": active_run_id}


def run_detail(root: Path, run_id: str) -> dict[str, Any]:
    """Detail for one run; reads state only (never triggers recovery)."""
    ident = validate_run_id(run_id)
    run_dir = Path(root) / ident
    if not run_dir.is_dir():
        raise NotFoundError(f"bench run 不存在: {ident}")
    state = runtime.read_state(run_dir)
    if not state:
        raise NotFoundError(f"bench run 缺少状态文件: {ident}")
    live, stale = runtime.run_liveness(state)
    status = str(state.get("status") or "")
    return {
        **state,
        "run_id": str(state.get("run_id") or run_dir.name),
        "active": live,
        "stale": stale,
        "can_stop": bool(live and status in {"starting", "running"}),
        "elapsed_seconds": _elapsed_seconds(state, active=live),
        "log_tail": _log_tail(run_dir),
        **_progress_fields(state),
    }


def _read_json_file(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _summary_targets(run_dir: Path, state: Mapping[str, Any], plan: Any) -> list[str]:
    if isinstance(plan, Mapping) and isinstance(plan.get("targets"), list):
        targets = [str(item) for item in plan["targets"]]
        if targets:
            return targets
    raw = state.get("targets")
    if isinstance(raw, list) and raw:
        return [str(item) for item in raw]
    return []


def _read_summary(run_dir: Path, system: str, target_count: int) -> dict[str, Any] | None:
    candidates = [run_dir / system / "summary.json"]
    if target_count == 1:
        candidates.insert(0, run_dir / "summary.json")
    for path in candidates:
        doc = _read_json_file(path)
        if isinstance(doc, dict):
            return doc
    return None


def _merge_items(summaries: Sequence[Mapping[str, Any]], field: str, key: str | None) -> list[Any]:
    merged: list[Any] = []
    seen: set[str] = set()
    for summary in summaries:
        items = summary.get(field)
        if not isinstance(items, list):
            continue
        for item in items:
            if key is not None and isinstance(item, Mapping):
                ident = str(item.get(key))
            else:
                ident = json.dumps(item, ensure_ascii=False, sort_keys=True)
            if ident in seen:
                continue
            seen.add(ident)
            merged.append(dict(item) if isinstance(item, Mapping) else item)
    return merged


def _run_context(root: Path, run_id: str) -> tuple[Path, str, dict[str, Any], Any, list[str]]:
    ident = validate_run_id(run_id)
    run_dir = Path(root) / ident
    if not run_dir.is_dir():
        raise NotFoundError(f"bench run 不存在: {ident}")
    state = runtime.read_state(run_dir)
    plan = _read_json_file(run_dir / "plan.json")
    return run_dir, ident, state, plan, _summary_targets(run_dir, state, plan)


def summary_payload(root: Path, run_id: str) -> dict[str, Any]:
    """Aggregate per-object summary.json documents + merged caveat sections."""
    run_dir, ident, state, plan, targets = _run_context(root, run_id)
    systems: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for system in targets:
        summary = _read_summary(run_dir, system, len(targets))
        if summary is None:
            missing.append(system)
        else:
            systems[system] = summary
    values = list(systems.values())
    return {
        "run_id": ident,
        "status": str(state.get("status") or "unknown"),
        "targets": targets,
        "plan": plan,
        "systems": systems,
        "missing": missing,
        "caveats": _merge_items(values, "caveats", key="code"),
        "concurrency_limits": _merge_items(values, "concurrency_limits", key=None),
    }


def effect_payload(root: Path, run_id: str) -> dict[str, Any]:
    """Per-object effect segments (or explicit effect_unavailable reasons)."""
    run_dir, ident, _state, _plan, targets = _run_context(root, run_id)
    systems: dict[str, Any] = {}
    missing: list[str] = []
    for system in targets:
        summary = _read_summary(run_dir, system, len(targets))
        if summary is None:
            missing.append(system)
            systems[system] = {
                "effect_unavailable": True,
                "reason": "summary.json 尚未生成",
            }
            continue
        effect = summary.get("effect")
        if isinstance(effect, Mapping):
            systems[system] = dict(effect)
        else:
            systems[system] = {
                "effect_unavailable": True,
                "reason": "summary.json 缺少 effect 段",
            }
    return {"run_id": ident, "systems": systems, "missing": missing}
