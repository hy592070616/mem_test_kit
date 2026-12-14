"""The workbench owns kit identity. Timers and manual launches freeze the saved sources."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from mem_eval_workbench.server import WorkbenchConfig, create_app
from mem_eval_workbench.server.services import environment_service, routine_plans

ORIGIN = {"Origin": "http://testserver"}


def test_routine_sources_follow_saved_configuration_and_workbench_version(tmp_path: Path) -> None:
    cfg = WorkbenchConfig(
        bench=tmp_path, sut=tmp_path / "sut", root=tmp_path / "tasks", enable_scheduler=False
    )
    client = TestClient(create_app(cfg))
    url = "/api/routine-plans"
    data = client.get(url).json()
    kit = data["kit_source"]
    assert kit["commit"] == environment_service.checkout_revision(cfg.kit_root)
    assert f"工作台版本 {kit['commit']}" in client.get("/").text
    assert "recent_sources" not in data
    daily, weekly = data["plans"]
    assert "update_kit" not in daily and "update_competitors" not in daily
    old = daily["competitors"]
    assert set(old) == {"resurface", "mnemotree"}
    for src in old.values():
        assert src["repo_url"].startswith("https://")
        assert len(src["commit"]) == 40
    competitors = {
        **old,
        "resurface": {"repo_url": "https://github.com/example/Resurface.git", "commit": "a" * 40},
    }
    choices = {
        "targets": daily["targets"],
        "sut_repo": "https://gitcode.com/example/agent-memory.git",
        "sut_ref": "feature/demo",
        "competitors": competitors,
    }

    def post(fields):
        return client.post(url + "/daily", headers=ORIGIN, json=fields)

    resp = post(choices)
    assert resp.status_code == 200, resp.text
    assert resp.json()["competitors"] == competitors
    assert post({"kit_source": {"commit": "b" * 40}}).status_code == 422
    assert post({"update_kit": True}).status_code == 422
    for invalid in [
        {**competitors["resurface"], "commit": "main"},
        {**competitors["resurface"], "repo_url": "https://user@github.com/a/b.git"},
        {**competitors["resurface"], "repo_url": "file:///tmp/a"},
    ]:
        assert post({"competitors": {**competitors, "resurface": invalid}}).status_code == 400
    assert post({"sut_ref": ""}).status_code == 400
    assert post({"sut_repo": "http://example.invalid/x"}).status_code == 400
    new_daily, new_weekly = client.get(url).json()["plans"]
    assert new_weekly == weekly
    assert new_daily["competitors"] == competitors
    assert routine_plans.plan_run_payload("daily", new_daily)["competitors"] == competitors
    with patch("mem_eval_workbench.server.services.daily_trigger_service.subprocess.Popen") as proc:
        proc.return_value = SimpleNamespace(pid=999999)
        resp = client.post(url + "/daily/run", headers=ORIGIN, json={"competitors": old})
        assert resp.status_code == 202, resp.text
        cmd = proc.call_args.args[0]
        frozen = json.loads(Path(cmd[cmd.index("--routine-code") + 1]).read_text())
        assert frozen["kit"] == kit
        assert frozen["agent_memory"] == {"repo_url": choices["sut_repo"], "ref": "feature/demo"}
        assert frozen["resurface"] == competitors["resurface"]
        assert frozen["mnemotree"] == old["mnemotree"]
        assert proc.call_args.kwargs["env"]["MINI8_KIT_REV"] == kit["commit"]


def test_existing_plans_freeze_competitors_once_and_preserve_pr(tmp_path: Path) -> None:
    plans = routine_plans.load_plans(tmp_path)
    for plan in plans.values():
        plan.pop("competitors")
        plan.update(update_kit=True, update_competitors=False, sut_mode="mr", sut_mr="123")
    path = tmp_path / routine_plans.PLANS_FILENAME
    path.write_text(json.dumps({"schema_version": 2, "plans": plans}))
    converted = routine_plans.load_plans(tmp_path)
    assert json.loads(path.read_text())["plans"] == converted
    for cfg in converted.values():
        assert cfg["sut_ref"] == "PR#123"
        assert "update_kit" not in cfg and "update_competitors" not in cfg
        assert set(cfg["competitors"]) == {"resurface", "mnemotree"}
    with patch.object(routine_plans, "atomic_write_json") as write:
        assert routine_plans.load_plans(tmp_path) == converted
        write.assert_not_called()
