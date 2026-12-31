"""Backlog closure never starts a relay turn."""
from unittest.mock import AsyncMock
from contextlib import asynccontextmanager

import pytest

from app.services import session_relay as relay


@pytest.mark.asyncio
async def test_busy_origin_does_not_block_arrived_reply(monkeypatch):
    row = {"id": "relay-1", "origin": "busy", "pending_reply": "reply", "created_at": 1}
    conn = AsyncMock()
    conn.fetchrow.return_value = {"created_at": 1}

    @asynccontextmanager
    async def guard(*args, **kwargs):
        yield conn

    conn.transaction = lambda: guard()
    monkeypatch.setattr(relay, "_reply_guard", guard)
    monkeypatch.setattr(relay, "_marked_reply_arrived", AsyncMock(return_value=True))
    close = AsyncMock(return_value=True)
    monkeypatch.setattr(relay, "_close_reply", close)
    monkeypatch.setattr(relay, "_recovering_origins", {"busy"})
    assert await relay._close_arrived_backlog_row(object(), row) == "arrived"
    close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["deliver", "held"])
async def test_not_arrived_is_not_closed(monkeypatch, evidence):
    row = {"id": "r", "origin": "busy", "pending_reply": "reply", "created_at": 1}
    conn = AsyncMock()
    conn.fetchrow.return_value = {"created_at": 1}

    @asynccontextmanager
    async def guard(*args, **kwargs):
        yield conn

    conn.transaction = lambda: guard()
    monkeypatch.setattr(relay, "_reply_guard", guard)
    monkeypatch.setattr(relay, "_marked_reply_arrived", AsyncMock(return_value=False))
    close = AsyncMock()
    monkeypatch.setattr(relay, "_close_reply", close)
    assert await relay._close_arrived_backlog_row(object(), row) == "skipped"
    close.assert_not_awaited()


@pytest.mark.asyncio
async def test_contended_lock_and_active_relay_are_skipped(monkeypatch):
    row = {"id": "r", "origin": "o", "pending_reply": "reply", "created_at": 1}

    @asynccontextmanager
    async def guard(*args, **kwargs):
        yield None

    monkeypatch.setattr(relay, "_reply_guard", guard)
    monkeypatch.setattr(relay, "_active_relays", set())
    assert await relay._close_arrived_backlog_row(object(), row) == "skipped"
    monkeypatch.setattr(relay, "_active_relays", {"r"})
    assert await relay._close_arrived_backlog_row(object(), row) == "skipped"


@pytest.mark.asyncio
async def test_cursor_reaches_arrived_behind_235_undelivered(monkeypatch):
    rows = [{"id": str(i), "created_at": i} for i in range(236)]
    closed = []

    async def candidates(pool, kind):
        if kind == "unlinked":
            return []
        cursor = relay._backlog_cursors[kind]
        return [r for r in rows if cursor is None or r["created_at"] > cursor[0]][:5]

    async def examine(pool, row):
        if row["id"] == "235":
            closed.append(row["id"])
            return "arrived"
        return "skipped"

    monkeypatch.setattr(relay, "_backlog_cursors", {"arrived": None, "unlinked": None})
    monkeypatch.setattr(relay, "_BACKLOG_BATCH", 5)
    monkeypatch.setattr(relay, "_backlog_candidates", candidates)
    monkeypatch.setattr(relay, "_close_arrived_backlog_row", examine)
    for _ in range(48):
        await relay._reconcile_recovery_backlog(object())
    assert closed == ["235"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,answer,expected", [
    ("running", None, "skipped"), ("retrying", None, "skipped"),
    ("completed", None, "no_answer"),
    ("completed", {"id": "answer"}, "with_answer"),
])
async def test_unlinked_execution_outcomes(monkeypatch, status, answer, expected):
    row = {"id": "r", "target": "t", "target_execution_id": "e", "created_at": 1}
    conn = AsyncMock()
    conn.fetchrow.return_value = row
    conn.execute.return_value = "UPDATE 1"

    @asynccontextmanager
    async def guard(*args, **kwargs):
        yield conn

    conn.transaction = lambda: guard()
    monkeypatch.setattr(relay, "_active_relays", set())
    monkeypatch.setattr(relay, "_reply_guard", guard)
    monkeypatch.setattr(relay, "_execution_answer", AsyncMock(return_value=(status, answer)))
    assert await relay._close_unlinked_backlog_row(object(), row) == expected
    if expected == "skipped":
        conn.execute.assert_not_awaited()
    else:
        args = conn.execute.await_args.args
        assert args[2] == ("reply_expired_undelivered" if answer else "orphan_expired_unlinked")
        assert args[3] == ("answer" if answer else None)
        assert "answer_message_id IS NULL" in args[0]


@pytest.mark.asyncio
async def test_timeout_alternates_start_and_cleans_up(monkeypatch):
    import asyncio

    calls = []
    released = []

    async def candidates(pool, kind):
        calls.append(kind)
        try:
            await asyncio.sleep(1)
        finally:
            released.append(kind)
        return []

    monkeypatch.setattr(relay, "_backlog_unlinked_first", False)
    monkeypatch.setattr(relay, "_BACKLOG_BUDGET_SEC", 0.01)
    monkeypatch.setattr(relay, "_backlog_candidates", candidates)
    for _ in range(2):
        result = await relay._reconcile_recovery_backlog(object())
        assert result["timeout"] == 1
    assert calls == released == ["arrived", "unlinked"]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["pending", "claimed"])
async def test_deferred_reply_is_held(monkeypatch, state):
    rid = "11111111-1111-4111-8111-111111111111"
    reply = relay._format_reply("담당", "질문", "답", rid)
    conn = AsyncMock()
    conn.fetch.return_value = [{"content": reply, "created_at": 1, "state": state}]
    assert await relay._reply_evidence(conn, rid, "origin", reply, 0) == "held"


@pytest.mark.asyncio
async def test_unlinked_query_excludes_recent_and_urgent(monkeypatch):
    pool = AsyncMock()
    pool.fetch.return_value = []
    monkeypatch.setattr(relay, "_backlog_cursors", {"arrived": None, "unlinked": None})
    await relay._backlog_candidates(pool, "unlinked")
    sql = pool.fetch.await_args.args[0]
    assert "created_at < now()" in sql
    assert "urgent_unconfirmed" in sql
    assert relay._URGENT_REQUEST_SQL in sql
    assert "answer_message_id IS NULL" in sql


@pytest.mark.asyncio
async def test_unlinked_without_execution_waits_for_target_running(monkeypatch):
    row = {"id": "r", "target": "t", "target_execution_id": None, "created_at": 1}
    conn = AsyncMock()
    conn.fetchrow.return_value = row
    conn.fetchval.return_value = True

    @asynccontextmanager
    async def guard(*args, **kwargs):
        yield conn

    conn.transaction = lambda: guard()
    monkeypatch.setattr(relay, "_active_relays", set())
    monkeypatch.setattr(relay, "_reply_guard", guard)
    monkeypatch.setattr(relay, "_find_tagged_execution", AsyncMock(return_value=None))
    assert await relay._close_unlinked_backlog_row(object(), row) == "skipped"
    assert "started_at" in conn.fetchval.await_args.args[0]
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_marker_validation_and_deferred_queue():
    rid = "11111111-1111-4111-8111-111111111111"
    other = "22222222-2222-4222-8222-222222222222"
    reply = relay._format_reply("담당", "질문", "답", rid)
    other_reply = relay._format_reply("담당", "질문", f"인용 (relay_id={rid})", other)
    conn = AsyncMock()
    conn.fetch.side_effect = [[], [{"content": other_reply}], []]
    assert not await relay._marked_reply_arrived(conn, rid, "origin", 0)
    conn.fetch.side_effect = [[], [{"content": other_reply + "\n\n" + reply}]]
    assert await relay._marked_reply_arrived(conn, rid, "origin", 0)
    for state in ("pending", "claimed"):
        conn.fetch.side_effect = [[{"content": reply}]]
        assert not await relay._marked_reply_arrived(conn, rid, "origin", 0)
        assert "status IN ('pending', 'claimed')" in conn.fetch.await_args.args[0]


@pytest.mark.asyncio
async def test_slow_row_advances_and_connection_cancellation_is_isolated(monkeypatch):
    import asyncio
    rows = [{"id": str(i), "created_at": i} for i in range(3)]
    closed = []
    async def candidates(pool, kind):
        if kind == "unlinked":
            return []
        cursor = relay._backlog_cursors[kind]
        return [r for r in rows if cursor is None or r["created_at"] > cursor[0]][:5]
    async def process(pool, row):
        if row["id"] == "0":
            await asyncio.sleep(1)
        if row["id"] == "1":
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        closed.append(row["id"])
        return "arrived"
    monkeypatch.setattr(relay, "_backlog_cursors", {"arrived": None, "unlinked": None})
    monkeypatch.setattr(relay, "_BACKLOG_ROW_TIMEOUT_SEC", 0.01)
    monkeypatch.setattr(relay, "_backlog_candidates", candidates)
    monkeypatch.setattr(relay, "_close_arrived_backlog_row", process)
    result = await relay._reconcile_recovery_backlog(object())
    assert result["timeout"] == 1 and result["skipped"] == 1
    assert closed == ["2"]
    await relay._reconcile_recovery_backlog(object())
    assert closed == ["2", "2"]


@pytest.mark.asyncio
async def test_external_cancellation_cleans_row_task(monkeypatch):
    import asyncio
    started, finished = asyncio.Event(), asyncio.Event()
    async def candidates(pool, kind):
        return [{"id": "r", "created_at": 1}]
    async def process(pool, row):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()
    monkeypatch.setattr(relay, "_backlog_unlinked_first", False)
    monkeypatch.setattr(relay, "_backlog_cursors", {"arrived": None, "unlinked": None})
    monkeypatch.setattr(relay, "_backlog_candidates", candidates)
    monkeypatch.setattr(relay, "_close_arrived_backlog_row", process)
    task = asyncio.create_task(relay._reconcile_recovery_backlog(object()))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


@pytest.mark.asyncio
async def test_entry_closes_old_arrival_when_origin_is_busy(monkeypatch):
    from app.core import db_pool
    from app.services import chat_service

    row = {"id": "old", "origin": "busy", "pending_reply": "reply", "created_at": 1}
    conn = AsyncMock()
    conn.fetchrow.return_value = {"created_at": 1}

    @asynccontextmanager
    async def guard(*args, **kwargs):
        yield conn

    async def candidates(pool, kind):
        return [row] if kind == "arrived" else []

    conn.transaction = lambda: guard()
    monkeypatch.setattr(db_pool, "get_pool", lambda: object())
    monkeypatch.setattr(chat_service, "_is_local_active_api_slot", lambda: True)
    monkeypatch.setattr(relay, "_orphan_candidates", AsyncMock(return_value=[]))
    monkeypatch.setattr(relay, "_reconcile_pending_replies", AsyncMock(return_value={"held": 1}))
    monkeypatch.setattr(relay, "_backlog_candidates", candidates)
    monkeypatch.setattr(relay, "_backlog_cursors", {"arrived": None, "unlinked": None})
    monkeypatch.setattr(relay, "_recovering_origins", {"busy"})
    monkeypatch.setattr(relay, "_reply_guard", guard)
    monkeypatch.setattr(relay, "_marked_reply_arrived", AsyncMock(return_value=True))
    close = AsyncMock(return_value=True)
    monkeypatch.setattr(relay, "_close_reply", close)
    deliver = AsyncMock()
    monkeypatch.setattr(relay, "_deliver_answer", deliver)
    await relay.reconcile_orphan_relays()
    close.assert_awaited_once()
    deliver.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("external_cancel", [False, True])
async def test_row_cleanup_survives_deadline_and_external_cancel(monkeypatch, external_cancel):
    import asyncio

    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_finished = asyncio.Event()
    deadline_processed = asyncio.Event()
    row_tasks = []
    cancellations = []
    deadline = None
    original_timeout_at = asyncio.timeout_at

    def capture_timeout(when):
        nonlocal deadline
        deadline = original_timeout_at(when)
        return deadline

    async def candidates(pool, kind):
        return [{"id": "r", "created_at": 1}] if kind == "arrived" else []

    async def process(pool, row):
        task = asyncio.current_task()
        row_tasks.append(task)
        try:
            await asyncio.Event().wait()
        finally:
            cleanup_started.set()
            try:
                await release_cleanup.wait()
                cleanup_finished.set()
            finally:
                cancellations.append(task.cancelling())

    monkeypatch.setattr(relay, "_backlog_unlinked_first", False)
    monkeypatch.setattr(relay, "_backlog_cursors", {"arrived": None, "unlinked": None})
    monkeypatch.setattr(relay, "_BACKLOG_ROW_TIMEOUT_SEC", 0.01)
    monkeypatch.setattr(relay, "_backlog_candidates", candidates)
    monkeypatch.setattr(relay, "_close_arrived_backlog_row", process)
    monkeypatch.setattr(asyncio, "timeout_at", capture_timeout)
    parent = asyncio.create_task(relay._reconcile_recovery_backlog(object()))
    try:
        await asyncio.wait_for(cleanup_started.wait(), 1)
        loop = asyncio.get_running_loop()
        deadline.reschedule(loop.time() - 1)
        loop.call_later(0, deadline_processed.set)
        await asyncio.wait_for(deadline_processed.wait(), 1)
        assert deadline.expired()
        if external_cancel:
            parent.cancel()
            await asyncio.sleep(0)
        assert not parent.done()
    finally:
        release_cleanup.set()
    if external_cancel:
        with pytest.raises(asyncio.CancelledError):
            await parent
    else:
        result = await parent
        assert result["timeout"] == 2
    assert cleanup_finished.is_set()
    assert cancellations == [1]
    assert len(row_tasks) == 1 and row_tasks[0].done()


@pytest.mark.asyncio
async def test_backlog_goal_filter_only_applies_to_unlinked(monkeypatch):
    pool = AsyncMock()
    pool.fetch.return_value = []
    monkeypatch.setattr(relay, "_backlog_cursors", {"arrived": None, "unlinked": None})
    await relay._backlog_candidates(pool, "unlinked")
    unlinked = pool.fetch.await_args.args[0]
    assert relay._GOAL_RUNNING_SQL in unlinked
    assert "status='pending'" in unlinked
    assert "pending_reply IS NULL" in unlinked and "answer_message_id IS NULL" in unlinked
    await relay._backlog_candidates(pool, "arrived")
    arrived = pool.fetch.await_args.args[0]
    assert relay._GOAL_RUNNING_SQL not in arrived
    assert "pending_reply IS NOT NULL" in arrived


@pytest.mark.asyncio
@pytest.mark.parametrize("goal_id,paused,answer,update,expected", [
    ("goal", True, None, "UPDATE 1", "skipped"),
    ("goal", True, {"id": "answer"}, "UPDATE 1", "skipped"),
    ("goal", False, None, "UPDATE 1", "no_answer"),
    ("goal", False, {"id": "answer"}, "UPDATE 1", "with_answer"),
    (None, False, None, "UPDATE 1", "no_answer"),
    (None, False, {"id": "answer"}, "UPDATE 1", "with_answer"),
    ("goal", False, None, "UPDATE 0", "skipped"),
])
async def test_unlinked_goal_rechecked_under_share_lock(monkeypatch, goal_id, paused, answer, update, expected):
    row = {"id": "r", "target": "t", "target_execution_id": "e", "created_at": 1, "goal_id": goal_id}
    conn = AsyncMock()
    conn.fetchrow.return_value = row
    conn.fetchval.return_value = paused
    conn.execute.return_value = update

    @asynccontextmanager
    async def guard(*args, **kwargs):
        yield conn

    conn.transaction = lambda: guard()
    monkeypatch.setattr(relay, "_active_relays", set())
    monkeypatch.setattr(relay, "_reply_guard", guard)
    monkeypatch.setattr(relay, "_execution_answer", AsyncMock(return_value=("completed", answer)))
    run = AsyncMock()
    deliver = AsyncMock()
    monkeypatch.setattr(relay, "_run_relay", run)
    monkeypatch.setattr(relay, "_deliver_answer", deliver)
    assert await relay._close_unlinked_backlog_row(object(), row) == expected
    select = conn.fetchrow.await_args.args[0]
    assert relay._GOAL_RUNNING_SQL in select
    assert "status='pending'" in select and "pending_reply IS NULL" in select
    assert "answer_message_id IS NULL" in select
    if goal_id:
        lock = conn.fetchval.await_args.args[0]
        assert "FOR SHARE" in lock and "paused_at" in lock
    else:
        conn.fetchval.assert_not_awaited()
    if paused:
        conn.execute.assert_not_awaited()
    else:
        sql = conn.execute.await_args.args[0]
        assert relay._GOAL_RUNNING_SQL in sql
        assert "status='pending'" in sql and "pending_reply IS NULL" in sql
        assert "answer_message_id IS NULL" in sql
    run.assert_not_awaited()
    deliver.assert_not_awaited()


@pytest.mark.asyncio
async def test_unlinked_requery_rejects_excluded_rows(monkeypatch):
    conn = AsyncMock()
    conn.fetchrow.return_value = None

    @asynccontextmanager
    async def guard(*args, **kwargs):
        yield conn

    conn.transaction = lambda: guard()
    monkeypatch.setattr(relay, "_active_relays", set())
    monkeypatch.setattr(relay, "_reply_guard", guard)
    run, deliver = AsyncMock(), AsyncMock()
    monkeypatch.setattr(relay, "_run_relay", run)
    monkeypatch.setattr(relay, "_deliver_answer", deliver)
    assert await relay._close_unlinked_backlog_row(object(), {"id": "r"}) == "skipped"
    sql = conn.fetchrow.await_args.args[0]
    assert relay._GOAL_RUNNING_SQL in sql
    assert "status='pending'" in sql and "pending_reply IS NULL" in sql
    assert "answer_message_id IS NULL" in sql
    conn.execute.assert_not_awaited()
    run.assert_not_awaited()
    deliver.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("lock_blocks", [False, True])
async def test_unlinked_update_zero_and_locked_goal_are_counted(monkeypatch, lock_blocks):
    import asyncio

    row = {"id": "r", "target": "t", "target_execution_id": "e", "created_at": 1, "goal_id": "goal"}
    conn = AsyncMock()
    conn.fetchrow.return_value = row
    conn.execute.return_value = "UPDATE 0"
    if lock_blocks:
        async def wait_for_lock(*args):
            await asyncio.Event().wait()
        conn.fetchval.side_effect = wait_for_lock
    else:
        conn.fetchval.return_value = False

    @asynccontextmanager
    async def guard(*args, **kwargs):
        yield conn

    async def candidates(pool, kind):
        return [row] if kind == "unlinked" else []

    conn.transaction = lambda: guard()
    monkeypatch.setattr(relay, "_active_relays", set())
    monkeypatch.setattr(relay, "_reply_guard", guard)
    monkeypatch.setattr(relay, "_execution_answer", AsyncMock(return_value=("completed", None)))
    monkeypatch.setattr(relay, "_backlog_candidates", candidates)
    monkeypatch.setattr(relay, "_backlog_cursors", {"arrived": None, "unlinked": None})
    monkeypatch.setattr(relay, "_BACKLOG_ROW_TIMEOUT_SEC", 0.01)
    run, deliver = AsyncMock(), AsyncMock()
    monkeypatch.setattr(relay, "_run_relay", run)
    monkeypatch.setattr(relay, "_deliver_answer", deliver)
    result = await relay._reconcile_recovery_backlog(object())
    assert result["timeout" if lock_blocks else "skipped"] == 1
    if lock_blocks:
        conn.execute.assert_not_awaited()
    else:
        conn.execute.assert_awaited_once()
    run.assert_not_awaited()
    deliver.assert_not_awaited()
