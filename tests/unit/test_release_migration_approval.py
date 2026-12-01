"""승인 검증은 DB fixture만 사용하며 거절 시 SQL 적용 호출이 없어야 한다."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).parents[2]
spec = importlib.util.spec_from_file_location('approval', ROOT / 'scripts/release_migration_approval.py')
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)
SHA = 'a' * 40


@pytest.fixture
def approved(tmp_path):
    (tmp_path / 'migrations').mkdir()
    (tmp_path / 'scripts').mkdir()
    # 실제 shell gate 가 호출하는 읽기 전용 분류기를 fixture 에 포함한다.
    for helper in ('release_migration_destructive.py', 'release_migration_autoverify.py'):
        (tmp_path / 'scripts' / helper).write_bytes((ROOT / 'scripts' / helper).read_bytes())
    (tmp_path / 'migrations/a.sql').write_text('SELECT 1;')
    items = a.inventory(tmp_path, {})
    data = dict(purpose='migration_apply', project='AADS', tenant_id='tenant', target_db='aads',
                release_sha=SHA, manifest=items, manifest_sha256=a.manifest_hash(items),
                expires_at='2099-01-01T00:00:00+00:00')
    doc = dict(approved_revision_id='rev', latest_revision_id='rev', revision_id='rev',
               action='approved', actor_id='6b4da42c-1234-4567-890a-123456789abc', owner=True)
    state = dict(tenant_id='tenant', target_db='aads', ledger={}, document=doc)
    def encode():
        doc['content'] = '# 릴리스 승인\n```aads-migration-approval\n' + json.dumps(data) + '\n```\n'
        doc['content_hash'] = a.digest(doc['content'].encode())
    encode()
    return tmp_path, state, data, encode


def test_approved(approved):
    root, state, _, _ = approved
    assert a.verify(root, SHA, a.inventory(root, {}), state).startswith('APPROVED revision_id=rev approver=6b4da42c-1234-4567-890a-123456789abc')


def test_retry(approved):
    root, state, data, _ = approved
    item = data['manifest'][0]
    state['ledger'][item['file']] = item['sha256']
    assert a.verify(root, SHA, [], state).startswith('APPROVED')


def run_short_sha_gate(root, state, short_sha, full_sha=None):
    """Run the shell gate against the fixture's DB state and a short SHA."""
    module = (ROOT / 'scripts/release_migration_approval.py').read_text()
    start = module.index('    # One SELECT')
    end = module.index('\n\ndef inventory', start)
    (root / 'scripts/release_migration_approval.py').write_text(
        module[:start] + '    return ' + repr(state) + '\n' + module[end:])
    shell = (ROOT / 'scripts/apply_release_migrations.sh').read_text()
    start = shell.index('read_ledger() {')
    end = shell.index('\n}', start)
    (root / 'scripts/apply_release_migrations.sh').write_text(
        shell[:start] + 'read_ledger() {\n    cat "$AADS_MIGRATION_LEDGER_FILE"' + shell[end:])
    ledger = root / 'ledger'
    ledger.write_text('')
    calls = root / 'calls'
    apply = root / 'apply.sh'
    apply.write_text(f'#!/bin/bash\necho write >> {calls}\n')
    apply.chmod(0o755)
    env = dict(os.environ, AADS_RELEASE_SHA=short_sha,
               AADS_MIGRATION_LEDGER_FILE=str(ledger),
               AADS_APPLY_MIGRATION_BIN=str(apply))
    if full_sha is not None:
        env['AADS_RELEASE_SHA_FULL'] = full_sha
    return subprocess.run(
        ['bash', str(root / 'scripts/apply_release_migrations.sh'), '--root', str(root)],
        env=env, text=True, capture_output=True, timeout=10), calls


def test_short_sha_resolves_from_full_environment_and_approves(approved):
    root, state, _, _ = approved
    result, calls = run_short_sha_gate(root, state, SHA[:12], SHA)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f'RELEASE {SHA}\n' in result.stdout
    assert calls.exists()


def test_short_sha_without_approval_is_blocked(approved):
    root, state, _, _ = approved
    state['document'] = None
    result, calls = run_short_sha_gate(root, state, SHA[:12], SHA)
    assert result.returncode == 7
    assert 'BLOCK-CEO-APPROVAL' in result.stdout
    assert not calls.exists()


def test_unresolvable_short_sha_is_blocked_without_fabrication(approved):
    root, state, _, _ = approved
    result, calls = run_short_sha_gate(root, state, 'f' * 12)
    assert result.returncode == 7
    assert 'cannot resolve full release sha from ' + 'f' * 12 in result.stderr
    assert 'RELEASE ' not in result.stdout
    assert not calls.exists()


def test_mismatched_full_environment_sha_is_not_adopted(approved):
    root, state, _, _ = approved
    result, calls = run_short_sha_gate(root, state, 'b' * 12, SHA)
    assert result.returncode == 7
    assert 'cannot resolve full release sha from ' + 'b' * 12 in result.stderr
    assert 'RELEASE ' not in result.stdout
    assert not calls.exists()


CASES = [
    ('missing', 'not_approved'), ('owner', 'approver_not_owner'),
    ('system', 'approver_not_human'), ('auth', 'approver_not_human'),
    ('expiry', 'expired'), ('archived', 'not_approved'), ('review', 'not_approved'),
    ('revised', 'not_approved'), ('hash', 'hash_mismatch'), ('release', 'release_mismatch'),
    ('extra', 'manifest_mismatch'), ('bytes', 'manifest_mismatch'),
    ('tenant', 'scope_mismatch'), ('db', 'scope_mismatch'),
    ('chat', 'approver_not_human'), ('inactive_user', 'approver_not_owner'),
    ('membership_tenant', 'approver_not_owner'), ('actor_type', 'approver_not_human'),
    ('lookup', 'lookup_failed'), ('omitted', 'manifest_mismatch'),
    ('manifest_hash', 'manifest_mismatch'), ('retry_drift', 'manifest_mismatch'),
]


def mutate(case, root, state, data, encode):
    doc = state['document']
    if case == 'missing': state['document'] = None
    elif case == 'owner': doc['owner'] = False
    elif case == 'chat': doc['actor_id'] = 'chat:12345678'
    elif case in ('inactive_user', 'membership_tenant'): doc['owner'] = False
    elif case == 'actor_type': doc['actor_id'] = None
    elif case == 'system': doc['actor_id'] = 'system:monitor'
    elif case == 'auth': doc.pop('actor_id')
    elif case == 'expiry': data['expires_at'] = '2000-01-01T00:00:00Z'
    elif case in ('archived', 'review'): doc['action'] = case
    elif case == 'revised': doc['latest_revision_id'] = 'new'
    elif case == 'release': data['release_sha'] = 'b' * 40
    elif case == 'extra': (root / 'migrations/b.sql').write_text('SELECT 2;')
    elif case == 'bytes': (root / 'migrations/a.sql').write_text('SELECT 3;')
    elif case == 'tenant': data['tenant_id'] = 'other'
    elif case == 'db': data['target_db'] = 'other'
    elif case == 'omitted': data['manifest'] = []; data['manifest_sha256'] = a.manifest_hash([])
    elif case == 'manifest_hash': data['manifest_sha256'] = '0' * 64
    elif case == 'retry_drift': state['ledger']['migrations/a.sql'] = '0' * 64
    encode()
    if case == 'hash': doc['content'] += 'tampered'


@pytest.mark.parametrize('case,code', CASES)
def test_rejection_prevents_sql(approved, case, code):
    root, state, data, encode = approved
    mutate(case, root, state, data, encode)
    # Run the actual shell gate and actual CLI with only the DB transport replaced.
    module = (ROOT / 'scripts/release_migration_approval.py').read_text()
    replacement = "raise RuntimeError('offline')" if case == 'lookup' else 'return ' + repr(state)
    start = module.index('    # One SELECT')
    end = module.index('\n\ndef inventory', start)
    module = module[:start] + '    ' + replacement + '\n' + module[end:]
    (root / 'scripts/release_migration_approval.py').write_text(module)
    shell = (ROOT / 'scripts/apply_release_migrations.sh').read_text()
    start = shell.index('read_ledger() {')
    end = shell.index('\n}', start)
    shell = shell[:start] + 'read_ledger() {\n    cat "$AADS_MIGRATION_LEDGER_FILE"' + shell[end:]
    (root / 'scripts/apply_release_migrations.sh').write_text(shell)
    ledger = root / 'ledger'
    ledger.write_text(''.join(f'{k}|{v}\n' for k, v in state['ledger'].items()))
    calls = root / 'calls'
    apply = root / 'apply.sh'
    apply.write_text(f'#!/bin/bash\necho write >> {calls}\n')
    apply.chmod(0o755)
    env = dict(os.environ, AADS_RELEASE_SHA=SHA, AADS_MIGRATION_LEDGER_FILE=str(ledger),
               AADS_APPLY_MIGRATION_BIN=str(apply))
    # retry_drift is already recorded, so add a second pending file to invoke the gate.
    if case == 'retry_drift': (root / 'migrations/b.sql').write_text('SELECT 2;')
    result = subprocess.run(['bash', str(root / 'scripts/apply_release_migrations.sh'), '--root', str(root)],
                            env=env, text=True, capture_output=True, timeout=10)
    assert result.returncode == 7, result.stdout + result.stderr
    assert code in result.stdout
    assert not calls.exists()


@pytest.mark.parametrize('items', [None, [{'file': '../x.sql', 'sha256': '0'*64}],
    [{'file': 'migrations/x.sql', 'sha256': 'bad'}],
    [{'file': 'migrations/z.sql', 'sha256': '0'*64}, {'file': 'migrations/a.sql', 'sha256': '0'*64}]])
def test_manifest_format(items):
    with pytest.raises(a.Rejected, match='manifest_mismatch'):
        a.valid_manifest(items)


def test_lookup_uses_only_select_and_readonly(monkeypatch):
    def run(cmd, **kwargs):
        assert 'default_transaction_read_only=on' in cmd[5]
        sql = cmd[-1]
        assert sql.startswith('SELECT ')
        assert not any(x in sql for x in ('INSERT ', 'UPDATE ', 'DELETE '))
        return subprocess.CompletedProcess(cmd, 0, '{}', '')
    monkeypatch.setattr(a.subprocess, 'run', run)
    assert a.lookup(SHA) == {'document': None}


def test_draft_stdout_does_not_register_or_approve(approved, monkeypatch, capsys):
    root, state, _, _ = approved
    monkeypatch.setattr(a, 'lookup', lambda sha, root: state)
    monkeypatch.setattr(a, 'register', lambda *args: pytest.fail('unexpected registration'))
    monkeypatch.setattr(a.sys, 'argv', ['approval', 'draft', '--root', str(root), '--release-sha', SHA])
    assert a.main() == 0
    content = capsys.readouterr().out
    assert content.startswith('# 릴리스 마이그레이션 적용 승인')
    assert 'API 롤백은 적용된 SQL을 되돌리지 않음' in content
    assert '```aads-migration-approval' in content


def test_lookup_error_is_closed(approved, monkeypatch, capsys):
    root, _, _, _ = approved
    def fail(sha, root):
        raise TimeoutError()
    monkeypatch.setattr(a, 'lookup', fail)
    monkeypatch.setattr(a.sys, 'argv', ['approval', 'verify', '--root', str(root), '--release-sha', SHA])
    assert a.main() == 1
    assert capsys.readouterr().out == 'lookup_failed\n'


@pytest.mark.parametrize('actor', [None, 1, {}, [], '', 'chat:12345678',
    'system:owner', 'service:owner', 'monitor', 'assistant', 'human-id'])
def test_non_uuid_actor_is_closed(approved, actor):
    root, state, _, _ = approved
    state['document']['actor_id'] = actor
    with pytest.raises(a.Rejected, match='approver_not_human'):
        a.verify(root, SHA, a.inventory(root, {}), state)


def test_manifest_binding_accepts_later_release(approved):
    root, state, data, encode = approved
    data['binding'] = 'manifest'
    encode()
    assert 'binding=manifest' in a.verify(root, 'b' * 40, a.inventory(root, {}), state)
    result, calls = run_short_sha_gate(root, state, 'b' * 12, 'b' * 40)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.exists()


@pytest.mark.parametrize('case,code', [x for x in CASES if x[0] not in ('release', 'lookup')])
def test_manifest_binding_preserves_rejections(approved, case, code):
    root, state, data, encode = approved
    data['binding'] = 'manifest'
    mutate(case, root, state, data, encode)
    with pytest.raises(a.Rejected, match=code):
        a.verify(root, 'b' * 40, a.inventory(root, state['ledger']), state)


@pytest.mark.parametrize('origin', [None, '', 'a' * 12, 123])
def test_manifest_binding_requires_valid_audit_release(approved, origin):
    root, state, data, encode = approved
    data.update(binding='manifest', release_sha=origin)
    encode()
    with pytest.raises(a.Rejected, match='release_mismatch'):
        a.verify(root, SHA, a.inventory(root, {}), state)


def test_manifest_binding_requires_exact_pending_set(approved):
    root, state, data, encode = approved
    data['binding'] = 'manifest'
    encode()
    item = data['manifest'][0]
    state['ledger'][item['file']] = item['sha256']
    with pytest.raises(a.Rejected, match='manifest_mismatch'):
        a.verify(root, SHA, [], state)


@pytest.mark.parametrize('release_present', [False, True])
def test_lookup_manifest_fallback_and_release_precedence(approved, monkeypatch, release_present):
    root, state, data, _ = approved
    key = 'migration-apply-m-' + data['manifest_sha256'][:12]
    documents = [dict(state['document'], document_key=key)]
    if release_present:
        # Even an unapproved release head blocks fallback.
        documents.append(dict(document_key='migration-apply-' + SHA[:12], approved_revision_id=None))
    payload = dict(state, documents=documents)
    payload.pop('document')
    def run(cmd, **kwargs):
        sql = cmd[-1]
        assert sql.count(';') == 1
        assert 'LEFT JOIN project_document_revisions' in sql
        assert 'default_transaction_read_only=on' in cmd[5]
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), '')
    monkeypatch.setattr(a.subprocess, 'run', run)
    found = a.lookup(SHA, root)['document']
    assert found['document_key'] == ('migration-apply-' + SHA[:12] if release_present else key)


@pytest.mark.parametrize('binding', ['manifest', 'release'])
def test_draft_binding_and_registration_key(approved, monkeypatch, capsys, binding):
    root, state, data, _ = approved
    monkeypatch.setattr(a, 'lookup', lambda sha, root: state)
    registered = []
    monkeypatch.setattr(a, 'register', lambda *args: registered.append(args))
    args = ['approval', 'draft', '--root', str(root), '--release-sha', SHA, '--register',
            '--source-task-id', 'runner-fa76e4f0']
    if binding == 'release':
        args += ['--binding', binding]
    monkeypatch.setattr(a.sys, 'argv', args)
    assert a.main() == 0
    content = capsys.readouterr().out
    assert f'"binding": "{binding}"' in content
    assert f'"release_sha": "{SHA}"' in content
    assert registered[0][1:] == (SHA, binding, data['manifest_sha256'], 'runner-fa76e4f0')


@pytest.mark.parametrize('binding', ['release', 'manifest'])
def test_document_key_must_match_binding(approved, binding):
    root, state, data, encode = approved
    data['binding'] = binding
    encode()
    state['document']['document_key'] = ('migration-apply-' + SHA[:12] if binding == 'manifest'
                                         else 'migration-apply-m-' + data['manifest_sha256'][:12])
    with pytest.raises(a.Rejected, match='scope_mismatch'):
        a.verify(root, SHA, a.inventory(root, {}), state)


@pytest.mark.parametrize('name', sorted(a.MIGRATION_TARGETS))
def test_business_inventory_preserves_pending_outside_aads_baseline(tmp_path, name):
    (tmp_path / 'migrations').mkdir()
    (tmp_path / 'scripts').mkdir()
    (tmp_path / name).write_bytes((ROOT / name).read_bytes())
    (tmp_path / 'scripts/migrations_auto_apply_baseline.txt').write_text(name + '\n')
    assert a.inventory(tmp_path, {}) == []
    expected = [{'file': name, 'sha256': a.digest((ROOT / name).read_bytes())}]
    assert a.inventory(tmp_path, {}, 'acct_business') == expected
    assert a.inventory(tmp_path, {name: expected[0]['sha256']}, 'acct_business') == []
    acct = (ROOT / 'scripts/deploy_acct_app_cafe24.sh').read_text()
    allowlist = acct.split('ACCT_MIGRATION_ALLOWLIST=(', 1)[1].split(')', 1)[0]
    if name.endswith('20261030_obys_work_schedules.sql'):
        assert Path(name).name in allowlist
    assert '20261030_obys_work_schedules.sql)' in acct
    with pytest.raises(a.Rejected, match='unknown_migration_target'):
        a.inventory(tmp_path, {}, 'unknown')


def test_registration_requires_source_before_lookup(monkeypatch, capsys):
    monkeypatch.setattr(a, 'lookup', lambda *args: pytest.fail('unexpected lookup'))
    monkeypatch.setattr(a.sys, 'argv', ['approval', 'draft', '--root', str(ROOT), '--register'])
    assert a.main() == 1
    assert capsys.readouterr().out == 'source_task_id_required\n'


def test_registration_preserves_current_task(monkeypatch):
    bodies = []
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return b'{"revision_id":"rev","generation":1}'
    def send(req, **kwargs):
        bodies.append(json.loads(req.data))
        return Response()
    monkeypatch.setenv('AADS_API_URL', 'https://example.invalid')
    monkeypatch.setenv('AADS_ACCESS_TOKEN', 'test-only')
    monkeypatch.setattr(a, 'urlopen', send)
    a.register('draft', SHA, source_task_id='runner-fa76e4f0')
    assert bodies[0]['source_task_id'] == 'runner-fa76e4f0'
    assert len(bodies[0]['change_summary']) >= 10
    assert bodies[1] == {'revision_id': 'rev', 'expected_generation': 1}
    with pytest.raises(a.Rejected, match='source_task_id_required'):
        a.register('draft', SHA)


def test_draft_body_includes_full_header_and_objects(monkeypatch, capsys):
    root = ROOT
    # 체크포인트 SQL 은 2026-11-05 교차 검토 반려로 migrations/deferred/ 에 보류 중이다(본문 fixture 로만 쓴다).
    names = ['migrations/20261104_milestone_review_rejected_at.sql',
             'migrations/deferred/20261104_pipeline_job_checkpoints.sql']
    items = [{'file': n, 'sha256': a.digest((root / n).read_bytes())} for n in names]
    state = dict(tenant_id='tenant', target_db='aads', ledger={}, document=None)
    monkeypatch.setattr(a, 'lookup', lambda sha, root: state)
    monkeypatch.setattr(a, 'inventory', lambda r, ledger, target='aads': items)
    monkeypatch.setattr(a, 'register', lambda *args: pytest.fail('unexpected registration'))
    monkeypatch.setattr(a.sys, 'argv', ['approval', 'draft', '--root', str(root), '--release-sha', SHA])
    assert a.main() == 0
    out = capsys.readouterr().out
    for needle in ('milestones.review_rejected_at', 'goal_task_links.milestone_linked_at',
                   'trg_goal_task_links_milestone_linked_at', 'aads_pipeline_job_checkpoints_prune',
                   'aads_pipeline_job_checkpoints_purge_terminal', '롤백', '이 파일이 만드는 객체:'):
        assert needle in out, needle
    block = out.split('```aads-migration-approval\n')[1].split('\n```')[0]
    assert json.loads(block)['manifest_sha256'] == a.manifest_hash(items)


def test_draft_without_header_keeps_fallback():
    out = a.describe_migration({'file': 'migrations/x.sql'}, 'SELECT 1;')
    assert 'SQL 본문을 직접 검토하세요' in out
    assert '만드는 객체' not in out


def run_draft(approved, monkeypatch, capsys, *extra):
    root, state, _, _ = approved
    monkeypatch.setattr(a, 'lookup', lambda sha, root: state)
    monkeypatch.setattr(a, 'register', lambda *args: pytest.fail('unexpected registration'))
    monkeypatch.setattr(a.sys, 'argv', ['approval', 'draft', '--root', str(root), '--release-sha', SHA, *extra])
    rc = a.main()
    return rc, capsys.readouterr().out


def normalize(out):
    import re
    return re.sub(r'"expires_at": "[^"]*"', '"expires_at": "X"', out)


def test_notes_inserted_between_description_and_block_without_changing_manifest(approved, monkeypatch, capsys, tmp_path):
    notes = tmp_path / 'notes.md'
    notes.write_text('- 정리 함수는 매시 호출\n- 이전 API 와 공존\n', encoding='utf-8')
    rc0, base = run_draft(approved, monkeypatch, capsys)
    rc1, out = run_draft(approved, monkeypatch, capsys, '--notes-file', str(notes))
    assert rc0 == rc1 == 0
    head, fence = out.split('\n```aads-migration-approval\n', 1)
    assert head.endswith('\n## 검토 메모\n\n- 정리 함수는 매시 호출\n- 이전 API 와 공존\n')
    assert head.index('SELECT 1') < head.index('## 검토 메모') if 'SELECT 1' in head else True
    block = lambda t: json.loads(t.split('```aads-migration-approval\n')[1].split('\n```')[0])
    assert block(out)['manifest_sha256'] == block(base)['manifest_sha256']
    assert set(block(out)) == set(block(base))
    assert '검토 메모' not in fence


def test_without_notes_output_is_unchanged(approved, monkeypatch, capsys, tmp_path):
    notes = tmp_path / 'notes.md'
    notes.write_text('메모\n', encoding='utf-8')
    _, base = run_draft(approved, monkeypatch, capsys)
    _, out = run_draft(approved, monkeypatch, capsys, '--notes-file', str(notes))
    assert '검토 메모' not in base
    removed = normalize(out).replace('\n## 검토 메모\n\n메모\n', '', 1)
    assert removed == normalize(base)


@pytest.mark.parametrize('kind', ['missing', 'empty', 'blank', 'large', 'fence', 'binary'])
def test_invalid_notes_rejected(approved, monkeypatch, capsys, tmp_path, kind):
    path = tmp_path / 'n.md'
    if kind == 'empty':
        path.write_bytes(b'')
    elif kind == 'blank':
        path.write_text(' \n\n')
    elif kind == 'large':
        path.write_bytes(b'a' * (64 * 1024 + 1))
    elif kind == 'fence':
        path.write_text('x\n```aads-migration-approval\n{}\n```\n')
    elif kind == 'binary':
        path.write_bytes(b'\xff\xfe\x00')
    rc, out = run_draft(approved, monkeypatch, capsys, '--notes-file', str(path))
    assert rc == 1
    assert out.strip() == 'notes_file_invalid'


DELEGATED_META = {'delegated': True, 'delegation_id': 'd1', 'granted_by': '6b4da42c-1234-4567-890a-123456789abc',
                  'migration_gate': {'files': [], 'checks': ['cross_review']}}


@pytest.fixture
def delegated(approved):
    root, state, data, encode = approved
    state['document'].update(actor_id='chat:sess-1', owner=False, granter_owner=True, metadata=dict(DELEGATED_META))
    return root, state


def test_delegated_approval_accepted_at_apply_time(delegated):
    root, state = delegated
    assert a.verify(root, SHA, a.inventory(root, {}), state).startswith('APPROVED revision_id=rev approver=chat:sess-1')


@pytest.mark.parametrize('mutate_meta,expected', [
    (lambda d: d['metadata'].pop('migration_gate'), 'approver_not_human'),
    (lambda d: d['metadata'].pop('delegation_id'), 'approver_not_human'),
    (lambda d: d['metadata'].update(delegated=False), 'approver_not_human'),
    (lambda d: d['metadata'].update(granted_by='chat:other'), 'approver_not_human'),
    (lambda d: d.update(metadata=None), 'approver_not_human'),
    (lambda d: d.update(granter_owner=False), 'approver_not_owner'),
])
def test_delegated_approval_requires_human_owner_grant(delegated, mutate_meta, expected):
    root, state = delegated
    mutate_meta(state['document'])
    with pytest.raises(a.Rejected, match=expected):
        a.verify(root, SHA, a.inventory(root, {}), state)


@pytest.mark.parametrize('sql,expected', [
    ("INSERT INTO monitored_services(server, service_name) VALUES ('a', 'b') ON CONFLICT (server, service_name) DO NOTHING;", 'monitored_services INSERT'),
    ("UPDATE monitored_services SET enabled = true;", 'monitored_services UPDATE'),
])
def test_dml_description_and_summary(tmp_path, sql, expected):
    (tmp_path / 'migrations').mkdir()
    item = {'file': 'migrations/data.sql'}
    (tmp_path / item['file']).write_text(sql)
    assert '데이터 변경: ' + expected in a.describe_migration(item, sql)
    assert '데이터 변경: ' + expected in a.summary_sections([item], tmp_path)


def test_data_description_excludes_comments_strings_and_function_body():
    sql = """-- UPDATE secret SET x = 1;
SELECT 'INSERT INTO hidden VALUES (1)';
CREATE FUNCTION example() RETURNS void AS $$ BEGIN
UPDATE nested SET x = 1;
END $$ LANGUAGE plpgsql;
"""
    assert a.sql_data_changes(sql) == []


def test_monitored_service_description_reports_actual_insert():
    name = 'migrations/20261116_monitored_services_acct_fb_public.sql'
    assert '데이터 변경: monitored_services INSERT' in a.describe_migration(
        {'file': name}, (ROOT / name).read_text())


def _obys_mapping_violations(root):
    """inventory() 214행과 동일 — 게이트가 적용하지 않는 파일을 건너뛴다."""
    marked = []
    violations = []
    for path in sorted((root / 'migrations').glob('*.sql')):
        name = 'migrations/' + path.name
        if path.name.endswith('.verify.sql') or 'rollback' in path.name:
            continue
        head = a.header_comments(path.read_text())
        for line in head:
            if '적용 DB: obys' in line or '업무 DB obys' in line:
                marked.append(path.name)
                break
        if path.name in marked and a.migration_target(name) != 'acct_business':
            violations.append((name, a.migration_target(name)))
    return marked, violations


def test_obys_mapping_positive():
    marked, violations = _obys_mapping_violations(ROOT)
    assert violations == []
    assert '20261130_obys_notifications.sql' in marked


def test_obys_mapping_negative(tmp_path):
    (tmp_path / 'migrations').mkdir()
    (tmp_path / 'migrations/20991231_obys_fake.sql').write_text(
        '-- 적용 DB: obys (업무 DB)\nSELECT 1;\n')
    marked, violations = _obys_mapping_violations(tmp_path)
    assert ('migrations/20991231_obys_fake.sql', 'aads') in violations


def test_obys_mapping_excludes_rollback_and_verify(tmp_path):
    (tmp_path / 'migrations').mkdir()
    (tmp_path / 'migrations/x_rollback.sql').write_text(
        '-- 적용 DB: obys (업무 DB)\nSELECT 1;\n')
    (tmp_path / 'migrations/y.verify.sql').write_text(
        '-- 적용 DB: obys (업무 DB)\nSELECT 1;\n')
    (tmp_path / 'migrations/z.sql').write_text(
        '-- 적용 DB: obys (업무 DB)\nSELECT 1;\n')
    marked, violations = _obys_mapping_violations(tmp_path)
    assert 'z.sql' in marked
    assert 'x_rollback.sql' not in marked
    assert 'y.verify.sql' not in marked
    assert ('migrations/z.sql', 'aads') in violations
    assert not any('x_rollback' in v[0] for v in violations)
    assert not any('y.verify' in v[0] for v in violations)
