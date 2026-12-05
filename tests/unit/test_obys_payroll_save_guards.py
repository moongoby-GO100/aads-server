"""급여명세 저장 가드 — DB 무결성 위반 은폐 방지, 4대보험 지급항목 자동 채움."""
import asyncio
import os

import pytest
from fastapi import HTTPException

os.environ.setdefault("JWT_SECRET_KEY", "test-only-secret-key-that-is-at-least-32-bytes-long")

from app.api import obys_finance as api

svc = api.svc
TENANT = "15055cac-71b0-45ec-b714-7093dde189ff"
ADMIN = {"email": "owner@example.com", "is_admin": True, "tenant_id": TENANT,
         "current_membership": {"tenant_id": TENANT, "status": "active"}}
EMAIL = "member@example.com"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for name in ("OBYS_DATABASE_URL", "YEOLJEONG_FINANCE_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OBYS_UPLOAD_ROOT", str(tmp_path / "upload-root"))
    monkeypatch.setattr(svc, "DATA_DIR", tmp_path / "data")
    svc._write("employee_join_requests", [{
        "id": "join-1", "name": "가입 직원", "email": EMAIL, "tenant_id": TENANT, "business_id": "biz-1",
        "branch": "본점", "status": "approved",
    }])


def payload(**extra):
    base = {"employee_email": EMAIL, "employee_name": "가입 직원", "business_id": "biz-1", "branch": "본점",
            "payroll_month": "2026-09", "pay_date": "2026-09-25", "employment_tax_type": "four_insurance",
            "gross_pay": 1_000_000, "taxable_pay": 800_000, "non_tax_meal_allowance": 200_000, "meal_provision": "cash_no_meal"}
    base.update(extra)
    return base


def test_four_insurance_total_only_fills_pay_items():
    saved, _ = svc._save_payroll_record(payload(), ADMIN)
    items = saved["pay_items"]
    assert [i["code"] for i in items] == ["base", "meal"]
    assert sum(i["amount"] for i in items) == saved["gross_pay"] == 1_000_000
    assert items[1]["amount"] == 200_000
    from app.services.yeoljeong_payroll_pdf import wage_statement_required_errors
    assert not [e for e in wage_statement_required_errors(saved) if "구성항목" in e]


def test_freelancer_not_filled():
    saved, _ = svc._save_payroll_record(
        payload(employment_tax_type="freelancer_33", non_tax_meal_allowance=0, taxable_pay=1_000_000), ADMIN)
    assert not saved.get("pay_items")


def test_db_integrity_violation_not_404(monkeypatch):
    import asyncpg

    class Conn:
        async def fetchval(self, *a):
            return True

        async def execute(self, *a):
            raise asyncpg.NotNullViolationError("null value in column employee_email")

        async def close(self):
            pass

    async def connect(*a, **k):
        return Conn()

    monkeypatch.setattr(asyncpg, "connect", connect)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(svc._db_upsert_ledger("payroll_statements", {"id": "x", "employee_email": ""}))
    assert exc.value.status_code == 409
    monkeypatch.setattr(svc, "_db_available", lambda: True)
    monkeypatch.setattr(svc, "_db_url", lambda: "postgresql://x")
    with pytest.raises(HTTPException) as exc2:
        svc._write_hr_record("payroll_statements", {"id": "x", "tenant_id": TENANT, "employee_email": ""}, ADMIN)
    assert exc2.value.status_code == 409
