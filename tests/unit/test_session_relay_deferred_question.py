"""Relay questions deferred during admission must remain recoverable."""
import asyncio
import copy
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest

from app.core import db_pool
from app.services import chat_service as cs, session_relay as relay

RID = '11111111-1111-4111-8111-111111111111'
OTHER = '22222222-2222-4222-8222-222222222222'
TARGET = '33333333-3333-4333-8333-333333333333'
ORIGIN = '44444444-4444-4444-8444-444444444444'
EXEC = '55555555-5555-4555-8555-555555555555'


class Pool:
    def __init__(self):
        self.status = 'pending'
        self.rows = [dict(session=TARGET, message=f'(relay_id={RID})', status='pending'),
                     dict(session=TARGET, message=f'(relay_id={OTHER})', status='pending'),
                     dict(session=ORIGIN, message=f'(relay_id={RID})', status='pending')]
        self.fail_update = False
        self.fail_cancel = False
        self.no_update = False
        self.execution = None
        self.reply = None
        self.context = 'shared content'
        self.insert = None

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        snapshot = copy.deepcopy((self.status, self.rows))
        try:
            yield
        except Exception:
            self.status, self.rows = snapshot
            raise

    async def execute(self, sql, *args):
        if sql.startswith('INSERT INTO session_relay'):
            self.insert = (sql, args)
            return 'INSERT 0 1'
        if "UPDATE session_relay r SET status='failed'" in sql:
            return 'UPDATE 0'
        if 'UPDATE chat_deferred_reactions' in sql:
            if self.fail_cancel:
                raise ValueError('private question must not be logged')
            assert 'strpos(' in sql
            matches = [r for r in self.rows if r['session'] == args[0] and r['status'] == 'pending' and args[1] in r['message']]
            for row in matches:
                row['status'] = 'cancelled'
            return f'UPDATE {len(matches)}'
        if "SET status='queued'" in sql:
            if self.fail_update:
                raise ValueError('private question must not be logged')
            if self.no_update:
                return 'UPDATE 0'
            self.status = 'queued'
            return 'UPDATE 1'
        if "status='failed'" in sql:
            self.status = 'failed'
            return 'UPDATE 1'
        if "status='pending' WHERE id=$1::uuid AND status='queued'" in sql:
            if self.status != 'queued':
                return 'UPDATE 0'
            self.status = 'pending'
            return 'UPDATE 1'
        if 'SET target_execution_id' in sql:
            self.execution = args[1]
            return 'UPDATE 1'
        if 'SET pending_reply = $2' in sql:
            self.reply = args[1]
            return 'UPDATE 1'
        if "SET status='answered'" in sql:
            self.status = 'answered'
            return 'UPDATE 1'
        return 'UPDATE 0'

    async def fetch(self, sql, *args):
        if 'SELECT id, origin, target, question, context, goal_id' in sql and self.status == 'queued':
            return [dict(id=RID, origin=ORIGIN, target=TARGET, question='question', context=self.context, goal_id=None)]
        return []

    async def fetchrow(self, sql, *args):
        if 'FROM chat_messages' in sql:
            return dict(id=OTHER, content='answer with deferred word', intent='')
        return dict(title='origin', role_key='')

    async def fetchval(self, sql, *args):
        if 'SELECT count(*) FROM session_relay' in sql:  # 운영본의 같은 쌍 대기 건수 조회
            return 0
        return 'target'


@pytest.fixture
def env(monkeypatch):
    pool = Pool()
    monkeypatch.setattr(db_pool, 'get_pool', lambda: pool)
    monkeypatch.setattr(relay, '_relay_paused', AsyncMock(return_value=False))
    monkeypatch.setattr(relay, '_target_is_busy', AsyncMock(return_value=False))
    monkeypatch.setattr(relay, '_pair_delivery_blocked', AsyncMock(return_value=False), raising=False)
    monkeypatch.setattr(relay, 'reconcile_orphan_relays', AsyncMock(return_value={'answered': 0, 'failed': 0}))
    monkeypatch.setattr(relay, '_original_answer', AsyncMock(side_effect=lambda _pool, _id, answer: answer), raising=False)
    monkeypatch.setattr(cs, '_resolve_auto_reaction_model_override', AsyncMock(return_value=None))
    monkeypatch.setattr(relay, '_deliver_answer', AsyncMock(return_value=True))
    @asynccontextmanager
    async def guard(*args, **kwargs):
        yield pool
    monkeypatch.setattr(relay, '_pair_guard', guard)
    monkeypatch.setattr(relay, '_reply_guard', guard)
    return pool


def stream(monkeypatch, chunks):
    async def send(**kwargs):
        for chunk in chunks:
            yield chunk
    monkeypatch.setattr(cs, 'send_message_stream', send)


async def run():
    await relay._run_relay(RID, TARGET, 'question', ORIGIN, 'question')


@pytest.mark.asyncio
async def test_deferred_requeues_only_matching_row_and_dispatches_once(env, monkeypatch):
    stream(monkeypatch, ['data: {"type":"deferred"}\n\n'])
    await run()
    assert env.status == 'queued'
    assert [r['status'] for r in env.rows] == ['cancelled', 'pending', 'pending']
    relay._deliver_answer.assert_not_awaited()
    prompts = []
    async def send(**kwargs):
        prompts.append(kwargs['content'])
        yield f'data: {{"type":"done", "execution_id":"{EXEC}"}}\n\n'
    monkeypatch.setattr(cs, 'send_message_stream', send)
    await relay.dispatch_queued_relays()
    await asyncio.gather(*list(relay._running))
    await relay.dispatch_queued_relays()
    assert len(prompts) == 1 and 'shared content' in prompts[0]
    assert env.status == 'answered'
    relay._deliver_answer.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['claimed', 'no_update', 'db_error', 'cancel_error'])
async def test_deferred_races_and_errors_keep_pending(env, monkeypatch, case):
    if case == 'claimed':
        env.rows[0]['status'] = 'claimed'
    elif case == 'no_update':
        env.no_update = True
    elif case == 'db_error':
        env.fail_update = True
    else:
        env.fail_cancel = True
    log = Mock()
    monkeypatch.setattr(relay.logger, 'warning', log)
    stream(monkeypatch, ['data: {"type":"deferred"}\n\n'])
    await run()
    assert env.status == 'pending'
    assert env.rows[0]['status'] == ('claimed' if case == 'claimed' else 'pending')
    relay._deliver_answer.assert_not_awaited()
    if case != 'claimed':
        log.assert_called_once()
        assert RID not in str(log.call_args) and 'private question' not in str(log.call_args)
        assert RID[:8] in str(log.call_args)
    else:
        log.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('chunks,expected', [
    (['data: {"type":"delta", "content":"deferred"}', f'data: {{"execution_id":"{EXEC}"}}'], 'answered'),
    (['data: {"type":"error", "content":"deferred"}'], 'failed'),
])
async def test_non_deferred_stream(env, monkeypatch, chunks, expected):
    stream(monkeypatch, chunks)
    await run()
    assert env.status == expected
    assert relay._deliver_answer.await_count == (expected == 'answered')


@pytest.mark.asyncio
@pytest.mark.parametrize('has_context', [True, False])
async def test_immediate_ask_supports_context_schema(env, monkeypatch, has_context):
    from app.services import session_mission

    monkeypatch.setattr(relay, '_hop_basis', AsyncMock(return_value=(0, 'test')))
    monkeypatch.setattr(relay, '_resolve_target', AsyncMock(return_value={'id': TARGET, 'title': 'target', 'role_key': ''}))
    monkeypatch.setattr(relay, '_relay_goal', AsyncMock(return_value=None))
    monkeypatch.setattr(relay, '_relay_pause_reason', AsyncMock(return_value=''))
    monkeypatch.setattr(relay, '_pair_in_flight', AsyncMock(return_value=False))
    monkeypatch.setattr(relay, '_pair_queue_error', AsyncMock(return_value=None), raising=False)
    monkeypatch.setattr(relay, '_has_relay_context', AsyncMock(return_value=has_context))
    monkeypatch.setattr(session_mission, 'is_mission_flag_on', AsyncMock(return_value=False))
    monkeypatch.setattr(relay, '_run_relay', AsyncMock())
    env.fetchval = AsyncMock(return_value=0)
    context = 'x' * (relay.CONTEXT_LIMIT + 20)
    result = await relay.ask(ORIGIN, 'target', 'question', context=context)
    await asyncio.gather(*list(relay._running))
    assert result['sent']
    sql, args = env.insert
    assert (', context' in sql) is has_context
    if has_context:
        assert args[-1] == context[:relay.CONTEXT_LIMIT]
    assert context[:relay.CONTEXT_LIMIT] in relay._run_relay.await_args.args[2]
