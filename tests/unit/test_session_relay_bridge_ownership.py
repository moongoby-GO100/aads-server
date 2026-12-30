"""Bridge-originated questions must be owned by the server queue dispatcher."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core import db_pool
from app.services import session_mission, session_relay as relay

ORIGIN = '11111111-1111-1111-1111-111111111111'
TARGET = '22222222-2222-2222-2222-222222222222'
GOAL = '33333333-3333-3333-3333-333333333333'


class Pool:
    def __init__(self, duplicate=0, count=0):
        self.rows = []
        self.duplicate = duplicate
        self.count = count

    async def fetchval(self, sql, *args):
        if 'md5(question)' in sql:
            return self.duplicate
        if 'pg_attribute' in sql:
            return True
        if 'count(*)' in sql:
            return self.count if len(args) == 2 else 0
        if 'coalesce(role_key' in sql:
            return '담당'
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        if 'INSERT INTO session_relay' in sql:
            self.rows.append(dict(id=args[0], origin=args[1], target=args[2], hop=args[3],
                                  question=args[4], goal_id=args[5],
                                  status='queued' if "'queued'" in sql else 'pending',
                                  context=args[6] if len(args) > 6 else None))
        elif "status='pending' WHERE id=$1" in sql:
            row = next(r for r in self.rows if r['id'] == args[0])
            if row['status'] != 'queued':
                return 'UPDATE 0'
            row['status'] = 'pending'
        return 'UPDATE 0' if "status='failed', pending_reply=NULL" in sql else 'UPDATE 1'

    async def fetch(self, sql, *args):
        if "status = 'blocked'" in sql:
            return []
        return [r for r in self.rows if r['status'] == 'queued']

    async def fetchrow(self, sql, *args):
        if 'FROM chat_messages' in sql:
            return {'id': '44444444-4444-4444-4444-444444444444', 'content': '답변', 'intent': ''}
        return {'title': '발신', 'role_key': '발신자'}


@pytest.fixture
def setup_relay(monkeypatch):
    pool = Pool()
    monkeypatch.setattr(db_pool, 'get_pool', lambda: pool)
    monkeypatch.setattr(relay, '_hop_basis', AsyncMock(return_value=(2, 'test')))
    monkeypatch.setattr(relay, '_resolve_target', AsyncMock(return_value={'id': TARGET, 'title': '담당', 'role_key': '담당'}))
    monkeypatch.setattr(relay, '_relay_goal', AsyncMock(return_value=GOAL))
    monkeypatch.setattr(relay, '_relay_pause_reason', AsyncMock(return_value=''))
    monkeypatch.setattr(relay, '_target_is_busy', AsyncMock(return_value=False))
    monkeypatch.setattr(relay, '_pair_in_flight', AsyncMock(return_value=False))
    monkeypatch.setattr(session_mission, 'is_mission_flag_on', AsyncMock(return_value=False))

    @asynccontextmanager
    async def guard(*args, **kwargs):
        yield pool

    monkeypatch.setattr(relay, '_pair_guard', guard)
    return pool


def test_bridge_idle_queued_then_server_delivers_once(monkeypatch, setup_relay):
    pool = setup_relay
    monkeypatch.setenv('AADS_MCP_BRIDGE', '1')
    real_run = relay._run_relay
    run = AsyncMock(wraps=real_run)
    monkeypatch.setattr(relay, '_run_relay', run)
    delivered = AsyncMock(return_value=True)
    monkeypatch.setattr(relay, '_deliver_answer', delivered)
    monkeypatch.setattr(relay, '_relay_paused', AsyncMock(return_value=False))
    monkeypatch.setattr(relay, '_record_target_execution', AsyncMock())
    monkeypatch.setattr(relay, '_claim_reply', AsyncMock(return_value=True))
    monkeypatch.setattr(relay, '_close_reply', AsyncMock(return_value=True))
    monkeypatch.setattr(relay, 'reconcile_orphan_relays', AsyncMock(return_value={'answered': 0, 'failed': 0}))

    @asynccontextmanager
    async def reply_guard(*args, **kwargs):
        yield pool

    monkeypatch.setattr(relay, '_reply_guard', reply_guard)

    async def stream(**kwargs):
        yield '{"execution_id":"55555555-5555-5555-5555-555555555555"}'

    from app import services
    fake_chat = SimpleNamespace(send_message_stream=stream, _resolve_auto_reaction_model_override=AsyncMock(return_value=None))
    monkeypatch.setattr(services, 'chat_service', fake_chat, raising=False)

    async def scenario():
        out = await relay.ask(ORIGIN, '담당', '질문', '맥락', GOAL)
        assert out['sent'] and out['queued'] and out['reason'] == 'server_dispatch'
        assert '바쁘' not in out['message'] and '작업 중' not in out['message']
        assert len(pool.rows) == 1
        row = pool.rows[0]
        assert (row['id'], row['status'], row['question'], row['context'], row['goal_id'], row['hop']) == (
            out['relay_id'], 'queued', '질문', '맥락', GOAL, 3)
        run.assert_not_called()
        # The bridge is gone: the dispatcher and relay execute in the server context.
        monkeypatch.delenv('AADS_MCP_BRIDGE')
        assert (await relay.dispatch_queued_relays())['sent'] == 1
        await asyncio.gather(*list(relay._running))
        assert (await relay.dispatch_queued_relays())['sent'] == 0
        run.assert_awaited_once()
        delivered.assert_awaited_once()
        assert delivered.await_args.args[0] == ORIGIN
        assert '답변' in delivered.await_args.args[1]
        assert '맥락' in run.await_args.args[2]

    asyncio.run(scenario())


@pytest.mark.parametrize('case,expected', [
    ('busy', 'target_busy'), ('pair', 'pair_in_flight'), ('paused', 'goal_paused'),
    ('duplicate', 'duplicate_question'), ('full', 'pair_queue_full'),
])
def test_bridge_preserves_existing_guards(monkeypatch, setup_relay, case, expected):
    pool = setup_relay
    monkeypatch.setenv('AADS_MCP_BRIDGE', '1')
    if case == 'busy':
        relay._target_is_busy.return_value = True
    elif case == 'pair':
        relay._pair_in_flight.return_value = True
    elif case == 'paused':
        relay._relay_pause_reason.return_value = '중지'
    elif case == 'duplicate':
        pool.duplicate = 1
    else:
        pool.count = 5
    out = asyncio.run(relay.ask(ORIGIN, '담당', '질문', '맥락', GOAL))
    assert out.get('reason', out.get('error')) == expected
    assert len(pool.rows) == (0 if case in ('duplicate', 'full') else 1)
    if pool.rows:
        assert pool.rows[0]['context'] == '맥락'
        assert pool.rows[0]['status'] == 'queued'


@pytest.mark.parametrize('value', [None, '0'])
def test_server_keeps_immediate_dispatch(monkeypatch, setup_relay, value):
    if value is None:
        monkeypatch.delenv('AADS_MCP_BRIDGE', raising=False)
    else:
        monkeypatch.setenv('AADS_MCP_BRIDGE', value)
    run = AsyncMock()
    monkeypatch.setattr(relay, '_run_relay', run)

    async def scenario():
        out = await relay.ask(ORIGIN, '담당', '질문', '맥락', GOAL)
        await asyncio.gather(*list(relay._running))
        assert out['sent'] and not out.get('queued', False)
        assert setup_relay.rows[0]['status'] == 'pending'
        run.assert_awaited_once()

    asyncio.run(scenario())
