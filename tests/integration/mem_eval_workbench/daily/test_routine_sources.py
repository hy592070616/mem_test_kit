"""Exercise the plan-to-checkout path with isolated local git origins and no evaluation."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from mem_eval_workbench.cli import daily_cli
from mem_eval_workbench.daily import runner, runner_targets, sut_source_git
from mem_eval_workbench.daily.routine_sources import (
    DEFAULT_KIT_REPO,
    KIT_REEXEC_ENV,
    competitor_source,
    default_competitors,
)
from mem_eval_workbench.daily.suite_config import load_suite_config

_AGENT = "https://gitcode.com/openJiuwen/agent-memory.git"
_FORK = "https://gitcode.com/example/agent-memory.git"
_TARGETS = "agent_memory__baseline_top50,resurface__default_top50,mnemotree__default_top50"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(repo: Path, entry: str, content: str, *, branch: str = "mem2.0") -> str:
    if not repo.exists():
        repo.mkdir()
        _git(repo, "init", "-b", branch)
    path = repo / entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _git(repo, "add", entry)
    _git(repo, "commit", "-m", content)
    return _git(repo, "rev-parse", "HEAD")


def _redirect_fetches(monkeypatch: pytest.MonkeyPatch, origins: dict[str, Path]) -> list[str]:
    """Only transport is substituted. Git still fetches, resolves, and checks out real commits."""
    git = sut_source_git.run_git
    fetched: list[str] = []

    def local_git(args, **kwargs):
        if "fetch" in args:
            url = kwargs.pop("repo_url")
            fetched.append(url)
            args = [str(origins[url]) if arg == url else arg for arg in args]
            kwargs["allow_file_protocol"] = True
        return git(args, **kwargs)

    monkeypatch.setattr(sut_source_git, "run_git", local_git)
    return fetched


def test_routine_fetches_latest_branches_for_all_four_repos_and_supports_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    kit_origin = tmp_path / "kit-origin"
    kit_entry = "mem_eval_workbench/cli/daily_cli.py"
    kit_v1 = _commit(kit_origin, kit_entry, "kit-v1", branch="master")

    local_kit = tmp_path / "local-kit"
    _commit(local_kit, kit_entry, "local-kit", branch="master")
    monkeypatch.setenv("MINI8_KIT", str(local_kit))

    origins = {
        DEFAULT_KIT_REPO: kit_origin,
        _AGENT: tmp_path / "official",
        _FORK: tmp_path / "fork",
    }
    api = "jiuwen_memory/api/__init__.py"
    original = _commit(origins[_AGENT], api, "original", branch="mem2.0")
    fork_rev = _commit(origins[_FORK], api, "fork", branch="mem2.0")
    _commit(origins[_FORK], api, "later", branch="mem2.0")

    entries = {"resurface": "app/main.py", "mnemotree": "src/mnemotree/engine.py"}
    rows = default_competitors()
    comp_v1 = {}
    comp_v2 = {}
    for name, row in rows.items():
        assert row["ref"] == "main"
        repo = tmp_path / name
        origins[row["repo_url"]] = repo
        comp_v1[name] = _commit(repo, entries[name], "v1", branch="main")
        comp_v2[name] = _commit(repo, entries[name], "v2", branch="main")

    fetched = _redirect_fetches(monkeypatch, origins)
    reexec_calls: list[tuple[Path, str]] = []

    def fake_reexec(kit_dir: Path, raw_argv: list[str], env: dict[str, str]) -> None:
        del raw_argv
        reexec_calls.append((kit_dir, env["MINI8_KIT_REV"]))
        monkeypatch.setenv("MINI8_KIT", env["MINI8_KIT"])
        monkeypatch.setenv("MINI8_KIT_REV", env["MINI8_KIT_REV"])
        monkeypatch.setenv(KIT_REEXEC_ENV, "1")

    monkeypatch.setattr(daily_cli, "_reexec_in_kit", fake_reexec)
    observed = []

    def capture(suite, *, options):
        agent = Path(os.environ["MINI8_SUT"])
        kit_dir = Path(os.environ["MINI8_KIT"])
        assert _git(kit_dir, "rev-parse", "HEAD") == os.environ["MINI8_KIT_REV"]
        assert _git(agent, "rev-parse", "HEAD") == os.environ["MINI8_SUT_REV"]
        assert str(agent) in os.environ["PYTHONPATH"].split(os.pathsep)
        assert str(kit_dir) in os.environ["PYTHONPATH"].split(os.pathsep)
        comp_state = {}
        for target in suite.select_targets(target_ids=options.target_ids):
            if target.subject_type == "competitor":
                src = competitor_source(target, os.environ)
                name = target.subject_id
                assert src is not None
                comp_state[name] = (
                    src["commit"],
                    (Path(src["checkout_dir"]) / entries[name]).read_text(),
                )
        observed.append(
            (
                os.environ["MINI8_KIT_REV"],
                os.environ["MINI8_SUT_REV"],
                (agent / api).read_text(),
                comp_state,
            )
        )
        return 0, {}

    monkeypatch.setattr(runner, "run_daily_suite", capture)
    spec = {
        "kit": {"repo_url": DEFAULT_KIT_REPO, "ref": "master"},
        "agent_memory": {"repo_url": _AGENT, "ref": "mem2.0"},
        **rows,
    }
    path = tmp_path / "code.json"
    suite_path = tmp_path / "suite.json"
    suite_path.write_text(
        json.dumps(
            {
                "batch_id": "2026-12-15",
                "sut_source": {
                    "repo_url": _AGENT,
                    "ref": "mem2.0",
                    "commit": "",
                    "short_commit": "",
                },
            }
        ),
        encoding="utf-8",
    )

    def run(targets=_TARGETS):
        monkeypatch.delenv(KIT_REEXEC_ENV, raising=False)
        monkeypatch.delenv("MINI8_KIT_REV", raising=False)
        monkeypatch.setenv("MINI8_KIT", str(local_kit))
        path.write_text(json.dumps(spec))
        return daily_cli.main(
            ["run", "--bench", str(tmp_path), "--routine-code", str(path), "--targets", targets]
        )

    assert run() == 0
    assert reexec_calls[-1][1] == kit_v1
    out_v1 = capsys.readouterr().out
    assert f"kit=master@{kit_v1[:12]}" in out_v1
    assert f"agent_memory=mem2.0@{original[:12]}" in out_v1
    assert f"resurface=main@{comp_v2['resurface'][:12]}" in out_v1
    assert f"mnemotree=main@{comp_v2['mnemotree'][:12]}" in out_v1
    actual = json.loads((tmp_path / "resolved-code.json").read_text())
    assert actual["kit"] == {
        "repo_url": DEFAULT_KIT_REPO,
        "ref": "master",
        "commit": kit_v1,
        "short_commit": kit_v1[:12],
    }
    assert actual["agent_memory"]["commit"] == original
    assert actual["agent_memory"]["short_commit"] == original[:12]
    assert actual["resurface"]["commit"] == comp_v2["resurface"]
    assert actual["mnemotree"]["commit"] == comp_v2["mnemotree"]
    suite_doc = json.loads(suite_path.read_text(encoding="utf-8"))
    assert suite_doc["resolved_code"] == actual
    assert suite_doc["sut_source"]["commit"] == original
    assert suite_doc["sut_source"]["short_commit"] == original[:12]
    assert observed[-1][3]["resurface"] == (comp_v2["resurface"], "v2")
    assert observed[-1][3]["mnemotree"] == (comp_v2["mnemotree"], "v2")

    # Advancing branches on kit, agent_memory, and resurface pulls latest on the next run.
    kit_v2 = _commit(kit_origin, kit_entry, "kit-v2", branch="master")
    latest_agent = _commit(origins[_AGENT], api, "latest", branch="mem2.0")
    comp_v3_resurface = _commit(tmp_path / "resurface", entries["resurface"], "v3", branch="main")
    fetched.clear()
    assert run() == 0
    assert reexec_calls[-1][1] == kit_v2
    assert observed[-1][0] == kit_v2
    assert observed[-1][1] == latest_agent
    assert observed[-1][3]["resurface"] == (comp_v3_resurface, "v3")
    assert set(fetched) == {
        DEFAULT_KIT_REPO,
        _AGENT,
        rows["resurface"]["repo_url"],
        rows["mnemotree"]["repo_url"],
    }

    # Explicit pins (short/full SHA) and fork repos still work.
    spec["agent_memory"] = {"repo_url": _FORK, "ref": fork_rev}
    spec["resurface"] = {
        "repo_url": rows["resurface"]["repo_url"],
        "ref": comp_v1["resurface"][:10],
    }
    fetched.clear()
    assert run(_TARGETS.split(",")[0]) == 0
    assert fetched == [DEFAULT_KIT_REPO, _FORK]
    assert observed[-1][1] == fork_rev
    assert observed[-1][2] == "fork"

    assert run() == 0
    assert observed[-1][3]["resurface"] == (comp_v1["resurface"], "v1")

    # Nonexistent ref fails closed.
    spec["resurface"] = {"repo_url": rows["resurface"]["repo_url"], "ref": "0" * 40}
    assert run() != 0


@pytest.mark.parametrize("name", ["resurface", "mnemotree"])
def test_competitor_worker_prioritizes_selected_code_only_for_retrieval(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = load_suite_config()
    target = next(t for t in suite.targets if t.subject_id == name)
    checkout = tmp_path / "selected"
    (checkout / "src").mkdir(parents=True)
    old = str(tmp_path / "old")
    env = {
        "PYTHONPATH": old,
        "MEM_EVAL_COMPETITOR_SOURCES": json.dumps({name: {"checkout_dir": str(checkout)}}),
    }
    monkeypatch.setattr(
        runner_targets, "ensure_competitor_frozen_dir", lambda *args, **kw: tmp_path
    )
    paths = {}

    def capture(command, cwd, child):
        paths[command[3].rsplit(".", 1)[-1]] = child["PYTHONPATH"].split(os.pathsep)
        return 0

    ctx = dict(
        suite=suite,
        executor=capture,
        date_dir=tmp_path,
        logical_run_date="2026-12-14",
        target_soft_deadline=None,
        target_hard_deadline=None,
        target_limit_seconds=0,
        retry_failed=False,
    )
    rc, _ = runner_targets.execute_competitor_target(target, tmp_path / "out", env, ctx=ctx)
    assert rc == 0
    assert paths["memory_run"] == [str(checkout.resolve()), str(checkout.resolve() / "src"), old]
    assert paths["score"] == [old]
