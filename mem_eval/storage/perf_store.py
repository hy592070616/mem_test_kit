"""SQLite persistence for perf-profile runs, level summaries, and sample refs."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval.storage.schema import (
    connect_sqlite,
    init_run_store_schema,
    now_utc,
    write_transaction,
)


class PerfStoreError(RuntimeError):
    """Raised when a perf table operation cannot be performed."""


@dataclass(frozen=True)
class PerfRunRegistration:
    """Immutable identity fields written when a perf run starts."""

    run_id: str
    system: str
    sut_kind: str
    method_fingerprint: str
    deployment_fingerprint: str
    measurement_fingerprint: str
    plan_path: str
    plan_sha256: str


@dataclass(frozen=True)
class PerfLevelRecord:
    """One serialized level result keyed by run, round, kind, and level."""

    run_id: str
    round_label: str
    kind: str
    level: int
    result: Mapping[str, Any]


@dataclass(frozen=True)
class PerfSamplesReference:
    """Artifact-store reference for one level's raw request samples."""

    run_id: str
    round_label: str
    kind: str
    level: int
    path: str
    sha256: str
    size: int
    sample_count: int


def _json_bytes(value: Mapping[str, Any]) -> bytes:
    return json.dumps(
        dict(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


class PerfRunStore:
    """Perf-specific tables hosted in the same SQLite database as ``RunStore``."""

    def __init__(self, database_path: str | Path, *, read_only: bool = False) -> None:
        self.database_path = Path(database_path).resolve()
        self._read_only = read_only
        if read_only:
            if not self.database_path.is_file():
                raise PerfStoreError(f"read-only perf store does not exist: {self.database_path}")
        else:
            init_run_store_schema(self.database_path)

    def register_run(self, registration: PerfRunRegistration) -> None:
        if self._read_only:
            raise PerfStoreError("cannot register a perf run in read-only mode")
        now = now_utc().isoformat()
        with write_transaction(self.database_path) as connection:
            connection.execute(
                """
                INSERT INTO perf_runs (
                    run_id, status, system, sut_kind, method_fingerprint,
                    deployment_fingerprint, measurement_fingerprint, plan_path,
                    plan_sha256, created_at, updated_at
                ) VALUES (?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    registration.run_id,
                    registration.system,
                    registration.sut_kind,
                    registration.method_fingerprint,
                    registration.deployment_fingerprint,
                    registration.measurement_fingerprint,
                    registration.plan_path,
                    registration.plan_sha256,
                    now,
                    now,
                ),
            )

    def finish_run(
        self,
        run_id: str,
        status: str,
        *,
        summary_path: str = "",
        summary_sha256: str = "",
    ) -> None:
        if self._read_only:
            raise PerfStoreError("cannot finish a perf run in read-only mode")
        now = now_utc().isoformat()
        with write_transaction(self.database_path) as connection:
            cursor = connection.execute(
                """
                UPDATE perf_runs
                SET status = ?, summary_path = ?, summary_sha256 = ?, updated_at = ?
                WHERE run_id = ?
                """,
                (status, summary_path, summary_sha256, now, run_id),
            )
            if cursor.rowcount == 0:
                raise PerfStoreError(f"perf run not found: {run_id}")

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            row = connection.execute(
                "SELECT * FROM perf_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_runs(
        self,
        *,
        system: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        if system:
            clauses.append("system = ?")
            values.append(system)
        if status:
            clauses.append("status = ?")
            values.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(max(1, min(int(limit), 1000)))
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            rows = connection.execute(
                f"SELECT * FROM perf_runs {where} ORDER BY created_at DESC, run_id DESC LIMIT ?",
                values,
            ).fetchall()
        return [dict(row) for row in rows]

    def upsert_level(self, record: PerfLevelRecord) -> None:
        if self._read_only:
            raise PerfStoreError("cannot write a perf level in read-only mode")
        valid = 0 if bool(record.result.get("invalid")) else 1
        now = now_utc().isoformat()
        with write_transaction(self.database_path) as connection:
            exists = connection.execute(
                "SELECT 1 FROM perf_runs WHERE run_id = ?",
                (record.run_id,),
            ).fetchone()
            if exists is None:
                raise PerfStoreError(f"perf run not found: {record.run_id}")
            connection.execute(
                """
                INSERT INTO perf_levels (
                    run_id, round_label, kind, level, valid, result_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, round_label, kind, level)
                DO UPDATE SET valid = excluded.valid,
                              result_json = excluded.result_json,
                              updated_at = excluded.updated_at
                """,
                (
                    record.run_id,
                    record.round_label,
                    record.kind,
                    record.level,
                    valid,
                    _json_bytes(record.result),
                    now,
                ),
            )

    def list_levels(
        self,
        run_id: str,
        *,
        round_label: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT round_label, result_json, valid FROM perf_levels WHERE run_id = ?"
        values: list[Any] = [run_id]
        if round_label is not None:
            sql += " AND round_label = ?"
            values.append(round_label)
        sql += " ORDER BY round_label, kind, level"
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            rows = connection.execute(sql, values).fetchall()
        output = []
        for row in rows:
            output.append(
                {
                    "round_label": row["round_label"],
                    "result": json.loads(bytes(row["result_json"]).decode("utf-8")),
                    "valid": bool(row["valid"]),
                }
            )
        return output

    def add_samples_ref(self, reference: PerfSamplesReference) -> None:
        if self._read_only:
            raise PerfStoreError("cannot write a samples reference in read-only mode")
        now = now_utc().isoformat()
        with write_transaction(self.database_path) as connection:
            connection.execute(
                """
                INSERT INTO perf_samples (
                    run_id, round_label, kind, level, artifact_path,
                    artifact_sha256, artifact_size, sample_count, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, round_label, kind, level)
                DO UPDATE SET artifact_path = excluded.artifact_path,
                              artifact_sha256 = excluded.artifact_sha256,
                              artifact_size = excluded.artifact_size,
                              sample_count = excluded.sample_count,
                              created_at = excluded.created_at
                """,
                (
                    reference.run_id,
                    reference.round_label,
                    reference.kind,
                    reference.level,
                    reference.path,
                    reference.sha256,
                    reference.size,
                    reference.sample_count,
                    now,
                ),
            )

    def get_samples_ref(
        self,
        run_id: str,
        round_label: str,
        kind: str,
        level: int,
    ) -> dict[str, Any] | None:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            row = connection.execute(
                """
                SELECT artifact_path AS path, artifact_sha256 AS sha256,
                       artifact_size AS size, sample_count
                FROM perf_samples
                WHERE run_id = ? AND round_label = ? AND kind = ? AND level = ?
                """,
                (run_id, round_label, kind, level),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_samples_refs(self, run_id: str) -> list[dict[str, Any]]:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            rows = connection.execute(
                """
                SELECT round_label, kind, level, artifact_path AS path,
                       artifact_sha256 AS sha256, artifact_size AS size, sample_count
                FROM perf_samples
                WHERE run_id = ?
                ORDER BY round_label, kind, level
                """,
                (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]


__all__ = [
    "PerfLevelRecord",
    "PerfRunRegistration",
    "PerfRunStore",
    "PerfSamplesReference",
    "PerfStoreError",
]
