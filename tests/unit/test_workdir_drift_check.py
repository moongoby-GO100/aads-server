import json
import os
from pathlib import Path
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "scripts/workdir_drift_check.sh"
ENV = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
       "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"}


def git(repo, *args, data=None):
    return subprocess.run(["git", "-C", str(repo), *args], input=data, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=ENV, check=True).stdout.strip().decode()


def commit(repo, files, parent=None):
    entries = []
    for name, contents in sorted(files.items()):
        blob = git(repo, "hash-object", "-w", "--stdin", data=contents.encode())
        entries.append(f"100644 blob {blob}\t{name}\n")
    tree = git(repo, "mktree", data="".join(entries).encode())
    args = ["commit-tree", tree]
    if parent:
        args += ["-p", parent]
    return git(repo, *args, data=b"test\n")


@pytest.fixture
def repos(tmp_path):
    local, remote = tmp_path / "local", tmp_path / "remote.git"
    local.mkdir()
    git(local, "init", "-b", "main")
    base = commit(local, {"incoming.txt": "old", "local.txt": "old"})
    git(local, "update-ref", "refs/heads/main", base)
    git(local, "read-tree", "-m", "-u", base)
    subprocess.run(["git", "clone", "--bare", str(local), str(remote)], check=True, capture_output=True)
    git(local, "remote", "add", "origin", str(remote))
    target = commit(remote, {"incoming.txt": "new", "local.txt": "old"}, base)
    git(remote, "update-ref", "refs/heads/main", target)
    return local, remote, base, target


def check(project, path):
    proc = subprocess.run(["bash", str(SCRIPT), "--worker", project, str(path)],
                          text=True, capture_output=True, env=ENV, check=True)
    return json.loads(proc.stdout)


def test_clean_overlap_fast_forwards_aads(repos):
    local, _, _, target = repos
    (local / "local.txt").write_text("local change")
    result = check("AADS", local)
    assert (result["status"], result["behind"], result["overlap"], result["dirty"]) == ("fast_forwarded", 1, 0, 1)
    assert git(local, "rev-parse", "HEAD") == target
    assert (local / "local.txt").read_text() == "local change"


def test_overlap_alerts(repos):
    local, _, base, _ = repos
    (local / "incoming.txt").write_text("local change")
    result = check("AADS", local)
    assert result["status"] == "alert" and result["overlap_paths"] == ["incoming.txt"]
    assert git(local, "rev-parse", "HEAD") == base


def test_ahead_alerts(repos):
    local, _, base, _ = repos
    ahead = commit(local, {"incoming.txt": "old", "local.txt": "ahead"}, base)
    git(local, "read-tree", "-m", "-u", base, ahead)
    git(local, "update-ref", "refs/heads/main", ahead)
    result = check("AADS", local)
    assert result["status"] == "alert" and result["ahead"] == 1
    assert git(local, "rev-parse", "HEAD") == ahead


def test_go100_only_alerts(repos):
    local, _, base, _ = repos
    assert check("GO100", local)["status"] == "alert"
    assert git(local, "rev-parse", "HEAD") == base


@pytest.mark.parametrize("path", ["/", "/nonexistent-workdir-for-drift-test"])
def test_invalid_workdir(path):
    assert check("AADS", path)["status"] == "invalid_workdir"


def test_untracked_path_overlap(repos):
    local, remote, base, _ = repos
    target = commit(remote, {"incoming.txt": "old", "local.txt": "old", "new.txt": "upstream"}, base)
    git(remote, "update-ref", "refs/heads/main", target)
    (local / "new.txt").write_text("untracked")
    result = check("AADS", local)
    assert result["status"] == "alert" and result["overlap_paths"] == ["new.txt"]
    assert git(local, "rev-parse", "HEAD") == base


def run_hook(tmp_path, monkeypatch, *, timeout_failure=False):
    deploy = (SCRIPT.parents[1] / "deploy.sh").read_text()
    function = deploy.split("workdir_drift_hook() {", 1)[1].split("\n# ── P0/P1", 1)[0]
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    # Produce deterministic scan results while using the real summary implementation.
    script = repo / "scripts/workdir_drift_check.sh"
    script.write_text('''#!/usr/bin/env bash
if [[ "${1:-}" == "--summarize" ]]; then
    exec bash "$REAL_SCRIPT" "$@"
fi
printf '%s\\n' '{"project":"GO100","status":"alert","behind":1,"ahead":0,"overlap":1,"overlap_paths":["one"]}'
''')
    prefix = 'timeout() { return 124; }\n' if timeout_failure else ''
    command = prefix + 'notify() { printf "NOTIFY:%s\\n" "$1"; }\nworkdir_drift_hook() {' + function + '\nworkdir_drift_hook\n'
    env = {**ENV, "COMPOSE_DIR": str(repo), "REAL_SCRIPT": str(SCRIPT),
           "AADS_WORKDIR_DRIFT_STATE_FILE": str(tmp_path / "state.json")}
    return subprocess.run(["bash", "-c", command], text=True, capture_output=True, env=env, check=True)


def test_hook_notifies_and_suppresses_duplicate(tmp_path, monkeypatch):
    first = run_hook(tmp_path, monkeypatch)
    assert first.stdout.count("NOTIFY:") == 1
    assert "GO100: status=alert behind=1 ahead=0 overlap=1 paths=one" in first.stdout
    second = run_hook(tmp_path, monkeypatch)
    assert "NOTIFY:" not in second.stdout


def test_hook_logs_timeout_without_failing(tmp_path, monkeypatch):
    result = run_hook(tmp_path, monkeypatch, timeout_failure=True)
    assert "workdir_drift_check status=error rc=124" in result.stderr
