"""Workbench-side orchestration for one perf-profile run."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json, atomic_write_text, file_lock
from mem_eval.common.contracts.perf import PerfPlan
from mem_eval.engine.perf.runner import (
    PerfPreflightError,
    PerfRunContext,
    PerfRunError,
    run_perf,
)
from mem_eval.engine.perf.verify import PerfVerification, verify_perf_run
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.perf_store import PerfRunStore
from mem_eval.sut.perf_http_client import HttpPerfSUT
from mem_eval.sut.perf_protocol import PerfSUT
from mem_eval_workbench.perf.isolation import (
    IsolationConfig,
    capture_docker_ps,
    capture_environment,
    gateway_health_problems,
    isolation_problems,
    run_stop_commands,
)
from mem_eval_workbench.reporting.perf_report import render_perf_run_report


@dataclass(frozen=True)
class PerfRunOutcome:
    """Paths and structured verification produced by ``execute_perf_plan``."""

    run_dir: Path
    summary: Mapping[str, Any]
    verification: PerfVerification
    report_path: Path


def _build_sut(plan: PerfPlan) -> HttpPerfSUT:
    token = os.environ.get(plan.sut.token_env, "").strip() if plan.sut.token_env else ""
    return HttpPerfSUT(
        plan.sut.base_url,
        token=token,
        timeout_s=plan.sut.timeout_s,
        expected_protocol=plan.sut.expected_protocol,
    )


def _end_environment(plan: PerfPlan, run_dir: Path) -> dict[str, Any]:
    environment_path = run_dir / "environment.json"
    payload = json.loads(environment_path.read_text(encoding="utf-8"))
    containers, docker_error = capture_docker_ps()
    payload.update(
        {
            "docker_ps_end": containers,
            "docker_ps_end_error": docker_error,
            "gateway_health_end": _gateway_health(plan.gateway.base_url),
            "gateway_stats_end": _gateway_stats(plan.gateway.base_url),
            "finished_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
        }
    )
    atomic_write_json(environment_path, payload)
    return payload


def _gateway_health(base_url: str) -> dict[str, Any]:
    from mem_eval_workbench.perf.isolation import capture_gateway_health

    return capture_gateway_health(base_url)


def _gateway_stats(base_url: str) -> dict[str, Any]:
    from mem_eval_workbench.perf.isolation import capture_gateway_stats

    return capture_gateway_stats(base_url)


def execute_perf_plan(
    plan: PerfPlan,
    *,
    perf_root: str | Path,
    isolation_config: IsolationConfig,
    sut: PerfSUT | None = None,
) -> PerfRunOutcome:
    """Execute one perf run with locking, isolation checks, report, and verification."""
    root = Path(perf_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock_path = Path(isolation_config.lock_path or str(root / "perf.lock"))
    with file_lock(lock_path):
        stop_results = run_stop_commands(isolation_config)
        if isolation_config.enabled and any(not item["ok"] for item in stop_results):
            failed = [item for item in stop_results if not item["ok"]]
            raise PerfRunError(f"isolation stop command failed: {failed[0]['argv']}")
        environment = capture_environment(plan.gateway.base_url)
        health_problems = gateway_health_problems(
            environment.get("gateway_health", {}),
            plan.gateway,
        )
        if health_problems:
            raise PerfPreflightError("; ".join(health_problems))
        containers = environment.get("docker_ps", [])
        iso_problems = isolation_problems(containers, isolation_config)
        if isolation_config.enabled and environment.get("docker_ps_error"):
            iso_problems.append(f"docker snapshot unavailable: {environment['docker_ps_error']}")
        environment["isolation"] = {
            "enabled": isolation_config.enabled,
            "verified": not iso_problems,
            "allowed_container_patterns": list(isolation_config.allowed_container_patterns),
            "stop_commands": stop_results,
            "lock_path": str(lock_path),
            "problems": iso_problems,
        }
        if iso_problems:
            raise PerfRunError("; ".join(iso_problems))
        owned_sut = sut is None
        backend = _build_sut(plan) if sut is None else sut
        try:
            context = PerfRunContext(
                perf_root=root,
                store=PerfRunStore(root / "perf_runstore.sqlite"),
                artifacts=ArtifactStore(root / "artifacts"),
                environment=environment,
            )
            summary = run_perf(plan, backend, context)
            run_dir = root / "runs" / plan.run_id
            environment_payload = _end_environment(plan, run_dir)
            report_path = run_dir / "report.md"
            report = render_perf_run_report(
                summary,
                plan.to_dict(),
                environment_payload,
            )
            atomic_write_text(report_path, report)
            verification = verify_perf_run(
                run_dir,
                perf_root=root,
                require_report=True,
            )
            return PerfRunOutcome(
                run_dir=run_dir,
                summary=summary,
                verification=verification,
                report_path=report_path,
            )
        finally:
            if owned_sut:
                backend.close()


__all__ = ["PerfRunOutcome", "execute_perf_plan"]
