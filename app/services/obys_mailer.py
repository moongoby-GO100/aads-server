"""환경변수로 설정하는 오비서 설치 안내 메일러."""
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid, parseaddr
from datetime import datetime, timezone


def is_available() -> bool:
    return bool(os.getenv("OBYS_SMTP_HOST", "").strip() and os.getenv("OBYS_SMTP_FROM", "").strip())


def send_mail(recipient: str, subject: str, body: str) -> None:
    message = EmailMessage()
    sender = parseaddr(os.environ["OBYS_SMTP_FROM"])[1]
    name = os.getenv("OBYS_SMTP_FROM_NAME", "").strip()
    message["From"] = formataddr((name, sender)) if name else os.environ["OBYS_SMTP_FROM"]
    message["Date"] = format_datetime(datetime.now(timezone.utc))
    message["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    with smtplib.SMTP(os.environ["OBYS_SMTP_HOST"], int(os.getenv("OBYS_SMTP_PORT", "587")), timeout=10) as client:
        if os.getenv("OBYS_SMTP_STARTTLS", "true").lower() not in {"false", "0", "no"}:
            client.starttls(context=ssl.create_default_context())
        if os.getenv("OBYS_SMTP_USER"):
            client.login(os.environ["OBYS_SMTP_USER"], os.getenv("OBYS_SMTP_PASSWORD", ""))
        if client.send_message(message):
            raise smtplib.SMTPException("recipient_refused")
