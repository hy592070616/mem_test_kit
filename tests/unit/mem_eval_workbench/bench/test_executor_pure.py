"""Targeted unit tests for executor_sut pure helpers and write_bimodal."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any

from mem_eval.common.contracts.benchmark import HistoryEvent
from mem_eval.common.contracts.sut import AddRequest, SearchRequest, SUTScope
from mem_eval_workbench.bench import executor_stats, executor_sut

STORE_ID = "e972f83f5f863dfa27ec66f534b6232d6c8a07c95bb7dabd7a8fbea1812263c3"
METHOD_FINGERPRINT = "afc8a86e75668b85173e44577c297f6a386ae9165c92f1b55d0e6d997708eb9c"
PAYLOAD_SHA256 = "28843abd62028eab639e5150d89cc3e1fafb331f7d86eea8aa478dda6b165163"
TEXT = "Alice met Bob at the coffee shop."


def _params(run_id: str = "run-7", system: str = "mem0") -> SimpleNamespace:
    return SimpleNamespace(run_id=run_id, system=system)


def _turn(**overrides: Any) -> dict[str, Any]:
    turn: dict[str, Any] = {
        "dia_id": "D1:3",
        "session": "1",
        "speaker": "Alice",
        "text": TEXT,
        "event_time": "2026-01-02T03:04:05Z",
    }
    turn.update(overrides)
    return turn


def test_make_scope_sets_every_field() -> None:
    scope = executor_sut.make_scope(_params(), STORE_ID)
    assert isinstance(scope, SUTScope)
    assert scope.run_id == "run-7"
    assert scope.history_id == "bench-run-7"
    assert scope.store_id == STORE_ID
    assert scope.store_attempt == 0
    assert scope.method_fingerprint == METHOD_FINGERPRINT
    assert scope.deployment_id == "bench-run-7"
    assert executor_sut.METHOD_FINGERPRINT == METHOD_FINGERPRINT
    assert hashlib.sha256(b"mem-eval-bench-executor-v1").hexdigest() == METHOD_FINGERPRINT


def test_store_id_for_exact_sha256_value() -> None:
    actual = executor_sut.store_id_for(_params(), "level-4")
    assert actual == STORE_ID
    assert actual == hashlib.sha256(b"run-7:mem0:level-4").hexdigest()
    assert executor_sut.store_id_for(_params(system="memos"), "level-4") != STORE_ID


def test_turn_event_maps_turn_fields() -> None:
    event = executor_sut.turn_event(_turn())
    assert isinstance(event, HistoryEvent)
    assert event.event_id == "D1:3"
    assert event.turn_id == "D1:3"
    assert event.session_id == "1"
    assert event.role == "Alice"
    assert event.content == TEXT
    assert event.timestamp == "2026-01-02T03:04:05Z"
    assert event.assets == ()
    assert dict(event.metadata) == {}

    missing_time = {key: value for key, value in _turn().items() if key != "event_time"}
    assert executor_sut.turn_event(missing_time).timestamp is None
    numeric = executor_sut.turn_event(_turn(dia_id=123, session=4))
    assert (numeric.event_id, numeric.turn_id, numeric.session_id) == ("123", "123", "4")


def test_make_add_request_fields_and_payload_sha256() -> None:
    scope = executor_sut.make_scope(_params(), STORE_ID)
    request = executor_sut.make_add_request(scope, "add-17", _turn())
    assert isinstance(request, AddRequest)
    assert request.scope is scope
    assert request.request_id == "add-17"
    assert request.event == executor_sut.turn_event(_turn())
    assert request.event.event_id == "D1:3"
    assert request.history_payload_sha256 == PAYLOAD_SHA256
    assert request.history_payload_sha256 == hashlib.sha256(TEXT.encode()).hexdigest()


def test_make_search_request_fields() -> None:
    request = executor_sut.make_search_request(STORE_ID, "qa-3", "Where did Alice go?", 25)
    assert isinstance(request, SearchRequest)
    assert request.store_id == STORE_ID
    assert request.query_id == "qa-3"
    assert request.retrieval_execution_id == "re-qa-3"
    assert request.question == "Where did Alice go?"
    assert request.top_n == 25
    assert request.question_time_ms is None


def test_write_bimodal_sample_size_gate() -> None:
    assert executor_stats.write_bimodal({"n": 19, "p50": 10.0, "p90": 100.0}) is False
    assert executor_stats.write_bimodal({"n": 20, "p50": 10.0, "p90": 100.0}) is True
    assert executor_stats.write_bimodal({"n": 50, "p50": 10.0, "p90": 100.0}) is True


def test_write_bimodal_ratio_threshold_is_strict() -> None:
    assert executor_stats.write_bimodal({"n": 20, "p50": 10.0, "p90": 25.0}) is False
    assert executor_stats.write_bimodal({"n": 20, "p50": 10.0, "p90": 25.001}) is True
    assert executor_stats.write_bimodal({"n": 20, "p50": 10.0, "p90": 5.0}) is False


def test_write_bimodal_rejects_missing_or_invalid_inputs() -> None:
    assert executor_stats.write_bimodal({"n": 20, "p50": 0.0, "p90": 100.0}) is False
    assert executor_stats.write_bimodal({"n": 20, "p50": -5.0, "p90": 100.0}) is False
    assert executor_stats.write_bimodal({"n": 20, "p50": None, "p90": 100.0}) is False
    assert executor_stats.write_bimodal({"n": 20, "p50": 10.0, "p90": None}) is False
    assert executor_stats.write_bimodal({"p50": 10.0, "p90": 100.0}) is False
    assert executor_stats.write_bimodal({"n": 20.0, "p50": 10.0, "p90": 100.0}) is False
    assert executor_stats.write_bimodal({"n": "20", "p50": 10.0, "p90": 100.0}) is False
