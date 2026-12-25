"""Unit tests for the pure parts of the Hy-Memory bench backend (kit venv).

hy_memory is not installed in the kit venv, so only the venv-independent
helpers are exercised: the MEMORY_* env builder and its /opt/bench refusal,
plus the bucketed search parsing (empty buckets tolerated, custom.meta
dia_id restore, top-level meta fallback).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from mem_eval_workbench.bench.backends.hy_memory import (
    ALL_LAYERS,
    HyBackendConfig,
    build_hy_env,
    extract_dia_ids,
    parse_search_memories,
    shortfall_reason,
)

GW = "http://127.0.0.1:8101/v1"


def test_module_import_keeps_hy_memory_lazy() -> None:
    # The kit venv has no hy_memory; a top-level import would break every test.
    assert "hy_memory" not in sys.modules


def _lite_item(memory_id: str = "m1", content: str = "Alice went to Kyoto.", **extra: Any) -> dict:
    item: dict[str, Any] = {
        "memory_id": memory_id,
        "content": content,
        "user_id": "bench_hy",
        "agent_id": "default_agent",
        "session_id": "default_session",
        "source": "default",
        "memory_at": 1798128294,
        "gmt_created": 1798128295,
        "layer": "l1_raw",
        "status": "active",
        "score": 0.8086,
        "custom": {},
    }
    item.update(extra)
    return item


class TestHyBackendConfig:
    def test_accepts_run_dir(self, tmp_path: Path) -> None:
        data_dir = str(tmp_path / "hy_data")
        config = HyBackendConfig(data_dir=data_dir, gateway_base_url=GW)
        assert build_hy_env(config)["MEMORY_DATA_DIR"] == data_dir

    def test_normalizes_relative_segments(self, tmp_path: Path) -> None:
        raw = str(tmp_path / "nested" / ".." / "hy_data")
        config = HyBackendConfig(data_dir=raw, gateway_base_url=GW)
        assert build_hy_env(config)["MEMORY_DATA_DIR"] == str((tmp_path / "hy_data").resolve())

    def test_rejects_relative_data_dir(self) -> None:
        with pytest.raises(ValueError, match="absolute"):
            HyBackendConfig(data_dir="run/hy_data", gateway_base_url=GW)

    @pytest.mark.parametrize(
        "data_dir",
        [
            "/opt/bench",
            "/opt/bench/",
            "/opt/bench/hy_memory/data",
            "/opt/bench/hy_memory/data/../data",
            "/opt/bench/anything/else",
        ],
    )
    def test_rejects_data_dir_at_or_under_opt_bench(self, data_dir: str) -> None:
        with pytest.raises(ValueError, match="/opt/bench"):
            HyBackendConfig(data_dir=data_dir, gateway_base_url=GW)

    def test_rejects_opt_bench_through_symlink(self, tmp_path: Path) -> None:
        link = tmp_path / "bench_link"
        os.symlink("/opt/bench", link)
        with pytest.raises(ValueError, match="/opt/bench"):
            HyBackendConfig(data_dir=str(link / "hy_memory" / "data"), gateway_base_url=GW)

    def test_accepts_sibling_path_of_opt_bench(self, tmp_path: Path) -> None:
        config = HyBackendConfig(data_dir=str(tmp_path / "benchcopy"), gateway_base_url=GW)
        assert build_hy_env(config)["MEMORY_DATA_DIR"] == str(tmp_path / "benchcopy")

    def test_rejects_non_http_gateway(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="http"):
            HyBackendConfig(data_dir=str(tmp_path), gateway_base_url="ftp://127.0.0.1:8101/v1")


class TestBuildHyEnv:
    def test_full_env_mapping(self, tmp_path: Path) -> None:
        config = HyBackendConfig(data_dir=str(tmp_path / "hy_data"), gateway_base_url=GW)
        assert build_hy_env(config) == {
            "MEMORY_DATA_DIR": str(tmp_path / "hy_data"),
            "MEMORY_LLM_API_KEY": "stub",
            "MEMORY_LLM_BASE_URL": GW,
            "MEMORY_LLM_MODEL": "stub",
            "MEMORY_EMBEDDER_API_KEY": "stub",
            "MEMORY_EMBEDDER_BASE_URL": GW,
            "MEMORY_EMBEDDER_MODEL": "bge-m3",
            "MEMORY_EMBEDDING_DIMS": "1024",
            "MEMORY_LOG_LEVEL": "WARNING",
        }


class TestExtractDiaIds:
    def test_empty_item(self) -> None:
        assert extract_dia_ids({}) == ()

    def test_custom_meta_is_preferred_shape(self) -> None:
        item = _lite_item(custom={"meta": [{"dia_id": "D9:99", "session": 9}]})
        assert extract_dia_ids(item) == ("D9:99",)

    def test_top_level_meta_also_accepted(self) -> None:
        item = _lite_item(meta=[{"dia_id": "D1:1"}])
        assert extract_dia_ids(item) == ("D1:1",)

    def test_custom_and_top_level_meta_deduped(self) -> None:
        item = _lite_item(
            custom={"meta": [{"dia_id": "A"}, {"dia_id": "A", "x": 1}]},
            meta=[{"dia_id": "A"}],
        )
        assert extract_dia_ids(item) == ("A",)

    def test_non_dia_or_non_str_entries_ignored(self) -> None:
        item = _lite_item(
            custom={"meta": [{"session": 9}, {"dia_id": 123}, {"dia_id": ""}, "junk"]},
            meta=[{"speaker": "Alice"}],
        )
        assert extract_dia_ids(item) == ()

    def test_non_container_meta_ignored(self) -> None:
        item = _lite_item(custom={"meta": None}, meta="not-a-list")
        assert extract_dia_ids(item) == ()


class TestParseSearchMemories:
    def test_lite_shape_normal_bucket_only(self) -> None:
        memories = {
            "profile": [],
            "normal": [_lite_item(custom={"meta": [{"dia_id": "D9:99"}]})],
            "schema": [],
            "proactive": [],
        }
        parsed = parse_search_memories(memories, 5)
        assert len(parsed) == 1
        assert parsed[0].memory_id == "m1"
        assert parsed[0].content == "Alice went to Kyoto."
        assert parsed[0].score == 0.8086
        assert parsed[0].dia_ids == ("D9:99",)

    def test_all_buckets_empty(self) -> None:
        memories = {"profile": [], "normal": [], "schema": [], "proactive": []}
        assert parse_search_memories(memories, 5) == []

    def test_buckets_missing_entirely(self) -> None:
        assert parse_search_memories({}, 5) == []

    def test_memories_not_a_mapping(self) -> None:
        assert parse_search_memories(None, 5) == []

    def test_top_k_zero(self) -> None:
        memories = {"normal": [_lite_item()]}
        assert parse_search_memories(memories, 0) == []

    def test_caps_at_top_k(self) -> None:
        memories = {
            "normal": [_lite_item("m1"), _lite_item("m2"), _lite_item("m3")],
        }
        parsed = parse_search_memories(memories, 2)
        assert [p.memory_id for p in parsed] == ["m1", "m2"]

    def test_skips_malformed_items(self) -> None:
        memories = {
            "normal": [
                {"content": "no memory_id"},
                _lite_item("m-empty", content=""),
                "not-a-mapping",
                _lite_item("m-ok"),
            ]
        }
        parsed = parse_search_memories(memories, 10)
        assert [p.memory_id for p in parsed] == ["m-ok"]

    def test_score_none_for_missing_or_bool(self) -> None:
        memories = {
            "normal": [
                _lite_item("m-no-score", score=None),
                _lite_item("m-bool-score", score=True),
            ]
        }
        parsed = parse_search_memories(memories, 10)
        assert [p.score for p in parsed] == [None, None]

    def test_top_level_meta_items_parsed(self) -> None:
        # list_memories / pro-ultra shape: meta at the top level.
        memories = {"normal": [_lite_item("m1", meta=[{"dia_id": "D2:2"}])]}
        parsed = parse_search_memories(memories, 5)
        assert parsed[0].dia_ids == ("D2:2",)


class TestShortfallReason:
    def test_none_when_full(self) -> None:
        assert shortfall_reason(5, 5) is None
        assert shortfall_reason(7, 5) is None

    def test_non_empty_when_short(self) -> None:
        reason = shortfall_reason(0, 5)
        assert reason is not None and reason.strip()
        assert "0" in reason


class TestAllLayers:
    def test_eight_unique_layers_with_l1_raw(self) -> None:
        assert len(ALL_LAYERS) == 8
        assert len(set(ALL_LAYERS)) == 8
        assert "l1_raw" in ALL_LAYERS
