import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("slot_metrics_helper", ROOT / "scripts/claude_slot_credential.py")
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


def records(lock):
    return [json.loads(line) for line in Path(str(lock) + ".metrics.jsonl").read_text().splitlines()]


def test_acquired_released_and_timeout(tmp_path):
    lock = tmp_path / "credential.lock"
    with helper.exclusive_lock(str(lock), 0, "2", "prepare") as taken:
        assert taken
        with helper.exclusive_lock(str(lock), 0, "2", "watch") as second:
            assert not second
    acquired, timeout, released = records(lock)
    assert [r["event"] for r in (acquired, timeout, released)] == ["acquired", "timeout", "released"]
    assert acquired["hold_id"] == released["hold_id"] and acquired["hold_id"]
    assert acquired["hold_ms"] is None
    assert timeout["taken"] is False and timeout["hold_id"] is None
    for record in (acquired, timeout, released):
        assert type(record["wait_ms"]) is int
        assert record["hold_ms"] is None or type(record["hold_ms"]) is int
        assert record["timestamp"].endswith("+09:00")
    assert acquired["slot"] == "2" and acquired["command"] == "prepare"
    assert Path(str(lock) + ".metrics.jsonl").stat().st_mode & 0o777 == 0o600


def test_long_hold_warns_on_exception(tmp_path, monkeypatch, capsys):
    ticks = iter([10, 10, 310.001])
    monkeypatch.setattr(helper.time, "monotonic", lambda: next(ticks))
    lock = tmp_path / "lock"
    with pytest.raises(ValueError):
        with helper.exclusive_lock(str(lock), 0, "1", "watch"):
            raise ValueError("original")
    assert records(lock)[1]["over_limit"] is True
    assert len(capsys.readouterr().err.splitlines()) == 1


def test_forced_exit_leaves_acquired_and_releases_lock(tmp_path):
    lock = tmp_path / "lock"
    code = """import importlib.util, sys, time
spec = importlib.util.spec_from_file_location('helper', sys.argv[1])
h = importlib.util.module_from_spec(spec); spec.loader.exec_module(h)
with h.exclusive_lock(sys.argv[2], 0, '1', 'prepare'):
 print('ready', flush=True)
 time.sleep(60)
"""
    child = subprocess.Popen([sys.executable, "-c", code, str(ROOT / "scripts/claude_slot_credential.py"), str(lock)], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "ready"
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=5)
        assert [r["event"] for r in records(lock)] == ["acquired"]
        with open(lock) as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        if child.poll() is None:
            os.kill(child.pid, signal.SIGKILL)
            child.wait(timeout=5)
        child.stdout.close()


@pytest.mark.parametrize("failure", ["symlink", "unavailable"])
def test_metric_failure_does_not_change_lock_result(tmp_path, monkeypatch, failure):
    lock = tmp_path / "lock"
    if failure == "symlink":
        Path(str(lock) + ".metrics.jsonl").symlink_to(tmp_path / "target")
    else:
        real_open = helper.os.open
        def fail_metric(path, *args, **kwargs):
            if ".metrics.jsonl" in str(path):
                raise PermissionError("unwritable")
            return real_open(path, *args, **kwargs)
        monkeypatch.setattr(helper.os, "open", fail_metric)
    with helper.exclusive_lock(str(lock), 0) as taken:
        assert taken
        with helper.exclusive_lock(str(lock), 0) as second:
            assert not second
    with open(lock) as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert not (tmp_path / "target").exists()


def test_metrics_survive_state_cleanup_and_rotate(tmp_path):
    lock = tmp_path / "credentials" / "lock"
    state_dir = tmp_path / "temporary-state"
    state_dir.mkdir()
    (state_dir / "state.json").write_text("{}")
    with helper.exclusive_lock(str(lock), 0, "account-secret", "prepare"):
        pass
    shutil.rmtree(state_dir)
    assert records(lock)[0]["slot"] == "unknown"
    path = Path(str(lock) + ".metrics.jsonl")
    path.write_bytes(b"x" * (1024 * 1024))
    os.chmod(path, 0o644)
    helper._rotate_lock_metrics(str(lock))
    assert Path(str(path) + ".1").stat().st_mode & 0o777 == 0o600
    with helper.exclusive_lock(str(lock), 0, "1", "watch"):
        pass
    assert len(records(lock)) == 2
    assert path.stat().st_mode & 0o777 == 0o600


def test_busy_rotation_guard_does_not_drop_records(tmp_path):
    lock = tmp_path / "lock"
    guard = Path(str(lock) + ".metrics.jsonl.lock")
    with guard.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with helper.exclusive_lock(str(lock), 0, "1", "prepare") as taken:
            assert taken
    assert [r["event"] for r in records(lock)] == ["acquired", "released"]


def test_wait_defaults_remain_unchanged():
    parser = helper.build_parser()
    common = ["--cred", "c", "--lock", "l", "--state", "s"]
    assert parser.parse_args(["prepare", *common, "--snapshot", "x"]).lock_wait == 25
    assert parser.parse_args(["watch", *common, "--push-path", "x"]).lock_wait == 3
    for wrapper in ("claude-docker-wrapper.sh", "claude-slot-credentials-wrapper.sh"):
        assert 'REFRESH_LOCK_WAIT_SEC="${CLAUDE_SLOT_REFRESH_LOCK_WAIT_SEC:-30}"' in (ROOT / "scripts" / wrapper).read_text()
