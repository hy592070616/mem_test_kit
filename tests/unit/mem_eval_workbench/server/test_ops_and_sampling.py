"""Unit tests for ops_service, environment_service, and sampling_service."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mem_eval_workbench.server.config import default_kit_root
from mem_eval_workbench.server.errors import ConflictError
from mem_eval_workbench.server.services import (
    environment_service,
    ops_service,
    sampling_service,
)


def test_alert_policy_defaults_validation_and_persistence(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    default_pol = ops_service.get_alert_policy(root)
    assert default_pol["enabled"] is False
    assert ops_service.alert_env_overrides(root) == {}

    with pytest.raises(ValueError, match="webhook_url"):
        ops_service.save_alert_policy(root, {"enabled": True, "webhook_url": ""})

    with pytest.raises(ValueError, match="HTTP"):
        ops_service.save_alert_policy(
            root,
            {"enabled": True, "webhook_url": "ftp://hooks.example.invalid/hook"},
        )

    saved = ops_service.save_alert_policy(
        root,
        {
            "enabled": True,
            "webhook_url": "https://hooks.example.invalid/notify",
            "max_score_drop_pct": 2.5,
            "max_retrieval_p95_increase_pct": 30.0,
            "notify_on_judge_change": False,
        },
    )
    assert saved["enabled"] is True
    assert ops_service.get_alert_policy(root) == saved
    env = ops_service.alert_env_overrides(root)
    assert env["DAILY_NOTIFY_WEBHOOK_URL"] == "https://hooks.example.invalid/notify"
    assert env["DAILY_NOTIFY_ON_JUDGE_CHANGE"] == "false"


def test_run_maintenance_prune_validation_and_conflict(tmp_path: Path) -> None:
    calls: list[dict] = []

    def fake_prune(root: Path, **kwargs: object) -> dict:
        calls.append({"root": root, **kwargs})
        return {"mode": "dry-run", "cutoff_date": "2026-01-01", "expired_dates": [], "totals": {}}

    res = ops_service.run_maintenance_prune(
        tmp_path,
        prune_fn=fake_prune,
        keep_days=14,
        apply=False,
        skip_backend=True,
    )
    assert res["mode"] == "dry-run"
    assert calls[0]["keep_days"] == 14

    with pytest.raises(ValueError, match="keep_days"):
        ops_service.run_maintenance_prune(tmp_path, prune_fn=fake_prune, keep_days=0)

    def busy_prune(root: Path, **kwargs: object) -> dict:
        del kwargs
        if str(root):
            raise SystemExit("清理锁冲突")
        return {}

    with pytest.raises(ConflictError, match="清理锁冲突"):
        ops_service.run_maintenance_prune(tmp_path, prune_fn=busy_prune)


def test_disk_readiness_and_environment_inventory(tmp_path: Path) -> None:
    disk = ops_service.check_disk_readiness(tmp_path, min_free_gb=0.0001)
    assert disk["ok"] is True
    assert disk["free_gb"] > 0

    inv = environment_service.inventory(tmp_path)
    assert "machines" in inv
    assert "python_envs" in inv
    assert "backends" in inv

    default_env = environment_service.default_environment("agent_memory", tmp_path)
    assert environment_service.validate_environment(default_env, "agent_memory") == default_env
    with pytest.raises(ValueError, match="不支持"):
        environment_service.validate_environment(
            {**default_env, "backend_image": "sqlite"},
            "agent_memory",
        )


def test_cache_storage_counts_wal_and_shm(tmp_path: Path) -> None:
    cdir = tmp_path / "cache"
    cdir.mkdir()
    (cdir / "llm-responses.sqlite3").write_bytes(b"a" * 100)
    (cdir / "llm-responses.sqlite3-wal").write_bytes(b"b" * 25)
    usage = environment_service.cache_storage([cdir])
    assert usage["llm"] == {"bytes": 125, "databases": 1}
    assert usage["embedding"] == {"bytes": 0, "databases": 0}


def test_sampling_capacity_targeted_preview_and_eval_sets(tmp_path: Path) -> None:
    catalog = sampling_service.catalog()
    assert sampling_service.sample_count(catalog["initial"]) == 1152
    assert sampling_service.count_quotas(catalog["capacity"]) == 1174
    assert sampling_service.count_quotas(catalog["native_locomo"]) == 1382
    for bad in ("locomo_refined_full", "one", "mini", {}, {"view": "dataset", "quotas": {}}):
        with pytest.raises(ValueError):
            sampling_service.validate_sample(bad)

    bench = tmp_path / "bench"
    ds_dir = bench / "datasets" / "daily-v1"
    ds_dir.mkdir(parents=True)
    rows = [
        {
            "source_id": "locomo",
            "query": {
                "query_id": "q1",
                "history_id": "h1",
                "question": "What?",
                "canonical_family": "factual",
            },
        },
        {
            "source_id": "locomo",
            "query": {
                "query_id": "q2",
                "history_id": "h1",
                "question": "When?",
                "canonical_family": "temporal",
            },
        },
    ]
    (ds_dir / "daily-v1-query-details.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )

    qcat = sampling_service.targeted_question_catalog(tmp_path, bench=bench)
    assert qcat["catalog_available"] is True
    assert len(qcat["questions"]) == 2

    preview = sampling_service.preview_targeted_queries(
        tmp_path, ["q1", "q2", "missing_q"], bench=bench
    )
    assert preview["query_count"] == 2
    assert preview["history_count"] == 1
    assert preview["missing_ids"] == ["missing_q"]

    saved = sampling_service.save_eval_set(
        tmp_path, ["q1", "q2", "q1"], label="Smoke Subset", source_run="2026-01-01/run"
    )
    assert saved["query_ids"] == ["q1", "q2"]
    loaded = sampling_service.get_eval_set(tmp_path, saved["id"])
    assert loaded["label"] == "Smoke Subset"

    with pytest.raises(ValueError, match="无效的定向题单 ID"):
        sampling_service.get_eval_set(tmp_path, "../escape")


def test_original_locomo_dimensions_do_not_limit_other_sources_to_native_quotas() -> None:
    data = sampling_service.catalog()
    kit = default_kit_root()
    native = data["native_locomo"]["locomo_refined"]
    full = {"view": "dataset", "quotas": data["native_locomo"]}
    assert (
        sampling_service.sampling_contract(kit, full)["sampling"]["selection_key"]
        == "weekly-locomo-refined-full-v1"
    )
    quotas = {
        "locomo_refined": {"temporal_reasoning": native["temporal_reasoning"]},
        "longmemeval": {"single_fact_recall": 3},
    }
    sample = {"view": "dimension", "quotas": quotas}
    sources = sampling_service.sampling_contract(kit, sample)["sampling"]["sources"]
    assert sources["locomo_refined"]["family_query_quotas"] == quotas["locomo_refined"]
    assert "selection_pool" not in sources["locomo_refined"]["options"]
    assert (
        sources["longmemeval"]["options"]["selection_pool"]["family_query_quotas"]
        == data["capacity"]["longmemeval"]
    )
    for invalid in [
        {"temporal_reasoning": native["temporal_reasoning"] - 1},
        {**native, "single_fact_recall": 190},
        {"single_fact_recall": 0},
    ]:
        with pytest.raises(ValueError, match="无效的测试维度或题数"):
            sampling_service.validate_sample(
                {"view": "dataset", "quotas": {"locomo_refined": invalid}}
            )


def test_console_custom_subset_reuses_daily_422_selection_pool() -> None:
    kit = default_kit_root()
    doc = sampling_service.sampling_contract(
        kit,
        {
            "view": "dataset",
            "quotas": {
                "locomo_refined": {"single_fact_recall": 10},
                "longmemeval": {"single_fact_recall": 10},
                "personamem": {"preference_personalization": 10},
                "beam": {"single_fact_recall": 10},
            },
        },
    )
    sources = doc["sampling"]["sources"]
    for src in ("locomo_refined", "longmemeval", "personamem", "beam"):
        assert sources[src]["options"]["selection_pool"]["selection_key"] == f"daily-v1-422:{src}"
