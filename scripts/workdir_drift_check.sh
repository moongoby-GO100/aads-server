#!/usr/bin/env bash
# Inspect configured workdirs on their owning hosts; only local AADS may fast-forward.
set -uo pipefail
SCRIPT_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
export SCRIPT_PATH
python3 - "$@" <<'PY'
import contextlib
import hashlib
import html
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import time


def run(*args, cwd=None, timeout=60, input=None):
    return subprocess.run(args, cwd=cwd, input=input, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=timeout, check=True)


def check(project, workdir):
    result = {"project": project, "workdir": workdir}
    path = Path(workdir)
    if not workdir or os.path.realpath(workdir) == "/" or not (path / ".git").exists():
        return {**result, "status": "invalid_workdir"}
    try:
        def git(*args):
            return run("git", "-C", workdir, *args).stdout
        # A nested .git or worktree is valid only when this path is its root.
        if os.path.realpath(os.fsdecode(git("rev-parse", "--show-toplevel").strip())) != os.path.realpath(workdir):
            return {**result, "status": "invalid_workdir"}
        git("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
        head = git("rev-parse", "HEAD").strip().decode()
        target = git("rev-parse", "refs/remotes/origin/main").strip().decode()
        ahead, behind = map(int, git("rev-list", "--left-right", "--count", f"{head}...{target}").split())
        incoming = set(git("diff", "--no-renames", "--name-only", "-z", f"{head}...{target}").split(b"\0")) - {b""}
        # porcelain -z includes both names for a rename, and expands untracked directories.
        records = git("status", "--porcelain=v1", "-z", "--untracked-files=all").split(b"\0")
        dirty = set()
        i = 0
        while i < len(records) and records[i]:
            record = records[i]
            dirty.add(record[3:])
            if b"R" in record[:2] or b"C" in record[:2]:
                i += 1
                dirty.add(records[i])
            i += 1
        overlap = {p for p in dirty if any(p == q or p.startswith(q + b"/") or q.startswith(p + b"/") for q in incoming)}
        result.update(ahead=ahead, behind=behind, dirty=len(dirty), overlap=len(overlap),
                      overlap_paths=sorted(os.fsdecode(p) for p in overlap))
        if project == "AADS" and ahead == 0 and not overlap and behind:
            # Never move another branch or a detached HEAD, even if it has no divergence.
            branch = git("symbolic-ref", "--quiet", "--short", "HEAD").strip()
            if branch != b"main":
                result.update(status="alert", reason="not_on_main")
            else:
                git("merge", "--ff-only", target)
                result["status"] = "fast_forwarded"
        elif ahead or behind or dirty:
            result["status"] = "alert"
        else:
            result["status"] = "ok"
        return result
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        detail = os.fsdecode(exc.stderr).strip() if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc)
        return {**result, "status": "error", "error": detail}


def summarize(input_path, state_path):
    with open(input_path, encoding="utf-8") as source:
        rows = [json.loads(line) for line in source if line.strip()]
    alerts = [row for row in rows if row.get("status") in ("alert", "error", "invalid_workdir")]
    if not alerts:
        return
    # Hash only the actionable state, independent of project enumeration order.
    alerts.sort(key=lambda row: (row.get("project", ""), row.get("workdir", "")))
    digest = hashlib.sha256(json.dumps(alerts, sort_keys=True, ensure_ascii=True).encode()).hexdigest()
    state = Path(state_path)
    try:
        previous = json.loads(state.read_text())
        age = time.time() - previous["time"]
        if previous["hash"] == digest and 0 <= age < 86400:
            return
    except (OSError, ValueError, KeyError, TypeError):
        pass
    lines = ["Workdir drift alert"]
    for row in alerts:
        paths = ", ".join(row.get("overlap_paths", [])[:5]) or "-"
        lines.append(f"{row.get('project', '?')}: status={row['status']} behind={row.get('behind', '?')} "
                     f"ahead={row.get('ahead', '?')} overlap={row.get('overlap', '?')} paths={paths}")
    # Write atomically so an interrupted check never leaves a partial state file.
    state.parent.mkdir(parents=True, exist_ok=True)
    temporary = state.with_name(state.name + f".{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps({"hash": digest, "time": time.time()}))
        os.replace(temporary, state)
    finally:
        temporary.unlink(missing_ok=True)
    print(html.escape("\n".join(lines)))


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--summarize":
        summarize(sys.argv[2], sys.argv[3])
        return 0
    if len(sys.argv) == 4 and sys.argv[1] == "--worker":
        result = check(sys.argv[2], sys.argv[3])
        print(json.dumps(result, ensure_ascii=True))
        return int(result["status"] == "error")
    if len(sys.argv) != 1:
        print("usage: workdir_drift_check.sh", file=sys.stderr)
        return 2
    root = Path(os.environ["SCRIPT_PATH"]).parent.parent
    with contextlib.redirect_stdout(io.StringIO()):
        projects = runpy.run_path(str(root / "app/core/project_config.py"))["PROJECT_MAP"]
    script = Path(os.environ["SCRIPT_PATH"]).read_bytes()
    failed = False
    for project, config in projects.items():
        workdir, server = config["workdir"], config["server"]
        if os.path.realpath(workdir) == "/":
            result = {"project": project, "workdir": workdir, "status": "invalid_workdir"}
        elif server in ("localhost", "host.docker.internal", "127.0.0.1"):
            result = check(project, workdir)
        else:
            try:
                # All arguments are from the centrally managed project map.
                import shlex
                remote = " ".join(shlex.quote(x) for x in ("timeout", "60", "bash", "-s", "--", "--worker", project, workdir))
                output = run("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-p", str(config.get("port", 22)),
                             "root@" + server, remote, input=script, timeout=70).stdout
                result = json.loads(output)
                if result.get("project") != project or result.get("workdir") != workdir:
                    raise ValueError("remote result does not match project")
            except (subprocess.SubprocessError, OSError, ValueError) as exc:
                detail = os.fsdecode(exc.stderr).strip() if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc)
                result = {"project": project, "workdir": workdir, "status": "error", "error": detail}
        print(json.dumps(result, ensure_ascii=True), flush=True)
        failed |= result["status"] == "error"
    return int(failed)


sys.exit(main())
PY
