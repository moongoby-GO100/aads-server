"""Execution tests use fake commands only; never run a frontend build."""
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time

import pytest
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "build_verify_tests", Path(__file__).with_name("test_runner_build_verify.py"))
_existing = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_existing)
HELPER, ROOT = _existing.HELPER, _existing.ROOT
_fake, _run, rbv = _existing._fake, _existing._run, _existing.rbv


def helper(tmp_path, args, wait=1, timeout=4, frontend=True):
    # Fake npm is a Python script, selected through PATH.
    (tmp_path / "node_modules").mkdir(exist_ok=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    npm = bin_dir / "npm"
    npm.write_text("#!" + sys.executable + "\n" + args)
    npm.chmod(0o755)
    return subprocess.Popen(
        [sys.executable, str(HELPER), "execute", str(tmp_path), ".", "",
         json.dumps(["npm", "run", "build" if frontend else "lint"]),
         str(timeout), str(wait)],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
             "RUNNER_HEAVY_DIR": str(tmp_path / "lane")},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def test_end_line_without_newline(tmp_path):
    p = helper(tmp_path, "print('abc', end='')")
    out = p.communicate(timeout=10)[0]
    assert p.returncode == 0
    assert re.search(r"^build_verify_end .*build_sec=", out, re.M)
    assert "abc\nbuild_verify_end" in out
    assert "build_verify_start kst=" in out
    assert "build_verify_lock_acquired kst=" in out


def test_nonbuild_lane_wait_unchanged(tmp_path, monkeypatch):
    lane = tmp_path / "lane"
    lane.mkdir()
    with (lane / "slot-0").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        monkeypatch.setenv("PIPELINE_SELF_VERIFY_LOCK_WAIT_SEC", "0")
        monkeypatch.setenv("PIPELINE_BUILD_VERIFY_LOCK_WAIT_SEC", "5")
        r = _run(tmp_path, "RUNNER_BUILD_VERIFY: npm run lint", _fake(tmp_path, 0))
    assert r.returncode == 0
    assert "skipped: directory/lock unavailable; AI 검수 진행" in r.stdout
    assert "EVENT:build_verify_unavailable" in r.stderr


def test_frontend_lock_timeout_forces_fail(tmp_path, monkeypatch):
    lane = tmp_path / "lane"
    lane.mkdir()
    with (lane / "frontend-build.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        monkeypatch.setenv("PIPELINE_BUILD_VERIFY_LOCK_WAIT_SEC", "0")
        r = _run(tmp_path, "RUNNER_BUILD_VERIFY: npm run build expect_exit=125",
                 _fake(tmp_path, 0))
    assert r.returncode == 1
    assert "build_verify_lock_timeout" in r.stdout
    assert "verdict=fail" in r.stdout


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_signal_cleans_group_and_releases_locks(tmp_path, sig):
    pidfile = tmp_path / "pids"
    p = helper(tmp_path,
               "import os, subprocess, time\n"
               "child = subprocess.Popen(['sleep', '60'])\n"
               f"open({str(pidfile)!r}, 'w').write(str(os.getpid()) + ' ' + str(child.pid))\n"
               "time.sleep(60)\n", timeout=60)
    deadline = time.monotonic() + 5
    while not pidfile.exists() and time.monotonic() < deadline:
        time.sleep(.02)
    assert pidfile.exists()
    p.send_signal(sig)
    out = p.communicate(timeout=7)[0]
    assert p.returncode == 128 + sig, out
    # Zombies have terminated and cannot execute or hold descriptors.
    for pid in pidfile.read_text().split():
        stat = __import__("pathlib").Path(f"/proc/{pid}/stat")
        assert not stat.exists() or stat.read_text().split()[2] == "Z"
    for name in ("slot-0", "frontend-build.lock"):
        with (tmp_path / "lane" / name).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_timeout_and_cache_preserved(tmp_path):
    cache = tmp_path / ".next/cache"
    cache.mkdir(parents=True)
    marker = cache / "keep"
    marker.write_text("cached")
    p = helper(tmp_path, "import time\ntime.sleep(60)", timeout=1)
    out = p.communicate(timeout=7)[0]
    assert p.returncode == 124, out
    assert marker.read_text() == "cached"


def test_frontend_serialization(tmp_path):
    first = helper(tmp_path, "import time\nprint('ready', flush=True)\ntime.sleep(.4)")
    while "ready" not in first.stdout.readline():
        assert first.poll() is None
    second = helper(tmp_path, "print('second')", wait=5)
    first.communicate(timeout=10)
    out = second.communicate(timeout=10)[0]
    assert first.returncode == second.returncode == 0
    wait = float(re.search(r"build_verify_lock_acquired .*wait_sec=([0-9.]+)", out)[1])
    assert wait >= .2


def test_frontend_detection_and_copies():
    assert rbv.is_frontend_build(["npm", "run", "build"])
    assert rbv.is_frontend_build(["npx", "next", "build"])
    assert not rbv.is_frontend_build(["npm", "run", "lint"])
    def function(path):
        return re.search(r"^pre_review_build_verify\(\) \{\n.*?^\}",
                         path.read_text(), re.M | re.S)[0]
    assert function(ROOT / "scripts/pipeline-runner.sh") == function(ROOT / "scripts/pipeline-runner.sh.local")


@pytest.mark.parametrize("rc", [124, 125])
def test_nonbuild_expected_exit_preserved(tmp_path, rc):
    r = _run(tmp_path, f"RUNNER_BUILD_VERIFY: npm run lint expect_exit={rc}",
             _fake(tmp_path, rc))
    assert r.returncode == 0
    assert "verdict=pass" in r.stdout


def test_frontend_timeout_forces_fail(tmp_path, monkeypatch):
    (tmp_path / "node_modules").mkdir()
    monkeypatch.setenv("PIPELINE_BUILD_VERIFY_TIMEOUT_SEC", "1")
    bin_dir = _fake(tmp_path, 0)
    (bin_dir / "npm").write_text("#!/bin/bash\nexec sleep 60\n")
    r = _run(tmp_path, "RUNNER_BUILD_VERIFY: npm run build expect_exit=124", bin_dir)
    assert r.returncode == 1
    assert "rc=124 expect=124 verdict=fail" in r.stdout


def shared_modules(tmp_path):
    source = tmp_path / "shared"
    (source / ".bin").mkdir(parents=True)
    (source / ".bin" / "next").write_text("next")
    (source / "marker").write_text("unchanged")
    return source


def run_direct(tmp_path, monkeypatch, args=None):
    monkeypatch.setenv("RUNNER_HEAVY_DIR", str(tmp_path / "lane"))
    return rbv.execute(str(tmp_path), ".", "", args or ["npm", "run", "build"])


@pytest.mark.parametrize("source_kind,reason", [("unset", "no_env"), ("missing", "no_dir"), ("empty", "no_next_bin")])
def test_missing_environment_stops_build(tmp_path, monkeypatch, capsys, source_kind, reason):
    monkeypatch.delenv("PIPELINE_BUILD_VERIFY_NODE_MODULES_SRC", raising=False)
    if source_kind != "unset":
        source = tmp_path / "shared"
        if source_kind == "empty":
            source.mkdir()
        monkeypatch.setenv("PIPELINE_BUILD_VERIFY_NODE_MODULES_SRC", str(source))
    monkeypatch.setattr(rbv.subprocess, "Popen", lambda *a, **kw: pytest.fail("build ran"))
    assert run_direct(tmp_path, monkeypatch) == 126
    assert f"build_verify_env_missing reason={reason}" in capsys.readouterr().out


def test_cleanup_exception_removes_link(tmp_path, monkeypatch):
    source = shared_modules(tmp_path)
    monkeypatch.setenv("PIPELINE_BUILD_VERIFY_NODE_MODULES_SRC", str(source))
    fake = _fake(tmp_path, 0)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    monkeypatch.setattr(rbv.os, "killpg", lambda *args: (_ for _ in ()).throw(RuntimeError("cleanup")))
    with pytest.raises(RuntimeError, match="cleanup"):
        run_direct(tmp_path, monkeypatch, ["npx", "tsc", "--version"])
    assert not os.path.lexists(tmp_path / "node_modules")
    assert (source / "marker").read_text() == "unchanged"


def test_broken_link_without_source(tmp_path, monkeypatch, capsys):
    (tmp_path / "node_modules").symlink_to(tmp_path / "missing")
    monkeypatch.delenv("PIPELINE_BUILD_VERIFY_NODE_MODULES_SRC", raising=False)
    monkeypatch.setattr(rbv.subprocess, "Popen", lambda *a, **kw: pytest.fail("build ran"))
    assert run_direct(tmp_path, monkeypatch) == 126
    assert "build_verify_env_missing reason=no_env" in capsys.readouterr().out
    assert not os.path.lexists(tmp_path / "node_modules")


def test_stale_shared_link_replaced_and_removed(tmp_path, monkeypatch):
    source = shared_modules(tmp_path)
    (tmp_path / "node_modules").symlink_to(source)
    monkeypatch.setenv("PIPELINE_BUILD_VERIFY_NODE_MODULES_SRC", str(source))
    fake = _fake(tmp_path, 0)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    assert run_direct(tmp_path, monkeypatch) == 0
    assert not os.path.lexists(tmp_path / "node_modules")
    assert (source / "marker").read_text() == "unchanged"


def test_other_live_link_preserved(tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    link = tmp_path / "node_modules"
    link.symlink_to(other)
    monkeypatch.delenv("PIPELINE_BUILD_VERIFY_NODE_MODULES_SRC", raising=False)
    fake = _fake(tmp_path, 0)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    assert run_direct(tmp_path, monkeypatch) == 0
    assert link.is_symlink() and link.resolve() == other


def test_env_missing_fails_review(tmp_path, monkeypatch):
    monkeypatch.delenv("PIPELINE_BUILD_VERIFY_NODE_MODULES_SRC", raising=False)
    result = _run(tmp_path, "RUNNER_BUILD_VERIFY: npm run build expect_exit=126", _fake(tmp_path, 0))
    assert result.returncode == 1
    assert "EVENT:build_verify_env_missing" in result.stderr
    assert "코드 결함 아님: 러너 빌드 환경 누락" in result.stdout
    assert "verdict=fail" in result.stdout


def test_npx_tsc_offline_and_allowed(tmp_path, monkeypatch):
    (tmp_path / "node_modules").mkdir()
    fake = _fake(tmp_path, 0)
    (fake / "npx").write_text('#!/bin/bash\nprintf "%s %s\\n" "$npm_config_offline" "$npm_config_yes"\n')
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    assert rbv.parse("RUNNER_BUILD_VERIFY: npx tsc --noEmit")[0][0] == "command"
    assert rbv.is_frontend_build(["npx", "tsc"])
    # Assert the subprocess receives the offline settings without using network tools.
    original = rbv.subprocess.Popen
    def checked(*args, **kwargs):
        assert kwargs["env"]["npm_config_offline"] == "true"
        assert kwargs["env"]["npm_config_yes"] == "false"
        return original(*args, **kwargs)
    monkeypatch.setattr(rbv.subprocess, "Popen", checked)
    assert run_direct(tmp_path, monkeypatch, ["npx", "tsc", "--noEmit"]) == 0


def test_signal_during_link_creation_removes_link(tmp_path, monkeypatch):
    source = shared_modules(tmp_path)
    monkeypatch.setenv("PIPELINE_BUILD_VERIFY_NODE_MODULES_SRC", str(source))
    original = rbv.os.symlink
    def interrupted_link(target, link):
        original(target, link)
        raise rbv.BuildSignal(signal.SIGTERM)
    monkeypatch.setattr(rbv.os, "symlink", interrupted_link)
    assert run_direct(tmp_path, monkeypatch) == 128 + signal.SIGTERM
    assert not os.path.lexists(tmp_path / "node_modules")
    assert (source / "marker").read_text() == "unchanged"


def test_self_node_cache_reuse_and_failures(tmp_path, monkeypatch):
    import shutil
    from collections import namedtuple
    project = tmp_path / 'project'
    project.mkdir()
    package = b'{"dependencies":{"example":"1"}}'
    lock = b'{"lockfileVersion":3}'
    (project / 'package.json').write_bytes(package)
    (project / 'package-lock.json').write_bytes(lock)
    monkeypatch.setenv('PIPELINE_SELF_VERIFY_NODE_MODULES_CACHE', str(tmp_path / 'cache'))
    monkeypatch.setenv('RUNNER_HEAVY_DIR', str(tmp_path / 'lane'))
    disk = namedtuple('usage', 'total used free')
    monkeypatch.setattr(rbv.shutil, 'disk_usage', lambda _: disk(40 * 1024**3, 0, 40 * 1024**3))
    def check(args, **kwargs):
        if args[0] == 'node':
            return 'v20.1.0'
        return lock if args[-1].endswith('package-lock.json') else package
    monkeypatch.setattr(rbv.subprocess, 'check_output', check)
    npm = tmp_path / 'npm'
    npm.write_text('#!' + sys.executable + '\nimport os\nos.mkdir("node_modules")\n')
    npm.chmod(0o755)
    monkeypatch.setenv('PATH', f'{tmp_path}:{os.environ["PATH"]}')
    def run(command):
        return rbv.self_node(str(project), str(project), 'base', str(tmp_path / 'reason'), 1,
                             str(tmp_path / 'acquired'), str(tmp_path / 'ready'), 3,
                             command, 0, 0)
    assert run([sys.executable, '-c', 'import os; assert os.path.isdir("node_modules")']) == 0
    assert not os.path.lexists(project / 'node_modules')
    entries = [p for p in (tmp_path / 'cache').iterdir() if not p.name.startswith('.')]
    assert len(entries) == 1 and (entries[0] / 'node_modules').is_dir()
    npm.unlink()
    assert run([sys.executable, '-c', 'raise SystemExit(1)']) == 1
    assert not os.path.lexists(project / 'node_modules')
    assert (entries[0] / 'node_modules').is_dir()
    (project / 'package.json').write_text('{"dependencies":{"example":"2"}}')
    assert run([sys.executable, '-c', 'raise SystemExit(99)']) == 125
    assert '의존성 변경' in (tmp_path / 'reason').read_text()
    assert not os.path.lexists(project / 'node_modules')


def test_self_node_disk_and_install_failure(tmp_path, monkeypatch):
    from collections import namedtuple
    project = tmp_path / 'project'
    project.mkdir()
    (project / 'package.json').write_text('{}')
    (project / 'package-lock.json').write_text('{}')
    monkeypatch.setenv('PIPELINE_SELF_VERIFY_NODE_MODULES_CACHE', str(tmp_path / 'cache'))
    monkeypatch.setattr(rbv.subprocess, 'check_output', lambda args, **kw: 'v20.0.0' if args[0] == 'node' else b'{}')
    usage = namedtuple('usage', 'total used free')
    monkeypatch.setattr(rbv.shutil, 'disk_usage', lambda _: usage(1, 0, 1))
    def run():
        return rbv.self_node(str(project), str(project), 'base', str(tmp_path / 'reason'), 1,
                             str(tmp_path / 'acquired'), str(tmp_path / 'ready'), 1, ['unused'], 0, 0)
    assert run() == 125
    assert '20GB' in (tmp_path / 'reason').read_text()
    monkeypatch.setattr(rbv.shutil, 'disk_usage', lambda _: usage(30 * 1024**3, 0, 30 * 1024**3))
    npm = tmp_path / 'npm'
    npm.write_text('#!' + sys.executable + '\nraise SystemExit(1)\n')
    npm.chmod(0o755)
    monkeypatch.setenv('PATH', f'{tmp_path}:{os.environ["PATH"]}')
    assert run() == 125
    assert 'npm ci 실패' in (tmp_path / 'reason').read_text()
    assert not list((tmp_path / 'cache').glob('.tmp-*'))


def test_self_node_install_timeout_cleans_temporary_directory(tmp_path, monkeypatch):
    from collections import namedtuple
    project = tmp_path / 'project'
    project.mkdir()
    for name in ('package.json', 'package-lock.json'):
        (project / name).write_text('{}')
    monkeypatch.setenv('PIPELINE_SELF_VERIFY_NODE_MODULES_CACHE', str(tmp_path / 'cache'))
    monkeypatch.setattr(rbv.subprocess, 'check_output', lambda args, **kw: 'v20.0.0' if args[0] == 'node' else b'{}')
    usage = namedtuple('usage', 'total used free')
    monkeypatch.setattr(rbv.shutil, 'disk_usage', lambda _: usage(30 * 1024**3, 0, 30 * 1024**3))
    npm = tmp_path / 'npm'
    npm.write_text('#!' + sys.executable + '\nimport time\ntime.sleep(30)\n')
    npm.chmod(0o755)
    monkeypatch.setenv('PATH', f'{tmp_path}:{os.environ["PATH"]}')
    popen = rbv.subprocess.Popen
    def short_timeout(*args, **kwargs):
        proc = popen(*args, **kwargs)
        wait = proc.wait
        proc.wait = lambda timeout=None: wait(timeout=.1 if timeout == 300 else timeout)
        return proc
    monkeypatch.setattr(rbv.subprocess, 'Popen', short_timeout)
    rc = rbv.self_node(str(project), str(project), 'base', str(tmp_path / 'reason'), 1,
                       str(tmp_path / 'acquired'), str(tmp_path / 'ready'), 1, ['unused'], 0, 0)
    assert rc == 125
    assert '시간 초과' in (tmp_path / 'reason').read_text()
    assert not list((tmp_path / 'cache').glob('.tmp-*'))
    assert not os.path.lexists(project / 'node_modules')


def test_self_node_concurrent_install_and_signal_cleanup(tmp_path, monkeypatch):
    import multiprocessing
    from collections import namedtuple
    projects = [tmp_path / 'p1', tmp_path / 'p2']
    for project in projects:
        project.mkdir()
        for name in ('package.json', 'package-lock.json'):
            (project / name).write_text('{}')
    monkeypatch.setenv('PIPELINE_SELF_VERIFY_NODE_MODULES_CACHE', str(tmp_path / 'cache'))
    monkeypatch.setenv('RUNNER_HEAVY_DIR', str(tmp_path / 'lane'))
    monkeypatch.setattr(rbv.subprocess, 'check_output', lambda args, **kw: 'v20.0.0' if args[0] == 'node' else b'{}')
    usage = namedtuple('usage', 'total used free')
    monkeypatch.setattr(rbv.shutil, 'disk_usage', lambda _: usage(30 * 1024**3, 0, 30 * 1024**3))
    npm = tmp_path / 'npm'
    counter = tmp_path / 'installs'
    npm.write_text('#!' + sys.executable + '\nimport os,time\n' +
                   f'open({str(counter)!r}, "a").write("install\\n")\n' +
                   'time.sleep(.3)\nos.mkdir("node_modules")\n')
    npm.chmod(0o755)
    monkeypatch.setenv('PATH', f'{tmp_path}:{os.environ["PATH"]}')
    ctx = multiprocessing.get_context('fork')
    def worker(project, duration):
        rc = rbv.self_node(str(project), str(project), 'base', str(project / 'reason'), 5,
                           str(project / 'acquired'), str(project / 'ready'), 20,
                           [sys.executable, '-c', f'import time; time.sleep({duration})'], 0, 0)
        os._exit(rc)
    processes = [ctx.Process(target=worker, args=(project, .1)) for project in projects]
    for proc in processes:
        proc.start()
    for proc in processes:
        proc.join(10)
        assert proc.exitcode == 0
    assert counter.read_text().splitlines() == ['install']
    assert all(not os.path.lexists(p / 'node_modules') for p in projects)
    proc = ctx.Process(target=worker, args=(projects[0], 15))
    proc.start()
    deadline = time.monotonic() + 5
    while not (projects[0] / 'node_modules').is_symlink() and time.monotonic() < deadline:
        time.sleep(.02)
    assert (projects[0] / 'node_modules').is_symlink()
    proc.terminate()
    proc.join(5)
    assert proc.exitcode == 143
    assert not os.path.lexists(projects[0] / 'node_modules')
    assert len([p for p in (tmp_path / 'cache').iterdir() if not p.name.startswith('.')]) == 1


def test_self_node_pruning_preserves_in_use_cache(tmp_path, monkeypatch):
    import hashlib
    from collections import namedtuple
    project = tmp_path / 'project'
    project.mkdir()
    for name in ('package.json', 'package-lock.json'):
        (project / name).write_text('{}')
    cache = tmp_path / 'cache'
    cache.mkdir()
    active_key = 'a' * 64 + '-20'
    other_key = 'b' * 64 + '-20'
    for index, key in enumerate((active_key, other_key)):
        (cache / key / 'node_modules').mkdir(parents=True)
        os.utime(cache / key, (index + 1, index + 1))
    monkeypatch.setenv('PIPELINE_SELF_VERIFY_NODE_MODULES_CACHE', str(cache))
    monkeypatch.setenv('RUNNER_HEAVY_DIR', str(tmp_path / 'lane'))
    monkeypatch.setattr(rbv.subprocess, 'check_output', lambda args, **kw: 'v20.0.0' if args[0] == 'node' else b'{}')
    usage = namedtuple('usage', 'total used free')
    monkeypatch.setattr(rbv.shutil, 'disk_usage', lambda _: usage(30 * 1024**3, 0, 30 * 1024**3))
    npm = tmp_path / 'npm'
    npm.write_text('#!' + sys.executable + '\nimport os\nos.mkdir("node_modules")\n')
    npm.chmod(0o755)
    monkeypatch.setenv('PATH', f'{tmp_path}:{os.environ["PATH"]}')
    with (cache / ('.' + active_key + '.lock')).open('a') as active:
        fcntl.flock(active, fcntl.LOCK_SH)
        rc = rbv.self_node(str(project), str(project), 'base', str(tmp_path / 'reason'), 1,
                           str(tmp_path / 'acquired'), str(tmp_path / 'ready'), 2,
                           [sys.executable, '-c', 'pass'], 0, 0)
    assert rc == 0
    assert (cache / active_key / 'node_modules').is_dir()
    assert (cache / (hashlib.sha256(b'{}').hexdigest() + '-20') / 'node_modules').is_dir()


def cache_project(tmp_path, monkeypatch):
    from collections import namedtuple
    project = tmp_path / 'project'
    project.mkdir()
    package = '{"dependencies":{"example":"1"}}'
    (project / 'package.json').write_text(package)
    (project / 'package-lock.json').write_text('{"lockfileVersion":3}')
    subprocess.run(['git', 'init', '-q', str(project)], check=True)
    entries = []
    for name in ('package.json', 'package-lock.json'):
        oid = subprocess.check_output(['git', '-C', str(project), 'hash-object', '-w', name], text=True).strip()
        entries.append(f'100644 blob {oid}\t{name}\n')
    tree = subprocess.check_output(['git', '-C', str(project), 'mktree'], input=''.join(entries), text=True).strip()
    env = {**os.environ, 'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.invalid',
           'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.invalid'}
    base = subprocess.check_output(['git', '-C', str(project), 'commit-tree', tree], input='test\n', text=True, env=env).strip()
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    node = bin_dir / 'node'
    node.write_text('#!/bin/sh\necho v20.1.0\n')
    node.chmod(0o755)
    npm = bin_dir / 'npm'
    npm.write_text('#!' + sys.executable + '\nimport fcntl, os, sys\n'
                   'if sys.argv[1] == "ci":\n'
                   '    os.makedirs(os.environ["RUNNER_HEAVY_DIR"], exist_ok=True)\n'
                   '    with open(os.path.join(os.environ["RUNNER_HEAVY_DIR"], "slot-0"), "a") as f:\n'
                   '        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
                   '    open(os.environ["TEST_INSTALLS"], "a").write("ci\\n")\n'
                   '    if os.environ.get("TEST_FAIL_INSTALL"): sys.exit(1)\n'
                   '    os.mkdir("node_modules")\n'
                   'else:\n'
                   '    assert os.path.isdir("node_modules")\n'
                   '    open(os.environ["TEST_BUILDS"], "a").write("build\\n")\n')
    npm.chmod(0o755)
    monkeypatch.setenv('PATH', f'{bin_dir}:{os.environ["PATH"]}')
    monkeypatch.setenv('PIPELINE_SELF_VERIFY_NODE_MODULES_CACHE', str(tmp_path / 'cache'))
    monkeypatch.setenv('RUNNER_HEAVY_DIR', str(tmp_path / 'lane'))
    monkeypatch.setenv('TEST_INSTALLS', str(tmp_path / 'installs'))
    monkeypatch.setenv('TEST_BUILDS', str(tmp_path / 'builds'))
    monkeypatch.delenv('PIPELINE_BUILD_VERIFY_NODE_MODULES_SRC', raising=False)
    usage = namedtuple('usage', 'total used free')
    monkeypatch.setattr(rbv.shutil, 'disk_usage', lambda _: usage(30 * 1024**3, 0, 30 * 1024**3))
    return project, base


def test_execute_cache_reuse_and_slot_free(tmp_path, monkeypatch):
    project, base = cache_project(tmp_path, monkeypatch)
    for _ in range(2):
        assert rbv.execute(str(project), '.', '', ['npm', 'run', 'build'], 5, 2, base) == 0
        assert not os.path.lexists(project / 'node_modules')
    assert (tmp_path / 'installs').read_text().splitlines() == ['ci']
    assert (tmp_path / 'builds').read_text().splitlines() == ['build', 'build']
    assert len([p for p in (tmp_path / 'cache').iterdir() if not p.name.startswith('.')]) == 1


@pytest.mark.parametrize('failure', ['lock', 'dependencies', 'install'])
def test_execute_cache_fail_closed(tmp_path, monkeypatch, capsys, failure):
    project, base = cache_project(tmp_path, monkeypatch)
    if failure == 'lock':
        (project / 'package-lock.json').write_text('{}')
    elif failure == 'dependencies':
        (project / 'package.json').write_text('{"dependencies":{"example":"2"}}')
    else:
        monkeypatch.setenv('TEST_FAIL_INSTALL', '1')
    assert rbv.execute(str(project), '.', '', ['npm', 'run', 'build'], 5, 2, base) == 126
    assert 'build_verify_env_missing reason=cache_unavailable' in capsys.readouterr().out
    assert not (tmp_path / 'builds').exists()
    assert not os.path.lexists(project / 'node_modules')
    assert not list((tmp_path / 'cache').glob('.tmp-*'))


@pytest.mark.parametrize('valid', [True, False])
def test_execute_explicit_source_never_uses_cache(tmp_path, monkeypatch, capsys, valid):
    project, base = cache_project(tmp_path, monkeypatch)
    source = tmp_path / 'source'
    if valid:
        (source / '.bin').mkdir(parents=True)
        (source / '.bin' / 'next').write_text('next')
    monkeypatch.setenv('PIPELINE_BUILD_VERIFY_NODE_MODULES_SRC', str(source))
    assert rbv.execute(str(project), '.', '', ['npm', 'run', 'build'], 5, 2, base) == (0 if valid else 126)
    if not valid:
        assert 'reason=no_dir' in capsys.readouterr().out
    assert not (tmp_path / 'cache').exists()
    assert not os.path.lexists(project / 'node_modules')


def test_execute_missing_base_keeps_no_env(tmp_path, monkeypatch, capsys):
    project, _ = cache_project(tmp_path, monkeypatch)
    assert rbv.execute(str(project), '.', '', ['npm', 'run', 'build'], 5, 2) == 126
    assert 'reason=no_env' in capsys.readouterr().out
    assert not (tmp_path / 'cache').exists()


def test_pre_review_passes_resolved_base(tmp_path):
    src = (ROOT / 'scripts/pipeline-runner.sh').read_text()
    function = re.search(r'^pre_review_build_verify\(\) \{\n.*?^\}', src, re.M | re.S)[0]
    fake_helper = tmp_path / 'helper.py'
    fake_helper.write_text('import json,sys\n'
                           'if sys.argv[1] == "extract": print("command\\t0\\t.\\t-\\t" + json.dumps(["npm", "run", "build"]))\n'
                           'elif sys.argv[1] == "execute": print("base=" + sys.argv[8])\n'
                           'elif sys.argv[1] == "classify": print("pass")\n')
    script = function + '''
resolve_job_base_sha() { printf '%s' expected-base; }
record_runner_event() { :; }
pre_review_build_verify j s "$WT" 'RUNNER_BUILD_VERIFY: npm run build'
printf '%s' "$SELF_VERIFY_PREFIX"
'''
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True,
                            env={**os.environ, 'WT': str(tmp_path), 'RUNNER_BUILD_VERIFY_PY': str(fake_helper)})
    assert result.returncode == 0, result.stderr
    assert 'base=expected-base' in result.stdout


def test_execute_signal_during_install_cleans_process_and_temp(tmp_path, monkeypatch):
    import multiprocessing
    project, base = cache_project(tmp_path, monkeypatch)
    pidfile = tmp_path / 'install-pids'
    npm = tmp_path / 'bin/npm'
    npm.write_text('#!' + sys.executable + '\nimport os, subprocess, time\n'
                   'child = subprocess.Popen(["sleep", "60"])\n'
                   f'open({str(pidfile)!r}, "w").write(str(os.getpid()) + " " + str(child.pid))\n'
                   'time.sleep(60)\n')
    def worker():
        os._exit(rbv.execute(str(project), '.', '', ['npm', 'run', 'build'], 60, 2, base))
    process = multiprocessing.get_context('fork').Process(target=worker)
    process.start()
    deadline = time.monotonic() + 5
    while not pidfile.exists() and time.monotonic() < deadline:
        time.sleep(.02)
    assert pidfile.exists()
    process.terminate()
    process.join(5)
    assert process.exitcode == 128 + signal.SIGTERM
    for pid in pidfile.read_text().split():
        stat = Path(f'/proc/{pid}/stat')
        deadline = time.monotonic() + 2
        while stat.exists() and stat.read_text().split()[2] != 'Z' and time.monotonic() < deadline:
            time.sleep(.02)
        assert not stat.exists() or stat.read_text().split()[2] == 'Z'
    assert not list((tmp_path / 'cache').glob('.tmp-*'))
    assert not os.path.lexists(project / 'node_modules')
    assert not (tmp_path / 'builds').exists()
