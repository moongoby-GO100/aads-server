"""Commit preservation at the registered and orphan worktree removal gates."""
import shutil
import time

import pytest

from tests.unit.test_reclaim_runner_worktrees_status_file import git
from tests.unit.test_reclaim_runner_worktrees_status_file import sandbox as _sandbox
from tests.unit.test_reclaim_runner_worktrees_verdicts import add_unmerged_commit, prepare, run

REF = "refs/runner-artifacts/runner-done"


@pytest.fixture
def sandbox(tmp_path):
    return _sandbox.__wrapped__(tmp_path)


def artifact_refs(repo):
    return git(repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/runner-artifacts").splitlines()


def test_pin_unmerged_before_removal(sandbox):
    path, env = prepare(sandbox)
    _, sha = add_unmerged_commit(path)
    result = run(env)
    assert not path.exists()
    assert artifact_refs(path.parent / "repo") == [f"{REF} {sha}"]
    assert "pinned=1 skipped_pin_failed=0" in result.stdout


@pytest.mark.parametrize("same_commit", [True, False])
def test_preserve_existing_ref(sandbox, same_commit):
    path, env = prepare(sandbox)
    repo = path.parent / "repo"
    parent, sha = add_unmerged_commit(path)
    original = sha if same_commit else parent
    git(repo, "update-ref", REF, original)
    result = run(env)
    assert not path.exists()
    expected = [f"{REF} {original}"]
    if not same_commit:
        expected.append(f"{REF}-reclaim-{sha[:12]} {sha}")
    assert artifact_refs(repo) == expected
    assert f"pinned={int(not same_commit)} skipped_pin_failed=0" in result.stdout


def test_merged_head_needs_no_pin(sandbox):
    path, env = prepare(sandbox)
    result = run(env)
    assert not path.exists()
    assert not artifact_refs(path.parent / "repo")
    assert "pinned=0 skipped_pin_failed=0" in result.stdout


@pytest.mark.parametrize("orphan", [False, True])
def test_update_ref_failure_preserves_folder(sandbox, orphan):
    path, env = prepare(sandbox)
    add_unmerged_commit(path)
    if orphan:
        meta = path.parent / "repo/.git/worktrees/done"
        meta.rename(meta.with_name(path.name))
    stub = sandbox[3] / "git"
    stub.write_text(
        '#!/bin/sh\ncase " $* " in *" update-ref "*) exit 1 ;; esac\n'
        f'exec "{shutil.which("git")}" "$@"\n'
    )
    result = run(env)
    assert path.is_dir()
    assert not artifact_refs(path.parent / "repo")
    assert "pinned=0 skipped_pin_failed=1" in result.stdout


def test_dry_run_only_reports_pin(sandbox):
    path, env = prepare(sandbox)
    _, sha = add_unmerged_commit(path)
    result = run(env | {"DRY_RUN": "1"})
    assert path.is_dir()
    assert not artifact_refs(path.parent / "repo")
    assert f"would_pin=runner-done {sha}" in result.stdout
    assert "pinned=0 skipped_pin_failed=0" in result.stdout


@pytest.mark.parametrize("source", ["metadata", "database", "missing"])
def test_orphan_head_recovery(sandbox, source):
    path, env = prepare(sandbox)
    repo = path.parent / "repo"
    parent, sha = add_unmerged_commit(path)
    meta = repo / ".git/worktrees/done"
    if source == "metadata":
        meta.rename(meta.with_name(path.name))
        db_sha = parent
    else:
        shutil.rmtree(meta)
        db_sha = sha if source == "database" else "f" * len(sha)
    completed = int(time.time()) - 200 * 3600
    (sandbox[3] / "psql").write_text(
        f"#!/bin/sh\necho 'runner-done|done|done|{completed}||{db_sha}'\n"
    )
    result = run(env)
    assert not path.exists()
    if source == "missing":
        assert "reason=pin_no_head" in result.stderr
        assert not artifact_refs(repo)
    else:
        assert artifact_refs(repo) == [f"{REF} {sha}"]
        assert "pinned=1 skipped_pin_failed=0" in result.stdout
