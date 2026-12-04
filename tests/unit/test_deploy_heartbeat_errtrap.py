"""The heartbeat must never turn a TERM cleanup race into a deploy failure."""

import os
from pathlib import Path
import signal
import subprocess

import pytest


DEPLOY = (Path(__file__).parents[2] / "deploy.sh").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("clear_err", "guard_kill", "expected"),
    [(False, False, 1), (False, True, 0), (True, False, 0), (True, True, 0)],
)
def test_term_cleanup_failure_does_not_trigger_inherited_err(
    clear_err, guard_kill, expected
):
    # Simulate an already-reaped sleep without invoking a process-killing command.
    # The real TERM trap still runs in an errtrace-inheriting background subshell.
    script = f"""
set -Eeuo pipefail
trap 'printf "ERR_TRAP\\n"' ERR
kill() {{ return 1; }}
exec 3<&0
(
    {"trap - ERR" if clear_err else ":"}
    trap 'kill "${{_HB_SLEEP_PID:-0}}" 2>/dev/null {"|| true" if guard_kill else ""}; exit 0' TERM
    printf '%s\\n' "$BASHPID"
    read -r ignored <&3 || true
) &
wait "$!" || true
"""
    process = subprocess.Popen(
        ["bash", "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    child_pid = int(process.stdout.readline().strip())
    os.kill(child_pid, signal.SIGTERM)
    stdout, stderr = process.communicate(timeout=5)
    assert process.returncode == 0, stderr
    assert stdout.count("ERR_TRAP") == expected


def test_heartbeat_subshell_clears_err_and_guards_term_cleanup():
    heartbeat = DEPLOY.split("start_deploy_heartbeat() {", 1)[1].split(
        "deploy_signal_trap() {", 1
    )[0]
    subshell = heartbeat.split("    (\n", 1)[1]
    assert subshell.lstrip().startswith("trap - ERR")
    assert 'trap \'kill "${_HB_SLEEP_PID:-0}" 2>/dev/null || true; exit 0\' TERM' in subshell
