"""대표님 시스템 알림: 즉시 두 종류·하루 2회 종합·중복·범위·기본 OFF. 실제 발송 없음."""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import ohvis_system_push as push

TENANT = "00000000-0000-0000-0000-00000000000a"
OTHER_TENANT = "00000000-0000-0000-0000-00000000000b"
SESSION = "11111111-1111-1111-1111-111111111111"
OHVIS = "99999999-9999-9999-9999-999999999999"
NOW = datetime(2026, 12, 25, 0, 0, tzinfo=UTC)  # 09:00 KST

class Db:
    def __init__(self):
        self.now = NOW
        self.sql = sqlite3.connect(":memory:", isolation_level=None)
        self.sql.row_factory = sqlite3.Row
        self.sql.create_function("now", 0, lambda: self.now.timestamp())
        self.sql.create_function("regexp", 2, lambda p, s: bool(s and re.search(p, s, re.IGNORECASE)))
        self.sql.executescript("""
            CREATE TABLE tenant_memberships (tenant_id, user_id, role, status, deleted_at);
            CREATE TABLE saas_users (id, role);
            CREATE TABLE chat_sessions (id, tenant_id, user_id, tags, title, updated_at);
            CREATE TABLE alert_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, category, severity, title, message, project,
                acknowledged, acknowledged_at, created_at DEFAULT (now()));
            CREATE TABLE agent_permission_requests (
                id, tenant_id, tier, decision, work_key, requested_by, source_message_id, task_id,
                gate_source, expires_at, created_at, updated_at, approval_scope);
            CREATE TABLE chat_messages (id, tenant_id, session_id);
            CREATE TABLE browser_tasks (id, tenant_id, session_id);
            CREATE TABLE approval_queue (id, title, target_server, status, requested_at);
            CREATE TABLE error_log (id, resolution_type, resolution, last_seen);
            CREATE TABLE goal_retry_exhaust_requests (id, tenant_id, goal_id, kind, created_at);
            CREATE TABLE goals (id, tenant_id, owner_session_id);
            CREATE TABLE pipeline_jobs (
                job_id, tenant_id, status, review_verdict, chat_session_id, completed_at, updated_at);
            CREATE TABLE chat_todo_items (id, session_id, status, metadata, source, completed_at);
        """)
        self.member(TENANT, "ceo")
        self.session(OHVIS, "ceo", tag="ohvis_console")
        self.session(SESSION, "ceo")

    def member(self, tenant, user, role="owner", status="active", account="ceo", deleted=None):
        self.sql.execute("INSERT INTO saas_users VALUES (?,?)", (user, account))
        self.sql.execute("INSERT INTO tenant_memberships VALUES (?,?,?,?,?)",
                         (tenant, user, role, status, deleted))

    def session(self, session_id, user, tag="other", tenant=TENANT, updated=NOW):
        self.sql.execute("INSERT INTO chat_sessions VALUES (?,?,?,?,?,?)",
                         (session_id, tenant, user, json.dumps([tag]), "서버자원 관리자",
                          updated.timestamp()))

    def card(self, id="card-1", tenant=TENANT, created=NOW, failed_attempts=None, session=SESSION):
        scope = {"approval_execution": {"status": "failed", "attempt_count": failed_attempts}}
        self.sql.execute("""
            INSERT INTO agent_permission_requests
                (id, tenant_id, tier, decision, work_key, requested_by, expires_at, created_at,
                 updated_at, approval_scope)
            VALUES (?, ?, 'approve', ?, 'w1', ?, ?, ?, ?, ?)
        """, (id, tenant, "pending" if failed_attempts is None else "approved", session,
              (created + timedelta(days=40)).timestamp(), created.timestamp(), created.timestamp(),
              json.dumps(scope) if failed_attempts is not None else "{}"))

    def queue(self, id, title, requested=NOW, target_server="68"):
        self.sql.execute("INSERT INTO approval_queue VALUES (?,?,?,'pending',?)",
                         (id, title, target_server, requested.timestamp()))

    def gave_up(self, id=7):
        self.sql.execute("""
            INSERT INTO error_log VALUES (?, 'manual_required',
                'Auto-recovery failed after 5 attempts', now())
        """, (id,))

    def add_todos(self, rows):
        self.sql.executemany("""
            INSERT INTO chat_todo_items VALUES (?, ?, ?, ?, 'approved_card', now())
        """, ((t["id"], t["session_id"], t["status"], json.dumps(t["metadata"])) for t in rows))

    def add_jobs(self, rows):
        self.sql.executemany("""
            INSERT INTO pipeline_jobs VALUES (?, ?, ?, ?, ?, now(), now())
        """, ((j["job_id"], j["tenant_id"], j["status"], j["review_verdict"],
               j["chat_session_id"]) for j in rows))

    @property
    def ledger(self):
        return dict(self.sql.execute("SELECT id, message FROM alert_history"))

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        self.sql.execute("SAVEPOINT tx")
        try:
            yield
        except BaseException:
            self.sql.execute("ROLLBACK TO tx")
            raise
        finally:
            self.sql.execute("RELEASE tx")

    def query(self, query, *args):
        # PostgreSQL 문법만 변환하고 WHERE, 순서, LIMIT, 집계와 원장 갱신은 실제 SQL로 검증한다.
        query = re.sub(r"::(text|interval|int|uuid|timestamptz)(?:\[\])?", "", query)
        query = query.replace("~*", "REGEXP").replace("LOCALTIMESTAMP", "now()")
        query = query.replace("interval '10 minutes'", "600").replace("interval '24 hours'", "86400")
        query = query.replace("$2 = ANY(s.tags)", "$2 IN (SELECT value FROM json_each(s.tags))")
        query = query.replace("= ANY($2)", "IN (SELECT value FROM json_each($2))")
        query = query.replace("array_agg", "json_group_array")
        bindings = {}
        for i, value in enumerate(args, 1):
            if isinstance(value, datetime):
                value = value.timestamp()
            elif isinstance(value, timedelta):
                value = value.total_seconds()
            elif isinstance(value, list):
                value = json.dumps(value)
            bindings[str(i)] = value
        return self.sql.execute(query, bindings)

    async def execute(self, query, *args):
        if not query.startswith("SET LOCAL"):
            self.query(query, *args)

    async def fetchval(self, query, *args):
        if query == push._LOCK:
            return True
        if query == push._INTERNAL_TENANT:
            return TENANT
        row = self.query(query, *args).fetchone()
        return row[0] if row else None

    async def fetch(self, query, *args):
        rows = [dict(row) for row in self.query(query, *args)]
        if query == push._PENDING_CARD_COUNTS:
            rows[0]["session_ids"] = json.loads(rows[0]["session_ids"])
        return rows


@pytest.fixture
def env(monkeypatch):
    db = Db()
    send = AsyncMock(return_value={"sent": 1, "failed": 0})
    flag = AsyncMock(return_value=True)
    outcomes = {}

    async def handoff(_conn, _todo, metadata, _now):
        return outcomes.get(metadata["card_id"])

    monkeypatch.setattr(push, "get_pool", lambda: db)
    monkeypatch.setattr(push, "get_flag", flag)
    monkeypatch.setattr(push, "send_web_push_to_user", send)
    monkeypatch.setattr(push.runner_todo_sync, "_handoff_outcome", handoff)
    yield SimpleNamespace(db=db, send=send, flag=flag, outcomes=outcomes)
    db.sql.close()


def run(coro):
    return asyncio.run(coro)


def payloads(env):
    return [call.kwargs["payload"] for call in env.send.await_args_list]


def test_approval_needed_sends_one_push_to_ceo_and_opens_session(env):
    env.db.card()

    assert run(push.run_ohvis_push_cycle(NOW)) == 1

    call = env.send.await_args
    assert env.send.await_count == 1
    assert (call.kwargs["tenant_id"], call.kwargs["user_id"]) == (TENANT, "ceo")
    payload = call.kwargs["payload"]
    assert payload["body"] == "서버자원 관리자: 승인 1건이 필요합니다"
    assert payload["url"] == payload["data"]["url"] == f"/chat#{SESSION}"
    assert payload["actions"][0]["action"] == "open-chat"


def test_recovery_failure_sends_one_push(env):
    env.db.sql.execute("INSERT INTO goals VALUES ('g1', ?, ?)", (TENANT, SESSION))
    env.db.sql.execute("""
        INSERT INTO goal_retry_exhaust_requests VALUES ('r1', ?, 'g1', 'ceo', now())
    """, (TENANT,))

    assert run(push.run_ohvis_push_cycle(NOW)) == 1

    assert payloads(env)[0]["body"] == "서버자원 관리자: 자동 복구 실패 1건이 발생했습니다"
    assert payloads(env)[0]["url"] == f"/chat#{SESSION}"


@pytest.mark.parametrize("source,row", [
    ("gave_up", {"id": 7}),
    ("healer_queue", {"id": 3, "title": "nginx 복구 실패 (3회)", "target_server": "211"}),
])
def test_healer_failure_without_session_opens_ohvis_conversation(env, source, row):
    if source == "gave_up":
        env.db.gave_up(**row)
    else:
        env.db.queue(**row)

    assert run(push.run_ohvis_push_cycle(NOW)) == 1

    assert payloads(env)[0]["body"] == "오비스: 자동 복구 실패 1건이 발생했습니다"
    assert payloads(env)[0]["url"] == f"/chat#{OHVIS}"


def test_missing_ohvis_session_means_no_send(env, caplog):
    env.db.sql.execute("DELETE FROM chat_sessions WHERE id = ?", (OHVIS,))
    env.db.gave_up()

    assert run(push.run_ohvis_push_cycle(NOW)) == 0
    assert run(push.run_ohvis_push_digest(NOW)) == 0
    env.send.assert_not_awaited()
    assert not env.db.ledger
    assert "ohvis_system_push_recipient_count count=0" in caplog.text


def test_same_event_is_sent_only_once(env):
    env.db.card()
    env.db.queue(1, "redis 복구 실패 (3회)")

    assert run(push.run_ohvis_push_cycle(NOW)) == 2
    assert run(push.run_ohvis_push_cycle(NOW)) == 0
    assert env.send.await_count == 2
    # 같은 ID를 7일이 지나 재관측해도 완료 기록이 남아 있다.
    env.db.now = NOW + timedelta(days=8)
    env.db.sql.execute("UPDATE agent_permission_requests SET created_at = now()")
    env.db.sql.execute("UPDATE approval_queue SET requested_at = now()")
    assert run(push.run_ohvis_push_cycle(env.db.now)) == 0
    assert env.send.await_count == 2


def test_new_ids_with_same_work_key_and_title_are_new_events(env):
    env.db.card()
    env.db.queue(1, "redis 복구 실패 (3회)")
    assert run(push.run_ohvis_push_cycle(NOW)) == 2
    env.db.sql.execute("UPDATE approval_queue SET status = 'approved'")
    env.db.sql.execute("UPDATE agent_permission_requests SET decision = 'approved'")
    env.db.queue(2, "redis 복구 실패 (3회)")
    assert run(push.run_ohvis_push_cycle(NOW)) == 1
    env.db.card(id="card-2")
    assert run(push.run_ohvis_push_cycle(NOW)) == 1
    assert run(push.run_ohvis_push_cycle(NOW)) == 0
    assert list(env.db.ledger.values()) == ["approval:card-1", "healer:1", "healer:2", "approval:card-2"]


def test_sent_200_older_cards_do_not_hide_new_approval(env):
    for i in range(200):
        env.db.card(id=f"old-{i}", created=NOW - timedelta(hours=1))
    assert run(push.run_ohvis_push_cycle(NOW)) == 1
    assert payloads(env)[0]["body"] == "서버자원 관리자: 승인 200건이 필요합니다"
    env.db.card()
    assert run(push.run_ohvis_push_cycle(NOW)) == 1
    assert payloads(env)[1]["body"] == "서버자원 관리자: 승인 1건이 필요합니다"
    assert len(env.db.ledger) == 201
    assert run(push.run_ohvis_push_cycle(NOW)) == 0


def test_failed_card_after_one_attempt_sends_recovery(env):
    env.db.card(failed_attempts=1)
    assert run(push.run_ohvis_push_cycle(NOW)) == 1
    assert payloads(env)[0]["body"] == "서버자원 관리자: 자동 복구 실패 1건이 발생했습니다"
    assert run(push.run_ohvis_push_cycle(NOW)) == 0


@pytest.mark.parametrize("result", [{"sent": 0, "failed": 1}, RuntimeError("boom")])
def test_undelivered_push_is_retried_next_cycle(env, result):
    env.db.card()
    env.send.side_effect = [result, {"sent": 1, "failed": 0}]

    assert run(push.run_ohvis_push_cycle(NOW)) == 0
    assert env.db.ledger == {}
    assert run(push.run_ohvis_push_cycle(NOW)) == 1


@pytest.mark.parametrize("job_name", ["run_ohvis_push_cycle", "run_ohvis_push_digest"])
def test_interrupted_claim_is_retried_only_after_ten_minutes(env, monkeypatch, job_name):
    if job_name == "run_ohvis_push_cycle":
        env.db.card()
    with monkeypatch.context() as patch:
        patch.setattr(push, "_deliver", AsyncMock(side_effect=asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            run(getattr(push, job_name)(NOW))
    env.send.assert_not_awaited()
    assert not env.db.sql.in_transaction
    state = "SELECT acknowledged, acknowledged_at FROM alert_history"
    assert tuple(env.db.sql.execute(state).fetchone()) == (1, None)
    env.db.now = NOW + timedelta(minutes=10)
    assert run(push.run_ohvis_push_cycle(env.db.now)) == 0
    env.db.now += timedelta(seconds=1)
    assert run(push.run_ohvis_push_cycle(env.db.now)) == 1
    assert run(getattr(push, job_name)(env.db.now)) == 0
    env.send.assert_awaited_once()
    assert len(env.db.ledger) == 1
    assert tuple(env.db.sql.execute(state).fetchone()) == (1, env.db.now.timestamp())


def test_first_batch_exception_does_not_block_next_batch(env):
    env.db.card()
    env.db.gave_up()
    env.send.side_effect = [RuntimeError("boom"), {"sent": 1}]
    assert run(push.run_ohvis_push_cycle(NOW)) == 1
    assert [p["data"]["kind"] for p in payloads(env)] == ["approval", "recovery"]
    assert list(env.db.ledger.values()) == ["error_recovery:7"]


def test_failed_completion_write_does_not_block_next_batch(env, monkeypatch):
    env.db.card()
    env.db.gave_up()
    execute = env.db.execute
    fail = True

    async def fail_first_update(query, *args):
        nonlocal fail
        if query == push._SENT and fail:
            fail = False
            raise RuntimeError("write failed")
        return await execute(query, *args)

    monkeypatch.setattr(env.db, "execute", fail_first_update)
    assert run(push.run_ohvis_push_cycle(NOW)) == 2
    assert run(push.run_ohvis_push_cycle(NOW)) == 0
    env.db.now += timedelta(minutes=11)
    assert run(push.run_ohvis_push_cycle(env.db.now)) == 1
    assert [p["data"]["kind"] for p in payloads(env)] == ["approval", "recovery", "approval"]


def test_flag_is_off_by_default_and_off_sends_nothing(env):
    env.flag.side_effect = lambda key, default: default
    env.db.card()

    assert run(push.run_ohvis_push_cycle(NOW)) == 0
    assert run(push.run_ohvis_push_digest(NOW)) == 0
    env.send.assert_not_awaited()
    assert env.db.ledger == {}


def test_other_tenant_events_are_not_sent(env):
    env.db.card(tenant=OTHER_TENANT)
    env.db.card(id="card-2", tenant=OTHER_TENANT, failed_attempts=5)

    assert run(push.run_ohvis_push_cycle(NOW)) == 0
    env.send.assert_not_awaited()


def test_only_internal_tenant_owner_receives(env):
    env.db.member(TENANT, "admin", role="admin")
    env.db.member(TENANT, "member", role="member")
    env.db.member(TENANT, "former", status="inactive")
    env.db.member(OTHER_TENANT, "other-owner")
    env.db.member(TENANT, "other-ceo")
    env.db.member(TENANT, "removed", deleted=NOW.timestamp())
    env.db.member(TENANT, "admin-owner", account="admin")
    env.db.member(TENANT, "system-owner", account="system")
    for user in ("admin", "member", "former", "other-owner", "removed", "admin-owner", "system-owner"):
        env.db.session(user, user, tag="ohvis_console", updated=NOW + timedelta(minutes=1))
    env.db.session("other-tenant-console", "other-ceo", tenant=OTHER_TENANT, tag="ohvis_console")
    env.db.card()

    assert run(push.run_ohvis_push_cycle(NOW)) == 1
    assert run(push.run_ohvis_push_digest(NOW)) == 1
    assert [call.kwargs["user_id"] for call in env.send.await_args_list] == ["ceo", "ceo"]
    assert payloads(env)[1]["url"] == f"/chat#{OHVIS}"


def test_two_eligible_ceos_block_both_pushes(env, caplog):
    env.db.member(TENANT, "second-ceo")
    env.db.session("second", "second-ceo", tag="ohvis_console")
    env.db.card()
    assert run(push.run_ohvis_push_cycle(NOW)) == 0
    assert run(push.run_ohvis_push_digest(NOW)) == 0
    env.send.assert_not_awaited()
    assert not env.db.ledger
    assert "ohvis_system_push_recipient_count count=2" in caplog.text


def test_multiple_console_sessions_of_one_ceo_use_latest(env):
    env.db.session("newest", "ceo", tag="ohvis_console", updated=NOW + timedelta(minutes=1))
    env.db.gave_up()
    assert run(push.run_ohvis_push_cycle(NOW)) == 1
    assert payloads(env)[0]["url"] == "/chat#newest"


@pytest.mark.parametrize("change", ["status = 'inactive'", "status = 'removed'", "deleted_at = now()"])
def test_no_active_owner_means_no_send_and_no_claim(env, change):
    env.db.sql.execute(f"UPDATE tenant_memberships SET {change}")
    env.db.card()

    assert run(push.run_ohvis_push_cycle(NOW)) == 0
    env.send.assert_not_awaited()
    assert env.db.ledger == {}


def todo(card_id, status="completed", session=SESSION):
    return {"id": card_id, "session_id": session, "status": status, "tenant_id": TENANT,
            "metadata": {"card_id": card_id}}


def job(job_id, status="done", verdict="APPROVE", tenant=TENANT, session=SESSION):
    return {"job_id": job_id, "tenant_id": tenant, "status": status, "review_verdict": verdict,
            "chat_session_id": session}


def test_digest_counts_completion_only_with_evidence(env):
    env.outcomes["proven"] = ("completed", "러너 runner-aaaaaaaa 검증")
    env.db.add_todos([todo("proven"), todo("claimed-only"), todo("broken", status="failed")])
    env.db.add_jobs([
        job("runner-aaaaaaaa"),  # 위 승인 카드의 근거라 다시 세지 않는다
        job("runner-bbbbbbbb"),
        job("runner-cccccccc", verdict=None),
        job("runner-dddddddd", status="error"),
        job("runner-eeeeeeee", tenant=OTHER_TENANT),
    ])
    env.db.card()

    assert run(push.run_ohvis_push_digest(NOW)) == 1

    assert env.send.await_count == 1
    payload = payloads(env)[0]
    assert payload["body"] == "세션 1개 · 완료 2건 · 실패 2건 · 승인 대기 1건"
    assert payload["url"] == f"/chat#{OHVIS}"


@pytest.mark.parametrize("source,limit", [("todos", 200), ("jobs", 2000)])
@pytest.mark.parametrize("extra", [0, 1])
def test_digest_marks_only_truncated_evidence_counts(env, source, limit, extra):
    if source == "todos":
        env.db.add_todos(todo(str(i), status="failed") for i in range(limit + extra))
        expected = f"완료 0건 · 실패 {limit}건"
    else:
        env.db.add_jobs(job(f"runner-{i}") for i in range(limit + extra))
        expected = f"완료 {limit}건 · 실패 0건"
    assert run(push.run_ohvis_push_digest(NOW)) == 1
    suffix = " (일부 집계)" if extra else ""
    assert payloads(env)[0]["body"] == f"세션 1개 · {expected} · 승인 대기 0건{suffix}"


def test_digest_counts_all_pending_cards_and_only_last_24h_healer_queue(env):
    for i in range(201):
        env.db.card(id=f"card-{i}", created=NOW - timedelta(days=2))
    env.db.card(id="older", created=NOW - timedelta(days=31))
    for i in range(101):
        env.db.queue(i, "승인 대기", requested=NOW - timedelta(hours=23))
    env.db.queue(101, "경계", requested=NOW - timedelta(hours=24))
    env.db.queue(102, "오래된 대기", requested=NOW - timedelta(days=31))
    assert run(push.run_ohvis_push_cycle(NOW)) == 1
    assert payloads(env)[0]["body"] == "오비스: 승인 100건이 필요합니다"
    assert run(push.run_ohvis_push_digest(NOW)) == 1
    assert payloads(env)[1]["body"] == "세션 1개 · 완료 0건 · 실패 0건 · 승인 대기 302건"


def test_digest_is_one_bundle_per_slot(env):
    evening = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)  # 18:00 KST

    assert run(push.run_ohvis_push_digest(NOW)) == 1
    assert run(push.run_ohvis_push_digest(NOW)) == 0
    assert run(push.run_ohvis_push_digest(evening)) == 1
    assert env.send.await_count == 2
    assert sorted(env.db.ledger.values()) == ["digest:2026-12-25:09", "digest:2026-12-25:18"]


def test_digest_marks_partial_when_a_source_fails(env):
    original = env.db.fetch

    async def fetch(query, *args):
        if query == push._WINDOW_JOBS:
            raise RuntimeError("timeout")
        return await original(query, *args)

    env.db.fetch = fetch

    assert run(push.run_ohvis_push_digest(NOW)) == 1
    assert payloads(env)[0]["body"].endswith("(일부 집계 실패)")


@pytest.mark.parametrize("utc_hour,expected", [
    (0, ("12-24 18", "12-25 09")),
    (9, ("12-25 09", "12-25 18")),
    (23, ("12-25 09", "12-25 18")),  # 다음 날 08:00 KST
])
def test_digest_window_follows_kst_slots(utc_hour, expected):
    now = datetime(2026, 12, 25, utc_hour, 0, tzinfo=UTC)
    assert tuple(f"{value:%m-%d %H}" for value in push._digest_window(now)) == expected


def test_scheduler_registration_and_ohvis_tag_contract():
    from app.api.ohvis_console import OHVIS_SESSION_TAG

    source = (Path(__file__).resolve().parents[2] / "app" / "main.py").read_text(encoding="utf-8")
    assert 'run_ohvis_push_cycle, "interval", seconds=60' in source
    assert 'id="ohvis_system_push"' in source
    assert 'CronTrigger(hour="9,18", minute=0, timezone="Asia/Seoul")' in source
    assert 'id="ohvis_system_push_digest"' in source
    assert push._OHVIS_TAG == OHVIS_SESSION_TAG
