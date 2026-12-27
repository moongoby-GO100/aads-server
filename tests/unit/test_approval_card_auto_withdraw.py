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
from scripts import audit_card_withdraw_candidates as audit

A = '00000000-0000-0000-0000-000000000001'
B = '00000000-0000-0000-0000-000000000002'
X = 'runner-aaaaaaaa'
CHANGE = '00000000-0000-0000-0000-000000000003'
ITEM = '00000000-0000-0000-0000-000000000004'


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
          created_at INT, updated_at INT, expires_at INT, reason TEXT, approval_scope TEXT, work_key TEXT,
          gate_source TEXT, risk_level TEXT, tier TEXT, action_type TEXT, action_summary TEXT);
        CREATE TABLE pipeline_jobs(job_id TEXT, tenant_id TEXT, instruction TEXT, status TEXT,
          created_at INT, completed_at INT);
        CREATE TABLE project_document_events(tenant_id TEXT, head_id TEXT, action TEXT);
        CREATE TABLE work_item_change_sets(id TEXT, tenant_id TEXT, target_id TEXT, base_version INT, state TEXT);
        CREATE TABLE work_items(id TEXT, tenant_id TEXT, status TEXT, version INT);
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

    def card(self, id='old', tenant=A, target=None, decision='pending', created=1, key=None, *,
             scope=None, gate_source='next_step', risk_level='medium', tier='approve', action_type='next_step',
             summary='', updated=None):
        scope = {'target': target} if scope is None else scope
        self.db.execute('INSERT INTO agent_permission_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (id, tenant, decision, created, created if updated is None else updated,
                         200, '', json.dumps(scope), key, gate_source, risk_level, tier, action_type, summary))

    def job(self, job_id, tenant, instruction, status, created, completed=None):
        self.db.execute('INSERT INTO pipeline_jobs VALUES(?,?,?,?,?,?)',
                        (job_id, tenant, instruction, status, created, completed))

    def goal_card(self, id='old', *, status='ready', version=1, state='pending',
                  item_tenant=A, change_tenant=A, **card_fields):
        self.card(id, gate_source='goal_workflow',
                  scope={'change_set_id': CHANGE, 'target_id': ITEM, 'base_version': 1}, **card_fields)
        if item_tenant is not None:
            self.db.execute('INSERT INTO work_items VALUES(?,?,?,?)', (ITEM, item_tenant, status, version))
        if change_tenant is not None:
            self.db.execute('INSERT INTO work_item_change_sets VALUES(?,?,?,?,?)',
                            (CHANGE, change_tenant, ITEM, 1, state))

    def state(self, id='old'):
        return self.db.execute('SELECT decision FROM agent_permission_requests WHERE id=?', (id,)).fetchone()[0]


def retry_target():
    return w.extract_target(detail=f'실패한 job id: {X}', gate_source='next_step')


def test_a_running_rework_withdraws():
    db = DB()
    db.card(target=retry_target())
    db.job('runner-bbbbbbbb', A, f'REWORK_OF: {X}', 'running', 2)
    assert run(w.check_before_approval(db, 'old', A))
    assert db.state() == 'expired'
    assert '[자동 회수:' in db.db.execute('SELECT reason FROM agent_permission_requests').fetchone()[0]


@pytest.mark.parametrize('status', ['error', 'done'])
def test_b_original_job_state_does_not_withdraw(status):
    db = DB()
    db.card(target=retry_target())
    db.job(X, A, '', status, 0)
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
    db.job('runner-bbbbbbbb', A, f'REWORK_OF: {X}', 'running', 2)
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
    from app.services import next_step_proposals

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
              _requires_explicit_card=lambda step: False,
              _card_policy_metadata=next_step_proposals._card_policy_metadata,
              _approval_min_enabled=lambda: False)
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
    ns = dict(json=json, Query=lambda *a, **k: None, Header=lambda *a, **k: None,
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
    db.job('runner-bbbbbbbb', A, f'RETRY_OF_LINK: {X}', 'done', 2)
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
    db.job('runner-bbbbbbbb', A, f'REWORK_OF: {X}', 'running', 2)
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
    db.job('runner-bbbbbbbb', A, f'REWORK_OF: {X}', 'running', 2)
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
    db.job('runner-bbbbbbbb', tenant, instruction, status, created)
    assert run(w.check_before_approval(db, 'old', A)) is None
    assert db.state() == 'pending'


def test_existing_gate_fingerprint_is_not_a_structured_target():
    db = DB()
    db.card(target='existing-tool-fingerprint')
    assert run(w.check_before_approval(db, 'old', A)) is None
    assert db.state() == 'pending'


@pytest.mark.parametrize('status,version,state,reason', [
    ('cancelled', 2, 'pending', '대상 업무가 이미 종료됨(cancelled)'),
    ('completed', 1, 'pending', '대상 업무가 이미 종료됨(completed)'),
    ('ready', 2, 'pending', '대상 업무 버전이 바뀌어 실행 불가(base 1 → 현재 2)'),
    ('ready', 1, 'executed', '변경안이 이미 처리됨(executed)'),
    ('ready', 1, 'rejected', '변경안이 이미 처리됨(rejected)'),
    ('ready', 1, 'expired', '변경안이 이미 처리됨(expired)'),
    ('ready', 1, 'pending', None),
])
def test_goal_workflow_withdrawal(status, version, state, reason):
    db = DB()
    db.goal_card(status=status, version=version, state=state)
    db.db.execute("UPDATE agent_permission_requests SET reason='기존 사유'")
    assert run(w.check_before_approval(db, 'old', A)) == reason
    card = db.db.execute('SELECT decision, expires_at, updated_at, reason FROM agent_permission_requests').fetchone()
    assert tuple(card) == (('expired', 100, 100, f'기존 사유 [자동 회수: {reason}]')
                           if reason else ('pending', 200, 1, '기존 사유'))
    assert tuple(db.db.execute('SELECT status, version FROM work_items').fetchone()) == (status, version)
    assert db.db.execute('SELECT state FROM work_item_change_sets').fetchone()[0] == state


@pytest.mark.parametrize('item_tenant,change_tenant', [(None, A), (A, None), (B, A), (A, B), (B, B)])
def test_goal_workflow_missing_or_foreign_rows_are_kept(item_tenant, change_tenant, caplog):
    db = DB()
    db.goal_card(status='completed', version=2, state='rejected',
                 item_tenant=item_tenant, change_tenant=change_tenant)
    assert run(w.check_before_approval(db, 'old', A)) is None
    assert db.state() == 'pending'
    assert 'approval_card_withdraw_goal_lookup_mismatch' in caplog.text


@pytest.mark.parametrize('invalid_scope', [True, False])
@pytest.mark.parametrize('criterion', ['work_key', 'runner_finished'])
def test_unverifiable_goal_target_still_checks_common_criteria(invalid_scope, criterion, caplog):
    db = DB()
    if invalid_scope:
        db.card(gate_source='goal_workflow', scope={}, key='shared', summary=X)
        warning = 'approval_card_withdraw_invalid_goal_scope'
    else:
        db.goal_card(item_tenant=None, key='shared', summary=X)
        warning = 'approval_card_withdraw_goal_lookup_mismatch'

    if criterion == 'work_key':
        db.card('new', key='shared', created=2)
        expected_reason = '같은 작업의 새 카드/처리 완료'
    else:
        db.job(X, A, '', 'done', 0, 2)
        expected_reason = f'러너 {X} 이미 종료'

    assert run(w.check_before_approval(db, 'old', A)) == expected_reason
    assert db.state() == 'expired'
    assert warning in caplog.text


def test_approval_api_withdraws_stale_untargeted_goal_card(monkeypatch):
    db = DB()
    db.goal_card(version=2)
    api = approval_api(db, monkeypatch)
    with pytest.raises(HTTPError) as error:
        run(api('old', decision='approved', scope='single', max_executions=1,
                context={'tenant': {'id': A}}))
    assert error.value.status_code == 409
    assert '대상 업무 버전이 바뀌어 실행 불가' in error.value.detail
    assert db.state() == 'expired'


@pytest.mark.parametrize('decision,created', [('pending', 2), ('approved', 0)])
def test_untargeted_work_key_matches_only_its_tenant(decision, created):
    db = DB()
    db.card(key='shared')
    db.card('foreign', B, decision=decision, created=created, key='shared')
    db.card('older', decision='pending', created=0, key='shared')
    db.card('same-time', decision='pending', created=1, key='shared')
    assert run(w.check_before_approval(db, 'old', A)) is None
    db.card('matching', decision=decision, created=created, key='shared')
    assert run(w.check_before_approval(db, 'old', A)) == '같은 작업의 새 카드/처리 완료'


@pytest.mark.parametrize('summary,tenant,status,completed,withdraw', [
    (X, A, 'done', 2, True), (X, A, 'cancelled', 2, True),
    (X, B, 'done', 2, False), (X, A, 'done', 1, False),
    (X, A, 'cancelled', 0, False), (X, A, 'done', None, False),
    (X, A, 'running', 2, False), (f'{X}1', A, 'done', 2, False),
    (f'{X} runner-bbbbbbbb', A, 'done', 2, False), (f'{X} / {X}', A, 'done', 2, False),
    (f'{X}의 재시작', A, 'done', 2, True),
    (f'{X} 결과로 runner-bbbbbbbb를 재실행', A, 'done', 2, False),
])
def test_runner_summary_requires_one_same_tenant_job_finished_after_the_card(summary, tenant, status, completed, withdraw):
    db = DB()
    db.card(summary=summary)
    db.job(X, tenant, '', status, 0, completed)
    reason = run(w.check_before_approval(db, 'old', A))
    assert reason == (f'러너 {X} 이미 종료' if withdraw else None)


@pytest.mark.parametrize('protected', [
    {'gate_source': 'live_trading'}, {'risk_level': 'critical'},
    {'tier': 'APPROVE', 'action_type': 'run_remote_command'},
    {'tier': 'approve', 'action_type': 'run_remote_command_structured'},
])
@pytest.mark.parametrize('target', [None, {'kind': 'proposal_key', 'id': 'shared'}])
def test_protected_cards_stay_pending_with_matching_work_key_and_runner(protected, target):
    db = DB()
    db.card(target=target, key='shared', summary=X, **protected)
    db.card('approved', decision='approved', key='shared', created=2)
    db.job(X, A, '', 'done', 0, 2)
    assert run(w.check_before_approval(db, 'old', A)) is None
    assert run(w.withdraw_pending_cards(db)) == 0
    assert db.state() == 'pending'


@pytest.mark.parametrize('protected', [
    {'risk_level': 'critical'}, {'tier': 'approve', 'action_type': 'run_remote_command'},
])
def test_protected_goal_cards_stay_pending_with_terminal_target(protected):
    db = DB()
    db.goal_card(status='completed', version=2, state='expired', **protected)
    assert run(w.check_before_approval(db, 'old', A)) is None
    assert db.state() == 'pending'


def test_periodic_processes_targeted_cards_across_tenants_before_untargeted_budget():
    db = DB()
    target = {'kind': 'proposal_key', 'id': 'targeted'}
    db.card('targeted', B, target=target, created=90)
    db.card('approved', B, decision='approved', key='targeted')
    for i in range(200):
        db.card(f'untargeted-{i:03d}', summary=X, updated=0 if i == 199 else 1)
    db.job(X, A, '', 'done', 0, 2)

    assert run(w.withdraw_pending_cards(db)) == 200
    assert db.state('targeted') == 'expired'
    assert db.state('untargeted-199') == 'expired'
    assert db.state('untargeted-198') == 'pending'


@pytest.mark.parametrize('status,version,state,expected_code', [
    ('cancelled', 1, 'pending', 'work_item_already_closed'),
    ('completed', 1, 'pending', 'work_item_already_closed'),
    ('ready', 2, 'pending', 'version_conflict'),
    ('ready', 1, 'expired', 'approval_already_decided'),
    ('ready', 1, 'pending', None),
])
def test_route_guards_expired_card_reissue(status, version, state, expected_code):
    writes = []

    class Conn:
        async def fetchrow(self, sql, *args):
            if 'FROM work_item_change_sets' in sql:
                assert args == (CHANGE, A)
                assert 'w.tenant_id=c.tenant_id' in sql
                return {'project': 'AADS', 'risk_tier': 'A2', 'current_target_version': version,
                        'target_status': status, 'base_version': 1, 'state': state, 'target_id': ITEM,
                        'target_type': 'task', 'patch_hash': 'hash', 'requested_by': 'requester', 'action': 'update'}
            if 'FROM agent_permission_requests' in sql:
                return None if "decision='pending'" in sql else {'id': 'expired-card'}
            assert 'INSERT INTO agent_permission_requests' in sql
            writes.append(args[1])
            return {'id': 'new-card'}

        async def execute(self, sql, *args):
            writes.append(args)

    ns = dict(json=json, _error=HTTPError, goal_workflow_approval_ttl_days=lambda: 14,
              structlog=SimpleNamespace(get_logger=lambda _: SimpleNamespace(info=lambda *a, **k: None)))
    route = load_function('app/services/goal_workflow_approval.py', 'route_change_set', ns)
    actor = SimpleNamespace(may_access=lambda project: project == 'AADS')
    result = route(Conn(), tenant_id=A, change_set_id=CHANGE, actor=actor)
    if expected_code:
        with pytest.raises(HTTPError) as error:
            run(result)
        assert (error.value.status_code, error.value.detail) == (409, expected_code)
        assert writes == []
    else:
        assert run(result)['approval_request_ids'] == ['new-card']
        assert writes[0] == f'goal-workflow:{CHANGE}:project_lead'


def test_execution_rejects_approved_change_set_with_stale_base_version():
    class Conn:
        async def fetchrow(self, sql, *args):
            assert 'FROM work_item_change_sets' in sql
            assert args == (CHANGE, A)
            return {'project': 'AADS', 'target_project': 'AADS', 'execution_key': None,
                    'state': 'approved', 'base_version': 1, 'current_target_version': 2}

        async def fetchval(self, sql, *args):
            assert 'FROM chat_turn_executions' in sql
            return True

        async def execute(self, sql, *args):
            if sql == "SELECT set_config('lock_timeout','5s',true)" and not args:
                return
            assert "state='superseded'" in sql
            assert args == (CHANGE,)

    ns = dict(_require_enabled=lambda: None, _error=HTTPError)
    execute = load_function('app/services/goal_workflow_approval.py', 'execute_change_set', ns)
    actor = SimpleNamespace(may_access=lambda project: project == 'AADS', session_id='owner')
    with pytest.raises(HTTPError) as error:
        run(execute(Conn(), tenant_id=A, change_set_id=CHANGE, execution_key='key',
                    owner_instance='active', owner_epoch=1, actor=actor))
    assert (error.value.status_code, error.value.detail) == (409, 'approval_superseded')


def test_audit_counts_the_same_candidates_without_expiring_any_cards():
    db = DB()
    db.goal_card(version=2)
    db.card('trade', tenant=B, gate_source='live_trading', summary=X)
    db.card('closed-runner', summary=X)
    db.card('target-without-match', target={'kind': 'proposal_key', 'id': 'unique'})
    db.job(X, A, '', 'done', 0, 2)
    db.db.execute('PRAGMA query_only = ON')
    assert run(audit.count_candidates(db)) == {
        'goal_version': 1, 'excluded_live_trading': 1, 'runner_finished': 1, 'kept': 1,
    }
    assert db.db.execute("SELECT count(*) FROM agent_permission_requests WHERE decision='pending'").fetchone()[0] == 4
