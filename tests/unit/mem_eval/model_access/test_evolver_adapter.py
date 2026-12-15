"""Offline unit tests for ``EvaluationEvolver`` stage routing including ``resolve_forget``."""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from typing import Any
from unittest import mock


class _StubValidationError(Exception):
    pass


class _StubLLM:
    def __init__(self, stage: str, response: str = "{}") -> None:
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
        return self.response


class _StubProducer:
    TOP_NAME = "llm"

    @classmethod
    def register(cls, _name: str) -> Any:
        def _decorator(fn: Any) -> Any:
            return fn

        return _decorator

    @classmethod
    def dep(cls, config: Any, param_name: str, default: Any = None) -> Any:
        name = config.params.get(param_name, default)
        return cls.build_named(name, config.ctx)

    @classmethod
    def build_named(cls, name: str, ctx: Any) -> Any:
        return ctx.instances[name]

    @classmethod
    def resolve(cls, _config: Any) -> Any:
        return None


class _StubOrchestratingEvolver:
    def __init__(self, *args: Any, llm: Any = None, **kwargs: Any) -> None:
        del args, kwargs
        self._llm = llm

    def _llm_dedup_decide(self, candidate: Any, hits: Any, *, targets: Any = None) -> str:
        del candidate, hits, targets
        return self._llm.chat([])

    def _llm_dedup_decide_batch(self, items: Any, *, targets: Any = None) -> dict[str, str]:
        del items, targets
        return {"res": self._llm.chat([])}

    def _merge_content(self, old: Any, new: Any) -> str:
        del old, new
        return self._llm.chat([])

    def resolve_forget(self, request: Any, candidates: list[Any]) -> list[str]:
        del request
        response = self._llm.chat([], temperature=0)
        return [response, str(len(candidates))]


def _make_stub_jiuwen_modules() -> dict[str, types.ModuleType]:
    mods: dict[str, types.ModuleType] = {}

    def _mod(name: str) -> types.ModuleType:
        module = types.ModuleType(name)
        mods[name] = module
        return module

    for pkg in (
        "jiuwen_memory",
        "jiuwen_memory.common",
        "jiuwen_memory.common.llm",
        "jiuwen_memory.construction",
        "jiuwen_memory.construction.evolver_impl",
        "jiuwen_memory.storage",
    ):
        _mod(pkg)

    errors_mod = _mod("jiuwen_memory.common.errors")
    errors_mod.ValidationError = _StubValidationError  # type: ignore[attr-defined]

    llm_base = _mod("jiuwen_memory.common.llm.base")
    llm_base.LLM = Any  # type: ignore[attr-defined]
    llm_base.LlmProducer = _StubProducer  # type: ignore[attr-defined]

    type_def = _mod("jiuwen_memory.common.type_def")
    type_def.ChatMessage = Any  # type: ignore[attr-defined]
    type_def.DedupDecision = Any  # type: ignore[attr-defined]
    type_def.MemoryUnit = Any  # type: ignore[attr-defined]

    for mod_name, attr in (
        ("jiuwen_memory.construction.abstractor", "AbstractorProducer"),
        ("jiuwen_memory.construction.associator", "AssociatorProducer"),
        ("jiuwen_memory.construction.dedup", "DedupProducer"),
        ("jiuwen_memory.construction.evolver", "EvolverProducer"),
        ("jiuwen_memory.construction.extractor", "ExtractorProducer"),
        ("jiuwen_memory.construction.index_builder", "IndexBuilderProducer"),
        ("jiuwen_memory.construction.layer_annotator", "LayerAnnotatorProducer"),
        ("jiuwen_memory.storage.store_manager", "StoreManagerProducer"),
    ):
        m = _mod(mod_name)
        setattr(m, attr, _StubProducer)

    def _return_none(_cfg: Any) -> Any:
        return None

    router_mod = _mod("jiuwen_memory.construction.router")
    router_mod.optional_router = _return_none  # type: ignore[attr-defined]

    orch_mod = _mod("jiuwen_memory.construction.evolver_impl.orchestrating_evolver")
    orch_mod.OrchestratingEvolver = _StubOrchestratingEvolver  # type: ignore[attr-defined]
    # pylint: disable=protected-access
    orch_mod._resolve_message_store = _return_none  # type: ignore[attr-defined]
    return mods


def _load_evolver_adapter_module() -> Any:
    stub_mods = _make_stub_jiuwen_modules()
    with mock.patch.dict(sys.modules, stub_mods):
        sys.modules.pop("mem_eval.model_access.evolver_adapter", None)
        return importlib.import_module("mem_eval.model_access.evolver_adapter")


class EvolverAdapterForgetRoutingTests(unittest.TestCase):
    def tearDown(self) -> None:
        sys.modules.pop("mem_eval.model_access.evolver_adapter", None)

    def test_resolve_forget_routes_to_forget_stage_llm_and_resets_context(self) -> None:
        mod = _load_evolver_adapter_module()
        single = _StubLLM("dedup.single", "single-resp")
        batch = _StubLLM("dedup.batch", "batch-resp")
        merge = _StubLLM("merge", "merge-resp")
        forget = _StubLLM("forget", "forget-resp")

        evolver = mod.EvaluationEvolver(
            dedup_single_llm=single,
            dedup_batch_llm=batch,
            merge_llm=merge,
            forget_llm=forget,
        )

        result = evolver.resolve_forget("forget phone", ["m1", "m2"])
        self.assertEqual(result, ["forget-resp", "2"])
        self.assertEqual(forget.calls, 1)
        self.assertEqual(single.calls, 0)
        self.assertEqual(merge.calls, 0)
        # pylint: disable=protected-access
        with self.assertRaisesRegex(RuntimeError, "stage was not set"):
            evolver._llm.chat([])

    def test_resolve_forget_defaults_to_dedup_single_llm_when_not_supplied(self) -> None:
        mod = _load_evolver_adapter_module()
        single = _StubLLM("dedup.single", "single-resp")
        batch = _StubLLM("dedup.batch", "batch-resp")
        merge = _StubLLM("merge", "merge-resp")

        evolver = mod.EvaluationEvolver(
            dedup_single_llm=single,
            dedup_batch_llm=batch,
            merge_llm=merge,
        )

        result = evolver.resolve_forget("forget phone", ["m1"])
        self.assertEqual(result, ["single-resp", "1"])
        self.assertEqual(single.calls, 1)

    def test_resolve_forget_resets_stage_context_on_exception(self) -> None:
        mod = _load_evolver_adapter_module()

        class _FailingLLM(_StubLLM):
            def chat(self, messages: Any, **options: Any) -> str:
                del messages, options
                if self.stage == "forget":
                    raise ValueError("forget boom")
                return self.response

        single = _StubLLM("dedup.single")
        batch = _StubLLM("dedup.batch")
        merge = _StubLLM("merge")
        forget = _FailingLLM("forget")
        evolver = mod.EvaluationEvolver(
            dedup_single_llm=single,
            dedup_batch_llm=batch,
            merge_llm=merge,
            forget_llm=forget,
        )

        with self.assertRaisesRegex(ValueError, "forget boom"):
            evolver.resolve_forget("forget phone", ["m1"])
        # pylint: disable=protected-access
        with self.assertRaisesRegex(RuntimeError, "stage was not set"):
            evolver._llm.chat([])

    def test_resolve_optional_stage_llm_uses_forget_or_falls_back_cleanly(self) -> None:
        mod = _load_evolver_adapter_module()
        single = _StubLLM("dedup.single")
        forget = _StubLLM("forget")

        class _Ctx:
            def __init__(self, llm_ns: dict[str, Any], instances: dict[str, Any]) -> None:
                self.namespaces = {"llm": llm_ns}
                self.instances = instances

        class _Cfg:
            def __init__(self, params: dict[str, Any], ctx: _Ctx) -> None:
                self.params = params
                self.ctx = ctx

        # Unconfigured: reuses validated fallback without requiring forget_llm or llm.forget.
        ctx_no_forget = _Ctx({"dedup": {"target": "evaluation_llm"}}, {"dedup": single})
        cfg_no_forget = _Cfg({"dedup_single_llm": "dedup"}, ctx_no_forget)
        # pylint: disable=protected-access
        self.assertIs(
            mod._resolve_optional_stage_llm(cfg_no_forget, "forget_llm", "forget", single),
            single,
        )

        # Namespace has llm.forget: resolves dedicated forget stage LLM.
        ctx_with_forget = _Ctx(
            {
                "dedup": {"target": "evaluation_llm"},
                "forget": {"target": "evaluation_llm"},
            },
            {"dedup": single, "forget": forget},
        )
        cfg_with_forget = _Cfg({"llm": "default"}, ctx_with_forget)
        self.assertIs(
            mod._resolve_optional_stage_llm(cfg_with_forget, "forget_llm", "forget", single),
            forget,
        )

        # Explicit forget_llm resolving unexpectedly to EchoLLM is rejected.
        class EchoLLM:
            pass

        ctx_echo = _Ctx(
            {"forget": {"target": "evaluation_llm"}},
            {"forget": EchoLLM()},
        )
        cfg_echo = _Cfg({"forget_llm": "forget"}, ctx_echo)
        with self.assertRaisesRegex(_StubValidationError, "EchoLLM unexpectedly"):
            mod._resolve_optional_stage_llm(cfg_echo, "forget_llm", "forget", single)


if __name__ == "__main__":
    unittest.main()
