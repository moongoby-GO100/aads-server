"""러너 카드 제출 게이트와 사후 연결 회귀 검증."""
import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from app.services import goal_work_item_sync as sync
from app.services import goal_autolink as auto


@asynccontextmanager
async def transaction():
    yield


def connection():
    conn = AsyncMock()
    conn.transaction = transaction
    return conn


@pytest.mark.parametrize('reason', ['no_match', 'ambiguous'])
def test_candidates_require_binding(monkeypatch, reason):
    candidates = [{'id': 'card', 'title': '업무'}]
    monkeypatch.setattr(sync, '_auto_match', AsyncMock(return_value=(None, sync._unbound(reason, '', candidates))))
    with pytest.raises(HTTPException) as error:
        asyncio.run(sync.check_submission_binding(connection(), 'job', '', 'g', 'm', 't'))
    assert error.value.status_code == 422
    assert error.value.detail['error'] == 'work_item_binding_required'
    assert error.value.detail['candidates'] == candidates


def test_exemption_and_empty_candidates(monkeypatch):
    match = AsyncMock(return_value=(None, sync._unbound('no_match', '', [{'id': 'c'}])))
    monkeypatch.setattr(sync, '_auto_match', match)
    result = asyncio.run(sync.check_submission_binding(connection(), 'j', 'NO_WORK_ITEM: 카드 없이 수행하는 점검 작업입니다', 'g', 'm', 't'))
    assert result['source'] == 'no_work_item'
    match.return_value = (None, sync._unbound('no_match', ''))
    assert asyncio.run(sync.check_submission_binding(connection(), 'j', '', 'g', 'm', 't')) is None


def test_disabled_flag(monkeypatch):
    from app.core import feature_flags
    monkeypatch.setattr(feature_flags, 'get_flag', AsyncMock(return_value=False))
    lookup = AsyncMock()
    monkeypatch.setattr(auto, '_session_candidates', lookup)
    asyncio.run(auto.enforce_submission_binding(job_id='j', project='AADS', instruction='',
                goal_id=None, milestone_id=None, session_id='s', tenant_id='t'))
    lookup.assert_not_awaited()


def test_explicit_none_skips_work_item_binding_gate(monkeypatch):
    from app.core import db_pool, feature_flags

    flag = AsyncMock(return_value=True)
    lookup = AsyncMock()
    pool = AsyncMock()
    monkeypatch.setattr(feature_flags, 'get_flag', flag)
    monkeypatch.setattr(auto, '_session_candidates', lookup)
    monkeypatch.setattr(db_pool, 'get_pool', lambda: pool)

    asyncio.run(auto.enforce_submission_binding(
        job_id='j', project='AADS', instruction='GOAL_LINK: none\n작업',
        goal_id=None, milestone_id=None, session_id='s', tenant_id='t',
    ))

    flag.assert_not_awaited()
    lookup.assert_not_awaited()
    pool.acquire.assert_not_called()


@pytest.mark.parametrize('outside,existing,status', [(False, [], 200), (True, [], 422), (False, ['other'], 409)])
def test_manual_scope_and_conflict(monkeypatch, outside, existing, status):
    conn = connection()
    conn.fetchrow.side_effect = [dict(status='done', phase='push_only_by_directive'),
                                 dict(goal_id='other' if outside else 'g', milestone_id='m')]
    conn.fetch.return_value = [dict(id='l', goal_id='g', milestone_id='m', tenant_id='t', work_item_ids=existing)]
    replay = AsyncMock()
    monkeypatch.setattr(sync, 'sync_runner', replay)
    if status != 200:
        with pytest.raises(HTTPException) as error:
            asyncio.run(sync.bind_job(conn, 'j', 'c', 't', 'session'))
        assert error.value.status_code == status
        conn.execute.assert_not_awaited()
    else:
        result = asyncio.run(sync.bind_job(conn, 'j', 'c', 't', 'session'))
        assert result['source'] == 'manual' and result['actor'] == 'session'
        replay.assert_awaited_once_with(conn, 'j', 'done', 'push_only_by_directive', 't')
        assert '"event": "work_item_bind"' in conn.execute.await_args_list[1].args[3]
        assert sync.transition_plan([dict(id='c', status='draft', type='task', parent_id=None)], 'done', ['c']) == {'c': 'in_review'}


def test_exemption_is_logged(monkeypatch):
    from app.core import db_pool, feature_flags
    conn = connection()
    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield conn
    monkeypatch.setattr(db_pool, 'get_pool', lambda: Pool())
    monkeypatch.setattr(feature_flags, 'get_flag', AsyncMock(return_value=True))
    monkeypatch.setattr(auto, '_resolve_and_link', AsyncMock(return_value=auto.AutolinkResult('g', 'm', 'directive')))
    monkeypatch.setattr(sync, 'bind_work_items', AsyncMock(return_value={'bound': False, 'reason': 'no_match'}))
    monkeypatch.setattr(auto, '_record', AsyncMock())
    record = AsyncMock()
    monkeypatch.setattr(auto, '_record_work_item_binding', record)
    asyncio.run(auto.autolink_job('j', 'AADS', instruction='NO_WORK_ITEM: 카드 없이 수행하는 점검 작업입니다'))
    assert record.await_args.args[1]['source'] == 'no_work_item'
    assert len(record.await_args.args[1]['reason']) >= 10


def test_done_binding_uses_real_sync_path(monkeypatch):
    from app.services import goal_workflow_approval
    conn = connection()
    conn.fetchrow.side_effect = [dict(status='done', phase='push_only_by_directive'),
                                 dict(goal_id='g', milestone_id='m')]
    conn.fetch.side_effect = [
        [dict(id='l', goal_id='g', milestone_id='m', work_item_ids=[])],
        [dict(milestone_id='m', work_item_ids=['c'])],
        [dict(id='c', parent_id=None, type='task', status='draft', tenant_id='t', project='AADS')],
    ]
    conn.execute.return_value = 'UPDATE 1'
    monkeypatch.setattr(sync, 'schema_ready', AsyncMock(return_value=True))
    evidence = AsyncMock()
    monkeypatch.setattr(goal_workflow_approval, 'append_event', evidence)
    asyncio.run(sync.bind_job(conn, 'j', 'c', 't', 'session'))
    assert any(call.args[1:] == ('c', 'in_review') for call in conn.execute.await_args_list)
    assert evidence.await_args.kwargs['payload']['event'] == 'done'
    assert evidence.await_args.kwargs['payload']['to'] == 'in_review'


def test_archived_done_binding(monkeypatch):
    conn = connection()
    conn.fetchrow.side_effect = [None, dict(status='done', phase='done'),
                                 dict(goal_id='g', milestone_id='m')]
    conn.fetch.return_value = [dict(id='l', goal_id='g', milestone_id='m', work_item_ids=[])]
    replay = AsyncMock()
    monkeypatch.setattr(sync, 'sync_runner', replay)
    asyncio.run(sync.bind_job(conn, 'j', 'c', 't', 'session'))
    assert 'UPDATE pipeline_jobs_archive' in conn.execute.await_args_list[1].args[0]
    replay.assert_awaited_once_with(conn, 'j', 'done', 'done', 't')


def test_session_tool_is_registered_and_executes(monkeypatch):
    import json
    from app.services import tool_executor as te, tool_registry as registry
    from app.core import db_pool
    from app.api import ceo_chat_tools
    conn = connection()
    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield conn
    monkeypatch.setattr(db_pool, 'get_pool', lambda: Pool())
    monkeypatch.setattr(te, 'resolve_bound_tenant_id', AsyncMock(return_value='t'))
    bind = AsyncMock(return_value={'bound': True, 'source': 'manual'})
    monkeypatch.setattr(sync, 'bind_job', bind)
    definition = next(d for d in ceo_chat_tools.TOOL_DEFINITIONS if d['name'] == 'work_item_bind_job')
    assert definition['input_schema']['required'] == ['job_id', 'work_item_id']
    assert 'work_item_bind_job' in registry._GROUPS['action']
    token = te.current_chat_session_id.set('session')
    try:
        result = asyncio.run(te.ToolExecutor()._work_item_bind_job({'job_id': 'j', 'work_item_id': 'c'}))
    finally:
        te.current_chat_session_id.reset(token)
    assert json.loads(result)['bound'] is True
    bind.assert_awaited_once_with(conn, 'j', 'c', 't', 'session')


def test_submit_tool_preserves_422_candidates(monkeypatch):
    import types
    import httpx
    from app.services import tool_executor as te
    detail = {'error': 'work_item_binding_required', 'candidates': [{'id': 'c', 'title': '업무'}]}
    class Client:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def post(self, *args, **kwargs):
            return types.SimpleNamespace(status_code=422, json=lambda: {'detail': detail})
    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    token = te.current_chat_session_id.set('session')
    try:
        result = asyncio.run(te.ToolExecutor()._pipeline_runner_submit({'instruction': '작업'}))
    finally:
        te.current_chat_session_id.reset(token)
    assert result == {'detail': detail}
