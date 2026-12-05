"""서명 화면 열람 시 주민번호 감사 저장이 실패해도 직원 서명은 막지 않는다(원문만 숨김)."""
import asyncio
import logging
from pathlib import Path

import pytest

from app.services import ohvis_alert
from tests.unit.test_obys_employee_rrn import (
    BASE, DETAIL, EMPLOYEE, MASK, OWNER, RRN, contract_payload, request, rrn, store, svc,
)

__all__ = ["store"]
OBYS = Path(__file__).resolve().parents[2] / "app/static/apps/obys"


@pytest.fixture
def requested(store):
    svc.set_contract_rrn_setting("biz-mia", True, OWNER)
    contract = svc.save_contract(contract_payload(), OWNER)
    sent = svc.request_contract_signature(contract["id"], OWNER)
    return sent.get("contract", sent)


@pytest.fixture
def alerts(monkeypatch):
    calls = []

    async def notify(title, message="", **options):
        calls.append((title, message, options))
        return True

    monkeypatch.setattr(ohvis_alert, "notify", notify)
    return calls


def break_audit(monkeypatch, mode):
    def fail(**kwargs):
        if mode == "raises":
            raise OSError("audit store down")
        return False

    monkeypatch.setattr(svc, "_append_employment_audit", fail)


def paths(contract):
    return [f"{BASE}/contracts/{contract['id']}/signing-view", f"{BASE}/contracts/signing/{contract['sign_token']}"]


def assert_no_secret(text, contract):
    stored = svc._find(svc._read_file_rows("contracts"), contract["id"])
    for secret in (RRN, RRN.replace("-", ""), MASK, stored["resident_no_enc"]):
        assert secret not in text


@pytest.mark.parametrize("mode", ["returns_false", "raises"])
@pytest.mark.asyncio
async def test_audit_failure_hides_number_and_keeps_signing_view(requested, alerts, monkeypatch, caplog, mode):
    break_audit(monkeypatch, mode)
    for path in paths(requested):
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            response = await request(EMPLOYEE, "GET", path)
        await asyncio.sleep(0)
        assert response.status_code == 200, response.text
        body = response.json()
        contract = body["contract"]
        assert "contract_resident_no" not in contract
        assert contract["resident_number_hidden_reason"] == "audit_unavailable"
        assert contract["resident_no_masked"] == MASK
        assert all("contract_resident_no" not in item["contract"] for item in body["bundle"])
        assert RRN not in response.text and RRN.replace("-", "") not in response.text
        warnings = [r.getMessage() for r in caplog.records if r.getMessage().startswith("resident_number_audit_unavailable")]
        assert len(warnings) == 1
        for part in (requested["id"], "business_id=biz-mia", "action=contract.resident_number_previewed"):
            assert part in warnings[0]
        assert_no_secret(caplog.text, requested)
    assert len(alerts) == 2
    assert all(options["dedupe_minutes"] > 0 for _, _, options in alerts)
    assert_no_secret(str(alerts), requested)
    stored = svc._find(svc._read_file_rows("contracts"), requested["id"])
    assert "resident_number_hidden_reason" not in stored and "contract_resident_no" not in stored


@pytest.mark.asyncio
async def test_alert_failure_does_not_block_signing_view(requested, monkeypatch):
    async def notify(*args, **kwargs):
        raise RuntimeError("alert down")

    monkeypatch.setattr(ohvis_alert, "notify", notify)
    break_audit(monkeypatch, "returns_false")
    response = await request(EMPLOYEE, "GET", paths(requested)[0])
    await asyncio.sleep(0)
    assert response.status_code == 200, response.text
    # 요청 스레드 밖에서 직접 불러도 화면 데이터는 나온다.
    direct = await asyncio.to_thread(svc.get_contract_signing_view_by_id, requested["id"], EMPLOYEE)
    assert "contract_resident_no" not in direct["contract"]


@pytest.mark.asyncio
async def test_audit_success_is_unchanged(requested, alerts):
    for path in paths(requested):
        response = await request(EMPLOYEE, "GET", path)
        assert response.status_code == 200, response.text
        contract = response.json()["contract"]
        assert contract["contract_resident_no"] == RRN
        assert "resident_number_hidden_reason" not in contract
    audit = svc._read_file_rows("resident_number_audit_logs")
    assert [row["action"] for row in audit] == ["contract.resident_number_previewed"] * 2
    assert not alerts


@pytest.mark.asyncio
async def test_decrypt_failure_is_not_swallowed(requested, alerts, monkeypatch):
    def broken(value):
        raise svc.HTTPException(409, "vault")

    monkeypatch.setattr(rrn, "decrypt", broken)
    response = await request(EMPLOYEE, "GET", paths(requested)[0])
    assert response.status_code == 409
    assert not alerts


@pytest.mark.asyncio
async def test_reveal_and_admin_preview_stay_fail_closed(requested, alerts, monkeypatch):
    break_audit(monkeypatch, "returns_false")
    revealed = await request(OWNER, "POST", DETAIL + "/reveal")
    assert revealed.status_code == 503 and RRN not in revealed.text
    with pytest.raises(svc.HTTPException) as denied:
        await asyncio.to_thread(
            svc.contract_resident_number_preview,
            {"employee_request_id": requested["employee_request_id"], "business_id": "biz-mia",
             "contract_id": requested["id"]}, OWNER)
    assert denied.value.status_code == 503
    assert not alerts


def test_signing_screens_show_notice():
    for name in ("modules/employee-portal.js", "index.html"):
        text = (OBYS / name).read_text(encoding="utf-8")
        assert 'resident_number_hidden_reason === "audit_unavailable"' in text
        assert "주민번호는 잠시 표시되지 않습니다(서명은 가능)" in text
