"""Unit tests for the Agent Memory bench backend pure parts (kit venv).

Covers the config builder and its fixed bench shape, the config assertions
(including the forbidden reranker targets and the three-key rerank rule),
run-scoped naming, the worker-tag request_id format, the RetrievedItem ->
EvidenceItem mapping, and the backend protocol behaviour against a fake
MemoryAPI (counters, per-worker users, delete refusal for non-bench stores).
No jiuwen_memory import happens here — the backend gets fakes injected.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mem_eval.common.contracts.benchmark import HistoryEvent
from mem_eval.common.contracts.sut import (
    AddRequest,
    ProvenanceStatus,
    SearchRequest,
    StoreStatus,
    SUTScope,
)
from mem_eval_workbench.bench.backends import agent_memory
from mem_eval_workbench.bench.backends.agent_memory import (
    AgentMemoryBackend,
    AMSymbols,
    _evidence_from_item,
    _parse_event_time,
    parse_worker_tag,
)
from mem_eval_workbench.bench.backends.am_config import (
    ASYNC_ADD,
    BASE_USER,
    BENCH_ES_ENTITY_INDEX,
    BENCH_ES_PREFIX,
    BENCH_TEMPLATE_BODY,
    PER_WORKER_USER,
    SYNC_ADD,
    BackendOptions,
    assert_bench_config,
    bench_names,
    build_am_config,
    validate_options,
)

# ---- fixtures / helpers ----


def _hex(ch: str) -> str:
    return ch * 64


def _sut_scope(store_hex: str = "a") -> SUTScope:
    return SUTScope(
        run_id="task13-unit",
        history_id="hist-1",
        store_id=_hex(store_hex),
        store_attempt=0,
        method_fingerprint=_hex("b"),
        deployment_id="dep-1",
    )


def _add_request(scope: SUTScope, request_id: str = "req-1", event_id: str = "D1:1") -> AddRequest:
    event = HistoryEvent(
        event_id=event_id,
        turn_id="turn-1",
        session_id="session-1",
        role="user",
        content="Alice went to Paris last summer.",
        timestamp=None,
    )
    return AddRequest(
        scope=scope,
        request_id=request_id,
        event=event,
        history_payload_sha256=_hex("c"),
    )


def _search_request(store_hex: str = "a", top_n: int = 10) -> SearchRequest:
    return SearchRequest(
        store_id=_hex(store_hex),
        query_id="q-1",
        retrieval_execution_id="re-1",
        question="Where did Alice go?",
        top_n=top_n,
    )


@dataclass
class FakeScope:
    org: str = ""
    space: str = ""
    user: str = ""


class FakeRetrieverRerankerless:
    _reranker = None


class FakeRetriever:
    _reranker = None


class FakeEngine:
    _retriever = FakeRetriever()


class FakeAPI:
    """Duck-typed MemoryAPI recording every call the backend makes."""

    def __init__(self, items_by_user: dict[str, list[Any]] | None = None) -> None:
        self.add_calls: list[tuple[str, FakeScope, dict[str, Any]]] = []
        self.add_async_calls: list[tuple[str, FakeScope, dict[str, Any]]] = []
        self.search_calls: list[tuple[str, FakeScope, int]] = []
        self.created_spaces: list[str] = []
        self.deleted_spaces: list[tuple[str, str, Any]] = []
        self.items_by_user = items_by_user or {}
        self._engine = FakeEngine()

    def list_spaces(self, org: str, security: Any = None) -> list[Any]:
        return [SimpleNamespace(space=name) for name in self.created_spaces]

    def create_space(self, spec: Any, security: Any = None) -> Any:
        self.created_spaces.append(spec.space)
        return SimpleNamespace(org=spec.org, space=spec.space, status="active", owners=[])

    def add(self, content: str, scope: FakeScope, **kwargs: Any) -> list[Any]:
        self.add_calls.append((content, scope, kwargs))
        return [SimpleNamespace(id=f"unit-{len(self.add_calls)}")]

    async def add_async(self, content: str, scope: FakeScope, **kwargs: Any) -> list[Any]:
        self.add_async_calls.append((content, scope, kwargs))
        return [SimpleNamespace(id=f"unit-a{len(self.add_async_calls)}")]

    def search(self, query: str, context: Any, security: Any = None, top_k: int = 10) -> Any:
        user = context.scope.user
        self.search_calls.append((query, user, top_k))
        items = self.items_by_user.get(user, [])
        return SimpleNamespace(items=list(items))

    def delete_space(self, org: str, space: str, security: Any = None, mode: Any = None) -> Any:
        self.deleted_spaces.append((org, space, mode))
        if space not in self.created_spaces:
            raise RuntimeError(f"space not found: {space}")
        self.created_spaces.remove(space)
        return SimpleNamespace(org=org, space=space, deleted_counts={}, status="deleted")


def _fake_symbols() -> AMSymbols:
    def _space_spec(org: str, space: str, display_name: str, metadata: Any) -> Any:
        return SimpleNamespace(org=org, space=space, display_name=display_name, metadata=metadata)

    return AMSymbols(
        Scope=FakeScope,
        Context=lambda scope: SimpleNamespace(scope=scope),
        Role=SimpleNamespace(ADMIN="admin", ROOT="root"),
        DeleteMode=SimpleNamespace(PURGE="purge"),
        SpaceSpec=_space_spec,
        internal_context=lambda auth: SimpleNamespace(auth=auth),
        dev_authenticator_cls=lambda actor, role: SimpleNamespace(actor=actor, role=role),
    )


def _backend(
    tmp_path: Path,
    api: FakeAPI | None = None,
    arm_async: str = SYNC_ADD,
    arm_user: str = "same_user",
) -> tuple[AgentMemoryBackend, FakeAPI]:
    options = BackendOptions(
        run_id="task13-unit",
        run_dir=str(tmp_path),
        arm_async=arm_async,
        arm_user=arm_user,
    )
    names = bench_names(options)
    fake_api = api or FakeAPI()
    backend = AgentMemoryBackend(
        api=fake_api,
        symbols=_fake_symbols(),
        options=options,
        names=names,
        closer=None,
    )
    return backend, fake_api


def _fake_item(unit_id: str, dia_id: str, score: float, content: str = "memo") -> SimpleNamespace:
    return SimpleNamespace(
        unit_id=unit_id,
        content=content,
        score=score,
        user_metadata={"dia_id": dia_id, "session": "session-1"},
    )


# ---- config builder ----


def test_config_rerank_off_three_keys() -> None:
    options = BackendOptions(run_id="task13-cfg", run_dir="/tmp/x")
    config = build_am_config(options, bench_names(options))
    assert config["globals"]["rerank_enabled"] is False
    assert config["retriever"]["default"]["params"]["rerank_enabled"] is False
    assert config["reranker"]["default"]["target"] == "overlap"


def test_config_rerank_on_three_keys() -> None:
    options = BackendOptions(run_id="task13-cfg", run_dir="/tmp/x", arm_rerank="rerank_on")
    config = build_am_config(options, bench_names(options))
    assert config["globals"]["rerank_enabled"] is True
    assert config["retriever"]["default"]["params"]["rerank_enabled"] is True
    assert config["reranker"]["default"]["target"] == "overlap"


@pytest.mark.parametrize("arm_rerank", ["rerank_off", "rerank_on"])
def test_config_passes_assertions_both_arms(arm_rerank: str) -> None:
    options = BackendOptions(run_id="task13-cfg", run_dir="/tmp/x", arm_rerank=arm_rerank)
    assert_bench_config(build_am_config(options, bench_names(options)))


def test_config_fixed_component_list() -> None:
    options = BackendOptions(run_id="task13-cfg", run_dir="/tmp/x", redis_db=7)
    config = build_am_config(options, bench_names(options))
    assert config["engine"]["default"]["target"] == "agent"
    assert config["classifier"]["default"]["target"] == "keyword"
    assert config["llm"]["default"]["target"] == "openai"
    assert config["embedder"]["default"]["target"] == "openai"
    assert config["tokenizer"]["default"]["target"] == "jieba"
    assert config["globals"]["llm_model"] == "stub"
    assert config["globals"]["llm_base_url"] == "http://127.0.0.1:8101/v1"
    assert config["globals"]["embedder_base_url"] == "http://127.0.0.1:8101/v1"
    assert config["globals"]["embedder_dim"] == 1024
    assert config["globals"]["embedder_model"] == "bge-m3"
    assert config["globals"]["embedder_max_batch"] == 64
    assert config["globals"]["embedder_api_key"] == "stub"
    assert config["kv_store"]["default"]["params"]["url"] == "redis://127.0.0.1:6379/7"


def test_config_es_indices_bench_prefixed_and_run_scoped() -> None:
    options = BackendOptions(run_id="task13-cfg", run_dir="/tmp/x")
    names = bench_names(options)
    config = build_am_config(options, names)
    fulltext = config["fulltext_store"]
    assert fulltext["default"]["params"]["index"] == names.fulltext_index
    assert fulltext["layers_l0"]["params"]["index"] == names.fulltext_index_l0
    assert fulltext["layers_l1"]["params"]["index"] == names.fulltext_index_l1
    for index in (names.fulltext_index, names.fulltext_index_l0, names.fulltext_index_l1):
        assert index.startswith(f"{BENCH_ES_PREFIX}_task13-cfg")
    assert config["entity_store"]["default"]["params"]["index"] == BENCH_ES_ENTITY_INDEX
    for store in config["vector_store"].values():
        # run_id '-' is sanitized to '_' for Milvus (server rejects '-').
        assert store["params"]["collection"].startswith(f"{BENCH_ES_PREFIX}_task13_cfg_")
        assert store["params"]["dim"] == 1024
        assert store["params"]["metric_type"] == "COSINE"


def test_milvus_names_sanitized_es_names_kept() -> None:
    options = BackendOptions(run_id="task13-2026-12-25", run_dir="/tmp/x")
    names = bench_names(options)
    assert names.fulltext_index == "bench_agent_memory_task13-2026-12-25_fulltext"
    assert names.milvus_collection == "bench_agent_memory_task13_2026_12_25_vectors"
    assert names.milvus_collection_l1 == "bench_agent_memory_task13_2026_12_25_vectors_l1"
    for collection in (
        names.milvus_collection,
        names.milvus_collection_l0,
        names.milvus_collection_l1,
    ):
        assert set(collection) <= set("abcdefghijklmnopqrstuvwxyz0123456789_")


def test_retriever_params_full_topology() -> None:
    params = agent_memory.build_am_config(
        BackendOptions(run_id="task13-cfg", run_dir="/tmp/x"),
        bench_names(BackendOptions(run_id="task13-cfg", run_dir="/tmp/x")),
    )["retriever"]["default"]["params"]
    for key in (
        "reranker",
        "query_parser",
        "fuser",
        "discloser",
        "secondary_scorer",
        "over_fetch_factor",
        "over_fetch_floor",
        "recall_max",
        "rerank_max",
        "min_score",
        "min_score_ratio",
        "min_score_ratio_uncalibrated",
        "min_results",
        "schema_temporal_auto_enabled",
        "schema_temporal_executor_max_workers",
    ):
        assert key in params, f"missing retriever param {key}"


# ---- config assertion QA failure paths ----


def _valid_config() -> dict[str, Any]:
    options = BackendOptions(run_id="task13-cfg", run_dir="/tmp/x")
    return build_am_config(options, bench_names(options))


def test_assertion_blocks_bge_reranker() -> None:
    config = _valid_config()
    config["reranker"]["default"]["target"] = "bge_reranker"
    with pytest.raises(ValueError, match="bge_reranker"):
        assert_bench_config(config)


def test_assertion_blocks_api_reranker() -> None:
    config = _valid_config()
    config["reranker"]["default"]["target"] = "api"
    with pytest.raises(ValueError, match="overlap"):
        assert_bench_config(config)


def test_assertion_blocks_rerank_key_drift() -> None:
    config = _valid_config()
    config["globals"]["rerank_enabled"] = True
    with pytest.raises(ValueError, match="set together"):
        assert_bench_config(config)


def test_assertion_blocks_non_keyword_classifier() -> None:
    config = _valid_config()
    config["classifier"]["default"]["target"] = "llm"
    with pytest.raises(ValueError, match="classifier"):
        assert_bench_config(config)


def test_assertion_blocks_non_agent_engine() -> None:
    config = _valid_config()
    config["engine"]["default"]["target"] = "in_memory"
    with pytest.raises(ValueError, match="engine"):
        assert_bench_config(config)


def test_assertion_blocks_non_bench_fulltext_index() -> None:
    config = _valid_config()
    config["fulltext_store"]["default"]["params"]["index"] = "agent_memory_fulltext"
    with pytest.raises(ValueError, match="fulltext index"):
        assert_bench_config(config)


def test_assertion_blocks_embeddings_suffix() -> None:
    config = _valid_config()
    config["globals"]["embedder_base_url"] = "http://127.0.0.1:8101/v1/embeddings"
    with pytest.raises(ValueError, match="/embeddings"):
        assert_bench_config(config)


def test_bench_template_body_shape() -> None:
    assert BENCH_TEMPLATE_BODY == {
        "index_patterns": ["bench_agent_memory*", "bench_memory_entities"],
        "settings": {"number_of_replicas": 0, "refresh_interval": "1s"},
    }


def test_ensure_bench_es_template_accepts_es_get_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    # GET /_template/<name> returns settings nested under "index" with string
    # values; the present-branch check must accept that ES shape.
    from mem_eval_workbench.bench.backends import am_config

    def fake_request(base: str, path: str, timeout_s: float, method: str = "GET", body=None):
        if method == "GET":
            return {
                am_config.BENCH_TEMPLATE_NAME: {
                    "index_patterns": ["bench_agent_memory*"],
                    "settings": {"index": {"number_of_replicas": "0", "refresh_interval": "1s"}},
                }
            }
        return {}

    monkeypatch.setattr(am_config, "_es_request", fake_request)
    assert am_config.ensure_bench_es_template("http://es") == {
        "action": "present",
        "name": "bench_perf_no_replica",
    }


def test_ensure_bench_es_template_rejects_drifted_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    from mem_eval_workbench.bench.backends import am_config

    def fake_request(base: str, path: str, timeout_s: float, method: str = "GET", body=None):
        if method == "GET":
            return {
                am_config.BENCH_TEMPLATE_NAME: {
                    "index_patterns": ["bench_agent_memory*"],
                    "settings": {"index": {"number_of_replicas": "1", "refresh_interval": "1s"}},
                }
            }
        return {}

    monkeypatch.setattr(am_config, "_es_request", fake_request)
    with pytest.raises(RuntimeError, match="unexpected settings"):
        am_config.ensure_bench_es_template("http://es")


# ---- naming / options ----


def test_validate_options_rejects_bad_values() -> None:
    with pytest.raises(ValueError, match="run_id"):
        validate_options(BackendOptions(run_id="Bad ID", run_dir="/tmp/x"))
    with pytest.raises(ValueError, match="run_id"):
        validate_options(BackendOptions(run_id="", run_dir="/tmp/x"))
    with pytest.raises(ValueError, match="arm_rerank"):
        validate_options(
            BackendOptions(run_id="ok-run", run_dir="/tmp/x", arm_rerank="rerank_middle")
        )
    with pytest.raises(ValueError, match="redis_db"):
        validate_options(BackendOptions(run_id="ok-run", run_dir="/tmp/x", redis_db=99))
    with pytest.raises(ValueError, match="run_dir"):
        validate_options(BackendOptions(run_id="ok-run", run_dir=""))


def test_bench_names_run_scoped() -> None:
    options = BackendOptions(run_id="task13-abc", run_dir="/tmp/run1/", redis_db=15)
    names = bench_names(options)
    assert names.org == "am-bench-task13-abc"
    assert names.space_prefix == "am-bench-task13-abc"
    assert names.fulltext_index == "bench_agent_memory_task13-abc_fulltext"
    assert names.counters_path == "/tmp/run1/arm-counters.json"
    assert names.redis_url == "redis://127.0.0.1:6379/15"


# ---- mapping helpers ----


def test_evidence_mapping_restores_dia_id() -> None:
    item = _fake_item("unit-9", "D3:4", 0.75)
    evidence = _evidence_from_item(item)
    assert evidence.native_id == "unit-9"
    assert evidence.content == "memo"
    assert evidence.score == pytest.approx(0.75)
    assert evidence.source_event_ids == ("D3:4",)
    assert evidence.source_session_ids == ("session-1",)
    assert evidence.provenance_status is ProvenanceStatus.SUPPORTED


def test_evidence_mapping_missing_dia_id_unavailable() -> None:
    item = SimpleNamespace(unit_id="u", content="c", score=None, user_metadata={})
    evidence = _evidence_from_item(item)
    assert evidence.source_event_ids == ()
    assert evidence.provenance_status is ProvenanceStatus.UNAVAILABLE


def test_parse_event_time_pins_naive_to_utc() -> None:
    parsed = _parse_event_time("2024-07-01T10:00:00")
    assert parsed is not None
    assert parsed.tzinfo is not None
    assert parsed.utcoffset().total_seconds() == 0
    aware = _parse_event_time("2024-07-01T10:00:00+05:00")
    assert aware is not None
    assert aware.utcoffset().total_seconds() == 5 * 3600
    assert _parse_event_time(None) is None
    assert _parse_event_time("not-a-date") is None


@pytest.mark.parametrize(
    ("request_id", "tag", "bare"),
    [
        ("w1:req-1", "w1", "req-1"),
        ("req-1", None, "req-1"),
        ("no-tag:", None, "no-tag:"),
        (":req-1", None, ":req-1"),
        ("bad tag:req-1", None, "bad tag:req-1"),
        ("w" * 20 + ":req-1", None, "w" * 20 + ":req-1"),
    ],
)
def test_parse_worker_tag(request_id: str, tag: str | None, bare: str) -> None:
    assert parse_worker_tag(request_id) == (tag, bare)


# ---- backend protocol behaviour (fake api) ----


def test_add_sync_counts_and_metadata(tmp_path: Path) -> None:
    backend, api = _backend(tmp_path)
    scope = _sut_scope()
    backend.create(scope)
    receipt = backend.add(_add_request(scope))
    assert receipt.accepted is True
    assert receipt.event_id == "D1:1"
    assert receipt.payload_sha256 == _hex("c")
    assert receipt.native_ids == ("unit-1",)
    assert len(api.add_calls) == 1
    content, add_scope, kwargs = api.add_calls[0]
    assert content == "Alice went to Paris last summer."
    assert add_scope.space.startswith("am-bench-task13-unit")
    assert add_scope.user == BASE_USER
    assert kwargs["system_metadata"] == {"infer": "false"}
    assert kwargs["user_metadata"]["dia_id"] == "D1:1"


def test_add_async_arm_uses_add_async(tmp_path: Path) -> None:
    backend, api = _backend(tmp_path, arm_async=ASYNC_ADD)
    scope = _sut_scope()
    backend.create(scope)
    backend.add(_add_request(scope))
    assert api.add_async_calls and not api.add_calls
    counters = Path(backend.names.counters_path)
    payload: dict[str, Any] = json.loads(counters.read_text(encoding="utf-8"))
    assert payload["add"] == 0
    assert payload["add_async"] == 1


def test_status_carries_extra_counters_keys(tmp_path: Path) -> None:
    backend, _ = _backend(tmp_path)
    scope = _sut_scope()
    backend.create(scope)
    backend.add(_add_request(scope))
    payload = backend.status(scope.store_id)  # raw payload (dict) at the HTTP boundary
    assert isinstance(payload, dict)
    assert payload["add"] == 1
    assert payload["add_async"] == 0
    assert payload["accepted_events"] == 1
    assert payload["completion_semantics"] == "synchronous_ingest"


def test_create_and_seal_return_typed_status(tmp_path: Path) -> None:
    backend, _ = _backend(tmp_path)
    scope = _sut_scope()
    created = backend.create(scope)
    assert isinstance(created, StoreStatus)
    assert created.input_closed is False
    sealed = backend.seal(scope.store_id)
    assert isinstance(sealed, StoreStatus)
    assert sealed.input_closed is True


def test_delete_unknown_store_refused(tmp_path: Path) -> None:
    backend, api = _backend(tmp_path)
    with pytest.raises(LookupError, match="unknown store"):
        backend.delete(_hex("f"))
    assert api.deleted_spaces == []


def test_delete_purges_only_own_bench_space(tmp_path: Path) -> None:
    backend, api = _backend(tmp_path)
    scope = _sut_scope()
    backend.create(scope)
    backend.delete(scope.store_id)
    assert len(api.deleted_spaces) == 1
    org, space, mode = api.deleted_spaces[0]
    assert org == "am-bench-task13-unit"
    assert space.startswith("am-bench-task13-unit-")
    assert mode == "purge"


def test_search_maps_items_and_ranking(tmp_path: Path) -> None:
    items = {
        BASE_USER: [
            _fake_item("u-low", "D1:2", 0.1),
            _fake_item("u-high", "D1:1", 0.9),
            _fake_item("u-mid", "D1:3", 0.5),
        ]
    }
    backend, _ = _backend(tmp_path, api=FakeAPI(items))
    scope = _sut_scope()
    backend.create(scope)
    result = backend.search(_search_request(top_n=2))
    assert result.requested_top_n == 2
    assert result.returned_count == 2
    assert [item.native_id for item in result.items] == ["u-high", "u-mid"]
    assert result.items[0].source_event_ids == ("D1:1",)
    assert result.shortfall_reason is None


def test_search_shortfall_reason_required_when_below_top_n(tmp_path: Path) -> None:
    backend, _ = _backend(tmp_path, api=FakeAPI({}))
    scope = _sut_scope()
    backend.create(scope)
    result = backend.search(_search_request(top_n=5))
    assert result.returned_count == 0
    assert result.shortfall_reason


def test_per_worker_user_add_registers_and_search_merges(tmp_path: Path) -> None:
    items = {
        "u1w0": [_fake_item("w0-item", "D1:1", 0.8)],
        "u1w1": [_fake_item("w1-item", "D2:1", 0.6)],
    }
    backend, api = _backend(tmp_path, api=FakeAPI(items), arm_user=PER_WORKER_USER)
    scope = _sut_scope()
    backend.create(scope)
    backend.add(_add_request(scope, request_id="w0:req-1"))
    backend.add(_add_request(scope, request_id="w1:req-2"))
    add_users = {call[1].user for call in api.add_calls}
    assert add_users == {"u1w0", "u1w1"}
    result = backend.search(_search_request(top_n=10))
    searched_users = {user for _, user, _ in api.search_calls}
    assert searched_users == {"u1", "u1w0", "u1w1"}
    assert {item.native_id for item in result.items} == {"w0-item", "w1-item"}
    assert result.items[0].source_event_ids == ("D1:1",)


def test_same_user_add_ignores_worker_tag(tmp_path: Path) -> None:
    backend, api = _backend(tmp_path, arm_user="same_user")
    scope = _sut_scope()
    backend.create(scope)
    backend.add(_add_request(scope, request_id="w0:req-1"))
    assert api.add_calls[0][1].user == BASE_USER


def test_concurrent_adds_write_counters_without_race(tmp_path: Path) -> None:
    backend, api = _backend(tmp_path)
    scope = _sut_scope()
    backend.create(scope)
    errors: list[str] = []

    def worker(tag: str) -> None:
        try:
            for i in range(6):
                backend.add(_add_request(scope, request_id=f"{tag}:r{i}"))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{tag}: {exc!r}")

    threads = [threading.Thread(target=worker, args=(f"t{n}",)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(api.add_calls) == 24
    payload: dict[str, Any] = json.loads(
        Path(backend.names.counters_path).read_text(encoding="utf-8")
    )
    assert payload["add"] == 24
    assert payload["add_max_inflight"] > 1


def test_observations_empty_and_describe(tmp_path: Path) -> None:
    backend, _ = _backend(tmp_path)
    scope = _sut_scope()
    backend.create(scope)
    assert list(backend.observations(scope.store_id)) == []
    description = dict(backend.describe())
    assert description["backend"] == "agent_memory"
    assert description["retriever_reranker_type"] is None
    assert description["es"]["template"] == "bench_perf_no_replica"
    assert description["per_worker_user_request_id_format"] is None


def test_describe_per_worker_user_format(tmp_path: Path) -> None:
    backend, _ = _backend(tmp_path, arm_user=PER_WORKER_USER)
    description = dict(backend.describe())
    assert description["per_worker_user_request_id_format"] == "<user_tag>:<request_id>"


def test_describe_reports_comparability_fields(tmp_path: Path) -> None:
    backend, _ = _backend(tmp_path)
    description = dict(backend.describe())
    for key in (
        "embedding",
        "llm",
        "rerank",
        "process_model",
        "async_index",
        "vector_store",
        "retrieval_api",
        "write_api",
    ):
        assert key in description, f"describe() lost comparability field {key}"
        assert description[key] not in (None, "", "unknown")
    assert description["rerank"] is False
    assert description["async_index"] is False
    assert "milvus" in str(description["vector_store"]).lower()
