"""Load ``PerfPlan`` documents from JSON or YAML files."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from mem_eval.common.contracts.perf import PerfPlan
from mem_eval.common.contracts.serialization import ContractError

_SAFE_SYSTEM = re.compile(r"[^A-Za-z0-9._-]+")


def _read_payload(path: Path) -> Mapping[str, Any]:
    suffix = path.suffix.lower()
    text = path.read_text(encoding="utf-8")
    raw = yaml.safe_load(text) if suffix in {".yml", ".yaml"} else json.loads(text)
    if not isinstance(raw, Mapping):
        raise ValueError("perf plan file must contain a mapping")
    return raw


def _generated_run_id(system: str) -> str:
    cleaned = _SAFE_SYSTEM.sub("-", system).strip("-") or "sut"
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"perf-{cleaned[:48]}-{stamp}"


def load_perf_plan(path: str | Path, *, run_id: str | None = None) -> PerfPlan:
    """Parse and validate a perf plan; optionally override its run ID."""
    payload: dict[str, Any] = dict(_read_payload(Path(path)))
    if run_id is not None:
        payload["run_id"] = run_id
    elif not payload.get("run_id"):
        payload["run_id"] = _generated_run_id(str(payload.get("system", "sut")))
    try:
        return PerfPlan.from_dict(payload)
    except (KeyError, TypeError, ValueError, ContractError) as exc:
        raise ContractError(f"invalid perf plan {path}: {exc}") from exc


__all__ = ["load_perf_plan"]
