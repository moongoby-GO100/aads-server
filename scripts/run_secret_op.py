"""Run a reviewed secret operation from Git. This file runs standalone under python3 -I."""
from __future__ import annotations

import fcntl
import hashlib
import os
import re
import stat
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

SECRET_ROOT = Path("/root/.secrets")
EXAMPLE_SUFFIXES = (".example", ".template", ".sample", ".dist")
_ENV = re.compile(r"\.env(?:\.[\w.-]+)?", re.ASCII)
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_KEY = re.compile(rb"""^\s*(?:export\s+)?(['"]?)([\w.-]+)\1\s*(=|$|#)""")
_TIMEOUT = 30


class Rejected(Exception):
    """Never include command output, file contents or exception details in the result."""


@dataclass(frozen=True)
class Operation:
    commit: str
    script: str
    sha256: str
    paths: tuple[str, ...]
    items: tuple[str, ...]
    hosts: tuple[str, ...]


def _check_path(path: Path, root: Path) -> None:
    parts = {part.lower() for part in path.parts}
    if parts & {"..", ".git", ".ssh"} or any(
        re.fullmatch(r"(?:id_(?:rsa|ed25519|ecdsa|dsa)(?:_sk)?|ssh_host_\w+_key)(?:\..*)?", part)
        for part in parts
    ):
        raise Rejected
    if _ENV.fullmatch(path.name):
        if path.name.lower().endswith(EXAMPLE_SUFFIXES):
            raise Rejected
    elif root not in path.parents:
        raise Rejected
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise Rejected


def parse_args(args: list[str], *, root: Path = SECRET_ROOT) -> Operation:
    """Shared grammar for the API and the independently loaded, pinned runner."""
    if len(args) < 10 or args[:6:2] != ["--commit", "--script", "--sha256"]:
        raise Rejected
    commit, script, digest = args[1:6:2]
    if not (re.fullmatch(r"[a-fA-F0-9]{40}", commit)
            and re.fullmatch(r"scripts/secret_ops/[a-zA-Z0-9_][a-zA-Z0-9_.-]*\.sh", script)
            and ".." not in script and re.fullmatch(r"[a-fA-F0-9]{64}", digest)):
        raise Rejected
    groups: list[tuple[str, ...]] = []
    index = 6
    for flag in ("--path", "--item", "--host"):
        values = []
        while index < len(args) and args[index] == flag:
            if index + 1 >= len(args):
                raise Rejected
            values.append(args[index + 1])
            index += 2
        if len(values) != len(set(values)):
            raise Rejected
        groups.append(tuple(values))
    paths, items, hosts = groups
    if index != len(args) or not paths or not items:
        raise Rejected
    if not all(_NAME.fullmatch(name) for name in items):
        raise Rejected
    if not all(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", host) for host in hosts):
        raise Rejected
    for value in paths:
        path = Path(value)
        if not re.fullmatch(r"/[\w./-]+", value, re.ASCII) or str(path) != value or value.startswith("//"):
            raise Rejected
        _check_path(path, root)
    return Operation(commit, script, digest, paths, items, hosts)


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=repo, env={**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"},
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=5, check=True,
    ).stdout


def _reviewed_script(repo: Path, op: Operation) -> bytes:
    _git(repo, "merge-base", "--is-ancestor", op.commit, "refs/remotes/origin/main")
    entry = _git(repo, "ls-tree", op.commit, "--", op.script)
    if not entry.startswith((b"100644 blob ", b"100755 blob ")):
        raise Rejected
    data = _git(repo, "show", f"{op.commit}:{op.script}")
    if hashlib.sha256(data).hexdigest() != op.sha256.lower():
        raise Rejected
    lines = data.splitlines()
    if lines and lines[0].startswith(b"#!"):
        lines = lines[1:]
    declarations = [
        ("# SECRET_OP_" + field + ":" + "".join(" " + v for v in values)).encode()
        for field, values in (("PATHS", op.paths), ("ITEMS", op.items), ("HOSTS", op.hosts))
    ]
    if lines[:3] != declarations or any(line.lstrip().startswith(b"# SECRET_OP_") for line in lines[3:]):
        raise Rejected
    return data


def _require_ignored(path: Path) -> None:
    for parent in path.parents:
        marker = parent / ".git"
        if not os.path.lexists(marker):
            continue
        if marker.is_dir():
            try:
                (marker / "HEAD").lstat()
            except FileNotFoundError:
                continue
        _git(parent, "check-ignore", "-q", "--", str(path))
        return


def _regular(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise Rejected
    return info


def _locked_fd(stack: ExitStack, path: Path, *, directory: bool = False) -> int:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags | (os.O_DIRECTORY if directory else 0))
    stack.callback(os.close, fd)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


@dataclass(frozen=True)
class Snapshot:
    identity: tuple[int, int] | None
    hashes: tuple[bytes, ...] = ()
    keys: tuple[str | None, ...] = ()


def _snapshot(path: Path, stack: ExitStack | None = None) -> Snapshot:
    if not os.path.lexists(path):
        return Snapshot(None)
    info = _regular(path)
    fd = (_locked_fd(stack, path) if stack is not None
          else os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK))
    with os.fdopen(fd, "rb", closefd=stack is None) as stream:
        if not os.path.samestat(info, os.fstat(fd)):
            raise Rejected
        hashes, keys = [], []
        for raw in stream:
            for line in raw.splitlines(keepends=True):
                hashes.append(hashlib.sha256(line).digest())
                match = _KEY.match(line)
                # A bare existing name is reserved too. New entries must be assignments.
                if match and (stack is not None or match[3] == b"="):
                    keys.append(match[2].decode("ascii"))
                else:
                    keys.append(None)
    return Snapshot((info.st_dev, info.st_ino), tuple(hashes), tuple(keys))


def _prepare(stack: ExitStack, paths: list[Path], items: tuple[str, ...], root: Path) -> dict[Path, Snapshot]:
    # Lock the directory as well, so even an absent .env needs no placeholder file.
    envs = [path for path in paths if _ENV.fullmatch(path.name)]
    directories = {next(parent for parent in path.parents if parent.is_dir()) for path in paths}
    for parent in sorted(directories):
        _locked_fd(stack, parent, directory=True)
    before = {}
    for path in paths:
        _check_path(path, root)
        _require_ignored(path)
        if root in path.parents and os.path.lexists(path):
            raise Rejected
        if path in envs:
            before[path] = _snapshot(path, stack)
            if set(items).intersection(before[path].keys):
                raise Rejected
    return before


def _verify(paths: list[Path], items: tuple[str, ...], root: Path, before: dict[Path, Snapshot]) -> list[str]:
    result = []
    added: set[str] = set()
    for path in paths:
        _check_path(path, root)
        _require_ignored(path)
        info = _regular(path)
        mode = stat.S_IMODE(info.st_mode)
        if root in path.parents and (info.st_uid != os.geteuid() or mode & 0o7077):
            raise Rejected
        result.append(f"{path} exists=1 mode={mode:04o}")
        if path in before:
            old, new = before[path], _snapshot(path)
            count = len(old.hashes)
            if (old.identity and old.identity != new.identity) or old.hashes != new.hashes[:count]:
                raise Rejected
            additions = new.keys[count:]
            if not additions or len(set(additions)) != len(additions):
                raise Rejected
            for key in additions:
                if key is None or key not in items:
                    raise Rejected
                added.add(key)
                result.append(f"{path} {key} exists=1")
    if before and added != set(items):
        raise Rejected
    if not before:
        result.append(" ".join(items))
    return result


def _partial(paths: list[Path], before: dict[Path, Snapshot], items: tuple[str, ...], root: Path) -> list[str]:
    created = []
    for path in paths:
        try:
            _check_path(path, root)
            _regular(path)
            if path not in before or not before[path].identity:
                created.append(str(path))
            if path in before:
                keys = set(_snapshot(path).keys) - set(before[path].keys)
                created.extend(f"{path} {item}" for item in items if item in keys)
        except (OSError, Rejected):
            continue
    return created


def run(args: list[str], *, repo: Path, root: Path = SECRET_ROOT) -> int:
    previous = os.umask(0o077)
    try:
        op = parse_args(args, root=root)
        data = _reviewed_script(repo, op)
        paths = [Path(value) for value in op.paths]
        with ExitStack() as stack:
            before = _prepare(stack, paths, op.items, root)
            directory = stack.enter_context(tempfile.TemporaryDirectory(dir="/tmp", prefix="secret-op-"))
            script = Path(directory) / "operation.sh"
            script.write_bytes(data)
            try:
                subprocess.run(
                    ["timeout", "-k", "2", str(_TIMEOUT), "bash", "--noprofile", "--norc", str(script)],
                    cwd=directory, env={"PATH": "/usr/bin:/bin", "TMPDIR": directory},
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    check=True, timeout=_TIMEOUT + 5,
                )
                result = _verify(paths, op.items, root, before)
            except (OSError, subprocess.SubprocessError, Rejected):
                print("FAILED", *_partial(paths, before, op.items, root), sep="\n")
                return 1
            print("OK", *result, sep="\n")
            return 0
    except (OSError, subprocess.SubprocessError, Rejected):
        print("REJECTED")
        return 2
    finally:
        os.umask(previous)


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:], repo=Path.cwd()))
