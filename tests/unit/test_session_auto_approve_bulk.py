"""Exercise bulk general-unlimited auto-approve policy listing, Option 2 sensitive ban, R6 422/409, single expected_policy_id, locks, and disposable local-socket PG."""
from __future__ import annotations

import ast
import asyncio
import glob
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, Optional
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from app.services import session_auto_approve_bulk as bulk_svc
from app.services import session_auto_approve_policy as policy

TENANT = "00000000-0000-0000-0000-000000000001"
OTHER_TENANT = "00000000-0000-0000-0000-000000000002"
HUMAN = {"auth_type": "human_session", "user_id": "ceo-human", "is_admin": True}
NOW = 2000000000.0
LIST_URL = "/api/v1/chat/auto-approve-policies"
BULK_URL = "/api/v1/chat/auto-approve-policies/bulk"


def run(coro):
    return asyncio.run(coro)


class BulkDB:
    """SQLite adapter executing real PostgreSQL queries from bulk and single-session services."""

    def __init__(self):
        self.tx_now = self.clock_now = NOW
        self.db = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("now", 0, lambda: self.tx_now)
        self.db.create_function("clock_timestamp", 0, lambda: self.clock_now)
        self.db.create_function("gen_random_uuid", 0, lambda: str(uuid4()))
        self.db.create_function("hashtextextended", 2, lambda text, seed: hash((str(text), int(seed))))
        self.db.create_function("pg_advisory_xact_lock", 1, lambda _key: None)
        self.db.executescript(
            """
            CREATE TABLE chat_workspaces (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT NOT NULL, project_key TEXT);
            CREATE TABLE chat_sessions (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
                title TEXT, message_count INT DEFAULT 0, updated_at REAL
            );
            CREATE TABLE session_auto_approve_policies (
                id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()), tenant_id TEXT NOT NULL, session_id TEXT NOT NULL,
                enabled BOOL NOT NULL, expires_at REAL, max_count INT, used_count INT DEFAULT 0,
                excluded_categories TEXT NOT NULL, created_by TEXT NOT NULL, created_at REAL DEFAULT (now()),
                disabled_at REAL, disabled_reason TEXT, UNIQUE(tenant_id, session_id)
            );
            CREATE TABLE agent_permission_requests (
                id TEXT PRIMARY KEY, tenant_id TEXT, requested_by TEXT, decision TEXT, action_type TEXT,
                gate_source TEXT, risk_level TEXT, tier TEXT, approval_scope TEXT, action_summary TEXT DEFAULT 'ordinary',
                reason TEXT DEFAULT '', expires_at REAL, decided_by TEXT, decided_at REAL, updated_at REAL,
                created_at REAL DEFAULT (now())
            );
            CREATE TABLE chat_messages (
                session_id TEXT, tenant_id TEXT, role TEXT, content TEXT, intent TEXT, attachments TEXT, idempotency_key TEXT UNIQUE
            );
            CREATE TABLE chat_deferred_reactions (
                id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()), session_id TEXT, system_message TEXT, dedupe_key TEXT
            );
            """
        )
        self.lock = asyncio.Lock()
        self.transaction_owner = None
        self.query_count = 0
        self.executed_sql: list[str] = []
        self.advisory_lock_keys: list[str] = []
        self.fail_on_update_session: str | None = None
        self.race_insert_session: str | None = None
        self._race_inserted = False
        self.after_policy_lock_hook: Callable[[BulkDB], None] | None = None
        self._after_policy_lock_fired = False
        self.after_first_update_hook: Callable[[BulkDB], None] | None = None
        self._after_first_update_fired = False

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
                    values[f"p{idx}"] = json.dumps(arg)
                elif isinstance(arg, UUID):
                    values[f"p{idx}"] = str(arg)
                elif isinstance(arg, bool):
                    values[f"p{idx}"] = int(arg)
                else:
                    values[f"p{idx}"] = arg
        out = re.sub(r"::(?:uuid|int|text|jsonb|boolean)(?:\[\])?", "", out)
        out = out.replace("ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING", "ON CONFLICT (idempotency_key) DO NOTHING")
        out = out.replace("jsonb_set(approval_scope, '{approval_execution}', $5)", "json_set(approval_scope, '$.approval_execution', json($5))")
        out = out.replace("approval_scope - 'handoff_pipeline_target'", "json_remove(approval_scope, '$.handoff_pipeline_target')")
        out = out.replace("jsonb_set(CASE", "json_set(CASE").replace("'{policy_review}', $6", "'$.policy_review', json($6)")
        out = out.replace("->>'direct_allowed' = 'true'", "->>'direct_allowed' = 1")
        out = out.replace("clock_timestamp() + interval '1 second'", "(clock_timestamp() + 1.0)")
        out = out.replace("make_interval(hours => $4)", "($4 * 3600)")
        out = re.sub(r"\s+FOR\s+(?:UPDATE|SHARE)(?:\s+OF\s+\w+)?", "", out)
        out = re.sub(r"\$(\d+)", r":p\1", out)
        return out, values

    def _exec_raw(self, sql: str, args: tuple):
        self.query_count += 1
        self.executed_sql.append(sql)
        if "pg_advisory_xact_lock" in sql and args:
            self.advisory_lock_keys.append(str(args[0]))
        if (
            self.race_insert_session is not None
            and not self._race_inserted
            and "INSERT INTO session_auto_approve_policies" in sql
            and "ON CONFLICT (tenant_id, session_id) DO NOTHING" in sql
            and str(args[1]) == self.race_insert_session
        ):
            self._race_inserted = True
            self.db.execute(
                "INSERT INTO session_auto_approve_policies (id,tenant_id,session_id,enabled,expires_at,max_count,used_count,excluded_categories,created_by) VALUES (?,?,?,1,NULL,NULL,0,?,?)",
                (str(uuid4()), str(args[0]), self.race_insert_session, json.dumps(list(policy.DEFAULT_EXCLUSIONS)), "racer"),
            )
        if (
            self.fail_on_update_session is not None
            and "UPDATE session_auto_approve_policies" in sql
            and len(args) >= 2
            and str(args[1]) == self.fail_on_update_session
        ):
            raise RuntimeError("simulated mid-batch DB failure")
        translated, values = self._translate(sql, args)
        cur = self.db.execute(translated, values)
        if (
            self.after_policy_lock_hook is not None
            and not self._after_policy_lock_fired
            and "FROM session_auto_approve_policies" in sql
            and "FOR UPDATE" in sql
        ):
            self._after_policy_lock_fired = True
            self.after_policy_lock_hook(self)
        return cur

    @staticmethod
    def _hydrate(row: sqlite3.Row) -> dict:
        result = dict(row)
        if "excluded_categories" in result and isinstance(result["excluded_categories"], str):
            result["excluded_categories"] = json.loads(result["excluded_categories"])
        if "enabled" in result and result["enabled"] is not None:
            result["enabled"] = bool(result["enabled"])
        for key in ("expires_at", "created_at", "disabled_at", "server_now"):
            if isinstance(result.get(key), (int, float)):
                result[key] = datetime.fromtimestamp(result[key], UTC)
        return result

    async def execute(self, sql: str, *args):
        self._exec_raw(sql, args)

    async def fetchrow(self, sql: str, *args):
        await asyncio.sleep(0)
        row = self._exec_raw(sql, args).fetchone()
        hydrated = self._hydrate(row) if row is not None else None
        if (
            hydrated is not None
            and self.after_first_update_hook is not None
            and not self._after_first_update_fired
            and "UPDATE session_auto_approve_policies" in sql
        ):
            self._after_first_update_fired = True
            self.after_first_update_hook(self)
        return hydrated

    async def fetchval(self, sql: str, *args):
        row = await self.fetchrow(sql, *args)
        return next(iter(row.values())) if row else None

    async def fetch(self, sql: str, *args):
        await asyncio.sleep(0)
        return [self._hydrate(r) for r in self._exec_raw(sql, args).fetchall()]

    @asynccontextmanager
    async def transaction(self):
        task = asyncio.current_task()
        nested = self.transaction_owner is task
        if not nested:
            await self.lock.acquire()
            self.transaction_owner = task
            self._after_policy_lock_fired = False
            self._after_first_update_fired = False
            self._race_inserted = False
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

    def workspace(self, *, tenant=TENANT, name="[AADS] Main", project_key: str | None = "AADS") -> str:
        wid = str(uuid4())
        self.db.execute("INSERT INTO chat_workspaces (id, tenant_id, name, project_key) VALUES (?, ?, ?, ?)", (wid, tenant, name, project_key))
        return wid

    def session(self, workspace_id: str, *, tenant=TENANT, title: str | None = "Task", sid: str | None = None) -> str:
        sid = sid or str(uuid4())
        self.db.execute("INSERT INTO chat_sessions (id, tenant_id, workspace_id, title) VALUES (?, ?, ?, ?)", (sid, tenant, workspace_id, title))
        return sid

    def grant(
        self, session_id: str, *, tenant=TENANT, enabled=True, expires=NOW + 3600, max_count=20,
        used=0, excluded=None, created_by="ceo-human", disabled_reason=None,
    ) -> str:
        pid = str(uuid4())
        self.db.execute(
            "INSERT INTO session_auto_approve_policies (id,tenant_id,session_id,enabled,expires_at,max_count,used_count,excluded_categories,created_by,disabled_reason) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (pid, tenant, session_id, int(enabled), expires, max_count, used, json.dumps(list(policy.DEFAULT_EXCLUSIONS if excluded is None else excluded)), created_by, disabled_reason),
        )
        return pid

    def card(self, session_id: str, *, tenant=TENANT, action="read_file", gate="general", risk="low", scope=None) -> str:
        cid = str(uuid4())
        self.db.execute(
            "INSERT INTO agent_permission_requests (id,tenant_id,requested_by,decision,action_type,gate_source,risk_level,tier,approval_scope,expires_at) VALUES (?,?,?,'pending',?,?,?,'approve',?,?)",
            (cid, tenant, session_id, action, gate, risk, json.dumps(scope or {}), NOW + 86400),
        )
        return cid

    def policy_row(self, session_id: str, tenant=TENANT) -> dict | None:
        row = self.db.execute("SELECT * FROM session_auto_approve_policies WHERE tenant_id=? AND session_id=?", (tenant, session_id)).fetchone()
        return self._hydrate(row) if row is not None else None

    def card_row(self, card_id: str) -> dict:
        return dict(self.db.execute("SELECT * FROM agent_permission_requests WHERE id=?", (card_id,)).fetchone())


def load_handlers():
    names = {
        "SessionAutoApprovePolicyIn", "_auto_approve_session", "get_session_auto_approve_policy",
        "put_session_auto_approve_policy", "renew_session_auto_approve_policy", "delete_session_auto_approve_policy",
        "list_chat_auto_approve_policies", "bulk_update_chat_auto_approve_policies",
    }
    tree = ast.parse(Path("app/routers/chat.py").read_text())
    nodes = [n for n in tree.body if isinstance(n, (ast.ClassDef, ast.AsyncFunctionDef)) and n.name in names]
    for n in nodes:
        n.decorator_list = []

    def _dep():
        return None

    ns = {
        "HTTPException": HTTPException, "BaseModel": BaseModel, "Field": Field, "Literal": Literal,
        "List": list, "Optional": Optional, "Depends": Depends, "Query": Query, "UUID": UUID,
        "TenantContext": dict, "BulkAutoApprovePoliciesIn": bulk_svc.BulkAutoApprovePoliciesIn,
        "require_tenant_admin": lambda: None, "require_tenant_viewer": lambda: None, "require_tenant_member": _dep,
        "_NOT_FOUND": lambda name: HTTPException(status_code=404, detail=name),
        "_tenant_id": lambda ctx: ctx["tenant"]["id"], "_user_id": lambda ctx: ctx["user"]["user_id"], "__name__": __name__,
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "app/routers/chat.py", "exec", dont_inherit=True), ns)  # noqa: S102
    return ns


def build_client(monkeypatch, db: BulkDB, user: dict, *, tenant_id: str = TENANT, tenant_role: str = "admin"):
    import app.core.db_pool as pool

    h = load_handlers()
    ctx = {"tenant": {"id": tenant_id}, "user": user}

    async def session_detail(session_id, *, tenant_id):
        row = db.db.execute("SELECT id FROM chat_sessions WHERE id=? AND tenant_id=?", (str(session_id), str(tenant_id))).fetchone()
        return {"id": str(session_id)} if row else None

    h["svc"] = SimpleNamespace(get_session_detail=session_detail)
    monkeypatch.setattr(pool, "get_pool", lambda: db)
    app = FastAPI()

    async def admin_dep():
        if tenant_role != "admin":
            raise HTTPException(status_code=403, detail="Tenant admin role required")
        return ctx

    async def member_dep():
        if tenant_role not in {"admin", "member"}:
            raise HTTPException(status_code=403, detail="Tenant member role required")
        return ctx

    app.dependency_overrides[h["require_tenant_admin"]] = admin_dep
    app.dependency_overrides[h["require_tenant_viewer"]] = lambda: ctx
    app.dependency_overrides[h["require_tenant_member"]] = member_dep
    app.add_api_route(LIST_URL, h["list_chat_auto_approve_policies"], methods=["GET"])
    app.add_api_route(BULK_URL, h["bulk_update_chat_auto_approve_policies"], methods=["POST"])
    app.add_api_route("/api/v1/chat/sessions/{session_id}/auto-approve-policy", h["get_session_auto_approve_policy"], methods=["GET"])
    app.add_api_route("/api/v1/chat/sessions/{session_id}/auto-approve-policy", h["put_session_auto_approve_policy"], methods=["PUT"])
    app.add_api_route("/api/v1/chat/sessions/{session_id}/auto-approve-policy/renew", h["renew_session_auto_approve_policy"], methods=["POST"])
    app.add_api_route("/api/v1/chat/sessions/{session_id}/auto-approve-policy", h["delete_session_auto_approve_policy"], methods=["DELETE"])

    class Client:
        def request(self, method: str, url: str, **kw):
            async def send():
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
                    return await c.request(method, url, **kw)
            return run(send())

        def get(self, url, **kw):
            return self.request("GET", url, **kw)

        def post(self, url, **kw):
            return self.request("POST", url, **kw)

        def put(self, url, **kw):
            return self.request("PUT", url, **kw)

        def delete(self, url, **kw):
            return self.request("DELETE", url, **kw)

    return Client()


def _target(item: dict) -> dict:
    return {k: item[k] for k in ("session_id", "policy_id", "enabled", "used_count")}


def _body(action: str, targets: list[dict], *, scope="work", include_inactive=False, confirm_sensitive=False):
    return {
        "scope": scope, "action": action, "targets": targets,
        "include_inactive": include_inactive, "confirm_sensitive": confirm_sensitive,
    }


def test_permissions_require_tenant_admin_and_human_owner(monkeypatch):
    db = BulkDB()
    sid = db.session(db.workspace(project_key="AADS"))
    pid = db.grant(sid)
    payload = _body("disable", [{"session_id": sid, "policy_id": pid, "enabled": True, "used_count": 0}])

    member = build_client(monkeypatch, db, HUMAN, tenant_role="member")
    assert member.get(LIST_URL).status_code == 403
    assert member.post(BULK_URL, json=payload).status_code == 403

    for non_human in (
        {"auth_type": "agent", "user_id": "agent:1", "is_admin": True},
        {"auth_type": "session_token", "user_id": sid, "is_admin": True},
        {"auth_type": "human_session", "user_id": "system:svc", "is_admin": True},
        {"auth_type": "human_session", "user_id": "member", "is_admin": False},
    ):
        c = build_client(monkeypatch, db, non_human, tenant_role="admin")
        assert c.get(LIST_URL).status_code == 403
        assert c.post(BULK_URL, json=payload).status_code == 403
    assert db.policy_row(sid)["enabled"] is True


def test_scope_filtering_keyset_pagination_contract_and_side_effect_free(monkeypatch):
    db = BulkDB()
    ws_w1 = db.workspace(name="[AADS] Core", project_key="aads")
    ws_w2 = db.workspace(name="[KIS] Ops", project_key=" KIS ")
    ws_wn = db.workspace(name="General", project_key=None)
    ws_t1 = db.workspace(name="[TERM] 1", project_key="TERM")
    ws_t2 = db.workspace(name="[term] 2", project_key=" term ")
    ws_qa = db.workspace(name="[TEST] QA", project_key="Test")
    ws_other = db.workspace(tenant=OTHER_TENANT, name="[AADS] Foreign", project_key="AADS")

    work_sids = []
    for i in range(65):
        sid = db.session(ws_w1 if i % 3 == 0 else ws_w2 if i % 3 == 1 else ws_wn, title=f"W-{i}")
        work_sids.append(sid)
        if i == 0:
            db.grant(sid, enabled=True, expires=NOW - 10, max_count=20, used=1)
        elif i == 1:
            db.grant(sid, enabled=True, expires=NOW + 3600, max_count=20, used=20)
        elif i < 55:
            db.grant(sid, enabled=True, expires=NOW + 3600, max_count=50, used=2)

    term_sids = [db.session(ws_t1), db.session(ws_t2)]
    test_sids = [db.session(ws_qa)]
    foreign_sid = db.session(ws_other, tenant=OTHER_TENANT)
    db.grant(foreign_sid, tenant=OTHER_TENANT)
    c = build_client(monkeypatch, db, HUMAN)

    expected_keys = {
        "session_id", "title", "workspace_id", "workspace_name", "project_key",
        "policy_id", "enabled", "used_count", "expires_at", "max_count",
        "allowed_categories", "excluded_categories", "allow_any", "allowed_always_manual",
    }
    collected, after, pages = [], None, 0
    while True:
        db.query_count = 0
        res = c.get(f"{LIST_URL}?scope=work&limit=25" + (f"&after={after}" if after else ""))
        assert res.status_code == 200 and db.query_count == 1
        data = res.json()
        assert set(data.keys()) == {"items", "next_after"}
        for item in data["items"]:
            assert set(item.keys()) == expected_keys
        collected.extend(data["items"])
        pages += 1
        after = data["next_after"]
        if after is None:
            break

    assert pages == 3
    ids = [i["session_id"] for i in collected]
    assert ids == sorted(work_sids) and foreign_sid not in ids and set(ids).isdisjoint(term_sids + test_sids)

    by_id = {i["session_id"]: i for i in collected}
    assert by_id[work_sids[0]]["enabled"] is False and db.policy_row(work_sids[0])["enabled"] is True
    assert by_id[work_sids[1]]["enabled"] is False and db.policy_row(work_sids[1])["enabled"] is True
    assert by_id[work_sids[60]]["policy_id"] is None and by_id[work_sids[60]]["enabled"] is False
    assert [i["session_id"] for i in c.get(f"{LIST_URL}?scope=term").json()["items"]] == sorted(term_sids)
    assert [i["session_id"] for i in c.get(f"{LIST_URL}?scope=test").json()["items"]] == sorted(test_sids)

    bulk_targets = [_target(i) for i in collected[:55]]
    res = c.post(BULK_URL, json=_body("unlimited", bulk_targets, include_inactive=True))
    assert res.status_code == 200 and res.json() == {"changed": 55, "unchanged": 0}


def test_r6_inactive_422_vs_revoked_409_mixed_preservation_readonly_unset_and_no_retroactive(monkeypatch, caplog):
    """R6: inactive without consent -> 422 (even for revoked); revoked with include_inactive=True -> 409 & rollback; no retroactive execution."""
    db = BulkDB()
    ws = db.workspace(project_key="AADS")
    sid_med = db.session(ws)
    pid_med = db.grant(
        sid_med, expires=NOW + 3600, max_count=50, used=7,
        excluded=sorted((set(policy.SELECTABLE_CATEGORIES) - {"runner_push_only", "doc_draft", policy.GOAL_WORK_CATEGORY}) | {policy.OPT_IN_V2_MARKER, policy._GOAL_WORK_OPT_IN_MARKER}),
    )
    sid_leg = db.session(ws)
    pid_leg = db.grant(sid_leg, expires=NOW + 1800, max_count=20, used=3, excluded=[policy.OPT_IN_MARKER])
    sid_unl = db.session(ws)
    pid_unl = db.grant(sid_unl, expires=None, max_count=None, used=4, excluded=sorted(set(policy.SELECTABLE_CATEGORIES) | {policy.OPT_IN_V2_MARKER}))
    sid_unset = db.session(ws)
    sid_dis = db.session(ws)
    pid_dis = db.grant(sid_dis, enabled=False, expires=NOW + 3600, max_count=20, used=2, disabled_reason="manual")
    sid_exp = db.session(ws)
    pid_exp = db.grant(sid_exp, enabled=True, expires=NOW - 5, max_count=20, used=1)
    sid_exh_swept = db.session(ws)
    pid_exh_swept = db.grant(sid_exh_swept, enabled=False, expires=NOW + 3600, max_count=20, used=20, disabled_reason="count_exhausted")
    p_unset_card, p_act_card = db.card(sid_unset), db.card(sid_med)

    c = build_client(monkeypatch, db, HUMAN)
    items = c.get(f"{LIST_URL}?scope=work").json()["items"]
    by_id = {i["session_id"]: i for i in items}
    for item in items:
        assert not any(cat.startswith("opt_in:") for cat in item["excluded_categories"])

    # Every inactive kind (unset, manually revoked, expired, swept count_exhausted) MUST return 422 when include_inactive=False.
    for s in (sid_unset, sid_dis, sid_exp, sid_exh_swept):
        assert c.post(BULK_URL, json=_body("unlimited", [_target(by_id[s])], include_inactive=False)).status_code == 422

    all_targets = [_target(by_id[s]) for s in (sid_med, sid_leg, sid_unl, sid_unset, sid_dis, sid_exp, sid_exh_swept)]
    assert c.post(BULK_URL, json=_body("unlimited", all_targets, include_inactive=False)).status_code == 422
    assert db.policy_row(sid_unset) is None and db.policy_row(sid_med)["id"] == pid_med

    # With include_inactive=True, manually revoked sid_dis MUST return 409 and roll back the entire batch.
    caplog.set_level(logging.INFO, logger=bulk_svc.__name__)
    assert c.post(BULK_URL, json=_body("unlimited", all_targets, include_inactive=True)).status_code == 409
    assert db.policy_row(sid_dis)["id"] == pid_dis and db.policy_row(sid_med)["id"] == pid_med
    assert db.policy_row(sid_unset) is None and db.policy_row(sid_exh_swept)["id"] == pid_exh_swept

    valid_targets = [t for t in all_targets if t["session_id"] != sid_dis]
    res = c.post(BULK_URL, json=_body("unlimited", valid_targets, include_inactive=True))
    assert res.status_code == 200 and res.json() == {"changed": 5, "unchanged": 1}
    assert db.policy_row(sid_unl)["id"] == pid_unl

    r_med, r_leg, r_swept = db.policy_row(sid_med), db.policy_row(sid_leg), db.policy_row(sid_exh_swept)
    assert r_med["id"] != pid_med and r_med["used_count"] == 7 and r_med["expires_at"] is None and r_med["max_count"] is None
    assert r_leg["id"] != pid_leg and r_leg["excluded_categories"] == [policy.OPT_IN_MARKER] and r_leg["used_count"] == 3
    assert r_swept["id"] != pid_exh_swept and r_swept["enabled"] is True and r_swept["disabled_reason"] is None and r_swept["used_count"] == 20
    assert db.policy_row(sid_exp)["id"] != pid_exp and db.policy_row(sid_exp)["enabled"] is True

    # Unset session became read-only unlimited; pre-existing pending cards were NOT retroactively approved.
    assert run(policy.apply_policy(db, db.card(sid_unset, action="read_file"), TENANT, sid_unset))["decision"] == "approved"
    assert run(policy.apply_policy(db, db.card(sid_unset, action="db_safe_write"), TENANT, sid_unset)) is None
    assert db.card_row(p_unset_card)["decision"] == "pending" and db.card_row(p_act_card)["decision"] == "pending"
    assert db.db.execute("SELECT count(*) FROM chat_deferred_reactions").fetchone()[0] == 0

    logs = [r.getMessage() for r in caplog.records if "session_auto_approve_bulk_audit " in r.getMessage()]
    assert len(logs) == 1 and "opt_in:" not in logs[0]
    audit = json.loads(logs[0].split("session_auto_approve_bulk_audit ", 1)[1])
    assert audit["actor"] == "ceo-human" and audit["changed"] == 5 and audit["unchanged"] == 1


@pytest.mark.parametrize(
    "option",
    [
        {"allowed_opt_in": ["production_deploy"]},
        {"allowed_opt_in": ["db_write"]},
        {"allowed_opt_in": ["live_trading"]},
        {"allowed_opt_in": ["cost_over_5"]},
        {"allowed_opt_in": ["external_send"]},
        {"allowed_opt_in": [policy.GOAL_STATE_CATEGORY]},
        {"allow_all": True},
        {"allow_any": True},
        *({"allowed_always_manual": [key]} for key in policy._ALWAYS_MANUAL_CATEGORIES),
        {"allow_all": True, "allow_any": True, "allowed_always_manual": list(policy._ALWAYS_MANUAL_CATEGORIES)},
    ],
)
def test_option2_forbids_sensitive_policy_unlimited_conversion_even_with_confirm_sensitive(monkeypatch, option):
    """Option 2: Sensitive permissions cannot be converted to unlimited via bulk general policy (422), and mixed batches roll back."""
    db = BulkDB()
    ws = db.workspace(project_key="AADS")
    sid_gen = db.session(ws, sid="00000000-0000-0000-0000-000000000010")
    sid_sens = db.session(ws, sid="00000000-0000-0000-0000-000000000020")
    pid_gen = db.grant(sid_gen, expires=NOW + 3600, max_count=20, used=1)
    c = build_client(monkeypatch, db, HUMAN)

    single_url = f"/api/v1/chat/sessions/{sid_sens}/auto-approve-policy"
    limits = [
        {"hours": None, "max_count": 20},
        {"hours": 1, "max_count": None},
        {"hours": None, "max_count": None},
    ]
    for unbounded in limits:
        assert c.put(single_url, json={**option, **unbounded}).status_code == 422
    assert db.policy_row(sid_sens) is None

    created = c.put(single_url, json={**option, "hours": 1, "max_count": 20})
    assert created.status_code == 200
    pid_sens = created.json()["policy_id"]
    assert pid_sens == created.json()["id"]
    assert created.json()["supports_unlimited_extended"] is False
    before = db.policy_row(sid_sens)
    for unbounded in limits:
        rejected = c.put(single_url, json={**option, **unbounded, "expected_policy_id": pid_sens})
        assert rejected.status_code == 422
        assert db.policy_row(sid_sens) == before

    by_id = {i["session_id"]: i for i in c.get(LIST_URL).json()["items"]}
    t_gen, t_sens = _target(by_id[sid_gen]), _target(by_id[sid_sens])

    for confirm in (False, True):
        r_single = c.post(BULK_URL, json=_body("unlimited", [t_sens], confirm_sensitive=confirm))
        assert r_single.status_code == 422
        assert r_single.json()["detail"] == rejected.json()["detail"]
        r_mixed = c.post(BULK_URL, json=_body("unlimited", [t_gen, t_sens], confirm_sensitive=confirm))
        assert r_mixed.status_code == 422
        assert db.policy_row(sid_gen)["id"] == pid_gen and db.policy_row(sid_gen)["max_count"] == 20
        assert db.policy_row(sid_sens)["id"] == pid_sens and db.policy_row(sid_sens)["max_count"] == 20

    # Bulk disable IS permitted on sensitive policies (revocation).
    dis = c.post(BULK_URL, json=_body("disable", [t_sens]))
    assert dis.status_code == 200 and dis.json() == {"changed": 1, "unchanged": 0}
    assert db.policy_row(sid_sens)["enabled"] is False and db.policy_row(sid_sens)["disabled_reason"] == "manual"
    assert c.put(single_url, json={**option, "expected_policy_id": pid_sens}).status_code == 409
    assert c.post(single_url + "/renew").status_code == 200


def test_single_get_policy_id_and_put_expected_policy_id_optimistic_concurrency(monkeypatch):
    """Single GET exposes policy_id; single PUT enforces expected_policy_id (null vs uuid vs omitted)."""
    db = BulkDB()
    sid = db.session(db.workspace(project_key="AADS"))
    c = build_client(monkeypatch, db, HUMAN)
    url = f"/api/v1/chat/sessions/{sid}/auto-approve-policy"

    unset_get = c.get(url)
    assert unset_get.status_code == 200 and unset_get.json()["policy_id"] is None

    # Wrong expected_policy_id on unset session -> 409.
    assert c.put(url, json={"hours": 1, "max_count": 20, "expected_policy_id": str(uuid4())}).status_code == 409
    assert db.policy_row(sid) is None

    # expected_policy_id=None on unset session -> 200.
    first = c.put(url, json={"hours": 1, "max_count": 20, "expected_policy_id": None})
    assert first.status_code == 200
    pid1 = first.json()["policy_id"]
    assert pid1 and first.json()["id"] == pid1 and c.get(url).json()["policy_id"] == pid1

    # Stale expected_policy_id=None when row now exists -> 409.
    assert c.put(url, json={"hours": 8, "max_count": 50, "expected_policy_id": None}).status_code == 409
    assert db.policy_row(sid)["id"] == pid1

    # Matching expected_policy_id=pid1 -> 200 and rotates policy_id.
    second = c.put(url, json={"hours": 8, "max_count": 50, "expected_policy_id": pid1})
    assert second.status_code == 200
    pid2 = second.json()["policy_id"]
    assert pid2 != pid1

    # Stale pid1 now fails with 409; omitted expected_policy_id remains backward-compatible.
    assert c.put(url, json={"hours": 24, "max_count": 100, "expected_policy_id": pid1}).status_code == 409
    third = c.put(url, json={"hours": 24, "max_count": 100})
    assert third.status_code == 200 and third.json()["policy_id"] != pid2

    old_id = c.get(url).json()["policy_id"]
    old_target = _target(c.get(LIST_URL).json()["items"][0])
    deleted = c.delete(url)
    assert deleted.status_code == 200 and deleted.json()["enabled"] is False
    new_id = deleted.json()["policy_id"]
    assert new_id != old_id and c.get(url).json()["policy_id"] == new_id
    card = db.card(sid)
    assert c.put(url, json={"expected_policy_id": old_id}).status_code == 409
    assert c.post(BULK_URL, json=_body("unlimited", [old_target], include_inactive=True)).status_code == 409
    assert db.policy_row(sid)["enabled"] is False and db.card_row(card)["decision"] == "pending"
    assert c.put(url, json={"expected_policy_id": new_id}).json()["enabled"] is True


def test_mid_batch_revocation_race_cross_tenant_exhaustion_and_rollback(monkeypatch):
    db = BulkDB()
    ws_w, ws_t, ws_o = db.workspace(project_key="AADS"), db.workspace(project_key="TERM"), db.workspace(tenant=OTHER_TENANT, project_key="AADS")
    s1 = db.session(ws_w, sid="00000000-0000-0000-0000-000000000101")
    s2 = db.session(ws_w, sid="00000000-0000-0000-0000-000000000102")
    st = db.session(ws_t, sid="00000000-0000-0000-0000-000000000103")
    so = db.session(ws_o, tenant=OTHER_TENANT, sid="00000000-0000-0000-0000-000000000104")
    p1 = db.grant(s1, used=1)
    db.grant(s2, used=1)
    pt, po = db.grant(st), db.grant(so, tenant=OTHER_TENANT)
    c = build_client(monkeypatch, db, HUMAN)

    # Mid-batch manual revocation after s1 UPDATE -> 409 and s1 rolled back!
    snap = {i["session_id"]: i for i in c.get(LIST_URL).json()["items"]}
    db.after_first_update_hook = lambda d: d.db.execute(
        "UPDATE session_auto_approve_policies SET enabled=0, disabled_reason='manual' WHERE session_id=?", (s2,),
    )
    assert c.post(BULK_URL, json=_body("unlimited", [_target(snap[s1]), _target(snap[s2])])).status_code == 409
    db.after_first_update_hook = None
    assert db.policy_row(s1)["id"] == p1 and db.policy_row(s1)["max_count"] == 20 and db.policy_row(s2)["enabled"] is True

    # Mid-flight count consumption/exhaustion between GET and POST -> 409 and s1 untouched!
    db.db.execute("UPDATE session_auto_approve_policies SET used_count=20 WHERE session_id=?", (s2,))
    assert c.post(BULK_URL, json=_body("unlimited", [_target(snap[s1]), _target(snap[s2])], include_inactive=True)).status_code == 409
    db.db.execute("UPDATE session_auto_approve_policies SET used_count=1 WHERE session_id=?", (s2,))
    assert db.policy_row(s1)["id"] == p1

    # Cross-tenant & TERM scope targets -> 409 without leaking tenant info, and s1 rolled back.
    r_o = c.post(BULK_URL, json=_body("unlimited", [_target(snap[s1]), {"session_id": so, "policy_id": po, "enabled": True, "used_count": 0}]))
    assert r_o.status_code == 409 and "tenant" not in r_o.text.lower() and db.policy_row(s1)["id"] == p1
    assert c.post(BULK_URL, json=_body("unlimited", [_target(snap[s1]), {"session_id": st, "policy_id": pt, "enabled": True, "used_count": 0}])).status_code == 409

    # Concurrent insert race on unset session -> 409 and s1 rolled back!
    su = db.session(ws_w, sid="00000000-0000-0000-0000-000000000105")
    db.race_insert_session = su
    r_race = c.post(BULK_URL, json=_body("unlimited", [_target(snap[s1]), {"session_id": su, "policy_id": None, "enabled": False, "used_count": 0}], include_inactive=True))
    db.race_insert_session = None
    assert r_race.status_code == 409 and db.policy_row(s1)["id"] == p1 and db.policy_row(su) is None


def test_per_write_clock_expiry_advisory_lock_order_and_strict_validation(monkeypatch):
    db = BulkDB()
    ws = db.workspace(project_key="AADS")
    s_a = db.session(ws, sid="00000000-0000-0000-0000-000000000301")
    s_b = db.session(ws, sid="00000000-0000-0000-0000-000000000302")
    p_a = db.grant(s_a, expires=NOW + 3600, max_count=20, used=1)
    p_b = db.grant(s_b, expires=NOW + 2.0, max_count=20, used=1)
    c = build_client(monkeypatch, db, HUMAN)

    items = {i["session_id"]: i for i in c.get(LIST_URL).json()["items"]}
    # Reverse input order -> advisory locks must still run in sorted UUID order before FOR UPDATE.
    targets_rev = [_target(items[s_b]), _target(items[s_a])]
    db.advisory_lock_keys.clear()
    db.after_first_update_hook = lambda d: setattr(d, "clock_now", NOW + 1.5)  # < 1s left on s_b -> 409
    assert c.post(BULK_URL, json=_body("unlimited", targets_rev)).status_code == 409
    db.after_first_update_hook = None
    assert db.advisory_lock_keys == [policy._policy_lock_key(TENANT, s_a), policy._policy_lock_key(TENANT, s_b)]
    assert db.policy_row(s_a)["id"] == p_a and db.policy_row(s_b)["id"] == p_b

    db.clock_now = NOW
    bt = _target(items[s_a])
    bb = _body("disable", [bt])
    for bad in (
        {**bb, "unexpected": True}, {**bb, "targets": [{**bt, "extra": 1}]}, {**bb, "targets": [bt, bt]},
        {**bb, "targets": []}, {**bb, "include_inactive": "true"}, {**bb, "confirm_sensitive": 1},
        {**bb, "targets": [{**bt, "enabled": "true"}]}, {**bb, "targets": [{**bt, "used_count": True}]},
        {**bb, "targets": [{**bt, "used_count": -1}]}, {**bb, "scope": "term"}, {**bb, "action": "enable"},
    ):
        assert c.post(BULK_URL, json=bad).status_code == 422
    too_many = [{"session_id": str(uuid4()), "policy_id": None, "enabled": False, "used_count": 0} for _ in range(501)]
    assert c.post(BULK_URL, json={**bb, "targets": too_many}).status_code == 422


class _PgHookConn:
    def __init__(self, conn, *, on_fetch=None, on_fetchrow=None):
        self._conn = conn
        self._on_fetch = on_fetch
        self._on_fetchrow = on_fetchrow

    def __getattr__(self, name):
        return getattr(self._conn, name)

    async def fetch(self, sql, *args, **kw):
        rows = await self._conn.fetch(sql, *args, **kw)
        if self._on_fetch is not None:
            await self._on_fetch(sql, args, rows)
        return rows

    async def fetchrow(self, sql, *args, **kw):
        row = await self._conn.fetchrow(sql, *args, **kw)
        if self._on_fetchrow is not None:
            await self._on_fetchrow(sql, args, row)
        return row


def _find_pg_tool(name: str) -> str | None:
    direct = shutil.which(name)
    if direct:
        return direct
    matches = sorted(glob.glob(f"/usr/lib/postgresql/*/bin/{name}"), reverse=True)
    return matches[0] if matches else None


def _reject_external_pg_dsn():
    for forbidden in ("AADS_ISOLATED_PG_DSN", "AADS_TEST_PG_DSN"):
        if forbidden in os.environ:
            raise ValueError("External PostgreSQL DSN is forbidden")


@contextmanager
def _disposable_postgres():
    """Start only a private, unprivileged, local-Unix-socket PostgreSQL cluster; never accept external DSNs."""
    _reject_external_pg_dsn()
    initdb = _find_pg_tool("initdb")
    pg_ctl = _find_pg_tool("pg_ctl")
    if not initdb or not pg_ctl:
        pytest.skip("disposable PostgreSQL requires local initdb and pg_ctl")
    prefix: list[str] = []
    target_uid = os.geteuid()
    if target_uid == 0:
        setpriv = shutil.which("setpriv")
        if not setpriv:
            pytest.skip("disposable PostgreSQL as root requires setpriv to drop privileges")
        target_uid = 65534
        prefix = [setpriv, "--reuid=65534", "--regid=65534", "--clear-groups"]
    with tempfile.TemporaryDirectory(prefix="aads-pg-") as root:
        os.chmod(root, 0o700)
        if os.geteuid() == 0:
            os.chown(root, target_uid, target_uid)
        data = Path(root) / "data"
        socket = Path(root) / "socket"
        socket.mkdir(mode=0o700)
        if os.geteuid() == 0:
            os.chown(socket, target_uid, target_uid)
        pg_bindir = str(Path(initdb).parent)
        env = {"PATH": f"{pg_bindir}:{os.defpath}", "HOME": root, "LANG": "C", "LC_ALL": "C"}

        def call(*args):
            return subprocess.run(
                [*prefix, *args], env=env, capture_output=True,
                text=True, timeout=30, check=True,
            )

        call(initdb, "-D", str(data), "-U", "aads_test", "-A", "trust", "--no-instructions")
        start_attempted = False
        pid = None
        try:
            start_attempted = True
            call(
                pg_ctl, "-D", str(data), "-l", str(Path(root) / "server.log"), "-w", "start",
                "-o", f"-c listen_addresses= -c unix_socket_directories={socket} -c unix_socket_permissions=0700 -c port=5432",
            )
            lines = (data / "postmaster.pid").read_text().splitlines()
            pid = int(lines[0])
            sock = socket / ".s.PGSQL.5432"
            if (
                len(lines) < 6 or lines[1] != str(data) or lines[4] != str(socket) or lines[5] != ""
                or data.stat().st_uid != target_uid or target_uid == 0
                or socket.stat().st_uid != target_uid or stat.S_IMODE(socket.stat().st_mode) != 0o700
                or not stat.S_ISSOCK(sock.stat().st_mode) or sock.stat().st_uid != target_uid
                or str(data) not in Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode()
            ):
                raise RuntimeError("disposable PostgreSQL unprivileged/local-socket isolation verification failed")
            yield {
                "host": str(socket), "port": 5432, "user": "aads_test", "database": "postgres",
                "password": "", "passfile": str(Path(root) / "no-pgpass"), "ssl": False, "timeout": 5,
            }
        finally:
            if start_attempted:
                try:
                    lines = (data / "postmaster.pid").read_text().splitlines()
                    if pid is None:
                        pid = int(lines[0])
                    cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode()
                    if int(lines[0]) == pid and lines[1] == str(data) and str(data) in cmdline:
                        call(pg_ctl, "-D", str(data), "-m", "fast", "-w", "stop")
                except (OSError, ValueError, IndexError):
                    pass


def test_external_pg_dsn_rejected_without_connect(monkeypatch):
    import asyncpg

    calls = []
    monkeypatch.setattr(asyncpg, "connect", lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setenv("AADS_ISOLATED_PG_DSN", "postgresql://invalid.example/forbidden")
    with pytest.raises(ValueError, match="forbidden"), _disposable_postgres():
        pass
    assert calls == []


def test_isolated_pg_two_conn_serialization_expiry_and_option2_sensitive_ban(monkeypatch):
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
                CREATE TABLE chat_workspaces (id uuid PRIMARY KEY, tenant_id uuid NOT NULL, name text NOT NULL, project_key text);
                CREATE TABLE chat_sessions (id uuid PRIMARY KEY, tenant_id uuid NOT NULL, workspace_id uuid NOT NULL, title text, message_count int DEFAULT 0, updated_at timestamptz);
                CREATE TABLE session_auto_approve_policies (
                    id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL, session_id uuid NOT NULL,
                    enabled boolean NOT NULL DEFAULT false, expires_at timestamptz, max_count int,
                    used_count int NOT NULL DEFAULT 0, excluded_categories text[] NOT NULL,
                    created_by text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
                    disabled_at timestamptz, disabled_reason text, UNIQUE (tenant_id, session_id)
                );
                CREATE TABLE agent_permission_requests (
                    id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL, requested_by text NOT NULL,
                    decision text NOT NULL DEFAULT 'pending', action_type text NOT NULL DEFAULT 'read_file',
                    gate_source text NOT NULL DEFAULT 'general', risk_level text NOT NULL DEFAULT 'low',
                    tier text NOT NULL DEFAULT 'approve', approval_scope jsonb NOT NULL DEFAULT '{}'::jsonb,
                    action_summary text NOT NULL DEFAULT '', reason text NOT NULL DEFAULT '',
                    expires_at timestamptz NOT NULL DEFAULT now() + interval '1 hour',
                    decided_by text, decided_at timestamptz, updated_at timestamptz, created_at timestamptz NOT NULL DEFAULT now()
                );
                CREATE TABLE chat_messages (
                    id uuid PRIMARY KEY DEFAULT gen_random_uuid(), session_id uuid, tenant_id uuid,
                    role text, content text, intent text, attachments jsonb, idempotency_key text UNIQUE
                );
                """
            )
            t_id, ws_id = uuid4(), uuid4()
            s_a, s_b, s_c = sorted((uuid4(), uuid4(), uuid4()), key=str)
            await c1.execute("INSERT INTO chat_workspaces VALUES ($1, $2, 'Work', 'AADS')", ws_id, t_id)
            for s in (s_a, s_b, s_c):
                await c1.execute("INSERT INTO chat_sessions (id, tenant_id, workspace_id, title) VALUES ($1, $2, $3, 'S')", s, t_id, ws_id)

            # Concurrent unset bulk + single put_policy serialization via advisory lock -> loser gets 409.
            in_bulk = asyncio.Event()
            release_bulk = asyncio.Event()

            async def _pause_on_lock(sql, _args, _row):
                if "FROM session_auto_approve_policies" in sql and "FOR UPDATE" in sql and not in_bulk.is_set():
                    in_bulk.set()
                    await release_bulk.wait()

            unset_req = bulk_svc.BulkAutoApprovePoliciesIn(
                scope="work", action="unlimited", include_inactive=True,
                targets=[bulk_svc.BulkAutoApproveTargetIn(session_id=s_a, policy_id=None, enabled=False, used_count=0)],
            )
            t_bulk = asyncio.create_task(bulk_svc.bulk_update_auto_approve_policies(_PgHookConn(c1, on_fetch=_pause_on_lock), t_id, "ceo", unset_req))
            await asyncio.wait_for(in_bulk.wait(), timeout=5)
            t_put = asyncio.create_task(policy.put_policy(c2, t_id, s_a, "ceo", enabled=True, hours=1, max_count=20, excluded_categories=[], expected_policy_id=None))
            await asyncio.sleep(0.2)
            assert not t_put.done()
            release_bulk.set()
            assert await asyncio.wait_for(t_bulk, timeout=5) == {"changed": 1, "unchanged": 0}
            with pytest.raises(HTTPException) as exc_put:
                await asyncio.wait_for(t_put, timeout=5)
            assert exc_put.value.status_code == 409

            # Mid-loop real PG clock expiry between s_a UPDATE and s_b UPDATE -> 409 & s_a rolled back!
            await policy.put_policy(c1, t_id, s_a, "ceo", enabled=True, hours=1, max_count=20, excluded_categories=[])
            await c1.execute(
                "INSERT INTO session_auto_approve_policies (tenant_id, session_id, enabled, expires_at, max_count, used_count, excluded_categories, created_by) "
                "VALUES ($1, $2, true, clock_timestamp() + interval '2 seconds', 20, 0, $3::text[], 'ceo')",
                t_id, s_b, list(policy.DEFAULT_EXCLUSIONS),
            )
            listed = {i["session_id"]: i for i in (await bulk_svc.list_auto_approve_policies(c1, t_id, scope="work"))["items"]}
            before_a = await c1.fetchrow("SELECT id::text, max_count FROM session_auto_approve_policies WHERE tenant_id=$1 AND session_id=$2", t_id, s_a)
            slept_once = False

            async def _sleep_after_first_update(sql, _args, _row):
                nonlocal slept_once
                if "UPDATE session_auto_approve_policies" in sql and not slept_once:
                    slept_once = True
                    await asyncio.sleep(2.2)

            exp_req = bulk_svc.BulkAutoApprovePoliciesIn(
                scope="work", action="unlimited", include_inactive=False,
                targets=[
                    bulk_svc.BulkAutoApproveTargetIn(session_id=s_a, policy_id=UUID(listed[str(s_a)]["policy_id"]), enabled=True, used_count=0),
                    bulk_svc.BulkAutoApproveTargetIn(session_id=s_b, policy_id=UUID(listed[str(s_b)]["policy_id"]), enabled=True, used_count=0),
                ],
            )
            with pytest.raises(HTTPException) as exc_exp:
                await bulk_svc.bulk_update_auto_approve_policies(_PgHookConn(c1, on_fetchrow=_sleep_after_first_update), t_id, "ceo", exp_req)
            assert exc_exp.value.status_code == 409
            after_a = await c1.fetchrow("SELECT id::text, max_count FROM session_auto_approve_policies WHERE tenant_id=$1 AND session_id=$2", t_id, s_a)
            assert after_a["id"] == before_a["id"] and after_a["max_count"] == 20

            # Sensitive policy rejected with 422 even with confirm_sensitive=True on real PG.
            g_hi = await policy.put_policy(c1, t_id, s_c, "ceo", enabled=True, hours=1, max_count=20, excluded_categories=[], allowed_opt_in=["db_write"])
            hi_target = [bulk_svc.BulkAutoApproveTargetIn(session_id=s_c, policy_id=UUID(g_hi["policy_id"]), enabled=True, used_count=0)]
            with pytest.raises(HTTPException) as exc_hi:
                await bulk_svc.bulk_update_auto_approve_policies(
                    c1, t_id, "ceo",
                    bulk_svc.BulkAutoApprovePoliciesIn(scope="work", action="unlimited", targets=hi_target, confirm_sensitive=True),
                )
            assert exc_hi.value.status_code == 422

            # A PUT waiting behind a revocation must compare against the committed replacement ID.
            async with c1.transaction():
                revoked = await policy.delete_policy(c1, t_id, s_c)
                assert revoked["policy_id"] != g_hi["policy_id"]
                stale = asyncio.create_task(policy.put_policy(
                    c2, t_id, s_c, "ceo", enabled=True, hours=1, max_count=20,
                    excluded_categories=[], allowed_opt_in=["db_write"], expected_policy_id=g_hi["policy_id"],
                ))
                async with asyncio.timeout(5):
                    while not await c1.fetchval(
                        "SELECT $1::int = ANY(pg_blocking_pids($2::int))", c1.get_server_pid(), c2.get_server_pid(),
                    ):
                        assert not stale.done()
                        await asyncio.sleep(0.01)
            with pytest.raises(HTTPException) as stale_error:
                await asyncio.wait_for(stale, timeout=5)
            assert stale_error.value.status_code == 409
            assert not (await policy.read_policy(c1, t_id, s_c))["enabled"]
        finally:
            await c1.close()
            await c2.close()

    with _disposable_postgres() as params:
        run(_exercise(params))
