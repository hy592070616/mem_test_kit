"""Unit tests for loading perf plans from JSON/YAML files."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from mem_eval.common.contracts.perf import (
    PerfCorpus,
    PerfGatewayProfile,
    PerfLoadProfile,
    PerfPlan,
    PerfQA,
    PerfSUTTarget,
    PerfTurn,
    compute_selection_sha256,
)
from mem_eval.common.contracts.serialization import ContractError
from mem_eval_workbench.perf.plan_loader import load_perf_plan


def _plan_dict() -> dict[str, object]:
    turns = (PerfTurn("D1:1", "session_1", "Caroline", "hello"),)
    qa = (PerfQA(0, 1, 1, "hello?", "a" * 64, ("D1:1",)),)
    corpus = PerfCorpus(
        0,
        "sample_0",
        turns,
        qa,
        "b" * 64,
        compute_selection_sha256(turns, qa),
    )
    return PerfPlan(
        run_id="perf-plan-1",
        system="selftest",
        corpus=corpus,
        load=PerfLoadProfile(levels=(1, 2), search_duration_s=0.1, add_multiplier=1),
        gateway=PerfGatewayProfile(
            base_url="http://127.0.0.1:8100",
            model="bge-m3",
            dimensions=1024,
            digest="local-bge-m3",
        ),
        sut=PerfSUTTarget(kind="selftest", base_url="http://127.0.0.1:8200"),
    ).to_dict()


def test_load_plan_from_json_and_override_run_id(tmp_path: Path) -> None:
    path = tmp_path / "plan.json"
    import json

    path.write_text(json.dumps(_plan_dict()), encoding="utf-8")
    loaded = load_perf_plan(path, run_id="override-1")
    assert loaded.run_id == "override-1"
    assert loaded.corpus.turns_count == 1


def test_load_plan_from_yaml_and_generate_run_id(tmp_path: Path) -> None:
    payload = _plan_dict()
    payload.pop("run_id")
    path = tmp_path / "plan.yml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    loaded = load_perf_plan(path)
    assert loaded.run_id.startswith("perf-selftest-")


def test_load_plan_rejects_missing_sections(tmp_path: Path) -> None:
    path = tmp_path / "plan.json"
    path.write_text('{"run_id": "x"}', encoding="utf-8")
    with pytest.raises(ContractError):
        load_perf_plan(path)


def test_shipped_perf_plan_templates_load() -> None:
    root = Path(__file__).resolve().parents[4] / "configs" / "perf"
    for name in ("plan.selftest.example.yml", "plan.jiuwen.example.yml"):
        loaded = load_perf_plan(root / name)
        assert loaded.run_id.startswith("perf-")
        assert loaded.corpus.turns_count == 2
