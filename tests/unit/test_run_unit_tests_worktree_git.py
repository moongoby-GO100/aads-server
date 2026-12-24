"""run_unit_tests.sh exposes worktree Git metadata read-only without Docker."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/run_unit_tests.sh"


def _mount_function() -> str:
    source = SCRIPT.read_text(encoding="utf-8")
    match = re.search(r"^unit_test_git_mount_args\(\) \{\n", source, re.M)
    assert match, "git metadata mount helper missing"
    end = source.index("\n}\n", match.start()) + 3
    return source[match.start():end]


def _mounts(repo: Path, path: Path | None = None) -> tuple[list[str], str]:
    env = {**os.environ, "REPO_ROOT": str(repo)}
    if path:
        env["PATH"] = f"{path}:{env['PATH']}"
    result = subprocess.run(
        ["bash", "-c", f"{_mount_function()}\nunit_test_git_mount_args"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0
    return result.stdout.splitlines(), result.stderr


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, timeout=10)


def test_worktree_adds_common_dir_as_read_only_and_clone_adds_none(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", cwd=repo)
    _git("config", "user.email", "unit@example.test", cwd=repo)
    _git("config", "user.name", "Unit Test", cwd=repo)
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    _git("add", "tracked.txt", cwd=repo)
    _git("commit", "-m", "initial", cwd=repo)
    worktree = tmp_path / "worktree"
    _git("worktree", "add", "-b", "test-worktree", str(worktree), cwd=repo)

    args, warning = _mounts(worktree)
    common = subprocess.check_output(
        ["git", "-C", str(worktree), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        text=True,
    ).strip()
    assert args == ["-v", f"{common}:{common}:ro"]
    assert warning == ""
    assert _mounts(repo)[0] == []


def test_invalid_common_dir_is_skipped_with_one_warning(tmp_path):
    repo = tmp_path / "worktree"
    repo.mkdir()
    fake_git = tmp_path / "fake-bin"
    fake_git.mkdir()
    git = fake_git / "git"
    git.write_text(
        "#!/bin/sh\nprintf '%s\\n' '/tmp/../outside'\n",
        encoding="utf-8",
    )
    git.chmod(0o755)
    args, warning = _mounts(repo, fake_git)
    assert args == []
    assert warning.count("경로가 안전하지 않아") == 1


def test_container_run_enables_safe_directory_only_for_app():
    source = SCRIPT.read_text(encoding="utf-8")
    assert "-e GIT_CONFIG_COUNT=1" in source
    assert "-e GIT_CONFIG_KEY_0=safe.directory" in source
    assert "-e GIT_CONFIG_VALUE_0=/app" in source
