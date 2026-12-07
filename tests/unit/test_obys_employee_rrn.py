import asyncio
import base64
import hashlib
import json
import os
import subprocess
from datetime import date
from io import BytesIO
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

os.environ.setdefault("JWT_SECRET_KEY", "test-only-secret-key-that-is-at-least-32-bytes-long")

from app.api import obys_finance as api
from app.services import obys_resident_number as rrn

svc = api.svc
RRN = "900101-1234567"
MASK = "900101-1******"
TENANT = "15055cac-71b0-45ec-b714-7093dde189ff"
OTHER_TENANT = "2a1b3c4d-0000-4000-8000-000000000001"
def user(email, role, tenant=TENANT):
    return {"email": email, "tenant_id": tenant, "tenant_role": role,
            "current_membership": {"tenant_id": tenant, "status": "active", "role": role}}


OWNER = user("owner@example.com", "owner")
EMPLOYEE = user("staff@example.com", "member")
REQUEST_ID = "join-staff-001"
BASE = "/api/v1/yeoljeong-finance"
DETAIL = f"{BASE}/employees/approved/{REQUEST_ID}/resident-number"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(svc, "DATA_DIR", tmp_path)
    monkeypatch.setattr(svc, "_db_available", lambda: False)
    monkeypatch.setenv("OBYS_VAULT_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("OBYS_UPLOAD_ROOT", str(tmp_path / "uploads"))
    svc._write_hr_record("employee_join_requests", {
        "id": REQUEST_ID, "name": "테스트 직원", "email": EMPLOYEE["email"],
        "address": "서울", "phone": "010-1234-5678", "birth_date": "1980-01-01",
        "status": "approved", "tenant_id": TENANT, "business_id": "biz-mia",
        "branch": "열정국밥_미아점",
    }, OWNER)
    return tmp_path


async def request(user, method, path, **options):
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    app.dependency_overrides[api.get_current_user] = lambda: user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.request(method, path, **options)


def contract_payload(**overrides):
    return {
        "employee_request_id": REQUEST_ID, "business_id": "biz-mia", "branch": "열정국밥_미아점",
        "employee_resident_no": RRN,
        "contract_type": "regular", "employment_tax_type": "four_insurance",
        "start_date": "2026-07-22", "contract_date": "2026-07-22", "wage_type": "monthly",
        "wage": 2800000, "workplace": "미아점", "job_description": "매장 운영",
        "work_time": "09:00-18:00", "rest_time": "12:00-13:00", "weekly_hours": "주 40시간",
        "work_days": "주 5일", "holidays": "매주 일요일", "pay_date": "매월 10일",
        "pay_method": "계좌이체", "wage_composition": "기본급 및 법정수당",
        "overtime_terms": "사전 승인 및 법정 가산수당", "leave_terms": "법정 연차유급휴가",
        "insurance_terms": "4대보험 법정 기준 적용", **overrides,
    }


@pytest.mark.parametrize(("digit", "century"), [(d, 1800) for d in "90"] + [
    (d, 1900) for d in "1256"
] + [(d, 2000) for d in "3478"])
def test_century_and_both_input_formats(digit, century):
    compact = f"010228{digit}000000"
    assert rrn.parse(compact) == (compact[:6] + "-" + compact[6:], date(century + 1, 2, 28))


@pytest.mark.parametrize("value", ["000229-1000000", "010229-3000000", "000000-3000000",
                                  "000229-300000", "000229-a000000", "０００２２９-3000000", None])
def test_invalid_number_does_not_echo_input(value):
    with pytest.raises(HTTPException) as error:
        rrn.parse(value)
    assert error.value.status_code == 400
    assert "13자리" in error.value.detail


@pytest.mark.asyncio
async def test_contract_and_employee_storage_redact_plaintext(store, caplog):
    saved = await request(OWNER, "POST", f"{BASE}/contracts", json=contract_payload(employee_birth_date="2015-05-05"))
    assert saved.status_code == 200, saved.text
    contract = saved.json()["contract"]
    assert contract["employee_birth_date"] == "1990-01-01"
    assert contract["resident_no_masked"] == MASK
    assert contract["contract_show_full_rrn"] is True
    profile = (await request(OWNER, "GET", f"{BASE}/employees/approved")).json()["employees"][0]
    assert profile["birth_date"] == "1990-01-01" and profile["resident_no_masked"] == MASK
    assert "resident_no_enc" not in saved.text and "resident_no_enc" not in profile
    for ledger in ("contracts", "employee_join_requests"):
        record = svc._read_file_rows(ledger)[0]
        payload = json.dumps(svc._db_payload_record(ledger, record))
        assert RRN not in payload and RRN.replace("-", "") not in payload
        assert rrn.decrypt(record["resident_no_enc"]) == RRN
        assert RRN not in (store / (ledger + ".json")).read_text()
    assert RRN not in caplog.text
    assert svc._payroll_employee_identity(profile)["resident_no_masked"] == MASK
    again = await request(OWNER, "POST", f"{BASE}/contracts", json=contract_payload(id=contract["id"], employee_resident_no=""))
    assert again.status_code == 200
    assert again.json()["contract"]["resident_no_masked"] == MASK


@pytest.mark.asyncio
async def test_plaintext_duplicate_and_invalid_json_never_echo_number(store):
    duplicate = await request(OWNER, "POST", f"{BASE}/contracts", json=contract_payload(memo=RRN))
    malformed = await request(OWNER, "POST", f"{BASE}/contracts", content=json.dumps([RRN]))
    assert duplicate.status_code == malformed.status_code == 400
    assert RRN not in duplicate.text + malformed.text
    assert not svc._read_file_rows("contracts")


@pytest.mark.parametrize("key", [None, "broken"])
@pytest.mark.asyncio
async def test_invalid_vault_key_rejects_contract_and_employee_writes(store, monkeypatch, key):
    if key is None:
        monkeypatch.delenv("OBYS_VAULT_KEY")
    else:
        monkeypatch.setenv("OBYS_VAULT_KEY", key)
    response = await request(OWNER, "POST", f"{BASE}/contracts", json=contract_payload())
    result = await request(OWNER, "PUT", DETAIL, json={"resident_no": RRN})
    assert response.status_code == result.status_code == 409
    assert RRN not in response.text + result.text
    assert not svc._read_file_rows("contracts")
    assert "resident_no_enc" not in svc._read_file_rows("employee_join_requests")[0]


@pytest.mark.asyncio
async def test_lawful_age_checks_use_derived_birth_date(store):
    payload = contract_payload(employee_resident_no="090723-3000000", employee_birth_date="1980-01-01")
    minor = await request(OWNER, "POST", f"{BASE}/contracts", json=payload)
    assert minor.status_code == 400 and "친권자/후견인" in minor.text
    adult = await request(OWNER, "POST", f"{BASE}/contracts", json={**payload, "start_date": "2027-07-23"})
    assert adult.status_code == 200
    assert adult.json()["contract"]["employee_birth_date"] == "2009-07-23"


@pytest.mark.asyncio
async def test_reveal_requires_admin_tenant_and_durable_audit(store, monkeypatch):
    monkeypatch.setenv("OBYS_LEGACY_TENANT_IDS", OTHER_TENANT)
    assert (await request(OWNER, "PUT", DETAIL, json={"resident_no": RRN, "confirmed_birth_date": "1980-01-01"})).json()["resident_no_masked"] == MASK
    assert (await request(EMPLOYEE, "POST", DETAIL + "/reveal")).status_code == 403
    assert (await request(user("other@example.com", "owner", OTHER_TENANT), "POST", DETAIL + "/reveal")).status_code == 403
    for _ in range(2):
        viewed = await request(OWNER, "POST", DETAIL + "/reveal")
        assert viewed.status_code == 200 and viewed.json() == {"resident_no": RRN}
        assert "no-store" in viewed.headers["cache-control"]
    audit = [r for r in svc._read_file_rows("resident_number_audit_logs")
             if r["action"] == "employee.resident_number_viewed"]
    assert len(audit) == 2 and RRN not in json.dumps(audit)
    assert all(row["actor"] == OWNER["email"] and row["created_at"] and
               row["resource_id"] == REQUEST_ID and row["action"] == "employee.resident_number_viewed" for row in audit)
    monkeypatch.setattr(svc, "_append_employment_audit", lambda **kwargs: False)
    denied = await request(OWNER, "POST", DETAIL + "/reveal")
    assert denied.status_code == 503 and RRN not in denied.text


@pytest.mark.asyncio
async def test_legacy_signed_snapshot_and_pdf_are_preserved(store):
    legacy = {
        "id": "legacy-signed", "tenant_id": TENANT, "business_id": "biz-mia",
        "employee_request_id": REQUEST_ID, "employee_birth_date": "1980-01-01", "status": "signed",
    }
    snapshot, digest = svc._signed_contract_snapshot(legacy)
    pdf = store / "legacy.pdf"
    pdf.write_bytes(b"%PDF-fixture")
    pdf_hash = hashlib.sha256(pdf.read_bytes()).hexdigest()
    legacy.update(signed_snapshot=snapshot, signed_snapshot_sha256=digest,
                  signed_pdf_path=str(pdf), signed_pdf_sha256=pdf_hash)
    svc._write_hr_record("contracts", legacy, OWNER)
    assert (await request(OWNER, "POST", f"{BASE}/contracts", json=contract_payload(id=legacy["id"]))).status_code == 409
    assert (await request(OWNER, "PUT", DETAIL, json={"resident_no": RRN, "confirmed_birth_date": "1980-01-01"})).status_code == 200
    assert (await request(OWNER, "POST", f"{BASE}/contracts", json=contract_payload(employee_resident_no=""))).status_code == 200
    assert svc._find(svc._read_file_rows("contracts"), legacy["id"]) == legacy
    assert hashlib.sha256(pdf.read_bytes()).hexdigest() == pdf_hash


def test_postgres_upsert_receives_only_encrypted_identity(store, monkeypatch):
    import asyncpg

    class Connection:
        def transaction(self):
            from contextlib import asynccontextmanager

            @asynccontextmanager
            async def transaction():
                yield
            return transaction()

        async def fetchval(self, query, *args):
            return True

        async def execute(self, query, *args):
            if "INSERT INTO yeoljeong_contracts" in query:
                captured["contract"] = json.loads(args[19])
                return "INSERT 0 1"
            captured["employee"] = json.loads(args[0])
            return "UPDATE 1"

        async def close(self):
            pass

    async def connect(*args, **kwargs):
        return Connection()

    captured = {}
    monkeypatch.setattr(asyncpg, "connect", connect)
    contract = svc.save_contract(contract_payload(), OWNER)
    employee = svc._read_file_rows("employee_join_requests")[0]
    identity = {key: employee[key] for key in ("resident_no_enc", "resident_no_masked", "birth_date")}
    assert asyncio.run(svc._db_save_contract_identity(contract, employee, identity))
    assert captured["employee"] == identity
    assert rrn.decrypt(captured["contract"]["resident_no_enc"]) == RRN
    assert RRN not in json.dumps(captured)


def test_preview_uses_mask_and_keeps_legacy_birth_date():
    core = Path("app/static/apps/obys/modules/contract-core.js").resolve()
    script = """
        const core = require(process.argv[1]);
        const full = [process.argv[2].slice(0, 6), process.argv[2].slice(7)].join("-");
        const current = core.contractPreviewHtml({ employeeResidentNo: full, employeeBirthDate: "1980-01-01" });
        const legacy = core.contractPreviewHtml({ employee_birth_date: "1980-01-01" });
        if (!current.includes("주민등록번호·국적") || !current.includes("900101-1******") ||
            current.includes(full) || !legacy.includes("생년월일·국적") || !legacy.includes("1980-01-01")) process.exit(1);
    """
    subprocess.run(["node", "-e", script, str(core), RRN], check=True)


def test_payroll_pdf_displays_mask(store):
    from pdfminer.high_level import extract_text

    from app.services.yeoljeong_payroll_pdf import render_payroll_statement_pdf

    pdf = render_payroll_statement_pdf({
        "employee_name": "테스트 직원", "payroll_month": "2026-07", "employee_birth_date": "1990-01-01",
        "resident_no_masked": MASK, "status": "confirmed", "gross_pay": 1000000, "net_pay": 1000000,
    })
    text = extract_text(BytesIO(pdf))
    assert MASK in text and RRN not in text


@pytest.mark.parametrize("full", [False, True])
def test_contract_pdf_uses_frozen_business_setting(store, full):
    from pdfminer.high_level import extract_text
    from PIL import Image, ImageDraw

    from app.services.yeoljeong_contract_pdf import render_signed_contract_pdf

    svc.set_contract_rrn_setting("biz-mia", full, OWNER)
    contract = svc.save_contract(contract_payload(contract_show_full_rrn=not full), OWNER)
    assert contract["contract_show_full_rrn"] is full
    image = Image.new("RGB", (320, 120), "white")
    ImageDraw.Draw(image).line((12, 96, 300, 24), fill="black", width=5)
    signature = BytesIO()
    image.save(signature, "PNG")
    signature_bytes = signature.getvalue()
    contract.update(status="signed", signature_sha256=hashlib.sha256(signature_bytes).hexdigest(),
                    signature_data_uri="data:image/png;base64," + base64.b64encode(signature_bytes).decode())
    snapshot, digest = svc._signed_contract_snapshot(contract)
    contract.update(signed_snapshot=snapshot, signed_snapshot_sha256=digest)
    svc.set_contract_rrn_setting("biz-mia", not full, OWNER)
    text = extract_text(BytesIO(render_signed_contract_pdf(contract)))
    assert (RRN in text) is full
    assert (MASK in text) is not full
    assert svc._signed_contract_snapshot(contract) == (snapshot, digest)


def test_payroll_memo_still_rejects_resident_numbers():
    from app.services.yeoljeong_payroll_pdf import payroll_items_errors

    errors = payroll_items_errors({"memo": "보류 " + RRN})
    assert errors and "주민등록번호" in errors[0] and RRN not in errors[0]


def _rrn_audit_rows():
    return svc._read_file_rows("resident_number_audit_logs")


def test_rrn_register_and_change_write_audit_without_secrets(store):
    svc.update_employee_resident_number(REQUEST_ID, RRN, OWNER, confirmed_birth_date="1980-01-01")
    svc.update_employee_resident_number(REQUEST_ID, "900101-2345678", OWNER, confirmed_birth_date="1990-01-01")
    rows = _rrn_audit_rows()
    assert {r["action"] for r in rows} == {
        "employee.resident_number_registered", "employee.resident_number_changed"}
    assert all(r["actor"] == OWNER["email"] and r["resource_id"] == REQUEST_ID for r in rows)
    dump = json.dumps(rows)
    assert "1234567" not in dump and "2345678" not in dump and "1******" not in dump
    assert "resident_no_enc" not in dump


def test_rrn_save_refused_when_audit_fails(store, monkeypatch):
    monkeypatch.setattr(svc, "_append_employment_audit", lambda **kw: False)
    with pytest.raises(HTTPException) as exc:
        svc.update_employee_resident_number(REQUEST_ID, RRN, OWNER, confirmed_birth_date="1980-01-01")
    assert exc.value.status_code == 503
    assert not svc._resident_number_employee(REQUEST_ID, OWNER).get("resident_no_enc")


def test_rrn_same_number_resave_is_noop(store):
    svc.update_employee_resident_number(REQUEST_ID, RRN, OWNER, confirmed_birth_date="1980-01-01")
    before = svc._resident_number_employee(REQUEST_ID, OWNER)["resident_no_enc"]
    result = svc.update_employee_resident_number(REQUEST_ID, RRN, OWNER, confirmed_birth_date="1980-01-01")
    assert result["resident_no_masked"] == MASK
    assert svc._resident_number_employee(REQUEST_ID, OWNER)["resident_no_enc"] == before
    assert len(_rrn_audit_rows()) == 1


def test_contract_rrn_setting_key_includes_tenant_and_legacy_fallback(monkeypatch):
    stored = {}

    class Conn:
        async def execute(self, sql, key, enabled, actor):
            stored[key] = enabled

        async def fetchval(self, sql):
            return json.dumps(stored)

        async def close(self):
            pass

    async def connect(*a, **k):
        return Conn()

    import asyncpg
    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(svc, "_db_url", lambda: "postgres://x")
    asyncio.run(svc._db_set_contract_rrn_setting("biz-mia", False, "a@b.c", TENANT))
    assert stored == {f"{TENANT}:biz-mia": False}
    assert asyncio.run(svc._db_contract_show_full_rrn("biz-mia", TENANT)) is False
    assert asyncio.run(svc._db_contract_show_full_rrn("biz-mia", OTHER_TENANT)) is True
    stored.clear()
    stored["biz-mia"] = False  # 예전 키
    assert asyncio.run(svc._db_contract_show_full_rrn("biz-mia", TENANT)) is False


def test_public_and_signed_link_routes_strip_ciphertext(monkeypatch):
    leaked = {"invite": {"resident_no_enc": "x", "name": "n"}, "items": [{"resident_no_enc": "y"}]}
    monkeypatch.setattr(svc, "public_resolve_invite", lambda token: leaked["invite"])

    async def workplaces():
        return leaked

    monkeypatch.setattr(svc, "list_join_workplaces", workplaces)

    async def call():
        app = FastAPI()
        app.include_router(api.public_router, prefix="/api/v1")
        app.include_router(api.signed_pdf_link_router, prefix="/api/v1")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            a = await c.get(f"{BASE}/public/join-workplaces")
            b = await c.get(f"{BASE}/employees/invites/public-resolve", params={"token": "t"})
            return a.text + b.text

    assert "resident_no_enc" not in asyncio.run(call())


def test_settings_display_matches_applied_tenant_key(store):
    svc.set_contract_rrn_setting("biz-mia", False, OWNER)
    shown = {b["id"]: b["contract_show_full_rrn"] for b in svc.get_settings(OWNER)["settings"]["businesses"]}
    assert shown["biz-mia"] is False and svc._contract_show_full_rrn("biz-mia", OWNER) is False
    # 활성 멤버십이 없는 호출자도 설정 조회는 되며, 다른 테넌트 키는 적용되지 않는다.
    bare = {"email": OWNER["email"], "is_admin": True}
    assert all(b["contract_show_full_rrn"] for b in svc.get_settings(bare)["settings"]["businesses"])
