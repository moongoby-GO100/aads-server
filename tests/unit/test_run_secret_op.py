"""Only synthetic Git objects, temporary paths and dummy values. No network or real keys."""
from __future__ import annotations

import fcntl
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from app.services.secret_write_gate import host_command
from scripts import run_secret_op as runner


class FixtureRepo:
    def __init__(self, tmp_path):
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        self.root = self.repo / "private"
        self.root.mkdir()
        self.env = self.repo / ".env"
        self.file = self.root / "demo.p12"
        self.git("init", "--quiet")
        (self.repo / ".gitignore").write_text(".env\n.env.*\nprivate/\n")

    def git(self, *args, data=b""):
        return subprocess.run(
            ["git", *args], cwd=self.repo, input=data, check=True, capture_output=True,
        ).stdout.decode().strip()

    def obj(self, kind, data):
        return self.git("hash-object", "-w", "-t", kind, "--stdin", data=data)

    def tree(self, entries):
        return self.git("mktree", data="".join(f"{entry}\n" for entry in entries).encode())

    def request(self, body, *, paths=None, items=("NEW",), hosts=(), merged=True, header=None, mode="100644"):
        paths = paths or (self.env,)
        if header is None:
            header = (
                "# SECRET_OP_PATHS: " + " ".join(map(str, paths)) + "\n"
                "# SECRET_OP_ITEMS: " + " ".join(items) + "\n"
                "# SECRET_OP_HOSTS:" + "".join(" " + host for host in hosts) + "\n"
            )
        data = ("#!/bin/bash\n" + header + body + "\n").encode()
        blob = self.obj("blob", data)
        loader = self.obj("blob", Path(runner.__file__).read_bytes())
        ops = self.tree([f"{mode} blob {blob}\tdemo.sh"])
        scripts = self.tree([f"040000 tree {ops}\tsecret_ops", f"100644 blob {loader}\trun_secret_op.py"])
        tree = self.tree([f"040000 tree {scripts}\tscripts"])
        who = "Fixture <unit@example.test> 1700000000 +0000"
        sha = self.obj("commit", f"tree {tree}\nauthor {who}\ncommitter {who}\n\nfixture\n".encode())
        if merged:
            self.git("update-ref", "refs/remotes/origin/main", sha)
        args = ["--commit", sha, "--script", "scripts/secret_ops/demo.sh", "--sha256", hashlib.sha256(data).hexdigest()]
        for flag, values in (("--path", paths), ("--item", items), ("--host", hosts)):
            for value in values:
                args.extend((flag, str(value)))
        return args

    def run(self, args):
        return runner.run(args, repo=self.repo, root=self.root)


@pytest.fixture
def sample(tmp_path, monkeypatch):
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    return FixtureRepo(tmp_path)


def test_only_committed_bytes_run_and_existing_items_are_preserved(sample, capsys):
    sample.env.write_bytes(b"export OLD = dummy-old\n# fixture\n")
    args = sample.request(
        f"""set -eu
test "$(umask)" = 0077
test "$(stat -c %a .)" = 700
test "$PWD" = "$TMPDIR"
echo dummy-stdout
echo dummy-stderr >&2
echo NEW=dummy-new >> {sample.env}
echo dummy-file > {sample.file}""", paths=(sample.env, sample.file),
    )
    replacement = sample.repo / args[3]
    replacement.parent.mkdir(parents=True)
    replacement.write_text("exit 99")
    assert sample.run(args) == 0
    out, err = capsys.readouterr()
    assert not err and "dummy" not in out and "OLD" not in out
    assert "OK" in out and "NEW exists=1" in out and f"{sample.file} exists=1 mode=0600" in out
    assert sample.env.read_bytes() == b"export OLD = dummy-old\n# fixture\nNEW=dummy-new\n"
    assert sample.file.read_text() == "dummy-file\n"
    assert sample.run(args) == 2
    assert sample.env.read_text().count("NEW=") == 1


def test_pinned_bootstrap_ignores_both_worktree_files_and_blocks_unmerged_loader(sample):
    args = sample.request(f"echo NEW=dummy >> {sample.env}")
    (sample.repo / "scripts").mkdir()
    (sample.repo / "scripts/run_secret_op.py").write_text("print('dummy-worktree')")
    command = host_command(runner.parse_args(args))
    result = subprocess.run(["bash", "-c", command], cwd=sample.repo, capture_output=True, timeout=10, check=False)
    assert result.returncode == 0 and not result.stderr and b"dummy" not in result.stdout
    assert sample.env.read_text() == "NEW=dummy\n"
    other = sample.request(f"echo OTHER=dummy >> {sample.env}", items=("OTHER",), merged=False)
    command = host_command(runner.parse_args(other))
    result = subprocess.run(["bash", "-c", command], cwd=sample.repo, capture_output=True, timeout=10, check=False)
    assert result.returncode != 0 and not result.stderr and sample.env.read_text() == "NEW=dummy\n"


@pytest.mark.parametrize("mismatch", ["hash", "unmerged", "path", "item", "host", "missing", "duplicate", "script-link"])
def test_preflight_does_not_write_any_target(sample, capsys, mismatch):
    sample.request("true")
    header = {
        "missing": "# SECRET_OP_ITEMS: NEW\n",
        "duplicate": f"# SECRET_OP_PATHS: {sample.env}\n# SECRET_OP_ITEMS: NEW\n# SECRET_OP_HOSTS: backup\n# SECRET_OP_ITEMS: NEW\n",
    }.get(mismatch)
    args = sample.request(
        f"echo dummy > {sample.file}; echo NEW=dummy > {sample.env}",
        hosts=("backup",), merged=mismatch != "unmerged", header=header,
        mode="120000" if mismatch == "script-link" else "100644",
    )
    if mismatch == "hash":
        args[5] = "0" * 64
    if mismatch == "path":
        args[7] += ".local"
    if mismatch == "item":
        args[9] = "OTHER"
    if mismatch == "host":
        args[-1] = "another"
    assert sample.run(args) == 2
    assert capsys.readouterr() == ("REJECTED\n", "")
    assert not sample.env.exists() and not sample.file.exists()


@pytest.mark.parametrize("line", ["NEW", "NEW=dummy", " export NEW = dummy", "'NEW'=dummy", 'export "NEW"=dummy'])
def test_existing_item_rejects_before_start(sample, line):
    sample.env.write_text(line + "\n")
    args = sample.request(f"echo dummy > {sample.file}; echo NEW=dummy >> {sample.env}", paths=(sample.file, sample.env))
    assert sample.run(args) == 2
    assert not sample.file.exists() and sample.env.read_text() == line + "\n"


def test_locked_env_and_hardlink_are_rejected(sample):
    sample.env.write_text("KEEP=dummy\n")
    args = sample.request(f"echo NEW=dummy >> {sample.env}")
    with sample.env.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        assert sample.run(args) == 2
    os.link(sample.env, sample.repo / "link")
    assert sample.run(args) == 2
    assert sample.env.read_text() == "KEEP=dummy\n"


@pytest.mark.parametrize("marker, expected", [("empty", 0), ("broken", 2), ("worktree", 2)])
def test_secret_directory_under_git_marker(sample, tmp_path, capsys, marker, expected):
    home = tmp_path / "home"
    sample.root = home / ".secrets"
    sample.root.mkdir(parents=True)
    dest = sample.root / "demo.p12"
    git = home / ".git"
    if marker == "worktree":
        git.write_text("gitdir: missing\n")
    else:
        git.mkdir()
        if marker == "broken":
            (git / "HEAD").write_text("ref: refs/heads/main\n")
    args = sample.request(f"echo dummy > {dest}", paths=(dest,))
    assert sample.run(args) == expected
    assert dest.exists() == (expected == 0)
    out, err = capsys.readouterr()
    assert not err and "dummy" not in out
    assert out.startswith("OK\n" if expected == 0 else "REJECTED\n")


def test_empty_git_does_not_hide_unignored_target_in_outer_repo(sample):
    home = sample.repo / "home"
    sample.root = home / ".secrets"
    sample.root.mkdir(parents=True)
    (home / ".git").mkdir()
    dest = sample.root / "demo.p12"
    args = sample.request(f"echo dummy > {dest}", paths=(dest,))
    assert sample.run(args) == 2
    assert not dest.exists()


@pytest.mark.parametrize("kind", ["file", "parent", "dangling", "existing", "public", "unignored"])
def test_file_and_directory_checks(sample, kind, capsys):
    dest = sample.file
    code = 2
    if kind == "file":
        sample.env.write_text("KEEP=dummy\n")
        dest.symlink_to(sample.env)
    if kind == "parent":
        link = sample.root / "link"
        link.symlink_to(sample.repo, target_is_directory=True)
        dest = link / "bad"
    if kind == "dangling":
        dest.symlink_to(sample.repo / "missing")
    if kind == "existing":
        dest.write_text("keep")
    if kind == "unignored":
        (sample.repo / ".gitignore").write_text("")
        dest = sample.env
    if kind == "public":
        code = 1
    args = sample.request(f"echo dummy > {dest}; chmod 644 {dest}", paths=(dest,))
    assert sample.run(args) == code
    out, err = capsys.readouterr()
    assert not err and "dummy" not in out
    if kind == "public":
        assert str(dest) in out and dest.exists()
    elif kind == "existing":
        assert dest.read_text() == "keep"
    elif kind == "file":
        assert sample.env.read_text() == "KEEP=dummy\n"
    else:
        assert not dest.exists()


@pytest.mark.parametrize("change", [
    "echo UNDECLARED=dummy >> {env}", "echo OLD=dummy >> {env}", "echo NEW=dummy >> {env}",
    "echo NEW=dummy > {env}", "echo broken >> {env}", "exit 7",
    "printf 'NEW=dummy\\rUNDECLARED=dummy\\n' > {env}",
])
def test_partial_failure_reports_only_created_names_and_never_retries_or_deletes(sample, capsys, change):
    sample.env.write_text("OLD=dummy-old\n")
    args = sample.request(
        f"echo dummy-error >&2; echo dummy-secret > {sample.file}; echo NEW=dummy >> {sample.env}\n"
        + change.format(env=sample.env), paths=(sample.env, sample.file),
    )
    assert sample.run(args) == 1
    out, err = capsys.readouterr()
    assert not err and "dummy" not in out and "UNDECLARED" not in out and "OLD" not in out
    assert out.splitlines() == ["FAILED", f"{sample.env} NEW", str(sample.file)]
    assert sample.file.read_text() == "dummy-secret\n"
    assert sample.env.read_text().count("NEW=") == (2 if change.startswith("echo NEW=dummy >>") else 1)


def test_four_declared_items_and_one_private_file(sample, capsys):
    items = ("STORE", "PASS", "ALIAS", "KEY")
    body = f"echo dummy > {sample.file}\n" + "\n".join(f"echo {key}=dummy >> {sample.env}" for key in items)
    args = sample.request(body, paths=(sample.file, sample.env), items=items, hosts=("backup",))
    assert sample.run(args) == 0
    out, err = capsys.readouterr()
    assert not err and "dummy" not in out and all(f"{key} exists=1" in out for key in items)


def test_test_root_is_not_configurable_by_environment(sample, monkeypatch):
    monkeypatch.setenv("SECRET_ROOT", str(sample.root))
    args = sample.request(f"echo dummy > {sample.file}", paths=(sample.file,))
    assert runner.run(args, repo=sample.repo) == 2
    assert not sample.file.exists()
    assert sample.run(args) == 0
