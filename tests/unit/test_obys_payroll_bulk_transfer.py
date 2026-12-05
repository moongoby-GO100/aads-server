import json
import os
from io import BytesIO
from urllib.parse import unquote
from uuid import UUID

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

os.environ.setdefault("JWT_SECRET_KEY", "test-only-secret-key-that-is-at-least-32-bytes-long")

from app.api import obys_finance as api  # noqa: E402
from app.services import obys_payroll_bulk_transfer as transfer  # noqa: E402

TENANT = "dc31d5aa-e924-47be-876f-befda3f683d0"
OTHER_TENANT = "16d2bed6-1247-4638-8827-df41584b5cd0"
MONTH = "2026-11"
PATH = "/api/v1/yeoljeong-finance/payroll/bulk-transfer"
FAKE_ACCOUNT = "0000-0000-4201"
BUSINESSES = {"biz-mia", "biz-junghwa", "biz-sungshin"}


def user(tenant=TENANT, **fields):
    return {
        "tenant_id": tenant,
        "current_membership": {"tenant_id": tenant, "status": "active"},
        "email": "test-owner@example.invalid",
        "user_role": "admin",
        **fields,
    }


def client(actor):
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    app.dependency_overrides[api.get_current_user] = lambda: actor
    return TestClient(app)


def statement(name, *, status="confirmed", amount=120000, **fields):
    return {
        "id": name,
        "employee_name": name,
        "employee_email": f"{name}@example.invalid",
        "net_pay": amount,
        "status": status,
        "payroll_month": MONTH,
        "deleted_at": None,
        "superseded_by": "",
        **fields,
    }


@pytest.fixture
def storage(monkeypatch):
    statements = [
        statement("확정"),
        statement("초안", status="draft", amount=80000),
        statement("완료", status="paid"),
        statement("이전", superseded_by="확정"),
        statement("삭제", deleted_at="2026-12-01"),
        statement("이전달", payroll_month="2026-10"),
        statement("영원", amount=0),
        statement("마스킹"),
        statement("미등록"),
        statement("알수없는은행"),
    ]
    contracts = {
        "확정": (" 신한 은행 ", "=가짜 예금주", FAKE_ACCOUNT),
        "초안": ("IBK기업은행", "가짜 예금주", "000000004202"),
        "마스킹": ("신한", "마스킹", "0000-0000-420x1*"),
        "알수없는은행": ("알수없음", "가짜 예금주", "000000004203"),
    }
    audit = []

    class Connection:
        async def fetchval(self, sql, business_id, tenant_id):
            assert "yeoljeong_business_tenant_mapping" in sql
            return tenant_id == UUID(TENANT) and business_id in BUSINESSES

        async def fetch(self, sql, tenant_id, business_id, month, include_draft):
            assert tenant_id == UUID(TENANT) and business_id in BUSINESSES
            for predicate in (
                "p.tenant_id = $1 AND p.business_id = $2 AND p.payroll_month = $3",
                "p.deleted_at IS NULL",
                "NULLIF(p.statement_payload->>'superseded_by', '') IS NULL",
                "p.net_pay > 0",
                "p.status IN ('confirmed', 'draft', 'paid')",
                "c.tenant_id = p.tenant_id AND c.business_id = p.business_id",
                "lower(c.employee_email) = lower(p.employee_email)",
                "c.deleted_at IS NULL",
                "ORDER BY c.updated_at DESC, c.id DESC",
                "LIMIT 1",
            ):
                assert predicate in sql
            rows = []
            for row in statements:
                if row["deleted_at"] or row["superseded_by"] or row["payroll_month"] != month:
                    continue
                if row["net_pay"] <= 0 or row["status"] not in {"confirmed", "draft", "paid"}:
                    continue
                fields = (None, None, None)
                if row["status"] == "confirmed" or (include_draft and row["status"] == "draft"):
                    fields = contracts.get(row["id"], fields)
                rows.append({
                    **row, **dict(zip(("bank_name", "account_holder", "account_number"), fields, strict=True)),
                })
            return rows

        async def close(self):
            pass

    async def connect(*_args, **_kwargs):
        return Connection()

    async def insert_audit(**entry):
        audit.append(entry)
        return entry

    monkeypatch.setattr(api.svc, "_db_url", lambda: "postgres://unit-test.invalid/db")
    monkeypatch.setattr(api.svc, "_db_insert_employment_audit", insert_audit)
    monkeypatch.setattr(asyncpg, "connect", connect)
    return audit


@pytest.mark.parametrize(
    ("business_id", "template", "headers", "filename", "account"),
    [
        ("biz-mia", "shinhan", ("이체금액", "예금주명", "메모"), "미아_202611_신한", FAKE_ACCOUNT),
        ("biz-junghwa", "ibk", ("입금액", "예금주", "CMS코드"), "중화_202611_기업", "000000004201"),
        ("biz-sungshin", "ibk", ("입금액", "예금주", "CMS코드"), "성신_202611_기업", "000000004201"),
    ],
)
def test_workbook_and_audit(storage, business_id, template, headers, filename, account):
    params = {"business_id": business_id, "month": MONTH}
    with client(user()) as http:
        preview = http.get(PATH + "/preview", params=params).json()
        assert preview["template"] == template
        assert preview["verified"] is False
        assert storage == []
        response = http.get(PATH, params=params)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert unquote(response.headers["Content-Disposition"]) == (
        f"attachment; filename*=UTF-8''급여대량이체_{filename}.xlsx"
    )
    book = load_workbook(BytesIO(response.content))
    sheet, notes = book.worksheets
    assert [cell.value for cell in sheet[1]] == [
        "입금은행", "입금계좌번호", headers[0], headers[1], "받는분통장표시", "내통장표시", headers[2],
    ]
    assert [(sheet[key].value, sheet[key].number_format, sheet[key].data_type) for key in ("A2", "B2")] == [
        ("088", "@", "s"), (account, "@", "s"),
    ]
    assert sheet["C2"].value == preview["total_amount"] == 120000
    assert sheet["C2"].data_type == "n" and sheet["C2"].number_format == "0"
    assert sheet["D2"].value == "=가짜 예금주" and sheet["D2"].data_type == "s"
    assert sheet["E2"].value == filename.split("_")[0] + "11월급여"
    assert sheet["F2"].value == "확정11월급여"
    assert sheet["G2"].value is None
    assert notes.title == "확인사항" and notes["A1"].value == transfer.SAMPLE_WARNING
    assert dict(notes.values)["합계 금액"] == preview["total_amount"]
    assert dict(notes.values)["생성 시각(KST)"].endswith("+09:00")
    assert "000000004201" not in str(list(notes.values)) and FAKE_ACCOUNT not in str(list(notes.values))
    assert len(storage) == 1
    entry = storage[0]
    assert entry["action"] == "payroll.bulk_transfer.export" and entry["business_id"] == business_id
    assert entry["details"] == {
        "tenant_id": TENANT, "month": MONTH, "count": 1, "total_amount": 120000, "include_draft": False,
    }
    assert FAKE_ACCOUNT not in json.dumps(entry) and "000000004201" not in json.dumps(entry)


@pytest.mark.parametrize("draft", [False, True])
def test_preview_filters_and_redacts(storage, draft):
    with client(user()) as http:
        response = http.get(PATH + "/preview", params={
            "business_id": "biz-mia", "month": MONTH, "include_draft": draft,
        })
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    result = response.json()
    included = result["included"]
    assert [row["employee_name"] for row in included] == (["확정", "초안"] if draft else ["확정"])
    assert included[0] == {
        "employee_name": "확정", "bank_name": "신한 은행", "account_last4": "4201", "amount": 120000,
    }
    assert result["count"] == (2 if draft else 1)
    assert result["total_amount"] == (200000 if draft else 120000)
    excluded = {"완료": "지급완료", "마스킹": "계좌 미등록", "미등록": "계좌 미등록", "알수없는은행": "은행코드 미확인"}
    if not draft:
        excluded["초안"] = "초안 제외"
    assert {row["employee_name"]: row["reason"] for row in result["excluded"]} == excluded
    for account in (FAKE_ACCOUNT, "000000004201", "000000004202"):
        assert account not in response.text
    assert storage == []


@pytest.mark.parametrize(
    ("name", "code"),
    [(" KB ", "004"), ("카카오뱅크", "090"), ("새마을금고", "045"), ("IBK기업은행", "003"), ("SC 제일 은행", "023")],
)
def test_bank_name_normalization(name, code):
    assert transfer.bank_code(name) == code


@pytest.mark.parametrize("suffix", ["", "/preview"])
def test_business_and_role_isolation(storage, monkeypatch, suffix):
    params = {"business_id": "biz-mia", "month": MONTH}

    def employee_rows(_name, actor):
        return [{
            "email": actor["email"], "status": "approved", "role": actor["test_role"], "business_id": "biz-junghwa",
        }]

    monkeypatch.setattr(api.svc, "_read_hr", employee_rows)
    for role in ("employee", "manager", "admin"):
        with client(user(user_role="", is_admin=True, test_role=role)) as http:
            assert http.get(PATH + suffix, params=params).status_code == 403
    with client(user(OTHER_TENANT)) as http:
        result = http.get(PATH + suffix, params=params)
        assert result.status_code == 403
        assert result.json()["detail"] == "테넌트에 귀속되지 않은 사업자입니다"
    assert storage == []


def test_memo_overrides_and_invalid_parameters(storage):
    with client(user()) as http:
        params = {"business_id": "biz-mia", "month": MONTH}
        response = http.get(PATH, params={
            **params, "include_draft": "true", "recipient_memo": "123456789", "sender_memo": "=1234567890",
        })
        assert http.get(PATH, params={**params, "business_id": "biz-other"}).status_code == 422
        assert http.get(PATH, params={**params, "month": "2026-13"}).status_code == 422
    assert response.status_code == 200
    sheet = load_workbook(BytesIO(response.content)).worksheets[0]
    assert sheet["E2"].value == "1234567"
    assert sheet["F2"].value == "=123456789" and sheet["F2"].data_type == "s"
    assert sum(cell.value for cell in sheet["C"][1:]) == 200000
    assert len(storage) == 1 and storage[0]["details"]["include_draft"] is True


def test_audit_failure_blocks_download(storage, monkeypatch):
    async def fail_audit(**_entry):
        return None

    monkeypatch.setattr(api.svc, "_db_insert_employment_audit", fail_audit)
    with client(user()) as http:
        response = http.get(PATH, params={"business_id": "biz-mia", "month": MONTH})
    assert response.status_code == 503
    assert "Content-Disposition" not in response.headers
    assert FAKE_ACCOUNT not in response.text
