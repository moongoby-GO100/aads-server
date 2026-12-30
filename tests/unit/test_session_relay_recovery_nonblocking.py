import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from app.core import db_pool
from app.services import chat_service, session_relay as relay

pytestmark = pytest.mark.asyncio


@pytest.fixture
def setup_relay(monkeypatch):
    rows = {
        'busy-relay': {'id': 'busy-relay', 'origin': 'busy', 'pending_reply': 'busy reply', 'goal_id': None, 'created_at': 1, 'status': 'pending', 'error': None},
        'free-relay': {'id': 'free-relay', 'origin': 'free', 'pending_reply': 'free reply', 'goal_id': None, 'created_at': 2, 'status': 'pending', 'error': None},
    }
    deliveries = []
    release = asyncio.Event()
    started = asyncio.Event()
    questions = []

    class Pool:
        async def execute(self, sql, *args):
            return 'UPDATE 1' if "status='queued'" in sql else 'UPDATE 0'

        async def fetch(self, sql, *args):
            if "r.status = 'blocked'" in sql:
                return []
            return [{'id': 'question', 'origin': 'sender', 'target': 'target', 'question': 'hello', 'context': '', 'goal_id': None}]

        async def fetchrow(self, *args):
            return {'title': 'sender', 'role_key': 'role'}

        async def fetchval(self, sql, *args):
            # 운영본(8483a486)은 막는 질문 수를 직접 센다.
            return 0 if 'count(*)' in sql else 'role'

    pool = Pool()

    @asynccontextmanager
    async def guard(*args, **kwargs):
        yield pool

    async def pending(pool, expired):
        return [] if expired else [row.copy() for row in rows.values() if row['status'] == 'pending']

    async def close(conn, rid, reply):
        rows[rid].update(status='answered', pending_reply=None, error=None)
        return True

    async def stream(session_id, content, **kwargs):
        deliveries.append((session_id, content))
        if content == 'normal reply':
            started.set()
            await release.wait()
        yield 'done'

    async def question(*args):
        questions.append(args[0])

    monkeypatch.setattr(db_pool, 'get_pool', lambda: pool)
    monkeypatch.setattr(relay, '_running', set())
    monkeypatch.setattr(relay, '_active_relays', set())
    monkeypatch.setattr(relay, '_recovering_origins', set())
    monkeypatch.setattr(relay, '_DELIVER_LOCKS', {})
    monkeypatch.setattr(relay, '_reply_cursors', {False: None, True: None})
    monkeypatch.setattr(relay, '_reply_expired_first', False)
    monkeypatch.setattr(relay, '_reply_guard', guard)
    monkeypatch.setattr(relay, '_pair_guard', guard)
    monkeypatch.setattr(relay, '_recover_reply', AsyncMock(return_value='deliver'))
    monkeypatch.setattr(relay, '_close_reply', close)
    monkeypatch.setattr(relay, '_orphan_candidates', AsyncMock(return_value=[]))
    monkeypatch.setattr(relay, '_pending_replies', pending)
    monkeypatch.setattr(relay, '_pair_delivery_blocked', AsyncMock(return_value=False), raising=False)
    monkeypatch.setattr(relay, '_target_is_busy', AsyncMock(return_value=False))
    monkeypatch.setattr(relay, '_relay_paused', AsyncMock(return_value=False))
    monkeypatch.setattr(relay, '_run_relay', question)
    monkeypatch.setattr(chat_service, '_is_local_active_api_slot', lambda: True)
    monkeypatch.setattr(chat_service, 'handoff_internal_turn_if_standby', AsyncMock(return_value=False))
    monkeypatch.setattr(chat_service, '_resolve_auto_reaction_model_override', AsyncMock(return_value=None))
    monkeypatch.setattr(chat_service, 'send_message_stream', stream)
    return rows, deliveries, release, started, questions


async def test_busy_origin_does_not_block_sweeps_or_question(setup_relay):
    rows, deliveries, release, started, questions = setup_relay
    normal = asyncio.create_task(relay._deliver_answer('busy', 'normal reply'))
    await started.wait()
    before = rows['busy-relay'].copy()
    try:
        counts = await asyncio.wait_for(relay.reconcile_orphan_relays(), .2)
        assert counts['held'] == 1 and counts['delivered'] == 1
        result = await asyncio.wait_for(relay.dispatch_queued_relays(), .2)
        await asyncio.sleep(0)
        assert result['sent'] == 1 and questions == ['question']
        assert rows['busy-relay'] == before
        assert ('free', 'free reply') in deliveries
    finally:
        release.set()
        await normal
    await asyncio.gather(*relay._running)
    await relay.reconcile_orphan_relays()
    await asyncio.gather(*relay._running)
    assert deliveries.count(('busy', 'busy reply')) == 1
    assert rows['busy-relay']['status'] == 'answered'


async def test_stalled_decision_cancels_and_allows_retry(setup_relay, monkeypatch):
    rows, deliveries, _, _, _ = setup_relay
    monkeypatch.setattr(relay, '_REPLY_DECISION_TIMEOUT_SEC', .02, raising=False)
    entered = asyncio.Event()
    cleaned = asyncio.Event()
    lock_released = asyncio.Event()

    @asynccontextmanager
    async def guard(*args, **kwargs):
        try:
            yield object()
        finally:
            lock_released.set()

    async def stall(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    monkeypatch.setattr(relay, '_reply_guard', guard)
    monkeypatch.setattr(relay, '_recover_reply', stall)
    assert await asyncio.wait_for(relay._start_reply('busy-relay', 'busy', 'busy reply', None, recovery=True), .2) == 'held'
    assert entered.is_set()
    await asyncio.wait_for(cleaned.wait(), .2)
    await asyncio.sleep(0)
    assert lock_released.is_set()
    assert not relay._active_relays and not relay._recovering_origins
    assert rows['busy-relay']['status'] == 'pending'
    monkeypatch.setattr(relay, '_recover_reply', AsyncMock(return_value='deliver'))
    assert await relay._start_reply('busy-relay', 'busy', 'busy reply', None, recovery=True) == 'delivered'
    await asyncio.gather(*relay._running)
    assert deliveries.count(('busy', 'busy reply')) == 1


async def test_timeout_does_not_wait_for_slow_cancellation_cleanup(setup_relay, monkeypatch):
    monkeypatch.setattr(relay, '_REPLY_DECISION_TIMEOUT_SEC', .02, raising=False)
    cleanup_started = asyncio.Event()
    finish_cleanup = asyncio.Event()

    async def stall(*args):
        try:
            await asyncio.Event().wait()
        finally:
            cleanup_started.set()
            await finish_cleanup.wait()

    monkeypatch.setattr(relay, '_recover_reply', stall)
    try:
        assert await asyncio.wait_for(relay._start_reply('busy-relay', 'busy', 'busy reply', None, recovery=True), .2) == 'held'
        await asyncio.wait_for(cleanup_started.wait(), .2)
        assert await relay._start_reply('busy-relay', 'busy', 'busy reply', None, recovery=True) == 'held'
    finally:
        finish_cleanup.set()
        await asyncio.gather(*relay._running, return_exceptions=True)
        await asyncio.sleep(0)
    assert not relay._active_relays and not relay._recovering_origins


async def test_ready_stream_survives_timeout(setup_relay, monkeypatch):
    _, deliveries, release, started, _ = setup_relay
    monkeypatch.setattr(relay, '_REPLY_DECISION_TIMEOUT_SEC', .02, raising=False)
    assert await relay._start_reply('busy-relay', 'busy', 'normal reply', None, recovery=True) == 'delivered'
    await started.wait()
    await asyncio.sleep(.04)
    assert relay._running and relay._active_relays
    release.set()
    await asyncio.gather(*relay._running)
    assert deliveries.count(('busy', 'normal reply')) == 1


async def test_external_cancellation_propagates(setup_relay, monkeypatch):
    entered = asyncio.Event()

    async def stall(*args):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(relay, '_recover_reply', stall)
    task = asyncio.create_task(relay._start_reply('busy-relay', 'busy', 'busy reply', None, recovery=True))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.gather(*relay._running, return_exceptions=True)
    await asyncio.sleep(0)
    assert not relay._active_relays and not relay._recovering_origins
