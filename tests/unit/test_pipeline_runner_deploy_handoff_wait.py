"""Missing handoffs retry; identity and SHA failures remain terminal (shell stubs)."""
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

SCRIPT = (Path(__file__).resolve().parents[2] / 'scripts/pipeline-runner.sh').read_text()


def function(name):
    start = SCRIPT.index(name + '() {')
    return SCRIPT[start:SCRIPT.index('\n}\n', start) + 3]


HARNESS = r'''
log() { echo "$*"; }
_fail_job() { echo "FAIL $*"; }
record_runner_event() { echo "EVENT $*"; }
runner_artifact_ssh_alias() { echo peer; }
hostname() { echo local; }
db_exec() {
    if [[ "$*" == SELECT* ]]; then echo peer; else
        echo "UPDATE $*" >&2
        echo "$ATTEMPT"
    fi
}
ssh() { echo /source/repo/.git; }
timeout() { shift; "$@"; }
git() {
    local op="$3"
    case "$op" in
        show-ref) [[ "$MODE" == local* ]] ;;
        rev-parse)
            if [[ "$MODE" == *mismatch ]]; then printf '%040d\n' 2; else printf '%040d\n' 1; fi ;;
        fetch) [[ "$MODE" == remote* ]] ;;
        worktree) echo CREATED >> "$CREATION_LOG"; [[ "$MODE" != local_create_fail ]] ;;
        *) return 99 ;;
    esac
}
RUNNER_HOST_NAME=local
RUNNER_HOSTNAME=local
DEPLOY_LOCK_WAIT_PHASE=deploy_lock_wait
DEPLOY_HANDOFF_WAIT_PHASE=deploy_handoff_wait
'''


def run(tmp_path, mode, attempt=1, path='/tmp/aads-wt-runner-handoff-test'):
    script = tmp_path / 'harness.sh'
    script.write_text(HARNESS + function('deploy_restore_missing_handoff') + '\n'
                      + f'deploy_restore_missing_handoff runner-handoff-test session /repo {path} '
                      + '0' * 39 + '1\n')
    return subprocess.run(['bash', str(script)], capture_output=True, text=True,
                          env={**os.environ, 'MODE': mode, 'ATTEMPT': str(attempt),
                               'CREATION_LOG': str(tmp_path / 'created'), 'RUNNER_DEPLOY_HANDOFF_WAIT_MAX': '3'})


def test_missing_requeues_and_records_attempt(tmp_path):
    result = run(tmp_path, 'missing')
    assert result.returncode == 1
    assert 'DEPLOY_HANDOFF_PULL_FAILED' in result.stdout
    assert 'DEPLOY_HANDOFF_REQUEUE job=runner-handoff-test attempt=1/3' in result.stdout
    assert "status='queued', phase='deploy_handoff_wait'" in result.stderr
    assert "'deploy_handoff_wait'" in result.stderr
    assert not any(line.startswith('FAIL ') for line in result.stdout.splitlines())


@pytest.mark.parametrize('mode', ['local', 'remote'])
def test_matching_handoff_creates_worktree(tmp_path, mode):
    result = run(tmp_path, mode)
    assert result.returncode == 0
    assert (tmp_path / 'created').read_text().strip() == 'CREATED'
    assert 'DEPLOY_HANDOFF_PULL_OK' in result.stdout


@pytest.mark.parametrize('mode', ['local_mismatch', 'remote_mismatch'])
def test_sha_mismatch_fails_immediately(tmp_path, mode):
    result = run(tmp_path, mode)
    assert result.returncode == 1
    assert 'FAIL' in result.stdout and 'SHA mismatch' in result.stdout
    assert 'REQUEUE' not in result.stdout
    assert not (tmp_path / 'created').exists()


def test_exhaustion(tmp_path):
    result = run(tmp_path, 'missing', attempt=4)
    assert 'deploy_worktree_not_isolated handoff_missing attempts=4/3' in result.stdout
    assert 'REQUEUE' not in result.stdout


def test_invalid_path_fails_immediately(tmp_path):
    result = run(tmp_path, 'missing', path='/tmp/wrong-path')
    assert 'FAIL' in result.stdout and 'identity/path invalid' in result.stdout
    assert 'REQUEUE' not in result.stdout


def test_creation_failure_is_terminal(tmp_path):
    result = run(tmp_path, 'local_create_fail')
    assert 'FAIL' in result.stdout and 'creation/ownership failed' in result.stdout
    assert 'REQUEUE' not in result.stdout


def test_deploy_integration_keeps_strict_preflight_and_releases_lock():
    body = function('deploy_job')
    restore = body.index('if ! deploy_restore_missing_handoff')
    preflight = body.index('if ! deploy_isolated_git_preflight')
    assert restore < preflight
    assert '_release_deploy_lock' in body[restore:preflight]
    assert 'deploy_handoff_wait' in function('claim_approved_job')
    assert "INTERVAL '30 seconds'" in function('claim_approved_job')


@pytest.mark.parametrize(('phase', 'age', 'claimed'), [
    ('deploy_lock_wait', 60, False),
    ('deploy_handoff_wait', 31, True),
    ('deploy_handoff_wait', 29, False),
])
def test_claim_only_detached_handoff_wait(phase, age, claimed):
    # Execute the SQL emitted by the real shell function. Translate only PostgreSQL
    # JSON/time/locking syntax; keep its phase/status predicate and UPDATE intact.
    result = subprocess.run(
        ['bash', '-c', 'db_exec() { printf "%s" "$1"; };\n'
         + function('claim_approved_job') + '\nclaim_approved_job ""'],
        capture_output=True, text=True, check=True,
    )
    sql = result.stdout.replace('NOW()', '1000').replace(
        "INTERVAL '30 seconds'", '30').replace('FOR UPDATE SKIP LOCKED', '')
    sql = sql.replace(
        "logs @> '[{\"event\":\"deploy_handoff_wait\"}]'::jsonb",
        "EXISTS (SELECT 1 FROM json_each(logs) WHERE "
        "json_extract(value, '$.event')='deploy_handoff_wait')",
    )
    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE TABLE pipeline_jobs (job_id TEXT, project TEXT, '
                   'chat_session_id TEXT, status TEXT, phase TEXT, '
                   'updated_at INTEGER, logs TEXT)')
        db.execute('INSERT INTO pipeline_jobs VALUES (?, ?, ?, ?, ?, ?, ?)',
                   ('job', 'AADS', 'session', 'queued', phase, 1000 - age,
                    '[{"event":"deploy_handoff_wait"}]'))
        assert bool(db.execute(sql).fetchall()) is claimed
        # A second runner loop cannot claim the same job after the atomic UPDATE.
        assert db.execute(sql).fetchall() == []
        status, actual_phase = db.execute(
            'SELECT status, phase FROM pipeline_jobs').fetchone()
        assert (status, actual_phase) == (
            ('deploying', 'deploying') if claimed else ('queued', phase))


def test_wait_phases_are_not_promoted_or_confused_on_shutdown():
    assert "phase IN ('queued','coding')" in function('promote_next_queued')
    shutdown = function('_shutdown_finalize_job')
    assert "phase='${DEPLOY_LOCK_WAIT_PHASE}'" in shutdown
    assert 'DEPLOY_HANDOFF_WAIT_PHASE' not in shutdown
    restore = function('deploy_restore_missing_handoff')
    assert 'DEPLOY_LOCK_WAIT_PHASE' not in restore
    assert 'DEPLOY_HANDOFF_WAIT_PHASE' in restore
