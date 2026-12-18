"""Unit tests for the mem-perf CLI parser and failure path."""

from __future__ import annotations

from pathlib import Path

from mem_eval_workbench.cli.perf_cli import _build_parser, main


def test_parser_exposes_perf_commands() -> None:
    parser = _build_parser()
    choices = parser._subparsers._group_actions[0].choices  # type: ignore[attr-defined]
    assert {"run", "verify", "report", "compare", "gateway", "sut"} <= set(choices)
    parsed = parser.parse_args(["run", "--config", "plan.yml", "--perf-root", "perf"])
    assert parsed.action == "run"
    assert parsed.config == Path("plan.yml")
    assert parsed.perf_root == Path("perf")


def test_verify_returns_nonzero_for_missing_run(tmp_path: Path) -> None:
    assert main(["verify", "--run-dir", str(tmp_path / "missing")]) != 0
