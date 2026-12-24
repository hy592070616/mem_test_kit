"""Stdlib-only three-layer hardware resource sampler for the bench runner.

One independent daemon thread samples on separate intervals:

* ``process`` (1 s): target PID trees (bench, SUT, children, gateway PIDs) via
  /proc/<pid>/{stat,status,smaps_rollup}: utime/stime/num_threads, VmRSS,
  VmSize, Pss.
* ``container`` (5 s): docker inspect -f '{{.Id}} {{.State.Pid}} {{.Name}}' ->
  /proc/<pid>/cgroup -> cgroup v2 cpu.stat (usec) and memory.current /
  memory.stat (bytes). Stopped or missing containers are skipped and recorded
  as ``metrics={"container_gone": 1.0}``; the sampler never raises.
* ``system`` (1 s): host-wide /proc/stat and /proc/meminfo. Host context only
  (non-attributable per system): label it ``HOST_CONTEXT_LABEL`` in reports.

Executor usage (todo 19)::

    collector = ResourceCollector()  # cpu_cores defaults to os.cpu_count()
    collector.start("warmup", target_pids={"bench": os.getpid(), "sut": pid},
                    containers=[name], gateway_pids={"gateway": gw_pid})
    collector.set_stage("sequential_write")
    collector.stop()
    collector.write_raw(run_dir / "raw" / "resources.jsonl")
    summary["resources"] = collector.aggregate()
    csv.writer(fh).writerows(collector.csv_rows(system))

Contract: raw JSONL lines hold ``t/layer/stage/target/metrics``; ``aggregate()``
returns ``{layer: {stage: {metric: {n, mean, p50, p95, max}}}}`` for layer in
process/container/system (all keys present); ``cpu_pct`` is percent of all host
cores (100 == ``cpu_cores`` busy) and ``cpu_cores`` is equivalent cores; gateway
samples stay out of the process aggregate, are returned by
``gateway_aggregate()`` and emitted as CSV rows with ``system == "gateway"``;
``csv_rows()`` yields ``(system, stage, level, metric, value)`` rows
(``CSV_HEADER``) with layer-prefixed metrics. The sampler thread shares no lock
with the timing path; ``thread_cpu_s`` records its own CPU time. Storage is
direct procfs/cgroup v2 reads (never ``docker stats``); ``STAGES`` lists the
canonical stage names.
"""

from __future__ import annotations

import json
import math
import os
import statistics
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

STAGES = ("warmup", "sequential_write", "sequential_search", "concurrency", "maintenance")
LAYERS = ("process", "container", "system")
STAT_KEYS = ("n", "mean", "p50", "p95", "max")
CSV_HEADER = ("system", "stage", "level", "metric", "value")
HOST_CONTEXT_LABEL = "host_context (non-attributable per system)"
GATEWAY_SYSTEM_LABEL = "gateway"
PROC_ROOT = "/proc"
CGROUP_ROOT = "/sys/fs/cgroup"
DOCKER_BIN = "docker"
DOCKER_TIMEOUT_S = 5.0

MetricStats = dict[str, float | int]
StageSummary = dict[str, MetricStats]
LayerSummary = dict[str, StageSummary]
ResourceSummary = dict[str, LayerSummary]

_STATUS_KEYS = {"VmRSS": "rss_bytes", "VmSize": "vsz_bytes"}


def parse_proc_stat(text: str) -> dict[str, int]:
    """Parse ``/proc/<pid>/stat`` (comm may contain spaces/parens)."""
    rparen = text.rfind(")")
    if rparen < 0:
        raise ValueError("stat line has no closing comm paren")
    rest = text[rparen + 1 :].split()
    if len(rest) < 18:
        raise ValueError("stat line too short")
    return {"ppid": int(rest[1]), "utime": int(rest[11]),
            "stime": int(rest[12]), "num_threads": int(rest[17])}


def parse_proc_status(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        target = _STATUS_KEYS.get(key.strip()) if sep else None
        parts = value.split()
        if target is not None and parts and parts[0].isdigit():
            out[target] = int(parts[0]) * 1024
    return out


def parse_smaps_rollup(text: str) -> dict[str, int]:
    for line in text.splitlines():
        parts = line.partition(":")[2].split() if line.startswith("Pss:") else []
        if parts and parts[0].isdigit():
            return {"pss_bytes": int(parts[0]) * 1024}
    return {}


def parse_cgroup_kv(text: str) -> dict[str, int]:
    """Parse flat ``key value`` counters (cpu.stat usec, memory.stat bytes)."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


def parse_int_file(text: str) -> int:
    return int(text.strip())


def parse_system_cpu_times(text: str) -> tuple[float, float]:
    """Return ``(total, idle)`` jiffies from the aggregate ``cpu`` line."""
    for line in text.splitlines():
        if line.startswith("cpu "):
            fields = [int(item) for item in line.split()[1:]]
            if len(fields) < 4:
                raise ValueError("cpu line too short")
            padded = (fields + [0] * 8)[:8]
            return float(sum(padded)), float(padded[3] + padded[4])
    raise ValueError("no aggregate cpu line in /proc/stat")


def parse_meminfo(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        parts = value.split()
        if sep and parts and parts[0].isdigit():
            out[key.strip()] = int(parts[0]) * 1024
    return out


def system_memory_metrics(meminfo: Mapping[str, int]) -> dict[str, int]:
    """Derive system memory metrics (bytes) from parsed ``/proc/meminfo``."""
    names = {"MemTotal": "mem_total_bytes", "MemAvailable": "mem_available_bytes",
             "MemFree": "mem_free_bytes", "Cached": "mem_cached_bytes"}
    metrics = {names[key]: value for key, value in meminfo.items() if key in names}
    available = metrics.get("mem_available_bytes")
    if available is None and {"MemFree", "Buffers", "Cached"} <= meminfo.keys():
        available = meminfo["MemFree"] + meminfo["Buffers"] + meminfo["Cached"]
        metrics["mem_available_bytes"] = available
    if "mem_total_bytes" in metrics and available is not None:
        metrics["mem_used_bytes"] = max(0, metrics["mem_total_bytes"] - available)
    if "SwapTotal" in meminfo and "SwapFree" in meminfo:
        metrics["swap_used_bytes"] = max(0, meminfo["SwapTotal"] - meminfo["SwapFree"])
    return metrics


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile (0..100) over ``values``."""
    ordered = sorted(float(value) for value in values)
    if not ordered:
        raise ValueError("percentile of empty sequence")
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    low, high = math.floor(rank), math.ceil(rank)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def stat_block(values: Sequence[float]) -> MetricStats:
    """Return ``{n, mean, p50, p95, max}`` for one metric's samples."""
    vals = [float(value) for value in values]
    if not vals:
        raise ValueError("stat_block of empty sequence")
    return {
        "n": len(vals),
        "mean": round(statistics.fmean(vals), 6),
        "p50": round(percentile(vals, 50.0), 6),
        "p95": round(percentile(vals, 95.0), 6),
        "max": round(max(vals), 6),
    }


def sample_record(
    t: float,
    layer: str,
    stage: str,
    target: str,
    metrics: Mapping[str, float | int],
) -> dict[str, Any]:
    """Build one raw JSONL record with ``t/layer/stage/target/metrics`` keys."""
    return {"t": float(t), "layer": layer, "stage": stage,
            "target": target, "metrics": dict(metrics)}


def aggregate_samples(
    samples: Iterable[Mapping[str, Any]],
    *,
    exclude: frozenset[tuple[str, str]] = frozenset(),
) -> ResourceSummary:
    """Aggregate raw samples into ``{layer: {stage: {metric: stats}}}``."""
    buckets: dict[str, dict[str, dict[str, list[float]]]] = {layer: {} for layer in LAYERS}
    for sample in samples:
        layer, target = str(sample.get("layer", "")), str(sample.get("target", ""))
        if layer not in buckets or (layer, target) in exclude:
            continue
        stage_bucket = buckets[layer].setdefault(str(sample.get("stage") or "unknown"), {})
        raw_metrics = sample.get("metrics") or {}
        if not isinstance(raw_metrics, Mapping):
            continue
        for name, value in raw_metrics.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                stage_bucket.setdefault(str(name), []).append(float(value))
    return {
        layer: {
            stage: {name: stat_block(values) for name, values in metrics.items()}
            for stage, metrics in buckets[layer].items()
        }
        for layer in LAYERS
    }


def _normalize_pids(pids: Mapping[str, int] | Sequence[int] | None, prefix: str) -> dict[str, int]:
    if pids is None:
        return {}
    if isinstance(pids, Mapping):
        return {str(label): int(pid) for label, pid in pids.items()}
    return {f"{prefix}:{int(pid)}": int(pid) for pid in pids}


class ResourceCollector:
    """One daemon thread sampling process / container / system resources."""

    def __init__(
        self,
        *,
        cpu_cores: int | None = None,
        process_interval: float = 1.0,
        container_interval: float = 5.0,
        system_interval: float = 1.0,
    ) -> None:
        cores = os.cpu_count() if cpu_cores is None else int(cpu_cores)
        if not cores or cores < 1:
            raise ValueError("cpu_cores must be a positive integer")
        if min(process_interval, container_interval, system_interval) <= 0:
            raise ValueError("sampling intervals must be positive")
        self.cpu_cores = int(cores)
        intervals = (float(process_interval), float(container_interval), float(system_interval))
        pairs = zip(LAYERS, intervals, strict=True)
        self._intervals = {layer: value for layer, value in pairs}
        self._stage = "warmup"
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._sample_cond = threading.Condition(threading.RLock())
        self._samples: list[dict[str, Any]] = []
        self._targets: dict[str, int] = {}
        self._gateway_targets: dict[str, int] = {}
        self._containers: dict[str, str] = {}
        self._proc_prev: dict[tuple[str, int], tuple[int, float]] = {}
        self._proc_prev_t: dict[str, float] = {}
        self._container_prev: dict[str, tuple[int, float]] = {}
        self._system_prev: tuple[float, float, float] | None = None
        self._thread_cpu_s: float | None = None
        try:
            self._clock_ticks = float(os.sysconf("SC_CLK_TCK")) or 100.0
        except (AttributeError, OSError, ValueError):
            self._clock_ticks = 100.0

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def sampler_ident(self) -> int | None:
        return self._thread.ident if self._thread is not None else None

    @property
    def thread_cpu_s(self) -> float | None:
        return self._thread_cpu_s

    def start(
        self,
        stage: str,
        *,
        target_pids: Mapping[str, int] | Sequence[int] = (),
        containers: Mapping[str, str] | Sequence[str] = (),
        gateway_pids: Mapping[str, int] | Sequence[int] = (),
    ) -> None:
        """Start sampling; ``target_pids`` includes descendant trees per round."""
        if self.running:
            raise RuntimeError("collector already running")
        self.set_stage(stage)
        self._targets = _normalize_pids(target_pids, "pid")
        self._gateway_targets = _normalize_pids(gateway_pids, "gateway")
        if isinstance(containers, Mapping):
            self._containers = {str(label): str(name) for label, name in containers.items()}
        else:
            self._containers = {str(name): str(name) for name in containers}
        with self._sample_cond:
            self._samples = []
        self._proc_prev.clear()
        self._proc_prev_t.clear()
        self._container_prev.clear()
        self._system_prev = None
        self._thread_cpu_s = None
        self._stop_event.clear()
        name = "bench-resource-sampler"
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def set_stage(self, stage: str) -> None:
        """Tag subsequent samples with ``stage`` (warmup, sequential_write, ...)."""
        value = str(stage).strip()
        if not value:
            raise ValueError("stage must be a non-empty string")
        self._stage = value

    def stop(self) -> None:
        """Stop the sampler thread and wait for it to exit."""
        thread = self._thread
        if thread is None:
            return
        self._stop_event.set()
        if thread.is_alive():
            thread.join(timeout=10.0)
        self._thread = None

    def samples(self) -> list[dict[str, Any]]:
        """Snapshot of raw samples collected so far."""
        with self._sample_cond:
            return list(self._samples)

    def wait_for_samples(
        self,
        predicate: Callable[[list[dict[str, Any]]], bool],
        timeout: float = 5.0,
    ) -> bool:
        """Block until ``predicate(samples)`` holds (woken per sample) or timeout."""
        deadline = time.monotonic() + timeout
        with self._sample_cond:
            while True:
                if predicate(self._samples):
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._sample_cond.wait(remaining)

    def write_raw(self, path: str | os.PathLike[str]) -> int:
        """Write raw samples as JSONL (one record per line); returns line count."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        snapshot = self.samples()
        with target.open("w", encoding="utf-8") as handle:
            for sample in snapshot:
                handle.write(json.dumps(sample, ensure_ascii=False, sort_keys=True) + "\n")
        return len(snapshot)

    def aggregate(self) -> ResourceSummary:
        """Aggregate non-gateway samples into the fixed ``resources`` shape."""
        exclude = frozenset(("process", label) for label in self._gateway_targets)
        return aggregate_samples(self.samples(), exclude=exclude)

    def gateway_aggregate(self) -> LayerSummary:
        """Aggregate gateway process samples separately (not attributed to any system)."""
        gateway = self._gateway_targets
        samples = [s for s in self.samples() if s["layer"] == "process" and s["target"] in gateway]
        return aggregate_samples(samples)["process"]

    def csv_rows(self, system: str = "resources") -> list[tuple[str, str, int, str, float | int]]:
        """Return summary.csv long rows ``(system, stage, level, metric, value)``."""
        summary = self.aggregate()
        sources: list[tuple[str, LayerSummary, str]] = [
            (HOST_CONTEXT_LABEL if layer == "system" else system, summary[layer], layer)
            for layer in LAYERS
        ] + [(GATEWAY_SYSTEM_LABEL, self.gateway_aggregate(), "gateway")]
        rows: list[tuple[str, str, int, str, float | int]] = []
        for label, layer_summary, prefix in sources:
            for stage, metrics in layer_summary.items():
                for metric, stats in metrics.items():
                    for stat_name in STAT_KEYS:
                        rows.append((label, stage, 1, f"{prefix}.{metric}.{stat_name}",
                                     stats[stat_name]))
        return rows

    def _run(self) -> None:
        started_cpu = time.thread_time()
        next_due = {layer: 0.0 for layer in LAYERS}
        try:
            while not self._stop_event.is_set():
                for layer in LAYERS:
                    if self._stop_event.is_set():
                        break
                    if time.monotonic() >= next_due[layer]:
                        self._sample_layer(layer)
                        next_due[layer] = time.monotonic() + self._intervals[layer]
                wait_s = min(next_due.values()) - time.monotonic()
                if wait_s > 0:
                    self._stop_event.wait(wait_s)
        finally:
            self._thread_cpu_s = time.thread_time() - started_cpu

    def _sample_layer(self, layer: str) -> None:
        samplers = {"process": self._sample_processes, "container": self._sample_containers,
                    "system": self._sample_system}
        samplers[layer]()

    def _emit(self, layer: str, target: str, metrics: MetricStats, t: float) -> None:
        record = sample_record(t, layer, self._stage, target, metrics)
        with self._sample_cond:
            self._samples.append(record)
            self._sample_cond.notify_all()

    @staticmethod
    def _scan_proc() -> dict[int, dict[str, int]]:
        table: dict[int, dict[str, int]] = {}
        try:
            entries = list(Path(PROC_ROOT).iterdir())
        except OSError:
            return table
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                text = (entry / "stat").read_text(encoding="utf-8", errors="replace")
                table[int(entry.name)] = parse_proc_stat(text)
            except (OSError, ValueError):
                continue
        return table

    @staticmethod
    def _tree_pids(root_pid: int, table: Mapping[int, Mapping[str, int]]) -> list[int]:
        if root_pid not in table:
            return []
        children: dict[int, list[int]] = {}
        for pid, info in table.items():
            children.setdefault(int(info["ppid"]), []).append(pid)
        result: list[int] = []
        stack = [root_pid]
        while stack:
            pid = stack.pop()
            result.append(pid)
            stack.extend(children.get(pid, ()))
        return result

    @staticmethod
    def _tree_memory(pids: Sequence[int]) -> dict[str, int]:
        totals: dict[str, int] = {}
        parsers = (("status", parse_proc_status), ("smaps_rollup", parse_smaps_rollup))
        for pid in pids:
            base = Path(PROC_ROOT, str(pid))
            for name, parser in parsers:
                try:
                    parsed = parser((base / name).read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    parsed = {}
                for key, value in parsed.items():
                    totals[key] = totals.get(key, 0) + value
        return totals

    def _sample_processes(self) -> None:
        now_wall, now_mono = time.time(), time.monotonic()
        table = self._scan_proc()
        seen_pairs: set[tuple[str, int]] = set()
        for label, root_pid in {**self._targets, **self._gateway_targets}.items():
            pids = self._tree_pids(root_pid, table)
            if not pids:
                continue
            metrics: MetricStats = dict(self._tree_memory(pids))
            metrics.update(self._tree_cpu(label, pids, table, now_mono))
            metrics["num_threads"] = sum(int(table[pid]["num_threads"]) for pid in pids)
            seen_pairs.update((label, pid) for pid in pids)
            self._emit("process", label, metrics, now_wall)
        for key in list(self._proc_prev):
            if key not in seen_pairs:
                del self._proc_prev[key]

    def _tree_cpu(
        self,
        label: str,
        pids: Sequence[int],
        table: Mapping[int, Mapping[str, int]],
        now_mono: float,
    ) -> dict[str, float]:
        previous_t = self._proc_prev_t.get(label)
        delta_ticks = 0
        for pid in pids:
            current = int(table[pid]["utime"]) + int(table[pid]["stime"])
            previous = self._proc_prev.get((label, pid))
            if previous is not None and current >= previous[0]:
                delta_ticks += current - previous[0]
            self._proc_prev[(label, pid)] = (current, now_mono)
        self._proc_prev_t[label] = now_mono
        if previous_t is None or now_mono - previous_t <= 0:
            return {}
        cores = delta_ticks / self._clock_ticks / (now_mono - previous_t)
        return {"cpu_cores": round(cores, 6), "cpu_pct": round(100.0 * cores / self.cpu_cores, 6)}

    def _sample_containers(self) -> None:
        if not self._containers:
            return
        now_wall, now_mono = time.time(), time.monotonic()
        for label, name in self._containers.items():
            self._emit("container", label, self._container_metrics(label, name, now_mono), now_wall)

    def _container_metrics(self, label: str, name: str, now_mono: float) -> MetricStats:
        gone: MetricStats = {"container_gone": 1.0}
        inspected = self._docker_inspect(name)
        if inspected is None:
            self._container_prev.pop(label, None)
            return gone
        container_id, pid = inspected
        cgroup_dir = self._cgroup_dir(container_id, pid)
        if cgroup_dir is None:
            self._container_prev.pop(label, None)
            return gone
        try:
            cpu = parse_cgroup_kv((cgroup_dir / "cpu.stat").read_text(encoding="utf-8"))
            mem_current = parse_int_file(
                (cgroup_dir / "memory.current").read_text(encoding="utf-8")
            )
            mem_stat = parse_cgroup_kv((cgroup_dir / "memory.stat").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._container_prev.pop(label, None)
            return gone
        metrics: MetricStats = {
            "mem_current_bytes": mem_current,
            "mem_anon_bytes": mem_stat.get("anon", 0),
            "mem_file_bytes": mem_stat.get("file", 0),
        }
        usage_usec = cpu.get("usage_usec")
        previous = self._container_prev.get(label)
        if usage_usec is not None and previous is not None:
            elapsed, delta = now_mono - previous[1], usage_usec - previous[0]
            if elapsed > 0 and delta >= 0:
                cores = delta / 1_000_000.0 / elapsed
                metrics["cpu_cores"] = round(cores, 6)
                metrics["cpu_pct"] = round(100.0 * cores / self.cpu_cores, 6)
        if usage_usec is not None:
            self._container_prev[label] = (usage_usec, now_mono)
        return metrics

    @staticmethod
    def _docker_inspect(name: str) -> tuple[str, int] | None:
        command = [DOCKER_BIN, "inspect", "-f", "{{.Id}} {{.State.Pid}} {{.Name}}", name]
        try:
            done = subprocess.run(command, capture_output=True, text=True,
                                  timeout=DOCKER_TIMEOUT_S, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        lines = done.stdout.strip().splitlines() if done.returncode == 0 else []
        parts = lines[0].split() if lines else []
        if len(parts) < 2 or not parts[1].isdigit():
            return None
        return (parts[0], int(parts[1])) if int(parts[1]) > 0 else None

    @staticmethod
    def _cgroup_dir(container_id: str, pid: int) -> Path | None:
        needle = f"docker-{container_id}.scope"
        try:
            cgroup_text = Path(PROC_ROOT, str(pid), "cgroup").read_text(encoding="utf-8")
        except OSError:
            cgroup_text = ""
        for line in cgroup_text.splitlines():
            relative = line.rsplit("::", 1)[-1].strip() if needle in line else ""
            candidate = Path(CGROUP_ROOT) / relative.lstrip("/")
            if relative and candidate.is_dir():
                return candidate
        fallback = Path(CGROUP_ROOT) / "system.slice" / needle
        return fallback if fallback.is_dir() else None

    def _sample_system(self) -> None:
        now_wall, now_mono = time.time(), time.monotonic()
        metrics: MetricStats = {}
        total: float | None = None
        idle: float | None = None
        try:
            stat_text = Path(PROC_ROOT, "stat").read_text(encoding="utf-8")
            total, idle = parse_system_cpu_times(stat_text)
        except (OSError, ValueError):
            total = idle = None
        if total is not None and idle is not None:
            previous = self._system_prev
            if previous is not None:
                elapsed, delta_total, delta_idle = (
                    now_mono - previous[0],
                    total - previous[1],
                    idle - previous[2],
                )
                if elapsed > 0 and delta_total > 0:
                    busy = max(0.0, min(1.0, (delta_total - delta_idle) / delta_total))
                    metrics["cpu_cores"] = round(busy * self.cpu_cores, 6)
                    metrics["cpu_pct"] = round(100.0 * busy, 6)
            self._system_prev = (now_mono, total, idle)
        try:
            meminfo = parse_meminfo(Path(PROC_ROOT, "meminfo").read_text(encoding="utf-8"))
        except OSError:
            meminfo = {}
        metrics.update(system_memory_metrics(meminfo))
        self._emit("system", "host", metrics, now_wall)
