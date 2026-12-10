"""Execute shutdown and recovery functions against a stateful DB double."""
import os
import re
import subprocess
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parents[2] / 'scripts/pipeline-runner.sh').read_text()


def function(name):
    return re.search(rf'^{name}\(\) \{{.*?^\}}\n', SCRIPT, re.M | re.S).group()


def run(tmp_path, scenario):
    state = tmp_path / 'state'
    state.write_text('running A 123 0')
    shell = r'''
set -u
RUNNER_HOST_NAME=A RUNNER_HOSTNAME=machine SHUTDOWN_REQUEUE_MARK=MARK SHUTDOWN_REQUEUE_MAX=2
DEPLOY_LOCK_WAIT_PHASE=deploy_lock_wait _CKPT_LAST_ID=""
sql_escape() { printf "'%s'" "$1"; }
log() { echo "LOG $*"; }
post_to_chat() { echo CHAT; }
_notify_ai() { echo NOTIFY; }
record_runner_event() { echo "EVENT $2"; }
promote_next_queued() { :; }
_reap_job_test_containers() { echo REAP; }
_shutdown_save_checkpoint() { echo CHECKPOINT; }
runner_worker_dead() { [[ "$1" != 456 ]]; }
db_update() { :; }
db_exec() {
    local sql="$1" status host pid marks
    read -r status host pid marks < "$STATE"
    if [[ "$sql" == SELECT* && "$sql" == *"length(COALESCE"* ]]; then
        [[ "${FAIL_SELECT:-0}" == 1 ]] && return 1
        if [[ "$sql" == *"runner_host IS NULL"* && "$host" != "$RUNNER_HOST_NAME" ]]; then return 0; fi
        echo "$marks"
    elif [[ "$sql" == SELECT* ]]; then
        if [[ "$sql" == *"runner_host='$host'"* && "$status" =~ ^(running|claimed)$ && "$pid" != NULL ]]; then
            printf 'job\036%s\036%s\036project\036session\036%s\036false\n' "$pid" "$host" "$status"
        fi
    elif [[ "$sql" == UPDATE* ]]; then
        if [[ "$sql" == *"runner_host IS NULL"* && "$host" != "$RUNNER_HOST_NAME" ]]; then return 0; fi
        if [[ "$sql" == *"runner_host="* && "$sql" != *"runner_host='$host'"* && "$sql" != *"runner_host IS NULL"* ]]; then return 0; fi
        [[ "$status" =~ ^(running|claimed)$ ]] || return 0
        if [[ "$sql" == *"RETURNING status"* ]]; then
            if (( marks >= 2 )); then status=error; else status=queued; fi
        elif [[ "$sql" == *"status='error'"* ]]; then status=error; else status=queued; fi
        [[ "$sql" == *"runner_pid=NULL"* ]] && pid=NULL
        echo "$status $host $pid $marks" > "$STATE"
        if [[ "$sql" == *"RETURNING status"* ]]; then echo "$status"; else echo job; fi
    fi
}
''' + '\n'.join(function(n) for n in ('runner_own_jobs_sql', '_shutdown_finalize_job', 'runner_recover_dead_workers')) + '\n' + scenario + '\ncat "$STATE"\n'
    result = subprocess.run(['bash', '-c', shell], env={**os.environ, 'STATE': str(state)}, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_owned_requeue(tmp_path):
    out = run(tmp_path, '_shutdown_finalize_job job session')
    assert 'queued A NULL 0' in out
    assert out.count('EVENT job_requeued') == out.count('CHAT') == 1
    assert out.count('NOTIFY') == 0
    assert out.count('REAP') == 1


def test_transferred_job_untouched(tmp_path):
    out = run(tmp_path, "echo 'claimed B 123 0' > \"$STATE\"; _shutdown_finalize_job job session")
    assert 'claimed B 123 0' in out
    assert all(x not in out for x in ('CHECKPOINT', 'EVENT', 'CHAT', 'NOTIFY'))


def test_transfer_sequence(tmp_path):
    out = run(tmp_path, '''_shutdown_finalize_job job session
read -r status host pid marks < "$STATE"
echo "claimed B $pid $marks" > "$STATE"
_shutdown_finalize_job job session
RUNNER_HOST_NAME=B
runner_recover_dead_workers '' ''')
    assert 'claimed B NULL 0' in out
    assert out.count('EVENT job_requeued') == 1
    assert 'error B' not in out


def test_recovery_uses_configured_host_and_preserves_live_pid(tmp_path):
    out = run(tmp_path, '''runner_recover_dead_workers ''
echo 'running A 456 0' > "$STATE"
runner_recover_dead_workers '' ''')
    assert out.count('EVENT job_terminal') == 1
    assert 'running A 456 0' in out


def test_requeue_limit_and_select_failure(tmp_path):
    out = run(tmp_path, '''echo 'running A 123 2' > "$STATE"
_shutdown_finalize_job job session
cat "$STATE"
echo 'running A 123 0' > "$STATE"
FAIL_SELECT=1 _shutdown_finalize_job job session''')
    assert 'error A NULL 2' in out and 'EVENT job_terminal' in out
    assert 'queued A NULL 0' in out
    assert out.count('NOTIFY') == 1
    assert out.count('REAP') == 2


def test_select_failure_requeue_does_not_notify(tmp_path):
    out = run(tmp_path, 'FAIL_SELECT=1 _shutdown_finalize_job job session')
    assert 'queued A NULL 0' in out
    assert out.count('EVENT job_requeued') == out.count('CHAT') == out.count('REAP') == 1
    assert out.count('NOTIFY') == 0


def test_select_failure_preserves_limit(tmp_path):
    out = run(tmp_path, "echo 'running A 123 2' > \"$STATE\"; FAIL_SELECT=1 _shutdown_finalize_job job session")
    assert 'error A NULL 2' in out
    assert out.count('EVENT job_terminal') == 1
    assert out.count('NOTIFY') == 1
    assert 'CHECKPOINT' not in out
