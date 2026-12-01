"""Pilot scope, brief fencing and bounded CLI regression tests."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.design_agent import queue, runner
from app.services.design_agent.config import Config
from scripts import design_agent_enqueue as enqueue_cli
from scripts import design_agent_run_once as run_cli
from tests.unit.test_design_agent_skeleton import Connection


@pytest.mark.asyncio
@pytest.mark.parametrize('scopes', [frozenset(), frozenset({('other', 'p')})])
async def test_no_scope_never_acquires(scopes):
    pool = SimpleNamespace(acquire=AsyncMock())
    assert await runner.process_one(pool, 't', Config(enabled=True, pilot_scopes=scopes)) == {
        'status': 'blocked_out_of_scope'}
    pool.acquire.assert_not_called()


def test_scope_env_fail_closed(monkeypatch):
    monkeypatch.setenv('DESIGN_AGENT_ENABLED', 'true')
    monkeypatch.delenv('DESIGN_AGENT_PILOT_SCOPES', raising=False)
    assert not Config.from_env().projects_for('t')
    monkeypatch.setenv('DESIGN_AGENT_PILOT_SCOPES', ' t:p,other:q ')
    assert Config.from_env().allows('t', 'p')
    assert not Config.from_env().allows('t', 'q')
    monkeypatch.setenv('DESIGN_AGENT_PILOT_SCOPES', 't:*:oops')
    with pytest.raises(ValueError):
        Config.from_env()


@pytest.mark.asyncio
async def test_claim_filters_projects():
    conn = Connection()
    await queue.claim_next(conn, 't', ['p'])
    sql, tenant, projects = conn.fetchrow.call_args.args
    assert 'project_key = ANY($2::text[])' in sql
    assert (tenant, projects) == ('t', ['p'])


@pytest.mark.asyncio
@pytest.mark.parametrize('event', ['project_created', 'new_screen_requested'])
@pytest.mark.parametrize('session', [None, {'project_key': 'other', 'screen_ref': None},
                                    {'project_key': 'p', 'screen_ref': None}])
async def test_brief_denial_retains_failure(monkeypatch, event, session):
    conn = Connection()
    trigger = dict(id='trigger', event_type=event, project_key='p',
                   payload={'intake_session_id': 's'})
    conn.fetchrow.side_effect = [trigger, session]
    monkeypatch.setattr(runner, 'check_run', AsyncMock(return_value=None))
    monkeypatch.setattr(runner, 'assert_brief_confirmed', AsyncMock(
        side_effect=ValueError('unconfirmed') if session and session['project_key'] == 'p' else None))
    generate = AsyncMock()
    monkeypatch.setattr(runner, 'handle_generate', generate)
    result = await runner.process_one(SimpleNamespace(acquire=lambda: conn), 't',
        Config(enabled=True, pilot_scopes=frozenset({('t', 'p')})))
    assert result['reason'] == 'design_brief_unconfirmed'
    generate.assert_not_awaited()
    assert any(c.args[3] == 'failed' and c.args[6] == 'design_brief_unconfirmed'
               for c in conn.execute.call_args_list if 'llm_calls=$4' in c.args[0])


@pytest.mark.asyncio
async def test_confirmed_new_screen_proceeds(monkeypatch):
    conn = Connection()
    trigger = dict(id='trigger', event_type='new_screen_requested', project_key='p',
                   payload={'intake_session_id': 's'})
    conn.fetchrow.side_effect = [trigger, {'project_key': 'p', 'screen_ref': None}]
    monkeypatch.setattr(runner, 'check_run', AsyncMock(return_value=None))
    confirmed = AsyncMock()
    monkeypatch.setattr(runner, 'assert_brief_confirmed', confirmed)
    generate = AsyncMock()
    monkeypatch.setattr(runner, 'handle_generate', generate)
    result = await runner.process_one(SimpleNamespace(acquire=lambda: conn), 't',
        Config(enabled=True, pilot_scopes=frozenset({('t', 'p')})))
    assert result['status'] == 'succeeded'
    confirmed.assert_awaited_once_with(conn, 't', 's')
    generate.assert_awaited_once()


@pytest.mark.asyncio
async def test_enqueue_outside_scope_rejected_before_db():
    args = SimpleNamespace(tenant='t', project='outside', payload_json='{}')
    with pytest.raises(ValueError, match='blocked_out_of_scope'):
        await enqueue_cli.enqueue(args, Config(enabled=True, pilot_scopes=frozenset({('t', 'p')})))


@pytest.mark.asyncio
async def test_run_once_bounded(monkeypatch):
    from app.core import db_pool
    pool = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr(db_pool, 'init_pool', AsyncMock(return_value=pool))
    process = AsyncMock(return_value={'status': 'succeeded'})
    monkeypatch.setattr(run_cli, 'process_one', process)
    config = Config(enabled=True, pilot_scopes=frozenset({('t', 'p')}))
    assert len(await run_cli.run(SimpleNamespace(tenant='t', max=2), config)) == 2
    assert process.await_count == 2
    pool.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_timeout_closes_pool(monkeypatch):
    from app.core import db_pool
    pool = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr(db_pool, 'init_pool', AsyncMock(return_value=pool))
    async def waiting(*args):
        await asyncio.Event().wait()
    monkeypatch.setattr(run_cli, 'process_one', waiting)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(run_cli.run(SimpleNamespace(tenant='t', max=1),
            Config(enabled=True, pilot_scopes=frozenset({('t', 'p')}))), .01)
    pool.close.assert_awaited_once()
