"""Structured acceptance checks for perf-profile run artifacts."""

from __future__ import annotations

import csv
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from mem_eval.common.contracts.perf import PerfComparability, PerfPlan
from mem_eval.common.contracts.perf_results import PerfLevelResult, PerfSample
from mem_eval.common.contracts.specs import ArtifactRef
from mem_eval.metrics.perf_ladder import LevelSummaryOptions, summarize_level
from mem_eval.storage.artifact_store import ArtifactStore

_REQUIRED_LEVEL_FIELDS = (
    "kind",
    "level",
    "requests",
    "ok",
    "failed",
    "failed_timeout",
    "stragglers",
    "sample_count",
    "latency",
    "throughput",
    "empty_rate",
    "invalid",
    "wall_s",
    "sla_ms",
)
_LATENCY_TOLERANCE = 1e-3
_STANDARD_LEVELS = (1, 4, 8, 16, 32, 64, 128)
_PHASE_ARTIFACTS = ("warmup", "sequential-add", "sequential-search")


@dataclass(frozen=True)
class PerfVerification:
    """Structured result of verifying one perf run."""

    problems: tuple[str, ...]
    warnings: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.problems

    def text(self) -> str:
        if not self.problems:
            return "PROBLEMS: none"
        return "PROBLEMS:\n" + "\n".join(f"- {item}" for item in self.problems)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "problems": list(self.problems),
            "warnings": list(self.warnings),
        }


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _ref_from_dict(payload: Mapping[str, Any]) -> ArtifactRef:
    return ArtifactRef(
        path=str(payload["path"]),
        sha256=str(payload["sha256"]),
        size=int(payload["size"]),
        media_type=str(payload.get("media_type", "application/octet-stream")),
    )


def _read_jsonl(store: ArtifactStore, ref: ArtifactRef) -> list[dict[str, Any]]:
    store.validate(ref)
    target = store.root.joinpath(*Path(ref.path).parts)
    return [
        json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _find_artifact(
    artifacts: list[Mapping[str, Any]],
    round_label: str,
    name: str,
) -> Mapping[str, Any] | None:
    for item in artifacts:
        if item.get("round_label") == round_label and item.get("name") == name:
            return item
    return None


class _RunVerifier:
    def __init__(self, run_path: Path, root: Path, require_report: bool) -> None:
        self.run_path = run_path
        self.root = root
        self.require_report = require_report
        self.problems: list[str] = []
        self.warnings: list[str] = []
        self.plan: PerfPlan | None = None
        self.summary: Mapping[str, Any] = {}
        self.environment: Mapping[str, Any] = {}
        self.comparability: PerfComparability | None = None
        self.artifacts: list[Mapping[str, Any]] = []
        self.artifact_store: ArtifactStore | None = None
        self.rounds: list[Mapping[str, Any]] = []
        self.total_phase: dict[str, int] = {}

    def run(self) -> PerfVerification:
        if not self._load():
            return self._result()
        self._check_identity()
        self._check_environment()
        self._check_rounds()
        self._check_totals()
        self._check_warnings()
        self._check_report()
        self._check_csv()
        return self._result()

    def _result(self) -> PerfVerification:
        return PerfVerification(tuple(self.problems), tuple(self.warnings))

    def _load(self) -> bool:
        for name in ("plan.json", "environment.json", "summary.json", "summary.csv"):
            if not (self.run_path / name).is_file():
                self.problems.append(f"missing required file: {name}")
        if self.problems:
            return False
        try:
            self.plan = PerfPlan.from_dict(_load_json(self.run_path / "plan.json"))
            self.summary = _load_json(self.run_path / "summary.json")
            self.environment = _load_json(self.run_path / "environment.json")
        except Exception as exc:  # noqa: BLE001
            self.problems.append(f"invalid JSON: {exc}")
            return False
        if not isinstance(self.summary, Mapping) or not isinstance(self.environment, Mapping):
            self.problems.append("summary/environment must be JSON objects")
            return False
        return True

    def _check_identity(self) -> None:
        plan = cast(PerfPlan, self.plan)
        if self.summary.get("run_id") != plan.run_id:
            self.problems.append("summary run_id differs from plan")
        if self.summary.get("system") != plan.system:
            self.problems.append("summary system differs from plan")
        if self.summary.get("measurement_fingerprint") != plan.measurement_fingerprint:
            self.problems.append("summary measurement_fingerprint differs from plan")
        try:
            self.comparability = PerfComparability.from_dict(self.summary["comparability"])
        except Exception as exc:  # noqa: BLE001
            self.problems.append(f"summary comparability invalid: {exc}")
            return
        comp = self.comparability
        if not comp.cache_disabled or not comp.retry_disabled:
            self.problems.append("comparability must declare cache_disabled and retry_disabled")
        if comp.embedding_model == "none":
            return
        declared = (
            comp.embedding_model,
            comp.embedding_dimensions,
            comp.embedding_digest,
        )
        expected = (
            plan.gateway.model,
            plan.gateway.dimensions,
            plan.gateway.digest,
        )
        if declared != expected:
            self.problems.append("comparability embedding differs from plan gateway")

    def _check_environment(self) -> None:
        if "docker_ps" not in self.environment:
            self.problems.append("environment.json missing docker_ps snapshot")
        isolation = self.environment.get("isolation")
        if isinstance(isolation, Mapping):
            self.problems.extend(str(item) for item in isolation.get("problems", []))
        self._check_gateway_health()
        if self.comparability is not None:
            self._check_gateway_stats()

    def _check_gateway_health(self) -> None:
        plan = cast(PerfPlan, self.plan)
        health = self.environment.get("gateway_health")
        if not isinstance(health, Mapping):
            self.problems.append("environment.json missing gateway_health")
            return
        if health.get("ok") is not True:
            self.problems.append("gateway_health is not ok")
        if health.get("model") != plan.gateway.model:
            self.problems.append("gateway_health model differs from plan gateway")
        if health.get("dim") != plan.gateway.dimensions:
            self.problems.append("gateway_health dimensions differ from plan gateway")
        if health.get("digest") != plan.gateway.digest:
            self.problems.append("gateway_health digest differs from plan gateway")

    def _check_gateway_stats(self) -> None:
        comp = self.comparability
        if comp is None:
            return
        start = self.environment.get("gateway_stats_start")
        end = self.environment.get("gateway_stats_end")
        if not isinstance(start, Mapping) or not isinstance(end, Mapping):
            self.problems.append("environment.json missing gateway stats start/end")
            return
        chat_delta = int(end.get("chat_calls", 0)) - int(start.get("chat_calls", 0))
        embed_delta = int(end.get("embed_calls", 0)) - int(start.get("embed_calls", 0))
        if comp.llm_mode == "disabled" and chat_delta != 0:
            self.problems.append("LLM chat calls occurred while llm_mode=disabled")
        if comp.embedding_via_gateway and embed_delta <= 0:
            self.problems.append("SUT declares gateway embedding but gateway saw no embed calls")

    def _check_rounds(self) -> None:
        artifacts = self.summary.get("artifacts")
        if not isinstance(artifacts, list):
            self.problems.append("summary artifacts missing")
            artifacts = []
        self.artifacts = [item for item in artifacts if isinstance(item, Mapping)]
        self.artifact_store = ArtifactStore(self.root / "artifacts")
        round_results = self.summary.get("round_results")
        if isinstance(round_results, list) and round_results:
            self.rounds = [item for item in round_results if isinstance(item, Mapping)]
        else:
            self.rounds = [self.summary]
        for round_summary in self.rounds:
            self._check_round(round_summary)

    def _check_round(self, round_summary: Mapping[str, Any]) -> None:
        self._check_round_levels(round_summary)
        cleanup = round_summary.get("cleanup")
        if not isinstance(cleanup, Mapping):
            self.problems.append("round cleanup evidence missing")
        else:
            self.problems.extend(f"cleanup error: {item}" for item in cleanup.get("errors", []))
            for store_row in cleanup.get("stores", []):
                if store_row.get("count_after") != 0:
                    self.problems.append(
                        f"cleanup left data in {store_row.get('store')}: "
                        f"{store_row.get('count_after')}"
                    )
        if not isinstance(round_summary.get("visibility"), Mapping):
            self.problems.append("visibility probe missing")

    def _check_round_levels(self, round_summary: Mapping[str, Any]) -> None:
        round_label = str(round_summary.get("round_label", ""))
        entries = round_summary.get("concurrency", [])
        if not isinstance(entries, list):
            self.problems.append(f"{round_label}: concurrency must be a list")
            return
        seen: set[tuple[str, int]] = set()
        for raw_entry in entries:
            entry = dict(raw_entry)
            key = self._check_level_entry(entry, round_label, seen)
            if key is None:
                continue
            self._reconcile_level(entry, round_label)
        self._check_declared_levels(round_label, round_summary, seen)
        self.total_phase.update(self._check_phase_artifacts(round_label))

    def _check_level_entry(
        self,
        entry: Mapping[str, Any],
        round_label: str,
        seen: set[tuple[str, int]],
    ) -> tuple[str, int] | None:
        missing = [field for field in _REQUIRED_LEVEL_FIELDS if field not in entry]
        if missing:
            self.problems.append(f"{round_label}: level entry missing fields: {missing}")
            return None
        kind = str(entry["kind"])
        level = int(entry["level"])
        seen.add((kind, level))
        label = f"{round_label} {kind} C={level}"
        if entry["requests"] != entry["ok"] + entry["failed"]:
            self.problems.append(f"{label}: requests != ok + failed")
        if entry["failed_timeout"] > entry["ok"]:
            self.problems.append(f"{label}: failed_timeout > ok")
        if entry["sample_count"] != entry["ok"]:
            self.problems.append(f"{label}: sample_count != ok")
        if not isinstance(entry["invalid"], bool):
            self.problems.append(f"{label}: invalid must be boolean")
        return kind, level

    def _reconcile_level(self, entry: Mapping[str, Any], round_label: str) -> None:
        store = cast(ArtifactStore, self.artifact_store)
        kind = str(entry["kind"])
        level = int(entry["level"])
        label = f"{round_label} {kind} C={level}"
        artifact_meta = _find_artifact(self.artifacts, round_label, f"{kind}-C{level}")
        if artifact_meta is None:
            self.problems.append(f"{label}: raw artifact reference missing")
            return
        try:
            rows = _read_jsonl(
                store,
                _ref_from_dict(artifact_meta["artifact"]),
            )
            samples = [PerfSample.from_dict(row) for row in rows]
            recomputed = summarize_level(
                kind,
                level,
                samples,
                LevelSummaryOptions(
                    wall_s=float(entry["wall_s"]),
                    stragglers=int(entry["stragglers"]),
                    sla_ms=float(entry["sla_ms"]),
                    round_label=round_label,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - verification reports corruption
            self.problems.append(f"{label}: raw artifact invalid: {exc}")
            return
        original = PerfLevelResult.from_dict(entry)
        if recomputed.to_dict() == original.to_dict():
            return
        for field in ("requests", "ok", "failed", "failed_timeout", "sample_count"):
            if int(entry[field]) != getattr(recomputed, field):
                self.problems.append(f"{label}: {field} differs from raw samples")
        for key in ("p50", "p95", "p99"):
            if abs(float(entry["latency"][key]) - float(recomputed.latency[key])) > 1e-6:
                self.problems.append(f"{label}: latency {key} differs from raw samples")
        if abs(float(entry["throughput"]) - recomputed.throughput) > _LATENCY_TOLERANCE:
            self.problems.append(f"{label}: throughput differs from raw samples")

    def _check_declared_levels(
        self,
        round_label: str,
        round_summary: Mapping[str, Any],
        seen: set[tuple[str, int]],
    ) -> None:
        plan = cast(PerfPlan, self.plan)
        observed = {level for _, level in seen}
        stop = round_summary.get("ladder_stop")
        if stop is None:
            declared = set(plan.load.levels)
            if observed != declared:
                self.problems.append(
                    f"{round_label}: levels {sorted(observed)} do not cover declared "
                    f"{sorted(declared)} without a ladder_stop"
                )
        elif int(stop.get("after_level", -1)) not in observed:
            self.problems.append(f"{round_label}: ladder_stop after_level not observed")

    def _check_phase_artifacts(self, round_label: str) -> dict[str, int]:
        plan = cast(PerfPlan, self.plan)
        store = cast(ArtifactStore, self.artifact_store)
        counts: dict[str, int] = {}
        for name in _PHASE_ARTIFACTS:
            meta = _find_artifact(self.artifacts, round_label, name)
            if meta is None:
                self.problems.append(f"{round_label}: phase artifact missing: {name}")
                continue
            try:
                rows = _read_jsonl(store, _ref_from_dict(meta["artifact"]))
            except Exception as exc:  # noqa: BLE001
                self.problems.append(f"{round_label}: phase artifact invalid {name}: {exc}")
                continue
            expected = None
            if name == "sequential-add":
                expected = plan.corpus.turns_count
            elif name == "sequential-search":
                expected = plan.corpus.qa_count
            if expected is not None and len(rows) != expected:
                self.problems.append(f"{round_label}: {name} row count mismatch")
            counts[name] = sum(1 for row in rows if row.get("status") == "ok")
        return counts

    def _check_totals(self) -> None:
        write_block = self.summary.get("write")
        search_block = self.summary.get("search")
        if not isinstance(write_block, Mapping) or not isinstance(search_block, Mapping):
            self.problems.append("write/search summary blocks missing")
            return
        if int(write_block.get("n", -1)) != self.total_phase.get("sequential-add", -1):
            self.problems.append("write.n differs from sequential add raw samples")
        if int(search_block.get("n", -1)) != self.total_phase.get("sequential-search", -1):
            self.problems.append("search.n differs from sequential search raw samples")

    def _check_warnings(self) -> None:
        plan = cast(PerfPlan, self.plan)
        if plan.load.rounds < 2:
            self.warnings.append("单轮数据：<10% 的差异不构成结论")
            if not any("单轮" in str(item) for item in self.summary.get("warnings", [])):
                self.problems.append("single-round warning missing from summary.warnings")
        if plan.load.levels != _STANDARD_LEVELS:
            self.warnings.append("非默认 levels，不得与正式阶梯数据直接对比")
        if plan.load.search_duration_s != 60.0 or plan.load.add_multiplier != 10:
            self.warnings.append("非默认测量参数，不得与正式数据直接对比")

    def _has_invalid(self) -> bool:
        return any(
            entry.get("invalid")
            for round_summary in self.rounds
            for entry in round_summary.get("concurrency", [])
        )

    def _check_report(self) -> None:
        if not self.require_report:
            return
        path = self.run_path / "report.md"
        if not path.is_file():
            self.problems.append("missing required file: report.md")
            return
        report = path.read_text(encoding="utf-8")
        for marker in ("{{", "待填", "TODO", "XXX"):
            if marker in report:
                self.problems.append(f"report contains placeholder marker: {marker}")
        if self._has_invalid() and "作废" not in report:
            self.problems.append("report must mark invalid levels as 作废")

    def _check_csv(self) -> None:
        with (self.run_path / "summary.csv").open(encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))
        if not rows or rows[0][:4] != ["system", "stage", "level", "metric"]:
            self.problems.append("summary.csv header is not system,stage,level,metric,value")
        elif len(rows) < 10:
            self.problems.append("summary.csv has fewer than 10 rows")


def verify_perf_run(
    run_dir: str | Path,
    *,
    perf_root: str | Path | None = None,
    require_report: bool = True,
) -> PerfVerification:
    """Verify one perf run directory; return structured problems and warnings."""
    run_path = Path(run_dir)
    root = (
        Path(perf_root)
        if perf_root is not None
        else run_path.parent.parent
        if run_path.parent.name == "runs"
        else run_path.parent
    )
    return _RunVerifier(run_path, root, require_report).run()


__all__ = ["PerfVerification", "verify_perf_run"]
