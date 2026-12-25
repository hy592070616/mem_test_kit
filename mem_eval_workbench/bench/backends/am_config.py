"""Bench configuration helpers for the Agent Memory mem-eval backend.

Pure-Python only (no ``jiuwen_memory`` import) so the kit venv can unit-test
everything here: arm options, run-scoped resource naming, the AM ``Config``
payload (the todo-5 verified bench shape), config assertions that block
forbidden reranker targets (``bge_reranker`` / ``api``), and idempotent
creation of the bench ES legacy template ``bench_perf_no_replica``.

The production template ``perf_no_replica`` (``agent_memory*``, used by the
daily evaluation) is never read or written by anything in this module.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

RERANK_OFF = "rerank_off"
RERANK_ON = "rerank_on"
SYNC_ADD = "sync_add"
ASYNC_ADD = "async_add"
SAME_USER = "same_user"
PER_WORKER_USER = "per_worker_user"

ARM_RERANK_VALUES = (RERANK_OFF, RERANK_ON)
ARM_ASYNC_VALUES = (SYNC_ADD, ASYNC_ADD)
ARM_USER_VALUES = (SAME_USER, PER_WORKER_USER)

BASE_USER = "u1"
ROOT_USER = "root"

BENCH_TEMPLATE_NAME = "bench_perf_no_replica"
PROD_TEMPLATE_NAME = "perf_no_replica"
BENCH_ES_PREFIX = "bench_agent_memory"
BENCH_ES_ENTITY_INDEX = "bench_memory_entities"

BENCH_TEMPLATE_BODY: dict[str, Any] = {
    "index_patterns": ["bench_agent_memory*", "bench_memory_entities"],
    "settings": {"number_of_replicas": 0, "refresh_interval": "1s"},
}

_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,48}$")

# Instance-level params replace the whole default params mapping, so the full
# default dependency topology must be spelled out (todo-5 finding). Only
# ``rerank_enabled`` varies between arms.
_SCHEMA_TEMPORAL: dict[str, Any] = {
    "schema_temporal_executor_max_workers": 1,
    "schema_temporal_recall_timeout": 30.0,
    "schema_temporal_auto_enabled": False,
    "schema_temporal_entity_top_k": 20,
    "schema_temporal_property_top_k": 50,
    "schema_temporal_property_top_n": 25,
    "schema_temporal_rrf_k": 60,
    "schema_temporal_max_properties_per_entity": 20,
    "schema_temporal_property_allocation_min_factor": 0.5,
    "schema_temporal_property_allocation_max_factor": 1.5,
    "schema_temporal_shrink_enabled": True,
    "schema_temporal_property_rerank_enabled": True,
    "schema_temporal_direct_property_rerank_enabled": False,
    "schema_temporal_entity_rerank_enabled": False,
    "schema_temporal_entity_rerank_max_chars": 4000,
    "schema_temporal_property_extension_step": 3,
    "schema_temporal_lookup_batch_threshold": 8,
    "schema_temporal_formatting_enabled": True,
    "schema_temporal_formatting_max_chars": 16000,
    "schema_temporal_source_fallback_enabled": True,
    "schema_temporal_source_policy": "missing_or_incomplete",
    "schema_temporal_source_top_k": 20,
    "schema_temporal_source_ratio": 0.3,
    "schema_temporal_source_max_chars": 1200,
}


def retriever_params(rerank_enabled: bool) -> dict[str, Any]:
    """Pipeline retriever params: full defaults plus the rerank arm switch."""
    params: dict[str, Any] = {
        "reranker": "default",
        "query_parser": "default",
        "fuser": "default",
        "discloser": "default",
        "secondary_scorer": "default",
        "rerank_enabled": rerank_enabled,
        "over_fetch_factor": 4,
        "over_fetch_floor": 60,
        "recall_max": 100,
        "rerank_max": 60,
        "min_score": 0.0,
        "min_score_ratio": 0.0,
        "min_score_ratio_uncalibrated": 0.0,
        "min_results": 0,
    }
    params.update(_SCHEMA_TEMPORAL)
    return params


@dataclass(frozen=True)
class BackendOptions:
    """CLI-level backend options for one arm process."""

    run_id: str = ""
    run_dir: str = ""
    gateway_base_url: str = "http://127.0.0.1:8101/v1"
    es_hosts: str = "http://127.0.0.1:9200"
    milvus_uri: str = "http://127.0.0.1:19530"
    redis_db: int = 15
    arm_rerank: str = RERANK_OFF
    arm_async: str = SYNC_ADD
    arm_user: str = SAME_USER
    engine_log_path: str = ""


@dataclass(frozen=True)
class BenchNames:
    """Run-scoped resource names derived from ``BackendOptions``."""

    org: str
    space_prefix: str
    es_prefix: str
    fulltext_index: str
    fulltext_index_l0: str
    fulltext_index_l1: str
    entity_index: str
    milvus_collection: str
    milvus_collection_l0: str
    milvus_collection_l1: str
    redis_url: str
    counters_path: str


def validate_options(options: BackendOptions) -> None:
    """Reject malformed options before any external resource is touched."""
    if not _RUN_ID_RE.fullmatch(options.run_id):
        raise ValueError(f"run_id must match {_RUN_ID_RE.pattern}: {options.run_id!r}")
    if options.arm_rerank not in ARM_RERANK_VALUES:
        raise ValueError(f"arm_rerank must be one of {ARM_RERANK_VALUES}")
    if options.arm_async not in ARM_ASYNC_VALUES:
        raise ValueError(f"arm_async must be one of {ARM_ASYNC_VALUES}")
    if options.arm_user not in ARM_USER_VALUES:
        raise ValueError(f"arm_user must be one of {ARM_USER_VALUES}")
    if not 0 <= options.redis_db <= 15:
        raise ValueError(f"redis_db must be within 0-15: {options.redis_db}")
    if not options.run_dir:
        raise ValueError("run_dir is required (arm-counters.json destination)")


def bench_names(options: BackendOptions) -> BenchNames:
    """Derive every run-scoped name.

    ES indices keep the raw run_id (ES allows ``-`` and the bench template
    pattern ``bench_agent_memory*`` matches); Milvus collection names cannot
    contain ``-`` (server-side ``code=1100``), so the run_id is sanitized to
    underscores there.
    """
    es_prefix = f"{BENCH_ES_PREFIX}_{options.run_id}"
    milvus_prefix = f"{BENCH_ES_PREFIX}_{options.run_id.replace('-', '_')}"
    return BenchNames(
        org=f"am-bench-{options.run_id}",
        space_prefix=f"am-bench-{options.run_id}",
        es_prefix=es_prefix,
        fulltext_index=f"{es_prefix}_fulltext",
        fulltext_index_l0=f"{es_prefix}_fulltext_l0",
        fulltext_index_l1=f"{es_prefix}_fulltext_l1",
        entity_index=BENCH_ES_ENTITY_INDEX,
        milvus_collection=f"{milvus_prefix}_vectors",
        milvus_collection_l0=f"{milvus_prefix}_vectors_l0",
        milvus_collection_l1=f"{milvus_prefix}_vectors_l1",
        redis_url=f"redis://127.0.0.1:6379/{options.redis_db}",
        counters_path=f"{options.run_dir.rstrip('/')}/arm-counters.json",
    )


def build_am_config(options: BackendOptions, names: BenchNames) -> dict[str, Any]:
    """Build the AM ``Config.from_dict`` payload (todo-5 verified bench shape)."""
    rerank_enabled = options.arm_rerank == RERANK_ON
    globals_section: dict[str, Any] = {
        "vector_enabled": True,
        "graph_enabled": False,
        "rerank_enabled": rerank_enabled,
        "layers_index_enabled": True,
        "entity_enabled": False,
        "embedder_dim": 1024,
        "chunk_size": 512,
        "llm_model": "stub",
        "llm_base_url": options.gateway_base_url,
        "llm_api_key": "stub",
        "llm_temperature": 0.01,
        "llm_max_tokens": 4096,
        "embedder_model": "bge-m3",
        "embedder_base_url": options.gateway_base_url,
        "embedder_api_key": "stub",
        "embedder_max_batch": 64,
        "log_level": "WARNING",
    }
    if options.engine_log_path:
        globals_section["log_file"] = options.engine_log_path

    def es_store(index: str) -> dict[str, Any]:
        return {"target": "elasticsearch", "params": {"hosts": options.es_hosts, "index": index}}

    def milvus_store(collection: str) -> dict[str, Any]:
        return {
            "target": "milvus",
            "params": {
                "uri": options.milvus_uri,
                "collection": collection,
                "dim": 1024,
                "metric_type": "COSINE",
            },
        }

    return {
        "globals": globals_section,
        "engine": {"default": {"target": "agent"}},
        "llm": {"default": {"target": "openai"}},
        "embedder": {"default": {"target": "openai"}},
        "tokenizer": {"default": {"target": "jieba"}},
        "classifier": {"default": {"target": "keyword"}},
        "reranker": {"default": {"target": "overlap"}},
        "retriever": {
            "default": {"target": "pipeline", "params": retriever_params(rerank_enabled)}
        },
        "ingest_job": {"default": {"target": "in_process", "params": {"ingest_max_workers": 1}}},
        "kv_store": {"default": {"target": "redis", "params": {"url": names.redis_url}}},
        "fulltext_store": {
            "default": es_store(names.fulltext_index),
            "layers_l0": es_store(names.fulltext_index_l0),
            "layers_l1": es_store(names.fulltext_index_l1),
        },
        "vector_store": {
            "default": milvus_store(names.milvus_collection),
            "layers_l0": milvus_store(names.milvus_collection_l0),
            "layers_l1": milvus_store(names.milvus_collection_l1),
        },
        "entity_store": {"default": es_store(names.entity_index)},
    }


def _component(config: dict[str, Any], namespace: str) -> dict[str, Any]:
    section = config.get(namespace)
    if not isinstance(section, dict) or not isinstance(section.get("default"), dict):
        raise ValueError(f"config assertion: missing {namespace}.default")
    return section["default"]


def _assert_rerank_keys(config: dict[str, Any]) -> None:
    """The three rerank keys must move together; the target is always overlap."""
    reranker = _component(config, "reranker")
    reranker_target = str(reranker.get("target", ""))
    if reranker_target != "overlap":
        raise ValueError(
            "config assertion: reranker.default.target must be 'overlap' "
            f"(got {reranker_target!r}; bge_reranker and api are forbidden in bench)"
        )
    globals_section = config.get("globals", {})
    if not isinstance(globals_section, dict):
        raise ValueError("config assertion: globals must be a mapping")
    rerank_flag = globals_section.get("rerank_enabled")
    retriever = _component(config, "retriever")
    retriever_flag = retriever.get("params", {}).get("rerank_enabled")
    if not isinstance(rerank_flag, bool) or rerank_flag is not retriever_flag:
        raise ValueError(
            "config assertion: globals.rerank_enabled and "
            f"retriever.default.params.rerank_enabled must be set together "
            f"({rerank_flag!r} vs {retriever_flag!r})"
        )


def _assert_components(config: dict[str, Any]) -> None:
    for namespace, target in (
        ("retriever", "pipeline"),
        ("classifier", "keyword"),
        ("engine", "agent"),
        ("llm", "openai"),
        ("embedder", "openai"),
        ("tokenizer", "jieba"),
    ):
        if str(_component(config, namespace).get("target", "")) != target:
            raise ValueError(f"config assertion: {namespace}.default.target must be '{target}'")


def _assert_globals(config: dict[str, Any]) -> None:
    globals_section = config.get("globals", {})
    if not isinstance(globals_section, dict):
        raise ValueError("config assertion: globals must be a mapping")
    for key, expected in (
        ("embedder_dim", 1024),
        ("embedder_model", "bge-m3"),
        ("llm_model", "stub"),
    ):
        if globals_section.get(key) != expected:
            raise ValueError(f"config assertion: globals.{key} must be {expected!r}")
    for key in ("llm_base_url", "embedder_base_url"):
        if not str(globals_section.get(key, "")):
            raise ValueError(f"config assertion: globals.{key} is required")
    if str(globals_section["embedder_base_url"]).endswith("/embeddings"):
        raise ValueError("config assertion: embedder_base_url must not end with /embeddings")


def _assert_stores(config: dict[str, Any]) -> None:
    fulltext_index = str(_component(config, "fulltext_store").get("params", {}).get("index", ""))
    if not fulltext_index.startswith(f"{BENCH_ES_PREFIX}_"):
        raise ValueError(
            f"config assertion: fulltext index {fulltext_index!r} must start with "
            f"'{BENCH_ES_PREFIX}_' so the bench ES template matches"
        )
    entity_index = str(_component(config, "entity_store").get("params", {}).get("index", ""))
    if entity_index != BENCH_ES_ENTITY_INDEX:
        raise ValueError(
            f"config assertion: entity index must be {BENCH_ES_ENTITY_INDEX!r} "
            f"(got {entity_index!r})"
        )
    kv_url = str(_component(config, "kv_store").get("params", {}).get("url", ""))
    if not kv_url.startswith("redis://127.0.0.1:6379/"):
        raise ValueError(f"config assertion: kv redis url must be loopback: {kv_url!r}")


def assert_bench_config(config: dict[str, Any]) -> None:
    """Enforce the fixed bench config list; reject drift before assembly.

    The three rerank keys must move together (``globals.rerank_enabled`` +
    ``retriever.default.params.rerank_enabled`` + ``reranker.default.target``),
    and the reranker target must always be ``overlap`` — ``bge_reranker``
    carries an uncommitted ``threading.Lock`` that serializes concurrent
    reranking and the gateway has no rerank endpoint, so both ``bge_reranker``
    and ``api`` are hard failures here.
    """
    _assert_rerank_keys(config)
    _assert_components(config)
    _assert_globals(config)
    _assert_stores(config)


def ensure_bench_es_template(es_hosts: str, timeout_s: float = 10.0) -> dict[str, Any]:
    """Create the bench legacy ES template if absent; never overwrite anything.

    Idempotent: ``GET /_template/bench_perf_no_replica`` returning 404 triggers
    ``PUT`` with ``BENCH_TEMPLATE_BODY``; an existing template is verified to
    carry the same settings and left untouched. The production template
    ``perf_no_replica`` is never addressed.
    """
    if BENCH_TEMPLATE_NAME == PROD_TEMPLATE_NAME:
        raise RuntimeError("bench template name must differ from the production template")
    base = es_hosts.rstrip("/")
    existing = _es_request(base, f"/_template/{BENCH_TEMPLATE_NAME}", timeout_s)
    if existing is not None:
        body = existing.get(BENCH_TEMPLATE_NAME, {})
        # ES legacy-template GET nests settings under "index" and returns
        # string values ("0"/"1s"), unlike the PUT body shape.
        settings = dict(body.get("settings", {}).get("index", {}))
        expected = BENCH_TEMPLATE_BODY["settings"]
        if str(settings.get("number_of_replicas", "")) != str(
            expected["number_of_replicas"]
        ) or str(settings.get("refresh_interval", "")) != str(expected["refresh_interval"]):
            raise RuntimeError(
                f"bench template {BENCH_TEMPLATE_NAME} exists with unexpected settings: {settings}"
            )
        return {"action": "present", "name": BENCH_TEMPLATE_NAME}
    _es_request(
        base,
        f"/_template/{BENCH_TEMPLATE_NAME}",
        timeout_s,
        method="PUT",
        body=BENCH_TEMPLATE_BODY,
    )
    return {"action": "created", "name": BENCH_TEMPLATE_NAME}


def _es_request(
    base: str,
    path: str,
    timeout_s: float,
    method: str = "GET",
    body: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(base + path, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            raw = response.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as error:
        if error.code == 404 and method == "GET":
            return None
        raise RuntimeError(f"ES request {method} {path} failed: {error.code}") from error


__all__ = [
    "ARM_ASYNC_VALUES",
    "ARM_RERANK_VALUES",
    "ARM_USER_VALUES",
    "ASYNC_ADD",
    "BASE_USER",
    "BENCH_ES_ENTITY_INDEX",
    "BENCH_ES_PREFIX",
    "BENCH_TEMPLATE_BODY",
    "BENCH_TEMPLATE_NAME",
    "BackendOptions",
    "BenchNames",
    "PER_WORKER_USER",
    "PROD_TEMPLATE_NAME",
    "RERANK_OFF",
    "RERANK_ON",
    "ROOT_USER",
    "SAME_USER",
    "SYNC_ADD",
    "assert_bench_config",
    "bench_names",
    "build_am_config",
    "ensure_bench_es_template",
    "retriever_params",
    "validate_options",
]
