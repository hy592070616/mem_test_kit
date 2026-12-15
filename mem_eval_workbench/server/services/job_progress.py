"""Read-only, WAL-aware evaluation job projection shared by batches and tasks."""

from __future__ import annotations

import json
import os
import sqlite3
from functools import lru_cache
from pathlib import Path
from typing import Any


@lru_cache(maxsize=512)
def _cached_job_progress(
    db_str: str, mtime_ns: int, size: int, wal_mtime_ns: int, wal_size: int
) -> dict[str, dict[str, int]]:
    del mtime_ns, size, wal_mtime_ns, wal_size
    counts: dict[str, dict[str, int]] = {}
    try:
        conn = sqlite3.connect(f"{Path(db_str).as_uri()}?mode=ro", uri=True, timeout=0.5)
        try:
            cur = conn.execute(
                "SELECT kind, status, COUNT(*) FROM evaluation_jobs GROUP BY kind, status"
            )
            for kind, status, cnt in cur.fetchall():
                bucket = counts.setdefault(str(kind), {"total": 0, "succeeded": 0, "running": 0})
                val = int(cnt)
                bucket[str(status)] = bucket.get(str(status), 0) + val
                bucket["total"] += val
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return counts


@lru_cache(maxsize=512)
def _read_cached_json(path_str: str, mtime_ns: int, size: int) -> dict[str, Any]:
    del mtime_ns, size
    try:
        data = json.loads(Path(path_str).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_json_if_exists(path: Path) -> dict[str, Any]:
    try:
        st = path.stat()
    except OSError:
        return {}
    return _read_cached_json(str(path.resolve()), st.st_mtime_ns, st.st_size)


def _count_frozen_totals(frozen_dir: Path) -> tuple[int, int]:
    manifest = _load_json_if_exists(frozen_dir / "mini8-selection-manifest.json")
    sources = manifest.get("sources")
    if isinstance(sources, dict) and sources:
        hist_total = sum(
            int(v.get("history_count") or 0) for v in sources.values() if isinstance(v, dict)
        )
        query_total = sum(
            int(v.get("query_count") or 0) for v in sources.values() if isinstance(v, dict)
        )
        if hist_total > 0 or query_total > 0:
            return hist_total, query_total
    hist_dir = frozen_dir / "artifacts" / "canonical" / "histories"
    query_dir = frozen_dir / "artifacts" / "canonical" / "queries"
    return _count_json_files(hist_dir), _count_json_files(query_dir)


def _count_json_files(directory: Path, prefix: str = "") -> int:
    count = 0
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if (
                    entry.name.startswith(prefix)
                    and entry.name.endswith(".json")
                    and entry.is_file()
                ):
                    count += 1
    except OSError:
        return 0
    return count


def _count_score_results(scores_dir: Path) -> int:
    total = 0
    try:
        with os.scandir(scores_dir) as query_dirs:
            for q_entry in query_dirs:
                if not q_entry.is_dir():
                    continue
                total += _count_cutoff_results(q_entry.path)
    except OSError:
        return 0
    return total


def _count_cutoff_results(query_dir_path: str) -> int:
    found = 0
    try:
        with os.scandir(query_dir_path) as cutoff_dirs:
            for c_entry in cutoff_dirs:
                if c_entry.is_dir() and (Path(c_entry.path) / "result.json").is_file():
                    found += 1
    except OSError:
        return 0
    return found


def _read_competitor_job_progress(run_dir: Path) -> dict[str, dict[str, int]]:
    """Fallback live progress for competitor targets that do not use SQLite RunStore."""
    spec = _load_json_if_exists(run_dir / "run-spec.json")
    if not spec:
        return {}
    raw_subject = spec.get("subject")
    subject: dict[str, Any] = raw_subject if isinstance(raw_subject, dict) else {}
    frozen_raw = str(spec.get("frozen_dir") or "").strip()
    if subject.get("subject_type") != "competitor" and not frozen_raw:
        return {}

    frozen_dir = Path(frozen_raw) if frozen_raw else run_dir
    hist_total, raw_query_total = _count_frozen_totals(frozen_dir)
    raw_cfg = spec.get("config_group")
    cfg: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
    raw_cutoffs = cfg.get("cutoffs")
    cutoffs: list[Any] = raw_cutoffs if isinstance(raw_cutoffs, list) else []
    query_total = raw_query_total * max(1, len(cutoffs))

    hist_done = _count_json_files(run_dir, prefix="history-")
    query_done = _count_score_results(run_dir / "scores")

    counts: dict[str, dict[str, int]] = {}
    if hist_total > 0 or hist_done > 0:
        counts["history_build"] = {
            "total": max(hist_total, hist_done),
            "succeeded": hist_done,
            "running": 0,
        }
    if query_total > 0 or query_done > 0:
        counts["query_eval"] = {
            "total": max(query_total, query_done),
            "succeeded": query_done,
            "running": 0,
        }
    return counts


@lru_cache(maxsize=512)
def _cached_completed_competitor_progress(
    run_dir_str: str,
    report_mtime_ns: int,
    report_size: int,
) -> dict[str, dict[str, int]]:
    del report_mtime_ns, report_size
    return _read_competitor_job_progress(Path(run_dir_str))


def read_job_progress(run_dir: Path) -> dict[str, dict[str, int]]:
    """Inspect evaluation job counters from SQLite RunStore or competitor artifacts."""
    root = Path(run_dir)
    db_path = root / "runtime" / "run_store.sqlite3"
    try:
        st = db_path.stat()
    except OSError:
        try:
            rst = (root / "daily_eval_report.json").stat()
        except OSError:
            return _read_competitor_job_progress(root)
        cached_comp = _cached_completed_competitor_progress(
            str(root.resolve()), rst.st_mtime_ns, rst.st_size
        )
        return {k: dict(v) for k, v in cached_comp.items()}
    try:
        wst = db_path.with_name(f"{db_path.name}-wal").stat()
        wal_sig = (wst.st_mtime_ns, wst.st_size)
    except OSError:
        wal_sig = (0, 0)
    cached = _cached_job_progress(
        str(db_path.resolve()), st.st_mtime_ns, st.st_size, wal_sig[0], wal_sig[1]
    )
    return {k: dict(v) for k, v in cached.items()}
