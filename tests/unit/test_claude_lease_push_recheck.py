"""Exercise the service wrapper without real credentials or remote services."""
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
WRAPPER = ROOT / "scripts/claude_lease_push_service.sh"
SECRET = "fake-credential-never-log-this"


@pytest.fixture
def rig(tmp_path):
    cred = tmp_path / "slots/slot1/.claude/.credentials.json"
    cred.parent.mkdir(parents=True)
    cred.write_text(SECRET)
    stub = tmp_path / "push.py"
    stub.write_text('''#!/usr/bin/env python3
import os
from pathlib import Path
import sys

name = Path(sys.argv[0]).name
log = Path(os.environ["CALL_LOG"])
with log.open("a") as handle:
    handle.write(name + "\\n")
count = log.read_text().splitlines().count(name)
cred = Path(os.environ["CRED"])
if os.environ.get("CHANGE_IN") == name and (count == 1 or os.environ.get("ALWAYS")):
    mode = os.environ.get("CHANGE_MODE", "write")
    if mode == "rename":
        replacement = cred.with_name("replacement")
        replacement.write_text("fake-credential-never-log-this")
        replacement.replace(cred)
    else:
        cred.write_text("fake-credential-never-log-this" + "x" * count)
sys.exit(int(os.environ.get(name.upper() + "_RC", "0")))
''')
    stub.chmod(0o755)
    first, second = tmp_path / "first", tmp_path / "second"
    first.symlink_to(stub)
    second.symlink_to(stub)
    env = os.environ.copy()
    env.update(CLAUDE_RELAY_SLOT_HOME_ROOT=str(tmp_path / "slots"),
               CLAUDE_LEASE_SLOTS="1 2", CLAUDE_LEASE_PUSH_SCRIPT=str(first),
               SLOT_LEASE_PUSH_SCRIPT=str(second), CRED=str(cred),
               CALL_LOG=str(tmp_path / "calls"))

    def run(**options):
        result = subprocess.run([str(WRAPPER)], env={**env, **options},
                                capture_output=True, text=True, check=False)
        calls = Path(env["CALL_LOG"]).read_text().splitlines()
        assert SECRET not in result.stdout + result.stderr
        return result, calls

    return cred, env, run


def test_unchanged_runs_once(rig):
    _, _, run = rig
    result, calls = run()
    assert result.returncode == 0
    assert calls == ["first", "second"]


@pytest.mark.parametrize("stage", ["first", "second"])
def test_change_during_either_push_repeats(rig, stage):
    _, _, run = rig
    result, calls = run(CHANGE_IN=stage)
    assert result.returncode == 0
    assert calls == ["first", "second"] * 2


def test_rename_detected(rig):
    _, _, run = rig
    _, calls = run(CHANGE_IN="first", CHANGE_MODE="rename")
    assert calls == ["first", "second"] * 2


def test_missing_file_created(rig):
    cred, _, run = rig
    cred.unlink()
    _, calls = run(CHANGE_IN="second")
    assert calls == ["first", "second"] * 2


def test_three_run_limit(rig):
    _, _, run = rig
    result, calls = run(CHANGE_IN="first", ALWAYS="1")
    assert calls == ["first", "second"] * 3
    assert "next timer will send" in result.stderr


def test_elapsed_time_limit(rig, tmp_path):
    _, env, run = rig
    clock_dir = tmp_path / "bin"
    clock_dir.mkdir()
    clock = clock_dir / "date"
    clock.write_text('#!/bin/bash\nif [[ ! -e "$CLOCK_MARK" ]]; then touch "$CLOCK_MARK"; echo 100; else echo 190; fi\n')
    clock.chmod(0o755)
    env.update(PATH=f'{clock_dir}:{env["PATH"]}', CLOCK_MARK=str(tmp_path / "clock"))
    result, calls = run(CHANGE_IN="first")
    assert calls == ["first", "second"]
    assert "next timer will send" in result.stderr


def test_first_failure_does_not_prevent_second(rig):
    _, _, run = rig
    result, calls = run(FIRST_RC="7")
    assert calls == ["first", "second"]
    assert result.returncode == 0
    assert "first push failed: rc=7" in result.stderr


def test_last_second_failure_is_returned(rig):
    _, _, run = rig
    result, calls = run(SECOND_RC="9", CHANGE_IN="first")
    assert calls == ["first", "second"] * 2
    assert result.returncode == 9


def test_service_has_single_wrapper_entrypoint():
    lines = (ROOT / "scripts/aads-claude-lease-push.service").read_text().splitlines()
    assert [line for line in lines if line.startswith("ExecStart=")] == [
        "ExecStart=/root/aads/aads-server/scripts/claude_lease_push_service.sh"
    ]
