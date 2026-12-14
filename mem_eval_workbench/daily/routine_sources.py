"""Frozen code choices for scheduled runs and manual runs of the same plan."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json, file_lock
from mem_eval.common.contracts.native_suts import COMMITS, REPOSITORIES
from mem_eval_workbench.daily.runtime_config import DailyRuntimeConfig, prepend_sut_pythonpath
from mem_eval_workbench.daily.suite_config import TargetConfig
from mem_eval_workbench.daily.sut_source import (
    SutResolveOptions,
    normalize_ref,
    prepare_sut_checkout,
    validate_repo_url,
)
from mem_eval_workbench.daily.sut_source_git import (
    HEX_SHA_RE,
    SUTSourceError,
    ensure_mirror,
    fetch_commit_into_mirror,
    materialize_checkout,
    mirror_paths,
    run_git,
)

_ENTRIES = {"resurface": "app/main.py", "mnemotree": "src/mnemotree/engine.py"}
_COMPETITOR_ENV = "MEM_EVAL_COMPETITOR_SOURCES"


def default_competitors() -> dict[str, dict[str, str]]:
    """Initialize previously unconfigured plans from the project's frozen source identities."""
    return {name: {"repo_url": REPOSITORIES[name], "commit": COMMITS[name]} for name in _ENTRIES}


def _repository(value: Any) -> str:
    repo = validate_repo_url(value)
    if str(value).strip().rstrip("/").removesuffix(".git") != repo.removesuffix(".git"):
        raise ValueError("请填写代码仓库地址，分支或提交请单独填写")
    return repo


def validate_code(cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the editable rows without contacting git servers during save or page load."""
    ref, _ = normalize_ref(cfg.get("sut_ref"))
    if not ref:
        raise ValueError("请填写 Agent Memory 分支或提交 ID")
    rows = cfg.get("competitors")
    if not isinstance(rows, dict) or rows.keys() != _ENTRIES.keys():
        raise ValueError("请填写 Resurface 和 mnemotree 的代码仓库和提交 ID")
    competitors = {}
    for name, row in rows.items():
        if not isinstance(row, dict) or set(row) != {"repo_url", "commit"}:
            raise ValueError(f"{name} 缺少代码仓库或提交 ID")
        commit = row["commit"]
        if not isinstance(commit, str) or not HEX_SHA_RE.fullmatch(commit.strip()):
            raise ValueError(f"{name} 提交 ID 应为 7 至 40 位十六进制字符")
        competitors[name] = {
            "repo_url": _repository(row["repo_url"]),
            "commit": commit.strip().lower(),
        }
    return {
        "sut_repo": _repository(cfg.get("sut_repo")),
        "sut_ref": ref,
        "competitors": competitors,
    }


def freeze_code(kit: Mapping[str, str], payload: Mapping[str, Any]) -> dict[str, Any]:
    """Only the workbench can supply the kit row."""
    if not kit.get("commit"):
        raise ValueError("无法确认当前工作台版本，请检查评测工具的 Git 仓库")
    return {
        "kit": dict(kit),
        "agent_memory": {"repo_url": payload["sut_repo"], "ref": payload["sut_ref"]},
        **payload["competitors"],
    }


def _checkout_competitor(bench: Path, name: str, source: dict[str, str]) -> dict[str, str]:
    repo, expected = source["repo_url"], source["commit"]
    mirror, lock = mirror_paths(bench, repo)
    with file_lock(lock):
        ensure_mirror(mirror)
        commit = fetch_commit_into_mirror(
            mirror, repo, expected, allow_file_protocol=False, timeout=120.0
        )
        if not commit.startswith(expected):
            raise SUTSourceError(f"{name} 实际提交 {commit} 与指定的 {expected} 不一致")
        checkout = materialize_checkout(bench, mirror, commit, required_path=_ENTRIES[name])
    return {"repo_url": repo, "commit": commit, "checkout_dir": str(checkout)}


def agent_environment(resolved: Mapping[str, Any]) -> dict[str, str]:
    """Use the detached checkout for imports as well as revision and report metadata."""
    return {
        "MINI8_SUT_REPO": resolved["repo_url"],
        "MINI8_SUT_REF": resolved["ref"],
        "MINI8_SUT_BRANCH_LABEL": resolved["sut_branch"],
        "MINI8_SUT_MR": resolved["sut_mr"],
        "MINI8_SUT_NON_PRIMARY": "false" if resolved["is_official_main"] else "true",
        "MINI8_SUT": resolved["checkout_dir"],
        "MINI8_SUT_REV": resolved["commit"],
    }


def prepare_routine_code(
    path: Path, runtime: DailyRuntimeConfig, targets: Sequence[TargetConfig]
) -> dict[str, str]:
    """Fetch before starting any worker. Never switch a shared checkout or use stale sources."""
    spec = json.loads(path.read_text(encoding="utf-8"))
    expected = spec["kit"]["commit"]
    actual = run_git(["-C", str(runtime.kit_root), "rev-parse", "--verify", "HEAD"], timeout=10)
    if actual.returncode or not expected or actual.stdout.strip() != expected:
        raise SUTSourceError("评测工具提交与工作台启动时不一致，请重启工作台后再运行")
    agent = spec["agent_memory"]
    code = validate_code(
        {
            "sut_repo": agent["repo_url"],
            "sut_ref": agent["ref"],
            "competitors": {name: spec[name] for name in _ENTRIES},
        }
    )
    selected = {t.subject_id for t in targets if t.subject_type == "competitor"}
    unknown = selected.difference(_ENTRIES)
    if unknown:
        raise SUTSourceError(f"未配置竞品代码仓库：{', '.join(sorted(unknown))}")
    # Competitor-only suites also use Agent Memory to prepare the shared question fixtures.
    sut = prepare_sut_checkout(
        runtime.bench_root,
        repo_url=code["sut_repo"],
        ref=code["sut_ref"],
        options=SutResolveOptions(base_sut=runtime.sut_root),
    )
    ref = code["sut_ref"]
    if HEX_SHA_RE.fullmatch(ref) and not sut["commit"].startswith(ref.lower()):
        raise SUTSourceError(f"Agent Memory 实际提交 {sut['commit']} 与指定的 {ref} 不一致")
    competitors = {
        name: _checkout_competitor(runtime.bench_root, name, code["competitors"][name])
        for name in sorted(selected)
    }
    resolved = {"kit": spec["kit"], "agent_memory": {**agent, "commit": sut["commit"]}}
    for name, row in competitors.items():
        resolved[name] = {"repo_url": row["repo_url"], "commit": row["commit"]}
    atomic_write_json(path.with_name("resolved-code.json"), resolved)
    return {
        **agent_environment(sut),
        "MINI8_KIT_REV": expected,
        "PYTHONPATH": prepend_sut_pythonpath(sut["checkout_dir"], os.getenv("PYTHONPATH", "")),
        _COMPETITOR_ENV: json.dumps(competitors),
    }


def competitor_source(target: TargetConfig, env: Mapping[str, str]) -> dict[str, str] | None:
    """Unconfigured independent runs retain their own working directories."""
    if _COMPETITOR_ENV not in env:
        return None
    source = json.loads(env[_COMPETITOR_ENV]).get(target.subject_id)
    if not source:
        raise SUTSourceError(f"{target.subject_name} 缺少已检出的代码")
    return source
