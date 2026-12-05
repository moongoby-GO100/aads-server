"""급여 확정 취소와 근태 잠금·대량이체 상태 연동 회귀."""
import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import UUID

import asyncpg
import httpx
import pytest
from fastapi import FastAPI, HTTPException

os.environ.setdefault("JWT_SECRET_KEY", "test-only-secret-key-that-is-at-least-32-bytes-long")

from app.api import obys_finance as api
from app.core.obys_tenant import _is_tenant_scoped_path
from app.services import obys_attendance_month_close as attendance
from app.services import obys_payroll_bulk_transfer as transfer
from tests.unit.test_obys_attendance_month_close import DB as AttendanceDB
from tests.unit.test_obys_payroll_state_machine import ADMIN, EMPLOYEE, OTHER_ADMIN, TENANT, statement

svc = api.svc

STATEMENT_ID = "payroll-20261205"
PREVIOUS_ID = "payroll-20261204"
BUSINESS = "biz-mia"
MONTH = "2026-10"
PATH = f"/api/v1/yeoljeong-finance/payroll/{STATEMENT_ID}/unconfirm"
CONFIRMED_AT = "2026-11-05T09:00:00+09:00"
REASON = {"reason": "근태 수정"}


@pytest.fixture
def confirmed(monkeypatch, tmp_path):
    for env in ("OBYS_DATABASE_URL", "YEOLJEONG_FINANCE_DATABASE_URL"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(svc, "DATA_DIR", tmp_path)
    monkeypatch.setattr(svc, "UPLOAD_DIR", tmp_path / "uploads")
    row = statement(id=STATEMENT_ID, tenant_id=TENANT, employee_no="E-1", employee_birth_date="1990-01-01",
                    status="confirmed", confirmed_at=CONFIRMED_AT, confirmed_by=ADMIN["email"],
                    updated_at=CONFIRMED_AT, version=1, root_id=STATEMENT_ID, net_pay=2700000)
    save(row)
    return row


def save(*rows):
    svc._write_file_rows("payroll_statements", list(rows))


def stored(statement_id=STATEMENT_ID):
    return next(row for row in svc._read_file_rows("payroll_statements") if row["id"] == statement_id)


def audits():
    return {row["action"]: row for row in svc._read_file_rows(svc.EMPLOYMENT_AUDIT_LOG)}


def unconfirm(user=ADMIN, payload=REASON):
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    app.dependency_overrides[api.get_current_user] = lambda: user

    async def post():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post(PATH, json=payload)

    return asyncio.run(post())


def test_unconfirm_to_draft_with_audit_and_employee_visibility(confirmed):
    response = unconfirm(payload={"reason": "  근태 수정  "})
    assert response.status_code == 200, response.text
    draft = response.json()["statement"]
    assert draft == stored()
    assert response.json()["delivered_warning"] is False
    assert draft["status"] == "draft"
    assert "confirmed_by" not in draft and "confirmed_at" not in draft
    assert draft["unconfirmed_by"] == ADMIN["email"]
    assert draft["unconfirmed_at"] == draft["updated_at"] != CONFIRMED_AT
    assert draft["unconfirm_reason"] == "근태 수정"
    assert draft["net_pay"] == confirmed["net_pay"]
    assert svc.list_payroll(EMPLOYEE) == []
    event = audits()["payroll.unconfirmed"]
    assert event["resource_id"] == STATEMENT_ID
    assert event["details"]["reason"] == "근태 수정"
    assert event["details"]["net_pay"] == confirmed["net_pay"]
    assert event["details"]["previous_confirmed_at"] == CONFIRMED_AT


@pytest.mark.parametrize(("changes", "detail"), [
    ({"status": "paid"}, "지급 기록이 있어 확정 취소할 수 없습니다. 정정 명세로 처리하십시오"),
    ({"payout": {"amount": 0}}, "지급 기록이 있어 확정 취소할 수 없습니다. 정정 명세로 처리하십시오"),
    ({"payout_diff_resolution": {"method": "extra_pay"}}, "지급 기록이 있어"),
    ({"payout_diff_completions": [{"amount": 100}]}, "지급 기록이 있어"),
    ({"superseded_by": "payroll-new"}, "대체된 명세"),
    ({"status": "draft"}, "확정된 명세만"),
])
def test_unconfirm_invalid_state(confirmed, changes, detail):
    row = {**confirmed, **changes}
    save(row)
    response = unconfirm()
    assert response.status_code == 409
    assert detail in response.json()["detail"]
    assert stored() == row
    assert not audits()


@pytest.mark.parametrize("payload", [None, {}, {"reason": " "}, {"reason": " ㄱ  "}, {"reason": 12}])
def test_unconfirm_requires_reason(confirmed, payload):
    response = unconfirm(payload=payload)
    assert response.status_code == 400
    assert stored() == confirmed


@pytest.mark.parametrize(("user", "status"), [(OTHER_ADMIN, 404), (EMPLOYEE, 403)])
def test_unconfirm_permissions(confirmed, user, status):
    response = unconfirm(user)
    assert response.status_code == status
    assert stored() == confirmed


def test_unconfirm_rejects_admin_from_other_business(confirmed):
    svc._write_file_rows("employee_join_requests", [{
        "id": "join-admin", "email": ADMIN["email"], "tenant_id": TENANT,
        "status": "approved", "role": "admin", "business_id": "biz-junghwa",
    }])
    assert unconfirm().status_code == 403
    assert stored() == confirmed


def test_unlinked_statement_payment_and_unconfirmation_are_serialized(confirmed):
    save({**confirmed, "employee_email": None})

    def try_operation(operation, *args):
        try:
            return operation(*args)["status"]
        except HTTPException as exc:
            assert exc.status_code == 409
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        unconfirmed = pool.submit(try_operation, svc.unconfirm_payroll, STATEMENT_ID, REASON, ADMIN)
        paid = pool.submit(try_operation, svc.pay_payroll, STATEMENT_ID, ADMIN)
        states = unconfirmed.result(), paid.result()
    assert states in (("draft", None), (None, "paid"))
    assert stored()["status"] == next(state for state in states if state)


def test_unconfirm_tenant_gate_scopes_only_exact_post():
    assert _is_tenant_scoped_path(PATH, "POST")
    assert not _is_tenant_scoped_path(PATH, "GET")
    assert not _is_tenant_scoped_path(PATH + "/extra", "POST")


@pytest.mark.parametrize("superseded_by", [STATEMENT_ID, "another-version"])
def test_unconfirm_correction_only_restores_its_previous_version(confirmed, superseded_by):
    previous = {**confirmed, "id": PREVIOUS_ID, "root_id": PREVIOUS_ID,
                "superseded_by": superseded_by, "superseded_at": CONFIRMED_AT}
    correction = {**confirmed, "version": 2, "root_id": PREVIOUS_ID, "supersedes_id": PREVIOUS_ID}
    save(correction, previous)
    assert unconfirm().status_code == 200
    assert stored()["supersedes_id"] == PREVIOUS_ID
    assert stored()["status"] == "draft"
    restored = stored(PREVIOUS_ID)
    if superseded_by == STATEMENT_ID:
        assert restored["status"] == "confirmed"
        assert "superseded_by" not in restored and "superseded_at" not in restored
        event = audits()["payroll.supersede_reverted"]
        assert event["resource_id"] == PREVIOUS_ID
        assert event["details"]["previous_superseded_by"] == STATEMENT_ID
    else:
        assert restored == previous
        assert "payroll.supersede_reverted" not in audits()


@pytest.mark.parametrize("delivery_status", ["sent", "failed"])
def test_delivered_warning_and_history(confirmed, delivery_status):
    delivery = {"status": delivery_status, "pdf_sha256": "pdf-digest"}
    save({**confirmed, "deliveries": [delivery]})
    response = unconfirm()
    assert response.status_code == 200
    body = response.json()
    assert body["delivered_warning"] == (delivery_status == "sent")
    assert stored()["deliveries"] == [delivery]
    edit = svc.save_payroll(statement(id=STATEMENT_ID, employee_no="E-1", memo="근태 정정"), ADMIN)
    assert edit["deliveries"] == [delivery]
    assert edit["unconfirm_reason"] == REASON["reason"]
    if delivery_status == "sent":
        assert "이미 직원에게 발송" in body["warning"]
        assert audits()["payroll.unconfirmed"]["details"]["warning"] == body["warning"]


def test_attendance_edit_unlocked_after_unconfirm(confirmed):
    conn = AttendanceDB()

    def assert_editable():
        conn.payroll = [stored()]
        asyncio.run(attendance.assert_month_open(
            conn, BUSINESS, f"{MONTH}-10", tenant=TENANT, employee_emails=[EMPLOYEE["email"]],
        ))

    with pytest.raises(HTTPException, match="급여명세로 잠겨 있습니다"):
        assert_editable()
    assert unconfirm().status_code == 200
    assert_editable()


def test_bulk_transfer_excludes_unconfirmed_draft(confirmed, monkeypatch):
    monkeypatch.setattr(svc, "_db_business_tenant_matches", AsyncMock(return_value=True))
    monkeypatch.setattr(svc, "_run_db", asyncio.run)

    async def rows(tenant_id, business_id, month, include_draft):
        assert (tenant_id, business_id, month, include_draft) == (TENANT, BUSINESS, MONTH, False)
        return [{**stored(), "bank_name": "신한은행", "account_holder": "직원", "account_number": "000000004201"}]

    monkeypatch.setattr(transfer, "_fetch_rows", rows)
    assert len(transfer.load(ADMIN, BUSINESS, MONTH, include_draft=False).included) == 1
    assert unconfirm().status_code == 200
    preview = transfer.load(ADMIN, BUSINESS, MONTH, include_draft=False)
    assert not preview.included
    assert preview.excluded == [{"employee_name": confirmed["employee_name"], "reason": "초안 제외"}]


def test_db_unconfirm_writes_both_versions_in_one_transaction(confirmed, monkeypatch):
    target = {**confirmed, "supersedes_id": PREVIOUS_ID}
    previous = {**confirmed, "id": PREVIOUS_ID, "superseded_by": STATEMENT_ID, "superseded_at": CONFIRMED_AT}
    changes = {"status": "draft", "updated_at": CONFIRMED_AT, "unconfirmed_at": CONFIRMED_AT,
               "unconfirmed_by": ADMIN["email"], "unconfirm_reason": REASON["reason"]}

    class Connection:
        in_transaction = False
        committed = False
        writes = []

        @asynccontextmanager
        async def transaction(self):
            self.in_transaction = True
            try:
                yield
                self.committed = True
            finally:
                self.in_transaction = False

        async def fetch(self, sql, tenant, business, ids):
            assert self.in_transaction and "FOR UPDATE" in sql
            assert (tenant, business, ids) == (UUID(TENANT), BUSINESS, [STATEMENT_ID, PREVIOUS_ID])
            return [{**row, "statement_payload": row} for row in (target, previous)]

        async def execute(self, sql, statement_id, now, payload):
            assert self.in_transaction and "confirmed_at=NULL" in sql
            assert "statement_payload - 'confirmed_by' - 'confirmed_at'" in sql
            assert (statement_id, now.isoformat(), json.loads(payload)) == (STATEMENT_ID, CONFIRMED_AT, changes)
            self.writes.append(statement_id)

        async def fetchrow(self, sql, previous_id, target_id, now, updated_at):
            assert self.in_transaction and "statement_payload->>'superseded_by'=$2" in sql
            assert (previous_id, target_id, now.isoformat(), updated_at) == (PREVIOUS_ID, STATEMENT_ID, CONFIRMED_AT, CONFIRMED_AT)
            self.writes.append(previous_id)
            payload = {k: v for k, v in previous.items() if k not in ("superseded_by", "superseded_at")}
            return {**payload, "statement_payload": payload}

        async def close(self):
            assert not self.in_transaction

    conn = Connection()
    monkeypatch.setattr(asyncpg, "connect", AsyncMock(return_value=conn))
    before, restored = asyncio.run(svc._db_unconfirm_payroll(target, PREVIOUS_ID, changes))
    assert before["confirmed_at"] == CONFIRMED_AT
    assert restored["id"] == PREVIOUS_ID
    assert "superseded_by" not in restored
    assert conn.writes == [STATEMENT_ID, PREVIOUS_ID]
    assert conn.committed
