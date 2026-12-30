"""Registered worktrees in disposable repositories with isolated host probes."""
import fcntl
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from tests.unit.test_reclaim_runner_worktrees import _git

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/reclaim_idle_worktrees.sh"


def age(path, days=10):
    stamp = time.time() - days * 86400
    for item in (path, path / ".git"):
        os.utime(item, (stamp, stamp))


@pytest.fixture
def host(tmp_path, monkeypatch):
    # Both repositories must have the same initial SHA even across a clock tick.
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-01-01T00:00:00Z")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00Z")
    root = tmp_path / "aads"
    root.mkdir()
    repos = [root / name for name in ("aads-server", "aads-dashboard")]
    for repo in repos:
        repo.mkdir()
        _git(repo, "init", "-q")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "user.email", "test@example.com")
        (repo / "README").write_text("initial\n")
        _git(repo, "add", "README")
        _git(repo, "commit", "initial")
        _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        (repo / ".git/info/exclude").write_text(
            "node_modules/\n.next/\nnext-env.d.ts\ntsconfig.tsbuildinfo\n"
            "__pycache__/\n*.pyc\n.pytest_cache/\n.ruff_cache/\n.env\n"
        )
    for name in ("proc", "config", "bin"):
        (tmp_path / name).mkdir()
    docker = tmp_path / "bin/docker"
    docker.write_text("""#!/bin/bash
case "$1" in
  ps) echo container ;;
  inspect) echo "${MOUNTS:-[]}" ;;
  *) exit 1 ;;
esac
""")
    docker.chmod(0o755)

    def create(name="agy-1/main", repo=0, days=10):
        path = (root / name).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        _git(repos[repo], "worktree", "add", "--detach", str(path), "HEAD")
        age(path, days)
        return path

    def run(*args, **env):
        settings = os.environ | {
            "PATH": f"{tmp_path}/bin:{os.environ['PATH']}",
            "AADS_SERVER_ROOT": str(repos[0]),
            "AADS_DASHBOARD_ROOT": str(repos[1]),
            "AADS_IDLE_ROOT": str(root),
            "AADS_IDLE_PROC": str(tmp_path / "proc"),
            "AADS_IDLE_CONFIG_ROOT": str(tmp_path / "config"),
            "AADS_IDLE_LINK_ROOTS": str(tmp_path),
            "AADS_IDLE_LOCK": str(tmp_path / "lock"),
            "AADS_IDLE_RESTORE": str(tmp_path / "restore.jsonl"),
        }
        result = subprocess.run(
            ["bash", str(SCRIPT), *args], env=settings | env,
            capture_output=True, text=True, timeout=15, check=False,
        )
        return result

    return create, run, repos


def test_dry_run_and_apply_restore_full_identity(host, tmp_path):
    create, run, repos = host
    path = create("state/agy-1/main with spaces")
    sha = subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()
    _git(repos[0], "update-ref", "refs/heads/topic", sha)
    (repos[0] / ".git/worktrees" / path.name / "HEAD").write_text("ref: refs/heads/topic\n")
    other = create("../var/tmp/dashboard", repo=1)
    before = run()
    assert before.returncode == 0, before.stdout + before.stderr
    assert "eligible=2 removed=0" in before.stdout
    assert path.exists() and other.exists() and not (tmp_path / "restore.jsonl").exists()
    after = run("--apply")
    assert after.returncode == 0, after.stdout + after.stderr
    assert "removed=2" in after.stdout
    assert not path.exists() and not other.exists()
    assert all(repo.exists() for repo in repos)
    rows = [json.loads(line) for line in (tmp_path / "restore.jsonl").read_text().splitlines()]
    assert rows == [
        {"repo": str(repos[0]), "path": str(path), "sha": sha, "branch": "refs/heads/topic"},
        {"repo": str(repos[1]), "path": str(other), "sha": sha, "branch": "detached"},
    ]


@pytest.mark.parametrize("reason", ["unmerged", "dirty", "untracked", "ignored", "locked", "preserve", "recent", "runtime"])
def test_preserve(host, reason):
    create, run, repos = host
    path = create("runtime/live" if reason == "runtime" else "old", days=6 if reason == "recent" else 10)
    if reason == "unmerged":
        _git(path, "commit", "local")
    elif reason == "dirty":
        (path / "README").write_text("modified")
    elif reason == "untracked":
        (path / "new").touch()
    elif reason == "ignored":
        (path / ".env").touch()
    elif reason == "locked":
        _git(repos[0], "worktree", "lock", str(path))
    elif reason == "preserve":
        (path / ".preserve").symlink_to("missing")
    if reason not in ("recent", "runtime"):
        age(path)
    result = run("--apply")
    assert path.exists() and f"reason={reason}" in result.stdout, result
    assert "removed=0" in result.stdout


def test_only_regenerable_caches_and_fresh_index(host):
    create, run, repos = host
    path = create()
    for name in ("node_modules", ".next", "__pycache__", ".pytest_cache", ".ruff_cache"):
        (path / name).mkdir()
        (path / name / "file").touch()
    for name in ("next-env.d.ts", "tsconfig.tsbuildinfo", "module.pyc"):
        (path / name).touch()
    age(path)
    (repos[0] / ".git/worktrees/main/index").touch()
    result = run("--apply")
    assert result.returncode == 0 and not path.exists(), result


@pytest.mark.parametrize("folder", ["state/component-releases", "state/acct-app-releases", ".release-worktrees", "aads-server-releases"])
def test_keep_latest_two_per_folder_and_repo(host, folder):
    create, run, _ = host
    for repo in (0, 1):
        for days in (9, 12, 10):
            create(f"{folder}/{repo}-{days}", repo, days)
    result = run("--apply")
    assert result.returncode == 0 and "removed=2" in result.stdout, result
    assert result.stdout.count("reason=release_keep") == 4


@pytest.mark.parametrize("source", ["cwd", "fd", "cmdline", "mount", "cron", "systemd", "symlink"])
def test_references_preserve(host, tmp_path, source):
    create, run, _ = host
    path = create()
    env = {}
    if source in ("cwd", "fd", "cmdline"):
        proc = tmp_path / "proc/123"
        (proc / "fd").mkdir(parents=True)
        (proc / "cwd").symlink_to(path if source == "cwd" else tmp_path)
        (proc / "cmdline").write_bytes(b"worker\0")
        if source == "cmdline":
            (proc / "cmdline").write_bytes(f"exec\0--file={path}/README\0".encode())
        if source == "fd":
            (proc / "fd/7").symlink_to(path / "README")
    elif source == "mount":
        env["MOUNTS"] = json.dumps([{"Source": str(path / "subdir")}])
    elif source == "symlink":
        (tmp_path / "live").symlink_to(path / "README")
    else:
        (tmp_path / "config" / source).write_text(f"ExecStart={path}/start\n")
    result = run("--apply", **env)
    assert path.exists() and f"reason={source}" in result.stdout, result


def test_broken_config_links_protect_only_referenced_candidate(host, tmp_path):
    create, run, _ = host
    kept = create("kept")
    other = create("other")
    wants = tmp_path / "config/systemd/multi-user.target.wants"
    wants.mkdir(parents=True)
    (wants / "ufw.service").symlink_to("../missing.service")
    (wants / "worker.service").symlink_to(os.path.relpath(kept / "missing.service", wants))
    # The configuration check must work outside the general link search.
    result = run("--apply", AADS_IDLE_LINK_ROOTS=str(tmp_path / "aads"))
    assert result.returncode == 0 and "removed=1 failures=0" in result.stdout, result
    assert kept.exists() and not other.exists()


@pytest.fixture
def probes(monkeypatch, tmp_path):
    # Exercise the embedded probes without starting main or scanning the host.
    monkeypatch.setenv("AADS_IDLE_ROOT", str(tmp_path))
    monkeypatch.setenv("AADS_IDLE_CONFIG_ROOT", str(tmp_path))
    monkeypatch.setenv("AADS_IDLE_LINK_ROOTS", str(tmp_path))
    source = SCRIPT.read_text().split("<<'PY'\n", 1)[1].split("\ntry:\n    main()", 1)[0]
    namespace = {}
    exec(source, namespace)  # noqa: S102 - only the repository's embedded probe definitions
    return namespace


def test_default_link_roots(probes, monkeypatch):
    monkeypatch.delenv("AADS_IDLE_LINK_ROOTS")
    scanned = set()

    def missing(path, *args, **kwargs):
        scanned.add(str(path))
        raise FileNotFoundError(path)

    monkeypatch.setattr(Path, "stat", missing)
    monkeypatch.setattr(os, "scandir", missing)
    assert probes["link_references"]([]) == set()
    assert scanned == {
        "/root/aads", "/usr/local", "/etc", "/var/lib/aads-runner",
        "/opt", "/srv", "/var/www", "/home",
    }


def test_link_search_prunes_caches_and_other_devices(probes, tmp_path, monkeypatch):
    candidate = tmp_path / "candidate"
    for name in ("node_modules", ".next", ".git", "__pycache__", "mount"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "link").symlink_to(candidate)
    original = os.scandir

    def scan(path):
        assert Path(path) == tmp_path
        return original(path)

    monkeypatch.setattr(os, "scandir", scan)
    original_stat = Path.stat

    def stat(path, **kwargs):
        info = original_stat(path, **kwargs)
        if path.name == "mount":
            values = list(info)
            values[2] += 1
            return os.stat_result(values)
        return info

    monkeypatch.setattr(Path, "stat", stat)
    assert probes["link_references"]([(None, candidate, {})]) == set()


@pytest.mark.parametrize("probe", ["configuration", "link_references"])
def test_disappearing_directory_does_not_hide_other_references(probes, tmp_path, monkeypatch, probe):
    gone = tmp_path / "gone"
    gone.mkdir()
    target = tmp_path / "candidate"
    (tmp_path / "ref").write_text(str(target))
    if probe == "link_references":
        (tmp_path / "link").symlink_to(target)
    original = os.scandir

    def scan(path):
        if Path(path) == gone:
            gone.rmdir()
        return original(path)

    monkeypatch.setattr(os, "scandir", scan)
    if probe == "configuration":
        assert ("cron", os.fsencode(target)) in list(probes[probe]())
    else:
        assert probes[probe]([(None, target, {})]) == {target}


@pytest.mark.parametrize("error", [PermissionError, OSError])
def test_config_read_errors_fail_closed(probes, tmp_path, monkeypatch, error):
    (tmp_path / "unit").touch()

    def fail(path):
        raise error(path)

    monkeypatch.setattr(Path, "read_bytes", fail)
    with pytest.raises(error):
        list(probes["configuration"]())


@pytest.mark.parametrize("probe, method", [("configuration", "read_bytes"), ("link_references", "readlink")])
def test_disappearing_entry_does_not_hide_other_references(probes, tmp_path, monkeypatch, probe, method):
    target = tmp_path / "candidate"
    gone = tmp_path / "gone"
    kept = tmp_path / "kept"
    for path in (gone, kept):
        if method == "readlink":
            path.symlink_to(target)
        else:
            path.write_text(str(target))
    original = getattr(Path, method)

    def read(path):
        if path == gone:
            path.unlink()
        return original(path)

    monkeypatch.setattr(Path, method, read)
    if probe == "configuration":
        assert list(probes[probe]()) == [("cron", os.fsencode(target))]
    else:
        assert probes[probe]([(None, target, {})]) == {target}
    assert not os.path.lexists(gone)


@pytest.mark.parametrize("setting", ["AADS_IDLE_PROC", "AADS_IDLE_LINK_ROOTS", "AADS_IDLE_CONFIG_ROOT", "AADS_IDLE_RESTORE", "MOUNTS"])
def test_incomplete_probe_or_restore_failure_is_closed(host, tmp_path, setting):
    create, run, _ = host
    path = create()
    result = run("--apply", **{setting: str(tmp_path / "missing/file")})
    assert result.returncode != 0 and path.exists() and "reason=" in result.stdout, result


def test_lock_and_age_override(host, tmp_path):
    create, run, _ = host
    path = create(days=4)
    with (tmp_path / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = run("--apply", AADS_IDLE_MIN_DAYS="3")
        assert result.returncode == 75 and path.exists()
    result = run("--apply", AADS_IDLE_MIN_DAYS="3")
    assert result.returncode == 0 and not path.exists(), result


def test_timeout_preserves_candidate(host, tmp_path):
    create, run, _ = host
    path = create()
    (tmp_path / "bin/docker").write_text("#!/bin/bash\nsleep 5\n")
    result = run("--apply", AADS_IDLE_TIMEOUT="1")
    assert result.returncode == 124 and path.exists() and "timeout" in result.stdout


def test_missing_origin_keeps_only_unverified_repo(host):
    create, run, repos = host
    path = create()
    other = create("another", repo=1)
    _git(repos[0], "update-ref", "-d", "refs/remotes/origin/main")
    result = run("--apply")
    assert result.returncode == 1 and path.exists() and not other.exists(), result
    assert "reason=unverified" in result.stdout and "removed=1" in result.stdout


def test_runner_exclusion_without_touching_runner_directory(host):
    create, run, repos = host
    path = create()
    meta = repos[0] / ".git/worktrees" / path.name
    (meta / "gitdir").write_text("/tmp/aads-wt-runner-example/.git\n")
    result = run("--apply")
    assert result.returncode == 0 and path.exists() and "reason=runner" in result.stdout


def test_no_fallback_when_git_refuses_removal(host, tmp_path):
    create, run, _ = host
    path = create()
    wrapper = tmp_path / "bin/git"
    wrapper.write_text(f"""#!/bin/bash
case " $* " in
  *" worktree remove "*) exit 1 ;;
esac
exec "{shutil.which('git')}" "$@"
""")
    wrapper.chmod(0o755)
    result = run("--apply")
    assert result.returncode != 0 and path.exists() and "removed=0" in result.stdout, result
