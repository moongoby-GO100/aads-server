"""급여 초안: 처리 안 된(pending) 근무·정정 신청이 있으면 409, DB 를 못 읽으면 503."""
import asyncio
import sys
import types

import pytest
from fastapi import HTTPException

from app.services import yeoljeong_finance_service as svc

USER = {"tenant_id": "fixture", "is_admin": True}
EMPLOYEE = {"id": "join-1", "email": "Staff@Example.test", "business_id": "biz-a"}
QUERIES: list[str] = []


def _req(kind="new_entry", business="biz-a", email="staff@example.test", status="pending", requested="2026-11-05", original=None):
    return {"kind": kind, "business_id": business, "employee_email": email, "status": status,
            "requested": {"work_date": requested}, "original": {"work_date": original} if original else {}}


def _install(monkeypatch, requests, fail=None, unavailable=False):
    """asyncpg.connect 를 가짜로 바꾸고, SQL 의 조건을 같은 의미로 파이썬에서 적용한다."""
    QUERIES.clear()

    class Conn:
        async def fetch(self, query, business_id, email, first, nxt):
            QUERIES.append(query)
            if fail:
                raise fail
            counts: dict[str, int] = {}
            for r in requests:
                inside = lambda v: bool(v) and first <= v < nxt  # noqa: E731
                if (r["business_id"] == business_id and r["employee_email"].lower() == email and r["status"] == "pending"
                        and (inside(r["requested"].get("work_date")) or inside(r["original"].get("work_date")))):
                    counts[r["kind"]] = counts.get(r["kind"], 0) + 1
            return [{"kind": k, "n": n} for k, n in counts.items()]

        async def close(self):
            pass

    async def connect(*a, **k):
        return Conn()

    monkeypatch.setitem(sys.modules, "asyncpg", types.SimpleNamespace(connect=connect))
    monkeypatch.setattr(svc, "_db_url", lambda: "postgresql://fixture")
    real = svc._payroll_pending_request_counts

    def counts_with_db(*args):
        # 신청 조회 구간에서만 DB 가 열려 있는 것처럼 둔다(직원 잠금 등 다른 경로는 파일 원장 유지).
        with monkeypatch.context() as scope:
            scope.setattr(svc, "_db_available", lambda: not unavailable)
            return real(*args)
    monkeypatch.setattr(svc, "_payroll_pending_request_counts", counts_with_db)
    monkeypatch.setattr(svc, "_payroll_month_confirmed", lambda *a: True)
    monkeypatch.setattr(svc, "_db_available", lambda: False)
    monkeypatch.setattr(svc, "_run_db", lambda coro: asyncio.new_event_loop().run_until_complete(coro))
    monkeypatch.setattr(svc, "_tenant_id", lambda user: "fixture")
    monkeypatch.setattr(svc, "_is_admin", lambda user: True)
    monkeypatch.setattr(svc, "_find_employee_record", lambda *a, **k: EMPLOYEE)
    monkeypatch.setattr(svc, "_record_business_id", lambda record: "biz-a")
    monkeypatch.setattr(svc, "_require_business_for_tenant", lambda business, user: business)
    monkeypatch.setattr(svc, "_read_hr", lambda *a: [])
    monkeypatch.setattr(svc, "_derive_current_employment", lambda *a, **k: {"employment": {"wage_type": "hourly", "wage": 10000}})
    monkeypatch.setattr(svc, "_payroll_attendance_rows", lambda *a: [
        {"id": "a1", "work_date": "2026-11-02", "worked_minutes": 60, "status": "approved"}])
    monkeypatch.setattr(svc, "_payroll_default_present_rows", lambda *a: [])
    monkeypatch.setattr(svc, "_save_payroll_record", lambda request, user, server_fields: ({**request, **server_fields}, True))
    monkeypatch.setattr(svc, "_audit_payroll", lambda *a: True)


def _draft():
    return svc.payroll_draft_from_attendance({"payroll_month": "2026-11", "employee_request_id": "join-1"}, USER)


def test_pending_new_entry_blocks_with_count(monkeypatch):
    _install(monkeypatch, [_req()])
    with pytest.raises(HTTPException) as err:
        _draft()
    assert err.value.status_code == 409
    assert "1건(근무 신청 1건, 정정 0건)" in err.value.detail
    assert "반영 또는 반려하십시오" in err.value.detail


def test_mixed_kinds_counted(monkeypatch):
    _install(monkeypatch, [_req(), _req(), _req("correction", requested="2026-11-09", original="2026-11-09")])
    with pytest.raises(HTTPException) as err:
        _draft()
    assert "3건(근무 신청 2건, 정정 1건)" in err.value.detail


def test_correction_moving_record_from_this_month_blocks(monkeypatch):
    _install(monkeypatch, [_req("correction", requested="2026-12-02", original="2026-11-30")])
    with pytest.raises(HTTPException) as err:
        _draft()
    assert err.value.status_code == 409
    assert "정정 1건" in err.value.detail


def test_email_case_insensitive(monkeypatch):
    _install(monkeypatch, [_req(email="STAFF@EXAMPLE.TEST")])
    with pytest.raises(HTTPException) as err:
        _draft()
    assert err.value.status_code == 409


@pytest.mark.parametrize("other", [
    _req(business="biz-b"),
    _req(email="other@example.test"),
    _req(requested="2026-10-31"),
    _req(requested="2026-12-01"),
    _req(status="approved"),
    _req(status="rejected"),
    _req(status="withdrawn"),
])
def test_unrelated_requests_do_not_block(monkeypatch, other):
    _install(monkeypatch, [other])
    assert _draft()["gross_pay"] == 10000


@pytest.mark.parametrize("mode", ["unavailable", "fetch_error"])
def test_unreadable_db_returns_503(monkeypatch, mode):
    _install(monkeypatch, [], fail=RuntimeError("down") if mode == "fetch_error" else None, unavailable=mode == "unavailable")
    with pytest.raises(HTTPException) as err:
        _draft()
    assert err.value.status_code == 503


def test_query_conditions(monkeypatch):
    _install(monkeypatch, [])
    _draft()
    sql = QUERIES[0]
    assert "business_id = $1" in sql
    assert "status = 'pending'" in sql
    assert "lower(employee_email) = $2" in sql
    assert "requested->>'work_date'" in sql and "original->>'work_date'" in sql
