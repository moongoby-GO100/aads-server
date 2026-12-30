"""Exercise bounded sensitive approval pre-delegation ledger, revocation, emergency pause, audit, idempotent reserve/consume/release, migration gates, and disposable local-socket PG."""
from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal, Optional
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from app.services import approval_delegation as deleg
from app.services import migration_delegation_gate as mig_gate
from scripts import check_migration_txn as mig_txn
from scripts import release_migration_autoverify as mig_auto
from tests.unit.test_session_auto_approve_bulk import _disposable_postgres

TENANT = "00000000-0000-0000-0000-000000000001"
OTHER_TENANT = "00000000-0000-0000-0000-000000000002"
HUMAN = {"auth_type": "human_session", "user_id": "ceo-human", "is_admin": True}
BASE_DT = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
DELEG_URL = "/api/v1/chat/auto-approve-delegations"
MIGRATION_PATH = Path(__file__).resolve().parents[2] / "migrations" / "20261230_approval_delegations.sql"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _reset_connected_executors():
    deleg._CONNECTED_EXECUTORS.clear()
    yield
    deleg._CONNECTED_EXECUTORS.clear()


class DelegationDB:
    """SQLite adapter executing real PostgreSQL queries from approval_delegation.py."""

    def __init__(self):
        self.clock_now = BASE_DT.timestamp()
        self.db = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("now", 0, lambda: self.clock_now)
        self.db.create_function("clock_timestamp", 0, lambda: self.clock_now)
        self.db.create_function("statement_timestamp", 0, lambda: self.clock_now)
        self.db.create_function("gen_random_uuid", 0, lambda: str(uuid4()))
        self.db.create_function("hashtextextended", 2, lambda text, seed: hash((str(text), int(seed))))
        self.db.create_function("pg_advisory_xact_lock", 1, lambda _key: None)
        self.db.create_function("GREATEST", 2, lambda a, b: max(a, b))
        self.db.executescript(
            """
            CREATE TABLE chat_workspaces (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT NOT NULL, project_key TEXT);
            CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, workspace_id TEXT NOT NULL, title TEXT);
            CREATE TABLE goals (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project TEXT NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active');
            CREATE TABLE session_auto_approve_policies (
                id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()), tenant_id TEXT NOT NULL, session_id TEXT NOT NULL,
                enabled INT NOT NULL DEFAULT 1, expires_at REAL, max_count INT, used_count INT DEFAULT 0,
                excluded_categories TEXT NOT NULL DEFAULT '[]', created_by TEXT NOT NULL DEFAULT 'ceo'
            );
            CREATE TABLE agent_permission_requests (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, requested_by TEXT NOT NULL DEFAULT '',
                action_type TEXT NOT NULL, gate_source TEXT NOT NULL DEFAULT 'general',
                decision TEXT NOT NULL, decided_by TEXT, expires_at REAL NOT NULL, approval_scope TEXT NOT NULL DEFAULT '{}',
                max_executions INT NOT NULL DEFAULT 1
            );
            CREATE TABLE approval_delegation_ledgers (
                tenant_id TEXT PRIMARY KEY, paused INT NOT NULL DEFAULT 0, version_no INT NOT NULL DEFAULT 0,
                updated_by TEXT NOT NULL, updated_at REAL NOT NULL
            );
            CREATE TABLE approval_delegation_grants (
                id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()), tenant_id TEXT NOT NULL, ledger_version INT NOT NULL,
                project_key TEXT NOT NULL, session_ids TEXT NOT NULL, goal_id TEXT, actions TEXT NOT NULL,
                service TEXT, secret_change_id TEXT, retry_limit INT NOT NULL DEFAULT 0,
                cost_limit_usd REAL NOT NULL DEFAULT 0, models TEXT NOT NULL DEFAULT '[]',
                expires_at REAL NOT NULL, max_count INT NOT NULL, used_count INT NOT NULL DEFAULT 0,
                reserved_count INT NOT NULL DEFAULT 0, used_cost_usd REAL NOT NULL DEFAULT 0,
                reserved_cost_usd REAL NOT NULL DEFAULT 0, created_by TEXT NOT NULL,
                created_at REAL NOT NULL DEFAULT (clock_timestamp()), revoked_at REAL, revoked_by TEXT,
                CHECK (used_count + reserved_count <= max_count),
                CHECK (ROUND(used_cost_usd + reserved_cost_usd, 4) <= ROUND(cost_limit_usd, 4))
            );
            CREATE TABLE approval_delegation_reservations (
                id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()), tenant_id TEXT NOT NULL, grant_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL, request_fingerprint TEXT NOT NULL, project_key TEXT NOT NULL,
                session_id TEXT NOT NULL, goal_id TEXT, action TEXT NOT NULL, service TEXT, secret_change_id TEXT,
                retry_count INT NOT NULL DEFAULT 0, reserved_cost_usd REAL NOT NULL DEFAULT 0,
                consumed_cost_usd REAL, model TEXT, executor TEXT NOT NULL, status TEXT NOT NULL,
                reserved_at REAL NOT NULL DEFAULT (clock_timestamp()), consumed_at REAL, released_at REAL, release_reason TEXT,
                UNIQUE (tenant_id, idempotency_key)
            );
            CREATE TABLE approval_delegation_audit_logs (
                id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()), tenant_id TEXT NOT NULL, ledger_version INT,
                grant_id TEXT, reservation_id TEXT, event_kind TEXT NOT NULL, outcome TEXT NOT NULL,
                actor TEXT NOT NULL, reason_code TEXT, details TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL DEFAULT (clock_timestamp())
            );
            """
        )
        self.lock = asyncio.Lock()
        self.transaction_owner = None
        self.advisory_locks: list[str] = []

    def _translate(self, sql: str, args: tuple):
        values: dict[str, object] = {}
        out = sql
        for idx, arg in enumerate(args, 1):
            pat = rf"=\s*ANY\(\${idx}(?:::[a-z_]+(?:\[\])?)?\)"
            if re.search(pat, out):
                items = list(arg)
                if not items:
                    out = re.sub(pat, "IN (SELECT NULL WHERE 1=0)", out)
                else:
                    phs = []
                    for j, val in enumerate(items):
                        pname = f"p{idx}_{j}"
                        phs.append(f":{pname}")
                        values[pname] = str(val) if isinstance(val, UUID) else val
                    out = re.sub(pat, f"IN ({', '.join(phs)})", out)
            else:
                if isinstance(arg, list):
                    values[f"p{idx}"] = json.dumps([str(x) for x in arg])
                elif isinstance(arg, UUID):
                    values[f"p{idx}"] = str(arg)
                elif isinstance(arg, datetime):
                    values[f"p{idx}"] = arg.timestamp()
                elif isinstance(arg, Decimal):
                    values[f"p{idx}"] = float(arg)
                elif isinstance(arg, bool):
                    values[f"p{idx}"] = int(arg)
                else:
                    values[f"p{idx}"] = arg
        out = re.sub(r"::(?:uuid|int|text|jsonb|boolean)(?:\[\])?", "", out)
        out = re.sub(r"\s+FOR\s+(?:UPDATE|SHARE)(?:\s+OF\s+\w+)?", "", out)
        out = re.sub(r"\$(\d+)", r":p\1", out)
        return out, values

    @staticmethod
    def _hydrate(row: sqlite3.Row) -> dict:
        result = dict(row)
        for arr_key in ("session_ids", "actions", "models"):
            if isinstance(result.get(arr_key), str):
                result[arr_key] = json.loads(result[arr_key])
        if "paused" in result and result["paused"] is not None:
            result["paused"] = bool(result["paused"])
        for ts_key in ("expires_at", "created_at", "revoked_at", "reserved_at", "consumed_at", "released_at", "server_now"):
            if isinstance(result.get(ts_key), (int, float)):
                result[ts_key] = datetime.fromtimestamp(result[ts_key], UTC)
        return result

    def _exec(self, sql: str, args: tuple):
        if "pg_advisory_xact_lock" in sql and args:
            self.advisory_locks.append(str(args[0]))
        translated, values = self._translate(sql, args)
        return self.db.execute(translated, values)

    async def execute(self, sql: str, *args):
        self._exec(sql, args)

    async def fetchrow(self, sql: str, *args):
        await asyncio.sleep(0)
        row = self._exec(sql, args).fetchone()
        return self._hydrate(row) if row is not None else None

    async def fetchval(self, sql: str, *args):
        row = await self.fetchrow(sql, *args)
        return next(iter(row.values())) if row else None

    async def fetch(self, sql: str, *args):
        await asyncio.sleep(0)
        return [self._hydrate(r) for r in self._exec(sql, args).fetchall()]

    @asynccontextmanager
    async def transaction(self):
        task = asyncio.current_task()
        nested = self.transaction_owner is task
        if not nested:
            await self.lock.acquire()
            self.transaction_owner = task
        self.db.execute("SAVEPOINT nested" if nested else "BEGIN")
        try:
            yield
            self.db.execute("RELEASE SAVEPOINT nested" if nested else "COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK TO SAVEPOINT nested" if nested else "ROLLBACK")
            if nested:
                self.db.execute("RELEASE SAVEPOINT nested")
            raise
        finally:
            if not nested:
                self.transaction_owner = None
                self.lock.release()

    @asynccontextmanager
    async def acquire(self):
        yield self

    def workspace(self, *, tenant=TENANT, project_key="AADS", name="[AADS] WS") -> str:
        wid = str(uuid4())
        self.db.execute("INSERT INTO chat_workspaces VALUES (?,?,?,?)", (wid, tenant, name, project_key))
        return wid

    def session(self, wid: str, *, tenant=TENANT, sid: str | None = None) -> str:
        sid = sid or str(uuid4())
        self.db.execute("INSERT INTO chat_sessions VALUES (?,?,?,'S')", (sid, tenant, wid))
        return sid

    def goal(self, *, tenant=TENANT, project="AADS", status="active") -> str:
        gid = str(uuid4())
        self.db.execute("INSERT INTO goals VALUES (?,?,?,'G',?)", (gid, tenant, project, status))
        return gid

    def secret_card(
        self, *, tenant=TENANT, action_type="credentials", gate_source="vault_credential_input",
        decision="approved", decided_by: str | None = "ceo-human", expires_delta=3600, scope: dict | None = None,
    ) -> str:
        cid = str(uuid4())
        self.db.execute(
            """INSERT INTO agent_permission_requests
               (id, tenant_id, action_type, gate_source, decision, decided_by, expires_at, approval_scope)
               VALUES (?,?,?,?,?,?,?,?)""",
            (cid, tenant, action_type, gate_source, decision, decided_by, self.clock_now + expires_delta,
             json.dumps(scope if scope is not None else {"scope": "single", "project": "AADS", "used": 0})),
        )
        return cid

    def audit_rows(self, tenant=TENANT) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM approval_delegation_audit_logs WHERE tenant_id=? ORDER BY rowid ASC", (tenant,)).fetchall()]


def build_delegation_client(monkeypatch, db: DelegationDB, user: dict, *, tenant_id: str = TENANT, tenant_role: str = "admin"):
    import app.core.db_pool as pool

    names = {"get_chat_auto_approve_delegations", "post_chat_auto_approve_delegations"}
    tree = ast.parse(Path("app/routers/chat.py").read_text())
    nodes = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name in names]
    for n in nodes:
        n.decorator_list = []

    ns = {
        "HTTPException": HTTPException, "BaseModel": BaseModel, "Field": Field, "Literal": Literal,
        "Optional": Optional, "Depends": Depends, "Query": Query, "UUID": UUID, "TenantContext": dict,
        "DelegationMutationIn": deleg.DelegationMutationIn, "require_tenant_admin": lambda: None,
        "_tenant_id": lambda ctx: ctx["tenant"]["id"], "_user_id": lambda ctx: ctx["user"]["user_id"], "__name__": __name__,
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "app/routers/chat.py", "exec", dont_inherit=True), ns)  # noqa: S102
    ctx = {"tenant": {"id": tenant_id}, "user": user}

    async def admin_dep():
        if tenant_role != "admin":
            raise HTTPException(status_code=403, detail="Tenant admin role required")
        return ctx

    monkeypatch.setattr(pool, "get_pool", lambda: db)
    app = FastAPI()
    app.dependency_overrides[ns["require_tenant_admin"]] = admin_dep
    app.add_api_route(DELEG_URL, ns["get_chat_auto_approve_delegations"], methods=["GET"])
    app.add_api_route(DELEG_URL, ns["post_chat_auto_approve_delegations"], methods=["POST"])

    class Client:
        def request(self, method: str, url: str, **kw):
            async def send():
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
                    return await c.request(method, url, **kw)
            return run(send())

        def get(self, url=DELEG_URL, **kw):
            return self.request("GET", url, **kw)

        def post(self, json_body: dict, url=DELEG_URL):
            return self.request("POST", url, json=json_body)

    return Client()


def _valid_grant(sid: str, **overrides) -> dict:
    base = {
        "project": "AADS",
        "session_ids": [sid],
        "goal_id": None,
        "actions": ["approve_push"],
        "service": None,
        "secret_change_id": None,
        "retry_limit": 0,
        "cost_limit_usd": 10.5,
        "models": [],
        "expires_at": (BASE_DT + timedelta(hours=8)).isoformat(),
        "max_count": 5,
    }
    base.update(overrides)
    return base


def test_migration_file_is_additive_idempotent_and_passes_all_static_gates():
    sql = MIGRATION_PATH.read_text(encoding="utf-8")
    txn_res = mig_txn.check_migration_text(sql, str(MIGRATION_PATH))
    assert not txn_res.errors and not txn_res.warnings and not txn_res.skipped
    assert mig_gate.static_problems(sql) == []
    stmts = mig_auto.split_statements(sql)
    assert stmts
    for st in stmts:
        assert not mig_auto.TXN.fullmatch(st["shape"])
        assert not mig_auto.BANNED_WORDS.search(st["shape"])
        assert any(rx.match(st["shape"]) for rx in mig_auto.SAFE_PREFIX)


def test_auth_ledger_lifecycle_grant_revoke_pause_resume_and_version_fencing(monkeypatch):
    db = DelegationDB()
    ws = db.workspace(project_key="AADS")
    s1, s2 = db.session(ws), db.session(ws)
    gid = db.goal(project="AADS")

    assert build_delegation_client(monkeypatch, db, HUMAN, tenant_role="member").get().status_code == 403
    for bad_user in (
        {"auth_type": "agent", "user_id": "agent:1", "is_admin": True},
        {"auth_type": "session_token", "user_id": s1, "is_admin": True},
        {"auth_type": "human_session", "user_id": "system:monitor", "is_admin": True},
        {"auth_type": "human_session", "user_id": "staff", "is_admin": False},
    ):
        bc = build_delegation_client(monkeypatch, db, bad_user)
        assert bc.get().status_code == 403
        assert bc.post({"expected_version": "0", "action": "pause"}).status_code == 403

    c = build_delegation_client(monkeypatch, db, HUMAN)
    init = c.get()
    assert init.status_code == 200 and init.json() == {
        "paused": False, "version": "0", "items": [], "connected_actions": [], "approved_secret_changes": [],
    }

    # Stale expected_version rejected with 409 before any row exists.
    assert c.post({"expected_version": "1", "action": "pause"}).status_code == 409

    g_payload = _valid_grant(
        s1, session_ids=[s2, s1], goal_id=gid, actions=["deploy", "auto_rework", "model_fallback"],
        service="aads-server", retry_limit=2, cost_limit_usd=25, models=["claude-sonnet-4-6"], max_count=3,
    )
    r1 = c.post({"expected_version": "0", "action": "grant", "grant": g_payload})
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["connected_actions"] == []
    assert b1["paused"] is False and b1["version"] == "1" and len(b1["items"]) == 1
    item = b1["items"][0]
    assert set(item.keys()) == {
        "id", "project", "session_ids", "goal_id", "actions", "service",
        "secret_change_id", "retry_limit", "cost_limit_usd", "models", "expires_at", "max_count",
    }
    assert item["session_ids"] == [s2, s1] and item["service"] == "aads-server" and item["goal_id"] == gid

    # Stale expected_version="0" now fails with 409.
    assert c.post({"expected_version": "0", "action": "pause"}).status_code == 409

    with pytest.raises(ValueError):
        deleg.register_delegation_executor("change_policy", "self")
    deleg.register_delegation_executor("deploy", "deployer")
    deleg.register_delegation_executor("approve_push", "approver")
    assert c.get().json()["connected_actions"] == ["approve_push", "deploy"]
    r_pause = c.post({"expected_version": "1", "action": "pause"})
    assert r_pause.json()["connected_actions"] == ["approve_push", "deploy"]
    deleg.unregister_delegation_executor("deploy")
    assert c.get().json()["connected_actions"] == ["approve_push"]
    deleg.unregister_delegation_executor("approve_push")
    assert r_pause.status_code == 200 and r_pause.json()["paused"] is True and r_pause.json()["version"] == "2"
    assert len(r_pause.json()["items"]) == 1

    r_resume = c.post({"expected_version": "2", "action": "resume"})
    assert r_resume.status_code == 200 and r_resume.json()["paused"] is False and r_resume.json()["version"] == "3"

    r_revoke = c.post({"expected_version": "3", "action": "revoke", "id": item["id"]})
    assert r_revoke.status_code == 200 and r_revoke.json() == {
        "paused": False, "version": "4", "items": [], "connected_actions": [], "approved_secret_changes": [],
    }

    # Double revoke -> 409; unknown id -> 404.
    assert c.post({"expected_version": "4", "action": "revoke", "id": item["id"]}).status_code == 409
    assert c.post({"expected_version": "4", "action": "revoke", "id": str(uuid4())}).status_code == 404

    audits = db.audit_rows()
    assert [a["event_kind"] for a in audits] == ["grant_created", "ledger_paused", "ledger_resumed", "grant_revoked"]


def test_secret_candidates_are_private_bounded_and_shared_by_get_and_post(monkeypatch):
    db = DelegationDB()
    client = build_delegation_client(monkeypatch, db, HUMAN)
    single = {"scope": "single", "project": "AADS", "used": 0}
    first = db.secret_card(scope={
        **single, "service": "aads-server", "reason": "private-reason", "secret": "private-value",
        "login_url": "https://private.invalid/", "requested_by": "private-person",
    })
    second = db.secret_card(scope={
        **single, "project": "KIS", "target": "", "mission_key": "", "file_fp": "",
    }, expires_delta=1800)
    db.secret_card(tenant=OTHER_TENANT)
    db.secret_card(decided_by=str(uuid4()))
    db.secret_card(decided_by="admin")
    db.secret_card(decided_by="policy:automatic")
    db.secret_card(decision="rejected")
    db.secret_card(decision="cancelled")
    db.secret_card(expires_delta=0)
    db.secret_card(action_type="read_file", gate_source="general")
    db.secret_card(action_type="rotate_secret", gate_source="general")
    db.secret_card(action_type="read_file", gate_source="credentials")
    db.secret_card(action_type="vault_credential_input", scope={
        "scope": "single_call", "credential_request_id": str(uuid4()), "used": 1,
    })
    for invalid in (
        {"project": "UNKNOWN"}, {"project": "*"}, {"project": "TERM"}, {"project": None},
        {"scope": "session"}, {"scope": "project"}, {"used": 1}, {"used": False}, {"used": "0"},
        {"service": None}, {"service": "ALL"}, {"service": "https://private.invalid/"},
        {"service": ["aads-server"]}, {"target": {"kind": "document", "id": "private-doc"}},
        {"target": {"kind": "service", "id": "other"}, "service": "aads-server"},
        {"cancelled": True}, {"manual_cancel": True}, {"policy_review": {}}, {"session_id": str(uuid4())},
        {"target": "fingerprint"}, {"file_fp": "fingerprint"}, {"mission_key": "mission"},
    ):
        db.secret_card(scope={**single, **invalid})
    db.secret_card(scope={"scope": "single", "project": "AADS"})
    db.db.execute("UPDATE agent_permission_requests SET approval_scope='{' WHERE id=?", (db.secret_card(),))
    db.db.execute("UPDATE agent_permission_requests SET id='bad-id' WHERE id=?", (db.secret_card(),))
    db.db.execute("UPDATE agent_permission_requests SET max_executions=2 WHERE id=?", (db.secret_card(),))
    assert client.get().json()["approved_secret_changes"] == []
    deleg.register_delegation_executor("rotate_secret", "worker")
    before = db.db.total_changes
    queries = []
    db.db.set_trace_callback(queries.append)
    expected = [{"id": first, "project": "AADS", "service": "aads-server"}, {"id": second, "project": "KIS"}]
    response = client.get()
    assert response.status_code == 200 and response.json()["approved_secret_changes"] == expected
    assert "private" not in response.text and HUMAN["user_id"] not in response.text
    assert db.db.total_changes == before and not db.advisory_locks
    assert len([q for q in queries if "agent_permission_requests" in q]) == 1
    other = build_delegation_client(monkeypatch, db, {**HUMAN, "user_id": str(uuid4())})
    assert other.get().json()["approved_secret_changes"] == []
    assert client.post({"action": "pause", "expected_version": "0"}).json()["approved_secret_changes"] == []
    assert client.get().json()["approved_secret_changes"] == []
    assert client.post({"action": "resume", "expected_version": "1"}).json()["approved_secret_changes"] == expected
    for _ in range(101):
        db.secret_card(expires_delta=7200)
    assert len(client.get().json()["approved_secret_changes"]) == 100


def test_secret_classifier_is_required_but_insufficient_for_listing_and_grant(monkeypatch):
    db = DelegationDB()
    client = build_delegation_client(monkeypatch, db, HUMAN)
    deleg.register_delegation_executor("rotate_secret", "worker")
    sid = db.session(db.workspace())
    scope = {"scope": "single", "project": "AADS", "used": 0}
    valid = db.secret_card()
    rejected = []
    for action, gate, marker in (
        ("rotate_secret", "general", {}),
        ("read_file", "credentials", {}),
        ("read_file", "general", {"policy_class_reason": "credentials"}),
        ("read_file", "general", {"policy_manual_kinds": ["credentials"]}),
        ("read_file", "general", {"secret_change": True}),
    ):
        assert deleg._is_secret_change_card({"action_type": action, "gate_source": gate}, marker)
        rejected.append(db.secret_card(action_type=action, gate_source=gate, scope={**scope, **marker}))
    rejected.append(db.secret_card(scope={**scope, "manual_cancel": True}))
    rejected.append(db.secret_card(scope={**scope, "used": 1}))
    rejected.append(db.secret_card(decided_by=str(uuid4())))
    rejected.append(db.secret_card())
    db.db.execute("UPDATE agent_permission_requests SET max_executions=2 WHERE id=?", (rejected[-1],))

    def grant(card_id):
        return client.post({
            "expected_version": "0", "action": "grant",
            "grant": _valid_grant(sid, actions=["rotate_secret"], secret_change_id=card_id),
        })

    assert client.get().json()["approved_secret_changes"] == [{"id": valid, "project": "AADS"}]
    for card_id in rejected:
        assert grant(card_id).status_code == 422
    monkeypatch.setattr(deleg, "_is_secret_change_card", lambda card, scope: False)
    assert client.get().json()["approved_secret_changes"] == []
    assert grant(valid).status_code == 422


@pytest.mark.parametrize("action", ["deploy", "rollback"])
def test_combined_secret_grant_requires_exact_service_at_every_stage(monkeypatch, action):
    db = DelegationDB()
    client = build_delegation_client(monkeypatch, db, HUMAN)
    deleg.register_delegation_executor("rotate_secret", "worker")
    sid = db.session(db.workspace())
    scope = {"scope": "single", "project": "AADS", "used": 0}
    bound = {**scope, "target": {"kind": "service", "id": "aads-server"}}
    secret = db.secret_card(scope=bound)
    grant = _valid_grant(sid, actions=[action, "rotate_secret"], service="aads-server", secret_change_id=secret)
    request = {"action": "grant", "expected_version": "0", "grant": grant}
    for invalid in ({"service": None}, {"service": "other"}, {"secret_change_id": db.secret_card()}):
        assert client.post({**request, "grant": {**grant, **invalid}}).status_code == 422
    response = client.post(request)
    assert response.status_code == 200
    assert {"id": secret, "project": "AADS", "service": "aads-server"} in response.json()["approved_secret_changes"]
    args = {
        "tenant_id": TENANT, "idempotency_key": "k", "project": "AADS", "session_id": sid,
        "action": "rotate_secret", "executor": "worker", "service": "aads-server", "secret_change_id": secret,
    }
    for service in (None, "other"):
        assert run(deleg.reserve_delegation(db, **{**args, "service": service}))["code"] == "service_out_of_scope"
    db.db.execute("UPDATE agent_permission_requests SET approval_scope=? WHERE id=?", (json.dumps(scope), secret))
    assert run(deleg.reserve_delegation(db, **args))["code"] == "secret_change_unapproved"
    db.db.execute("UPDATE agent_permission_requests SET approval_scope=? WHERE id=?", (json.dumps(bound), secret))
    assert run(deleg.reserve_delegation(db, **args))["status"] == "reserved"
    assert client.post({**request, "expected_version": "1"}).status_code == 422
    db.db.execute("UPDATE agent_permission_requests SET approval_scope=? WHERE id=?", (json.dumps(scope), secret))
    assert run(_retry_or_consume(db, args, False))["code"] == "secret_change_unapproved"
    run(_assert_released(db, args, "secret_change_unapproved"))


def test_secret_candidate_is_rechecked_on_grant_reserve_and_consume(monkeypatch):
    db = DelegationDB()
    client = build_delegation_client(monkeypatch, db, HUMAN)
    deleg.register_delegation_executor("rotate_secret", "worker")
    sid = db.session(db.workspace())
    scope = {"scope": "single", "project": "AADS", "used": 0, "service": "aads-server"}
    secret = db.secret_card(scope=scope)
    candidate = {"id": secret, "project": "AADS", "service": "aads-server"}
    assert client.get().json()["approved_secret_changes"] == [candidate]
    grant = _valid_grant(sid, actions=["rotate_secret"], secret_change_id=secret, service="aads-server")
    request = {"action": "grant", "expected_version": "0", "grant": grant}
    for wrong in (None, "other"):
        assert client.post({**request, "grant": {**grant, "service": wrong}}).status_code == 422
    assert client.post({**request, "grant": {**grant, "session_ids": [
        db.session(db.workspace(project_key="CEO")),
    ]}}).status_code == 422
    db.db.execute("UPDATE agent_permission_requests SET decision='rejected' WHERE id=?", (secret,))
    assert client.post(request).status_code == 422
    db.db.execute("UPDATE agent_permission_requests SET decision='approved' WHERE id=?", (secret,))
    assert client.post(request).json()["approved_secret_changes"] == [candidate]
    args = {
        "tenant_id": TENANT, "idempotency_key": "k", "project": "AADS", "session_id": sid,
        "action": "rotate_secret", "executor": "worker", "service": "aads-server", "secret_change_id": secret,
    }
    changed = json.dumps({**scope, "service": "other"})
    db.db.execute("UPDATE agent_permission_requests SET approval_scope=? WHERE id=?", (changed, secret))
    assert run(deleg.reserve_delegation(db, **args))["code"] == "secret_change_unapproved"
    db.db.execute("UPDATE agent_permission_requests SET approval_scope=? WHERE id=?", (json.dumps(scope), secret))
    assert run(deleg.reserve_delegation(db, **args))["status"] == "reserved"
    assert client.get().json()["approved_secret_changes"] == []
    db.db.execute("UPDATE agent_permission_requests SET approval_scope=? WHERE id=?", (changed, secret))
    assert run(_retry_or_consume(db, args, False))["code"] == "secret_change_unapproved"
    assert client.get().json()["approved_secret_changes"] == [{**candidate, "service": "other"}]
    run(_assert_released(db, args, "secret_change_unapproved"))


def test_strict_grant_validation_self_escalation_ban_and_secret_change_preapproval(monkeypatch):
    db = DelegationDB()
    ws_aads = db.workspace(project_key="AADS")
    ws_kis = db.workspace(project_key="KIS")
    ws_term = db.workspace(project_key="TERM")
    s_aads = db.session(ws_aads)
    s_ceo = db.session(db.workspace(project_key="CEO"))
    s_kis = db.session(ws_kis)
    s_term = db.session(ws_term)
    s_other = db.session(db.workspace(tenant=OTHER_TENANT, project_key="AADS"), tenant=OTHER_TENANT)
    g_kis = db.goal(project="KIS")
    g_cancelled = db.goal(project="AADS", status="cancelled")
    c = build_delegation_client(monkeypatch, db, HUMAN)

    # Self-escalation ('change_policy'), client-supplied grant id, wildcards, unbounded expiry/count/cost, bad combinations -> 422.
    invalid_grants = [
        _valid_grant(s_aads, actions=["change_policy"]),
        _valid_grant(s_aads, actions=["approve_push", "change_policy"]),
        _valid_grant(s_aads, id=str(uuid4())),
        _valid_grant(s_aads, project="*"),
        _valid_grant(s_aads, project="TERM", session_ids=[s_term]),
        _valid_grant(s_aads, session_ids=[]),
        _valid_grant(s_aads, session_ids=[s_aads, s_aads]),
        _valid_grant(s_aads, session_ids=[s_kis]),
        _valid_grant(s_ceo, project="AADS"),
        _valid_grant(s_aads, session_ids=[s_other]),
        _valid_grant(s_aads, goal_id=g_kis),
        _valid_grant(s_aads, goal_id=g_cancelled),
        _valid_grant(s_aads, actions=["deploy"], service=None),
        _valid_grant(s_aads, actions=["rollback"], service="*"),
        _valid_grant(s_aads, actions=["approve_push"], service="aads-server"),
        _valid_grant(s_aads, actions=["rotate_secret"], secret_change_id=None),
        _valid_grant(s_aads, actions=["approve_push"], secret_change_id=str(uuid4())),
        _valid_grant(s_aads, actions=["extra_retry"], retry_limit=0),
        _valid_grant(s_aads, actions=["auto_rework"], retry_limit=0),
        _valid_grant(s_aads, actions=["extra_retry"], retry_limit=11),
        _valid_grant(s_aads, actions=["model_fallback"], models=[]),
        _valid_grant(s_aads, actions=["model_fallback"], models=["*"]),
        _valid_grant(s_aads, cost_limit_usd=-0.01),
        _valid_grant(s_aads, cost_limit_usd=1000.01),
        _valid_grant(s_aads, max_count=0),
        _valid_grant(s_aads, max_count=1001),
        _valid_grant(s_aads, expires_at="2026-12-31T00:00:00"),  # naive timestamp forbidden
        _valid_grant(s_aads, expires_at=(BASE_DT - timedelta(seconds=1)).isoformat()),
        _valid_grant(s_aads, expires_at=(BASE_DT + timedelta(days=91)).isoformat()),
        {**_valid_grant(s_aads), "extra_field": True},
    ]
    for bad in invalid_grants:
        res = c.post({"expected_version": "0", "action": "grant", "grant": bad})
        assert res.status_code == 422, f"Expected 422 for {bad}, got {res.status_code}: {res.text}"

    # secret_change_id must be an active, individually human-approved secret/credential card in the same tenant & project.
    c_pending = db.secret_card(decision="pending")
    c_policy = db.secret_card(decided_by="policy:" + str(uuid4()))
    c_system = db.secret_card(decided_by="system:monitor")
    c_session_wide = db.secret_card(scope={"scope": "session", "project": "AADS"})
    c_expired = db.secret_card(expires_delta=-5)
    c_non_secret = db.secret_card(action_type="read_file", gate_source="general", scope={"scope": "single", "project": "AADS"})
    c_wrong_proj = db.secret_card(scope={"scope": "single", "project": "KIS"})
    c_other_tenant = db.secret_card(tenant=OTHER_TENANT)
    ambiguous = [
        db.secret_card(scope={"scope": "single"}),
        db.secret_card(scope={"project": "AADS"}),
        db.secret_card(scope={"scope": "mission", "project": "AADS"}),
        db.secret_card(scope={"scope": "single", "project": "AADS", "used": 1}),
        db.secret_card(decided_by=None),
        db.secret_card(decided_by="runner:worker"),
        db.secret_card(decided_by=TENANT),
        db.secret_card(decided_by="unknown"),
    ]
    for rejected_secret_id in (c_pending, c_policy, c_system, c_session_wide, c_expired, c_non_secret, c_wrong_proj, c_other_tenant, *ambiguous):
        res = c.post({"expected_version": "0", "action": "grant", "grant": _valid_grant(s_aads, actions=["rotate_secret"], secret_change_id=rejected_secret_id)})
        assert res.status_code == 422

    c_approved = db.secret_card(action_type="rotate_secret", decided_by="ceo-human")
    ok = c.post({"expected_version": "0", "action": "grant", "grant": _valid_grant(s_aads, actions=["rotate_secret"], secret_change_id=c_approved, max_count=1)})
    assert ok.status_code == 200 and ok.json()["items"][0]["secret_change_id"] == c_approved


def test_executor_revalidation_general_policy_isolation_idempotency_exhaustion_and_killswitch(monkeypatch):
    db = DelegationDB()
    ws = db.workspace(project_key="AADS")
    s1, s2 = db.session(ws), db.session(ws)
    g1, g2 = db.goal(project="AADS"), db.goal(project="AADS")
    sec_ok = db.secret_card(action_type="credentials", decided_by="ceo-human", scope={
        "scope": "single", "project": "AADS", "used": 0, "service": "aads-server",
    })
    c = build_delegation_client(monkeypatch, db, HUMAN)

    # Even with an active unlimited general session auto-approve policy, sensitive execution MUST be denied without delegation!
    db.db.execute(
        "INSERT INTO session_auto_approve_policies (id, tenant_id, session_id, enabled, expires_at, max_count) VALUES (?, ?, ?, 1, NULL, NULL)",
        (str(uuid4()), TENANT, s1),
    )
    deleg.register_delegation_executor("deploy", "deploy_safe_executor")
    no_grant = run(deleg.reserve_delegation(
        db, tenant_id=TENANT, idempotency_key="k-no-grant", project="AADS", session_id=s1,
        action="deploy", executor="deploy_safe_executor", service="aads-server", cost_usd=1,
    ))
    assert no_grant["ok"] is False and no_grant["code"] == "delegation_missing"

    # Passing general policy approval source is explicitly blocked even after creating a valid delegation grant!
    created = c.post({
        "expected_version": "0", "action": "grant",
        "grant": _valid_grant(
            s1, goal_id=g1, actions=["deploy", "extra_retry", "model_fallback", "rotate_secret"],
            service="aads-server", secret_change_id=sec_ok, retry_limit=2, cost_limit_usd=10.0,
            models=["claude-sonnet-4-6"], max_count=2,
        ),
    })
    assert created.status_code == 200
    grant_id = created.json()["items"][0]["id"]

    from_policy = run(deleg.reserve_delegation(
        db, tenant_id=TENANT, idempotency_key="k-from-policy", project="AADS", session_id=s1,
        action="deploy", executor="deploy_safe_executor", goal_id=g1, service="aads-server",
        source_approval_kind="policy:abc",
    ))
    assert from_policy["ok"] is False and from_policy["code"] == "general_policy_cannot_authorize_sensitive"

    # Unconnected executor (e.g. extra_retry not registered yet) is rejected fail-closed at execution time!
    unconnected = run(deleg.reserve_delegation(
        db, tenant_id=TENANT, idempotency_key="k-unconn", project="AADS", session_id=s1,
        action="extra_retry", executor="retry_worker", goal_id=g1, retry_count=1,
    ))
    assert unconnected["ok"] is False and unconnected["code"] == "action_executor_not_connected"

    deleg.register_delegation_executor("extra_retry", "retry_worker")
    deleg.register_delegation_executor("model_fallback", "fallback_router")
    deleg.register_delegation_executor("rotate_secret", "secret_rotator")
    assert set(deleg.get_connected_delegation_actions()) == {"deploy", "rotate_secret", "extra_retry", "model_fallback"}

    # Mismatches on goal, session, service, retry_limit, model, cost, and self-escalation all fail-closed.
    for kw, expected_code in (
        ({"action": "change_policy", "executor": "deploy_safe_executor"}, "self_escalation_forbidden"),
        ({"action": "deploy", "executor": "deploy_safe_executor", "goal_id": g2, "service": "aads-server"}, "goal_out_of_scope"),
        ({"action": "deploy", "executor": "deploy_safe_executor", "goal_id": None, "service": "aads-server"}, "goal_out_of_scope"),
        ({"action": "deploy", "executor": "deploy_safe_executor", "session_id": s2, "goal_id": g1, "service": "aads-server"}, "session_out_of_scope"),
        ({"action": "deploy", "executor": "deploy_safe_executor", "goal_id": g1, "service": "other-svc"}, "service_out_of_scope"),
        ({"action": "extra_retry", "executor": "retry_worker", "goal_id": g1, "retry_count": 3}, "retry_limit_exceeded"),
        ({"action": "model_fallback", "executor": "fallback_router", "goal_id": g1, "model": "gpt-5.4"}, "model_out_of_scope"),
        ({"action": "deploy", "executor": "deploy_safe_executor", "goal_id": g1, "service": "aads-server", "cost_usd": 10.01}, "cost_limit_exceeded"),
    ):
        base_call = {"project": "AADS", "session_id": s1}
        base_call.update(kw)
        ev = run(deleg.reserve_delegation(db, tenant_id=TENANT, idempotency_key=f"deny-{expected_code}-{uuid4()}", **base_call))
        assert ev["ok"] is False and ev["code"] == expected_code

    # Idempotent reserve + idempotent consume + parameter conflict detection.
    res1 = run(deleg.reserve_delegation(
        db, tenant_id=TENANT, idempotency_key="idem-1", project="AADS", session_id=s1,
        action="deploy", executor="deploy_safe_executor", goal_id=g1, service="aads-server", cost_usd=6.0,
    ))
    assert res1["ok"] is True and res1["idempotent_replay"] is False and res1["grant_id"] == grant_id

    res1_dup = run(deleg.reserve_delegation(
        db, tenant_id=TENANT, idempotency_key="idem-1", project="AADS", session_id=s1,
        action="deploy", executor="deploy_safe_executor", goal_id=g1, service="aads-server", cost_usd=6.0,
    ))
    assert res1_dup["ok"] is True and res1_dup["idempotent_replay"] is True and res1_dup["reservation_id"] == res1["reservation_id"]

    res1_conflict = run(deleg.reserve_delegation(
        db, tenant_id=TENANT, idempotency_key="idem-1", project="AADS", session_id=s1,
        action="deploy", executor="deploy_safe_executor", goal_id=g1, service="aads-server", cost_usd=7.0,
    ))
    assert res1_conflict["ok"] is False and res1_conflict["code"] == "idempotency_key_conflict"

    con1 = run(deleg.consume_delegation(db, tenant_id=TENANT, idempotency_key="idem-1", executor="deploy_safe_executor", actual_cost_usd=5.5))
    assert con1["ok"] is True and con1["idempotent_replay"] is False and con1["consumed_cost_usd"] == 5.5
    con1_dup = run(deleg.consume_delegation(db, tenant_id=TENANT, idempotency_key="idem-1", executor="deploy_safe_executor", actual_cost_usd=5.5))
    assert con1_dup["ok"] is True and con1_dup["idempotent_replay"] is True

    # Consumed reservation cannot be released/refunded!
    rel_after_con = run(deleg.release_delegation(db, tenant_id=TENANT, idempotency_key="idem-1", executor="deploy_safe_executor"))
    assert rel_after_con["ok"] is False and rel_after_con["code"] == "reservation_already_consumed"

    # Remaining cost is 4.5 (10.0 - 5.5), remaining count is 1 (2 - 1). Cost 4.6 fails; 4.0 succeeds.
    over_cost = run(deleg.reserve_delegation(
        db, tenant_id=TENANT, idempotency_key="idem-over", project="AADS", session_id=s1,
        action="model_fallback", executor="fallback_router", goal_id=g1, model="claude-sonnet-4-6", cost_usd=4.6,
    ))
    assert over_cost["ok"] is False and over_cost["code"] == "cost_limit_exceeded"

    # Reserve 2nd slot, then emergency pause aborts consume and releases the slot!
    res2 = run(deleg.reserve_delegation(
        db, tenant_id=TENANT, idempotency_key="idem-2", project="AADS", session_id=s1,
        action="model_fallback", executor="fallback_router", goal_id=g1, model="claude-sonnet-4-6", cost_usd=4.0,
    ))
    assert res2["ok"] is True
    assert c.post({"expected_version": "1", "action": "pause"}).status_code == 200
    paused_con = run(deleg.consume_delegation(db, tenant_id=TENANT, idempotency_key="idem-2", executor="fallback_router"))
    assert paused_con["ok"] is False and paused_con["code"] == "delegations_paused"
    assert c.post({"expected_version": "2", "action": "resume"}).status_code == 200

    # If secret change card is revoked in agent_permission_requests, rotate_secret fails at execution re-verification!
    db.db.execute("UPDATE agent_permission_requests SET expires_at = ? WHERE id = ?", (db.clock_now - 1, sec_ok))
    sec_revoked = run(deleg.reserve_delegation(
        db, tenant_id=TENANT, idempotency_key="idem-sec", project="AADS", session_id=s1,
        action="rotate_secret", executor="secret_rotator", goal_id=g1, secret_change_id=sec_ok, service="aads-server",
    ))
    assert sec_revoked["ok"] is False and sec_revoked["code"] == "secret_change_unapproved"

    # Exhaust the 2nd count -> grant disappears from active items and 3rd reserve returns count_exhausted.
    res3 = run(deleg.reserve_delegation(
        db, tenant_id=TENANT, idempotency_key="idem-3", project="AADS", session_id=s1,
        action="extra_retry", executor="retry_worker", goal_id=g1, retry_count=2, cost_usd=4.5,
    ))
    assert res3["ok"] is True
    assert run(deleg.consume_delegation(db, tenant_id=TENANT, idempotency_key="idem-3", executor="retry_worker"))["ok"] is True
    assert c.get().json()["items"] == []
    exhausted = run(deleg.reserve_delegation(
        db, tenant_id=TENANT, idempotency_key="idem-4", project="AADS", session_id=s1,
        action="extra_retry", executor="retry_worker", goal_id=g1, retry_count=1, cost_usd=0,
    ))
    assert exhausted["ok"] is False and exhausted["code"] == "count_exhausted"


async def _reserve_target(conn, tenant, session, goal, *, secret=None, expires_at=None):
    action = "rotate_secret" if secret else "approve_push"
    deleg.register_delegation_executor(action, "worker")
    grant = _valid_grant(
        str(session), goal_id=str(goal), actions=[action], secret_change_id=secret,
        max_count=1, cost_limit_usd=2,
    )
    if expires_at:
        grant["expires_at"] = expires_at.isoformat()
    req = deleg.DelegationMutationIn(expected_version="0", action="grant", grant=grant)
    ledger = await deleg.mutate_delegations(conn, tenant, HUMAN["user_id"], req)
    args = dict(
        tenant_id=tenant, idempotency_key="k", project="AADS", session_id=session, goal_id=goal,
        action=action, executor="worker", cost_usd=2, secret_change_id=secret,
    )
    result = await deleg.reserve_delegation(conn, **args)
    assert result["status"] == "reserved" and result["grant_id"] == ledger["items"][0]["id"]
    return args


async def _retry_or_consume(conn, args, retry):
    if retry:
        return await deleg.reserve_delegation(conn, **args)
    return await deleg.consume_delegation(
        conn, tenant_id=args["tenant_id"], idempotency_key=args["idempotency_key"], executor="worker",
    )


async def _single_reference(conn, tenant, session, secret, *, version=0, expires_at=None):
    deleg.register_delegation_executor("rotate_secret", "worker")
    grant = _valid_grant(
        str(session), actions=["rotate_secret"], secret_change_id=str(secret),
        max_count=2, cost_limit_usd=4,
    )
    if expires_at:
        grant["expires_at"] = expires_at.isoformat()
    req = deleg.DelegationMutationIn(expected_version=str(version), action="grant", grant=grant)
    await deleg.mutate_delegations(conn, tenant, HUMAN["user_id"], req)
    return dict(
        tenant_id=tenant, idempotency_key="k", project="AADS", session_id=session,
        action="rotate_secret", executor="worker", cost_usd=2, secret_change_id=secret,
    )


@pytest.mark.parametrize("end_grant", ["revoke", "expire"])
def test_single_reference_blocks_other_keys_and_grants_without_changing_card(end_grant):
    db = DelegationDB()
    ws = db.workspace()
    secret = db.secret_card(action_type="rotate_secret", scope={"scope": "single", "project": "AADS", "used": 0})
    args = run(_single_reference(db, TENANT, db.session(ws), secret))
    other = run(_single_reference(db, TENANT, db.session(ws), secret, version=1))
    card = db.db.execute("SELECT * FROM agent_permission_requests").fetchone()
    first = run(deleg.reserve_delegation(db, **args))
    assert first["status"] == "reserved" and not first["idempotent_replay"]
    for status in ("reserved", "consumed"):
        assert run(deleg.list_delegations(db, TENANT, HUMAN["user_id"]))["approved_secret_changes"] == []
        replay = run(_retry_or_consume(db, args, True))
        assert replay["status"] == status and replay["idempotent_replay"]
        assert replay["reservation_id"] == first["reservation_id"]
        for request in (args, other):
            preflight = {k: v for k, v in request.items() if k != "idempotency_key"}
            assert run(deleg.evaluate_delegation(db, **preflight))["code"] == "single_reference_reuse"
            denied = run(deleg.reserve_delegation(db, **{**request, "idempotency_key": "other"}))
            assert denied["code"] == "single_reference_reuse"
        missing = run(_retry_or_consume(db, {**args, "idempotency_key": "other"}, False))
        assert missing["code"] == "reservation_not_found"
        result = run(_retry_or_consume(db, args, False))
        assert result["status"] == "consumed" and result["idempotent_replay"] == (status == "consumed")
    release = run(deleg.release_delegation(db, tenant_id=TENANT, idempotency_key="k", executor="worker"))
    assert release["code"] == "reservation_already_consumed"
    assert db.db.execute("SELECT * FROM agent_permission_requests").fetchone() == card
    assert db.db.execute(
        "SELECT sum(used_count), sum(used_cost_usd), sum(reserved_count), sum(reserved_cost_usd) "
        "FROM approval_delegation_grants"
    ).fetchone()[:] == (1, 2, 0, 0)
    audit = db.audit_rows()
    assert [r["event_kind"] for r in audit].count("reservation_consumed") == 1
    assert [r["reason_code"] for r in audit].count("single_reference_reuse") == 4
    if end_grant == "revoke":
        revoke = deleg.DelegationMutationIn(expected_version="2", action="revoke", id=first["grant_id"])
        state = run(deleg.mutate_delegations(db, TENANT, HUMAN["user_id"], revoke))
    else:
        db.db.execute("UPDATE approval_delegation_grants SET expires_at=? WHERE id=?",
                      (db.clock_now, first["grant_id"]))
        state = run(deleg.list_delegations(db, TENANT, HUMAN["user_id"]))
    assert state["approved_secret_changes"] == []
    stale = deleg.DelegationMutationIn(
        expected_version=state["version"], action="grant",
        grant=_valid_grant(other["session_id"], actions=["rotate_secret"], secret_change_id=secret),
    )
    with pytest.raises(HTTPException) as denied:
        run(deleg.mutate_delegations(db, TENANT, HUMAN["user_id"], stale))
    assert denied.value.status_code == 422
    assert run(deleg.reserve_delegation(db, **{**other, "idempotency_key": "new"}))["code"] == "single_reference_reuse"
    assert run(_retry_or_consume(db, args, False))["idempotent_replay"]


@pytest.mark.parametrize("change,reason", [
    ("cancel", "cancelled"),
    ("revoke", "grant_revoked"),
    ("expire", "delegation_expired"),
    ("card_expired", "secret_change_unapproved"),
    ("card_revoked", "secret_change_unapproved"),
    ("card_used", "secret_change_unapproved"),
])
def test_single_reference_refund_and_revalidation(change, reason):
    db = DelegationDB()
    ws = db.workspace()
    secret = db.secret_card()
    args = run(_single_reference(db, TENANT, db.session(ws), secret, expires_at=BASE_DT + timedelta(minutes=5)))
    other = run(_single_reference(db, TENANT, db.session(ws), secret, version=1))
    first = run(deleg.reserve_delegation(db, **args))
    assert first["status"] == "reserved"
    if change == "cancel":
        for replay in (False, True):
            result = run(deleg.release_delegation(db, tenant_id=TENANT, idempotency_key="k", executor="worker"))
            assert result["status"] == "released" and result["idempotent_replay"] == replay
        # Releasing a reservation refunds the slot. The card itself is still approved.
        assert run(deleg.list_delegations(db, TENANT, HUMAN["user_id"]))["approved_secret_changes"] == [
            {"id": secret, "project": "AADS"},
        ]
    elif change == "revoke":
        revoke = deleg.DelegationMutationIn(expected_version="2", action="revoke", id=first["grant_id"])
        run(deleg.mutate_delegations(db, TENANT, HUMAN["user_id"], revoke))
    elif change == "expire":
        db.clock_now += 301
    else:
        if change == "card_expired":
            db.clock_now += 3601
        elif change == "card_revoked":
            db.db.execute("UPDATE agent_permission_requests SET decision='revoked'")
        else:
            scope = json.dumps({"scope": "single", "project": "AADS", "used": 1})
            db.db.execute("UPDATE agent_permission_requests SET approval_scope=?", (scope,))
        if change != "card_expired":
            assert run(_retry_or_consume(db, args, False))["code"] == reason

    new = {**other, "idempotency_key": "new"}
    result = run(deleg.reserve_delegation(db, **new))
    if change.startswith("card_"):
        assert not result["ok"] and "secret_change_unapproved" in result["reasons"]
    else:
        assert result["status"] == "reserved" and result["grant_id"] != first["grant_id"]
    run(_assert_released(db, args, reason))


def test_single_reference_existing_conflict_cannot_settle_twice():
    db = DelegationDB()
    ws = db.workspace()
    args = run(_single_reference(db, TENANT, db.session(ws), db.secret_card()))
    other = run(_single_reference(db, TENANT, db.session(ws), db.secret_card(), version=1))
    other["idempotency_key"] = "other"
    assert run(deleg.reserve_delegation(db, **args))["status"] == "reserved"
    assert run(_retry_or_consume(db, args, False))["status"] == "consumed"
    second = run(deleg.reserve_delegation(db, **other))
    # Simulate a pre-index ledger with a second hold for a consumed reference.
    db.db.execute("UPDATE approval_delegation_grants SET secret_change_id=? WHERE id=?",
                  (args["secret_change_id"], second["grant_id"]))
    db.db.execute("UPDATE approval_delegation_reservations SET secret_change_id=? WHERE id=?",
                  (args["secret_change_id"], second["reservation_id"]))
    assert run(_retry_or_consume(db, other, False))["code"] == "single_reference_reuse"
    assert run(_retry_or_consume(db, args, False))["idempotent_replay"]
    assert db.db.execute(
        "SELECT sum(used_count), sum(used_cost_usd), sum(reserved_count), sum(reserved_cost_usd) "
        "FROM approval_delegation_grants"
    ).fetchone()[:] == (1, 2, 0, 0)
    assert [r["event_kind"] for r in db.audit_rows()].count("reservation_consumed") == 1


def test_single_reference_competing_keys_and_replays():
    db = DelegationDB()

    async def exercise():
        ws = db.workspace()
        secret = db.secret_card()
        first = await _single_reference(db, TENANT, db.session(ws), secret)
        other = await _single_reference(db, TENANT, db.session(ws), secret, version=1)
        other.update(idempotency_key="other", secret_change_id=secret.upper())
        results = await asyncio.gather(
            deleg.reserve_delegation(db, **first), deleg.reserve_delegation(db, **other),
        )
        assert sum(r["ok"] for r in results) == 1
        assert next(r["code"] for r in results if not r["ok"]) == "single_reference_reuse"
        winner = first if results[0]["ok"] else other
        settlements = await asyncio.gather(*(_retry_or_consume(db, winner, False) for _ in range(2)))
        assert all(r["status"] == "consumed" for r in settlements)
        assert sorted(r["idempotent_replay"] for r in settlements) == [False, True]
        balance = db.db.execute("SELECT sum(used_count), sum(used_cost_usd) FROM approval_delegation_grants")
        assert balance.fetchone()[:] == (1, 2)
        assert [r["event_kind"] for r in db.audit_rows()].count("reservation_consumed") == 1

    run(exercise())


async def _assert_released(conn, args, code):
    tenant = args["tenant_id"]
    row = await conn.fetchrow(
        """SELECT r.status, r.release_reason, r.consumed_cost_usd, g.reserved_count, g.reserved_cost_usd,
                  g.used_count, g.used_cost_usd
             FROM approval_delegation_reservations r
             JOIN approval_delegation_grants g ON g.id=r.grant_id AND g.tenant_id=r.tenant_id
            WHERE r.tenant_id=$1 AND r.idempotency_key='k'""", tenant,
    )
    assert row["status"] == "released" and row["release_reason"] == code
    assert row["consumed_cost_usd"] is None
    assert row["reserved_count"] == row["reserved_cost_usd"] == row["used_count"] == row["used_cost_usd"] == 0
    for retry in (True, False):
        assert (await _retry_or_consume(conn, args, retry))["code"] == "reservation_already_released"
    if code != "grant_revoked":
        assert await conn.fetchval(
            "SELECT count(*) FROM approval_delegation_audit_logs WHERE tenant_id=$1 AND reason_code=$2 "
            "AND reservation_id IS NOT NULL AND outcome=$3", tenant, code, "ok" if code == "cancelled" else "denied",
        ) == 1


@pytest.mark.parametrize("retry", [True, False], ids=["retry", "direct-consume"])
@pytest.mark.parametrize("change,code", [
    ("goal", "goal_out_of_scope"),
    ("workspace", "target_session_project_mismatch"),
    ("session", "target_session_project_mismatch"),
    ("secret", "secret_change_unapproved"),
    ("executor", "action_executor_not_connected"),
    ("paused", "delegations_paused"),
    ("expired", "delegation_expired"),
    ("revoked", "grant_revoked"),
])
def test_reserved_authority_changes_refund_once(change, code, retry):
    db = DelegationDB()
    ws = db.workspace()
    session, goal = db.session(ws), db.goal()
    secret = db.secret_card() if change == "secret" else None
    args = run(_reserve_target(db, TENANT, session, goal, secret=secret))
    if change == "goal":
        db.db.execute("UPDATE goals SET status='cancelled'")
    elif change == "workspace":
        db.db.execute("UPDATE chat_workspaces SET project_key='KIS'")
    elif change == "session":
        db.db.execute("UPDATE chat_sessions SET workspace_id=?", (db.workspace(project_key="KIS"),))
    elif change == "secret":
        db.db.execute("UPDATE agent_permission_requests SET approval_scope=?", ('{"scope":"single"}',))
    elif change == "executor":
        deleg.unregister_delegation_executor("approve_push")
    elif change == "expired":
        db.clock_now += 9 * 3600
    else:
        req = deleg.DelegationMutationIn(
            expected_version="1", action="pause" if change == "paused" else "revoke",
            id=db.db.execute("SELECT id FROM approval_delegation_grants").fetchone()[0] if change == "revoked" else None,
        )
        run(deleg.mutate_delegations(db, TENANT, HUMAN["user_id"], req))
    result = run(_retry_or_consume(db, args, retry))
    assert result["ok"] is False
    assert result["code"] == ("reservation_already_released" if change == "revoked" else code)
    run(_assert_released(db, args, code))


def test_consumed_replay_does_not_reexecute_after_target_change():
    db = DelegationDB()
    args = run(_reserve_target(db, TENANT, db.session(db.workspace()), db.goal()))
    assert run(_retry_or_consume(db, args, True))["idempotent_replay"] is True
    assert run(_retry_or_consume(db, args, False))["idempotent_replay"] is False
    db.db.execute("UPDATE goals SET status='cancelled'")
    for retry in (True, False):
        result = run(_retry_or_consume(db, args, retry))
        assert result["status"] == "consumed" and result["idempotent_replay"] is True
    assert db.db.execute("SELECT used_count, used_cost_usd FROM approval_delegation_grants").fetchone()[:] == (1, 2)
    assert [r["event_kind"] for r in db.audit_rows()].count("reservation_consumed") == 1


def test_settlement_over_limit_refunds_reservation():
    db = DelegationDB()
    args = run(_reserve_target(db, TENANT, db.session(db.workspace()), db.goal()))
    denied = run(deleg.consume_delegation(
        db, tenant_id=TENANT, idempotency_key="k", executor="worker", actual_cost_usd=2.01,
    ))
    assert denied["code"] == "cost_limit_exceeded"
    run(_assert_released(db, args, "cost_limit_exceeded"))


async def _pg_session(conn):
    tenant, ws, session = uuid4(), uuid4(), uuid4()
    await conn.execute("INSERT INTO tenants VALUES ($1)", tenant)
    await conn.execute("INSERT INTO chat_workspaces VALUES ($1, $2, 'WS', 'AADS')", ws, tenant)
    await conn.execute("INSERT INTO chat_sessions VALUES ($1, $2, $3, 'S')", session, tenant, ws)
    return tenant, ws, session


async def _pg_target(conn):
    tenant, _, session = await _pg_session(conn)
    goal = uuid4()
    await conn.execute("INSERT INTO goals VALUES ($1, $2, 'AADS', 'active')", goal, tenant)
    return await _reserve_target(conn, tenant, session, goal, expires_at=datetime.now(UTC) + timedelta(hours=1))


async def _pg_single_reference(c1, c2):
    import asyncpg

    for change in ("consume", "cancel", "expire", "revoke", "card_revoked", "card_expired"):
        tenant, ws, session = await _pg_session(c1)
        other_session, secret = uuid4(), uuid4()
        await c1.execute("INSERT INTO chat_sessions VALUES ($1, $2, $3, 'S2')", other_session, tenant, ws)
        await c1.execute(
            """INSERT INTO agent_permission_requests
               (id, tenant_id, action_type, gate_source, decision, decided_by, expires_at, approval_scope)
               VALUES ($1, $2, 'rotate_secret', 'secret_change', 'approved', $3,
                       clock_timestamp() + interval '1 hour', '{"scope":"single","project":"AADS","used":0}')""",
            secret, tenant, HUMAN["user_id"],
        )
        expires = datetime.now(UTC) + timedelta(hours=1)
        args = await _single_reference(c1, tenant, session, secret, expires_at=expires)
        state = await deleg.list_delegations(c1, tenant, HUMAN["user_id"])
        assert state["approved_secret_changes"] == [{"id": str(secret), "project": "AADS"}]
        other = await _single_reference(c1, tenant, other_session, secret, version=1, expires_at=expires)
        other["idempotency_key"] = "other"
        card = await c1.fetchrow("SELECT * FROM agent_permission_requests WHERE id=$1", secret)
        async with c1.transaction():
            first = await deleg.reserve_delegation(c1, **args)
            assert first["status"] == "reserved"
            assert (await deleg.list_delegations(c1, tenant, HUMAN["user_id"]))["approved_secret_changes"] == []
            if change == "consume":
                pending = asyncio.create_task(deleg.reserve_delegation(c2, **other))
                await _pg_wait_for_blocker(c1, c2, pending)
        if change == "consume":
            assert (await asyncio.wait_for(pending, timeout=5))["code"] == "single_reference_reuse"
            results = await asyncio.gather(
                _retry_or_consume(c1, args, False), _retry_or_consume(c2, args, False),
            )
            assert all(r["status"] == "consumed" for r in results)
            assert sorted(r["idempotent_replay"] for r in results) == [False, True]
            assert (await deleg.reserve_delegation(c2, **other))["code"] == "single_reference_reuse"
            assert await c1.fetchval(
                "SELECT sum(used_count) FROM approval_delegation_grants WHERE tenant_id=$1", tenant,
            ) == 1
            assert await c1.fetchval(
                "SELECT count(*) FROM approval_delegation_audit_logs "
                "WHERE tenant_id=$1 AND event_kind='reservation_consumed'", tenant,
            ) == 1
        elif change in ("card_revoked", "card_expired"):
            if change == "card_revoked":
                await c2.execute("UPDATE agent_permission_requests SET decision='revoked' WHERE id=$1", secret)
            else:
                await c2.execute("UPDATE agent_permission_requests SET expires_at=clock_timestamp() WHERE id=$1", secret)
            result = await _retry_or_consume(c1, args, False)
            assert result["code"] == "secret_change_unapproved"
            await _assert_released(c1, args, "secret_change_unapproved")
            assert not (await deleg.reserve_delegation(c2, **other))["ok"]
            continue
        else:
            if change == "cancel":
                result = await deleg.release_delegation(c2, tenant_id=tenant, idempotency_key="k", executor="worker")
                assert result["status"] == "released"
                reason = "cancelled"
            elif change == "expire":
                await c2.execute(
                    "UPDATE approval_delegation_grants SET expires_at=created_at + interval '1 microsecond' "
                    "WHERE id=$1", UUID(first["grant_id"]),
                )
                reason = "delegation_expired"
            else:
                revoke = deleg.DelegationMutationIn(expected_version="2", action="revoke", id=first["grant_id"])
                await deleg.mutate_delegations(c2, tenant, HUMAN["user_id"], revoke)
                reason = "grant_revoked"
            assert (await deleg.reserve_delegation(c2, **other))["status"] == "reserved"
            await _assert_released(c1, args, reason)
            with pytest.raises(asyncpg.UniqueViolationError):
                await c1.execute(
                    "UPDATE approval_delegation_reservations SET status='reserved' WHERE id=$1",
                    UUID(first["reservation_id"]),
                )
            assert (await _retry_or_consume(c2, other, False))["status"] == "consumed"
        assert await c1.fetchrow("SELECT * FROM agent_permission_requests WHERE id=$1", secret) == card


async def _pg_wait_for_blocker(blocker, waiter, pending):
    async with asyncio.timeout(5):
        while not await blocker.fetchval(
            "SELECT $1::int = ANY(pg_blocking_pids($2::int))", blocker.get_server_pid(), waiter.get_server_pid(),
        ):
            assert not pending.done()
            await asyncio.sleep(0.01)


async def _pg_revalidate_targets(c1, c2):
    # Independent tenants and reservations keep direct consumption independent of retry.
    for sql, code in (
        ("UPDATE goals SET status='cancelled' WHERE tenant_id=$1", "goal_out_of_scope"),
        ("UPDATE chat_workspaces SET project_key='KIS' WHERE tenant_id=$1", "target_session_project_mismatch"),
    ):
        for retry in (True, False):
            args = await _pg_target(c1)
            await c2.execute(sql, args["tenant_id"])
            assert (await deleg.reserve_delegation(c1, **{**args, "idempotency_key": "new"}))["code"] == code
            result = await _retry_or_consume(c1, args, retry)
            assert not result["ok"] and result["code"] == code
            await _assert_released(c1, args, code)

    args = await _pg_target(c1)
    results = await asyncio.wait_for(asyncio.gather(
        _retry_or_consume(c1, args, False), _retry_or_consume(c2, args, False),
    ), timeout=5)
    assert all(r["status"] == "consumed" for r in results)
    assert sorted(r["idempotent_replay"] for r in results) == [False, True]
    assert await c1.fetchval(
        "SELECT used_count FROM approval_delegation_grants WHERE tenant_id=$1", args["tenant_id"],
    ) == 1

    # Hold the writer's transaction open until PG confirms the consumer is waiting.
    for change, code in (
        ("move", "target_session_project_mismatch"),
        ("expire", "delegation_expired"),
        ("pause", "delegations_paused"),
        ("revoke", "grant_revoked"),
    ):
        args = await _pg_target(c1)
        tenant = args["tenant_id"]
        if change == "expire":
            await c1.execute(
                "UPDATE approval_delegation_grants SET expires_at=clock_timestamp() + interval '1 second' "
                "WHERE tenant_id=$1", tenant,
            )
        async with c2.transaction():
            if change == "move":
                await c2.execute("UPDATE chat_workspaces SET project_key='KIS' WHERE tenant_id=$1", tenant)
            elif change == "expire":
                await c2.fetchrow("SELECT id FROM goals WHERE tenant_id=$1 FOR UPDATE", tenant)
            else:
                grant_id = (await deleg.list_delegations(c2, tenant))["items"][0]["id"]
                req = deleg.DelegationMutationIn(
                    expected_version="1", action=change, id=grant_id if change == "revoke" else None,
                )
                await deleg.mutate_delegations(c2, tenant, HUMAN["user_id"], req)
            pending = asyncio.create_task(_retry_or_consume(c1, args, False))
            await _pg_wait_for_blocker(c2, c1, pending)
            if change == "expire":
                await asyncio.sleep(1.1)
        result = await asyncio.wait_for(pending, timeout=5)
        assert result["code"] == ("reservation_already_released" if change == "revoke" else code)
        await _assert_released(c1, args, code)


def test_isolated_pg_migration_idempotency_concurrency_and_check_constraints(monkeypatch):
    import asyncpg

    for key in tuple(os.environ):
        if key.startswith("PG") or key in ("DATABASE_URL", "DATABASE_DSN"):
            monkeypatch.delenv(key, raising=False)

    async def _exercise(params):
        c1 = await asyncpg.connect(**params)
        c2 = await asyncpg.connect(**params)
        try:
            await c1.execute(
                """
                CREATE TABLE tenants (id uuid PRIMARY KEY);
                CREATE TABLE chat_workspaces (id uuid PRIMARY KEY, tenant_id uuid NOT NULL, name text NOT NULL, project_key text);
                CREATE TABLE chat_sessions (id uuid PRIMARY KEY, tenant_id uuid NOT NULL, workspace_id uuid NOT NULL, title text);
                CREATE TABLE goals (id uuid PRIMARY KEY, tenant_id uuid NOT NULL, project text NOT NULL, status text NOT NULL DEFAULT 'active');
                CREATE TABLE agent_permission_requests (
                    id uuid PRIMARY KEY, tenant_id uuid NOT NULL, action_type text NOT NULL,
                    gate_source text NOT NULL, decision text NOT NULL, decided_by text,
                    expires_at timestamptz NOT NULL, approval_scope jsonb NOT NULL DEFAULT '{}'::jsonb,
                    max_executions int NOT NULL DEFAULT 1
                );
                """
            )
            migration_sql = MIGRATION_PATH.read_text(encoding="utf-8")
            # Apply migration TWICE to prove non-destructive idempotency on real PostgreSQL!
            await c1.execute(migration_sql)
            await c1.execute(migration_sql)

            t_id, ws_id, s_id = uuid4(), uuid4(), uuid4()
            await c1.execute("INSERT INTO tenants VALUES ($1)", t_id)
            await c1.execute("INSERT INTO chat_workspaces VALUES ($1, $2, 'WS', 'AADS')", ws_id, t_id)
            await c1.execute("INSERT INTO chat_sessions VALUES ($1, $2, $3, 'S')", s_id, t_id, ws_id)

            # DB CHECK constraint forbids 'change_policy' even via raw SQL!
            with pytest.raises(asyncpg.CheckViolationError):
                await c1.execute(
                    """INSERT INTO approval_delegation_grants
                           (tenant_id, ledger_version, project_key, session_ids, actions, expires_at, max_count, created_by)
                       VALUES ($1, 1, 'AADS', ARRAY[$2::uuid], ARRAY['change_policy'], clock_timestamp() + interval '1 hour', 1, 'ceo')""",
                    t_id, s_id,
                )

            # Concurrent expected_version='0' grant creation across two PG connections -> exactly 1 succeeds, 1 gets 409!
            exp = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
            req = deleg.DelegationMutationIn(
                expected_version="0", action="grant",
                grant=deleg.DelegationGrantIn(
                    project="AADS", session_ids=[str(s_id)], goal_id=None, actions=["approve_push"],
                    service=None, secret_change_id=None, retry_limit=0, cost_limit_usd=5,
                    models=[], expires_at=exp, max_count=1,
                ),
            )
            outcomes = await asyncio.gather(
                deleg.mutate_delegations(c1, t_id, "ceo", req),
                deleg.mutate_delegations(c2, t_id, "ceo", req),
                return_exceptions=True,
            )
            successes = [o for o in outcomes if isinstance(o, dict)]
            conflicts = [o for o in outcomes if isinstance(o, HTTPException) and o.status_code == 409]
            assert len(successes) == 1 and len(conflicts) == 1

            # Concurrent reserve race against max_count=1 across two PG connections -> 1 reserved, 1 count_exhausted!
            deleg.register_delegation_executor("approve_push", "runner_push_approver")
            r_a, r_b = await asyncio.gather(
                deleg.reserve_delegation(c1, tenant_id=t_id, idempotency_key="race-1", project="AADS", session_id=s_id, action="approve_push", executor="runner_push_approver", cost_usd=2),
                deleg.reserve_delegation(c2, tenant_id=t_id, idempotency_key="race-2", project="AADS", session_id=s_id, action="approve_push", executor="runner_push_approver", cost_usd=2),
            )
            assert sorted([r_a["ok"], r_b["ok"]]) == [False, True]
            loser = r_a if not r_a["ok"] else r_b
            assert loser["code"] == "count_exhausted"
            deleg.unregister_delegation_executor("approve_push", "runner_push_approver")
            await _pg_revalidate_targets(c1, c2)
            await asyncio.wait_for(_pg_single_reference(c1, c2), timeout=15)
        finally:
            await c1.close()
            await c2.close()

    with _disposable_postgres() as params:
        run(_exercise(params))
