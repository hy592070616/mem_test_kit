"""Unit tests for the MemOS bench backend pure parts (kit venv, no sockets).

Covers: config assertions (the async_mode refusal), payload builders for the
/product endpoints, the Qdrant user filter, response mappers (full-scan id
extraction, total_nodes, dia_id restore from flattened metadata), and the
backend lifecycle over a faked transport (receipt mapping, status dict with
arm counters, provenance downgrade when info is lost, full reset assertions).
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any

import pytest

from mem_eval.common.contracts.sut import SUTScope
from mem_eval_workbench.bench.backends import memos

STORE_ID = "a" * 64

# Real MemOS 2.0.36 filter-mode delete response: graph nodes are removed, then
# the NaiveMemCube.pref_mem AttributeError makes the handler report failure.
MEMOS_FAILURE_DELETE_RESPONSE = {
    "code": 200,
    "message": "Failed to delete memories",
    "data": {"status": "failure"},
}


class FakeTransport:
    """Records MemOS/Qdrant POSTs and returns canned per-path responses.

    A response value may be a single dict, an Exception, or a list of those
    consumed in order (one per call to that path).
    """

    def __init__(
        self,
        memos_responses: Mapping[str, Any] | None = None,
        qdrant_count: int = 0,
    ) -> None:
        self.memos_calls: list[tuple[str, dict[str, Any]]] = []
        self.qdrant_calls: list[tuple[str, dict[str, Any]]] = []
        self.qdrant_count = qdrant_count
        self.memos_responses: dict[str, Any] = dict(memos_responses or {})

    def _next(self, path: str) -> Any:
        value = self.memos_responses[path]
        if isinstance(value, list):
            return value.pop(0)
        return value

    def memos_post(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        self.memos_calls.append((path, dict(payload)))
        if path in self.memos_responses:
            value = self._next(path)
            if isinstance(value, Exception):
                raise value
            return dict(value)
        return {"code": 200, "message": "ok", "data": None}

    def qdrant_post(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        self.qdrant_calls.append((path, dict(payload)))
        if path.endswith("/points/count"):
            return {"result": {"count": self.qdrant_count}, "status": "ok"}
        return {"result": {"operation_id": 1, "status": "completed"}, "status": "ok"}


def _bare_backend(config: memos.MemOSBackendConfig) -> memos.MemOSBackend:
    """Build a MemOSBackend without __init__'s cube-ensure HTTP roundtrip."""
    backend = memos.MemOSBackend.__new__(memos.MemOSBackend)
    backend.config = config
    backend._local = threading.local()
    backend._lock = threading.Lock()
    backend._stores = {}
    return backend


def make_backend(
    transport: FakeTransport,
    cube: str = "bench-memos-cube",
    user_id: str = "bench-memos",
) -> memos.MemOSBackend:
    """Build a MemOSBackend with the HTTP layer replaced by the fake transport."""
    backend = _bare_backend(memos.MemOSBackendConfig(cube=cube, user_id=user_id))
    backend._memos_post = transport.memos_post  # type: ignore[method-assign]
    backend._qdrant_post = transport.qdrant_post  # type: ignore[method-assign]
    return backend


def _scope() -> SUTScope:
    return SUTScope(
        run_id="run-1",
        history_id="hist-1",
        store_id=STORE_ID,
        store_attempt=0,
        method_fingerprint="b" * 64,
        deployment_id="dep-1",
    )


def _build_add_request(event_id: str = "D1:2", store_id: str = STORE_ID) -> Any:
    from mem_eval.common.contracts.benchmark import HistoryEvent
    from mem_eval.common.contracts.sut import AddRequest

    event = HistoryEvent(
        event_id=event_id,
        turn_id="t-1",
        session_id="s-1",
        role="user",
        content="Alice went to Spain last summer.",
        timestamp=None,
    )
    return AddRequest(
        scope=_scope_for(store_id),
        request_id="req-1",
        event=event,
        history_payload_sha256="c" * 64,
    )


def _scope_for(store_id: str) -> SUTScope:
    return SUTScope(
        run_id="run-1",
        history_id="hist-1",
        store_id=store_id,
        store_attempt=0,
        method_fingerprint="b" * 64,
        deployment_id="dep-1",
    )


def _build_search_request(top_n: int = 10, store_id: str = STORE_ID) -> Any:
    from mem_eval.common.contracts.sut import SearchRequest

    return SearchRequest(
        store_id=store_id,
        query_id="q-1",
        retrieval_execution_id="re-1",
        question="Where did Alice go?",
        top_n=top_n,
    )


def search_body(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {"code": 200, "data": {"text_mem": [{"memories": items, "total_nodes": len(items)}]}}


def mem_item(memory_id: str, memory: str, metadata: dict[str, Any]) -> dict[str, Any]:
    return {"id": memory_id, "memory": memory, "metadata": metadata, "ref_id": "[x]"}


# --------------------------------------------------------------------------
# Config assertions
# --------------------------------------------------------------------------


def test_config_rejects_async_mode() -> None:
    with pytest.raises(memos.ConfigError, match="async_mode"):
        memos.MemOSBackendConfig(async_mode="async")


def test_config_accepts_sync_mode() -> None:
    config = memos.MemOSBackendConfig()
    assert config.async_mode == "sync"
    assert config.api_base == "http://127.0.0.1:8000"
    assert config.qdrant_base == "http://127.0.0.1:6335"
    assert config.cube == "bench-memos-cube"
    assert config.user_id == "bench-memos"


def test_config_rejects_empty_cube_and_bad_urls() -> None:
    with pytest.raises(memos.ConfigError, match="cube"):
        memos.MemOSBackendConfig(cube=" ")
    with pytest.raises(memos.ConfigError, match="user_id"):
        memos.MemOSBackendConfig(user_id="")
    with pytest.raises(memos.ConfigError, match="api_base"):
        memos.MemOSBackendConfig(api_base="127.0.0.1:8000")
    with pytest.raises(memos.ConfigError, match="timeout"):
        memos.MemOSBackendConfig(timeout_seconds=0)


# --------------------------------------------------------------------------
# Payload builders
# --------------------------------------------------------------------------


def test_build_add_payload_shape() -> None:
    payload = memos.build_add_payload(
        "bench-memos", "bench-memos-cube", "some text", "D3:4", "bench"
    )
    assert payload == {
        "user_id": "bench-memos",
        "writable_cube_ids": ["bench-memos-cube"],
        "messages": [{"role": "user", "content": "some text"}],
        "async_mode": "sync",
        "mode": "fast",
        "session_id": "bench",
        "info": {"dia_id": "D3:4"},
    }


def test_build_search_payload_shape() -> None:
    payload = memos.build_search_payload("question", "bench-memos", "bench-memos-cube", 10)
    assert payload == {
        "query": "question",
        "user_id": "bench-memos",
        "readable_cube_ids": ["bench-memos-cube"],
        "top_k": 10,
        "mode": "fast",
        "relativity": 0,
        "dedup": "no",
        "rerank": False,
        "include_preference": False,
        "search_tool_memory": False,
        "include_skill_memory": False,
    }


def test_build_get_memory_and_delete_payloads() -> None:
    assert memos.build_get_memory_payload("cube-1", "user-1") == {
        "mem_cube_id": "cube-1",
        "user_id": "user-1",
        "include_preference": False,
        "include_tool_memory": False,
        "include_skill_memory": False,
    }
    assert memos.build_delete_memory_payload("cube-1", "user-1") == {
        "writable_cube_ids": ["cube-1"],
        "user_id": "user-1",
    }


def test_build_qdrant_user_filter_shape() -> None:
    flt = memos.build_qdrant_user_filter("bench-memos-cube", "bench-memos")
    assert flt == {
        "should": [
            {"key": "user_name", "match": {"value": "bench-memos-cube"}},
            {"key": "user_id", "match": {"value": "bench-memos"}},
        ]
    }


# --------------------------------------------------------------------------
# Response mappers
# --------------------------------------------------------------------------


def test_extract_memory_ids_flattens_all_buckets() -> None:
    body = {
        "code": 200,
        "data": {
            "text_mem": [
                {"memories": [{"id": "m1"}, {"id": "m2"}], "total_nodes": 2},
                {"memories": [{"id": "m3"}, {"no": "id"}, "junk"], "total_nodes": 1},
                {"memories": [], "total_nodes": 0},
            ]
        },
    }
    assert memos.extract_memory_ids(body) == ["m1", "m2", "m3"]


def test_extract_memory_ids_tolerates_missing_data() -> None:
    assert memos.extract_memory_ids({"code": 200, "data": None}) == []
    assert memos.extract_memory_ids({"data": {"text_mem": "not-a-list"}}) == []
    assert memos.extract_memory_ids({}) == []


def test_text_mem_total_nodes_uses_first_bucket() -> None:
    body = {
        "data": {
            "text_mem": [
                {"memories": [], "total_nodes": 7},
                {"memories": [], "total_nodes": 9},
            ]
        }
    }
    assert memos.text_mem_total_nodes(body) == 7
    assert memos.text_mem_total_nodes({"data": {"text_mem": []}}) == 0
    assert memos.text_mem_total_nodes({"data": {}}) == 0


def test_dia_id_from_metadata_top_level() -> None:
    assert memos.dia_id_from_metadata({"dia_id": "D1:2", "user_id": "u"}) == "D1:2"
    assert memos.dia_id_from_metadata({"dia_id": ""}) is None
    assert memos.dia_id_from_metadata({}) is None


def test_dia_id_from_metadata_tolerated_nested_info() -> None:
    assert memos.dia_id_from_metadata({"info": {"dia_id": "D2:9"}}) == "D2:9"
    assert memos.dia_id_from_metadata({"info": "not-a-dict"}) is None
    assert memos.dia_id_from_metadata({"info": {"dia_id": None}}) is None


def test_dia_id_never_uses_sources_or_text() -> None:
    metadata = {
        "dia_id": None,
        "sources": [{"dia_id": "D9:9"}],
        "memory": "event D4:5 happened",
    }
    assert memos.dia_id_from_metadata(metadata) is None


def test_parse_search_items_maps_id_memory_and_dia_id() -> None:
    body = search_body(
        [
            mem_item("m1", "memory one", {"dia_id": "D1:2"}),
            mem_item("m2", "memory two", {"info": {"dia_id": "D2:3"}}),
            mem_item("m3", "no dia", {}),
        ]
    )
    items = memos.parse_search_items(body)
    assert items == [
        {"id": "m1", "memory": "memory one", "dia_id": "D1:2"},
        {"id": "m2", "memory": "memory two", "dia_id": "D2:3"},
        {"id": "m3", "memory": "no dia", "dia_id": None},
    ]


def test_parse_search_items_skips_malformed_entries() -> None:
    body = search_body(
        [
            {"id": "m1", "memory": "ok", "metadata": {}},
            {"id": "", "memory": "no id"},
            {"id": "m2", "memory": ""},
            {"id": "m3"},
        ]
    )
    items = memos.parse_search_items(body)
    assert items == [{"id": "m1", "memory": "ok", "dia_id": None}]


# --------------------------------------------------------------------------
# Backend lifecycle over a fake transport
# --------------------------------------------------------------------------


def test_create_ensures_cube_and_registers_store() -> None:
    transport = FakeTransport()
    backend = make_backend(transport)
    status = backend.create(_scope())
    paths = [path for path, _ in transport.memos_calls]
    assert "/product/create_cube" in paths
    create_payload = dict(transport.memos_calls[paths.index("/product/create_cube")][1])
    assert create_payload == {
        "cube_name": "bench-memos-cube",
        "owner_id": "root",
        "cube_id": "bench-memos-cube",
    }
    assert status["store_id"] == STORE_ID
    assert status["build_state"] == "accepted"
    assert status["input_closed"] is False
    assert status["add"] == 0
    assert status["add_async"] == 0


def test_add_maps_receipt_and_counters() -> None:
    transport = FakeTransport(
        memos_responses={
            "/product/add": {"code": 200, "data": [{"memory": "m", "memory_id": "mid-1"}]}
        }
    )
    backend = make_backend(transport)
    backend.create(_scope())
    request = _build_add_request("D1:2")
    receipt = backend.add(request)
    assert receipt.request_id == "req-1"
    assert receipt.event_id == "D1:2"
    assert receipt.payload_sha256 == "c" * 64
    assert receipt.accepted is True
    assert receipt.state == "completed"
    assert receipt.native_ids == ("mid-1",)
    add_payload = dict(transport.memos_calls[-1][1])
    assert add_payload["info"] == {"dia_id": "D1:2"}
    assert add_payload["async_mode"] == "sync"
    status = backend.status(STORE_ID)
    assert status["accepted_events"] == 1
    assert status["completed_operations"] == 1
    assert status["add"] == 1
    assert status["add_async"] == 0
    assert status["build_state"] == "running"


def test_add_unknown_store_raises() -> None:
    backend = make_backend(FakeTransport())
    with pytest.raises(LookupError):
        backend.add(_build_add_request("D1:2", store_id="d" * 64))


def test_memos_post_raises_on_error_code() -> None:
    backend = _bare_backend(memos.MemOSBackendConfig())

    def fake_post(url: str, payload: Mapping[str, Any], timeout: float) -> dict[str, Any]:
        _ = url, payload, timeout
        return {"code": 500, "message": "bad"}

    backend._post = fake_post  # type: ignore[method-assign]
    with pytest.raises(memos.MemOSError, match="code 500"):
        backend._memos_post("/product/add", {})


def test_search_restores_dia_id_and_counts() -> None:
    transport = FakeTransport(
        memos_responses={
            "/product/search": search_body(
                [
                    mem_item("m1", "memory one", {"dia_id": "D1:2"}),
                    mem_item("m2", "memory two", {"dia_id": "D1:2"}),
                ]
            )
        }
    )
    backend = make_backend(transport)
    backend.create(_scope())
    backend.add(_build_add_request("D1:2"))
    result = backend.search(_build_search_request(top_n=10))
    assert result.returned_count == 2
    assert result.native_returned_count == 2
    assert result.mutation_revision == 1
    first, second = result.items
    assert first.source_event_ids == ("D1:2",)
    assert first.provenance_status.value == "supported"
    assert first.native_id == "m1"
    assert first.content == "memory one"
    assert first.score is None
    assert second.native_id == "m2"
    assert result.shortfall_reason is not None and "2 of 10" in result.shortfall_reason
    assert result.retrieval_wall_ms >= 0


def test_search_marks_effect_unavailable_when_info_lost() -> None:
    transport = FakeTransport(
        memos_responses={
            "/product/search": search_body(
                [
                    mem_item("m1", "memory one", {"dia_id": None, "sources": []}),
                    mem_item("m2", "event D5:5 text only", {}),
                ]
            )
        }
    )
    backend = make_backend(transport)
    backend.create(_scope())
    result = backend.search(_build_search_request(top_n=2))
    assert result.returned_count == 2
    for item in result.items:
        assert item.provenance_status.value == "unavailable"
        assert item.source_event_ids == ()


def test_search_truncates_to_top_n() -> None:
    transport = FakeTransport(
        memos_responses={
            "/product/search": search_body(
                [mem_item(f"m{i}", f"memory {i}", {"dia_id": f"D1:{i}"}) for i in range(5)]
            )
        }
    )
    backend = make_backend(transport)
    backend.create(_scope())
    result = backend.search(_build_search_request(top_n=2))
    assert result.returned_count == 2
    assert result.native_returned_count == 5
    assert result.shortfall_reason is None


def test_search_unknown_store_raises() -> None:
    backend = make_backend(FakeTransport())
    with pytest.raises(LookupError):
        backend.search(_build_search_request(store_id="d" * 64))


def test_seal_and_status_lifecycle() -> None:
    backend = make_backend(FakeTransport())
    backend.create(_scope())
    sealed = backend.seal(STORE_ID)
    assert sealed["input_closed"] is True
    assert sealed["build_state"] == "completed"
    assert backend.status(STORE_ID)["build_state"] == "completed"
    with pytest.raises(LookupError):
        backend.status("e" * 64)


def test_observations_is_empty() -> None:
    backend = make_backend(FakeTransport())
    assert list(backend.observations(STORE_ID)) == []


def test_delete_runs_full_reset_and_passes_assertions() -> None:
    empty_body = {"code": 200, "data": {"text_mem": [{"memories": [], "total_nodes": 0}]}}
    delete_body = {"code": 200, "message": "ok", "data": {"status": "success"}}
    transport = FakeTransport(
        memos_responses={
            "/product/delete_memory": delete_body,
            "/product/get_memory": empty_body,
        }
    )
    backend = make_backend(transport)
    backend.create(_scope())
    backend.delete(STORE_ID)
    paths = [path for path, _ in transport.memos_calls]
    delete_index = paths.index("/product/delete_memory")
    get_indexes = [index for index, path in enumerate(paths) if path == "/product/get_memory"]
    assert get_indexes
    assert delete_index < min(get_indexes)
    assert len(get_indexes) == 2
    delete_payload = dict(transport.memos_calls[delete_index][1])
    assert delete_payload == {
        "writable_cube_ids": ["bench-memos-cube"],
        "user_id": "bench-memos",
    }
    qdrant_delete_path = "/collections/neo4j_vec_db/points/delete?wait=true"
    qdrant_paths = [path for path, _ in transport.qdrant_calls]
    assert qdrant_delete_path in qdrant_paths
    qdrant_payload = dict(transport.qdrant_calls[qdrant_paths.index(qdrant_delete_path)][1])
    expected_filter = memos.build_qdrant_user_filter("bench-memos-cube", "bench-memos")
    assert qdrant_payload == {"filter": expected_filter}
    assert "/collections/neo4j_vec_db/points/count" in qdrant_paths


def test_delete_fails_when_memos_full_scan_not_zero() -> None:
    residual = search_body([mem_item("m9", "leftover", {"dia_id": "D1:9"})])
    transport = FakeTransport(
        memos_responses={
            "/product/delete_memory": MEMOS_FAILURE_DELETE_RESPONSE,
            "/product/get_memory": residual,
        }
    )
    backend = make_backend(transport)
    backend.create(_scope())
    with pytest.raises(memos.MemOSError, match="memories remain"):
        backend.delete(STORE_ID)
    paths = [path for path, _ in transport.memos_calls]
    assert paths.index("/product/delete_memory") < paths.index("/product/get_memory")


def test_delete_succeeds_on_memos_failure_status_when_state_clean() -> None:
    empty_body = {"code": 200, "data": {"text_mem": [{"memories": [], "total_nodes": 0}]}}
    transport = FakeTransport(
        memos_responses={
            "/product/delete_memory": MEMOS_FAILURE_DELETE_RESPONSE,
            "/product/get_memory": empty_body,
        }
    )
    backend = make_backend(transport)
    backend.create(_scope())
    backend.delete(STORE_ID)
    paths = [path for path, _ in transport.memos_calls]
    delete_index = paths.index("/product/delete_memory")
    get_indexes = [index for index, path in enumerate(paths) if path == "/product/get_memory"]
    assert get_indexes
    assert delete_index < min(get_indexes)
    assert len(get_indexes) == 2
    qdrant_paths = [path for path, _ in transport.qdrant_calls]
    assert "/collections/neo4j_vec_db/points/delete?wait=true" in qdrant_paths
    assert "/collections/neo4j_vec_db/points/count" in qdrant_paths


def test_delete_fails_when_qdrant_points_remain() -> None:
    empty_body = {"code": 200, "data": {"text_mem": [{"memories": [], "total_nodes": 0}]}}
    transport = FakeTransport(
        memos_responses={
            "/product/delete_memory": MEMOS_FAILURE_DELETE_RESPONSE,
            "/product/get_memory": empty_body,
        },
        qdrant_count=3,
    )
    backend = make_backend(transport)
    backend.create(_scope())
    with pytest.raises(memos.MemOSError, match="qdrant points remain"):
        backend.delete(STORE_ID)


def test_delete_fails_when_count_endpoint_nonzero() -> None:
    empty_scan = {"code": 200, "data": {"text_mem": [{"memories": [], "total_nodes": 4}]}}
    transport = FakeTransport(
        memos_responses={
            "/product/delete_memory": MEMOS_FAILURE_DELETE_RESPONSE,
            "/product/get_memory": empty_scan,
        }
    )
    backend = make_backend(transport)
    backend.create(_scope())
    with pytest.raises(memos.MemOSError, match="total_nodes"):
        backend.delete(STORE_ID)


def test_delete_removes_store_entry() -> None:
    empty_body = {"code": 200, "data": {"text_mem": [{"memories": [], "total_nodes": 0}]}}
    transport = FakeTransport(memos_responses={"/product/get_memory": empty_body})
    backend = make_backend(transport)
    backend.create(_scope())
    backend.delete(STORE_ID)
    with pytest.raises(LookupError):
        backend.status(STORE_ID)


def test_close_tolerates_missing_thread_session() -> None:
    backend = make_backend(FakeTransport())
    backend.close()


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def test_main_rejects_bad_config_before_serving() -> None:
    assert memos.main(["--api-base", "not-a-url"]) == 2
