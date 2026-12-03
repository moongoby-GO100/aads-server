"""직원별 앱 설치·마지막 앱 접속 기록. 원본 UA·IP·위치는 저장하지 않는다."""
import re
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.api import obys_workspaces as ws
from app.services import yeoljeong_finance_service as finance

# 같은 값이면 last_seen_at 갱신도 이 간격 안에서는 건너뛴다(하루 1회 이상 쓰기 제한).
WRITE_INTERVAL = timedelta(days=1)


class PingIn(BaseModel):
    model_config = {"extra": "forbid"}
    display_mode: Literal["standalone", "browser"]
    platform: Literal["ios", "android", "desktop", "other"] = "other"
    event: Literal["launch", "appinstalled"] = "launch"


def ua_family(user_agent: str | None) -> str:
    """UA 원문에서 브라우저 계열 이름만 뽑는다. 원문은 어디에도 남기지 않는다."""
    ua = str(user_agent or "")
    for name, pattern in (
        ("samsung", r"SamsungBrowser"), ("edge", r"Edg(?:e|A|iOS)?/"), ("firefox", r"Firefox/|FxiOS"),
        ("chrome", r"Chrome/|CriOS"), ("safari", r"Safari/"),
    ):
        if re.search(pattern, ua):
            return name
    return "other"


def _same(row, payload: PingIn, family: str) -> bool:
    return (row["display_mode"] == payload.display_mode and row["platform"] == payload.platform
            and row["user_agent_family"] == family and payload.event != "appinstalled")


def row_status(row) -> dict:
    """행 하나를 화면용 상태로 바꾼다. row 가 없으면 '기록 없음'."""
    if not row:
        return {"state": "none", "last_standalone_at": None, "appinstalled_at": None, "last_seen_at": None, "platform": None}
    if row["last_standalone_at"]:
        state = "app_used"
    elif row["appinstalled_at"]:
        state = "installed"
    else:
        state = "browser_only"
    return {"state": state, "platform": row["platform"],
            "last_standalone_at": ws._json_value(row["last_standalone_at"]),
            "appinstalled_at": ws._json_value(row["appinstalled_at"]),
            "last_seen_at": ws._json_value(row["last_seen_at"])}


async def ping(user, business_id: str, payload: PingIn, user_agent: str | None, now: datetime | None = None):
    identity = ws._clock_identity(user)  # 활성 멤버십 + 이메일 필수. 본인 이메일은 로그인 정보에서만 가져온다.
    await ws._clock_business(user, business_id)
    tenant = ws.upload_svc._tenant(user)
    family = ua_family(user_agent)
    now = now or datetime.now(timezone.utc)
    standalone = payload.display_mode == "standalone"
    conn = await ws.upload_svc._connect()
    try:
        async with conn.transaction():
            await ws.upload_svc._require_business(conn, tenant, business_id)
            row = await conn.fetchrow(
                "SELECT * FROM obys_app_install_status WHERE business_id=$1 AND user_email=$2 AND tenant_id=$3 FOR UPDATE",
                business_id, identity["email"], tenant)
            if row and _same(row, payload, family) and now - row["updated_at"] < WRITE_INTERVAL:
                return {"recorded": False}
            installed_at = now if payload.event == "appinstalled" else None
            await conn.execute(
                """INSERT INTO obys_app_install_status
                   (tenant_id,business_id,user_email,platform,display_mode,first_standalone_at,last_standalone_at,
                    last_seen_at,appinstalled_at,user_agent_family,updated_at)
                   VALUES ($1,$2,$3,$4,$5,$6,$6,$7,$8,$9,$7)
                   ON CONFLICT (business_id,user_email) DO UPDATE SET
                     platform=EXCLUDED.platform, display_mode=EXCLUDED.display_mode,
                     first_standalone_at=COALESCE(obys_app_install_status.first_standalone_at, EXCLUDED.first_standalone_at),
                     last_standalone_at=COALESCE(EXCLUDED.last_standalone_at, obys_app_install_status.last_standalone_at),
                     last_seen_at=EXCLUDED.last_seen_at,
                     appinstalled_at=COALESCE(obys_app_install_status.appinstalled_at, EXCLUDED.appinstalled_at),
                     user_agent_family=EXCLUDED.user_agent_family, updated_at=EXCLUDED.updated_at
                   WHERE obys_app_install_status.tenant_id=EXCLUDED.tenant_id""",
                tenant, business_id, identity["email"], payload.platform, payload.display_mode,
                now if standalone else None, now, installed_at, family)
            return {"recorded": True}
    finally:
        await conn.close()


async def status(user, business_id: str):
    ws._require_attendance_admin(user)  # owner/admin 만
    await ws._clock_business(user, business_id)
    tenant = ws.upload_svc._tenant(user)
    employees = await run_in_threadpool(finance.list_approved_employees, user, business_id)
    conn = await ws.upload_svc._connect()
    try:
        await ws.upload_svc._require_business(conn, tenant, business_id)
        rows = await conn.fetch(
            "SELECT * FROM obys_app_install_status WHERE tenant_id=$1 AND business_id=$2", tenant, business_id)
    finally:
        await conn.close()
    by_email = {str(r["user_email"]).lower(): r for r in rows}
    items = []
    for emp in employees:
        email = str(emp.get("email") or emp.get("employee_email") or "").strip().lower()
        items.append({"employee_id": emp.get("id"), "employee_name": emp.get("name") or emp.get("employee_name") or "",
                      "branch": emp.get("branch") or "", "email_masked": emp.get("email_masked") or "",
                      **row_status(by_email.get(email))})
    used = sum(1 for i in items if i["state"] == "app_used")
    return {"items": items, "total": len(items), "app_used": used}


class InviteIn(BaseModel):
    model_config = {"extra": "forbid"}
    employee_id: str
    channels: list[Literal["email", "sms"]] = ["email", "sms"]


def _invite_phone(user, business_id, employee):
    phone = employee.get("phone") or employee.get("employee_phone")
    if not phone:
        contracts = finance.list_contracts(user)
        current = finance._derive_current_employment(
            contracts, employee_email=str(employee.get("email") or employee.get("employee_email") or ""),
            employee_request_id=str(employee.get("id") or ""), business_id=business_id)
        contract_id = (current or {}).get("contract_id") or employee.get("current_employment_contract_id")
        for contract in contracts:
            if (contract_id and str(contract.get("id")) == str(contract_id)
                    and finance._contract_business_id(contract) == business_id):
                phone = contract.get("employee_phone")
                break
    return re.sub(r"\D", "", str(phone or ""))


async def send_invite(user, business_id: str, employee_id: str, channels=None):
    import math
    import os
    from fastapi import HTTPException
    from app.services import aligo_client, obys_mailer
    from app.services.yeoljeong_ops_service import _insert_audit_log_conn

    ws._require_attendance_admin(user)
    denied = "설치 안내 대상에 접근할 수 없습니다"
    try:
        await ws._clock_business(user, business_id)
    except HTTPException as exc:
        if exc.status_code in (403, 404):
            raise HTTPException(exc.status_code, denied) from exc
        raise
    employees = await run_in_threadpool(finance.list_approved_employees, user, business_id)
    employee = next((e for e in employees if str(e.get("id")) == employee_id), None)
    if employee is None:
        raise HTTPException(404, denied)
    channels = list(dict.fromkeys(["email", "sms"] if channels is None else channels))
    if not set(channels) <= {"email", "sms"}:
        raise HTTPException(422, "지원하지 않는 발송 채널입니다")
    email = str(employee.get("email") or employee.get("employee_email") or "").strip()
    phone = await run_in_threadpool(_invite_phone, user, business_id, employee) if "sms" in channels else ""
    targets = {"email": email, "sms": phone}
    masked = {"email": (email[:1] + "***@***") if email else "", "sms": ("***" + phone[-4:]) if phone else ""}
    url = os.getenv("OBYS_APP_INSTALL_URL", "").strip()
    body = (f"오비서 설치 안내\n{url}\n안드로이드: 크롬 메뉴 → 홈 화면에 추가\n"
            "아이폰: 사파리 공유 → 홈 화면에 추가")
    tenant = str(ws.upload_svc._tenant(user))
    results = []
    conn = await ws.upload_svc._connect()
    try:
        async with conn.transaction():
            await ws.upload_svc._require_business(conn, ws.upload_svc._tenant(user), business_id)
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"app_install.invite:{tenant}:{business_id}:{employee_id}")
            for channel in channels:
                result = {"channel": channel, "status": "skipped", "target_masked": masked[channel], "reason": ""}
                last = await conn.fetchval(
                    """SELECT MAX(created_at) FROM yeoljeong_audit_logs
                       WHERE business_id=$1 AND resource_type='app_install' AND resource_id=$2
                         AND action='app_install.invite' AND details->>'channel'=$3
                         AND details->>'status'='sent' AND details->>'tenant_id'=$4""",
                    business_id, employee_id, channel, tenant)
                remaining = max(0, math.ceil(600 - (datetime.now(timezone.utc) - last).total_seconds())) if last else 0
                if not url:
                    result["reason"] = "install_url_unset"
                elif remaining:
                    result.update(reason="cooldown", retry_after_seconds=remaining)
                elif channel == "email" and not obys_mailer.is_available():
                    result["reason"] = "smtp_unset"
                elif channel == "sms" and (not aligo_client.is_available() or not os.getenv("ALIGO_SENDER", "").strip()):
                    result["reason"] = "aligo_unavailable"
                elif not targets[channel]:
                    result["reason"] = "no_email" if channel == "email" else "no_phone"
                else:
                    try:
                        if channel == "email":
                            await run_in_threadpool(obys_mailer.send_mail, email, "오비서 설치 안내", body)
                        else:
                            response = await aligo_client.send_sms(phone, body, sender=os.environ["ALIGO_SENDER"], title="오비서 설치 안내")
                            if str(response.get("result_code")) != "1":
                                raise RuntimeError("provider_rejected")
                        result.update(status="sent", reason="sent")
                    except Exception:
                        result.update(status="failed", reason="delivery_failed")
                await _insert_audit_log_conn(
                    conn, business_id=business_id, actor=str(user.get("user_id") or "admin"),
                    action="app_install.invite", resource_type="app_install", resource_id=employee_id,
                    details={**result, "tenant_id": tenant})
                results.append(result)
    finally:
        await conn.close()
    return {"employee_id": employee_id, "results": results}
