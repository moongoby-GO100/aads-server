#!/usr/bin/env python3
"""RUNNER_BUILD_VERIFY 줄 파서·판정기 (pipeline-runner.sh 가 호출).

지시서 본문은 데이터다. 셸에 넘기지 않고 argv/env 로만 전달한다.

    RUNNER_BUILD_VERIFY: [NEXT_DIST_DIR=.next.x] <허용 접두 명령> [expect_exit=<정수>]
    RUNNER_BUILD_VERIFY_CWD: <워크트리 하위 상대경로>

CLI:
    extract <worktree>   stdin=지시서 → 줄마다 NUL 없이 TSV: kind, expect, cwd, env, argv(JSON)
    classify <rc> <expect>  → pass | fail | unavailable
"""
import json
import os
import re
import shlex
import sys
import fcntl
import selectors
import signal
import subprocess
import time
import hashlib
import shutil
import tempfile
from datetime import datetime, timezone, timedelta

MAX_COMMANDS = 4
ALLOWED_PREFIXES = (
    ("npm", "run", "build"),
    ("npm", "run", "check:bundle"),
    ("npm", "run", "check:bundle:report"),
    ("npx", "next", "build"),
    ("npx", "tsc"),
    ("npm", "run", "lint"),
)
_UNSAFE = set(";&|><$`\\")
_LINE_RE = re.compile(r"^\s*RUNNER_BUILD_VERIFY:\s*(.+?)\s*$")
_CWD_RE = re.compile(r"^\s*RUNNER_BUILD_VERIFY_CWD:\s*(.+?)\s*$")
_ENV_RE = re.compile(r"^NEXT_DIST_DIR=(\.next[.a-z]*)$")
_EXPECT_RE = re.compile(r"^expect_exit=(-?\d+)$")


def _resolve_cwd(worktree, rel):
    """상대경로 검증. 유효하면 (rel, None), 아니면 (None, 사유)."""
    if rel in (None, "", "."):
        return ".", None
    if os.path.isabs(rel) or ".." in rel.replace("\\", "/").split("/"):
        return None, "bad_cwd"
    root = os.path.realpath(worktree)
    target = os.path.realpath(os.path.join(root, rel))
    if not (target == root or target.startswith(root + os.sep)) or not os.path.isdir(target):
        return None, "bad_cwd"
    return rel, None


def parse(text, worktree="."):
    """[(kind, expect, cwd, env, argv)] 반환. kind: command | skipped_unsafe | skipped_bad_cwd."""
    cwd_rel = None
    for line in text.splitlines():
        m = _CWD_RE.match(line)
        if m:
            cwd_rel = m.group(1)
            break
    cwd, cwd_err = _resolve_cwd(worktree, cwd_rel)
    out, seen, count = [], set(), 0
    for line in text.splitlines():
        m = _LINE_RE.match(line)
        if not m:
            continue
        raw = m.group(1)
        if raw in seen:
            continue
        seen.add(raw)
        if any(c in raw for c in _UNSAFE):
            out.append(("skipped_unsafe", 0, ".", "", [raw]))
            continue
        try:
            args = shlex.split(raw)
        except ValueError:
            out.append(("skipped_unsafe", 0, ".", "", [raw]))
            continue
        env = ""
        if args and args[0].startswith("NEXT_DIST_DIR="):
            em = _ENV_RE.match(args[0])
            if not em:
                out.append(("skipped_unsafe", 0, ".", "", [raw]))
                continue
            env = args[0]
            args = args[1:]
        expect = 0
        if args:
            xm = _EXPECT_RE.match(args[-1])
            if xm:
                expect = int(xm.group(1))
                args = args[:-1]
        if not args or not any(tuple(args[: len(p)]) == p for p in ALLOWED_PREFIXES):
            out.append(("skipped_unsafe", 0, ".", "", [raw]))
            continue
        if cwd_err:
            out.append(("skipped_bad_cwd", expect, cwd_rel or ".", env, args))
            continue
        if count >= MAX_COMMANDS:
            continue
        count += 1
        out.append(("command", expect, cwd, env, args))
    return out


def classify(rc, expect=0):
    if rc == 127:
        return "unavailable"
    return "pass" if rc == expect else "fail"



def is_frontend_build(args):
    return (tuple(args[:3]) in (("npm", "run", "build"), ("npx", "next", "build"))
            or tuple(args[:2]) == ("npx", "tsc"))


class BuildSignal(Exception):
    def __init__(self, signum):
        self.signum = signum


def unlink_owned_link(linked, source):
    if linked and os.path.islink(linked) and os.readlink(linked) == source:
        os.unlink(linked)


class NodeModulesCache:
    """Own a cache lease and the link created for one invocation."""
    def __init__(self):
        self.linked = self.source = self.lease = None

    def prepare(self, cwd, worktree, base, run):
        modules = os.path.join(cwd, "node_modules")
        rel = os.path.relpath(cwd, worktree)
        if rel == ".." or rel.startswith("../") or not base:
            raise ValueError("기준 커밋 없음")
        def original(name):
            path = name if rel == "." else rel + "/" + name
            return subprocess.check_output(["git", "-C", worktree, "show", base + ":" + path], stderr=subprocess.DEVNULL)
        with open(os.path.join(cwd, "package-lock.json"), "rb") as f:
            lock_data = f.read()
        if lock_data != original("package-lock.json"):
            raise ValueError("package-lock.json 변경됨")
        with open(os.path.join(cwd, "package.json"), "rb") as f:
            current = json.load(f)
        previous = json.loads(original("package.json"))
        fields = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies", "bundledDependencies", "bundleDependencies")
        if any(current.get(k) != previous.get(k) for k in fields):
            raise ValueError("package.json 의존성 변경됨")
        version = subprocess.check_output(["node", "--version"], text=True, timeout=10).strip()
        match = re.fullmatch(r"v?(\d+)\.\d+\.\d+(?:[-+].*)?", version)
        if not match:
            raise ValueError("Node 버전 확인 실패")
        key = hashlib.sha256(lock_data).hexdigest() + "-" + match.group(1)
        cache = os.environ.get("PIPELINE_SELF_VERIFY_NODE_MODULES_CACHE", "/root/.cache/aads-runner-node-modules")
        os.makedirs(cache, exist_ok=True)
        with open(os.path.join(cache, ".lock"), "a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            entry = os.path.join(cache, key)
            self.lease = open(os.path.join(cache, "." + key + ".lock"), "a")
            if not os.path.isdir(os.path.join(entry, "node_modules")):
                fcntl.flock(self.lease, fcntl.LOCK_EX)
                if shutil.disk_usage(cache).free < 20 * 1024**3:
                    raise ValueError("디스크 여유 20GB 미만")
                temp = tempfile.mkdtemp(prefix=".tmp-", dir=cache)
                try:
                    for name in ("package.json", "package-lock.json"):
                        shutil.copyfile(os.path.join(cwd, name), os.path.join(temp, name))
                    try:
                        code = run(["npm", "ci", "--prefer-offline", "--no-audit", "--no-fund", "--ignore-scripts"], 300, cwd=temp, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except subprocess.TimeoutExpired:
                        raise ValueError("npm ci 시간 초과")
                    if code or not os.path.isdir(os.path.join(temp, "node_modules")):
                        raise ValueError("npm ci 실패")
                    if os.path.exists(entry):
                        shutil.rmtree(entry)
                    os.rename(temp, entry)
                finally:
                    if os.path.exists(temp):
                        shutil.rmtree(temp)
            os.utime(entry, None)
            fcntl.flock(self.lease, fcntl.LOCK_SH)
            self.source = os.path.join(entry, "node_modules")
            self.linked = modules
            os.symlink(self.source, modules)
            entries = sorted((os.path.join(cache, n) for n in os.listdir(cache)
                              if re.fullmatch(r"[0-9a-f]{64}-[0-9]+", n) and os.path.isdir(os.path.join(cache, n))),
                             key=os.path.getmtime, reverse=True)
            for old in entries[2:]:
                with open(os.path.join(cache, "." + os.path.basename(old) + ".lock"), "a") as other:
                    try:
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    shutil.rmtree(old)

    def close(self):
        try:
            unlink_owned_link(self.linked, self.source)
        finally:
            if self.lease:
                self.lease.close()


def self_node(cwd, worktree, base, reason_file, lock_wait, acquired, dir_ready, secs, args, is_tsc, has_project):
    """Prepare a shared cache outside the heavy lane and retain a shared lease while used."""
    cache = NodeModulesCache()
    proc = None
    handlers = {}
    def interrupted(signum, frame):
        raise BuildSignal(signum)
    def run(command, timeout, **kwargs):
        nonlocal proc
        proc = subprocess.Popen(command, start_new_session=True, **kwargs)
        try:
            return proc.wait(timeout=timeout)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            proc = None
    try:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            handlers[sig] = signal.signal(sig, interrupted)
        if not os.path.isdir(cwd):
            return 125
        open(dir_ready, "w").close()
        modules = os.path.join(cwd, "node_modules")
        if (not os.path.lexists(modules) and
                all(os.path.isfile(os.path.join(cwd, f)) for f in ("package.json", "package-lock.json"))):
            try:
                cache.prepare(cwd, worktree, base, run)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                with open(reason_file, "w") as f:
                    f.write(str(exc) or type(exc).__name__)
                return 125
        lane = os.environ.get("RUNNER_HEAVY_DIR", "/run/aads-runner-heavy")
        os.makedirs(lane, exist_ok=True)
        with open(os.path.join(lane, "slot-0"), "a") as slot:
            deadline = time.monotonic() + lock_wait
            while True:
                try:
                    fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        return 125
                    time.sleep(0.05)
            open(acquired, "w").close()
            binary = os.path.join(cwd, "node_modules/.bin/tsc")
            if is_tsc and (args[0] == "npx" or not has_project):
                if not os.access(binary, os.X_OK):
                    print("TypeScript compiler unavailable")
                    return 127
                args = [binary] + args[2 if args[0] == "npx" else 1:]
            try:
                return run(args, secs, cwd=cwd, stdin=subprocess.DEVNULL,
                           env=dict(os.environ, AADS_HEAVY_HELD="slot-0"))
            except subprocess.TimeoutExpired:
                return 124
    except BuildSignal as exc:
        return 128 + exc.signum
    except FileNotFoundError:
        return 127
    finally:
        for sig in handlers:
            signal.signal(sig, signal.SIG_IGN)
        try:
            cache.close()
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)


def execute(worktree, rel, envs, args, timeout_sec=2400, lock_wait=180, base=""):
    """Host build lock, then heavy slot; one deadline for both lock waits."""
    frontend = is_frontend_build(args)
    parent_pid = os.getppid()
    started = time.monotonic()
    build_started = None
    proc = None
    locks = []
    handlers = {}
    newline = True
    linked = None
    source = None
    cache = NodeModulesCache()

    def run_install(command, timeout, **kwargs):
        nonlocal proc
        proc = subprocess.Popen(command, start_new_session=True, **kwargs)
        try:
            return proc.wait(timeout=timeout)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            proc = None

    def stage(name, **fields):
        nonlocal newline
        if not newline:
            sys.stdout.write("\n")
        stamp = datetime.now(timezone(timedelta(hours=9))).isoformat()
        print(name, "kst=" + stamp,
              " ".join(f"{key}={value}" for key, value in fields.items()), flush=True)
        newline = True

    def interrupted(signum, frame):
        raise BuildSignal(signum)

    def cleanup():
        if proc is None:
            return
        # The leader can exit while descendants still own the output pipe.
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        time.sleep(2)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()

    rc = 125
    try:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            handlers[sig] = signal.signal(sig, interrupted)
        stage("build_verify_start")
        cwd = os.path.join(worktree, rel)
        if not os.path.isdir(cwd):
            stage("build_verify_lane_unavailable", reason="directory")
            return 125
        modules = os.path.join(cwd, "node_modules")
        raw_source = os.environ.get("PIPELINE_BUILD_VERIFY_NODE_MODULES_SRC", "")
        if frontend and not raw_source:
            if os.path.islink(modules) and not os.path.exists(modules):
                os.unlink(modules)
            if (not os.path.lexists(modules) and base and
                    all(os.path.isfile(os.path.join(cwd, f)) for f in ("package.json", "package-lock.json"))):
                try:
                    cache.prepare(cwd, worktree, base, run_install)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    reason = str(exc).replace("\n", " ") or type(exc).__name__
                    print(f"build_verify_env_missing reason=cache_unavailable detail={reason}", flush=True)
                    rc = 126
                    return rc
        lane = os.environ.get("RUNNER_HEAVY_DIR", "/run/aads-runner-heavy")
        os.makedirs(lane, exist_ok=True)
        paths = ([os.path.join(lane, "frontend-build.lock")] if frontend else [])
        paths.append(os.path.join(lane, "slot-0"))
        deadline = time.monotonic() + lock_wait
        for path in paths:
            lock = open(path, "a")
            locks.append(lock)
            while True:
                if os.getppid() != parent_pid:
                    raise BuildSignal(signal.SIGTERM)
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        stage("build_verify_lock_timeout" if frontend else
                              "build_verify_lane_unavailable",
                              wait_sec=f"{time.monotonic() - started:.3f}")
                        return 125
                    time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        build_started = time.monotonic()
        stage("build_verify_lock_acquired", wait_sec=f"{build_started - started:.3f}")
        if frontend:
            modules = os.path.join(cwd, "node_modules")
            raw_source = os.environ.get("PIPELINE_BUILD_VERIFY_NODE_MODULES_SRC", "")
            source = os.path.abspath(raw_source) if raw_source else None
            if os.path.islink(modules) and (not os.path.exists(modules) or
                    (source and os.path.abspath(os.path.join(cwd, os.readlink(modules))) == source)):
                os.unlink(modules)
            if not os.path.lexists(modules):
                reason = ("no_env" if not source else
                          "no_dir" if not os.path.isdir(source) else
                          "no_next_bin" if not os.path.isfile(os.path.join(source, ".bin", "next")) else None)
                if reason:
                    print(f"build_verify_env_missing reason={reason}", flush=True)
                    rc = 126
                    return rc
                linked = modules
                os.symlink(source, modules)
        env = dict(os.environ, AADS_HEAVY_HELD="slot-0")
        if args[0] == "npx":
            env.update(npm_config_offline="true", npm_config_yes="false")
        if envs:
            key, value = envs.split("=", 1)
            env[key] = value
        proc = subprocess.Popen(args, cwd=cwd, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while selector.get_map():
                if os.getppid() != parent_pid:
                    raise BuildSignal(signal.SIGTERM)
                if time.monotonic() - build_started >= timeout_sec:
                    rc = 124
                    break
                for key, _ in selector.select(0.05):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                    else:
                        sys.stdout.flush()
                        sys.stdout.buffer.write(chunk)
                        sys.stdout.buffer.flush()
                        newline = chunk.endswith(b"\n")
            else:
                remaining = timeout_sec - (time.monotonic() - build_started)
                try:
                    rc = proc.wait(timeout=max(0, remaining))
                except subprocess.TimeoutExpired:
                    rc = 124
    except BuildSignal as exc:
        rc = 128 + exc.signum
    except FileNotFoundError:
        rc = 127
    except OSError as exc:
        stage("build_verify_lane_unavailable", reason=type(exc).__name__)
        rc = 125
    finally:
        # Do not let a repeated termination signal interrupt group cleanup.
        for sig in handlers:
            signal.signal(sig, signal.SIG_IGN)
        try:
            try:
                cleanup()
            finally:
                try:
                    unlink_owned_link(linked, source)
                finally:
                    cache.close()
            if proc is not None and proc.stdout is not None:
                proc.stdout.close()
            stage("build_verify_end", rc=rc,
                  wait_sec=f"{(build_started or time.monotonic()) - started:.3f}",
                  build_sec=f"{time.monotonic() - build_started:.3f}" if build_started else "0.000")
        finally:
            for lock in reversed(locks):
                lock.close()
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
    return rc


def main(argv):
    if len(argv) == 12 and argv[1] == "self-node":
        return self_node(argv[2], argv[3], argv[4], argv[5], int(argv[6]), argv[7], argv[8], int(argv[9]), json.loads(argv[10]), *map(int, argv[11].split(",")))
    if len(argv) == 3 and argv[1] == "is_frontend_build":
        return 0 if is_frontend_build(json.loads(argv[2])) else 1
    if len(argv) in (8, 9) and argv[1] == "execute":
        return execute(argv[2], argv[3], argv[4], json.loads(argv[5]),
                       int(argv[6]), int(argv[7]), argv[8] if len(argv) == 9 else "")
    if len(argv) >= 3 and argv[1] == "extract":
        for kind, expect, cwd, env, args in parse(sys.stdin.read(), argv[2]):
            print("\t".join([kind, str(expect), cwd.replace("\t", " "), env or "-",
                             json.dumps(args, ensure_ascii=False)]))
        return 0
    if len(argv) == 4 and argv[1] == "classify":
        print(classify(int(argv[2]), int(argv[3])), end="")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
