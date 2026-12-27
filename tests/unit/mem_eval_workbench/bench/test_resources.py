"""Unit tests for the stdlib-only three-layer resource collector."""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
from pathlib import Path

import pytest

from mem_eval_workbench.bench.resources import (
    CSV_HEADER,
    GATEWAY_SYSTEM_LABEL,
    HOST_CONTEXT_LABEL,
    LAYERS,
    STAGES,
    STAT_KEYS,
    ResourceCollector,
    aggregate_samples,
    parse_cgroup_kv,
    parse_int_file,
    parse_meminfo,
    parse_proc_stat,
    parse_proc_status,
    parse_smaps_rollup,
    parse_system_cpu_times,
    percentile,
    sample_record,
    stat_block,
    system_memory_metrics,
)

PROC_STAT_LINE = (
    "185429 (mem (work bench)) S 1 185429 185429 0 -1 4194560 15430 3313 0 0 9642 297 "
    "0 0 20 0 2 0 242400939 156364800 16997 18446744073709551615 4325376 7352253 "
    "140733812099424 0 0 0 0 16781312 16386 0 0 0 1\n"
)
PROC_STATUS_TEXT = "Name:\tmem-workbench\nVmSize:\t  152700 kB\nVmRSS:\t   68368 kB\nThreads:\t2\n"
SMAPS_ROLLUP_TEXT = (
    "00400000-7fff24e35000 ---p 00000000 00:00 0                              [rollup]\n"
    "Rss:               68368 kB\n"
    "Pss:               62291 kB\n"
)
CPU_STAT_TEXT = (
    "usage_usec 7395008100\n"
    "user_usec 6433681900\n"
    "system_usec 961326200\n"
    "nr_periods 0\n"
    "nr_throttled 0\n"
)
MEMORY_STAT_TEXT = "anon 3969024\nfile 176128\nkernel 659456\n"
SYSTEM_STAT_TEXT = (
    "cpu  82809834 6132 6321544 4134487307 434499 0 2317104 0 0 0\n"
    "cpu0 5081061 356 482262 258214945 34901 0 1209023 0 0 0\n"
)
MEMINFO_TEXT = (
    "MemTotal:       31499316 kB\n"
    "MemFree:         4236404 kB\n"
    "MemAvailable:   26462968 kB\n"
    "Buffers:          452216 kB\n"
    "Cached:         20887600 kB\n"
    "SwapTotal:             0 kB\n"
    "SwapFree:              0 kB\n"
)


class _TimingLock:
    """Instrumented timing lock that records its current owner thread."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.owner: int | None = None
        self.acquires = 0

    def __enter__(self) -> None:
        self._lock.acquire()
        self.owner = threading.get_ident()
        self.acquires += 1

    def __exit__(self, *exc: object) -> None:
        self.owner = None
        self._lock.release()


def test_parse_proc_stat_status_and_smaps() -> None:
    parsed = parse_proc_stat(PROC_STAT_LINE)
    assert parsed == {"ppid": 1, "utime": 9642, "stime": 297, "num_threads": 2}
    with pytest.raises(ValueError):
        parse_proc_stat("no closing paren")
    assert parse_proc_status(PROC_STATUS_TEXT) == {
        "vsz_bytes": 152700 * 1024,
        "rss_bytes": 68368 * 1024,
    }
    assert parse_smaps_rollup(SMAPS_ROLLUP_TEXT) == {"pss_bytes": 62291 * 1024}
    assert parse_smaps_rollup("Rss: 1 kB\n") == {}


def test_parse_cgroup_files() -> None:
    cpu = parse_cgroup_kv(CPU_STAT_TEXT)
    assert cpu["usage_usec"] == 7395008100
    assert cpu["system_usec"] == 961326200
    assert cpu["nr_throttled"] == 0
    assert parse_int_file("5066752\n") == 5066752
    assert parse_cgroup_kv(MEMORY_STAT_TEXT) == {
        "anon": 3969024,
        "file": 176128,
        "kernel": 659456,
    }
    with pytest.raises(ValueError):
        parse_int_file("not-an-int")


def test_parse_system_proc_and_meminfo() -> None:
    total, idle = parse_system_cpu_times(SYSTEM_STAT_TEXT)
    expected_total = float(82809834 + 6132 + 6321544 + 4134487307 + 434499 + 0 + 2317104 + 0)
    assert total == expected_total
    assert idle == float(4134487307 + 434499)
    with pytest.raises(ValueError):
        parse_system_cpu_times("no cpu line\n")
    meminfo = parse_meminfo(MEMINFO_TEXT)
    assert meminfo["MemTotal"] == 31499316 * 1024
    metrics = system_memory_metrics(meminfo)
    assert metrics["mem_available_bytes"] == 26462968 * 1024
    assert metrics["mem_used_bytes"] == (31499316 - 26462968) * 1024
    assert metrics["swap_used_bytes"] == 0
    fallback = system_memory_metrics(
        {"MemTotal": 100, "MemFree": 10, "Buffers": 5, "Cached": 20, "SwapTotal": 7, "SwapFree": 2}
    )
    assert fallback["mem_available_bytes"] == 35
    assert fallback["mem_used_bytes"] == 65
    assert fallback["swap_used_bytes"] == 5


def test_percentile_and_stat_block() -> None:
    assert percentile([1, 2, 3, 4, 5], 50.0) == 3.0
    assert percentile([1, 2, 3, 4, 5], 95.0) == pytest.approx(4.8)
    assert percentile([7], 95.0) == 7.0
    assert percentile([5, 1, 3], 0.0) == 1.0
    assert percentile([5, 1, 3], 100.0) == 5.0
    with pytest.raises(ValueError):
        percentile([], 50.0)
    block = stat_block([1, 2, 3, 4, 5])
    assert set(block) == set(STAT_KEYS)
    assert block["n"] == 5
    assert block["mean"] == 3.0
    assert block["p50"] == 3.0
    assert block["p95"] == pytest.approx(4.8)
    assert block["max"] == 5.0
    with pytest.raises(ValueError):
        stat_block([])


def test_aggregate_shape_and_sample_schema() -> None:
    samples = [
        sample_record(1.0, "process", "warmup", "bench", {"rss_bytes": 100, "num_threads": 2}),
        sample_record(2.0, "process", "warmup", "bench", {"rss_bytes": 300}),
        sample_record(1.0, "process", "warmup", "gateway", {"rss_bytes": 9999}),
        sample_record(1.0, "container", "warmup", "redis", {"mem_current_bytes": 5000}),
        sample_record(1.0, "system", "sequential_search", "host", {"cpu_pct": 1.5}),
        sample_record(1.0, "bogus", "warmup", "x", {"a": 1}),
    ]
    record = sample_record(3.0, "process", "warmup", "bench", {"rss_bytes": 1})
    assert set(record) == {"t", "layer", "stage", "target", "metrics"}
    agg = aggregate_samples(samples, exclude=frozenset({("process", "gateway")}))
    assert set(agg) == set(LAYERS)
    assert set(agg["process"]["warmup"]["rss_bytes"]) == set(STAT_KEYS)
    assert agg["process"]["warmup"]["rss_bytes"]["n"] == 2
    assert agg["process"]["warmup"]["rss_bytes"]["max"] == 300
    assert agg["process"]["warmup"]["rss_bytes"]["mean"] == 200.0
    assert agg["container"]["warmup"]["mem_current_bytes"]["n"] == 1
    assert agg["system"]["sequential_search"]["cpu_pct"]["mean"] == 1.5
    assert agg["process"]["warmup"]["num_threads"]["n"] == 1


@pytest.mark.skipif(not Path("/proc/stat").exists(), reason="procfs required")
def test_collector_process_system_jsonl_and_aggregate(tmp_path: Path) -> None:
    collector = ResourceCollector(
        process_interval=0.02,
        system_interval=0.02,
        container_interval=10.0,
    )
    collector.start(
        "warmup",
        target_pids={"self": os.getpid()},
        gateway_pids={"gateway": os.getpid()},
    )
    try:
        assert collector.wait_for_samples(
            lambda s: sum(1 for x in s if x["layer"] == "process" and x["target"] == "self") >= 3
        )
        assert collector.wait_for_samples(
            lambda s: sum(1 for x in s if x["layer"] == "system") >= 3
        )
        collector.set_stage("sequential_write")
        assert collector.wait_for_samples(
            lambda s: any(x["stage"] == "sequential_write" for x in s)
        )
    finally:
        collector.stop()

    raw_path = tmp_path / "raw" / "resources.jsonl"
    assert collector.write_raw(raw_path) == len(collector.samples())
    parsed = [json.loads(line) for line in raw_path.read_text(encoding="utf-8").splitlines()]
    assert parsed
    assert all(set(item) == {"t", "layer", "stage", "target", "metrics"} for item in parsed)

    proc_samples = [s for s in parsed if s["layer"] == "process" and s["target"] == "self"]
    assert any(s["metrics"].get("rss_bytes", 0) > 0 for s in proc_samples)
    assert any(s["metrics"].get("vsz_bytes", 0) > 0 for s in proc_samples)
    assert any(s["metrics"].get("pss_bytes", 0) > 0 for s in proc_samples)
    assert any("cpu_cores" in s["metrics"] and "cpu_pct" in s["metrics"] for s in proc_samples)
    sys_samples = [s for s in parsed if s["layer"] == "system"]
    assert any("cpu_pct" in s["metrics"] for s in sys_samples)
    assert any(s["metrics"].get("mem_total_bytes", 0) > 0 for s in sys_samples)

    agg = collector.aggregate()
    assert set(agg) == {"process", "container", "system"}
    for layer in LAYERS:
        for stage, metrics in agg[layer].items():
            assert stage in STAGES
            for stats in metrics.values():
                assert set(stats) == set(STAT_KEYS)

    gateway = collector.gateway_aggregate()
    assert gateway["warmup"]["rss_bytes"]["n"] >= 1
    warmup_proc = [s for s in parsed if s["layer"] == "process" and s["stage"] == "warmup"]
    non_gateway = [s for s in warmup_proc if s["target"] != "gateway"]
    assert agg["process"]["warmup"]["rss_bytes"]["n"] == len(non_gateway)

    rows = collector.csv_rows("agent_memory")
    assert all(len(row) == len(CSV_HEADER) for row in rows)
    assert any(row[0] == HOST_CONTEXT_LABEL for row in rows)
    assert any(row[0] == GATEWAY_SYSTEM_LABEL for row in rows)
    assert any(row[0] == "agent_memory" for row in rows)
    assert any(row[3].startswith("system.cpu_pct.") for row in rows)
    assert any(row[3].startswith("gateway.") for row in rows)


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI required")
def test_missing_container_records_container_gone_without_raising() -> None:
    name = "bench-missing-container-for-resource-collector-test"
    collector = ResourceCollector(
        container_interval=0.02,
        process_interval=10.0,
        system_interval=10.0,
    )
    collector.start("warmup", containers=[name])
    try:
        assert collector.wait_for_samples(
            lambda s: any(x["layer"] == "container" and x["target"] == name for x in s)
        )
        collector.set_stage("maintenance")
        assert collector.wait_for_samples(
            lambda s: any(x["layer"] == "container" and x["stage"] == "maintenance" for x in s)
        )
    finally:
        collector.stop()
    container_samples = [s for s in collector.samples() if s["layer"] == "container"]
    assert container_samples
    assert all(s["metrics"] == {"container_gone": 1.0} for s in container_samples)
    agg = collector.aggregate()
    assert agg["container"]["warmup"]["container_gone"]["n"] >= 1
    assert agg["container"]["maintenance"]["container_gone"]["n"] >= 1


@pytest.mark.skipif(not Path("/proc/stat").exists(), reason="procfs required")
def test_sampler_thread_cpu_stays_below_bound() -> None:
    collector = ResourceCollector(
        process_interval=0.02,
        system_interval=0.02,
        container_interval=10.0,
    )
    collector.start("warmup", target_pids={"self": os.getpid()})
    try:
        assert collector.wait_for_samples(
            lambda s: sum(1 for x in s if x["layer"] == "process") >= 8
        )
    finally:
        collector.stop()
    cpu = collector.thread_cpu_s
    assert cpu is not None
    assert cpu < 0.25, f"sampler thread CPU {cpu:.3f}s exceeded 0.25s upper bound"


@pytest.mark.skipif(not Path("/proc/stat").exists(), reason="procfs required")
def test_sampler_thread_not_in_timing_path() -> None:
    collector = ResourceCollector(
        process_interval=0.02,
        system_interval=0.02,
        container_interval=10.0,
    )
    timing_lock = _TimingLock()
    seen_sampler_frames: list[str] = []
    observed: dict[str, object] = {}

    def be_search() -> None:
        with timing_lock:
            collector.set_stage("sequential_search")
            samples_before = len(collector.samples())
            sampler_ident = collector.sampler_ident
            observed["search_ident"] = threading.get_ident()
            observed["sampler_ident"] = sampler_ident
            observed["owner_during_search"] = timing_lock.owner
            observed["got_sample"] = collector.wait_for_samples(
                lambda s: len(s) > samples_before, timeout=2.0
            )
            observed["samples_delta"] = len(collector.samples()) - samples_before
            frame = sys._current_frames().get(sampler_ident)
            while frame is not None:
                seen_sampler_frames.append(frame.f_code.co_name)
                frame = frame.f_back
            observed["owner_at_snapshot"] = timing_lock.owner

    collector.start("warmup", target_pids={"self": os.getpid()})
    try:
        assert collector.wait_for_samples(lambda s: any(x["layer"] == "process" for x in s))
        search_thread = threading.Thread(target=be_search, name="fake-timing-path")
        search_thread.start()
        search_thread.join(timeout=5.0)
        assert not search_thread.is_alive()
        assert observed["got_sample"] is True
        assert observed["samples_delta"] >= 1
        assert observed["owner_during_search"] == observed["search_ident"]
        assert observed["owner_during_search"] != observed["sampler_ident"]
        assert observed["owner_at_snapshot"] == observed["search_ident"]
        assert timing_lock.owner is None
        assert "be_search" not in seen_sampler_frames
        assert "search" not in seen_sampler_frames
        assert "_run" in seen_sampler_frames
    finally:
        collector.stop()


@pytest.mark.skipif(not Path("/proc/stat").exists(), reason="procfs required")
def test_stage_switch_samples_new_stage_without_waiting_for_interval() -> None:
    collector = ResourceCollector(
        process_interval=60.0,
        system_interval=60.0,
        container_interval=60.0,
    )
    collector.start("warmup", target_pids={"self": os.getpid()})
    try:
        assert collector.wait_for_samples(
            lambda s: any(x["layer"] == "process" and x["stage"] == "warmup" for x in s)
        )
        collector.set_stage("maintenance")
        assert collector.wait_for_samples(
            lambda s: (
                any(x["layer"] == "process" and x["stage"] == "maintenance" for x in s)
                and any(x["layer"] == "system" and x["stage"] == "maintenance" for x in s)
            ),
            timeout=2.0,
        ), "stage switch must wake the sampler instead of waiting a full interval"
    finally:
        collector.stop()
    assert any(s["layer"] == "process" and s["stage"] == "maintenance" for s in collector.samples())
