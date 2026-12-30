"""Local transport and systemd doubles exercise the real sync and apply callback."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
SYNC = ROOT / 'scripts/sync_pipeline_runner_remote.sh'

SSH = r'''#!/bin/bash
cmd=${@: -1}
case "$cmd" in
  'bash -s')
    payload=$(cat)
    if [[ "$payload" == *'runner_maintenance_transaction "$1" '* ]]; then
      inject='runner_maintenance_metadata() { echo AWARE; }
runner_maintenance_transaction() (
  shift 3
  exec 203>"$FIXTURE/admission.lock"; flock -x 203
  exec 202>"$FIXTURE/lifetime.lock"; flock -x 202
  "$@"
)'
      payload=${payload/"trap 'rm -f"/$inject$'\n'"trap 'rm -f"}
      bash -s <<< "$payload"
    elif [[ "$payload" == *'runner_live_process_probe "$1"'* ]]; then echo "${PROCESS_STATE:-IDLE}"
    elif [[ "$payload" == *'runner_maintenance_metadata preflight'* ]]; then echo AWARE
    else bash -s <<< "$payload"; fi ;;
  sha256sum*) bash -c "$cmd" ;;
  *'hostname -s'*) echo fixture ;;
  *'systemctl is-active'*) echo active ;;
esac
'''
SYSTEMCTL = r'''#!/bin/bash
case "$1" in
  show) unit=${@: -1}; [[ "${PROBE_FAIL:-}" != "$unit" ]] || exit 1; case "$unit" in one.service) echo 101;; two.service) echo 102;; esac ;;
  is-active) if [[ "${STOPPED:-}" == "$2" ]]; then echo inactive; else echo active; fi ;;
  daemon-reload) : ;;
  try-restart) echo "$2" >> "$FIXTURE/restarts"; rm -f "$FIXTURE/stale-$2" ;;
esac
'''
READLINK = r'''#!/bin/bash
case "$1" in
  /proc/101/fd/255) unit=one.service ;;
  /proc/102/fd/255) unit=two.service ;;
  *) exec /usr/bin/readlink "$@" ;;
esac
if [[ -e "$FIXTURE/stale-$unit" ]]; then printf '%s (deleted)\n' "$RUNNER_PATH"; else echo "$RUNNER_PATH"; fi
'''

@pytest.fixture
def fixture(tmp_path):
    binary = tmp_path / 'bin'
    binary.mkdir()
    for name, body in {'ssh': SSH, 'systemctl': SYSTEMCTL, 'readlink': READLINK,
                       'scp': '#!/bin/bash\ncp "${@: -2:1}" "${@: -1#*:}"\n',
                       'docker': '#!/bin/bash\necho 0\n'}.items():
        # Bash substring expansion requires the destination in a separate variable.
        if name == 'scp':
            body = '#!/bin/bash\ndest=${@: -1}; cp "${@: -2:1}" "${dest#*:}"\n'
        path = binary / name
        path.write_text(body)
        path.chmod(0o755)
    remote = tmp_path / 'remote'
    remote.mkdir()
    for name in ('pipeline-runner.sh', 'runner_busy_lib.sh', 'claude_model_contract.py',
                 'runner_cli_usage.py', 'runner_handover_write.py', 'runner_antigravity_exec.py',
                 'runner_build_verify.py', 'reclaim_runner_worktrees.sh'):
        shutil.copyfile(ROOT / 'scripts' / name, remote / name)
    shutil.copyfile(ROOT / 'tools/aag/brief.py', remote / 'aag-brief.py')
    runner = remote / 'pipeline-runner.sh'
    env = {**os.environ, 'PATH': f'{binary}:/usr/local/bin:/usr/bin:/bin',
           'FIXTURE': str(tmp_path), 'RUNNER_PATH': str(runner),
           'AADS_RUNNER_SYNC_EXPORTED': '1', 'AADS_RUNNER_SYNC_LOCK': str(tmp_path / 'sync.lock'),
           'AADS_RUNNER_SYNC_TARGETS': f'one|fixture|{runner}|one.service|/none'}
    return tmp_path, runner, env


def run(fixture, *args, **extra):
    directory, _, env = fixture
    proc = subprocess.run(['bash', str(SYNC), *args], env={**env, **extra},
                          capture_output=True, text=True, timeout=30, cwd=directory)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    restarts = (directory / 'restarts').read_text().splitlines() if (directory / 'restarts').exists() else []
    return proc.stdout, restarts


def stale(fixture, unit='one.service'):
    (fixture[0] / f'stale-{unit}').touch()


def test_matching_stale_process_restarts_once(fixture):
    stale(fixture)
    out, calls = run(fixture)
    assert calls == ['one.service']
    assert 'STALE_RUNNER_RESTARTED unit=one.service' in out


def test_matching_current_process_is_already_synced(fixture):
    out, calls = run(fixture)
    assert calls == [] and 'already synced' in out


def test_busy_process_is_deferred(fixture):
    stale(fixture)
    out, calls = run(fixture, PROCESS_STATE='BUSY')
    assert calls == [] and 'one=deferred' in out


def test_stopped_service_is_not_started(fixture):
    stale(fixture)
    out, calls = run(fixture, STOPPED='one.service')
    assert calls == [] and 'one=deferred_stopped' in out


def test_other_service_does_not_trigger_restart(fixture):
    stale(fixture, 'two.service')
    out, calls = run(fixture)
    assert calls == [] and 'already synced' in out


def test_no_restart_is_deferred(fixture):
    stale(fixture)
    out, calls = run(fixture, '--no-restart')
    assert calls == [] and 'one=deferred' in out and 'reason=no_restart' in out


def test_shared_file_restarts_both_services(fixture):
    directory, runner, env = fixture
    stale(fixture, 'two.service')
    runner.write_text('#!/bin/bash\n# old\n')
    targets = f'one|fixture|{runner}|one.service|/none\ntwo|fixture|{runner}|two.service|/none'
    out, calls = run(fixture, AADS_RUNNER_SYNC_TARGETS=targets)
    assert calls == ['one.service', 'two.service']
    assert 'STALE_RUNNER_RESTARTED unit=two.service' in out
    assert 'one=synced two=synced' in out


def test_drain_restarts_stale_process(fixture):
    stale(fixture)
    out, calls = run(fixture, '--target', 'one', '--drain-wait', '60')
    assert calls == ['one.service'] and 'STALE_RUNNER_RESTARTED unit=one.service' in out


def test_probe_failure_is_deferred(fixture):
    out, calls = run(fixture, PROBE_FAIL='one.service')
    assert calls == [] and 'one=deferred' in out


def test_tampered_bundle_rejected_before_probe_or_systemctl(fixture):
    directory, runner, env = fixture
    archive = directory / 'tampered.tar'
    archive.write_bytes(b'tampered')
    source = SYNC.read_text()
    function = source[source.index('runner_apply_bundle() {'):source.index('\n# 드레인 모드 전용 콜백')]
    script = function + '''
runner_stale_process_state() { echo probe >> "$FIXTURE/calls"; }
systemctl() { echo systemctl >> "$FIXTURE/calls"; }
runner_apply_bundle one.service "$1" invalid "$2" 1
'''
    proc = subprocess.run(['bash', '-c', script, 'test', str(archive), str(runner)],
                          env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode != 0
    assert 'bundle hash mismatch' in proc.stderr
    assert not (directory / 'calls').exists()


def test_replaced_file_restarts_once_without_stale_probe(fixture):
    _, runner, _ = fixture
    runner.write_text('#!/bin/bash\n# old\n')
    out, calls = run(fixture, PROBE_FAIL='one.service')
    assert calls == ['one.service']
    assert 'one=synced' in out
