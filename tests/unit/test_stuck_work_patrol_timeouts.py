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


async def test_history_cancel_rolls_back_savepoint_and_holds_all_sends(conn, delivery, monkeypatch):
    conn.rows[patrol._DEPLOYS] = [item("deploy", status="blocked")]
    conn.rows[patrol._DOCUMENTS] = [item("document", verdict="pass")]
    notify = AsyncMock()
    monkeypatch.setattr(patrol.ohvis_alert, "notify", notify)
    fetch = conn.fetch
    depths = []

    async def cancel(sql, *args):
        if sql == patrol._HISTORY:
            depths.append(conn.transaction_depth)
            raise QueryCanceledError("statement timeout")
        return await fetch(sql, *args)

    monkeypatch.setattr(conn, "fetch", cancel)
    with capture_logs() as logs:
        assert await patrol.run_stuck_work_patrol_cycle() == 0
    assert depths == [2]
    assert not conn.messages and not patrol._send_tasks
    delivery.assert_not_awaited()
    notify.assert_not_awaited()
    failure, cycle = logs
    assert failure["event"] == "stuck_work_patrol_history_lookup_failed"
    assert failure["error_type"] == "QueryCanceledError"
    assert failure["elapsed_ms"] >= 0
    assert cycle["event"] == "stuck_work_patrol_cycle"
    assert cycle["scheduled"] == 0
    assert "history" in cycle["skipped_stages"]
    assert cycle["stage_ms"]["history"] == failure["elapsed_ms"]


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
