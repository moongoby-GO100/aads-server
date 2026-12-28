import os
from pathlib import Path
import re
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = [ROOT / 'scripts' / name for name in ('pipeline-runner.sh', 'pipeline-runner.sh.local')]


def test_scripts_match_and_key_has_no_literal_default():
    assert SCRIPTS[0].read_bytes() == SCRIPTS[1].read_bytes()
    for script in SCRIPTS:
        for number, line in enumerate(script.read_text().splitlines(), 1):
            default = re.search(r'\$\{LITELLM_MASTER_KEY(?::[-=]|[-=])([^}]*)\}', line)
            assignment = re.match(r'\s*(?:export\s+)?LITELLM_MASTER_KEY=(.*)', line)
            if (default and default.group(1)) or (assignment and assignment.group(1) not in (
                '"${LITELLM_MASTER_KEY:-}"', '${LITELLM_MASTER_KEY:-}',
            )):
                pytest.fail(f'{script.name}:{number}')


@pytest.mark.parametrize(
    ('models', 'key', 'container', 'expected_code', 'charges', 'launches', 'other'),
    [
        ('litellm:test other', '', False, 0, 1, 0, 1),
        ('litellm:test', '', False, 1, 0, 0, 0),
        ('litellm:test', 'test-key', False, 0, 1, 1, 0),
        ('litellm:test', '', True, 0, 1, 1, 0),
        ('failed litellm:test', '', False, 1, 1, 0, 1),
    ],
)
def test_actual_loop_and_litellm_branch(tmp_path, models, key, container, expected_code, charges, launches, other):
    source = SCRIPTS[0].read_text()
    loop_start = source.index('    while [[ $attempt -lt $total_attempts ]]; do')
    loop_header = source[loop_start:source.index('        # 시도 시작 직전', loop_start)]
    start = source.index('        elif [[ "$current_model" == litellm:* ]]; then', loop_start)
    end = source.index('        else\n            # AADS-242', start)
    branch = source[start:end].replace('elif [[', 'if [[', 1)
    branch = branch.replace('/root/aads/aads-server/app/data/.litellm_instr_${job_id}.txt', '${ARTIFACT_DIR}/container-instruction')
    branch = branch.replace('/root/aads-litellm-runner-venv/bin/python', '${TEST_DIR}/missing-python')
    harness = r'''set -eu
run() {
    local job_id=job session_id=session project=project parallel_group=group instruction=instruction
    local job_size=S effective_model='' safe_instruction=instruction MAX_RUNTIME=10 workdir="$TEST_DIR"
    local ARTIFACT_DIR="$TEST_DIR" output_file="$TEST_DIR/output" err_file="$TEST_DIR/error"
    local _worker_nice_applied=false
    local -a RUNNER_WORKER_GIT_ENV=() _worker_nice_cmd=() runner_effort_args=()
    local -a MODEL_CYCLE=($TEST_MODELS)
    local total_attempts=${#MODEL_CYCLE[@]} attempt=0 exit_code=0
    printf stale > "$output_file"
    log() { :; }
    record_runner_event() { printf '%s\n' "$2" >> "$TEST_DIR/events"; }
    retry_execution_charge_or_abort() { printf 'charge\n' >> "$TEST_DIR/charges"; }
    runner_prepare_effort() { :; }
    docker() {
        if [[ "$1" == ps ]]; then
            [[ "$TEST_CONTAINER" == true ]] && printf 'aads-server\n'
            return 0
        fi
        printf 'launch\n' >> "$TEST_DIR/launches"
    }
    timeout() { shift; "$@"; }
    python3() { printf 'launch\n' >> "$TEST_DIR/launches"; }
    env() { "$@"; }
''' + loop_header + r'''
        local current_model="${MODEL_CYCLE[$attempt]}"
        effective_model="$current_model"
''' + branch + r'''
            wait "$claude_pid" || exit_code=$?
        else
            retry_execution_charge_or_abort
            printf 'other\n' >> "$TEST_DIR/other"
            printf 'other output' > "$output_file"
            if [[ "$current_model" == failed ]]; then exit_code=1; fi
        fi
        if [[ $exit_code -eq 0 ]]; then break; fi
        attempt=$((attempt + 1))
    done
    printf '%s\n' "$exit_code" > "$TEST_DIR/result"
}
run
'''
    env = os.environ.copy()
    env.pop('LITELLM_MASTER_KEY', None)
    if key:
        env['LITELLM_MASTER_KEY'] = key
    env.update(TEST_DIR=str(tmp_path), TEST_MODELS=models, TEST_CONTAINER=str(container).lower())
    completed = subprocess.run(['bash', '-c', harness], env=env, check=True, timeout=5, capture_output=True, text=True)
    def lines(name):
        path = tmp_path / name
        return path.read_text().splitlines() if path.exists() else []
    assert int(lines('result')[0]) == expected_code, completed.stderr
    assert len(lines('charges')) == charges
    assert len(lines('launches')) == launches
    assert len(lines('other')) == other
    if not key and not container:
        assert lines('events') == ['model_attempt_skipped']
        if expected_code:
            assert lines('error') == ['LITELLM_MASTER_KEY is not configured']
            assert (tmp_path / 'output').read_text() == ''
    else:
        assert lines('events') == []
    if models == 'litellm:test other':
        assert (tmp_path / 'output').read_text() == 'other output'
