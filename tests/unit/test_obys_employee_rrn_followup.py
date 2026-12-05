import asyncio
import base64
import hashlib
import json
import subprocess
from io import BytesIO
from pathlib import Path

import pytest
from pdfminer.high_level import extract_text
from PIL import Image, ImageDraw

from app.services import obys_identity_extract as identity
from app.services.yeoljeong_contract_pdf import render_signed_contract_pdf
from app.services.yeoljeong_payroll_pdf import render_payroll_statement_pdf
from tests.unit.test_obys_employee_rrn import (
    BASE,
    DETAIL,
    EMPLOYEE,
    MASK,
    OTHER_TENANT,
    OWNER,
    REQUEST_ID,
    RRN,
    TENANT,
    contract_payload,
    request,
    rrn,
    store as store,
    svc,
    user,
)

PREVIEW = f"{BASE}/contracts/resident-number-preview"
TARGET = {"employee_request_id": REQUEST_ID, "business_id": "biz-mia"}


def _png_signature() -> bytes:
    image = Image.new("RGB", (320, 120), "white")
    ImageDraw.Draw(image).line((12, 96, 300, 24), fill="black", width=5)
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_default_full_preview_and_pdf_with_encrypted_snapshot_and_masked_lists(store, monkeypatch):
    monkeypatch.setattr(svc, "UPLOAD_DIR", store)
    saved = await request(OWNER, "POST", f"{BASE}/contracts", json=contract_payload())
    assert saved.status_code == 200
    contract_id = saved.json()["contract"]["id"]
    for route in ("/contracts", "/employees/approved"):
        listing = await request(OWNER, "GET", BASE + route)
        assert listing.status_code == 200 and MASK in listing.text
        assert RRN not in listing.text and "resident_no_enc" not in listing.text

    for params in ({**TARGET, "contract_id": contract_id}, {**TARGET, "editing": True}):
        preview = await request(OWNER, "POST", PREVIEW, json=params)
        assert preview.status_code == 200 and "no-store" in preview.headers["cache-control"]
        assert preview.json() == {"contract_show_full_rrn": True, "resident_no": RRN}
    assert (await request(EMPLOYEE, "POST", PREVIEW, json={**TARGET, "editing": True})).status_code == 403

    requested = await asyncio.to_thread(svc.request_contract_signature, contract_id, OWNER)
    signing_view = await request(EMPLOYEE, "GET", f"{BASE}/contracts/{contract_id}/signing-view")
    assert signing_view.status_code == 200 and "no-store" in signing_view.headers["cache-control"]
    assert signing_view.json()["contract"]["contract_resident_no"] == RRN
    assert "resident_no_enc" not in signing_view.text
    unrelated = user("other@example.com", "member")
    assert (await request(unrelated, "GET", f"{BASE}/contracts/{contract_id}/signing-view")).status_code == 403

    signed = svc.sign_contract({
        "token": requested["sign_token"],
        "signer_name": "테스트 직원", "consent": True,
        "consent_version": svc.CONTRACT_SIGNATURE_CONSENT_VERSION,
        "signature_data_uri": "data:image/png;base64," + base64.b64encode(_png_signature()).decode(),
    }, EMPLOYEE)
    snapshot = signed["signed_snapshot"]
    assert rrn.decrypt(snapshot["resident_no_enc"]) == RRN
    assert RRN not in json.dumps(snapshot) and "contract_resident_no" not in snapshot
    assert svc._snapshot_digest(snapshot) == signed["signed_snapshot_sha256"]
    stored = await asyncio.to_thread(svc._store_signed_contract_pdf, signed, EMPLOYEE)
    assert stored["status"] == "stored"
    pdf_file = svc._contract_pdf_root() / signed["signed_pdf_path"]
    assert pdf_file.stat().st_mode & 0o777 == 0o600
    assert RRN in extract_text(pdf_file)

    statement = render_payroll_statement_pdf({
        "employee_name": "테스트 직원", "payroll_month": "2026-07", "resident_no_masked": MASK,
        "status": "confirmed", "gross_pay": 1000000, "net_pay": 1000000,
    })
    payroll_text = extract_text(BytesIO(statement))
    assert MASK in payroll_text and RRN not in payroll_text
    assert RRN not in json.dumps(svc._read_file_rows("resident_number_audit_logs"))


@pytest.mark.asyncio
async def test_existing_signed_contract_keeps_snapshot_pdf_and_hash_after_registration(store, monkeypatch):
    monkeypatch.setattr(svc, "UPLOAD_DIR", store)
    await asyncio.to_thread(svc.set_contract_rrn_setting, "biz-mia", False, OWNER)
    prior = await asyncio.to_thread(svc.save_contract, contract_payload(), OWNER)
    requested = svc.request_contract_signature(prior["id"], OWNER)
    signed = svc.sign_contract({
        "token": requested["sign_token"], "signer_name": "테스트 직원", "consent": True,
        "consent_version": svc.CONTRACT_SIGNATURE_CONSENT_VERSION,
        "signature_data_uri": "data:image/png;base64," + base64.b64encode(_png_signature()).decode(),
    }, EMPLOYEE)
    pdf = store / "prior.pdf"
    pdf.write_bytes(render_signed_contract_pdf(signed))
    signed.update(signed_pdf_path=pdf.name, signed_pdf_sha256=hashlib.sha256(pdf.read_bytes()).hexdigest())
    svc._write_hr_record("contracts", signed, OWNER)
    original = svc._find(svc._read_file_rows("contracts"), prior["id"])
    before_pdf = pdf.read_bytes()
    assert MASK in extract_text(BytesIO(before_pdf))

    await asyncio.to_thread(svc.set_contract_rrn_setting, "biz-mia", True, OWNER)
    updated = await request(OWNER, "PUT", DETAIL, json={
        "resident_no": "910202-1000000", "confirmed_birth_date": "1990-01-01",
    })
    assert updated.status_code == 200
    amendment = await asyncio.to_thread(
        svc.save_contract, contract_payload(employee_resident_no="", amends_contract_id=prior["id"]), OWNER,
    )
    assert amendment["contract_show_full_rrn"] is True
    assert svc._find(svc._read_file_rows("contracts"), prior["id"]) == original
    assert pdf.read_bytes() == before_pdf


@pytest.mark.parametrize(("document_type", "text", "expected"), [
    ("id_card", f"테스트 직원 {RRN}", RRN),
    ("foreign_registration", f"테스트 직원 {RRN}", RRN),
    ("resident_register", f"다른 사람 910202-1000000\n테스트 직원 {RRN}", RRN),
    ("resident_register", f"테스트 직원 {MASK}\n다른 사람 {RRN}", ""),
    ("resident_register", f"테스트 직원\n{RRN}", ""),
    ("id_card", f"테스트 직원 {MASK}", ""),
    ("id_card", f"{RRN} 910202-1000000", ""),
])
def test_suggestion_requires_unambiguous_full_number(document_type, text, expected):
    assert identity.resident_number_suggestion(text, document_type, "테스트 직원") == expected


def test_first_signature_request_uses_current_setting_and_freezes_it(store):
    svc.set_contract_rrn_setting("biz-mia", False, OWNER)
    draft = svc.save_contract(contract_payload(), OWNER)
    assert draft["contract_show_full_rrn"] is False
    svc.set_contract_rrn_setting("biz-mia", True, OWNER)
    requested = svc.request_contract_signature(draft["id"], OWNER)
    assert requested["contract_show_full_rrn"] is True
    svc.set_contract_rrn_setting("biz-mia", False, OWNER)
    assert svc.request_contract_signature(draft["id"], OWNER)["contract_show_full_rrn"] is True


@pytest.mark.asyncio
async def test_ocr_proposal_is_private_and_only_confirmed_update_persists(store, monkeypatch, caplog):
    monkeypatch.setattr(svc, "UPLOAD_DIR", store)
    document = {
        "id": "test-identity-document", **TARGET, "tenant_id": TENANT,
        "employee_email": EMPLOYEE["email"], "status": "uploaded", "document_type": "id_card",
        "stored_path": "sample.png",
    }
    (store / document["stored_path"]).write_bytes(_png_signature())
    svc._write_hr_record("onboarding_documents", document, OWNER)
    original_document = svc._read_file_rows("onboarding_documents")
    original_employee = svc._read_file_rows("employee_join_requests")
    route = f"{DETAIL}/suggest/{document['id']}"
    extracted = MASK

    def fake_ocr(_image):
        return {"text": extracted, "confidence": 0.9}

    monkeypatch.setattr(identity.bb.local_ocr_bridge, "tesseract_extract", fake_ocr)
    masked = await request(OWNER, "POST", route)
    assert masked.status_code == 200 and masked.json() == {"resident_no": ""}
    extracted = RRN
    assert (await request(EMPLOYEE, "POST", route)).status_code == 403
    assert (await request(user("outside@example.com", "owner", OTHER_TENANT), "POST", route)).status_code == 403
    proposal = await request(OWNER, "POST", route)
    assert proposal.status_code == 200 and proposal.json() == {"resident_no": RRN}
    assert "no-store" in proposal.headers["cache-control"]
    assert svc._read_file_rows("onboarding_documents") == original_document
    assert svc._read_file_rows("employee_join_requests") == original_employee
    assert RRN not in json.dumps(svc._read_file_rows("resident_number_audit_logs"))
    assert RRN not in caplog.text

    denied = await request(OWNER, "PUT", DETAIL, json={"resident_no": RRN})
    assert denied.status_code == 409 and RRN not in denied.text
    assert svc._read_file_rows("employee_join_requests") == original_employee
    updated = await request(OWNER, "PUT", DETAIL, json={"resident_no": RRN, "confirmed_birth_date": "1980-01-01"})
    assert updated.status_code == 200 and updated.json() == {"resident_no_masked": MASK, "birth_date": "1990-01-01"}
    employee = svc._read_file_rows("employee_join_requests")[0]
    assert rrn.decrypt(employee["resident_no_enc"]) == RRN
    assert employee["birth_date"] == "1990-01-01" and RRN not in json.dumps(employee)


def test_contract_preview_core_renders_full_only_for_preview():
    core = Path("app/static/apps/obys/modules/contract-core.js").resolve()
    script = """
        const assert = require("node:assert/strict");
        const core = require(process.argv[1]);
        const number = process.argv[2];
        const mask = process.argv[3];
        const contract = {contract_resident_no: number, resident_no_masked: mask, contract_show_full_rrn: true};
        assert(core.contractPreviewHtml(contract).includes(number));
        assert(!core.contractPreviewHtml({...contract, contract_show_full_rrn: false}).includes(number));
        assert.equal(core.contractResidentMask(contract), mask);
    """
    subprocess.run(["node", "-e", script, str(core), RRN, MASK], check=True)
