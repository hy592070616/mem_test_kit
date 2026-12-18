"""Identity fingerprints for perf-profile runs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from mem_eval.common.contracts.perf import PerfComparability, PerfGatewayProfile, PerfPlan
from mem_eval.common.contracts.serialization import canonical_sha256

_DEPLOYMENT_ENV_KEYS = ("platform", "machine", "cpu_count", "mem_total_mb")


@dataclass(frozen=True)
class PerfRunIdentity:
    """Perf run identity combining method, deployment, and measurement fingerprints."""

    run_id: str
    method_fingerprint: str
    deployment_fingerprint: str
    measurement_fingerprint: str

    def to_dict(self) -> dict[str, str]:
        return {
            "run_id": self.run_id,
            "method_fingerprint": self.method_fingerprint,
            "deployment_fingerprint": self.deployment_fingerprint,
            "measurement_fingerprint": self.measurement_fingerprint,
        }


def perf_method_fingerprint(plan: PerfPlan, comparability: PerfComparability) -> str:
    """Hash the method-defining fields; endpoint and runtime policy stay out."""
    return canonical_sha256(
        {
            "schema_version": 1,
            "system": plan.system,
            "sut_kind": plan.sut.kind,
            "comparability": comparability.to_dict(),
        }
    )


def perf_deployment_fingerprint(
    gateway: PerfGatewayProfile,
    environment: Mapping[str, Any],
) -> str:
    """Hash the shared gateway profile and machine-class environment facts."""
    host = {key: environment.get(key) for key in _DEPLOYMENT_ENV_KEYS}
    return canonical_sha256(
        {
            "schema_version": 1,
            "gateway": gateway.fingerprint,
            "host": host,
        }
    )


def build_perf_run_identity(
    plan: PerfPlan,
    comparability: PerfComparability,
    environment: Mapping[str, Any],
) -> PerfRunIdentity:
    """Build all three fingerprints for one perf run."""
    return PerfRunIdentity(
        run_id=plan.run_id,
        method_fingerprint=perf_method_fingerprint(plan, comparability),
        deployment_fingerprint=perf_deployment_fingerprint(plan.gateway, environment),
        measurement_fingerprint=plan.measurement_fingerprint,
    )


__all__ = [
    "PerfRunIdentity",
    "build_perf_run_identity",
    "perf_deployment_fingerprint",
    "perf_method_fingerprint",
]
