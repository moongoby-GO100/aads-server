"""회신 회수의 조건부 SQL은 SQLite에서 실행하고, 세션 잠금은 별도 PostgreSQL에서 검증한다."""
import asyncio
import os
import re
import sqlite3
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from app.core import db_pool
from app.services import chat_service, session_mission
from app.services import session_relay as relay

pytestmark = pytest.mark.asyncio
ORIGIN, TARGET, GOAL, ANSWER, EXEC = (str(uuid.uuid4()) for _ in range(5))
BODY = "검증한 변경 사항과 세션별 처리 결과를 정리했습니다. " * 10
NOW = 100000
SCHEMA = """
CREATE TABLE session_relay (
    id uuid PRIMARY KEY, origin_session_id uuid, target_session_id uuid, goal_id uuid,
    question text, hop int, status text, pending_reply text, answer_message_id uuid,
    target_execution_id uuid, error text, created_at timestamptz, answered_at timestamptz
);
CREATE TABLE chat_messages (
    id uuid PRIMARY KEY, session_id uuid, role text, intent text, content text,
    created_at timestamptz, execution_id uuid
);
CREATE TABLE chat_deferred_reactions (
    session_id uuid, system_message text, status text, created_at timestamptz
);
CREATE TABLE goals (id uuid, paused_at timestamptz, paused_reason text);
CREATE TABLE chat_turn_executions (id uuid, session_id uuid, status text, user_message_id uuid,
                                  created_at timestamptz);
CREATE TABLE chat_sessions (id uuid, title text, role_key text, workspace_id uuid);
"""


class Store:
    """시계와 PostgreSQL 문법만 변환한다. 조회, 갱신, 잠금 경쟁은 DB가 판정한다."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA + "CREATE TABLE locks (key text PRIMARY KEY, owner int);")
        self.db.create_function("now", 0, lambda: NOW)
        self.db.create_function("md5", 1, lambda s: s)
        self.db.create_function("hashtextextended", 2, lambda s, seed: s)
        self.db.create_function("pg_advisory_xact_lock", 1, lambda key: key)
        self.db.create_function("pg_try_advisory_lock", 1, self.lock)
        self.owner = 0
        self.db.executemany("INSERT INTO chat_sessions VALUES (?, '담당', 'CTO', NULL)",
                            [(ORIGIN,), (TARGET,)])

    def lock(self, key):
        return self.db.execute("INSERT OR IGNORE INTO locks VALUES (?, ?)",
                               (key, self.owner)).rowcount

    @asynccontextmanager
    async def acquire(self):
        self.owner += 1
        owner = self.owner
        try:
            yield self
        finally:
            self.db.execute("DELETE FROM locks WHERE owner=?", (owner,))

    @asynccontextmanager
    async def transaction(self):
        with self.db:
            yield

    def query(self, sql, args):
        sql = re.sub(r"::(?:uuid|text|int|timestamptz)", "", sql)
        sql = sql.replace("interval '1 hour'", "3600").replace("interval '2 hours'", "7200")
        sql = sql.replace("interval '1 second'", "1").replace("interval '1 minute'", "60")
        sql = sql.replace("extract(epoch FROM now() - created_at)", "(now() - created_at)")
        return self.db.execute(sql, {str(i): arg for i, arg in enumerate(args, 1)})

    async def fetch(self, sql, *args):
        rows = self.query(sql, args).fetchall()
        await asyncio.sleep(0)
        return rows

    async def fetchrow(self, sql, *args):
        return self.query(sql, args).fetchone()

    async def fetchval(self, sql, *args):
        if "pg_attribute" in sql:
            return False
        row = self.query(sql, args).fetchone()
        if "pg_try_advisory_lock" in sql:
            return bool(row[0])
        return row[0] if row else None

    async def execute(self, sql, *args):
        return f"UPDATE {self.query(sql, args).rowcount}"

    def add(self, *, age=600, origin=ORIGIN, goal=None, body=BODY, hop=1):
        rid = str(uuid.uuid4())
        answer = ANSWER if not self.db.execute("SELECT 1 FROM session_relay").fetchone() else str(uuid.uuid4())
        reply = relay._format_reply("CTO", "질문", body, rid)
        self.db.execute(
            "INSERT INTO session_relay VALUES (?, ?, ?, ?, '질문', ?, 'pending', ?, ?, "
            "NULL, NULL, ?, NULL)", (rid, origin, TARGET, goal, hop, reply, answer, NOW - age))
        self.db.execute("INSERT INTO chat_messages VALUES (?, ?, 'assistant', NULL, ?, ?, NULL)",
                        (answer, TARGET, body, NOW))
        return rid

    def row(self, rid):
        return self.db.execute("SELECT * FROM session_relay WHERE id=?", (rid,)).fetchone()

    def message(self, content, *, role="user", intent="system_trigger", at=NOW, origin=ORIGIN):
        self.db.execute("INSERT INTO chat_messages VALUES (?, ?, ?, ?, ?, ?, NULL)",
                        (str(uuid.uuid4()), origin, role, intent, content, at))

    def defer(self, rid, status):
        self.db.execute("INSERT INTO chat_deferred_reactions VALUES (?, ?, ?, ?)",
                        (ORIGIN, self.row(rid)["pending_reply"], status, NOW))


@pytest.fixture
def store(monkeypatch):
    db = Store()
    monkeypatch.setattr(db_pool, "get_pool", lambda: db)
    monkeypatch.setattr(relay, "_running", set())
    monkeypatch.setattr(relay, "_active_relays", set())
    monkeypatch.setattr(relay, "_recovering_origins", set())
    monkeypatch.setattr(relay, "_reply_cursors", {False: None, True: None})
    monkeypatch.setattr(relay, "_reply_expired_first", False)
    monkeypatch.setattr(chat_service, "_is_local_active_api_slot", lambda: True)
    monkeypatch.setattr(chat_service, "_resolve_auto_reaction_model_override", AsyncMock(return_value=None))
    monkeypatch.setattr(session_mission, "is_mission_flag_on", AsyncMock(return_value=False))
    db.deliveries = []

    async def stream(session_id, content, **kwargs):
        db.deliveries.append((session_id, content))
        db.message(content, origin=session_id, at=NOW + len(db.deliveries))
        yield '{"execution_id":"' + EXEC + '"}'

    monkeypatch.setattr(chat_service, "send_message_stream", stream)
    yield db
    db.db.close()


async def sweep():
    result = await relay.reconcile_orphan_relays()
    await asyncio.gather(*relay._running)
    return result


@pytest.mark.parametrize("age, expected", [(21600, "answered"), (21601, "failed")])
async def test_expiry_boundary(store, age, expected):
    rid = store.add(age=age)
    reply = store.row(rid)["pending_reply"]
    counts = await sweep()
    row = store.row(rid)
    assert row["status"] == expected
    assert row["answer_message_id"] == ANSWER
    if age > 21600:
        assert counts["expired"] == 1
        assert row["error"] == "reply_expired_undelivered"
        assert row["pending_reply"] == reply
        assert not store.deliveries
    else:
        assert counts["delivered"] == 1
        assert store.deliveries == [(ORIGIN, reply)]
        assert row["pending_reply"] is None


@pytest.mark.parametrize("cut", [False, True])
async def test_arrived_without_replay(store, cut):
    rid = store.add(age=25000)
    text = store.row(rid)["pending_reply"]
    if cut:
        text = text.split("── 이제 할 일")[0].replace(" ", "  \n")
    store.message(text)
    assert (await sweep())["closed"] == 1
    assert store.row(rid)["status"] == "answered"
    assert store.row(rid)["answered_at"] == NOW
    assert not store.deliveries


async def test_mentions_and_wrong_session_or_time_do_not_count(store):
    rid = store.add()
    reply = store.row(rid)["pending_reply"]
    store.message(reply, at=NOW - 601)
    store.message(reply, origin=TARGET)
    store.message(reply, role="assistant")
    store.message("이 회신을 참고하세요 " + reply, intent="chat")
    store.message("회신 확인 요청 " + relay._relay_tag(rid))
    await sweep()
    assert store.deliveries == [(ORIGIN, reply)]


async def test_ambiguous_prefix_is_held_for_both(store):
    first, second = store.add(), store.add()
    store.message(store.row(first)["pending_reply"].split("── 이제 할 일")[0])
    assert (await sweep())["held"] == 2
    assert all(store.row(rid)["status"] == "pending" for rid in (first, second))
    assert not store.deliveries


@pytest.mark.parametrize("status", ["pending", "claimed", "completed", "failed"])
async def test_deferred_queue(store, status):
    rid = store.add()
    store.defer(rid, status)
    counts = await sweep()
    assert counts["delivered" if status == "failed" else "held"] == 1
    assert len(store.deliveries) == int(status == "failed")
    assert store.row(rid)["status"] == ("answered" if status == "failed" else "pending")
    if status == "completed":
        store.message(store.row(rid)["pending_reply"], intent="auto_reaction")
        await sweep()
        assert store.row(rid)["status"] == "answered"
        assert not store.deliveries


async def test_paused_goal_is_blocked(store):
    rid = store.add(goal=GOAL)
    store.db.execute("INSERT INTO goals VALUES (?, ?, '대표님 정지')", (GOAL, NOW))
    await sweep()
    assert store.row(rid)["status"] == "blocked"
    assert store.row(rid)["pending_reply"]
    assert not store.deliveries


async def test_busy_origin_uses_deferred_queue(store, monkeypatch):
    rid = store.add()
    store.db.execute("INSERT INTO chat_turn_executions VALUES (?, ?, 'running', NULL, ?)",
                     (EXEC, ORIGIN, NOW))

    async def enqueue(sid, content):
        assert sid == ORIGIN and content == store.row(rid)["pending_reply"]
        store.defer(rid, "pending")
        return str(uuid.uuid4())

    monkeypatch.setattr(chat_service, "_enqueue_deferred_reaction", enqueue)
    assert (await sweep())["deferred"] == 1
    assert (await sweep())["held"] == 1
    assert not store.deliveries
    assert store.db.execute("SELECT count(*) FROM chat_deferred_reactions").fetchone()[0] == 1


async def test_one_per_origin_and_total_cap(store, monkeypatch):
    monkeypatch.setattr(relay, "_RELAY_QUEUE_BATCH", 2)
    store.add(age=900)
    store.add(age=800)
    store.add(age=700, origin=str(uuid.uuid4()))
    store.add(age=600, origin=str(uuid.uuid4()))
    await sweep()
    assert len(store.deliveries) == 2
    assert len({sid for sid, _ in store.deliveries}) == 2
    await sweep()
    assert len(store.deliveries) == 4


async def test_recent_reply_precedes_large_expired_backlog(store):
    for age in range(22000, 22200):
        store.add(age=age, origin=str(uuid.uuid4()))
    recent = store.add(age=600, origin=str(uuid.uuid4()))
    await sweep()
    assert store.row(recent)["status"] == "answered"


async def test_held_recent_replies_and_expired_cleanup_make_progress(store):
    held = [store.add(age=1000 - i, origin=str(uuid.uuid4())) for i in range(5)]
    for rid in held:
        row = store.row(rid)
        store.db.execute("INSERT INTO chat_deferred_reactions VALUES (?, ?, 'claimed', ?)",
                         (row["origin_session_id"], row["pending_reply"], NOW))
    recent = store.add(age=600, origin=str(uuid.uuid4()))
    expired = [store.add(age=22000 + i, origin=str(uuid.uuid4())) for i in range(5)]
    for _ in range(5):
        store.add(age=300, origin=str(uuid.uuid4()))
        await sweep()
    assert store.row(recent)["status"] == "answered"
    assert all(store.row(rid)["status"] == "pending" for rid in held)
    assert all(store.row(rid)["error"] == "reply_expired_undelivered" for rid in expired)


async def test_single_slot_alternates_between_recent_and_expired(store, monkeypatch):
    monkeypatch.setattr(relay, "_RELAY_QUEUE_BATCH", 1)
    recent = store.add(age=600, origin=str(uuid.uuid4()))
    expired = store.add(age=22000, origin=str(uuid.uuid4()))
    await sweep()
    assert store.row(recent)["status"] == "answered"
    store.add(age=500, origin=str(uuid.uuid4()))
    await sweep()
    assert store.row(expired)["error"] == "reply_expired_undelivered"


async def test_held_recent_does_not_starve_expired_same_origin(store):
    held = store.add(age=600)
    store.defer(held, "claimed")
    expired = store.add(age=22000)
    await sweep()
    assert store.row(expired)["status"] == "pending"
    await sweep()
    assert store.row(expired)["error"] == "reply_expired_undelivered"
    assert store.row(held)["status"] == "pending"


@pytest.mark.parametrize("arrived", [False, True])
async def test_cancelled_stream_is_reconciled(store, monkeypatch, arrived):
    rid = store.add()
    reply = store.row(rid)["pending_reply"]
    entered = asyncio.Event()
    normal = chat_service.send_message_stream

    async def interrupted(session_id, content, **kwargs):
        if arrived:
            store.message(content)
        entered.set()
        await asyncio.Event().wait()
        yield ""

    monkeypatch.setattr(chat_service, "send_message_stream", interrupted)
    task = asyncio.create_task(relay._resume_blocked_reply(rid, ORIGIN, reply, None))
    await asyncio.wait_for(entered.wait(), 2)
    assert (await relay.reconcile_orphan_relays())["held"] == 1
    assert store.row(rid)["status"] == "pending"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.row(rid)["pending_reply"] == reply
    monkeypatch.setattr(chat_service, "send_message_stream", normal)
    await sweep()
    assert store.row(rid)["status"] == "answered"
    assert len(store.deliveries) == int(not arrived)


async def test_two_sweeps_and_remote_lock(store):
    rid = store.add()
    async with store.acquire() as conn:
        assert await conn.fetchval("SELECT pg_try_advisory_lock(hashtextextended($1, 0))",
                                   "session_relay_reply:" + rid)
        assert (await sweep())["held"] == 1
        assert not store.deliveries and store.row(rid)["status"] == "pending"
    await asyncio.gather(relay.reconcile_orphan_relays(), relay.reconcile_orphan_relays())
    await asyncio.gather(*relay._running)
    assert len(store.deliveries) == 1
    assert store.row(rid)["status"] == "answered"


async def test_next_question_and_hop_limit(store, monkeypatch):
    rid = store.add(hop=relay.MAX_HOP - 1)
    await sweep()
    store.db.execute("INSERT INTO chat_messages VALUES (?, ?, 'assistant', NULL, ?, ?, ?)",
                     (str(uuid.uuid4()), TARGET, BODY, NOW, EXEC))
    result = await relay.ask(ORIGIN, TARGET, "다음 지시")
    assert result["sent"] and not result.get("queued")
    assert result["hop"] == relay.MAX_HOP
    await asyncio.gather(*relay._running)
    assert store.row(result["relay_id"])["status"] == "answered"
    assert store.row(rid)["status"] == "answered"
    assert (await relay.ask(ORIGIN, TARGET, "추가 지시"))["error"] == "hop_limit"


async def test_untagged_match_excludes_fixed_text_and_short_answers(store):
    rid = store.add(body="짧은 답")
    store.message(store.row(rid)["pending_reply"].split("(relay_id=")[0])
    assert (await sweep())["held"] == 1
    assert store.row(rid)["status"] == "pending"
    assert not store.deliveries


async def test_exact_marker_wins_over_ambiguous_prefix(store):
    first, second = store.add(), store.add(age=601)
    store.message(store.row(first)["pending_reply"].split("── 이제 할 일")[0])
    store.message(store.row(second)["pending_reply"])
    counts = await sweep()
    assert counts["closed"] == counts["held"] == 1
    assert store.row(first)["status"] == "pending"
    assert store.row(second)["status"] == "answered"
    assert not store.deliveries


async def test_held_row_does_not_starve_next_reply(store, monkeypatch):
    monkeypatch.setattr(relay, "_RELAY_QUEUE_BATCH", 1)
    older = store.add(age=700)
    store.defer(older, "claimed")
    newer = store.add(age=600)
    assert (await sweep())["held"] == 2
    assert not store.deliveries
    assert (await sweep())["delivered"] == 1
    assert store.row(older)["status"] == "pending"
    assert store.row(newer)["status"] == "answered"


async def test_two_slots_recover_same_row_before_first_turn_finishes(store, monkeypatch):
    rid = store.add()
    normal = chat_service.send_message_stream
    release = asyncio.Event()
    entered = asyncio.Event()

    async def stream(**kwargs):
        entered.set()
        await release.wait()
        async for chunk in normal(**kwargs):
            yield chunk

    monkeypatch.setattr(chat_service, "send_message_stream", stream)
    assert (await relay.reconcile_orphan_relays())["delivered"] == 1
    try:
        await asyncio.wait_for(entered.wait(), 2)
        monkeypatch.setattr(relay, "_active_relays", set())
        monkeypatch.setattr(relay, "_recovering_origins", set())
        assert (await relay.reconcile_orphan_relays())["held"] == 1
    finally:
        release.set()
        await asyncio.gather(*relay._running)
    assert store.row(rid)["status"] == "answered"
    assert len(store.deliveries) == 1


async def test_missing_ownership_and_standby_do_not_open_turn(store, monkeypatch):
    rid = store.add()
    monkeypatch.setattr(store, "fetchval", AsyncMock(side_effect=ConnectionError("lock unavailable")))
    assert (await sweep())["held"] == 1
    monkeypatch.setattr(chat_service, "_is_local_active_api_slot", lambda: False)
    assert (await sweep())["delivered"] == 0
    assert not store.deliveries
    assert store.row(rid)["status"] == "pending"


async def test_live_normal_delivery_and_cancel_before_receipt(store, monkeypatch):
    rid = store.add()
    store.db.execute("UPDATE session_relay SET pending_reply=NULL, answer_message_id=NULL")
    store.db.execute("UPDATE chat_messages SET execution_id=? WHERE id=?", (EXEC, ANSWER))
    normal = chat_service.send_message_stream
    entered = asyncio.Event()

    async def stream(session_id, content, **kwargs):
        if session_id == TARGET:
            yield '{"execution_id":"' + EXEC + '"}'
            return
        entered.set()
        await asyncio.Event().wait()
        yield ""

    monkeypatch.setattr(chat_service, "send_message_stream", stream)
    task = asyncio.create_task(relay._run_relay(rid, TARGET, "질문", ORIGIN, "질문"))
    await asyncio.wait_for(entered.wait(), 2)
    assert store.row(rid)["pending_reply"]
    # 다른 슬롯의 프로세스 로컬 집합은 비어 있어도 DB 잠금은 살아 있다.
    monkeypatch.setattr(relay, "_active_relays", set())
    assert (await sweep())["held"] == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.setattr(chat_service, "send_message_stream", normal)
    assert (await sweep())["delivered"] == 1
    assert store.row(rid)["status"] == "answered"
    assert len(store.deliveries) == 1


@pytest.mark.skipif(not os.getenv("SESSION_RELAY_TEST_PG_DSN"),
                    reason="격리된 PostgreSQL 시험 DB의 SESSION_RELAY_TEST_PG_DSN 필요")
async def test_postgresql_two_slot_lock_contention(monkeypatch):
    """두 독립 DB 세션과 같은 후보 스냅샷으로 경쟁한다. 시험 전용 스키마만 사용한다."""
    import asyncpg

    dsn = os.environ["SESSION_RELAY_TEST_PG_DSN"]
    schema = "relay_test_" + uuid.uuid4().hex
    setup = await asyncpg.connect(dsn)
    await setup.execute(f"CREATE SCHEMA {schema}")
    try:
        await setup.execute(f"SET search_path TO {schema}")
        await setup.execute(SCHEMA)
        rid = str(uuid.uuid4())
        reply = relay._format_reply("CTO", "질문", BODY, rid)
        await setup.execute(
            "INSERT INTO session_relay (id, origin_session_id, target_session_id, status, "
            "pending_reply, answer_message_id, created_at) VALUES ($1,$2,$3,'pending',$4,$5,$6)",
            rid, ORIGIN, TARGET, reply, ANSWER, datetime.now(UTC),
        )
        entered = asyncio.Event()
        release = asyncio.Event()
        deliveries = []

        async def stream(session_id, content, **kwargs):
            deliveries.append(content)
            entered.set()
            await release.wait()
            await setup.execute(
                "INSERT INTO chat_messages (id,session_id,role,intent,content,created_at) "
                "VALUES ($1,$2,'user','system_trigger',$3,now())",
                str(uuid.uuid4()), session_id, content,
            )
            yield ""

        monkeypatch.setattr(chat_service, "send_message_stream", stream)
        monkeypatch.setattr(chat_service, "_is_local_active_api_slot", lambda: True)
        monkeypatch.setattr(chat_service, "_resolve_auto_reaction_model_override", AsyncMock(return_value=None))
        async with asyncpg.create_pool(dsn, min_size=1, max_size=3,
                                       server_settings={"search_path": schema}) as pool:
            monkeypatch.setattr(db_pool, "get_pool", lambda: pool)
            monkeypatch.setattr(db_pool, "_db_url", lambda: dsn + ("&" if "?" in dsn else "?")
                                + "search_path=" + schema)
            monkeypatch.setattr(relay, "_active_relays", set())
            first = asyncio.create_task(relay._resume_blocked_reply(rid, ORIGIN, reply, None, recovery=True))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                monkeypatch.setattr(relay, "_active_relays", set())
                assert (await relay.reconcile_orphan_relays())["held"] == 1
            finally:
                release.set()
                await first
            assert await relay._resume_blocked_reply(rid, ORIGIN, reply, None, recovery=True) == "held"
            assert deliveries == [reply]
            assert await setup.fetchval("SELECT status FROM session_relay WHERE id=$1", rid) == "answered"
    finally:
        await setup.execute(f"DROP SCHEMA {schema} CASCADE")
        await setup.close()
