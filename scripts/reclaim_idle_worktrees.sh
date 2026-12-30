#!/usr/bin/env bash
# 기본은 점검. --apply 에서만 복원 목록(JSONL)을 먼저 기록하고 Git으로 회수한다.
# AADS_IDLE_MIN_DAYS=7, AADS_IDLE_TIMEOUT=180 (초), AADS_IDLE_RESTORE=복원 목록 경로
set -uo pipefail

case "$#:$*" in
    0:|1:--apply) ;;
    *) echo "usage: $0 [--apply]" >&2; exit 2 ;;
esac
limit="${AADS_IDLE_TIMEOUT:-180}"
if [[ ! "$limit" =~ ^[1-9][0-9]{0,5}$ ]]; then
    echo "[idle] reason=invalid_timeout" >&2
    exit 2
fi
exec 9>>"${AADS_IDLE_LOCK:-/tmp/aads-idle-worktrees.lock}" || exit 1
flock -n -E 75 9 || {
    rc=$?
    echo "[idle] reason=lock rc=$rc"
    exit "$rc"
}

timeout -k 5 "$limit" python3 -I -u - "$@" <<'PY'
import json
import os
import re
import stat
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

env = os.environ
apply = sys.argv[1:] == ["--apply"]
root = Path(env.get("AADS_IDLE_ROOT", "/root/aads")).resolve()
repos = [Path(env.get(key, root / name)) for key, name in (
    ("AADS_SERVER_ROOT", "aads-server"), ("AADS_DASHBOARD_ROOT", "aads-dashboard")
)]
restore = Path(env.get("AADS_IDLE_RESTORE", root / "logs/idle-worktrees.jsonl"))
proc = Path(env.get("AADS_IDLE_PROC", "/proc"))
release_roots = [root / name for name in (
    "state/component-releases", "state/acct-app-releases", ".release-worktrees", "aads-server-releases"
)]
cache_dirs = {"node_modules", ".next", "__pycache__", ".pytest_cache", ".ruff_cache"}
cache_files = {"next-env.d.ts", "tsconfig.tsbuildinfo"}
errors = (OSError, ValueError, subprocess.CalledProcessError, KeyError, TypeError, RuntimeError)
eligible = removed = failures = 0


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args])


def inventory(repo):
    # -z preserves spaces and newlines in registered paths. Git lists the primary tree first.
    listing = git(repo, "worktree", "list", "--porcelain", "-z")
    if not listing.endswith(b"\0\0"):
        raise ValueError("incomplete worktree list")
    records = []
    seen = set()
    for block in listing[:-2].split(b"\0\0"):
        fields = dict(os.fsdecode(line).partition(" ")[::2] for line in block.split(b"\0"))
        path = Path(fields["worktree"])
        if not path.is_absolute() or path in seen or ".." in path.parts:
            raise ValueError("invalid worktree path")
        seen.add(path)
        records.append((path, fields))
    if records[0][0] != repo.resolve(strict=True):
        raise ValueError("unexpected primary worktree")
    return records[1:]


def age_stamp(path):
    # status can refresh the index even on an otherwise idle checkout.
    if path.resolve(strict=True) != path or not stat.S_ISREG((path / ".git").lstat().st_mode):
        raise ValueError("unexpected checkout path or .git")
    return max(path.stat().st_mtime, (path / ".git").stat().st_mtime)


def protected_releases(records):
    keep = set()
    for folder in release_roots:
        members = [path for path, _ in records if folder in path.parents]
        try:
            newest = sorted(members, key=age_stamp, reverse=True)
            keep.update(newest[:2])
        except errors:
            # A missing timestamp could change the retention order for the whole folder.
            keep.update(members)
            print(f"[idle] reason=release_age_unknown folder={folder}")
    return keep


def ignored_safe(path):
    ignored = git(path, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")
    for entry in ignored.split(b"\0"):
        if not entry:
            continue
        name = os.fsdecode(entry)
        item = path / name
        if name.endswith("/") and item.name in cache_dirs and stat.S_ISDIR(item.lstat().st_mode):
            continue
        if (item.name in cache_files or item.name.endswith(".pyc")) and stat.S_ISREG(item.lstat().st_mode):
            continue
        return False
    return True


def referenced(path, target):
    return target == path or path in target.parents


def mentioned(path, data):
    return os.fsencode(path) in data


def process_reference(path):
    for pid in proc.iterdir():
        if not pid.name.isdecimal():
            continue
        try:
            cwd = (pid / "cwd").readlink()
            if referenced(path, cwd):
                return "cwd"
            args = (pid / "cmdline").read_bytes()
            if mentioned(path, args):
                return "cmdline"
            for arg in args.split(b"\0"):
                value = os.fsdecode(arg).partition("=")[-1]
                if value and referenced(path, (cwd / value).resolve()):
                    return "cmdline"
            for fd in (pid / "fd").iterdir():
                try:
                    target = fd.readlink()
                except FileNotFoundError:
                    continue  # The descriptor has already closed.
                if referenced(path, target):
                    return "fd"
        except FileNotFoundError:
            if pid.exists() and (pid / "cmdline").read_bytes():
                raise
    return None


def mount_reference(path):
    ids = subprocess.check_output(["docker", "ps", "-aq"]).decode().split()
    if not ids:
        return False
    rows = subprocess.check_output(["docker", "inspect", "--format", "{{json .Mounts}}", *ids]).splitlines()
    if len(rows) != len(ids):
        raise ValueError("incomplete container inventory")
    for row in rows:
        mounts = json.loads(row)
        if not isinstance(mounts, list):
            raise ValueError("invalid mounts")
        for mount in mounts:
            source = Path(mount["Source"])
            if not source.is_absolute():
                raise ValueError("invalid mount source")
            source = source.resolve()
            if referenced(path, source) or source in path.parents:
                return True
    return False


def walk_error(exc):
    if not isinstance(exc, FileNotFoundError):
        raise exc


def link_targets(link):
    # A missing leaf can still name a checkout, including through a relative link.
    raw = link.parent / link.readlink()
    direct = Path(os.path.abspath(raw))
    yield direct
    try:
        resolved = raw.resolve(strict=True)
    except (FileNotFoundError, NotADirectoryError):
        # Resolve existing parent links even if the final service file is missing.
        resolved = raw.resolve()
    if resolved != direct:
        yield resolved


def config_file(file):
    try:
        if stat.S_ISREG(file.stat().st_mode):
            kind = "systemd" if "systemd" in file.parts else "cron"
            yield kind, file.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        if not file.is_symlink():
            return
        with suppress(FileNotFoundError):
            for target in link_targets(file):
                yield "symlink", target


def configuration():
    override = env.get("AADS_IDLE_CONFIG_ROOT")
    if override:
        roots = [Path(override).resolve(strict=True)]
    else:
        roots = [Path(p) for p in (
            "/etc/crontab", "/etc/cron.d", "/etc/cron.daily", "/etc/cron.hourly",
            "/etc/cron.weekly", "/etc/cron.monthly", "/var/spool/cron",
            "/etc/systemd", "/run/systemd/system", "/run/systemd/user", "/usr/lib/systemd",
            "/usr/local/lib/systemd", "/root/.config/systemd", "/etc/anacrontab"
        )]
        roots.extend(Path("/home").glob("*/.config/systemd"))
    for base in roots:
        try:
            is_dir = stat.S_ISDIR(base.stat().st_mode)
        except (FileNotFoundError, NotADirectoryError):
            is_dir = False
        if not is_dir:
            yield from config_file(base)
            continue
        for directory, _, files in os.walk(base, onerror=walk_error):
            for name in files:
                yield from config_file(Path(directory, name))


def link_references(candidates):
    # Links may live outside the repositories. Skip kernel pseudo-filesystems and
    # never follow directory links during traversal. Keep only matches in memory.
    override = env.get("AADS_IDLE_LINK_ROOTS")
    roots = override.split(os.pathsep) if override is not None else (
        "/root/aads", "/usr/local", "/etc", "/var/lib/aads-runner",
        "/opt", "/srv", "/var/www", "/home",
    )
    excluded = {"node_modules", ".next", ".git", "__pycache__"}
    pending = []
    for base in roots:
        if not base:
            raise ValueError("empty link root")
        try:
            info = Path(base).stat()
            if not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError(base)
            pending.append((Path(base).resolve(strict=True), info.st_dev))
        except FileNotFoundError:
            if override is not None:
                raise
    paths = {path for _, path, _ in candidates}
    matches = set()
    while pending:
        directory, device = pending.pop()
        if directory.name in excluded or directory in (Path("/proc"), Path("/sys"), Path("/dev")):
            continue
        with suppress(FileNotFoundError):
            info = directory.lstat()
            if info.st_dev != device or not stat.S_ISDIR(info.st_mode):
                continue
            with os.scandir(directory) as entries:
                for entry in entries:
                    with suppress(FileNotFoundError):
                        if entry.is_symlink():
                            link = Path(entry.path)
                            for target in link_targets(link):
                                matches.update(candidate for candidate in paths.intersection((target, *target.parents))
                                               if not referenced(candidate, link))
                        elif entry.name not in excluded and entry.is_dir(follow_symlinks=False):
                            pending.append((Path(entry.path), device))
    return matches


def inspect(repo, path, fields, keep, cutoff):
    if str(path).startswith("/tmp/aads-wt-runner-"):
        return "runner"
    if any(runtime in path.parents or runtime == path for runtime in (root / "runtime", Path("/root/aads/runtime"))):
        return "runtime"
    if "locked" in fields:
        return "locked"
    if "prunable" in fields:
        return "prunable"
    if path in keep:
        return "release_keep"
    if os.path.lexists(path / ".preserve"):
        return "preserve"
    if age_stamp(path) >= cutoff:
        return "recent"
    sha = fields.get("HEAD", "")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        raise ValueError("invalid HEAD")
    merged = subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", sha, "refs/remotes/origin/main"])
    if merged.returncode == 1:
        return "unmerged"
    merged.check_returncode()
    status = git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none")
    if status:
        return "untracked" if status.startswith(b"?? ") else "dirty"
    if not ignored_safe(path):
        return "ignored"
    return None


def remove(repo, path, fields):
    branch = fields.get("branch", "detached")
    if "branch" not in fields and "detached" not in fields:
        raise ValueError("unknown branch")
    if git(path, "rev-parse", "HEAD").strip().decode() != fields["HEAD"]:
        raise ValueError("HEAD changed")
    if os.path.lexists(path / ".preserve"):
        raise ValueError("preserve marker appeared")
    record = {"repo": str(repo), "path": str(path), "sha": fields["HEAD"], "branch": branch}
    with restore.open("a", encoding="utf-8") as log:
        log.write(json.dumps(record) + "\n")
        log.flush()
        os.fsync(log.fileno())
    git(repo, "worktree", "remove", str(path))


def failure(path, exc):
    global failures
    failures += 1
    print(f"[idle] preserved path={path!s} reason=unverified detail={exc}")


def main():
    global eligible, removed
    days = int(env.get("AADS_IDLE_MIN_DAYS", "7"))
    if days < 1:
        raise ValueError("invalid minimum age")
    cutoff = time.time() - days * 86400
    candidates = []
    for repo in repos:
        try:
            records = inventory(repo)
            keep = protected_releases(records)
        except errors as exc:
            failure(repo, exc)
            continue
        for path, fields in records:
            try:
                reason = inspect(repo, path, fields, keep, cutoff)
                if reason:
                    print(f"[idle] preserved path={path} reason={reason}")
                else:
                    candidates.append((repo, path, fields))
            except errors as exc:
                failure(path, exc)
    if not candidates:
        return

    # Read static references once, then check live users immediately before each removal.
    references = list(configuration())
    links = link_references(candidates)
    for repo, path, fields in candidates:
        try:
            reason = next((kind for kind, data in references
                           if (referenced(path, data) if kind == "symlink" else mentioned(path, data))), None)
            if not reason and mount_reference(path):
                reason = "mount"
            if not reason:
                reason = process_reference(path)
            if not reason and path in links:
                reason = "symlink"
            if reason:
                print(f"[idle] preserved path={path} reason={reason}")
                continue
            eligible += 1
            if apply:
                remove(repo, path, fields)
                removed += 1
            print(f"[idle] {'removed' if apply else 'candidate'} path={path}")
        except errors as exc:
            failure(path, exc)


try:
    main()
except errors as exc:
    failure("all remaining", exc)
print(f"[idle] eligible={eligible} removed={removed} failures={failures}")
sys.exit(1 if failures else 0)
PY
rc=$?
if (( rc == 124 || rc == 137 )); then
    echo "[idle] reason=timeout rc=$rc"
fi
exit "$rc"
