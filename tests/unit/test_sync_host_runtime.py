"""Host runtime adoption uses blob ancestry, never host worktree cleanliness."""
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest

SPEC = importlib.util.spec_from_file_location('sync_host_runtime', Path(__file__).resolve().parents[2] / 'scripts/sync_host_runtime.py')
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)


def git(repo, *args, data=None):
    return subprocess.run(['git', '-C', str(repo), *args], input=data, capture_output=True,
                          check=True, timeout=10).stdout.decode().strip()


@pytest.fixture
def setup(tmp_path):
    source, host, backup = [tmp_path / name for name in ('source', 'host', 'backup')]
    source.mkdir()
    host.mkdir()
    git(source, 'init', '-q')
    git(source, 'config', 'user.name', 'Unit Test')
    git(source, 'config', 'user.email', 'unit@example.invalid')
    manifest = tmp_path / 'manifest'
    manifest.write_text('scripts/job.sh|repo|test|none\n')
    target = host / 'scripts/job.sh'
    target.parent.mkdir()
    old = b'#!/bin/bash\necho old\n'
    target.write_bytes(old)
    target.chmod(0o755)
    parents = []

    def revision(content):
        # Plumbing constructs immutable test history without staging or commits via git commit.
        blob = git(source, 'hash-object', '-w', '--stdin', data=content)
        tree = git(source, 'mktree', data=f'100755 blob {blob}\tjob.sh\n'.encode())
        root = git(source, 'mktree', data=f'040000 tree {tree}\tscripts\n'.encode())
        sha = git(source, 'commit-tree', root, *(['-p', parents[-1]] if parents else []), data=b'fixture\n')
        parents.append(sha)
        return sha

    revision(old)
    sha = revision(b'#!/bin/bash\necho new\n')

    def run(ref=None):
        return sync.synchronize(source, host, ref or sha, manifest, backup)

    return source, host, backup, manifest, target, revision, run


def test_release_blob_unchanged_records_state(setup):
    _, _, backup, _, target, _, run = setup
    target.write_text('#!/bin/bash\necho new\n')
    result = run()
    assert result['rc'] == 0 and result['unchanged'] == [str(target)]
    state = json.loads((backup / 'state.json').read_text())
    assert state['hashes'][str(target)]
    assert not (backup / 'files').exists()


def test_known_old_blob_backed_up_and_replaced(setup):
    _, _, backup, _, target, _, run = setup
    before = target.read_bytes()
    result = run()
    assert result['synced'] == [str(target)] and result['rc'] == 0
    assert target.read_text().endswith('echo new\n')
    assert next((backup / 'files').glob('*/scripts/job.sh')).read_bytes() == before
    assert target.stat().st_mode & 0o777 == 0o755


def test_unknown_edit_preserved(setup):
    _, _, _, _, target, _, run = setup
    target.write_text('local change\n')
    result = run()
    assert result['rc'] == 3
    assert 'unknown modification' in result['skipped'][0]['reason']
    assert target.read_text() == 'local change\n'


def test_pending_retried_even_when_unchanged(setup, monkeypatch):
    _, _, backup, manifest, _, _, run = setup
    manifest.write_text('scripts/job.sh|repo|test|relay\n')
    calls = []

    def restart(group, pending, host, root):
        calls.append((group, pending['changed_at']))
        return len(calls) > 1, 'scheduled' if len(calls) == 1 else 'verified'

    monkeypatch.setattr(sync, 'restart', restart)
    assert run()['rc'] == 3
    result = run()
    assert result['rc'] == 0 and len(result['unchanged']) == 1
    assert calls[0] == calls[1]
    assert json.loads((backup / 'state.json').read_text())['pending'] == {}


@pytest.mark.parametrize('bad', [b'#!/bin/bash\nif then\n', b'#!/bin/bash\nfor\n'])
def test_bad_syntax_not_installed(setup, bad):
    _, _, _, _, target, revision, run = setup
    before = target.read_bytes()
    result = run(revision(bad))
    assert result['rc'] == 3 and not result['synced']
    assert target.read_bytes() == before


def test_non_git_runtime_root(setup, tmp_path):
    _, _, _, manifest, _, _, run = setup
    runtime = tmp_path / 'runtime'
    target = runtime / 'scripts/job.sh'
    target.parent.mkdir(parents=True)
    target.write_text('#!/bin/bash\necho old\n')
    manifest.write_text(f'scripts/job.sh|{runtime}|test|none\n')
    assert run()['synced'] == [str(target)]
    assert target.read_text().endswith('echo new\n')


@pytest.mark.parametrize('lines', [
    'scripts/job.sh|repo|test|none\nscripts/job.sh|repo|other|relay\n',
    '../job.sh|repo|test|none\n', '/job.sh|repo|test|none\n',
    'scripts/job.sh|relative|test|none\n', 'scripts/../job.sh|repo|test|none\n',
])
def test_manifest_rejects_duplicate_and_escape(setup, lines):
    _, host, _, manifest, _, _, _ = setup
    manifest.write_text(lines)
    with pytest.raises(ValueError):
        sync.parse_manifest(manifest, host)


def test_symlink_not_touched(setup, tmp_path):
    _, _, _, _, target, _, run = setup
    other = tmp_path / 'other'
    other.write_text('local')
    target.unlink()
    target.symlink_to(other)
    assert run()['rc'] == 3
    assert target.is_symlink() and other.read_text() == 'local'


def test_restart_requires_fresh_process_and_health(monkeypatch, tmp_path):
    monkeypatch.setattr(sync, 'health', lambda *args: {'status': 'ok', 'process_started_at': 10})
    assert not sync.restart_verified('relay', 11, tmp_path)
    assert sync.restart_verified('relay', 9, tmp_path)
    monkeypatch.setattr(sync, 'health', lambda *args: (_ for _ in ()).throw(ValueError('unhealthy')))
    assert not sync.restart_verified('relay', 9, tmp_path)


def test_relay_schedules_bounded_background_helper(monkeypatch, tmp_path):
    monkeypatch.setattr(sync, 'restart_verified', lambda *args: False)
    calls = []
    monkeypatch.setattr(sync.subprocess, 'Popen', lambda args, **kwargs: calls.append((args, kwargs)))
    pending = {'changed_at': 1}
    assert sync.restart('relay', pending, tmp_path, tmp_path) == (False, 'scheduled')
    assert sync.restart('relay', pending, tmp_path, tmp_path) == (False, 'scheduled')
    assert len(calls) == 1 and calls[0][0][:2] == ['timeout', '750']
    assert calls[0][1]['start_new_session']


def test_managed_entry_untouched(setup):
    _, _, _, manifest, target, _, run = setup
    manifest.write_text('scripts/job.sh|repo|test|managed\n')
    before = target.read_bytes()
    assert run()['rc'] == 0 and target.read_bytes() == before


def test_history_queried_once_for_two_roots(setup, tmp_path, monkeypatch):
    _, _, _, manifest, _, _, run = setup
    target = tmp_path / 'runtime/scripts/job.sh'
    target.parent.mkdir(parents=True)
    target.write_text('#!/bin/bash\necho old\n')
    manifest.write_text(f'scripts/job.sh|repo|test|none\nscripts/job.sh|{tmp_path / "runtime"}|test|none\n')
    calls = []
    original = sync.git

    def counted(repo, *args):
        calls.append(args)
        return original(repo, *args)

    monkeypatch.setattr(sync, 'git', counted)
    assert len(run()['synced']) == 2
    assert sum(args[0] == 'log' for args in calls) == 1


def test_deploy_sync_after_monitor_and_nonfatal():
    text = (Path(__file__).resolve().parents[2] / 'deploy.sh').read_text()
    block = text[text.index('# Host executable sync'):]
    assert text.index('# Host executable sync') > text.index('deploy_phase_end "p0p1_monitoring" "success"')
    assert 'mkdir -p "$_host_sync_log_dir"' in block
    assert 'cat "$_host_sync_log" 2>/dev/null || true' in block
    assert '"warning" "$_host_sync_summary"' in block
    assert 'SET release_summary=' in block


def test_previous_state_hash_is_adopted(setup):
    source, _, backup, _, target, _, run = setup
    target.write_text('#!/bin/bash\necho previous-state-only\n')
    backup.mkdir()
    previous = git(source, 'hash-object', '--no-filters', str(target))
    (backup / 'state.json').write_text(json.dumps({'hashes': {str(target): previous}, 'pending': {}}))
    assert run()['synced'] == [str(target)]


def test_python_syntax_checked_without_executing(tmp_path):
    sync.syntax_check(Path('job.py'), b'raise RuntimeError("must not execute")\n')
    with pytest.raises(sync.py_compile.PyCompileError):
        sync.syntax_check(Path('job.py'), b'def broken(:\n')


def test_restart_failure_remains_pending(setup, monkeypatch):
    _, _, backup, manifest, _, _, run = setup
    manifest.write_text('scripts/job.sh|repo|test|agy\n')
    monkeypatch.setattr(sync, 'restart', lambda *args: (False, 'failed'))
    result = run()
    assert result['rc'] == 3 and result['restarts'] == {'agy': 'failed'}
    assert 'agy' in json.loads((backup / 'state.json').read_text())['pending']


def test_concurrent_sync_rejected(setup):
    _, _, backup, _, _, _, run = setup
    backup.mkdir()
    with (backup / 'sync.lock').open('a') as lock:
        sync.fcntl.flock(lock, sync.fcntl.LOCK_EX | sync.fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            run()


def test_manifest_matches_supplied_list():
    repo = Path(__file__).resolve().parents[2]
    entries = sync.parse_manifest(repo / 'scripts/host_runtime_manifest.txt', '/host')
    assert len(entries) == 38
    assert sum(group == 'managed' for _, _, group in entries) == 7
    assert sum(group == 'agy' for _, _, group in entries) == 5


@pytest.mark.parametrize('mode', ['warning', 'missing-log', 'bad-log-directory'])
def test_deploy_warning_does_not_fail_release(tmp_path, mode):
    import os
    repo = Path(__file__).resolve().parents[2]
    source = tmp_path / 'source'
    (source / 'scripts').mkdir(parents=True)
    (source / 'scripts/sync_host_runtime.py').write_text(
        'import json\nprint(json.dumps({"summary": "host-runtime synced=1; skipped=local edit; restarts=scheduled"}))\nraise SystemExit(3)\n')
    text = (repo / 'deploy.sh').read_text()
    block = text[text.index('# Host executable sync'):text.index('start_deploy_queue_worker "post_success"')]
    if mode == 'bad-log-directory':
        (tmp_path / 'logs').write_text('not a directory')
    preamble = '''set -euo pipefail
MODE=bluegreen
FINAL_DEPLOY_STATUS=success
DEPLOY_RUN_ID=123
AADS_RELEASE_SHA=fixture
COMPOSE_DIR="$TEST_SOURCE"
AADS_HOST_RUNTIME_LOG_DIR="$TEST_LOGS"
audit_control() { printf 'AUDIT %s\\n' "$*"; }
sql_escape() { printf '%s' "$1"; }
deploy_db_exec() { printf 'DB %s\\n' "$*" >> "$TEST_DB"; }
'''
    if mode == 'missing-log':
        preamble += 'python3() { return 3; }\n'
    proc = subprocess.run(['bash'], input=preamble + block + '\necho API_RELEASE_PRESERVED\n',
                          text=True, capture_output=True, timeout=10,
                          env={**os.environ, 'TEST_SOURCE': str(source),
                               'TEST_LOGS': str(tmp_path / 'logs'), 'TEST_DB': str(tmp_path / 'db')})
    assert proc.returncode == 0, proc.stderr
    assert 'warning' in proc.stdout and 'API_RELEASE_PRESERVED' in proc.stdout
    assert 'release_summary=' in (tmp_path / 'db').read_text()
