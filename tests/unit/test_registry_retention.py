import importlib.util
import contextlib
import json
import signal
import subprocess
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    'registry_retention', Path(__file__).resolve().parents[2] / 'scripts/registry_retention.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def digest(i):
    return 'sha256:' + f'{i:064x}'


class FakeRegistry(m.Registry):
    def __init__(self, url=''):
        self.deleted = []
        self.bad = False
        self.index = False

    def request(self, path, method='GET'):
        if path == '_catalog':
            return {'repositories': ['aads-server']}, {}
        if path.endswith('/tags/list'):
            return {'tags': [f't{i}' for i in range(12)] + ['alias']}, {}
        if '/manifests/' in path:
            tag = path.rsplit('/', 1)[1]
            i = 0 if tag == 'alias' else int(tag[1:])
            if self.bad:
                raise ValueError('API failure')
            if self.index:
                return {'schemaVersion': 2, 'manifests': []}, {'Docker-Content-Digest': digest(i)}
            return {'schemaVersion': 2, 'config': {'digest': digest(i)}, 'layers': []}, {
                'Docker-Content-Digest': digest(i)}
        i = int(path.rsplit(':', 1)[1], 16)
        return {'created': f'2026-11-{i+1:02d}T00:00:00Z'}, {}

    def delete(self, repo, value):
        self.deleted.append(value)


def test_recent_ten_distinct_and_multitag():
    images = FakeRegistry().inventory('aads-server')
    rows = m.plan('aads-server', images, set())
    assert len(rows) == 12
    assert sum(bool(reasons) for _, _, reasons in rows) == 10
    assert images[digest(0)]['tags'] == ['t0', 'alias']
    assert {d for d, _, r in rows if not r} == {digest(0), digest(1)}


@pytest.mark.parametrize('protection', [{digest(0)}, {'aads-server@' + digest(0)}, {'aads-server:alias'}])
def test_protected_digest_or_any_tag(protection):
    rows = m.plan('aads-server', FakeRegistry().inventory('aads-server'), protection)
    assert next(r for d, _, r in rows if d == digest(0))


def test_default_protected_tag():
    images = FakeRegistry().inventory('aads-server')
    images[digest(0)]['tags'].append('latest')
    assert 'protected-tag' in m.plan('aads-server', images, set())[0][2]


@pytest.mark.parametrize('contents', ['', '# comment\n', 'invalid'])
def test_apply_protection_fail_closed(tmp_path, contents):
    path = tmp_path / 'protect'
    path.write_text(contents)
    with pytest.raises(ValueError):
        m.read_protection(path, True)


def test_missing_protection():
    with pytest.raises(ValueError):
        m.read_protection('/nonexistent/protection', True)


@pytest.mark.parametrize('failure', ['bad', 'index'])
def test_inventory_failure_prevents_all_deletes(monkeypatch, tmp_path, failure):
    client = FakeRegistry()
    setattr(client, failure, True)
    monkeypatch.setattr(m, 'Registry', lambda url: client)
    path = tmp_path / 'protect'
    path.write_text(digest(0))
    @contextlib.contextmanager
    def maintenance(*args):
        yield client, {}, '', []
    monkeypatch.setattr(m, 'maintenance', maintenance)
    with pytest.raises(ValueError):
        m.main(['--apply', '--protect-file', str(path),
                '--lock', str(tmp_path / 'lock')])
    assert client.deleted == []


def test_dry_run_never_mutates(monkeypatch, capsys):
    client = FakeRegistry()
    monkeypatch.setattr(m, 'Registry', lambda url: client)
    monkeypatch.setattr(m, 'command', lambda *args: pytest.fail('container mutation'))
    m.main(['--gc'])
    assert client.deleted == []
    assert 'delete-candidate' in capsys.readouterr().out


def test_gc_timeout_keeps_name_for_cleanup(monkeypatch):
    calls = []
    def command(*args, **kwargs):
        calls.append((args, kwargs))
        if args[1] == 'run':
            raise RuntimeError('GC failed')
        return ''
    monkeypatch.setattr(m, 'command', command)
    names = ['maintenance']
    with pytest.raises(RuntimeError, match='GC failed'):
        m.garbage_collect({'Image': 'image'}, '/private/env', names, 9999)
    assert len(names) == 1 and names[0].startswith('aads-registry-gc-')
    assert calls[-1][1]['timeout'] == 9999
    assert '--env-file' in calls[-1][0]
    assert '--env' not in calls[-1][0]


def test_uploads_abort(tmp_path):
    uploads = tmp_path / 'docker/registry/v2/repositories/test/_uploads/active'
    uploads.mkdir(parents=True)
    with pytest.raises(ValueError, match='unfinished uploads'):
        m.uploads_clear(tmp_path)


@pytest.mark.parametrize('value', ['sha256:1234', 'sha256:latest'])
def test_truncated_digest_rejected(tmp_path, value):
    path = tmp_path / 'protect'
    path.write_text(value)
    with pytest.raises(ValueError, match='invalid protection digest'):
        m.read_protection(path, True)


def test_unreadable_dry_run_warns(capsys):
    assert m.read_protection('/nonexistent/protection', False) == set()
    assert 'warning' in capsys.readouterr().err


def test_repo_failure_isolated(monkeypatch, capsys):
    client = FakeRegistry()
    request = client.request
    def response(path, method='GET'):
        if path == '_catalog':
            return {'repositories': ['broken', 'aads-server']}, {}
        if path.startswith('broken/'):
            raise ValueError('bad manifest')
        return request(path, method)
    client.request = response
    monkeypatch.setattr(m, 'Registry', lambda url: client)
    assert m.main([]) == 1
    output = capsys.readouterr()
    assert 'repository-aborted' in output.err
    assert 'delete-candidate' in output.out


@pytest.mark.parametrize('value', ['wrong:tag', digest(999), 'host/aads-server:t0'])
def test_unmatched_protection_refuses_delete(monkeypatch, tmp_path, value):
    client = FakeRegistry()
    monkeypatch.setattr(m, 'Registry', lambda url: client)
    @contextlib.contextmanager
    def maintenance(*args):
        yield client, {}, '', []
    monkeypatch.setattr(m, 'maintenance', maintenance)
    path = tmp_path / 'protect'
    path.write_text(value)
    with pytest.raises(ValueError, match='unmatched protection'):
        m.main(['--apply', '--protect-file', str(path), '--lock', str(tmp_path / 'lock')])
    assert not client.deleted


def test_maintenance_recovers_after_signal_and_removes_before_start(monkeypatch):
    calls = []
    monkeypatch.setattr(m, 'preflight', lambda root: {
        'Image': 'image', 'Config': {'Env': ['REGISTRY_HTTP_SECRET=private']}})
    monkeypatch.setattr(m, 'uploads_clear', lambda root: None)
    monkeypatch.setattr(m, 'wait_healthy', lambda client: None)
    def command(*args, **kwargs):
        calls.append(args)
        if args[1] == 'inspect':
            return json.dumps([{'State': {'Running': False}}])
        if args[1] == 'port':
            return '127.0.0.1:12345'
        if args[1] == 'run':
            path = Path(args[args.index('--env-file') + 1])
            assert path.stat().st_mode & 0o777 == 0o600
            assert 'private' in path.read_text()
        return ''
    monkeypatch.setattr(m, 'command', command)
    with m.signal_guard(), pytest.raises(m.MaintenanceInterrupted, match='interrupted'):
        with m.maintenance(FakeRegistry(), '/unused'):
            m.interrupted(signal.SIGTERM, None)
    assert calls[-1] == ('docker', 'start', 'aads-registry')
    assert next(i for i, c in enumerate(calls) if c[1] == 'rm') < len(calls) - 1
    assert all('private' not in str(c) for c in calls)


def test_failed_gc_cleanup_prevents_restart(monkeypatch):
    monkeypatch.setattr(m, 'preflight', lambda root: {'Image': 'image', 'Config': {'Env': []}})
    monkeypatch.setattr(m, 'uploads_clear', lambda root: None)
    monkeypatch.setattr(m, 'wait_healthy', lambda client: None)
    calls = []
    def command(*args, **kwargs):
        calls.append(args)
        if args[1] == 'inspect':
            return json.dumps([{'State': {'Running': False}}])
        return '127.0.0.1:12345' if args[1] == 'port' else ''
    monkeypatch.setattr(m, 'command', command)
    monkeypatch.setattr(m, 'remove_confirmed', lambda name: (_ for _ in ()).throw(RuntimeError('unsafe')))
    with pytest.raises(RuntimeError, match='unsafe'):
        with m.maintenance(FakeRegistry(), '/unused'):
            pass
    assert not any(c[1] == 'start' for c in calls)


def test_preflight_failure_before_mutation(monkeypatch, tmp_path):
    path = tmp_path / 'protect'
    path.write_text(digest(0))
    monkeypatch.setattr(m, 'preflight', lambda root: (_ for _ in ()).throw(ValueError('mount mismatch')))
    monkeypatch.setattr(m, 'command', lambda *a: pytest.fail('mutation before preflight'))
    with pytest.raises(ValueError, match='mount mismatch'):
        m.main(['--apply', '--protect-file', str(path), '--lock', str(tmp_path / 'lock')])


def test_command_redacts_error(monkeypatch):
    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired(['secret'], 10)
    monkeypatch.setattr(m.subprocess, 'check_output', fail)
    with pytest.raises(RuntimeError) as error:
        m.command('docker', 'run', 'secret')
    assert 'secret' not in str(error.value)


# --- runner-af477727 리뷰 지적 교정 (직접 조치, 2026-11-30) ---

def _apply_env(monkeypatch, tmp_path, client, protection=None):
    gc_calls = []
    monkeypatch.setattr(m, 'Registry', lambda url: client)

    @contextlib.contextmanager
    def maintenance(*args):
        yield client, {}, '', []
    monkeypatch.setattr(m, 'maintenance', maintenance)
    monkeypatch.setattr(m, 'garbage_collect', lambda *a: gc_calls.append(a))
    path = tmp_path / 'protect'
    path.write_text(protection or 'aads-server:t11')
    argv = ['--apply', '--gc', '--protect-file', str(path), '--lock', str(tmp_path / 'lock')]
    return argv, gc_calls


def test_interrupt_is_not_an_exception():
    assert not issubclass(m.MaintenanceInterrupted, Exception)
    with pytest.raises(m.MaintenanceInterrupted):
        m.interrupted(signal.SIGTERM, None)


def test_signal_during_inventory_stops_without_delete_or_gc(monkeypatch, tmp_path):
    client = FakeRegistry()
    request = client.request

    def response(path, method='GET'):
        if path == '_catalog':
            return {'repositories': ['first', 'aads-server']}, {}
        if path.startswith('first/'):
            m.interrupted(signal.SIGTERM, None)
        return request(path, method)
    client.request = response
    argv, gc_calls = _apply_env(monkeypatch, tmp_path, client)
    with pytest.raises(m.MaintenanceInterrupted):
        m.main(argv)
    assert client.deleted == [] and gc_calls == []


def test_signal_during_delete_stops_further_deletes_and_gc(monkeypatch, tmp_path):
    client = FakeRegistry()

    def delete(repo, value):
        client.deleted.append(value)
        m.interrupted(signal.SIGHUP, None)
    client.delete = delete
    argv, gc_calls = _apply_env(monkeypatch, tmp_path, client)
    with pytest.raises(m.MaintenanceInterrupted):
        m.main(argv)
    assert len(client.deleted) == 1 and gc_calls == []


def test_wait_healthy_does_not_swallow_signal(monkeypatch):
    client = FakeRegistry()
    client.request = lambda path, method='GET': m.interrupted(signal.SIGTERM, None)
    monkeypatch.setattr(m.time, 'sleep', lambda s: pytest.fail('signal swallowed'))
    with pytest.raises(m.MaintenanceInterrupted):
        m.wait_healthy(client)


def test_failed_repo_protection_does_not_block_other_repos(monkeypatch, tmp_path, capsys):
    client = FakeRegistry()
    request = client.request

    def response(path, method='GET'):
        if path == '_catalog':
            return {'repositories': ['broken', 'aads-server']}, {}
        if path.startswith('broken/'):
            raise ValueError('index manifest')
        return request(path, method)
    client.request = response
    argv, gc_calls = _apply_env(monkeypatch, tmp_path, client, 'broken:prod\nbroken@' + digest(7))
    assert m.main(argv) == 1
    assert sorted(client.deleted) == [digest(0), digest(1)]
    assert gc_calls == []  # 일부 실패 시 GC 생략
    err = capsys.readouterr().err
    assert 'repository-aborted' in err and 'gc-skipped' in err


def test_bare_digest_unmatched_with_failed_repo_still_refuses_after_plan(monkeypatch, tmp_path, capsys):
    client = FakeRegistry()
    request = client.request

    def response(path, method='GET'):
        if path == '_catalog':
            return {'repositories': ['broken', 'aads-server']}, {}
        if path.startswith('broken/'):
            raise ValueError('index manifest')
        return request(path, method)
    client.request = response
    argv, _ = _apply_env(monkeypatch, tmp_path, client, digest(999))
    with pytest.raises(ValueError, match='unmatched protection'):
        m.main(argv)
    assert client.deleted == []
    assert 'delete-candidate' in capsys.readouterr().out  # 거부돼도 계획은 먼저 출력


def test_preflight_refuses_leftover_containers(monkeypatch):
    monkeypatch.setattr(m, 'command', lambda *a, **k: 'aads-registry-gc-abc' if a[1] == 'ps' else pytest.fail('mutation'))
    with pytest.raises(ValueError, match='--recover'):
        m.preflight('/unused')


def test_recover_removes_leftovers_before_start(monkeypatch, tmp_path):
    calls = []

    def command(*args, **kwargs):
        calls.append(args)
        if args[1] == 'ps' and '--filter' in args and 'name=^/aads-registry-gc-' in args and len(calls) == 1:
            return 'aads-registry-gc-abc'
        return ''
    monkeypatch.setattr(m, 'command', command)
    monkeypatch.setattr(m, 'wait_healthy', lambda client: None)
    monkeypatch.setattr(m, 'Registry', lambda url: FakeRegistry())
    assert m.main(['--recover', '--lock', str(tmp_path / 'lock')]) == 0
    rm = next(i for i, c in enumerate(calls) if c[1] == 'rm')
    start = next(i for i, c in enumerate(calls) if c[1] == 'start')
    assert rm < start and calls[rm][-1] == 'aads-registry-gc-abc'


def test_docstring_has_no_dead_flag_or_line_continuation():
    doc = m.__doc__
    assert '--writers-use-lock' not in doc
    assert '\\\n' not in doc
    cron = next(line for line in doc.splitlines() if line.startswith('0 3 * * 0'))
    assert '--apply' in cron and '-k' not in cron.split('python3')[0]


# --- OCI 인덱스 지원 (2026-12-01, 42 레지스트리 실측: 모든 태그가 amd64+attestation 인덱스) ---

OCI_INDEX = 'application/vnd.oci.image.index.v1+json'
OCI_IMAGE = 'application/vnd.oci.image.manifest.v1+json'


def idx(i):
    return 'sha256:' + f'{0xA000 + i:064x}'


def img(i):
    return 'sha256:' + f'{0xB000 + i:064x}'


def att(i):
    return 'sha256:' + f'{0xC000 + i:064x}'


class FakeIndexRegistry(m.Registry):
    """태그 t0..t11 → 인덱스 idx(i) → [이미지 img(i) linux/amd64, attestation att(i)]."""

    def __init__(self, url='', count=12, children=None, shared_image=False):
        self.deleted = []
        self.count = count
        self.children = children
        self.shared_image = shared_image

    def child_list(self, i):
        if self.children is not None:
            return self.children(i)
        image = img(0) if self.shared_image else img(i)
        return [
            {'mediaType': OCI_IMAGE, 'digest': image,
             'platform': {'os': 'linux', 'architecture': 'amd64'}},
            {'mediaType': OCI_IMAGE, 'digest': att(i),
             'platform': {'os': 'unknown', 'architecture': 'unknown'},
             'annotations': {'vnd.docker.reference.type': 'attestation-manifest'}},
        ]

    def request(self, path, method='GET'):
        if path == '_catalog':
            return {'repositories': ['aads-server']}, {}
        if path.endswith('/tags/list'):
            return {'tags': [f't{i}' for i in range(self.count)]}, {}
        ref = path.rsplit('/', 1)[1]
        if '/manifests/t' in path:
            i = int(ref[1:])
            return ({'schemaVersion': 2, 'mediaType': OCI_INDEX, 'manifests': self.child_list(i)},
                    {'Docker-Content-Digest': idx(i)})
        if '/manifests/' in path:
            n = int(ref.split(':')[1], 16) - 0xB000
            return ({'schemaVersion': 2, 'mediaType': OCI_IMAGE,
                     'config': {'digest': digest(n)}, 'layers': []}, {})
        n = int(ref.split(':')[1], 16)
        return {'created': f'2026-11-{n + 1:02d}T00:00:00Z'}, {}

    def delete(self, repo, value):
        self.deleted.append(value)


def test_index_created_from_amd64_child_config():
    images = FakeIndexRegistry().inventory('aads-server')
    assert set(images) == {idx(i) for i in range(12)}
    assert images[idx(3)]['children'] == [img(3), att(3)]
    assert images[idx(3)]['created'].day == 4
    rows = m.plan('aads-server', images, set())
    assert {d for d, _, r in rows if not r} == {idx(0), idx(1)}


def test_index_delete_plan_removes_index_then_children(monkeypatch, tmp_path):
    client = FakeIndexRegistry()
    argv, gc_calls = _apply_env(monkeypatch, tmp_path, client, 'aads-server:t11')
    assert m.main(argv) == 0
    for i in (0, 1):
        pos = client.deleted.index(idx(i))
        assert client.deleted[pos + 1:pos + 3] == [img(i), att(i)]
    assert len(client.deleted) == 6
    assert not any(v in client.deleted for i in range(2, 12) for v in (idx(i), img(i), att(i)))
    assert len(gc_calls) == 1


def test_child_shared_with_kept_index_is_not_deleted(monkeypatch, tmp_path):
    client = FakeIndexRegistry(shared_image=True)
    argv, _ = _apply_env(monkeypatch, tmp_path, client, 'aads-server:t11')
    assert m.main(argv) == 0
    assert img(0) not in client.deleted
    assert {idx(0), idx(1), att(0), att(1)} <= set(client.deleted)


def test_protected_child_digest_protects_index(monkeypatch, tmp_path):
    client = FakeIndexRegistry()
    argv, _ = _apply_env(monkeypatch, tmp_path, client, 'aads-server@' + img(0))
    assert m.main(argv) == 0
    assert idx(0) not in client.deleted and img(0) not in client.deleted
    assert idx(1) in client.deleted


@pytest.mark.parametrize('children', [
    lambda i: [],
    lambda i: [{'mediaType': OCI_IMAGE, 'digest': img(i),
                'platform': {'os': 'linux', 'architecture': 'arm64'}}],
    lambda i: [{'mediaType': OCI_IMAGE, 'digest': img(i),
                'platform': {'os': 'linux', 'architecture': 'amd64'}},
               {'mediaType': OCI_IMAGE, 'digest': att(i),
                'platform': {'os': 'linux', 'architecture': 'arm64'}}],
    lambda i: [{'mediaType': OCI_IMAGE, 'digest': img(i),
                'platform': {'os': 'linux', 'architecture': 'amd64'}}] * 3,
    lambda i: [{'mediaType': OCI_INDEX, 'digest': img(i),
                'platform': {'os': 'linux', 'architecture': 'amd64'}}],
])
def test_unexpected_index_structure_aborts_repository(monkeypatch, tmp_path, capsys, children):
    client = FakeIndexRegistry(children=children)
    monkeypatch.setattr(m, 'Registry', lambda url: client)
    assert m.main([]) == 1
    err = capsys.readouterr().err
    assert 'repository-aborted' in err and 'unsupported index' in err
    assert client.deleted == []


def test_dry_run_reports_children_without_mutation(monkeypatch, capsys):
    client = FakeIndexRegistry()
    monkeypatch.setattr(m, 'Registry', lambda url: client)
    monkeypatch.setattr(m, 'command', lambda *a, **k: pytest.fail('container mutation'))
    assert m.main([]) == 0
    out = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert sum(r['action'] == 'delete-candidate' for r in out) == 2
    assert all(r['children'] == 2 for r in out)
    assert client.deleted == []
