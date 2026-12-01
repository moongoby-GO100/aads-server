"""출퇴근 기록 직원 이름 결정 — 승인 직원 → JWT name → 이메일 앞부분."""
import asyncio

from app.api import obys_workspaces as api


class _Conn:
    def __init__(self, rosters):
        self.rosters = rosters  # {(business_id, email): name}
        self.calls = []

    async def fetchrow(self, sql, business_id, email):
        self.calls.append((sql, business_id, email))
        name = self.rosters.get((business_id, email))
        return {"employee_name": name} if name is not None else None


def _name(conn, user, business="b1"):
    identity = {"email": user["email"].lower()}
    return asyncio.run(api._clock_employee_name(conn, business, identity, user))


def test_roster_name_wins():
    conn = _Conn({("b1", "bjyj0205@x.com"): "김영주"})
    assert _name(conn, {"email": "BJYJ0205@x.com", "name": "jwt"}) == "김영주"
    assert conn.calls[0][0] is api.ABSENCE_EMPLOYEE_ROSTER_SQL


def test_jwt_name_when_no_roster():
    assert _name(_Conn({}), {"email": "a@x.com", "name": "홍길동"}) == "홍길동"


def test_email_local_when_nothing():
    assert _name(_Conn({}), {"email": "bjyj0205@x.com"}) == "bjyj0205"


def test_other_business_roster_not_used():
    conn = _Conn({("b2", "a@x.com"): "타사직원"})
    assert _name(conn, {"email": "a@x.com"}, business="b1") == "a"
    assert conn.calls[0][1] == "b1"


# ── 보정 스크립트 ──────────────────────────────────────────
import importlib.util
import pathlib

import pytest

from app.services import obys_collection_core as core

_spec = importlib.util.spec_from_file_location(
    "fix_pwa_name", pathlib.Path(__file__).resolve().parents[2] / "scripts" / "fix_obys_pwa_employee_name.py")
fix = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fix)


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _FixConn:
    def __init__(self, rows, tenant="safe"):
        self.rows, self.executed, self.select_args, self.tenant = rows, [], None, tenant

    def transaction(self):
        return _Tx()

    async def fetch(self, sql, *args):
        if sql.startswith("SELECT id::text"):
            return [{"id": bid, "tenant_id": self.tenant} for bid in args[0]]
        self.select_args = args
        ids, blocked_b = set(args[0]), set(args[1])
        return [r for r in self.rows if r["business_id"] in ids and r["business_id"] not in blocked_b]

    async def fetchrow(self, sql, bid, email):
        return {"employee_name": "김영주"}

    async def execute(self, sql, *args):
        self.executed.append(args)


def _row(bid):
    return {"id": f"id-{bid}", "business_id": bid, "employee_email": "a@x.com", "employee_name": "a"}


def test_script_requires_business_id():
    with pytest.raises(ValueError):
        fix.validate_business_ids([])
    with pytest.raises(SystemExit):
        fix.main([])


def test_script_rejects_railon_business():
    railon = sorted(core.blocked_businesses())[0]
    with pytest.raises(ValueError):
        fix.validate_business_ids(["b1", railon])
    with pytest.raises(SystemExit):
        fix.main(["--business-id", railon])


def test_script_sql_excludes_blocked_and_limits_scope():
    for sql in (fix.SELECT_SQL, fix.UPDATE_SQL):
        assert "= ANY(" in sql and "<> ALL(" in sql
    assert "tenant_id" in fix.SELECT_SQL and "tenant_id" in fix.UPDATE_SQL


def test_script_rejects_blocked_tenant_before_select():
    conn = _FixConn([_row("b1")], tenant=sorted(core.blocked_tenants())[0])
    with pytest.raises(ValueError, match="테넌트"):
        asyncio.run(fix.run(False, ["b1"], connection=conn))
    assert conn.select_args is None and not conn.executed


def test_script_rejects_unknown_tenant():
    conn = _FixConn([], tenant=None)
    with pytest.raises(ValueError, match="확인할 수 없습니다"):
        asyncio.run(fix.run(False, ["b1"], connection=conn))


def test_script_skips_rows_outside_given_business_and_railon():
    railon = sorted(core.blocked_businesses())[0]
    conn = _FixConn([_row("b1"), _row("b2"), _row(railon)])
    assert asyncio.run(fix.run(False, ["b1"], connection=conn)) == 1
    assert conn.executed == []  # dry-run 은 쓰지 않음
    conn.executed.clear()
    assert asyncio.run(fix.run(True, ["b1"], connection=conn)) == 1
    assert [a[0] for a in conn.executed] == ["id-b1"]
    assert conn.select_args[2] == sorted(core.blocked_tenants())
