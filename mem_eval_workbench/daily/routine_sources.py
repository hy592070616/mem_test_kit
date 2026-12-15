"""Frozen code choices for scheduled runs and manual runs of the same plan."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json, file_lock
from mem_eval.common.contracts.native_suts import BRANCHES, REPOSITORIES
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

DEFAULT_KIT_REPO = "https://github.com/xy3pe/mem_test_kit.git"
DEFAULT_KIT_REF = "master"
KIT_REEXEC_ENV = "_MEM_EVAL_KIT_REEXEC"
_KIT_ENTRY = "mem_eval_workbench/cli/daily_cli.py"
_ENTRIES = {"resurface": "app/main.py", "mnemotree": "src/mnemotree/engine.py"}
_COMPETITOR_ENV = "MEM_EVAL_COMPETITOR_SOURCES"


def default_kit() -> dict[str, str]:
    """Return the default evaluation kit repository and branch."""
    return {"repo_url": DEFAULT_KIT_REPO, "ref": DEFAULT_KIT_REF}


def default_competitors() -> dict[str, dict[str, str]]:
    """Initialize plans to track each competitor's default branch."""
    return {name: {"repo_url": REPOSITORIES[name], "ref": BRANCHES[name]} for name in _ENTRIES}


def _repository(value: Any) -> str:
    repo = validate_repo_url(value)
    if str(value).strip().rstrip("/").removesuffix(".git") != repo.removesuffix(".git"):
        raise ValueError("请填写代码仓库地址，分支或提交请单独填写")
    return repo


def _validate_ref(value: Any, label: str) -> str:
    ref, _ = normalize_ref(value)
    if not ref:
        raise ValueError(f"请填写 {label} 分支名或提交 ID")
    return ref


def _validate_competitor_row(name: str, row: Any) -> dict[str, str]:
    if not isinstance(row, dict):
        raise ValueError(f"{name} 缺少代码仓库或分支/提交 ID")
    keys = set(row)
    if keys == {"repo_url", "ref"}:
        raw_ref = row["ref"]
    elif keys == {"repo_url", "commit"}:
        raw_ref = row["commit"]
    else:
        raise ValueError(f"{name} 缺少代码仓库或分支/提交 ID")
    return {
        "repo_url": _repository(row["repo_url"]),
        "ref": _validate_ref(raw_ref, name),
    }


def validate_code(cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Validate all four editable repo/ref rows without contacting git servers."""
    kit_repo = _repository(cfg.get("kit_repo"))
    kit_ref = _validate_ref(cfg.get("kit_ref"), "评测工具")
    sut_ref = _validate_ref(cfg.get("sut_ref"), "Agent Memory")
    rows = cfg.get("competitors")
    if not isinstance(rows, dict) or rows.keys() != _ENTRIES.keys():
        raise ValueError("请填写 Resurface 和 mnemotree 的代码仓库和分支名或提交 ID")
    competitors = {name: _validate_competitor_row(name, row) for name, row in rows.items()}
    return {
        "kit_repo": kit_repo,
        "kit_ref": kit_ref,
        "sut_repo": _repository(cfg.get("sut_repo")),
        "sut_ref": sut_ref,
        "competitors": competitors,
    }


def freeze_code(kit: Mapping[str, str], payload: Mapping[str, Any]) -> dict[str, Any]:
    """Freeze the four saved repository/ref choices for one routine run."""
    del kit
    return {
        "kit": {"repo_url": payload["kit_repo"], "ref": payload["kit_ref"]},
        "agent_memory": {"repo_url": payload["sut_repo"], "ref": payload["sut_ref"]},
        **payload["competitors"],
    }


def _checkout_isolated_repo(
    bench: Path,
    target: tuple[str, str, str],
    source: Mapping[str, str],
) -> dict[str, str]:
    label, required_path, checkout_group = target
    repo = _repository(source.get("repo_url"))
    raw_ref = source.get("ref") if source.get("ref") is not None else source.get("commit")
    display_ref, fetch_ref = normalize_ref(raw_ref)
    if not display_ref:
        raise SUTSourceError(f"{label} 缺少分支名或提交 ID")
    mirror, lock = mirror_paths(bench, repo)
    with file_lock(lock):
        ensure_mirror(mirror)
        commit = fetch_commit_into_mirror(
            mirror, repo, fetch_ref, allow_file_protocol=False, timeout=120.0
        )
        if HEX_SHA_RE.fullmatch(display_ref) and not commit.startswith(display_ref.lower()):
            raise SUTSourceError(f"{label} 实际提交 {commit} 与指定的 {display_ref} 不一致")
        checkout = materialize_checkout(
            bench,
            mirror,
            commit,
            required_path=required_path,
            checkout_group=checkout_group,
        )
    return {
        "repo_url": repo,
        "ref": display_ref,
        "commit": commit,
        "checkout_dir": str(checkout),
    }


def prepare_routine_kit(path: Path, bench_root: Path) -> dict[str, str]:
    """Fetch and materialize the configured evaluation kit ref into an isolated checkout."""
    spec = json.loads(path.read_text(encoding="utf-8"))
    kit = spec.get("kit")
    if not isinstance(kit, Mapping):
        raise SUTSourceError("定时任务缺少评测工具代码配置")
    return _checkout_isolated_repo(bench_root, ("评测工具", _KIT_ENTRY, "kit-checkouts"), kit)


def reexec_env_for_kit(
    base_env: Mapping[str, str],
    kit_dir: Path,
    kit_commit: str,
    old_kit_root: Path,
) -> dict[str, str]:
    """Build environment variables for re-executing ``daily_cli`` inside ``kit_dir``."""
    env = dict(base_env)
    resolved_new = str(kit_dir.resolve())
    excluded = {resolved_new, str(old_kit_root.resolve()), str(old_kit_root)}
    existing = [
        entry
        for entry in env.get("PYTHONPATH", "").split(os.pathsep)
        if entry and entry not in excluded
    ]
    env["PYTHONPATH"] = os.pathsep.join([resolved_new, *existing])
    env["MINI8_KIT"] = resolved_new
    env["MINI8_KIT_REV"] = kit_commit
    env[KIT_REEXEC_ENV] = "1"
    return env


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


def _resolve_active_kit(
    path: Path,
    runtime: DailyRuntimeConfig,
    code: Mapping[str, Any],
) -> dict[str, str]:
    if os.getenv(KIT_REEXEC_ENV) == "1" and os.getenv("MINI8_KIT_REV"):
        expected = os.getenv("MINI8_KIT_REV", "").strip()
        active_kit = Path(os.getenv("MINI8_KIT") or runtime.kit_root).resolve()
        actual = run_git(["-C", str(active_kit), "rev-parse", "--verify", "HEAD"], timeout=10)
        if actual.returncode or not expected or actual.stdout.strip() != expected:
            raise SUTSourceError("评测工具检出提交与预期不一致，已中止运行")
        return {
            "repo_url": code["kit_repo"],
            "ref": code["kit_ref"],
            "commit": expected,
            "checkout_dir": str(active_kit),
        }
    return prepare_routine_kit(path, runtime.bench_root)


def _sync_suite_resolved_code(code_path: Path, resolved: Mapping[str, Mapping[str, str]]) -> None:
    suite_path = code_path.with_name("suite.json")
    if not suite_path.is_file():
        return
    try:
        doc = json.loads(suite_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(doc, dict):
        return
    doc["resolved_code"] = {key: dict(val) for key, val in resolved.items()}
    agent = resolved.get("agent_memory")
    if isinstance(agent, Mapping) and agent.get("commit"):
        raw_src = doc.get("sut_source")
        sut_source = dict(raw_src) if isinstance(raw_src, Mapping) else {}
        sut_source["commit"] = str(agent["commit"])
        sut_source["short_commit"] = str(agent["commit"])[:12]
        doc["sut_source"] = sut_source
    atomic_write_json(suite_path, doc, mode=0o644)


def _log_resolved_code(resolved: Mapping[str, Mapping[str, str]]) -> None:
    parts = []
    for key, row in resolved.items():
        commit = str(row.get("commit") or "")
        if not commit:
            continue
        short_sha = str(row.get("short_commit") or commit[:12])[:12]
        parts.append(f"{key}={row.get('ref') or '-'}@{short_sha}")
    if parts:
        print(f"[routine-code] 本次拉取版本: {' '.join(parts)}", flush=True)


def prepare_routine_code(
    path: Path, runtime: DailyRuntimeConfig, targets: Sequence[TargetConfig]
) -> dict[str, str]:
    """Fetch before starting any worker. Never switch a shared checkout or use stale sources."""
    spec = json.loads(path.read_text(encoding="utf-8"))
    kit_spec = spec.get("kit")
    agent = spec.get("agent_memory")
    if not isinstance(kit_spec, Mapping) or not isinstance(agent, Mapping):
        raise SUTSourceError("定时任务代码配置格式不完整")
    code = validate_code(
        {
            "kit_repo": kit_spec.get("repo_url"),
            "kit_ref": kit_spec.get("ref") or kit_spec.get("commit"),
            "sut_repo": agent.get("repo_url"),
            "sut_ref": agent.get("ref"),
            "competitors": {name: spec[name] for name in _ENTRIES if name in spec},
        }
    )
    selected = {t.subject_id for t in targets if t.subject_type == "competitor"}
    unknown = selected.difference(_ENTRIES)
    if unknown:
        raise SUTSourceError(f"未配置竞品代码仓库：{', '.join(sorted(unknown))}")
    kit_resolved = _resolve_active_kit(path, runtime, code)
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
        name: _checkout_isolated_repo(
            runtime.bench_root,
            (name, _ENTRIES[name], "competitor-checkouts"),
            code["competitors"][name],
        )
        for name in sorted(selected)
    }
    resolved = {
        "kit": {
            "repo_url": kit_resolved["repo_url"],
            "ref": kit_resolved["ref"],
            "commit": kit_resolved["commit"],
            "short_commit": kit_resolved["commit"][:12],
        },
        "agent_memory": {
            "repo_url": code["sut_repo"],
            "ref": code["sut_ref"],
            "commit": sut["commit"],
            "short_commit": sut["commit"][:12],
        },
    }
    for name, row in competitors.items():
        resolved[name] = {
            "repo_url": row["repo_url"],
            "ref": row["ref"],
            "commit": row["commit"],
            "short_commit": row["commit"][:12],
        }
    atomic_write_json(path.with_name("resolved-code.json"), resolved, mode=0o644)
    _sync_suite_resolved_code(path, resolved)
    _log_resolved_code(resolved)
    base_pythonpath = os.getenv("PYTHONPATH", "")
    kit_pythonpath = prepend_sut_pythonpath(kit_resolved["checkout_dir"], base_pythonpath)
    return {
        **agent_environment(sut),
        "MINI8_KIT": kit_resolved["checkout_dir"],
        "MINI8_KIT_REV": kit_resolved["commit"],
        "PYTHONPATH": prepend_sut_pythonpath(sut["checkout_dir"], kit_pythonpath),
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
