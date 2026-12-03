"""설치 초대 권한·쿨다운·개인정보 보호 회귀. 외부 전송은 모두 mock."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock
import json

import pytest
from fastapi import HTTPException
from app.services import obys_app_install as svc, obys_mailer, aligo_client, yeoljeong_ops_service as ops


class Conn:
    def __init__(self):
        self.logs = []
        self.last = None

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, *args):
        pass

    async def fetchval(self, *args):
        return self.last

    async def close(self):
        pass


@pytest.fixture
def setup(monkeypatch):
    conn = Conn()
    monkeypatch.setenv("OBYS_APP_INSTALL_URL", "https://example.test/obys")
    monkeypatch.setenv("ALIGO_SENDER", "0212345678")
    monkeypatch.setattr(svc.ws, "_clock_business", AsyncMock())
    monkeypatch.setattr(svc.ws.upload_svc, "_tenant", lambda u: "tenant")
    monkeypatch.setattr(svc.ws.upload_svc, "_connect", AsyncMock(return_value=conn))
    monkeypatch.setattr(svc.ws.upload_svc, "_require_business", AsyncMock())
    def admin(u):
        if u.get("role") != "admin":
            raise HTTPException(403, "admin")
    monkeypatch.setattr(svc.ws, "_require_attendance_admin", admin)
    monkeypatch.setattr(svc.finance, "list_approved_employees", lambda u,b: [
        {"id":"e1", "email":"employee@example.test", "phone":"01012345678"}])
    monkeypatch.setattr(obys_mailer, "is_available", lambda: True)
    monkeypatch.setattr(aligo_client, "is_available", lambda: True)
    monkeypatch.setattr(obys_mailer, "send_mail", Mock())
    monkeypatch.setattr(aligo_client, "send_sms", AsyncMock(return_value={"result_code":1}))
    async def audit(c, **kw):
        c.logs.append(kw)
    monkeypatch.setattr(ops, "_insert_audit_log_conn", audit)
    return conn


@pytest.mark.asyncio
async def test_permissions(setup):
    with pytest.raises(HTTPException) as exc:
        await svc.send_invite({}, "biz", "e1")
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        await svc.send_invite({"role":"admin"}, "biz", "other-branch-employee")
    assert exc.value.status_code == 404
    assert not setup.logs


@pytest.mark.asyncio
@pytest.mark.parametrize("missing,reason,channels", [
    ("url","install_url_unset",None), ("smtp","smtp_unset",["email"]),
    ("aligo","aligo_unavailable",["sms"])])
async def test_missing_configuration(setup, monkeypatch, missing, reason, channels):
    if missing == "url":
        monkeypatch.delenv("OBYS_APP_INSTALL_URL")
    elif missing == "smtp":
        monkeypatch.setattr(obys_mailer, "is_available", lambda: False)
    else:
        monkeypatch.setattr(aligo_client, "is_available", lambda: False)
    out = await svc.send_invite({"role":"admin"}, "biz", "e1", channels)
    assert all(r["status"] == "skipped" and r["reason"] == reason for r in out["results"])
    obys_mailer.send_mail.assert_not_called()
    aligo_client.send_sms.assert_not_called()


@pytest.mark.asyncio
async def test_cooldown(setup):
    setup.last = datetime.now(timezone.utc) - timedelta(minutes=3)
    out = await svc.send_invite({"role":"admin"}, "biz", "e1")
    assert all(r["reason"] == "cooldown" and 419 <= r["retry_after_seconds"] <= 420 for r in out["results"])
    obys_mailer.send_mail.assert_not_called()
    aligo_client.send_sms.assert_not_called()


@pytest.mark.asyncio
async def test_sent_private_audit(setup):
    out = await svc.send_invite({"role":"admin"}, "biz", "e1")
    assert all(r["status"] == "sent" for r in out["results"])
    obys_mailer.send_mail.assert_called_once()
    aligo_client.send_sms.assert_awaited_once()
    assert obys_mailer.send_mail.call_args.args[0] == "employee@example.test"
    stored = json.dumps(setup.logs)
    for secret in ("employee@example.test", "01012345678", "https://example.test/obys", "홈 화면"):
        assert secret not in stored
    assert all(r["action"] == "app_install.invite" and r["details"]["target_masked"] for r in setup.logs)


@pytest.mark.asyncio
async def test_delivery_failure_is_sanitized(setup):
    obys_mailer.send_mail.side_effect = RuntimeError("employee@example.test secret")
    aligo_client.send_sms.return_value = {"result_code":-1, "message":"secret"}
    out = await svc.send_invite({"role":"admin"}, "biz", "e1")
    assert all(r["status"] == "failed" and r["reason"] == "delivery_failed" for r in out["results"])
    assert "secret" not in json.dumps(setup.logs)


def test_mailer_config_and_transport(monkeypatch):
    monkeypatch.delenv("OBYS_SMTP_HOST", raising=False)
    monkeypatch.delenv("OBYS_SMTP_FROM", raising=False)
    assert not obys_mailer.is_available()
    monkeypatch.setenv("OBYS_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("OBYS_SMTP_FROM", "obys@example.test")
    monkeypatch.delenv("OBYS_SMTP_PORT", raising=False)
    monkeypatch.delenv("OBYS_SMTP_STARTTLS", raising=False)
    monkeypatch.delenv("OBYS_SMTP_USER", raising=False)
    assert obys_mailer.is_available()
    smtp = Mock()
    client = smtp.return_value.__enter__ = Mock(return_value=Mock())
    smtp.return_value.__exit__ = Mock(return_value=False)
    client.return_value.send_message.return_value = {}
    monkeypatch.setattr(obys_mailer.smtplib, "SMTP", smtp)
    obys_mailer.send_mail("employee@example.test", "오비서 설치 안내", "안내")
    smtp.assert_called_once_with("smtp.example.test", 587, timeout=10)
    client.return_value.starttls.assert_called_once()
    client.return_value.login.assert_not_called()


def test_phone_uses_current_scoped_contract(monkeypatch):
    monkeypatch.setattr(svc.finance, "list_contracts", lambda u: [
        {"id":"other", "business_id":"elsewhere", "employee_phone":"01000000000"},
        {"id":"current", "business_id":"biz", "employee_phone":"010-1234-5678"}])
    monkeypatch.setattr(svc.finance, "_derive_current_employment", lambda *a, **kw: {"contract_id":"current"})
    assert svc._invite_phone({}, "biz", {"id":"e1"}) == "01012345678"


@pytest.mark.asyncio
async def test_business_denial_is_generic(setup, monkeypatch):
    monkeypatch.setattr(svc.ws, "_clock_business", AsyncMock(side_effect=HTTPException(403, "private tenant")))
    with pytest.raises(HTTPException) as exc:
        await svc.send_invite({"role":"admin"}, "other", "e1")
    assert exc.value.status_code == 403
    assert exc.value.detail == "설치 안내 대상에 접근할 수 없습니다"
    assert not setup.logs
