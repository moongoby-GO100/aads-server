import json
import os

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault("JWT_SECRET_KEY", "test-only-secret-key-that-is-at-least-32-bytes-long")

from app.api import obys_finance as api
from app.services import obys_resident_number as rrn

svc = api.svc
TENANT = "15055cac-71b0-45ec-b714-7093dde189ff"
BASE = "/api/v1/yeoljeong-finance/employees"
JOIN = f"{BASE}/join-requests"
INVITE = f"{BASE}/invites/accept"
FAKE_NUMBER = "910101-1000000"
FAKE_FOREIGN_NUMBER = "000229-7000000"
EMPLOYEE_EMAIL = "employee@example.com"
SIGNUP = {"name": "테스트 직원", "email": EMPLOYEE_EMAIL, "business_id": "biz-mia",
          "branch": "열정국밥_미아점", "phone": "010-1111-0123"}


@pytest.fixture
def signup(tmp_path, monkeypatch):
    monkeypatch.setattr(svc, "DATA_DIR", tmp_path)
    monkeypatch.setattr(svc, "_db_available", lambda: False)
    monkeypatch.setenv("OBYS_VAULT_KEY", Fernet.generate_key().decode())

    async def approve(record):
        return {"request": record, "approved": False, "reason": "disabled"}

    async def switch(*args):
        return {"session_switch": "ok"}

    monkeypatch.setattr(svc, "auto_approve_join_request", approve)
    monkeypatch.setattr(svc, "_switch_invite_session", switch)
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    user = {
        "email": EMPLOYEE_EMAIL, "user_id": "employee-fixture", "tenant_id": TENANT, "tenant_role": "owner",
        "current_membership": {"tenant_id": TENANT, "status": "active", "role": "owner"},
    }
    app.dependency_overrides[api.get_current_user] = lambda: user
    with TestClient(app) as client:
        yield client, user


def saved_rows():
    return svc._read_file_rows("employee_join_requests")


def assert_masked(record, number):
    assert record["resident_no_masked"] == number[:8] + "******"
    assert "resident_no_enc" not in record
    assert "resident_no" not in record
    assert number not in json.dumps(record)


@pytest.mark.parametrize("fields", [{}, {"resident_no": None}, {"resident_no": "  "}])
def test_new_employee_self_signup_requires_number(signup, fields):
    client, _ = signup
    response = client.post(JOIN, json={**SIGNUP, **fields})
    assert response.status_code == 400
    assert response.json() == {"detail": "주민등록번호를 입력해 주십시오"}
    assert saved_rows() == []


def test_signup_retries_with_number_and_returns_only_masked_number(signup, caplog):
    client, _ = signup
    assert client.post(JOIN, json=SIGNUP).status_code == 400
    response = client.post(JOIN, json={**SIGNUP, "resident_no": FAKE_NUMBER.replace("-", ""), "birth_date": "2000-01-01"})
    assert response.status_code == 200, response.text
    record = response.json()["request"]
    assert record["birth_date"] == "1991-01-01"
    assert_masked(record, FAKE_NUMBER)
    listed = client.get(JOIN)
    assert listed.status_code == 200
    assert_masked(listed.json()["requests"][0], FAKE_NUMBER)
    stored, = saved_rows()
    assert rrn.decrypt(stored["resident_no_enc"]) == FAKE_NUMBER
    serialized = json.dumps(stored)
    for number in (FAKE_NUMBER, FAKE_NUMBER.replace("-", "")):
        assert number not in serialized + caplog.text
        assert number not in json.dumps(svc._read_file_rows("resident_number_audit_logs"))


def test_link_invite_requires_and_encrypts_foreign_registration_number(signup, caplog):
    client, user = signup
    invite = svc.create_invite({
        "name": SIGNUP["name"], "phone": SIGNUP["phone"],
        "targets": [{"business_id": SIGNUP["business_id"], "branch": SIGNUP["branch"]}],
    }, user)
    body = {"token": invite["token"], "name": SIGNUP["name"]}
    missing = client.post(INVITE, json=body)
    assert missing.status_code == 400
    assert missing.json() == {"detail": "주민등록번호를 입력해 주십시오"}
    assert svc.resolve_invite(invite["token"])["status"] == "pending"
    assert saved_rows() == []
    response = client.post(INVITE, json={**body, "resident_no": FAKE_FOREIGN_NUMBER})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["request"]["birth_date"] == "2000-02-29"
    assert_masked(result["request"], FAKE_FOREIGN_NUMBER)
    assert_masked(result["requests"][0], FAKE_FOREIGN_NUMBER)
    assert rrn.decrypt(saved_rows()[0]["resident_no_enc"]) == FAKE_FOREIGN_NUMBER
    assert FAKE_FOREIGN_NUMBER not in caplog.text
    assert client.post(INVITE, json=body).status_code == 200


@pytest.mark.parametrize("status", ["pending", "approved"])
def test_proxy_registration_and_existing_employee_edit_allow_empty_number(signup, status):
    client, user = signup
    proxy = client.post(JOIN, json={**SIGNUP, "email": "proxy@example.com"})
    assert proxy.status_code == 200, proxy.text
    svc._write_hr_record("employee_join_requests", {
        **SIGNUP, "id": "fixture-existing", "status": status, "tenant_id": TENANT,
    }, user | {"email": "owner@example.com"})
    response = client.post(JOIN, json={**SIGNUP, "phone": "010-1111-0124", "memo": "기존 요청 수정"})
    assert response.status_code == 200, response.text
    assert response.json()["request"]["id"] == "fixture-existing"
    assert response.json()["request"]["status"] == status


def test_duplicate_number_is_rejected_without_echoing_it(signup, caplog):
    client, user = signup
    first = client.post(JOIN, json={**SIGNUP, "resident_no": FAKE_NUMBER})
    assert first.status_code == 200, first.text
    user.update(email="other@example.com")
    other = {**SIGNUP, "email": user["email"], "phone": "010-1111-0124"}
    copied = client.post(JOIN, json={**other, "resident_no": FAKE_NUMBER, "memo": FAKE_NUMBER})
    duplicate = client.post(JOIN, json={**other, "resident_no": FAKE_NUMBER.replace("-", "")})
    assert copied.status_code == 400 and duplicate.status_code == 409
    assert len(saved_rows()) == 1
    for number in (FAKE_NUMBER, FAKE_NUMBER.replace("-", "")):
        assert number not in copied.text + duplicate.text + caplog.text
    # Two people with the same birth date and identifier prefix can have the same mask.
    assert client.post(JOIN, json={**other, "resident_no": "910101-1999999"}).status_code == 200


@pytest.mark.parametrize("path", [JOIN, INVITE])
def test_model_errors_never_expose_submitted_number(signup, path, caplog):
    client, _ = signup
    response = client.post(path, json={**SIGNUP, "token": "fixture", "resident_no": [FAKE_NUMBER]})
    assert response.status_code == 400
    assert FAKE_NUMBER not in response.text + caplog.text
