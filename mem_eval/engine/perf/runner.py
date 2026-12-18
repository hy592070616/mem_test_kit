"""Perf-profile runner: preflight, warmup, sequential phases, ladder, persistence."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.contracts.perf import (
    PERF_PROTOCOL,
    PerfComparability,
    PerfPlan,
)
from mem_eval.common.contracts.perf_results import PerfLadderStop, PerfLevelResult
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.engine.perf.executor import (
    AddLevelSpec,
    SearchLevelSpec,
    VisibilitySpec,
    current_rss_mb,
    run_add_level,
    run_search_level,
    run_visibility_probe,
)
from mem_eval.engine.perf.identity import PerfRunIdentity, build_perf_run_identity
from mem_eval.engine.perf.runner_support import (
    PerfPreflightError,
    PerfRunContext,
    PerfRunError,
    artifact_dict,
    cleanup_round,
    evaluate_valve,
    iso_now,
    jsonl_bytes,
    knee_bundle,
    series_rows,
    timed_add,
    timed_search,
)
from mem_eval.engine.perf.summary import (
    merge_round_levels,
    summarize_sequential,
    write_summary_csv,
)
from mem_eval.metrics.perf_ladder import update_consecutive_failures
from mem_eval.storage.perf_store import (
    PerfLevelRecord,
    PerfRunRegistration,
    PerfSamplesReference,
)
from mem_eval.sut.perf_protocol import PerfSUT


class _PerfRunner:
    def __init__(self, plan: PerfPlan, sut: PerfSUT, context: PerfRunContext) -> None:
        self.plan = plan
        self.sut = sut
        self.context = context
        self.run_dir = Path(context.perf_root) / "runs" / plan.run_id
        self.identity: PerfRunIdentity | None = None
        self.comparability: PerfComparability | None = None
        self.warnings: list[str] = []
        self.artifacts: list[dict[str, Any]] = []
        self.all_write_rows: list[dict[str, Any]] = []
        self.all_search_rows: list[dict[str, Any]] = []
        self.registered = False
        self._turn_dicts = [turn.to_dict() for turn in plan.corpus.turns]
        self._questions = tuple(item.question for item in plan.corpus.qa)

    def run(self) -> dict[str, Any]:
        self._prepare()
        try:
            summary = self._execute()
            self._persist_summary(summary)
            return summary
        except BaseException:
            self._mark_failed()
            raise

    def _prepare(self) -> None:
        if self.context.store.get_run(self.plan.run_id) is not None:
            raise PerfRunError(f"perf run already exists: {self.plan.run_id}")
        if self.run_dir.exists() and any(self.run_dir.iterdir()):
            raise PerfRunError(f"perf run directory already exists: {self.run_dir}")
        identity = self.sut.describe()
        if not isinstance(identity, Mapping) or identity.get("protocol") != PERF_PROTOCOL:
            raise PerfPreflightError("SUT describe() did not return the expected protocol")
        raw_comparability = identity.get("comparability")
        if not isinstance(raw_comparability, Mapping):
            raise PerfPreflightError("SUT describe() must include comparability")
        comparability = PerfComparability.from_dict(raw_comparability)
        self._preflight(comparability)
        self.comparability = comparability
        self.identity = build_perf_run_identity(
            self.plan,
            comparability,
            self.context.environment,
        )
        self.run_dir.mkdir(parents=True, exist_ok=True)
        plan_payload = self.plan.to_dict()
        atomic_write_json(self.run_dir / "plan.json", plan_payload)
        registration = PerfRunRegistration(
            run_id=self.plan.run_id,
            system=self.plan.system,
            sut_kind=self.plan.sut.kind,
            method_fingerprint=self.identity.method_fingerprint,
            deployment_fingerprint=self.identity.deployment_fingerprint,
            measurement_fingerprint=self.identity.measurement_fingerprint,
            plan_path=f"runs/{self.plan.run_id}/plan.json",
            plan_sha256=canonical_sha256(plan_payload),
        )
        try:
            self.context.store.register_run(registration)
        except Exception as exc:  # noqa: BLE001 - duplicate or SQLite conflict
            raise PerfRunError(f"cannot register perf run: {exc}") from exc
        self.registered = True

    def _preflight(self, comparability: PerfComparability) -> None:
        if not comparability.cache_disabled:
            raise PerfPreflightError("SUT must declare cache_disabled=true for perf runs")
        if not comparability.retry_disabled:
            raise PerfPreflightError("SUT must declare retry_disabled=true for perf runs")
        gateway = self.plan.gateway
        if not gateway.chat_stub or not gateway.cache_disabled or not gateway.retry_disabled:
            raise PerfPreflightError(
                "perf gateway profile must be cache-free, retry-free, and chat-stub"
            )
        if comparability.llm_mode == "stub":
            self.warnings.append("LLM path uses the local deterministic stub, not a real model")
        if comparability.embedding_model == "none":
            self.warnings.append(
                "embedding_model=none: this SUT does not use the shared gateway embedding"
            )
        else:
            expected = (
                comparability.embedding_model,
                comparability.embedding_dimensions,
                comparability.embedding_digest,
            )
            actual = (gateway.model, gateway.dimensions, gateway.digest)
            if expected != actual:
                raise PerfPreflightError(
                    "SUT embedding declaration differs from the shared gateway profile: "
                    f"{expected} vs {actual}"
                )
        if self.plan.load.levels != (1, 4, 8, 16, 32, 64, 128):
            self.warnings.append("non-default load profile: levels differ from the standard ladder")
        if self.plan.load.search_duration_s != 60.0:
            self.warnings.append("non-default load profile: search_duration_s != 60s")
        if self.plan.load.add_multiplier != 10:
            self.warnings.append("non-default load profile: add_multiplier != 10")

    def _reset_store(self, store: str, round_label: str) -> dict[str, Any]:
        result = self.sut.reset(store)
        if not isinstance(result, Mapping):
            raise PerfRunError(f"reset({store!r}) must return counts")
        before = int(result.get("count_before", -1))
        after = int(result.get("count_after", -1))
        evidence = {
            "round_label": round_label,
            "store": store,
            "count_before": before,
            "count_after": after,
        }
        if before < 0 or after < 0:
            raise PerfRunError(f"reset({store!r}) returned invalid counts: {result}")
        if after != 0:
            raise PerfRunError(f"reset({store!r}) left {after} entries")
        return evidence

    def _record_phase_artifact(
        self,
        round_label: str,
        name: str,
        rows: Sequence[Mapping[str, Any]],
    ) -> None:
        relative = f"perf/{self.plan.run_id}/{round_label}/{name}.jsonl"
        ref = self.context.artifacts.put_bytes(
            relative,
            jsonl_bytes(rows),
            media_type="application/x-ndjson",
        )
        self.artifacts.append(
            {
                "round_label": round_label,
                "name": name,
                "kind": "phase",
                "level": None,
                "sample_count": len(rows),
                "artifact": artifact_dict(ref),
            }
        )

    def _record_level(self, round_label: str, result: PerfLevelResult, samples: Any) -> None:
        relative = f"perf/{self.plan.run_id}/{round_label}/{result.kind}-C{result.level}.jsonl"
        ref = self.context.artifacts.put_bytes(
            relative,
            jsonl_bytes([sample.to_dict() for sample in samples]),
            media_type="application/x-ndjson",
        )
        self.artifacts.append(
            {
                "round_label": round_label,
                "name": f"{result.kind}-C{result.level}",
                "kind": result.kind,
                "level": result.level,
                "sample_count": len(samples),
                "artifact": artifact_dict(ref),
            }
        )
        self.context.store.add_samples_ref(
            PerfSamplesReference(
                run_id=self.plan.run_id,
                round_label=round_label,
                kind=result.kind,
                level=result.level,
                path=ref.path,
                sha256=ref.sha256,
                size=ref.size,
                sample_count=len(samples),
            )
        )
        self.context.store.upsert_level(
            PerfLevelRecord(
                self.plan.run_id,
                round_label,
                result.kind,
                result.level,
                result.to_dict(),
            )
        )

    def _run_warmup(self, round_label: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        turns = self.plan.corpus.turns
        probe = run_visibility_probe(
            self.sut,
            "warmup",
            self._turn_dicts[0],
            VisibilitySpec(
                timeout_s=self.plan.load.visibility_timeout_s,
                top_k=self.plan.load.top_k,
            ),
        )
        rows: list[dict[str, Any]] = [{"kind": "visibility", **probe}]
        for index in range(self.plan.load.warmup_turns):
            turn = self._turn_dicts[index % len(turns)]
            started = time.perf_counter_ns()
            try:
                self.sut.add("warmup", turn)
                status = "ok"
                error = ""
            except Exception as exc:  # noqa: BLE001 - warmup must not abort the run
                status = "failed"
                error = f"{type(exc).__name__}: {exc}"
            rows.append(
                {
                    "kind": "warmup_add",
                    "dia_id": turn["dia_id"],
                    "status": status,
                    "ms": round((time.perf_counter_ns() - started) / 1_000_000.0, 4),
                    "error": error,
                }
            )
        self._record_phase_artifact(round_label, "warmup", rows)
        self._reset_store("warmup", round_label)
        return probe, rows

    def _run_sequential(
        self,
        round_label: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        write_rows = [timed_add(self.sut, "corpus", turn) for turn in self._turn_dicts]
        self._record_phase_artifact(round_label, "sequential-add", write_rows)
        search_rows: list[dict[str, Any]] = []
        for item in self.plan.corpus.qa:
            row = timed_search(self.sut, "corpus", item.question, self.plan.load.top_k)
            row["qa_idx"] = item.qa_idx
            search_rows.append(row)
        self._record_phase_artifact(round_label, "sequential-search", search_rows)
        return write_rows, search_rows

    def _run_ladder(
        self,
        round_label: str,
        resets: list[dict[str, Any]],
    ) -> dict[str, Any]:
        levels: list[PerfLevelResult] = []
        rss_samples: list[dict[str, Any]] = []
        rss_peak = 0.0
        stop_payload: dict[str, Any] | None = None
        consecutive = {"search": 0, "add": 0}
        for level in self.plan.load.levels:
            search_result, search_samples = run_search_level(
                self.sut,
                "corpus",
                SearchLevelSpec(
                    level=level,
                    questions=self._questions,
                    seconds=self.plan.load.search_duration_s,
                    top_k=self.plan.load.top_k,
                    sla_ms=self.plan.load.sla_ms,
                    join_grace_s=self.plan.load.join_grace_s,
                    round_label=round_label,
                ),
            )
            self._record_level(round_label, search_result, search_samples)
            levels.append(search_result)
            consecutive["search"] = update_consecutive_failures(
                consecutive["search"],
                search_result,
                threshold=self.plan.load.valve_fail_ratio,
            )
            resets.append(self._reset_store("add", round_label))
            add_result, add_samples = run_add_level(
                self.sut,
                "add",
                AddLevelSpec(
                    level=level,
                    turns=tuple(self._turn_dicts),
                    add_multiplier=self.plan.load.add_multiplier,
                    sla_ms=self.plan.load.sla_ms,
                    join_grace_s=self.plan.load.join_grace_s,
                    round_label=round_label,
                ),
            )
            self._record_level(round_label, add_result, add_samples)
            levels.append(add_result)
            consecutive["add"] = update_consecutive_failures(
                consecutive["add"],
                add_result,
                threshold=self.plan.load.valve_fail_ratio,
            )
            rss = current_rss_mb()
            rss_peak = max(rss_peak, rss)
            rss_samples.append(
                {
                    "round_label": round_label,
                    "level": level,
                    "rss_mb": round(rss, 3),
                }
            )
            reason = evaluate_valve(
                self.plan.load,
                rss,
                consecutive,
                search_result,
                add_result,
            )
            if reason is not None:
                stop_payload = PerfLadderStop(
                    after_level=level,
                    reason=reason,
                    rss_mb=round(rss, 3),
                    kind="ladder_stop",
                    consecutive_fail_levels=dict(consecutive),
                ).to_dict()
                break
        return {
            "levels": levels,
            "ladder_stop": stop_payload,
            "rss_samples": rss_samples,
            "rss_peak": rss_peak,
        }

    def _run_round(self, round_index: int) -> tuple[dict[str, Any], list[PerfLevelResult]]:
        round_label = f"r{round_index}"
        resets = [
            self._reset_store("corpus", round_label),
            self._reset_store("add", round_label),
            self._reset_store("warmup", round_label),
        ]
        visibility, _warmup_rows = self._run_warmup(round_label)
        write_rows, search_rows = self._run_sequential(round_label)
        ladder = self._run_ladder(round_label, resets)
        cleanup = cleanup_round(self.sut, round_label)
        self.all_write_rows.extend(write_rows)
        self.all_search_rows.extend(search_rows)
        levels = ladder["levels"]
        write_block = summarize_sequential(write_rows, "write")
        search_block = summarize_sequential(search_rows, "search")
        round_summary = {
            "round_label": round_label,
            "visibility": visibility,
            "write": write_block,
            "search": search_block,
            "concurrency": [entry.to_dict() for entry in levels],
            "overview": {
                "series": {
                    "search": series_rows(levels, "search"),
                    "add": series_rows(levels, "add"),
                },
                "knee": knee_bundle(levels),
            },
            "ladder_stop": ladder["ladder_stop"],
            "rss": {
                "peak_mb": round(ladder["rss_peak"], 3),
                "samples": ladder["rss_samples"],
            },
            "resets": resets,
            "cleanup": cleanup,
        }
        return round_summary, levels

    def _execute(self) -> dict[str, Any]:
        if self.identity is None or self.comparability is None:
            raise PerfRunError("runner is not prepared")
        round_results: list[dict[str, Any]] = []
        round_levels: list[list[PerfLevelResult]] = []
        completed = 0
        stop_payload: dict[str, Any] | None = None
        all_resets: list[dict[str, Any]] = []
        last_cleanup: dict[str, Any] = {"stores": [], "errors": []}
        all_rss_samples: list[dict[str, Any]] = []
        rss_peak = 0.0
        visibility = None
        for round_index in range(1, self.plan.load.rounds + 1):
            round_summary, levels = self._run_round(round_index)
            round_results.append(round_summary)
            round_levels.append(levels)
            completed = round_index
            all_resets.extend(round_summary["resets"])
            last_cleanup = round_summary["cleanup"]
            all_rss_samples.extend(round_summary["rss"]["samples"])
            rss_peak = max(rss_peak, float(round_summary["rss"]["peak_mb"]))
            if visibility is None:
                visibility = round_summary["visibility"]
            if round_summary["ladder_stop"] is not None:
                stop_payload = round_summary["ladder_stop"]
                break
        merged = (
            sorted(round_levels[0], key=lambda entry: (entry.kind, entry.level))
            if len(round_levels) == 1
            else merge_round_levels(round_levels)
        )
        write_block = summarize_sequential(self.all_write_rows, "write")
        search_block = summarize_sequential(self.all_search_rows, "search")
        overview = {
            "series": {
                "search": series_rows(merged, "search"),
                "add": series_rows(merged, "add"),
            },
            "knee": knee_bundle(merged),
        }
        warnings = list(self.warnings)
        if self.plan.load.rounds < 2 or completed < 2:
            warnings.append("单轮数据：<10% 的差异不构成结论")
        for entry in merged:
            if entry.invalid:
                warnings.append(
                    f"{entry.kind} C={entry.level} invalid: {', '.join(entry.invalid_reasons)}"
                )
        return {
            "schema_version": 1,
            "run_id": self.plan.run_id,
            "system": self.plan.system,
            "label": self.plan.label,
            "plan_version": self.plan.plan_version,
            "method_fingerprint": self.identity.method_fingerprint,
            "deployment_fingerprint": self.identity.deployment_fingerprint,
            "measurement_fingerprint": self.identity.measurement_fingerprint,
            "comparability": self.comparability.to_dict(),
            "gateway": self.plan.gateway.to_dict(),
            "corpus": {
                "conv_id": self.plan.corpus.conv_id,
                "sample_id": self.plan.corpus.sample_id,
                "turns": self.plan.corpus.turns_count,
                "qa": self.plan.corpus.qa_count,
                "dataset_sha256": self.plan.corpus.dataset_sha256,
                "selection_sha256": self.plan.corpus.selection_sha256,
            },
            "load": self.plan.load.to_dict(),
            "rounds": self.plan.load.rounds,
            "rounds_completed": completed,
            "visibility": visibility,
            "write": write_block,
            "search": search_block,
            "concurrency": [entry.to_dict() for entry in merged],
            "overview": overview,
            "ladder_stop": stop_payload,
            "resets": all_resets,
            "cleanup": last_cleanup,
            "rss": {"peak_mb": round(rss_peak, 3), "samples": all_rss_samples},
            "artifacts": self.artifacts,
            "round_results": round_results,
            "warnings": warnings,
        }

    def _persist_summary(self, summary: Mapping[str, Any]) -> None:
        if self.identity is None:
            raise PerfRunError("runner is not prepared")
        atomic_write_json(self.run_dir / "summary.json", dict(summary))
        write_summary_csv(summary, self.run_dir / "summary.csv")
        environment = dict(self.context.environment)
        environment.update(
            {
                "run_id": self.plan.run_id,
                "system": self.plan.system,
                "runner_finished_at": iso_now(),
            }
        )
        atomic_write_json(self.run_dir / "environment.json", environment)
        self.context.store.finish_run(
            self.plan.run_id,
            "completed",
            summary_path=f"runs/{self.plan.run_id}/summary.json",
            summary_sha256=canonical_sha256(dict(summary)),
        )

    def _mark_failed(self) -> None:
        if not self.registered:
            return
        try:
            self.context.store.finish_run(self.plan.run_id, "failed")
        except Exception:  # noqa: BLE001 - never hide the original failure
            return


def run_perf(plan: PerfPlan, sut: PerfSUT, context: PerfRunContext) -> dict[str, Any]:
    """Execute one perf-profile run and return its summary."""
    return _PerfRunner(plan, sut, context).run()


__all__ = [
    "PerfPreflightError",
    "PerfRunContext",
    "PerfRunError",
    "run_perf",
]
