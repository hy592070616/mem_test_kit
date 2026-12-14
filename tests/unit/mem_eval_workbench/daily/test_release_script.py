"""Unit tests for deploy/release.sh permissions, Feishu readiness verification, and rollback."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
RELEASE_SCRIPT = REPO_ROOT / "deploy" / "release.sh"


def _write_exec(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _init_fixture(tmp_path: Path) -> dict[str, Path | str]:
    bench = tmp_path / "bench"
    releases = bench / "releases"
    releases.mkdir(parents=True)

    # Create a minimal fake git repo with minimal importable modules.
    origin_repo = tmp_path / "origin"
    origin_repo.mkdir()
    _git(origin_repo, "init", "-b", "master")
    pkg = origin_repo / "mem_eval_workbench"
    (pkg / "daily").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "server.py").write_text("VALUE = 1\n", encoding="utf-8")
    (pkg / "daily" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "daily" / "runner.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(origin_repo, "add", ".")
    _git(origin_repo, "commit", "-m", "v1")
    commit_v1 = _git(origin_repo, "rev-parse", "HEAD")

    # Seed an older release and previous release (v1).
    older = releases / "000000000000"
    older.mkdir()
    os.utime(older, (1_700_000_000, 1_700_000_000))

    prev = releases / commit_v1
    _git(tmp_path, "clone", "--no-local", str(origin_repo), str(prev))
    _git(prev, "checkout", "--detach", commit_v1)
    current = bench / "current"
    current.symlink_to(prev)

    # Create v2 commit and bundle with refs/remotes/origin/master.
    (pkg / "server.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(origin_repo, "add", ".")
    _git(origin_repo, "commit", "-m", "v2")
    commit_v2 = _git(origin_repo, "rev-parse", "HEAD")
    _git(origin_repo, "update-ref", "refs/remotes/origin/master", commit_v2)
    bundle = tmp_path / "v2.bundle"
    _git(origin_repo, "bundle", "create", str(bundle), f"{commit_v1}..refs/remotes/origin/master")

    # Shared fake venv pointing at current test Python interpreter.
    venv_bin = bench / "env" / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").symlink_to(Path(sys.executable))
    _write_exec(venv_bin / "mem-workbench", "#!/usr/bin/env bash\nexit 0\n")

    # Mocked system binaries (systemctl, curl, sleep, plus macOS shims for flock & mv -Tf).
    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir()
    log_file = tmp_path / "systemctl.log"
    _write_exec(stub_bin / "curl", "#!/usr/bin/env bash\nexit 0\n")
    _write_exec(stub_bin / "sleep", "#!/usr/bin/env bash\nexit 0\n")
    _write_exec(stub_bin / "flock", "#!/usr/bin/env bash\nexit 0\n")
    _write_exec(
        stub_bin / "mv",
        (
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == "-Tf" ]]; then\n'
            '  rm -f "$3"\n'
            '  exec /bin/mv -f "$2" "$3"\n'
            "fi\n"
            'exec /bin/mv "$@"\n'
        ),
    )
    _write_exec(
        stub_bin / "systemctl",
        (
            "#!/usr/bin/env bash\n"
            f'echo "$*" >> "{log_file}"\n'
            'if [[ "$1" == "is-enabled" ]]; then exit 0; fi\n'
            'if [[ "$1" == "is-active" && "${FAIL_FEISHU:-0}" == "1" ]]; then exit 3; fi\n'
            "exit 0\n"
        ),
    )

    return {
        "bench": bench,
        "releases": releases,
        "older": older,
        "prev": prev,
        "current": current,
        "bundle": bundle,
        "venv": bench / "env" / "venv",
        "stub_bin": stub_bin,
        "log_file": log_file,
        "commit_v1": commit_v1,
        "commit_v2": commit_v2,
    }


def _run_release(
    fixture: dict[str, Path | str], *, fail_feishu: bool = False
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PATH": f"{fixture['stub_bin']}:{os.environ.get('PATH', '')}",
        "DEPLOY_DIR": str(fixture["current"]),
        "BUNDLE_PATH": str(fixture["bundle"]),
        "SHARED_VENV": str(fixture["venv"]),
        "KEEP_RELEASES": "2",
        "FAIL_FEISHU": "1" if fail_feishu else "0",
    }
    return subprocess.run(
        ["bash", str(RELEASE_SCRIPT), "origin/master"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_release_sets_world_readable_perms_verifies_feishu_and_prunes(tmp_path: Path) -> None:
    fx = _init_fixture(tmp_path)
    res = _run_release(fx, fail_feishu=False)
    assert res.returncode == 0, res.stderr

    current = Path(fx["current"])
    resolved = current.resolve()
    assert resolved.name == str(fx["commit_v2"])
    # DynamicUser=yes services require traverse/read bits on releases/ and the release dir.
    assert stat.S_IMODE(Path(fx["releases"]).stat().st_mode) & 0o555 == 0o555
    assert stat.S_IMODE(resolved.stat().st_mode) & 0o555 == 0o555
    assert stat.S_IMODE((resolved / "mem_eval_workbench" / "server.py").stat().st_mode) & 0o444 == (
        0o444
    )
    # Older release beyond KEEP_RELEASES=2 must be pruned while previous is retained.
    assert not Path(fx["older"]).exists()
    assert Path(fx["prev"]).is_dir()

    systemctl_calls = Path(fx["log_file"]).read_text(encoding="utf-8").splitlines()
    assert "reset-failed mem-eval-feishu-report.service" in systemctl_calls
    assert "restart mem-eval-feishu-report.service" in systemctl_calls
    assert "is-active --quiet mem-eval-feishu-report.service" in systemctl_calls


def test_release_rolls_back_when_feishu_service_fails_startup(tmp_path: Path) -> None:
    fx = _init_fixture(tmp_path)
    res = _run_release(fx, fail_feishu=True)
    assert res.returncode == 1
    assert "rolling back" in res.stderr
    assert Path(fx["current"]).resolve() == Path(fx["prev"]).resolve()
