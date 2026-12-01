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
    monkeypatch.setenv("PIPELINE_BUILD_VERIFY_TIMEOUT_SEC", "1")
    bin_dir = _fake(tmp_path, 0)
    (bin_dir / "npm").write_text("#!/bin/bash\nexec sleep 60\n")
    r = _run(tmp_path, "RUNNER_BUILD_VERIFY: npm run build expect_exit=124", bin_dir)
    assert r.returncode == 1
    assert "rc=124 expect=124 verdict=fail" in r.stdout
