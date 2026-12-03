"""기존 입사서류 필수 기준에 따른 관리자 이메일 안내."""
import math
import os
from datetime import datetime, timezone

from fastapi import HTTPException
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.services.obys_app_install import ws, finance
from app.services import obys_mailer
from app.services.yeoljeong_ops_service import _insert_audit_log_conn


class ReminderIn(BaseModel):
    model_config = {"extra": "forbid"}
    employee_id: str


async def _authorize(user, business_id):
    ws._require_attendance_admin(user)
    try:
        await ws._clock_business(user, business_id)
    except HTTPException as exc:
        if exc.status_code in (403, 404):
            raise HTTPException(404, "서류 안내 대상을 찾을 수 없습니다") from exc
        raise


def _targets(user, business_id):
    employees = finance.list_approved_employees(user, business_id)
    # _read_hr 는 SQL 및 파일 모드 모두 현재 tenant 로 제한한다.
    documents = [d for d in finance._read_hr("onboarding_documents", user)
                 if finance._record_business_id(d) == business_id and not d.get("deleted_at")]
    required = finance._required_document_types()
    result = []
    for emp in employees:
        email = str(emp.get("email") or emp.get("employee_email") or "").strip()
        employee_id = str(emp.get("id") or "")
        uploaded = [d for d in documents if (
            str(d.get("employee_request_id")) == employee_id if d.get("employee_request_id")
            else bool(email and str(d.get("employee_email") or "").strip().lower() == email.lower()))
            and str(d.get("status") or "uploaded").lower() not in
            finance.ONBOARDING_RESUBMIT_STATUSES | {"superseded", "deleted", "missing"}]
        present = {d.get("document_type") for d in uploaded}
        missing = [m["label"] for m in required if m["type"] not in present]
        if (required and missing) or (not required and not uploaded):
            result.append(({"employee_id": employee_id,
                            "employee_name": emp.get("name") or emp.get("employee_name") or "",
                            "branch": emp.get("branch") or "", "missing_documents": missing,
                            "email_masked": email[:1] + "***@***" if email else ""}, email))
    return result


async def list_missing(user, business_id):
    await _authorize(user, business_id)
    targets = await run_in_threadpool(_targets, user, business_id)
    return {"items": [item for item, _ in targets], "total": len(targets)}


async def send_reminder(user, business_id, employee_id):
    await _authorize(user, business_id)
    tenant = ws.upload_svc._tenant(user)
    conn = await ws.upload_svc._connect()
    try:
        async with conn.transaction():
            await ws.upload_svc._require_business(conn, tenant, business_id)
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                               f"document_reminder:{tenant}:{business_id}:{employee_id}")
            targets = await run_in_threadpool(_targets, user, business_id)
            target = next((t for t in targets if t[0]["employee_id"] == employee_id), None)
            if target is None:
                raise HTTPException(404, "서류 안내 대상을 찾을 수 없습니다")
            item, email = target
            result = {"channel": "email", "status": "skipped", "reason": "",
                      "target_masked": item["email_masked"]}
            last = await conn.fetchval(
                """SELECT MAX(created_at) FROM yeoljeong_audit_logs
                   WHERE business_id=$1 AND resource_type='onboarding_documents' AND resource_id=$2
                     AND action='document_reminder.send' AND details->>'tenant_id'=$3
                     AND details->>'channel'='email' AND details->>'status'='sent'""",
                business_id, employee_id, str(tenant))
            remaining = max(0, math.ceil(600 - (datetime.now(timezone.utc) - last).total_seconds())) if last else 0
            url = os.getenv("OBYS_DOCS_URL", "").strip() or os.getenv("OBYS_APP_INSTALL_URL", "").strip()
            if not url or not obys_mailer.is_available():
                result["reason"] = "config_missing"
            elif remaining:
                result.update(reason="cooldown", retry_after_seconds=remaining)
            elif not email:
                result["reason"] = "no_email"
            else:
                body = ("오비서 서류 등록 안내\n미등록 서류: " +
                        (", ".join(item["missing_documents"]) or "등록된 서류 없음") +
                        f"\n오비서 앱 → 입사서류 → 서류 등록\n{url}")
                try:
                    await run_in_threadpool(obys_mailer.send_mail, email, "오비서 서류 등록 안내", body)
                    result.update(status="sent", reason="sent")
                except Exception:
                    result.update(status="failed", reason="delivery_failed")
            await _insert_audit_log_conn(
                conn, business_id=business_id, actor=str(user.get("user_id") or "admin"),
                action="document_reminder.send", resource_type="onboarding_documents", resource_id=employee_id,
                details={**result, "tenant_id": str(tenant)})
            return {"employee_id": employee_id, "results": [result]}
    finally:
        await conn.close()
