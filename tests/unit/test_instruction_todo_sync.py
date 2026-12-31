"""저장된 지시와 회신의 TODO 동기화 회귀 시험."""
import asyncio
import json
import re
import sqlite3
from collections import Counter
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from asyncpg import QueryCanceledError

from app.services import chat_todo_service as todos
from app.services import instruction_todo_sync as sync
from app.services import session_relay, stuck_work_patrol, todo_nudge

NOW = datetime.now(UTC)
ORIGIN, TARGET, OTHER, FOREIGN, NOTIFIER = (str(uuid4()) for _ in range(5))
RELAY_FLAG = "relay_followup_todos"


class Connection:
    """각 실행에 별도 연결을 주고 PostgreSQL 잠금과 문법만 대체한다."""

    def __init__(self, store, db):
        self.store = store
        self.db = db
        self.owns_lock = False
        self.depth = 0
        self.statement_timeout = None

    @asynccontextmanager
    async def transaction(self):
        self.depth += 1
        name = f"tx{self.depth}"
        self.db.execute(f"SAVEPOINT {name}")
        try:
            yield
        except Exception:
            self.db.execute(f"ROLLBACK TO {name}")
            raise
        finally:
            self.db.execute(f"RELEASE {name}")
            self.depth -= 1
            if not self.depth:
                self.statement_timeout = None
                if self.owns_lock:
                    self.store.locked = False
                    self.owns_lock = False

    async def fetchval(self, sql):
        assert sql == "SELECT pg_try_advisory_xact_lock(hashtext('instruction_todo_sync'))"
        assert self.depth == 1
        if self.store.locked:
            return False
        self.store.locked = self.owns_lock = True
        await asyncio.sleep(0)  # 두 번째 연결이 같은 주기에 진입한다.
        return True

    def query(self, sql, args):
        self.store.calls[sql] += 1
        sql = re.sub(r"::(?:text(?:\[\])?|varchar|jsonb|timestamptz|int)", "", sql)
        sql = re.sub(r"= ANY\((\$\d+)\)", r"IN (SELECT value FROM json_each(\1))", sql)
        sql = sql.replace(" FOR UPDATE", "").replace("interval '120 minutes'", "7200")
        sql = sql.replace("t.title ~", "t.title REGEXP").replace("btrim(", "trim(")
        sql = re.sub(r"substring\(t.title FROM '[^']+'\)", "NULL", sql)
        params = {}
        for number, value in enumerate(args, 1):
            if isinstance(value, datetime):
                value = value.timestamp()
            elif isinstance(value, list):
                value = json.dumps(value)
            elif value is not None:
                value = str(value)
            params[str(number)] = value
        return self.db.execute(sql, params)

    async def fetch(self, sql, *args):
        return self.query(sql, args).fetchall()

    async def fetchrow(self, sql, *args):
        return self.query(sql, args).fetchone()

    async def execute(self, sql, *args):
        if sql == "SET LOCAL statement_timeout = '3s'":
            assert self.depth == 1
            self.statement_timeout = "3s"
            return
        self.query(sql, args)


class Store:
    def __init__(self):
        self.uri = f"file:{uuid4()}?mode=memory&cache=shared"
        self.db = sqlite3.connect(self.uri, uri=True, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.locked = False
        self.calls = Counter()
        self.db.executescript("""
            CREATE TABLE system_memory (category, key, value, updated_at, UNIQUE(category, key));
            CREATE TABLE feature_flags (flag_key PRIMARY KEY, enabled, scope CHECK(length(scope) <= 20));
            CREATE TABLE chat_workspaces (id, tenant_id, project_key);
            CREATE TABLE chat_sessions (id PRIMARY KEY, tenant_id, title, role_key, workspace_id);
            CREATE TABLE chat_messages (id PRIMARY KEY, session_id, tenant_id, role, intent,
                                        deleted_at, content, idempotency_key, created_at);
            CREATE TABLE chat_interrupt_states (message_id PRIMARY KEY, session_id, received_at,
                                                state, followup_status, idempotency_key);
            CREATE TABLE session_relay (id PRIMARY KEY, origin_session_id, target_session_id,
                                        created_at, hop, question, status, error, pending_reply, answer_message_id);
            CREATE TABLE chat_todo_items (id INTEGER PRIMARY KEY, session_id, title, status, source,
                                         metadata, completed_at, created_at DEFAULT 0, updated_at DEFAULT 0);
            CREATE TABLE chat_turn_executions (session_id, status);
            CREATE TABLE goals (id, paused_at);
            CREATE TABLE goal_task_links (goal_id, task_type, task_id);
            INSERT INTO chat_workspaces VALUES ('w', 'a', 'AADS');
        """)
        self.db.executemany("INSERT INTO chat_sessions VALUES (?, ?, ?, ?, 'w')", [
            (ORIGIN, "a", "대표", None), (TARGET, "a", "데이터 담당", "Data"),
            (OTHER, "a", "다른 세션", None), (FOREIGN, "b", "외부", None),
            (NOTIFIER, "a", "알림", "SystemNotifier"),
        ])

    @asynccontextmanager
    async def acquire(self):
        with closing(sqlite3.connect(self.uri, uri=True, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.create_function("now", 0, lambda: NOW.timestamp())
            db.create_function("regexp", 2, lambda pattern, text: bool(re.search(pattern, text)))
            yield Connection(self, db)

    def flag(self, name, enabled=True, scope="global"):
        self.db.execute("INSERT OR REPLACE INTO feature_flags VALUES (?, ?, ?)", (name, enabled, scope))

    def instruction(self, content="[추가 지시] 검토해", *, session=ORIGIN, age=0, role="user",
                    intent="queued_interrupt", state="QUEUED", key=None, message_key=None,
                    deleted=None, tenant="a", message_session=None):
        mid = str(uuid4())
        at = (NOW - timedelta(hours=age)).timestamp()
        self.db.execute("INSERT INTO chat_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (mid, message_session or session, tenant, role, intent, deleted, content, message_key, at))
        if state:
            self.db.execute("INSERT INTO chat_interrupt_states VALUES (?, ?, ?, ?, NULL, ?)",
                            (mid, session, at, state, key))
        return mid

    def relay(self, *, origin=ORIGIN, target=TARGET, hop=1, age=0, question="점검해", status="queued"):
        rid = str(uuid4())
        at = (NOW - timedelta(hours=age)).timestamp()
        self.db.execute("INSERT INTO session_relay VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)",
                        (rid, origin, target, at, hop, question, status))
        return rid

    def items(self):
        return [dict(row, metadata=json.loads(row["metadata"]))
                for row in self.db.execute("SELECT * FROM chat_todo_items ORDER BY id")]

    @property
    def updates(self):
        return sum(n for sql, n in self.calls.items() if sql.startswith("UPDATE chat_todo_items"))


@pytest.fixture
def store(monkeypatch):
    monkeypatch.delenv("AADS_INSTRUCTION_TODO_LOOKBACK_HOURS", raising=False)
    db = Store()
    db.flag("instruction_todos")
    monkeypatch.setattr(sync, "get_pool", lambda: db)
    yield db
    db.db.close()


@pytest.mark.asyncio
async def test_repeat_and_two_slots_create_one_item(store):
    mid = store.instruction("[추가 지시 · 12:26 KST]  재검토\n후 보고")
    results = await asyncio.gather(sync.sync_instruction_todos(), sync.sync_instruction_todos())
    assert sum(result.get("skipped") == "lock_busy" for result in results) == 1
    for _ in range(3):
        await sync.sync_instruction_todos()
    item, = store.items()
    assert item["session_id"] == ORIGIN
    assert item["source"] == "ceo_instruction"
    assert item["metadata"] == {"kind": "ceo_instruction", "instruction_message_id": mid, "auto_title": "[대기] 재검토 후 보고"}
    assert item["status"] == "pending" and item["title"] == "[대기] 재검토 후 보고"
    assert store.updates == 0
    assert store.calls[sync._INSTRUCTIONS] == 4
    assert store.calls[sync._FLAG_SQL] == 5
    assert store.calls[sync._RELAYS] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["ceo_instruction", "relay_followup"])
@pytest.mark.parametrize("offset", [0, 36, 65])
async def test_auto_titles_redact_tokens_before_truncation(store, source, offset):
    token = "sk-ant-" + "Q7w9" * 10
    body = "x" * offset + token + " 끝"
    if source == "ceo_instruction":
        store.instruction(f"[추가 지시] {body}")
    else:
        store.flag(RELAY_FLAG)
        store.relay(question=body)

    await sync.sync_instruction_todos()

    item, = store.items()
    assert token[7:] not in item["title"]
    assert token[7:] not in item["metadata"]["auto_title"]
    assert item["title"] == item["metadata"]["auto_title"]


@pytest.mark.asyncio
async def test_redaction_failure_uses_fixed_title_and_preserves_title_metadata(store, monkeypatch):
    store.instruction("[추가 지시] sk-ant-" + "R4m2" * 10)

    def fail(_text):
        raise RuntimeError("redactor unavailable")

    monkeypatch.setattr(sync, "redact_text", fail)
    await sync.sync_instruction_todos()

    item, = store.items()
    assert item["title"] == "[비밀값 가림 실패]"
    assert item["metadata"]["auto_title"] == item["title"]


@pytest.mark.asyncio
async def test_title_without_secret_keeps_existing_format(store):
    store.instruction("[추가 지시] 재검토 후 보고")
    await sync.sync_instruction_todos()
    item, = store.items()
    assert item["title"] == "[대기] 재검토 후 보고"
    assert item["metadata"]["auto_title"] == item["title"]


@pytest.mark.asyncio
async def test_distinct_messages_with_identical_text_and_quoted_relay_tag(store):
    text = f"[추가 지시] (relay_id={uuid4()}) 기록을 확인해"
    ids = {store.instruction(text), store.instruction(text), store.instruction(text, session=OTHER)}
    await sync.sync_instruction_todos()
    assert {t["metadata"]["instruction_message_id"] for t in store.items()} == ids
    assert store.calls[sync._INSTRUCTIONS] == 1
    store.db.execute("UPDATE chat_todo_items SET status='in_progress', updated_at=42")
    await sync.sync_instruction_todos()
    assert store.updates == 0
    assert all(t["updated_at"] == 42 for t in store.items())


def test_new_instruction_cutoff_precedes_anti_join():
    new, opened = " ".join(sync._INSTRUCTIONS.split()).split(" UNION ALL ")
    assert "WHERE i.received_at >= $1 AND NOT EXISTS (" in new
    assert not re.search(r"\bOR\b", new, re.IGNORECASE)
    assert "received_at" not in opened


@pytest.mark.asyncio
async def test_instruction_candidates_and_open_items_are_disjoint(store):
    old_open = store.instruction()
    recent_open = store.instruction()
    recent_closed = store.instruction()
    await sync.sync_instruction_todos()
    store.db.execute("UPDATE chat_interrupt_states SET state='DONE'")
    store.db.execute("UPDATE chat_interrupt_states SET received_at=0 WHERE message_id=?", (old_open,))
    store.db.executemany(
        "UPDATE chat_todo_items SET status=? WHERE metadata->>'instruction_message_id'=?",
        [("in_progress", old_open), ("completed", recent_closed)],
    )
    store.db.execute(
        "INSERT INTO chat_todo_items(session_id, title, status, source, metadata) VALUES (?, ?, ?, ?, ?)",
        (ORIGIN, "잘못된 키", "pending", "ceo_instruction", '{"instruction_message_id":"not-a-uuid"}'),
    )
    old_missing = store.instruction(age=3)
    recent_new = store.instruction()

    async with store.acquire() as conn:
        rows = await conn.fetch(sync._INSTRUCTIONS, NOW - timedelta(hours=2), None)
    assert Counter(row["id"] for row in rows) == Counter([old_open, recent_open, recent_new])
    assert await sync.sync_instruction_todos() == {"saved": 3, "errors": 0}
    saved = store.items()
    assert len(saved) == 5
    items = {item["metadata"]["instruction_message_id"]: item for item in saved}
    assert old_missing not in items
    assert items[old_open]["title"] == items[recent_open]["title"] == "[답변함·완료 확인 필요] 검토해"
    assert items[recent_new]["title"] == "[대기] 검토해"
    assert items[recent_closed]["status"] == "completed" and items[recent_closed]["title"] == "[대기] 검토해"
    assert items["not-a-uuid"]["title"] == "잘못된 키"


@pytest.mark.asyncio
@pytest.mark.parametrize("has_todo", [False, True])
async def test_instruction_filters_apply_to_both_branches(store, has_todo):
    excluded = [
        store.instruction(role="assistant"),
        store.instruction(deleted=NOW.timestamp()),
        store.instruction(intent="interruption_notice"),
        store.instruction(key="relay:state"),
        store.instruction(message_key="relay:message"),
        store.instruction(tenant="b"),
        store.instruction(message_session=OTHER),
    ]
    if has_todo:
        store.db.executemany(
            "INSERT INTO chat_todo_items(session_id, status, source, metadata) "
            "VALUES (?, 'pending', 'ceo_instruction', ?)",
            [(ORIGIN, json.dumps({"instruction_message_id": mid})) for mid in excluded],
        )
    async with store.acquire() as conn:
        assert await conn.fetch(sync._INSTRUCTIONS, NOW - timedelta(hours=2), None) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state,followup,label", [
    ("DONE", None, "답변함·완료 확인 필요"),
    ("WORKING", "FAILED", "미반영·확인 필요"),
    ("EXPIRED", None, "미반영·확인 필요"),
])
async def test_instruction_transition_after_lookback(store, state, followup, label):
    store.instruction()
    await sync.sync_instruction_todos()
    store.db.execute("UPDATE chat_interrupt_states SET received_at=0, state=?, followup_status=?", (state, followup))
    await sync.sync_instruction_todos()
    await sync.sync_instruction_todos()
    item, = store.items()
    assert item["title"] == f"[{label}] 검토해"
    assert item["status"] == "pending" and item["completed_at"] is None
    assert store.updates == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["intent='interrupt_cancelled'", "state='CANCELLED'"])
async def test_instruction_cancel_only_closes_existing(store, change):
    store.instruction()
    await sync.sync_instruction_todos()
    store.instruction()
    table = "chat_messages" if change.startswith("intent") else "chat_interrupt_states"
    store.db.execute(f"UPDATE {table} SET {change}")
    await sync.sync_instruction_todos()
    await sync.sync_instruction_todos()
    item, = store.items()
    assert item["status"] == "skipped" and item["completed_at"]
    assert "취소" in item["metadata"]["reason"]
    assert store.updates == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "skipped", "failed"])
async def test_terminal_items_are_untouched(store, status):
    store.flag(RELAY_FLAG)
    store.instruction()
    store.relay()
    await sync.sync_instruction_todos()
    store.db.execute("UPDATE chat_todo_items SET status=?, title='수동 종료', updated_at=42", (status,))
    before = store.items()
    assert len(before) == 2
    store.db.execute("UPDATE chat_interrupt_states SET state='CANCELLED'")
    store.db.execute("UPDATE session_relay SET status='answered'")
    await sync.sync_instruction_todos()
    assert store.items() == before
    assert store.updates == 0


@pytest.mark.asyncio
async def test_manual_close_between_scan_and_save_is_preserved(store, monkeypatch):
    store.instruction()
    await sync.sync_instruction_todos()
    store.db.execute("UPDATE chat_interrupt_states SET state='DONE'")
    save = sync._save

    async def close_first(conn, **kwargs):
        conn.db.execute("UPDATE chat_todo_items SET status='completed', title='직접 확인', updated_at=42")
        await save(conn, **kwargs)

    monkeypatch.setattr(sync, "_save", close_first)
    await sync.sync_instruction_todos()
    item, = store.items()
    assert (item["status"], item["title"], item["updated_at"]) == ("completed", "직접 확인", 42)
    assert store.updates == 0


@pytest.mark.asyncio
async def test_relay_lifecycle_in_origin(store):
    store.flag(RELAY_FLAG)
    rid = store.relay()
    for status, reply, answer, error, label in [
        ("queued", None, None, None, "회신 대기"),
        ("pending", None, None, None, "회신 대기"),
        ("blocked", None, None, "goal_paused", "회신 대기"),
        ("blocked", "답변", None, "goal_paused", "회신 도착·확인 필요"),
        ("pending", None, str(uuid4()), None, "회신 도착·확인 필요"),
        ("answered", None, None, None, "회신 도착·확인 필요"),
        ("failed", None, str(uuid4()), "reply_expired_undelivered", "답 완성·미도착, 기록 확인 필요"),
        ("failed", None, str(uuid4()), "other", "전달 실패·재지시 판단"),
        ("failed", None, None, "cancelled_by_origin: 중단", "발신 세션에서 지시 취소"),
    ]:
        store.db.execute("UPDATE session_relay SET status=?, pending_reply=?, answer_message_id=?, error=?",
                         (status, reply, answer, error))
        await sync.sync_instruction_todos()
        item, = store.items()
        assert item["session_id"] == ORIGIN and item["source"] == "relay_followup"
        assert item["metadata"]["kind"] == "relay_followup" and item["metadata"]["relay_id"] == rid
        assert item["title"] == f"[{label}] 데이터 담당 · 점검해"
        assert item["status"] == ("skipped" if label.endswith("취소") else "pending")
        store.db.execute("UPDATE session_relay SET created_at=0")
    assert store.updates == 4


@pytest.mark.asyncio
async def test_only_human_instructions_and_same_tenant_relay(store):
    store.flag(RELAY_FLAG)
    rid = store.relay()
    store.relay(hop=0)
    store.relay(origin=NOTIFIER)
    store.relay(target=FOREIGN)
    store.instruction(state=None, intent=None)
    store.instruction(role="assistant")
    store.instruction(role="system")
    store.instruction(intent="system_trigger")
    store.instruction(intent="auto_reaction")
    store.instruction(deleted=NOW.timestamp())
    store.instruction(tenant="b")
    store.instruction(message_session=OTHER)
    store.instruction(key=f"relay:{rid}")
    store.instruction(message_key=f"relay:{rid}")
    store.instruction(f"[추가 지시] 회신\n\n(relay_id={rid})  ")
    store.instruction("[추가 지시] " + session_relay._build_question("대표", "", ORIGIN, "", "질문", ""))
    store.instruction(session_relay._format_reply("담당", "질문", "회신", ""))
    store.instruction("[추가 지시] [알림:info] 확인")
    store.instruction("[시스템] 후속 처리")
    await sync.sync_instruction_todos()
    item, = store.items()
    assert item["metadata"]["relay_id"] == rid


@pytest.mark.asyncio
async def test_lookback_and_environment_override(store, monkeypatch):
    store.flag(RELAY_FLAG)
    store.instruction(age=2.1)
    store.relay(age=2.1)
    await sync.sync_instruction_todos()
    assert store.items() == []
    monkeypatch.setenv("AADS_INSTRUCTION_TODO_LOOKBACK_HOURS", "3")
    await sync.sync_instruction_todos()
    assert len(store.items()) == 2


@pytest.mark.asyncio
async def test_clear_session_todos_does_not_recreate_recent_item(store):
    mid = store.instruction()
    await sync.sync_instruction_todos()
    store.db.execute("UPDATE chat_todo_items SET status='completed'")
    async with store.acquire() as conn:
        assert await todos.clear_session_todos(session_id=ORIGIN, conn=conn) == 1
    assert not store.items()
    await sync.sync_instruction_todos()
    assert not store.items()


@pytest.mark.asyncio
async def test_flags_and_origin_scope(store):
    store.instruction()
    for session in (ORIGIN, OTHER, TARGET):
        store.relay(origin=session, target=OTHER if session == TARGET else TARGET)
    store.flag("instruction_todos", False)
    await sync.sync_instruction_todos()
    assert store.items() == []
    store.flag(RELAY_FLAG, scope="unknown")
    await sync.sync_instruction_todos()
    assert store.items() == []
    store.flag(RELAY_FLAG, scope=f"session:{ORIGIN[:8]}")
    await sync.sync_instruction_todos()
    assert {t["session_id"] for t in store.items()} == {ORIGIN}
    store.flag(RELAY_FLAG, False)
    store.flag("instruction_todos")
    store.db.execute("UPDATE session_relay SET status='answered'")
    await sync.sync_instruction_todos()
    assert [t["source"] for t in store.items()].count("ceo_instruction") == 1
    assert store.updates == 0
    assert store.calls[sync._RELAYS] == 1


@pytest.mark.asyncio
async def test_flag_lookup_error_skips_both(store):
    store.instruction()
    store.relay()
    store.db.execute("DROP TABLE feature_flags")
    assert await sync.sync_instruction_todos() == {"skipped": "flag_lookup_failed"}
    assert store.items() == []
    assert store.calls[sync._INSTRUCTIONS] == store.calls[sync._RELAYS] == 0


@pytest.mark.asyncio
async def test_insert_error_rolls_back_only_one_row(store, caplog):
    store.flag(RELAY_FLAG)
    bad = store.instruction("비공개 지시")
    good = store.instruction(session=OTHER)
    store.relay()
    store.db.executescript("""
        CREATE TRIGGER fail_one AFTER INSERT ON chat_todo_items WHEN NEW.title LIKE '%비공개%'
        BEGIN SELECT RAISE(FAIL, '비공개 지시'); END;
    """)
    result = await sync.sync_instruction_todos()
    assert result == {"saved": 2, "errors": 1}
    assert "비공개" not in caplog.text and bad[:8] in caplog.text and bad not in caplog.text
    assert {t["source"] for t in store.items()} == {"ceo_instruction", "relay_followup"}
    assert store.items()[0]["metadata"]["instruction_message_id"] == good
    store.db.execute("DROP TRIGGER fail_one")
    await sync.sync_instruction_todos()
    assert len(store.items()) == 3


@pytest.mark.asyncio
async def test_source_failure_does_not_block_other_source(store):
    store.flag(RELAY_FLAG)
    store.relay()
    store.db.execute("DROP TABLE chat_interrupt_states")
    assert await sync.sync_instruction_todos() == {"saved": 1, "errors": 1}
    item, = store.items()
    assert item["source"] == "relay_followup"


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_sql,expected_source", [
    (sync._INSTRUCTIONS, "relay_followup"),
    (sync._RELAYS, "ceo_instruction"),
], ids=["instruction", "relay"])
async def test_statement_timeout_is_local_and_skips_only_one_source(store, monkeypatch, failed_sql, expected_source):
    store.flag(RELAY_FLAG)
    store.instruction()
    store.relay()
    fetch = Connection.fetch
    queries = []

    async def fetch_with_timeout(conn, sql, *args):
        if sql in (sync._INSTRUCTIONS, sync._RELAYS):
            queries.append((conn, sql, conn.depth, conn.statement_timeout))
            if sql == failed_sql:
                raise QueryCanceledError("statement timeout")
        return await fetch(conn, sql, *args)

    monkeypatch.setattr(Connection, "fetch", fetch_with_timeout)
    assert await sync.sync_instruction_todos() == {"saved": 1, "errors": 1}
    item, = store.items()
    assert item["source"] == expected_source
    conn = queries[0][0]
    assert queries == [(conn, sync._INSTRUCTIONS, 2, "3s"), (conn, sync._RELAYS, 2, "3s")]
    assert conn.depth == 0 and conn.statement_timeout is None


@pytest.mark.asyncio
async def test_nudge_and_patrol_sql_excludes_both_sources(store, monkeypatch):
    store.flag(RELAY_FLAG)
    store.instruction("[추가 지시] [P0/S] 검토\n[P1] 보고" + "가" * 100)
    store.relay(question="[P0/S] 확인\n[P1/XL] " + "나" * 100)
    await sync.sync_instruction_todos()
    assert len(store.items()) == 2
    for item in store.items():
        assert "priority" not in item["metadata"]
        assert todos.todo_priority(item["title"], item["metadata"]) is None
        assert len(item["title"]) == 80 and "\n" not in item["title"]
        assert "추가 지시" not in item["title"] and "(P0/S)" in item["title"]
        assert not stuck_work_patrol._matches({**item, "kind": "todo", "nudge_last_at": None}, NOW)

    # 일반 P0를 함께 넣어 두 조회가 실제로 후보를 찾을 수 있는 상태인지 확인한다.
    store.db.execute("UPDATE chat_messages SET created_at=0")
    store.db.execute("INSERT INTO chat_todo_items(session_id, title, status, source, metadata) "
                     "VALUES (?, '일반 업무', 'pending', 'user_turn', '{\"priority\":\"P0\"}')", (ORIGIN,))
    monkeypatch.setenv("TODO_NUDGE_IDLE_MIN", "120")
    async with store.acquire() as conn:
        nudges = await todo_nudge.fetch_candidates(conn, now=NOW, sessions=None)
        patrol = await conn.fetch(stuck_work_patrol._TODOS, NOW)
    assert [t["title"] for t in nudges] == ["일반 업무"]
    assert [t["title"] for t in patrol] == ["일반 업무"]


def test_active_scheduler_registration():
    main = (Path(__file__).resolve().parents[2] / "app/main.py").read_text()
    job = "scheduler.add_job(sync_instruction_todos"
    assert main.count(job) == 1
    assert main.index("scheduler.add_job = _add_active_only_job") < main.index('id="expired_approval_todos"')
    assert main.index('id="expired_approval_todos"') < main.index(job)
    registration = main[main.index(job):].split(")", 1)[0]
    assert '"interval", seconds=60' in registration
    assert "max_instances=1, coalesce=True" in registration


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["ceo_instruction", "relay_followup"])
@pytest.mark.parametrize("reply", ["기능 구현 완료 커밋 abc1234", "구현 중 오류로 실패했습니다", "이어서 진행해"])
async def test_resume_excludes_tracking_todos(monkeypatch, source, reply):
    from app.services import chat_service

    session = uuid4()
    item = {"id": str(uuid4()), "title": "기능 구현", "source": source, "metadata": {}}
    result = todos.evaluate_todo_completion([item], response_text=reply)
    assert result["completed_ids"] == []
    assert result["missing_items"] == []
    assert result["missing_titles"] == []
    assert result["all_completed"]

    monkeypatch.setattr(todos, "list_todo_items", AsyncMock(return_value=[item]))
    for name in ("mark_complete", "mark_failed", "update_todo_item"):
        monkeypatch.setattr(todos, name, AsyncMock())
    token = chat_service._current_todo_context.set({"session_id": str(session), "resume_session_scope": True})
    try:
        content, evaluation = await chat_service._apply_todo_completion_gate(session_id=session, content=reply)
        assert content == reply
        assert evaluation["all_completed"]
        todos.mark_complete.assert_not_awaited()
        todos.mark_failed.assert_not_awaited()
        todos.update_todo_item.assert_not_awaited()
    finally:
        chat_service._current_todo_context.reset(token)
