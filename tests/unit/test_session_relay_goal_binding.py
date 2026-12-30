"""목표 명시, 권한, 정지 및 대기 건 정정의 회귀시험."""
import asyncio
import hashlib
import re
import sqlite3
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from app.core import db_pool
from app.services import session_mission
from app.services import session_relay as relay

ORIGIN = "8bf0405a-0000-4000-8000-000000000001"
RUNNER = "27df9383-0000-4000-8000-000000000002"
ADMIN = "0abe675b-0000-4000-8000-000000000003"
CEO = "00000000-0000-4000-8000-000000000004"
OTHER = "00000000-0000-4000-8000-000000000005"
FOREIGN = "00000000-0000-4000-8000-000000000006"
UI = "52aa9161-0000-4000-8000-000000000001"
EVOLUTION = "a4d50919-0000-4000-8000-000000000002"
GOAL = "75873d9f-9512-4123-8bc8-53de7c7042a4"
MISSING = "00000000-0000-4000-8000-000000000099"
RELAY = "662f7355-0000-4000-8000-000000000001"


class Pool:
    """목표 소속 조회와 조건부 UPDATE는 인메모리 DB에서 실제 SQL 조건을 평가한다."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.create_function("now", 0, lambda: 100000)
        self.db.create_function("md5", 1, lambda value: hashlib.md5(value.encode()).digest())
        self.db.create_function("btrim", 1, lambda value: value.strip() if value else value)
        self.db.executescript("""
            CREATE TABLE chat_workspaces (id, tenant_id, name, project_key, display_name);
            CREATE TABLE chat_sessions (id, tenant_id, workspace_id, title, role_key);
            CREATE TABLE goals (id, tenant_id, owner_session_id, paused_at, paused_reason);
            CREATE TABLE goal_task_links (goal_id, task_type, task_id, link_state);
            CREATE TABLE session_relay (id, origin_session_id, target_session_id, hop, question,
                status, goal_id, context, error, target_execution_id, answer_message_id,
                pending_reply, created_at INTEGER DEFAULT 100000);
            CREATE TABLE chat_turn_executions (session_id, status);
            INSERT INTO chat_workspaces VALUES
              ('ceo', 'a', '[CEO] 통합지시', 'CEO', '오비스'),
              ('project', 'a', '일반', 'AADS', '일반'),
              ('foreign', 'b', '[CEO] 통합지시', 'CEO', '오비스');
        """)
        self.db.executemany("INSERT INTO chat_sessions VALUES (?, ?, ?, '담당', 'role')", [
            (ORIGIN, "a", "ceo"), (CEO, "a", "ceo"), (ADMIN, "a", "project"),
            (RUNNER, "a", "project"), (OTHER, "a", "project"), (FOREIGN, "b", "foreign"),
        ])
        self.db.executemany("INSERT INTO goals VALUES (?, 'a', ?, ?, ?)", [
            (UI, None, "now", "UI 검토"), (EVOLUTION, None, "now", "보류"),
            (GOAL, ADMIN, None, None),
        ])
        self.db.executemany("INSERT INTO goal_task_links VALUES (?, 'chat_session', ?, 'active')", [
            (UI, ORIGIN), (UI, RUNNER), (EVOLUTION, ORIGIN), (EVOLUTION, ADMIN),
        ])
        self.lock = asyncio.Lock()
        self.queries = []

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        async with self.lock:
            yield

    def query(self, sql, args):
        self.queries.append(sql)
        sql = re.sub(r"::(?:uuid|text|int)| FOR (?:UPDATE OF r|SHARE)", "", sql)
        sql = sql.replace("UPDATE session_relay r SET", "UPDATE session_relay AS r SET")
        sql = sql.replace("interval '2 hours'", "7200").replace("interval '1 hour'", "3600")
        return self.db.execute(sql, {str(i): arg for i, arg in enumerate(args, 1)})

    async def fetchrow(self, sql, *args):
        return self.query(sql, args).fetchone()

    async def fetchval(self, sql, *args):
        if "FROM pg_attribute" in sql:
            return True
        return self.query(sql, args).fetchone()[0]

    async def execute(self, sql, *args):
        if "pg_advisory_xact_lock" in sql:
            return "UPDATE 0"
        count = self.query(sql, args).rowcount
        return f"UPDATE {count}"

    async def fetch(self, sql, *args):
        if "WHERE status = 'queued'" not in sql:
            return []
        assert "g.paused_at IS NOT NULL" in sql
        # SQLite에서는 DISTINCT ON의 대상별 첫 행을 같은 정렬 기준의 윈도 함수로 선택한다.
        sql = sql.replace("DISTINCT ON (target_session_id)", """
            row_number() OVER (PARTITION BY target_session_id
                               ORDER BY created_at ASC, id ASC) AS position,""")
        sql = sql.replace(") candidates", ") candidates WHERE position = 1")
        sql = sql.replace("to_jsonb(session_relay)->>'context'", "context")
        rows = list(self.query(sql, args))
        # 동시 배달기가 같은 후보를 읽은 뒤 선점하도록 양보한다.
        await asyncio.sleep(0)
        return [dict(row) for row in rows]

    def queued(self, goal=EVOLUTION, *, relay_id=RELAY, age=0):
        self.db.execute("""
            INSERT INTO session_relay (id, origin_session_id, target_session_id, question,
                                       status, goal_id, error, created_at)
            VALUES (?, ?, ?, '질문', 'queued', ?, 'goal_paused', now() - ?)
        """, (relay_id, ORIGIN, ADMIN, goal, age))

    def rows(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM session_relay")]


@pytest.fixture
def pool(monkeypatch):
    store = Pool()
    monkeypatch.setattr(db_pool, "get_pool", lambda: store)
    monkeypatch.setattr(session_mission, "is_mission_flag_on", AsyncMock(return_value=False))
    store.hop_basis = relay._hop_basis
    monkeypatch.setattr(relay, "_hop_basis", AsyncMock(return_value=(0, "direct_turn")))
    store.target_is_busy = relay._target_is_busy
    monkeypatch.setattr(relay, "_target_is_busy", AsyncMock(return_value=False))
    monkeypatch.setattr(relay, "_run_relay", AsyncMock())
    monkeypatch.setattr(relay, "_active_relays", set())
    monkeypatch.setattr(relay, "reconcile_orphan_relays", AsyncMock(return_value={
        "answered": 0, "failed": 0,
    }))
    yield store
    store.db.close()


@pytest.mark.parametrize("question", ["a896dd78", "f1fbb97f"])
async def test_unmarked_question_ignores_single_paused_shared_goal(pool, question):
    result = await relay.ask(ORIGIN, RUNNER, question)
    assert result["sent"] and not result.get("queued")
    assert pool.rows()[0]["goal_id"] is None and pool.rows()[0]["status"] == "pending"
    assert result["goal_id"] is None
    assert all("goal_task_links" not in sql for sql in pool.queries)
    await asyncio.sleep(0)
    relay._run_relay.assert_awaited_once()


@pytest.mark.parametrize("question,context,goal_id", [
    (f"지시 GOAL_ID: {GOAL}", "", None),
    ("지시", f"GOAL_ID: {GOAL}", None),
    ("지시", "", GOAL),
    (f"GOAL_ID: {GOAL.upper()}", f"GOAL_ID: {GOAL}", GOAL),
])
async def test_ceo_to_goal_owner_uses_explicit_goal(pool, question, context, goal_id):
    result = await relay.ask(ORIGIN, ADMIN, question, context, goal_id)
    assert result["sent"] and result["goal_id"] == GOAL
    assert pool.rows()[0]["goal_id"] == GOAL
    await asyncio.sleep(0)
    assert relay._run_relay.await_args.args[-1] == GOAL


@pytest.mark.parametrize("origin,target,question,context,goal_id,error", [
    (ORIGIN, ADMIN, "GOAL_ID: bad", "", None, "invalid_goal_id"),
    (ORIGIN, ADMIN, "질문", "GOAL_ID:", None, "invalid_goal_id"),
    (ORIGIN, ADMIN, "질문", "", "", "invalid_goal_id"),
    (ORIGIN, ADMIN, "질문", "", MISSING, "goal_not_found"),
    (FOREIGN, ADMIN, "질문", "", GOAL, "goal_tenant_mismatch"),
    (ORIGIN, FOREIGN, "질문", "", GOAL, "goal_tenant_mismatch"),
    (ORIGIN, RUNNER, "질문", "", GOAL, "goal_target_mismatch"),
    (OTHER, ADMIN, "질문", "", GOAL, "goal_access_denied"),
    (ORIGIN, ADMIN, f"GOAL_ID: {GOAL}", "", EVOLUTION, "goal_id_conflict"),
    (ORIGIN, ADMIN, f"GOAL_ID: {GOAL}", f"GOAL_ID: {EVOLUTION}", None, "goal_id_conflict"),
    (ORIGIN, ADMIN, f"GOAL_ID: {GOAL} GOAL_ID: {EVOLUTION}", "", None, "goal_id_conflict"),
])
async def test_rejection_never_inserts_or_falls_back(pool, origin, target, question, context,
                                                      goal_id, error):
    result = await relay.ask(origin, target, question, context, goal_id)
    assert result["sent"] is False and result["error"] == error
    assert result["correction_required"] and "goal_id" in result and "발신자" in result["message"]
    assert not pool.rows() and not any("INSERT INTO session_relay" in sql for sql in pool.queries)
    if error in {"goal_id_conflict", "invalid_goal_id"}:
        relay._hop_basis.assert_not_awaited()
        assert not pool.queries
    session_mission.is_mission_flag_on.assert_not_called()
    relay._run_relay.assert_not_called()


async def test_inactive_link_cannot_grant_access_but_owner_can(pool):
    pool.db.execute("INSERT INTO goal_task_links VALUES (?, 'chat_session', ?, 'inactive')",
                    (GOAL, OTHER))
    assert (await relay.ask(OTHER, ADMIN, "질문", goal_id=GOAL))["error"] == "goal_access_denied"
    pool.db.execute("UPDATE goal_task_links SET link_state='active' WHERE task_id=?", (OTHER,))
    assert (await relay.ask(ADMIN, OTHER, "질문", goal_id=GOAL))["sent"]
    await asyncio.sleep(0)


async def test_paused_goal_wins_over_busy_and_stays_queued(pool):
    relay._target_is_busy.return_value = True
    result = await relay.ask(RUNNER, ORIGIN, "질문", goal_id=UI)
    assert result["queued"] and result["reason"] == "goal_paused"
    assert result["goal_id"] == UI and result["paused_reason"] == "UI 검토"
    assert pool.rows()[0]["status"] == "queued" and pool.rows()[0]["error"] == "goal_paused"
    relay._target_is_busy.return_value = False
    assert (await relay.dispatch_queued_relays())["sent"] == 0
    relay._run_relay.assert_not_called()


@pytest.mark.parametrize("actor,goal", [(ORIGIN, None), (CEO, GOAL)])
async def test_rebind_then_concurrent_dispatch_claims_once(pool, actor, goal):
    pool.queued()
    preview = await relay.rebind_queued_relay_goal(RELAY, goal, actor, dry_run=True)
    assert preview["ok"] and preview["current_goal_id"] == EVOLUTION and preview["new_goal_id"] == goal
    assert pool.rows()[0]["goal_id"] == EVOLUTION and pool.rows()[0]["error"] == "goal_paused"
    assert not any(sql.startswith("UPDATE session_relay") for sql in pool.queries)
    result = await relay.rebind_queued_relay_goal(RELAY, goal, actor, reason="오귀속 정정")
    assert result["ok"] and pool.rows()[0]["error"] is None and pool.rows()[0]["goal_id"] == goal
    assert pool.rows()[0]["status"] == "queued"
    relay._run_relay.assert_not_called()
    results = await asyncio.gather(*(relay.dispatch_queued_relays() for _ in range(3)))
    assert sum(r["sent"] for r in results) == 1
    assert (await relay.dispatch_queued_relays())["sent"] == 0
    await asyncio.sleep(0)
    relay._run_relay.assert_awaited_once()
    assert relay._run_relay.await_args.args[-1] == goal
    assert any("FOR UPDATE" in sql for sql in pool.queries)


@pytest.mark.parametrize("change", [
    "status='pending'", "status='answered'", "target_execution_id='execution'",
    "answer_message_id='answer'", "active",
])
async def test_rebind_rejects_claimed_or_answered_rows(pool, change):
    pool.queued()
    if change == "active":
        relay._active_relays.add(RELAY)
    else:
        pool.db.execute(f"UPDATE session_relay SET {change}")
    before = pool.rows()
    result = await relay.rebind_queued_relay_goal(RELAY, GOAL, ORIGIN)
    assert result["error"] == "relay_not_rebindable" and pool.rows() == before


@pytest.mark.parametrize("actor", [OTHER, ADMIN, FOREIGN])
async def test_rebind_rejects_unrelated_or_foreign_actor(pool, actor):
    pool.queued()
    before = pool.rows()
    result = await relay.rebind_queued_relay_goal(RELAY, None, actor)
    assert result["error"] == "goal_access_denied" and pool.rows() == before


async def test_rebind_validates_new_goal_and_keeps_pause(pool):
    pool.queued(GOAL)
    before = pool.rows()
    for goal, error in [("bad", "invalid_goal_id"), (MISSING, "goal_not_found"),
                        (UI, "goal_target_mismatch")]:
        result = await relay.rebind_queued_relay_goal(RELAY, goal, ORIGIN)
        assert result["error"] == error and result["correction_required"] and pool.rows() == before
    preview = await relay.rebind_queued_relay_goal(RELAY, EVOLUTION, ORIGIN, dry_run=True)
    assert preview["error"] == "goal_paused" and pool.rows() == before
    result = await relay.rebind_queued_relay_goal(RELAY, EVOLUTION, ORIGIN)
    assert result["error"] == "goal_paused" and result["paused_reason"] == "보류"
    assert pool.rows()[0]["error"] == "goal_paused" and pool.rows()[0]["goal_id"] == EVOLUTION
    assert (await relay.dispatch_queued_relays())["sent"] == 0
    relay._run_relay.assert_not_called()


async def test_dispatch_rejects_stale_candidate_after_rebind(pool):
    pool.queued(GOAL)

    async def correct_before_claim(_target):
        await relay.rebind_queued_relay_goal(RELAY, None, ORIGIN)
        return False

    relay._target_is_busy.side_effect = correct_before_claim
    assert (await relay.dispatch_queued_relays())["sent"] == 0
    assert pool.rows()[0]["status"] == "queued"
    relay._run_relay.assert_not_called()
    relay._target_is_busy.side_effect = None
    assert (await relay.dispatch_queued_relays())["sent"] == 1
    await asyncio.sleep(0)
    relay._run_relay.assert_awaited_once()
    assert relay._run_relay.await_args.args[-1] is None


@pytest.mark.parametrize("age,allowed", [(21599, True), (21600, False), (21601, False)])
@pytest.mark.parametrize("dry_run", [True, False])
async def test_rebind_uses_queue_expiry_boundary(pool, monkeypatch, age, allowed, dry_run):
    monkeypatch.setattr(relay, "_RELAY_QUEUE_MAX_AGE_HOURS", 6)
    pool.queued(age=age)
    before = pool.rows()
    result = await relay.rebind_queued_relay_goal(RELAY, GOAL, ORIGIN, dry_run=dry_run)
    assert result["ok"] is allowed
    if not allowed:
        assert result["error"] == "relay_not_rebindable"
    if dry_run or not allowed:
        assert pool.rows() == before
        assert not any(sql.startswith("UPDATE session_relay") for sql in pool.queries)
    else:
        assert pool.rows()[0]["goal_id"] == GOAL


async def test_paused_queue_does_not_consume_slots_or_block_immediate_ask(pool):
    for i in range(5):
        pool.queued(relay_id=f"paused-{i}", age=20 - i)
    before = pool.rows()
    result = await relay.ask(ORIGIN, ADMIN, "질문")
    assert result["sent"] and not result.get("queued")
    assert pool.rows()[:5] == before
    await asyncio.sleep(0)
    relay._run_relay.assert_awaited_once()


async def test_paused_questions_do_not_fill_valid_queue_when_target_busy(pool, monkeypatch):
    monkeypatch.setattr(relay, "_target_is_busy", pool.target_is_busy)
    pool.db.execute("INSERT INTO chat_turn_executions VALUES (?, 'running')", (ADMIN,))
    for i in range(5):
        pool.queued(relay_id=f"paused-{i}", age=20 - i)
    result = await relay.ask(ORIGIN, ADMIN, "새 지시")
    assert result["queued"] and result["reason"] == "target_busy"
    assert (await relay.dispatch_queued_relays())["sent"] == 0
    relay._run_relay.assert_not_called()
    pool.db.execute("DELETE FROM chat_turn_executions")
    assert (await relay.dispatch_queued_relays())["sent"] == 1
    await asyncio.sleep(0)
    assert relay._run_relay.await_args.args[0] == result["relay_id"]
    assert all(row["status"] == "queued" for row in pool.rows()[:5])


async def test_valid_queue_older_than_pair_window_still_goes_first(pool):
    pool.queued(GOAL, age=7201)
    result = await relay.ask(ORIGIN, ADMIN, "새 지시")
    assert result["queued"] and result["reason"] == "pair_in_flight"
    assert (await relay.dispatch_queued_relays())["sent"] == 1
    await asyncio.sleep(0)
    assert relay._run_relay.await_args.args[0] == RELAY


async def test_predecessor_resumed_after_selection_keeps_fifo(pool):
    pool.queued(age=30)
    pool.queued(GOAL, relay_id="next", age=10)

    async def resume_before_lock(_target):
        pool.db.execute("UPDATE goals SET paused_at=NULL WHERE id=?", (EVOLUTION,))
        return False

    relay._target_is_busy.side_effect = resume_before_lock
    assert (await relay.dispatch_queued_relays())["sent"] == 0
    assert all(row["status"] == "queued" for row in pool.rows())
    relay._run_relay.assert_not_called()
    assert (await relay.dispatch_queued_relays())["sent"] == 1
    await asyncio.sleep(0)
    assert relay._run_relay.await_args.args[0] == RELAY


async def test_paused_predecessors_fifo_concurrent_claim_and_resume(pool):
    pool.queued(relay_id="paused-1", age=40)
    pool.queued(relay_id="paused-2", age=30)
    pool.queued(None, relay_id="later", age=10)
    pool.queued(GOAL, relay_id="earlier", age=20)
    before = pool.rows()[:2]
    results = await asyncio.gather(*(relay.dispatch_queued_relays() for _ in range(3)))
    assert sum(r["sent"] for r in results) == 1
    await asyncio.sleep(0)
    assert pool.rows()[:2] == before
    assert relay._run_relay.await_args.args[0] == "earlier"
    assert (await relay.dispatch_queued_relays())["sent"] == 0
    pool.db.execute("UPDATE session_relay SET status='answered' WHERE id='earlier'")
    assert (await relay.dispatch_queued_relays())["sent"] == 1
    await asyncio.sleep(0)
    assert pool.rows()[:2] == before
    pool.db.execute("UPDATE session_relay SET status='answered' WHERE id='later'")
    pool.db.execute("UPDATE goals SET paused_at=NULL WHERE id=?", (EVOLUTION,))
    assert (await relay.dispatch_queued_relays())["sent"] == 1
    await asyncio.sleep(0)
    assert [call.args[0] for call in relay._run_relay.await_args_list] == [
        "earlier", "later", "paused-1",
    ]


@pytest.mark.parametrize("reply", [None, "회신 대기"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("queued", [False, True])
async def test_pending_pair_lock_ends_at_reply_claim(pool, monkeypatch, reply, reverse, queued):
    pool.queued(None, age=30)
    pool.db.execute("UPDATE session_relay SET status='pending', pending_reply=?", (reply,))
    if reverse:
        pool.db.execute("UPDATE session_relay SET origin_session_id=target_session_id, "
                        "target_session_id=origin_session_id")
    monkeypatch.setattr(relay, "_target_is_busy", pool.target_is_busy)
    pool.db.execute("INSERT INTO chat_turn_executions VALUES (?, 'running')", (ORIGIN,))
    if queued:
        pool.queued(None, relay_id="next", age=10)
        assert (await relay.dispatch_queued_relays())["sent"] == int(reply is not None)
    else:
        result = await relay.ask(ORIGIN, ADMIN, "다음 지시")
        assert result["sent"] and bool(result.get("queued")) == (reply is None)
    await asyncio.sleep(0)
    assert pool.rows()[0]["pending_reply"] == reply
    assert relay._run_relay.await_count == int(reply is not None)


async def test_reply_claim_keeps_hop_limit_and_prevents_duplicate_reply(pool, monkeypatch):
    pool.queued(None)
    pool.db.execute("UPDATE session_relay SET status='pending', hop=?", (relay.MAX_HOP,))
    assert await relay._claim_reply(pool, RELAY, "회신", None)
    assert not await relay._claim_reply(pool, RELAY, "중복", None)
    monkeypatch.setattr(relay, "_hop_basis", pool.hop_basis)
    monkeypatch.setattr(relay, "_turn_trigger_content", AsyncMock(return_value=relay._relay_tag(RELAY)))
    result = await relay.ask(ORIGIN, ADMIN, "다음 지시")
    assert result["error"] == "hop_limit"
    assert pool.rows()[0]["pending_reply"] == "회신"
