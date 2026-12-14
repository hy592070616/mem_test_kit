"""Terminal presentation and automation contracts for the three public CLIs."""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from mem_eval_workbench.cli import daily_cli, eval_cli, workbench_cli


class Terminal(io.StringIO):
    @staticmethod
    def isatty() -> bool:
        return True


def terminal(monkeypatch: pytest.MonkeyPatch) -> tuple[Terminal, Terminal]:
    stdout, stderr = Terminal(), Terminal()
    monkeypatch.setattr("sys.stdout", stdout)
    monkeypatch.setattr("sys.stderr", stderr)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.delenv("NO_COLOR", raising=False)
    return stdout, stderr


@pytest.mark.parametrize(
    ("cli", "name", "command", "description"),
    [
        (eval_cli, "mem-eval", "cache-doctor", "响应缓存"),
        (daily_cli, "mem-daily", "summary", "汇总"),
        (workbench_cli, "mem-workbench", "serve", "工作台"),
    ],
)
def test_command_menu(monkeypatch, cli, name, command, description) -> None:
    stdout, stderr = terminal(monkeypatch)
    assert cli.main(["--help"]) == 0
    menu = stdout.getvalue()
    assert "\033[" in menu
    assert "--help" in menu
    assert f"{name} <命令>" in menu
    assert any(command in line and description in line for line in menu.splitlines())
    assert "positional arguments" not in menu
    assert stderr.getvalue() == ""


@pytest.mark.parametrize(("key", "value"), [("NO_COLOR", "1"), ("TERM", "dumb")])
def test_plain_subcommand_help_groups_required_options(monkeypatch, key: str, value: str) -> None:
    stdout, _ = terminal(monkeypatch)
    monkeypatch.setenv(key, value)
    assert workbench_cli.main(["serve", "--help"]) == 0
    menu = stdout.getvalue()
    assert "\033[" not in menu
    assert menu.index("必填参数") < menu.index("--sut") < menu.index("可选参数")
    assert menu.count("--max-concurrent") == 1
    assert "--ask-key" in menu and "--help" in menu


def test_usage_error_gives_specific_help_and_preserves_exit_code(monkeypatch) -> None:
    stdout, stderr = terminal(monkeypatch)
    assert daily_cli.main(["summary"]) == 2
    message = stderr.getvalue()
    assert "缺少必填参数" in message
    assert "--date-dir" in message and "mem-daily summary --help" in message
    assert stdout.getvalue() == ""


def test_report_paths_only_on_interactive_stderr(monkeypatch, tmp_path: Path) -> None:
    stdout, stderr = terminal(monkeypatch)
    args = ["trend", "--reports-root", str(tmp_path)]
    assert daily_cli.main(args) == 0
    assert stdout.getvalue() == ""
    assert str(tmp_path.resolve() / "daily-trend.html") in stderr.getvalue()
    with patch("sys.stderr", new_callable=io.StringIO) as pipe:
        assert daily_cli.main(args) == 0
        assert pipe.getvalue() == ""


def test_suite_shows_outcome_without_dumping_payload(monkeypatch, tmp_path: Path) -> None:
    stdout, stderr = terminal(monkeypatch)
    result = {
        "entries": [{"target_id": "demo", "status": "time_boxed", "error": "private detail"}],
        "summary": {"html_path": "demo/daily-summary.html"},
    }
    with patch("mem_eval_workbench.daily.runner.run_daily_suite", return_value=(3, result)):
        assert daily_cli.main(["run", "--bench", str(tmp_path), "--no-auto-update"]) == 3
    message = stderr.getvalue()
    assert "时间" in message and "demo/daily-summary.html" in message
    assert "private detail" not in message and stdout.getvalue() == ""


def test_json_output_stays_plain_even_in_terminal(monkeypatch, tmp_path: Path) -> None:
    stdout, _ = terminal(monkeypatch)
    payload = {"dry_run": True, "items": []}
    with patch("mem_eval_workbench.daily.retention.prune_reports_root", return_value=payload):
        assert daily_cli.main(["prune", "--reports-root", str(tmp_path)]) == 0
    assert json.loads(stdout.getvalue()) == payload


def test_piped_help_and_errors_are_plain(capsys) -> None:
    assert daily_cli.main(["--help"]) == 0
    assert daily_cli.main(["prune", "--reports-root", ".", "--keep-days", "0"]) == 2
    out, err = capsys.readouterr()
    assert "summary" in out and "\033[" not in out
    assert err.startswith("error: ") and "\033[" not in err


def test_configuration_error_identifies_command_and_redacts_credentials(monkeypatch) -> None:
    stdout, stderr = terminal(monkeypatch)
    error = ValueError("Authorization: Bearer dummy-credential")
    with patch("mem_eval.engine.workers.ir_runner.main", side_effect=error):
        assert eval_cli.main(["ir"]) == 2
    assert "mem-eval ir --help" in stderr.getvalue()
    assert "dummy-credential" not in stderr.getvalue()
    assert stdout.getvalue() == ""


def test_narrow_help_stacks_descriptions(monkeypatch) -> None:
    stdout, _ = terminal(monkeypatch)
    monkeypatch.setenv("COLUMNS", "40")
    monkeypatch.setenv("NO_COLOR", "1")
    assert daily_cli.main(["--help"]) == 0
    assert "summary\n      生成" in stdout.getvalue()
