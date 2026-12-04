import asyncio
import os
from datetime import datetime, timedelta, timezone
from uuid import UUID

import asyncpg
import httpx
import pytest
from fastapi import FastAPI

from app import auth
from app.api import ops


TENANT = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"
PATH = "/api/v1/ops/session-overview"


def _row(**overrides):
    row = {
        "session_id": "s1", "title": "Work", "role_key": "Lead",
        "last_activity": datetime(2026, 12, 4, 1, tzinfo=timezone.utc), "mission": "mission",
        "in_progress_count": 0, "blocked_count": 0, "in_progress_items": None,
        "blocked_items": None, "running": 0, "awaiting_approval": 0, "error_12h": 0,
        "job_id": None, "job_status": None, "instruction": None, "job_updated_at": None,
    }
    row.update(overrides)
    return row


class FakeConnection:
    def __init__(self, rows=()):
        self.rows = rows
        self.calls = []
        self.closed = False

    async def fetch(self, query, *args):
        self.calls.append((query, args))
        return self.rows

    async def close(self):
        self.closed = True


def _app(monkeypatch, conn, user=None):
    app = FastAPI()
    app.include_router(ops.router, prefix="/api/v1")
    app.dependency_overrides[auth.get_current_user] = lambda: user or {
        "is_internal_admin": True, "tenant_id": TENANT,
    }

    async def get_conn():
        return conn

    monkeypatch.setattr(ops, "_get_conn", get_conn)
    return app


async def _get(app, path=PATH):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(path)


def test_admin_only_and_current_tenant(monkeypatch):
    conn = FakeConnection()
    app = _app(monkeypatch, conn, {"is_internal_admin": False, "tenant_id": TENANT, "tenant_role": "viewer"})
    assert asyncio.run(_get(app)).status_code == 403
    assert not conn.calls
    app.dependency_overrides[auth.get_current_user] = lambda: {"is_internal_admin": True, "tenant_id": OTHER}
    response = asyncio.run(_get(app))
    assert response.status_code == 200
    query, args = conn.calls[0]
    assert args == (OTHER, 24, 50)
    for alias in ("s", "sm", "m", "j"):
        assert f"{alias}.tenant_id = $1::uuid" in query
    assert conn.closed


@pytest.mark.parametrize("query,expected", [
    ("hours=1&limit=1", 200), ("hours=168&limit=100", 200),
    ("hours=0", 422), ("hours=169", 422), ("limit=0", 422), ("limit=101", 422),
])
def test_parameter_boundaries(monkeypatch, query, expected):
    assert asyncio.run(_get(_app(monkeypatch, FakeConnection()), f"{PATH}?{query}")).status_code == expected


def test_query_contract_and_long_title(monkeypatch):
    instruction = "\n".join(f"HEADER_{n}: value" for n in range(16)) + "\nTITLE: Long header title\nmore"
    conn = FakeConnection([_row(job_id="job-1", job_status="error", instruction=instruction,
                                job_updated_at=datetime(2026, 12, 4, tzinfo=timezone.utc), error_12h=1)])
    response = asyncio.run(_get(_app(monkeypatch, conn)))
    item = response.json()["sessions"][0]
    assert item["latest_runner"]["title"] == "Long header title"
    assert item["last_activity"] == "2026-12-04T10:00:00+09:00"
    assert item["latest_runner"]["updated_at"] == "2026-12-04T09:00:00+09:00"
    assert item["runners"]["error_12h"] == 1
    query = conn.calls[0][0]
    assert "s.title <> 'ping'" in query
    assert "j.chat_session_id::text = s.id::text" in query
    assert "m.owner_session_id::text = s.id::text" in query
    assert "j.status = 'error'" in query and "j.updated_at > now() - interval '12 hours'" in query
    assert "j.created_at" not in query
    assert "coalesce(mc.blocked_count, 0) DESC, coalesce(rc.error_12h, 0) DESC" in query
    assert "s.updated_at DESC" in query and "LIMIT $3::int" in query
    assert "position <= 5" in query


@pytest.mark.skipif(not os.getenv("SESSION_OVERVIEW_TEST_DATABASE_URL"), reason="isolated PostgreSQL test URL not configured")
def test_postgres_real_aggregation(monkeypatch):
    """실제 PostgreSQL에서 시간·정렬·테넌트·제목 계약을 함께 확인한다."""
    async def run():
        conn = await asyncpg.connect(os.environ["SESSION_OVERVIEW_TEST_DATABASE_URL"])
        try:
            await conn.execute("""
                CREATE TEMP TABLE chat_sessions (id uuid, tenant_id uuid, title text, role_key text, updated_at timestamptz);
                CREATE TEMP TABLE milestones (id uuid, tenant_id uuid, owner_session_id uuid, title text, status text, sequence_order int);
                CREATE TEMP TABLE pipeline_jobs (job_id text, tenant_id uuid, chat_session_id uuid, status text, instruction text, created_at timestamptz, updated_at timestamptz);
                CREATE TEMP TABLE session_missions (session_id uuid, tenant_id uuid, version int, mission_text text);
            """)
            sessions = [UUID(int=i) for i in range(1, 7)]
            tenant, other = UUID(TENANT), UUID(OTHER)
            now = datetime.now(timezone.utc)
            await conn.executemany("INSERT INTO chat_sessions VALUES ($1,$2,$3,$4,$5)", [
                (sessions[0], tenant, "older error", "Lead", now - timedelta(hours=2)),
                (sessions[1], tenant, "blocked", "Lead", now - timedelta(hours=3)),
                (sessions[2], tenant, "recent", "Lead", now),
                (sessions[3], tenant, "ping", "Lead", now),
                (sessions[4], other, "other tenant", "Lead", now),
                (sessions[5], tenant, "too old", "Lead", now - timedelta(hours=25)),
            ])
            await conn.executemany("INSERT INTO milestones VALUES ($1,$2,$3,$4,$5,$6)", [
                (UUID(int=100+i), tenant, sessions[1], f"block {i}", "blocked", i) for i in range(7)
            ] + [(UUID(int=200), other, sessions[0], "foreign", "blocked", 0)])
            instruction = "\n".join(f"HEADER_{n}: value" for n in range(16)) + "\nTITLE: Full instruction title"
            await conn.executemany("INSERT INTO pipeline_jobs VALUES ($1,$2,$3,$4,$5,$6,$7)", [
                ("old-error", tenant, sessions[0], "error", instruction, now-timedelta(hours=49), now-timedelta(hours=1)),
                ("old-running", tenant, sessions[0], "running", "", now-timedelta(hours=49), now-timedelta(hours=48)),
                ("old-approval", tenant, sessions[0], "awaiting_approval", "", now-timedelta(hours=49), now-timedelta(hours=48)),
                ("stale-error", tenant, sessions[0], "error", "", now-timedelta(hours=50), now-timedelta(hours=13)),
                ("foreign-error", other, sessions[2], "error", "", now, now),
            ])
            await conn.executemany("INSERT INTO session_missions VALUES ($1,$2,$3,$4)", [
                (sessions[0], tenant, 1, "old"), (sessions[0], tenant, 2, "x" * 220),
            ])
            class BorrowedConnection:
                async def fetch(self, *args):
                    return await conn.fetch(*args)
                async def close(self):
                    pass
            app = _app(monkeypatch, BorrowedConnection())
            response = await _get(app)
            assert response.status_code == 200, response.text
            items = response.json()["sessions"]
            assert [item["title"] for item in items] == ["blocked", "older error", "recent"]
            assert items[0]["milestones_blocked"]["count"] == 7
            assert len(items[0]["milestones_blocked"]["items"]) == 5
            assert items[1]["runners"] == {"running": 1, "awaiting_approval": 1, "error_12h": 1}
            assert items[1]["latest_runner"]["title"] == "Full instruction title"
            assert items[1]["mission"] == "x" * 200
            assert len((await _get(app, PATH + "?limit=1")).json()["sessions"]) == 1
        finally:
            await conn.close()
    asyncio.run(run())
