"""TODO 재알림의 허용 범위·선정·DB 기록·비동기 전송을 외부 연결 없이 검사한다."""
from __future__ import annotations

import asyncio
import copy
import json
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from app.services import todo_nudge as nudge
from app.services.runner_todo_sync import ACTIVE

NOW = datetime(2026, 12, 3, 6, tzinfo=UTC)
# 픽스처가 _flag_row 를 가짜로 바꾸기 전에 진짜 함수를 잡아 둔다.
REAL_FLAG_ROW = nudge._flag_row


def row(n, *, session=1, priority="P1", age=0):
    return {
        "id": UUID(int=n), "session_id": UUID(int=session), "title": f"업무 {n}",
        "status": "pending", "source": "chat", "metadata": {"priority": priority},
        "created_at": NOW - timedelta(minutes=age),
    }


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for name in ("TODO_NUDGE_ENABLED", "TODO_NUDGE_SESSIONS",
                 "TODO_NUDGE_ALL_SESSIONS", "TODO_NUDGE_IDLE_MIN"):
        monkeypatch.delenv(name, raising=False)
    # 가짜 연결을 설치하지 않은 테스트는 실제 DB 에 접근할 수 없다.
    pool = Mock(side_effect=AssertionError("unexpected DB access"))
    monkeypatch.setattr(nudge, "get_pool", pool)
    return pool


@pytest.fixture(autouse=True)
def flag_row(monkeypatch):
    """기본은 feature_flags 행 없음 → 환경변수 판정. DB 행이 필요한 사례만 return_value 를 바꾼다."""
    stub = AsyncMock(return_value=None)
    monkeypatch.setattr(nudge, "_flag_row", stub)
    return stub


async def test_disabled_by_default_never_accesses_db(isolated_environment):
    assert await nudge.run_todo_nudge_cycle() == {"enabled": False, "source": "env"}
    isolated_environment.assert_not_called()


async def test_enabled_without_sessions_never_accesses_db(monkeypatch, isolated_environment):
    monkeypatch.setenv("TODO_NUDGE_ENABLED", "1")
    monkeypatch.setenv("TODO_NUDGE_SESSIONS", " , ")
    assert await nudge.run_todo_nudge_cycle() == {
        "enabled": True, "sent": 0, "reason": "no_sessions", "source": "env",
    }
    isolated_environment.assert_not_called()


@pytest.mark.parametrize("value", ["0", "false", "no", "on", ""])
async def test_unrecognized_enabled_values_stay_disabled(
    monkeypatch, isolated_environment, value,
):
    monkeypatch.setenv("TODO_NUDGE_ENABLED", value)
    monkeypatch.setenv("TODO_NUDGE_ALL_SESSIONS", "1")
    assert await nudge.run_todo_nudge_cycle() == {"enabled": False, "source": "env"}
    isolated_environment.assert_not_called()


def test_allowed_sessions_reads_current_environment(monkeypatch):
    assert nudge.allowed_sessions() == set()
    monkeypatch.setenv("TODO_NUDGE_SESSIONS", "a, b, ,a")
    assert nudge.allowed_sessions() == {"a", "b"}
    monkeypatch.setenv("TODO_NUDGE_ALL_SESSIONS", "true")
    assert nudge.allowed_sessions() == {"a", "b"}
    monkeypatch.setenv("TODO_NUDGE_ALL_SESSIONS", "1")
    assert nudge.allowed_sessions() is None


def test_choose_targets_takes_most_urgent_then_oldest_per_session():
    rows = [row(1, age=60), row(2, priority="P0"), row(3, priority="P0", age=10)]
    before = copy.deepcopy(rows)
    assert nudge.choose_targets(rows, limit=2) == [rows[2]]
    assert rows == before


def test_choose_targets_limits_sessions_by_priority_then_age():
    rows = [row(1, session=1, age=60), row(2, session=2, priority="P0"),
            row(3, session=3, priority="P0", age=10), row(4, session=3, age=90)]
    targets = nudge.choose_targets(rows, limit=2)
    assert targets == [rows[2], rows[1]]
    assert len({target["session_id"] for target in targets}) == len(targets)
    assert nudge.choose_targets(rows, limit=0) == []
    assert nudge.choose_targets([], limit=2) == []


@pytest.mark.parametrize("serialized", [False, True])
def test_build_nudge_message_matches_requested_text(serialized):
    todo = row(1, priority="P0")
    if serialized:
        todo["metadata"] = json.dumps(todo["metadata"])
    assert nudge.build_nudge_message(todo, attempt=1, max_attempts=3, idle_min=120) == (
        "[업무 이어하기 — 재알림 1/3]\n"
        "이 세션에 열린 P0 업무가 있는데 120분 넘게 진행이 없습니다.\n\n"
        "## 가장 급한 업무\n"
        f"업무 1 (todo_id={todo['id']})\n\n"
        "## 할 일\n"
        "1. 지금 이 업무를 진행하거나, 막힌 이유를 보고하라.\n"
        "2. 이미 끝난 업무면 todo_write 로 completed 로 바꾸고 근거를 적어라.\n"
        "3. 더 이상 필요 없는 업무면 todo_write 로 skipped 로 바꾸고 이유를 적어라.\n"
        "4. 대표님 결정이 필요하면 무엇을 결정해야 하는지 한 줄로 적어라."
    )


@pytest.mark.parametrize("sessions", [None, set(), {str(UUID(int=1))}])
async def test_fetch_candidates_uses_one_query_with_required_gates(monkeypatch, sessions):
    todo = row(1)
    conn = SimpleNamespace(fetch=AsyncMock(return_value=[todo]))
    monkeypatch.setenv("TODO_NUDGE_IDLE_MIN", "180")
    assert await nudge.fetch_candidates(conn, now=NOW, sessions=sessions) == [todo]
    conn.fetch.assert_awaited_once()
    sql, *args = conn.fetch.call_args.args
    normalized = " ".join(sql.split())
    for gate in (
        "t.status IN ('pending','in_progress')",
        "t.metadata->>'priority' IN ('P0','P1')",
        "t.metadata->>'nudge_exhausted_at' IS NULL",
        "COALESCE((t.metadata->>'nudge_count')::int, 0) < $1",
        "(t.metadata->>'nudge_last_at')::timestamptz < $2",
        "NOT (t.source = 'runner_job' AND t.metadata->>'runner_status' = ANY($3::text[]))",
        "NOT EXISTS (SELECT 1 FROM chat_messages m WHERE m.session_id = t.session_id AND m.created_at > $4)",
        "NOT EXISTS (SELECT 1 FROM chat_turn_executions e WHERE e.session_id = t.session_id AND e.status IN ('running','retrying'))",
        (
            "NOT EXISTS ( SELECT 1 FROM goals g WHERE ((t.metadata->>'goal_id' IS NOT NULL "
            "AND g.id::text = t.metadata->>'goal_id') OR (t.source = 'runner_job' "
            "AND t.metadata->>'runner_job_id' IS NOT NULL AND EXISTS (SELECT 1 FROM goal_task_links l "
            "WHERE l.goal_id = g.id AND l.task_type = 'pipeline_job' "
            "AND l.task_id = t.metadata->>'runner_job_id'))) AND g.paused_at IS NOT NULL )"
        ),
        "ORDER BY t.created_at LIMIT 500",
    ):
        assert gate in normalized
    assert args[:4] == [nudge._MAX_DISPATCH, NOW - timedelta(minutes=nudge._RETRY_AFTER_MIN),
                        list(ACTIVE), NOW - timedelta(minutes=180)]
    if sessions is None:
        assert len(args) == 4
        assert "$5" not in sql
    else:
        assert args[4] == sorted(sessions)
        assert "t.session_id = ANY($5::uuid[])" in sql


async def test_claim_only_updates_nudge_metadata():
    conn = SimpleNamespace(fetchval=AsyncMock(return_value=2))
    todo = row(1)
    assert await nudge.claim(conn, todo, now=NOW) == 2
    conn.fetchval.assert_awaited_once()
    sql, todo_id, timestamp = conn.fetchval.call_args.args
    assert "updated_at" not in sql.lower()
    assert "'nudge_count', COALESCE((metadata->>'nudge_count')::int, 0) + 1" in sql
    assert "'nudge_last_at', $2::text" in sql
    assert "WHERE id = $1" in sql
    assert "RETURNING (metadata->>'nudge_count')::int" in sql
    assert (todo_id, timestamp) == (todo["id"], NOW.isoformat())


async def test_mark_exhausted_only_updates_metadata_and_warns(monkeypatch):
    rows = [row(1), row(2, session=2)]
    conn = SimpleNamespace(fetch=AsyncMock(return_value=rows))
    logger = Mock()
    monkeypatch.setattr(nudge, "logger", logger)
    assert await nudge.mark_exhausted(conn, now=NOW) == rows
    conn.fetch.assert_awaited_once()
    sql, *args = conn.fetch.call_args.args
    assert "updated_at" not in sql.lower()
    assert "jsonb_build_object('nudge_exhausted_at', $2::text)" in sql
    assert "status IN ('pending','in_progress')" in sql
    assert "metadata->>'nudge_exhausted_at' IS NULL" in sql
    assert "COALESCE((metadata->>'nudge_count')::int, 0) >= $1" in sql
    assert "(metadata->>'nudge_last_at')::timestamptz < $3" in sql
    assert args == [nudge._MAX_DISPATCH, NOW.isoformat(),
                    NOW - timedelta(minutes=nudge._RETRY_AFTER_MIN)]
    assert logger.warning.call_count == 2
    for todo in rows:
        logger.warning.assert_any_call("todo_nudge_exhausted", session=str(todo["session_id"]),
                                       todo=str(todo["id"]), title=todo["title"])


class Connection:
    def __init__(self, *, locked=True, commit_error=False):
        self.locked = locked
        self.commit_error = commit_error
        self.events = []
        self.rows = [row(1, priority="P0"), row(2, session=2, priority="P0", age=1),
                     row(3, session=3)]
        self.exhausted = [row(4)]
        self.committed = False
        self.claims = []

    @asynccontextmanager
    async def acquire(self):
        self.events.append("acquire")
        yield self
        self.events.append("release")

    @asynccontextmanager
    async def transaction(self):
        self.events.append("begin")
        yield self
        if self.commit_error:
            raise RuntimeError("commit failed")
        self.committed = True
        self.events.append("commit")

    async def fetchval(self, sql, *args):
        if "pg_try_advisory_xact_lock" in sql:
            assert "hashtext('todo_nudge')" in sql
            assert not args
            self.events.append("lock")
            return self.locked
        assert "UPDATE chat_todo_items" in sql and "nudge_count" in sql
        self.claims.append(args[0])
        self.events.append("claim")
        return 2

    async def fetch(self, sql, *args):
        if "UPDATE chat_todo_items" in sql:
            self.events.append("exhausted")
            return self.exhausted
        assert "FROM chat_todo_items t" in sql
        self.events.append("candidates")
        return self.rows


@pytest.mark.parametrize("enabled", ["1", "true", "yes"])
async def test_cycle_claims_two_before_scheduling_after_commit(monkeypatch, enabled):
    conn = Connection()
    monkeypatch.setattr(nudge, "get_pool", Mock(return_value=conn))
    monkeypatch.setenv("TODO_NUDGE_ENABLED", enabled)
    monkeypatch.setenv("TODO_NUDGE_ALL_SESSIONS", "1")
    monkeypatch.setenv("TODO_NUDGE_IDLE_MIN", "180")
    release = asyncio.Event()
    sent = []

    async def send(session_id, message):
        assert conn.committed and conn.events[-1] == "release"
        assert len(conn.claims) == 2
        sent.append((session_id, message))
        await release.wait()

    create_task = asyncio.create_task

    def schedule(coro):
        assert conn.committed and conn.events[-1] == "release"
        assert len(conn.claims) == 2
        return create_task(coro)

    monkeypatch.setattr(nudge, "_send", send)
    monkeypatch.setattr(nudge.asyncio, "create_task", schedule)
    result = await nudge.run_todo_nudge_cycle()
    assert result == {"enabled": True, "sent": 2, "exhausted": 1, "source": "env"}
    assert conn.events == ["acquire", "begin", "lock", "exhausted", "candidates",
                           "claim", "claim", "commit", "release"]
    tasks = list(nudge._send_tasks)
    assert len(tasks) == 2
    await asyncio.sleep(0)
    assert len(sent) == 2
    assert all("재알림 2/" in message and "180분" in message for _, message in sent)
    assert [sid for sid, _ in sent] == [str(UUID(int=2)), str(UUID(int=1))]
    assert all(not task.done() for task in tasks)
    release.set()
    await asyncio.gather(*tasks)
    await asyncio.sleep(0)
    assert not nudge._send_tasks


async def test_cycle_locked_schedules_nothing(monkeypatch):
    conn = Connection(locked=False)
    monkeypatch.setattr(nudge, "get_pool", Mock(return_value=conn))
    monkeypatch.setenv("TODO_NUDGE_ENABLED", "1")
    monkeypatch.setenv("TODO_NUDGE_SESSIONS", str(UUID(int=1)))
    send = AsyncMock()
    monkeypatch.setattr(nudge, "_send", send)
    assert await nudge.run_todo_nudge_cycle() == {
        "enabled": True, "sent": 0, "reason": "locked", "source": "env",
    }
    assert conn.events == ["acquire", "begin", "lock", "commit", "release"]
    assert not nudge._send_tasks
    send.assert_not_called()


async def test_cycle_commit_failure_schedules_nothing(monkeypatch):
    conn = Connection(commit_error=True)
    monkeypatch.setattr(nudge, "get_pool", Mock(return_value=conn))
    monkeypatch.setenv("TODO_NUDGE_ENABLED", "1")
    monkeypatch.setenv("TODO_NUDGE_ALL_SESSIONS", "1")
    send = AsyncMock()
    monkeypatch.setattr(nudge, "_send", send)
    with pytest.raises(RuntimeError, match="commit failed"):
        await nudge.run_todo_nudge_cycle()
    assert not nudge._send_tasks
    send.assert_not_called()


# ── feature_flags DB 행: 재시작·.env 수정 없이 켜고 끈다 ────────────────────────


def flag(enabled=True, scope="global"):
    return {"enabled": enabled, "scope": scope}


class FlagPool:
    """feature_flags 조회 하나만 흉내 내는 가짜 풀."""

    def __init__(self, fetchrow):
        self.conn = SimpleNamespace(fetchrow=fetchrow)

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


async def test_resolve_settings_global_row_enables_all_sessions_without_env(flag_row):
    flag_row.return_value = flag(True, "global")
    assert await nudge.resolve_settings() == (True, None)
    flag_row.assert_awaited_once()


async def test_resolve_settings_db_row_ignores_env_sessions(monkeypatch, flag_row):
    flag_row.return_value = flag(True, "global")
    monkeypatch.setenv("TODO_NUDGE_ENABLED", "0")
    monkeypatch.setenv("TODO_NUDGE_SESSIONS", "env-only")
    assert await nudge.resolve_settings() == (True, None)


async def test_resolve_settings_without_row_uses_environment(monkeypatch, flag_row):
    assert await nudge.resolve_settings() == (False, set())
    monkeypatch.setenv("TODO_NUDGE_ENABLED", "yes")
    monkeypatch.setenv("TODO_NUDGE_SESSIONS", "a, b")
    assert await nudge.resolve_settings() == (True, {"a", "b"})
    monkeypatch.setenv("TODO_NUDGE_ALL_SESSIONS", "1")
    assert await nudge.resolve_settings() == (True, None)


async def test_db_disabled_wins_over_env_and_never_touches_todos(
    monkeypatch, flag_row, isolated_environment,
):
    flag_row.return_value = flag(False, "global")
    monkeypatch.setenv("TODO_NUDGE_ENABLED", "1")
    monkeypatch.setenv("TODO_NUDGE_ALL_SESSIONS", "1")
    fetch = AsyncMock()
    monkeypatch.setattr(nudge, "fetch_candidates", fetch)
    enabled, _sessions = await nudge.resolve_settings()
    assert enabled is False
    assert await nudge.run_todo_nudge_cycle() == {"enabled": False, "source": "db"}
    fetch.assert_not_called()
    isolated_environment.assert_not_called()


@pytest.mark.parametrize("scope, expected", [
    ("session:a, b", {"a", "b"}),
    ("session: a ,,b,a", {"a", "b"}),
    ("session:only", {"only"}),
    ("", set()),
    (None, set()),
    ("session:", set()),
    ("session: , ", set()),
    ("local", set()),
    ("Global", set()),
])
async def test_resolve_settings_maps_scope_to_sessions(flag_row, scope, expected):
    flag_row.return_value = flag(True, scope)
    assert await nudge.resolve_settings() == (True, expected)


@pytest.mark.parametrize("scope", ["", "session:", "unknown"])
async def test_db_scope_without_sessions_sends_nothing_and_never_touches_todos(
    monkeypatch, flag_row, isolated_environment, scope,
):
    flag_row.return_value = flag(True, scope)
    monkeypatch.setenv("TODO_NUDGE_ENABLED", "1")
    monkeypatch.setenv("TODO_NUDGE_ALL_SESSIONS", "1")  # DB 행이 있으면 환경변수는 무시된다.
    fetch = AsyncMock()
    monkeypatch.setattr(nudge, "fetch_candidates", fetch)
    assert await nudge.run_todo_nudge_cycle() == {
        "enabled": True, "sent": 0, "reason": "no_sessions", "source": "db",
    }
    fetch.assert_not_called()
    isolated_environment.assert_not_called()


@pytest.mark.parametrize("failure", ["pool", "query"])
async def test_flag_row_failure_returns_none_and_warns(monkeypatch, failure):
    logger = Mock()
    monkeypatch.setattr(nudge, "logger", logger)
    if failure == "pool":
        monkeypatch.setattr(nudge, "get_pool", Mock(side_effect=RuntimeError("boom")))
    else:
        monkeypatch.setattr(nudge, "get_pool", Mock(return_value=FlagPool(
            AsyncMock(side_effect=RuntimeError("boom")))))
    assert await REAL_FLAG_ROW() is None
    logger.warning.assert_called_once_with("todo_nudge_flag_lookup_failed", error="boom")


async def test_flag_row_failure_falls_back_to_environment(monkeypatch):
    monkeypatch.setattr(nudge, "_flag_row", REAL_FLAG_ROW)
    monkeypatch.setattr(nudge, "logger", Mock())
    monkeypatch.setattr(nudge, "get_pool", Mock(side_effect=RuntimeError("no pool")))
    assert await nudge.resolve_settings() == (False, set())
    monkeypatch.setenv("TODO_NUDGE_ENABLED", "1")
    monkeypatch.setenv("TODO_NUDGE_ALL_SESSIONS", "1")
    assert await nudge.resolve_settings() == (True, None)


async def test_flag_row_reads_only_the_todo_nudge_row(monkeypatch):
    fetchrow = AsyncMock(return_value={"enabled": True, "scope": "global"})
    monkeypatch.setattr(nudge, "get_pool", Mock(return_value=FlagPool(fetchrow)))
    assert await REAL_FLAG_ROW() == {"enabled": True, "scope": "global"}
    fetchrow.assert_awaited_once()
    sql, *args = fetchrow.call_args.args
    assert " ".join(sql.split()) == (
        "SELECT enabled, scope FROM feature_flags WHERE flag_key='todo_nudge'")
    assert args == []


async def test_flag_row_missing_returns_none_without_warning(monkeypatch):
    logger = Mock()
    monkeypatch.setattr(nudge, "logger", logger)
    monkeypatch.setattr(nudge, "get_pool", Mock(return_value=FlagPool(
        AsyncMock(return_value=None))))
    assert await REAL_FLAG_ROW() is None
    logger.warning.assert_not_called()


@pytest.mark.parametrize("scope, expected", [
    ("global", None),
    ("session:x, y", {"x", "y"}),
])
async def test_cycle_passes_db_sessions_to_fetch_candidates(
    monkeypatch, flag_row, scope, expected,
):
    conn = Connection()
    monkeypatch.setattr(nudge, "get_pool", Mock(return_value=conn))
    flag_row.return_value = flag(True, scope)
    fetch = AsyncMock(return_value=conn.rows)
    monkeypatch.setattr(nudge, "fetch_candidates", fetch)
    monkeypatch.setattr(nudge, "_send", AsyncMock())
    result = await nudge.run_todo_nudge_cycle()
    assert result == {"enabled": True, "sent": 2, "exhausted": 1, "source": "db"}
    fetch.assert_awaited_once()
    sessions = fetch.call_args.kwargs["sessions"]
    if expected is None:
        assert sessions is None
    else:
        assert sessions == expected
    await asyncio.gather(*list(nudge._send_tasks))
    await asyncio.sleep(0)
    assert not nudge._send_tasks


@pytest.fixture
def chat_stub(monkeypatch):
    from app import services

    stub = SimpleNamespace(handoff_internal_turn_if_standby=AsyncMock(return_value=False),
                           send_message_stream=Mock())
    monkeypatch.setitem(sys.modules, "app.services.chat_service", stub)
    monkeypatch.setattr(services, "chat_service", stub, raising=False)
    return stub


async def test_send_hands_off_standby_without_opening_stream(chat_stub):
    chat_stub.handoff_internal_turn_if_standby.return_value = True
    await nudge._send("session", "message")
    chat_stub.handoff_internal_turn_if_standby.assert_awaited_once_with(
        "session", "message", source="todo_nudge",
    )
    chat_stub.send_message_stream.assert_not_called()


async def test_send_consumes_entire_stream(chat_stub):
    consumed = []

    async def stream(**kwargs):
        for chunk in ("first", "last"):
            consumed.append(chunk)
            yield chunk

    chat_stub.send_message_stream.side_effect = stream
    await nudge._send("session", "message")
    assert consumed == ["first", "last"]
    chat_stub.send_message_stream.assert_called_once_with(
        session_id="session", content="message", intent_override="system_trigger",
        response_mode="quality",
    )


async def test_send_logs_stream_exception_without_raising(monkeypatch, chat_stub):
    async def stream(**kwargs):
        yield "partial"
        raise RuntimeError("stream failed")

    chat_stub.send_message_stream.side_effect = stream
    logger = Mock()
    monkeypatch.setattr(nudge, "logger", logger)
    await nudge._send("session", "message")
    logger.warning.assert_called_once_with(
        "todo_nudge_send_failed", session="session", error="stream failed",
    )


async def test_send_timeout_includes_semaphore_wait(monkeypatch, chat_stub):
    gate = asyncio.Semaphore(0)
    monkeypatch.setattr(nudge, "_send_semaphore", lambda: gate)
    monkeypatch.setattr(nudge, "_SEND_TIMEOUT", 0.01)
    logger = Mock()
    monkeypatch.setattr(nudge, "logger", logger)
    await nudge._send("session", "message")
    chat_stub.handoff_internal_turn_if_standby.assert_not_called()
    chat_stub.send_message_stream.assert_not_called()
    assert logger.warning.call_args.args == ("todo_nudge_send_failed",)
