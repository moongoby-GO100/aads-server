"""서류 안내 권한·사업장 격리·개인정보·메일 헤더 회귀 검사."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr, parsedate_to_datetime
import json
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from app.services import obys_document_reminder as svc, obys_mailer


class Conn:
    def __init__(self):
        self.last = None
        self.logs = []
        self.locks = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, *args):
        self.locks.append(args)

    async def fetchval(self, *args):
        assert "details->>'tenant_id'=$3" in args[0]
        return self.last

    async def close(self):
        pass


@pytest.fixture
def setup(monkeypatch):
    conn = Conn()
    monkeypatch.setenv("OBYS_DOCS_URL", "https://example.test/docs")
    monkeypatch.delenv("OBYS_APP_INSTALL_URL", raising=False)
    monkeypatch.setattr(svc.ws, "_clock_business", AsyncMock())
    monkeypatch.setattr(svc.ws.upload_svc, "_tenant", lambda u: "tenant")
    monkeypatch.setattr(svc.ws.upload_svc, "_connect", AsyncMock(return_value=conn))
    monkeypatch.setattr(svc.ws.upload_svc, "_require_business", AsyncMock())

    def admin(user):
        if user.get("role") not in {"admin", "owner"}:
            raise HTTPException(403, "admin")
    monkeypatch.setattr(svc.ws, "_require_attendance_admin", admin)
    monkeypatch.setattr(svc.finance, "list_approved_employees", lambda u, b: [
        {"id": "e1", "name": "직원", "branch": "본점", "email": "employee@example.test"}])
    monkeypatch.setattr(svc.finance, "_read_hr", lambda *a: [])
    monkeypatch.setattr(obys_mailer, "is_available", lambda: True)
    monkeypatch.setattr(obys_mailer, "send_mail", Mock())

    async def audit(c, **kw):
        c.logs.append(kw)
    monkeypatch.setattr(svc, "_insert_audit_log_conn", audit)
    return conn


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["list", "send"])
async def test_employee_forbidden(setup, operation):
    with pytest.raises(HTTPException) as exc:
        if operation == "list":
            await svc.list_missing({}, "biz")
        else:
            await svc.send_reminder({}, "biz", "e1")
    assert exc.value.status_code == 403
    obys_mailer.send_mail.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("employee_id", ["other-tenant", "other-business"])
async def test_foreign_employee_not_found(setup, employee_id):
    with pytest.raises(HTTPException) as exc:
        await svc.send_reminder({"role": "admin"}, "biz", employee_id)
    assert exc.value.status_code == 404
    assert not setup.logs
    obys_mailer.send_mail.assert_not_called()


@pytest.mark.asyncio
async def test_foreign_business_not_found(setup, monkeypatch):
    monkeypatch.setattr(svc.ws, "_clock_business", AsyncMock(side_effect=HTTPException(403, "tenant secret")))
    for call in (svc.list_missing({"role": "admin"}, "other"),
                 svc.send_reminder({"role": "admin"}, "other", "e1")):
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == 404
        assert "secret" not in exc.value.detail


@pytest.mark.asyncio
async def test_sent_and_masked(setup):
    user = {"role": "owner"}
    listing = await svc.list_missing(user, "biz")
    assert listing["items"][0]["missing_documents"] == [m["label"] for m in svc.finance._required_document_types()]
    result = await svc.send_reminder(user, "biz", "e1")
    assert result["results"][0]["status"] == "sent"
    assert setup.locks[0][1] == "document_reminder:tenant:biz:e1"
    args = obys_mailer.send_mail.call_args.args
    assert args[0] == "employee@example.test"
    assert "https://example.test/docs" in args[2] and "서류 등록" in args[2]
    assert all(label in args[2] for label in listing["items"][0]["missing_documents"])
    assert "employee@example.test" not in json.dumps([listing, result, setup.logs])
    assert "https://example.test/docs" not in json.dumps(setup.logs)


@pytest.mark.asyncio
async def test_cooldown(setup):
    setup.last = datetime.now(timezone.utc) - timedelta(minutes=3)
    out = await svc.send_reminder({"role": "admin"}, "biz", "e1")
    result = out["results"][0]
    assert result["reason"] == "cooldown" and 419 <= result["retry_after_seconds"] <= 420
    obys_mailer.send_mail.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["url", "smtp"])
async def test_config_missing(setup, monkeypatch, missing):
    if missing == "url":
        monkeypatch.delenv("OBYS_DOCS_URL")
    else:
        monkeypatch.setattr(obys_mailer, "is_available", lambda: False)
    out = await svc.send_reminder({"role": "admin"}, "biz", "e1")
    assert out["results"][0]["reason"] == "config_missing"
    obys_mailer.send_mail.assert_not_called()


@pytest.mark.asyncio
async def test_install_url_fallback_and_sanitized_failure(setup, monkeypatch):
    monkeypatch.delenv("OBYS_DOCS_URL")
    monkeypatch.setenv("OBYS_APP_INSTALL_URL", "https://example.test/app")
    obys_mailer.send_mail.side_effect = RuntimeError("employee@example.test secret")
    out = await svc.send_reminder({"role": "admin"}, "biz", "e1")
    assert "https://example.test/app" in obys_mailer.send_mail.call_args.args[2]
    assert out["results"][0]["reason"] == "delivery_failed"
    assert "secret" not in json.dumps([out, setup.logs])


@pytest.mark.asyncio
async def test_missing_types_scoped_to_business(setup, monkeypatch):
    required = svc.finance._required_document_types()
    docs = [{"tenant_id": "22222222-2222-4222-8222-222222222222", "business_id": "elsewhere", "employee_email": "employee@example.test",
             "document_type": m["type"], "status": "uploaded"} for m in required]
    docs.append({"tenant_id": "22222222-2222-4222-8222-222222222222", "business_id": "biz", "employee_request_id": "e1", "document_type": required[0]["type"], "status": "uploaded"})
    docs.append({"tenant_id": "22222222-2222-4222-8222-222222222222", "business_id": "biz", "employee_request_id": "someone-else", "document_type": required[1]["type"], "status": "uploaded"})
    docs.append({"tenant_id": "22222222-2222-4222-8222-222222222222", "business_id": "biz", "employee_request_id": "e1", "document_type": required[2]["type"], "status": "rejected"})
    monkeypatch.setattr(svc.finance, "_read_hr", lambda *a: docs)
    out = await svc.list_missing({"role": "admin"}, "biz")
    assert out["items"][0]["missing_documents"] == [m["label"] for m in required[1:]]
    docs.extend({"tenant_id": "22222222-2222-4222-8222-222222222222", "business_id": "biz", "employee_request_id": "e1", "document_type": m["type"], "status": "uploaded"} for m in required)
    assert (await svc.list_missing({"role": "admin"}, "biz"))["total"] == 0
    with pytest.raises(HTTPException) as exc:
        await svc.send_reminder({"role": "admin"}, "biz", "e1")
    assert exc.value.status_code == 404


@pytest.mark.parametrize("display_name", ["", "오비서"])
@pytest.mark.parametrize("starttls", ["true", "false"])
def test_mailer_headers(monkeypatch, display_name, starttls):
    monkeypatch.setenv("OBYS_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("OBYS_SMTP_FROM", "obys@example.test")
    monkeypatch.setenv("OBYS_SMTP_FROM_NAME", display_name)
    monkeypatch.setenv("OBYS_SMTP_STARTTLS", starttls)
    monkeypatch.delenv("OBYS_SMTP_USER", raising=False)
    smtp = Mock()
    client = Mock()
    smtp.return_value.__enter__ = Mock(return_value=client)
    smtp.return_value.__exit__ = Mock(return_value=False)
    client.send_message.return_value = {}
    monkeypatch.setattr(obys_mailer.smtplib, "SMTP", smtp)
    obys_mailer.send_mail("employee@example.test", "안내", "본문")
    message = client.send_message.call_args.args[0]
    assert parsedate_to_datetime(message["Date"]).tzinfo is not None
    assert str(message["Message-ID"]).endswith("@example.test>")
    assert parseaddr(str(message["From"])) == (display_name, "obys@example.test")
    assert client.starttls.call_count == (1 if starttls == "true" else 0)


@pytest.mark.asyncio
async def test_no_email_skipped(setup, monkeypatch):
    monkeypatch.setattr(svc.finance, "list_approved_employees", lambda *a: [{"id": "e1", "name": "직원"}])
    out = await svc.send_reminder({"role": "admin"}, "biz", "e1")
    assert out["results"][0]["reason"] == "no_email"
    obys_mailer.send_mail.assert_not_called()


@pytest.mark.asyncio
async def test_undefined_requirements_only_zero_uploads(setup, monkeypatch):
    monkeypatch.setattr(svc.finance, "_required_document_types", lambda: [])
    assert (await svc.list_missing({"role": "admin"}, "biz"))["total"] == 1
    monkeypatch.setattr(svc.finance, "_read_hr", lambda *a: [
        {"tenant_id": "22222222-2222-4222-8222-222222222222", "business_id": "biz",
         "employee_request_id": "e1", "document_type": "other", "status": "uploaded"}])
    assert (await svc.list_missing({"role": "admin"}, "biz"))["total"] == 0
