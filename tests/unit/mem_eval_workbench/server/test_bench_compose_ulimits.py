"""Compose nofile ulimits for the bench Qdrant/Docker stacks.

Docker's default soft nofile (1024) is too low for Qdrant startup recovery
once the persistent bench volumes accumulate segments; every service in the
memos stack and the mem0 Qdrant service must request at least 65536.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from mem_eval_workbench.server.services import bench_stacks

ROOT = Path(__file__).resolve().parents[4]
MIN_NOFILE = 65536


def _nofile_limits(rel_path: Path, service: str) -> tuple[int, int]:
    doc: Any = yaml.safe_load((ROOT / rel_path).read_text(encoding="utf-8"))
    ulimits = doc["services"][service]["ulimits"]["nofile"]
    return int(ulimits["soft"]), int(ulimits["hard"])


def test_memos_stack_services_raise_nofile() -> None:
    for service in ("qdrant", "neo4j", "api"):
        soft, hard = _nofile_limits(bench_stacks.MEMOS_COMPOSE_REL, service)
        assert soft >= MIN_NOFILE and hard >= MIN_NOFILE, (service, soft, hard)


def test_mem0_qdrant_raises_nofile() -> None:
    soft, hard = _nofile_limits(bench_stacks.MEM0_COMPOSE_REL, "qdrant")
    assert soft >= MIN_NOFILE and hard >= MIN_NOFILE, (soft, hard)
