"""실제 회수 함수와 SQL을 SQLite 호환 어댑터로 실행하는 동작 시험."""
import asyncio
import ast
import json
from pathlib import Path
import re
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from app.services import approval_card_withdraw as w

A = '00000000-0000-0000-0000-000000000001'
B = '00000000-0000-0000-0000-000000000002'
X = 'runner-aaaaaaaa'


def run(coro):
    return asyncio.run(coro)


class DB:
    def __init__(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.create_function('now', 0, lambda: 100)
        self.db.create_function('regexp', 2, lambda p, s: bool(re.search(p.replace(r'\M', r'\b'), s)))
        self.db.executescript('''
        CREATE TABLE tenants(id TEXT);
        CREATE TABLE agent_permission_requests(id TEXT, tenant_id TEXT, decision TEXT,
          created_at INT, updated_at INT, expires_at INT, reason TEXT, approval_scope TEXT, work_key TEXT);
        CREATE TABLE pipeline_jobs(job_id TEXT, tenant_id TEXT, instruction TEXT, status TEXT, created_at INT);
        CREATE TABLE project_document_events(tenant_id TEXT, head_id TEXT, action TEXT);
        ''')
        self.db.executemany('INSERT INTO tenants VALUES(?)', [(A,), (B,)])
        self.fail_id = None

    def query(self, sql, args):
        if args and args[0] == self.fail_id:
            raise ValueError('DB unavailable or invalid UUID')
        sql = re.sub(r'::(?:uuid|jsonb)', '', sql)
        sql = re.sub(r'\$(\d+)', r':p\1', sql)
        sql = sql.replace('instruction ~ :p3', 'regexp(:p3, instruction)')
        sql = sql.replace('jsonb_typeof', 'json_type')
        return self.db.execute(sql, {f'p{i}': v for i, v in enumerate(args, 1)})

    async def fetchrow(self, sql, *args):
        return self.query(sql, args).fetchone()

    async def fetchval(self, sql, *args):
        row = await self.fetchrow(sql, *args)
        return row[0] if row else None

    async def fetch(self, sql, *args):
        return self.query(sql, args).fetchall()

    def card(self, id='old', tenant=A, target=None, decision='pending', created=1, key=None):
        self.db.execute('INSERT INTO agent_permission_requests VALUES(?,?,?,?,?,?,?,?,?)',
                        (id, tenant, decision, created, created, 200, '', json.dumps({'target': target}), key))

    def state(self, id='old'):
        return self.db.execute('SELECT decision FROM agent_permission_requests WHERE id=?', (id,)).fetchone()[0]


def retry_target():
    return w.extract_target(detail=f'실패한 job id: {X}', gate_source='next_step')


def test_a_running_rework_withdraws():
    db = DB()
    db.card(target=retry_target())
    db.db.execute('INSERT INTO pipeline_jobs VALUES(?,?,?,?,?)', ('runner-bbbbbbbb', A, f'REWORK_OF: {X}', 'running', 2))
    assert run(w.check_before_approval(db, 'old', A))
    assert db.state() == 'expired'
    assert '[자동 회수:' in db.db.execute('SELECT reason FROM agent_permission_requests').fetchone()[0]


@pytest.mark.parametrize('status', ['error', 'done'])
def test_b_original_job_state_does_not_withdraw(status):
    db = DB()
    db.card(target=retry_target())
    db.db.execute('INSERT INTO pipeline_jobs VALUES(?,?,?,?,?)', (X, A, '', status, 0))
    assert run(w.check_before_approval(db, 'old', A)) is None
    assert db.state() == 'pending'


def test_c_mentions_are_not_targets():
    target = w.extract_target(detail=f'완료된 {X} 결과를 배포', gate_source='next_step')
    assert target is None
    db = DB()
    db.card(target=target)
    assert run(w.check_before_approval(db, 'old', A)) is None


def test_d_conflicting_explicit_targets():
    target = w.extract_target(detail=f'실패한 job id: {X}\nRETRY_OF_LINK: runner-bbbbbbbb',
                              proposal_key='key', gate_source='next_step')
    assert target is None
    db = DB()
    db.card(target=target)
    assert run(w.check_before_approval(db, 'old', A)) is None


def test_e_cross_tenant_is_private():
    db = DB()
    db.card(tenant=B, target=retry_target())
    # A has a matching job: removing the card SELECT fence would expose a reason.
    db.db.execute('INSERT INTO pipeline_jobs VALUES(?,?,?,?,?)', ('runner-bbbbbbbb', A, f'REWORK_OF: {X}', 'running', 2))
    assert run(w.check_before_approval(db, 'old', A)) is None
    assert db.state() == 'pending'
    # Also execute the UPDATE path with a stale/misrouted row to exercise its own fence.
    row = dict(db.db.execute('SELECT * FROM agent_permission_requests').fetchone())
    assert run(w._withdraw(db, row, A)) is None
    assert db.state() == 'pending'


def load_function(path, name, namespace):
    # Run the repository function with injected collaborators, without importing
    # unrelated server/bootstrap dependencies in the lightweight host environment.
    tree = ast.parse(Path(path).read_text())
    node = next(n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    node.decorator_list = []
    module = ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), node], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), path, 'exec'), namespace)
    return namespace[name]


def test_f_card_creation_accepts_non_string_values():
    inserted = []

    class Conn:
        async def fetchval(self, query, *args):
            if query.lstrip().startswith('INSERT'):
                inserted.append(args)
                return 'new-card'
            return None

    from hashlib import sha256
    ns = dict(json=json, GATE_SOURCE='next_step', ACTION_TYPE='next_step',
              _work_key=lambda session, title: sha256((session + title).encode()).hexdigest(),
              _requires_explicit_card=lambda step: False)
    ns['_summary_of'] = load_function('app/services/next_step_proposals.py', '_summary_of', ns)
    create = load_function('app/services/next_step_proposals.py', '_create_or_reuse_card', ns)
    card = run(create(Conn(), A, 'session', {'title': None, 'detail': 123, 'tool_input': {'x': {}}}, '', '', '', ''))
    assert card['id'] == 'new-card'
    assert json.loads(inserted[0][-1]) is None


class HTTPError(Exception):
    def __init__(self, status_code, detail):
        self.status_code, self.detail = status_code, detail


def approval_api(db, monkeypatch):
    monkeypatch.setitem(sys.modules, 'app.core.db_pool', SimpleNamespace(get_pool=lambda: db))
    ns = dict(Query=lambda *a, **k: None, Header=lambda *a, **k: None,
              Depends=lambda *a: None, require_tenant_member=None,
              _tenant_id=lambda c: c['tenant']['id'], _RECIPE_REGISTRATION_ACTION='recipe',
              HTTPException=HTTPError, logger=SimpleNamespace(warning=lambda *a, **k: None))
    return load_function('app/api/project_docs.py', 'approvals_decide', ns)


@pytest.mark.parametrize('bad_id', ['bad-uuid', 'database-error'])
def test_g_check_failure_continues_approval(monkeypatch, bad_id):
    db = DB()
    db.fail_id = bad_id
    api = approval_api(db, monkeypatch)
    calls = []
    original = db.fetchrow

    async def fetchrow(sql, *args):
        if sql.startswith('SELECT id FROM'):
            return {'id': bad_id}
        if 'WITH cur' in sql:
            calls.append('existing approval')
            return None  # Existing path's normal missing-card response.
        return await original(sql, *args)

    db.fetchrow = fetchrow
    with pytest.raises(HTTPError) as error:
        run(api(bad_id, decision='approved', scope='single', max_executions=1,
                context={'tenant': {'id': A}}))
    assert calls == ['existing approval']
    assert error.value.status_code == 404
    assert db.db.execute("SELECT count(*) FROM agent_permission_requests WHERE decision='expired'").fetchone()[0] == 0


def test_h_newer_proposal_withdraws_only_old():
    db = DB()
    target = {'kind': 'proposal_key', 'id': 'key'}
    db.card(target=target, key='key')
    db.card('new', target=target, key='key', created=2)
    assert run(w.check_before_approval(db, 'old', A))
    assert run(w.check_before_approval(db, 'new', A)) is None
    assert db.state('new') == 'pending'


@pytest.mark.parametrize('decision', ['approved', 'rejected'])
def test_i_decided_cards_untouched(decision):
    db = DB()
    db.card(target=retry_target(), decision=decision)
    assert run(w.check_before_approval(db, 'old', A)) is None
    assert db.state() == decision


def test_j_periodic_continues_after_error():
    db = DB()
    db.card('bad', target=retry_target())
    db.card('good', target=retry_target())
    db.fail_id = 'bad'
    db.db.execute('INSERT INTO pipeline_jobs VALUES(?,?,?,?,?)', ('runner-bbbbbbbb', A, f'RETRY_OF_LINK: {X}', 'done', 2))
    assert run(w.withdraw_pending_cards(db)) == 1
    assert db.state('bad') == 'pending'
    assert db.state('good') == 'expired'


def test_k_gate_cards_have_no_target():
    assert w.extract_target(title=f'실패한 job id: {X}', tool_input={'command': f'RETRY_OF_LINK: {X}'},
                            gate_source='live_trading_guard') is None


def test_release_key_is_not_a_withdrawal_target():
    assert w.extract_target('운영 SHA 롤백', proposal_key='release:abc123456789', gate_source='next_step') is None


def test_document_explicit_target_and_tenant():
    db = DB()
    target = w.extract_target(document_id=B, gate_source='document')
    db.card(target=target)
    db.db.execute('INSERT INTO project_document_events VALUES(?,?,?)', (B, B, 'approved'))
    assert run(w.check_before_approval(db, 'old', A)) is None
    db.db.execute('INSERT INTO project_document_events VALUES(?,?,?)', (A, B, 'approved'))
    assert run(w.check_before_approval(db, 'old', A))


def test_approved_proposal_and_other_tenant_proposal():
    db = DB()
    db.card(target={'kind': 'proposal_key', 'id': 'key'}, key='key')
    db.card('other', tenant=B, decision='approved', created=0, key='key')
    assert run(w.check_before_approval(db, 'old', A)) is None
    db.card('approved', decision='approved', created=0, key='key')
    assert run(w.check_before_approval(db, 'old', A))


def test_api_returns_409_and_foreign_card_is_hidden(monkeypatch):
    db = DB()
    db.card(target=retry_target())
    db.db.execute('INSERT INTO pipeline_jobs VALUES(?,?,?,?,?)', ('runner-bbbbbbbb', A, f'REWORK_OF: {X}', 'running', 2))
    api = approval_api(db, monkeypatch)
    with pytest.raises(HTTPError) as error:
        run(api('old', decision='approved', scope='single', max_executions=1,
                context={'tenant': {'id': A}}))
    assert error.value.status_code == 409
    assert error.value.detail.startswith('이미 처리됨:')
    assert db.state() == 'expired'

    original = db.fetchrow

    async def fetchrow(sql, *args):
        if 'WITH cur' in sql:
            return None
        return await original(sql, *args)

    db.fetchrow = fetchrow
    with pytest.raises(HTTPError) as error:
        run(api('old', decision='approved', scope='single', max_executions=1,
                context={'tenant': {'id': B}}))
    assert error.value.status_code == 404
    assert 'runner-' not in error.value.detail
    assert 'expired' not in error.value.detail


def test_extract_exception_is_safe():
    class BadString:
        def __str__(self):
            raise RuntimeError('cannot stringify')
    assert w.extract_target(title=BadString(), gate_source='next_step') is None


def test_periodic_limit_200():
    db = DB()
    for i in range(205):
        db.card(str(i), target=retry_target())
    db.db.execute('INSERT INTO pipeline_jobs VALUES(?,?,?,?,?)', ('runner-bbbbbbbb', A, f'REWORK_OF: {X}', 'running', 2))
    assert run(w.withdraw_pending_cards(db)) == 200
    assert db.db.execute("SELECT count(*) FROM agent_permission_requests WHERE decision='pending'").fetchone()[0] == 5


@pytest.mark.parametrize('tenant,created,instruction,status', [
    (B, 2, f'REWORK_OF: {X}', 'running'),
    (A, 0, f'REWORK_OF: {X}', 'running'),
    (A, 2, f'REWORK_OF: {X}1', 'running'),
    (A, 2, f'REWORK_OF: {X}', 'error'),
])
def test_rework_must_match_tenant_time_id_and_status(tenant, created, instruction, status):
    db = DB()
    db.card(target=retry_target())
    db.db.execute('INSERT INTO pipeline_jobs VALUES(?,?,?,?,?)', ('runner-bbbbbbbb', tenant, instruction, status, created))
    assert run(w.check_before_approval(db, 'old', A)) is None
    assert db.state() == 'pending'


def test_existing_gate_fingerprint_is_not_a_structured_target():
    db = DB()
    db.card(target='existing-tool-fingerprint')
    assert run(w.check_before_approval(db, 'old', A)) is None
    assert db.state() == 'pending'
