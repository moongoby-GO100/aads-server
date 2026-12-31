"""Exercise deploy.sh health retry and candidate warmup without deployment."""

import os
import subprocess
from pathlib import Path

import pytest

DEPLOY = (Path(__file__).resolve().parents[2] / "deploy.sh").read_text()


def run_bash(script, tmp_path, responses):
    env = {**os.environ, "WORK": str(tmp_path), "RESPONSES": responses}
    return subprocess.run(["bash", "-c", script], env=env, text=True, capture_output=True, check=False)


FAKES = r'''
set -e
NEW_PORT=8102
HEALTH_URL=http://localhost:8102/api/v1/health
MONITOR_ELAPSED=300
curl() {
    echo "$*" >> "$WORK/calls"
    local n=0 response
    [[ ! -f "$WORK/count" ]] || read -r n < "$WORK/count"
    n=$((n+1)); echo "$n" > "$WORK/count"
    response=$(echo "$RESPONSES" | cut -d, -f"$n")
    [[ "$response" != timeout ]] || return 28
    [[ "$response" == ok ]]
}
sleep() { echo "$*" >> "$WORK/sleeps"; }
p0p1_monitor_fail() { echo FAIL >> "$WORK/fail"; }
'''


@pytest.mark.parametrize("responses,failures,attempts", [
    ("fail,ok", 0, 2), ("fail,fail,ok", 0, 3), ("fail,fail,fail", 1, 3),
])
def test_monitor_consecutive_health_failures(tmp_path, responses, failures, attempts):
    start = DEPLOY.index('    if ! curl -sf --max-time 5 "$HEALTH_URL"')
    end = DEPLOY.index('    echo "[deploy.sh] Phase 7: monitoring', start)
    result = run_bash(FAKES + DEPLOY[start:end] + '\necho "elapsed=$MONITOR_ELAPSED"', tmp_path, responses)
    assert result.returncode == 0, result.stderr
    if failures:
        assert (tmp_path / "fail").read_text().splitlines() == ["FAIL"]
    else:
        assert not (tmp_path / "fail").exists()
    assert len((tmp_path / "calls").read_text().splitlines()) == attempts
    assert (tmp_path / "sleeps").read_text().splitlines() == ["5"] * (attempts - 1)
    assert f"elapsed={300 + (attempts - 1) * 5}" in result.stdout
    if not failures:
        assert f"{attempts}" in result.stdout


@pytest.mark.parametrize("response", ["ok", "fail", "timeout"])
def test_openapi_warmup_before_cutover_is_nonblocking(tmp_path, response):
    start = DEPLOY.index('        deploy_phase_end "candidate_health" "success"')
    end = DEPLOY.index('        # 전환 전 현재 슬롯', start)
    script = FAKES + '\ndeploy_phase_end() { :; }\nBG_ELAPSED=3\n' + DEPLOY[start:end] + '\necho CUTOVER\n'
    result = run_bash(script, tmp_path, response + ",ok")
    assert result.returncode == 0, result.stderr
    assert "CUTOVER" in result.stdout
    calls = (tmp_path / "calls").read_text().splitlines()
    assert len(calls) == 2
    assert "--max-time 60" in calls[0] and "http://127.0.0.1:8102/openapi.json" in calls[0]
    assert "http://127.0.0.1:8102/api/v1/health" in calls[1]
    assert DEPLOY.index('    bluegreen)\n', DEPLOY.index('    build)\n')) < start < end < DEPLOY.index('acquire_nginx_switch_lock\n', end)
    assert DEPLOY.count('/openapi.json') == 1
    if response != "ok":
        assert "⚠️" in result.stdout


def test_warmup_health_failure_blocks_cutover(tmp_path):
    start = DEPLOY.index('        deploy_phase_end "candidate_health" "success"')
    end = DEPLOY.index('        # 전환 전 현재 슬롯', start)
    script = (FAKES + '\ndeploy_phase_end() { :; }; docker() { :; }; notify() { :; }; '
              'record_deploy() { :; }; BG_ELAPSED=3; NEW_CONTAINER=candidate; MODE=bluegreen\n'
              + DEPLOY[start:end] + '\necho CUTOVER\n')
    result = run_bash(script, tmp_path, "timeout,fail")
    assert result.returncode == 1
    assert "CUTOVER" not in result.stdout
