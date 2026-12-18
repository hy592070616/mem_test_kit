"""Timers and manual launches freeze all four configured repository/ref sources."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from mem_eval.common.contracts.native_suts import BRANCHES, COMMITS, REPOSITORIES
from mem_eval_workbench.server import WorkbenchConfig, create_app
from mem_eval_workbench.server.config import DEFAULT_KIT_REF, DEFAULT_KIT_REPO
from mem_eval_workbench.server.services import environment_service, routine_plans

ORIGIN = {"Origin": "http://testserver"}


def test_routine_sources_default_to_latest_branches_and_persist_edits(tmp_path: Path) -> None:
    cfg = WorkbenchConfig(
        bench=tmp_path, sut=tmp_path / "sut", root=tmp_path / "tasks", enable_scheduler=False
    )
    client = TestClient(create_app(cfg))
    url = "/api/routine-plans"
    data = client.get(url).json()
    kit = data["kit_source"]
    assert kit["commit"] == (environment_service.checkout_revision(cfg.kit_root) or "")
    index = client.get("/").text
    if kit["commit"]:
        assert f"工作台版本 {kit['commit']}" in index
    else:
        assert "workbench-version" not in index
    assert "recent_sources" not in data
    daily, weekly = data["plans"]
    assert "update_kit" not in daily and "update_competitors" not in daily
    assert daily["kit_repo"] == DEFAULT_KIT_REPO
    assert daily["kit_ref"] == DEFAULT_KIT_REF
    assert weekly["kit_repo"] == DEFAULT_KIT_REPO
    assert weekly["kit_ref"] == DEFAULT_KIT_REF
    old = daily["competitors"]
    assert set(old) == {"resurface", "mnemotree"}
    for name, src in old.items():
        assert src["repo_url"] == REPOSITORIES[name]
        assert src["ref"] == BRANCHES[name] == "main"
    competitors = {
        "resurface": {"repo_url": "https://github.com/example/Resurface.git", "ref": "dev/latest"},
        "mnemotree": {"repo_url": REPOSITORIES["mnemotree"], "ref": "a" * 40},
    }
    choices = {
        "targets": daily["targets"],
        "kit_repo": "https://github.com/example/mem_test_kit.git",
        "kit_ref": "feat/custom-kit",
        "sut_repo": "https://gitcode.com/example/agent-memory.git",
        "sut_ref": "feature/demo",
        "competitors": competitors,
    }

    def post(fields):
        return client.post(url + "/daily", headers=ORIGIN, json=fields)

    resp = post(choices)
    assert resp.status_code == 200, resp.text
    assert resp.json()["kit_repo"] == choices["kit_repo"]
    assert resp.json()["kit_ref"] == choices["kit_ref"]
    assert resp.json()["competitors"] == competitors
    assert post({"kit_source": {"commit": "b" * 40}}).status_code == 422
    assert post({"update_kit": True}).status_code == 422
    for invalid in [
        {**competitors["resurface"], "ref": ""},
        {**competitors["resurface"], "ref": "--upload-pack=evil"},
        {**competitors["resurface"], "repo_url": "https://user@github.com/a/b.git"},
        {**competitors["resurface"], "repo_url": "file:///tmp/a"},
    ]:
        assert post({"competitors": {**competitors, "resurface": invalid}}).status_code == 400
    assert post({"kit_ref": ""}).status_code == 400
    assert post({"kit_repo": "file:///tmp/kit"}).status_code == 400
    assert post({"sut_ref": ""}).status_code == 400
    assert post({"sut_repo": "http://example.invalid/x"}).status_code == 400
    new_daily, new_weekly = client.get(url).json()["plans"]
    assert new_weekly == weekly
    assert new_daily["kit_repo"] == choices["kit_repo"]
    assert new_daily["kit_ref"] == choices["kit_ref"]
    assert new_daily["competitors"] == competitors
    assert routine_plans.plan_run_payload("daily", new_daily)["competitors"] == competitors
    with patch("mem_eval_workbench.server.services.daily_trigger_service.subprocess.Popen") as proc:
        proc.return_value = SimpleNamespace(pid=999999)
        resp = client.post(url + "/daily/run", headers=ORIGIN, json={"competitors": old})
        assert resp.status_code == 202, resp.text
        cmd = proc.call_args.args[0]
        frozen = json.loads(Path(cmd[cmd.index("--routine-code") + 1]).read_text())
        assert frozen["kit"] == {"repo_url": choices["kit_repo"], "ref": choices["kit_ref"]}
        assert frozen["agent_memory"] == {"repo_url": choices["sut_repo"], "ref": "feature/demo"}
        assert frozen["resurface"] == competitors["resurface"]
        assert frozen["mnemotree"] == competitors["mnemotree"]
        assert "MINI8_KIT_REV" not in proc.call_args.kwargs["env"]


def test_existing_v2_plans_migrate_default_frozen_commits_to_branches_and_preserve_custom_pins(
    tmp_path: Path,
) -> None:
    plans = routine_plans.load_plans(tmp_path)
    custom_sha = "1" * 40
    for pid, plan in plans.items():
        plan.pop("kit_repo", None)
        plan.pop("kit_ref", None)
        plan["competitors"] = {
            "resurface": {"repo_url": REPOSITORIES["resurface"], "commit": COMMITS["resurface"]},
            "mnemotree": {
                "repo_url": REPOSITORIES["mnemotree"],
                "commit": COMMITS["mnemotree"] if pid == "daily" else custom_sha,
            },
        }
        plan.update(update_kit=True, update_competitors=False, sut_mode="mr", sut_mr="123")
    path = tmp_path / routine_plans.PLANS_FILENAME
    path.write_text(json.dumps({"schema_version": 2, "plans": plans}))
    converted = routine_plans.load_plans(tmp_path)
    persisted = json.loads(path.read_text())
    assert persisted["schema_version"] == 3
    assert persisted["plans"] == converted
    for pid, cfg in converted.items():
        assert cfg["kit_repo"] == DEFAULT_KIT_REPO
        assert cfg["kit_ref"] == DEFAULT_KIT_REF
        assert cfg["sut_ref"] == "PR#123"
        assert "update_kit" not in cfg and "update_competitors" not in cfg
        assert cfg["competitors"]["resurface"] == {
            "repo_url": REPOSITORIES["resurface"],
            "ref": "main",
        }
        expected_mnemotree_ref = "main" if pid == "daily" else custom_sha
        assert cfg["competitors"]["mnemotree"] == {
            "repo_url": REPOSITORIES["mnemotree"],
            "ref": expected_mnemotree_ref,
        }
    with patch.object(routine_plans, "atomic_write_json") as write:
        assert routine_plans.load_plans(tmp_path) == converted
        write.assert_not_called()
