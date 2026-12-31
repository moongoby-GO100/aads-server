import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import goal_signals as signals


A = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
B = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def clear_cache():
    signals._instruction_cache.clear()
    signals._instruction_inflight.clear()
    signals._instruction_retry_after.clear()
    yield
    signals._instruction_cache.clear()
    signals._instruction_inflight.clear()
    signals._instruction_retry_after.clear()


class Conn:
    def __init__(self):
        self.calls = 0
        self.instruction = [{'gid': A.upper(), 't': NOW}]
        self.activity = [{'goal_id': A, 'last_activity_at': None, 'block_note': 'note'}]
        self.started = None
        self.release = None
        self.error = None

    async def fetch(self, sql, *args):
        if sql == signals.LAST_ACTIVITY_SQL:
            return self.activity
        assert sql == signals.INSTRUCTION_ACTIVITY_SQL
        self.calls += 1
        if self.started:
            self.started.set()
            await self.release.wait()
        if self.error:
            raise self.error
        return self.instruction


def test_ttl_expiry_scan_days_and_fresh(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(signals, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    conn = Conn()

    async def run():
        await signals.fetch_activity(conn, [A])
        await signals.fetch_activity(conn, [A])
        assert conn.calls == 1
        clock[0] += 60
        await signals.fetch_activity(conn, [A])
        assert conn.calls == 2
        await signals.fetch_activity(conn, [A], scan_days=15)
        await signals.fetch_activity(conn, [A], fresh=True)
        await signals.fetch_activity(conn, [A], fresh=True)
        assert conn.calls == 5
    asyncio.run(asyncio.wait_for(run(), 2))


def test_single_flight_and_stale_while_refreshing(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(signals, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    conn = Conn()

    async def run():
        conn.started, conn.release = asyncio.Event(), asyncio.Event()
        tasks = [asyncio.create_task(signals.fetch_activity(conn, [A])) for _ in range(5)]
        await conn.started.wait()
        await asyncio.sleep(0)
        assert conn.calls == 1
        conn.release.set()
        assert all(result[A]['last_activity_at'] == NOW for result in await asyncio.gather(*tasks))
        clock[0] += 60
        conn.started, conn.release = asyncio.Event(), asyncio.Event()
        conn.instruction = [{'gid': A, 't': NOW + timedelta(days=1)}]
        refresh = asyncio.create_task(signals.fetch_activity(conn, [A]))
        await conn.started.wait()
        stale = await asyncio.wait_for(signals.fetch_activity(conn, [A]), 1)
        assert stale[A]['last_activity_at'] == NOW
        conn.release.set()
        assert (await refresh)[A]['last_activity_at'] == NOW + timedelta(days=1)
        assert conn.calls == 2
    asyncio.run(asyncio.wait_for(run(), 2))


def test_failure_and_cancellation_release_single_flight(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(signals, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    conn = Conn()

    async def run():
        conn.error = RuntimeError('scan failed')
        with pytest.raises(RuntimeError, match='scan failed'):
            await signals.fetch_activity(conn, [A])
        conn.error = None
        await signals.fetch_activity(conn, [A])
        clock[0] += 60
        conn.error = RuntimeError('scan failed')
        assert (await signals.fetch_activity(conn, [A]))[A]['last_activity_at'] == NOW
        conn.error = None
        clock[0] += 10
        conn.started, conn.release = asyncio.Event(), asyncio.Event()
        task = asyncio.create_task(signals.fetch_activity(conn, [A]))
        await conn.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        conn.started = None
        await signals.fetch_activity(conn, [A])
        assert conn.calls == 5
    asyncio.run(asyncio.wait_for(run(), 2))


def test_cancelled_initial_refresh_releases_waiters():
    conn = Conn()

    async def run():
        conn.started, conn.release = asyncio.Event(), asyncio.Event()
        owner = asyncio.create_task(signals.fetch_activity(conn, [A]))
        await conn.started.wait()
        waiter = asyncio.create_task(signals.fetch_activity(conn, [A]))
        await asyncio.sleep(0)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        await asyncio.sleep(0)
        conn.release.set()
        assert (await waiter)[A]['last_activity_at'] == NOW
        assert conn.calls == 2
    asyncio.run(asyncio.wait_for(run(), 2))


def test_merge_requested_only_and_nulls():
    conn = Conn()
    conn.activity = [
        {'goal_id': A, 'last_activity_at': NOW + timedelta(days=1), 'block_note': 'x'},
        {'goal_id': B, 'last_activity_at': None, 'block_note': None},
        {'goal_id': 'unrequested', 'last_activity_at': NOW, 'block_note': None},
    ]
    conn.instruction = [{'gid': A.upper(), 't': NOW}, {'gid': B, 't': NOW}]
    result = asyncio.run(asyncio.wait_for(signals.fetch_activity(conn, [A, B]), 2))
    assert result == {A: {'last_activity_at': NOW + timedelta(days=1), 'block_note': 'x'},
                      B: {'last_activity_at': NOW, 'block_note': None}}
    conn.instruction = []
    conn.activity[0]['last_activity_at'] = None
    assert asyncio.run(asyncio.wait_for(signals.fetch_activity(conn, [A], fresh=True), 2))[A]['last_activity_at'] is None


def test_sql_split():
    assert 'instruction' not in signals.LAST_ACTIVITY_SQL.lower()
    assert 'GOAL_ID:' in signals.INSTRUCTION_ACTIVITY_SQL
    assert 'make_interval(days => $1::int)' in signals.INSTRUCTION_ACTIVITY_SQL


def test_new_event_loop_can_use_cache_after_refresh():
    conn = Conn()
    asyncio.run(asyncio.wait_for(signals.fetch_activity(conn, [A]), 2))
    asyncio.run(asyncio.wait_for(signals.fetch_activity(conn, [A]), 2))
    assert conn.calls == 1


def test_multiple_waiters_and_repeated_owner_cancellation():
    async def run():
        started, release = asyncio.Event(), asyncio.Event()
        connections = [Conn() for _ in range(4)]
        for conn in connections:
            conn.started, conn.release = started, release
        owner = asyncio.create_task(signals.fetch_activity(connections[0], [A]))
        await started.wait()
        waiters = [asyncio.create_task(signals.fetch_activity(conn, [A]))
                   for conn in connections[1:]]
        await asyncio.sleep(0)
        started.clear()
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        await started.wait()
        assert sum(conn.calls for conn in connections) == 2
        index = next(i for i, conn in enumerate(connections[1:]) if conn.calls)
        inherited = waiters[index]
        started.clear()
        inherited.cancel()
        with pytest.raises(asyncio.CancelledError):
            await inherited
        await started.wait()
        assert sum(conn.calls for conn in connections) == 3
        release.set()
        remaining = [task for task in waiters if task is not inherited]
        assert all(r[A]['last_activity_at'] == NOW for r in await asyncio.gather(*remaining))
        assert not signals._instruction_inflight
    asyncio.run(asyncio.wait_for(run(), 2))


def test_waiter_cancellation_does_not_cancel_owner():
    async def run():
        conn = Conn()
        conn.started, conn.release = asyncio.Event(), asyncio.Event()
        owner = asyncio.create_task(signals.fetch_activity(conn, [A]))
        await conn.started.wait()
        waiter = asyncio.create_task(signals.fetch_activity(conn, [A]))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        conn.release.set()
        assert (await owner)[A]['last_activity_at'] == NOW
        assert conn.calls == 1
    asyncio.run(asyncio.wait_for(run(), 2))


def test_initial_failure_waiters_and_signals_fallback():
    async def run():
        conn = Conn()
        conn.started, conn.release = asyncio.Event(), asyncio.Event()
        conn.error = ValueError('private instruction')
        owner = asyncio.create_task(signals.fetch_activity(conn, [A]))
        await conn.started.wait()
        waiters = [asyncio.create_task(signals.fetch_activity(conn, [A])) for _ in range(2)]
        await asyncio.sleep(0)
        conn.release.set()
        results = await asyncio.gather(owner, *waiters, return_exceptions=True)
        assert isinstance(results[0], ValueError)
        assert all(isinstance(e, RuntimeError) and 'ValueError' in str(e) for e in results[1:])
        assert results[1] is not results[2]
        conn.started = None
        result = await signals.signals_for_rows(conn, [{'id': A, 'status': 'active'}], now=NOW)
        assert result[A]['last_activity_at'] is None
        assert result[A]['dormant'] is True
    asyncio.run(asyncio.wait_for(run(), 2))


def test_failure_cooldown_logging_recovery_and_immutable_cache(monkeypatch, caplog):
    clock = [100.0]
    monkeypatch.setattr(signals, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    conn = Conn()

    async def run():
        await signals.fetch_activity(conn, [A])
        with pytest.raises(TypeError):
            signals._instruction_cache[60][1][A] = NOW
        clock[0] += 60
        conn.error = ValueError('secret instruction content')
        assert (await signals.fetch_activity(conn, [A]))[A]['last_activity_at'] == NOW
        assert 'ValueError' in caplog.text and 'scan_days=60' in caplog.text
        assert 'age_seconds=60.0' in caplog.text
        assert 'secret instruction content' not in caplog.text
        clock[0] += 9
        await signals.fetch_activity(conn, [A])
        assert conn.calls == 2
        clock[0] += 1
        conn.error = None
        conn.instruction = [{'gid': A, 't': NOW + timedelta(days=1)}]
        assert (await signals.fetch_activity(conn, [A]))[A]['last_activity_at'] == NOW + timedelta(days=1)
        assert conn.calls == 3
    asyncio.run(asyncio.wait_for(run(), 2))
