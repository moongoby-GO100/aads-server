"""순찰 판정과 DB 읽기·알림 기록 경계를 검증한다."""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from structlog.testing import capture_logs

from app import services
from app.services import stuck_work_patrol as patrol

NOW = datetime(2026, 12, 4, 3, tzinfo=UTC)
TENANT = UUID(int=10)
SESSION = str(UUID(int=20))

SOURCES = {
    "approval": "approvals", "expiring_approval": "approvals", "document": "documents",
    "runner_job": "runner_jobs", "deploy": "deploys", "todo": "todos",
}


def item(kind, **overrides):
    row = {
        "kind": kind, "item_id": kind, "tenant_id": TENANT, "session_id": SESSION,
        "project": "AADS", "title": "작업", "stalled_at": NOW - timedelta(minutes=130),
    }
    extras = {
        "approval": {"executed": False, "expires_at": NOW + timedelta(hours=3), "action_type": "next_step"},
        "expiring_approval": {
            "executed": False, "expires_at": NOW + timedelta(hours=2), "action_type": "other",
        },
        "document": {"state": "draft", "verdict": "attempt_failed", "doc_tier": "D2", "review_id": 42},
        "runner_job": {"has_followup": False, "instruction": "TITLE: 작업"},
        "deploy": {"status": "running"},
        "todo": {"metadata": {"priority": "P1"}, "nudge_last_at": None},
    }
    return {**row, **extras[kind], **overrides}


class Connection:
    def __init__(self):
        self.rows = {}
        self.sql = []
        self.history = []
        self.messages = []
        self.settings = {}
        self.settings_error = None
        self.settings_batches = []
        self.owner_session = SESSION
        self.acquired = False
        self.transaction_depth = 0
        self.locks = {patrol._FLAG: True, "todo_nudge": True}

    @asynccontextmanager
    async def transaction(self):
        self.transaction_depth += 1
        try:
            yield
        finally:
            self.transaction_depth -= 1

    async def execute(self, sql):
        self.sql.append(sql)

    async def fetchval(self, sql, key):
        self.sql.append(sql)
        assert sql == patrol._LOCK
        return self.locks[key]

    async def fetch(self, sql, *params):
        self.sql.append(sql)
        if sql == patrol._HISTORY:
            return [r for r in self.history if r["idempotency_key"] in params[0]]
        if sql == patrol._RECIPIENTS:
            return [{"position": row["position"], "session_id": row["session_id"] or self.owner_session}
                    for row in json.loads(params[0]) if row["tenant_id"] == str(TENANT)]
        if sql == patrol._DISABLED_RECIPIENTS:
            keys = set(zip(*params, strict=True))
            self.settings_batches.append(keys)
            assert self.transaction_depth == 2
            if self.settings_error:
                raise self.settings_error
            return [{"tenant_id": tenant, "session_id": str(sid)}
                    for (tenant, sid), enabled in self.settings.items() if (tenant, sid) in keys and not enabled]
        rows = self.rows.get(sql, [])
        if isinstance(rows, Exception):
            raise rows
        assert params[0].tzinfo is not None
        return rows


class Pool:
    def __init__(self, conn):
        self.conn = conn

    @asynccontextmanager
    async def acquire(self):
        self.conn.acquired = True
        try:
            yield self.conn
        finally:
            self.conn.acquired = False


@pytest.fixture
def conn(monkeypatch):
    conn = Connection()
    monkeypatch.delenv("STUCK_WORK_PATROL_MAX_PER_CYCLE", raising=False)
    monkeypatch.setattr(patrol, "_send_tasks", {})
    monkeypatch.setattr(patrol, "get_flag", AsyncMock(return_value=True))
    monkeypatch.setattr(patrol, "get_pool", lambda: Pool(conn))
    monkeypatch.setattr(patrol.todo_nudge, "resolve_settings", AsyncMock(return_value=(False, set())))
    return conn


@pytest.fixture
def delivery(conn, monkeypatch):
    async def stream(**kwargs):
        assert not conn.acquired and conn.transaction_depth == 0
        conn.messages.append(kwargs)
        yield "data: {}\n\n"

    handoff = AsyncMock(return_value=None)
    monkeypatch.setattr(services, "chat_service", SimpleNamespace(
        handoff_internal_turn_if_standby=handoff, send_message_stream=stream,
    ), raising=False)
    return handoff


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, excluded", [
    ("approval", {"executed": True}),
    ("approval", {"stalled_at": NOW - timedelta(minutes=29)}),
    ("approval", {"expires_at": NOW}),
    ("expiring_approval", {"executed": True}),
    ("expiring_approval", {"expires_at": NOW + timedelta(hours=2, seconds=1)}),
    ("document", {"stalled_at": NOW - timedelta(minutes=30)}),
    ("document", {"state": "archived"}),
    ("document", {"verdict": None}),
    ("runner_job", {"has_followup": True}),
    ("deploy", {"stalled_at": NOW - timedelta(minutes=60)}),
    ("todo", {"metadata": {"priority": "P2"}}),
    ("todo", {"nudge_last_at": (NOW - timedelta(minutes=59)).isoformat()}),
])
async def test_detects_only_eligible_items(conn, kind, excluded):
    conn.rows[patrol._SCANS[SOURCES[kind]]] = [item(kind), item(kind, item_id="excluded", **excluded)]
    rows, _ = await patrol._scan(conn, NOW, (False, set()))
    assert [(r["kind"], r["item_id"]) for r in rows] == [(kind, kind)]


@pytest.mark.asyncio
async def test_document_and_deploy_alternate_matches(conn):
    conn.rows[patrol._DOCUMENTS] = [
        item("document", item_id="blocked", verdict="blocked"),
        item("document", item_id="approval-wait", state="review", verdict=None),
    ]
    conn.rows[patrol._DEPLOYS] = [item("deploy", status="blocked", stalled_at=NOW)]
    rows, _ = await patrol._scan(conn, NOW, (False, set()))
    assert [r["item_id"] for r in rows] == ["approval-wait", "blocked", "deploy"]


@pytest.mark.asyncio
async def test_priority_and_one_notice_for_overlapping_approval_kinds(conn):
    for kind in SOURCES:
        query = patrol._SCANS[SOURCES[kind]]
        conn.rows.setdefault(query, []).append(item(kind))
    conn.rows[patrol._TODOS].append(item("todo", item_id="p0", metadata={"priority": "P0"}))
    conn.rows[patrol._APPROVALS][-1]["action_type"] = "next_step"

    rows, _ = await patrol._scan(conn, NOW, (False, set()))
    assert [r["item_id"] for r in rows] == [
        "p0", "approval", "expiring_approval", "document", "deploy", "runner_job", "todo",
    ]
    notice = patrol._message(rows[2], NOW)
    assert "만료까지 120분" in notice
    assert notice.count("\n") == 2


@pytest.mark.asyncio
async def test_todo_selected_by_existing_nudge_is_skipped(conn, monkeypatch):
    todo = item("todo", item_id=str(UUID(int=30)))
    conn.rows[patrol._TODOS] = [todo, item("todo", item_id="other-todo")]
    conn.rows[patrol._APPROVALS] = [item("approval"), item("approval", item_id="other-owner", session_id=None)]
    existing = [{"id": UUID(int=31), "session_id": SESSION, "title": todo["title"],
                 "metadata": todo["metadata"], "created_at": todo["stalled_at"]}]
    fetch = AsyncMock(return_value=existing)
    monkeypatch.setattr(patrol.todo_nudge, "fetch_candidates", fetch)

    rows, nudge_sessions = await patrol._scan(conn, NOW, (True, None))
    assert [r["item_id"] for r in rows] == ["other-owner"]
    assert nudge_sessions == {SESSION}
    async with conn.transaction():
        assert await patrol._prepare(conn, rows, NOW, limit=10, nudge_sessions=nudge_sessions) == ([], 0)
    fetch.assert_awaited_once_with(conn, now=NOW, sessions=None)
    conn.rows.pop(patrol._APPROVALS)
    conn.locks["todo_nudge"] = False
    assert await patrol._scan(conn, NOW, (False, None)) == ([], set())


@pytest.mark.asyncio
async def test_daily_limit_cooldown_and_rollover(conn):
    row = item("todo")
    for minutes, expected in [(0, 1), (59, 0), (60, 1), (119, 0), (120, 1), (180, 0), (1440, 1)]:
        now = NOW + timedelta(minutes=minutes)
        async with conn.transaction():
            notices, _ = await patrol._prepare(conn, [row], now, limit=10, nudge_sessions=set())
        assert len(notices) == expected
        conn.history.extend({"idempotency_key": key, "tenant_id": TENANT, "created_at": now}
                            for _, _, key in notices)

    yesterday = patrol._message_keys(row, date(2026, 12, 3))
    today = patrol._message_keys(row, date(2026, 12, 4))
    midnight = datetime(2026, 12, 3, 15, tzinfo=UTC)
    assert patrol._available_key(today, yesterday, {yesterday[1]: midnight - timedelta(minutes=30)}, midnight) is None
    assert patrol._message_keys({**row, "tenant_id": UUID(int=11)}, date(2026, 12, 4)) != today


def test_approval_uses_same_limit_when_it_enters_expiry_window():
    row = item("approval")
    expiring = {**row, "kind": "expiring_approval"}
    assert patrol._message_keys(row, NOW.date()) == patrol._message_keys(expiring, NOW.date())


@pytest.mark.asyncio
async def test_global_flag_off_overrides_enabled_session(conn, monkeypatch, delivery):
    conn.settings[TENANT, UUID(SESSION)] = True
    conn.rows[patrol._DEPLOYS] = [item("deploy", status="blocked", stalled_at=datetime.now(UTC))]
    flag = AsyncMock(return_value=False)
    monkeypatch.setattr(patrol, "get_flag", flag)
    assert await patrol.run_stuck_work_patrol_cycle() == 0
    flag.assert_awaited_once_with("stuck_work_patrol", default=False)
    patrol.todo_nudge.resolve_settings.assert_not_called()
    assert conn.sql == []
    assert not patrol._send_tasks and not conn.messages
    delivery.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_resolved_recipient_is_skipped_and_missing_setting_defaults_on(conn, delivery):
    now = datetime.now(UTC)
    other_session = UUID(int=21)
    conn.settings[TENANT, UUID(SESSION)] = False
    conn.settings[UUID(int=11), other_session] = False
    conn.rows[patrol._DEPLOYS] = [
        item("deploy", item_id="direct", status="blocked", stalled_at=now),
        item("deploy", item_id="fallback", session_id=None, status="blocked", stalled_at=now),
        item("deploy", item_id="enabled", session_id=str(other_session), status="blocked", stalled_at=now),
    ]

    with capture_logs() as logs:
        assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())

    assert conn.settings_batches == [{(TENANT, UUID(SESSION)), (TENANT, other_session)}]
    assert [message["session_id"] for message in conn.messages] == [str(other_session)]
    assert logs == [{"event": "stuck_work_patrol_cycle", "log_level": "info",
                     "detected": 3, "scheduled": 1, "skipped_disabled": 1}]


@pytest.mark.asyncio
async def test_settings_lookup_failure_skips_cycle_and_logs_warning(conn, delivery):
    conn.rows[patrol._DEPLOYS] = [item("deploy", status="blocked", stalled_at=datetime.now(UTC))]
    conn.settings_error = RuntimeError("settings unavailable")

    with capture_logs() as logs:
        assert await patrol.run_stuck_work_patrol_cycle() == 0

    assert {"event": "stuck_work_patrol_settings_lookup_failed", "log_level": "warning",
            "error": "settings unavailable"} in logs
    assert patrol._HISTORY not in conn.sql
    assert not patrol._send_tasks and not conn.messages
    delivery.assert_not_awaited()


@pytest.mark.asyncio
async def test_cycle_uses_chat_stream_after_returning_connection_without_sql_writes(conn, delivery):
    now = datetime.now(UTC)
    conn.rows[patrol._DEPLOYS] = [item("deploy", session_id=None, status="blocked", stalled_at=now)]
    assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())
    sent, = conn.messages
    assert sent["session_id"] == SESSION
    assert sent["intent_override"] == "system_trigger"
    assert sent["response_mode"] == "quality"
    assert sent["content"].endswith(f"순찰 키 {sent['idempotency_key']}")
    assert sent["idempotency_key"] == patrol._message_keys(item("deploy"), now.astimezone(patrol._KST).date())[0]
    delivery.assert_awaited_once_with(SESSION, sent["content"], source="stuck_work_patrol")
    assert any("SET LOCAL statement_timeout = '5s'" in sql for sql in conn.sql)
    writes = [sql for sql in conn.sql if re.search(r"\b(?:INSERT|UPDATE|DELETE)\s", sql, re.I)]
    assert writes == []
    assert "direct.tenant_id = n.tenant_id" in patrol._RECIPIENTS
    assert "tm.tenant_id = n.tenant_id AND tm.role = 'owner'" in patrol._RECIPIENTS


@pytest.mark.asyncio
async def test_scan_failure_does_not_block_other_categories(conn, delivery):
    conn.rows[patrol._DOCUMENTS] = RuntimeError("statement timed out")
    conn.rows[patrol._DEPLOYS] = [item("deploy", status="blocked", stalled_at=datetime.now(UTC))]
    assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())


@pytest.mark.asyncio
async def test_cycle_timeout_returns_control_to_scheduler(conn, monkeypatch):
    async def stalled_read(*_):
        await asyncio.Event().wait()

    monkeypatch.setattr(conn, "fetch", stalled_read)
    monkeypatch.setattr(patrol, "_CYCLE_SECONDS", 0.01)
    assert await patrol.run_stuck_work_patrol_cycle() == 0
    assert conn.messages == []


def test_scan_queries_scope_evidence_and_core_time_windows():
    assert "a.decision = 'approved'" in patrol._APPROVALS
    assert "GREATEST(j.created_at, j.started_at) > a.decided_at" in patrol._APPROVALS
    assert "j.tenant_id = a.tenant_id AND j.chat_session_id = a.origin_session::text" in patrol._APPROVALS
    assert "d.tenant_id = a.tenant_id AND d.session_id = a.origin_session" in patrol._APPROVALS
    assert "COALESCE(d.chat_session_id::text, j.chat_session_id) = a.origin_session::text" in patrol._APPROVALS
    assert "r.id = h.latest_revision_id" in patrol._DOCUMENTS
    assert "v.tenant_id = h.tenant_id" in patrol._DOCUMENTS
    assert "j.status = 'error'" in patrol._RUNNER_JOBS
    assert "interval '6 hours'" in patrol._RUNNER_JOBS
    assert "followup.tenant_id = j.tenant_id" in patrol._RUNNER_JOBS
    assert "REWORK_OF|RETRY_OF_LINK" in patrol._RUNNER_JOBS
    assert "t.status IN ('pending', 'in_progress')" in patrol._TODOS
    assert "interval '120 minutes'" in patrol._TODOS


def test_scan_queries_bound_freshness_and_exclude_superseded_blocked_deploys():
    assert re.search(r"GREATEST\(d\.phase_started_at, d\.updated_at\)\s+BETWEEN \$1::timestamptz - interval '24 hours'",
                     patrol._DEPLOYS)
    assert re.search(r"NOT EXISTS \(\s*SELECT 1 FROM deploy_runs followup\s+"
                     r"WHERE followup\.project = d\.project AND followup\.id <> d\.id\s+"
                     r"AND followup\.created_at > d\.created_at", patrol._DEPLOYS)
    assert "r.created_at >= $1::timestamptz - interval '7 days'" in patrol._DOCUMENTS
    assert "t.metadata->>'priority' IN ('P0', 'P1') OR t.title ~" in patrol._TODOS
    assert patrol._TODOS.strip().endswith("LIMIT 500")
    assert patrol._RUNNER_JOBS.strip().endswith("LIMIT 500")
    assert "m.content ~" in patrol._TODOS
    assert "FROM chat_deferred_reactions q" in patrol._TODOS


def test_deploy_scan_returns_recent_blocked_runs_without_a_newer_run():
    # PostgreSQL 의 캐스트와 시간 표현만 바꿔 쿼리 자체의 필터를 실행한다.
    query = (patrol._DEPLOYS.replace("::text", "").replace("public.", "")
             .replace("$1::timestamptz - interval '24 hours'", "datetime(:now, '-24 hours')")
             .replace("$1::timestamptz", ":now"))
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.create_function("aads_internal_tenant_id", 0, lambda: str(TENANT))
        db.create_function("greatest", 2, lambda *values: max(v for v in values if v is not None))
        results = db.execute(
            """
            WITH deploy_runs(id, project, status, created_at, phase_started_at, updated_at,
                             runner_job_id, chat_session_id, phase, release_title) AS (
                VALUES (1, 'old', 'blocked', '2026-12-01 01:00:00', '2026-12-02 01:00:00', '2026-12-02 01:00:00',
                        NULL, NULL, 'preflight', NULL),
                       (2, 'superseded', 'blocked', '2026-12-03 10:00:00', NULL, '2026-12-04 01:00:00',
                        NULL, NULL, 'preflight', NULL),
                       (3, 'superseded', 'completed', '2026-12-03 11:00:00', NULL, '2026-12-04 02:00:00',
                        NULL, NULL, 'done', NULL),
                       (4, 'current', 'blocked', '2026-12-03 09:00:00', '2026-12-02 01:00:00', '2026-12-04 01:00:00',
                        NULL, NULL, 'preflight', NULL),
                       (5, 'active', 'running', '2026-12-02 09:00:00', '2026-12-02 10:00:00', '2026-12-02 10:00:00',
                        NULL, NULL, 'candidate', NULL)
            ), chat_sessions(id, tenant_id) AS (SELECT NULL, NULL WHERE FALSE),
            pipeline_jobs(job_id, project, tenant_id, chat_session_id, milestone_id, goal_id, instruction) AS (
                SELECT NULL, NULL, NULL, NULL, NULL, NULL, NULL WHERE FALSE
            ), milestones(id, tenant_id, goal_id, owner_session_id) AS (SELECT NULL, NULL, NULL, NULL WHERE FALSE),
            goals(id, tenant_id, project, owner_session_id, priority) AS (SELECT NULL, NULL, NULL, NULL, NULL WHERE FALSE)
            """ + query,
            {"now": NOW.strftime("%F %T")},
        ).fetchall()
    assert {row["item_id"] for row in results} == {4, 5}
    assert next(row["stalled_at"] for row in results if row["item_id"] == 4) == "2026-12-02 01:00:00"


@pytest.mark.asyncio
@pytest.mark.parametrize("limit, expected", [(None, 10), ("2", 2), ("0", 0)])
async def test_cycle_caps_total_and_picks_most_urgent_per_resolved_session(conn, monkeypatch, delivery, limit, expected):
    if limit is not None:
        monkeypatch.setenv("STUCK_WORK_PATROL_MAX_PER_CYCLE", limit)
    now = datetime.now(UTC)
    conn.rows[patrol._DEPLOYS] = [
        item("deploy", item_id="less-urgent", status="blocked", stalled_at=now, session_id=None),
        item("deploy", item_id="urgent", status="blocked", stalled_at=now, priority="P0"),
        *[item("deploy", item_id=f"deploy-{i:02}", status="blocked", stalled_at=now,
               session_id=str(UUID(int=100 + i))) for i in range(12)],
    ]
    conn.rows[patrol._TODOS] = [item("todo", item_id="same-session-todo")]
    assert await patrol.run_stuck_work_patrol_cycle() == expected
    await asyncio.gather(*patrol._send_tasks.values())
    assert len({row["session_id"] for row in conn.messages}) == expected
    if expected:
        first, *others = conn.messages
        assert first["session_id"] == SESSION and "근거 urgent" in first["content"]
        assert all("less-urgent" not in notice["content"] and "same-session-todo" not in notice["content"]
                   for notice in others)


@pytest.mark.asyncio
async def test_standby_handoff_leaves_key_for_deferred_history(conn, delivery):
    now = datetime.now(UTC)
    row = item("deploy", status="blocked", stalled_at=now)
    conn.rows[patrol._DEPLOYS] = [row]
    delivery.return_value = "deferred"
    assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())
    assert not conn.messages
    assert delivery.await_args.kwargs == {"source": "stuck_work_patrol"}
    assert delivery.await_args.args[0] == SESSION
    key = patrol._message_keys(row, now.astimezone(patrol._KST).date())[0]
    assert delivery.await_args.args[1].endswith(f"순찰 키 {key}")
    assert "FROM chat_deferred_reactions q" in patrol._HISTORY
    conn.history = [{"idempotency_key": key, "tenant_id": TENANT, "created_at": now}]
    assert await patrol.run_stuck_work_patrol_cycle() == 0
