"""Unit tests for the mem0 bench backend (kit venv, no live mem0/Qdrant).

The ``mem0`` package is only importable in the mem0 venv; the backend module
must therefore import cleanly in the kit venv (lazy mem0 import) so these
tests exercise the config builder, collection-name assertions, event-metadata
/ search-row mappings, and the client-pool lease lifecycle with a faked
``mem0.Memory``.
"""

from __future__ import annotations

import sys
import threading
import types
from collections.abc import Callable
from typing import Any

import pytest

from mem_eval.common.contracts.benchmark import HistoryEvent
from mem_eval.common.contracts.sut import (
    AddRequest,
    BuildState,
    ProvenanceStatus,
    SearchRequest,
    SUTScope,
)
from mem_eval_workbench.bench.backends import mem0 as mem0_backend

GATEWAY_URL = "http://127.0.0.1:8101/v1"
STORE_ID = "a" * 64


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


# ---------------------------------------------------------------------------
# Faked mem0.Memory + bounded client pool / lease lifecycle (B8)
# ---------------------------------------------------------------------------


class _FakeMem0Tracker:
    """Shared fake store and call accounting for one test's Memory clients."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.clients: list[Any] = []
        self.rows: list[dict[str, Any]] = []
        self.next_id = 0
        self.search_hook: Callable[[], object] | None = None
        self.search_error: Exception | None = None
        self.delete_all_noop = False
        self.active_searches = 0
        self.max_active_searches = 0

    def memory_class(self) -> type:
        tracker = self

        class FakeMemory:
            def __init__(self, config: dict[str, Any]) -> None:
                self.config = config
                self.closed = False
                self.close_calls = 0
                with tracker.lock:
                    tracker.clients.append(self)

            @classmethod
            def from_config(cls, config: dict[str, Any]) -> Any:
                return cls(config)

            def add(self, messages: list[dict[str, str]], **kwargs: Any) -> dict[str, Any]:
                with tracker.lock:
                    tracker.next_id += 1
                    row = {
                        "id": f"mem-{tracker.next_id}",
                        "memory": messages[0]["content"],
                        "metadata": dict(kwargs.get("metadata") or {}),
                    }
                    tracker.rows.append(row)
                    return {"results": [dict(row)]}

            def search(self, query: str, top_k: int, filters: dict[str, Any]) -> dict[str, Any]:
                del query, filters
                with tracker.lock:
                    tracker.active_searches += 1
                    if tracker.active_searches > tracker.max_active_searches:
                        tracker.max_active_searches = tracker.active_searches
                    hook = tracker.search_hook
                    error = tracker.search_error
                try:
                    if hook is not None:
                        hook()
                    if error is not None:
                        raise error
                    with tracker.lock:
                        rows = [dict(row) for row in tracker.rows[:top_k]]
                    return {"results": rows}
                finally:
                    with tracker.lock:
                        tracker.active_searches -= 1

            def get_all(self, filters: dict[str, Any], top_k: int) -> dict[str, Any]:
                del filters
                with tracker.lock:
                    return {"results": [dict(row) for row in tracker.rows[:top_k]]}

            def delete_all(self, user_id: str) -> None:
                del user_id
                if tracker.delete_all_noop:
                    return
                with tracker.lock:
                    tracker.rows.clear()

            def close(self) -> None:
                with tracker.lock:
                    self.close_calls += 1
                    self.closed = True

        return FakeMemory


def _scope(store_id: str = STORE_ID) -> SUTScope:
    return SUTScope(
        run_id="run-b8",
        history_id="hist-b8",
        store_id=store_id,
        store_attempt=0,
        method_fingerprint="b" * 64,
        deployment_id="dep-b8",
    )


def _add_request(event_id: str = "D1:7", store_id: str = STORE_ID) -> AddRequest:
    return AddRequest(
        scope=_scope(store_id),
        request_id="req-b8",
        event=_event(event_id=event_id),
        history_payload_sha256="c" * 64,
    )


def _search_request(top_n: int = 1, store_id: str = STORE_ID) -> SearchRequest:
    return SearchRequest(
        store_id=store_id,
        query_id="q-b8",
        retrieval_execution_id="re-b8",
        question="Where did Alice stay?",
        top_n=top_n,
    )


def _backend_with_fake_mem0(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[mem0_backend.Mem0SUTBackend, _FakeMem0Tracker]:
    tracker = _FakeMem0Tracker()
    module = types.ModuleType("mem0")
    module.Memory = tracker.memory_class()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mem0", module)
    backend = mem0_backend.Mem0SUTBackend(collection="bench_mem0_sut", gateway_url=GATEWAY_URL)
    return backend, tracker


def test_sequential_requests_from_fresh_threads_reuse_one_pool_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, tracker = _backend_with_fake_mem0(monkeypatch)
    try:
        backend.create(_scope())
        backend.add(_add_request())
        errors: list[Exception] = []

        def run_search() -> None:
            try:
                result = backend.search(_search_request())
                assert result.items[0].source_event_ids == ("D1:7",)
            except Exception as error:
                errors.append(error)

        for _ in range(50):
            thread = threading.Thread(target=run_search)
            thread.start()
            thread.join(timeout=10)
            assert not thread.is_alive()
        assert errors == []
        assert len(tracker.clients) == 1
        assert len(tracker.clients) <= mem0_backend.CLIENT_POOL_CAPACITY
    finally:
        backend.close()


def test_64_concurrent_searches_use_multiple_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    backend, tracker = _backend_with_fake_mem0(monkeypatch)
    try:
        backend.create(_scope())
        backend.add(_add_request())
        workers = 64
        barrier = threading.Barrier(workers, timeout=30)
        tracker.search_hook = barrier.wait
        results: list[Any] = []
        errors: list[Exception] = []

        def run_search() -> None:
            try:
                results.append(backend.search(_search_request()))
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=run_search) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        assert len(results) == workers
        assert all(result.returned_count == 1 for result in results)
        assert all(result.items[0].source_event_ids == ("D1:7",) for result in results)
        assert tracker.max_active_searches == workers
        assert workers <= len(tracker.clients) <= mem0_backend.CLIENT_POOL_CAPACITY
    finally:
        backend.close()


def test_pool_capacity_caps_clients_under_excess_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Capacity is enforced and a waiting request is woken on release.

    Deterministically pins the over-capacity state: two calls hold both
    leased clients; a third request is observed blocking in ``Condition.wait``
    (capacity check hit); only after releasing the first two may it finish.
    Catches both an ignored capacity check (the third request would create a
    client and never wait) and a missing release notify (the third request
    would stay blocked).
    """
    monkeypatch.setattr(mem0_backend, "CLIENT_POOL_CAPACITY", 2)
    backend, tracker = _backend_with_fake_mem0(monkeypatch)
    pool = backend._pool
    waiting = threading.Event()
    original_wait = pool._cond.wait

    def spy_wait(timeout: float | None = None) -> bool:
        waiting.set()
        return original_wait(timeout)

    monkeypatch.setattr(pool._cond, "wait", spy_wait)
    release = threading.Event()
    both_entered = threading.Event()
    hook_lock = threading.Lock()
    entered = 0

    def search_hook() -> None:
        nonlocal entered
        with hook_lock:
            entered += 1
            my_index = entered
            if entered == 2:
                both_entered.set()
        if my_index <= 2 and not release.wait(timeout=15):
            raise TimeoutError("capacity gate was not released")

    tracker.search_hook = search_hook
    errors: list[Exception] = []

    def run_search() -> None:
        try:
            assert backend.search(_search_request()).returned_count == 1
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=run_search, daemon=True) for _ in range(3)]
    try:
        backend.create(_scope())
        backend.add(_add_request())
        threads[0].start()
        threads[1].start()
        assert both_entered.wait(timeout=15), "two requests did not hold both clients"
        assert len(tracker.clients) == 2
        assert tracker.max_active_searches == 2

        threads[2].start()
        assert waiting.wait(timeout=10), "third request never waited for a free client"
        assert len(tracker.clients) == 2
        assert tracker.max_active_searches == 2

        release.set()
        for thread in threads:
            thread.join(timeout=10)
        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        assert tracker.max_active_searches == 2
        assert len(tracker.clients) == 2
    finally:
        release.set()
        pool._cond.acquire()
        pool._cond.notify_all()
        pool._cond.release()
        for thread in threads:
            thread.join(timeout=5)
        backend.close()


def test_close_closes_every_idle_client(monkeypatch: pytest.MonkeyPatch) -> None:
    backend, tracker = _backend_with_fake_mem0(monkeypatch)
    workers = 8
    barrier = threading.Barrier(workers, timeout=15)
    tracker.search_hook = barrier.wait
    errors: list[Exception] = []

    def run_search() -> None:
        try:
            backend.search(_search_request())
        except Exception as error:
            errors.append(error)

    try:
        backend.create(_scope())
        backend.add(_add_request())
        threads = [threading.Thread(target=run_search) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        created = list(tracker.clients)
        assert len(created) == workers
        assert all(not client.closed for client in created)
        backend.close()
        assert all(client.closed for client in created)
        assert [client.close_calls for client in created] == [1] * workers
        backend.close()
        assert [client.close_calls for client in created] == [1] * workers
    finally:
        backend.close()


def test_search_error_releases_leased_client(monkeypatch: pytest.MonkeyPatch) -> None:
    backend, tracker = _backend_with_fake_mem0(monkeypatch)
    try:
        backend.create(_scope())
        backend.add(_add_request())
        tracker.search_error = RuntimeError("boom")
        with pytest.raises(RuntimeError, match="boom"):
            backend.search(_search_request())
        assert tracker.active_searches == 0
        tracker.search_error = None
        result = backend.search(_search_request())
        assert result.returned_count == 1
        assert len(tracker.clients) == 1
        assert tracker.active_searches == 0
    finally:
        backend.close()


def test_protocol_add_search_delete_restores_dia_id_and_resets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, tracker = _backend_with_fake_mem0(monkeypatch)
    try:
        created = backend.create(_scope())
        assert created.store_id == STORE_ID
        assert created.accepted_events == 0

        receipt = backend.add(_add_request(event_id="D1:7"))
        assert receipt.accepted is True
        assert receipt.event_id == "D1:7"
        assert receipt.native_ids == ("mem-1",)
        assert tracker.rows[0]["metadata"]["dia_id"] == "D1:7"

        result = backend.search(_search_request(top_n=5))
        assert result.returned_count == 1
        assert result.native_returned_count == 1
        assert result.items[0].source_event_ids == ("D1:7",)
        assert result.items[0].provenance_status is ProvenanceStatus.SUPPORTED
        assert result.shortfall_reason is not None
        assert "1 of 5" in result.shortfall_reason

        sealed = backend.seal(STORE_ID)
        assert sealed.input_closed is True
        assert sealed.build_state is BuildState.COMPLETED
        status = backend.status(STORE_ID)
        assert status.accepted_events == 1
        assert status.completed_operations == 1

        backend.delete(STORE_ID)
        assert tracker.rows == []
        reset = backend.status(STORE_ID)
        assert reset.input_closed is False
        assert reset.build_state is BuildState.RUNNING
        assert reset.accepted_events == 0
        assert reset.completed_operations == 0
        assert len(tracker.clients) == 1
    finally:
        backend.close()


def test_delete_fails_when_zero_count_assertion_sees_residue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, tracker = _backend_with_fake_mem0(monkeypatch)
    tracker.delete_all_noop = True
    try:
        backend.create(_scope())
        backend.add(_add_request())
        with pytest.raises(RuntimeError, match="reset failed: 1 memories left"):
            backend.delete(STORE_ID)
        assert len(tracker.clients) == 1
        tracker.delete_all_noop = False
        backend.delete(STORE_ID)
        assert tracker.rows == []
        assert len(tracker.clients) == 1
    finally:
        backend.close()
