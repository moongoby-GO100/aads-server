"""Anthropic 임시 인증이 비는 몇 분 동안의 러너 동작."""
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUNNERS = [ROOT / "scripts/pipeline-runner.sh", ROOT / "scripts/pipeline-runner.sh.local"]
GAP_VARS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL")


@pytest.fixture(params=RUNNERS, ids=["runner", "local"])
def script(request):
    return request.param.read_text()


def section(text, start, end):
    begin = text.index(start)
    return text[begin:text.index(end, begin)]


def helpers(script):
    return section(script, "model_cycle_requires_anthropic_auth() {", "# 슬롯 자격증명 경로를 stdout")


STUBS = r"""
log() { :; }
db_update() { echo terminal:token_missing; }
record_runner_event() { echo "event:$2:${9:-}"; }
post_to_chat() { :; }
slot_credentials_file() { return 1; }
leased_slot_token() {
    [[ -s "$LEASE_FILE" && "$1" == 1 ]] || return 1
    cat "$LEASE_FILE"
}
_cancel_abort_if_terminal() { (( CANCEL_AT > 0 && SLEEPS >= CANCEL_AT )); }
sleep() {
    SLEEPS=$((SLEEPS + 1)); SECONDS=$((SECONDS + $1)); echo "sleep:$1"
    if (( ARRIVE_AT > 0 && SLEEPS == ARRIVE_AT )); then cp "$NEW_AUTH" "$ARRIVE_TO"; fi
}
"""


def run(script, tmp_path, models, *, wait=0, arrive_at=0, arrive_to="lease", cancel_at=0,
        before_claude=False, fixed=""):
    env_file, lease = tmp_path / "runner.env", tmp_path / "lease"
    new_auth = tmp_path / "new"
    new_auth.write_text("fresh" if arrive_to == "lease" else "ANTHROPIC_AUTH_TOKEN=" + "fresh\n")
    guard = section(script, "    local TOKEN_1=", "    local total_attempts=${#MODEL_CYCLE[@]}")
    switch = section(script, '        local slot_cred_file="" leased_token=""', "        # H6: instruction 크기 제한")
    show = ":".join("${%s-unset}" % name for name in GAP_VARS)
    harness = helpers(script).replace("/root/scripts/runner.env", str(env_file)) + STUBS + (
        "run() {\nlocal job_id=j session_id=s job_model=m job_size=S project=AADS parallel_group='' attempt=0\n"
        'local MODEL_CYCLE=("$@")\n' + guard +
        'while (( attempt < ${#MODEL_CYCLE[@]} )); do\n'
        'local current_model="${MODEL_CYCLE[$attempt]}" token_slot=1\n'
        'if [[ "$BEFORE_CLAUDE" == 1 && "$current_model" == claude-* ]]; then cp "$NEW_AUTH" "$ARRIVE_TO"; fi\n'
        + switch +
        '\necho "executed:$current_model:' + show + '"\nattempt=$((attempt + 1))\ndone\n}\nrun "$@"\n'
    )
    env = {
        "PATH": os.environ["PATH"], "AADS_RUNNER_AUTH_WAIT_SEC": str(wait), "SLEEPS": "0",
        "CANCEL_AT": str(cancel_at), "ARRIVE_AT": str(arrive_at), "NEW_AUTH": str(new_auth),
        "ARRIVE_TO": str(lease if arrive_to == "lease" else env_file), "LEASE_FILE": str(lease),
        "BEFORE_CLAUDE": str(int(before_claude)), "ANTHROPIC_AUTH_TOKEN": fixed,
        **{name: "stale" for name in GAP_VARS},
    }
    return subprocess.run(["bash", "-c", harness, "t", *models], capture_output=True, text=True, env=env, timeout=20)


def test_codex_first_mixed_cycle_runs_and_skips_only_claude(script, tmp_path):
    out = run(script, tmp_path, ["codex:gpt-5.5", "claude-x", "litellm:x", "antigravity:x"], wait=30)
    assert out.returncode == 0, out.stderr
    for model in ("codex:gpt-5.5", "litellm:x", "antigravity:x"):
        assert f"executed:{model}:unset:unset:unset" in out.stdout
    assert "executed:claude-x" not in out.stdout
    assert "token_missing" not in out.stdout and "auth_wait" not in out.stdout and "sleep:" not in out.stdout


@pytest.mark.parametrize("arrive_to", ["lease", "env"])
def test_all_claude_cycle_waits_until_auth_arrives(script, tmp_path, arrive_to):
    out = run(script, tmp_path, ["claude-x"], wait=60, arrive_at=2, arrive_to=arrive_to)
    assert out.returncode == 0 and "executed:claude-x:fresh:unset:unset" in out.stdout
    assert out.stdout.count("sleep:15") == 2 and "token_missing" not in out.stdout
    assert out.stdout.count("event:auth_wait_started") == 1
    assert out.stdout.count('event:auth_wait_finished:{"outcome":"available"}') == 1


def test_all_claude_cycle_fails_after_limit(script, tmp_path):
    out = run(script, tmp_path, ["claude-x"], wait=40)
    assert out.returncode == 1 and "terminal:token_missing" in out.stdout
    assert [x for x in out.stdout.splitlines() if x.startswith("sleep:")] == ["sleep:15", "sleep:15", "sleep:10"]
    assert out.stdout.count('event:auth_wait_finished:{"outcome":"timeout"}') == 1


def test_zero_limit_fails_without_waiting(script, tmp_path):
    out = run(script, tmp_path, ["claude-x"], wait=0)
    assert out.returncode == 1 and "terminal:token_missing" in out.stdout
    assert "sleep:" not in out.stdout and "auth_wait" not in out.stdout


def test_cancel_while_waiting_stops_without_token_missing(script, tmp_path):
    out = run(script, tmp_path, ["claude-x"], wait=60, cancel_at=1)
    assert out.returncode == 1 and "token_missing" not in out.stdout and "executed:" not in out.stdout
    assert out.stdout.count('event:auth_wait_finished:{"outcome":"cancelled"}') == 1


@pytest.mark.parametrize("arrive_to", ["lease", "env"])
def test_claude_turn_uses_auth_that_arrived_after_job_start(script, tmp_path, arrive_to):
    out = run(script, tmp_path, ["codex:gpt-5.5", "claude-x"], before_claude=True, arrive_to=arrive_to)
    assert out.returncode == 0 and "executed:claude-x:fresh:unset:unset" in out.stdout


def test_existing_auth_is_used_without_wait_or_reload(script, tmp_path):
    out = run(script, tmp_path, ["claude-x"], wait=60, fixed="original", before_claude=True, arrive_to="env")
    assert out.returncode == 0 and "executed:claude-x:original:unset:unset" in out.stdout
    assert "auth_wait" not in out.stdout


def test_only_verified_prefixes_skip_anthropic_auth(script):
    code = helpers(script) + '\nmodel_requires_anthropic_auth "$1"'
    needs = {m: subprocess.run(["bash", "-c", code, "t", m], timeout=10).returncode == 0
             for m in ("claude-x", "unknown:x", "", "codex:gpt-5.5", "gpt-5.5", "antigravity:x", "litellm:x")}
    assert needs == {"claude-x": True, "unknown:x": True, "": True, "codex:gpt-5.5": False,
                     "gpt-5.5": False, "antigravity:x": False, "litellm:x": False}


def test_runner_shutdown_ends_wait_immediately(script):
    """실제 구조와 같이 부모가 TERM trap 을 두고 작업을 서브셸로 띄운다. 가짜 sleep 을 쓰지 않는다."""
    harness = helpers(script).replace("/root/scripts/runner.env", "/nonexistent") + r"""
log() { :; }; record_runner_event() { :; }; _cancel_abort_if_terminal() { return 1; }
slot_credentials_file() { return 1; }; leased_slot_token() { return 1; }
job() { local TOKEN_1="" TOKEN_2="" job_id=j job_model=m job_size=S project=AADS parallel_group=""; runner_wait_for_anthropic_auth; }
cleanup() { kill "$child"; wait "$child"; echo "child_rc:$?"; exit 0; }
trap cleanup SIGTERM SIGINT
job > /dev/null & child=$!
echo ready; wait "$child"
"""
    proc = subprocess.Popen(["bash", "-c", harness], stdout=subprocess.PIPE, text=True, start_new_session=True,
                            env={"PATH": os.environ["PATH"], "AADS_RUNNER_AUTH_WAIT_SEC": "60"})
    try:
        assert proc.stdout.readline() == "ready\n"
        time.sleep(0.5)
        begin = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        assert proc.stdout.readline() == "child_rc:143\n"
        assert time.monotonic() - begin < 5
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=5)
