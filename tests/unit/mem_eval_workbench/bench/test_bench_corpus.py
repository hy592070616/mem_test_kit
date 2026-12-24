"""Unit tests for the pinned LoCoMo conv-26 corpus generator."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from mem_eval_workbench.bench import corpus

TOP_LEVEL_KEYS = {
    "source",
    "dataset_sha256",
    "conv_id",
    "sample_id",
    "selection_sha256",
    "turns",
    "qa",
}
TURN_KEYS = {"dia_id", "session", "speaker", "text", "event_time"}
QA_KEYS = {
    "conv_id",
    "qa_idx",
    "category",
    "question",
    "question_sha256",
    "evidence_dia_ids",
}


def _canonical_sha256(payload: Any) -> str:
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _twelve_qa() -> list[tuple[int, list[str]]]:
    """One adversarial (category 5) QA followed by interleaved categories 1-4 x3."""
    qa: list[tuple[int, list[str]]] = [(5, [])]
    for _ in range(3):
        for category in (1, 2, 3, 4):
            qa.append((category, ["D1:1"]))
    return qa


def _write_dataset(
    path: Path,
    *,
    session_counts: dict[int, int],
    qa_categories: list[tuple[int, list[str]]],
    extra_chats: dict[int, list[dict[str, Any]]] | None = None,
) -> Path:
    conversation: dict[str, Any] = {}
    for session, count in session_counts.items():
        conversation[f"session_{session}_date_time"] = "1:56 pm on 8 May, 2023"
        chats = [
            {
                "dia_id": f"D{session}:{index}",
                "speaker": "Alice" if index % 2 else "Bob",
                "text": f"turn {session}-{index}",
            }
            for index in range(1, count + 1)
        ]
        chats.extend((extra_chats or {}).get(session, []))
        conversation[f"session_{session}"] = chats
    qa = [
        {
            "question": f"question {index}",
            "answer": "gold answer",
            "adversarial_answer": "trap answer",
            "category": category,
            "evidence": list(evidence),
        }
        for index, (category, evidence) in enumerate(qa_categories)
    ]
    path.write_text(
        json.dumps(
            [{"sample_id": "conv-26", "conversation": conversation, "qa": qa}],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def _patch_pins(monkeypatch: pytest.MonkeyPatch, source: Path, turns: int) -> None:
    monkeypatch.setattr(
        corpus, "EXPECTED_DATASET_SHA256", hashlib.sha256(source.read_bytes()).hexdigest()
    )
    monkeypatch.setattr(corpus, "EXPECTED_TURN_COUNT", turns)


def _entry_with_caption() -> dict[str, Any]:
    return {
        "sample_id": "conv-26",
        "conversation": {
            "session_10": [{"dia_id": "D10:1", "speaker": "Alice", "text": "late session"}],
            "session_2_date_time": "10:30 am on 15 May, 2023",
            "session_2": [
                {"dia_id": "D2:1", "speaker": "Bob", "text": "second"},
                {"dia_id": "D2:2", "speaker": "", "text": "missing speaker"},
                {
                    "dia_id": "D2:3",
                    "speaker": "Bob",
                    "text": "with image",
                    "blip_caption": "a photo of a dog",
                },
            ],
            "session_1_date_time": "1:56 pm on 8 May, 2023",
            "session_1": [
                {"dia_id": "D1:1", "speaker": "Alice", "text": "first", "blip_caption": ""}
            ],
        },
    }


def test_build_turns_orders_sessions_numerically_and_appends_caption() -> None:
    turns = corpus.build_turns(_entry_with_caption(), max_sessions=2)
    assert [turn["dia_id"] for turn in turns] == ["D1:1", "D2:1", "D2:3"]
    assert [turn["session"] for turn in turns] == ["session_1", "session_2", "session_2"]
    assert turns[0]["event_time"] == "2023-05-08T13:56:00+00:00"
    assert turns[1]["event_time"] == "2023-05-15T10:30:00+00:00"
    assert turns[2]["text"] == (
        "with image (The conversation is accompanied by an image, and the "
        "description of the image is 'a photo of a dog')"
    )
    assert all(set(turn) == TURN_KEYS for turn in turns)


def test_build_qa_picks_three_per_category_and_drops_answers() -> None:
    entry = {
        "qa": [
            {
                "question": f"question {index}",
                "answer": "gold answer",
                "adversarial_answer": "trap answer",
                "category": category,
                "evidence": evidence,
            }
            for index, (category, evidence) in enumerate(_twelve_qa())
        ]
    }
    picked = corpus.build_qa(entry)
    assert len(picked) == 12
    assert [item["qa_idx"] for item in picked] == [1, 5, 9, 2, 6, 10, 3, 7, 11, 4, 8, 12]
    assert [item["category"] for item in picked] == [1, 1, 1, 2, 2, 2, 3, 3, 3, 4, 4, 4]
    assert all(set(item) == QA_KEYS for item in picked)
    first = picked[0]
    assert first["conv_id"] == 0
    assert first["question"] == "question 1"
    assert first["question_sha256"] == hashlib.sha256(b"question 1").hexdigest()
    assert first["evidence_dia_ids"] == ["D1:1"]


def test_build_corpus_is_isomorphic_and_hashes_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_dataset(
        tmp_path / "locomo10.json", session_counts={1: 2, 2: 1}, qa_categories=_twelve_qa()
    )
    _patch_pins(monkeypatch, source, turns=3)
    built = corpus.build_corpus(source)
    assert set(built) == TOP_LEVEL_KEYS
    assert built["source"] == str(source)
    assert built["dataset_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert built["conv_id"] == 0
    assert built["sample_id"] == "conv-26"
    assert [turn["dia_id"] for turn in built["turns"]] == ["D1:1", "D1:2", "D2:1"]
    assert all(set(turn) == TURN_KEYS for turn in built["turns"])
    assert all(set(item) == QA_KEYS for item in built["qa"])
    expected_selection = _canonical_sha256(
        {
            "turns": ["D1:1", "D1:2", "D2:1"],
            "qa": [[0, qa_idx] for qa_idx in (1, 5, 9, 2, 6, 10, 3, 7, 11, 4, 8, 12)],
        }
    )
    assert built["selection_sha256"] == expected_selection


def test_cli_writes_corpus_and_prints_generation_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _write_dataset(
        tmp_path / "locomo10.json", session_counts={1: 2, 2: 1}, qa_categories=_twelve_qa()
    )
    _patch_pins(monkeypatch, source, turns=3)
    out = tmp_path / "run" / "_corpus" / "corpus.json"
    assert corpus.main(["--out", str(out), "--source", str(source)]) == 0
    assert out.is_file()
    written = json.loads(out.read_text(encoding="utf-8"))
    assert set(written) == TOP_LEVEL_KEYS
    assert len(written["qa"]) == 12
    assert all(set(turn) == TURN_KEYS for turn in written["turns"])
    report = json.loads(capsys.readouterr().out)
    assert report["turns_total"] == 3
    assert report["turns_per_session"] == {"session_1": 2, "session_2": 1}
    assert report["qa_count"] == 12
    assert report["gold_evidence_count"] == 12
    assert report["gold_reachable"] is True


def test_cli_rejects_tampered_dataset_with_fetch_hint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _write_dataset(
        tmp_path / "locomo10.json", session_counts={1: 2, 2: 1}, qa_categories=_twelve_qa()
    )
    tampered = tmp_path / "tampered.json"
    tampered.write_bytes(source.read_bytes() + b"\n")
    out = tmp_path / "corpus.json"
    assert corpus.main(["--out", str(out), "--source", str(tampered)]) == 1
    captured = capsys.readouterr()
    assert "tar 包" in captured.err
    assert "mem2.0" in captured.err
    assert corpus.EXPECTED_DATASET_SHA256 in captured.err
    assert not out.exists()


def test_build_corpus_rejects_unreachable_gold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    qa = _twelve_qa()
    qa[2] = (2, ["D6:9", "D1:1"])
    source = _write_dataset(
        tmp_path / "locomo10.json", session_counts={1: 2, 2: 1}, qa_categories=qa
    )
    _patch_pins(monkeypatch, source, turns=3)
    with pytest.raises(corpus.CorpusError) as excinfo:
        corpus.build_corpus(source)
    assert "qa_idx=2" in str(excinfo.value)
    assert "D6:9" in str(excinfo.value)
    out = tmp_path / "corpus.json"
    assert corpus.main(["--out", str(out), "--source", str(source)]) == 1
    assert "qa_idx=2" in capsys.readouterr().err
    assert not out.exists()


def test_cli_refuses_output_under_protected_directories(
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = Path("/opt/bench/data/corpus.json")
    assert corpus.main(["--out", str(out)]) == 1
    assert "拒绝写入受保护目录" in capsys.readouterr().err
