"""A rejected assistant Add may finish the history, but never produce a formal score."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mem_eval.common.contracts.dataset_types import DatasetScope, MemorySeed
from mem_eval.engine.workers.canonical_history import HistoryJobContext, _ingest_jiuwen_seeds
from mem_eval.sut.eval_harness import EvalHarness


class InvalidDialogueAction(ValueError):
    """Stand in for the optional SDK, including its original reason-less exception."""


def _action(reason: str) -> InvalidDialogueAction:
    error = InvalidDialogueAction(f"Unverified dialogue action: {reason}")
    error.reason = reason
    return error


@pytest.fixture(autouse=True)
def sdk_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        sys.modules,
        "jiuwen_memory.construction.message_role",
        SimpleNamespace(InvalidDialogueAction=InvalidDialogueAction),
    )


def _seed(key: str, role: str) -> MemorySeed:
    return MemorySeed(
        key=key,
        scope=DatasetScope(org="test", user="sample"),
        content="[assistant]: private input",
        metadata={"role": role, "turn_id": key, "session_id": "session"},
        source_session_id="session",
    )


def _context(path: Path) -> HistoryJobContext:
    (path / "api_audit.jsonl").touch()
    return HistoryJobContext(
        class_payload={"source_id": "longmemeval"},
        history=SimpleNamespace(history_id="history"),
        scope=DatasetScope(org="test", user="sample"),
        sample_id=1,
        output_dir=path,
    )


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (InvalidDialogueAction("Unverified dialogue action"), "unverified_dialogue_action"),
        (_action("unresolved_acknowledgement"), "unresolved_acknowledgement"),
        (_action("invalid_recheck"), "invalid_recheck"),
        (_action("missing_forget_context"), "missing_forget_context"),
    ],
)
def test_assistant_rejection_does_not_block_later_adds(
    tmp_path: Path, error: Exception, reason: str
) -> None:
    sut = Mock()
    sut.add.side_effect = [[SimpleNamespace(id="first")], error, [SimpleNamespace(id="last")]]
    seeds = [_seed("a", "user"), _seed("b", "assistant"), _seed("c", "user")]
    turns, timing, _ = _ingest_jiuwen_seeds(EvalHarness(sut=sut), seeds, _context(tmp_path))
    assert sut.add.call_count == 3
    assert [turn["event_id"] for turn in turns] == list(timing) == ["a", "b", "c"]
    assert turns[1]["state"] == "rejected"
    assert turns[1]["error_class"] == "InvalidDialogueAction"
    assert turns[1]["reason"] == reason
    assert "private input" not in json.dumps(turns)


@pytest.mark.parametrize(
    ("role", "error"),
    [
        ("user", InvalidDialogueAction("Unverified dialogue action")),
        ("session", InvalidDialogueAction("Unverified dialogue action")),
        ("assistant", ValueError("Unverified dialogue action")),
        ("assistant", InvalidDialogueAction("Invalid dialogue action source or text")),
        ("assistant", _action("acknowledgement_prefix_mismatch")),
        ("assistant", _action("unresolved_previous_turn")),
        ("assistant", _action("text_not_in_source")),
        ("assistant", _action("unknown")),
        ("assistant", TimeoutError()),
        ("assistant", OSError("unknown commit")),
    ],
)
def test_other_failures_still_abort(tmp_path: Path, role: str, error: Exception) -> None:
    sut = Mock()
    sut.add.side_effect = error
    with pytest.raises(type(error)) as raised:
        _ingest_jiuwen_seeds(
            EvalHarness(sut=sut), [_seed("a", role), _seed("b", "user")], _context(tmp_path)
        )
    assert raised.value is error
    sut.add.assert_called_once()
    assert json.loads((tmp_path / "add_metrics.json").read_text())["status"] == "failed"


def test_conflicting_sdk_message_role_is_not_an_assistant_rejection(tmp_path: Path) -> None:
    sut = Mock()
    sut.add.side_effect = InvalidDialogueAction("Unverified dialogue action")
    seed = _seed("a", "assistant")
    seed.metadata["message_role"] = "user"
    with pytest.raises(InvalidDialogueAction):
        _ingest_jiuwen_seeds(EvalHarness(sut=sut), [seed], _context(tmp_path))


def test_uninstrumented_harness_never_silently_skips_an_add() -> None:
    sut = Mock()
    sut.add.side_effect = InvalidDialogueAction("Unverified dialogue action")
    with pytest.raises(InvalidDialogueAction):
        EvalHarness(sut=sut).ingest([_seed("a", "assistant")])
