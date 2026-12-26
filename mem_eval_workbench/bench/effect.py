"""Evidence-retrieval effect metrics for the bench executor (section 20).

Pure functions over the sequential-search snapshot (fixed store, known
``qa_idx``): every QA becomes a ``QueryEvaluation`` whose ``events_by_item``
stays ``None`` (required for nDCG in ``mem_eval.metrics.report_scoring``) and
whose gold/returned session ids come from the corpus ``turns`` mapping.
``compute_effect`` feeds them to ``event_metrics(cutoff=10)`` /
``session_metrics(cutoff=10)`` / ``rank_distribution`` and returns the
``summary.json`` effect block. When no returned event id can be restored the
block is marked ``effect_unavailable`` with a reason instead of reporting zero
scores.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from mem_eval.common.contracts.benchmark import TaskFamily
from mem_eval.metrics.report_models import QueryEvaluation
from mem_eval.metrics.report_scoring import event_metrics, rank_distribution, session_metrics

EFFECT_CUTOFF = 10
_PRECISION_NOTE = "precision@k 的分母是 cutoff (10)，不是实际返回条数"


def session_maps(
    turns: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, str], dict[str, str]]:
    """Build ``dia_id -> session`` and ``D<session>: prefix -> session`` from turns."""
    by_dia: dict[str, str] = {}
    by_prefix: dict[str, str] = {}
    for turn in turns:
        dia_id = str(turn["dia_id"])
        session = str(turn["session"])
        by_dia[dia_id] = session
        by_prefix.setdefault(dia_id.split(":", 1)[0], session)
    return by_dia, by_prefix


def _resolve_session(event_id: str, by_dia: Mapping[str, str], by_prefix: Mapping[str, str]) -> str:
    exact = by_dia.get(event_id)
    if exact:
        return exact
    prefix = event_id.split(":", 1)[0]
    return by_prefix.get(prefix) or f"unknown:{prefix}"


def _unique_ids(values: Sequence[Any]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(str(value) for value in values if str(value)))


def _rows_by_qa(search_rows: Sequence[Mapping[str, Any]]) -> dict[int, Mapping[str, Any]]:
    rows: dict[int, Mapping[str, Any]] = {}
    for row in search_rows:
        if "qa_idx" in row:
            rows.setdefault(int(row["qa_idx"]), row)
    return rows


def _ranked_ids(row: Mapping[str, Any] | None) -> tuple[str, ...]:
    if row is None:
        return ()
    return _unique_ids(row.get("top10_event_ids") or [])


def build_evaluations(
    corpus_data: Mapping[str, Any],
    search_rows: Sequence[Mapping[str, Any]],
    *,
    cutoff: int = EFFECT_CUTOFF,
) -> list[QueryEvaluation]:
    """Build one ``QueryEvaluation`` per corpus QA from the sequential-search rows.

    ``ranked_event_ids`` keeps the flattened returned order; duplicate ids keep
    their first rank because the contract requires unique strings. Both session
    lists use the turns ``dia_id`` / prefix mapping. ``events_by_item`` and
    ``sessions_by_item`` stay ``None`` so report_scoring scores the flat lists.
    """
    turns = list(corpus_data.get("turns") or [])
    qa_list = list(corpus_data.get("qa") or [])
    by_dia, by_prefix = session_maps(turns)
    rows = _rows_by_qa(search_rows)
    evaluations: list[QueryEvaluation] = []
    for qa in qa_list:
        qa_idx = int(qa["qa_idx"])
        ranked = _ranked_ids(rows.get(qa_idx))
        relevant = _unique_ids(qa.get("evidence_dia_ids") or [])
        gold_sessions = tuple(
            dict.fromkeys(_resolve_session(event_id, by_dia, by_prefix) for event_id in relevant)
        )
        returned_sessions = tuple(
            (_resolve_session(event_id, by_dia, by_prefix),) for event_id in ranked
        )
        evaluations.append(
            QueryEvaluation(
                query_id=f"qa-{qa_idx}",
                source_id="mem-eval-bench",
                history_id="mem-eval-bench-history",
                canonical_family=TaskFamily.SINGLE_FACT_RECALL,
                raw_family="bench",
                protocol_id="mem-eval-bench-sequential",
                context_profile_id="sequential-search",
                feature_arm="bench",
                top_k=cutoff,
                ranked_event_ids=ranked,
                relevant_event_ids=relevant,
                returned_session_ids=returned_sessions,
                events_by_item=None,
                sessions_by_item=None,
                gold_session_ids=gold_sessions,
            )
        )
    return evaluations


def _coverage(
    corpus_data: Mapping[str, Any], search_rows: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    qa_list = list(corpus_data.get("qa") or [])
    rows = _rows_by_qa(search_rows)
    unrestored = [
        int(qa["qa_idx"]) for qa in qa_list if not _ranked_ids(rows.get(int(qa["qa_idx"])))
    ]
    total = len(qa_list)
    restored = total - len(unrestored)
    return {
        "qa_count": total,
        "restored_qa_count": restored,
        "unrestored_qa_indices": unrestored,
        "event_id_coverage": (restored / total) if total else 0.0,
    }


def compute_effect(
    corpus_data: Mapping[str, Any],
    search_rows: Sequence[Mapping[str, Any]],
    *,
    cutoff: int = EFFECT_CUTOFF,
) -> dict[str, Any]:
    """Return the sequential-search effect block (or ``effect_unavailable``)."""
    coverage = _coverage(corpus_data, search_rows)
    base: dict[str, Any] = {
        "cutoff": cutoff,
        "precision_denominator": "cutoff",
        "precision_cutoff": cutoff,
        "precision_denominator_note": _PRECISION_NOTE,
        **coverage,
    }
    if not coverage["qa_count"]:
        return {
            "effect_unavailable": True,
            "reason": "语料没有 QA 样本，无法计算效果指标",
            **base,
        }
    if coverage["restored_qa_count"] == 0:
        return {
            "effect_unavailable": True,
            "reason": (
                f"顺序检索 {coverage['qa_count']} 题的 top10_event_ids 全部为空/缺失："
                "backend 未回传可还原的 source_event_ids，无法还原 event id（不按 0 分计）"
            ),
            **base,
        }
    evaluations = build_evaluations(corpus_data, search_rows, cutoff=cutoff)
    return {
        "effect_unavailable": False,
        **base,
        **event_metrics(evaluations, cutoff=cutoff),
        **session_metrics(evaluations, cutoff=cutoff),
        "rank_distribution": rank_distribution(evaluations),
    }


__all__ = ["EFFECT_CUTOFF", "build_evaluations", "compute_effect", "session_maps"]
