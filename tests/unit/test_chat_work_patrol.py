"""Exercise the mounted work-patrol routes with real RBAC and tenant-scoped SQL."""
from contextlib import asynccontextmanager, closing
import re
import sqlite3
from unittest.mock import AsyncMock
from uuid import UUID

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from app.auth import get_current_tenant_context
from app.core import db_pool, feature_flags
from app.routers import chat

TENANT = UUID(int=1)
OTHER_TENANT = UUID(int=2)
SESSION = UUID(int=3)
OTHER_SESSION = UUID(int=4)
NOW = "2026-12-05T01:00:00Z"
URL = f"/api/v1/chat/sessions/{SESSION}/work-patrol"


class Connection:
    def __init__(self, db):
        self.db = db
        self.db.row_factory = sqlite3.Row
        self.db.create_function("now", 0, lambda: NOW)
        self.db.create_function("regexp", 2, lambda pattern, value: bool(value and re.search(pattern, value)))
        self.db.executescript("""
        CREATE TABLE chat_sessions (tenant_id TEXT, id TEXT PRIMARY KEY);
        CREATE TABLE session_work_patrol_settings (
            tenant_id TEXT, session_id TEXT, enabled BOOLEAN NOT NULL, updated_by TEXT,
            updated_at TEXT NOT NULL DEFAULT (now()), PRIMARY KEY (tenant_id, session_id));
        CREATE TABLE chat_messages (
            tenant_id TEXT, session_id TEXT, created_at TEXT, intent TEXT, role TEXT, content TEXT);
        """)
        self.db.executemany("INSERT INTO chat_sessions VALUES (?, ?)", [
            (str(TENANT), str(SESSION)), (str(OTHER_TENANT), str(OTHER_SESSION)),
        ])

    @asynccontextmanager
    async def acquire(self):
        yield self

    async def get_session_detail(self, session_id, *, tenant_id):
        return self.db.execute(
            "SELECT id FROM chat_sessions WHERE id = ? AND tenant_id = ?", (session_id, tenant_id),
        ).fetchone()

    async def fetchrow(self, sql, *args):
        bindings = {f"p{i}": str(arg) if isinstance(arg, UUID) else arg for i, arg in enumerate(args, 1)}
        sql = re.sub(r"\$(\d+)", r":p\1", sql).replace("content ~", "content REGEXP").strip()
        if sql.startswith("WITH settings AS ("):
            # SQLite supports RETURNING but cannot use an INSERT as a CTE body.
            upsert, history = sql.removeprefix("WITH settings AS (").split("SELECT settings.*,", 1)
            row = self.db.execute(upsert.strip().removesuffix(")"), bindings).fetchone()
            if row is None:
                return None
            latest = self.db.execute(f"SELECT {history.removesuffix('FROM settings')}", bindings).fetchone()
            return dict(row) | dict(latest)
        row = self.db.execute(sql, bindings).fetchone()
        return dict(row) if row is not None else None


@pytest.fixture
async def api(monkeypatch):
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
        conn = Connection(db)
        context = {
            "tenant": {"id": TENANT},
            "user": {"user_id": "agent:patrol", "auth_type": "agent"},
            "membership": {"role": "viewer"},
        }
        global_flag = AsyncMock(return_value=True)
        monkeypatch.setattr(db_pool, "get_pool", lambda: conn)
        monkeypatch.setattr(feature_flags, "get_flag", global_flag)
        monkeypatch.setattr(chat.svc, "get_session_detail", conn.get_session_detail)
        app = FastAPI()
        app.include_router(chat.router, prefix="/api/v1")

        async def tenant_context():
            return context

        app.dependency_overrides[get_current_tenant_context] = tenant_context
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, context, conn, global_flag


async def test_get_default_and_member_put_round_trip(api):
    client, context, _, flag = api
    response = await client.get(URL)
    assert response.status_code == 200
    default = {"enabled": True, "global_enabled": True, "updated_by": None,
               "updated_at": None, "last_patrol_at": None}
    assert response.json() == default
    flag.assert_awaited_once_with("stuck_work_patrol", default=False)
    assert (await client.put(URL, json={"enabled": False})).status_code == 403

    context["membership"]["role"] = "member"
    response = await client.put(URL, json={"enabled": False})
    disabled = {**default, "enabled": False, "updated_by": "agent:patrol", "updated_at": NOW}
    assert response.status_code == 200
    assert response.json() == disabled
    assert (await client.get(URL)).json() == disabled

    flag.return_value = False
    context["user"]["user_id"] = "member:2"
    response = await client.put(URL, json={"enabled": True})
    assert response.status_code == 200
    assert response.json() == {**disabled, "enabled": True, "global_enabled": False, "updated_by": "member:2"}


async def test_other_tenant_session_is_404_for_read_and_write(api):
    client, context, conn, flag = api
    context["membership"]["role"] = "member"
    url = f"/api/v1/chat/sessions/{OTHER_SESSION}/work-patrol"
    assert (await client.get(url)).status_code == 404
    assert (await client.put(url, json={"enabled": False})).status_code == 404
    assert conn.db.execute("SELECT count(*) FROM session_work_patrol_settings").fetchone()[0] == 0
    flag.assert_not_awaited()


async def test_last_patrol_uses_only_delivered_patrol_history_for_session_and_tenant(api):
    client, _, conn, _ = api
    patrol = f"[멈춘 일] 작업\n순찰 키 {'a' * 64}"
    legacy_time = "2026-12-05T00:00:00Z"
    conn.db.execute("INSERT INTO chat_messages VALUES (?, ?, ?, ?, ?, ?)",
                    (str(TENANT), str(SESSION), legacy_time, "stuck_work_patrol", "system", "legacy"))
    assert (await client.get(URL)).json()["last_patrol_at"] == legacy_time
    conn.db.executemany("INSERT INTO chat_messages VALUES (?, ?, ?, ?, ?, ?)", [
        (str(TENANT), str(SESSION), NOW, "system_trigger", "user", f"다른 내부 입력\n\n{patrol}\n\n후속 입력"),
        (str(TENANT), str(SESSION), "2026-12-05T02:00:00Z", "system_trigger", "user", "다른 내부 입력"),
        (str(TENANT), str(SESSION), "2026-12-05T02:10:00Z", "system_trigger", "assistant", patrol),
        (str(OTHER_TENANT), str(SESSION), "2026-12-05T03:00:00Z", "system_trigger", "user", patrol),
        (str(TENANT), str(OTHER_SESSION), "2026-12-05T04:00:00Z", "system_trigger", "user", patrol),
    ])
    assert (await client.get(URL)).json()["last_patrol_at"] == NOW
