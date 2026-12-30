"""Real policy functions/SQL, SQLite adapter, and production API handlers over HTTP.

The adapter translates PostgreSQL syntax, never the WHERE predicates. Count
reservations execute actual UPDATE RETURNING statements, including the race test.
No production DB or migration is touched.
"""
from __future__ import annotations

import asyncio
import ast
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import sys
from types import ModuleType, SimpleNamespace
from typing import List, Literal, Optional
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, HTTPException
import httpx
from pydantic import BaseModel, Field
import pytest

from app.services import session_auto_approve_policy as policy

TENANT = '00000000-0000-0000-0000-000000000001'
OTHER_TENANT = '00000000-0000-0000-0000-000000000002'
SESSION = '00000000-0000-0000-0000-000000000003'
OTHER_SESSION = '00000000-0000-0000-0000-000000000004'
NOW = 2000000000.0


def run(coro):
    return asyncio.run(coro)


class DB:
    def __init__(self):
        self.db = sqlite3.connect(':memory:', isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.create_function('now', 0, lambda: NOW)
        self.db.create_function('gen_random_uuid', 0, lambda: str(uuid4()))
        self.db.executescript('''
        CREATE TABLE session_auto_approve_policies (
            id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()), tenant_id TEXT, session_id TEXT,
            enabled BOOL, expires_at REAL, max_count INT, used_count INT DEFAULT 0,
            excluded_categories TEXT, created_by TEXT, created_at REAL DEFAULT (now()),
            disabled_at REAL, disabled_reason TEXT, UNIQUE(tenant_id,session_id));
        CREATE TABLE agent_permission_requests (
            id TEXT PRIMARY KEY, tenant_id TEXT, requested_by TEXT, decision TEXT,
            action_type TEXT, gate_source TEXT, risk_level TEXT, tier TEXT,
            approval_scope TEXT, action_summary TEXT DEFAULT 'ordinary', reason TEXT DEFAULT '',
            expires_at REAL, decided_by TEXT, decided_at REAL, updated_at REAL, created_at REAL DEFAULT (now()));
        CREATE TABLE chat_sessions (id TEXT, tenant_id TEXT, message_count INT DEFAULT 0, updated_at REAL);
        CREATE TABLE chat_messages (session_id TEXT, tenant_id TEXT, role TEXT, content TEXT, intent TEXT, attachments TEXT, idempotency_key TEXT UNIQUE);
        CREATE TABLE chat_deferred_reactions (
            id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()), session_id TEXT, system_message TEXT, dedupe_key TEXT);
        CREATE TABLE pipeline_jobs (job_id TEXT, tenant_id TEXT, instruction TEXT);
        ''')
        self.db.execute('INSERT INTO chat_sessions (id, tenant_id) VALUES (?,?)', (SESSION, TENANT))
        self.lock = asyncio.Lock()
        self.transaction_owner = None
        self.fail_approval = False
        self.failed_queue_card = None

    def query(self, sql, args):
        if self.fail_approval and "SET decision='approved'" in sql:
            raise RuntimeError('simulated card write failure')
        if self.failed_queue_card and 'INSERT INTO chat_deferred_reactions' in sql and self.failed_queue_card in args[3]:
            raise RuntimeError('simulated reaction write failure')
        sql = re.sub(r'::(?:uuid|int|text|jsonb|boolean)(?:\[\])?', '', sql)
        sql = sql.replace('ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING', 'ON CONFLICT (idempotency_key) DO NOTHING')
        sql = sql.replace("jsonb_set(approval_scope, '{approval_execution}', $5)",
                          "json_set(approval_scope, '$.approval_execution', json($5))")
        sql = sql.replace("approval_scope - 'handoff_pipeline_target'",
                          "json_remove(approval_scope, '$.handoff_pipeline_target')")
        sql = sql.replace("jsonb_set(CASE", "json_set(CASE").replace(
            "'{policy_review}', $6", "'$.policy_review', json($6)")
        sql = sql.replace("->>'direct_allowed' = 'true'", "->>'direct_allowed' = 1")
        sql = sql.replace(' FOR UPDATE', '')
        sql = sql.replace('make_interval(hours => $4)', '($4 * 3600)')
        sql = re.sub(r'\$(\d+)', r':p\1', sql)
        values = {f'p{i}': json.dumps(v) if isinstance(v, list) else str(v) if isinstance(v, UUID) else v
                  for i, v in enumerate(args, 1)}
        return self.db.execute(sql, values)

    async def execute(self, sql, *args):
        self.query(sql, args)

    async def fetchrow(self, sql, *args):
        # Allow tasks to race at the statement boundary. The SQL WHERE, not
        # a Python stub of used_count, decides whether a reservation succeeds.
        await asyncio.sleep(0)
        row = self.query(sql, args).fetchone()
        if row is None:
            return None
        result = dict(row)
        if 'excluded_categories' in result:
            result['excluded_categories'] = json.loads(result['excluded_categories'])
            for key in ('expires_at', 'created_at', 'disabled_at'):
                if result.get(key) is not None:
                    result[key] = datetime.fromtimestamp(result[key], timezone.utc)
        return result

    async def fetchval(self, sql, *args):
        row = await self.fetchrow(sql, *args)
        return next(iter(row.values())) if row else None

    async def fetch(self, sql, *args):
        return [dict(row) for row in self.query(sql, args).fetchall()]

    @asynccontextmanager
    async def transaction(self):
        task = asyncio.current_task()
        nested = self.transaction_owner is task
        if not nested:
            await self.lock.acquire()
            self.transaction_owner = task
        self.db.execute('SAVEPOINT nested' if nested else 'BEGIN')
        try:
            yield
            self.db.execute('RELEASE SAVEPOINT nested' if nested else 'COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK TO SAVEPOINT nested' if nested else 'ROLLBACK')
            if nested:
                self.db.execute('RELEASE SAVEPOINT nested')
            raise
        finally:
            if not nested:
                self.transaction_owner = None
                self.lock.release()

    @asynccontextmanager
    async def acquire(self):
        yield self

    def grant(self, tenant=TENANT, session=SESSION, used=0, expires=NOW+3600, excluded=None, max_count=20):
        id = str(uuid4())
        self.db.execute('''INSERT INTO session_auto_approve_policies
            (id,tenant_id,session_id,enabled,expires_at,max_count,used_count,excluded_categories,created_by)
            VALUES(?,?,?,true,?,?,?,?,?)''',
            (id, tenant, session, expires, max_count, used,
             json.dumps(excluded or list(policy.DEFAULT_EXCLUSIONS)), 'ceo'))
        return id

    def card(self, tenant=TENANT, session=SESSION, action='read_file', gate='general', risk='low', scope=None):
        id = str(uuid4())
        self.db.execute('''INSERT INTO agent_permission_requests
            (id,tenant_id,requested_by,decision,action_type,gate_source,risk_level,tier,approval_scope,expires_at)
            VALUES(?,?,?,'pending',?,?,?,'approve',?,?)''',
            (id, tenant, session, action, gate, risk, json.dumps(scope or {}), NOW+86400))
        return id

    def state(self, id):
        return dict(self.db.execute('SELECT * FROM agent_permission_requests WHERE id=?', (id,)).fetchone())

    def grant_state(self, id):
        return dict(self.db.execute('SELECT * FROM session_auto_approve_policies WHERE id=?', (id,)).fetchone())


def test_a_valid_policy_approves_card():
    db = DB()
    grant = db.grant()
    card = db.card(action='next_step', gate='next_step', scope={'policy_tool': 'read_file', 'target': {'id': 'original'}})
    assert run(policy.apply_policy(db, card, TENANT, SESSION))['decision'] == 'approved'
    state = db.state(card)
    assert state['decided_by'] == 'policy:' + grant
    assert state['reason'] == ' 자동승인(정책:read_only)'
    assert json.loads(state['approval_scope'])['target'] == {'id': 'original'}
    assert db.grant_state(grant)['used_count'] == 1
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    assert db.grant_state(grant)['used_count'] == 1


@pytest.mark.parametrize(('action', 'gate', 'scope'), [
    ('deploy_safe', 'general', {}),
    ('db_safe_write', 'general', {}),
    ('read_file', 'live_trading', {}),
    ('read_file', 'general', {'estimated_cost_usd': 5.01}),
    ('send_email', 'general', {}),
], ids=['deploy', 'database', 'live-trading', 'cost', 'external-send'])
def test_b_excluded_cards_stay_pending(action, gate, scope):
    db = DB()
    grant = db.grant()
    card = db.card(action=action, gate=gate, scope=scope)
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    assert db.state(card)['decision'] == 'pending'
    assert db.grant_state(grant)['used_count'] == 0


@pytest.mark.parametrize(('action', 'gate', 'scope'), [
    ('run_remote_command', 'general', {}), ('next_step', 'next_step', {}),
    ('read_file', 'unrecognized', {}), ('read_file', 'general', {'estimated_cost_usd': 'NaN'}),
    ('next_step', 'next_step', {'policy_tool': 'run_remote_command'}),
])
def test_c_unknown_structure_stays_pending(action, gate, scope):
    db = DB()
    db.grant()
    card = db.card(action=action, gate=gate, scope=scope)
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    assert db.state(card)['decision'] == 'pending'


@pytest.mark.parametrize(('used', 'expires', 'reason'), [(0, NOW-1, 'expired'), (20, NOW+10, 'count_exhausted')])
def test_d_spent_policy_is_disabled(used, expires, reason):
    db = DB()
    grant = db.grant(used=used, expires=expires)
    card = db.card()
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    assert db.state(card)['decision'] == 'pending'
    assert not db.grant_state(grant)['enabled']
    assert db.grant_state(grant)['disabled_reason'] == reason


def test_unlimited_policy_approves_more_than_100_cards():
    db = DB()
    grant = db.grant(max_count=None)
    for _ in range(101):
        card = db.card()
        assert run(policy.apply_policy(db, card, TENANT, SESSION))['decision'] == 'approved'

    assert db.grant_state(grant)['disabled_reason'] is None
    result = run(policy.read_policy(db, TENANT, SESSION))
    assert result['enabled'] is True
    assert result['used_count'] == 101
    assert result['unlimited'] is True
    assert result['remaining_count'] is None


def test_unlimited_policy_expires():
    db = DB()
    grant = db.grant(max_count=None, used=101, expires=NOW-1)
    card = db.card()
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    assert db.state(card)['decision'] == 'pending'
    assert db.grant_state(grant)['disabled_reason'] == 'expired'
    result = run(policy.read_policy(db, TENANT, SESSION))
    assert result['enabled'] is False
    assert result['unlimited'] is True
    assert result['remaining_count'] is None


def test_e_two_requests_one_remaining():
    db = DB()
    grant = db.grant(used=19)
    cards = [db.card(), db.card()]

    async def race():
        return await asyncio.gather(*(policy.apply_policy(db, card, TENANT, SESSION) for card in cards))

    results = run(race())
    assert sum(row is not None for row in results) == 1
    assert sorted(db.state(card)['decision'] for card in cards) == ['approved', 'pending']
    assert db.grant_state(grant)['used_count'] == 20
    assert not db.grant_state(grant)['enabled']


def test_e_atomic_count_reservations_race():
    db = DB()
    grant = db.grant(used=19)

    async def race():
        return await asyncio.gather(*(policy.consume_policy(db, TENANT, grant) for _ in range(2)))

    assert sum(row is not None for row in run(race())) == 1
    assert db.grant_state(grant)['used_count'] == 20


@pytest.mark.parametrize(('tenant', 'session'), [(OTHER_TENANT, SESSION), (TENANT, OTHER_SESSION)])
def test_f_other_tenant_or_session_never_applies(tenant, session):
    db = DB()
    grant = db.grant(tenant=tenant, session=session)
    card = db.card()
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    assert db.state(card)['decision'] == 'pending'
    assert db.grant_state(grant)['used_count'] == 0
    assert run(policy.consume_policy(db, OTHER_TENANT if tenant == TENANT else TENANT, grant)) is None


@pytest.mark.parametrize(('tool', 'inp'), [
    ('run_remote_command', {'command': 'git push origin main --force'}),
    ('Bash', {'command': 'DROP TABLE users'}),
    ('Bash', {'command': 'truncate --all'}),
    ('query_project_database', {'query': 'TRUNCATE TABLE users'}),
    ('Write', {'file_path': '/root/.ssh/authorized_keys', 'content': 'x'}),
])
def test_g_existing_absolute_denials(tool, inp):
    from app.services.agent_hooks import pre_tool_use_hook

    db = DB()
    db.grant()
    result = run(pre_tool_use_hook({'tool_name': tool, 'tool_input': inp}))
    assert result['hookSpecificOutput']['permissionDecision'] == 'deny'


def load_chat_handlers():
    """Execute production handler ASTs, excluding unrelated model SDK startup."""
    names = {'SessionAutoApprovePolicyIn', 'put_session_auto_approve_policy',
             'get_session_auto_approve_policy', 'delete_session_auto_approve_policy', 'renew_session_auto_approve_policy', '_auto_approve_session'}
    tree = ast.parse(Path('app/routers/chat.py').read_text())
    nodes = [node for node in tree.body if isinstance(node, (ast.ClassDef, ast.AsyncFunctionDef)) and node.name in names]
    for node in nodes:
        node.decorator_list = []
    ns = dict(HTTPException=HTTPException, BaseModel=BaseModel, Field=Field, Literal=Literal, List=List, Optional=Optional,
              Depends=Depends, UUID=UUID, TenantContext=dict,
              require_tenant_admin=lambda: None, require_tenant_viewer=lambda: None,
              require_tenant_member=lambda: None,
              _NOT_FOUND=lambda name: HTTPException(status_code=404, detail=name),
              _tenant_id=lambda ctx: ctx['tenant']['id'], _user_id=lambda ctx: ctx['user']['user_id'])
    module = ast.Module(body=nodes, type_ignores=[])
    ns['__name__'] = __name__
    exec(compile(module, 'app/routers/chat.py', 'exec', dont_inherit=True), ns)
    return ns


def api_client(monkeypatch, db, user):
    import app.core.db_pool as pool

    handlers = load_chat_handlers()
    context = {'tenant': {'id': TENANT}, 'user': user}

    async def session_detail(session_id, *, tenant_id):
        return {'id': session_id} if str(session_id) == SESSION and tenant_id == TENANT else None

    handlers['svc'] = SimpleNamespace(get_session_detail=session_detail)
    monkeypatch.setattr(pool, 'get_pool', lambda: db)
    app = FastAPI()
    for verb in ['put', 'get', 'delete']:
        dep = handlers['require_tenant_admin' if verb == 'put' else 'require_tenant_viewer' if verb == 'get' else 'require_tenant_member']
        async def authenticated_context():
            return context

        app.dependency_overrides[dep] = authenticated_context
        app.add_api_route('/api/v1/chat/sessions/{session_id}/auto-approve-policy',
                          handlers[f'{verb}_session_auto_approve_policy'], methods=[verb.upper()])
    app.add_api_route('/api/v1/chat/sessions/{session_id}/auto-approve-policy/renew',
                      handlers['renew_session_auto_approve_policy'], methods=['POST'])
    class Client:
        def request(self, method, url, **kwargs):
            async def send():
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    return await client.request(method, url, **kwargs)

            return run(send())

        def put(self, url, **kwargs):
            return self.request('PUT', url, **kwargs)

        def get(self, url):
            return self.request('GET', url)

        def delete(self, url):
            return self.request('DELETE', url)

    return Client()


@pytest.mark.parametrize('user', [
    {'auth_type': 'agent', 'user_id': 'agent:1', 'is_admin': True},
    {'auth_type': 'session_token', 'user_id': SESSION, 'is_admin': True},
    {'user_id': 'system:service-api', 'is_admin': True},
    {'auth_type': 'human_session', 'user_id': 'ordinary-human', 'is_admin': False},
])
def test_h_put_rejects_non_ceo_human_auth(monkeypatch, user):
    db = DB()
    card = db.card()
    client = api_client(monkeypatch, db, user)
    response = client.put(f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy', json={})
    assert response.status_code == 403
    assert db.db.execute('SELECT count(*) FROM session_auto_approve_policies').fetchone()[0] == 0
    assert db.state(card)['decision'] == 'pending'


def test_api_human_put_get_delete_and_limits(monkeypatch):
    db = DB()
    client = api_client(monkeypatch, db, {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True})
    url = f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy'
    response = client.put(url, json={'hours': 8, 'max_count': 50})
    assert response.status_code == 200, response.text
    assert response.json()['enabled']
    assert response.json()['remaining_count'] == 50
    assert set(response.json()['excluded_categories']) == set(policy.DEFAULT_EXCLUSIONS + policy.OPT_IN_CATEGORIES)
    assert response.json()['remaining_seconds'] > 0
    assert client.put(url, json={'hours': 2}).status_code == 422
    assert client.put(url, json={'max_count': 30}).status_code == 422
    assert client.put(url, json={'max_count': 1000}).status_code == 422
    assert client.get(url).json()['remaining_count'] == 50
    assert not client.delete(url).json()['enabled']
    assert db.db.execute('SELECT disabled_reason FROM session_auto_approve_policies').fetchone()[0] == 'manual'
    assert client.get(url.replace(SESSION, OTHER_SESSION)).status_code == 404


def test_api_unlimited_policy_preserves_creation_record(monkeypatch):
    db = DB()
    client = api_client(monkeypatch, db, {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True})
    url = f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy'
    assert client.get(url).json()['unlimited'] is False
    response = client.put(url, json={'max_count': None, 'hours': 24})
    assert response.status_code == 200, response.text
    for result in (response.json(), client.get(url).json()):
        assert result['enabled'] is True
        assert result['unlimited'] is True
        assert result['max_count'] is None
        assert result['remaining_count'] is None

    grant = db.grant_state(response.json()['id'])
    assert grant['max_count'] is None
    assert grant['created_by'] == 'ceo'
    assert grant['created_at'] == NOW
    assert grant['expires_at'] == NOW + 24 * 3600
    assert client.put(url, json={'max_count': None, 'hours': 25}).status_code == 422
    assert client.delete(url).json()['enabled'] is False


def test_api_unlimited_time_and_count_approves_until_manual_delete(monkeypatch):
    db = DB()
    client = api_client(monkeypatch, db, {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True})
    url = f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy'
    assert client.get(url).json()['unlimited_time'] is False
    response = client.put(url, json={'hours': None, 'max_count': None})
    assert response.status_code == 200, response.text
    grant = response.json()
    assert db.grant_state(grant['id'])['expires_at'] is None
    for result in (grant, client.get(url).json()):
        assert result['enabled'] is True
        assert result['unlimited_time'] is True
        assert result['remaining_seconds'] is None
        assert result['remaining_count'] is None
    for _ in range(101):
        assert run(policy.apply_policy(db, db.card(), TENANT, SESSION))['decision'] == 'approved'
    run(policy.disable_spent(db, TENANT, SESSION))
    assert db.grant_state(grant['id'])['enabled']
    assert db.grant_state(grant['id'])['disabled_reason'] is None
    result = client.delete(url).json()
    assert result['enabled'] is False and result['disabled_reason'] == 'manual'
    assert result['unlimited_time'] is True and result['remaining_seconds'] is None
    card = db.card()
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    assert db.state(card)['decision'] == 'pending'


def test_unlimited_time_finite_count_still_exhausts(monkeypatch):
    db = DB()
    client = api_client(monkeypatch, db, {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True})
    url = f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy'
    grant = client.put(url, json={'hours': None, 'max_count': 20}).json()
    db.db.execute('UPDATE session_auto_approve_policies SET used_count=19 WHERE id=?', (grant['id'],))
    assert run(policy.apply_policy(db, db.card(), TENANT, SESSION))['decision'] == 'approved'
    result = client.get(url).json()
    assert result['enabled'] is False and result['disabled_reason'] == 'count_exhausted'
    assert result['unlimited_time'] is True and result['remaining_seconds'] is None


@pytest.mark.parametrize(('payload', 'hours'), [({}, 1), ({'hours': 1}, 1),
                                             ({'hours': 8}, 8), ({'hours': 24}, 24)])
def test_api_finite_hours_and_default(monkeypatch, payload, hours):
    db = DB()
    client = api_client(monkeypatch, db, {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True})
    url = f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy'
    response = client.put(url, json=payload)
    assert response.status_code == 200, response.text
    result = response.json()
    assert db.grant_state(result['id'])['expires_at'] == NOW + hours * 3600
    assert result['unlimited_time'] is False and result['remaining_seconds'] > 0
    assert client.put(url, json={'hours': 12}).status_code == 422


def test_unlimited_time_migration_and_card_expiry_guards():
    migration = Path('migrations/20261205_session_auto_approve_unlimited_time.sql').read_text()
    verify = Path('migrations/20261205_session_auto_approve_unlimited_time.verify.sql').read_text()
    assert 'ALTER COLUMN expires_at DROP NOT NULL' in migration
    assert "attname = 'expires_at'" in verify and 'NOT attnotnull' in verify
    source = Path('app/services/session_auto_approve_policy.py').read_text()
    assert "AND decision='pending' AND expires_at > now() FOR UPDATE" in source
    assert "AND r.decision='approved' AND r.expires_at > now()" in source


@pytest.mark.parametrize(('payload', 'limit'), [
    ({}, 20),
    ({'max_count': 20}, 20),
    ({'max_count': 50}, 50),
    ({'max_count': 100}, 100),
])
def test_api_finite_policy_still_stops_at_limit(monkeypatch, payload, limit):
    db = DB()
    client = api_client(monkeypatch, db, {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True})
    url = f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy'
    response = client.put(url, json=payload)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['max_count'] == result['remaining_count'] == limit
    assert result['unlimited'] is False

    db.db.execute('UPDATE session_auto_approve_policies SET used_count=? WHERE id=?',
                  (limit - 1, result['id']))
    assert run(policy.apply_policy(db, db.card(), TENANT, SESSION))['decision'] == 'approved'
    assert run(policy.apply_policy(db, db.card(), TENANT, SESSION)) is None
    result = client.get(url).json()
    assert result['used_count'] == limit
    assert result['remaining_count'] == 0
    assert result['enabled'] is False
    assert result['disabled_reason'] == 'count_exhausted'


def test_unlimited_count_migration_checks():
    migration = Path('migrations/20261205_session_auto_approve_unlimited_count.sql').read_text()
    assert 'ALTER COLUMN max_count DROP NOT NULL' in migration
    assert 'CHECK (max_count IS NULL OR max_count IN (20, 50, 100))' in migration
    assert 'CHECK (used_count >= 0 AND (max_count IS NULL OR used_count <= max_count))' in migration


def test_approval_failure_rolls_back_count():
    db = DB()
    grant = db.grant()
    card = db.card()
    db.fail_approval = True
    with pytest.raises(RuntimeError, match='simulated'):
        run(policy.apply_policy(db, card, TENANT, SESSION))
    assert db.grant_state(grant)['used_count'] == 0
    assert db.state(card)['decision'] == 'pending'


def test_disabled_policy_and_renewal(monkeypatch):
    db = DB()
    grant = db.grant(used=19)
    client = api_client(monkeypatch, db, {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True})
    url = f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy'
    assert client.put(url, json={'enabled': False}).status_code == 200
    pending = db.card()
    assert run(policy.apply_policy(db, pending, TENANT, SESSION)) is None
    renewed = client.put(url, json={'hours': 24, 'max_count': 100}).json()
    assert renewed['enabled'] and renewed['used_count'] == 1
    assert db.state(pending)['decided_by'] == 'policy:' + renewed['id']
    assert renewed['remaining_count'] == 99
    assert renewed['id'] != grant


def test_policy_store_failure_leaves_pending():
    db = DB()
    grant = db.grant()
    card = db.card()
    db.fail_approval = True
    assert run(policy.try_apply_policy(db, card, TENANT, SESSION)) is None
    assert db.state(card)['decision'] == 'pending'
    assert db.grant_state(grant)['used_count'] == 0


def test_custom_exclusion_and_recent_history():
    db = DB()
    grant = db.grant()
    for _ in range(12):
        card = db.card()
        run(policy.apply_policy(db, card, TENANT, SESSION))
    response = run(policy.read_policy(db, TENANT, SESSION))
    assert response['remaining_count'] == 8
    assert len(response['recent_auto_approvals']) == 10
    db.db.execute('UPDATE session_auto_approve_policies SET excluded_categories=? WHERE id=?', ('["read_only"]', grant))
    assert run(policy.apply_policy(db, db.card(), TENANT, SESSION)) is None
    assert run(policy.read_policy(db, OTHER_TENANT, SESSION))['recent_auto_approvals'] == []


def test_existing_revoke_blocks_queued_policy_action(monkeypatch):
    import app.core.db_pool as pool

    db = DB()
    db.grant()
    card = db.card()
    run(policy.apply_policy(db, card, TENANT, SESSION))
    msg = '[session_policy_approval] ' + card
    assert run(policy.reaction_reason(db, SESSION, msg)) is None
    # Invoke the existing revoke handler with its DB boundary injected.
    tree = ast.parse(Path('app/api/project_docs.py').read_text())
    node = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'approvals_revoke')
    node.decorator_list = []
    ns = dict(HTTPException=HTTPException, Depends=Depends, TenantContext=dict,
              require_tenant_member=lambda: None, _tenant_id=lambda ctx: TENANT,
              logger=SimpleNamespace(warning=lambda *a, **kw: None))
    exec(compile(ast.Module(body=[node], type_ignores=[]), 'app/api/project_docs.py', 'exec'), ns)
    monkeypatch.setattr(pool, 'get_pool', lambda: db)
    assert run(ns['approvals_revoke'](card, {}))['revoked']
    assert run(policy.reaction_reason(db, SESSION, msg)) == 'policy_approval_revoked'
    assert run(policy.reaction_reason(db, OTHER_SESSION, msg)) == 'policy_approval_revoked'
    assert run(policy.reaction_reason(db, SESSION, '[session_policy_approval] bad')) == 'invalid_policy_approval'


def test_card_producer_calls_policy_and_preserves_target(monkeypatch):
    from app.services import next_step_proposals as proposals

    inserts = []

    class Conn:
        async def fetchval(self, query, *args):
            if query.lstrip().startswith('INSERT'):
                inserts.append(args)
                return 'card-id'
            return None

    async def approve(conn, request_id, tenant_id, session_id):
        assert (request_id, tenant_id, session_id) == ('card-id', TENANT, SESSION)
        return {'decided_by': 'policy:grant'}

    monkeypatch.setattr(policy, 'try_apply_policy', approve)
    step = {'title': '소스 조회', 'detail': '', 'tool': 'read_file', 'risk': 'low', 'index': '1', 'rollback': ''}
    card = run(proposals._create_or_reuse_card(Conn(), TENANT, SESSION, step, '', '', 'AADS'))
    assert card['decision'] == 'approved'
    assert inserts[0][-2] == 'read_file'
    assert json.loads(inserts[0][-1])['kind'] == 'proposal_key'


def test_policy_proposal_is_enqueued_with_revocable_card(monkeypatch):
    from app.core import db_pool
    from app.services import next_step_proposals as proposals

    card_id = str(uuid4())
    delivered = []

    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield self

        async def fetchval(self, query, *args):
            return card_id if query.lstrip().startswith('INSERT') else None

    async def approve(*args):
        return {'decided_by': 'policy:grant'}

    async def enqueue(session_id, message, **kwargs):
        assert session_id == SESSION
        delivered.append(message)
        return {'queue_id': 'queue', 'queue_status': 'pending', 'created': True}

    # Inject only the queue boundary, avoiding unrelated model SDK imports.
    queue_module = ModuleType('app.services.chat_service')
    queue_module.enqueue_next_step_reaction = enqueue
    monkeypatch.setitem(sys.modules, 'app.services.chat_service', queue_module)
    monkeypatch.setattr(db_pool, 'get_pool', Pool)
    monkeypatch.setattr(policy, 'try_apply_policy', approve)
    result = run(proposals.propose(SESSION, [
        {'title': '소스 조회', 'tool': 'read_remote_file', 'risk': 'low'},
    ], tenant_id=TENANT, require_card=True))
    assert result['cards'] == []
    assert result['auto_fired'] == 1
    assert result['auto'][0]['approval_request_id'] == card_id
    assert result['auto'][0]['queue_id'] == 'queue'
    assert proposals.reinjected_message_reason(delivered[0]) is None
    assert '[session_policy_approval] ' + card_id in delivered[0]


def runner_scope(**overrides):
    return {
        'policy_tool_raw': 'pipeline_runner_submit',
        'policy_class_reason': 'tool=pipeline_runner_submit',
        'runner_policy': {'push_only': True, 'deploy_policy': 'push_only',
                          'mentions_migration': False, 'project': 'AADS'},
        **overrides,
    }


def write_opt_in_policy(db, *allowed, excluded=()):
    return run(policy.put_policy(db, TENANT, SESSION, 'ceo', enabled=True, hours=1, max_count=20,
                                 excluded_categories=excluded, allowed_opt_in=allowed))


@pytest.mark.parametrize('value,token,approved', [
    ('push_only (설명)', 'push_only', True),
    ('PUSH_ONLY—설명', 'push_only', True),
    ('push_only_then_deploy', 'push_only_then_deploy', False),
    ('bluegreen (push_only)', 'bluegreen', False),
])
def test_runner_submit_deploy_policy_token_controls_autoapproval(value, token, approved):
    from app.services import next_step_proposals as proposals

    db = DB()
    grant = write_opt_in_policy(db, 'runner_push_only')
    step = proposals._normalize({
        'title': '러너 작업', 'tool': 'pipeline_runner_submit',
        'tool_input': {'project': 'AADS', 'instruction': f'PUSH_ONLY:true\nDEPLOY_POLICY: {value}'},
    }, 0)
    scope = proposals._card_policy_metadata(step)
    assert scope['runner_policy']['deploy_policy'] == token
    assert scope['runner_policy']['deploy_policy_raw'] == value
    card = db.card(action='next_step', gate='next_step', scope=scope)
    result = run(policy.apply_policy(db, card, TENANT, SESSION))
    assert (result is not None) is approved
    assert db.state(card)['decision'] == ('approved' if approved else 'pending')
    assert db.grant_state(grant['id'])['used_count'] == int(approved)


@pytest.mark.parametrize('allowed', [(), ('runner_push_only',)])
def test_runner_push_only_requires_opt_in(allowed):
    db = DB()
    grant = write_opt_in_policy(db, *allowed)
    card = db.card(action='next_step', gate='next_step', scope=runner_scope(estimated_cost_usd='5'))
    assert policy.excluded_category(db.state(card)) == 'runner_push_only'
    assert db.grant_state(grant['id'])['excluded_categories'] == json.dumps(sorted(
        set(policy.DEFAULT_EXCLUSIONS + policy.OPT_IN_CATEGORIES + ('opt_in:v2',)) - set(allowed)
    ))
    assert bool(run(policy.apply_policy(db, card, TENANT, SESSION))) == bool(allowed)
    assert db.state(card)['decision'] == ('approved' if allowed else 'pending')
    assert db.grant_state(grant['id'])['used_count'] == int(bool(allowed))


@pytest.mark.parametrize('runner_fields,scope_fields,risk', [
    ({'push_only': False}, {}, 'low'),
    ({'deploy_policy': 'bluegreen'}, {}, 'low'),
    ({'mentions_migration': True}, {}, 'low'),
    ({}, {'policy_class_reason': 'approval_gate'}, 'low'),
    ({}, {'policy_class_reason': 'live_trading:주문'}, 'low'),
    ({}, {'policy_class_reason': 'goal_state_change'}, 'low'),
    ({}, {}, 'critical'),
    ({}, {'estimated_cost_usd': '5.01'}, 'low'),
])
def test_runner_push_only_rejects_out_of_scope_cards(runner_fields, scope_fields, risk):
    db = DB()
    grant = write_opt_in_policy(db, 'runner_push_only')
    scope = runner_scope(**scope_fields)
    scope['runner_policy'].update(runner_fields)
    card = db.card(action='next_step', gate='next_step', scope=scope, risk=risk)
    assert policy.excluded_category(db.state(card)) == 'unknown'
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    assert db.state(card)['decision'] == 'pending'
    assert db.grant_state(grant['id'])['used_count'] == 0


def test_runner_push_only_ignores_summary_declarations():
    db = DB()
    write_opt_in_policy(db, 'runner_push_only')
    card = db.card(action='next_step', gate='next_step', scope=runner_scope(runner_policy={}))
    db.db.execute('UPDATE agent_permission_requests SET action_summary=? WHERE id=?',
                  ('PUSH_ONLY:true\nDEPLOY_POLICY: push_only', card))
    assert policy.excluded_category(db.state(card)) == 'unknown'
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None


@pytest.mark.parametrize('approval_requested', [False, True])
def test_doc_draft_rejects_approval_requests(approval_requested):
    db = DB()
    write_opt_in_policy(db, 'doc_draft')
    scope = {'policy_tool_raw': 'canonical_document_register',
             'policy_class_reason': 'tool=canonical_document_register',
             'doc_policy': {'draft': True, 'approval_requested': approval_requested}}
    card = db.card(action='next_step', gate='next_step', scope=scope, risk='medium')
    assert policy.excluded_category(db.state(card)) == ('unknown' if approval_requested else 'doc_draft')
    assert bool(run(policy.apply_policy(db, card, TENANT, SESSION))) is (not approval_requested)


def test_legacy_policy_excludes_both_opt_in_categories():
    db = DB()
    grant = db.grant()
    for scope, category in [
        (runner_scope(), 'runner_push_only'),
        ({'policy_tool_raw': 'canonical_document_register',
          'policy_class_reason': 'tool=canonical_document_register',
          'doc_policy': {'draft': True, 'approval_requested': False}}, 'doc_draft'),
    ]:
        card = db.card(action='next_step', gate='next_step', scope=scope)
        assert policy.excluded_category(db.state(card)) == category
        assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    assert run(policy.read_policy(db, TENANT, SESSION))['allowed_opt_in'] == []
    assert db.grant_state(grant)['used_count'] == 0


def test_v1_opt_in_cannot_remove_default_exclusions():
    db = DB()
    grant = db.grant(excluded=['opt_in:v1'])
    response = run(policy.read_policy(db, TENANT, SESSION))
    assert response['excluded_categories'] == []
    assert response['allowed_opt_in'] == ['runner_push_only', 'doc_draft']
    assert response['allowed_categories'] == ['runner_push_only', 'doc_draft']
    assert not response['allow_all']
    for action in policy.DEFAULT_EXCLUSIONS:
        scope = {'estimated_cost_usd': 6} if action == 'cost_over_5' else {}
        card = db.card(action=action, gate=action, scope=scope)
        assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    assert db.grant_state(grant)['used_count'] == 0
    runner = db.card(action='next_step', gate='next_step', scope=runner_scope())
    assert run(policy.apply_policy(db, runner, TENANT, SESSION))['decision'] == 'approved'


def test_api_reports_opt_in_categories_and_hides_marker(monkeypatch):
    db = DB()
    client = api_client(monkeypatch, db, {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True})
    url = f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy'
    assert client.get(url).json()['allowed_opt_in'] == []
    assert client.put(url, json={'allowed_opt_in': ['unknown']}).status_code == 422
    response = client.put(url, json={'allowed_opt_in': list(policy.OPT_IN_CATEGORIES),
                                    'excluded_categories': ['doc_draft']})
    assert response.status_code == 200, response.text
    for result in (response.json(), client.get(url).json()):
        assert result['available_opt_in_categories'] == list(policy.OPT_IN_CATEGORIES)
        assert result['allowed_opt_in'] == ['runner_push_only', 'goal_work_registration', 'goal_state_verified']
        assert set(result['excluded_categories']) == set(policy.DEFAULT_EXCLUSIONS + ('doc_draft',))
    assert client.put(url, json={}).json()['allowed_opt_in'] == []


def test_v2_selective_policy_and_read_fields(monkeypatch):
    db = DB()
    client = api_client(monkeypatch, db, {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True})
    url = f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy'
    assert client.get(url).json()['allowed_categories'] == []
    response = client.put(url, json={'allowed_opt_in': ['production_deploy']})
    assert response.status_code == 200, response.text
    grant = response.json()
    for result in (grant, client.get(url).json()):
        assert result['allowed_categories'] == ['production_deploy']
        assert result['allowed_opt_in'] == []
        assert result['allow_all'] is False
        assert set(result['excluded_categories']) == (
            set(policy.DEFAULT_EXCLUSIONS + policy.OPT_IN_CATEGORIES) - {'production_deploy'}
        )
        selectable = result['selectable_categories']
        assert len(selectable) == 9
        assert {item['key']: item['risk'] for item in selectable} == {
            'production_deploy': 'high', 'db_write': 'high', 'live_trading': 'high',
            'cost_over_5': 'high', 'external_send': 'high',
            'runner_push_only': 'medium', 'doc_draft': 'medium', 'goal_work_registration': 'medium',
            'goal_state_verified': 'high',
        }
        assert {'key': 'goal_work_registration', 'label': '목표 업무 등록', 'risk': 'medium'} in selectable
        assert all(re.search(r'[가-힣]', item['label']) for item in selectable)

    approved = db.card(action='deploy_safe', risk='low')
    db.db.execute('UPDATE agent_permission_requests SET reason=? WHERE id=?', ('기존 사유', approved))
    row = run(policy.apply_policy(db, approved, TENANT, SESSION))
    assert row['decision'] == 'approved'
    assert row['reason'] == '기존 사유 자동승인(정책:production_deploy)'
    for card in [
        db.card(action='deploy_safe', risk='high'),
        db.card(action='deploy_safe', risk='critical'),
        db.card(action='deploy_safe', scope={'estimated_cost_usd': 6}),
        db.card(action='db_safe_write'),
    ]:
        assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
        assert db.state(card)['decision'] == 'pending'
    assert db.grant_state(grant['id'])['used_count'] == 1


def test_allow_all_approves_seven_categories_and_keeps_unknown_pending(monkeypatch):
    db = DB()
    client = api_client(monkeypatch, db, {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True})
    url = f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy'
    response = client.put(url, json={'allow_all': True, 'excluded_categories': ['external_send', 'read_only']})
    assert response.status_code == 200, response.text
    grant = client.get(url).json()
    assert grant['allow_all'] is True
    assert set(grant['allowed_categories']) == set(policy.DEFAULT_EXCLUSIONS + policy.OPT_IN_CATEGORIES)
    assert grant['excluded_categories'] == ['read_only']
    assert set(json.loads(db.grant_state(grant['id'])['excluded_categories'])) == {
        policy._GOAL_WORK_OPT_IN_MARKER, policy._GOAL_STATE_OPT_IN_MARKER, policy.OPT_IN_V2_MARKER, 'read_only',
    }

    for category, card in [
        ('production_deploy', db.card(action='deploy_safe')),
        ('db_write', db.card(action='db_safe_write')),
        ('live_trading', db.card(action='kis_order', gate='live_trading', risk='medium')),
        ('cost_over_5', db.card(action='paid_action', scope={'estimated_cost_usd': '6.25'})),
        ('external_send', db.card(action='send_email')),
        ('runner_push_only', db.card(action='next_step', gate='next_step', scope=runner_scope())),
        ('doc_draft', db.card(action='next_step', gate='next_step', scope={
            'policy_tool_raw': 'canonical_document_register',
            'policy_class_reason': 'tool=canonical_document_register',
            'doc_policy': {'draft': True, 'approval_requested': False},
        })),
    ]:
        row = run(policy.apply_policy(db, card, TENANT, SESSION))
        assert row['decision'] == 'approved'
        assert row['reason'] == f' 자동승인(정책:{category})'
    for card in [
        db.card(action='run_remote_command'),
        db.card(action='run_remote_command', scope={'estimated_cost_usd': 6}),
        db.card(action='kis_order', gate='live_trading', risk='high'),
        db.card(),
    ]:
        assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
        assert db.state(card)['decision'] == 'pending'
    assert db.grant_state(grant['id'])['used_count'] == 7


def test_v2_special_category_requires_approve_tier():
    db = DB()
    grant = write_opt_in_policy(db, 'production_deploy')
    card = db.card(action='deploy_safe')
    db.db.execute('UPDATE agent_permission_requests SET tier=? WHERE id=?', ('notify', card))
    assert policy.excluded_category(db.state(card)) == 'unknown'
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    assert db.state(card)['decision'] == 'pending'
    assert db.grant_state(grant['id'])['used_count'] == 0


@pytest.mark.parametrize('estimate', [None, -1, 'invalid', 'NaN', 'Infinity', True])
def test_cost_opt_in_rejects_invalid_estimates(estimate):
    db = DB()
    grant = write_opt_in_policy(db, 'cost_over_5')
    card = db.card(action='paid_action', scope={'estimated_cost_usd': estimate})
    assert policy.excluded_category(db.state(card)) == 'unknown'
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    assert db.state(card)['decision'] == 'pending'
    assert db.grant_state(grant['id'])['used_count'] == 0


@pytest.mark.parametrize('tool,reason,category', [
    ('pipeline_runner_approve', 'deploy_restart', 'production_deploy'),
    ('db_safe_write', 'tool=db_safe_write', 'db_write'),
    ('deploy_safe', 'tool=deploy_safe', 'production_deploy'),
    ('', 'db_write', 'db_write'),
    ('db_write', 'destructive_or_db_write', 'db_write'),
    ('', 'cost_payment', 'cost_over_5'),
])
@pytest.mark.parametrize('mode', ['all', 'selective', 'default', 'legacy'])
def test_high_next_step_requires_explicit_category(tool, reason, category, mode):
    db = DB()
    if mode == 'legacy':
        grant_id = db.grant()
    else:
        grant = run(policy.put_policy(
            db, TENANT, SESSION, 'ceo', enabled=True, hours=1, max_count=50,
            excluded_categories=['read_only'], allowed_opt_in=[category] if mode == 'selective' else [],
            allow_all=mode == 'all',
        ))
        grant_id = grant['id']
    scope = {'policy_tool': '', 'policy_tool_raw': tool, 'policy_class_reason': reason}
    card = db.card(action='next_step', gate='next_step', risk='high', scope=scope)
    assert policy.excluded_category(db.state(card)) == category
    result = run(policy.apply_policy(db, card, TENANT, SESSION))
    approved = mode in {'all', 'selective'}
    if approved:
        assert result['reason'] == f' 자동승인(정책:{category})'
    assert db.state(card)['decision'] == ('approved' if approved else 'pending')
    assert db.grant_state(grant_id)['used_count'] == int(approved)


@pytest.mark.parametrize('tool,reason,risk', [
    ('pipeline_runner_approve', 'live_trading:주문', 'high'),
    ('deploy_safe', 'approval_gate', 'high'),
    ('db_safe_write', 'destructive_delete', 'high'),
    ('deploy_safe', 'deploy_restart', 'critical'),
    ('db_safe_write', 'credentials', 'high'),
    ('db_safe_write', 'goal_state_change', 'high'),
    ('deploy_safe', 'goal_state_change', 'high'),
    ('deploy_safe', 'process_stop', 'high'),
    ('', 'destructive_or_db_write', 'high'),
    ('pipeline_runner_approve', 'runner_non_approval', 'high'),
    ('deploy_safe', None, 'high'),
    ('db_safe_write', 'destructive_delete', 'low'),
    *((tool, 'deploy_restart', 'high') for tool in (
        'write_remote_file', 'patch_remote_file', 'run_remote_command', 'pc_execute', 'device_command',
    )),
])
@pytest.mark.parametrize('hours,max_count', [(1, 50), (None, None)])
def test_high_next_step_unknown_stays_pending_with_allow_all(tool, reason, risk, hours, max_count):
    db = DB()
    grant = run(policy.put_policy(db, TENANT, SESSION, 'ceo', enabled=True, hours=1, max_count=50,
                                  excluded_categories=[], allow_all=True))
    if hours is None and max_count is None:
        # Pre-existing unlimited grants still enforce the same execution checks.
        db.db.execute('UPDATE session_auto_approve_policies SET expires_at=NULL, max_count=NULL WHERE id=?',
                      (grant['id'],))
    scope = {'policy_tool': 'deploy_safe', 'policy_tool_raw': tool}
    if reason is not None:
        scope['policy_class_reason'] = reason
    card = db.card(action='next_step', gate='next_step', risk=risk, scope=scope)
    db.db.execute('UPDATE agent_permission_requests SET action_summary=? WHERE id=?', ('운영 배포', card))
    assert policy.excluded_category(db.state(card)) == 'unknown'
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    assert db.state(card)['decision'] == 'pending'
    assert db.grant_state(grant['id'])['used_count'] == 0


@pytest.mark.parametrize('instruction,job_tenant,category', [
    ('PUSH_ONLY:true\nDEPLOY_POLICY: push_only', TENANT, 'runner_push_only'),
    ('DEPLOY_POLICY: push_only', TENANT, 'runner_push_only'),
    ('DEPLOY_POLICY: bluegreen', TENANT, 'production_deploy'),
    ('PUSH_ONLY:true\nDEPLOY_POLICY: push_only', OTHER_TENANT, 'production_deploy'),
    (None, TENANT, 'production_deploy'),
])
def test_runner_approval_uses_tenant_job_policy(instruction, job_tenant, category):
    from app.services import next_step_proposals as proposals

    db = DB()
    job_id = 'runner-12345678'
    if instruction is not None:
        db.db.execute('INSERT INTO pipeline_jobs VALUES (?, ?, ?)', (job_id, job_tenant, instruction))
    grant = write_opt_in_policy(db, 'runner_push_only')

    class CardConn:
        async def fetchval(self, sql, *args):
            if 'INSERT INTO agent_permission_requests' in sql:
                return db.card(action=args[2], gate=args[6], risk=args[4], scope=json.loads(args[8]))
            return await db.fetchval(sql, *args) if 'FROM pipeline_jobs' in sql else None

        def __getattr__(self, name):
            return getattr(db, name)

    step = proposals._normalize({'title': '러너 승인', 'tool': 'pipeline_runner_approve', 'tool_input': {
        'job_id': job_id, 'instruction': 'PUSH_ONLY:true\nDEPLOY_POLICY: push_only',
    }}, 0)
    card = run(proposals._create_or_reuse_card(CardConn(), TENANT, SESSION, step, '', '', 'AADS'))
    assert step['risk'] == 'high'
    assert policy.excluded_category(db.state(card['id'])) == category
    approved = category == 'runner_push_only'
    assert db.state(card['id'])['decision'] == ('approved' if approved else 'pending')
    assert db.grant_state(grant['id'])['used_count'] == int(approved)
    if approved:
        message = policy.REACTION_MARKER + card['id']
        assert run(policy.reaction_reason(db, SESSION, message, next_step_reason=step['reason'])) is None
        db.db.execute('UPDATE pipeline_jobs SET instruction=? WHERE job_id=?', ('DEPLOY_POLICY: bluegreen', job_id))
        assert run(policy.reaction_reason(db, SESSION, message, next_step_reason=step['reason'])) == (
            'runner_approval_policy_changed'
        )


def test_queued_high_next_step_requires_a_matching_live_approval():
    db = DB()
    write_opt_in_policy(db, 'db_write')
    scope = {'policy_tool_raw': 'db_safe_write', 'policy_class_reason': 'tool=db_safe_write'}
    card = db.card(action='next_step', gate='next_step', risk='high', scope=scope)
    assert run(policy.apply_policy(db, card, TENANT, SESSION))['decision'] == 'approved'
    message = policy.REACTION_MARKER + card
    assert run(policy.reaction_reason(db, SESSION, message, next_step_reason='tool=db_safe_write')) is None
    assert run(policy.reaction_reason(db, SESSION, message, next_step_reason='credentials')) == 'credentials'
    assert run(policy.reaction_reason(db, SESSION, message, next_step_reason='deploy_restart')) == 'deploy_restart'
    db.db.execute('UPDATE agent_permission_requests SET decision=? WHERE id=?', ('revoked', card))
    assert run(policy.reaction_reason(db, SESSION, message, next_step_reason='tool=db_safe_write')) == (
        'policy_approval_revoked'
    )


@pytest.mark.parametrize('revoked', [False, True])
def test_deferred_high_next_step_uses_policy_decision(monkeypatch, revoked):
    from unittest.mock import AsyncMock

    from app.services import next_step_proposals as proposals
    from tests.unit.test_deferred_reaction_stale_jobs import _patch, _QueueFakes

    db = DB()
    write_opt_in_policy(db, 'production_deploy')
    scope = {'policy_tool_raw': 'deploy_safe', 'policy_class_reason': 'deploy_restart'}
    card = db.card(action='next_step', gate='next_step', risk='high', scope=scope)
    assert run(policy.apply_policy(db, card, TENANT, SESSION))['decision'] == 'approved'
    if revoked:
        db.db.execute('UPDATE agent_permission_requests SET decision=? WHERE id=?', ('revoked', card))
    message = policy.REACTION_MARKER + card + '\n[다음단계 1] 운영 배포\n\n이 항목을 실제로 실행하세요.'
    message += '\n' + proposals.NEXT_STEP_METADATA_PREFIX + json.dumps({'risk': 'high', 'tool': 'deploy_safe'})
    fakes = _QueueFakes(message, 'next_step:auto:session:proposal', [])
    service, trigger = _patch(monkeypatch, fakes)
    fake_pool = fakes.pool()

    class Pool:
        def acquire(self):
            conn = fake_pool.acquire()
            original_fetch = conn.fetch

            async def fetch(sql, *args):
                rows = await original_fetch(sql, *args)
                for row in rows:
                    row.update(session_id=SESSION, system_message=message)
                return rows

            conn.fetch = fetch
            conn.fetchrow = db.fetchrow
            return conn

    monkeypatch.setattr(service, 'get_pool', Pool)
    return_to_card = AsyncMock(return_value={'id': 'replacement'})
    monkeypatch.setattr(proposals, 'return_to_card', return_to_card)
    assert run(service._process_deferred_reactions_once()) == int(not revoked)
    if revoked:
        trigger.assert_not_awaited()
        return_to_card.assert_awaited_once_with(SESSION, message, 'policy_approval_revoked')
    else:
        trigger.assert_awaited_once()
        return_to_card.assert_not_awaited()


@pytest.mark.parametrize('title,sql,reason', [
    ('DB 정정', 'UPDATE widgets SET status = 1', 'tool=db_safe_write'),
    ('DB 정정', '/* comment */ DELETE FROM widgets', 'destructive_delete'),
    ('승인 게이트 설정 변경', 'UPDATE widgets SET status = 1', 'approval_gate'),
    ('실매매 설정 변경', 'UPDATE widgets SET status = 1', 'live_trading:실매매'),
    ('DB 자격증명 교체', 'UPDATE widgets SET status = 1', 'credentials'),
])
def test_db_write_tool_preserves_protected_reasons(title, sql, reason):
    from app.services import next_step_proposals as proposals

    step = proposals._normalize({'title': title, 'tool': 'db_safe_write', 'tool_input': {'sql': sql}}, 0)
    assert step['reason'] == reason


@pytest.mark.parametrize('title,policy_reason', [
    ('마이그레이션 적용', 'db_write'),
    ('git push --force', 'force_push'),
])
def test_policy_metadata_distinguishes_migrations_from_force_push(title, policy_reason):
    from app.services import next_step_proposals as proposals

    step = proposals._normalize({'title': title}, 0)
    assert proposals._card_policy_metadata(step)['policy_class_reason'] == policy_reason
def test_last_policy_reservation_stays_enabled_while_direct_card_is_pending():
    db = DB()
    grant = run(policy.put_policy(
        db, TENANT, SESSION, 'ceo', enabled=True, hours=1, max_count=1,
        excluded_categories=[], allowed_opt_in=['doc_draft'],
    ))
    scope = {"policy_tool_raw": "canonical_document_register",
             "policy_class_reason": "tool=canonical_document_register",
             "doc_policy": {"draft": True, "approval_requested": False},
             "exec_tool": "canonical_document_register"}
    card = db.card(action='next_step', gate='next_step', scope=scope)
    approved = run(policy.apply_policy(db, card, TENANT, SESSION))
    assert approved['decided_by'] == f"policy:{grant['id']}"
    assert json.loads(approved['approval_scope'])['approval_execution'] == {
        'status': 'pending', 'direct_allowed': True, 'attempt_count': 0,
    }
    assert db.grant_state(grant['id'])['enabled']
    assert run(policy.apply_policy(db, db.card(), TENANT, SESSION)) is None
    db.db.execute("UPDATE agent_permission_requests SET approval_scope = json_set("
                  "approval_scope, '$.approval_execution.status', 'done') WHERE id = ?", (card,))
    run(policy.disable_spent(db, TENANT, SESSION))
    assert db.grant_state(grant['id'])['disabled_reason'] == 'count_exhausted'


@pytest.mark.parametrize('tool,reason,category', [
    ('deploy_safe', 'deploy_restart', 'production_deploy'),
    ('work_item_bind_job', 'goal_state_change', 'goal_work_registration'),
])
def test_human_put_retroactively_dispatches_only_matching_live_pending_cards(monkeypatch, tool, reason, category):
    from app.services import next_step_proposals as proposals

    db = DB()
    client = api_client(monkeypatch, db, {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True})
    queue_module = ModuleType('app.services.chat_service')
    queue_module._safe_reaction_message = lambda sid, prompt: prompt + 'guard suffix'
    monkeypatch.setitem(sys.modules, 'app.services.chat_service', queue_module)
    url = f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy'
    scope = {'policy_tool_raw': tool, 'policy_class_reason': reason}
    if tool == 'work_item_bind_job':
        scope['tool_input'] = {'job_id': 'runner-12345678', 'work_item_id': str(uuid4())}
    newest, failed, oldest = [db.card(action='next_step', gate='next_step', risk='high', scope=scope)
                              for _ in range(3)]
    for index, card in enumerate((oldest, failed, newest)):
        db.db.execute('UPDATE agent_permission_requests SET created_at=?, action_summary=? WHERE id=?',
                      (NOW - 3 + index, f'[다음단계 1] 실행 도구 {tool}', card))
    db.failed_queue_card = failed
    other_tenant = db.card(tenant=OTHER_TENANT)
    other_session = db.card(session=OTHER_SESSION)
    expired, rejected = db.card(), db.card()
    db.db.execute('UPDATE agent_permission_requests SET expires_at=? WHERE id=?', (NOW, expired))
    db.db.execute("UPDATE agent_permission_requests SET decision='rejected' WHERE id=?", (rejected,))
    direct = db.card(action='next_step', gate='next_step', risk='medium', scope={
        'policy_tool_raw': 'canonical_document_register', 'policy_class_reason': 'tool=canonical_document_register',
        'doc_policy': {'draft': True, 'approval_requested': False}, 'exec_tool': 'canonical_document_register',
    })
    excluded = (other_tenant, other_session, expired, rejected)
    before = {card: db.state(card) for card in excluded}

    response = client.put(url, json={'allowed_opt_in': [category, 'doc_draft']})
    assert response.status_code == 200, response.text
    grant = response.json()
    assert grant['used_count'] == 3
    assert [db.state(card)['decision'] for card in (oldest, failed, newest, direct)] == [
        'approved', 'pending', 'approved', 'approved',
    ]
    assert before == {card: db.state(card) for card in excluded}
    queued = db.db.execute('SELECT * FROM chat_deferred_reactions ORDER BY rowid').fetchall()
    assert [row['dedupe_key'] for row in queued] == [f'next_step:auto:policy:{card}' for card in (oldest, newest)]
    for index, (row, card) in enumerate(zip(queued, (oldest, newest)), 1):
        assert row['session_id'] == SESSION and row['system_message'].endswith('guard suffix')
        assert row['system_message'].startswith(policy.REACTION_MARKER + card + '\n')
        checked_reason = proposals.reinjected_message_reason(row['system_message'])
        assert checked_reason == ('goal_state_change:work_item_registration' if tool == 'work_item_bind_job' else reason)
        assert run(policy.reaction_reason(db, SESSION, row['system_message'], next_step_reason=checked_reason)) is None
        if tool == 'work_item_bind_job':
            assert scope['tool_input']['work_item_id'] in row['system_message']
            assert 'goal_task_links' in row['system_message']
        review = json.loads(db.state(card)['approval_scope'])['policy_review']
        assert (review['retroactive'], review['remaining_count'], review['policy_id']) == (True, 20-index, grant['id'])
    assert 'policy_review' not in json.loads(db.state(failed)['approval_scope'])
    assert json.loads(db.state(direct)['approval_scope'])['approval_execution']['status'] == 'pending'


@pytest.mark.parametrize('max_count,limit', [(20, 20), (100, 50), (None, 50)])
def test_human_put_respects_retroactive_limit(monkeypatch, max_count, limit):
    db = DB()
    client = api_client(monkeypatch, db, {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True})
    cards = [db.card() for _ in range(55)]
    db.db.executemany('UPDATE agent_permission_requests SET created_at=? WHERE id=?', enumerate(cards))
    response = client.put(f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy', json={'max_count': max_count})
    assert response.status_code == 200, response.text
    assert response.json()['used_count'] == limit
    assert [db.state(card)['decision'] for card in cards] == ['approved']*limit + ['pending']*(55-limit)


def test_service_policy_write_and_stale_grant_do_not_approve_pending_cards():
    db = DB()
    card = db.card()
    old = write_opt_in_policy(db)
    new = write_opt_in_policy(db)
    assert old['id'] != new['id']
    assert db.state(card)['decision'] == 'pending'
    assert run(policy.apply_policy_to_pending(db, TENANT, SESSION, old))['used_count'] == 0
    assert db.state(card)['decision'] == 'pending'


@pytest.mark.parametrize('tool', policy.GOAL_WORK_TOOLS)
@pytest.mark.parametrize('mode', ['default', 'selected', 'all', 'legacy_all'])
def test_goal_work_approval_requires_opt_in_and_records_review(tool, mode):
    from app.services import next_step_proposals as proposals
    from app.services.runner_todo_sync import _handoff_evidence

    db = DB()
    grant = db.grant(excluded=[policy.OPT_IN_V2_MARKER]) if mode == 'legacy_all' else run(policy.put_policy(
        db, TENANT, SESSION, 'ceo', enabled=True, hours=1, max_count=20, excluded_categories=[],
        allow_all=mode == 'all', allowed_opt_in=[policy.GOAL_WORK_CATEGORY] if mode == 'selected' else [],
    ))['id']
    step = proposals._normalize({'title': '업무 등록', 'tool': tool, 'tool_input': {'title': '신규 업무'}}, 0)
    scope = proposals._card_policy_metadata(step)
    scope['handoff_pipeline_target'] = {'project': 'AADS', 'instruction': tool}
    card = db.card(action='next_step', gate='next_step', risk='high', scope=scope)
    assert policy.excluded_category(db.state(card)) == policy.GOAL_WORK_CATEGORY
    row = run(policy.apply_policy(db, card, TENANT, SESSION))
    if mode in ('default', 'legacy_all'):
        assert row is None
        assert db.state(card)['decision'] == 'pending'
        return
    approved = json.loads(row['approval_scope'])
    assert row['decision'] == 'approved'
    assert approved['tool_input'] == scope['tool_input']
    assert approved['policy_review'] == {
        'category': policy.GOAL_WORK_CATEGORY, 'tool': tool, 'class_reason': 'goal_state_change:work_item_registration',
        'risk': 'high', 'block_keyword_check': {'scanned_fields': ['action_summary', 'approval_scope.tool_input'],
                                               'match_count': 0},
        'policy_id': grant, 'remaining_count': 19, 'retroactive': False,
    }
    assert 'approval_execution' not in approved and 'handoff_pipeline_target' not in approved
    assert run(_handoff_evidence(None, SESSION, TENANT, tool, approved, NOW, NOW, NOW)) is None
    message = policy.REACTION_MARKER + card
    assert run(policy.reaction_reason(db, SESSION, message, next_step_reason=step['reason'])) is None
    assert run(policy.reaction_reason(db, SESSION, message, next_step_reason='live_trading:실매매')) == 'live_trading:실매매'


def test_verified_goal_state_records_effect_and_never_reinjects(monkeypatch):
    db = DB()
    grant = write_opt_in_policy(db, policy.GOAL_STATE_CATEGORY)
    target = str(uuid4())
    scope = {'policy_tool_raw': 'goal_update', 'policy_class_reason': 'goal_state_change',
             'tool_input': {'goal_id': target, 'status': 'archived'}}
    request = db.card(action='next_step', gate='next_step', risk='high', scope=scope)
    checks = {'target_id': target, 'previous_value': 'completed', 'active_runners': 0}

    async def prepare(*args):
        return policy._verified_action(scope), checks, None, SESSION

    async def finish(conn, row, tenant, session, prepared):
        assert db.state(request)['decision'] == 'approved'
        assert prepared[1] == checks
        return row

    monkeypatch.setattr(policy, '_prepare_verified_approval', prepare)
    monkeypatch.setattr(policy, '_finish_verified_approval', finish)
    row = run(policy.apply_policy(db, request, TENANT, SESSION, retroactive_policy_id=grant['id']))
    review = json.loads(row['approval_scope'])['policy_review']
    assert review['verification'] == checks and review['retroactive']
    assert db.grant_state(grant['id'])['used_count'] == 1
    assert not db.db.execute('SELECT * FROM chat_deferred_reactions').fetchall()


@pytest.mark.parametrize('text', ['취소', '보관', '완료로 확정', '완료 판정', '삭제', 'P０ 변경', '목표를 종료', 'merge milestone'])
@pytest.mark.parametrize('field', ['action_summary', 'exec_input', 'tool_input', 'exec'])
def test_goal_work_blockers_keep_card_pending(text, field):
    db = DB()
    write_opt_in_policy(db, policy.GOAL_WORK_CATEGORY, 'db_write')
    scope = {'policy_tool_raw': 'work_item_create', 'policy_class_reason': 'goal_state_change'}
    if field != 'action_summary':
        scope[field] = {'nested': [{'title': text}]}
    card = db.card(action='next_step', gate='next_step', risk='high', scope=scope)
    if field == 'action_summary':
        db.db.execute('UPDATE agent_permission_requests SET action_summary=? WHERE id=?', (text, card))
    assert policy.excluded_category(db.state(card)) == 'unknown'
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    assert db.state(card)['decision'] == 'pending'


def test_goal_work_blocker_beyond_display_truncation():
    from app.services import next_step_proposals as proposals

    db = DB()
    write_opt_in_policy(db, policy.GOAL_WORK_CATEGORY)
    tool = 'work_item_create'
    step = proposals._normalize({'title': '업무 등록', 'tool': tool, 'detail': '가'*1000 + '목표 삭제'}, 0)
    assert '목표 삭제' not in proposals._summary_of(step, '')
    card = db.card(action='next_step', gate='next_step', risk='high', scope=proposals._card_policy_metadata(step))
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None


@pytest.mark.parametrize('action,gate,risk,scope', [
    ('next_step', 'next_step', 'high',
     {'policy_tool_raw': 'db_safe_write', 'policy_class_reason': 'goal_state_change'}),
    ('kis_order', 'live_trading', 'medium', {}),
    ('send_email', 'general', 'low', {}),
])
def test_goal_work_opt_in_does_not_approve_other_categories(action, gate, risk, scope):
    db = DB()
    write_opt_in_policy(db, policy.GOAL_WORK_CATEGORY)
    card = db.card(action=action, gate=gate, risk=risk, scope=scope)
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    assert db.state(card)['decision'] == 'pending'


def test_non_human_put_does_not_invoke_retroactive_approval(monkeypatch):
    db = DB()
    calls = []

    async def retroactive(*args):
        calls.append(args)

    monkeypatch.setattr(policy, 'apply_policy_to_pending', retroactive)
    client = api_client(monkeypatch, db, {'auth_type': 'agent', 'user_id': 'agent:1', 'is_admin': True})
    response = client.put(f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy', json={'enabled': True})
    assert response.status_code == 403
    assert calls == []


def test_zero_remaining_count_does_not_retroactively_approve():
    db = DB()
    card = db.card()
    grant_id = db.grant(used=20, max_count=20)
    grant = run(policy.read_policy(db, TENANT, SESSION))
    assert grant['remaining_count'] == 0
    # Exercise the count guard independently of read_policy's spent-policy disablement.
    grant['enabled'] = True
    assert run(policy.apply_policy_to_pending(db, TENANT, SESSION, grant)) == grant
    assert db.state(card)['decision'] == 'pending'
    assert db.grant_state(grant_id)['used_count'] == 20


@pytest.mark.parametrize(('used', 'expires', 'reason'), [(0, NOW-1, 'expired'), (20, NOW+3600, 'count_exhausted')])
def test_spent_transition_posts_one_card(used, expires, reason):
    db = DB()
    grant = db.grant(used=used, expires=expires)
    run(policy.read_policy(db, TENANT, SESSION))
    run(policy.read_policy(db, TENANT, SESSION))
    cards = db.db.execute('SELECT * FROM chat_messages').fetchall()
    assert len(cards) == 1
    metadata = json.loads(cards[0]['attachments'])[0]['metadata']
    assert metadata['kind'] == 'auto_approve_expired'
    assert metadata['reason'] == reason and metadata['policy_id'] == grant
    assert metadata['disabled_at_kst'].endswith('+09:00')
    assert metadata['renew_payload']['max_count'] == 20


def test_manual_disable_creates_no_card():
    db = DB()
    db.grant()
    run(policy.delete_policy(db, TENANT, SESSION))
    assert db.db.execute('SELECT count(*) FROM chat_messages').fetchone()[0] == 0


def test_delete_serializes_with_stale_put():
    db = DB()
    old_id = db.grant()

    async def race():
        async with db.transaction():
            revoked = await policy.delete_policy(db, TENANT, SESSION)
            stale = asyncio.create_task(policy.put_policy(
                db, TENANT, SESSION, 'ceo', enabled=True, hours=1, max_count=20,
                excluded_categories=[], allowed_opt_in=['production_deploy'], expected_policy_id=old_id,
            ))
            await asyncio.sleep(0)
            assert not stale.done()
        with pytest.raises(HTTPException) as exc:
            await stale
        assert exc.value.status_code == 409
        assert db.grant_state(revoked['id'])['enabled'] == 0

    run(race())


def test_sweep_disables_spent_once_and_preserves_other_policies():
    db = DB()
    expired = db.grant(expires=NOW-1)
    spent = db.grant(session=OTHER_SESSION, used=20)
    live_session, manual_session = str(uuid4()), str(uuid4())
    live = db.grant(session=live_session)
    db.grant(session=manual_session, expires=NOW-1)
    manual = run(policy.delete_policy(db, TENANT, manual_session))['id']

    run(policy.sweep_spent_policies(db))
    assert db.grant_state(expired)['disabled_reason'] == 'expired'
    assert db.grant_state(spent)['disabled_reason'] == 'count_exhausted'
    assert db.grant_state(live)['enabled']
    assert db.grant_state(manual)['disabled_reason'] == 'manual'
    keys = {row[0] for row in db.db.execute('SELECT idempotency_key FROM chat_messages')}
    assert keys == {f'auto-approve-expired:{expired}', f'auto-approve-expired:{spent}'}
    run(policy.sweep_spent_policies(db))
    assert db.db.execute('SELECT count(*) FROM chat_messages').fetchone()[0] == 2


def test_sweep_batch_limit():
    db = DB()
    grants = [db.grant(session=str(uuid4()), expires=NOW-1) for _ in range(3)]
    run(policy.sweep_spent_policies(db, limit=2))
    assert sum(not db.grant_state(grant)['enabled'] for grant in grants) == 2
    run(policy.sweep_spent_policies(db, limit=2))
    assert all(not db.grant_state(grant)['enabled'] for grant in grants)


def test_sweep_runs_in_runner_sync_cycle(monkeypatch):
    from app.services import runner_todo_sync

    db = DB()
    expired = db.grant(expires=NOW-1)
    monkeypatch.setattr(runner_todo_sync, 'get_pool', lambda: db)
    monkeypatch.setenv('RUNNER_TODO_SYNC_ENABLED', '0')
    run(runner_todo_sync.sync_runner_todos())
    assert not db.grant_state(expired)['enabled']
    assert db.db.execute('SELECT count(*) FROM chat_messages').fetchone()[0] == 1
    run(runner_todo_sync.sync_runner_todos())
    assert db.db.execute('SELECT count(*) FROM chat_messages').fetchone()[0] == 1


def test_renew_and_already_enabled(monkeypatch):
    db = DB()
    db.grant(used=20)
    client = api_client(monkeypatch, db, {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True})
    url = f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy/renew'
    response = client.request('POST', url)
    assert response.status_code == 200, response.text
    assert response.json()['result'] == 'renewed'
    assert response.json()['policy']['enabled'] and response.json()['policy']['used_count'] == 0
    first_id = response.json()['policy']['id']
    response = client.request('POST', url)
    assert response.json()['result'] == 'already_enabled'
    assert response.json()['policy']['id'] == first_id


@pytest.mark.parametrize('expires,max_count', [(None, 20), (NOW + 3600, None), (None, None)])
@pytest.mark.parametrize('marker', [policy._ALLOW_ANY_MARKER, 'opt_in:manual:credentials', 'production_deploy'])
def test_renew_rejects_legacy_unbounded_sensitive_policy(monkeypatch, expires, max_count, marker):
    db = DB()
    exclusions = set(policy.SELECTABLE_CATEGORIES) | {policy.OPT_IN_V2_MARKER}
    if marker == 'production_deploy':
        exclusions.remove(marker)
    else:
        exclusions.add(marker)
    pid = db.grant(expires=expires, max_count=max_count, excluded=sorted(exclusions))
    client = api_client(monkeypatch, db, {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True})
    url = f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy'
    before = db.grant_state(pid)
    assert client.get(url).json()['enabled']
    assert client.request('POST', url + '/renew').json()['result'] == 'already_enabled'
    assert db.grant_state(pid) == before
    revoked = client.delete(url).json()
    assert revoked['enabled'] is False
    assert client.request('POST', url + '/renew').status_code == 422
    assert client.get(url).json() == revoked


def test_renew_rejects_agent(monkeypatch):
    db = DB()
    db.grant(used=20)
    client = api_client(monkeypatch, db, {'auth_type': 'agent', 'user_id': 'agent:1', 'is_admin': True})
    response = client.request('POST', f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy/renew')
    assert response.status_code == 403
    assert db.db.execute('SELECT count(*) FROM chat_messages').fetchone()[0] == 0


def test_manager_decide_is_explicit_human_only_and_bounded(monkeypatch):
    db = DB()
    human = {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True}
    client = api_client(monkeypatch, db, human)
    url = f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy'
    assert not client.get(url).json()['manager_decide']
    assert not client.put(url, json={'allow_any': True, 'allow_all': True}).json()['manager_decide']
    payload = {'allowed_opt_in': ['manager_decide']}
    for key in ('hours', 'max_count'):
        assert client.put(url, json={**payload, key: None}).status_code == 422
    saved = client.put(url, json=payload).json()
    assert saved['manager_decide'] and client.get(url).json()['manager_decide']
    assert saved['allowed_opt_in'] == ['manager_decide']
    assert policy.MANAGER_DECIDE_MARKER in json.loads(db.grant_state(saved['id'])['excluded_categories'])
    assert policy.MANAGER_DECIDE_MARKER not in saved['excluded_categories']
    agent = api_client(monkeypatch, db, {'auth_type': 'agent', 'user_id': 'agent:1', 'is_admin': True})
    assert agent.put(url, json={}).status_code == 403
    assert agent.delete(url).status_code == 403
    assert client.get(url).json()['manager_decide']
    assert not client.delete(url).json()['manager_decide']
    assert client.request('POST', url + '/renew').json()['policy']['manager_decide']
    assert not client.put(url, json={}).json()['manager_decide']
    assert agent.put(url, json=payload).status_code == 403


def test_last_manager_reservation_protects_direct_execution_until_finished():
    db = DB()
    grant = db.grant(used=20, excluded=[policy.MANAGER_DECIDE_MARKER])
    card = db.card(session=OTHER_SESSION, action='next_step', gate='next_step', scope={
        'manager_session_id': SESSION,
        'approval_execution': {'status': 'pending', 'direct_allowed': True},
    })
    db.db.execute("UPDATE agent_permission_requests SET decision='approved', decided_by=? WHERE id=?",
                  ('manager:' + grant, card))
    run(policy.sweep_spent_policies(db))
    assert db.grant_state(grant)['enabled']
    assert not run(policy.read_policy(db, TENANT, SESSION))['manager_decide']
    db.db.execute("UPDATE agent_permission_requests SET approval_scope=json_set("
                  "approval_scope, '$.approval_execution.status', 'done') WHERE id=?", (card,))
    run(policy.sweep_spent_policies(db))
    assert not db.grant_state(grant)['enabled']
