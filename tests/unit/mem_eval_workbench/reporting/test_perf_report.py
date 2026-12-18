"""Unit tests for perf single-run and cross-system markdown reports."""

from __future__ import annotations

from mem_eval_workbench.reporting.perf_report import (
    render_perf_comparison,
    render_perf_run_report,
)


def _latency(p50: float = 100.0) -> dict[str, object]:
    return {
        "n": 10,
        "mean": p50,
        "min": p50 - 10,
        "p50": p50,
        "p90": p50 + 20,
        "p95": p50 + 30,
        "p99": p50 + 40,
        "p999": None,
        "max": p50 + 50,
        "stdev": 5.0,
    }


def _entry(kind: str, level: int, qps: float, *, invalid: bool = False) -> dict[str, object]:
    return {
        "kind": kind,
        "level": level,
        "round_label": "r1",
        "wall_s": 1.0,
        "requests": 10,
        "ok": 10,
        "failed": 0,
        "failed_timeout": 0,
        "stragglers": 1 if invalid else 0,
        "sample_count": 10,
        "latency": _latency(),
        "throughput": qps,
        "empty_rate": 0.0,
        "empty_count": 0,
        "invalid": invalid,
        "invalid_reasons": ["stragglers>0"] if invalid else [],
        "sla_ms": 60000.0,
        "errors": [],
        "p999_reliable": False,
    }


def _summary(
    system: str,
    *,
    embedding_model: str = "bge-m3",
    invalid: bool = False,
) -> dict[str, object]:
    return {
        "system": system,
        "run_id": f"perf-{system}-1",
        "rounds": 1,
        "comparability": {
            "version": "1.0.0",
            "backend": "memory",
            "embedding_model": embedding_model,
            "embedding_dimensions": 1024,
            "embedding_digest": "local-bge-m3",
            "llm_mode": "disabled",
            "rerank_enabled": False,
            "process_model": "http",
            "async_index": False,
            "retrieval_api": "search",
            "write_api": "add",
            "write_contains_embedding": True,
            "cache_disabled": True,
            "retry_disabled": True,
            "reset_semantics": "clear-and-assert-zero",
            "embedding_via_gateway": True,
        },
        "gateway": {
            "base_url": "http://127.0.0.1:8100",
            "model": "bge-m3",
            "dimensions": 1024,
            "digest": "local-bge-m3",
        },
        "corpus": {
            "conv_id": 0,
            "sample_id": "sample_0",
            "turns": 76,
            "qa": 12,
            "dataset_sha256": "a" * 64,
            "selection_sha256": "b" * 64,
        },
        "load": {
            "levels": [1, 4],
            "search_duration_s": 60.0,
            "add_multiplier": 10,
            "sla_ms": 60000.0,
            "join_grace_s": 10.0,
            "rss_limit_mb": 12288.0,
            "valve_fail_ratio": 0.5,
            "warmup_turns": 2,
            "rounds": 1,
            "top_k": 10,
            "visibility_timeout_s": 30.0,
        },
        "visibility": {"visible_after_ms": 12.0, "items": 1, "hit": True},
        "write": {
            "n": 76,
            "failed": 0,
            "mean": 300.0,
            "p50": 290.0,
            "p95": 350.0,
            "p99": 400.0,
            "bimodal": False,
            "empty_rate": 0.0,
            "degraded_rate": 0.0,
        },
        "search": {
            "n": 12,
            "failed": 0,
            "mean": 100.0,
            "p50": 100.0,
            "p95": 130.0,
            "p99": 140.0,
            "empty_rate": 0.0,
            "degraded_rate": 0.0,
        },
        "concurrency": [
            _entry("search", 1, 5.0, invalid=invalid),
            _entry("search", 4, 8.0),
            _entry("add", 1, 3.0),
            _entry("add", 4, 4.0),
        ],
        "overview": {
            "series": {"search": [], "add": []},
            "knee": {
                "search": {
                    "saturation_level": 4,
                    "peak_level": 4,
                    "peak_throughput": 8.0,
                    "cliff_level": None,
                    "saturation_rule": "gain < 5%",
                    "cliff_rule": "failure or < 80% peak",
                    "levels": [1, 4],
                },
                "add": {
                    "saturation_level": 4,
                    "peak_level": 4,
                    "peak_throughput": 4.0,
                    "cliff_level": None,
                    "saturation_rule": "gain < 5%",
                    "cliff_rule": "failure or < 80% peak",
                    "levels": [1, 4],
                },
            },
        },
        "ladder_stop": None,
        "resets": [{"round_label": "r1", "store": "corpus", "count_before": 0, "count_after": 0}],
        "cleanup": {
            "errors": [],
            "stores": [
                {"round_label": "r1", "store": "corpus", "count_before": 76, "count_after": 0}
            ],
        },
        "warnings": ["单轮数据：<10% 的差异不构成结论"],
    }


def test_single_report_contains_required_sections_and_invalid_mark() -> None:
    report = render_perf_run_report(_summary("selftest", invalid=True))
    for section in (
        "## 1. 并发梯度与延迟表现",
        "### 1.1 环境与可比性快照",
        "### 1.2 检索梯度",
        "### 1.3 写入梯度",
        "### 1.4 拐点三值",
        "### 1.5 安全阀与提前终止",
        "### 1.6 隔离与清库证据",
        "### 1.7 与参照对照",
        "### 1.8 本章结论",
    ):
        assert section in report
    assert "单轮" in report
    assert "作废" in report
    for marker in ("{{", "待填", "TODO", "XXX"):
        assert marker not in report


def test_comparison_marks_different_comparability_and_lists_undone() -> None:
    first = _summary("selftest")
    second = _summary("other", embedding_model="other-embedding")
    report = render_perf_comparison([first, second])
    assert "可比性矩阵" in report
    assert "不可直接比较" in report
    assert "明确未做" in report
    assert "selftest" in report
    assert "other" in report
