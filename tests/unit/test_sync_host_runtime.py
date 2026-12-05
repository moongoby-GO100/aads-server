"""Host runtime adoption uses blob ancestry, never host worktree cleanliness."""
import importlib.util
import inspect
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

SPEC = importlib.util.spec_from_file_location('sync_host_runtime', Path(__file__).resolve().parents[2] / 'scripts/sync_host_runtime.py')
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)


def git(repo, *args, data=None):
    return subprocess.run(['git', '-C', str(repo), *args], input=data, capture_output=True,
                          check=True, timeout=10).stdout.decode().strip()


def write_revision(repo, name, content, parent=None):
    # Plumbing constructs immutable test history without staging or git commit.
    blob = git(repo, 'hash-object', '-w', '--stdin', data=content)
    directory, filename = name.split('/')
    tree = git(repo, 'mktree', data=f'100755 blob {blob}\t{filename}\n'.encode())
    root = git(repo, 'mktree', data=f'040000 tree {tree}\t{directory}\n'.encode())
    return git(repo, 'commit-tree', root, *(['-p', parent] if parent else []), data=b'fixture\n')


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
        sha = write_revision(source, 'scripts/job.sh', content, parents[-1] if parents else None)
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


def _probe_relay_process(host, ready):
    import asyncio
    import json
    import sys
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock, patch

    from aiohttp.test_utils import make_mocked_request

    sys.path.insert(0, host)
    from scripts import claude_relay_server as relay

    assert Path(relay.__file__) == Path(host) / 'scripts/claude_relay_server.py'
    relay._DIRECT_OAUTH_ENABLED = False
    relay._read_oauth_tokens = lambda: ('', '', '', '', '')
    relay._lease_watchdog = AsyncMock()
    relay._subscription_recheck_loop = AsyncMock()
    app = relay.create_app()
    headers = {'X-Claude-Relay-Secret': 'fixture'}

    async def request(method, path, body=None):
        req = make_mocked_request(method, path, headers=headers, app=app)
        req.json = AsyncMock(return_value=body)
        req.transport.is_closing.return_value = False
        route = await app.router.resolve(req)
        return await relay.relay_secret_middleware(req, route.handler)

    async def run():
        app.on_startup.freeze()
        await app.startup()
        health = await request('GET', '/health')
        assert health.status == 200 and json.loads(health.body)['status'] == 'ok'

        relay._resolve_cli_command = lambda _kind: {'resolved': 'fixture', 'mode': 'host_direct'}
        relay._preflight_cli_command = lambda _meta: {'ok': True}
        relay._load_mcp_template = lambda _session: {}
        relay._resolve_aads_tools_cfg = AsyncMock(return_value=({'command': 'fixture'}, {}, []))
        relay._build_mcp_config = lambda *_args, **_kwargs: None
        relay._build_claude_env = lambda *_args: {}
        relay._stream_prepare = AsyncMock()
        relay._stream_write = AsyncMock()
        relay._stream_write_eof = AsyncMock()
        stdout = asyncio.StreamReader()
        stdout.feed_data(b'{"type":"result","is_error":false,"result":"fixture-stream"}\n')
        stdout.feed_eof()
        cli = SimpleNamespace(pid=123, stdout=stdout, stderr=None, returncode=0,
                              stdin=Mock(drain=AsyncMock()))
        with patch.object(asyncio, 'create_subprocess_exec', return_value=cli) as spawn:
            stream = await request('POST', '/stream', {'messages_text': 'fixture'})
            assert stream.status == 200 and stream.content_type == 'application/x-ndjson'
            event = json.loads(relay._stream_write.await_args.args[1])
            assert event['result'] == 'fixture-stream' and event['is_error'] is False
            assert relay._stream_write_eof.await_count == 1
            spawn.assert_awaited_once()

        assert 'app.core.subscription_image' not in sys.modules
        assert 'scripts.subscription_image_relay' not in sys.modules
        if ready:
            from app.core.subscription_image import SUBSCRIPTION_IMAGE_PATH
            from scripts import subscription_image_relay

            assert SUBSCRIPTION_IMAGE_PATH == '/subscription-image'
            subscription_image_relay.generate = AsyncMock(return_value=(b'fixture-image', 'image/png', 24, 24))
            relay._resolve_antigravity_binary = lambda: 'fixture'
        with patch.object(asyncio, 'create_subprocess_exec', side_effect=AssertionError('unexpected CLI')):
            for model_id in ('codex-gpt-image-2', 'agy-nano-banana-2'):
                image = await request('POST', '/subscription-image', {
                    'model_id': model_id, 'prompt': 'fixture', 'square': True,
                })
                if ready:
                    assert image.status == 200 and image.body == b'fixture-image'
                    assert subscription_image_relay.generate.await_args.args[0] == model_id
                else:
                    assert image.status == 503 and json.loads(image.body) == {'error': 'NOT_CONFIGURED'}
        assert relay._semaphore._value == 3 and not relay._LEASE_REGISTRY
        print(health.text)

    asyncio.run(run())


@pytest.mark.parametrize('installed', ['none', 'contract_only', 'adapter_only', 'full_checkout'])
def test_relay_entry_point_boots_after_host_sync(installed, tmp_path, monkeypatch):
    repo = Path(__file__).resolve().parents[2]
    relay_name = 'scripts/claude_relay_server.py'
    ready = installed == 'full_checkout'
    host = repo if ready else tmp_path / 'host'
    if not ready:
        source = tmp_path / 'source'
        source.mkdir()
        git(source, 'init', '-q')
        git(source, 'config', 'user.name', 'Unit Test')
        git(source, 'config', 'user.email', 'unit@example.invalid')
        manifest = tmp_path / 'manifest'
        entries = (repo / 'scripts/host_runtime_manifest.txt').read_text().splitlines()
        manifest.write_text(next(row for row in entries if row.startswith(f'{relay_name}|')) + '\n')

        files = ['app/__init__.py', 'app/core/claude_slots.py', 'app/core/claude_oauth_credentials.py',
                 'scripts/account_login.py', 'scripts/claude_model_contract.py']
        if installed == 'contract_only':
            files.append('app/core/subscription_image.py')
        if installed == 'adapter_only':
            files.append('scripts/subscription_image_relay.py')
        for name in files:
            destination = host / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(repo / name, destination)

        target = host / relay_name
        try:
            previous = sync.git(repo, 'cat-file', 'blob', 'c7729460f38cfd723a1d41fed1eb807b8d59dae0')
        except subprocess.CalledProcessError:
            # The container gate may mount source files without the worktree Git object store.
            previous = b'#!/usr/bin/env python3\n# Previous managed relay revision\n'
        target.write_bytes(previous)
        candidate = (repo / relay_name).read_bytes()
        old = write_revision(source, relay_name, previous)
        sha = write_revision(source, relay_name, candidate, old)
        backup = tmp_path / 'backup'

        schedule = Mock()
        monkeypatch.setattr(sync, 'subprocess', SimpleNamespace(**(vars(subprocess) | {'Popen': schedule})))
        monkeypatch.setattr(sync, 'health', Mock(side_effect=ValueError('old relay')))
        result = sync.synchronize(source, host, sha, manifest, backup)
        assert result['synced'] == [str(target)] and result['restarts'] == {'relay': 'scheduled'}
        assert result['pending'] == ['relay']
        schedule.assert_called_once()
        assert schedule.call_args.args[0] == [
            'timeout', '750', 'bash', str(host / 'scripts/restart-claude-relay-when-idle.sh'), '600',
        ]
        assert target.read_bytes() == candidate
        assert next((backup / 'files').glob(f'*/{relay_name}')).read_bytes() == previous

    probe = inspect.getsource(_probe_relay_process) + f'\n_probe_relay_process({str(host)!r}, {ready!r})'
    env = {
        'HOME': str(tmp_path), 'PATH': os.defpath, 'CLAUDE_RELAY_SHARED_SECRET': 'fixture',
        'CLAUDE_RELAY_MAX_CONCURRENT': '3',
    }
    proc = subprocess.run([sys.executable, '-I', '-B', '-c', probe], cwd=host, env=env,
                          capture_output=True, text=True, timeout=10, check=False)
    assert proc.returncode == 0, proc.stderr
    if not ready:
        monkeypatch.setattr(sync, 'health', Mock(return_value=json.loads(proc.stdout)))
        result = sync.synchronize(source, host, sha, manifest, backup)
        assert result['rc'] == 0 and result['restarts'] == {'relay': 'verified'}
        schedule.assert_called_once()

        local = candidate + b'\n# local operator change\n'
        target.write_bytes(local)
        result = sync.synchronize(source, host, sha, manifest, backup)
        assert result['skipped'] == [{'path': str(target), 'reason': 'unknown modification'}]
        assert target.read_bytes() == local
        schedule.assert_called_once()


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
