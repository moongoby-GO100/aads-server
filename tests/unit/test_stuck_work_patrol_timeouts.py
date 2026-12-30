"""순찰 잠금 경합과 취소된 SQL의 거래 복구를 검증한다."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from asyncpg import QueryCanceledError
from structlog.testing import capture_logs

from app.services import stuck_work_patrol as patrol
from tests.unit.test_stuck_work_patrol import NOW, SESSION, TENANT, item

pytest_plugins = ("tests.unit.test_stuck_work_patrol",)
pytestmark = [pytest.mark.patrol_real, pytest.mark.asyncio]


async def test_outcome_budget_exhausted_holds_previous_item_only(conn, monkeypatch):
    old = item("todo", item_id=str(UUID(int=123)))
    new = item("todo", item_id=str(UUID(int=124)))
    conn.record_history([patrol._message_keys(old)], NOW - timedelta(hours=25))
    monkeypatch.setattr(patrol, "_OUTCOME_SECONDS", 0)
    stats = patrol._CycleStats()
    async with conn.transaction():
        notices, _ = await patrol._prepare(conn, [old, new], NOW, limit=1, nudge_sessions=set(), stats=stats)
    assert len(notices) == 1 and new["item_id"] in notices[0].message
    assert old["item_id"] not in notices[0].message
    assert patrol._OUTCOME not in conn.sql
    assert "outcomes" in stats.skipped


async def test_busy_nudge_lock_skips_only_todos(conn, delivery, monkeypatch):
    now = datetime.now(UTC)
    conn.locks["todo_nudge"] = False
    patrol.todo_nudge.resolve_settings.return_value = (True, None)
    monkeypatch.setattr(patrol.todo_nudge, "fetch_candidates", AsyncMock(return_value=[]))
    conn.rows[patrol._TODOS] = [item("todo")]
    conn.rows[patrol._APPROVALS] = [item("approval", expires_at=now + timedelta(hours=3))]
    conn.rows[patrol._DOCUMENTS] = [item("document")]
    conn.rows[patrol._RUNNER_JOBS] = [item("runner_job")]
    conn.rows[patrol._MILESTONES] = [item("milestone")]
    conn.rows[patrol._DEPLOYS] = [item("deploy", status="blocked")]

    with capture_logs() as logs:
        assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())
    assert patrol._TODOS not in conn.sql
    assert all("pg_advisory_xact_lock" not in sql for sql in conn.sql)
    message = conn.messages[0]["content"]
    assert "근거 todo" not in message
    for kind in ("approval", "document", "runner_job", "milestone", "deploy"):
        assert f"근거 {kind}" in message
    cycle = logs[-1]
    assert "todos" in cycle["skipped_stages"]
    assert cycle["stage_ms"]["todo_lock"] >= 0


async def test_busy_lock_still_excludes_nudge_sessions(conn, delivery, monkeypatch):
    conn.locks["todo_nudge"] = False
    patrol.todo_nudge.resolve_settings.return_value = (True, None)
    target = item("todo", created_at=NOW)
    monkeypatch.setattr(patrol.todo_nudge, "fetch_candidates", AsyncMock(return_value=[target]))
    recent = str(UUID(int=21))
    conn.rows[patrol._RECENT_NUDGES] = [{"session_id": recent}]
    other = str(UUID(int=22))
    conn.rows[patrol._DEPLOYS] = [
        item("deploy", item_id=sid, session_id=sid, status="blocked") for sid in (SESSION, recent, other)
    ]
    assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())
    assert [msg["session_id"] for msg in conn.messages] == [other]


async def test_lock_request_timeout_keeps_other_scans(conn, delivery, monkeypatch):
    conn.rows[patrol._TODOS] = [item("todo")]
    conn.rows[patrol._DEPLOYS] = [item("deploy", status="blocked")]
    fetchval = conn.fetchval

    async def stalled_lock(sql, key):
        if key == "todo_nudge":
            await asyncio.Event().wait()
        return await fetchval(sql, key)

    monkeypatch.setattr(conn, "fetchval", stalled_lock)
    monkeypatch.setattr(patrol, "_TODO_LOCK_SECONDS", 0.01)
    with capture_logs() as logs:
        assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())
    assert patrol._TODOS not in conn.sql
    assert "근거 deploy" in conn.messages[0]["content"]
    assert logs[-1]["skipped_stages"] == ["todo_lock", "todos"]


async def test_nudge_query_cancellation_excludes_only_at_risk_sessions(conn, delivery, monkeypatch):
    patrol.todo_nudge.resolve_settings.return_value = (True, None)
    monkeypatch.setattr(patrol.todo_nudge, "fetch_candidates", AsyncMock(side_effect=QueryCanceledError()))
    conn.rows[patrol._NUDGE_RISK] = [{"session_id": SESSION}]
    other = str(UUID(int=21))
    conn.rows[patrol._TODOS] = [item("todo", session_id=other)]
    conn.rows[patrol._DEPLOYS] = [
        item("deploy", status="blocked"),
        item("deploy", item_id="other", session_id=other, status="blocked"),
    ]
    with capture_logs() as logs:
        assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())
    assert patrol._TODOS not in conn.sql
    assert [msg["session_id"] for msg in conn.messages] == [other]
    assert logs[-1]["skipped_stages"] == ["nudge_sessions", "todos"]


@pytest.mark.parametrize("error", [TimeoutError(), QueryCanceledError("statement timeout")])
async def test_history_cancel_rolls_back_savepoint_and_holds_all_sends(conn, delivery, monkeypatch, error):
    conn.rows[patrol._DEPLOYS] = [item("deploy", status="blocked")]
    conn.rows[patrol._DOCUMENTS] = [item("document", verdict="pass")]
    notify = AsyncMock()
    monkeypatch.setattr(patrol.ohvis_alert, "notify", notify)
    fetch = conn.fetch
    depths = []

    async def cancel(sql, *args):
        if sql == patrol._HISTORY:
            depths.append(conn.transaction_depth)
            raise error
        return await fetch(sql, *args)

    monkeypatch.setattr(conn, "fetch", cancel)
    with capture_logs() as logs:
        assert await patrol.run_stuck_work_patrol_cycle() == 0
    assert depths == [2, 2]
    assert not conn.messages and not patrol._send_tasks
    delivery.assert_not_awaited()
    notify.assert_not_awaited()
    failure, cycle = logs[-2:]
    assert failure["event"] == "stuck_work_patrol_history_lookup_failed"
    assert failure["error_type"] == type(error).__name__
    assert failure["elapsed_ms"] >= 0
    assert cycle["event"] == "stuck_work_patrol_cycle"
    assert cycle["scheduled"] == 0
    assert "history" in cycle["skipped_stages"]
    assert cycle["stage_ms"]["history"] == failure["elapsed_ms"]


async def test_history_materializes_time_status_before_body_filter():
    sql = patrol._HISTORY
    candidates = sql.split("deferred_candidates AS MATERIALIZED (", 1)[1].split("), deferred AS", 1)[0]
    deferred = sql.split("), deferred AS", 1)[1].split("), notices AS", 1)[0]
    assert "system_message" in candidates and "LIKE" not in candidates
    assert "COALESCE(q.completed_at, q.created_at)" in candidates
    assert "q.status IN ('pending', 'claimed')" in candidates
    assert "system_message LIKE" in deferred and "JOIN chat_sessions" in deferred
    assert "s.tenant_id = ANY($3::uuid[])" in deferred


@pytest.mark.parametrize("error", [TimeoutError(), QueryCanceledError("statement timeout")])
@pytest.mark.parametrize("already_sent", [False, True])
async def test_history_timeout_retry_succeeds_with_lock_and_report(conn, delivery, monkeypatch, error, already_sent):
    row = item("deploy", status="blocked")
    conn.rows[patrol._DEPLOYS] = [row]
    conn.rows[patrol._DOCUMENTS] = [item("document", verdict="pass")]
    notify = AsyncMock()
    monkeypatch.setattr(patrol.ohvis_alert, "notify", notify)
    if already_sent:
        conn.record_history([patrol._message_keys(row)], datetime.now(UTC))
    fetch = conn.fetch
    depths = []

    async def flaky(sql, *args):
        if sql == patrol._HISTORY:
            depths.append(conn.transaction_depth)
            if len(depths) == 1:
                raise error
        return await fetch(sql, *args)

    monkeypatch.setattr(conn, "fetch", flaky)
    with capture_logs() as logs:
        assert await patrol.run_stuck_work_patrol_cycle() == (0 if already_sent else 1)
    await asyncio.gather(*patrol._send_tasks.values())
    assert depths == [2, 2]
    assert patrol._LOCK in conn.sql
    assert len(conn.messages) == (0 if already_sent else 1)
    notify.assert_awaited_once()
    assert "근거 document" in notify.await_args.args[1]
    cycle = logs[-1]
    assert "history" not in cycle["skipped_stages"]
    assert "human_report" not in cycle["skipped_stages"]
    assert cycle["history_retried"] is True


@pytest.mark.parametrize("error,cycle_seconds", [(RuntimeError("failed"), 30), (TimeoutError(), 0.5)])
async def test_history_no_retry_for_other_error_or_insufficient_time(conn, delivery, monkeypatch, error, cycle_seconds):
    conn.rows[patrol._DEPLOYS] = [item("deploy", status="blocked")]
    monkeypatch.setattr(patrol, "_CYCLE_SECONDS", cycle_seconds)
    fetch = conn.fetch
    attempts = []

    async def fail(sql, *args):
        if sql == patrol._HISTORY:
            attempts.append(conn.transaction_depth)
            raise error
        return await fetch(sql, *args)

    monkeypatch.setattr(conn, "fetch", fail)
    with capture_logs() as logs:
        assert await patrol.run_stuck_work_patrol_cycle() == 0
    assert attempts == [2]
    assert not conn.messages and not patrol._send_tasks
    assert logs[-1]["event"] == "stuck_work_patrol_cycle"


@pytest.mark.parametrize("session_id", [SESSION, str(UUID(int=21))])
async def test_recent_history_survives_reassignment(conn, session_id, monkeypatch):
    original = item("deploy", status="blocked")
    moved = {**original, "session_id": session_id}
    assert patrol._message_keys(original) == patrol._message_keys(moved)
    conn.record_history([patrol._message_keys(original)], NOW - timedelta(hours=23))
    conn.history[0]["session_id"] = SESSION
    fetch = conn.fetch

    async def scoped_history(sql, *args):
        if sql == patrol._HISTORY:
            assert set(args[2]) == {TENANT}
            assert "m.tenant_id = ANY($3::uuid[])" in sql
            assert "m.session_id" not in sql
            assert "AS MATERIALIZED" in sql
            assert sql.index("m.intent IN") < sql.index("regexp_matches")
        return await fetch(sql, *args)

    monkeypatch.setattr(conn, "fetch", scoped_history)
    async with conn.transaction():
        notices, _ = await patrol._prepare(conn, [moved], NOW, limit=1, nudge_sessions=set())
    assert not notices


async def test_approval_todos_are_fetched_once_for_matching_pairs(conn, monkeypatch):
    other = str(UUID(int=21))
    cards = [item("approval", item_id="same", session_id=sid) for sid in (SESSION, other)]
    conn.rows[patrol._APPROVALS] = cards
    calls = []
    fetch = conn.fetch

    async def batch(sql, *args):
        if sql == patrol._APPROVED_CARD_TODO:
            calls.append(args)
            return [{"id": 9, "session_id": UUID(other), "status": "completed",
                     "metadata": {"card_id": "same"}}]
        return await fetch(sql, *args)

    monkeypatch.setattr(conn, "fetch", batch)
    rows, _ = await patrol._scan(conn, NOW, (False, set()))
    assert len(calls) == 1
    assert {(str(sid), card) for sid, card in zip(*calls[0], strict=True)} == {
        (SESSION, "same"), (other, "same")}
    assert [(row["session_id"], row["item_id"]) for row in rows] == [(SESSION, "same")]
    sql = patrol._APPROVED_CARD_TODO.lower()
    assert "distinct on (t.session_id, t.metadata->>'card_id')" in sql
    assert "t.session_id = cards.session_id and t.metadata->>'card_id' = cards.card_id" in sql
    assert "order by t.session_id, t.metadata->>'card_id', t.id desc" in sql


async def test_approval_budget_only_holds_pending_todos(conn, monkeypatch):
    cards = [item("approval", item_id=name) for name in ("missing", "done", "pending")]
    conn.rows[patrol._APPROVALS] = cards
    fetch = conn.fetch

    async def batch(sql, *args):
        if sql == patrol._APPROVED_CARD_TODO:
            return [{"id": i, "session_id": UUID(SESSION), "status": status,
                     "metadata": {"card_id": name}} for i, (name, status) in enumerate(
                         [("done", "completed"), ("pending", "pending")])]
        return await fetch(sql, *args)

    monkeypatch.setattr(conn, "fetch", batch)
    monkeypatch.setattr(patrol, "_OUTCOME_SECONDS", 0)
    handoff = AsyncMock()
    monkeypatch.setattr(patrol.runner_todo_sync, "_handoff_outcome", handoff)
    stats = patrol._CycleStats()
    with capture_logs() as logs:
        rows, _ = await patrol._scan(conn, NOW, (False, set()), stats=stats)
    assert [row["item_id"] for row in rows] == ["missing"]
    assert "approval_outcomes" in stats.skipped
    assert len([log for log in logs if log["event"] == "stuck_work_patrol_approval_outcome_budget_exhausted"]) == 1
    handoff.assert_not_awaited()


@pytest.mark.parametrize("error", [TimeoutError(), QueryCanceledError("cancelled")])
async def test_approval_batch_failure_holds_cards_and_keeps_other_scans(conn, monkeypatch, error):
    conn.rows[patrol._APPROVALS] = [item("approval", item_id="a"), item("approval", item_id="b")]
    conn.rows[patrol._DEPLOYS] = [item("deploy", status="blocked")]
    fetch = conn.fetch
    depths = []

    async def batch(sql, *args):
        if sql == patrol._APPROVED_CARD_TODO:
            depths.append(conn.transaction_depth)
            raise error
        return await fetch(sql, *args)

    monkeypatch.setattr(conn, "fetch", batch)
    stats = patrol._CycleStats()
    rows, _ = await patrol._scan(conn, NOW, (False, set()), stats=stats)
    assert [row["kind"] for row in rows] == ["deploy"]
    assert depths == [2]
    assert "approval_outcomes" in stats.skipped


async def test_approval_budget_starts_after_scan_and_reserves_cycle_time(conn, monkeypatch):
    conn.rows[patrol._APPROVALS] = [item("approval", item_id="a")]
    fetch = conn.fetch
    clock = [100.0]
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "time", lambda: clock[0])

    async def batch(sql, *args):
        if sql == patrol._APPROVALS:
            clock[0] += 6
        if sql == patrol._APPROVED_CARD_TODO:
            return [{"id": 1, "session_id": UUID(SESSION), "status": "pending",
                     "metadata": {"card_id": "a"}}]
        return await fetch(sql, *args)

    monkeypatch.setattr(conn, "fetch", batch)
    handoff = AsyncMock(return_value=None)
    monkeypatch.setattr(patrol.runner_todo_sync, "_handoff_outcome", handoff)
    rows, _ = await patrol._scan(conn, NOW, (False, set()), stats=patrol._CycleStats(deadline=130))
    assert [row["item_id"] for row in rows] == ["a"]
    handoff.assert_awaited_once()
    handoff.reset_mock()
    clock[0] = 100
    stats = patrol._CycleStats(deadline=125)
    rows, _ = await patrol._scan(conn, NOW, (False, set()), stats=stats)
    assert rows == [] and "approval_outcomes" in stats.skipped
    handoff.assert_not_awaited()


async def test_no_approval_targets_skips_batch(conn):
    conn.rows[patrol._APPROVALS] = [item("approval", executed=True)]
    await patrol._scan(conn, NOW, (False, set()))
    assert patrol._APPROVED_CARD_TODO not in conn.sql
