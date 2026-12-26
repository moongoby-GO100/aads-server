"""회수 예산, 완료 순서, 판정 캐시, 회차 상한과 산출물 고정 회귀 시험."""
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from tests.unit.test_reclaim_runner_worktrees_pin import REF, artifact_refs
from tests.unit.test_reclaim_runner_worktrees_status_file import SCRIPT, git, sandbox
from tests.unit.test_reclaim_runner_worktrees_verdicts import add_unmerged_commit, prepare, run


@pytest.fixture
def sweep(sandbox):
    paths, _, env, bin_dir = sandbox
    path, env = prepare(sandbox)
    (path / "artifact").unlink()
    stamp = (path / ".git").stat().st_mtime
    os.utime(path, (stamp, stamp))
    env["RUNNER_WT_TOTAL_BUDGET"] = "80"
    env.pop("RUNNER_WT_MAX_REMOVE_PER_SWEEP", None)
    env.pop("RUNNER_WT_GIT_TIMEOUT", None)
    env.pop("RUNNER_WT_ARCHIVE_GIT_TIMEOUT", None)
    return paths, env, bin_dir


def db_rows(bin_dir, *rows):
    now = int(time.time())
    data = "".join(f"runner-{name}|{status}|done|{now - hours * 3600}|\n" for name, status, hours in rows)
    (bin_dir / "psql").write_text(f"#!/bin/sh\ncat <<'ROWS'\n{data}ROWS\n")


def trace_git(bin_dir, action=""):
    log = bin_dir / "calls"
    (bin_dir / "git").write_text(
        f'#!/bin/sh\necho "$*" >> "{log}"\n{action}\nexec "{shutil.which("git")}" "$@"\n'
    )
    return log


def test_budget_80_bundles_and_pins_unmerged_head(sweep):
    paths, env, bin_dir = sweep
    path = paths[0]
    _, sha = add_unmerged_commit(path)
    log = bin_dir / "limits"
    timeout = bin_dir / "timeout"
    timeout.unlink()
    timeout.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\nexec "{shutil.which("timeout")}" "$@"\n')
    timeout.chmod(0o755)
    result = run(env)
    limits = [int(line.split()[2]) for line in log.read_text().splitlines() if "bundle create" in line]
    assert len(limits) == 1 and 15 <= limits[0] <= 79
    assert not path.exists()
    repo = path.parent / "repo"
    bundle = path.parent / "archive/runner-done.bundle"
    assert sha in git(repo, "bundle", "list-heads", str(bundle))
    assert git(repo, "rev-parse", REF) == sha
    assert "pinned=1 skipped_pin_failed=0 inspected=1 candidates=1" in result.stdout


@pytest.mark.parametrize("budget", ["4", "5", "15"])
def test_short_operator_limit_cannot_lower_minimum(sweep, budget):
    paths, env, bin_dir = sweep
    add_unmerged_commit(paths[0])
    log = trace_git(bin_dir)
    result = run(env | {"RUNNER_WT_TOTAL_BUDGET": budget, "RUNNER_WT_GIT_TIMEOUT": "2"})
    assert "reason=budget" in result.stderr
    assert paths[0].is_dir()
    assert "bundle create" not in (log.read_text() if log.exists() else "")
    assert not artifact_refs(paths[0].parent / "repo")
    assert not list(Path(env["RECLAIM_STATE_DIR"]).rglob("*"))
    if budget == "4":
        assert not log.exists()
        assert "inspected=0 candidates=0" in result.stdout


def test_clean_removal_requires_15_seconds_even_with_short_timeout(sweep):
    paths, env, bin_dir = sweep
    log = trace_git(bin_dir)
    result = run(env | {"RUNNER_WT_TOTAL_BUDGET": "15", "RUNNER_WT_GIT_TIMEOUT": "2"})
    assert "removal failed" in result.stderr and "reason=budget" in result.stderr
    assert "worktree remove" not in log.read_text()
    assert paths[0].is_dir()


def test_short_remove_limit_still_requires_15_seconds_before_move(sweep):
    paths, env, bin_dir = sweep
    add_unmerged_commit(paths[0])
    log = trace_git(bin_dir)
    script = paths[0].parent / "clock.sh"
    source = SCRIPT.read_text()
    boundary = "        if (( archive_ok )) && ! _budget_cap"
    assert source.count(boundary) == 1
    script.write_text(source.replace(boundary, "        SECONDS=65\n" + boundary))
    result = subprocess.run(
        ["bash", str(script)], env=env | {"RUNNER_WT_GIT_TIMEOUT": "2"},
        capture_output=True, text=True, check=True, timeout=30,
    )
    assert "bundle verify" in log.read_text()
    assert "archive aborted before move: reason=budget" in result.stderr
    assert "worktree remove" not in log.read_text()
    assert paths[0].is_dir()
    assert not list(Path(env["RUNNER_WT_ARCHIVE_DIR"]).iterdir())
    assert not list(Path(env["RECLAIM_STATE_DIR"]).rglob("*"))


def test_reduced_timeout_is_not_retried_or_cached(sweep):
    paths, env, bin_dir = sweep
    add_unmerged_commit(paths[0])
    log = trace_git(bin_dir, 'case " $* " in *" bundle create "*) exit 124 ;; esac')
    result = run(env)
    assert log.read_text().count("bundle create") == 1
    assert "reason=timeout" in result.stderr
    assert paths[0].is_dir()
    assert not list(Path(env["RECLAIM_STATE_DIR"]).rglob("*"))


def test_metadata_filter_and_oldest_completion_first(sweep):
    paths, env, bin_dir = sweep
    db_rows(bin_dir, ("done", "done", 2), ("error", "error", 1), ("running", "running", 200))
    log = trace_git(bin_dir)
    result = run(env)
    assert "inspected=1 candidates=1" in result.stdout
    assert all(str(path) not in log.read_text() for path in paths[1:])
    assert all(path.is_dir() for path in paths[1:])


def test_ignored_front_is_cached_and_tail_removed(sweep):
    paths, env, bin_dir = sweep
    front, tail = paths[:2]
    (front.parent / "repo/.git/info/exclude").write_text("*.key\n")
    (front / "private.key").write_text("retain")
    old = time.time() - 200 * 3600
    for path in (front, front / "private.key"):
        os.utime(path, (old, old))
    db_rows(bin_dir, ("error", "done", 2), ("done", "done", 200))
    log = trace_git(bin_dir)
    result = run(env)
    assert "preserved (ignored non-cache)" in result.stdout
    assert front.is_dir() and not tail.exists()
    assert log.read_text().index(str(front)) < log.read_text().index(str(tail))
    assert "inspected=2 candidates=1" in result.stdout
    log.write_text("")
    second = run(env)
    assert "skipped_cached=1" in second.stdout
    assert "inspected=0 candidates=0" in second.stdout
    assert not log.read_text()


def test_disabled_sweep_only_judges(sweep):
    paths, env, bin_dir = sweep
    add_unmerged_commit(paths[0])
    db_rows(bin_dir, ("done", "done", 200), ("error", "done", 2))
    (paths[1] / "dirty").write_text("preserve")
    log = trace_git(bin_dir)
    result = run(env | {"RECLAIM_V2_ENABLE_FILE": str(bin_dir / "missing")})
    assert result.stdout.count("v2_disabled candidates=1") == 1
    assert "reclaimed=0" in result.stdout
    assert "pinned=0 skipped_pin_failed=0 inspected=2 candidates=1" in result.stdout
    assert all(path.is_dir() for path in paths)
    assert not artifact_refs(paths[0].parent / "repo")
    assert not Path(env["RUNNER_WT_ARCHIVE_DIR"]).exists()
    assert not Path(env["RECLAIM_STATE_DIR"]).exists()
    assert not any(cmd in log.read_text() for cmd in ("bundle create", "update-ref", "worktree remove"))


def test_immediate_mode_pins_without_switch(sweep):
    paths, env, bin_dir = sweep
    _, sha = add_unmerged_commit(paths[0])
    script = paths[0].parent / "immediate.sh"
    script.write_text(SCRIPT.read_text().replace("/tmp/aads-wt-", str(paths[0].parent / "aads-wt-")))
    result = subprocess.run(
        ["bash", str(script)],
        env=env | {
            "RECLAIM_V2_ENABLE_FILE": str(bin_dir / "missing"),
            "RUNNER_WT_ONLY_JOB": "runner-done",
            "RUNNER_WT_ONLY_STATUS": "error",
            "RUNNER_WT_ONLY_PHASE": "error",
            "RUNNER_WT_ONLY_COMPLETED_AT": str(int(time.time()) - 90000),
        },
        capture_output=True, text=True, check=True, timeout=30,
    )
    assert "result=removed" in result.stdout and "pinned=1" in result.stdout
    assert not paths[0].exists()
    assert git(paths[0].parent / "repo", "rev-parse", REF) == sha


@pytest.mark.parametrize("limit, removed", [("1", 1), ("0", 3)])
def test_sweep_limit_and_tied_completion_times(sweep, limit, removed):
    paths, env, bin_dir = sweep
    db_rows(bin_dir, ("done", "done", 2), ("error", "done", 3), ("running", "done", 3))
    result = run(env | {"RUNNER_WT_MAX_REMOVE_PER_SWEEP": limit})
    assert f"reclaimed={removed} " in result.stdout
    assert sum(not path.exists() for path in paths) == removed
    assert paths[0].exists() == (limit == "1")
