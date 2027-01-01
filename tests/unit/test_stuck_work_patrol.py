"""순찰 판정과 DB 읽기·알림 기록 경계를 검증한다."""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from structlog.testing import capture_logs

from app import services
from app.services import patrol_guard
from app.services import session_auto_approve_policy as policy
from app.services import stuck_work_patrol as patrol

pytestmark = pytest.mark.patrol_real

NOW = datetime(2026, 12, 4, 3, tzinfo=UTC)
TENANT = UUID(int=10)
SESSION = str(UUID(int=20))

SOURCES = {
    "approval": "approvals", "expiring_approval": "approvals", "document": "documents",
    "runner_job": "runner_jobs", "deploy": "deploys", "milestone": "milestones", "todo": "todos",
}


def item(kind, **overrides):
    row = {
        "kind": kind, "item_id": kind, "tenant_id": TENANT, "session_id": SESSION,
        "project": "AADS", "title": "작업", "stalled_at": NOW - timedelta(minutes=130),
    }
    extras = {
        "approval": {
            "executed": False, "expires_at": NOW + timedelta(hours=3), "action_type": "next_step",
            "evidence_status": "approved",
        },
        "expiring_approval": {
            "executed": False, "expires_at": NOW + timedelta(hours=2), "action_type": "other",
            "evidence_status": "approved",
        },
        "document": {"state": "draft", "verdict": "attempt_failed", "doc_tier": "D2", "review_id": 42},
        "runner_job": {"has_followup": False, "instruction": "TITLE: 작업", "evidence_status": "error"},
        "deploy": {"status": "running"},
        "milestone": {"goal_title": "목표", "stalled_at": NOW - timedelta(hours=25),
                      "evidence_status": "in_progress/active"},
        "todo": {"metadata": {"priority": "P1"}, "nudge_last_at": None, "evidence_status": "pending"},
    }
    return {**row, **extras[kind], **overrides}


def policy_grant(**overrides):
    return {
        "enabled": True, "max_count": 20, "used_count": 19,
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
        "excluded_categories": [*policy.DEFAULT_EXCLUSIONS, policy.OPT_IN_V2_MARKER],
        **overrides,
    }


class Connection:
    def __init__(self):
        self.rows = {}
        self.sql = []
        self.history = []
        self.outcomes = {}
        self.approved_todos = {}
        self.messages = []
        self.alerts = {}
        self.settings = {}
        self.settings_error = None
        self.settings_batches = []
        self.policies = {}
        self.policy_error = None
        self.policy_batches = []
        self.owner_session = SESSION
        self.acquired = False
        self.transaction_depth = 0
        self.locks = {patrol._FLAG: True, "todo_nudge": True}

    def record_history(self, markers, at=NOW, *, tenant=TENANT, wake_at=None):
        self.history.extend({"tenant_id": tenant, "item_key": key, "fingerprint": fingerprint,
                             "created_at": at, "wake_at": wake_at or at} for key, fingerprint in markers)

    @asynccontextmanager
    async def transaction(self):
        self.transaction_depth += 1
        try:
            yield
        finally:
            self.transaction_depth -= 1

    async def execute(self, sql, *params):
        self.sql.append(sql)
        if sql.startswith("INSERT INTO alert_history"):
            _, category, title, body, _, _ = params
            self.alerts[title] = {"id": len(self.alerts) + 1, "category": category, "message": body}
        elif sql == patrol._UPDATE_DAILY_REPORT:
            alert_id, body = params
            alert = next(alert for alert in self.alerts.values() if alert["id"] == alert_id)
            alert["message"] = body

    async def fetchrow(self, sql, *args):
        self.sql.append(sql)
        category, title = args
        assert sql == patrol._DAILY_REPORT
        alert = self.alerts.get(title)
        return alert if alert and alert["category"] == category else None

    async def fetchval(self, sql, key=None, *params):
        self.sql.append(sql)
        if sql == patrol._INTERNAL_TENANT:
            return TENANT
        if sql.startswith("SELECT 1 FROM alert_history"):
            assert params == ("1440",)
            return key in self.alerts
        assert sql == patrol._LOCK
        return self.locks[key]

    async def fetch(self, sql, *params):
        self.sql.append(sql)
        if sql == patrol._APPROVED_CARD_TODO:
            assert self.transaction_depth >= 2
            return [self.approved_todos[str(sid), card] for sid, card in zip(*params, strict=True)
                    if (str(sid), card) in self.approved_todos]
        if sql == patrol._OUTCOME:
            assert isinstance(params[0], UUID) and isinstance(params[2], UUID)
            result = self.outcomes.get(params[4])
            if isinstance(result, Exception):
                raise result
            return [result] if result else []
        if sql == patrol._HISTORY:
            assert self.transaction_depth == 2
            latest = {}
            for row in sorted(self.history, key=lambda row: (row["created_at"], row["wake_at"])):
                if row["item_key"] in params[0] and row["tenant_id"] in params[2]:
                    latest[row["tenant_id"], row["item_key"]] = row
            return list(latest.values())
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
        if sql == policy._RECIPIENT_POLICIES:
            keys = set(zip(*params, strict=True))
            self.policy_batches.append(keys)
            assert self.transaction_depth == 2
            if self.policy_error:
                raise self.policy_error
            return [{"tenant_id": tenant, "session_id": sid, **grant}
                    for (tenant, sid), grant in self.policies.items() if (tenant, sid) in keys]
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
async def test_runner_completed_rework_with_comma_after_parent_is_suppressed(conn):
    conn.rows[patrol._RUNNER_JOBS] = [item(
        "runner_job", item_id="runner-46f0d80f", followups=json.dumps([
            {"job_id": "runner-d6a1590f", "status": "done",
             "instruction": "REWORK_OF: runner-46f0d80f, runner-f8376147"},
            {"job_id": "runner-f8376147", "status": "rejected_done",
             "instruction": "AUTO_REWORK_OF: runner-46f0d80f"},
        ]),
    )]
    rows, _ = await patrol._scan(conn, NOW, (False, set()))
    assert rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [
    ("completed", "확인 완료"), ("skipped", "취소"),
    ("in_progress", "진행 중"), ("failed", "러너 실패"),
])
async def test_approved_card_handoff_outcome_suppresses_notice(conn, monkeypatch, outcome):
    card = item("approval", item_id="5bb9957b-0000-0000-0000-000000000001", project="CEO")
    todo = {"id": 44, "session_id": UUID(SESSION), "status": "pending",
            "metadata": json.dumps({"card_id": card["item_id"], "kind": "approved_card"})}
    conn.rows[patrol._APPROVALS] = [card]
    conn.approved_todos[SESSION, card["item_id"]] = todo
    handoff = AsyncMock(return_value=outcome)
    monkeypatch.setattr(patrol.runner_todo_sync, "_handoff_outcome", handoff)

    rows, _ = await patrol._scan(conn, NOW, (False, set()))

    assert rows == []
    handoff.assert_awaited_once()
    assert handoff.await_args.args[1] is todo
    assert handoff.await_args.args[2] == {"card_id": card["item_id"], "kind": "approved_card"}
    assert json.loads(todo["metadata"]) == {"card_id": card["item_id"], "kind": "approved_card"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "skipped", "failed"])
async def test_terminal_approved_card_todo_suppresses_without_handoff(conn, monkeypatch, status):
    card = item("approval", item_id="terminal-card")
    todo = {"id": 44, "session_id": UUID(SESSION), "status": status,
            "metadata": {"card_id": card["item_id"]}}
    conn.rows[patrol._APPROVALS] = [card]
    conn.approved_todos[SESSION, card["item_id"]] = todo
    handoff = AsyncMock()
    monkeypatch.setattr(patrol.runner_todo_sync, "_handoff_outcome", handoff)
    rows, _ = await patrol._scan(conn, NOW, (False, set()))
    assert rows == []
    handoff.assert_not_awaited()


@pytest.mark.asyncio
async def test_approved_card_without_todo_remains_and_matching_todo_is_deduplicated(conn):
    first = item("approval", item_id="card-without-todo")
    second = item("approval", item_id="card-and-todo")
    conn.rows[patrol._APPROVALS] = [first, second]
    conn.rows[patrol._TODOS] = [
        item("todo", item_id="todo-card", metadata=json.dumps({"priority": "P1", "kind": "approved_card", "card_id": second["item_id"]})),
        item("todo", item_id="unrelated", metadata=json.dumps({"priority": "P1", "kind": "approved_card", "card_id": "other"})),
    ]
    rows, _ = await patrol._scan(conn, NOW, (False, set()))
    assert [(row["kind"], row["item_id"]) for row in rows] == [
        ("todo", "unrelated"), ("approval", "card-and-todo"), ("approval", "card-without-todo"),
    ]


@pytest.mark.asyncio
async def test_approved_card_lookup_error_suppresses_only_that_card(conn, monkeypatch):
    bad = item("approval", item_id="bad-card")
    good = item("approval", item_id="good-card")
    conn.rows[patrol._APPROVALS] = [bad, good]
    conn.approved_todos[SESSION, bad["item_id"]] = {
        "id": 1, "session_id": UUID(SESSION), "status": "pending", "metadata": {"card_id": bad["item_id"]},
    }
    conn.approved_todos[SESSION, good["item_id"]] = {
        "id": 2, "session_id": UUID(SESSION), "status": "pending", "metadata": {"card_id": good["item_id"]},
    }

    async def outcome(_conn, todo, _metadata, _now):
        if todo["id"] == 1:
            raise RuntimeError("one card failed")
        return None

    monkeypatch.setattr(patrol.runner_todo_sync, "_handoff_outcome", outcome)
    rows, _ = await patrol._scan(conn, NOW, (False, set()))
    assert [row["item_id"] for row in rows] == ["good-card"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["error", "failed", "rejected", "rejected_done", "cancelled"])
async def test_runner_failed_successor_is_reported_with_latest_id(conn, status):
    conn.rows[patrol._RUNNER_JOBS] = [item(
        "runner_job", item_id="runner-46f0d80f", followups=[
            {"job_id": "runner-d6a1590f", "status": status,
             "instruction": "REWORK_OF: runner-46f0d80f"},
            {"job_id": "runner-f8376147", "status": "rejected_done",
             "instruction": "AUTO_REWORK_OF: runner-46f0d80f"},
        ],
    )]
    rows, _ = await patrol._scan(conn, NOW, (False, set()))
    assert len(rows) == 1
    assert "근거 runner-46f0d80f, 마지막 후속 runner-d6a1590f" in patrol._message(rows[0], NOW)


@pytest.mark.asyncio
async def test_runner_without_matching_header_is_reported(conn):
    conn.rows[patrol._RUNNER_JOBS] = [item(
        "runner_job", item_id="runner-46f0d80f", followups=[
            {"job_id": "runner-d6a1590f", "status": "done",
             "instruction": "REWORK_OF: runner-f8376147, runner-46f0d80f"},
            {"job_id": "runner-12345678", "status": "done",
             "instruction": "TITLE: runner-46f0d80f"},
        ],
    )]
    rows, _ = await patrol._scan(conn, NOW, (False, set()))
    assert [row["item_id"] for row in rows] == ["runner-46f0d80f"]
    assert "마지막 후속" not in patrol._message(rows[0], NOW)


@pytest.mark.parametrize("status", ["queued", "running", "awaiting_approval", "done"])
@pytest.mark.parametrize("header", ["REWORK_OF", "AUTO_REWORK_OF", "SUPERSEDES", "RETRY_OF_LINK"])
def test_runner_active_or_done_successor_markers(status, header):
    row = item("runner_job", item_id="runner-46f0d80f", followups=[
        {"job_id": "runner-d6a1590f", "status": status,
         "instruction": f"{header}: runner-46f0d80f"},
    ])
    assert patrol._runner_followups(row) == (True, None)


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
    conn.rows[patrol._DOCUMENTS].append(item("document", item_id="p2-document", priority="P2"))
    conn.rows[patrol._MILESTONES].extend([
        item("milestone", item_id="p1-milestone", priority="P1"),
        item("milestone", item_id="p3-milestone", priority="P3"),
    ])
    conn.rows[patrol._APPROVALS][-1]["action_type"] = "next_step"

    rows, _ = await patrol._scan(conn, NOW, (False, set()))
    assert [r["item_id"] for r in rows] == [
        "p0", "p1-milestone", "todo", "p2-document", "p3-milestone",
        "approval", "expiring_approval", "document", "deploy", "runner_job", "milestone",
    ]
    notice = patrol._message(next(r for r in rows if r["kind"] == "expiring_approval"), NOW)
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
    for minutes, expected in [(0, 1), (59, 0), (60, 0), (1439, 0), (1440, 1), (1441, 0), (2880, 1)]:
        now = NOW + timedelta(minutes=minutes)
        async with conn.transaction():
            notices, _ = await patrol._prepare(conn, [row], now, limit=10, nudge_sessions=set())
        assert len(notices) == expected
        for notice in notices:
            conn.record_history(notice.evidence, now)

    current = patrol._message_keys(row)
    assert patrol._message_keys({**row, "tenant_id": UUID(int=11)})[0] != current[0]


@pytest.mark.asyncio
async def test_changed_evidence_wakes_immediately_against_latest_notice(conn):
    original = item("deploy", status="blocked", evidence_updated_at=NOW - timedelta(minutes=5))
    changed_status = {**original, "status": "running"}
    changed_timestamp = {**original, "evidence_updated_at": NOW}
    idempotency_keys = set()
    snapshots = [original, changed_status, original, changed_timestamp, changed_timestamp]
    for minute, row in enumerate(snapshots):
        now = NOW + timedelta(minutes=minute)
        async with conn.transaction():
            notices, _ = await patrol._prepare(conn, [row], now, limit=1, nudge_sessions=set())
        if minute == 4:
            assert not notices
        else:
            notice, = notices
            assert notice.idempotency_key not in idempotency_keys
            idempotency_keys.add(notice.idempotency_key)
            conn.record_history(notice.evidence, now)


def test_approval_uses_same_limit_when_it_enters_expiry_window():
    row = item("approval")
    expiring = {**row, "kind": "expiring_approval"}
    assert patrol._message_keys(row) == patrol._message_keys(expiring)


@pytest.mark.asyncio
async def test_human_decisions_use_one_internal_ohvis_report_per_kst_day(conn, monkeypatch, delivery):
    now = NOW.replace(hour=14, minute=50)  # KST 자정 전후에 같은 UTC 날짜가 사용된다.

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return now.astimezone(tz)

    monkeypatch.setattr(patrol, "datetime", Clock)
    monkeypatch.setattr("app.core.db_pool.get_pool", lambda: conn)
    conn.settings[TENANT, UUID(SESSION)] = False
    conn.rows[patrol._DOCUMENTS] = [
        item("document", item_id="review-passed", verdict="pass", state="review", session_id=None),
        item("document", item_id="other-tenant", verdict="pass", tenant_id=UUID(int=11)),
    ]
    expires = now + timedelta(hours=3)
    conn.rows[patrol._APPROVALS] = [
        item("approval", item_id="old-card", replacement_id="new-card", expires_at=expires),
        item("approval", item_id="new-card", evidence_status="pending", expires_at=expires),
    ]

    assert await patrol.run_stuck_work_patrol_cycle() == 0
    now += timedelta(minutes=5)
    assert await patrol.run_stuck_work_patrol_cycle() == 0
    (title, alert), = conn.alerts.items()
    assert alert["category"] == patrol._FLAG
    body = alert["message"]
    assert "2026-12-04" in title
    assert body.startswith("총 3건\n") and len(body.splitlines()) == 4
    assert "교차검토 통과 · 대표님 승인 대기 (근거 review-passed)" in body
    assert "새 카드 new-card로 대체됨 (근거 old-card)" in body
    assert "승인 카드 결정 대기 (근거 new-card)" in body
    assert "other-tenant" not in body
    assert patrol._RECIPIENTS not in conn.sql
    assert not conn.policy_batches and not conn.messages
    delivery.assert_not_awaited()
    assert patrol._UPDATE_DAILY_REPORT not in conn.sql

    conn.rows[patrol._APPROVALS] = [item("approval", item_id="late-card", evidence_status="pending", expires_at=expires)]
    assert await patrol.run_stuck_work_patrol_cycle() == 0
    assert len(conn.alerts) == 1
    body = alert["message"]
    assert body.startswith("총 4건\n") and len(body.splitlines()) == 5
    assert "근거 late-card" in body and "근거 old-card" in body

    now += timedelta(minutes=15)
    assert await patrol.run_stuck_work_patrol_cycle() == 0
    assert [title[-11:] for title in conn.alerts] == ["2026-12-04)", "2026-12-05)"]
    assert conn.alerts[title]["message"] == body


@pytest.mark.asyncio
async def test_human_decision_row_does_not_enter_actionable_bundle(conn, monkeypatch, delivery):
    now = datetime.now(UTC)
    conn.rows[patrol._DOCUMENTS] = [item("document", item_id="needs-ceo", verdict="pass")]
    conn.rows[patrol._DEPLOYS] = [item("deploy", status="blocked", stalled_at=now)]
    conn.policies[TENANT, UUID(SESSION)] = policy_grant()
    report = AsyncMock(return_value=True)
    monkeypatch.setattr(patrol.ohvis_alert, "notify", report)

    assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())

    sent, = conn.messages
    assert "근거 deploy" in sent["content"]
    assert "needs-ceo" not in sent["content"]
    assert "다음 조치는 실제로 진행하세요" in sent["content"]
    report.assert_awaited_once()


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
@pytest.mark.parametrize("kind", ["deploy", "milestone"])
async def test_disabled_resolved_recipient_is_skipped_and_missing_setting_defaults_on(conn, delivery, kind):
    other_session = UUID(int=21)
    conn.settings[TENANT, UUID(SESSION)] = False
    conn.settings[UUID(int=11), other_session] = False
    conn.rows[patrol._SCANS[SOURCES[kind]]] = [
        item(kind, item_id="direct"),
        item(kind, item_id="fallback", session_id=None),
        item(kind, item_id="enabled", session_id=str(other_session)),
    ]

    with capture_logs() as logs:
        assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())

    assert conn.settings_batches == [{(TENANT, UUID(SESSION)), (TENANT, other_session)}]
    assert conn.policy_batches == [{(TENANT, other_session)}]
    assert [message["session_id"] for message in conn.messages] == [str(other_session)]
    assert logs[-1].pop("skipped_stages") == []
    assert "history" in logs[-1].pop("stage_ms")
    assert logs[-1].pop("history_retried") is False
    assert logs == [{"event": "stuck_work_patrol_cycle", "log_level": "info",
                     "detected": 3, "scheduled": 1, "skipped_disabled": 1, "act_mode": 0, "report_mode": 1, "bundled_items": 1}]


@pytest.mark.asyncio
async def test_milestone_delivery_prefers_goal_owner_and_falls_back_to_project_owner(conn):
    goal_owner = str(UUID(int=21))
    milestone = item("milestone", item_id=str(UUID(int=42)), session_id=goal_owner, title="세부 작업")
    fallback = item("milestone", item_id=str(UUID(int=43)), session_id=None)
    conn.rows[patrol._MILESTONES] = [milestone, fallback]

    async with conn.transaction():
        rows, nudge_sessions = await patrol._scan(conn, NOW, (False, set()))
        notices, _ = await patrol._prepare(conn, rows, NOW, limit=20, nudge_sessions=nudge_sessions)

    assert [notice.session_id for notice in notices] == [goal_owner, SESSION]
    message = notices[0].message
    assert "[멈춘 일] AADS · 멈춘 마일스톤 · 목표 / 세부 작업 · 1500분 경과" in message.splitlines()
    assert message.endswith(f"직전 판단(ms:{milestone['item_id']}:state)과 막힌 이유, 다음 조치를 보고하세요.")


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
async def test_cycle_sends_only_approved_card_without_terminal_todo(conn, delivery):
    now = datetime.now(UTC)
    missing = item("approval", item_id="missing-card", title="Missing todo card",
                   stalled_at=now - timedelta(hours=3), expires_at=now + timedelta(hours=3))
    done = item("approval", item_id="done-card", title="Completed todo card",
                stalled_at=now - timedelta(hours=3), expires_at=now + timedelta(hours=3))
    conn.rows[patrol._APPROVALS] = [missing, done]
    conn.approved_todos[SESSION, done["item_id"]] = {
        "id": 44, "session_id": UUID(SESSION), "status": "completed",
        "metadata": {"card_id": done["item_id"]},
    }

    with capture_logs() as logs:
        assert await patrol.run_stuck_work_patrol_cycle() == 1
        await asyncio.gather(*patrol._send_tasks.values())

    sent, = conn.messages
    assert "Missing todo card" in sent["content"]
    assert "Completed todo card" not in sent["content"]
    assert conn.sql.count(patrol._APPROVED_CARD_TODO) == 1
    cycle, = [log for log in logs if log["event"] == "stuck_work_patrol_cycle"]
    assert "approval_outcomes" not in cycle["skipped_stages"]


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
    evidence = patrol._message_keys(conn.rows[patrol._DEPLOYS][0])
    assert sent["content"].endswith(patrol._history_marker(*evidence))
    assert patrol_guard.parse_notice(sent["content"]) == patrol_guard.PatrolNotice(frozenset({"AADS"}), False)
    assert sent["idempotency_key"] == patrol._available_key(evidence, None, now)
    delivery.assert_awaited_once_with(SESSION, sent["content"], source="stuck_work_patrol")
    assert any("SET LOCAL statement_timeout = '5s'" in sql for sql in conn.sql)
    writes = [sql for sql in conn.sql if re.search(r"\b(?:INSERT|UPDATE|DELETE)\s", sql, re.I)]
    assert writes == []
    assert "direct.tenant_id = n.tenant_id" in patrol._RECIPIENTS
    assert "tm.tenant_id = n.tenant_id AND tm.role = 'owner'" in patrol._RECIPIENTS


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides, allowed_labels", [
    pytest.param({}, "러너 푸시 전용, 문서 초안", id="finite"),
    pytest.param({"expires_at": None}, "러너 푸시 전용, 문서 초안", id="unlimited-time"),
    pytest.param({"max_count": None, "used_count": 200}, "러너 푸시 전용, 문서 초안", id="unlimited-count"),
    pytest.param({"expires_at": None, "max_count": None}, "러너 푸시 전용, 문서 초안", id="both-unlimited"),
    pytest.param({"excluded_categories": []}, "없음", id="legacy-default-exclusions"),
    pytest.param(None, None, id="missing"),
    pytest.param({"expires_at": datetime(2000, 1, 1, tzinfo=UTC)}, None, id="expired"),
    pytest.param({"used_count": 20}, None, id="exhausted"),
    pytest.param({"enabled": False}, None, id="disabled"),
])
async def test_policy_validity_controls_patrol_prompt(conn, delivery, overrides, allowed_labels):
    now = datetime.now(UTC)
    conn.rows[patrol._DEPLOYS] = [item("deploy", status="blocked", stalled_at=now)]
    if overrides is not None:
        conn.policies[TENANT, UUID(SESSION)] = policy_grant(**overrides)

    assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())

    sent, = conn.messages
    instructions, key_line, fingerprint = sent["content"].splitlines()[-3:]
    scope = patrol_guard.parse_notice(sent["content"])
    assert scope.projects == {"AADS"}
    assert scope.act is (allowed_labels not in (None, "없음"))
    assert f"{key_line}\n{fingerprint}" == patrol._history_marker(
        *patrol._message_keys(conn.rows[patrol._DEPLOYS][0]),
    )
    if allowed_labels is None:
        assert instructions == (
            "근거와 다음에 필요한 조치만 보고하세요. 승인 카드, 배포, 러너 작업은 생성하거나 실행하지 마세요."
        )
    else:
        assert f"자동승인 범위(허용: {allowed_labels}) 안의 다음 조치는 실제로 진행하세요." in instructions
        assert "담당 프로젝트에서 순찰 허용 목록과 자동승인 범주에 모두 해당하는 도구만 쓰세요." in instructions
        assert "범위 밖(실매매·삭제·자격증명·운영 배포·DB 쓰기 중 허용되지 않은 것)은 필요한 조치만 보고하세요." in instructions
        assert "propose_next_steps" not in instructions
        assert "이번 순찰에서 실행하는 조치는 1건까지입니다. 결과(job_id·커밋·문서 key)를 보고하세요." in instructions


@pytest.mark.asyncio
async def test_cycle_batches_policies_for_resolved_recipients_and_logs_modes(conn, delivery):
    reporter = UUID(int=21)
    now = datetime.now(UTC)
    conn.rows[patrol._DEPLOYS] = [
        item("deploy", item_id="owner-fallback", session_id=None, status="blocked", stalled_at=now),
        item("deploy", item_id="reporter", session_id=str(reporter), status="blocked", stalled_at=now),
    ]
    conn.policies[TENANT, UUID(SESSION)] = policy_grant()
    conn.policies[UUID(int=11), reporter] = policy_grant()

    with capture_logs() as logs:
        assert await patrol.run_stuck_work_patrol_cycle() == 2
    await asyncio.gather(*patrol._send_tasks.values())

    assert conn.policy_batches == [{(TENANT, UUID(SESSION)), (TENANT, reporter)}]
    assert conn.sql.index(patrol._HISTORY) < conn.sql.index(policy._RECIPIENT_POLICIES)
    assert "JOIN session_auto_approve_policies p USING (tenant_id, session_id)" in policy._RECIPIENT_POLICIES
    messages = {message["session_id"]: message["content"] for message in conn.messages}
    assert "자동승인 범위(허용: 러너 푸시 전용, 문서 초안)" in messages[SESSION]
    assert "근거와 다음에 필요한 조치만 보고하세요." in messages[str(reporter)]
    assert logs[-1].pop("skipped_stages") == []
    assert "policies" in logs[-1].pop("stage_ms")
    assert logs[-1].pop("history_retried") is False
    assert logs == [{"event": "stuck_work_patrol_cycle", "log_level": "info", "detected": 2,
                     "scheduled": 2, "skipped_disabled": 0, "act_mode": 1, "report_mode": 1, "bundled_items": 2}]


@pytest.mark.asyncio
@pytest.mark.parametrize("error, log_error", [
    (RuntimeError("policy store unavailable"), "policy store unavailable"),
    (TimeoutError(), "TimeoutError"),
])
async def test_policy_lookup_failure_reports_and_warns(conn, delivery, error, log_error):
    now = datetime.now(UTC)
    conn.rows[patrol._DEPLOYS] = [item("deploy", status="blocked", stalled_at=now)]
    conn.policies[TENANT, UUID(SESSION)] = policy_grant()
    conn.policy_error = error

    with capture_logs() as logs:
        assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())

    sent, = conn.messages
    assert "승인 카드, 배포, 러너 작업은 생성하거나 실행하지 마세요." in sent["content"]
    assert logs[-1].pop("skipped_stages") == ["policies"]
    assert "policies" in logs[-1].pop("stage_ms")
    assert logs[-1].pop("history_retried") is False
    assert logs == [
        {"event": "stuck_work_patrol_policy_lookup_failed", "log_level": "warning", "error": log_error},
        {"event": "stuck_work_patrol_cycle", "log_level": "info", "detected": 1,
         "scheduled": 1, "skipped_disabled": 0, "act_mode": 0, "report_mode": 1, "bundled_items": 1},
    ]


@pytest.mark.asyncio
async def test_scan_failure_does_not_block_other_categories(conn, delivery):
    conn.rows[patrol._DOCUMENTS] = RuntimeError("statement timed out")
    conn.rows[patrol._DEPLOYS] = [item("deploy", status="blocked", stalled_at=datetime.now(UTC))]
    with capture_logs() as logs:
        assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())
    failure, cycle = logs
    assert cycle["skipped_stages"] == ["documents"]
    assert cycle["stage_ms"]["documents"] >= 0
    assert failure["event"] == "stuck_work_patrol_scan_failed"
    assert failure["scan"] == "documents"
    assert failure["error_type"] == "RuntimeError"
    assert failure["error_message"] == "statement timed out"
    assert "Traceback (most recent call last):" in failure["traceback"]
    assert "RuntimeError: statement timed out" in failure["traceback"]


@pytest.mark.asyncio
async def test_cycle_timeout_returns_control_to_scheduler(conn, monkeypatch):
    async def stalled_read(*_):
        await asyncio.Event().wait()

    monkeypatch.setattr(conn, "fetch", stalled_read)
    monkeypatch.setattr(patrol, "_CYCLE_SECONDS", 0.01)
    with capture_logs() as logs:
        assert await patrol.run_stuck_work_patrol_cycle() == 0
    assert conn.messages == []
    failure, = logs
    assert failure["event"] == "stuck_work_patrol_cycle_failed"
    assert failure["error_type"] == "TimeoutError"
    assert failure["error_message"] == ""
    assert "Traceback (most recent call last):" in failure["traceback"]
    assert "TimeoutError" in failure["traceback"]


def test_scan_queries_scope_evidence_and_core_time_windows():
    assert "a.decision = 'approved'" in patrol._APPROVALS
    assert "a.decision = 'pending'" in patrol._APPROVALS
    assert "n.tenant_id = a.tenant_id AND n.action_type = a.action_type" in patrol._APPROVALS
    assert "n.created_at > a.created_at" in patrol._APPROVALS
    assert "n.work_key = NULLIF(a.work_key, '')" in patrol._APPROVALS
    assert "GREATEST(j.created_at, j.started_at) > a.decided_at" in patrol._APPROVALS
    assert "j.tenant_id = a.tenant_id AND j.chat_session_id = a.origin_session::text" in patrol._APPROVALS
    assert "d.tenant_id = a.tenant_id AND d.session_id = a.origin_session" in patrol._APPROVALS
    assert "COALESCE(d.chat_session_id::text, d.job_session) = a.origin_session::text" in patrol._APPROVALS
    assert "r.id = h.latest_revision_id" in patrol._DOCUMENTS
    assert "v.tenant_id = h.tenant_id" in patrol._DOCUMENTS
    assert "j.status = 'error'" in patrol._RUNNER_JOBS
    assert "interval '6 hours'" in patrol._RUNNER_JOBS
    assert "followup.tenant_id = j.tenant_id" in patrol._RUNNER_JOBS
    assert "followup.created_at > j.created_at" in patrol._RUNNER_JOBS
    assert "position(j.job_id IN followup.instruction) > 0" in patrol._RUNNER_JOBS
    assert "'job_id', followup.job_id" in patrol._RUNNER_JOBS
    assert "'status', followup.status, 'instruction', followup.instruction" in patrol._RUNNER_JOBS
    assert "ORDER BY followup.created_at DESC, followup.job_id DESC" in patrol._RUNNER_JOBS
    assert "t.status IN ('pending', 'in_progress')" in patrol._TODOS
    assert "interval '120 minutes'" in patrol._TODOS



def test_approval_query_batches_evidence_and_keeps_scope_and_boundaries():
    sql = patrol._APPROVALS
    assert "WITH cards AS MATERIALIZED" in sql
    assert "newer AS MATERIALIZED" in sql and "eligible AS MATERIALIZED" in sql
    assert "SELECT DISTINCT ON (card_id) card_id, id" in sql
    assert "ORDER BY card_id, created_at DESC, id DESC" in sql
    assert sql.count("FROM agent_permission_requests") == 2
    assert sql.count("FROM pipeline_jobs") == 1
    assert sql.count("JOIN pipeline_jobs") == 1
    assert "LEFT JOIN pipeline_jobs j ON j.job_id = d.runner_job_id AND j.project = d.project" in sql
    assert sql.count("(SELECT min(decided_at) FROM eligible)") == 2
    assert "LATERAL" not in sql and "EXISTS (" not in sql
    assert sql.count("~* ('\\m' || a.short_id || '\\M')") == 4
    assert "r.tenant_id = a.tenant_id AND r.source_session_id = a.origin_session" in sql
    assert "(d.job_tenant IS NULL OR d.job_tenant = a.tenant_id)" in sql
    assert "a.expires_at > $1::timestamptz AND a.created_at <= $1::timestamptz" in sql
    assert "n.created_at > a.created_at" in sql and "n.created_at <= $1::timestamptz" in sql


@pytest.fixture
def approval_scan_db():
    # SQLite에서 실행하되 PostgreSQL 고유 문법만 동등한 표현으로 바꾼다.
    query = patrol._APPROVALS
    query = query.replace("a.requested_by ~* '^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$'",
                          "regexp('^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$', a.requested_by)")
    query = query.replace("$1::timestamptz + interval '2 hours'", "datetime(:now, '+2 hours')")
    query = query.replace("$1::timestamptz", ":now").replace("::text", "").replace("::uuid", "")
    query = query.replace("left(a.id, 8)", "substr(a.id, 1, 8)")
    query = query.replace("SELECT DISTINCT ON (card_id) card_id, id FROM (",
                          "SELECT card_id, id FROM (SELECT *, row_number() OVER "
                          "(PARTITION BY card_id ORDER BY created_at DESC, id DESC) AS rn FROM (")
    query = query.replace(") matches ORDER BY card_id, created_at DESC, id DESC",
                          ") matches) ranked WHERE rn = 1")
    query = re.sub(r"concat_ws\(' ', (.*?)\)\s*~\* \('\\m' \|\| a.short_id \|\| '\\M'\)",
                   r"word_match(a.short_id, concat_ws(' ', \1))", query, flags=re.S)
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.create_function("regexp", 2, lambda pattern, value: bool(value and re.search(pattern, value, re.I)))
        db.create_function("word_match", 2, lambda word, value: bool(re.search(
            r"(?<!\w)" + re.escape(word) + r"(?!\w)", value, re.I)))
        db.create_function("concat_ws", -1, lambda sep, *args: sep.join(str(v) for v in args if v is not None))
        db.create_function("greatest", -1, lambda *args: max((v for v in args if v is not None), default=None))
        db.executescript("""
            CREATE TABLE agent_permission_requests (id, tenant_id, approval_scope, action_summary, decided_at,
                created_at, expires_at, action_type, decision, updated_at, work_key, requested_by,
                source_message_id, task_id);
            CREATE TABLE chat_sessions (id, tenant_id);
            CREATE TABLE chat_messages (id, tenant_id, session_id);
            CREATE TABLE browser_tasks (id, tenant_id, session_id);
            CREATE TABLE pipeline_jobs (tenant_id, chat_session_id, created_at, started_at, job_id, instruction, project);
            CREATE TABLE directive_drafts (tenant_id, session_id, status, updated_at, title, content);
            CREATE TABLE project_document_revisions (tenant_id, source_session_id, created_at,
                source_task_id, source_path, change_summary, content);
            CREATE TABLE deploy_runs (created_at, phase_started_at, runner_job_id, release_title,
                release_summary, request_payload, chat_session_id, project);
        """)
        yield db, query


def test_approval_query_replacement_and_evidence_are_unique_and_scoped(approval_scan_db):
    db, query = approval_scan_db
    now = "2026-12-04 03:00:00"
    old, decided, later, future = "2026-12-01 00:00:00", "2026-12-02 00:00:00", "2026-12-03 00:00:00", "2026-12-05 00:00:00"
    sid = SESSION
    db.execute("INSERT INTO chat_sessions VALUES (?, 't')", (sid,))
    scope = json.dumps({"target": {"kind": "document", "id": "doc"}})
    def card(id, created, *, tenant="t", key="key", decision="approved", expires=future, session=sid):
        db.execute("INSERT INTO agent_permission_requests VALUES (?, ?, ?, 'title', ?, ?, ?, 'next_step', ?, ?, ?, ?, NULL, NULL)",
                   (id, tenant, scope, decided, created, expires, decision, created, key, session))

    assert db.execute(query, {"now": now}).fetchall() == []
    card("aaaaaaaa-0000-0000-0000-000000000001", old)
    # One replacement matches both keys, and tied creation times use the greatest id.
    card("bbbbbbbb-0000-0000-0000-000000000001", later)
    card("cccccccc-0000-0000-0000-000000000001", later)
    card("dddddddd-0000-0000-0000-000000000001", later, tenant="other")
    card("eeeeeeee-0000-0000-0000-000000000001", future)
    card("ffffffff-0000-0000-0000-000000000001", old, key="", expires=now)
    db.executemany("INSERT INTO pipeline_jobs VALUES (?, ?, ?, NULL, ?, ?, 'P')", [
        ("t", sid, later, "job1", "CCCCCCCC"), ("t", sid, later, "job2", "cccccccc"),
        ("other", sid, later, "wrong-tenant", "bbbbbbbb"),
        ("t", str(UUID(int=21)), later, "wrong-session", "bbbbbbbb"),
        ("t", sid, decided, "boundary", "bbbbbbbb"),
        ("t", sid, later, "word-boundary", "xbbbbbbbbx"),
    ])
    db.execute("INSERT INTO directive_drafts VALUES ('t', ?, 'draft', ?, 'CCCCCCCC', '')", (sid, later))
    rows = {row["item_id"]: row for row in db.execute(query, {"now": now})}
    assert len(rows) == 4
    assert rows["aaaaaaaa-0000-0000-0000-000000000001"]["replacement_id"] == "cccccccc-0000-0000-0000-000000000001"
    assert not rows["bbbbbbbb-0000-0000-0000-000000000001"]["executed"]
    assert rows["cccccccc-0000-0000-0000-000000000001"]["executed"]
    assert len(db.execute(query, {"now": now}).fetchall()) == len(rows)


def test_approval_query_each_evidence_source_and_time_boundary(approval_scan_db):
    db, query = approval_scan_db
    now = "2026-12-04 03:00:00"
    decided = "2026-12-02 00:00:00"
    later = "2026-12-03 00:00:00"
    db.execute("INSERT INTO chat_sessions VALUES (?, 't')", (SESSION,))
    ids = [f"{n:08x}-0000-0000-0000-000000000001" for n in range(1, 7)]
    for card_id in ids:
        db.execute("INSERT INTO agent_permission_requests VALUES (?, 't', '{}', 'title', ?, "
                   "'2026-12-01 00:00:00', '2026-12-05 00:00:00', 'next_step', "
                   "'approved', ?, NULL, ?, NULL, NULL)", (card_id, decided, decided, SESSION))
    db.execute("INSERT INTO pipeline_jobs VALUES ('t', ?, ?, NULL, 'job', ?, 'P')", (SESSION, later, ids[0][:8]))
    db.execute("INSERT INTO directive_drafts VALUES ('t', ?, 'sent', ?, ?, '')", (SESSION, later, ids[1][:8]))
    db.execute("INSERT INTO project_document_revisions VALUES ('t', ?, ?, ?, '', '', '')", (SESSION, later, ids[2][:8]))
    # The linked runner predates the decision but must still resolve the deployment's session.
    db.execute("INSERT INTO pipeline_jobs VALUES ('t', ?, ?, NULL, 'old-job', '', 'P')", (SESSION, decided))
    db.execute("INSERT INTO deploy_runs VALUES (?, NULL, 'old-job', ?, '', '', NULL, 'P')", (later, ids[3][:8]))
    db.execute("INSERT INTO project_document_revisions VALUES ('t', ?, ?, ?, '', '', '')", (SESSION, decided, ids[4][:8]))
    db.execute("INSERT INTO directive_drafts VALUES ('other', ?, 'draft', ?, ?, '')", (SESSION, later, ids[5][:8]))
    rows = db.execute(query, {"now": now}).fetchall()
    assert len(rows) == len(ids)
    assert {row["item_id"] for row in rows if row["executed"]} == set(ids[:4])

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
    assert "FROM chat_messages" not in patrol._TODOS
    assert "FROM chat_deferred_reactions" not in patrol._TODOS
    assert "FROM chat_deferred_reactions q" in patrol._HISTORY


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
                        NULL, NULL, 'candidate', NULL),
                       (6, 'paused-blocked', 'blocked', '2026-12-04 01:00:00', '2026-12-04 01:00:00', '2026-12-04 01:00:00',
                        'job-6', NULL, 'preflight', NULL),
                       (7, 'paused-running', 'running', '2026-12-04 01:00:00', '2026-12-04 01:00:00', '2026-12-04 01:00:00',
                        'job-7', NULL, 'candidate', NULL)
            ), chat_sessions(id, tenant_id) AS (SELECT NULL, NULL WHERE FALSE),
            pipeline_jobs(job_id, project, tenant_id, chat_session_id, milestone_id, goal_id, instruction) AS (
                VALUES ('job-6', 'paused-blocked', 'tenant', NULL, NULL, 1, NULL),
                       ('job-7', 'paused-running', 'tenant', NULL, NULL, 2, NULL)
            ), milestones(id, tenant_id, goal_id, owner_session_id) AS (SELECT NULL, NULL, NULL, NULL WHERE FALSE),
            goals(id, tenant_id, project, owner_session_id, priority, paused_at) AS (
                VALUES (1, 'tenant', 'paused-blocked', NULL, NULL, '2026-12-04 02:00:00'),
                       (2, 'tenant', 'paused-running', NULL, NULL, '2026-12-04 02:00:00')
            )
            """ + query,
            {"now": NOW.strftime("%F %T")},
        ).fetchall()
    assert {row["item_id"] for row in results} == {4, 5}
    assert next(row["stalled_at"] for row in results if row["item_id"] == 4) == "2026-12-02 01:00:00"


def test_todo_scan_filters_only_paused_goal_links_and_resumes():
    query = (patrol._TODOS.replace("::text", "").replace("btrim(", "trim(")
             .replace("$1::timestamptz - interval '120 minutes'", "datetime(:now, '-120 minutes')")
             .replace("t.title ~ ", "t.title REGEXP ")
             .replace("substring(t.title FROM ", "priority_tag(t.title, "))
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("regexp", 2, lambda pattern, title: bool(re.search(pattern, title)))
        db.create_function("priority_tag", 2, lambda title, pattern: None)
        db.executescript("""
            CREATE TABLE chat_sessions (id, tenant_id, workspace_id);
            CREATE TABLE chat_workspaces (id, tenant_id, project_key);
            CREATE TABLE chat_todo_items (id, session_id, title, status, source, metadata, updated_at);
            CREATE TABLE goals (id, paused_at);
            CREATE TABLE goal_task_links (goal_id, task_type, task_id);
            INSERT INTO chat_sessions VALUES ('s', 'tenant', 'w');
            INSERT INTO chat_workspaces VALUES ('w', 'tenant', 'AADS');
            INSERT INTO goals VALUES ('paused', 'now'), ('active', NULL);
            INSERT INTO goal_task_links VALUES
                ('paused', 'pipeline_job', 'job-p'), ('active', 'pipeline_job', 'job-a'),
                ('paused', 'chat_session', 's');
        """)
        cases = [
            ("paused", "manual", {"goal_id": "paused"}),
            ("paused-job", "runner_job", {"runner_job_id": "job-p"}),
            ("active", "manual", {"goal_id": "active"}),
            ("active-job", "runner_job", {"runner_job_id": "job-a"}),
            ("unlinked", "manual", {}),
            ("unknown", "runner_job", {"goal_id": "invalid", "runner_job_id": "unknown"}),
            ("other-source", "manual", {"runner_job_id": "job-p"}),
        ]
        db.executemany("""
            INSERT INTO chat_todo_items VALUES (?, 's', '작업', 'pending', ?, ?, '2026-12-01')
        """, [(item_id, source, json.dumps(dict(metadata, priority="P1")))
              for item_id, source, metadata in cases])

        def selected():
            return {row[1] for row in db.execute(query, {"now": NOW.isoformat()})}

        assert selected() == {"active", "active-job", "unlinked", "unknown", "other-source"}
        db.execute("UPDATE goals SET paused_at=NULL WHERE id='paused'")
        assert selected() == {case[0] for case in cases}
        assert db.execute("SELECT DISTINCT status FROM chat_todo_items").fetchall() == [("pending",)]


@pytest.fixture
def milestone_scan_db():
    # PostgreSQL 날짜·정규식 문법과 NULL을 건너뛰는 GREATEST를 SQLite에 맞춘다.
    query = (patrol._MILESTONES.replace("::text", "").replace("btrim(", "trim(")
             .replace("$1::timestamptz - interval '24 hours'", "datetime(:now, '-24 hours')")
             .replace("substring(title FROM ", "priority_tag(title, "))

    def priority_tag(title, pattern):
        match = re.search(pattern, title)
        return match.group(1) if match else None

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.create_function("greatest", 4, lambda *values: max((v for v in values if v is not None), default=None))
        db.create_function("priority_tag", 2, priority_tag)
        db.executescript("""
            CREATE TABLE goals (id, tenant_id, project, status, owner_session_id, priority, title, paused_at);
            CREATE TABLE milestones (id, goal_id, tenant_id, project, status, updated_at, title);
            CREATE TABLE work_items (milestone_id, goal_id, tenant_id, project, updated_at);
            CREATE TABLE goal_task_links (milestone_id, tenant_id, task_type, task_id, link_state);
            CREATE TABLE pipeline_jobs (job_id, tenant_id, project, updated_at);
            CREATE TABLE project_handover_entries (tenant_id, project_key, entry_key, updated_at);
        """)
        yield db, query


def test_milestone_scan_uses_latest_scoped_activity(milestone_scan_db):
    db, query = milestone_scan_db
    old = "2026-12-02 03:00:00"
    latest_old = "2026-12-03 02:59:59"
    boundary = "2026-12-03 03:00:00"
    recent = "2026-12-03 03:00:01"
    db.executemany("INSERT INTO goals VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
        (1, "tenant", "AADS", "active", SESSION, "P1", "목표", None),
        (2, "tenant", "AADS", "blocked", None, "P2", "막힌 목표", None),
        (3, "tenant", "AADS", "completed", SESSION, "P1", "완료된 목표", None),
        (4, "tenant", "AADS", "active", SESSION, "P1", "일시정지 목표", recent),
    ])
    db.executemany("INSERT INTO milestones VALUES (?, ?, ?, ?, ?, ?, ?)", [
        ("scoped", 1, "tenant", "AADS", "in_progress", old, "마일스톤"),
        ("blocked", 2, "tenant", "AADS", "blocked", old, "마일스톤"),
        ("recent-milestone", 1, "tenant", "AADS", "in_progress", recent, "마일스톤"),
        ("exactly-24h", 1, "tenant", "AADS", "in_progress", boundary, "마일스톤"),
        ("recent-handover", 1, "tenant", "AADS", "in_progress", old, "마일스톤"),
        ("recent-work", 1, "tenant", "AADS", "in_progress", old, "마일스톤"),
        ("recent-runner", 1, "tenant", "AADS", "blocked", old, "마일스톤"),
        ("done-goal", 3, "tenant", "AADS", "blocked", old, "마일스톤"),
        ("paused-goal", 4, "tenant", "AADS", "in_progress", old, "마일스톤"),
        ("pending", 1, "tenant", "AADS", "pending", old, "마일스톤"),
        ("other-tenant", 1, "different", "AADS", "in_progress", old, "마일스톤"),
        ("other-project", 1, "tenant", "OTHER", "in_progress", old, "마일스톤"),
    ])
    db.executemany("INSERT INTO work_items VALUES (?, ?, ?, ?, ?)", [
        ("scoped", 1, "tenant", "AADS", latest_old),
        ("scoped", 1, "different", "AADS", recent),
        ("scoped", 1, "tenant", "OTHER", recent),
        ("recent-work", 1, "tenant", "AADS", old),
        ("recent-work", 1, "tenant", "AADS", recent),
    ])
    db.executemany("INSERT INTO goal_task_links VALUES (?, ?, ?, ?, ?)", [
        ("scoped", "different", "pipeline_job", "other-tenant", "active"),
        ("scoped", "tenant", "pipeline_job", "other-tenant", "active"),
        ("scoped", "tenant", "pipeline_job", "other-project", "active"),
        ("scoped", "tenant", "pipeline_job", "recent", "detached"),
        ("scoped", "tenant", "chat_session", "recent", "active"),
        ("recent-runner", "tenant", "pipeline_job", "older", "active"),
        ("recent-runner", "tenant", "pipeline_job", "recent", "active"),
    ])
    db.executemany("INSERT INTO pipeline_jobs VALUES (?, ?, ?, ?)", [
        ("other-tenant", "different", "AADS", recent),
        ("other-project", "tenant", "OTHER", recent),
        ("recent", "tenant", "AADS", recent),
        ("older", "tenant", "AADS", old),
    ])
    db.executemany("INSERT INTO project_handover_entries VALUES (?, ?, ?, ?)", [
        ("tenant", "AADS", "ms:recent-handover:state", recent),
        ("different", "AADS", "ms:scoped:state", recent),
        ("tenant", "OTHER", "ms:scoped:state", recent),
        ("tenant", "AADS", "ms:scoped:note", recent),
    ])

    rows = db.execute(query, {"now": NOW.strftime("%F %T")}).fetchall()
    assert [(r["item_id"], r["session_id"], r["stalled_at"]) for r in rows] == [
        ("scoped", SESSION, latest_old), ("blocked", None, old),
    ]


def test_milestone_scan_keeps_highest_priorities_within_limit(milestone_scan_db):
    db, query = milestone_scan_db
    db.executemany("INSERT INTO goals VALUES (?, 'tenant', 'AADS', 'active', NULL, ?, '목표', NULL)", [
        (1, "P2"), (2, " p0 "), (3, None),
    ])
    db.executemany("INSERT INTO milestones VALUES (?, ?, 'tenant', 'AADS', 'blocked', ?, ?)", [
        *((f"p2-{i:03}", 1, "2026-12-01 03:00:00", "마일스톤") for i in range(500)),
        ("p0", 2, "2026-12-02 03:00:00", "마일스톤"),
        ("p1", 3, "2026-12-02 03:00:00", "[P1/M] 마일스톤"),
    ])

    rows = db.execute(query, {"now": NOW.strftime("%F %T")}).fetchall()
    assert len(rows) == 500
    assert [row["item_id"] for row in rows[:3]] == ["p0", "p1", "p2-000"]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit, expected", [(None, 20), ("2", 2), ("0", 0)])
async def test_cycle_caps_total_and_picks_most_urgent_per_resolved_session(conn, monkeypatch, delivery, limit, expected):
    if limit is not None:
        monkeypatch.setenv("STUCK_WORK_PATROL_MAX_PER_CYCLE", limit)
    now = datetime.now(UTC)
    conn.rows[patrol._DEPLOYS] = [
        item("deploy", item_id="less-urgent", status="blocked", stalled_at=now, session_id=None),
        item("deploy", item_id="urgent", status="blocked", stalled_at=now, priority="P0"),
        *[item("deploy", item_id=f"deploy-{i:02}", status="blocked", stalled_at=now,
               session_id=str(UUID(int=100 + i))) for i in range(22)],
    ]
    conn.rows[patrol._TODOS] = [item("todo", item_id="same-session-todo")]
    assert await patrol.run_stuck_work_patrol_cycle() == expected
    await asyncio.gather(*patrol._send_tasks.values())
    assert len({row["session_id"] for row in conn.messages}) == expected
    assert [len(batch) for batch in conn.policy_batches] == ([expected] if expected else [])
    if expected:
        first, *others = conn.messages
        assert first["session_id"] == SESSION and "근거 urgent" in first["content"]
        assert "less-urgent" in first["content"] and "same-session-todo" in first["content"]
        assert all("less-urgent" not in notice["content"] and "same-session-todo" not in notice["content"]
                   for notice in others)


@pytest.mark.asyncio
async def test_standby_handoff_leaves_key_for_deferred_history(conn, delivery):
    now = datetime.now(UTC)
    row = item("deploy", status="blocked", stalled_at=now)
    conn.rows[patrol._DEPLOYS] = [row]
    conn.policies[TENANT, UUID(SESSION)] = policy_grant()
    delivery.return_value = "deferred"
    assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())
    assert not conn.messages
    assert delivery.await_args.kwargs == {"source": "stuck_work_patrol"}
    assert delivery.await_args.args[0] == SESSION
    keys = patrol._message_keys(row)
    assert delivery.await_args.args[1].endswith(patrol._history_marker(*keys))
    assert patrol_guard.parse_notice(delivery.await_args.args[1]) == patrol_guard.PatrolNotice(
        frozenset({"AADS"}), True,
    )
    assert "다음 조치는 실제로 진행하세요." in delivery.await_args.args[1]
    assert "FROM chat_deferred_reactions q" in patrol._HISTORY
    conn.record_history([keys], now)
    assert await patrol.run_stuck_work_patrol_cycle() == 0


@pytest.mark.asyncio
async def test_bundle_records_each_item_key_and_restart_deduplicates(conn, delivery):
    now = datetime.now(UTC)
    rows = [item("deploy", item_id=f"item-{i}", status="blocked", stalled_at=now) for i in range(3)]
    conn.rows[patrol._DEPLOYS] = rows
    assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())
    sent, = conn.messages
    for row in rows:
        keys = patrol._message_keys(row)
        assert row["item_id"] in sent["content"]
        assert patrol._history_marker(*keys) in sent["content"]
        conn.record_history([keys], now)
    patrol._send_tasks.clear()
    assert await patrol.run_stuck_work_patrol_cycle() == 0


@pytest.mark.asyncio
async def test_bucket_boundary_keeps_full_cooldown(conn):
    row = item("todo")
    before = NOW.replace(hour=23, minute=59)
    conn.record_history([patrol._message_keys(row)], before)
    async with conn.transaction():
        notices, _ = await patrol._prepare(conn, [row], before + timedelta(minutes=1), limit=1, nudge_sessions=set())
    assert not notices


@pytest.mark.asyncio
async def test_large_bundle_is_summarized_within_message_budget(conn, delivery):
    now = datetime.now(UTC)
    conn.rows[patrol._DEPLOYS] = [
        item("deploy", item_id=f"item-{i}", title="긴 제목" * 100, status="blocked", stalled_at=now)
        for i in range(30)
    ]
    assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())
    sent, = conn.messages
    assert "총 6건\n이번 6건, 다음 순찰 24건" in sent["content"]
    assert len(sent["content"].encode()) <= 8192
    markers = re.findall(patrol._EVIDENCE_MARKER, sent["content"])
    assert len(markers) == len(re.findall(r"^근거 (?!지문 )", sent["content"], re.MULTILINE)) == 6
    conn.record_history(markers, now)

    assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())
    next_sent = conn.messages[-1]["content"]
    assert "총 6건\n이번 6건, 다음 순찰 18건" in next_sent
    assert set(re.findall(patrol._EVIDENCE_MARKER, next_sent)).isdisjoint(markers)


@pytest.mark.asyncio
async def test_bundle_defers_whole_items_when_utf8_budget_fills(conn, delivery):
    long_title = "🛠" * 120
    conn.rows[patrol._MILESTONES] = [
        item("milestone", item_id=str(UUID(int=100 + i)), title=long_title, goal_title=long_title, project=long_title)
        for i in range(6)
    ]
    assert await patrol.run_stuck_work_patrol_cycle() == 1
    await asyncio.gather(*patrol._send_tasks.values())

    sent, = conn.messages
    content = sent["content"]
    shown = len(re.findall(patrol._EVIDENCE_MARKER, content))
    assert 0 < shown < 6
    assert f"총 {shown}건\n이번 {shown}건, 다음 순찰 {6 - shown}건" in content
    assert len(content.encode()) <= 8192
    evidence_ids = re.findall(r"^근거 ([a-f0-9-]{36})$", content, re.MULTILINE)
    assert evidence_ids == [row["item_id"] for row in conn.rows[patrol._MILESTONES][:shown]]


def outcome(status=None, verdict=None, *, job_id="followup", turn=None, decision=None, updated=None):
    return {"job": {"job_id": job_id, "status": status, "review_verdict": verdict, "updated_at": updated}
            if status else None, "approval": {"decision": decision} if decision else None, "turn_status": turn}


@pytest.mark.asyncio
@pytest.mark.parametrize("result, suppressed", [
    (outcome("queued"), True), (outcome("running"), True),
    (outcome("done", "APPROVE"), True), (outcome(turn="retrying"), True),
    (outcome("approved", turn="running"), True),
    (outcome("approved"), False), (outcome("awaiting_approval"), False),
    (outcome("done"), False), (outcome("review_hold"), False),
    (outcome(decision="pending"), False), (outcome(decision="approved"), False),
])
async def test_outcome_suppression_and_daily_reminders(conn, result, suppressed):
    row = item("todo", item_id=str(UUID(int=123)))
    conn.record_history([patrol._message_keys(row)], NOW - timedelta(hours=25))
    conn.outcomes[row["item_id"]] = result
    async with conn.transaction():
        notices, _ = await patrol._prepare(conn, [row], NOW, limit=1, nudge_sessions=set())
    assert bool(notices) is not suppressed


@pytest.mark.asyncio
async def test_failure_fingerprint_ignores_updated_at_and_reports_changed_evidence(conn):
    row = item("todo", item_id=str(UUID(int=123)))
    conn.record_history([patrol._message_keys(row)], NOW - timedelta(hours=1))
    async def prepare():
        async with conn.transaction():
            notices, _ = await patrol._prepare(conn, [row], NOW, limit=1, nudge_sessions=set())
        return notices
    for job_id, status, verdict in [("a", "error", None), ("b", "error", None),
                                    ("b", "failed", None), ("b", "failed", "REQUEST_CHANGES")]:
        conn.outcomes[row["item_id"]] = outcome(status, verdict, job_id=job_id, updated="first")
        notice, = await prepare()
        conn.record_history(notice.evidence, NOW)
        conn.outcomes[row["item_id"]] = outcome(status, verdict, job_id=job_id, updated="later")
        assert not await prepare()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("query failed"), TimeoutError()])
async def test_outcome_failure_isolates_item(conn, error):
    old = item("todo", item_id=str(UUID(int=123)))
    new = item("todo", item_id=str(UUID(int=124)))
    conn.record_history([patrol._message_keys(old)], NOW - timedelta(hours=25))
    conn.outcomes[old["item_id"]] = error
    async with conn.transaction():
        notices, _ = await patrol._prepare(conn, [old, new], NOW, limit=1, nudge_sessions=set())
    assert len(notices) == 1 and new["item_id"] in notices[0].message
    assert old["item_id"] not in notices[0].message


@pytest.mark.asyncio
async def test_outcome_actual_timeout_keeps_new_item(conn, monkeypatch):
    old = item("todo", item_id=str(UUID(int=123)))
    new = item("todo", item_id=str(UUID(int=124)))
    conn.record_history([patrol._message_keys(old)], NOW - timedelta(hours=25))
    fetch = conn.fetch
    async def slow_fetch(sql, *params):
        if sql == patrol._OUTCOME:
            await asyncio.Event().wait()
        return await fetch(sql, *params)
    monkeypatch.setattr(conn, "fetch", slow_fetch)
    monkeypatch.setattr(patrol, "_QUERY_SECONDS", 0.01)
    async with conn.transaction():
        notices, _ = await patrol._prepare(conn, [old, new], NOW, limit=1, nudge_sessions=set())
    assert len(notices) == 1 and new["item_id"] in notices[0].message


@pytest.mark.asyncio
async def test_short_and_runner_ids_do_not_enter_outcome_lookup(conn):
    rows = [item("todo", item_id="123"), item("runner_job", item_id=str(UUID(int=123)))]
    for row in rows:
        conn.record_history([patrol._message_keys(row)], NOW - timedelta(hours=25))
    async with conn.transaction():
        notices, _ = await patrol._prepare(conn, rows, NOW, limit=1, nudge_sessions=set())
    assert len(notices) == 1 and patrol._OUTCOME not in conn.sql


@pytest.mark.asyncio
async def test_existing_concurrency_guards(conn):
    conn.locks[patrol._FLAG] = False
    assert await patrol.run_stuck_work_patrol_cycle() == 0
    assert conn.messages == []
    row = item("todo", item_id=str(UUID(int=123)))
    patrol._send_tasks[SESSION] = object()
    async with conn.transaction():
        assert (await patrol._prepare(conn, [row], NOW, limit=1, nudge_sessions=set()))[0] == []
    patrol._send_tasks.clear()
    async with conn.transaction():
        first, _ = await patrol._prepare(conn, [row], NOW, limit=1, nudge_sessions=set())
        second, _ = await patrol._prepare(conn, [row], NOW, limit=1, nudge_sessions=set())
    assert first[0].idempotency_key == second[0].idempotency_key


def test_outcome_sql_types_and_history_windows():
    assert not re.search(r"j\.chat_session_id\s*=\s*\$\d", patrol._OUTCOME)
    assert "j.chat_session_id = ($3::uuid)::text" in patrol._OUTCOME
    for query in (patrol._HISTORY, patrol._OUTCOME):
        assert re.search(r"m\.created_at\s*>=\s*\$\d::timestamptz\s*-\s*interval '2 days'", query)


def test_outcome_materializes_session_turns_and_scoped_approval_candidates():
    sql = patrol._OUTCOME
    assert len(re.findall(r"\bchat_turn_executions\b", sql, re.I)) == 1
    turns = sql.split("turns AS MATERIALIZED (", 1)[1].split("),", 1)[0]
    assert "JOIN notices n ON n.id = e.user_message_id" in turns
    assert "e.session_id = $3::uuid" in turns
    candidates = sql.split("approval_candidates AS MATERIALIZED (", 1)[1].split("),", 1)[0]
    assert "a.tenant_id = $1::uuid" in candidates
    assert "a.source_message_id IN (t.user_message_id, t.assistant_message_id)" in candidates
    assert "~*" not in candidates
    approval = sql.split("approval AS (", 1)[1].split("), turn_state AS (", 1)[0]
    assert "FROM approval_candidates a" in approval and "~*" in approval
    assert "FROM turns" in sql.split("turn_state AS (", 1)[1]
