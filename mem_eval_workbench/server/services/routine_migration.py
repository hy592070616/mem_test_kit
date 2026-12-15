"""One-time conversion of the two old schedule formats to explicit selections."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from typing import Any

from mem_eval.common.contracts.native_suts import BRANCHES, COMMITS, REPOSITORIES
from mem_eval_workbench.daily.routine_origin import PLAN_DAILY, PLAN_WEEKLY
from mem_eval_workbench.daily.routine_sources import default_competitors
from mem_eval_workbench.daily.sut_source import normalize_sut_source
from mem_eval_workbench.server.config import DEFAULT_KIT_REF, DEFAULT_KIT_REPO, default_kit_root
from mem_eval_workbench.server.services import sampling_service


def _original_qa_ids() -> list[str]:
    manifest = default_kit_root() / "datasets/daily-v1/daily-v1-manifest.json"
    selection = json.loads(manifest.read_text(encoding="utf-8"))["selection"]
    return [
        key.partition(":")[2]
        for key in selection["sampling_config"]["added_query_keys"]
        if key.startswith("perltqa_zh:")
    ]


def _daily_sample(old: str) -> dict[str, Any]:
    if old == "smoke_8":
        sample: dict[str, Any] = {
            "view": "dataset",
            "quotas": {
                "locomo_refined": {"single_fact_recall": 1, "temporal_reasoning": 1},
                "longmemeval": {"single_fact_recall": 1, "knowledge_update": 1},
                "personamem": {"preference_personalization": 1, "sensitive_protection": 1},
                "beam": {"contradiction_resolution": 1, "summarization": 1},
            },
        }
    elif old not in {"daily_422", "daily_862", "daily_1152"}:
        raise ValueError("无法转换旧日评题集，请核对原定时配置")
    else:
        sample = sampling_service.catalog()["initial"]
    quotas = sample["quotas"]
    if old == "daily_422":
        quotas["locomo_refined"] = {
            "single_fact_recall": 10,
            "multi_fact_synthesis": 10,
            "temporal_reasoning": 10,
            "inferential_reasoning": 30,
        }
    if old in {"daily_422", "daily_862"}:
        ids = _original_qa_ids()
        index = sampling_service.targeted_question_catalog(default_kit_root())["questions"]
        quotas["perltqa_zh"] = dict(
            Counter(q["canonical_family"] for q in index if q["query_id"] in ids)
        )
        sample["pinned"] = {"perltqa_zh": ids}
    if old == "smoke_8":
        sample["source_keys"] = {src: f"local-mini8-v1:{src}" for src in quotas}
    elif old == "daily_422":
        sample["source_keys"] = {"locomo_refined": "daily-v1-422:locomo_refined"}
    if sampling_service.sample_count(sample) != int(old.split("_")[1]):
        raise ValueError("旧日评选题与题库不符，已中止迁移")
    return sample


def convert_selections(plans: Mapping[str, dict]) -> dict[str, dict]:
    """Resolve old names once, rejecting unknown selections before changing the file."""
    daily, weekly = dict(plans[PLAN_DAILY]), dict(plans[PLAN_WEEKLY])
    old = daily.pop("sampling_preset", None)
    if old:
        daily["sample"] = _daily_sample(old)
    if weekly.pop("sampling_preset", None) not in ("locomo_refined_full", "", None):
        raise ValueError("无法转换旧周评题集，请核对原定时配置")
    weekly["sample"] = {"view": "dataset", "quotas": sampling_service.catalog()["native_locomo"]}
    return {PLAN_DAILY: daily, PLAN_WEEKLY: weekly}


def _convert_competitors(raw: Any) -> dict[str, dict[str, str]]:
    defaults = default_competitors()
    if not isinstance(raw, dict):
        return defaults
    converted: dict[str, dict[str, str]] = {}
    for name, default_row in defaults.items():
        row = raw.get(name)
        if not isinstance(row, dict):
            converted[name] = dict(default_row)
            continue
        repo_url = str(row.get("repo_url") or REPOSITORIES[name]).strip()
        if "ref" in row and str(row.get("ref") or "").strip():
            ref = str(row["ref"]).strip()
        else:
            legacy_commit = str(row.get("commit") or "").strip()
            if not legacy_commit or legacy_commit.lower() == COMMITS[name].lower():
                ref = BRANCHES[name]
            else:
                ref = legacy_commit
        converted[name] = {"repo_url": repo_url, "ref": ref}
    return converted


def convert_code(saved: Mapping[str, Any]) -> dict[str, Any]:
    """Preserve old PR references and upgrade frozen defaults to branch-tracking refs."""
    cfg = dict(saved)
    cfg.pop("update_kit", None)
    cfg.pop("update_competitors", None)
    mr = str(cfg.pop("sut_mr", "")).strip()
    if cfg.pop("sut_mode", "") == "mr":
        if mr.startswith(("https://", "http://")):
            source = normalize_sut_source({"ref": mr})
            cfg["sut_repo"], cfg["sut_ref"] = source["repo_url"], source["ref"]
        else:
            cfg["sut_ref"] = f"PR#{mr}" if mr.isdigit() else mr
    if not str(cfg.get("kit_repo") or "").strip():
        cfg["kit_repo"] = DEFAULT_KIT_REPO
    if not str(cfg.get("kit_ref") or "").strip():
        cfg["kit_ref"] = DEFAULT_KIT_REF
    cfg["competitors"] = _convert_competitors(cfg.get("competitors"))
    return cfg
