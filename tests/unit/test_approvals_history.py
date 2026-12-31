"""승인 결정 내역의 HTTP 권한과 조회 조건을 운영 DB 없이 검사한다."""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from app import auth
from app.api import project_docs
from app.core import db_pool

PATH = "/api/v1/approvals/history"
TENANT = str(UUID(int=1))
OTHER = str(UUID(int=2))
SESSION = "abcdef01-2345-6789-abcd-ef0123456789"
DECIDED = "2026-12-31T12:00:00+09:00"


class HistoryPool:
    """PostgreSQL 전용 연산자만 치환하고 실제 조회문의 필터·조인·정렬·한도를 실행한다."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.create_function("regexp", 2, lambda pattern, value: bool(re.search(pattern, value, re.IGNORECASE)))
        self.db.create_function("as_uuid", 1, lambda value: str(UUID(value)))
        self.db.executescript("""
            CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, tenant_id TEXT, title TEXT);
            CREATE TABLE agent_permission_requests (
                id TEXT PRIMARY KEY, tenant_id TEXT, requested_by TEXT, action_type TEXT,
                gate_source TEXT, risk_level TEXT, tier TEXT, decision TEXT, decided_at TEXT,
                decided_by TEXT, action_summary TEXT, approval_scope TEXT, reason TEXT
            );
        """)
        self.calls = []

    def card(self, number, **overrides):
        values = {
            "id": str(UUID(int=number)), "tenant_id": TENANT, "requested_by": SESSION,
            "action_type": "next_step", "gate_source": "next_step", "risk_level": "high",
            "tier": "approve", "decision": "approved", "decided_at": DECIDED,
            "decided_by": "human-user", "action_summary": "curl -H 'Authorization: Bearer secret'",
            "approval_scope": '{"token":"private"}', "reason": "private",
        }
        values.update(overrides)
        self.db.execute("INSERT INTO agent_permission_requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        tuple(values.values()))

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        sql = sql.replace("r.requested_by::uuid", "as_uuid(r.requested_by)")
        sql = sql.replace("::uuid", "").replace("::text", "").replace("btrim(", "trim(")
        sql = sql.replace("!~*", "NOT REGEXP").replace(" ~ ", " REGEXP ").replace("ILIKE", "LIKE")
        rows = self.db.execute(sql, {str(i): value for i, value in enumerate(args, 1)})
        return [dict(row, decided_at=datetime.fromisoformat(row["decided_at"])) for row in rows]


@pytest.fixture
def pool(monkeypatch):
    db = HistoryPool()
    monkeypatch.setattr(db_pool, "get_pool", lambda: db)
    yield db
    db.db.close()


@pytest.fixture
async def client(pool):
    app = FastAPI()
    app.include_router(project_docs.router, prefix="/api/v1")
    user = {
        "user_id": "human-user", "auth_type": "human_session",
        "current_tenant": {"id": TENANT},
        "current_membership": {"role": "admin", "status": "active", "tenant_id": TENANT},
    }

    async def current_user():
        return user

    app.dependency_overrides[auth.get_current_user] = current_user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        yield http, user


async def test_로그인_필수(pool):
    app = FastAPI()
    app.include_router(project_docs.router, prefix="/api/v1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        assert (await http.get(PATH)).status_code == 401
    assert not pool.calls


@pytest.mark.parametrize(("role", "status", "auth_type", "user_id"), [
    ("viewer", "active", "human_session", "human-user"),
    ("member", "active", "human_session", "human-user"),
    ("admin", "inactive", "human_session", "human-user"),
    ("owner", "active", "service", "system:service-api"),
    ("owner", "active", "human_session", "agent:session"),
])
async def test_권한이_없으면_조회_전_거부(client, pool, role, status, auth_type, user_id):
    http, user = client
    user["current_membership"].update(role=role, status=status)
    user.update(auth_type=auth_type, user_id=user_id)
    assert (await http.get(PATH)).status_code == 403
    assert not pool.calls


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 101}, {"session_id": "x" * 65}])
async def test_잘못된_조회_한도와_세션_길이(client, pool, params):
    http, _ = client
    assert (await http.get(PATH, params=params)).status_code == 422
    assert not pool.calls


async def test_기본_한도와_최대_한도(client, pool):
    http, user = client
    user["current_membership"]["role"] = "owner"
    for number in range(1, 101):
        pool.card(number)
    page = (await http.get(PATH)).json()
    assert len(page["items"]) == 50 and page["has_more"] is True
    assert pool.calls[-1][1] == (TENANT, "", 51)
    page = (await http.get(PATH, params={"limit": 100})).json()
    assert len(page["items"]) == 100 and page["has_more"] is False
    assert pool.calls[-1][1] == (TENANT, "", 101)


async def test_수동_결정만_최근순으로_반환하고_민감한_원문을_제외한다(client, pool):
    http, _ = client
    pool.db.execute("INSERT INTO chat_sessions VALUES (?,?,?)", (SESSION, TENANT, "담당 대화"))
    pool.card(1, decision="rejected")
    pool.card(2, requested_by=SESSION.upper())
    pool.card(3, decided_at="2026-12-30T12:00:00+09:00")
    excluded = [
        {"tenant_id": OTHER}, {"tier": "notify"}, {"decision": "pending"},
        {"decision": "notified"}, {"decision": "acknowledged"}, {"decision": "expired"},
        {"decided_at": None}, {"decided_by": None}, {"decided_by": " "},
        {"decided_by": "policy:1"}, {"decided_by": "manager:2"}, {"decided_by": "system:auto"},
        {"decided_by": "auto:3"}, {"decided_by": TENANT}, {"action_type": "vault_credential_input"},
        {"decided_by": "agent:4"}, {"decided_by": "system@aads.internal"},
    ]
    for number, overrides in enumerate(excluded, 4):
        pool.card(number, **overrides)
    response = await http.get(PATH, params={"limit": 2, "tenant_id": OTHER})
    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {"id": str(UUID(int=number)), "requested_by": requester, "session_title": "담당 대화",
             "tool": "next_step", "summary": "다음 작업 제안", "risk": "high",
             "decision": decision, "decided_at": DECIDED}
            for number, requester, decision in [(2, SESSION.upper(), "approved"), (1, SESSION, "rejected")]
        ],
        "has_more": True,
    }
    sql, args = pool.calls[-1]
    assert args == (TENANT, "", 3)
    for field in ("action_summary", "approval_scope", "reason", "expires_at"):
        assert field not in sql
    order = "ORDER BY r.decided_at DESC, r.id DESC"
    assert sql.index(order) < sql.index("LIMIT $3") < sql.index("LEFT JOIN chat_sessions") < sql.rindex(order)
    assert [row["id"] for row in (await http.get(PATH)).json()["items"]] == [
        str(UUID(int=n)) for n in (2, 1, 3)
    ]


async def test_명령_원문_대신_안전한_기본_요약과_결정만_표시한다(client, pool):
    http, _ = client
    pool.card(1, gate_source="live_trading", action_type="run_command")
    pool.card(2, gate_source="vault_credential_input", action_type="vault_credential_input", decision="rejected")
    response = await http.get(PATH)
    assert response.status_code == 200
    assert [(r["decision"], r["summary"]) for r in response.json()["items"]] == [
        ("rejected", "보안 입력 요청"), ("approved", "도구 실행 요청")
    ]
    for value in ("curl", "secret", "private", "approval_scope", "execution"):
        assert value not in response.text


async def test_다른_테넌트의_제목과_빈_제목_및_비UUID_요청자(client, pool):
    http, _ = client
    blank = str(UUID(int=3))
    pool.db.executemany("INSERT INTO chat_sessions VALUES (?,?,?)",
                        [(SESSION, OTHER, "다른 테넌트"), (blank, TENANT, "")])
    for number, requester in enumerate((SESSION, blank, "not-a-uuid", str(UUID(int=4))), 1):
        pool.card(number, requested_by=requester)
    pool.card(5, tenant_id=OTHER, requested_by="not-a-uuid")
    page = (await http.get(PATH)).json()
    assert len(page["items"]) == 4
    assert all(item["session_title"] is None for item in page["items"])
    filtered = (await http.get(PATH, params={"session_id": "not-a-uuid"})).json()
    assert [item["requested_by"] for item in filtered["items"]] == ["not-a-uuid"]
    assert (await http.get(PATH, params={"session_id": "missing"})).json() == {"items": [], "has_more": False}


async def test_조회_장애는_내부_정보_없이_503(client, pool, monkeypatch):
    http, _ = client

    async def fail(*args):
        raise RuntimeError("private SQL details")

    monkeypatch.setattr(pool, "fetch", fail)
    response = await http.get(PATH)
    assert response.status_code == 503
    assert response.json() == {"detail": "승인 내역을 읽지 못했습니다"}
