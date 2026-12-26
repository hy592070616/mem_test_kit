"""Unit tests for the todo 19 bench executor (stats, flow, QA failure paths).

All tests drive in-process fakes (FakeSUT / FakeCollector); no backend child
process, no third-party stack, no gateway.
"""

from __future__ import annotations

import ast
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from mem_eval.common.contracts.sut import (
    AddRequest,
    EvidenceItem,
    IngestReceipt,
    ProvenanceStatus,
    SearchRequest,
    SearchResult,
    SUTScope,
)
from mem_eval_workbench.bench import (
    executor,
    executor_cli,
    executor_levels,
    executor_process,
    executor_stats,
    executor_sut,
)


# ---------------------------------------------------------------- fakes
class FakeSUT:
    """In-process MemorySUT double: full visibility, deterministic failures."""

    def __init__(
        self,
        *,
        add_delay_s: float = 0.0,
        search_delay_s: float = 0.0,
        empty_search: bool = False,
        ladder_fail_mod: int = 0,
        arm_mode: str = "sync_add",
    ) -> None:
        self.stores: dict[str, list[tuple[str, str]]] = {}
        self.add_request_ids: list[str] = []
        self.search_calls = 0
        self.add_delay_s = add_delay_s
        self.search_delay_s = search_delay_s
        self.empty_search = empty_search
        self.ladder_fail_mod = ladder_fail_mod
        self.arm_mode = arm_mode
        self._ladder_idx = 0
        self._arm_counter_lock = threading.Lock()
        self._arm_calls = 0

    def create(self, scope: SUTScope) -> dict[str, Any]:
        self.stores.setdefault(scope.store_id, [])
        return {"store_id": scope.store_id}

    def describe(self) -> dict[str, Any]:
        return {"backend": "fake", "version": "fake-1.0"}

    def add(self, request: AddRequest) -> IngestReceipt:
        self.add_request_ids.append(request.request_id)
        is_ladder = request.request_id.split(":")[-1].startswith("add-l")
        if (
            self.ladder_fail_mod
            and is_ladder
            and self._ladder_idx % self.ladder_fail_mod < self.ladder_fail_mod - 1
        ):
            self._ladder_idx += 1
            raise RuntimeError("fake ladder add failure")
        if is_ladder:
            self._ladder_idx += 1
        if self.add_delay_s:
            time.sleep(self.add_delay_s)
        self.stores.setdefault(request.scope.store_id, []).append(
            (request.event.event_id, request.event.content)
        )
        with self._arm_counter_lock:
            self._arm_calls += 1
        return IngestReceipt(
            request_id=request.request_id,
            event_id=request.event.event_id,
            payload_sha256=request.history_payload_sha256,
            accepted=True,
            operation_id=f"fake-op-{self._arm_calls}",
            state="completed",
        )

    def raw_counters(self) -> dict[str, int]:
        with self._arm_counter_lock:
            base = self._arm_calls
        if self.arm_mode == "async_add":
            return {"add": 0, "add_async": base, "add_max_inflight": 1}
        return {"add": base, "add_async": 0, "add_max_inflight": 1}

    def search(self, request: SearchRequest) -> SearchResult:
        self.search_calls += 1
        if self.search_delay_s:
            time.sleep(self.search_delay_s)
        rows = [] if self.empty_search else list(self.stores.get(request.store_id, []))
        items = tuple(
            EvidenceItem(
                native_id=str(idx),
                content=content,
                score=1.0,
                source_event_ids=(dia_id,),
                source_session_ids=(),
                provenance_status=ProvenanceStatus.SUPPORTED,
            )
            for idx, (dia_id, content) in enumerate(rows[: request.top_n])
        )
        returned = len(items)
        return SearchResult(
            requested_top_n=request.top_n,
            returned_count=returned,
            native_returned_count=returned,
            items=items,
            shortfall_reason=None if returned >= request.top_n else "fake has fewer rows",
            degraded=None,
            retrieval_wall_ms=1.0,
            observation_watermark=0,
            mutation_revision=self._arm_calls,
        )

    def delete(self, store_id: str) -> None:
        if store_id not in self.stores:
            raise LookupError(f"unknown store {store_id!r}")
        del self.stores[store_id]


class FakeCollector:
    """Records stage transitions; stands in for ResourceCollector."""

    def __init__(self) -> None:
        self.stages: list[str] = []
        self._lock = threading.Lock()

    def set_stage(self, stage: str) -> None:
        with self._lock:
            self.stages.append(stage)

    def write_raw(self, path: Path) -> int:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps({"t": i}) for i in range(3)) + "\n", encoding="utf-8")
        return 3

    def csv_rows(self, system: str) -> list[tuple[str, str, int, str, float]]:
        return [(system, "warmup", 1, "process.rss_bytes.p95", 1.0)]


class FakeRss:
    peak = 123.0


def fake_corpus(n_turns: int = 6, n_qa: int = 3) -> dict[str, Any]:
    turns = [
        {
            "dia_id": f"D1:{i}",
            "session": "session_1",
            "speaker": "Alice",
            "text": f"turn content {i}",
            "event_time": "2023-05-08T13:56:00+00:00",
        }
        for i in range(1, n_turns + 1)
    ]
    qa = [
        {
            "conv_id": 0,
            "qa_idx": i,
            "category": 1,
            "question": f"question {i}",
            "question_sha256": f"{i:064d}",
            "evidence_dia_ids": [f"D1:{i + 1}"],
        }
        for i in range(n_qa)
    ]
    return {
        "source": "fake",
        "dataset_sha256": "0" * 64,
        "conv_id": 0,
        "sample_id": "fake",
        "selection_sha256": "0" * 64,
        "turns": turns,
        "qa": qa,
    }


def make_params(**overrides: Any) -> executor.BenchParams:
    defaults: dict[str, Any] = dict(
        run_id="t19-unit",
        system="agent_memory",
        levels=(1, 2),
        search_seconds=0.15,
        add_multiplier=2,
        sla_ms=1000.0,
        warmup_turns=1,
        top_k=5,
        visibility_cap_s=1.0,
        visibility_top_k=10,
        budget_s=10**9,
        objects_total=1,
    )
    defaults.update(overrides)
    return executor.BenchParams(**defaults)


def make_harness(
    sut: FakeSUT,
    out_dir: Path,
    *,
    collector: Any = None,
    rss: Any = None,
    arm_mode: str = "sync_add",
) -> executor.ObjectHarness:
    return executor.ObjectHarness(
        sut=sut,
        out_dir=out_dir,
        read_arm_counters=lambda store_id: sut.raw_counters(),
        gateway_stats=lambda: None,
        collector=collector,
        rss_sampler=rss,
    )


# ---------------------------------------------------------------- stats rules
def test_pct_linear_interpolation() -> None:
    assert executor_stats.pct([1.0, 2.0, 3.0, 4.0], 50) == 2.5
    assert executor_stats.pct([1.0, 2.0, 3.0, 4.0], 0) == 1.0
    assert executor_stats.pct([1.0, 2.0, 3.0, 4.0], 100) == 4.0
    assert executor_stats.pct([5.0], 90) == 5.0
    assert executor_stats.pct([], 50) is None


def test_latency_block_shape_and_p999_gate() -> None:
    block = executor_stats.latency_block([1.0, 2.0, 3.0])
    assert set(block) == {
        "n",
        "mean",
        "min",
        "p50",
        "p90",
        "p95",
        "p99",
        "p999",
        "max",
        "stdev",
    }
    assert block["n"] == 3
    assert block["p999"] is None  # n < 1000
    assert block["stdev"] > 0
    big = executor_stats.latency_block([float(x) for x in range(1000)])
    assert big["p999"] is not None
    single = executor_stats.latency_block([7.0])
    assert single["stdev"] == 0.0
    assert executor_stats.latency_block([])["n"] == 0


def test_level_entry_full_field_set() -> None:
    samples = [
        {"t0": 1.0, "ms": 100.0, "status": "ok", "items": 3, "error": None},
        {"t0": 2.0, "ms": 200.0, "status": "ok", "items": 0, "error": None},
        {"t0": 3.0, "ms": 300.0, "status": "failed", "items": 0, "error": "boom"},
    ]
    entry = executor_stats.level_entry(
        executor_stats.LevelOutcome(
            kind="search",
            level=4,
            samples=samples,
            wall_s=1.0,
            stragglers=0,
            sla_ms=150.0,
        )
    )
    expected = {
        "kind",
        "level",
        "wall_s",
        "requests",
        "ok",
        "failed",
        "failed_timeout",
        "stragglers",
        "sample_count",
        "latency",
        "p999_reliable",
        "sla_ms",
        "throughput",
        "qps",
        "empty_rate",
        "empty_count",
        "items_p50",
        "errors",
        "invalid",
    }
    assert expected <= set(entry)
    assert entry["latency"]["n"] == entry["sample_count"] == 2
    add_entry = executor_stats.level_entry(
        executor_stats.LevelOutcome(
            kind="add",
            level=4,
            samples=samples,
            wall_s=1.0,
            stragglers=0,
            sla_ms=150.0,
        )
    )
    assert add_entry["tps"] == add_entry["throughput"]
    assert "qps" not in add_entry


def test_timeout_samples_counted_in_both() -> None:
    samples = [
        {"t0": 1.0, "ms": 5000.0, "status": "ok", "items": 1, "error": None},
        {"t0": 2.0, "ms": 10.0, "status": "ok", "items": 1, "error": None},
    ]
    entry = executor_stats.level_entry(
        executor_stats.LevelOutcome(
            kind="search",
            level=1,
            samples=samples,
            wall_s=1.0,
            stragglers=0,
            sla_ms=100.0,
        )
    )
    assert entry["failed_timeout"] == 1
    assert entry["latency"]["n"] == 2  # timeout sample stays in latency
    assert entry["latency"]["max"] == 5000.0


def test_valid_rule() -> None:
    def entry(**overrides: Any) -> dict[str, Any]:
        base = {"stragglers": 0, "empty_rate": 0.0, "ok": 1}
        base.update(overrides)
        return base

    assert executor_stats.valid(entry())
    assert not executor_stats.valid(entry(stragglers=1))
    assert not executor_stats.valid(entry(empty_rate=0.2))
    assert not executor_stats.valid(entry(ok=0))


def test_knee_rules() -> None:
    def level_entry(idx: int, thr: float, **extra: Any) -> dict[str, Any]:
        base = {"level": idx, "throughput": thr, "failed": 0, "failed_timeout": 0}
        base.update(extra)
        return base

    series = [
        level_entry(1, 10.0),
        level_entry(4, 20.0),
        level_entry(8, 20.5),
        level_entry(16, 12.0, failed=3),
    ]
    knee = executor_stats.knee_of(series)
    assert knee["saturation_level"] == 8  # gain 0.5/20 = 2.5% < 5%
    assert knee["peak_level"] == 8
    assert knee["cliff_level"] == 16  # after peak: failures>0 and 12<0.8*20.5
    assert knee["levels"] == [1, 4, 8, 16]
    tagged = [level_entry(1, 10.0), level_entry(4, 20.0, gateway_saturated=True)]
    assert executor_stats.knee_of(tagged)["unattributable_levels"] == [4]
    assert executor_stats.knee_of([])["saturation_level"] is None


def test_gateway_saturated_rule() -> None:
    before = {"embed_calls": 100}
    after = {"embed_calls": 130}
    assert executor_stats.gateway_saturated(before, after, 1, 10.0)  # 3 rps ~ cap 3.177
    assert not executor_stats.gateway_saturated(before, {"embed_calls": 105}, 1, 10.0)
    assert not executor_stats.gateway_saturated(None, after, 1, 10.0)
    assert not executor_stats.gateway_saturated(before, after, 64, 10.0)  # 3 << 27


def test_ladder_stop_rules() -> None:
    assert executor_stats.ladder_stop_reason(13000.0, {}) is not None
    assert executor_stats.ladder_stop_reason(100.0, {"add": 2}) is not None
    assert executor_stats.ladder_stop_reason(100.0, {"add": 1}) is None
    assert executor_stats.ladder_stop_reason(100.0, {}) is None


def test_fail_ratio_and_streaks() -> None:
    entry = {"requests": 10, "failed": 4, "failed_timeout": 2}
    assert executor_stats.fail_ratio(entry) == pytest.approx(0.6)
    streaks: dict[str, int] = {}
    hot = {"requests": 10, "failed": 9, "failed_timeout": 0}
    cold = {"requests": 10, "failed": 1, "failed_timeout": 0}
    executor_stats.update_fail_streaks(streaks, {"search": hot})
    executor_stats.update_fail_streaks(streaks, {"search": hot})
    assert streaks["search"] == 2
    executor_stats.update_fail_streaks(streaks, {"search": cold})
    assert streaks["search"] == 0


def test_build_duration_estimate_budget() -> None:
    est = executor_stats.build_duration_estimate(
        executor_stats.EstimateInput(
            write_mean_ms=500.0,
            turns=108,
            levels=(1, 4),
            objects=4,
            search_seconds=60.0,
            add_multiplier=10,
            purge_s_per_level=93.0,
            visibility_cap_s=15.0,
            budget_s=8064.0,
        )
    )
    assert est["reingest_s_per_level"] == pytest.approx(54.0)
    assert est["add_ladder_s_per_level"] == [0.5 * lvl * 10 for lvl in (1, 4)]
    base = 4 * (54.0 + 5.0 + 20.0 + (60.0 + 93.0 + 15.0) * 2)
    reingest = len((1, 4)) * 4 * est["reingest_s_per_level"]
    assert reingest == pytest.approx(432.0)
    assert est["estimated_total_s"] == pytest.approx(base + reingest)
    assert est["within_budget"] is True
    tight = executor_stats.build_duration_estimate(
        executor_stats.EstimateInput(
            write_mean_ms=500.0,
            turns=108,
            levels=(1, 4, 8, 16, 32, 64),
            objects=4,
            search_seconds=60.0,
            add_multiplier=10,
            purge_s_per_level=93.0,
            visibility_cap_s=15.0,
            budget_s=10.0,
        )
    )
    assert tight["within_budget"] is False


def test_comparability_eight_fields() -> None:
    info = {"embedding": "bge-m3", "vector_store": "es+milvus"}
    comp = executor_stats.comparability_from(info, arm_rerank="rerank_on", arm_async="async_add")
    assert set(comp) == set(executor_stats.COMPARABILITY_FIELDS)
    assert comp["embedding"] == "bge-m3"
    assert comp["rerank"] is True
    assert comp["async_index"] is True
    assert comp["llm"] == "unknown"


# ---------------------------------------------------------------- flow tests
def test_run_object_happy_structure(tmp_path: Path) -> None:
    sut = FakeSUT()
    collector = FakeCollector()
    params = make_params(levels=(1, 2))
    harness = make_harness(sut, tmp_path, collector=collector, rss=FakeRss())
    summary = executor.run_object(params, fake_corpus(), harness)

    for key in executor_stats.SUMMARY_KEYS:
        assert key in summary, f"missing summary key {key}"
    assert set(summary["comparability"]) == set(executor_stats.COMPARABILITY_FIELDS)
    assert summary["concurrency"] and len(summary["concurrency"]) == 4  # 2 levels x 2 kinds
    for entry in summary["concurrency"]:
        assert entry["reset"]["full_scan_count"] == 0
    search_entries = [e for e in summary["concurrency"] if e["kind"] == "search"]
    add_entries = [e for e in summary["concurrency"] if e["kind"] == "add"]
    for entry in search_entries:
        assert "visibility_ms" in entry
    for entry in add_entries:
        delta = entry["arm_counters_delta"]
        assert delta["available"] is True
        assert delta["add"] == params.add_multiplier * entry["level"]
        assert delta["add_async"] == 0  # sync arm
    assert summary["ladder_stop"] is None
    assert summary["rss_mb_peak"] == 123.0
    assert summary["duration_estimate"]["within_budget"] is True
    assert summary["search"]["per_qa"] and all(
        "top10_event_ids" in row for row in summary["search"]["per_qa"]
    )
    effect_block = summary["effect"]
    assert effect_block["effect_unavailable"] is False
    assert effect_block["graded_events"] == 3
    assert effect_block["graded_sessions"] == 3
    assert effect_block["ndcg@10"] is not None
    assert collector.stages[0] == "warmup"
    assert collector.stages.index("sequential_write") > collector.stages.index("warmup")
    assert collector.stages.index("sequential_search") > collector.stages.index("sequential_write")
    assert collector.stages.index("concurrency") > collector.stages.index("sequential_search")
    assert collector.stages[-1] == "maintenance"
    for name in ("warmup.jsonl", "add.jsonl", "search.jsonl", "concurrency.jsonl"):
        assert (tmp_path / "raw" / name).exists()
    assert not (tmp_path / "raw" / "ladder_stop.jsonl").exists()


def test_raw_search_rows_carry_top10_event_ids(tmp_path: Path) -> None:
    sut = FakeSUT()
    harness = make_harness(sut, tmp_path)
    executor.run_object(make_params(), fake_corpus(), harness)
    rows = [
        json.loads(line)
        for line in (tmp_path / "raw" / "search.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(rows) == 3  # 3 QA
    assert all("top10_event_ids" in row for row in rows)
    assert rows[0]["qa_idx"] == 0
    assert set(rows[0]["top10_event_ids"]) <= {f"D1:{i}" for i in range(1, 7)}


def test_timeout_backend_sample_stays_in_latency(tmp_path: Path) -> None:
    sut = FakeSUT(search_delay_s=0.35)
    params = make_params(levels=(1,), sla_ms=100.0, search_seconds=0.2, visibility_cap_s=0.5)
    harness = make_harness(sut, tmp_path)
    summary = executor.run_object(params, fake_corpus(), harness)
    search_entry = summary["concurrency"][0]
    assert search_entry["failed_timeout"] >= 1
    assert search_entry["latency"]["n"] == search_entry["sample_count"] >= 1
    assert search_entry["latency"]["max"] >= 350.0  # the slow sample is kept


def test_visibility_timeout_marks_invalid_without_ladder_stop(tmp_path: Path) -> None:
    sut = FakeSUT(empty_search=True)
    params = make_params(levels=(1, 2), visibility_cap_s=0.2)
    harness = make_harness(sut, tmp_path)
    summary = executor.run_object(params, fake_corpus(), harness)
    search_entries = [e for e in summary["concurrency"] if e["kind"] == "search"]
    assert len(search_entries) == 2  # both levels still executed
    assert all(entry["invalid"] for entry in search_entries)
    assert any("visibility_timeout" in w for w in summary["warnings"])
    assert summary["ladder_stop"] is None
    assert not (tmp_path / "raw" / "ladder_stop.jsonl").exists()


def test_ladder_stop_two_consecutive_failing_levels(tmp_path: Path) -> None:
    sut = FakeSUT(ladder_fail_mod=3)  # 2 of every 3 ladder adds fail (>50%)
    params = make_params(levels=(1, 2, 4), add_multiplier=3)
    harness = make_harness(sut, tmp_path)
    summary = executor.run_object(params, fake_corpus(), harness)
    assert summary["ladder_stop"] is not None
    assert summary["ladder_stop"]["after_level"] == 2
    executed = {e["level"] for e in summary["concurrency"]}
    assert 4 not in executed  # levels after the stop never run
    stop_rows = (tmp_path / "raw" / "ladder_stop.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(stop_rows) == 1
    assert "失败率" in json.loads(stop_rows[0])["reason"]


def test_per_worker_user_request_ids_get_worker_tag(tmp_path: Path) -> None:
    sut = FakeSUT(add_delay_s=0.05)  # slow adds so both workers interleave
    params = make_params(levels=(2,), add_multiplier=4, arm_user="per_worker_user")
    harness = make_harness(sut, tmp_path)
    executor.run_object(params, fake_corpus(), harness)
    ladder_ids = [
        rid for rid in sut.add_request_ids if rid.split(":", 1)[0].startswith("w") and ":" in rid
    ]
    assert ladder_ids, "expected per-worker tagged request ids"
    workers = {rid.split(":")[0] for rid in ladder_ids}
    assert workers == {"w0", "w1"}
    assert all(rid.split(":", 1)[1].startswith("add-") for rid in ladder_ids)


def test_same_user_request_ids_have_no_tag(tmp_path: Path) -> None:
    sut = FakeSUT()
    harness = make_harness(sut, tmp_path)
    executor.run_object(make_params(levels=(1,)), fake_corpus(), harness)
    ladder_ids = [rid for rid in sut.add_request_ids if rid.startswith("add-")]
    assert ladder_ids
    assert all(":" not in rid for rid in ladder_ids)


def test_async_arm_delta_counts_add_async(tmp_path: Path) -> None:
    sut = FakeSUT(arm_mode="async_add")
    params = make_params(levels=(1,), arm_async="async_add")
    harness = make_harness(sut, tmp_path)
    summary = executor.run_object(params, fake_corpus(), harness)
    add_entry = [e for e in summary["concurrency"] if e["kind"] == "add"][0]
    delta = add_entry["arm_counters_delta"]
    assert delta["add_async"] == params.add_multiplier * 1
    assert delta["add"] == 0


def test_budget_exceeded_aborts_before_ladder(tmp_path: Path) -> None:
    sut = FakeSUT()
    params = make_params(levels=(1,), budget_s=0.001)
    harness = make_harness(sut, tmp_path)
    with pytest.raises(executor_stats.BudgetExceeded):
        executor.run_object(params, fake_corpus(), harness)
    assert (tmp_path / "raw" / "add.jsonl").exists()  # sequential phase happened
    assert not (tmp_path / "raw" / "concurrency.jsonl").exists()


def test_store_ids_unique_per_purpose() -> None:
    params = make_params()
    ids = {
        executor.store_id_for(params, purpose)
        for purpose in ("warmup", "sequential", "level-1", "level-2")
    }
    assert len(ids) == 4
    assert all(len(sid) == 64 for sid in ids)


def test_reset_failure_aborts_object(tmp_path: Path) -> None:
    class ResetFailsSUT(FakeSUT):
        def delete(self, store_id: str) -> None:
            if store_id in self.stores:
                del self.stores[store_id]
                raise RuntimeError("reset incomplete: residue remains")

    sut = ResetFailsSUT()
    harness = make_harness(sut, tmp_path)
    with pytest.raises(RuntimeError, match="reset incomplete"):
        executor.run_object(make_params(levels=(1,)), fake_corpus(), harness)


def test_summary_csv_rows_shape(tmp_path: Path) -> None:
    sut = FakeSUT()
    harness = make_harness(sut, tmp_path)
    summary = executor.run_object(make_params(levels=(1,)), fake_corpus(), harness)
    rows = executor_stats.summary_csv_rows(
        "agent_memory", summary, [("agent_memory", "warmup", 1, "process.rss.p95", 1.0)]
    )
    header = rows[0]
    assert header == ["system", "stage", "level", "metric", "value"]
    flat = {(r[1], r[2], r[3]): r[4] for r in rows[1:]}
    assert ("search_ladder", 1, "throughput") in flat
    assert ("add_ladder", 1, "reset_full_scan_count") in flat
    assert flat[("add_ladder", 1, "reset_full_scan_count")] == 0
    assert ("search_ladder", 1, "visibility_ms") in flat
    assert ("single", 1, "write_n") in flat
    assert ("single", 1, "search_p95") in flat
    assert ("effect", 1, "recall@10") in flat
    assert ("effect", 1, "ndcg@10") in flat
    assert flat[("effect", 1, "precision_cutoff")] == 10
    assert any(r[3] == "process.rss.p95" for r in rows[1:])


# ---------------------------------------------------------------- process layer
def test_parse_ready_port_variants() -> None:
    assert executor_process.parse_ready_port('{"event": "listening", "port": 8301}') == 8301
    assert executor_process.parse_ready_port('{"host": "127.0.0.1", "port": 52344}') == 52344
    assert executor_process.parse_ready_port("HY_BACKEND_READY host=127.0.0.1 port=52345") == 52345
    assert (
        executor_process.parse_ready_port(
            "memos backend listening on http://127.0.0.1:52346 cube=c"
        )
        == 52346
    )
    assert executor_process.parse_ready_port("unrelated line") is None
    assert executor_process.parse_ready_port('{"port": 0}') is None


def test_backend_argv_passes_arms_and_unique_names() -> None:
    ctx = executor_process.LaunchContext(
        run_id="task19-x",
        gateway_url="http://127.0.0.1:8101/v1",
        object_dir=Path("/tmp/obj"),
        arm_rerank="rerank_on",
        arm_async="async_add",
        arm_user="per_worker_user",
    )
    am = executor_process.backend_argv(executor_process.BACKEND_SPECS["agent_memory"], ctx)
    spec = executor_process.BACKEND_SPECS["agent_memory"]
    assert am[0] == spec.python
    assert am[1] == "-m"
    assert am[2] == spec.module
    assert "--arm-rerank" in am and "rerank_on" in am
    assert "--arm-async" in am and "async_add" in am
    assert "--arm-user" in am and "per_worker_user" in am
    assert "--run-id" in am and "task19-x" in am
    mem0 = executor_process.backend_argv(executor_process.BACKEND_SPECS["mem0"], ctx)
    collection = mem0[mem0.index("--collection") + 1]
    assert collection == "bench_task19-x-mem0"
    hy = executor_process.backend_argv(executor_process.BACKEND_SPECS["hy_memory"], ctx)
    assert hy[hy.index("--data-dir") + 1] == "/tmp/obj/hy_data"
    fake = executor_process.backend_argv(
        executor_process.BACKEND_SPECS["agent_memory"],
        ctx,
        override="/venv/bin/python /tmp/fake_backend.py",
    )
    assert fake[:2] == ["/venv/bin/python", "/tmp/fake_backend.py"]
    assert "--arm-user" in fake  # system args still appended


def test_arm_counter_delta_math() -> None:
    before = {"add": 10, "add_async": 3, "add_max_inflight": 4}
    after = {"add": 22, "add_async": 3, "add_max_inflight": 9}
    delta = executor_process.arm_counter_delta(before, after)
    assert delta["add"] == 12
    assert delta["add_async"] == 0
    assert delta["add_max_inflight"] == 5  # gauge: 9 - 4
    missing = executor_process.arm_counter_delta(None, after)
    assert missing["available"] is False
    assert missing["add"] is None


# ---------------------------------------------------------------- guards
def test_executor_modules_have_no_third_party_imports() -> None:
    allowed = ("mem_eval", "mem_eval_workbench")
    stdlib = {
        "argparse",
        "ast",
        "contextlib",
        "csv",
        "hashlib",
        "json",
        "os",
        "re",
        "shlex",
        "signal",
        "shutil",
        "statistics",
        "subprocess",
        "sys",
        "threading",
        "time",
        "collections",
        "dataclasses",
        "datetime",
        "pathlib",
        "typing",
        "urllib",
        "__future__",
    }
    modules = (
        executor,
        executor_process,
        executor_stats,
        executor_cli,
        executor_levels,
        executor_sut,
    )
    for module in modules:
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module.split(".")[0]]
            for name in names:
                assert name in stdlib or name in allowed, f"{module.__name__} imports {name!r}"


def test_run_id_validation_rejects_bad_ids() -> None:
    bad = ["", ".", "..", "a" * 65, "bad id", "斜杠/x"]
    for run_id in bad:
        assert not executor.RUN_ID_RE.match(run_id), run_id
    good = ["task19-20261225", "run.1_x-9", "a"]
    for run_id in good:
        assert executor.RUN_ID_RE.match(run_id), run_id


def test_main_rejects_bad_run_id_and_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus_path = tmp_path / "corpus.json"
    corpus_path.write_text(json.dumps(fake_corpus()), encoding="utf-8")
    assert (
        executor_cli.main(
            ["--run-id", "...", "--corpus", str(corpus_path), "--run-root", str(tmp_path)]
        )
        == 2
    )
    assert (
        executor_cli.main(
            [
                "--run-id",
                "ok-run",
                "--targets",
                "nope",
                "--corpus",
                str(corpus_path),
                "--run-root",
                str(tmp_path),
            ]
        )
        == 2
    )
    assert (
        executor_cli.main(
            [
                "--run-id",
                "ok-run",
                "--backend-cmd",
                "bogus=x",
                "--corpus",
                str(corpus_path),
                "--run-root",
                str(tmp_path),
            ]
        )
        == 2
    )
