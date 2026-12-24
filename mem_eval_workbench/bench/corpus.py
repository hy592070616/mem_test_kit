"""Generate the pinned LoCoMo conv-26 corpus (sessions 1-6, 12 QA) for bench runs.

The dataset at ``/opt/agent-memory/evaluation/datasets/locomo/locomo10.json`` is
read-only; its sha256 must match the pinned digest. The output JSON is isomorphic
to ``/opt/bench/data/corpus.json`` (top-level keys, turn fields, QA fields).

CLI: ``python -m mem_eval_workbench.bench.corpus --out <run>/_corpus/corpus.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_SOURCE = "/opt/agent-memory/evaluation/datasets/locomo/locomo10.json"
EXPECTED_DATASET_SHA256 = "79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4"
CONV_ID = 0
MAX_SESSIONS = 6
CATEGORIES = (1, 2, 3, 4)
PER_CATEGORY = 3
EXPECTED_QA_COUNT = 12
EXPECTED_TURN_COUNT = 108
PROTECTED_OUTPUT_ROOTS = (Path("/opt/bench"), Path("/opt/agent-memory"))
_SESSION_RE = re.compile(r"^session_(\d+)$")
_DATE_FORMATS = ("%I:%M %p on %d %B, %Y", "%d %B, %Y", "%Y-%m-%d", "%Y/%m/%d")
_FETCH_HINT = "locomo10.json 不在 mem2.0 分支里，需向内部负责人索取 tar 包后放到只读路径 {path}。"


class CorpusError(Exception):
    """Raised when a corpus generation gate fails."""


def sha256_json(payload: Any) -> str:
    """Hash a JSON-serialisable payload with the reference canonicalisation."""
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def parse_session_datetime(raw: str) -> datetime | None:
    """Parse a LoCoMo session date-time string; return None when unparseable."""
    text = (raw or "").strip()
    if not text:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def verify_dataset_sha256(source: Path) -> str:
    """Return the dataset sha256 after enforcing the pinned digest."""
    actual = hashlib.sha256(source.read_bytes()).hexdigest()
    if actual != EXPECTED_DATASET_SHA256:
        raise CorpusError(
            f"locomo10.json sha256 校验失败: 期望 {EXPECTED_DATASET_SHA256}，实际 {actual}。"
            + _FETCH_HINT.format(path=source)
        )
    return actual


def _session_number(key: str) -> int:
    match = _SESSION_RE.match(key)
    return int(match.group(1)) if match else 0


def build_turns(entry: dict[str, Any], max_sessions: int = MAX_SESSIONS) -> list[dict[str, Any]]:
    """Extract turns of the first ``max_sessions`` sessions from one sample."""
    conversation: dict[str, Any] = entry.get("conversation") or {}
    session_keys = sorted(
        (key for key in conversation if _SESSION_RE.match(key)),
        key=_session_number,
    )[:max_sessions]
    turns: list[dict[str, Any]] = []
    for key in session_keys:
        event_time = parse_session_datetime(str(conversation.get(f"{key}_date_time") or ""))
        event_time_iso = event_time.isoformat() if event_time else None
        for chat in conversation.get(key) or []:
            if not isinstance(chat, dict):
                continue
            dia_id = str(chat.get("dia_id") or "").strip()
            text = str(chat.get("text") or "").strip()
            caption = str(chat.get("blip_caption") or "").strip()
            if caption:
                text = (
                    f"{text} (The conversation is accompanied by an image, and the "
                    f"description of the image is '{caption}')"
                ).strip()
            speaker = str(chat.get("speaker") or "").strip()
            if not dia_id or not text or not speaker:
                continue
            turns.append(
                {
                    "dia_id": dia_id,
                    "session": key,
                    "speaker": speaker,
                    "text": text,
                    "event_time": event_time_iso,
                }
            )
    return turns


def _evidence_ids(qa: dict[str, Any]) -> list[str]:
    raw = qa.get("evidence")
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def build_qa(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Pick the fixed 3-per-category QA subset, keeping gold evidence only."""
    pools: dict[int, list[dict[str, Any]]] = {category: [] for category in CATEGORIES}
    for qa_idx, qa in enumerate(entry.get("qa") or []):
        if not isinstance(qa, dict):
            continue
        category = int(qa.get("category") or 0)
        if category not in pools:
            continue
        question = str(qa.get("question") or "").strip()
        if not question:
            continue
        pools[category].append(
            {
                "conv_id": CONV_ID,
                "qa_idx": qa_idx,
                "category": category,
                "question": question,
                "question_sha256": hashlib.sha256(question.encode("utf-8")).hexdigest(),
                "evidence_dia_ids": _evidence_ids(qa),
            }
        )
    picked: list[dict[str, Any]] = []
    for category in CATEGORIES:
        pool = sorted(pools[category], key=lambda item: item["qa_idx"])
        picked.extend(pool[:PER_CATEGORY])
    return picked


def validate_gold_reachable(turns: list[dict[str, Any]], qa: list[dict[str, Any]]) -> None:
    """Raise when any QA gold evidence dia_id is absent from turns."""
    available = {turn["dia_id"] for turn in turns}
    missing = [
        (item["qa_idx"], dia_id)
        for item in qa
        for dia_id in item["evidence_dia_ids"]
        if dia_id not in available
    ]
    if missing:
        detail = "; ".join(f"qa_idx={qa_idx} dia_id={dia_id}" for qa_idx, dia_id in missing)
        raise CorpusError(f"gold evidence_dia_ids 不可达，共 {len(missing)} 个: {detail}")


def build_corpus(source: Path) -> dict[str, Any]:
    """Load, verify and transform the pinned LoCoMo dataset into bench corpus JSON."""
    dataset_sha256 = verify_dataset_sha256(source)
    raw = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or len(raw) <= CONV_ID or not isinstance(raw[CONV_ID], dict):
        raise CorpusError(f"locomo10.json 结构异常: 期望非空 sample 数组，且索引 {CONV_ID} 为对象")
    entry = raw[CONV_ID]
    turns = build_turns(entry, MAX_SESSIONS)
    qa = build_qa(entry)
    if len(qa) != EXPECTED_QA_COUNT:
        raise CorpusError(f"QA 数量不符: 期望 {EXPECTED_QA_COUNT}，实际 {len(qa)}")
    if len(turns) != EXPECTED_TURN_COUNT:
        raise CorpusError(
            f"turn 数量不符: session 1-{MAX_SESSIONS} 期望 {EXPECTED_TURN_COUNT}，实际 {len(turns)}"
        )
    validate_gold_reachable(turns, qa)
    return {
        "source": str(source),
        "dataset_sha256": dataset_sha256,
        "conv_id": CONV_ID,
        "sample_id": str(entry.get("sample_id") or f"conv-{CONV_ID}"),
        "selection_sha256": sha256_json(
            {
                "turns": [turn["dia_id"] for turn in turns],
                "qa": [[item["conv_id"], item["qa_idx"]] for item in qa],
            }
        ),
        "turns": turns,
        "qa": qa,
    }


def generation_report(corpus_data: dict[str, Any], out: Path) -> dict[str, Any]:
    """Summarise the generated corpus: total turns, per-session counts, QA and gold."""
    per_session: dict[str, int] = {}
    for turn in corpus_data["turns"]:
        per_session[turn["session"]] = per_session.get(turn["session"], 0) + 1
    ordered_sessions = dict(sorted(per_session.items(), key=lambda item: _session_number(item[0])))
    return {
        "out": str(out),
        "source": corpus_data["source"],
        "dataset_sha256": corpus_data["dataset_sha256"],
        "sample_id": corpus_data["sample_id"],
        "selection_sha256": corpus_data["selection_sha256"],
        "turns_total": len(corpus_data["turns"]),
        "turns_per_session": ordered_sessions,
        "qa_count": len(corpus_data["qa"]),
        "gold_evidence_count": sum(len(item["evidence_dia_ids"]) for item in corpus_data["qa"]),
        "gold_reachable": True,
    }


def _is_protected_output(out: Path) -> bool:
    resolved = out.resolve()
    return any(resolved == root or root in resolved.parents for root in PROTECTED_OUTPUT_ROOTS)


def write_corpus(corpus_data: dict[str, Any], out: Path) -> None:
    """Write the corpus JSON (creating parent directories as needed)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(corpus_data, ensure_ascii=False, indent=1), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="生成 LoCoMo conv-26 session 1-6 语料（12 QA，sha256 校验）"
    )
    parser.add_argument(
        "--out", required=True, help="输出 corpus.json 路径（建议 <run>/_corpus/corpus.json）"
    )
    parser.add_argument("--source", default=DEFAULT_SOURCE, help="只读 locomo10.json 路径")
    args = parser.parse_args(argv)
    out = Path(args.out)
    try:
        if _is_protected_output(out):
            raise CorpusError(f"拒绝写入受保护目录: {out.resolve()}")
        corpus_data = build_corpus(Path(args.source))
        write_corpus(corpus_data, out)
    except CorpusError as exc:
        print(f"corpus generation failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(generation_report(corpus_data, out), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
