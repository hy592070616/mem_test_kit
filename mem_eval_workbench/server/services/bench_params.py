"""Bench parameter validation, normalization, and defaults (pure helpers)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mem_eval_workbench.bench.env_defaults import configured_gateway_url
from mem_eval_workbench.bench.executor import RUN_ID_RE, TARGETS
from mem_eval_workbench.bench.executor_stats import (
    DEFAULT_BUDGET_S,
    DEFAULT_LEVELS,
    DEFAULT_VISIBILITY_CAP_S,
    SLA_MS,
)
from mem_eval_workbench.server.errors import InvalidPathError

ARM_CHOICES: dict[str, list[str]] = {
    "rerank": ["rerank_off", "rerank_on"],
    "async": ["sync_add", "async_add"],
    "user": ["same_user", "per_worker_user"],
}
DEFAULT_ARM = {"rerank": "rerank_off", "async": "sync_add", "user": "same_user"}
DEFAULT_GATEWAY_URL = configured_gateway_url()
DEFAULT_BACKEND_START_TIMEOUT = 600.0


def validate_run_id(run_id: Any) -> str:
    """Validate ``run_id`` against the path-safe pattern (all-dot strings rejected)."""
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise InvalidPathError(
            f"无效的 run_id: {run_id!r}（须匹配 ^(?!\\.+$)[A-Za-z0-9._-]{{1,64}}$）"
        )
    return run_id


def _as_list(value: Any, field: str) -> list[str]:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    raise ValueError(f"{field} 必须是列表或逗号分隔字符串")


def _parse_levels(raw: Any) -> list[int]:
    if isinstance(raw, str):
        raw = [part for part in raw.split(",") if part.strip()]
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError("levels 必须是非空正整数列表")
    levels: list[int] = []
    for item in raw:
        try:
            value = int(item)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"levels 含非法值: {item!r}") from exc
        if value < 1:
            raise ValueError("levels 必须全部为正整数")
        levels.append(value)
    return levels


def _int_param(payload: Mapping[str, Any], key: str, default: int, *, minimum: int = 0) -> int:
    raw = payload.get(key, default)
    if raw is None:
        raw = default
    if isinstance(raw, bool) or (isinstance(raw, float) and not raw.is_integer()):
        raise ValueError(f"{key} 必须是整数")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} 必须是整数") from exc
    if value < minimum:
        raise ValueError(f"{key} 不能小于 {minimum}")
    return value


def _float_param(payload: Mapping[str, Any], key: str, default: float) -> float:
    raw = payload.get(key, default)
    if raw is None:
        raw = default
    if isinstance(raw, bool):
        raise ValueError(f"{key} 必须是数字")
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} 必须是数字") from exc
    if not value > 0:
        raise ValueError(f"{key} 必须大于 0")
    return value


def _resolve_arm(payload: Mapping[str, Any]) -> dict[str, str]:
    nested = payload.get("arm")
    nested_map = nested if isinstance(nested, Mapping) else {}
    arm: dict[str, str] = {}
    for key, field in (("rerank", "arm_rerank"), ("async", "arm_async"), ("user", "arm_user")):
        value = payload.get(field)
        if value in (None, ""):
            value = nested_map.get(key)
        if value in (None, ""):
            value = DEFAULT_ARM[key]
        text = str(value)
        if text not in ARM_CHOICES[key]:
            raise ValueError(f"arm.{key} 仅允许: {', '.join(ARM_CHOICES[key])}")
        arm[key] = text
    return arm


def normalize_params(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate trigger payload and return executor-shaped parameters."""
    if not isinstance(payload, Mapping):
        raise ValueError("请求体必须是对象")
    targets = _as_list(payload.get("targets", list(TARGETS)), "targets")
    unknown = [item for item in targets if item not in TARGETS]
    if unknown or not targets:
        raise ValueError(f"targets 仅支持 {', '.join(TARGETS)} 的子集（非法: {unknown or '空'}）")
    arm = _resolve_arm(payload)
    return {
        "targets": targets,
        "levels": _parse_levels(payload.get("levels", list(DEFAULT_LEVELS))),
        "search_seconds": _float_param(payload, "search_seconds", 60.0),
        "add_multiplier": _int_param(payload, "add_multiplier", 10, minimum=1),
        "sla_ms": _float_param(payload, "sla_ms", SLA_MS),
        "warmup_turns": _int_param(payload, "warmup_turns", 2, minimum=0),
        "top_k": _int_param(payload, "top_k", 10, minimum=1),
        "rounds": _int_param(payload, "rounds", 1, minimum=1),
        "arm_rerank": arm["rerank"],
        "arm_async": arm["async"],
        "arm_user": arm["user"],
        "visibility_cap_s": DEFAULT_VISIBILITY_CAP_S,
        "budget_seconds": DEFAULT_BUDGET_S,
        "backend_start_timeout": DEFAULT_BACKEND_START_TIMEOUT,
        "gateway_url": configured_gateway_url(),
    }


def params_view(params: Mapping[str, Any]) -> dict[str, Any]:
    """Subset persisted in ``run-state.json`` for UI display."""
    keys = (
        "levels",
        "search_seconds",
        "add_multiplier",
        "sla_ms",
        "warmup_turns",
        "top_k",
        "rounds",
        "arm_rerank",
        "arm_async",
        "arm_user",
    )
    return {key: params[key] for key in keys}


def defaults_payload(run_root: Path) -> dict[str, Any]:
    """Configurable parameter defaults and enum choices for the trigger form."""
    return {
        "targets": list(TARGETS),
        "levels": list(DEFAULT_LEVELS),
        "search_seconds": 60.0,
        "add_multiplier": 10,
        "sla_ms": SLA_MS,
        "warmup_turns": 2,
        "top_k": 10,
        "rounds": 1,
        "arm": dict(DEFAULT_ARM),
        "arm_choices": {key: list(values) for key, values in ARM_CHOICES.items()},
        "run_root": str(run_root),
    }
