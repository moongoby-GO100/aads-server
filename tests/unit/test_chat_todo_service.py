from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core import feature_flags
from app.models.chat import ChatTodoItemOut
from app.services import chat_todo_service as svc


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@pytest.mark.asyncio
@pytest.mark.parametrize(('source', 'status', 'expected'), [
    ('assistant_tool', 'completed', 'in_progress'),
    ('assistant_tool', 'failed', 'in_progress'),
    ('assistant_tool', 'skipped', 'in_progress'),
    ('chat_ui', 'completed', 'completed'),
])
async def test_assistant_cannot_finalize_approved_card_todo(source, status, expected):
    from unittest.mock import AsyncMock

    current = {'id': uuid.uuid4(), 'source': 'approved_card', 'status': 'in_progress',
               'title': '승인 카드', 'metadata': {'reason': '러너 제출'}}
    conn = AsyncMock()
    conn.fetchrow.side_effect = [current, {**current, 'status': expected}]
    updated = await svc.update_todo_item(todo_id=str(current['id']), status=status, source=source, conn=conn)
    assert updated['status'] == expected
    assert conn.fetchrow.await_count == (1 if source == 'assistant_tool' else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize('status,phase,expected', [
    ('running', 'push_only_by_directive', True),
    ('done', 'done', True),
    ('done', 'cancelled', False),
    ('review_failed', 'review_failed', False),
])
async def test_approved_card_commit_evidence_uses_tenant_scope_and_runner_state(status, phase, expected):
    session_id = uuid.uuid4()
    decided_at = _utcnow()
    conn = AsyncMock()
    conn.fetch.return_value = [{'job_id': 'runner-abc123ef', 'status': status, 'phase': phase,
                                'commit_hash': 'ABC1234' + '0' * 33}]

    result = await svc._approved_card_completion_evidence(conn, session_id, 'ABC1234', decided_at.isoformat())

    sql, *args = conn.fetch.await_args.args
    assert 's.tenant_id = j.tenant_id' in sql and 's.id = $1' in sql
    assert 'j.created_at > $4' in sql
    assert args == [session_id, [], ['abc1234%'], decided_at]
    assert result == ({'kind': 'commit_sha', 'value': 'abc1234', 'job_id': 'runner-abc123ef'} if expected else None)


@pytest.mark.asyncio
@pytest.mark.parametrize('decided_at', [None, '잘못된 시각', '2026-12-06T00:00:00'])
async def test_approved_card_completion_evidence_requires_approval_timestamp(decided_at):
    conn = AsyncMock()

    assert await svc._approved_card_completion_evidence(conn, uuid.uuid4(), 'runner-abc123ef', decided_at) is None
    conn.fetch.assert_not_awaited()


class _TodoConn:
    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    async def execute(self, query: str, *args):
        normalized = " ".join(query.split())
        if normalized.startswith("DELETE FROM chat_todo_items"):
            session_id, target_id, source = args
            target_key = str(target_id)
            self.items = {
                key: value
                for key, value in self.items.items()
                if not (
                    str(value["session_id"]) == str(session_id)
                    and value["source"] == source
                    and (
                        str(value.get("execution_id")) == target_key
                        or str(value.get("message_id")) == target_key
                    )
                )
            }
            return "DELETE"
        raise AssertionError(f"unexpected execute query: {normalized}")

    async def fetchrow(self, query: str, *args):
        normalized = " ".join(query.split())
        if normalized.startswith("INSERT INTO chat_todo_items"):
            (
                session_id,
                message_id,
                execution_id,
                title,
                status,
                sort_order,
                source,
                metadata_json,
            ) = args
            todo_id = uuid.uuid4()
            now = _utcnow()
            row = {
                "id": todo_id,
                "session_id": session_id,
                "message_id": message_id,
                "execution_id": execution_id,
                "title": title,
                "status": status,
                "sort_order": sort_order,
                "source": source,
                "metadata": json.loads(metadata_json),
                "created_at": now,
                "updated_at": now,
                "completed_at": None,
            }
            self.items[str(todo_id)] = row
            return row
        if normalized == "SELECT * FROM chat_todo_items WHERE id = $1":
            return self.items.get(str(args[0]))
        if normalized == "SELECT * FROM chat_todo_items WHERE id = $1 AND session_id = $2":
            row = self.items.get(str(args[0]))
            if row and str(row["session_id"]) == str(args[1]):
                return row
            return None
        if normalized.startswith("UPDATE chat_todo_items SET title = $2"):
            todo_id, title, status, metadata_json, completed_at = args
            row = self.items[str(todo_id)]
            row.update({
                "title": title,
                "status": status,
                "metadata": json.loads(metadata_json),
                "updated_at": _utcnow(),
                "completed_at": completed_at,
            })
            return row
        if normalized.startswith("UPDATE chat_todo_items SET status = $2, metadata = $3::jsonb"):
            todo_id, status, metadata_json, updated_at, old_metadata_json = args
            row = self.items[str(todo_id)]
            if (row["status"] != svc.TODO_STATUS_PENDING or row["updated_at"] != updated_at
                    or row["metadata"] != json.loads(old_metadata_json)):
                return None
            row.update(status=status, metadata=json.loads(metadata_json), completed_at=None)
            if status == svc.TODO_STATUS_IN_PROGRESS:
                row["updated_at"] = _utcnow()
            return row
        if normalized.startswith("DELETE FROM chat_todo_items WHERE id = $1 AND session_id = $2"):
            todo_id, session_id = args
            row = self.items.get(str(todo_id))
            if row and str(row["session_id"]) == str(session_id):
                return self.items.pop(str(todo_id))
            return None
        raise AssertionError(f"unexpected fetchrow query: {normalized}")

    async def fetch(self, query: str, *args):
        normalized = " ".join(query.split())
        if normalized.startswith("DELETE FROM chat_todo_items WHERE session_id = $1"):
            session_id, statuses = args
            deleted = []
            for key, row in list(self.items.items()):
                if str(row["session_id"]) == str(session_id) and row["status"] in set(statuses):
                    deleted.append({"id": row["id"]})
                    self.items.pop(key)
            return deleted
        if normalized.startswith("UPDATE chat_todo_items SET status = $3") and "make_interval" in normalized:
            session_id, from_status, to_status, stale_minutes = args
            cutoff = _utcnow() - timedelta(minutes=int(stale_minutes))
            rows = []
            for row in self.items.values():
                if (
                    str(row["session_id"]) == str(session_id)
                    and row["status"] == from_status
                    and row["updated_at"] < cutoff
                ):
                    row["status"] = to_status
                    row["metadata"] = {
                        **row.get("metadata", {}),
                        "stale_reset_reason": "in_progress_timeout",
                    }
                    row["updated_at"] = _utcnow()
                    row["completed_at"] = None
                    rows.append(dict(row))
            return rows
        if normalized.startswith("UPDATE chat_todo_items SET status = $3"):
            session_id, from_status, to_status = args
            rows = []
            for row in self.items.values():
                if str(row["session_id"]) == str(session_id) and row["status"] == from_status:
                    row["status"] = to_status
                    row["metadata"] = {
                        **row.get("metadata", {}),
                        "retried_from": from_status,
                    }
                    row["updated_at"] = _utcnow()
                    row["completed_at"] = None
                    rows.append(dict(row))
            return rows
        if "FROM chat_todo_items" not in normalized:
            raise AssertionError(f"unexpected fetch query: {normalized}")

        session_id = str(args[0])
        execution_id = None
        message_id = None
        statuses = None
        arg_index = 1
        if "execution_id = $2" in normalized:
            execution_id = str(args[arg_index])
            arg_index += 1
        if f"message_id = ${arg_index + 1}" in normalized or "message_id = $3" in normalized:
            message_id = str(args[arg_index])
            arg_index += 1
        if "status = ANY" in normalized:
            statuses = set(args[arg_index])
            arg_index += 1
        max_items = None
        offset = 0
        if " OFFSET $" in normalized:
            offset = int(args[-1])
            max_items = int(args[-2])
        elif " LIMIT $" in normalized:
            max_items = int(args[-1])

        rows = []
        for row in self.items.values():
            if str(row["session_id"]) != session_id:
                continue
            if execution_id and str(row.get("execution_id")) != execution_id:
                continue
            if message_id and str(row.get("message_id")) != message_id:
                continue
            if statuses and row["status"] not in statuses:
                continue
            rows.append(dict(row))

        rows.sort(key=lambda item: (0 if item["status"] in svc.TODO_ACTIVE_STATUSES else 1, item["sort_order"]))
        if max_items is not None:
            rows = rows[offset:offset + max_items]
        return rows


@pytest.mark.asyncio
async def test_todo_service_crud_state_transition_and_session_isolation():
    conn = _TodoConn()
    session_a = str(uuid.uuid4())
    session_b = str(uuid.uuid4())
    execution_a = str(uuid.uuid4())
    execution_b = str(uuid.uuid4())

    created_a = await svc.create_todo_items(
        session_id=session_a,
        message_id=str(uuid.uuid4()),
        execution_id=execution_a,
        titles=["migration 추가", "chat_service 통합"],
        source="user_turn",
        metadata={"requires_tool": True},
        conn=conn,
    )
    created_b = await svc.create_todo_items(
        session_id=session_b,
        message_id=str(uuid.uuid4()),
        execution_id=execution_b,
        titles=["session B 점검"],
        source="user_turn",
        metadata={"requires_tool": True},
        conn=conn,
    )

    open_a = await svc.list_todo_items(session_id=session_a, include_completed=False, conn=conn)
    assert [item["status"] for item in open_a] == [svc.TODO_STATUS_IN_PROGRESS, svc.TODO_STATUS_PENDING]
    assert [item["title"] for item in open_a] == ["migration 추가", "chat_service 통합"]

    completed = await svc.mark_complete(
        str(created_a[0]["id"]),
        metadata={"phase": "save"},
        conn=conn,
    )
    failed = await svc.mark_failed(
        str(created_a[1]["id"]),
        reason="completion_gate_missing",
        conn=conn,
    )

    listed_a = await svc.list_todo_items(session_id=session_a, conn=conn)
    listed_b = await svc.list_todo_items(session_id=session_b, conn=conn)

    assert completed["status"] == svc.TODO_STATUS_COMPLETED
    assert completed["completed_at"] is not None
    assert completed["metadata"]["audit"][-1]["action"] == "update"
    assert failed["status"] == svc.TODO_STATUS_FAILED
    assert failed["metadata"]["failure_reason"] == "completion_gate_missing"
    assert len(listed_a) == 2
    assert len(listed_b) == 1
    assert listed_b[0]["title"] == "session B 점검"
    assert listed_b[0]["id"] == created_b[0]["id"]


@pytest.mark.asyncio
async def test_todo_rows_decode_jsonb_metadata_strings_for_api_response():
    conn = _TodoConn()
    session_id = str(uuid.uuid4())
    created = await svc.create_todo_items(
        session_id=session_id,
        message_id=str(uuid.uuid4()),
        execution_id=str(uuid.uuid4()),
        titles=["API response validation"],
        source="user_turn",
        metadata={"created_from": "test"},
        conn=conn,
    )
    conn.items[str(created[0]["id"])]["metadata"] = json.dumps({"created_from": "asyncpg"}, ensure_ascii=False)

    listed = await svc.list_todo_items(session_id=session_id, conn=conn)

    assert listed[0]["metadata"] == {"created_from": "asyncpg"}
    ChatTodoItemOut.model_validate(listed[0])


@pytest.mark.asyncio
async def test_list_todo_items_orders_terminal_items_by_recency_before_pagination():
    session_id = str(uuid.uuid4())
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE chat_todo_items (id TEXT, session_id TEXT, title TEXT, status TEXT, "
        "sort_order INTEGER, created_at TEXT, updated_at TEXT, completed_at TEXT, metadata TEXT)"
    )
    rows = [
        ("1", "old completed", "completed", 0, "2026-10-01", "2026-12-05", "2026-10-01"),
        ("2", "active second", "pending", 2, "2026-09-01", "2026-09-01", None),
        ("3", "new completed", "completed", 5, "2026-09-01", "2026-09-01", "2026-12-04"),
        ("4", "middle completed", "completed", 1, "2026-09-01", "2026-09-01", "2026-11-15"),
        ("5", "active first", "in_progress", 1, "2026-09-02", "2026-09-02", None),
        ("6", "failed without completion", "failed", 9, "2026-09-01", "2026-11-20", None),
        ("7", "skipped without timestamps", "skipped", 8, "2026-11-01", None, None),
    ]
    db.executemany(
        "INSERT INTO chat_todo_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(id_, session_id, title, status, order, created, updated, completed, "{}")
         for id_, title, status, order, created, updated, completed in rows],
    )

    class SqliteConn:
        async def fetch(self, query, *args):
            return db.execute(query, tuple(str(arg) if isinstance(arg, uuid.UUID) else arg for arg in args)).fetchall()

    conn = SqliteConn()
    try:
        first = await svc.list_todo_items(session_id=session_id, max_items=4, conn=conn)
        second = await svc.list_todo_items(session_id=session_id, max_items=4, offset=4, conn=conn)
    finally:
        db.close()

    assert [item["title"] for item in first + second] == [
        "active first", "active second", "new completed", "failed without completion",
        "middle completed", "skipped without timestamps", "old completed",
    ]


@pytest.mark.asyncio
async def test_list_todo_items_caps_response_size():
    conn = _TodoConn()
    session_id = str(uuid.uuid4())
    await svc.create_todo_items(
        session_id=session_id,
        message_id=str(uuid.uuid4()),
        execution_id=str(uuid.uuid4()),
        titles=["첫 항목", "둘째 항목", "셋째 항목"],
        source="user_turn",
        conn=conn,
    )

    listed = await svc.list_todo_items(session_id=session_id, max_items=2, conn=conn)

    assert [item["title"] for item in listed] == ["첫 항목", "둘째 항목"]


@pytest.mark.asyncio
async def test_list_todo_items_offset_pages_cover_all_rows_without_overlap():
    conn = _TodoConn()
    session_id = str(uuid.uuid4())
    titles = [f"항목 {n}" for n in range(5)]
    await svc.create_todo_items(
        session_id=session_id,
        message_id=str(uuid.uuid4()),
        execution_id=str(uuid.uuid4()),
        titles=titles,
        source="user_turn",
        conn=conn,
    )

    first = await svc.list_todo_items(session_id=session_id, max_items=2, conn=conn)
    second = await svc.list_todo_items(session_id=session_id, max_items=2, offset=2, conn=conn)
    third = await svc.list_todo_items(session_id=session_id, max_items=2, offset=4, conn=conn)

    assert [item["title"] for item in first + second + third] == titles
    assert await svc.list_todo_items(session_id=session_id, max_items=2, offset=10, conn=conn) == []


@pytest.mark.asyncio
async def test_cleanup_stale_in_progress_resets_and_promotes_next_item():
    conn = _TodoConn()
    session_id = str(uuid.uuid4())
    created = await svc.create_todo_items(
        session_id=session_id,
        message_id=str(uuid.uuid4()),
        execution_id=str(uuid.uuid4()),
        titles=["오래된 진행 항목", "다음 항목"],
        source="user_turn",
        conn=conn,
    )
    conn.items[str(created[0]["id"])]["updated_at"] = _utcnow() - timedelta(minutes=180)

    cleaned = await svc.cleanup_stale_in_progress_todos(
        session_id=session_id,
        stale_after_minutes=120,
        conn=conn,
    )

    listed = await svc.list_todo_items(session_id=session_id, include_completed=False, conn=conn)
    assert len(cleaned) >= 2
    assert listed[0]["title"] == "오래된 진행 항목"
    assert listed[0]["status"] == svc.TODO_STATUS_PENDING
    assert listed[0]["metadata"]["stale_reset_reason"] == "in_progress_timeout"
    assert listed[1]["title"] == "다음 항목"
    assert listed[1]["status"] == svc.TODO_STATUS_IN_PROGRESS
    assert listed[1]["metadata"]["stale_cleanup_promoted"] is True


@pytest.mark.asyncio
async def test_fourth_stale_promotion_blocks_and_leaves_todo_pending(monkeypatch):
    conn = _TodoConn()
    session_id = str(uuid.uuid4())
    monkeypatch.setenv('MEMORY_RESPONSIBILITY_LEDGER', '0')
    created = await svc.create_todo_items(session_id=session_id, titles=['반복 항목', '다음 항목'], conn=conn)
    repeated, following = (conn.items[str(item['id'])] for item in created)
    await svc.mark_complete(str(following['id']), conn=conn)

    for count in range(1, 4):
        repeated['updated_at'] = _utcnow() - timedelta(hours=3)
        await svc.cleanup_stale_in_progress_todos(session_id=session_id, conn=conn)
        assert repeated['status'] == 'pending'
        await svc.cleanup_stale_in_progress_todos(session_id=session_id, conn=conn)
        assert repeated['status'] == 'in_progress'
        assert repeated['metadata']['stale_promote_count'] == count

    repeated['updated_at'] = _utcnow() - timedelta(hours=3)
    await svc.cleanup_stale_in_progress_todos(session_id=session_id, conn=conn)
    await svc.update_todo_item(todo_id=str(following['id']), status='pending', conn=conn)
    await svc.cleanup_stale_in_progress_todos(session_id=session_id, conn=conn)
    assert repeated['status'] == 'pending'
    assert repeated['metadata']['stale_promote_count'] == 3
    assert repeated['metadata']['stale_promote_blocked'] is True
    assert following['status'] == 'in_progress'

    await svc.mark_complete(str(following['id']), conn=conn)
    assert await svc.cleanup_stale_in_progress_todos(session_id=session_id, conn=conn) == []
    assert repeated['status'] == 'pending'
    await svc.update_todo_item(todo_id=str(repeated['id']), status='in_progress', conn=conn)
    assert repeated['status'] == 'in_progress'


class _AgingPool:
    def __init__(self, flag):
        self.flag = flag
        self.now = _utcnow()
        self.items = {}
        self.candidate_queries = 0
        self.in_transaction = False

    def add(self, source='assistant_tool', hours=25, status='pending', title='하위 작업', **metadata):
        todo_id = uuid.uuid4()
        row = dict(id=todo_id, title=title, source=source, status=status, metadata=metadata,
                   updated_at=self.now - timedelta(hours=hours), completed_at=None)
        self.items[todo_id] = row
        return row

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        self.in_transaction = True
        try:
            yield
        finally:
            self.in_transaction = False

    async def fetchval(self, sql, flag_key):
        assert 'FROM feature_flags' in sql and flag_key == 'todo_aging'
        return self.flag

    async def fetch(self, sql, *args):
        if sql.startswith('SELECT DISTINCT session_id'):
            return []
        assert self.in_transaction
        assert "source = 'assistant_tool' AND status = 'pending'" in sql
        assert "updated_at < NOW() - interval '24 hours'" in sql
        assert 'ALL($1::text[])' in sql and 'title !~ $2' in sql
        assert args == (['P0', 'P1', 'P2', 'P3'], svc._PRIORITY_TAG.pattern)
        assert 'LIMIT 500 FOR UPDATE SKIP LOCKED' in sql
        self.candidate_queries += 1
        rows = [row for row in self.items.values() if row['source'] == 'assistant_tool'
                and row['status'] == 'pending' and row['updated_at'] < self.now - timedelta(hours=24)
                and svc.todo_priority(row['title'], row['metadata']) is None]
        return sorted(rows, key=lambda row: (row['updated_at'], row['id']))[:500]

    async def executemany(self, sql, updates):
        assert self.in_transaction
        assert "status='skipped', completed_at=NOW()" in sql
        for todo_id, metadata in updates:
            self.items[todo_id].update(status='skipped', completed_at=self.now, updated_at=self.now,
                                       metadata=json.loads(metadata))

    async def execute(self, sql, *args):
        assert 'WITH stale AS' in sql
        return 'UPDATE 0'


@pytest.mark.parametrize('flag,env,enabled', [(True, '0', True), (False, '1', False),
                                             (None, None, True), (None, '0', False)])
@pytest.mark.asyncio
async def test_scheduled_aging_respects_flag_idle_time_priority_and_source(monkeypatch, flag, env, enabled):
    pool = _AgingPool(flag)
    monkeypatch.setattr(svc, 'get_pool', lambda: pool)
    monkeypatch.setattr(feature_flags, 'get_pool', lambda: pool)
    monkeypatch.setattr(feature_flags, '_FLAG_CACHE', {})
    if env is None:
        monkeypatch.delenv('TODO_AGING_ENABLED', raising=False)
    else:
        monkeypatch.setenv('TODO_AGING_ENABLED', env)
    aged = pool.add()
    protected = [pool.add(source=source) for source in (
        'runner_job', 'approved_card', 'policy_broadcast', 'expired_approval', 'user_turn')]
    protected += [pool.add(hours=24), pool.add(title='[P0/M] 긴급'), pool.add(priority=' p1 '),
                  pool.add(priority='P2'), pool.add(title='[P3] 사후 검토')]
    completed = pool.add(status='completed')

    assert await svc.cleanup_stale_in_progress_todos_all_sessions() == int(enabled)

    assert pool.candidate_queries == int(enabled)
    assert all(row['status'] == 'pending' for row in protected)
    assert completed['status'] == 'completed'
    if enabled:
        assert aged['status'] == 'skipped' and aged['completed_at'] == pool.now
        assert aged['metadata']['reason'] == '24시간 진행 없음 — 자동 정리(aging)'
        assert aged['metadata']['audit'][-1]['source'] == 'todo_aging'
    else:
        assert aged['status'] == 'pending'


class _ExpiryDb:
    """7일 만료 SQL 의 조건을 SQL 문장에서 읽어 그대로 적용하는 가짜 DB.

    SQL 에 없는 조건은 적용하지 않으므로, 조건이 빠진 옛 SQL 이면 시험이 실패한다.
    """

    def __init__(self):
        self.now = _utcnow()
        self.rows = []
        self.runner_jobs = {}
        self.fetch_sqls = []

    def add(self, *, session_id, created_days=8, updated_days=8, updated_hours=None, status='pending',
            source='user_turn', **metadata):
        updated = (timedelta(hours=updated_hours) if updated_hours is not None
                   else timedelta(days=updated_days))
        row = dict(id=uuid.uuid4(), session_id=session_id, status=status, source=source,
                   metadata=metadata, created_at=self.now - timedelta(days=created_days),
                   updated_at=self.now - updated, completed_at=None)
        self.rows.append(row)
        return row

    async def fetch(self, sql, *args):
        if sql.startswith('SELECT DISTINCT session_id'):
            return [dict(session_id=sid) for sid in {r['session_id'] for r in self.rows
                                                      if r['status'] in ('pending', 'in_progress')}]
        if 'make_interval' in sql:
            return []
        if 'SELECT *' in sql and 'FROM chat_todo_items' in sql:
            return []
        assert "status = 'skipped'" in sql.replace("status='skipped'", "status = 'skipped'")
        self.fetch_sqls.append(sql)
        session_ids, active_statuses, reason, reset_reason, at = args
        sids = {str(x) for x in session_ids}
        cutoff = self.now - timedelta(days=7)
        out = []
        for row in self.rows:
            if str(row['session_id']) not in sids or row['status'] not in ('pending', 'in_progress'):
                continue
            if "created_at < NOW()-interval '7 days'" in sql and not row['created_at'] < cutoff:
                continue
            if "updated_at < NOW()-interval '7 days'" in sql and not row['updated_at'] < cutoff:
                continue
            if "source = 'runner_job'" in sql and row['source'] == 'runner_job':
                job = self.runner_jobs.get(row['metadata'].get('runner_job_id'))
                if job in active_statuses:
                    continue
            meta = dict(row['metadata'])
            before = meta.get('reason')
            meta.update(stale_reset_reason=reset_reason, reason=reason)
            if before:
                meta['reason_before_expiry'] = before
            audit = list(meta.get('audit') or [])[-19:]
            audit.append(dict(action='status_change', source='todo_expiry', at=at,
                              **{'from': row['status'], 'to': 'skipped', 'reason': reason}))
            meta['audit'] = audit
            row.update(status='skipped', metadata=meta, completed_at=self.now, updated_at=self.now)
            out.append(dict(row))
        return out

    async def execute(self, sql, *args):
        return 'UPDATE 0'

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchval(self, sql, flag_key):
        return False  # todo_aging 꺼짐


@pytest.fixture
def expiry_env(monkeypatch):
    db = _ExpiryDb()
    flag_on = {'value': True}

    async def fake_flag(flag_key, session_id):
        assert flag_key == 'memory_responsibility_ledger'
        return flag_on['value']

    monkeypatch.setattr(svc, 'get_pool', lambda: db)
    monkeypatch.setattr(feature_flags, 'get_pool', lambda: db)
    monkeypatch.setattr(feature_flags, '_FLAG_CACHE', {})
    monkeypatch.setenv('TODO_AGING_ENABLED', '0')
    import app.services.session_mission as session_mission
    monkeypatch.setattr(session_mission, 'is_mission_flag_on', fake_flag)
    return db, flag_on


async def _run_both(db, session_id):
    """같은 초기 상태로 세션 단위·전체 단위 함수를 각각 돌려 결과를 돌려준다."""
    snapshot = [dict(r, metadata=dict(r['metadata'])) for r in db.rows]
    per_session = await svc.cleanup_stale_in_progress_todos(session_id=str(session_id), conn=db)
    per_session_status = {r['id']: r['status'] for r in db.rows}
    db.rows[:] = snapshot
    all_count = await svc.cleanup_stale_in_progress_todos_all_sessions()
    all_status = {r['id']: r['status'] for r in db.rows}
    return per_session, per_session_status, all_count, all_status


@pytest.mark.asyncio
async def test_expiry_keeps_old_todo_updated_recently(expiry_env):
    db, _ = expiry_env
    sid = uuid.uuid4()
    row = db.add(session_id=sid, created_days=8, updated_hours=1, reason='외부 회신 대기')

    per_session, per_status, all_count, all_status = await _run_both(db, sid)

    assert per_session == [] and per_status[row['id']] == 'pending'
    assert all_count == 0 and all_status[row['id']] == 'pending'
    assert row['metadata'] == {'reason': '외부 회신 대기'}


@pytest.mark.asyncio
async def test_expiry_closes_untouched_todo_with_reason_and_audit(expiry_env):
    db, _ = expiry_env
    sid = uuid.uuid4()
    old_audit = [dict(action='update', source='x', at=str(i)) for i in range(25)]
    row = db.add(session_id=sid, status='in_progress', reason='외부 회신 대기', audit=old_audit)
    blank = db.add(session_id=sid, reason='')

    closed = await svc.cleanup_stale_in_progress_todos(session_id=str(sid), conn=db)

    assert {c['id'] for c in closed} == {row['id'], blank['id']}
    meta = row['metadata']
    assert row['status'] == 'skipped' and row['completed_at'] is not None
    assert meta['reason'] == '7일간 갱신 없음 — 자동 정리'
    assert meta['reason_before_expiry'] == '외부 회신 대기'
    assert meta['stale_reset_reason'] == '기한 경과 자동 정리'
    assert len(meta['audit']) == 20 and meta['audit'][-1] == dict(
        action='status_change', source='todo_expiry', at=meta['audit'][-1]['at'],
        **{'from': 'in_progress', 'to': 'skipped', 'reason': '7일간 갱신 없음 — 자동 정리'})
    assert 'reason_before_expiry' not in blank['metadata']


@pytest.mark.parametrize('runner_status,expired', [
    ('approved', False), ('queued', False), ('running', False), ('awaiting_approval', False),
    ('done', True), ('failed', True), (None, True)])
@pytest.mark.asyncio
async def test_expiry_keeps_runner_job_todo_while_job_is_not_terminal(expiry_env, runner_status, expired):
    db, _ = expiry_env
    sid = uuid.uuid4()
    row = db.add(session_id=sid, source='runner_job', runner_job_id='runner-abc')
    if runner_status:
        db.runner_jobs['runner-abc'] = runner_status

    per_session, per_status, all_count, all_status = await _run_both(db, sid)

    assert (per_status[row['id']] == 'skipped') is expired
    assert (all_status[row['id']] == 'skipped') is expired
    assert len(per_session) == int(expired) and all_count == int(expired)


@pytest.mark.asyncio
async def test_expiry_does_nothing_when_flag_off(expiry_env):
    db, flag_on = expiry_env
    flag_on['value'] = False
    sid = uuid.uuid4()
    row = db.add(session_id=sid)

    per_session, per_status, all_count, all_status = await _run_both(db, sid)

    assert per_session == [] and all_count == 0
    assert per_status[row['id']] == all_status[row['id']] == 'pending'
    assert db.fetch_sqls == []


@pytest.mark.asyncio
async def test_session_and_all_sessions_functions_share_one_expiry_statement(expiry_env):
    db, _ = expiry_env
    sid = uuid.uuid4()
    db.add(session_id=sid)

    await svc.cleanup_stale_in_progress_todos(session_id=str(sid), conn=db)
    db.add(session_id=sid)
    await svc.cleanup_stale_in_progress_todos_all_sessions()

    assert len(db.fetch_sqls) == 2 and db.fetch_sqls[0] == db.fetch_sqls[1] == svc._EXPIRE_STALE_TODOS_SQL
    sql = svc._EXPIRE_STALE_TODOS_SQL
    assert "t.created_at < NOW()-interval '7 days'" in sql
    assert "t.updated_at < NOW()-interval '7 days'" in sql
    assert "pipeline_jobs" in sql and "t.metadata->>'runner_job_id'" in sql


@pytest.mark.asyncio
async def test_scheduled_aging_caps_each_cycle_at_500(monkeypatch):
    pool = _AgingPool(True)
    monkeypatch.setattr(svc, 'get_pool', lambda: pool)
    monkeypatch.setattr(feature_flags, 'get_pool', lambda: pool)
    monkeypatch.setattr(feature_flags, '_FLAG_CACHE', {})
    for _ in range(501):
        pool.add()

    assert await svc.cleanup_stale_in_progress_todos_all_sessions() == 500
    assert sum(row['status'] == 'pending' for row in pool.items.values()) == 1
    assert await svc.cleanup_stale_in_progress_todos_all_sessions() == 1


@pytest.mark.asyncio
async def test_user_actions_update_delete_clear_and_retry_by_session_scope():
    conn = _TodoConn()
    session_a = str(uuid.uuid4())
    session_b = str(uuid.uuid4())
    created_a = await svc.create_todo_items(
        session_id=session_a,
        message_id=str(uuid.uuid4()),
        execution_id=str(uuid.uuid4()),
        titles=["대기 항목", "실패 항목", "완료 항목"],
        source="user_turn",
        conn=conn,
    )
    await svc.create_todo_items(
        session_id=session_b,
        message_id=str(uuid.uuid4()),
        execution_id=str(uuid.uuid4()),
        titles=["다른 세션 항목"],
        source="user_turn",
        conn=conn,
    )
    await svc.mark_failed(str(created_a[1]["id"]), conn=conn)
    await svc.mark_complete(str(created_a[2]["id"]), conn=conn)

    skipped = await svc.update_session_todo_item(
        session_id=session_a,
        todo_id=str(created_a[0]["id"]),
        status=svc.TODO_STATUS_SKIPPED,
        metadata={"reason": "manual_hide"},
        conn=conn,
    )
    assert skipped["status"] == svc.TODO_STATUS_SKIPPED
    assert skipped["metadata"]["reason"] == "manual_hide"

    cross_session = await svc.update_session_todo_item(
        session_id=session_b,
        todo_id=str(created_a[0]["id"]),
        status=svc.TODO_STATUS_PENDING,
        conn=conn,
    )
    assert cross_session is None

    retried = await svc.retry_failed_session_todos(session_id=session_a, conn=conn)
    assert retried == 1
    listed = await svc.list_todo_items(session_id=session_a, conn=conn)
    assert any(
        item["title"] == "실패 항목"
        and item["status"] in {svc.TODO_STATUS_PENDING, svc.TODO_STATUS_IN_PROGRESS}
        for item in listed
    )

    deleted = await svc.delete_session_todo_item(
        session_id=session_a,
        todo_id=str(created_a[2]["id"]),
        conn=conn,
    )
    assert deleted["title"] == "완료 항목"

    cleared = await svc.clear_session_todos(
        session_id=session_a,
        statuses=[svc.TODO_STATUS_SKIPPED],
        conn=conn,
    )
    assert cleared == 1
    remaining_a = await svc.list_todo_items(session_id=session_a, conn=conn)
    remaining_b = await svc.list_todo_items(session_id=session_b, conn=conn)
    assert {item["title"] for item in remaining_a} == {"실패 항목"}
    assert {item["title"] for item in remaining_b} == {"다른 세션 항목"}


def test_completion_gate_detects_missing_items():
    todo_items = [
        {
            "id": uuid.uuid4(),
            "title": "migration 추가",
            "metadata": {"match_terms": ["migration", "추가"]},
        },
        {
            "id": uuid.uuid4(),
            "title": "chat_service 통합",
            "metadata": {"match_terms": ["chat_service", "통합"]},
        },
    ]

    result = svc.evaluate_todo_completion(
        todo_items,
        response_text="migration 추가 완료했습니다.",
        tools_called=[{"type": "tool_use", "tool_name": "run_remote_command"}],
    )

    assert len(result["completed_ids"]) == 1
    assert result["missing_titles"] == ["chat_service 통합"]
    assert result["all_completed"] is False


def test_todo_prompt_exposes_ids_and_tool_write_rule():
    todo_id = uuid.uuid4()

    prompt = svc.build_todo_prompt_block([
        {
            "id": todo_id,
            "title": "실제 작업 리스트 제목 관리",
            "status": svc.TODO_STATUS_IN_PROGRESS,
        }
    ])

    assert "todo_write 도구로 TODO 상태를 명시적으로 갱신" in prompt
    assert f"todo_id={todo_id}" in prompt
    assert "[in_progress] 실제 작업 리스트 제목 관리" in prompt


def test_simple_request_does_not_create_todos():
    assert not svc.should_create_todos("안녕", intent="greeting", use_tools=False)
    assert not svc.should_create_todos("AADS가 뭐야?", intent="casual", use_tools=False)
    assert not svc.should_create_todos("todo리스트 구현되었어?", intent="code_modify", use_tools=True)
    assert svc.extract_todo_titles("안녕", intent="greeting", use_tools=False) == []


def test_extract_todo_titles_uses_pm_style_action_titles():
    titles = svc.extract_todo_titles(
        "다음단계로 PM식 작성으로 개선 진행하고 보고해",
        intent="code_modify",
        use_tools=True,
    )

    assert titles == ["PM식 TODO 작성 기준 개선 및 결과 보고"]
    assert all(not title.endswith(("해줘", "보고해", "진행해")) for title in titles)


def test_extract_todo_titles_splits_pm_actions_and_completion_intent():
    titles = svc.extract_todo_titles(
        "1. 브레인스토밍 페이지 확인해 2. 버블 내용 저장 오류 수정하고 검증해",
        intent="code_modify",
        use_tools=True,
    )

    assert titles == [
        "브레인스토밍 페이지 확인",
        "버블 내용 저장 오류 수정 및 검증",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("진행률 보고", "진행률 보고"),
        ("진행상황 보고서 정리", "진행상황 보고서 정리"),
        ("진행중 러너 확인", "진행중 러너 확인"),
        ("PRD 작성 진행해줘", "PRD 작성"),
        ("작업 진행하고 보고", "작업 보고"),
        ("진행해", ""),
    ],
)
def test_remove_action_phrases_preserves_progress_words_and_removes_requests(text, expected):
    assert svc._remove_action_phrases(text, []) == expected


def test_chat_todo_migration_contains_required_schema():
    content = Path("migrations/083_chat_todo_items.sql").read_text(encoding="utf-8")

    assert "CREATE TABLE IF NOT EXISTS chat_todo_items" in content
    assert "execution_id UUID" in content
    assert "status IN ('pending', 'in_progress', 'completed', 'failed', 'skipped')" in content
    assert "idx_chat_todo_items_session_status_sort" in content
