"""ACCT-CONTRACT-EMAIL-NOTIFY — 계약서 서명 요청·서명 완료 알림의 이메일 채널."""
import asyncio
import smtplib
import threading

import pytest

from app.services import obys_mailer, yeoljeong_contract_notify as notify, yeoljeong_ops_service

EMAIL = "member@example.com"
CONTRACT = {
    "id": "contract-1",
    "business_id": "biz-mia",
    "branch": "열정국밥_미아점",
    "employee_name": "가입 직원",
    "employee_email": EMAIL,
    "print_title": "근로계약서",
    "sign_token": "tok-123",
    "wage": 2800000,
    "wage_composition": "기본급 2,800,000원",
}
EVENTS = ("signature_requested", "signed")


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    """실제 SMTP·알림센터를 절대 건드리지 않는다."""
    for name in (notify.CHANNELS_ENV, notify.SIGN_URL_ENV, notify.APP_URL_ENV, "OBYS_SMTP_HOST", "OBYS_SMTP_FROM"):
        monkeypatch.delenv(name, raising=False)

    async def fake_create_notification(**kwargs):
        return kwargs

    monkeypatch.setattr(yeoljeong_ops_service, "create_notification", fake_create_notification)
    sent = []

    def fake_send_mail(recipient, subject, body):
        sent.append({"recipient": recipient, "subject": subject, "body": body, "thread": threading.get_ident()})

    monkeypatch.setattr(obys_mailer, "send_mail", fake_send_mail)
    return sent


def _configure_smtp(monkeypatch):
    monkeypatch.setenv("OBYS_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("OBYS_SMTP_FROM", "noreply@example.test")


def _dispatch(contract=CONTRACT, event="signature_requested"):
    return asyncio.run(notify.dispatch(contract, event))


def _by_channel(results):
    return {item["channel"]: item for item in results}


@pytest.mark.parametrize("event", EVENTS)
def test_configured_smtp_sends_off_the_event_loop_thread(isolated, monkeypatch, event):
    _configure_smtp(monkeypatch)
    email = _by_channel(_dispatch(event=event))["email"]

    assert email == {"channel": "email", "status": "sent", "target_masked": "me****@example.com", "error_detail": ""}
    assert len(isolated) == 1
    assert isolated[0]["recipient"] == EMAIL
    assert (isolated[0]["subject"], isolated[0]["body"]) == notify.compose_message(CONTRACT, event)
    assert isolated[0]["thread"] != threading.get_ident()


def test_unconfigured_smtp_is_skipped(isolated):
    email = _by_channel(_dispatch())["email"]
    assert (email["status"], email["error_detail"]) == ("skipped", "smtp_not_configured")
    assert isolated == []


def test_missing_employee_email_is_skipped(isolated, monkeypatch):
    _configure_smtp(monkeypatch)
    email = _by_channel(_dispatch({**CONTRACT, "employee_email": ""}))["email"]
    assert (email["status"], email["error_detail"]) == ("skipped", "no_employee_email")
    assert isolated == []


def test_disabled_channel_never_sends(isolated, monkeypatch):
    _configure_smtp(monkeypatch)
    monkeypatch.setenv(notify.CHANNELS_ENV, "inapp")
    email = _by_channel(_dispatch())["email"]
    assert (email["status"], email["error_detail"]) == ("skipped", "channel_disabled")
    assert isolated == []


def test_send_failure_is_recorded_without_raising_or_leaking_address(monkeypatch):
    _configure_smtp(monkeypatch)

    def broken_send_mail(recipient, subject, body):
        raise smtplib.SMTPRecipientsRefused({recipient: (550, b"rejected")})

    monkeypatch.setattr(obys_mailer, "send_mail", broken_send_mail)
    results = _dispatch()
    by_channel = _by_channel(results)

    assert by_channel["email"]["status"] == "failed"
    assert by_channel["email"]["error_detail"].startswith("SMTPRecipientsRefused")
    assert EMAIL not in by_channel["email"]["error_detail"]
    assert by_channel["inapp"]["status"] == "sent"
    assert {"sms", "alimtalk"} <= set(by_channel)
    assert notify.summarize(results) == "sent"


def test_default_channels_include_email():
    assert "email" in notify.KNOWN_CHANNELS
    assert notify.DEFAULT_CHANNELS == ("inapp", "email")
    assert notify.enabled_channels() == {"inapp", "email"}


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [(("skipped", "sent"), "sent"), (("skipped", "skipped"), "skipped"), (("skipped", "failed"), "failed")],
)
def test_summarize_counts_email_like_other_channels(statuses, expected):
    results = [{"channel": channel, "status": status} for channel, status in zip(("sms", "email"), statuses)]
    assert notify.summarize(results) == expected


@pytest.mark.parametrize("event", EVENTS)
def test_mail_body_has_no_wage_amount(isolated, monkeypatch, event):
    _configure_smtp(monkeypatch)
    _dispatch(event=event)
    text = isolated[0]["subject"] + isolated[0]["body"]
    assert "2800000" not in text and "2,800,000" not in text


def test_app_shortcut_is_added_only_without_sign_url(isolated, monkeypatch):
    _configure_smtp(monkeypatch)
    _dispatch()
    assert "오비서 바로가기:" not in isolated[-1]["body"]

    monkeypatch.setenv(notify.APP_URL_ENV, "https://obys.example.test/app")
    _dispatch()
    assert isolated[-1]["body"].endswith("\n오비서 바로가기: https://obys.example.test/app")

    monkeypatch.setenv(notify.SIGN_URL_ENV, "https://obys.example.test/sign")
    _dispatch()
    assert "yf_contract_token=tok-123" in isolated[-1]["body"]
    assert "오비서 바로가기:" not in isolated[-1]["body"]
