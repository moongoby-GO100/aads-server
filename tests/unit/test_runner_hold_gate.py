import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / 'scripts'
SYNC = (SCRIPTS / 'sync_pipeline_runner_remote.sh').read_text()


def call(script, *args, **env):
    return subprocess.run(['bash', str(SCRIPTS / script), *args], env={**os.environ, **env}, text=True, capture_output=True)


def marker(path, expiry='2999-01-01T00:00:00Z'):
    path.write_text(json.dumps(dict(owner='ops', reason='disk full', created_at='2026-01-01T00:00:00Z', expires_at=expiry)))


def test_gate_and_helper(tmp_path):
    hold = tmp_path / 'hold'
    env = {'AADS_RUNNER_HOLD_FILE': str(hold)}
    assert call('runner_hold_gate.sh', **env).returncode == 0
    assert call('runner_hold.sh', 'set', 'ops', 'disk full', '2999-01-01T00:00:00Z', **env).returncode == 0
    result = call('runner_hold_gate.sh', **env)
    assert result.returncode == 75 and 'disk full' in result.stderr
    assert call('runner_hold.sh', 'status', **env).returncode == 75
    marker(hold, '2000-01-01T00:00:00Z')
    result = call('runner_hold_gate.sh', **env)
    assert result.returncode == 0 and 'expired' in result.stderr
    hold.write_text('{broken')
    assert call('runner_hold_gate.sh', **env).returncode == 75
    hold.write_text('{}')
    assert call('runner_hold_gate.sh', **env).returncode == 75
    assert call('runner_hold.sh', 'clear', **env).returncode == 0
    assert call('runner_hold_gate.sh', **env).returncode == 0


@pytest.mark.parametrize('state,hold_kind,deferred', [
    ('inactive', 'valid', True), ('inactive', 'absent', False),
    ('inactive', 'expired', False), ('active', 'valid', False),
    ('inactive', 'broken', True), ('failed', 'valid', True),
])
def test_apply_installs_and_obeys_hold(tmp_path, state, hold_kind, deferred):
    hold = tmp_path / 'hold'
    if hold_kind == 'valid': marker(hold)
    if hold_kind == 'expired': marker(hold, '2000-01-01T00:00:00Z')
    if hold_kind == 'broken': hold.write_text('{')
    dest = tmp_path / 'pipeline-runner.sh'
    content = b'#!/bin/bash\necho updated\n'
    row = dict(member='file-0', destination=str(dest), sha256=hashlib.sha256(content).hexdigest(), mode=0o755, restart=True)
    archive = tmp_path / 'bundle.tar'
    with tarfile.open(archive, 'w') as tar:
        for name, data in [('file-0', content), ('manifest.json', json.dumps({'files': [row]}).encode())]:
            info = tarfile.TarInfo(name); info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    functions = SYNC[SYNC.index('runner_hold_blocks_start() {'):SYNC.index('runner_drain_apply() {')]
    functions = f'source {SCRIPTS / "runner_hold_gate.sh"}\n' + functions
    shell = functions + '''\nsystemctl() { printf '%s\\n' "$*" >> "$CALLS"; [[ "$1" != is-active ]] || echo "$STATE"; }\nrunner_maintenance_metadata() { if [[ "$1" == restart-plan ]]; then echo plan; else echo AWARE; fi; }\nrunner_apply_bundle fixture.service "$ARCHIVE" "$DIGEST" "$DEST" 1\n'''
    env = {**os.environ, 'AADS_RUNNER_HOLD_FILE': str(hold), 'CALLS': str(tmp_path / 'calls'), 'STATE': state, 'ARCHIVE': str(archive), 'DIGEST': digest, 'DEST': str(dest)}
    result = subprocess.run(['bash', '-c', shell], env=env, text=True, capture_output=True)
    assert result.returncode == (4 if deferred else 0), result.stderr
    assert dest.read_bytes() == content
    calls = (tmp_path / 'calls').read_text().splitlines()
    assert ('restart fixture.service' in calls) is not deferred
    assert 'daemon-reload' in calls
    assert len([c for c in calls if c.startswith('is-active')]) == (1 if deferred or hold_kind == 'absent' else 2)
    assert ('restart=deferred_stopped' in result.stdout) is deferred


def test_drop_in_contract():
    unit = (SCRIPTS / 'systemd/aads-pipeline-runner.service.d/hold.conf').read_text()
    assert 'ExecCondition=/usr/local/sbin/runner_hold_gate.sh' in unit
    assert 'ExecStartPre=/usr/local/sbin/runner_hold_gate.sh' in unit
    assert 'RestartPreventExitStatus=75' in unit


def test_sync_summary_reports_deferred_stopped(tmp_path):
    # Exercise the real target loop with transport and preflight boundaries stubbed.
    script = tmp_path / 'sync.sh'
    code = SYNC.replace('SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"',
                        f'SCRIPT_DIR="{SCRIPTS}"')
    code = code.rsplit('main "$@"', 1)[0] + r'''
remote_runner_process_state() { echo IDLE; }
remote_runner_maintenance_state() { echo AWARE; }
remote_runner_host_name() { echo fixture; }
db_active_job_count() { echo 0; }
remote_service_active() { echo inactive; }
warn_stale_runner_processes() { :; }
make_runner_bundle() { printf bundle > "$1"; }
runner_bundle_matches_remote() { return 1; }
scp_put() { :; }
ssh() { cat >/dev/null; echo 'MAINTENANCE_APPLIED changed=1 restart=deferred_stopped'; return 4; }
main "$@"
'''
    script.write_text(code)
    env = {**os.environ, 'AADS_RUNNER_SYNC_EXPORTED': '1', 'AADS_RUNNER_SYNC_TARGETS': 'fixture|fixture|/tmp/pipeline-runner.sh|fixture.service|/tmp/unit', 'AADS_RUNNER_SYNC_LOCK': str(tmp_path / 'lock')}
    result = subprocess.run(['bash', str(script)], env=env, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert 'MAINTENANCE_APPLIED changed=1 restart=deferred_stopped' in result.stdout
    assert 'fixture=deferred_stopped' in result.stdout


def test_sync_propagates_ssh_failure(tmp_path):
    script = tmp_path / 'sync.sh'
    code = SYNC.replace('SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"', f'SCRIPT_DIR="{SCRIPTS}"')
    code = code.rsplit('main "$@"', 1)[0] + r'''
remote_runner_process_state() { echo IDLE; }
remote_runner_maintenance_state() { echo AWARE; }
remote_runner_host_name() { echo fixture; }
db_active_job_count() { echo 0; }
remote_service_active() { echo inactive; }
warn_stale_runner_processes() { :; }
make_runner_bundle() { printf bundle > "$1"; }
runner_bundle_matches_remote() { return 1; }
scp_put() { :; }
ssh() { return 42; }
main "$@"
'''
    script.write_text(code)
    env = {**os.environ, 'AADS_RUNNER_SYNC_EXPORTED': '1', 'AADS_RUNNER_SYNC_TARGETS': 'fixture|fixture|/tmp/pipeline-runner.sh|fixture.service|/tmp/unit', 'AADS_RUNNER_SYNC_LOCK': str(tmp_path / 'lock')}
    result = subprocess.run(['bash', str(script)], env=env, text=True, capture_output=True)
    assert result.returncode != 0
    assert 'fixture=failed(rc=42)' in result.stdout


@pytest.mark.parametrize('drain', [False, True])
@pytest.mark.parametrize('marked', [False, True])
def test_sync_rc4_requires_deferred_marker(tmp_path, drain, marked):
    result = run_sync_with_output(
        tmp_path, drain, 4,
        'MAINTENANCE_APPLIED changed=1 restart=deferred_stopped\n' if marked else 'unrelated failure\n',
    )
    assert result.returncode == (0 if marked else 1), result.stderr
    assert ('fixture=deferred_stopped' in result.stdout) is marked
    if not marked:
        assert 'fixture=failed(rc=4)' in result.stdout


def test_sync_preserves_non_drain_stdout(tmp_path):
    output = 'first line\n\n  spaces and tabs\t\nlast line without newline'
    result = run_sync_with_output(tmp_path, False, 0, output)
    assert result.returncode == 0, result.stderr
    # With no trailing newline, the next log begins immediately after stdout.
    assert result.stdout.split('root=', 1)[1].split('\n', 1)[1].split('[', 1)[0] == output
    assert 'fixture=synced' in result.stdout


def run_sync_with_output(tmp_path, drain, rc, output):
    script = tmp_path / 'sync.sh'
    code = SYNC.replace('SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"',
                        f'SCRIPT_DIR="{SCRIPTS}"')
    code = code.rsplit('main "$@"', 1)[0] + r'''
remote_runner_process_state() { echo IDLE; }
remote_runner_maintenance_state() { echo AWARE; }
remote_runner_host_name() { echo fixture; }
db_active_job_count() { echo 0; }
remote_service_active() { echo inactive; }
warn_stale_runner_processes() { :; }
make_runner_bundle() { printf bundle > "$1"; }
runner_bundle_matches_remote() { return 1; }
scp_put() { :; }
ssh() { cat >/dev/null; printf '%s' "$SSH_OUTPUT"; return "$SSH_RC"; }
timeout() { shift 3; "$@"; }
main "$@"
'''
    script.write_text(code)
    env = {**os.environ, 'AADS_RUNNER_SYNC_EXPORTED': '1',
           'AADS_RUNNER_SYNC_TARGETS': 'fixture|fixture|/tmp/pipeline-runner.sh|fixture.service|/tmp/unit',
           'AADS_RUNNER_SYNC_LOCK': str(tmp_path / 'lock'), 'SSH_OUTPUT': output, 'SSH_RC': str(rc)}
    args = ['--target', 'fixture', '--drain-wait', '60'] if drain else []
    return subprocess.run(['bash', str(script), *args], env=env, text=True, capture_output=True)
