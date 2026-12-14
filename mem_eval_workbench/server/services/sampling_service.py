"""Dataset capacities, targeted eval sets, and sampling contract materialization."""

from __future__ import annotations

import json
import re
from collections import Counter
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from mem_eval.benchmark.registry import parse_sampling_config
from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval_workbench.server.config import default_kit_root

_QID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/#-]{0,160}$")
_EVAL_SET_ID_RE = re.compile(r"^[a-f0-9]{16,32}$")
MAX_TARGETED_QUERIES = 500


def count_quotas(quotas: dict[str, dict[str, int]]) -> int:
    """Sum total requested questions across all dataset sources and task families."""
    return sum(sum(row.values()) for row in quotas.values())


@lru_cache(maxsize=8)
def _selection_data(root: Path, versions: tuple[int, int]) -> tuple[dict, dict]:
    del versions
    config = yaml.safe_load((root / "configs/sampling/selection.yml").read_text(encoding="utf-8"))
    manifest = json.loads(
        (root / "datasets/daily-v1/daily-v1-manifest.json").read_text(encoding="utf-8")
    )
    summaries = manifest["selection"]["source_summaries"]
    sources = {**config["sampling"]["sources"], **config["additional_sources"]}
    capacity = {
        src: summaries[src]["diagnostics"]["actual_query_count_by_family"] for src in sources
    }
    native = summaries["locomo_refined"]["diagnostics"]["eligible_query_count_by_family"]
    initial = {
        src: dict(req.family_query_quotas) for src, req in parse_sampling_config(config).items()
    }
    return config, {
        "capacity": capacity,
        "native_locomo": {"locomo_refined": native},
        "initial": {"view": "dataset", "quotas": initial},
        "max_targeted": MAX_TARGETED_QUERIES,
    }


def _data(kit: Path | None) -> tuple[dict, dict]:
    root = Path(kit or default_kit_root()).resolve()
    versions = (
        (root / "configs/sampling/selection.yml").stat().st_mtime_ns,
        (root / "datasets/daily-v1/daily-v1-manifest.json").stat().st_mtime_ns,
    )
    return _selection_data(root, versions)


def catalog(kit: Path | None = None) -> dict[str, Any]:
    """Return the actual question capacities and the suite's explicit selection."""
    return deepcopy(_data(kit)[1])


def validate_query_ids(raw_ids: Any) -> list[str]:
    """Validate and deduplicate targeted evaluation query IDs."""
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ValueError("定向题单至少需要提供 1 个题目 ID（query_ids）")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_ids:
        if not isinstance(item, str) or not _QID_RE.fullmatch(item.strip()):
            raise ValueError(f"无效的题目 ID: {item!r}")
        qid = item.strip()
        if qid not in seen:
            seen.add(qid)
            cleaned.append(qid)
    if len(cleaned) > MAX_TARGETED_QUERIES:
        raise ValueError(f"单次定向题单最多支持 {MAX_TARGETED_QUERIES} 道题")
    return cleaned


def _validate_targeted_sample(sample: dict[str, Any]) -> dict[str, Any]:
    qids = validate_query_ids(sample.get("query_ids"))
    out: dict[str, Any] = {"kind": "targeted", "query_ids": qids}
    label = str(sample.get("label") or "").strip()[:120]
    source_run = str(sample.get("source_run") or "").strip()[:160]
    if label:
        out["label"] = label
    if source_run:
        out["source_run"] = source_run
    return out


def _uses_original_locomo(row: dict[str, int], data: dict) -> bool:
    """An original-bank selection contains every question in each selected family."""
    native = data["native_locomo"]["locomo_refined"]
    return bool(row) and all(native.get(family) == count for family, count in row.items())


def _validate_quotas(quotas: dict, data: dict) -> None:
    capacity = data["capacity"]
    for src, row in quotas.items():
        if src not in capacity or not isinstance(row, dict) or not row:
            raise ValueError("样本来源无效或未选择题目")
        limits = capacity[src]
        if src == "locomo_refined" and _uses_original_locomo(row, data):
            limits = data["native_locomo"][src]
        for family, count in row.items():
            max_cap = limits.get(family, 0)
            is_int = isinstance(count, int) and not isinstance(count, bool)
            if not is_int or not 1 <= count <= max_cap:
                raise ValueError(f"无效的测试维度或题数 {src}/{family}")


def validate_sample(sample: Any, *, kit: Path | None = None) -> dict[str, Any]:
    """Validate an explicit set of grouped counts or question IDs."""
    if isinstance(sample, dict) and sample.get("kind") == "targeted":
        if set(sample) - {"kind", "query_ids", "label", "source_run"}:
            raise ValueError("定向题单不能同时设置分组配额")
        return _validate_targeted_sample(sample)
    valid_shape = isinstance(sample, dict) and set(sample) - {"pinned", "source_keys"} == {
        "view",
        "quotas",
    }
    if not valid_shape or sample["view"] not in ("dataset", "dimension"):
        raise ValueError("请选择有效的数据集或测试维度")
    quotas = sample["quotas"]
    if not isinstance(quotas, dict) or not quotas:
        raise ValueError("请至少选择一组评测样本")
    data = _data(kit)[1]
    _validate_quotas(quotas, data)
    if "source_keys" in sample:
        keys = sample["source_keys"]
        if not isinstance(keys, dict) or any(
            src not in quotas or not isinstance(key, str) or not _QID_RE.fullmatch(key)
            for src, key in keys.items()
        ):
            raise ValueError("题集抽样键无效")
    if "pinned" in sample:
        _validate_pinned(sample["pinned"], quotas, kit or default_kit_root())
    return sample


def _validate_pinned(pinned: Any, quotas: dict, kit: Path) -> None:
    if not isinstance(pinned, dict) or not pinned:
        raise ValueError("请提供固定题号")
    index = _targeted_question_index(kit, None) or {}
    for src, ids in pinned.items():
        if src not in quotas or validate_query_ids(ids) != ids:
            raise ValueError("固定题号无效")
        rows = [index.get(qid, {}) for qid in ids]
        if (
            any(row.get("source_id") != src for row in rows)
            or Counter(row["canonical_family"] for row in rows) != quotas[src]
        ):
            raise ValueError("固定题号与所选题集不符")


def sample_count(sample: dict[str, Any]) -> int:
    """Return the number of selected questions per run."""
    if sample.get("kind") == "targeted":
        return len(sample["query_ids"])
    return count_quotas(sample["quotas"])


def _targeted_question_index(kit: Path, bench: Path | None) -> dict[str, dict[str, str]] | None:
    target_path: Path | None = None
    for root in (bench, kit):
        if root is None:
            continue
        cand = Path(root) / "datasets" / "daily-v1" / "daily-v1-query-details.jsonl"
        if cand.is_file():
            target_path = cand
            break
    if target_path is None:
        return None
    questions: dict[str, dict[str, str]] = {}
    with target_path.open(encoding="utf-8") as handle:
        for line in handle:
            _ingest_question_line(line, questions)
    return questions


def _ingest_question_line(line: str, questions: dict[str, dict[str, str]]) -> None:
    try:
        row = json.loads(line)
    except ValueError:
        return
    if not isinstance(row, dict):
        return
    query = row.get("query", row)
    if not isinstance(query, dict):
        return
    qid = str(query.get("query_id") or "")
    if not qid or qid in questions:
        return
    source = str(row.get("source_id") or str(row.get("query_key") or "").partition(":")[0])
    questions[qid] = {
        "query_id": qid,
        "source_id": source or "unknown",
        "history_id": str(query.get("history_id") or qid),
        "question": str(query.get("question") or ""),
        "canonical_family": str(query.get("canonical_family") or ""),
    }


def sampling_contract(
    kit: Path,
    sample: Any,
    *,
    bench: Path | None = None,
) -> dict[str, Any]:
    """Materialize exactly the submitted rows. Never substitute a named sampling file."""
    validated = validate_sample(sample, kit=kit)
    config, data = _data(kit)
    base = config["sampling"]
    available = {**base["sources"], **config["additional_sources"]}
    if validated.get("kind") == "targeted":
        entries = {
            src: {**entry, "family_query_quotas": data["capacity"][src]}
            for src, entry in available.items()
        }
        return _build_targeted_contract(kit, bench, {"sources": entries}, validated["query_ids"])
    quotas = validated["quotas"]
    source_keys = validated.get("source_keys", {})
    sources: dict[str, Any] = {}
    for src, entry in available.items():
        if src not in quotas:
            continue
        source = {**entry, "family_query_quotas": quotas[src]}
        original = src == "locomo_refined" and _uses_original_locomo(quotas[src], data)
        if original:
            source.pop("selection_key", None)
        elif src in source_keys:
            source["selection_key"] = source_keys[src]
        if src in validated.get("pinned", {}):
            source["options"] = {**entry["options"], "targeted_query_ids": validated["pinned"][src]}
        elif not original and src not in source_keys and quotas[src] != data["capacity"][src]:
            pool = {
                "selection_key": source.pop("selection_key", f"{base['selection_key']}:{src}"),
                "family_query_quotas": data["capacity"][src],
            }
            source["options"] = {**source["options"], "selection_pool": pool}
        sources[src] = source
    digest = canonical_sha256(sources)
    # Stable sampling identities preserve comparability with existing reports.
    if quotas == data["native_locomo"]:
        key = "weekly-locomo-refined-full-v1"
    elif sources == base["sources"]:
        key = base["selection_key"]
    else:
        key = f"selection-{digest[:20]}"
    return {"sampling": {"selection_key": key, "sources": sources}}


def _build_targeted_contract(
    kit: Path,
    bench: Path | None,
    full: dict[str, Any],
    qids: list[str],
) -> dict[str, Any]:
    index = _targeted_question_index(kit, bench)
    if index is not None and all(
        qid in index and index[qid]["source_id"] in full["sources"] for qid in qids
    ):
        needed = {index[qid]["source_id"] for qid in qids}
        sources = {src: entry for src, entry in full["sources"].items() if src in needed}
    else:
        sources = full["sources"]
    digest = canonical_sha256({"targeted_query_ids": qids})
    return {
        "sampling": {
            "selection_key": f"targeted-{digest[:16]}",
            "selection_kind": "targeted",
            "is_smoke": True,
            "targeted_query_ids": qids,
            "sources": sources,
        }
    }


def targeted_question_catalog(kit: Path, *, bench: Path | None = None) -> dict[str, Any]:
    """Return available questions from the local daily-v1 dataset catalog."""
    index = _targeted_question_index(kit, bench)
    fields = ("query_id", "source_id", "canonical_family", "question")
    return {
        "catalog_available": index is not None,
        "questions": [{key: row[key] for key in fields} for row in (index or {}).values()],
    }


def preview_targeted_queries(
    kit: Path,
    query_ids: Any,
    *,
    bench: Path | None = None,
) -> dict[str, Any]:
    """Resolve targeted query IDs to report matched/missing IDs and unique history count."""
    qids = validate_query_ids(query_ids)
    index = _targeted_question_index(kit, bench)
    if index is None:
        return {
            "catalog_available": False,
            "query_count": len(qids),
            "history_count": len(qids),
            "by_dataset": {},
            "matched_ids": qids,
            "missing_ids": [],
        }
    matched = [qid for qid in qids if qid in index]
    missing = [qid for qid in qids if qid not in index]
    by_dataset: dict[str, int] = {}
    histories: set[tuple[str, str]] = set()
    for qid in matched:
        row = index[qid]
        src = row["source_id"]
        by_dataset[src] = by_dataset.get(src, 0) + 1
        histories.add((src, row["history_id"]))
    return {
        "catalog_available": True,
        "query_count": len(matched),
        "history_count": len(histories),
        "by_dataset": by_dataset,
        "matched_ids": matched,
        "missing_ids": missing,
    }


def save_eval_set(
    root: Path,
    query_ids: Any,
    *,
    label: str = "",
    source_run: str = "",
) -> dict[str, Any]:
    """Persist a targeted evaluation set atomically under ``<root>/eval-sets/``."""
    qids = validate_query_ids(query_ids)
    es_id = uuid4().hex[:24]
    doc = {
        "id": es_id,
        "kind": "targeted",
        "label": str(label or f"定向复测 ({len(qids)} 题)").strip()[:120],
        "source_run": str(source_run or "").strip()[:160],
        "query_ids": qids,
        "query_count": len(qids),
    }
    atomic_write_json(Path(root) / "eval-sets" / f"{es_id}.json", doc)
    return doc


def get_eval_set(root: Path, eval_set_id: str) -> dict[str, Any]:
    """Load a persisted targeted evaluation set by hex ID."""
    eid = str(eval_set_id or "").strip()
    if not _EVAL_SET_ID_RE.fullmatch(eid):
        raise ValueError("无效的定向题单 ID")
    target = Path(root) / "eval-sets" / f"{eid}.json"
    if not target.is_file():
        raise FileNotFoundError("定向题单不存在")
    return json.loads(target.read_text(encoding="utf-8"))
