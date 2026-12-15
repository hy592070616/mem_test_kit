"""Verify the daily and canonical workers can score a partially written SDK history."""

from __future__ import annotations

import json
import sys
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from mem_eval.common.contracts.dataset_types import DatasetScope
from mem_eval.engine.launcher import history_build_path, query_result_path
from mem_eval.engine.launcher.freeze import evaluation_from_mapping
from mem_eval.engine.workers import canonical_history, canonical_io, canonical_worker
from mem_eval.sut.eval_harness import EvalHarness
from mem_eval.sut.observer import snapshot_value
from mem_eval_workbench.daily import daily_query
from tests.integration.mem_eval.engine._launcher_helpers import (
    QueryJobFixtureSpec,
    jiuwen_search_types,
    make_selection,
    write_query_job_inputs,
)


class InvalidDialogueAction(ValueError):
    """Original SDK validation error."""


def _build_partial_history(root: Path) -> SimpleNamespace:
    bundle = make_selection("longmemeval")
    initial = bundle.histories[0]
    first = initial.events[0]
    reply = replace(first, event_id="reply", turn_id="t2", role="assistant", content="Got it")
    last = replace(first, event_id="last", turn_id="t3")
    history = replace(initial, events=(first, reply, last))
    args = write_query_job_inputs(
        root,
        QueryJobFixtureSpec(
            source_id=bundle.source_id,
            history=history,
            query=replace(
                bundle.queries[0],
                evaluation=replace(
                    bundle.queries[0].evaluation, profile_id="longmemeval-cleaned-2025-09"
                ),
            ),
            sample_id=1,
            runtime_org="eval",
            runtime_user="sample",
            build_relpath=history_build_path(history.history_id),
            build_payload={},
            run_id="test",
        ),
    )
    args.run_store = root / "run.sqlite"
    output = Path(args.output_dir)
    output.mkdir()
    (output / "api_audit.jsonl").touch()
    ctx = canonical_history.HistoryJobContext(
        class_payload={"source_id": bundle.source_id, "history": snapshot_value(history)},
        history=history,
        scope=DatasetScope(org="eval", user="sample"),
        sample_id=1,
        output_dir=output,
    )
    sut = Mock()
    sut.add.side_effect = [
        [SimpleNamespace(id="one")],
        InvalidDialogueAction("Unverified dialogue action"),
        [SimpleNamespace(id="three")],
    ]
    sut.provenance.return_value = {}
    sut.list_units.return_value = []
    allocation = SimpleNamespace(
        redis=SimpleNamespace(scope_prefix="sample"),
        elasticsearch=SimpleNamespace(indexes=[]),
        milvus=SimpleNamespace(collections=[]),
    )
    modules = {
        "jiuwen_memory.construction.message_role": SimpleNamespace(
            InvalidDialogueAction=InvalidDialogueAction
        )
    }
    with (
        patch.dict(sys.modules, modules),
        patch.object(
            canonical_history, "EvalHarness", return_value=EvalHarness(sut=sut, artifact_dir=output)
        ),
        patch.object(canonical_history, "MemoryStoreLifecycle") as lifecycle,
        patch.object(canonical_history, "allocation_from_environment", return_value=allocation),
        patch.object(canonical_history, "apply_allocation_to_environment"),
        patch.object(
            canonical_history, "open_memory_store_backends", return_value=nullcontext(Mock())
        ),
    ):
        lifecycle.return_value.seal.return_value = {}
        assert (
            canonical_history.run_jiuwen_history_job(
                args, ctx, None, {"globals": {"add_infer": True}}
            )
            == 0
        )
        lifecycle.return_value.seal.assert_called_once()
    artifacts = Path(args.artifact_root)
    build = canonical_io.load_query_build_payload(artifacts, history.history_id, allow_index=False)
    index = canonical_io.load_query_build_payload(artifacts, history.history_id)
    metrics = json.loads((output / "add_metrics.json").read_text())
    assert build["seeded_event_count"] == 2
    assert build["key2ids"] == {first.event_id: ["one"], "reply": [], "last": ["three"]}
    assert build["failed_adds"] == index["failed_adds"] == metrics["failed_adds"]
    assert (
        metrics["status"] == "degraded"
        and metrics["failed_adds"][0]["session_id"] == first.session_id
    )
    return args


@pytest.mark.parametrize("daily", [True, False])
def test_rejected_add_allows_retrieval_answer_and_judging(tmp_path: Path, daily: bool) -> None:
    args = _build_partial_history(tmp_path)
    harness = Mock()
    harness.sut.search.return_value = SimpleNamespace(
        result=SimpleNamespace(items=[]),
        public_wall_ms=1,
        storage_recall_wall_ms=1,
    )
    runner = Mock()
    runner.execute.return_value = SimpleNamespace(
        protocol_id="test",
        binding={},
        answer={"answer": "Paris"},
        answer_raw="Paris",
        judge=SimpleNamespace(
            metadata={},
            passed=True,
            score=1,
            primary_metric_name="accuracy",
            primary_metric_value=1,
        ),
        judge_outputs=[],
        judge_latency_ms=1,
        answer_latency_ms=1,
        cache_status="miss",
        prompt_tokens=10,
        completion_tokens=2,
        upstream_requests=1,
    )
    worker = daily_query if daily else canonical_worker
    with (
        jiuwen_search_types(),
        patch.object(worker, "load_memory_config", return_value=(None, {})),
        patch.object(worker, "TaskProtocolRunner", return_value=runner),
        patch.object(
            worker, "build_qa_adapters" if daily else "build_adapters", return_value=(None, None)
        ),
        patch.object(daily_query, "configured_cutoffs", return_value=(10, 50)),
        patch.object(canonical_worker, "load_comparison_configs", return_value=(None, None)),
        patch.object(canonical_worker, "top_ns", return_value=(10, 50)),
        patch.object(canonical_worker, "EvalHarness", return_value=harness),
    ):
        if daily:
            assert daily_query.query_job(args, harness_factory=Mock(return_value=harness)) == 0
        else:
            assert canonical_worker.run_query_job(args) == 0
    assert runner.execute.call_count == 2
    target = Path(args.artifact_root) / query_result_path("longmemeval:q1")
    rows = json.loads(target.read_text())["cutoffs"]
    assert set(rows) == {"10", "50"}
    for row in rows.values():
        evaluation = evaluation_from_mapping(row["evaluation"])
        assert evaluation.retrieval_succeeded and evaluation.qa_succeeded
        assert evaluation.status == "succeeded" and evaluation.failed_add_count == 1
        assert evaluation.primary_metric_value == 1
