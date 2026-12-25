"""Unit tests for the pure (stdlib-only) parts of the mem0 bench backend.

The ``mem0`` package is only importable in the mem0 venv; the backend module
must therefore import cleanly in the kit venv (lazy mem0 import) so these
tests exercise the config builder, collection-name assertions and the
event-metadata / search-row mappings without a live mem0 installation.
"""

from __future__ import annotations

import sys

import pytest

from mem_eval.common.contracts.benchmark import HistoryEvent
from mem_eval.common.contracts.sut import ProvenanceStatus
from mem_eval_workbench.bench.backends import mem0 as mem0_backend

GATEWAY_URL = "http://127.0.0.1:8101/v1"


def _event(
    event_id: str = "s1_3",
    session_id: str = "1",
    turn_id: str = "t3",
    timestamp: str | None = "2023-05-08T14:00:00+00:00",
) -> HistoryEvent:
    return HistoryEvent(
        event_id=event_id,
        turn_id=turn_id,
        session_id=session_id,
        role="user",
        content="Alice stayed at a small hotel near the Prado museum.",
        timestamp=timestamp,
    )


def test_module_imports_without_mem0_package() -> None:
    """The backend module must never import mem0 at module scope."""
    assert "mem0" not in sys.modules


def test_build_config_shape() -> None:
    config = mem0_backend.build_config(collection="bench_mem0_sut", gateway_url=GATEWAY_URL)

    vector_store = config["vector_store"]
    assert vector_store["provider"] == "qdrant"
    assert vector_store["config"] == {
        "host": "127.0.0.1",
        "port": 6333,
        "collection_name": "bench_mem0_sut",
        "embedding_model_dims": 1024,
        "on_disk": True,
    }

    embedder = config["embedder"]
    assert embedder["provider"] == "openai"
    assert embedder["config"] == {
        "model": "bge-m3",
        "api_key": "sk-bench",
        "openai_base_url": GATEWAY_URL,
    }
    # No embedding_dims here: mem0 would forward OpenAI's `dimensions`
    # parameter, which the bge-m3 gateway does not implement.
    assert "embedding_dims" not in embedder["config"]

    llm = config["llm"]
    assert llm["provider"] == "openai"
    assert llm["config"]["model"] == "stub"
    assert llm["config"]["openai_base_url"] == GATEWAY_URL

    assert "history_db_path" not in config


def test_build_config_history_db_isolation() -> None:
    config = mem0_backend.build_config(
        collection="bench_mem0_sut",
        gateway_url=GATEWAY_URL,
        history_db_path="/tmp/run-42/history.db",
    )
    assert config["history_db_path"] == "/tmp/run-42/history.db"


def test_forbidden_collection_rejected() -> None:
    """The /opt/bench legacy collection name must never pass config build."""
    with pytest.raises(ValueError, match="reserved by the /opt/bench mem0 stack"):
        mem0_backend.build_config(collection="bench_mem0", gateway_url=GATEWAY_URL)
    with pytest.raises(ValueError, match="non-empty bench collection name"):
        mem0_backend.build_config(collection="", gateway_url=GATEWAY_URL)
    with pytest.raises(ValueError, match="non-empty bench collection name"):
        mem0_backend.build_config(collection="   ", gateway_url=GATEWAY_URL)


def test_validate_collection_name_direct() -> None:
    mem0_backend.validate_collection_name("bench_mem0_task14")
    with pytest.raises(ValueError):
        mem0_backend.validate_collection_name("bench_mem0")


def test_event_metadata_carries_dia_id_provenance() -> None:
    metadata = mem0_backend.event_metadata(_event())
    assert metadata == {
        "dia_id": "s1_3",
        "session_id": "1",
        "turn_id": "t3",
        "event_time": "2023-05-08T14:00:00+00:00",
    }


def test_event_metadata_drops_none_values() -> None:
    metadata = mem0_backend.event_metadata(_event(timestamp=None))
    assert "event_time" not in metadata
    assert metadata["dia_id"] == "s1_3"


def test_event_metadata_never_collides_with_mem0_payload_keys() -> None:
    """dia_id/session_id/turn_id/event_time must survive mem0's payload merge."""
    reserved = {
        "data",
        "hash",
        "created_at",
        "updated_at",
        "text_lemmatized",
        "user_id",
        "agent_id",
        "run_id",
        "actor_id",
        "role",
        "attributed_to",
        "expiration_date",
        "metadata",
    }
    for timestamp in (None, "2023-05-08T14:00:00+00:00"):
        assert reserved.isdisjoint(mem0_backend.event_metadata(_event(timestamp=timestamp)))


def _search_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": "0d1d3f7a-1111-2222-3333-444455556666",
        "memory": "Alice stayed near the Prado museum.",
        "metadata": {"dia_id": "s1_3", "session_id": "1", "turn_id": "t3"},
        "score": 0.83,
    }
    row.update(overrides)
    return row


def test_row_to_evidence_restores_full_row() -> None:
    evidence = mem0_backend.row_to_evidence(_search_row())
    assert evidence.native_id == "0d1d3f7a-1111-2222-3333-444455556666"
    assert evidence.content == "Alice stayed near the Prado museum."
    assert evidence.score == pytest.approx(0.83)
    assert evidence.source_event_ids == ("s1_3",)
    assert evidence.source_session_ids == ("1",)
    assert evidence.provenance_status is ProvenanceStatus.SUPPORTED


def test_row_to_evidence_without_session_still_restores_dia_id() -> None:
    row = _search_row(metadata={"dia_id": "s1_9"})
    evidence = mem0_backend.row_to_evidence(row)
    assert evidence.source_event_ids == ("s1_9",)
    assert evidence.source_session_ids == ()


def test_row_to_evidence_rejects_missing_metadata() -> None:
    with pytest.raises(RuntimeError, match="dia_id unrestorable"):
        mem0_backend.row_to_evidence(_search_row(metadata=None))


def test_row_to_evidence_rejects_lost_dia_id() -> None:
    """Text-only fallback must be refused, not silently degraded."""
    with pytest.raises(RuntimeError, match="refusing text-only fallback"):
        mem0_backend.row_to_evidence(_search_row(metadata={"turn_id": "t3"}))


def test_row_to_evidence_rejects_missing_core_fields() -> None:
    row = _search_row()
    del row["memory"]
    with pytest.raises(RuntimeError, match="missing field"):
        mem0_backend.row_to_evidence(row)


def test_rows_from_response_accepts_both_shapes() -> None:
    rows = [_search_row(), _search_row(metadata={"dia_id": "s1_4"})]
    assert mem0_backend.rows_from_response({"results": rows}) == rows
    assert mem0_backend.rows_from_response(rows) == rows
    assert mem0_backend.rows_from_response({"results": []}) == []


def test_rows_from_response_rejects_bogus_containers() -> None:
    with pytest.raises(RuntimeError, match="unexpected mem0 row container"):
        mem0_backend.rows_from_response("results")
    with pytest.raises(RuntimeError, match="unexpected mem0 row type"):
        mem0_backend.rows_from_response({"results": ["not-a-mapping"]})


def test_build_arg_parser_defaults() -> None:
    args = mem0_backend.build_arg_parser().parse_args([])
    assert args.host == "127.0.0.1"
    assert args.port == 0
    assert args.gateway_url == "http://127.0.0.1:8101/v1"
    assert args.collection == "bench_mem0_sut"
    assert args.user_id == "bench_mem0_sut"
    assert args.run_dir is None
    assert args.token == ""


def test_reset_residue_env_constant_is_stable() -> None:
    """The QA injection switch is part of the backend's tested surface."""
    assert mem0_backend._RESET_RESIDUE_ENV == "MEM0_BENCH_INJECT_RESET_RESIDUE"
