"""Unit tests for perf isolation configuration and environment checks."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from mem_eval.common.contracts.perf import PerfGatewayProfile
from mem_eval_workbench.perf.isolation import (
    IsolationConfig,
    gateway_health_problems,
    isolation_problems,
    load_isolation_config,
)


def test_load_isolation_config_from_yaml(tmp_path: Path) -> None:
    path = tmp_path / "isolation.yml"
    path.write_text(
        yaml.safe_dump(
            {
                "enabled": True,
                "allowed_container_patterns": ["^agent-memory-evaluation-"],
                "stop_commands": [["docker", "compose", "stop"]],
            }
        ),
        encoding="utf-8",
    )
    config = load_isolation_config(path, default_lock_path=tmp_path / "perf.lock")
    assert config.enabled is True
    assert config.allowed_container_patterns == ("^agent-memory-evaluation-",)
    assert config.stop_commands == (("docker", "compose", "stop"),)
    assert config.lock_path == str(tmp_path / "perf.lock")


def test_load_isolation_config_rejects_unknown_keys(tmp_path: Path) -> None:
    path = tmp_path / "isolation.yml"
    path.write_text("enabled: true\nunknown: 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unknown"):
        load_isolation_config(path, default_lock_path=tmp_path / "perf.lock")


def test_isolation_problems_flags_unlisted_containers() -> None:
    config = IsolationConfig(
        enabled=True,
        lock_path="/tmp/perf.lock",
        allowed_container_patterns=("^agent-memory-",),
    )
    containers = [
        {"name": "agent-memory-evaluation-redis-1"},
        {"name": "bench-memos-api"},
    ]
    problems = isolation_problems(containers, config)
    assert len(problems) == 1
    assert "bench-memos-api" in problems[0]
    disabled = IsolationConfig(enabled=False, lock_path="/tmp/perf.lock")
    assert isolation_problems(containers, disabled) == []


def test_gateway_health_problems_compare_profile() -> None:
    profile = PerfGatewayProfile(
        base_url="http://127.0.0.1:8100",
        model="bge-m3",
        dimensions=1024,
        digest="local-bge-m3",
        workers=1,
        batch_max=16,
        batch_window_s=0.02,
        max_length=1024,
        backlog=256,
    )
    health = {
        "ok": True,
        "model": "bge-m3",
        "dim": 1024,
        "digest": "local-bge-m3",
        "workers": 1,
        "batch_max": 16,
        "batch_window_s": 0.02,
        "max_length": 1024,
        "backlog": 256,
    }
    assert gateway_health_problems(health, profile) == []
    assert gateway_health_problems({**health, "dim": 768}, profile)
    assert gateway_health_problems({**health, "model": "other"}, profile)
    assert gateway_health_problems({"ok": False}, profile)
