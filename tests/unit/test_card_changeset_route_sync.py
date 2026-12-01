"""Human-card routing regressions; no database or external services."""
import asyncio
import json
from contextlib import nullcontext, asynccontextmanager
from copy import deepcopy
from dataclasses import replace

import pytest
from fastapi import HTTPException

from app.api import project_docs
from app.services.changeset_card_decision import sync_card_decision
from app.services.goal_work_hierarchy import ActorScope
from app.services.goal_workflow_approval import decide_change_set

TENANT = 'tenant'
REQUESTER = '8bf0405a'
CEO = ActorScope(TENANT, 'ceo-session', 'CEO', 'CEO', 'ceo_integrated', 'ceo-user', True)
QA = ActorScope(TENANT, 'qa-session', 'qa', 'AADS', 'project', 'qa-user', True)
CONTEXT = {'tenant': {'id': TENANT}, 'user': {'user_id': CEO.user_id}, 'membership': {}}


class Conn:
    def __init__(self, change='59bddfce'):
        self.row = dict(id=change, tenant_id=TENANT, requested_by=REQUESTER, project='AADS',
                        state='pending', risk_tier='A3', approval_request_id='ceo-card')
        self.routes = [dict(id=role, tenant_id=TENANT, change_set_id=change, project='AADS',
                            required_role=role, approval_request_id=card, state='pending',
                            requested_by=REQUESTER)
                       for role, card in [('ceo', 'ceo-card'), ('independent_reviewer', 'qa-card')]]
        self.cards = {r['approval_request_id']: dict(decision='approved', unexpired=True) for r in self.routes}
        self.decisions = []
        self.events = []
        self.calls = []
        self.owned = True
        self.reviewer = True
        self.sessions = {
            CEO.session_id: dict(session_id=CEO.session_id, role_key='CEO', project='CEO',
                                 workspace_name='[CEO] 통합지시', display_name='', user_id=CEO.user_id),
            QA.session_id: dict(session_id=QA.session_id, role_key='qa', project='AADS',
                                workspace_name='AADS', display_name='', user_id=QA.user_id),
        }
        self.transactions = []
        self.fail_after_insert = False

    @asynccontextmanager
    async def transaction(self):
        snapshot = deepcopy((self.row, self.routes, self.decisions))
        try:
            yield
        except Exception:
            self.row, self.routes, self.decisions = snapshot
            self.transactions.append('rollback')
            raise
        else:
            self.transactions.append('commit')

    async def fetch(self, sql, *args):
        assert 'FROM chat_sessions s' in sql
        return [dict(session_id=key) for key, value in self.sessions.items()
                if self.owned and value['user_id'] == args[1]]

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        if 'FROM chat_sessions s' in sql:
            return self.sessions.get(args[0])
        if 'SELECT decision, reason, decided_at FROM work_item_change_set_approval_decisions' in sql:
            prior = next((d for d in self.decisions if (d[0], d[3], d[4]) == args), None)
            if prior:
                return dict(decision=prior[5] if len(prior) == 7 else 'rejected',
                            reason=prior[-1], decided_at='2026-12-01T00:00:00Z')
            return None
        if 'SELECT decision,' in sql:
            return self.cards.get(args[1])
        if 'SELECT r.*' in sql:
            if 'r.approval_request_id=$2' in sql:
                return next((r for r in self.routes if r['approval_request_id'] == args[1]), None)
            return next((r for r in self.routes if r['state'] == 'pending' and
                         (not args[3] or r['approval_request_id'] == args[3])), None)
        if 'SELECT * FROM work_item_change_sets' in sql:
            return self.row.copy()
        if 'UPDATE work_item_change_sets' in sql:
            self.row['state'] = args[1]
            return self.row.copy()
        raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        if 'project_role_assignments' in sql:
            return self.reviewer and args[2] == QA.session_id
        if "state='rejected'" in sql:
            return any(r['state'] == 'rejected' for r in self.routes)
        if "state<>'approved'" in sql:
            return all(r['state'] == 'approved' for r in self.routes)
        if 'approval_routes' in sql:
            return bool(self.routes)
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        if 'INSERT INTO work_item_change_set_approval_decisions' in sql:
            prior = next((d for d in self.decisions if (d[0], d[3], d[4]) == (args[0], args[3], args[4])), None)
            if prior:
                assert 'DO NOTHING' in sql  # append-only DB trigger rejects UPDATE
            else:
                self.decisions.append(args)
            if self.fail_after_insert:
                raise RuntimeError('after decision insert')
        if 'INSERT INTO work_item_events' in sql:
            self.events.append(args)
        if 'UPDATE work_item_change_set_approval_routes' in sql:
            route = next(r for r in self.routes if r['id'] == args[0])
            route['state'] = 'rejected' if "state='rejected'" in sql else args[1]
        if "UPDATE work_item_change_sets SET state='rejected'" in sql:
            self.row['state'] = 'rejected'
        return 'OK'


def run(value):
    return asyncio.run(value)


def sync(conn, actor=CEO, card='ceo-card', decision='approved', **kwargs):
    return sync_card_decision(conn, tenant_id=TENANT, request_id=card, decision=decision,
                              actor=actor, user_id=actor.user_id if actor else CEO.user_id,
                              reason='human decision', **kwargs)


@pytest.mark.parametrize('change', ['59bddfce', 'a6cf206e'])
@pytest.mark.parametrize('header', [None, REQUESTER])
def test_human_ceo_card_ignores_requester_header_and_aggregates(change, header):
    conn = Conn(change)
    result = run(project_docs._sync_changeset_card(
        conn, context=CONTEXT, row=dict(id='ceo-card', tenant_id=TENANT, gate_source='goal_workflow'),
        decision='approved', reason='approved by CEO', session_id=header))
    assert result['state'] == 'pending'
    assert conn.routes[0]['state'] == 'approved'
    assert conn.routes[1]['state'] == 'pending'
    assert json.loads(conn.decisions[0][-1])['decider_user_id'] == CEO.user_id
    run(sync(conn, QA, 'qa-card'))
    assert conn.row['state'] == 'approved'


def test_ai_tool_self_approval_denied():
    conn = Conn()
    with pytest.raises(HTTPException) as exc:
        run(decide_change_set(conn, tenant_id=TENANT, change_set_id=conn.row['id'],
                             actor=replace(CEO, session_id=REQUESTER), approve=True, reason='tool'))
    assert exc.value.status_code == 403
    assert exc.value.detail['code'] == 'self_approval_denied'
    assert conn.routes[0]['state'] == 'pending'


@pytest.mark.parametrize('actor', [replace(CEO, owner_verified=False), replace(CEO, role_key='developer')])
def test_unverified_or_non_ceo_fails_closed(actor):
    conn = Conn()
    with pytest.raises(HTTPException) as exc:
        run(sync(conn, actor))
    assert exc.value.status_code == 403
    assert conn.routes[0]['state'] == conn.row['state'] == 'pending'


def test_non_ceo_authenticated_user_cannot_borrow_ceo_session():
    conn = Conn()
    context = {**CONTEXT, 'user': {'user_id': 'other-user'}}
    result = run(project_docs._sync_changeset_card(
        conn, context=context, row=dict(id='ceo-card', tenant_id=TENANT),
        decision='approved', reason='', session_id=CEO.session_id))
    assert 'ceo_approval_required' in result['error']
    assert conn.routes[0]['state'] == 'pending'


def test_independent_reviewer_requires_assignment():
    conn = Conn()
    conn.reviewer = False
    with pytest.raises(HTTPException) as exc:
        run(sync(conn, QA, 'qa-card'))
    assert exc.value.status_code == 403
    assert conn.routes[1]['state'] == 'pending'


def test_denied_card_rejects_exact_route_and_missing_actor_fails_closed():
    conn = Conn()
    with pytest.raises(HTTPException) as exc:
        run(sync(conn, None))
    assert exc.value.status_code == 403
    assert conn.routes[0]['state'] == 'pending'
    conn.cards['qa-card']['decision'] = 'rejected'
    run(sync(conn, None, 'qa-card', 'rejected'))
    assert conn.routes[1]['state'] == 'rejected'
    assert conn.routes[0]['state'] == 'pending'
    assert conn.row['state'] == 'rejected'


@pytest.mark.parametrize('state,approve', [('rejected', False), ('approved', True)])
def test_terminal_redecision_returns_before_role_or_route_checks(state, approve):
    conn = Conn()
    conn.row['state'] = state
    run(decide_change_set(conn, tenant_id=TENANT, change_set_id=conn.row['id'],
                         actor=replace(CEO, role_key='developer', session_id=REQUESTER),
                         approve=approve, reason='retry'))
    assert len(conn.calls) == 1
    assert not conn.decisions


def test_rejection_actor_exception_still_syncs_and_records_reason(monkeypatch):
    conn = Conn()
    conn.cards['ceo-card']['decision'] = 'rejected'

    async def broken(*args, **kwargs):
        raise RuntimeError('session lookup unavailable')

    monkeypatch.setattr(project_docs, 'resolve_card_actor', broken)
    result = run(project_docs._sync_changeset_card(
        conn, context=CONTEXT, row=dict(id='ceo-card', tenant_id=TENANT),
        decision='rejected', reason='CEO rejected'))
    assert result['error'] == 'session lookup unavailable'
    assert conn.routes[0]['state'] == 'rejected'
    audit = json.loads(conn.decisions[0][-1])
    assert audit['decider_user_id'] == CEO.user_id
    assert audit['requester_session_id'] == REQUESTER
    assert audit['reason'] == 'CEO rejected'
    assert audit['actor_error'] == 'session lookup unavailable'


@pytest.mark.parametrize('case', ['expired', 'denied', 'missing-route', 'mismatched-card'])
def test_invalid_card_cannot_approve(case):
    conn = Conn()
    if case == 'expired':
        conn.cards['ceo-card']['unexpired'] = False
    elif case == 'denied':
        conn.cards['ceo-card']['decision'] = 'rejected'
    elif case == 'missing-route':
        conn.routes = []
    else:
        conn.routes[0]['approval_request_id'] = 'different-card'
    with pytest.raises(HTTPException):
        run(sync(conn))
    assert conn.row['state'] == 'pending'
    assert not conn.decisions


@pytest.mark.parametrize('decision', ['approved', 'rejected'])
def test_card_endpoint_keeps_human_decision_and_calls_sync(monkeypatch, decision):
    from app.core import db_pool

    conn = Conn()
    conn.cards['ceo-card']['decision'] = decision

    class Pool:
        def acquire(self):
            return nullcontext(conn)

        async def fetchrow(self, sql, *args):
            if 'action_type = $2' in sql:
                return None  # Not a recipe-registration card.
            assert 'WITH cur AS' in sql
            return dict(id='ceo-card', tenant_id=TENANT, gate_source='goal_workflow',
                        requested_by=REQUESTER, action_type='update', action_summary='change',
                        decision=decision, scope='single', max_executions=1, scope_json='{}')

    async def notified(**kwargs):
        return {'status': 'recorded'}

    monkeypatch.setattr(db_pool, 'get_pool', lambda: Pool())
    monkeypatch.setattr(project_docs, '_notify_chat_of_approval_decision', notified)
    if decision == 'rejected':
        async def unavailable(*args, **kwargs):
            raise RuntimeError('actor query unavailable')
        monkeypatch.setattr(project_docs, 'resolve_card_actor', unavailable)
    result = run(project_docs.approvals_decide(
        request_id='ceo-card', decision=decision, reason='human endpoint', scope='single',
        hours=2, max_executions=1, confirm_high_risk=False, context=CONTEXT,
        chat_session_id=REQUESTER))
    assert result['decision'] == decision
    assert conn.routes[0]['state'] == decision
    assert conn.routes[1]['state'] == 'pending'
    if decision == 'rejected':
        assert result['change_set']['error'] == 'actor query unavailable'
        assert json.loads(conn.decisions[0][-1])['reason'] == 'human endpoint'


def test_reviewer_header_resolves_owned_qa_session():
    conn = Conn()
    context = {**CONTEXT, 'user': {'user_id': QA.user_id}}
    result = run(project_docs._sync_changeset_card(
        conn, context=context, row=dict(id='qa-card', tenant_id=TENANT),
        decision='approved', reason='QA review', session_id=QA.session_id))
    assert result['state'] == 'pending'
    assert conn.routes[1]['state'] == 'approved'


def card_call(conn, card='ceo-card', context=CONTEXT, session=None, decision='approved'):
    return project_docs._sync_changeset_card(
        conn, context=context, row=dict(id=card, tenant_id=TENANT),
        decision=decision, reason='human', session_id=session)


def test_human_rejection_overrides_approved_unexecuted_route():
    conn = Conn()
    conn.routes[0]['state'] = conn.row['state'] = 'approved'
    conn.cards['ceo-card']['decision'] = 'rejected'
    result = run(card_call(conn, decision='rejected'))
    assert result['state'] == conn.row['state'] == conn.routes[0]['state'] == 'rejected'
    assert json.loads(conn.decisions[0][-1])['prior_state'] == 'approved'


@pytest.mark.parametrize('state', ['executed', 'expired', 'cancelled'])
def test_terminal_rejection_reports_actual_state(state):
    conn = Conn()
    conn.row['state'] = state
    conn.routes[0]['state'] = 'approved'
    conn.cards['ceo-card']['decision'] = 'rejected'
    result = run(card_call(conn, decision='rejected'))
    assert result['state'] == conn.row['state'] == state
    assert result['error']
    assert conn.routes[0]['state'] == 'approved'
    assert not conn.decisions
    assert json.loads(conn.events[-1][7])['prior_state'] == state


def test_reviewer_requester_header_self_approval_denied():
    conn = Conn()
    conn.row['requested_by'] = QA.session_id
    result = run(card_call(conn, card='qa-card', context={**CONTEXT, 'user': {'user_id': QA.user_id}},
                           session=QA.session_id))
    assert 'self_approval_denied' in result['error']
    assert conn.routes[1]['state'] == 'pending'


def test_sync_exception_rolls_back_insert_and_logs(monkeypatch):
    conn = Conn()
    conn.fail_after_insert = True
    logs = []
    monkeypatch.setattr(project_docs.logger, 'warning', lambda *a, **k: logs.append((a, k)))
    result = run(card_call(conn))
    assert result['error'] == 'after decision insert'
    assert conn.transactions == ['commit', 'rollback']  # actor savepoint, outer rollback
    assert not conn.decisions
    assert conn.routes[0]['state'] == 'pending'
    assert logs[-1][0] == ('changeset_card_sync_failed',)
    assert logs[-1][1] == dict(request_id='ceo-card', route_id='ceo', required_role='ceo',
                             error='after decision insert')


def test_ceo_project_workspace_fails_closed_and_logs(monkeypatch):
    conn = Conn()
    conn.sessions[CEO.session_id].update(project='AADS', workspace_name='AADS')
    logs = []
    monkeypatch.setattr(project_docs.logger, 'warning', lambda *a, **k: logs.append((a, k)))
    result = run(card_call(conn))
    assert 'ceo_approval_required' in result['error']
    assert conn.routes[0]['state'] == 'pending'
    assert logs[0][0] == ('changeset_card_sync_failed',)
    assert logs[0][1]['required_role'] == 'ceo'


def test_ceo_workspace_predicate_requires_ceo_role_key():
    conn = Conn()
    conn.sessions[CEO.session_id]['role_key'] = 'developer'
    with pytest.raises(HTTPException) as exc:
        run(project_docs.resolve_card_actor(conn, context=CONTEXT, route=conn.routes[0]))
    assert exc.value.status_code == 403
    assert exc.value.detail == 'ceo_approval_required'


def test_human_ceo_self_session_exception_is_preserved():
    conn = Conn()
    conn.row['requested_by'] = CEO.session_id
    result = run(card_call(conn))
    assert result['state'] == 'pending'
    assert conn.routes[0]['state'] == 'approved'


@pytest.mark.parametrize('project,name,display,expected', [
    ('CEO', '  [CEO] 통합지시  ', '', True),
    ('ceo', 'other', '[CEO] 통합지시', True),
    ('AADS', '[CEO] 통합지시', '', False),
    ('CEO', 'project workspace', '', False),
])
def test_ceo_candidate_uses_canonical_workspace_fields(project, name, display, expected):
    conn = Conn()
    conn.sessions[CEO.session_id].update(project=project, workspace_name=name, display_name=display)
    if expected:
        actor = run(project_docs.resolve_card_actor(conn, context=CONTEXT, route=conn.routes[0]))
        assert actor.workspace_kind == 'ceo_integrated'
    else:
        with pytest.raises(HTTPException) as exc:
            run(project_docs.resolve_card_actor(conn, context=CONTEXT, route=conn.routes[0]))
        assert exc.value.status_code == 403
        assert exc.value.detail == 'ceo_approval_required'


def test_recent_cto_is_filtered_before_older_ceo_approval():
    conn = Conn()
    older = dict(conn.sessions[CEO.session_id], session_id='older-ceo', role_key='  CeO  ')
    conn.sessions[CEO.session_id]['role_key'] = 'CTO'
    conn.sessions['older-ceo'] = older
    result = run(card_call(conn))
    assert result['state'] == 'pending'
    assert conn.routes[0]['state'] == 'approved'
    assert conn.decisions[0][4] == 'older-ceo'


@pytest.mark.parametrize('state', ['executed', 'approved'])
def test_conflicting_approval_is_preserved_on_rejection(state):
    conn = Conn()
    run(card_call(conn))  # actual decide_change_set inserts approval
    original = deepcopy(conn.decisions)
    conn.row['state'] = state
    conn.cards['ceo-card']['decision'] = 'rejected'
    result = run(card_call(conn, decision='rejected'))
    assert conn.decisions == original
    if state == 'executed':
        assert result['state'] == 'executed'
        assert conn.routes[0]['state'] == 'approved'
        assert result['error'] == 'change_set_already_executed'
    else:
        assert result['state'] == conn.row['state'] == conn.routes[0]['state'] == 'rejected'
        reason = json.loads(conn.events[-1][7])
        assert reason['superseded'] == dict(decision='approved', reason=original[0][-1],
                                           decided_at='2026-12-01T00:00:00Z')


def test_actor_error_and_executed_rejection_keep_top_level_state(monkeypatch):
    conn = Conn()
    conn.row['state'] = 'executed'
    conn.cards['ceo-card']['decision'] = 'rejected'

    async def unavailable(*args, **kwargs):
        raise RuntimeError('actor unavailable')

    monkeypatch.setattr(project_docs, 'resolve_card_actor', unavailable)
    result = run(card_call(conn, decision='rejected'))
    assert result['state'] == 'executed'
    assert result['error'] == 'change_set_already_executed'
    assert result['actor_error'] == 'actor unavailable'
    assert 'result' not in result


def lead_card_conn():
    conn = Conn()
    conn.row['risk_tier'] = 'A2'
    conn.routes = conn.routes[:1]
    conn.routes[0]['required_role'] = 'project_lead'
    conn.reviewer = False
    return conn


def test_human_ceo_escalates_project_lead_without_assignment(monkeypatch):
    import app.services.goal_workflow_approval as module
    logs = []

    class Logger:
        def info(self, *args, **kwargs):
            logs.append((args, kwargs))

    monkeypatch.setattr(module.structlog, 'get_logger', lambda *a: Logger())
    conn = lead_card_conn()
    result = run(card_call(conn, session=REQUESTER))
    assert result['state'] == conn.routes[0]['state'] == 'approved'
    audit = json.loads(conn.decisions[0][-1])
    assert audit['escalation'] == 'ceo_over_project_lead'
    assert audit['decider_user_id'] == CEO.user_id
    assert audit['requester_session_id'] == REQUESTER
    assert any(a == ('changeset_project_lead_ceo_escalation',) for a, k in logs)


@pytest.mark.parametrize('kwargs', [{}, {'human_card': True}, {'approval_request_id': 'ceo-card'}])
def test_ceo_tool_cannot_escalate_project_lead(kwargs):
    conn = lead_card_conn()
    with pytest.raises(HTTPException) as exc:
        run(decide_change_set(conn, tenant_id=TENANT, change_set_id=conn.row['id'],
                             actor=CEO, approve=True, reason='tool', **kwargs))
    assert exc.value.status_code == 403
    assert exc.value.detail['code'] == 'project_lead_approval_required'
    assert conn.routes[0]['state'] == 'pending'


@pytest.mark.parametrize('actor', [replace(CEO, owner_verified=False),
                                    replace(CEO, role_key='developer'),
                                    replace(CEO, workspace_kind='project')])
def test_non_ceo_card_cannot_escalate_project_lead(actor):
    conn = lead_card_conn()
    with pytest.raises(HTTPException) as exc:
        run(sync(conn, actor))
    assert exc.value.status_code == 403
    assert conn.routes[0]['state'] == 'pending'
    assert not conn.decisions
