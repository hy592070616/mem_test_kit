"""Exercise the plan-to-checkout path with isolated local git origins and no evaluation."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from mem_eval_workbench.cli import daily_cli
from mem_eval_workbench.daily import runner, runner_targets, sut_source_git
from mem_eval_workbench.daily.routine_sources import competitor_source, default_competitors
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


def _commit(repo: Path, entry: str, content: str) -> str:
    if not repo.exists():
        repo.mkdir()
        _git(repo, "init", "-b", "mem2.0")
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


def test_routine_fetches_branch_and_only_selected_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    kit = tmp_path / "kit"
    monkeypatch.setenv("MINI8_KIT", str(kit))
    kit_rev = _commit(kit, "kit.py", "tool")
    origins = {_AGENT: tmp_path / "official", _FORK: tmp_path / "fork"}
    api = "jiuwen_memory/api/__init__.py"
    original = _commit(origins[_AGENT], api, "original")
    fork_rev = _commit(origins[_FORK], api, "fork")
    _commit(origins[_FORK], api, "later")
    entries = {"resurface": "app/main.py", "mnemotree": "src/mnemotree/engine.py"}
    rows = default_competitors()
    pins = {}
    for name, row in rows.items():
        repo = tmp_path / name
        origins[row["repo_url"]] = repo
        pins[name] = _commit(repo, entries[name], "pinned")
        row["commit"] = pins[name][:10] if name == "resurface" else pins[name]
        _commit(repo, entries[name], "later")
    fetched = _redirect_fetches(monkeypatch, origins)
    observed = []

    def capture(suite, *, options):
        agent = Path(os.environ["MINI8_SUT"])
        assert os.environ["MINI8_KIT_REV"] == kit_rev
        assert _git(agent, "rev-parse", "HEAD") == os.environ["MINI8_SUT_REV"]
        assert str(agent) in os.environ["PYTHONPATH"].split(os.pathsep)
        for target in suite.select_targets(target_ids=options.target_ids):
            if target.subject_type == "competitor":
                src = competitor_source(target, os.environ)
                name = target.subject_id
                assert src and src["commit"] == pins[name]
                assert (Path(src["checkout_dir"]) / entries[name]).read_text() == "pinned"
        observed.append((os.environ["MINI8_SUT_REV"], (agent / api).read_text()))
        return 0, {}

    monkeypatch.setattr(runner, "run_daily_suite", capture)
    spec = {
        "kit": {"repo_url": "", "commit": kit_rev},
        "agent_memory": {"repo_url": _AGENT, "ref": "mem2.0"},
        **rows,
    }
    path = tmp_path / "code.json"

    def run(targets=_TARGETS):
        path.write_text(json.dumps(spec))
        return daily_cli.main(
            ["run", "--bench", str(tmp_path), "--routine-code", str(path), "--targets", targets]
        )

    assert run() == 0
    actual = json.loads((tmp_path / "resolved-code.json").read_text())
    assert actual["resurface"]["commit"] == pins["resurface"]
    assert actual["agent_memory"]["commit"] == original
    latest = _commit(origins[_AGENT], api, "latest")
    fetched.clear()
    assert run(_TARGETS.split(",")[0]) == 0
    assert fetched == [_AGENT]
    spec["agent_memory"] = {"repo_url": _FORK, "ref": fork_rev}
    assert run(_TARGETS.split(",")[0]) == 0
    assert observed == [(original, "original"), (latest, "latest"), (fork_rev, "fork")]

    rows["resurface"]["commit"] = "0" * 40
    assert run() != 0
    fetched.clear()
    _commit(kit, "kit.py", "changed")
    assert run() != 0
    assert fetched == []
    assert len(observed) == 3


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
