"""Integration tests for ``EvaluationEvolver`` stage routing (requires ``jiuwen_memory``)."""

from __future__ import annotations

import unittest
from typing import Any
from unittest import mock

import pytest

from mem_eval.model_access.common_call import CallPolicy

pytestmark = pytest.mark.jiuwen


class RecordingLLM:
    def __init__(self, stage: str, response: str = "") -> None:
        self.stage = stage
        self.response = response
        self.calls = 0

    @staticmethod
    def plugin_type() -> str:
        return "llm"

    @staticmethod
    def health() -> None:
        return None

    def chat(self, messages: Any, **options: Any) -> str:
        del messages, options
        self.calls += 1
        if self.stage == "dedup.batch":
            raise RuntimeError("batch unavailable")
        return self.response


class EvolverStageRoutingTests(unittest.TestCase):
    def test_registered_llm_builder_uses_call_policy(self) -> None:
        from mem_eval.model_access import sut_integration

        class _Config:
            values = {
                "stage": "extract",
                "llm_model": "test-model",
                "llm_base_url": "http://127.0.0.1:1/v1",
                "llm_api_key": "test-token",
            }

            def get(self, name: str, default: Any = None) -> Any:
                return self.values.get(name, default)

        with mock.patch.object(sut_integration, "LLMAdapter") as adapter:
            # pylint: disable=protected-access
            sut_integration._build_llm(_Config())

        adapter_cfg = adapter.call_args.args[0]
        self.assertIsInstance(adapter_cfg.policy, CallPolicy)
        self.assertIs(adapter_cfg.thinking_enabled, True)

    def test_registered_llm_builder_passes_disabled_thinking(self) -> None:
        from mem_eval.model_access import sut_integration

        class _Config:
            values = {
                "stage": "extract",
                "llm_model": "Qwen3.8-Flash",
                "llm_base_url": "http://127.0.0.1:1/v1",
                "llm_api_key": "test-token",
                "llm_thinking_enabled": "false",
            }

            def get(self, name: str, default: Any = None) -> Any:
                return self.values.get(name, default)

        with mock.patch.object(sut_integration, "LLMAdapter") as adapter:
            # pylint: disable=protected-access
            sut_integration._build_llm(_Config())

        adapter_cfg = adapter.call_args.args[0]
        self.assertIs(adapter_cfg.thinking_enabled, False)

    def test_batch_failure_falls_back_to_single_dedup_stage(self) -> None:
        from jiuwen_memory.common.type_def import DedupDecision, MemoryUnit, Segment

        from mem_eval.model_access.evolver_adapter import EvaluationEvolver, StageRoutingLLM

        single = RecordingLLM(
            "dedup.single", response='{"decision": "noop", "reason": "duplicate"}'
        )
        batch = RecordingLLM("dedup.batch")
        merge = RecordingLLM("merge")
        evolver = object.__new__(EvaluationEvolver)
        # pylint: disable=protected-access
        evolver._dedup_single_stage_llm = single
        evolver._dedup_batch_stage_llm = batch
        evolver._merge_stage_llm = merge
        evolver._llm = StageRoutingLLM(single, batch, merge)
        evolver._dedup_high_similarity = 0.9
        candidate = MemoryUnit(id="candidate-1", segments=[Segment(content="candidate content")])

        decisions = evolver._llm_dedup_decide_batch([(candidate, [])])

        self.assertEqual(decisions[candidate.id], DedupDecision.NOOP)
        self.assertEqual(batch.calls, 1)
        self.assertEqual(single.calls, 1)
        with self.assertRaisesRegex(RuntimeError, "stage was not set"):
            evolver._llm.chat([])

    def test_resolve_stage_llm_refuses_silent_echo_fallback(self) -> None:
        from jiuwen_memory.common.errors import ValidationError
        from jiuwen_memory.common.llm.base import LlmProducer
        from jiuwen_memory.config import Config
        from jiuwen_memory.config.context import ComponentConfig

        from mem_eval.model_access import sut_integration  # noqa: F401 - register evaluation_llm
        from mem_eval.model_access.evolver_adapter import _resolve_stage_llm

        def _evolver_cfg(ctx: Any) -> ComponentConfig:
            raw = ctx.lookup("evolver", "default")
            return ComponentConfig(raw.params, ctx, target=raw.target, name="default")

        ctx = Config.from_dict(
            {
                "globals": {
                    "llm_model": "test-model",
                    "llm_base_url": "http://127.0.0.1:1/v1",
                    "llm_api_key": "test-key",
                },
                "llm": {
                    "default": {"target": "evaluation_llm", "params": {"stage": "extract"}},
                    "dedup": {"target": "evaluation_llm", "params": {"stage": "dedup.single"}},
                    "dedup_batch": {"target": "evaluation_llm", "params": {"stage": "dedup.batch"}},
                    "merge": {"target": "evaluation_llm", "params": {"stage": "merge"}},
                },
                "evolver": {
                    "default": {"target": "orchestrating_evaluation", "params": {"llm": "default"}},
                },
            }
        ).context()
        evolver_cfg = _evolver_cfg(ctx)
        single = _resolve_stage_llm(evolver_cfg, "dedup_single_llm", "dedup")
        batch = _resolve_stage_llm(evolver_cfg, "dedup_batch_llm", "dedup_batch")
        merge = _resolve_stage_llm(evolver_cfg, "merge_llm", "merge")
        self.assertEqual(single.stage, "dedup.single")
        self.assertEqual(batch.stage, "dedup.batch")
        self.assertEqual(merge.stage, "merge")

        from mem_eval.model_access.evolver_adapter import _resolve_optional_stage_llm

        fallback_forget = _resolve_optional_stage_llm(evolver_cfg, "forget_llm", "forget", single)
        self.assertIs(fallback_forget, single)

        forget_ctx = Config.from_dict(
            {
                "globals": {
                    "llm_model": "test-model",
                    "llm_base_url": "http://127.0.0.1:1/v1",
                    "llm_api_key": "test-key",
                },
                "llm": {
                    "default": {"target": "evaluation_llm", "params": {"stage": "extract"}},
                    "dedup": {"target": "evaluation_llm", "params": {"stage": "dedup.single"}},
                    "forget": {"target": "evaluation_llm", "params": {"stage": "forget"}},
                },
                "evolver": {
                    "default": {"target": "orchestrating_evaluation", "params": {"llm": "default"}},
                },
            }
        ).context()
        forget = _resolve_optional_stage_llm(
            _evolver_cfg(forget_ctx), "forget_llm", "forget", single
        )
        self.assertEqual(forget.stage, "forget")

        empty_ctx = Config.from_dict(
            {"evolver": {"default": {"target": "orchestrating_evaluation", "params": {}}}}
        ).context()
        with self.assertRaisesRegex(ValidationError, "refusing silent fallback to 'echo'"):
            _resolve_stage_llm(_evolver_cfg(empty_ctx), "dedup_single_llm", "dedup")

        class EchoLLM:
            pass

        with (
            mock.patch.object(LlmProducer, "build_named", return_value=EchoLLM()),
            self.assertRaisesRegex(ValidationError, "EchoLLM unexpectedly"),
        ):
            _resolve_stage_llm(evolver_cfg, "dedup_single_llm", "dedup")

    def test_resolve_forget_routes_to_forget_stage_llm_and_resets_stage(self) -> None:
        from jiuwen_memory.common.type_def import MemoryUnit, Segment
        from jiuwen_memory.construction.evolver_impl.orchestrating_evolver import (
            OrchestratingEvolver,
        )

        from mem_eval.model_access.evolver_adapter import EvaluationEvolver, StageRoutingLLM

        single = RecordingLLM("dedup.single", response='{"targets": []}')
        batch = RecordingLLM("dedup.batch")
        merge = RecordingLLM("merge")
        forget = RecordingLLM("forget", response='{"targets": ["e1"]}')
        evolver = object.__new__(EvaluationEvolver)
        # pylint: disable=protected-access
        evolver._dedup_single_stage_llm = single
        evolver._dedup_batch_stage_llm = batch
        evolver._merge_stage_llm = merge
        evolver._forget_stage_llm = forget
        evolver._llm = StageRoutingLLM(single, batch, merge, forget)
        request = MemoryUnit(id="req-1", segments=[Segment(content="forget my phone number")])
        candidate = MemoryUnit(id="cand-1", segments=[Segment(content="phone: 123456")])

        def _fake_resolve_forget(
            self_evolver: Any,
            req: MemoryUnit,
            cands: list[MemoryUnit],
        ) -> list[str]:
            del req
            response = self_evolver._llm.chat([], temperature=0)
            self.assertIn("e1", response)
            return [cands[0].id]

        with mock.patch.object(
            OrchestratingEvolver, "resolve_forget", new=_fake_resolve_forget, create=True
        ):
            selected = evolver.resolve_forget(request, [candidate])

        self.assertEqual(selected, [candidate.id])
        self.assertEqual(forget.calls, 1)
        self.assertEqual(single.calls, 0)
        with self.assertRaisesRegex(RuntimeError, "stage was not set"):
            evolver._llm.chat([])


if __name__ == "__main__":
    unittest.main()
