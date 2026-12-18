"""Unit tests for the in-memory perf-profile SUT used by smoke runs and tests."""

from __future__ import annotations

from mem_eval.common.contracts.perf import PERF_PROTOCOL, PerfComparability
from mem_eval.sut.perf_selftest import SelfTestPerfSUT


def _turn(dia_id: str = "D1:1", text: str = "Caroline likes fish") -> dict[str, object]:
    return {
        "dia_id": dia_id,
        "session": "session_1",
        "speaker": "Caroline",
        "text": text,
        "event_time": "2023-05-08T13:56:00+00:00",
    }


def test_selftest_describe_is_strict_comparability() -> None:
    identity = SelfTestPerfSUT().describe()
    assert identity["protocol"] == PERF_PROTOCOL
    comparability = PerfComparability.from_dict(identity["comparability"])
    assert comparability.cache_disabled is True
    assert comparability.retry_disabled is True
    assert comparability.llm_mode == "disabled"


def test_selftest_stores_are_isolated_and_reset_reports_counts() -> None:
    sut = SelfTestPerfSUT()
    assert sut.count("corpus") == 0
    sut.add("corpus", _turn())
    sut.add("add", _turn("D2:1", "a different memory"))
    assert sut.count("corpus") == 1
    assert sut.count("add") == 1
    result = sut.reset("add")
    assert result == {"count_before": 1, "count_after": 0}
    assert sut.count("corpus") == 1
    assert sut.count("add") == 0


def test_selftest_search_scores_and_limits_results() -> None:
    sut = SelfTestPerfSUT()
    assert sut.search("corpus", "anything", 10) == []
    sut.add("corpus", _turn("D1:1", "Caroline likes fish"))
    sut.add("corpus", _turn("D1:2", "Melanie likes tea"))
    hits = sut.search("corpus", "what does Caroline like", 10)
    assert len(hits) == 2
    assert "D1:1" in hits[0] or "fish" in hits[0]
    assert len(sut.search("corpus", "anything", 1)) == 1


def test_selftest_validates_turn_fields() -> None:
    sut = SelfTestPerfSUT()
    try:
        sut.add("corpus", {"dia_id": "D1:1"})
    except ValueError as error:
        assert "speaker" in str(error) or "text" in str(error)
    else:
        raise AssertionError("missing turn fields must be rejected")
