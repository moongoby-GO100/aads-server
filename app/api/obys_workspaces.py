"""Tenant-safe, database-backed workspace API for the OBYS V4.1 UI.

The V4.1 screen has many route-specific views, but the durable source remains
the existing OBYS ledgers.  This adapter exposes a stable read contract without
copying data into a second set of tables or falling back to demo rows.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
from decimal import Decimal
import json
import hashlib
import logging
import math
import re
from typing import Any, Annotated, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from app.services.obys_attendance_month_close import assert_month_open
from app.api import acct_purchase, acct_source_ledger, acct_source_documents
from app.auth import get_current_user
from app.services import obys_attendance_default as attendance_default
from app.services import obys_upload_service as upload_svc
from app.services import yeoljeong_finance_service as finance_svc


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/workspaces", tags=["obys-workspaces"])


class WorkspaceManualRecord(BaseModel):
    model_config = {"extra": "forbid"}
    occurred_on: str = Field(min_length=10, max_length=10)
    counterparty: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=500)
    supply_amount: Decimal = Field(default=Decimal("0"), ge=0)
    tax_amount: Decimal = Field(default=Decimal("0"), ge=0)
    total_amount: Decimal = Field(gt=0)
    card_last4: str = Field(default="", max_length=4)
    direction: str = Field(default="in", pattern=r"^(in|out)$")
    account_label: str = Field(default="", max_length=100)
    ledger_category: Literal["sales", "purchase"] | None = None

ROUTES = frozenset(
    {
        "home", "tasks", "reports", "documents", "sales", "orders", "cards",
        "settlements", "accounts", "receivables", "unmatched", "purchases",
        "suppliers", "inventory", "purchase-orders", "employees", "attendance",
        "payroll", "hr-docs", "tax-evidence", "tax-gap", "journals",
        "tax-returns", "approvals", "audit-history", "alerts", "errors",
        "businesses", "branches", "margins", "menu-costs", "integrations",
        "sales-connect", "bank-connect", "tax-connect", "access-log",
    }
)

LEDGER_ROUTES = {
    "sales": "sales",
    "orders": "sales",
    "settlements": "sales",
    "purchases": "purchase",
    "suppliers": "purchase",
    "tax-evidence": "purchase",
    "tax-gap": "purchase",
}

# ACCT source categories retain their own evidence and transaction semantics.
ACCT_SOURCE_ROUTES = {
    "sales": "sales",
    "purchases": "purchase",
    "suppliers": "purchase",
    "cards": "card",
    "accounts": "bank",
    "tax-evidence": "evidence",
}
BANK_ROUTES = frozenset({"accounts", "receivables", "unmatched"})
DEDICATED_KINDS = frozenset({"branch", "margin", "menu-cost", "tax-connect"})
CARD_ROUTES = frozenset({"cards"})
JOURNAL_ROUTES = frozenset({"journals"})

GENERIC_ROUTE_SQL: dict[str, tuple[str, str]] = {
    "tasks": ("SELECT id,title,description,requested_by,status,priority,created_at FROM yeoljeong_approvals WHERE business_id=$1 ORDER BY created_at DESC LIMIT 500", "yeoljeong_approvals"),
    "reports": ("SELECT id,report_type,period_start,period_end,status,total_sales,total_purchases,vat_payable,tax_amount,created_at FROM yeoljeong_tax_reports WHERE business_id=$1 ORDER BY period_end DESC LIMIT 500", "yeoljeong_tax_reports"),
    "documents": ("SELECT id,category,original_filename,status,imported_rows,duplicate_rows,rejected_rows,created_by,created_at FROM yeoljeong_uploads WHERE business_id=$1 AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 500", "yeoljeong_uploads"),
    "inventory": ("SELECT id,branch_id,name,category,unit,current_stock,min_stock,unit_cost,supplier,updated_at FROM yeoljeong_inventory_items WHERE business_id=$1 ORDER BY name LIMIT 500", "yeoljeong_inventory_items"),
    "purchase-orders": ("SELECT id,branch_id,order_date,supplier,status,total_amount,items,received_at,invoice_number,created_at FROM yeoljeong_purchase_orders WHERE business_id=$1 ORDER BY order_date DESC LIMIT 500", "yeoljeong_purchase_orders"),
    "employees": ("SELECT id,employee_name,employee_email_masked,business_id,branch,role,status,requested_at,reviewed_at FROM yeoljeong_employee_join_requests WHERE business_id=$1 AND deleted_at IS NULL AND status <> 'archived' ORDER BY requested_at DESC LIMIT 500", "yeoljeong_employee_join_requests"),
    "attendance": ("SELECT id,employee_name,employee_email,branch,work_date,start_at,end_at,break_minutes,worked_minutes,hourly_wage,status,memo,created_at,updated_at FROM yeoljeong_attendance_records WHERE business_id=$1 AND deleted_at IS NULL ORDER BY work_date DESC LIMIT 500", "yeoljeong_attendance_records"),
    "payroll": ("SELECT id,employee_name,employee_email,branch,payroll_month,gross_pay,tax_withholding,insurance_deduction,other_deduction,(tax_withholding+insurance_deduction+other_deduction) AS total_deductions,net_pay,status,created_at FROM yeoljeong_payroll_statements WHERE business_id=$1 AND deleted_at IS NULL ORDER BY payroll_month DESC LIMIT 500", "yeoljeong_payroll_statements"),
    "hr-docs": ("SELECT id,employee_name,branch,document_type,document_label,status,original_filename,issue_date,uploaded_at,expires_at,superseded_by FROM yeoljeong_onboarding_documents WHERE business_id=$1 AND deleted_at IS NULL ORDER BY uploaded_at DESC LIMIT 500", "yeoljeong_onboarding_documents"),
    "tax-returns": ("SELECT id,report_type,period_start,period_end,status,total_sales,total_purchases,vat_payable,tax_amount,submitted_at,created_at FROM yeoljeong_tax_reports WHERE business_id=$1 ORDER BY period_end DESC LIMIT 500", "yeoljeong_tax_reports"),
    "approvals": ("SELECT id,approval_type,reference_id,title,description,requested_by,status,priority,created_at FROM yeoljeong_approvals WHERE business_id=$1 ORDER BY created_at DESC LIMIT 500", "yeoljeong_approvals"),
    "audit-history": ("SELECT id,actor,action,resource_type,resource_id,details,created_at FROM yeoljeong_audit_logs WHERE business_id=$1 ORDER BY created_at DESC LIMIT 500", "yeoljeong_audit_logs"),
    "alerts": ("SELECT id,notification_type,title,body,reference_type,reference_id,is_read,created_at FROM yeoljeong_notifications WHERE business_id=$1 ORDER BY created_at DESC LIMIT 500", "yeoljeong_notifications"),
    "branches": ("SELECT id,name,status,address,sort_order,updated_at FROM yeoljeong_branches WHERE business_id=$1 AND deleted_at IS NULL ORDER BY sort_order,id LIMIT 500", "yeoljeong_branches"),
    "margins": ("SELECT id,category,occurred_on,counterparty,description,total_amount,source,created_at FROM yeoljeong_manual_ledger_entries WHERE business_id=$1 AND deleted_at IS NULL ORDER BY occurred_on DESC LIMIT 500", "yeoljeong_manual_ledger_entries"),
    "menu-costs": ("SELECT id,name,category,unit,current_stock,unit_cost,supplier,updated_at FROM yeoljeong_inventory_items WHERE business_id=$1 ORDER BY name LIMIT 500", "yeoljeong_inventory_items"),
    "integrations": ("SELECT id,bank_name,account_number_masked,account_alias,connection_type,status,last_synced_at,last_sync_status,last_sync_transaction_count,updated_at FROM yeoljeong_bank_accounts WHERE business_id=$1 ORDER BY updated_at DESC LIMIT 500", "yeoljeong_bank_accounts"),
    "sales-connect": ("SELECT row_id AS id,branch,payload,updated_at FROM yeoljeong_platform_accounts WHERE business_id=$1 AND deleted_at IS NULL ORDER BY updated_at DESC LIMIT 500", "yeoljeong_platform_accounts"),
    "bank-connect": ("SELECT id,bank_name,account_number_masked,account_alias,connection_type,status,last_synced_at,last_sync_status,last_sync_transaction_count,updated_at FROM yeoljeong_bank_accounts WHERE business_id=$1 ORDER BY updated_at DESC LIMIT 500", "yeoljeong_bank_accounts"),
    "tax-connect": ("SELECT id,report_type,period_start,period_end,status,submitted_at,updated_at FROM yeoljeong_tax_reports WHERE business_id=$1 ORDER BY updated_at DESC LIMIT 500", "yeoljeong_tax_reports"),
    "access-log": ("SELECT id,actor,action,resource_type,resource_id,details,created_at FROM yeoljeong_audit_logs WHERE business_id=$1 ORDER BY created_at DESC LIMIT 500", "yeoljeong_audit_logs"),
    "errors": ("SELECT row_id AS id,branch,payload,updated_at FROM yeoljeong_delivery_collection_status WHERE business_id=$1 AND deleted_at IS NULL ORDER BY updated_at DESC LIMIT 500", "yeoljeong_delivery_collection_status"),
}


_MANAGER_ROLES = frozenset({"owner", "admin"})

# 표에 없는 라우트는 기존처럼 활성 멤버(owner/admin/member/viewer) 모두 조회한다.
# attendance 는 표 밖에서 따로 처리한다: 직원 근태 화면이 같은 목록 API 를 쓰므로
# member 는 본인 행만 허용하고 viewer 는 막는다(_attendance_read_scope).
ROUTE_READ_ROLES: dict[str, frozenset[str]] = {
    "payroll": _MANAGER_ROLES,
    "employees": _MANAGER_ROLES,
    "hr-docs": _MANAGER_ROLES,
    "audit-history": _MANAGER_ROLES,
    "access-log": _MANAGER_ROLES,
    "integrations": _MANAGER_ROLES,
    "bank-connect": _MANAGER_ROLES,
    "sales-connect": _MANAGER_ROLES,
    "tax-connect": _MANAGER_ROLES,
    # 원가·마진은 급여 총지급액 합계를 인건비로 쓰므로 급여와 같은 범위로 막는다.
    "margins": _MANAGER_ROLES,
}

_ROUTE_FORBIDDEN = "이 화면은 소유자·관리자만 조회할 수 있습니다"

ATTENDANCE_OWN_SQL = (
    "SELECT id,employee_name,employee_email,branch,work_date,start_at,end_at,break_minutes,worked_minutes,"
    "hourly_wage,status,memo,created_at,updated_at FROM yeoljeong_attendance_records "
    "WHERE business_id=$1 AND deleted_at IS NULL AND lower(employee_email)=$2 "
    "ORDER BY work_date DESC LIMIT 500"
)


def _require_route_read(user: dict[str, Any], route: str) -> str | None:
    """라우트 열람 권한을 확인한다. 반환값은 본인 행으로 제한할 이메일(없으면 None).

    attendance: owner/admin 은 전체(None), member 는 본인 이메일(비어 있으면 ""), viewer 는 403.
    """
    allowed = ROUTE_READ_ROLES.get(route)
    if allowed is None and route != "attendance":
        return None
    role = upload_svc.tenant_session_for_user(user)["permissions"]["role"]
    if route == "attendance":
        if role in _MANAGER_ROLES:
            return None
        if role == "member":
            return str(user.get("email") or "").strip().lower()
        raise HTTPException(status_code=403, detail=_ROUTE_FORBIDDEN)
    if role not in allowed:
        raise HTTPException(status_code=403, detail=_ROUTE_FORBIDDEN)
    return None


def _import_category(route: str) -> str:
    if route in {"sales", "orders", "settlements"}:
        return "sales"
    if route in {"purchases", "suppliers", "tax-evidence", "tax-gap"}:
        return "purchase"
    if route in CARD_ROUTES:
        return "card"
    if route in BANK_ROUTES:
        return "transaction"
    raise HTTPException(status_code=409, detail="이 화면은 파일 원장 등록 대상이 아닙니다")


async def _read_upload(file: UploadFile) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        size += len(chunk)
        if size > upload_svc.MAX_BYTES:
            raise HTTPException(status_code=413, detail="파일은 10MB 이하여야 합니다")
        chunks.append(chunk)
    return b"".join(chunks)


def _route(value: str) -> str:
    route = str(value or "").strip()
    if route not in ROUTES:
        raise HTTPException(status_code=404, detail="지원하지 않는 오비서 화면입니다")
    return route


def _json_value(value: Any) -> Any:
    if isinstance(value, (date, datetime, time, UUID, Decimal)):
        return str(value)
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    return value


_SENSITIVE_RAW_KEY = re.compile(
    r"(?:password|passwd|secret|token|api[_-]?key|private|credential|"
    r"registration_no|resident|ssn|phone|email|account_number(?!_masked))",
    re.IGNORECASE,
)


def _public_raw(value: Any) -> Any:
    """Serialize DB source rows without returning credentials or identifiers."""
    if isinstance(value, dict):
        return {
            str(key): "[MASKED]" if _SENSITIVE_RAW_KEY.search(str(key)) else _public_raw(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_public_raw(item) for item in value]
    return _json_value(value)


def _amount(row: dict[str, Any]) -> Decimal:
    for key in ("total_amount", "amount", "debit_total", "credit_total", "source_total_amount", "supply_amount"):
        if row.get(key) is None:
            continue
        try:
            value = Decimal(str(row[key]))
            return -abs(value) if row.get("direction") == "out" else value
        except (ValueError, TypeError):
            continue
    return Decimal("0")


def _date_text(row: dict[str, Any]) -> str:
    for key in ("occurred_at", "occurred_on", "transaction_date", "work_date", "created_at"):
        if row.get(key):
            value = row[key]
            if key == "occurred_at":
                try:
                    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                    if parsed.tzinfo is not None:
                        return parsed.astimezone(ZoneInfo("Asia/Seoul")).date().isoformat()
                except ValueError:
                    pass
            return str(value)[:10]
    return ""


def _filter_source_dates(
    rows: list[tuple[str, dict[str, Any]]],
    date_from: str | None,
    date_to: str | None,
) -> list[tuple[str, dict[str, Any]]]:
    try:
        start = date.fromisoformat(date_from) if date_from else None
        end = date.fromisoformat(date_to) if date_to else None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="조회 날짜 형식이 올바르지 않습니다") from exc
    if start and end and start > end:
        raise HTTPException(status_code=422, detail="시작일은 종료일보다 늦을 수 없습니다")
    if not start and not end:
        return rows
    filtered: list[tuple[str, dict[str, Any]]] = []
    for kind, row in rows:
        row_date_text = _date_text(row)
        if not row_date_text:
            filtered.append((kind, row))
            continue
        try:
            row_date = date.fromisoformat(row_date_text)
        except ValueError:
            continue
        if start and row_date < start:
            continue
        if end and row_date > end:
            continue
        filtered.append((kind, row))
    return filtered


def _employee_label(kind: str, value: dict[str, Any]) -> str:
    name = str(value.get("employee_name") or "")
    masked = str(value.get("employee_email_masked") or "")
    return f"{name} ({masked})" if kind == "employees" and name and masked else name


DERIVED_RECORD_KINDS = frozenset({"report", "order", "receivable", "deposit"})


def _record(kind: str, row: dict[str, Any], business_name: str) -> dict[str, Any]:
    if kind in DERIVED_RECORD_KINDS:
        return _derived_record(kind, row, business_name)
    value = {key: _json_value(item) for key, item in row.items()}
    record_id = str(value.get("id") or value.get("voucher_no") or "")
    amount = _amount(row)
    status = str(value.get("status") or value.get("source") or "저장됨")
    counterparty = str(value.get("counterparty") or value.get("merchant") or "")
    description = str(value.get("description") or value.get("memo") or counterparty)
    display: dict[str, Any] = {
        "사업자": business_name,
        "일자": _date_text(row),
        "금액": f"{amount:,.0f}원",
        "상태": status,
        "거래처": counterparty,
        "매입처": counterparty,
        "입금처": counterparty,
        "담당자": str(value.get("created_by") or ""),
        "업무": str(value.get("title") or value.get("description") or value.get("action") or ""),
        "문서": str(value.get("original_filename") or value.get("document_label") or ""),
        "직원": _employee_label(kind, value),
        "지점": str(value.get("branch") or value.get("branch_id") or ""),
        "품목": str(value.get("name") or value.get("description") or ""),
        "수량": str(value.get("current_stock") or value.get("worked_minutes") or ""),
        "세목": str(value.get("report_type") or ""),
        "신고기간": " ~ ".join(filter(None, (str(value.get("period_start") or ""), str(value.get("period_end") or "")))),
        "세액": f"{Decimal(str(value.get('tax_amount') or value.get('vat_payable') or 0)):,.0f}원",
        "요청번호": record_id,
        "이벤트번호": record_id,
        "알림번호": record_id,
        "오류번호": record_id,
        "로그번호": record_id,
        "지점코드": record_id,
        "품목코드": record_id,
        "추천번호": record_id,
        "급여번호": record_id,
        "근태번호": record_id,
        "문서번호": record_id,
        "연동번호": record_id,
    }
    if kind == "ledger":
        category = str(value.get("category") or "")
        prefix = "SALE" if category == "sales" else "BUY"
        display.update(
            {
                "주문번호": record_id or prefix,
                "매입번호": record_id or prefix,
                "매출처·채널": counterparty or "직접 등록",
                "주문·취소": description or "매출",
                "품목": description,
                "증빙·지급": "등록 원장",
                "증빙": "등록 원장",
                "공급가": f"{Decimal(str(value.get('supply_amount') or amount)):,.0f}원",
                "세액": f"{Decimal(str(value.get('tax_amount') or 0)):,.0f}원",
            }
        )
    elif kind == "acct-source":
        # 진아서버 ACCT 원천 전표. 계정과목을 추정하지 않고 위하고 원값을 그대로 쓴다.
        display.update(
            {
                "주문번호": record_id,
                "매입번호": record_id,
                "매출처·채널": counterparty or "거래처 미기재",
                "매입처": counterparty or "거래처 미기재",
                "주문·취소": description or str(value.get("detail_type_label") or ""),
                "품목": description,
                "구분": str(value.get("detail_type_label") or ""),
                "증빙": str(value.get("evidence_label") or ""),
                "증빙·지급": str(value.get("evidence_label") or ""),
                "차변계정": str(value.get("debit_account") or "검토 필요"),
                "대변계정": str(value.get("credit_account") or "검토 필요"),
                "사업자번호": str(value.get("counterparty_biz_no") or ""),
                "원천전표번호": str(value.get("voucher_seq") or record_id),
                "카드코드": str(value.get("card_code") or "미기재"),
                "계정과목": str(value.get("debit_account") or "확인 필요"),
                "분개": status,
                "주요품목": description,
                "카드사": str(value.get("card_name") or ("카드 마스터 충돌 · 확인 필요" if value.get("card_master_status") == "conflict" else "원천 카드코드 " + str(value.get("card_code") or "미기재"))),
                "카드번호": str(value.get("card_number_masked") or "번호 미제공"),
                "가맹점": counterparty,
                "승인·취소": status,
                "거래번호": str(value.get("voucher_seq") or record_id),
                "계좌": str(value.get("account_label") or "식별자 확인 필요"),
                "거래유형": (
                    ("입금" if value.get("direction") == "in" else "출금")
                    if value.get("category") == "bank"
                    else "해당 없음"
                ),
                "매칭·미매칭": "원천 조회 · 매칭 미실행",
                "증빙번호": record_id,
                "공급가액": f"{Decimal(str(value.get('supply_amount') or 0)):,.0f}원",
                "공급가": f"{Decimal(str(value.get('supply_amount') or 0)):,.0f}원",
                "세액": f"{Decimal(str(value.get('tax_amount') or 0)):,.0f}원",
            }
        )
    elif kind == "uploaded":
        category = str(value.get("category") or "")
        display.update(
            {
                "주문번호": record_id,
                "매입번호": record_id,
                "매출처·채널": counterparty or "파일 등록",
                "주문·취소": description,
                "품목": description,
                "증빙·지급": "업로드 원장",
                "증빙": "업로드 원장",
            }
        )
    elif kind == "card":
        display.update(
            {
                "승인번호": record_id,
                "카드사": "사업용 카드",
                "카드번호": str(value.get("card_number_masked") or ""),
                "가맹점": str(value.get("merchant") or ""),
                "승인·취소": "승인",
            }
        )
    elif kind == "bank":
        direction = str(value.get("direction") or "")
        display.update(
            {
                "거래번호": record_id,
                "계좌": str(value.get("account_label") or "등록 계좌"),
                "입금처": counterparty,
                "매칭·미매칭": "미매칭" if not value.get("category") else "분류됨",
                "거래유형": "입금" if direction == "in" else "출금",
            }
        )
    elif kind == "bank-account":
        status = {
            "needs_auth": "인증 필요", "error": "오류 · 확인 필요",
            "inactive": "비활성", "connected": "연결됨", "active": "활성",
        }.get(status, status)
        bank = str(value.get("bank_name") or "은행 미확인")
        masked = str(value.get("account_number_masked") or "번호 미등록")
        description = str(value.get("account_alias") or bank)
        last_success = (
            str(value.get("last_synced_at") or "성공 이력 없음")
            if value.get("last_sync_status") == "success" else "성공 이력 미확인"
        )
        display.update({
            "서비스": bank, "기관": bank, "계좌·카드": masked,
            "계좌": f"{bank} {masked}", "마지막성공": last_success,
            "수집건수": str(value.get("last_sync_transaction_count") or 0) + "건",
            "상태": status, "수집상태": status,
            "연동방식": "수동 등록" if value.get("connection_type") == "manual" else str(value.get("connection_type") or "미확인"),
        })
    elif kind == "journal":
        lines = value.get("lines") or []
        if isinstance(lines, str):
            try:
                lines = json.loads(lines)
            except json.JSONDecodeError:
                lines = []
        debit = next((line for line in lines if line.get("side") == "debit" or Decimal(str(line.get("debit") or 0)) > 0), {})
        credit = next((line for line in lines if line.get("side") == "credit" or Decimal(str(line.get("credit") or 0)) > 0), {})
        display.update(
            {
                "전표번호": str(value.get("voucher_no") or record_id),
                "전표일자": str(value.get("transaction_date") or "")[:10],
                "차변계정": str(debit.get("account_name") or debit.get("account_code") or "검토 필요"),
                "대변계정": str(credit.get("account_name") or credit.get("account_code") or "검토 필요"),
                "분개": status,
                "증빙번호": str(value.get("source_id") or record_id),
            }
        )
    if kind in DEDICATED_KINDS:
        display.update(_dedicated_display(kind, value))
        status = str(display["상태"])
    record = {
        "id": record_id,
        "kind": kind,
        "date": _date_text(row),
        "title": description or counterparty or record_id,
        "counterparty": counterparty,
        "amount": str(amount),
        "status": status,
        "display": display,
        "employee_key": _employee_key(business_name, row.get("employee_id"), row.get("employee_email")),
        "raw": _public_raw(row),
    }
    if kind in DEDICATED_KINDS:
        # 금액 원천이 아닌 행에 0원 합계를 만들지 않는다. 산식은 그대로 노출한다.
        record["amount"] = None
        record["calc_note"] = value.get("calc_note")
    return record


def _employee_key(business_name: str, employee_id: Any, employee_email: Any) -> str | None:
    """직원 식별키. 기록(_record)과 근무표가 같은 규칙을 쓴다 — 이메일(소문자·공백 제거) 우선, 없으면 employee_id."""
    identity = str(employee_email or "").strip().lower() or str(employee_id or "").strip()
    if not identity:
        return None
    return hashlib.sha256((str(business_name) + ":" + identity).encode()).hexdigest()


async def _business(user: dict[str, Any], business_id: str) -> dict[str, Any]:
    businesses = await upload_svc.list_businesses(user=user)
    business = next((item for item in businesses if item["id"] == business_id), None)
    if not business:
        raise HTTPException(status_code=404, detail="현재 테넌트의 사업자를 찾을 수 없습니다")
    return business


async def _ledger_records(
    *, user: dict[str, Any], business_id: str, category: str,
    date_from: str | None, date_to: str | None,
) -> list[tuple[str, dict[str, Any]]]:
    manual = await upload_svc.list_manual_entries(
        user=user, business_id=business_id, category=category,
        date_from=date_from, date_to=date_to, limit=None,
    )
    uploaded = await upload_svc.list_ledger_rows(
        user=user, business_id=business_id, category=category, limit=None,
        date_from=date_from, date_to=date_to,
    )
    rows: list[tuple[str, dict[str, Any]]] = [("ledger", row) for row in manual]
    rows.extend(("uploaded", row) for row in uploaded)
    return rows


async def _acct_journal_records(
    *, user: dict[str, Any], business_id: str,
    date_from: str | None, date_to: str | None,
) -> list[tuple[str, dict[str, Any]]] | None:
    """Read the canonical ACCT journal when this OBYS business has a mapping."""
    try:
        scope = await acct_purchase._authorized_acct_scope(user, business_id)
    except HTTPException as exc:
        if exc.status_code == 403:
            return None
        raise
    if scope is None:
        return None
    acct_tenant_id, company_id = scope
    conditions = [f"e.company_id = {int(company_id)}"]
    if date_from:
        conditions.append(f"e.entry_date >= {acct_purchase._lit(date_from)}::date")
    if date_to:
        conditions.append(f"e.entry_date <= {acct_purchase._lit(date_to)}::date")
    rows = await acct_purchase._fetch_acct_journals(
        "WITH entry_totals AS ("
        " SELECT e.id::text AS id, e.entry_date AS transaction_date,"
        " e.description, e.period_key, e.is_closed, e.source_ref AS source_id,"
        " e.created_at, coalesce(sum(l.debit),0) AS debit_total,"
        " coalesce(sum(l.credit),0) AS credit_total,"
        " jsonb_agg(jsonb_build_object('id',l.id::text,'account_code',l.account_code,"
        " 'debit',l.debit,'credit',l.credit,'note',l.note,'partner_code',l.partner_code)"
        " ORDER BY l.line_order,l.id) AS lines"
        " FROM journal_entry e LEFT JOIN journal_line l ON l.entry_id=e.id"
        " WHERE " + " AND ".join(conditions) +
        " GROUP BY e.id,e.entry_date,e.description,e.period_key,e.is_closed,e.source_ref,e.created_at"
        ") SELECT *, count(*) OVER() AS source_total_count,"
        " sum(greatest(debit_total,credit_total)) OVER() AS source_total_amount,"
        " CASE WHEN debit_total=credit_total THEN CASE WHEN is_closed THEN '마감' ELSE '균형' END"
        " ELSE '불균형' END AS status FROM entry_totals"
        " ORDER BY transaction_date DESC,created_at DESC LIMIT 500",
        acct_tenant_id,
    )
    return [("journal", row) for row in rows]


async def _local_source_rows(route, user, business_id, date_from, date_to):
    category = ACCT_SOURCE_ROUTES[route]
    if category in {"sales", "purchase"}:
        return await _ledger_records(user=user, business_id=business_id, category=category,
                                     date_from=date_from, date_to=date_to)
    if category == "evidence":
        rows = []
        for kind in ("sales", "purchase"):
            rows.extend(await _ledger_records(user=user, business_id=business_id, category=kind,
                                             date_from=date_from, date_to=date_to))
        return rows
    if category == "card":
        rows = await upload_svc.list_card_transactions(user=user, business_id=business_id,
                                                      date_from=date_from, date_to=date_to, limit=None)
    else:
        rows = await upload_svc.list_bank_transactions(user=user, business_id=business_id,
                                                      date_from=date_from, date_to=date_to, limit=None)
    uploaded = await upload_svc.list_ledger_rows(user=user, business_id=business_id,
                         category="card" if category == "card" else "transaction", limit=None,
                         date_from=date_from, date_to=date_to)
    return [(category, row) for row in rows] + [("uploaded", row) for row in uploaded]


_LEGACY_PEOPLE_WHERE = (
    " h WHERE business_id=$1"
    " AND (to_jsonb(h)->>'deleted_at') IS NULL"
    " AND ((to_jsonb(h)->>'tenant_id') IS NULL OR to_jsonb(h)->>'tenant_id'=$2)"
    " AND ($5::text IS NULL OR lower(to_jsonb(h)->>'employee_email')=$5)"
)
_LEGACY_PAYROLL_SUPERSEDED_FILTER = (
    " AND (to_jsonb(h)->'statement_payload'->>'superseded_by' IS NULL"
    " OR to_jsonb(h)->'statement_payload'->>'superseded_by' = '')"
)
LEGACY_PEOPLE_SQL: dict[str, str] = {
    "payroll": (
        "SELECT * FROM yeoljeong_payroll_statements" + _LEGACY_PEOPLE_WHERE
        + " AND ($3::text IS NULL OR left(payroll_month,7)>=$3)"
        " AND ($4::text IS NULL OR left(payroll_month,7)<=$4)"
        + _LEGACY_PAYROLL_SUPERSEDED_FILTER
        + " ORDER BY payroll_month DESC, id DESC LIMIT $6"
    ),
    "attendance": (
        "SELECT * FROM yeoljeong_attendance_records" + _LEGACY_PEOPLE_WHERE
        + " AND ($3::text IS NULL OR work_date::text>=$3)"
        " AND ($4::text IS NULL OR work_date::text<=$4)"
        " ORDER BY work_date DESC, id DESC LIMIT $6"
    ),
}


def _is_payroll_superseded(row: Any) -> bool:
    """급여 명세가 새 버전으로 대체되었는지 여부. statement_payload.superseded_by 또는 superseded_by 존재 여부."""
    payload = None
    direct = ""
    if isinstance(row, dict):
        direct = str(row.get("superseded_by") or "").strip()
        payload = row.get("statement_payload")
    elif hasattr(row, "__getitem__"):
        try:
            direct = str(row["superseded_by"] or "").strip()
        except (KeyError, IndexError, TypeError):
            pass
        try:
            payload = row["statement_payload"]
        except (KeyError, IndexError, TypeError):
            payload = None

    if direct:
        return True
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            payload = None
    if isinstance(payload, dict):
        return bool(str(payload.get("superseded_by") or "").strip())
    return False


def _merge_people_rows(rows, legacy, route, limit=500):
    """Normalize records and order both sources before applying the response limit."""
    merged = {str(row["id"]): dict(row) for row in legacy}
    merged.update({str(row["id"]): dict(row) for row in rows})
    key = "payroll_month" if route == "payroll" else "work_date"
    return sorted(merged.values(), key=lambda row: (
        str(row.get(key) or ""), str(row.get("start_at") or ""), str(row["id"])), reverse=True)[:limit]


async def _fetch_legacy_people(sql, *, parameters):
    # Reuse the payroll service's dedicated OBYS DSN, never the journal-only acct DB.
    from app.services.yeoljeong_finance_service import _db_url

    dsn = _db_url()
    if not dsn:
        raise HTTPException(status_code=503, detail="기존 근태·급여 DB 연결이 구성되지 않았습니다")
    connection = await asyncpg.connect(dsn, timeout=5)
    try:
        async with connection.transaction(readonly=True):
            return [dict(row) for row in await connection.fetch(sql, *parameters, timeout=10)]
    finally:
        await connection.close()


def _legacy_business_id(business: dict[str, Any]) -> str | None:
    """V4.1 사업자를 승인된 기존(레거시) 사업자 id 하나에 대응시킨다. 대응이 하나가 아니면 None."""
    from app.services.yeoljeong_finance_service import CANONICAL_BUSINESSES

    def digits(value):
        return re.sub(r"\D", "", str(value or ""))
    registration = digits(business.get("registration_no"))
    # 1순위: V4.1 사업자 id 가 승인된 기존 사업자 id 와 같으면 같은 원장이다(성신여대점처럼 기존 목록의
    # 등록번호가 비어 있어도 연결된다). 기존 목록에 등록번호가 있는데 다르면 연결하지 않는다.
    matches = [item for item in CANONICAL_BUSINESSES
               if item["id"] == business.get("id")
               and (not digits(item.get("registrationNo")) or digits(item.get("registrationNo")) == registration)]
    if not matches:
        matches = [item for item in CANONICAL_BUSINESSES
                   if (registration and registration == digits(item.get("registrationNo")))
                   or (not registration and business.get("name") == item["name"])]
    if len(matches) != 1:
        return None
    return str(matches[0]["id"])


async def _legacy_people_rows(user, business_id, route, start=None, end=None, email=None, limit=500, include_history: bool = False):
    """Read legacy source only for its owning tenant and an exact canonical identity."""
    from app.core.obys_tenant import is_legacy_obys_tenant

    if not is_legacy_obys_tenant(user):
        return []
    business = await _business(user, business_id)
    legacy_id = _legacy_business_id(business)
    if not legacy_id:
        return []
    if legacy_id not in acct_purchase._acct_company_map():
        return []
    # SQL text is a fixed literal per route; every value (including dates/email) is a bind parameter.
    # The authenticated legacy owner gate above is mandatory: old rows may lack tenant_id.
    sql = LEGACY_PEOPLE_SQL[route]
    if route == "payroll":
        # payroll_month is TEXT 'YYYY-MM'; compare months so a 'YYYY-MM-01' bound keeps that month.
        start, end = (str(start)[:7] if start else None), (str(end)[:7] if end else None)
        if include_history:
            sql = sql.replace(_LEGACY_PAYROLL_SUPERSEDED_FILTER, "")
    fetched = await _fetch_legacy_people(
        sql,
        parameters=(legacy_id, str(user["tenant_id"]), str(start) if start else None,
                    str(end) if end else None, email, limit),
    )
    allowed = ((set(ATTENDANCE_COLUMNS.split(",")) | {"employee_email", "employee_id"}) if route == "attendance" else {
        "id", "employee_id", "employee_email", "employee_name", "branch", "payroll_month", "gross_pay", "base_salary", "allowance",
        "tax_withholding", "insurance_deduction", "other_deduction", "total_deductions",
        "net_pay", "status", "created_at", "updated_at", "totals",
    })
    rows = [{key: value for key, value in dict(row).items() if key in allowed}
            for row in fetched]
    if route == "payroll":
        for row in rows:
            deductions = [row.get(key) for key in
                          ("tax_withholding", "insurance_deduction", "other_deduction")]
            if all(value is not None for value in deductions):
                row["total_deductions"] = sum((Decimal(str(value)) for value in deductions), Decimal(0))
    return [{**row, "legacy_source": True} for row in rows]


async def _with_payroll_settlement_state(user: dict[str, Any], rows: list[Any]) -> list[dict[str, Any]]:
    """지급 차액의 남은 금액·정산 내역은 저장값이 아니라 계산값이다. 목록 행에 얹어 준다.

    계산에는 다른 달·이전 버전이 필요해 이 조회의 월 필터 안에서는 구할 수 없다. 실패해도 목록은 보여 주고,
    화면은 계산값이 없으면 지급액과 실수령의 차이로 표시한다."""
    from app.services.yeoljeong_finance_service import payroll_settlement_states

    try:
        states = await run_in_threadpool(payroll_settlement_states, user)
    except Exception as exc:
        logger.warning("payroll settlement state skipped: %s", exc)
        states = {}
    return [{**dict(row), **states.get(str(row["id"]), {})} for row in rows]


# ── V4.1 미연결 메뉴 ①: 경영 리포트·주문·취소·입금 예정·미수·입금 미매칭 ─────────────────
# 새 테이블을 만들지 않고 기존 원장을 읽기 전용으로 조합한다.
#   orders      ← yeoljeong_delivery_sales (배달앱 수집 주문 원문, 레거시 사업자만)
#   receivables ← yeoljeong_delivery_settlements(입금 예정) × 통장 입금, 매칭은
#                 finance_svc.match_bank_to_settlements(일자+금액) 재사용
#   unmatched   ← 통장 입금 × 배달 정산, 같은 매칭 함수
#   reports     ← 월 단위로 배달 매출·매입 원장·급여 총지급·통장 입출금을 같은 기간으로 나란히 둔다
# 원칙: 수집되지 않은 값은 0 이 아니라 None(화면 '수집 전'). 금액을 추정하지 않는다.
DERIVED_V41_ROUTES = frozenset({"reports", "orders", "receivables", "unmatched"})
DELIVERY_ROW_LIMIT = 20000
REPORT_MAX_MONTHS = 24
_DELIVERY_SQL = {
    "sales": (
        "SELECT row_id AS id,branch,payload,updated_at FROM yeoljeong_delivery_sales"
        " WHERE business_id=$1 AND deleted_at IS NULL"
        " AND ($2::text IS NULL OR payload->>'occurred_on' >= $2)"
        " AND ($3::text IS NULL OR payload->>'occurred_on' <= $3)"
        " ORDER BY payload->>'occurred_on' DESC NULLS LAST,row_id LIMIT $4"
    ),
    "settlements": (
        "SELECT row_id AS id,branch,payload,updated_at FROM yeoljeong_delivery_settlements"
        " WHERE business_id=$1 AND deleted_at IS NULL"
        " AND ($2::text IS NULL OR payload->>'occurred_on' >= $2)"
        " AND ($3::text IS NULL OR payload->>'occurred_on' <= $3)"
        " ORDER BY payload->>'occurred_on' DESC NULLS LAST,row_id LIMIT $4"
    ),
}
_CANCEL_WORDS = re.compile(r"취소|환불|cancel|refund", re.IGNORECASE)
NOT_COLLECTED = "수집 전"


def _nullable_amount(value: Any) -> Decimal | None:
    """원천 금액을 그대로 옮긴다. 비어 있거나 숫자가 아니면 None — 0 으로 바꾸지 않는다."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        amount = Decimal(str(value).replace(",", "").strip())
    except (ArithmeticError, ValueError):
        return None
    return amount if amount.is_finite() else None


def _money_text(value: Decimal | None) -> str:
    return NOT_COLLECTED if value is None else f"{value:,.0f}원"


def _strict_sum(values: list[Decimal | None]) -> Decimal | None:
    """자료가 없거나 하나라도 금액이 비어 있으면 None. 일부만 더한 값을 합계로 내지 않는다."""
    if not values or any(value is None for value in values):
        return None
    return sum(values, Decimal("0"))


def _kst_today() -> date:
    return datetime.now(ZoneInfo("Asia/Seoul")).date()


def _period_bounds(date_from: str | None, date_to: str | None) -> tuple[date | None, date | None]:
    _filter_source_dates([], date_from, date_to)  # 형식·순서 검증(422)
    return (date.fromisoformat(date_from) if date_from else None,
            date.fromisoformat(date_to) if date_to else None)


def _in_period(day: str, start: date | None, end: date | None) -> bool:
    if not day:
        return start is None and end is None
    try:
        value = date.fromisoformat(day[:10])
    except ValueError:
        return False
    return (start is None or value >= start) and (end is None or value <= end)


async def _delivery_rows(user: dict[str, Any], business: dict[str, Any], kind: str,
                         date_from: str | None, date_to: str | None) -> list[dict[str, Any]] | None:
    """배달 원장 행(payload 펼침). 레거시 소유 테넌트·사업자 대응이 아니면 None(=미연동)."""
    from app.core.obys_tenant import is_legacy_obys_tenant

    if not is_legacy_obys_tenant(user):
        return None
    legacy_id = _legacy_business_id(business)
    if not legacy_id:
        return None
    connection = await upload_svc._connect()
    try:
        async with connection.transaction(readonly=True):
            fetched = await connection.fetch(_DELIVERY_SQL[kind], legacy_id, date_from or None,
                                             date_to or None, DELIVERY_ROW_LIMIT + 1)
    finally:
        await connection.close()
    if len(fetched) > DELIVERY_ROW_LIMIT:
        raise HTTPException(status_code=413, detail=f"배달 원장이 {DELIVERY_ROW_LIMIT:,}건을 넘습니다. 조회 기간을 줄여 주세요")
    rows: list[dict[str, Any]] = []
    for row in fetched:
        payload = row["payload"]
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {}
        payload = payload if isinstance(payload, dict) else {}
        # 식별 가능한 원문은 금액이 없거나 0인 취소 행도 보존한다.
        # 금액 기반 수집 필터만 사용하면 null 자료가 조회 단계에서 사라진다.
        identity_keys = ("order_id", "order_no", "source_id") if kind == "sales" else (
            "settlement_id", "order_id", "order_no", "source_id")
        identified = any(str(payload.get(key) or "").strip() for key in identity_keys)
        if not identified and not finance_svc._delivery_record_is_meaningful(kind, payload):
            continue
        rows.append({**payload, "id": str(row["id"]), "branch": str(row["branch"] or payload.get("branch") or "")})
    return rows


def _order_row(row: dict[str, Any]) -> dict[str, Any]:
    raw_status = str(row.get("order_status") or "").strip()
    if raw_status == "dashboard_summary":
        state = "일 집계(주문 단위 아님)"
    elif _CANCEL_WORDS.search(raw_status):
        state = "취소"
    elif raw_status:
        state = "주문"
    else:
        state = "상태 미수집"
    return {
        "id": row["id"],
        "occurred_on": str(row.get("occurred_on") or "")[:10],
        "order_no": str(row.get("order_id") or row.get("order_no") or ""),
        "channel": str(row.get("platform") or row.get("service") or ""),
        "branch": row.get("branch") or "",
        "order_status": raw_status or None,
        "gross_amount": _nullable_amount(row.get("gross_amount")),
        "discount_amount": _nullable_amount(row.get("discount_amount")),
        "delivery_fee": _nullable_amount(row.get("delivery_fee")),
        "order_count": _nullable_amount(row.get("order_count")),
        "status": state,
    }


def _settlement_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "occurred_on": str(row.get("occurred_on") or "")[:10],
        "settlement_no": str(row.get("settlement_id") or row.get("source_id") or ""),
        "channel": str(row.get("platform") or row.get("service") or ""),
        "branch": row.get("branch") or "",
        "sales_amount": _nullable_amount(row.get("sales_amount")),
        "fee_amount": _nullable_amount(row.get("fee_amount")),
        "settlement_amount": _nullable_amount(row.get("settlement_amount")),
        "settlement_status": str(row.get("settlement_status") or "").strip() or None,
    }


def _uploaded_bank_direction(row: dict[str, Any]) -> str | None:
    """업로드 통장 행은 입금액·출금액 열로 부호가 정해진 경우만 방향을 안다. 단일 금액 열은 모른다(None)."""
    payload = row.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = None
    if not isinstance(payload, dict) or payload.get("amount") not in (None, "") or payload.get("금액") not in (None, ""):
        return None
    amount = _nullable_amount(row.get("amount"))
    if amount is None or amount == 0:
        return None
    return "in" if amount > 0 else "out"


async def _bank_flows(user: dict[str, Any], business_id: str, date_from: str | None,
                      date_to: str | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    manual = await upload_svc.list_bank_transactions(
        user=user, business_id=business_id, date_from=date_from, date_to=date_to, limit=None,
    )
    uploaded = await upload_svc.list_ledger_rows(
        user=user, business_id=business_id, category="transaction", limit=None,
        date_from=date_from, date_to=date_to,
    )
    flows: dict[str, list[dict[str, Any]]] = {"in": [], "out": []}
    for row in manual:
        direction = str(row.get("direction") or "")
        if direction not in flows:
            continue
        amount = _nullable_amount(row.get("amount"))
        flows[direction].append({
            "id": str(row.get("id") or ""), "occurred_on": _date_text(row),
            "amount": None if amount is None else abs(amount),
            "counterparty": str(row.get("counterparty") or ""), "memo": str(row.get("memo") or ""),
            "account_label": str(row.get("account_label") or ""), "category": row.get("category"),
            "source": "manual",
        })
    for row in uploaded:
        direction = _uploaded_bank_direction(row)
        if direction is None:
            continue
        flows[direction].append({
            "id": str(row.get("id") or ""), "occurred_on": _date_text(row),
            "amount": abs(_nullable_amount(row.get("amount")) or Decimal("0")),
            "counterparty": str(row.get("counterparty") or ""), "memo": str(row.get("description") or ""),
            "account_label": "업로드 통장", "category": None, "source": "upload",
        })
    return flows["in"], flows["out"]


def _match_deposits(deposits: list[dict[str, Any]], settlements: list[dict[str, Any]]) -> dict[str, str]:
    """입금 id → 정산 id. 일자+금액 일치(finance_svc.match_bank_to_settlements). 금액·일자 없는 행은 대상이 아니다."""
    def whole(value: Decimal | None) -> bool:
        # 원 단위 정수 금액만 비교한다. int() 절사로 소수 금액이 다른 금액과 맞는 일을 막는다.
        return value is not None and value == value.to_integral_value()
    bank = [{"id": item["id"], "occurred_at": item["occurred_on"], "amount": int(item["amount"])}
            for item in sorted(deposits, key=lambda item: (item["occurred_on"], item["id"]))
            if whole(item["amount"]) and item["occurred_on"]]
    expected = [{"id": item["id"], "occurred_on": item["occurred_on"], "settlement_amount": int(item["settlement_amount"])}
                for item in sorted(settlements, key=lambda item: (item["occurred_on"], item["id"]))
                if whole(item["settlement_amount"]) and item["occurred_on"]]
    if not bank or not expected:
        return {}
    result = finance_svc.match_bank_to_settlements(bank, expected)
    return {item["bank_transaction_id"]: item["settlement_id"] for item in result["matched"]}


def _receivable_status(row: dict[str, Any], matched: bool, deposits_collected: bool, today: date) -> tuple[str, int | None]:
    if row["settlement_amount"] is None:
        return "금액 수집 전", None
    if matched:
        return "입금 확인", None
    if not deposits_collected:
        return "입금 자료 수집 전", None
    try:
        due = date.fromisoformat(row["occurred_on"])
    except ValueError:
        return "예정일 확인 필요", None
    if due > today:
        return "입금 예정", None
    if due == today:
        return "입금 예정(오늘)", None
    return "미입금 · 확인 필요", (today - due).days


def _report_periods(start: date, end: date) -> list[tuple[date, date, bool]]:
    """[start,end] 를 달력 월로 자른다. (구간 시작, 구간 끝, 그 달 전체인지)."""
    periods: list[tuple[date, date, bool]] = []
    cursor = start.replace(day=1)
    while cursor <= end:
        following = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
        month_end = following - timedelta(days=1)
        lo, hi = max(cursor, start), min(month_end, end)
        periods.append((lo, hi, lo == cursor and hi == month_end))
        cursor = following
    return periods


def _report_range(date_from: str | None, date_to: str | None) -> tuple[date, date]:
    start, end = _period_bounds(date_from, date_to)
    end = end or _kst_today()
    if start is None:
        month = end.replace(day=1)
        for _ in range(5):
            month = (month - timedelta(days=1)).replace(day=1)
        start = month
    if start > end:
        raise HTTPException(status_code=422, detail="시작일은 종료일보다 늦을 수 없습니다")
    if len(_report_periods(start, end)) > REPORT_MAX_MONTHS:
        raise HTTPException(status_code=422, detail=f"경영 리포트는 최대 {REPORT_MAX_MONTHS}개월까지 조회합니다")
    return start, end


async def _report_rows(user: dict[str, Any], business: dict[str, Any], business_id: str,
                       date_from: str | None, date_to: str | None) -> tuple[list[dict[str, Any]], str]:
    start, end = _report_range(date_from, date_to)
    lo, hi = start.isoformat(), end.isoformat()
    deliveries = await _delivery_rows(user, business, "sales", lo, hi)
    purchases = await _ledger_records(user=user, business_id=business_id, category="purchase",
                                      date_from=lo, date_to=hi)
    deposits, withdrawals = await _bank_flows(user, business_id, lo, hi)
    role = upload_svc.tenant_session_for_user(user)["permissions"]["role"]
    payroll: list[dict[str, Any]] | None = None
    if role in _MANAGER_ROLES:
        payroll_rows, _ = await _source_rows(route="payroll", user=user, business_id=business_id,
                                             date_from=lo, date_to=hi)
        payroll = [row for _, row in payroll_rows]
    orders = None if deliveries is None else [_order_row(row) for row in deliveries]
    # 주문이 존재하는 날에는 취소 여부와 무관하게 일 집계를 제외한다.
    order_days = {row["occurred_on"] for row in orders or []
                  if row["order_status"] != "dashboard_summary"}
    reports: list[dict[str, Any]] = []
    for seg_start, seg_end, full_month in reversed(_report_periods(start, end)):
        def within(day: str) -> bool:
            return _in_period(day, seg_start, seg_end)
        missing: list[str] = []
        sales = None
        if orders is not None:
            sales = _strict_sum([row["gross_amount"] for row in orders
                                 if within(row["occurred_on"]) and row["status"] != "취소"
                                 and (row["order_status"] != "dashboard_summary"
                                      or row["occurred_on"] not in order_days)])
        purchase = _strict_sum([_nullable_amount(row.get("total_amount") if kind == "ledger" else row.get("amount"))
                                for kind, row in purchases if within(_date_text(row))])
        labor = None
        labor_note = ""
        if payroll is None:
            labor_note = "관리자 전용"
        elif not full_month:
            labor_note = "급여는 월 단위 — 일부 기간은 비교하지 않음"
        else:
            month = seg_start.isoformat()[:7]
            labor = _strict_sum([_nullable_amount(row.get("gross_pay")) for row in payroll
                                 if str(row.get("payroll_month") or "")[:7] == month])
        bank_in = _strict_sum([row["amount"] for row in deposits if within(row["occurred_on"])])
        bank_out = _strict_sum([row["amount"] for row in withdrawals if within(row["occurred_on"])])
        for label, value in (("배달앱 매출", sales), ("매입", purchase), ("인건비", labor),
                             ("통장 입금", bank_in), ("통장 출금", bank_out)):
            if value is None:
                missing.append(label)
        reports.append({
            "id": seg_start.isoformat()[:7],
            "period_start": seg_start.isoformat(),
            "period_end": seg_end.isoformat(),
            "full_month": full_month,
            "delivery_sales_amount": sales,
            "purchase_amount": purchase,
            "payroll_gross_amount": labor,
            "payroll_note": labor_note or None,
            "bank_in_amount": bank_in,
            "bank_out_amount": bank_out,
            "missing": missing,
            "status": "일부 수집 전" if missing else "집계 완료",
        })
    source = "obys_report:delivery_sales+obys_ledger+payroll+bank"
    if deliveries is None:
        source += ":배달앱_미연동"
    return reports, source


async def _derived_rows(*, route: str, user: dict[str, Any], business_id: str,
                        date_from: str | None, date_to: str | None) -> tuple[list[tuple[str, dict[str, Any]]], str]:
    business = await _business(user, business_id)
    if route == "reports":
        reports, source = await _report_rows(user, business, business_id, date_from, date_to)
        return [("report", row) for row in reports], source
    start, end = _period_bounds(date_from, date_to)
    if route == "orders":
        deliveries = await _delivery_rows(user, business, "sales", date_from, date_to)
        if deliveries is None:
            return [], "not_configured"
        orders = [_order_row(row) for row in deliveries]
        return [("order", row) for row in orders if _in_period(row["occurred_on"], start, end)], "yeoljeong_delivery_sales"
    settlements_raw = await _delivery_rows(user, business, "settlements", date_from, date_to)
    settlements = None if settlements_raw is None else [
        row for row in map(_settlement_row, settlements_raw) if _in_period(row["occurred_on"], start, end)]
    if route == "receivables" and settlements is None:
        return [], "not_configured"
    deposits, _ = await _bank_flows(user, business_id, date_from, date_to)
    matches = _match_deposits(deposits, settlements or [])
    if route == "receivables":
        settlements = settlements or []
        deposits_by_settlement = {sid: bank for bank, sid in matches.items()}
        settled = set(deposits_by_settlement)
        today = _kst_today()
        rows = []
        for row in settlements:
            status, overdue = _receivable_status(row, row["id"] in settled, bool(deposits), today)
            matched_deposit = deposits_by_settlement.get(row["id"])
            rows.append(("receivable", {**row, "status": status, "overdue_days": overdue,
                                        "matched_bank_transaction_id": matched_deposit}))
        return rows, "yeoljeong_delivery_settlements+obys_bank_transactions"
    rows = []
    for deposit in deposits:
        if deposit["id"] in matches:
            status = "정산 매칭"
        elif deposit.get("category"):
            status = "분류됨 · 정산 미매칭"
        elif not settlements:
            status = "미매칭 · 정산 자료 없음"
        else:
            status = "미매칭"
        rows.append(("deposit", {**deposit, "status": status,
                                 "matched_settlement_id": matches.get(deposit["id"])}))
    rows.sort(key=lambda item: (item[1]["occurred_on"], item[1]["id"]), reverse=True)
    source = "obys_bank_transactions+yeoljeong_delivery_settlements"
    if settlements is None:
        source = "obys_bank_transactions:정산_미연동"
    return rows, source


def _derived_record(kind: str, row: dict[str, Any], business_name: str) -> dict[str, Any]:
    """DERIVED_V41_ROUTES 전용 표시. 금액이 None 이면 amount 도 None, 화면 값은 '수집 전'."""
    status = str(row.get("status") or "")
    if kind == "report":
        amount = row.get("delivery_sales_amount")
        period = f"{row['period_start']} ~ {row['period_end']}"
        display = {
            "보고기간": period, "사업자": business_name,
            "배달앱 매출": _money_text(row.get("delivery_sales_amount")),
            "매입": _money_text(row.get("purchase_amount")),
            "인건비": (_money_text(row.get("payroll_gross_amount")) if row.get("payroll_gross_amount") is not None
                    else f"{NOT_COLLECTED}" + (f" ({row['payroll_note']})" if row.get("payroll_note") else "")),
            "통장 입금": _money_text(row.get("bank_in_amount")),
            "통장 출금": _money_text(row.get("bank_out_amount")),
            "수집 전 항목": ", ".join(row.get("missing") or []) or "없음",
            "상태": status,
        }
        date_text, title, counterparty = row["period_end"], f"{row['id']} 경영 리포트", ""
    elif kind == "order":
        amount = row.get("gross_amount")
        display = {
            "주문번호": row.get("order_no") or "주문번호 미수집", "사업자": business_name,
            "일자": row.get("occurred_on") or "일자 미수집", "매출처·채널": row.get("channel") or "채널 미수집",
            "지점": row.get("branch") or "", "주문·취소": row.get("order_status") or "상태 미수집",
            "금액": _money_text(amount), "상태": status,
        }
        date_text, title, counterparty = row.get("occurred_on") or "", row.get("order_no") or "", row.get("channel") or ""
    elif kind == "receivable":
        amount = row.get("settlement_amount")
        display = {
            "예정번호": row.get("settlement_no") or row["id"], "사업자": business_name,
            "계좌": NOT_COLLECTED, "입금처": row.get("channel") or "정산처 미수집",
            "예정일": row.get("occurred_on") or "예정일 미수집", "금액": _money_text(amount),
            "연체일수": f"{row['overdue_days']}일" if row.get("overdue_days") is not None else "-",
            "정산상태(원천)": row.get("settlement_status") or "미수집",
            "지점": row.get("branch") or "", "상태": status,
        }
        date_text, title, counterparty = row.get("occurred_on") or "", row.get("settlement_no") or "", row.get("channel") or ""
    else:
        amount = row.get("amount")
        display = {
            "거래번호": row["id"], "사업자": business_name,
            "계좌": row.get("account_label") or "계좌 미등록", "입금처": row.get("counterparty") or "입금처 미기재",
            "매칭·미매칭": status, "금액": _money_text(amount), "일자": row.get("occurred_on") or "",
            "적요": row.get("memo") or "", "상태": status,
        }
        date_text, title, counterparty = row.get("occurred_on") or "", row.get("memo") or row.get("counterparty") or "", row.get("counterparty") or ""
    return {
        "id": str(row["id"]),
        "kind": kind,
        "date": date_text,
        "title": title or str(row["id"]),
        "counterparty": counterparty,
        "amount": None if amount is None else str(amount),
        "status": status,
        "display": display,
        "employee_key": None,
        "raw": _public_raw(row),
    }


def _derived_metrics(route: str, source_rows: list[tuple[str, dict[str, Any]]], source: str) -> list[dict[str, str]]:
    rows = [row for _, row in source_rows]
    if source == "not_configured":
        return [{"label": "데이터 원천", "value": "원천 미연동"}]
    if route == "reports":
        partial = sum(1 for row in rows if row["missing"])
        return [{"label": "보고 기간", "value": f"{len(rows):,}개월"},
                {"label": "일부 수집 전", "value": f"{partial:,}개월"},
                {"label": "데이터 원천", "value": source}]
    if route == "orders":
        cancelled = sum(1 for row in rows if row["status"] == "취소")
        no_amount = sum(1 for row in rows if row["gross_amount"] is None)
        return [{"label": "주문 건수", "value": f"{len(rows):,}건"},
                {"label": "취소", "value": f"{cancelled:,}건"},
                {"label": "금액 수집 전", "value": f"{no_amount:,}건"},
                {"label": "데이터 원천", "value": source}]
    if route == "receivables":
        overdue = [row for row in rows if row["status"] == "미입금 · 확인 필요"]
        pending = sum(1 for row in rows if row["status"].startswith("입금 예정"))
        return [{"label": "예정 건수", "value": f"{len(rows):,}건"},
                {"label": "미입금 · 확인 필요", "value": f"{len(overdue):,}건"},
                {"label": "미입금 금액", "value": _money_text(_strict_sum([row["settlement_amount"] for row in overdue]))
                 if overdue else ("0원" if rows and all(
                     row["status"] in {"입금 확인", "입금 예정", "입금 예정(오늘)"} for row in rows
                 ) else NOT_COLLECTED)},
                {"label": "입금 예정", "value": f"{pending:,}건"},
                {"label": "데이터 원천", "value": source}]
    unmatched = [row for row in rows if row["status"].startswith("미매칭")]
    return [{"label": "입금 건수", "value": f"{len(rows):,}건"},
            {"label": "미매칭", "value": f"{len(unmatched):,}건"},
            {"label": "미매칭 금액", "value": _money_text(_strict_sum([row["amount"] for row in unmatched]))
             if unmatched else ("0원" if rows else NOT_COLLECTED)},
            {"label": "데이터 원천", "value": source}]


# ---------------------------------------------------------------------------
# V4.1 미연결 메뉴 ② — 매입처·지점·원가·마진·메뉴 원가·세무 연동 (OBYS-V41-UNWIRED-MENUS-MASTER)
#
# 원칙: 원천에 없는 값은 만들지 않는다. 계산할 수 없는 값은 None 으로 두고 화면에는
# COLLECTION_PENDING("수집 전")으로 보인다. 원가·마진은 산식과 근거 필드를 calc_note 로 남긴다.
# 매입처(suppliers)는 기존 ACCT_SOURCE_ROUTES(매입 원장 + ACCT 원천) 경로를 그대로 쓴다.
# ---------------------------------------------------------------------------
COLLECTION_PENDING = "수집 전"
DEDICATED_ROUTE_SOURCES = {
    "branches": "yeoljeong_branches",
    "margins": "obys_ledger+yeoljeong_payroll_statements",
    "menu-costs": "yeoljeong_inventory_items",
    "tax-connect": "yeoljeong_settings.integrations",
}

BRANCH_RECORDS_SQL = (
    "SELECT id,name,status,address,sort_order,latitude,longitude,geofence_radius_m,updated_at "
    "FROM yeoljeong_branches WHERE business_id=$1 AND deleted_at IS NULL ORDER BY sort_order,id LIMIT 500"
)
_BRANCH_STATUS_LABELS = {"active": "영업", "inactive": "휴업", "closed": "폐업"}


async def _branch_rows(business_id: str) -> list[tuple[str, dict[str, Any]]]:
    connection = await upload_svc._connect()
    try:
        rows = [dict(row) for row in await connection.fetch(BRANCH_RECORDS_SQL, business_id)]
    finally:
        await connection.close()
    result = []
    for row in rows:
        # 좌표 원값은 내보내지 않는다(출퇴근 위치 정책). 등록 여부만 남긴다.
        latitude, longitude = row.pop("latitude", None), row.pop("longitude", None)
        row["has_geofence"] = latitude is not None and longitude is not None
        row["business_hours"] = None  # 영업시간 원천 컬럼이 없다 — 수집 전
        result.append(("branch", row))
    return result


MARGIN_PAYROLL_SQL = (
    "SELECT left(payroll_month,7) AS month, count(*) AS payroll_count, sum(gross_pay) AS labor_amount "
    "FROM yeoljeong_payroll_statements WHERE business_id=$1 AND deleted_at IS NULL "
    "AND (statement_payload->>'superseded_by' IS NULL OR statement_payload->>'superseded_by' = '') "
    "AND ($2::text IS NULL OR left(payroll_month,7)>=$2) AND ($3::text IS NULL OR left(payroll_month,7)<=$3) "
    "GROUP BY left(payroll_month,7)"
)
MARGIN_FORMULA = (
    "매출총이익 = 매출 − 변동원가(매입), 인건비 차감 마진 = 매출총이익 − 인건비(급여 총지급액), "
    "마진율 = 마진 ÷ 매출 × 100"
)


def _month_partially_covered(month: str, date_from: str | None, date_to: str | None) -> tuple[str, str] | None:
    """조회 기간이 그 달 전체를 덮지 않으면 (그 달 안의 실제 시작일, 종료일)을 돌려준다.

    급여는 월 단위 원천이라 일 단위로 나눌 수 없다. 일부만 조회된 달에 월 급여 전체를
    차감하면 서로 다른 기간을 비교하게 되므로, 호출자는 그 달 인건비를 수집 전으로 둔다.
    """
    year, mon = int(month[:4]), int(month[5:7])
    first = date(year, mon, 1)
    last = (date(year + mon // 12, mon % 12 + 1, 1)) - timedelta(days=1)
    start = str(date_from)[:10] if date_from else None
    end = str(date_to)[:10] if date_to else None
    lower = max(first.isoformat(), start) if start else first.isoformat()
    upper = min(last.isoformat(), end) if end else last.isoformat()
    if lower == first.isoformat() and upper == last.isoformat():
        return None
    return lower, upper


def _rate(numerator: Decimal | None, denominator: Decimal | None) -> str | None:
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return str((numerator / denominator * 100).quantize(Decimal("0.1")))


async def _acct_presence(user, business_id, category, date_from, date_to) -> tuple[int | None, str]:
    """ACCT 원천 전표 건수(조회조건 전체). 매핑 없음=0, 확인 실패=None."""
    try:
        rows, _ = await acct_source_ledger.source_transactions(
            user, business_id, category, date_from=date_from, date_to=date_to, limit=1,
        )
    except HTTPException as exc:
        if exc.status_code == 403:
            return 0, ""
        return None, str(exc.detail)
    except Exception as exc:  # noqa: BLE001 — 원격 장애를 0건으로 감추지 않는다
        logger.warning("margin acct presence check failed: %s", exc)
        return None, type(exc).__name__
    if not rows:
        return 0, ""
    return int(rows[0].get("source_total_count") or len(rows)), ""


def build_margin_rows(
    sales: list[tuple[str, dict[str, Any]]],
    purchases: list[tuple[str, dict[str, Any]]],
    payroll: list[dict[str, Any]],
    *,
    acct_sales: int | None = 0,
    acct_purchases: int | None = 0,
    date_from: str | None = None,
    date_to: str | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """월별 원가·마진. 원천이 없는 항목은 None(수집 전)이며 추정하지 않는다.

    매출·매입은 조회 기간(일 단위)으로 걸러진 원장이고 급여는 월 단위 원천이다.
    조회 기간이 어떤 달의 일부만 덮으면 그 달 급여를 차감하지 않고 인건비를 수집 전으로 둔다
    (일할 계산도 추정이므로 하지 않는다).
    """
    months: dict[str, dict[str, Any]] = {}

    def bucket(month: str) -> dict[str, Any]:
        return months.setdefault(month, {
            "sales_amount": None, "sales_count": 0,
            "purchase_amount": None, "purchase_count": 0,
            "labor_amount": None, "payroll_count": 0,
        })

    undated = {"sales": 0, "purchase": 0}
    for label, rows in (("sales", sales), ("purchase", purchases)):
        for _kind, row in rows:
            if "제외" in str(row.get("status") or ""):
                continue
            month = _date_text(row)[:7] if row.get("occurred_on") or row.get("occurred_at") else ""
            if not re.fullmatch(r"\d{4}-\d{2}", month):
                undated[label] += 1
                continue
            item = bucket(month)
            item[f"{label}_amount"] = (item[f"{label}_amount"] or Decimal("0")) + _amount(row)
            item[f"{label}_count"] += 1
    for row in payroll:
        month = str(row.get("month") or "")[:7]
        if not re.fullmatch(r"\d{4}-\d{2}", month) or row.get("labor_amount") is None:
            continue
        item = bucket(month)
        item["labor_amount"] = Decimal(str(row["labor_amount"]))
        item["payroll_count"] = int(row.get("payroll_count") or 0)

    result = []
    for month in sorted(months, reverse=True):
        item = months[month]
        notes = [MARGIN_FORMULA]
        blocked = []
        if acct_sales is None or acct_sales:
            notes.append("ACCT 매출 원천 " + ("확인 실패" if acct_sales is None else f"{acct_sales:,}건") + " — 월별 산식 미반영이라 매출은 수집 전으로 둡니다")
            blocked.append("sales")
        if acct_purchases is None or acct_purchases:
            notes.append("ACCT 매입 원천 " + ("확인 실패" if acct_purchases is None else f"{acct_purchases:,}건") + " — 월별 산식 미반영이라 변동원가는 수집 전으로 둡니다")
            blocked.append("purchase")
        sales_amount = None if "sales" in blocked else item["sales_amount"]
        purchase_amount = None if "purchase" in blocked else item["purchase_amount"]
        labor_amount = item["labor_amount"]
        partial = _month_partially_covered(month, date_from, date_to)
        if partial and labor_amount is not None:
            notes.append(
                f"조회 기간이 {partial[0]}~{partial[1]} 로 이 달 일부라 월 급여 {item['payroll_count']}건"
                "(월 단위 원천)을 차감하지 않습니다 — 인건비 수집 전"
            )
            labor_amount = None
        gross = sales_amount - purchase_amount if sales_amount is not None and purchase_amount is not None else None
        operating = gross - labor_amount if gross is not None and labor_amount is not None else None
        missing = [name for name, value in (("매출", sales_amount), ("변동원가(매입)", purchase_amount), ("인건비", labor_amount)) if value is None]
        notes.append(
            f"근거: 매출 {item['sales_count']}건(obys 매출 원장 total_amount/amount), "
            f"매입 {item['purchase_count']}건(obys 매입 원장), 급여 {item['payroll_count']}건(gross_pay)"
        )
        notes.append("채널 수수료·포장비: 수집 전(정산 수수료 미반영)")
        if missing:
            notes.append("수집 전 항목: " + ", ".join(missing))
        if undated["sales"] or undated["purchase"]:
            notes.append(f"일자 없는 원장 매출 {undated['sales']}건·매입 {undated['purchase']}건은 월 배분에서 제외")
        status = "확인 필요" if blocked else "계산 완료" if operating is not None else "일부 수집 전" if gross is not None else COLLECTION_PENDING
        result.append(("margin", {
            "id": f"{month}:{date_from or ''}..{date_to or ''}" if date_from or date_to else month,
            "period": month,
            "period_from": partial[0] if partial else None,
            "period_to": partial[1] if partial else None,
            "status": status,
            "sales_amount": sales_amount,
            "purchase_amount": purchase_amount,
            "labor_amount": labor_amount,
            "payroll_month_amount": item["labor_amount"],
            "gross_margin": gross,
            "gross_margin_rate": _rate(gross, sales_amount),
            "operating_margin": operating,
            "operating_margin_rate": _rate(operating, sales_amount),
            "sales_count": item["sales_count"],
            "purchase_count": item["purchase_count"],
            "payroll_count": item["payroll_count"],
            "obys_ledger_sales_amount": item["sales_amount"],
            "obys_ledger_purchase_amount": item["purchase_amount"],
            "missing": missing,
            "calc_note": " · ".join(notes),
        }))
    return result


async def _margin_rows(user, business_id, date_from, date_to) -> list[tuple[str, dict[str, Any]]]:
    _filter_source_dates([], date_from, date_to)
    sales = await _ledger_records(user=user, business_id=business_id, category="sales",
                                  date_from=date_from, date_to=date_to)
    purchases = await _ledger_records(user=user, business_id=business_id, category="purchase",
                                      date_from=date_from, date_to=date_to)
    connection = await upload_svc._connect()
    try:
        payroll = [dict(row) for row in await connection.fetch(
            MARGIN_PAYROLL_SQL, business_id,
            str(date_from)[:7] if date_from else None, str(date_to)[:7] if date_to else None,
        )]
    finally:
        await connection.close()
    acct_sales, _ = await _acct_presence(user, business_id, "sales", date_from, date_to)
    acct_purchases, _ = await _acct_presence(user, business_id, "purchase", date_from, date_to)
    return build_margin_rows(sales, purchases, payroll, acct_sales=acct_sales, acct_purchases=acct_purchases,
                             date_from=date_from, date_to=date_to)


MENU_COST_SQL = (
    "SELECT id,branch_id,name,category,unit,current_stock,unit_cost,supplier,updated_at "
    "FROM yeoljeong_inventory_items WHERE business_id=$1 ORDER BY name LIMIT 500"
)
MENU_COST_NOTE = (
    "메뉴 원가 = Σ(레시피 수량 × 재료 단가) + 포장비 + 채널 수수료. "
    "메뉴·레시피 마스터가 없어 메뉴별 원가·판매가·마진율은 수집 전입니다. "
    "이 행은 재료 단가 원천(yeoljeong_inventory_items.unit_cost)입니다."
)


async def _menu_cost_rows(business_id: str) -> list[tuple[str, dict[str, Any]]]:
    connection = await upload_svc._connect()
    try:
        rows = [dict(row) for row in await connection.fetch(MENU_COST_SQL, business_id)]
    finally:
        await connection.close()
    result = []
    for row in rows:
        row.update({
            "menu_name": None, "recipe_qty": None, "menu_cost": None,
            "packaging_cost": None, "sale_price": None, "margin_rate": None,
            "status": "레시피 미등록" if row.get("unit_cost") is not None else "단가 수집 전",
            "calc_note": MENU_COST_NOTE,
        })
        result.append(("menu-cost", row))
    return result


TAX_CONNECT_SERVICES = {
    "hometax": "전자세금계산서·현금영수증·카드 매입",
    "tax_invoice_upload": "계산서·증빙 파일",
    "accountant_tax_agent": "세무대리인 회계자료",
}
_TAX_CONNECT_FIELDS = (
    "id", "service", "label", "branch", "status", "lastSyncAt", "lastSyncStatus",
    "portalStatus", "portalMessage", "category", "updatedAt",
)
_TAX_SYNC_SUCCESS = frozenset({"success", "completed", "no_records", "ready"})
_TAX_ATTENTION = frozenset({
    "blocked", "credential_required", "connector_not_configured", "credentials_missing",
    "portal_action_required", "upload_required", "error", "failed", "needs_auth",
})


def _tax_connect_status(item: dict[str, Any]) -> str:
    """status·lastSyncStatus·portalStatus 를 모두 본다. 하나라도 실패·인증 필요면 '확인 필요'.

    설정 상태(status='vault-ready')가 좋아도 마지막 수집이 실패했거나 포털이 인증을 요구하면
    정상이 아니다. '정상'은 값이 있는 모든 상태가 성공 계열일 때만 준다.
    """
    states = [str(item.get(key) or "").strip().lower() for key in ("status", "lastSyncStatus", "portalStatus")]
    states = [state for state in states if state]
    if not states:
        return COLLECTION_PENDING
    if any(state in _TAX_ATTENTION for state in states):
        return "확인 필요"
    unknown = [state for state in states if state not in _TAX_SYNC_SUCCESS and state != "vault-ready"]
    return unknown[0] if unknown else "정상"


def build_tax_connect_rows(settings_data: Any, business_id: str) -> list[tuple[str, dict[str, Any]]]:
    """세무 연동 상태. 인증정보(아이디·비밀번호 등)는 화이트리스트 밖이라 나가지 않는다."""
    data = finance_svc._jsonb_object(settings_data)
    items = data.get("integrations") if isinstance(data.get("integrations"), list) else []
    result = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        service = str(item.get("service") or "").strip()
        owner = str(item.get("businessId") or item.get("business_id") or "").strip()
        if service not in TAX_CONNECT_SERVICES or owner != business_id:
            continue
        row = {key: item.get(key) for key in _TAX_CONNECT_FIELDS}
        row["id"] = str(item.get("id") or f"{service}-{index + 1}")
        row["label"] = str(item.get("label") or finance_svc.CONNECTOR_LABELS.get(service) or service)
        row["evidence_scope"] = str(item.get("category") or "").strip() or None
        row["default_scope"] = TAX_CONNECT_SERVICES[service]
        last_status = str(item.get("lastSyncStatus") or item.get("portalStatus") or "").lower()
        row["last_success_at"] = item.get("lastSyncAt") if last_status in _TAX_SYNC_SUCCESS and item.get("lastSyncAt") else None
        row["status"] = _tax_connect_status(item)
        result.append(("tax-connect", row))
    return result


async def _tax_connect_rows(business_id: str) -> list[tuple[str, dict[str, Any]]]:
    connection = await upload_svc._connect()
    try:
        data = await connection.fetchval("SELECT data FROM yeoljeong_settings WHERE scope = 'ui'")
    finally:
        await connection.close()
    return build_tax_connect_rows(data, business_id)


def _dedicated_metrics(route: str, rows: list[dict[str, Any]], source: str) -> list[dict[str, str]]:
    """전용 화면 요약. 건수만 세고 금액 합계를 새로 만들지 않는다."""
    count = len(rows)
    if route == "branches":
        pairs = [("지점 수", count), ("출퇴근 위치 미등록", sum(1 for r in rows if not r.get("has_geofence")))]
    elif route == "margins":
        pairs = [("분석 월 수", count), ("마진 계산 완료", sum(1 for r in rows if r.get("status") == "계산 완료")),
                 ("수집 전·확인 필요", sum(1 for r in rows if r.get("status") != "계산 완료"))]
    elif route == "menu-costs":
        pairs = [("재료 단가 원천", count), ("단가 수집 전", sum(1 for r in rows if r.get("unit_cost") is None)),
                 ("메뉴 원가 계산", COLLECTION_PENDING)]
    else:
        pairs = [("세무 연동 수", count), ("인증·확인 필요", sum(1 for r in rows if r.get("status") == "확인 필요"))]
    metrics = [{"label": label, "value": value if isinstance(value, str) else f"{value:,}건"} for label, value in pairs]
    return [*metrics, {"label": "데이터 원천", "value": source}]


async def _dedicated_route_rows(route, user, business_id, date_from, date_to):
    if route == "branches":
        return await _branch_rows(business_id)
    if route == "margins":
        return await _margin_rows(user, business_id, date_from, date_to)
    if route == "menu-costs":
        return await _menu_cost_rows(business_id)
    return await _tax_connect_rows(business_id)


def _money_or_pending(value: Any) -> str:
    if value is None or value == "":
        return COLLECTION_PENDING
    try:
        return f"{Decimal(str(value)):,.0f}원"
    except (ArithmeticError, ValueError):
        return COLLECTION_PENDING


def _dedicated_display(kind: str, value: dict[str, Any]) -> dict[str, Any]:
    record_id = str(value.get("id") or "")
    if kind == "branch":
        status = str(value.get("status") or "")
        return {
            "지점코드": record_id, "지점": str(value.get("name") or ""),
            "주소": str(value.get("address") or "") or COLLECTION_PENDING,
            "영업시간": value.get("business_hours") or COLLECTION_PENDING,
            "영업상태": _BRANCH_STATUS_LABELS.get(status, status or COLLECTION_PENDING),
            "등록검증": "출퇴근 위치 등록" if value.get("has_geofence") else "출퇴근 위치 미등록",
            "상태": _BRANCH_STATUS_LABELS.get(status, status or COLLECTION_PENDING),
        }
    if kind == "margin":
        # 마진율은 언제나 '인건비 차감 마진 ÷ 매출' 하나의 산식이다. 인건비가 없으면 수집 전이며
        # 매출총이익률로 대신 채우지 않는다(열마다 산식이 바뀌지 않게 별도 열로 둔다).
        rate = value.get("operating_margin_rate")
        gross_rate = value.get("gross_margin_rate")
        period = str(value.get("period") or "")
        if value.get("period_from") and value.get("period_to"):
            period = f"{period} ({value['period_from']}~{value['period_to']})"
        return {
            "분석번호": record_id, "기간": period,
            "지점": "사업자 전체(지점 구분 수집 전)", "매출처·채널": "전체 채널(채널 구분 수집 전)",
            "매출": _money_or_pending(value.get("sales_amount")),
            "변동원가": _money_or_pending(value.get("purchase_amount")),
            "인건비": _money_or_pending(value.get("labor_amount")),
            "매출총이익": _money_or_pending(value.get("gross_margin")),
            "매출총이익률": f"{gross_rate}%" if gross_rate is not None else COLLECTION_PENDING,
            "마진": _money_or_pending(value.get("operating_margin")),
            "마진율": f"{rate}%" if rate is not None else COLLECTION_PENDING,
            "산식": str(value.get("calc_note") or ""), "상태": str(value.get("status") or ""),
        }
    if kind == "menu-cost":
        return {
            "재료코드": record_id, "재료": str(value.get("name") or ""),
            "재료분류": str(value.get("category") or "") or COLLECTION_PENDING,
            "단위": str(value.get("unit") or "") or COLLECTION_PENDING,
            "재료 단가": _money_or_pending(value.get("unit_cost")),
            "공급처": str(value.get("supplier") or "") or COLLECTION_PENDING,
            "적용 메뉴": COLLECTION_PENDING, "메뉴 원가": COLLECTION_PENDING, "마진율": COLLECTION_PENDING,
            "산식": str(value.get("calc_note") or ""), "상태": str(value.get("status") or ""),
        }
    # tax-connect
    return {
        "연동번호": record_id, "서비스": str(value.get("label") or ""),
        "세무서비스": str(value.get("label") or ""),
        "증빙": value.get("evidence_scope") or f"{value.get('default_scope')} (범위 미설정)",
        "증빙종류": value.get("evidence_scope") or COLLECTION_PENDING,
        "지점": str(value.get("branch") or "") or "사업자 공통",
        "마지막성공": value.get("last_success_at") or COLLECTION_PENDING,
        "수집상태": str(value.get("status") or ""), "상태": str(value.get("status") or ""),
    }


async def _source_rows(
    *, route: str, user: dict[str, Any], business_id: str,
    date_from: str | None, date_to: str | None,
    own_email: str | None = None,
    include_history: bool = False,
) -> tuple[list[tuple[str, dict[str, Any]]], str]:
    if route == "attendance" and own_email is not None:
        if not own_email:
            return [], "yeoljeong_attendance_records"
        connection = await upload_svc._connect()
        try:
            rows = await connection.fetch(ATTENDANCE_OWN_SQL, business_id, own_email)
            legacy = await _legacy_people_rows(user, business_id, route, date_from, date_to, own_email)
            rows = _merge_people_rows(rows, legacy, route)
            return [("generic", dict(row)) for row in rows], "yeoljeong_attendance_records"
        finally:
            await connection.close()
    if route in DERIVED_V41_ROUTES:
        return await _derived_rows(route=route, user=user, business_id=business_id,
                                   date_from=date_from, date_to=date_to)
    if route == "tax-gap":
        rows: list[tuple[str, dict[str, Any]]] = []
        for category in ("sales", "purchase"):
            rows.extend(await _ledger_records(
                user=user, business_id=business_id, category=category,
                date_from=date_from, date_to=date_to,
            ))
        cards = await upload_svc.list_card_transactions(
            user=user, business_id=business_id, date_from=date_from, date_to=date_to, limit=None,
        )
        card_uploads = await upload_svc.list_ledger_rows(
            user=user, business_id=business_id, category="card", limit=None, date_from=date_from, date_to=date_to,
        )
        rows.extend(("card", row) for row in cards)
        rows.extend(("uploaded", row) for row in card_uploads)
        return rows, "obys_tax_evidence_sources"
    if route in ACCT_SOURCE_ROUTES:
        category = ACCT_SOURCE_ROUTES[route]
        ledger = await _local_source_rows(route, user, business_id, date_from, date_to)
        try:
            acct_rows, acct_source = await acct_source_ledger.source_transactions(
                user, business_id, category, date_from=date_from, date_to=date_to,
            )
        except HTTPException as exc:
            # ACCT 매핑이 없는 사업자(403)는 자체 원장만 본다. 그 밖의 실패는
            # 0건으로 감추지 않는다 — "매출 0원" 은 장애와 구분되지 않는다.
            if exc.status_code != 403:
                raise
            return ledger, "obys_ledger"
        rows: list[tuple[str, dict[str, Any]]] = [("acct-source", row) for row in acct_rows]
        rows.extend(ledger)
        if not acct_rows:
            return rows, f"{acct_source}:조회조건_전표없음+obys_ledger"
        return rows, f"{acct_source}+obys_ledger"
    if route in LEDGER_ROUTES:
        return await _ledger_records(
            user=user, business_id=business_id, category=LEDGER_ROUTES[route],
            date_from=date_from, date_to=date_to,
        ), "obys_ledger"
    if route in CARD_ROUTES:
        rows = await upload_svc.list_card_transactions(
            user=user, business_id=business_id, date_from=date_from, date_to=date_to, limit=None,
        )
        uploaded = await upload_svc.list_ledger_rows(
            user=user, business_id=business_id, category="card", limit=None, date_from=date_from, date_to=date_to,
        )
        return [*(("card", row) for row in rows), *(("uploaded", row) for row in uploaded)], "obys_card_transactions"
    if route in BANK_ROUTES:
        rows = await upload_svc.list_bank_transactions(
            user=user, business_id=business_id, date_from=date_from, date_to=date_to, limit=None,
        )
        uploaded = await upload_svc.list_ledger_rows(
            user=user, business_id=business_id, category="transaction", limit=None, date_from=date_from, date_to=date_to,
        )
        return [*(("bank", row) for row in rows), *(("uploaded", row) for row in uploaded)], "obys_bank_transactions"
    if route in JOURNAL_ROUTES:
        acct_rows = await _acct_journal_records(
            user=user, business_id=business_id, date_from=date_from, date_to=date_to,
        )
        if acct_rows is not None:
            return acct_rows, "acct.journal_entry"
        rows = await upload_svc.list_journals(user=user, business_id=business_id)
        return [("journal", row) for row in rows], "obys_journal_vouchers"
    if route == "home":
        rows: list[tuple[str, dict[str, Any]]] = []
        for category in ("sales", "purchase"):
            rows.extend(await _ledger_records(
                user=user, business_id=business_id, category=category,
                date_from=date_from, date_to=date_to,
            ))
        cards = await upload_svc.list_card_transactions(
            user=user, business_id=business_id, date_from=date_from, date_to=date_to, limit=None,
        )
        banks = await upload_svc.list_bank_transactions(
            user=user, business_id=business_id, date_from=date_from, date_to=date_to, limit=None,
        )
        rows.extend(("card", row) for row in cards)
        rows.extend(("bank", row) for row in banks)
        return rows, "obys_aggregate"
    if route == "businesses":
        business = await _business(user, business_id)
        return [("generic", business)], "yeoljeong_businesses"
    if route in DEDICATED_ROUTE_SOURCES:
        # GENERIC_ROUTE_SQL 의 같은 키(원장·재고·신고 원문 나열)는 화면 의미와 달라 이 경로가 우선한다.
        rows = await _dedicated_route_rows(route, user, business_id, date_from, date_to)
        return rows, DEDICATED_ROUTE_SOURCES[route]
    if route in GENERIC_ROUTE_SQL:
        sql, source = GENERIC_ROUTE_SQL[route]
        connection = await upload_svc._connect()
        try:
            if route == "payroll":
                start = str(date_from)[:7] if date_from else None
                end = str(date_to)[:7] if date_to else None
                payroll_sql = (
                    "SELECT *, (tax_withholding+insurance_deduction+other_deduction) AS total_deductions "
                    "FROM yeoljeong_payroll_statements WHERE business_id=$1 AND deleted_at IS NULL "
                    "AND ($2::text IS NULL OR left(payroll_month,7)>=$2) "
                    "AND ($3::text IS NULL OR left(payroll_month,7)<=$3) ORDER BY payroll_month DESC,id DESC"
                )
                if not include_history:
                    payroll_sql = (
                        "SELECT *, (tax_withholding+insurance_deduction+other_deduction) AS total_deductions "
                        "FROM yeoljeong_payroll_statements WHERE business_id=$1 AND deleted_at IS NULL "
                        "AND ($2::text IS NULL OR left(payroll_month,7)>=$2) "
                        "AND ($3::text IS NULL OR left(payroll_month,7)<=$3) "
                        "AND (statement_payload->>'superseded_by' IS NULL OR statement_payload->>'superseded_by' = '') "
                        "ORDER BY payroll_month DESC,id DESC"
                    )
                rows = list(await connection.fetch(payroll_sql, business_id, start, end))
            else:
                rows = list(await connection.fetch(sql, business_id))
            if route in {"payroll", "attendance"}:
                legacy = await _legacy_people_rows(
                    user, business_id, route, date_from, date_to, limit=None, include_history=include_history,
                )
                rows = _merge_people_rows(rows, legacy, route, None)
                if legacy:
                    source += "+acct_legacy"
            if route == "payroll":
                if not include_history:
                    rows = [row for row in rows if not _is_payroll_superseded(row)]
                rows = await _with_payroll_settlement_state(user, rows)
            kind = "bank-account" if source == "yeoljeong_bank_accounts" else "generic"
            return [(kind, dict(row)) for row in rows], source
        finally:
            await connection.close()
    return [], "not_configured"


def _filter(records: list[dict[str, Any]], search: str, status: str) -> list[dict[str, Any]]:
    result = records
    if search:
        needle = search.casefold()
        result = [item for item in result if needle in str(item).casefold()]
    if status and status not in {"전체", "전체 상태"}:
        result = [item for item in result if status.casefold() in item["status"].casefold()]
    return result


@router.get("/businesses")
async def workspace_businesses(
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    rows = await upload_svc.list_businesses(user=current_user)
    return {
        "businesses": [
            {
                "id": row["id"],
                "name": row["name"],
                "entity_type": row.get("entity_type") or "",
                "tax_type": row.get("tax_type") or "",
            }
            for row in rows
        ],
        "count": len(rows),
    }


@router.get("/{business_id}/{route}/summary")
async def workspace_summary(
    business_id: str,
    route: str,
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    current_user: dict[str, Any] = Depends(get_current_user),
    include_history: bool = Query(False),
) -> dict[str, Any]:
    selected_route = _route(route)
    business = await _business(current_user, business_id)
    own_email = _require_route_read(current_user, selected_route)
    source_rows, source = await _source_rows(
        route=selected_route, user=current_user, business_id=business_id,
        date_from=date_from, date_to=date_to, own_email=own_email,
        include_history=include_history,
    )
    if selected_route in DERIVED_V41_ROUTES:
        return {
            "business": {"id": business["id"], "name": business["name"]},
            "route": selected_route,
            "metrics": _derived_metrics(selected_route, source_rows, source),
            "source": {"name": source, "live": source != "not_configured", "record_count": len(source_rows)},
        }
    if selected_route == "payroll":
        _filter_source_dates([], date_from, date_to)
        if not include_history:
            source_rows = [(k, r) for k, r in source_rows if not _is_payroll_superseded(r)]
    else:
        source_rows = _filter_source_dates(source_rows, date_from, date_to)
    records = [_record(kind, row, business["name"]) for kind, row in source_rows]
    if selected_route in DEDICATED_ROUTE_SOURCES:
        return {
            "business": {"id": business["id"], "name": business["name"]},
            "route": selected_route,
            "metrics": _dedicated_metrics(selected_route, [row for _, row in source_rows], source),
            "source": {"name": source, "live": True, "record_count": len(records)},
        }
    if selected_route in {"bank-connect", "integrations"}:
        needs_attention = sum(row.get("status") in {"needs_auth", "error", "pending"}
                              for _, row in source_rows)
        return {
            "business": {"id": business["id"], "name": business["name"]},
            "route": selected_route,
            "metrics": [
                {"label": "등록 계좌", "value": f"{len(records):,}건"},
                {"label": "인증·확인 필요", "value": f"{needs_attention:,}건"},
                {"label": "데이터 원천", "value": source},
            ],
            "source": {"name": source, "live": source != "not_configured", "record_count": len(records)},
        }
    source_count = int(source_rows[0][1].get("source_total_count") or len(records)) if source_rows else 0
    total = (
        Decimal(str(source_rows[0][1].get("source_total_amount") or 0))
        if source_rows and source_rows[0][1].get("source_total_amount") is not None
        else sum((Decimal(item["amount"]) for item in records), Decimal("0"))
    )
    if selected_route in ACCT_SOURCE_ROUTES:
        # The SQL window totals cover all remote rows before its list limit.
        # Local manual/uploaded rows are an additional, separately owned source.
        remote = [row for kind, row in source_rows if kind == "acct-source"]
        local = [row for kind, row in source_rows if kind != "acct-source"]
        if remote and remote[0].get("source_total_count") is not None:
            source_count = int(remote[0]["source_total_count"]) + len(local)
            total = Decimal(str(remote[0]["source_total_amount"] or 0)) + sum(
                (_amount(row) for row in local), Decimal("0")
            )
    confirmed = sum((_amount(row) for kind,row in source_rows if kind != "acct-source" and row.get("status") == "확정"), Decimal("0"))
    remote_rows = [row for kind,row in source_rows if kind == "acct-source"]
    if remote_rows:
        confirmed += Decimal(str(remote_rows[0].get("source_confirmed_amount") or 0))
    review = sum(1 for item in records if any(token in item["status"].lower() for token in ("review", "pending", "대기", "필요", "미확인", "보류")))
    if remote_rows and remote_rows[0].get("source_review_count") is not None:
        review = int(remote_rows[0]["source_review_count"]) + sum(
            1 for kind,row in source_rows if kind != "acct-source" and any(
                word in str(row.get("status") or "") for word in ("미확인","보류","필요","pending","review")))
    return {
        "business": {"id": business["id"], "name": business["name"]},
        "route": selected_route,
        "metrics": [
            {"label": "DB 건수", "value": f"{source_count:,}건"},
            {"label": "원천 순입출금" if selected_route == "accounts" else "원천 합계(제외·보류 포함)", "value": f"{total:,.0f}원"},
            *([{"label": "확정 원천 금액", "value": f"{confirmed:,.0f}원"}] if selected_route in ACCT_SOURCE_ROUTES else []),
            {"label": "확인 필요", "value": f"{review:,}건"},
            {"label": "데이터 원천", "value": source},
        ],
        "source": {"name": source, "live": source != "not_configured", "record_count": source_count},
    }


@router.get("/{business_id}/source-coverage")
async def workspace_source_coverage(
    business_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """Expose source coverage without pretending every menu uses the ACCT DB."""
    business = await _business(current_user, business_id)
    coverage = await acct_source_ledger.source_coverage(current_user, business_id)
    coverage["business"] = {"id": business["id"], "name": business["name"]}
    coverage["routes"] = {
        route: {
            "source": (
                "acct_wehago+obys_ledger" if route in ACCT_SOURCE_ROUTES
                else "acct_journal" if route in JOURNAL_ROUTES
                else "obys_only"
            ),
            "acct_connected": route in ACCT_SOURCE_ROUTES or route in JOURNAL_ROUTES,
        }
        for route in sorted(ROUTES)
    }
    return coverage


@router.get("/{business_id}/source-documents")
async def workspace_source_documents(
    business_id: str, domain: str = Query("", max_length=40),
    offset: Annotated[int, Query(ge=0)] = 0, limit: int = Query(50, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
):
    await _business(current_user, business_id)
    return await acct_source_documents.source_documents(current_user, business_id, domain, offset, limit)


@router.get("/{business_id}/source-documents/{file_id}/sheets/{sheet_id}")
async def workspace_source_sheet(
    business_id: str, file_id: int, sheet_id: int,
    after_row: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
):
    await _business(current_user, business_id)
    return await acct_source_documents.source_sheet(current_user, business_id, file_id, sheet_id, after_row, limit)


@router.get("/{business_id}/source-documents/{file_id}/snapshot")
async def workspace_source_snapshot(
    business_id: str, file_id: int, after_record: int = Query(-1, ge=-1),
    limit: int = Query(50, ge=1, le=100), current_user: dict = Depends(get_current_user),
):
    await _business(current_user, business_id)
    return await acct_source_documents.source_snapshot(current_user, business_id, file_id, after_record, limit)


# ── 근태 쓰기 ─────────────────────────────────────────────────────────────
# 읽기(목록)는 GENERIC_ROUTE_SQL["attendance"] 를 그대로 쓴다. 아래 라우트는
# 제네릭 `/{business_id}/{route}/records` 보다 먼저 등록되어야 먼저 매칭된다.
#
# 운영 스키마(2026-09-30 조회): employee_email NOT NULL 이고
# UNIQUE (employee_email, work_date, start_at) 가 사업자 구분 없이 걸려 있다.
# 이메일 없는 직원은 사업자·이름으로 키를 만들어 다른 사업자와 겹치지 않게 한다.
ATTENDANCE_STATUSES = frozenset({"pending", "approved", "rejected"})
ATTENDANCE_COLUMNS = (
    "id,employee_name,branch,work_date,start_at,end_at,break_minutes,"
    "worked_minutes,hourly_wage,status,memo,created_at,updated_at"
)
_ATTENDANCE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ATTENDANCE_TIME = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class AttendanceRecordIn(BaseModel):
    # worked_minutes 등 클라이언트 계산값은 받지 않고 버린다 — 서버가 계산한다.
    model_config = {"extra": "ignore"}
    work_date: str
    employee_name: str = Field(min_length=1, max_length=100)
    employee_email: str = Field(default="", max_length=320)
    branch: str = Field(default="", max_length=100)
    start_at: str
    end_at: str
    break_minutes: int = 0
    hourly_wage: int = 0
    status: str = "pending"
    memo: str = Field(default="", max_length=500)


def attendance_worked_minutes(start_at: time, end_at: time, break_minutes: int) -> int:
    start = start_at.hour * 60 + start_at.minute
    end = end_at.hour * 60 + end_at.minute
    if end == start:
        raise HTTPException(status_code=400, detail="시작과 종료 시각이 같습니다")
    span = end - start
    if span < 0:
        span += 24 * 60  # 자정 넘김
    worked = span - break_minutes
    if worked < 0:
        raise HTTPException(status_code=400, detail="휴게시간이 근무시간보다 깁니다")
    if worked > 24 * 60:
        raise HTTPException(status_code=400, detail="근무시간은 24시간을 넘을 수 없습니다")
    return worked


# 야간근로: 22:00~익일 06:00 (근로기준법 제56조). 분 단위 절대 시각(시작일 00:00=0)으로 본 창.
_NIGHT_WINDOWS = ((0, 6 * 60), (22 * 60, 30 * 60), (46 * 60, 54 * 60))


def attendance_night_minutes(start_at: time, end_at: time, break_minutes: int) -> int:
    """야간(22:00~06:00) 근로분. 자정 넘김 포함, worked_minutes 와 같은 시작·종료 해석을 쓴다.

    휴게시간은 위치(몇 시에 쉬었는지)를 저장하지 않으므로 주간(비야간) 구간에서 먼저
    차감하고, 주간이 모자랄 때만 야간에서 차감한다. 결과는 항상 worked_minutes 이하다.
    """
    start = start_at.hour * 60 + start_at.minute
    end = end_at.hour * 60 + end_at.minute
    span = end - start
    if span < 0:
        span += 24 * 60
    if span == 0:
        return 0
    raw = sum(max(0, min(start + span, hi) - max(start, lo)) for lo, hi in _NIGHT_WINDOWS)
    return min(raw, max(span - break_minutes, 0))


ATTENDANCE_WEEKLY_15H_MINUTES = 15 * 60


def attendance_week_start(work_date: date) -> date:
    return work_date - timedelta(days=work_date.weekday())


def _attendance_values(business_id: str, payload: AttendanceRecordIn) -> dict[str, Any]:
    if not _ATTENDANCE_DATE.match(payload.work_date):
        raise HTTPException(status_code=400, detail="근무일은 YYYY-MM-DD 형식이어야 합니다")
    try:
        work_date = date.fromisoformat(payload.work_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="근무일이 올바른 날짜가 아닙니다") from exc
    for value in (payload.start_at, payload.end_at):
        if not _ATTENDANCE_TIME.match(value):
            raise HTTPException(status_code=400, detail="시각은 HH:MM 형식이어야 합니다")
    start_at = time.fromisoformat(payload.start_at)
    end_at = time.fromisoformat(payload.end_at)
    if payload.break_minutes < 0:
        raise HTTPException(status_code=400, detail="휴게시간은 0분 이상이어야 합니다")
    if payload.hourly_wage < 0:
        raise HTTPException(status_code=400, detail="시급은 0원 이상이어야 합니다")
    if payload.status not in ATTENDANCE_STATUSES:
        raise HTTPException(status_code=400, detail="근태 상태는 pending·approved·rejected 중 하나여야 합니다")
    employee_name = payload.employee_name.strip()
    if not employee_name:
        raise HTTPException(status_code=400, detail="직원명을 입력하십시오")
    email = payload.employee_email.strip().lower()
    if email and "@" not in email:
        raise HTTPException(status_code=400, detail="직원 이메일 형식이 올바르지 않습니다")
    local, _, domain = email.partition("@")
    return {
        "employee_email": email or f"name:{business_id}:{employee_name}",
        "employee_email_masked": f"{local[:1]}***@{domain}" if email else "",
        "employee_name": employee_name,
        "branch": payload.branch.strip(),
        "work_date": work_date,
        "start_at": start_at,
        "end_at": end_at,
        "break_minutes": payload.break_minutes,
        "worked_minutes": attendance_worked_minutes(start_at, end_at, payload.break_minutes),
        "night_minutes": attendance_night_minutes(start_at, end_at, payload.break_minutes),
        "hourly_wage": payload.hourly_wage,
        "status": payload.status,
        "memo": payload.memo.strip(),
    }


async def _attendance_audit(connection, business_id: str, user: dict[str, Any],
                            action: str, record_id: str, details: dict[str, Any]) -> None:
    await connection.execute(
        """INSERT INTO yeoljeong_audit_logs (business_id,actor,action,resource_type,resource_id,details)
           VALUES ($1,$2,$3,'attendance',$4,$5::jsonb)""",
        business_id, upload_svc._actor(user), action, record_id,
        json.dumps(_json_value(details), ensure_ascii=False),
    )


# 주간 집계(yeoljeong_attendance_weekly) — 월요일 시작 week_start × 직원 × 사업자.
# 합산 대상: deleted_at IS NULL 이고 status <> 'rejected' 인 행(pending 은 포함 — 실제로
#   일한 시간이 승인 대기일 뿐이고, 반려된 행만 근무로 인정하지 않는다).
# 퇴근 전 PWA 행은 worked_minutes=0 이라 합계에 영향이 없다.
# weekly_holiday_eligible·full_attendance 는 소정근로일(계약상 근무요일) 없이는 개근·주휴
#   요건을 판정할 수 없어 INSERT 시 false 로만 두고 갱신하지 않는다(판정 로직 미구현).
_ATTENDANCE_WEEK_SUM_SQL = (
    "SELECT COALESCE(SUM(worked_minutes),0) FROM yeoljeong_attendance_records"
    " WHERE business_id=$1 AND employee_email=$2 AND work_date>=$3 AND work_date<$4"
    " AND deleted_at IS NULL AND status<>'rejected'"
)
_ATTENDANCE_WEEK_UPSERT_SQL = (
    "INSERT INTO yeoljeong_attendance_weekly"
    " (employee_email,business_id,week_start,worked_minutes,is_15h_or_more,"
    "weekly_holiday_eligible,full_attendance,computed_at)"
    " VALUES ($1,$2,$3,$4,$5,false,false,now())"
    " ON CONFLICT (employee_email,business_id,week_start) DO UPDATE SET"
    " worked_minutes=EXCLUDED.worked_minutes, is_15h_or_more=EXCLUDED.is_15h_or_more,"
    " computed_at=now()"
)


async def _recompute_attendance_week(connection, business_id: str, employee_email: str,
                                     work_date: date) -> None:
    week_start = attendance_week_start(work_date)
    total = int(await connection.fetchval(
        _ATTENDANCE_WEEK_SUM_SQL, business_id, employee_email, week_start,
        week_start + timedelta(days=7)) or 0)
    await connection.execute(
        _ATTENDANCE_WEEK_UPSERT_SQL, employee_email, business_id, week_start, total,
        total >= ATTENDANCE_WEEKLY_15H_MINUTES)


def _attendance_response(business: dict[str, Any], row: Any) -> dict[str, Any]:
    return {"record": _record("generic", dict(row), business["name"]),
            "source": "yeoljeong_attendance_records"}


ATTENDANCE_LIST_SQL = (
    f"SELECT {ATTENDANCE_COLUMNS},employee_email"
    " FROM yeoljeong_attendance_records"
    " WHERE business_id=$1 AND deleted_at IS NULL"
    " AND ($2::date IS NULL OR work_date>=$2) AND ($3::date IS NULL OR work_date<=$3)"
    " AND ($4::text IS NULL OR lower(employee_email)=$4)"
    " ORDER BY work_date DESC, start_at DESC LIMIT $5"
)


def _attendance_filter_date(value: str | None, name: str) -> date | None:
    if value is None or value == "":
        return None
    if not _ATTENDANCE_DATE.match(value):
        raise HTTPException(status_code=400, detail=f"{name} 는 YYYY-MM-DD 형식이어야 합니다")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{name} 가 올바른 날짜가 아닙니다") from exc


@router.get("/{business_id}/attendance/records")
async def list_attendance_records(
    business_id: str,
    limit: int = Query(200, ge=1, le=500),
    offset: Annotated[int, Query(ge=0)] = 0,
    date_from: str | None = Query(None, alias="from", description="work_date 시작(YYYY-MM-DD, 포함)"),
    date_to: str | None = Query(None, alias="to", description="work_date 끝(YYYY-MM-DD, 포함)"),
    employee_email: str | None = Query(None, max_length=320),
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    business = await _business(current_user, business_id)
    own_email = _require_route_read(current_user, "attendance")  # 관리자 None / member 본인 이메일
    start = _attendance_filter_date(date_from, "from")
    end = _attendance_filter_date(date_to, "to")
    if start and end and start > end:
        raise HTTPException(status_code=400, detail="from 은 to 보다 늦을 수 없습니다")
    rows: list[Any] = []
    legacy: list[dict[str, Any]] = []
    # 두 원천을 각각 offset+limit 건까지만 읽어 병합·정렬한 뒤 잘라낸다(전체 이력 무제한 조회 금지).
    window = offset + limit
    if own_email != "":
        # member 는 요청한 employee_email 과 무관하게 본인 행만 본다.
        wanted = own_email if own_email is not None else (employee_email or "").strip().lower() or None
        connection = await upload_svc._connect()
        try:
            rows = await connection.fetch(ATTENDANCE_LIST_SQL, business_id, start, end, wanted, window)
        finally:
            await connection.close()
    rows = [dict(row) for row in rows]
    if own_email != "":
        legacy = await _legacy_people_rows(current_user, business_id, "attendance", start, end, wanted, window)
    merged = _merge_people_rows(rows, legacy, "attendance", None) if legacy else rows
    has_more = len(merged) > window or len(rows) >= window or len(legacy) >= window
    page_rows = merged[offset:window]
    schedules = await _attendance_schedule_matches(business_id, page_rows)
    for row in page_rows:
        key = _schedule_record_key(row)
        row["judgment"] = attendance_schedule_judgment(schedules.get(key), row)
    records = [_record("generic", dict(row), business["name"]) for row in page_rows]
    return {
        "business": {"id": business["id"], "name": business["name"]},
        "route": "attendance",
        "records": records,
        "count": len(records),
        "has_more": has_more,
        "next_offset": offset + len(records),
        "source": {"name": "yeoljeong_attendance_records", "live": True},
    }


# 정책값: 지각 유예는 0분. 화면에서는 판정·분 차이를 계산하지 않는다.
ATTENDANCE_LATE_GRACE_MINUTES = 0


class WorkScheduleIn(BaseModel):
    model_config = {"extra": "forbid"}
    employee_email: str = Field(min_length=3, max_length=320)
    employee_name: str = Field(default="", max_length=100)
    branch: str = Field(default="", max_length=100)
    work_date: date
    start_time: time | None = None
    end_time: time | None = None
    break_minutes: int = Field(default=0, ge=0, lt=1440)
    kind: Literal["work", "off", "leave"] = "work"
    memo: str = Field(default="", max_length=500)


class WorkScheduleEmployee(BaseModel):
    model_config = {"extra": "forbid"}
    employee_email: str = Field(min_length=3, max_length=320)
    employee_name: str = Field(default="", max_length=100)
    branch: str = Field(default="", max_length=100)


class WorkScheduleBulkIn(BaseModel):
    model_config = {"extra": "forbid"}
    employees: list[WorkScheduleEmployee] = Field(min_length=1, max_length=1000)
    date_from: date
    date_to: date
    # 근무(kind=work)에서 비운 요일·시작·종료·휴게는 필드별로 계약서 → 근태설정(work_pattern) 순으로 채운다.
    weekdays: list[int] = Field(default_factory=list, max_length=7)
    start_time: time | None = None
    end_time: time | None = None
    break_minutes: int = Field(default=0, ge=0, lt=1440)
    kind: Literal["work", "off", "leave"] = "work"
    memo: str = Field(default="", max_length=500)
    preserve_existing: bool = False
    # 격자에서 선택한 칸은 패턴과 별도로 정확한 날짜·직원만 적용한다.
    cells: list[WorkScheduleIn] | None = Field(default=None, max_length=1000)


def _schedule_record_key(row):
    return (str(row.get("employee_email") or "").strip().lower(), str(row.get("work_date"))[:10])


async def _attendance_schedule_matches(business_id, records):
    keys = set(_schedule_record_key(r) for r in records if r.get("employee_email"))
    if not keys:
        return {}
    connection = await upload_svc._connect()
    try:
        rows = await connection.fetch("""SELECT s.* FROM yeoljeong_work_schedules s
            JOIN jsonb_to_recordset($2::jsonb) AS k(email text, day date)
              ON s.employee_email=k.email AND s.work_date=k.day
            WHERE s.business_id=$1 AND s.deleted_at IS NULL""", business_id,
            json.dumps([{"email": email, "day": day} for email, day in keys]))
        actual = await _schedule_actual_records(connection, business_id, rows)
        return {_schedule_record_key(r): {**dict(r), "actual_records": actual.get(_schedule_record_key(r), [])}
                for r in rows}
    finally:
        await connection.close()


# 근무일 판정(attendance_schedule_judgment)이 읽는 근태 컬럼. 목록 API 와 결근 API 가 같은 상수를 쓴다.
# check_in_at·check_out_at 을 빠뜨리면 퇴근까지 끝난 PWA 기록이 '퇴근누락'으로 오판된다.
ATTENDANCE_JUDGMENT_COLUMNS = "a.*"


async def _schedule_actual_records(connection, business_id, schedules):
    # 일반 반려 행도 돌려준다. 판정(attendance_schedule_judgment)은 blocks_default_present 로 '확인필요'를 주고,
    # _schedule_day_record 는 일반 반려를 실근무로 세지 않는다. 빼면 급여 초안(기본 출근 차단)과 화면이 어긋난다.
    keys = set(_schedule_record_key(r) for r in schedules)
    if not keys:
        return {}
    rows = await connection.fetch(f"""WITH ranked AS (
        SELECT {ATTENDANCE_JUDGMENT_COLUMNS}, row_number() OVER (PARTITION BY lower(a.employee_email), a.work_date
          ORDER BY a.start_at) AS schedule_rank
        FROM yeoljeong_attendance_records a
        JOIN jsonb_to_recordset($2::jsonb) AS k(email text, day date)
          ON a.work_date=k.day AND lower(a.employee_email)=k.email
        WHERE a.business_id=$1 AND a.deleted_at IS NULL
    ) SELECT * FROM ranked WHERE schedule_rank<=500""", business_id,
        json.dumps([{"email": email, "day": day} for email, day in keys]))
    grouped = {}
    for row in rows:
        grouped.setdefault(_schedule_record_key(row), []).append(dict(row))
    return grouped


def _schedule_time(value):
    if isinstance(value, datetime):
        return value.astimezone(ZoneInfo("Asia/Seoul")).time() if value.tzinfo else value.time()
    if isinstance(value, time):
        return value
    try:
        return time.fromisoformat(str(value))
    except ValueError:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return _schedule_time(stamp)


def _schedule_day_record(records):
    """여러 출퇴근은 최초 출근·최종 퇴근·실근로 합계로 판정한다."""
    if not isinstance(records, list):
        return records or {}
    valid = []
    manual_absences = []
    for row in records:
        try:
            row = dict(row)
            if row.get("status") == "rejected":
                # Existing admin mark-absent contract; ordinary rejections are not absence.
                if row.get("memo") == "결근(대표 확인)":
                    manual_absences.append(row)
                continue
            if not row.get("start_at"):
                continue
            for field, stamp_field in (("start_at", "check_in_at"), ("end_at", "check_out_at")):
                value = row.get(field)
                if value and (isinstance(value, datetime) or "T" in str(value) or " " in str(value)):
                    row.setdefault(stamp_field, value)
                if row.get(stamp_field):
                    datetime.fromisoformat(str(row[stamp_field]).replace("Z", "+00:00"))
            # Compare at stored minute precision. Reconstruct BOTH endpoints when
            # corrected, since retaining an evidence date can add/remove a day.
            # Evidence fields remain immutable, including in the returned copy.
            if row.get("check_in_at") and row.get("check_out_at"):
                local = ZoneInfo("Asia/Seoul")
                originals = []
                corrected = False
                for clock, stamp in (("start_at", "check_in_at"), ("end_at", "check_out_at")):
                    original = datetime.fromisoformat(str(row[stamp]).replace("Z", "+00:00"))
                    original = original.replace(tzinfo=local) if original.tzinfo is None else original.astimezone(local)
                    originals.append(original)
                    if row.get(clock):
                        effective = _schedule_time(row[clock])
                        corrected |= (effective.hour, effective.minute) != (original.hour, original.minute)
                day = date.fromisoformat(str(row["work_date"])[:10]) if row.get("work_date") else originals[0].date()
                corrected |= day != originals[0].date()
                if corrected and row.get("end_at"):
                    start_clock, end_clock = _schedule_time(row["start_at"]), _schedule_time(row["end_at"])
                    begin = datetime.combine(day, start_clock.replace(second=0, microsecond=0), local)
                    finish = datetime.combine(day, end_clock.replace(second=0, microsecond=0), local)
                    if finish < begin:
                        finish += timedelta(days=1)
                    row["calculation_check_in_at"] = begin.isoformat()
                    row["calculation_check_out_at"] = finish.isoformat()
                    row["clock_basis"] = "corrected_wall_clock"
            row["start_at"] = _schedule_time(row["start_at"])
            if row.get("end_at"):
                row["end_at"] = _schedule_time(row["end_at"])
            valid.append(row)
        except (ValueError, TypeError):
            continue
    records = valid
    if not records:
        return manual_absences[0] if manual_absences else {}
    # Compare every row on a single local timeline, never ISO dates against times.
    anchor = next((datetime.fromisoformat(str(r["check_in_at"]).replace("Z", "+00:00"))
                   .astimezone(ZoneInfo("Asia/Seoul")).date()
                   for r in records if r.get("check_in_at")), date(2000, 1, 1))

    def order_minutes(row, clock, stamp):
        if row.get(stamp):
            value = datetime.fromisoformat(str(row.get("calculation_" + stamp) or row[stamp]).replace("Z", "+00:00"))
            value = value.replace(tzinfo=ZoneInfo("Asia/Seoul")) if value.tzinfo is None else value.astimezone(ZoneInfo("Asia/Seoul"))
            return value.date().toordinal() * 1440 + value.hour * 60 + value.minute
        value = row.get(clock) or row["start_at"]
        day = date.fromisoformat(str(row["work_date"])[:10]) if row.get("work_date") else anchor
        offset = 1440 if clock == "end_at" and value < row["start_at"] else 0
        return day.toordinal() * 1440 + value.hour * 60 + value.minute + offset

    records.sort(key=lambda r: order_minutes(r, "start_at", "check_in_at"))
    first = records[0]
    last = max(records, key=lambda r: order_minutes(r, "end_at", "check_out_at"))
    result = {**first, "end_at": last.get("end_at"), "check_out_at": last.get("check_out_at")}
    for stamp in ("check_in_at", "check_out_at"):
        source_row = first if stamp == "check_in_at" else last
        if source_row.get("calculation_" + stamp):
            result["calculation_" + stamp] = source_row["calculation_" + stamp]
        else:
            result.pop("calculation_" + stamp, None)
    if any(r.get("clock_basis") == "corrected_wall_clock" for r in records):
        result["clock_basis"] = "corrected_wall_clock"
    if len(records) > 1 and all(r.get("end_at") for r in records):
        result["total_break_minutes"] = sum(int(r.get("break_minutes") or 0) for r in records)
        result["total_worked_minutes"] = sum(max(0,
            order_minutes(r, "end_at", "check_out_at") - order_minutes(r, "start_at", "check_in_at")
            - int(r.get("break_minutes") or 0)) for r in records)
    return result


def attendance_schedule_judgment(schedule, record=None, *, now=None, last_work_date=None):
    source = (schedule or {}).get("actual_records") or record
    source_rows = source if isinstance(source, list) else [source] if source else []
    record = _schedule_day_record(source if isinstance(source, list) else [source] if source else [])
    now = now or datetime.now(ZoneInfo("Asia/Seoul"))
    today = now.astimezone(ZoneInfo("Asia/Seoul")).date()
    result = {"labels": [], "late_minutes": 0, "early_minutes": 0, "overtime_minutes": 0}
    if not schedule:
        result["labels"] = ["일정없음"]
    elif schedule["kind"] != "work":
        result["labels"] = ["휴무"]
    elif (record.get("status") == "rejected" and record.get("memo") == "결근(대표 확인)") or \
            any(attendance_default.is_manual_absence(row) for row in source_rows):
        # 수동 결근은 같은 날의 정상 기록이 있어도 그날 전체에 적용한다(급여와 같은 규칙).
        result["labels"] = ["결근"]
    elif not record or not record.get("start_at"):
        day = date.fromisoformat(str(schedule["work_date"])[:10])
        if any(attendance_default.blocks_default_present(row) for row in source_rows):
            result["labels"] = ["확인필요" if day < today else "미출근" if day == today else "예정"]
        elif attendance_default.default_present_applies(schedule, now, last_work_date):
            # 근무표만 있고 기록이 없으면 출근이 기본값이다. 결근은 대표가 바꾼 날만이다.
            result["labels"] = [attendance_default.DEFAULT_PRESENT_LABEL]
            result["default_present"] = True
        else:
            result["labels"] = ["예정"]
    elif record.get("check_in_at") and not record.get("check_out_at"):
        # start_at=end_at is the open-clock placeholder, never evidence of a completed shift.
        result["labels"] = ["확인필요", "퇴근누락"]
    else:
        def minutes(value):
            t = _schedule_time(value)
            return t.hour * 60 + t.minute
        planned_start, planned_end = minutes(schedule["start_time"]), minutes(schedule["end_time"])
        if planned_end <= planned_start:
            planned_end += 1440
        actual_start = minutes(record["start_at"])
        actual_end = minutes(record["end_at"]) if record.get("end_at") else None
        # PWA timestamps retain the day offset at the KST midnight boundary.
        def timestamp_minutes(value):
            stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            stamp = stamp.astimezone(ZoneInfo("Asia/Seoul"))
            base = date.fromisoformat(str(schedule["work_date"])[:10])
            return (stamp.date() - base).days * 1440 + stamp.hour * 60 + stamp.minute
        if record.get("check_in_at"):
            actual_start = timestamp_minutes(record.get("calculation_check_in_at") or record["check_in_at"])
        elif planned_end >= 1440 and actual_start < planned_start - 720:
            actual_start += 1440
        if record.get("check_out_at"):
            actual_end = timestamp_minutes(record.get("calculation_check_out_at") or record["check_out_at"])
        elif actual_end is not None:
            while actual_end < actual_start:
                actual_end += 1440
        result["late_minutes"] = max(0, actual_start - planned_start - ATTENDANCE_LATE_GRACE_MINUTES)
        if actual_end is not None:
            result["early_minutes"] = max(0, planned_end - actual_end)
            actual_worked = record.get("total_worked_minutes")
            if actual_worked is None:
                actual_worked = max(0, actual_end - actual_start - int(record.get("break_minutes") or 0))
            planned_worked = planned_end - planned_start - int(schedule.get("break_minutes") or 0)
            result["overtime_minutes"] = max(0, actual_worked - planned_worked)
            result["basis"] = {
                "source": "work_schedule", "schedule_id": str(schedule.get("id") or ""),
                "work_date": str(schedule["work_date"])[:10], "timezone": "Asia/Seoul",
                "start_time": str(schedule["start_time"])[:5],
                "end_time": str(schedule["end_time"])[:5],
                "overnight": planned_end >= 1440,
                "planned_break_minutes": int(schedule.get("break_minutes") or 0),
                "actual_break_minutes": int(record.get("total_break_minutes", record.get("break_minutes")) or 0),
                "planned_worked_minutes": planned_worked, "actual_worked_minutes": actual_worked,
                "actual_start_minutes": actual_start, "actual_end_minutes": actual_end,
                "clock_basis": record.get("clock_basis", "record_clock"),
                "actual_source": "daily_total" if record.get("total_worked_minutes") is not None else "clock_span",
                "formula": "max(0, actual_worked_minutes - planned_worked_minutes)",
            }
        result["labels"] = [label for key, label in (("late_minutes", "지각"), ("early_minutes", "조퇴"),
                                                    ("overtime_minutes", "초과")) if result[key]] or ["정상"]
    result["status"] = "·".join(result["labels"])
    return result


def _schedule_values(payload):
    email = payload.employee_email.strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+", email):
        raise HTTPException(422, "직원 이메일을 확인하세요")
    if any(t is not None and t.tzinfo is not None for t in (payload.start_time, payload.end_time)):
        raise HTTPException(422, "근무 시각은 KST 현지 시각으로 입력하세요")
    if payload.kind == "work":
        if payload.start_time is None or payload.end_time is None:
            raise HTTPException(422, "근무 시작·종료 시각이 필요합니다")
        try:
            worked = attendance_worked_minutes(payload.start_time, payload.end_time, payload.break_minutes)
        except HTTPException as exc:
            raise HTTPException(422, exc.detail) from exc
        if worked <= 0:
            raise HTTPException(422, "휴게시간을 제외한 근무시간이 필요합니다")
    local, domain = email.split("@", 1)
    return (email, f"{local[:1]}***@{domain}", payload.employee_name, payload.branch, payload.work_date,
            payload.start_time, payload.end_time, payload.break_minutes, payload.kind, payload.memo)


SCHEDULE_READ_SQL = """
SELECT s.*, c.contract_payload
FROM yeoljeong_work_schedules s
LEFT JOIN LATERAL (
    SELECT contract_payload FROM yeoljeong_contracts
    WHERE business_id=s.business_id AND lower(employee_email)=s.employee_email
      AND tenant_id=$6::uuid AND deleted_at IS NULL AND status='signed'
    ORDER BY signed_at DESC NULLS LAST, updated_at DESC LIMIT 1
) c ON true
WHERE s.business_id=$1 AND s.deleted_at IS NULL
 AND s.work_date BETWEEN $2 AND $3 AND ($4::text IS NULL OR s.employee_email=$4)
ORDER BY s.work_date,s.employee_email LIMIT 1001 OFFSET $5
"""


def _schedule_json(value):
    return json.loads(value) if isinstance(value, str) else value or {}


def _contract_schedule_difference(schedule, payload):
    text = str(payload.get("daily_work_schedule") or payload.get("dailyWorkSchedule") or "").strip()
    if not text:
        return None
    day = "월화수목금토일"[schedule["work_date"].weekday()]
    for line in text.splitlines():
        match = re.match(r"([월화수목금토일 ,·]+)\s+(\d{2}:\d{2})[-~–](\d{2}:\d{2})(.*)", line)
        if match and day in match[1]:
            rest = re.search(r"휴게\s*(?:\d{2}:\d{2}[-~–]\d{2}:\d{2}\s*)?(\d+)분", match[4])
            differs = (schedule["kind"] != "work" or str(schedule["start_time"])[:5] != match[2]
                       or str(schedule["end_time"])[:5] != match[3]
                       or (rest is not None and schedule["break_minutes"] != int(rest[1])))
            return {"different": differs, "contract": line, "message": "계약서 근로시간과 근무표가 다릅니다" if differs else ""}
    return {"different": True, "contract": text, "message": "계약서 근로일과 근무표가 다릅니다"} if schedule["kind"] == "work" else None


def _schedule_action_record(actual):
    """결근 변경·복원 버튼이 갱신할 그날의 기록. 수동 결근 > 정상 기록 순서로 하나만 고른다."""
    rows = [dict(r) for r in (actual if isinstance(actual, list) else [actual] if actual else []) if r]
    # 수동 결근이 있으면 그날 전체가 결근이므로 복원 대상은 결근 기록이다.
    pick = next((r for r in rows if attendance_default.is_manual_absence(r) and r.get("id")), None) or \
        next((r for r in rows if r.get("status") != "rejected" and r.get("id")), None)
    if not pick:
        return None
    return {key: _json_value(pick.get(key)) for key in
            ("id", "status", "memo", "start_at", "end_at", "break_minutes", "hourly_wage", "employee_name",
             "employee_email", "branch") if key in pick}


@router.get("/{business_id}/attendance/schedules")
async def list_work_schedules(
    business_id: str,
    date_from: str | None = Query(None, alias="from"),
    date_to: str | None = Query(None, alias="to"),
    employee_email: str | None = Query(None, max_length=320),
    offset: int = Query(0, ge=0),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    business = await _schedule_business(current_user, business_id)
    own = _require_route_read(current_user, "attendance")
    today = datetime.now(ZoneInfo("Asia/Seoul")).date()
    start = _attendance_filter_date(date_from, "from") or today - timedelta(days=today.weekday())
    end = _attendance_filter_date(date_to, "to") or start + timedelta(days=6)
    if end < start or (end - start).days > 61:
        raise HTTPException(422, "조회 기간은 최대 62일입니다")
    wanted = own if own is not None else (employee_email or "").strip().lower() or None
    if wanted == "":
        return {"schedules": [], "has_more": False, "next_offset": offset}
    connection = await upload_svc._connect()
    try:
        rows = await connection.fetch(SCHEDULE_READ_SQL, business_id, start, end, wanted, offset,
                                      str(upload_svc._tenant(current_user)))
        actual_by_key = await _schedule_actual_records(connection, business_id, rows[:1000])
    finally:
        await connection.close()
    # One legacy read for the entire requested window, never one read per schedule.
    try:
        legacy = await _legacy_people_rows(current_user, business_id, "attendance", start, end, wanted, 500 * min(len(rows), 1000)) if rows else []
    except HTTPException:
        raise
    except Exception as exc:
        # Do not turn a source outage into false absence judgments.
        raise HTTPException(503, "기존 근태 조회가 지연되고 있습니다. 다시 시도하세요") from exc
    legacy_by_key = {}
    for record in legacy:
        legacy_by_key.setdefault(_schedule_record_key(record), []).append(record)
    last_work_dates = {}
    try:
        if rows:
            last_work_dates = await run_in_threadpool(finance_svc.separated_last_work_dates, current_user, business_id)
    except Exception as exc:
        # 퇴사일을 모르면 퇴사 이후 날짜에 기본 출근을 잘못 줄 수 있어 판정하지 않는다.
        raise HTTPException(503, "직원 퇴사 정보를 읽을 수 없어 근태를 판정하지 못했습니다. 다시 시도하세요") from exc
    schedules = []
    counts = {}
    for row in rows[:1000]:
        item = dict(row)
        actual = actual_by_key.get(_schedule_record_key(item)) or legacy_by_key.get(_schedule_record_key(item), [])
        contract = _schedule_json(item.pop("contract_payload", None))
        day_record = _schedule_day_record(actual)
        item["employee_key"] = _employee_key(business["name"], day_record.get("employee_id"), item["employee_email"])
        item["judgment"] = attendance_schedule_judgment(
            item, actual, last_work_date=last_work_dates.get(str(item.get("employee_email") or "").strip().lower()))
        item["contract_difference"] = _contract_schedule_difference(item, contract)
        item["has_check_in"] = bool(day_record.get("start_at")) and day_record.get("status") != "rejected" \
            and "결근" not in item["judgment"]["labels"]
        item["default_present"] = bool(item["judgment"].get("default_present"))
        item["action_record"] = _schedule_action_record(actual)
        if item["has_check_in"] or item["default_present"]:
            counts["출근"] = counts.get("출근", 0) + 1
        for label in item["judgment"]["labels"]:
            counts[label] = counts.get(label, 0) + 1
        schedules.append({key: _json_value(value) for key, value in item.items()})
    return {"schedules": schedules, "counts": counts, "has_more": len(rows) > 1000,
            "next_offset": offset + len(schedules), "late_grace_minutes": ATTENDANCE_LATE_GRACE_MINUTES}


async def _schedule_business(user, business_id):
    # 기존 사업자 스코프는 유지하고 신규 API에서는 격리 거부를 명시적으로 403 처리한다.
    try:
        return await _business(user, business_id)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(403, "현재 테넌트의 사업자가 아닙니다") from exc
        raise


async def _lock_schedule_employees(connection, business_id, emails):
    # Stable order prevents overlapping bulk requests from deadlocking.
    for email in sorted({email.strip().lower() for email in emails}):
        await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                                 f"obys-schedule:{business_id}:{email}")


async def _retire_excluded_schedule_days(connection, business_id, payload, user):
    # Only plain work plans are replaceable. Leave/off and annotated manual
    # exceptions remain intact; attendance and payroll tables are never written.
    await assert_month_open(connection, business_id, *(
        payload.date_from + timedelta(days=i)
        for i in range((payload.date_to - payload.date_from).days + 1)))
    rows = await connection.fetch("""
        UPDATE yeoljeong_work_schedules SET deleted_at=now(),updated_at=now()
        WHERE business_id=$1 AND employee_email=ANY($2::text[])
          AND work_date BETWEEN $3 AND $4 AND deleted_at IS NULL
          AND NOT ((extract(isodow FROM work_date)::int - 1)=ANY($5::int[]))
          AND kind='work' AND memo='' RETURNING *
    """, business_id, sorted({e.employee_email.strip().lower() for e in payload.employees}),
        payload.date_from, payload.date_to, payload.weekdays)
    for row in rows:
        await _attendance_audit(connection, business_id, user, "attendance.schedule.replace",
                                str(row["id"]), dict(row))


async def _save_work_schedule(connection, business_id, payload, user, schedule_id=None, *, preserve_existing=False):
    from uuid import uuid4
    values = _schedule_values(payload)
    await assert_month_open(connection, business_id, payload.work_date)
    if schedule_id is not None:
        old_day = await connection.fetchval(
            "SELECT work_date FROM yeoljeong_work_schedules WHERE business_id=$1 AND id=$2 AND deleted_at IS NULL",
            business_id, schedule_id)
        await assert_month_open(connection, business_id, old_day)
    await _lock_schedule_employees(connection, business_id, [payload.employee_email])
    if schedule_id is not None:
        row = await connection.fetchrow("""
            UPDATE yeoljeong_work_schedules SET employee_email=$3, employee_email_masked=$4,
              employee_name=$5,branch=$6,work_date=$7,start_time=$8,end_time=$9,break_minutes=$10,
              kind=$11,memo=$12,updated_at=now()
            WHERE business_id=$1 AND id=$2 AND deleted_at IS NULL RETURNING *
        """, business_id, schedule_id, *values)
        if row is None:
            raise HTTPException(403, "현재 사업자의 근무표가 아닙니다")
    else:
        insert_sql = """
            INSERT INTO yeoljeong_work_schedules
              (id,business_id,employee_email,employee_email_masked,employee_name,branch,work_date,
               start_time,end_time,break_minutes,kind,memo,created_by)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)
            ON CONFLICT (business_id,employee_email,work_date) WHERE deleted_at IS NULL
            DO UPDATE SET employee_email_masked=EXCLUDED.employee_email_masked,
              employee_name=EXCLUDED.employee_name,branch=EXCLUDED.branch,
              start_time=EXCLUDED.start_time,end_time=EXCLUDED.end_time,break_minutes=EXCLUDED.break_minutes,
              kind=EXCLUDED.kind,memo=EXCLUDED.memo,updated_at=now() RETURNING *
        """
        if preserve_existing:
            insert_sql = insert_sql[:insert_sql.index("            DO UPDATE")] + " DO NOTHING RETURNING *"
        row = await connection.fetchrow(insert_sql, str(uuid4()), business_id, *values, upload_svc._actor(user))
        if row is None:
            if preserve_existing:
                return None
            raise HTTPException(500, "근무표 저장 결과를 확인할 수 없습니다")
    await _attendance_audit(connection, business_id, user, "attendance.schedule.save", str(row["id"]), dict(row))
    return {key: _json_value(value) for key, value in dict(row).items()}


async def _write_work_schedules(business_id, payloads, user, schedule_id=None, *, preserve_existing=False, replace_pattern=None):
    _require_attendance_admin(user)
    await _schedule_business(user, business_id)
    for payload in payloads:
        _schedule_values(payload)
    connection = await upload_svc._connect()
    try:
        async with connection.transaction():
            await assert_month_open(connection, business_id)
            await _lock_schedule_employees(connection, business_id, [p.employee_email for p in payloads])
            if replace_pattern is not None:
                await _retire_excluded_schedule_days(connection, business_id, replace_pattern, user)
            return [await _save_work_schedule(connection, business_id, payload, user, schedule_id, preserve_existing=preserve_existing) for payload in payloads]
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(409, "같은 직원·근무일의 일정이 있습니다") from exc
    finally:
        await connection.close()


@router.post("/{business_id}/attendance/schedules", status_code=201)
async def create_work_schedule(business_id: str, payload: WorkScheduleIn,
                               current_user: dict[str, Any] = Depends(get_current_user)):
    return {"schedule": (await _write_work_schedules(business_id, [payload], current_user))[0]}


def expand_work_schedules(payload):
    if payload.cells is not None:
        if not payload.cells:
            raise HTTPException(422, "선택한 칸이 없습니다")
        return payload.cells
    if payload.date_to < payload.date_from or (payload.date_to - payload.date_from).days > 365:
        raise HTTPException(422, "등록 기간은 최대 366일입니다")
    if any(day not in range(7) for day in payload.weekdays):
        raise HTTPException(422, "요일은 월요일 0부터 일요일 6까지입니다")
    days = [payload.date_from + timedelta(days=i) for i in range((payload.date_to-payload.date_from).days+1)
            if (payload.date_from + timedelta(days=i)).weekday() in payload.weekdays]
    if len(days) * len(payload.employees) > 1000:
        raise HTTPException(422, "일괄 등록은 최대 1,000행입니다")
    values = payload.model_dump(exclude={"employees", "date_from", "date_to", "weekdays", "cells", "preserve_existing"})
    if not days:
        raise HTTPException(422, "선택한 기간에 등록할 요일이 없습니다")
    return [WorkScheduleIn(**employee.model_dump(), work_date=day, **values)
            for employee in payload.employees for day in days]


def _bulk_needs_default_pattern(payload):
    # 휴게는 값이 아니라 전송 여부로 본다. 생략하면 기본값을 채우고, 명시한 0분은 그대로 둔다.
    return (payload.cells is None and payload.kind == "work"
            and (not payload.weekdays or payload.start_time is None or payload.end_time is None
                 or "break_minutes" not in payload.model_fields_set))


def _saved_work_pattern(employees):
    """같은 직원의 승인 가입 기록 중 가장 최근에 저장한 근태설정."""
    patterns = [employee["work_pattern"] for employee in employees
                if employee.get("status") == "approved" and not employee.get("deleted_at")
                and isinstance(employee.get("work_pattern"), dict) and employee["work_pattern"].get("weekdays")]
    return max(patterns, key=lambda p: str(p.get("updated_at") or ""), default={})


def _pattern_source(used):
    """필드별 출처. 날짜마다 출처가 다르면 'contract+work_pattern' 처럼 잇는다. 채운 값이 없으면 None."""
    def label(*fields):
        found = set().union(*(used.get(field, set()) for field in fields))
        return "+".join(s for s in ("request", "contract", "work_pattern") if s in found) or None
    return {"weekdays": label("weekdays"), "time": label("start_time", "end_time"),
            "start_time": label("start_time"), "end_time": label("end_time"),
            "break_minutes": label("break_minutes")}


async def _expand_default_schedules(business_id, payload, user):
    """요청에서 빠진 요일·시작·종료·휴게를 직원별·필드별로 채운다. 우선순위: 요청 값 > 계약서 > work_pattern."""
    if payload.date_to < payload.date_from or (payload.date_to - payload.date_from).days > 365:
        raise HTTPException(422, "등록 기간은 최대 366일입니다")
    if any(day not in range(7) for day in payload.weekdays):
        raise HTTPException(422, "요일은 월요일 0부터 일요일 6까지입니다")
    connection = await upload_svc._connect()
    try:
        rows = await connection.fetch(CONTRACT_SCHEDULE_SQL, str(upload_svc._tenant(user)), business_id,
                                      [employee.employee_email.strip().lower() for employee in payload.employees])
    finally:
        await connection.close()
    contracts = {str(row["employee_email"]).strip().lower(): dict(row) for row in rows}
    records = await run_in_threadpool(finance_svc._read_hr, "employee_join_requests", user)
    requested = {"start_time": payload.start_time, "end_time": payload.end_time,
                 "break_minutes": payload.break_minutes if "break_minutes" in payload.model_fields_set else None}
    values, sources = [], []
    for employee in payload.employees:
        email = employee.employee_email.strip().lower()
        contract = contracts.get(email)
        terms = _schedule_json(contract.get("contract_payload")) if contract else {}
        matches = [r for r in records if str(r.get("email") or "").strip().lower() == email
                   and finance_svc._row_in_business(r, business_id)
                   and (not contract or finance_svc._contract_belongs_to(
                       {**terms, **contract}, employee_email=email, employee_request_id=str(r.get("id") or "")))]
        suggested = contract_schedule_suggestion(terms, contract_schedule_pattern(terms))[0]
        setting = work_pattern_fields(_saved_work_pattern(matches))
        weekdays, day_source = set(payload.weekdays), "request"
        lower, upper = payload.date_from, payload.date_to
        if not weekdays:
            day_source = "contract" if suggested["workdays"] else "work_pattern"
            weekdays = set(suggested["workdays"] or setting["weekdays"])
            if not weekdays:
                raise HTTPException(422, f"{employee.employee_name or '선택한 직원'}: 계약서·근태설정에 근무 요일이 없습니다 — 요일을 선택하세요")
            if contract:
                try:
                    lower = max(lower, date.fromisoformat(str(terms.get("start_date") or lower)[:10]))
                    upper = min(upper, date.fromisoformat(str(terms.get("end_date") or upper)[:10]))
                except ValueError as exc:
                    raise HTTPException(422, "계약 기간을 확인하세요 — 요일을 직접 선택하세요") from exc
        used, skipped_reason = {}, None
        for offset in range(max((upper - lower).days + 1, 0)):
            day = lower + timedelta(days=offset)
            if day.weekday() not in weekdays:
                continue
            if not payload.weekdays and matches and not any(
                    finance_svc.employee_work_date_allowed(r, day) for r in matches):
                continue
            value, origin, reason = merge_schedule_fields(day.weekday(), requested, suggested, setting)
            if reason:
                skipped_reason = reason
                continue
            for field, source in {"weekdays": day_source, **origin}.items():
                used.setdefault(field, set()).add(source)
            value["break_minutes"] = value["break_minutes"] or 0
            values.append(WorkScheduleIn(**employee.model_dump(), work_date=day, **value,
                                         kind=payload.kind, memo=payload.memo))
            if len(values) > 1000:
                raise HTTPException(422, "일괄 등록은 최대 1,000행입니다")
        if skipped_reason:
            used.setdefault("weekdays", set()).add(day_source)
        result = {"employee_email": employee.employee_email, "pattern_source": _pattern_source(used)}
        if skipped_reason:
            result["skipped_reason"] = skipped_reason
        sources.append(result)
    if not values and not any(s.get("skipped_reason") for s in sources):
        raise HTTPException(422, "선택한 기간에 등록할 요일이 없습니다")
    return values, sources


@router.post("/{business_id}/attendance/schedules/bulk")
async def bulk_work_schedules(business_id: str, payload: WorkScheduleBulkIn,
                              current_user: dict[str, Any] = Depends(get_current_user)):
    _require_attendance_admin(current_user)
    await _schedule_business(current_user, business_id)
    # 요일을 관리자가 고른 경우에만 빠진 요일의 기존 일정을 정리한다. 기본값으로 채운 요일은 삭제 근거가 아니다.
    replace = (payload if payload.kind == "work" and payload.cells is None and payload.weekdays
               and not payload.preserve_existing else None)
    if _bulk_needs_default_pattern(payload):
        values, sources = await _expand_default_schedules(business_id, payload, current_user)
        # 한 칸도 만들지 못하고 건너뛴 직원의 기존 일정은 정리하지 않는다.
        written = {v.employee_email.strip().lower() for v in values}
        dropped = {s["employee_email"].strip().lower() for s in sources if s.get("skipped_reason")} - written
        if replace is not None and dropped:
            kept = [e for e in payload.employees if e.employee_email.strip().lower() not in dropped]
            replace = replace.model_copy(update={"employees": kept}) if kept else None
    else:
        values = expand_work_schedules(payload)
        requested = _pattern_source({field: {"request"} for field in
                                     ("weekdays", "start_time", "end_time", "break_minutes")})
        sources = [{"employee_email": email, "pattern_source": requested}
                   for email in dict.fromkeys(v.employee_email for v in values)]
    rows = await _write_work_schedules(
        business_id, values, current_user,
        preserve_existing=payload.preserve_existing, replace_pattern=replace) if values else []
    saved = [row for row in rows if row is not None]
    result = {"schedules": saved, "count": len(saved), "preserved": len(rows) - len(saved)}
    if payload.kind == "work":  # 휴무·휴가는 시각 패턴이 없어 출처를 붙이지 않는다.
        result["employees"] = sources
    return result


class ContractSchedulesIn(BaseModel):
    model_config = {"populate_by_name": True, "extra": "forbid"}
    date_from: date = Field(alias="from")
    date_to: date = Field(alias="to")
    employee_emails: list[str] = Field(default_factory=list, max_length=1000)
    overwrite: bool = False


def contract_schedule_pattern(payload):
    """Only explicit weekdays and clock ranges authorize automatic schedules."""
    daily = str(payload.get("daily_work_schedule") or "")
    pattern = {}
    clock = r"([0-2]\d:[0-5]\d)\s*[-~–]\s*(?:익일\s*)?([0-2]\d:[0-5]\d)"
    def entry(text, rest_text):
        match = re.search(clock, text)
        rest_text = re.split(r"[,)]|실근로", rest_text, maxsplit=1)[0]
        rest = re.search(r"(\d+)\s*분", rest_text)
        hours = re.search(r"(\d+(?:\.\d+)?)\s*시간", rest_text)
        if not match or not (rest or hours):
            return None
        try:
            start, end = time.fromisoformat(match[1]), time.fromisoformat(match[2])
            minutes = int(rest[1]) if rest else 0
            if hours:
                minutes += int(float(hours[1]) * 60)
            if not 0 <= minutes < 1440 or start == end:
                return None
            if attendance_worked_minutes(start, end, minutes) <= 0:
                return None
            return {"start_time": start.isoformat()[:5], "end_time": end.isoformat()[:5],
                    "break_minutes": minutes, "overnight": end < start}
        except (ValueError, HTTPException):
            return None
    for line in daily.splitlines():
        days = re.match(r"^\s*([월화수목금토일 ·,]+)\s+", line)
        value = entry(line, line.split("휴게", 1)[-1]) if "휴게" in line else None
        if days and value:
            for day in days[1]:
                if day in "월화수목금토일":
                    pattern["월화수목금토일".index(day)] = value
    if pattern:
        return pattern
    text = str(payload.get("work_time") or "")
    if any(word in daily + text for word in ("상호 협의", "해당 없음", "회차별")):
        return {}
    days_text = str(payload.get("work_days") or "")
    # Only an explicit parenthesized weekday list or a pure weekday list is accepted.
    days = re.search(r"\(([월화수목금토일 ·,]+)\)", days_text) or re.fullmatch(r"([월화수목금토일 ·,]+)", days_text)
    value = entry(text, str(payload.get("rest_time") or ""))
    if days and value:
        return {"월화수목금토일".index(d): value for d in days[1] if d in "월화수목금토일"}
    return {}


def work_pattern_fields(work_pattern):
    """근태설정(work_pattern)을 필드별로 읽는다. 못 읽는 필드만 비우고 나머지는 살린다.

    시작과 종료가 같으면 24시간 근무로 해석하지 않고 시각을 버리되 skipped_reason 으로 알린다.
    """
    setting = work_pattern if isinstance(work_pattern, dict) else {}
    try:
        days = sorted({int(day) for day in setting.get("weekdays") or [] if int(day) in range(7)})
    except (TypeError, ValueError):
        days = []
    clocks = {}
    for key in ("start_time", "end_time"):
        try:
            clocks[key] = time.fromisoformat(str(setting.get(key) or ""))
        except ValueError:
            clocks[key] = None
    reason = None
    if clocks["start_time"] is not None and clocks["start_time"] == clocks["end_time"]:
        clocks, reason = {"start_time": None, "end_time": None}, "work_pattern_start_equals_end"
    return {"weekdays": days, **clocks, "skipped_reason": reason}


def merge_schedule_fields(weekday, requested, suggested, setting):
    """하루치 시작·종료·휴게를 필드별로 요청 > 계약서 > 근태설정 순으로 고른다.

    suggested 는 contract_schedule_suggestion, setting 은 work_pattern_fields 의 결과다.
    반환은 (값, 필드별 출처, 건너뛴 사유). 채우지 못한 시각은 None 으로 남긴다.
    종료 < 시작은 익일 종료다. 근태설정에는 휴게가 없고, 근무시간 이상인 계약 휴게는 미상(None)으로 둔다.
    """
    contract = suggested["weekdays"].get(weekday)
    if contract is None:
        # 요일별 시각을 적은 계약은 적지 않은 요일에 그 시각을 빌려주지 않는다.
        contract = ({"break_minutes": suggested["default"].get("break_minutes")} if suggested["weekdays"]
                    else suggested["default"])
    value, sources = {}, {}
    for key in ("start_time", "end_time"):
        value[key] = requested.get(key)
        if value[key] is not None:
            sources[key] = "request"
        elif contract.get(key):
            value[key], sources[key] = time.fromisoformat(contract[key]), "contract"
        elif setting[key] is not None:
            value[key], sources[key] = setting[key], "work_pattern"
        elif setting["skipped_reason"]:
            return None, {}, setting["skipped_reason"]
    start, end, rest = value["start_time"], value["end_time"], requested.get("break_minutes")
    if rest is not None:
        sources["break_minutes"] = "request"
    else:
        rest = contract.get("break_minutes")
        if rest is not None and start is not None and end is not None and start != end \
                and rest >= attendance_worked_minutes(start, end, 0):
            rest = None
        if rest is not None:
            sources["break_minutes"] = "contract"
    value["break_minutes"] = rest
    return value, sources, None


CONTRACT_SCHEDULE_FIELDS = ("근무요일", "출근시각", "퇴근시각", "휴게시간", "계약기간")
_CONTRACT_CLOCK = re.compile(r"([0-2]\d:[0-5]\d)\s*[-~–]\s*(?:익일\s*)?([0-2]\d:[0-5]\d)")
_CONTRACT_WEEKDAYS = "월화수목금토일"


def _contract_clock_range(text):
    """First valid clock range such as '09:00~21:00' or '22:00~익일 10:00'."""
    for match in _CONTRACT_CLOCK.finditer(str(text or "")):
        try:
            start, end = time.fromisoformat(match[1]), time.fromisoformat(match[2])
        except ValueError:
            continue
        if start != end:
            return {"start_time": match[1], "end_time": match[2], "overnight": end < start}
    return None


def _contract_break_minutes(text, *, need_keyword=False):
    """Break length from 'N시간'/'N분' text. work_time also states worked hours, so it needs '휴게'."""
    text = str(text or "")
    if "휴게" in text:
        text = text.split("휴게", 1)[1]
    elif need_keyword:
        return None
    text = re.split(r"[,)]|실근로|제외|\n", text, maxsplit=1)[0]
    hours = re.search(r"(\d+(?:\.\d+)?)\s*시간", text)
    minutes = re.search(r"(\d+)\s*분", text)
    if not hours and not minutes:
        return None
    total = (round(float(hours[1]) * 60) if hours else 0) + (int(minutes[1]) if minutes else 0)
    return total if 0 <= total < 1440 else None


def _contract_period(terms):
    # start_date is required; an empty end_date means an open-ended contract (no fixed term).
    period = {}
    for key in ("start_date", "end_date"):
        try:
            period[key] = date.fromisoformat(str(terms.get(key) or "")[:10]).isoformat()
        except ValueError:
            period[key] = None
    period["open_ended"] = bool(period["start_date"]) and not str(terms.get("end_date") or "").strip()
    return period


def contract_schedule_suggestion(terms, pattern=None):
    """Prefill hints for the admin form. Weekdays are never invented: only explicit ones are returned.

    Returns (suggested, missing, filled). Unlike contract_schedule_pattern this keeps the parseable
    '1회 기준' clock range and break of freelancer (용역) contracts, whose workdays are truly missing.
    """
    terms = terms if isinstance(terms, dict) else {}
    pattern = contract_schedule_pattern(terms) if pattern is None else pattern
    daily, work_time = str(terms.get("daily_work_schedule") or ""), str(terms.get("work_time") or "")
    general_break = _contract_break_minutes(work_time, need_keyword=True)
    if general_break is None:
        general_break = _contract_break_minutes(terms.get("rest_time"))
    per_day, workdays = {}, set()
    for line in daily.splitlines():
        days = re.match(r"^\s*([월화수목금토일 ·,]+)\s+", line)
        if not days:
            continue
        indexes = [_CONTRACT_WEEKDAYS.index(d) for d in days[1] if d in _CONTRACT_WEEKDAYS]
        workdays.update(indexes)
        clock = _contract_clock_range(line)
        if clock:
            value = dict(clock, break_minutes=_contract_break_minutes(line) if "휴게" in line else None)
            per_day.update({index: dict(value) for index in indexes})
    for index, value in (pattern or {}).items():
        per_day[int(index)] = dict(value)
        workdays.add(int(index))
    freelancer = any(word in daily + work_time + str(terms.get("work_days") or "") for word in ("상호 협의", "해당 없음", "회차별"))
    days_text = str(terms.get("work_days") or "")
    listed = re.search(r"\(([월화수목금토일 ·,]+)\)", days_text) or re.fullmatch(r"([월화수목금토일 ·,]+)", days_text)
    if listed and not (freelancer and not per_day):
        workdays.update(_CONTRACT_WEEKDAYS.index(d) for d in listed[1] if d in _CONTRACT_WEEKDAYS)
    first = per_day[min(per_day)] if per_day else None
    clock = _contract_clock_range(work_time)
    default = dict(first or clock or {"start_time": None, "end_time": None, "overnight": False})
    default.setdefault("break_minutes", None)
    if default["break_minutes"] is None:
        default["break_minutes"] = general_break
    for value in per_day.values():
        if value.get("break_minutes") is None:
            value["break_minutes"] = general_break
    if not per_day and workdays and default["start_time"] and default["end_time"]:
        per_day = {index: dict(default) for index in workdays}
    period = _contract_period(terms)
    filled = {
        "근무요일": bool(workdays),
        "출근시각": bool(default["start_time"]),
        "퇴근시각": bool(default["end_time"]),
        "휴게시간": default["break_minutes"] is not None and all(v.get("break_minutes") is not None for v in per_day.values()),
        "계약기간": bool(period["start_date"] and (period["end_date"] or period["open_ended"])),
    }
    suggested = {"workdays": sorted(workdays), "weekdays": {k: per_day[k] for k in sorted(per_day)}, "default": default}
    return suggested, [field for field in CONTRACT_SCHEDULE_FIELDS if not filled[field]], filled


CONTRACT_SCHEDULE_SQL = """
SELECT DISTINCT ON (lower(employee_email)) * FROM yeoljeong_contracts
WHERE tenant_id=$1::uuid AND business_id=$2 AND status='signed' AND deleted_at IS NULL
 AND (cardinality($3::text[])=0 OR lower(employee_email)=ANY($3::text[]))
ORDER BY lower(employee_email), signed_at DESC NULLS LAST, updated_at DESC, id DESC
LIMIT 1001
"""


async def _contract_schedules(business_id, payload, user, *, apply=False):
    _require_attendance_admin(user)
    await _schedule_business(user, business_id)
    if payload.date_to < payload.date_from or (payload.date_to-payload.date_from).days > 61:
        raise HTTPException(422, "계약 일정 기간은 최대 62일입니다")
    connection = await upload_svc._connect()
    try:
        async with connection.transaction():
            contracts = await connection.fetch(CONTRACT_SCHEDULE_SQL, str(upload_svc._tenant(user)),
                business_id, [email.strip().lower() for email in payload.employee_emails])
            if len(contracts) > 1000:
                raise HTTPException(422, "직원을 선택해 범위를 줄이세요")
            if apply:
                await assert_month_open(connection, business_id)
                await _lock_schedule_employees(connection, business_id,
                                               [row["employee_email"] for row in contracts])
            existing = await connection.fetch("""SELECT employee_email,work_date FROM yeoljeong_work_schedules
                WHERE business_id=$1 AND deleted_at IS NULL AND work_date BETWEEN $2 AND $3""",
                business_id, payload.date_from, payload.date_to)
            keys = {_schedule_record_key(dict(row)) for row in existing}
            results, total = [], 0
            employees = await run_in_threadpool(finance_svc._read_hr, "employee_join_requests", user)
            for row in contracts:
                contract = dict(row)
                terms = _schedule_json(contract.get("contract_payload"))
                matches = [employee for employee in employees
                           if finance_svc._row_in_business(employee, business_id)
                           and finance_svc._contract_belongs_to({**terms, **contract}, employee_email=str(employee.get("email") or "").lower(),
                                                               employee_request_id=str(employee.get("id") or ""))]
                pattern = contract_schedule_pattern(terms)
                suggested, missing, filled = contract_schedule_suggestion(terms, pattern)
                source, skipped_reason = None, None
                if pattern:
                    source = _pattern_source({field: {"contract"} for field in
                                              ("weekdays", "start_time", "end_time", "break_minutes")})
                else:
                    setting = work_pattern_fields(_saved_work_pattern(matches))
                    day_source = "contract" if suggested["workdays"] else "work_pattern"
                    fallback, used = {}, {}
                    for weekday in suggested["workdays"] or setting["weekdays"]:
                        value, origin, reason = merge_schedule_fields(weekday, {}, suggested, setting)
                        if reason:
                            skipped_reason = reason
                            continue
                        origin = {"weekdays": day_source, **origin}
                        # 근태설정이 보탠 것이 없으면 계약서 단독 판정(자동 생성 안 함)을 바꾸지 않는다.
                        if value["start_time"] is None or value["end_time"] is None \
                                or "work_pattern" not in origin.values():
                            continue
                        fallback[weekday] = {"start_time": value["start_time"].isoformat()[:5],
                                             "end_time": value["end_time"].isoformat()[:5],
                                             "break_minutes": value["break_minutes"],
                                             "overnight": value["end_time"] < value["start_time"]}
                        for field, name in origin.items():
                            used.setdefault(field, set()).add(name)
                    if fallback:
                        pattern = {day: {**v, "break_minutes": v["break_minutes"] or 0} for day, v in fallback.items()}
                        source = _pattern_source(used)
                        # 화면 양식은 suggested 로 미리 채운다. missing·filled_from_contract 는 계약서 기준 그대로 둔다.
                        suggested = {"workdays": sorted(fallback), "weekdays": fallback,
                                     "default": dict(fallback[min(fallback)])}
                result = {"employee_email": contract["employee_email"], "employee_name": contract.get("employee_name", ""),
                    "contract_type": contract.get("contract_type"), "pattern": pattern, "pattern_source": source,
                    "basis": "\n".join(str(terms.get(k) or "") for k in ("daily_work_schedule", "work_days", "work_time", "rest_time")),
                    "created": 0, "updated": 0, "skipped": 0, "unparseable": int(not bool(pattern)), "schedules": [],
                    "reason": ("근태설정의 시작·종료 시각이 같아 건너뛰었습니다 — 근태설정을 고치세요" if skipped_reason
                               else "계약서에 없는 값은 근태설정을 기본으로 채웠습니다" if pattern and "work_pattern" in source.values()
                               else "" if pattern else "계약서에 고정 근무일 없음(용역·상호 협의) — 직접 등록"),
                    "suggested": suggested, "missing": missing, "filled_from_contract": filled,
                    "contract_period": _contract_period(terms)}
                if skipped_reason:
                    result["skipped_reason"] = skipped_reason
                try:
                    start = max(payload.date_from, date.fromisoformat(str(terms.get("start_date") or payload.date_from)[:10]))
                    end = min(payload.date_to, date.fromisoformat(str(terms.get("end_date") or payload.date_to)[:10]))
                except ValueError:
                    result.update(unparseable=1, reason="계약 기간을 확인하세요 — 직접 등록", pattern_source=None)
                    pattern = {}
                if pattern:
                    for offset in range(max(0, (end-start).days+1)):
                        day = start + timedelta(days=offset)
                        if matches and not any(finance_svc.employee_work_date_allowed(employee, day) for employee in matches):
                            result["skipped"] += 1
                            continue
                        if day.weekday() not in pattern:
                            continue
                        value = pattern[day.weekday()]
                        item = WorkScheduleIn(employee_email=contract["employee_email"],
                            employee_name=contract.get("employee_name") or "", branch=contract.get("branch") or "",
                            work_date=day, **{k:v for k,v in value.items() if k != "overnight"},
                            memo=("근태설정 기준(work_pattern)" if "work_pattern" in source.values()
                                  else f"계약서 기준(서명일 {str(contract.get('signed_at') or '')[:10]})"))
                        total += 1
                        if total > 1000:
                            raise HTTPException(422, "계약 일정은 최대 1,000행입니다")
                        exists = _schedule_record_key(item.model_dump()) in keys
                        if exists and not payload.overwrite:
                            result["skipped"] += 1
                            continue
                        saved = await _save_work_schedule(connection, business_id, item, user,
                            preserve_existing=not payload.overwrite) if apply else item.model_dump(mode="json")
                        if saved is None:
                            result["skipped"] += 1
                        else:
                            result["updated" if exists else "created"] += 1
                            result["schedules"].append(saved)
                results.append(result)
            return {"employees": results, "applied": apply}
    finally:
        await connection.close()


@router.get("/{business_id}/attendance/schedules/from-contracts")
async def preview_contract_schedules(business_id: str, date_from: date = Query(alias="from"),
    date_to: date = Query(alias="to"), current_user: dict[str, Any] = Depends(get_current_user)):
    return await _contract_schedules(business_id, ContractSchedulesIn(date_from=date_from, date_to=date_to), current_user)


@router.post("/{business_id}/attendance/schedules/from-contracts")
async def apply_contract_schedules(business_id: str, payload: ContractSchedulesIn,
    current_user: dict[str, Any] = Depends(get_current_user)):
    return await _contract_schedules(business_id, payload, current_user, apply=True)


@router.put("/{business_id}/attendance/schedules/{schedule_id}")
async def update_work_schedule(business_id: str, schedule_id: str, payload: WorkScheduleIn,
                               current_user: dict[str, Any] = Depends(get_current_user)):
    return {"schedule": (await _write_work_schedules(business_id, [payload], current_user, schedule_id))[0]}


@router.delete("/{business_id}/attendance/schedules/{schedule_id}")
async def delete_work_schedule(business_id: str, schedule_id: str,
                               current_user: dict[str, Any] = Depends(get_current_user)):
    _require_attendance_admin(current_user)
    await _schedule_business(current_user, business_id)
    connection = await upload_svc._connect()
    try:
        async with connection.transaction():
            await assert_month_open(connection, business_id)
            old_day = await connection.fetchval("SELECT work_date FROM yeoljeong_work_schedules WHERE business_id=$1 AND id=$2 AND deleted_at IS NULL", business_id, schedule_id)
            await assert_month_open(connection, business_id, old_day)
            row = await connection.fetchrow("""UPDATE yeoljeong_work_schedules
                SET deleted_at=now(),updated_at=now()
                WHERE business_id=$1 AND id=$2 AND deleted_at IS NULL RETURNING id""", business_id, schedule_id)
            if row is None:
                raise HTTPException(403, "현재 사업자의 근무표가 아닙니다")
            await _attendance_audit(connection, business_id, current_user, "attendance.schedule.delete", schedule_id, {})
    finally:
        await connection.close()
    return {"deleted": True, "id": schedule_id}


@router.post("/{business_id}/attendance/records", status_code=201)
async def create_attendance_record(
    business_id: str,
    payload: AttendanceRecordIn,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    _require_attendance_admin(current_user)
    business = await _business(current_user, business_id)
    values = _attendance_values(business_id, payload)
    connection = await upload_svc._connect()
    try:
        async with connection.transaction():
            await assert_month_open(connection, business_id, payload.work_date)
            # 같은 키의 soft delete 행이 있으면 되살린다. 살아 있는 행과 겹치면 409.
            row = await connection.fetchrow(
                f"""INSERT INTO yeoljeong_attendance_records
                      (business_id,employee_email,employee_email_masked,employee_name,branch,
                       work_date,start_at,end_at,break_minutes,worked_minutes,hourly_wage,
                       source,status,memo,created_by,night_minutes)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,'manual',$12,$13,$14,$15)
                    ON CONFLICT (employee_email,business_id,work_date,start_at) DO UPDATE SET
                      employee_email_masked=EXCLUDED.employee_email_masked,
                      employee_name=EXCLUDED.employee_name, branch=EXCLUDED.branch,
                      end_at=EXCLUDED.end_at, break_minutes=EXCLUDED.break_minutes,
                      worked_minutes=EXCLUDED.worked_minutes, night_minutes=EXCLUDED.night_minutes,
                      hourly_wage=EXCLUDED.hourly_wage, source='manual', status=EXCLUDED.status, memo=EXCLUDED.memo,
                      created_by=EXCLUDED.created_by, confirmed_by='', confirmed_at=NULL,
                      created_at=now(), updated_at=now(), deleted_at=NULL
                    WHERE yeoljeong_attendance_records.deleted_at IS NOT NULL
                      AND yeoljeong_attendance_records.business_id=EXCLUDED.business_id
                    RETURNING {ATTENDANCE_COLUMNS}""",
                business_id, values["employee_email"], values["employee_email_masked"],
                values["employee_name"], values["branch"], values["work_date"],
                values["start_at"], values["end_at"], values["break_minutes"],
                values["worked_minutes"], values["hourly_wage"], values["status"],
                values["memo"], upload_svc._actor(current_user), values["night_minutes"],
            )
            if row is None:
                raise HTTPException(status_code=409, detail="같은 직원·근무일·시작시각 근태가 이미 있습니다")
            await _attendance_audit(connection, business_id, current_user, "attendance.create",
                                    str(row["id"]), dict(row))
            await _recompute_attendance_week(connection, business_id, values["employee_email"],
                                             values["work_date"])
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(status_code=409, detail="같은 직원·근무일·시작시각 근태가 이미 있습니다") from exc
    finally:
        await connection.close()
    return _attendance_response(business, row)


@router.get("/{business_id}/attendance/records/{record_id}")
async def get_attendance_record(
    business_id: str,
    record_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    business = await _business(current_user, business_id)
    own_email = _require_route_read(current_user, "attendance")
    if own_email == "":
        raise HTTPException(status_code=404, detail="현재 사업자의 근태를 찾을 수 없습니다")
    owner_filter = "" if own_email is None else " AND lower(employee_email)=$3"
    args = (record_id, business_id) if own_email is None else (record_id, business_id, own_email)
    connection = await upload_svc._connect()
    try:
        row = await connection.fetchrow(
            f"""SELECT {ATTENDANCE_COLUMNS} FROM yeoljeong_attendance_records
                 WHERE id=$1 AND business_id=$2 AND deleted_at IS NULL{owner_filter}""",
            *args,
        )
    finally:
        await connection.close()
    if row is None:
        raise HTTPException(status_code=404, detail="현재 사업자의 근태를 찾을 수 없습니다")
    return {**_attendance_response(business, row), "route": "attendance"}


@router.put("/{business_id}/attendance/records/{record_id}")
async def update_attendance_record(
    business_id: str,
    record_id: str,
    payload: AttendanceRecordIn,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    _require_attendance_admin(current_user)
    business = await _business(current_user, business_id)
    values = _attendance_values(business_id, payload)
    connection = await upload_svc._connect()
    try:
        async with connection.transaction():
            await assert_month_open(connection, business_id, payload.work_date)
            # 직원·근무일이 바뀔 수 있어 변경 전 주도 다시 집계해야 한다.
            previous = await connection.fetchrow(
                """SELECT employee_email,work_date FROM yeoljeong_attendance_records
                    WHERE id=$1 AND business_id=$2 AND deleted_at IS NULL FOR UPDATE""",
                record_id, business_id,
            )
            if previous is None:
                raise HTTPException(status_code=404, detail="현재 사업자의 근태를 찾을 수 없습니다")
            await assert_month_open(connection, business_id, previous["work_date"], payload.work_date)
            row = await connection.fetchrow(
                f"""UPDATE yeoljeong_attendance_records SET
                      employee_email=$3, employee_email_masked=$4, employee_name=$5, branch=$6,
                      work_date=$7, start_at=$8, end_at=$9, break_minutes=$10,
                      worked_minutes=$11, hourly_wage=$12, status=$13, memo=$14,
                      night_minutes=$15, updated_at=now()
                    WHERE id=$1 AND business_id=$2 AND deleted_at IS NULL
                    RETURNING {ATTENDANCE_COLUMNS}""",
                record_id, business_id, values["employee_email"], values["employee_email_masked"],
                values["employee_name"], values["branch"], values["work_date"],
                values["start_at"], values["end_at"], values["break_minutes"],
                values["worked_minutes"], values["hourly_wage"], values["status"], values["memo"],
                values["night_minutes"],
            )
            if row is None:
                raise HTTPException(status_code=404, detail="현재 사업자의 근태를 찾을 수 없습니다")
            await _attendance_audit(connection, business_id, current_user, "attendance.update",
                                    record_id, dict(row))
            targets = {(values["employee_email"], attendance_week_start(values["work_date"])):
                       values["work_date"]}
            targets.setdefault((previous["employee_email"], attendance_week_start(previous["work_date"])),
                               previous["work_date"])
            for (email, _week_start), day in targets.items():
                await _recompute_attendance_week(connection, business_id, email, day)
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(status_code=409, detail="같은 직원·근무일·시작시각 근태가 이미 있습니다") from exc
    finally:
        await connection.close()
    return _attendance_response(business, row)


@router.delete("/{business_id}/attendance/records/{record_id}")
async def delete_attendance_record(
    business_id: str,
    record_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    _require_attendance_admin(current_user)
    await _business(current_user, business_id)
    connection = await upload_svc._connect()
    try:
        async with connection.transaction():
            await assert_month_open(connection, business_id)
            old_day = await connection.fetchval("SELECT work_date FROM yeoljeong_attendance_records WHERE business_id=$1 AND id=$2 AND deleted_at IS NULL", business_id, record_id)
            await assert_month_open(connection, business_id, old_day)
            # 물리 삭제하지 않는다 — 급여 산정 근거가 되므로 이력을 남긴다.
            deleted = await connection.fetchrow(
                """UPDATE yeoljeong_attendance_records SET deleted_at=now(), updated_at=now()
                    WHERE id=$1 AND business_id=$2 AND deleted_at IS NULL
                    RETURNING id,employee_email,work_date""",
                record_id, business_id,
            )
            if deleted is None:
                raise HTTPException(status_code=404, detail="현재 사업자의 근태를 찾을 수 없습니다")
            await _attendance_audit(connection, business_id, current_user, "attendance.delete",
                                    record_id, {"id": record_id})
            await _recompute_attendance_week(connection, business_id, deleted["employee_email"],
                                             deleted["work_date"])
    finally:
        await connection.close()
    return {"deleted": True, "id": record_id}


# ── 결근·복원 (서버 판정) ───────────────────────────────────────────────────
# 화면은 기록 ID·동료 기록을 판정하지 않는다. (business_id, employee_email, work_date) 로
# 이 함수가 DB 를 직접 읽어 한 트랜잭션에서 판정한다. 다른 직원 기록은 SQL 조건에서 배제된다.
ABSENCE_DAY_ROWS_SQL = (
    f"SELECT {ATTENDANCE_JUDGMENT_COLUMNS} FROM yeoljeong_attendance_records a"
    " WHERE a.business_id=$1 AND lower(a.employee_email)=$2 AND a.work_date=$3 AND a.deleted_at IS NULL"
    " ORDER BY a.start_at,a.id FOR UPDATE"
)
ABSENCE_SCHEDULE_DAY_SQL = (
    "SELECT * FROM yeoljeong_work_schedules WHERE business_id=$1 AND lower(employee_email)=$2"
    " AND work_date=$3 AND deleted_at IS NULL LIMIT 1"
)
ABSENCE_EMPLOYEE_SQL = (
    "SELECT employee_email,employee_name,branch FROM yeoljeong_work_schedules"
    " WHERE business_id=$1 AND lower(employee_email)=$2 AND deleted_at IS NULL"
    " ORDER BY work_date DESC LIMIT 1"
)
# 근무표에 없는 직원은 직원 목록(승인된 합류 요청)에서 확인한다. 과거 근태 기록은 직원 증거로 쓰지 않는다.
ABSENCE_EMPLOYEE_ROSTER_SQL = (
    "SELECT employee_email,employee_name,branch FROM yeoljeong_employee_join_requests"
    " WHERE business_id=$1 AND lower(employee_email)=$2 AND status='approved' AND deleted_at IS NULL"
    " ORDER BY requested_at DESC LIMIT 1"
)
# 같은 (사업자, 직원, 날짜) 요청을 트랜잭션 끝까지 직렬화한다. 행이 없는 날은 FOR UPDATE 가 잠글 대상이 없어서 필요하다.
ABSENCE_DAY_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))"
ABSENCE_SLOTS_SQL = (
    "SELECT start_at FROM yeoljeong_attendance_records WHERE lower(employee_email)=$1 AND work_date=$2"
)
# $3 = 행의 created_at. 같은 ID 는 soft delete 후 되살아날 수 있어(created_at 이 갱신된다)
# 현재 수명주기(created_at 이후)의 감사만 판정에 쓴다.
ABSENCE_AUDITS_SQL = (
    "SELECT action,details,created_at FROM yeoljeong_audit_logs WHERE business_id=$1 AND resource_type='attendance'"
    " AND resource_id=$2 AND created_at>=$3"
    " AND action IN (" + ",".join(f"'{a}'" for a in (*attendance_default.RESTORE_SOURCE_ACTIONS, "attendance.absence.mark")) + ")"
    " ORDER BY created_at,id"
)
_ABSENCE_INSERT_SQL = (
    "INSERT INTO yeoljeong_attendance_records"
    " (business_id,employee_email,employee_email_masked,employee_name,branch,work_date,start_at,end_at,"
    "break_minutes,worked_minutes,hourly_wage,source,status,memo,created_by,night_minutes)"
    " VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,0,'manual',$11,$12,$13,0)"
    " RETURNING id"
)
# '출근으로 처리' 는 근무표 시각에 실제 기록을 둔다. 같은 키(이메일·사업자·날짜·시작시각)에 soft delete 행이
# 있으면 기존 POST 처럼 되살리고(created_at=now() — 새 수명주기), 살아 있는 행과 겹치면 행을 돌려주지 않는다.
# 지워진 행에 출퇴근 타각 증거(check_in_at·check_out_at·source='pwa')가 있으면 되살리지 않는다 — 위치 증거를
# 덮어쓰지 않고, 남은 타각이 '퇴근누락' 판정·급여 초안 incomplete 를 만들지 않게 409 로 멈춘다.
_ABSENCE_PRESENT_UPSERT_SQL = (
    "INSERT INTO yeoljeong_attendance_records"
    " (business_id,employee_email,employee_email_masked,employee_name,branch,work_date,start_at,end_at,"
    "break_minutes,worked_minutes,hourly_wage,source,status,memo,created_by,night_minutes)"
    " VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,0,'manual',$11,$12,$13,0)"
    " ON CONFLICT (employee_email,business_id,work_date,start_at) DO UPDATE SET"
    " employee_email_masked=EXCLUDED.employee_email_masked, employee_name=EXCLUDED.employee_name,"
    " branch=EXCLUDED.branch, end_at=EXCLUDED.end_at, break_minutes=EXCLUDED.break_minutes,"
    " worked_minutes=EXCLUDED.worked_minutes, night_minutes=0, hourly_wage=0, source='manual',"
    " status=EXCLUDED.status, memo=EXCLUDED.memo, created_by=EXCLUDED.created_by, confirmed_by='',"
    " confirmed_at=NULL, created_at=now(), updated_at=now(), deleted_at=NULL"
    " WHERE yeoljeong_attendance_records.deleted_at IS NOT NULL"
    " AND yeoljeong_attendance_records.business_id=EXCLUDED.business_id"
    " AND yeoljeong_attendance_records.check_in_at IS NULL AND yeoljeong_attendance_records.check_out_at IS NULL"
    " AND yeoljeong_attendance_records.source IS DISTINCT FROM 'pwa'"
    " RETURNING id"
)
ABSENCE_PRESENT_SLOT_TAKEN_DETAIL = "같은 시각에 다른 근태 기록이 있습니다. 근태 기록 수정에서 처리하세요"
ABSENCE_ACTIONS = ("mark-absent", "restore-present", "mark-present")


class AttendanceAbsenceIn(BaseModel):
    model_config = {"extra": "forbid"}
    employee_email: str = Field(min_length=3, max_length=320)
    work_date: str
    action: Literal["mark-absent", "restore-present", "mark-present"]


def _absence_judgment(schedule, rows, last_work_date):
    """처리 후 그날의 judgment·action_record. 목록 API 와 같은 함수를 쓴다."""
    # 일반 반려도 판정 입력에 넣는다 — blocks_default_present 가 '확인필요'로 막아야 급여 초안과 화면이 같다.
    visible = [dict(r) for r in rows]
    judgment = None
    if schedule is not None:  # list_work_schedules 와 같은 호출 형태(스케줄, 실제 기록 목록)
        judgment = attendance_schedule_judgment(dict(schedule), visible, last_work_date=last_work_date)
    return {"judgment": judgment, "action_record": _schedule_action_record(visible)}


async def apply_attendance_absence(connection, business_id: str, user: dict[str, Any], email: str,
                                   day: date, action: str, last_work_date=None) -> dict[str, Any]:
    """결근·복원 판정과 반영. 호출자가 트랜잭션을 연다."""
    await assert_month_open(connection, business_id, day)
    email = email.strip().lower()
    employee = await connection.fetchrow(ABSENCE_EMPLOYEE_SQL, business_id, email) \
        or await connection.fetchrow(ABSENCE_EMPLOYEE_ROSTER_SQL, business_id, email)
    if employee is None:
        raise HTTPException(status_code=404, detail="근무표·직원 목록에 없는 직원입니다")
    stored_email = str(employee["employee_email"]).strip().lower()
    await connection.execute(ABSENCE_DAY_LOCK_SQL, f"absence|{business_id}|{stored_email}|{day}")
    schedule = await connection.fetchrow(ABSENCE_SCHEDULE_DAY_SQL, business_id, stored_email, day)
    if schedule is None and last_work_date and day > date.fromisoformat(str(last_work_date)[:10]):
        raise HTTPException(status_code=400, detail="마지막 근무일 이후에는 처리할 수 없습니다")
    rows = [dict(r) for r in await connection.fetch(ABSENCE_DAY_ROWS_SQL, business_id, stored_email, day)]
    absence_rows = [r for r in rows if attendance_default.is_manual_absence(r)]
    changes: list[dict[str, Any]] = []
    actor = upload_svc._actor(user)

    async def classify(row):
        # 현재 수명주기(행 created_at 이후)의 감사만 쓴다.
        audits = [dict(a) for a in await connection.fetch(
            ABSENCE_AUDITS_SQL, business_id, str(row["id"]), row.get("created_at"))]
        return attendance_default.classify_absence_row(row, audits), audits

    if action == "mark-absent":
        if not absence_rows:  # 멱등 — 이미 표지가 있으면 만들지 않는다
            taken = {str(r["start_at"])[:5] for r in await connection.fetch(ABSENCE_SLOTS_SQL, stored_email, day)}
            base = (schedule["start_time"] if schedule is not None else time(9, 0))
            minute = base.hour * 60 + base.minute
            for step in range(1440):
                slot = time(((minute + step) % 1440) // 60, ((minute + step) % 1440) % 60)
                if slot.strftime("%H:%M") not in taken:
                    break
            else:
                raise HTTPException(status_code=409, detail="결근 표지를 둘 시각이 없습니다")
            local, _, domain = stored_email.partition("@")
            new_id = await connection.fetchval(
                _ABSENCE_INSERT_SQL, business_id, stored_email, f"{local[:1]}***@{domain}",
                employee["employee_name"], employee["branch"] or "", day, slot, slot, 0,
                0, "rejected", attendance_default.MANUAL_ABSENCE_MEMO, actor)
            changes.append({"id": str(new_id), "kind": attendance_default.MARKER_KIND, "result": "inserted"})
            await _attendance_audit(connection, business_id, user, "attendance.absence.mark", str(new_id),
                                    {"kind": "absence_marker", "work_date": str(day), "employee_email": stored_email})
    elif action == "restore-present" or (action == "mark-present" and absence_rows):
        plans = []
        for row in absence_rows:  # 먼저 전부 판정한다 — 하나라도 복원할 수 없으면 아무것도 바꾸지 않는다
            kind, audits = await classify(row)
            prev = None
            if kind != attendance_default.MARKER_KIND:
                prev = attendance_default.previous_values_before_absence(audits)
                if prev is None:  # 직전 상태를 추측하지 않는다 (트랜잭션 롤백 → 행 불변)
                    raise HTTPException(status_code=409, detail=attendance_default.PREVIOUS_UNKNOWN_DETAIL)
            plans.append((row, kind, prev))
        for row, kind, prev in plans:
            if kind == attendance_default.MARKER_KIND:  # 표지: approved 로 바꾸지 않고 지운다
                await connection.execute(
                    "UPDATE yeoljeong_attendance_records SET deleted_at=now(),updated_at=now()"
                    " WHERE id=$1 AND business_id=$2 AND deleted_at IS NULL", row["id"], business_id)
                changes.append({"id": str(row["id"]), "kind": kind, "result": "soft_deleted"})
            else:  # 실제 기록: 삭제하지 않고 결근 직전 값으로 되돌린다
                await connection.execute(
                    "UPDATE yeoljeong_attendance_records SET status=$3,memo=$4,updated_at=now()"
                    " WHERE id=$1 AND business_id=$2 AND deleted_at IS NULL",
                    row["id"], business_id, prev["status"], prev["memo"])
                changes.append({"id": str(row["id"]), "kind": kind, "result": "restored", **prev})
    if (action == "mark-present" and not absence_rows) or (
            schedule is None and action in ("mark-present", "restore-present")):
        present_rows = [dict(r) for r in await connection.fetch(
            ABSENCE_DAY_ROWS_SQL, business_id, stored_email, day)]
        if not any(r["status"] != "rejected" for r in present_rows):  # 이미 정상 기록이 있으면 그대로(멱등)
            start = schedule["start_time"] if schedule is not None else time(9, 0)
            end = schedule["end_time"] if schedule is not None else time(18, 0)
            brk = int(schedule["break_minutes"] or 0) if schedule is not None else 0
            local, _, domain = stored_email.partition("@")
            new_id = await connection.fetchval(
                _ABSENCE_PRESENT_UPSERT_SQL, business_id, stored_email, f"{local[:1]}***@{domain}", employee["employee_name"],
                employee["branch"] or "", day, start, end, brk,
                attendance_worked_minutes(start, end, brk), "approved", attendance_default.PRESENT_MEMO, actor)
            if new_id is None:  # 같은 시각에 살아 있는 다른 기록(예: 일반 반려) — 덮어쓰지 않는다
                raise HTTPException(status_code=409, detail=ABSENCE_PRESENT_SLOT_TAKEN_DETAIL)
            changes.append({"id": str(new_id), "kind": attendance_default.REAL_KIND, "result": "inserted"})
    # 요청마다 attendance.absence.* 감사 1건. 변경이 없던 요청(멱등 재시도·복원할 결근 없음)도 남긴다.
    # 표지를 새로 만든 mark-absent 는 위에서 남긴 attendance.absence.mark 한 건이 그 감사다.
    if not (action == "mark-absent" and changes):
        if action == "mark-absent":
            audit_action = "attendance.absence.noop"
        else:
            audit_action = "attendance.absence.restore" if absence_rows else "attendance.absence.present"
        target = str(changes[0]["id"]) if changes else (str(absence_rows[0]["id"]) if absence_rows else f"{stored_email}:{day}")
        details = {"action": action, "employee_email": stored_email, "work_date": str(day), "changes": changes}
        if action == "mark-present" and audit_action == "attendance.absence.present" and changes:
            # 서버가 만든 기록의 첫 상태 — 나중에 결근으로 바꿨다가 복원할 때 직전 상태로 쓰인다
            details.update(status="approved", memo=attendance_default.PRESENT_MEMO)
        await _attendance_audit(connection, business_id, user, audit_action, target, details)
    await _recompute_attendance_week(connection, business_id, stored_email, day)
    after = [dict(r) for r in await connection.fetch(ABSENCE_DAY_ROWS_SQL, business_id, stored_email, day)]
    return {"changes": changes, **_absence_judgment(schedule, after, last_work_date)}


@router.post("/{business_id}/attendance/absence")
async def set_attendance_absence(
    business_id: str,
    payload: AttendanceAbsenceIn,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    _require_attendance_admin(current_user)
    await _business(current_user, business_id)
    day = _attendance_filter_date(payload.work_date, "work_date")
    if day is None:
        raise HTTPException(status_code=400, detail="근무일이 필요합니다")
    email = payload.employee_email.strip().lower()
    try:
        last_dates = await run_in_threadpool(finance_svc.separated_last_work_dates, current_user, business_id)
    except Exception as exc:
        raise HTTPException(503, "직원 퇴사 정보를 읽을 수 없어 근태를 판정하지 못했습니다. 다시 시도하세요") from exc
    connection = await upload_svc._connect()
    try:
        async with connection.transaction():
            result = await apply_attendance_absence(connection, business_id, current_user, email, day,
                                                    payload.action, last_dates.get(email))
    finally:
        await connection.close()
    return _json_value(result)


# ── PWA 출퇴근 (직원 본인) ──────────────────────────────────────────────────
# 버튼을 누른 순간의 위치 1점만 받는다. 연속 추적·오프라인 큐잉은 하지 않는다.
# 신원은 로그인 세션에서만 가져온다 — 본문의 employee_email 은 모델이 버린다.
# 관리자 대리 타각은 이 경로로 허용하지 않는다(관리자는 수기 입력 경로를 쓴다).
#
# 반경: CEO 결정 D1(2026-09-30, docs/prd/20260930_OBYS_ATTENDANCE_PWA_GPS_PRD.md §8.1)
# "매장 반경 50m 안", 정확도 여유 없음. 지점별 geofence_radius_m 이 있으면 그 값을
# 쓰되 상한을 넘지 않는다. 정확도(오차)가 반경보다 크면 안/밖을 판정하지 않는다.
#
# 퇴근 전 행: 운영 스키마의 end_at 이 NOT NULL 일 수 있어(확인 불가) 출근 시
# end_at=start_at, worked_minutes=0 으로 두고 check_out_at IS NULL 을 "근무 중" 표지로 쓴다.
GEOFENCE_DEFAULT_RADIUS_M = 50
GEOFENCE_MIN_RADIUS_M = 30
GEOFENCE_MAX_RADIUS_M = 50
GEOFENCE_RESULTS = frozenset({"inside", "outside", "unknown"})
ATTENDANCE_SOURCES = frozenset({"manual", "pwa"})
CLOCK_OPEN_WINDOW = timedelta(hours=24)  # 퇴근은 24시간 안의 열린 출근에만 붙는다
CLOCK_CONSENT_ACTIONS = ("attendance.consent", "attendance.consent_withdraw")
_KST = ZoneInfo("Asia/Seoul")
_EARTH_RADIUS_M = 6_371_008.8

# 직원 본인에게 돌려주는 열 — 좌표 원본·기기 정보는 넣지 않는다.
ATTENDANCE_CLOCK_COLUMNS = (
    ATTENDANCE_COLUMNS + ",source,check_in_at,check_out_at,check_in_accuracy_m,"
    "check_out_accuracy_m,check_in_distance_m,check_out_distance_m,geofence_result,"
    "location_consent_at"
)
# 관리자 위치 조회 전용 — 좌표 원본 포함.
ATTENDANCE_LOCATION_COLUMNS = (
    ATTENDANCE_CLOCK_COLUMNS + ",employee_email_masked,check_in_lat,check_in_lng,"
    "check_out_lat,check_out_lng,device_info"
)
_CLOCK_PRIVATE_KEYS = frozenset(
    {"employee_email", "check_in_lat", "check_in_lng", "check_out_lat", "check_out_lng", "device_info"}
)
_BRANCH_GEOFENCE_SQL = (
    "SELECT id,name,latitude,longitude,geofence_radius_m FROM yeoljeong_branches"
    " WHERE business_id=$1 AND deleted_at IS NULL ORDER BY sort_order,id"
)


class AttendanceClockIn(BaseModel):
    # employee_email·status 등 본문의 신원·판정 값은 받지 않고 버린다.
    model_config = {"extra": "ignore"}
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    accuracy_m: float | None = Field(default=None, ge=0, le=1_000_000)
    device_info: str = Field(default="", max_length=300)
    location_consent: bool = False
    branch_id: str = Field(default="", max_length=64)
    trigger: Literal["manual", "auto_open"] = "manual"
    action: Literal["check_in", "check_out"] = "check_in"


class AttendanceConsentIn(BaseModel):
    model_config = {"extra": "forbid"}
    agree: bool


class BranchGeofenceIn(BaseModel):
    model_config = {"extra": "forbid"}
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    radius_m: int | None = None


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2)
    return 2 * _EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def geofence_radius_m(branch: dict[str, Any] | None) -> int:
    value = (branch or {}).get("geofence_radius_m")
    if value is None or int(value) <= 0:
        return GEOFENCE_DEFAULT_RADIUS_M
    return min(int(value), GEOFENCE_MAX_RADIUS_M)


def judge_geofence(*, consent: bool, latitude: float | None, longitude: float | None,
                   accuracy_m: float | None, branch: dict[str, Any] | None) -> dict[str, Any]:
    """위치는 보조 증거다. 반경 안이어도 최종 근태는 관리자 확인 대기다."""
    radius = geofence_radius_m(branch)
    verdict: dict[str, Any] = {
        "result": "unknown", "status": "pending", "radius_m": radius,
        "distance_m": None, "accuracy_m": None, "latitude": None, "longitude": None,
    }
    if not consent:
        return {**verdict, "reason": "위치정보 미동의 — 위치 미수집"}
    has_coords = latitude is not None and longitude is not None
    accuracy = None if accuracy_m is None else math.ceil(accuracy_m)
    if has_coords:
        verdict.update(latitude=latitude, longitude=longitude, accuracy_m=accuracy)
    if not branch or branch.get("latitude") is None or branch.get("longitude") is None:
        return {**verdict, "reason": "지점 좌표 미등록 — 관리자 확인 필요"}
    if not has_coords:
        return {**verdict, "reason": "위치 측정 실패(권한 거부·시간 초과)"}
    # 올림: 반경 경계에서 "안" 쪽으로 반올림하지 않는다.
    distance = math.ceil(haversine_m(latitude, longitude,
                                     float(branch["latitude"]), float(branch["longitude"])))
    verdict["distance_m"] = distance
    if accuracy is None:
        return {**verdict, "reason": f"GPS 정확도 정보 없음 — 매장에서 {distance}m"}
    if accuracy > radius:
        return {**verdict, "reason": f"GPS 오차 {accuracy}m 가 반경 {radius}m 보다 큼 — 판정 불가"}
    if distance <= radius:
        return {**verdict, "result": "inside", "status": "pending",
                "reason": f"매장에서 {distance}m (반경 {radius}m 안) — 관리자 확인 필요"}
    return {**verdict, "result": "outside", "reason": f"매장에서 {distance}m (반경 {radius}m 밖)"}


def combined_geofence(check_in: str | None, check_out: str | None) -> str:
    if check_in == "inside" and check_out == "inside":
        return "inside"
    if "outside" in (check_in, check_out):
        return "outside"
    return "unknown"


def _clock_now() -> datetime:
    return datetime.now(_KST)


def _clock_identity(user: dict[str, Any]) -> dict[str, str]:
    # 테넌트 활성 멤버십(owner/admin/member) 판정은 기존 함수를 그대로 쓴다.
    upload_svc._require_write(user)
    email = str(user.get("email") or "").strip().lower()
    if "@" not in email:
        raise HTTPException(status_code=403, detail="로그인 계정의 이메일이 있어야 출퇴근을 기록할 수 있습니다")
    local, _, domain = email.partition("@")
    return {"email": email, "masked": f"{local[:1]}***@{domain}",
            "name": str(user.get("name") or "").strip()[:100] or local}


async def _clock_employee_name(connection, business_id: str, identity: dict[str, str],
                               user: dict[str, Any]) -> str:
    """기록에 남길 직원 이름. 해당 사업자의 승인 직원 목록 → JWT name → 이메일 앞부분.

    직원 목록 쿼리는 결근 처리와 같은 ABSENCE_EMPLOYEE_ROSTER_SQL 이다(business_id 로 격리).
    """
    email = identity["email"].strip().lower()
    row = await connection.fetchrow(ABSENCE_EMPLOYEE_ROSTER_SQL, business_id, email)
    roster_name = str((row["employee_name"] if row is not None else "") or "").strip()[:100]
    if roster_name:
        return roster_name
    jwt_name = str(user.get("name") or "").strip()[:100]
    return jwt_name or email.partition("@")[0]


async def _clock_business(user: dict[str, Any], business_id: str) -> dict[str, Any]:
    try:
        return await _business(user, business_id)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=403, detail="현재 테넌트의 사업자가 아니므로 출퇴근을 기록·조회할 수 없습니다") from exc
        raise


def _require_attendance_admin(user: dict[str, Any]) -> None:
    if not upload_svc.tenant_session_for_user(user)["permissions"]["can_manage_settings"]:
        raise HTTPException(status_code=403, detail="소유자·관리자만 출퇴근 위치를 조회·설정할 수 있습니다")


def _clock_view(row: Any) -> dict[str, Any]:
    value = {key: _json_value(item) for key, item in dict(row).items() if key not in _CLOCK_PRIVATE_KEYS}
    value["open"] = bool(value.get("check_in_at")) and not value.get("check_out_at")
    return value


def _pick_branch(branches: list[dict[str, Any]], branch_id: str,
                 branch_name: str | None) -> dict[str, Any] | None:
    if branch_id:
        match = next((item for item in branches if str(item["id"]) == branch_id), None)
        if match is None:
            raise HTTPException(status_code=404, detail="현재 사업자의 지점을 찾을 수 없습니다")
        return match
    if branch_name is not None:  # 퇴근: 출근 행에 적힌 지점만 본다(없으면 좌표 미등록과 같다)
        return next((item for item in branches if branch_name and item["name"] == branch_name), None)
    if len(branches) > 1:
        raise HTTPException(status_code=400, detail="출근할 지점을 선택하십시오")
    return branches[0] if branches else None


async def _clock_consent(connection, business_id: str, user: dict[str, Any]) -> dict[str, Any]:
    row = await connection.fetchrow(
        """SELECT action,created_at FROM yeoljeong_audit_logs
            WHERE business_id=$1 AND actor=$2 AND resource_type='attendance'
              AND action = ANY($3::text[])
            ORDER BY created_at DESC LIMIT 1""",
        business_id, upload_svc._actor(user), list(CLOCK_CONSENT_ACTIONS),
    )
    agreed = row is not None and row["action"] == "attendance.consent"
    return {"agreed": agreed, "at": row["created_at"] if agreed else None}


async def _clock_judge(connection, business_id: str, user: dict[str, Any],
                       payload: AttendanceClockIn, *, branch_id: str, branch_name: str | None):
    branches = [dict(item) for item in await connection.fetch(_BRANCH_GEOFENCE_SQL, business_id)]
    branch = _pick_branch(branches, branch_id, branch_name)
    consent = await _clock_consent(connection, business_id, user)
    # 서버에 남은 동의와 이번 요청의 동의가 둘 다 있어야 위치를 저장한다(철회 우선).
    agreed = bool(payload.location_consent and consent["agreed"])
    verdict = judge_geofence(consent=agreed, latitude=payload.latitude, longitude=payload.longitude,
                             accuracy_m=payload.accuracy_m, branch=branch)
    return branch, (consent["at"] if agreed else None), verdict


async def _clock_lock(connection, business_id: str, email: str) -> None:
    # 두 번 누름·두 기기 동시 요청이 같은 직원의 열린 출근을 두 개 만들지 않게 한다.
    await connection.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"obys-clock:{business_id}:{email}")


def _clock_memo(previous: str | None, label: str, reason: str) -> str:
    text = f"{label}: {reason}"
    return (f"{previous} / {text}" if previous else text)[:500]


def _clock_audit(verdict: dict[str, Any], branch: dict[str, Any] | None) -> dict[str, Any]:
    # 감사로그에는 직원 좌표 원문을 남기지 않는다 — 판정·거리·정확도만.
    return {key: verdict[key] for key in ("result", "status", "distance_m", "accuracy_m", "radius_m", "reason")} | {
        "branch": (branch or {}).get("name") or ""}


def _clock_response(business: dict[str, Any], row: Any, verdict: dict[str, Any]) -> dict[str, Any]:
    return {
        "business": {"id": business["id"], "name": business["name"]},
        "record": _clock_view(row),
        "judgement": {key: verdict[key] for key in ("result", "status", "distance_m", "accuracy_m", "radius_m", "reason")},
        "source": "yeoljeong_attendance_records",
    }


@router.get("/{business_id}/attendance/clock/state")
async def attendance_clock_state(
    business_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    identity = _clock_identity(current_user)
    business = await _clock_business(current_user, business_id)
    now = _clock_now()
    connection = await upload_svc._connect()
    try:
        branches = [dict(item) for item in await connection.fetch(_BRANCH_GEOFENCE_SQL, business_id)]
        consent = await _clock_consent(connection, business_id, current_user)
        rows = await connection.fetch(
            f"""SELECT {ATTENDANCE_CLOCK_COLUMNS} FROM yeoljeong_attendance_records
                 WHERE business_id=$1 AND employee_email=$2 AND deleted_at IS NULL
                 ORDER BY work_date DESC, start_at DESC LIMIT 31""",
            business_id, identity["email"],
        )
        identity["name"] = await _clock_employee_name(connection, business_id, identity, current_user)
    finally:
        await connection.close()
    open_row = next((row for row in rows if row["source"] == "pwa" and row["check_out_at"] is None
                     and row["check_in_at"] is not None and row["check_in_at"] >= now - CLOCK_OPEN_WINDOW), None)
    recent = [_clock_view(row) for row in rows]
    return {
        "business": {"id": business["id"], "name": business["name"]},
        "employee": {"name": identity["name"], "email_masked": identity["masked"]},
        "consent": _json_value(consent),
        "open_record": _clock_view(open_row) if open_row is not None else None,
        "today": [item for item in recent if item["work_date"] == now.date().isoformat()],
        "recent": recent,
        "branches": [
            {"id": str(item["id"]), "name": item["name"],
             "has_geofence": item.get("latitude") is not None and item.get("longitude") is not None,
             "radius_m": geofence_radius_m(item)}
            for item in branches
        ],
        "policy": {"default_radius_m": GEOFENCE_DEFAULT_RADIUS_M, "max_radius_m": GEOFENCE_MAX_RADIUS_M},
        "can_check_in": await run_in_threadpool(finance_svc.attendance_employee_allowed, current_user, business_id, now.date()),
        "server_time": now.isoformat(),
    }


def auto_checkin_geofence(branches: list[dict[str, Any]], payload: AttendanceClockIn,
                         agreed: bool) -> dict[str, Any]:
    """읽기 전용: 정확히 한 지점 안으로 판정된 경우에만 자동 출근 허용."""
    results = [(branch, judge_geofence(
        consent=bool(agreed and payload.location_consent), latitude=payload.latitude,
        longitude=payload.longitude, accuracy_m=payload.accuracy_m, branch=branch))
        for branch in branches]
    inside = [branch for branch, verdict in results if verdict["result"] == "inside"]
    if len(inside) == 1:
        return {"result": "inside", "branch_id": str(inside[0]["id"])}
    outside = bool(results) and all(verdict["result"] == "outside" for _, verdict in results)
    return {"result": "outside" if outside else "unknown", "branch_id": None}


async def _auto_checkout_reason(connection, business_id, user, record, verdict, now):
    """근무표 종료 시각이 지난 뒤(inside/outside 무관)에만 자동 퇴근을 허용한다."""
    consent = await _clock_consent(connection, business_id, user)
    if (not consent["agreed"] or verdict["result"] not in ("inside", "outside")
            or verdict["accuracy_m"] is None or not 0 <= verdict["accuracy_m"] <= 100
            or now - record["check_in_at"] < timedelta(minutes=30)):
        return None
    completed = await connection.fetchval(
        """SELECT id FROM yeoljeong_attendance_records
           WHERE business_id=$1 AND employee_email=$2 AND deleted_at IS NULL
             AND (check_out_at AT TIME ZONE 'Asia/Seoul')::date=$3 LIMIT 1""",
        business_id, record["employee_email"], now.date())
    if completed is not None:
        return None
    # 근무표 종료 시각이 지난 뒤에만 허용한다. 종료 전 outside(점심·심부름·GPS 흔들림)는 퇴근이 아니다.
    schedule = await connection.fetchrow(ABSENCE_SCHEDULE_DAY_SQL, business_id,
                                         record["employee_email"].lower(), record["work_date"])
    if schedule and schedule["kind"] == "work":
        # 동일 종료/시작 시각도 기존 근무분 계산과 같이 익일 종료로 본다.
        end = datetime.combine(attendance_default._day(schedule["work_date"]),
                               attendance_default._clock(schedule["end_time"]), tzinfo=now.tzinfo)
        if attendance_default._minutes(schedule["end_time"]) <= attendance_default._minutes(schedule["start_time"]):
            end += timedelta(days=1)
        if now >= end:
            return "schedule_end"
    return None


async def _clock_open_record(connection, business_id, email, now, *, lock=True):
    suffix = " FOR UPDATE" if lock else ""
    return await connection.fetchrow(
        f"""SELECT {ATTENDANCE_CLOCK_COLUMNS} FROM yeoljeong_attendance_records
             WHERE business_id=$1 AND employee_email=$2 AND source='pwa'
               AND check_in_at IS NOT NULL AND check_in_at >= $3
               AND check_out_at IS NULL AND deleted_at IS NULL
             ORDER BY check_in_at DESC LIMIT 1{suffix}""",
        business_id, email, now - CLOCK_OPEN_WINDOW)


@router.post("/{business_id}/attendance/geofence-check")
async def attendance_geofence_check(
    business_id: str, payload: AttendanceClockIn,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    identity = _clock_identity(current_user)
    await _clock_business(current_user, business_id)
    connection = await upload_svc._connect()
    try:
        if payload.action == "check_out":
            now = _clock_now()
            record = await _clock_open_record(connection, business_id, identity["email"], now, lock=False)
            if record is None:
                return {"result": "unknown", "auto_checkout_reason": None}
            _, _, verdict = await _clock_judge(connection, business_id, current_user, payload,
                                              branch_id="", branch_name=record["branch"] or "")
            reason = await _auto_checkout_reason(connection, business_id, current_user, record, verdict, now)
            return {"result": verdict["result"], "auto_checkout_reason": reason}
        consent = await _clock_consent(connection, business_id, current_user)
        branches = [dict(row) for row in await connection.fetch(_BRANCH_GEOFENCE_SQL, business_id)]
        return auto_checkin_geofence(branches, payload, consent["agreed"])
    finally:
        await connection.close()


@router.post("/{business_id}/attendance/consent")
async def attendance_location_consent(
    business_id: str,
    payload: AttendanceConsentIn,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    identity = _clock_identity(current_user)
    await _clock_business(current_user, business_id)
    action = CLOCK_CONSENT_ACTIONS[0] if payload.agree else CLOCK_CONSENT_ACTIONS[1]
    connection = await upload_svc._connect()
    try:
        async with connection.transaction():
            await _attendance_audit(connection, business_id, current_user, action,
                                    f"consent:{identity['masked']}",
                                    {"agree": payload.agree, "scope": "출퇴근 버튼 또는 자동 출퇴근 설정 후 앱을 열 때 위치 1점",
                                     "purpose": "근태 확인"})
    finally:
        await connection.close()
    return {"consent": {"agreed": payload.agree, "at": _clock_now().isoformat() if payload.agree else None}}


@router.post("/{business_id}/attendance/check-in", status_code=201)
async def attendance_check_in(
    business_id: str,
    payload: AttendanceClockIn,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    identity = _clock_identity(current_user)
    business = await _clock_business(current_user, business_id)
    now = _clock_now()
    if not await run_in_threadpool(finance_svc.attendance_employee_allowed, current_user, business_id, now.date()):
        raise HTTPException(403, "마지막 근무일 이후에는 출근할 수 없습니다")
    start_at = time(now.hour, now.minute)
    connection = await upload_svc._connect()
    try:
        async with connection.transaction():
            await _clock_lock(connection, business_id, identity["email"])
            if payload.trigger == "auto_open":
                consent = await _clock_consent(connection, business_id, current_user)
                branches = [dict(item) for item in await connection.fetch(_BRANCH_GEOFENCE_SQL, business_id)]
                match = auto_checkin_geofence(branches, payload, consent["agreed"])
                if match["result"] != "inside" or match["branch_id"] != payload.branch_id:
                    raise HTTPException(409, "자동 출근 위치를 확인할 수 없습니다")
                # 잠금 안에서 다시 확인: 다른 기기·수동 타각과의 경합도 차단한다.
                existing = await connection.fetch(
                    f"""SELECT {ATTENDANCE_CLOCK_COLUMNS} FROM yeoljeong_attendance_records
                         WHERE business_id=$1 AND employee_email=$2 AND deleted_at IS NULL
                           AND (work_date=$3 OR (check_in_at IS NOT NULL AND check_out_at IS NULL))""",
                    business_id, identity["email"], now.date(),
                )
                if any(str(row["work_date"]) == now.date().isoformat()
                       or (row["check_in_at"] and not row["check_out_at"]) for row in existing):
                    raise HTTPException(409, "이미 출퇴근 기록이 있어 자동 출근하지 않습니다")
            branch, consent_at, verdict = await _clock_judge(
                connection, business_id, current_user, payload,
                branch_id=payload.branch_id.strip(), branch_name=None)
            if payload.trigger == "auto_open" and verdict["result"] != "inside":
                raise HTTPException(409, "자동 출근 동의 또는 위치를 확인할 수 없습니다")
            already_open = await connection.fetchval(
                """SELECT id FROM yeoljeong_attendance_records
                    WHERE business_id=$1 AND employee_email=$2 AND work_date=$3 AND source='pwa'
                      AND check_in_at IS NOT NULL AND check_out_at IS NULL AND deleted_at IS NULL
                    LIMIT 1""",
                business_id, identity["email"], now.date(),
            )
            if already_open is not None:
                raise HTTPException(status_code=409, detail="오늘 이미 출근이 기록되어 있습니다. 퇴근을 먼저 기록하십시오")
            identity["name"] = await _clock_employee_name(connection, business_id, identity, current_user)
            row = await connection.fetchrow(
                f"""INSERT INTO yeoljeong_attendance_records
                      (business_id,employee_email,employee_email_masked,employee_name,branch,
                       work_date,start_at,end_at,break_minutes,worked_minutes,hourly_wage,
                       source,status,memo,created_by,check_in_at,check_in_lat,check_in_lng,
                       check_in_accuracy_m,check_in_distance_m,geofence_result,device_info,
                       location_consent_at)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$7,0,0,0,'pwa',$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18)
                    RETURNING {ATTENDANCE_CLOCK_COLUMNS}""",
                business_id, identity["email"], identity["masked"], identity["name"],
                (branch or {}).get("name") or "", now.date(), start_at, verdict["status"],
                _clock_memo("", "자동 출근(auto_open)" if payload.trigger == "auto_open" else "출근",
                            verdict["reason"]), upload_svc._actor(current_user), now,
                verdict["latitude"], verdict["longitude"], verdict["accuracy_m"], verdict["distance_m"],
                verdict["result"], payload.device_info.strip(), consent_at,
            )
            await _attendance_audit(connection, business_id, current_user, "attendance.check_in",
                                    str(row["id"]), _clock_audit(verdict, branch) | {"trigger": payload.trigger})
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(status_code=409, detail="같은 시각의 출근이 이미 기록되어 있습니다") from exc
    finally:
        await connection.close()
    return _clock_response(business, row, verdict)


@router.post("/{business_id}/attendance/check-out")
async def attendance_check_out(
    business_id: str,
    payload: AttendanceClockIn,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    identity = _clock_identity(current_user)
    business = await _clock_business(current_user, business_id)
    now = _clock_now()
    end_at = time(now.hour, now.minute)
    connection = await upload_svc._connect()
    try:
        async with connection.transaction():
            await assert_month_open(connection, business_id)
            await _clock_lock(connection, business_id, identity["email"])
            record = await _clock_open_record(connection, business_id, identity["email"], now)
            if record is None:
                raise HTTPException(status_code=409, detail="출근 기록이 없어 퇴근을 기록할 수 없습니다")
            await assert_month_open(connection, business_id, record["work_date"])
            # 퇴근은 출근한 지점 기준으로 판정한다.
            branch, consent_at, verdict = await _clock_judge(
                connection, business_id, current_user, payload,
                branch_id="", branch_name=record["branch"] or "")
            auto_reason = None
            if payload.trigger == "auto_open":
                auto_reason = await _auto_checkout_reason(
                    connection, business_id, current_user, record, verdict, now)
                if not auto_reason:
                    raise HTTPException(409, "자동 퇴근 조건을 충족하지 않습니다")
            # 근무분은 수기 입력과 같은 함수로 계산한다(자정 넘김·24시간 상한 동일).
            worked = attendance_worked_minutes(record["start_at"], end_at, int(record["break_minutes"] or 0))
            night = attendance_night_minutes(record["start_at"], end_at, int(record["break_minutes"] or 0))
            combined = combined_geofence(record["geofence_result"], verdict["result"])
            status = ("rejected" if record["status"] == "rejected"
                      else "pending")
            row = await connection.fetchrow(
                f"""UPDATE yeoljeong_attendance_records SET
                      check_out_at=$3, end_at=$4, worked_minutes=$5, check_out_lat=$6,
                      check_out_lng=$7, check_out_accuracy_m=$8, check_out_distance_m=$9,
                      geofence_result=$10, status=$11, memo=$12,
                      device_info=COALESCE(NULLIF(device_info,''),$13),
                      location_consent_at=COALESCE(location_consent_at,$14), night_minutes=$15,
                      updated_at=now()
                    WHERE id=$1 AND business_id=$2 AND check_out_at IS NULL AND deleted_at IS NULL
                    RETURNING {ATTENDANCE_CLOCK_COLUMNS}""",
                record["id"], business_id, now, end_at, worked, verdict["latitude"],
                verdict["longitude"], verdict["accuracy_m"], verdict["distance_m"], combined, status,
                _clock_memo(record["memo"], f"자동 퇴근(auto_open, 근무 종료 후 앱 열기: {auto_reason})" if auto_reason else "퇴근", verdict["reason"]), payload.device_info.strip(),
                consent_at, night,
            )
            if row is None:
                raise HTTPException(status_code=409, detail="이미 퇴근이 기록되었습니다")
            await _attendance_audit(connection, business_id, current_user, "attendance.check_out",
                                    str(row["id"]), _clock_audit(verdict, branch)
                                    | {"worked_minutes": worked, "night_minutes": night,
                                       "trigger": payload.trigger, "auto_checkout_reason": auto_reason})
            await _recompute_attendance_week(connection, business_id, identity["email"],
                                             row["work_date"])
    finally:
        await connection.close()
    return _clock_response(business, row, verdict)


@router.get("/{business_id}/hr/attendance/weekly")
async def attendance_weekly(
    business_id: str,
    week_start: str | None = Query(None, description="YYYY-MM-DD, 그 날이 속한 주(월요일 시작). 생략하면 이번 주"),
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    business = await _business(current_user, business_id)
    own_email = _require_route_read(current_user, "attendance")  # 관리자 None / 직원 본인 이메일
    if week_start is None:
        day = _clock_now().date()
    else:
        if not _ATTENDANCE_DATE.match(week_start):
            raise HTTPException(status_code=400, detail="week_start 는 YYYY-MM-DD 형식이어야 합니다")
        try:
            day = date.fromisoformat(week_start)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="week_start 가 올바른 날짜가 아닙니다") from exc
    monday = attendance_week_start(day)
    rows: list[Any] = []
    if own_email != "":
        owner_filter = "" if own_email is None else " AND lower(w.employee_email)=$3"
        args = (business_id, monday) if own_email is None else (business_id, monday, own_email)
        connection = await upload_svc._connect()
        try:
            rows = await connection.fetch(
                f"""SELECT w.employee_email,w.week_start,w.worked_minutes,w.is_15h_or_more,
                           w.weekly_holiday_eligible,w.full_attendance,w.computed_at,
                           (SELECT r.employee_name FROM yeoljeong_attendance_records r
                             WHERE r.business_id=w.business_id AND r.employee_email=w.employee_email
                               AND r.deleted_at IS NULL ORDER BY r.work_date DESC LIMIT 1) AS employee_name
                      FROM yeoljeong_attendance_weekly w
                     WHERE w.business_id=$1 AND w.week_start=$2{owner_filter}
                     ORDER BY w.employee_email""",
                *args,
            )
        finally:
            await connection.close()
    employees = []
    for row in rows:
        email = str(row["employee_email"] or "")
        local, _, domain = email.partition("@")
        employees.append({
            "employee_name": row["employee_name"] or "",
            "employee_email_masked": f"{local[:1]}***@{domain}" if "@" in email else "",
            "week_start": _json_value(row["week_start"]),
            "worked_minutes": int(row["worked_minutes"] or 0),
            "is_15h_or_more": bool(row["is_15h_or_more"]),
            "weekly_holiday_eligible": row["weekly_holiday_eligible"],
            "full_attendance": row["full_attendance"],
            "computed_at": _json_value(row["computed_at"]),
        })
    return {
        "business": {"id": business["id"], "name": business["name"]},
        "week_start": monday.isoformat(),
        "week_end": (monday + timedelta(days=6)).isoformat(),
        "threshold_minutes": ATTENDANCE_WEEKLY_15H_MINUTES,
        "employees": employees,
        "source": "yeoljeong_attendance_weekly",
    }


@router.get("/{business_id}/attendance/me/{record_id}")
async def get_my_attendance_record(
    business_id: str,
    record_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    identity = _clock_identity(current_user)
    business = await _clock_business(current_user, business_id)
    connection = await upload_svc._connect()
    try:
        row = await connection.fetchrow(
            f"""SELECT employee_email,{ATTENDANCE_CLOCK_COLUMNS} FROM yeoljeong_attendance_records
                 WHERE id=$1 AND business_id=$2 AND deleted_at IS NULL""",
            record_id, business_id,
        )
    finally:
        await connection.close()
    if row is None:
        raise HTTPException(status_code=404, detail="현재 사업자의 근태를 찾을 수 없습니다")
    if str(row["employee_email"] or "").lower() != identity["email"]:
        raise HTTPException(status_code=403, detail="본인 근태만 조회할 수 있습니다")
    return {"business": {"id": business["id"], "name": business["name"]}, "record": _clock_view(row)}


@router.get("/{business_id}/attendance/locations")
async def attendance_locations(
    business_id: str,
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    result: str = Query("", max_length=10),
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """관리자 확인용 위치 요약. 좌표 원본은 이 경로에서만 나간다."""
    _require_attendance_admin(current_user)
    business = await _business(current_user, business_id)
    _filter_source_dates([], date_from, date_to)  # 날짜 형식·순서 검증
    if result and result not in GEOFENCE_RESULTS:
        raise HTTPException(status_code=400, detail="판정은 inside·outside·unknown 중 하나여야 합니다")
    conditions = ["business_id=$1", "source='pwa'", "deleted_at IS NULL"]
    params: list[Any] = [business_id]
    for column, op, value in (("work_date", ">=", date_from), ("work_date", "<=", date_to),
                              ("geofence_result", "=", result)):
        if value:
            params.append(date.fromisoformat(value) if column == "work_date" else value)
            conditions.append(f"{column} {op} ${len(params)}")
    connection = await upload_svc._connect()
    try:
        rows = await connection.fetch(
            f"SELECT {ATTENDANCE_LOCATION_COLUMNS} FROM yeoljeong_attendance_records"
            f" WHERE {' AND '.join(conditions)} ORDER BY work_date DESC, start_at DESC LIMIT 500",
            *params,
        )
    finally:
        await connection.close()
    records = [{key: _json_value(item) for key, item in dict(row).items()} for row in rows]
    return {
        "business": {"id": business["id"], "name": business["name"]},
        "records": records,
        "count": len(records),
        "summary": {name: sum(1 for item in records if item.get("geofence_result") == name)
                    for name in sorted(GEOFENCE_RESULTS)}
                   | {"pending": sum(1 for item in records if item.get("status") == "pending")},
    }


@router.get("/{business_id}/branches/geofence")
async def list_branch_geofences(
    business_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    _require_attendance_admin(current_user)
    business = await _business(current_user, business_id)
    connection = await upload_svc._connect()
    try:
        rows = await connection.fetch(_BRANCH_GEOFENCE_SQL, business_id)
    finally:
        await connection.close()
    return {
        "business": {"id": business["id"], "name": business["name"]},
        "branches": [{**{key: _json_value(item) for key, item in dict(row).items()},
                      "effective_radius_m": geofence_radius_m(dict(row))} for row in rows],
        "policy": {"default_radius_m": GEOFENCE_DEFAULT_RADIUS_M, "min_radius_m": GEOFENCE_MIN_RADIUS_M,
                   "max_radius_m": GEOFENCE_MAX_RADIUS_M},
    }


@router.patch("/{business_id}/branches/{branch_id}/geofence")
async def update_branch_geofence(
    business_id: str,
    branch_id: str,
    payload: BranchGeofenceIn,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    _require_attendance_admin(current_user)
    business = await _business(current_user, business_id)
    radius = GEOFENCE_DEFAULT_RADIUS_M if payload.radius_m is None else payload.radius_m
    if not GEOFENCE_MIN_RADIUS_M <= radius <= GEOFENCE_MAX_RADIUS_M:
        raise HTTPException(
            status_code=400,
            detail=f"반경은 {GEOFENCE_MIN_RADIUS_M}~{GEOFENCE_MAX_RADIUS_M}m 사이여야 합니다(CEO 결정 상한 {GEOFENCE_MAX_RADIUS_M}m)",
        )
    connection = await upload_svc._connect()
    try:
        async with connection.transaction():
            row = await connection.fetchrow(
                """UPDATE yeoljeong_branches SET latitude=$3, longitude=$4, geofence_radius_m=$5,
                          updated_by=$6, updated_at=now()
                    WHERE id=$1 AND business_id=$2 AND deleted_at IS NULL
                    RETURNING id,name,latitude,longitude,geofence_radius_m""",
                branch_id, business_id, payload.latitude, payload.longitude, radius,
                upload_svc._actor(current_user),
            )
            if row is None:
                raise HTTPException(status_code=404, detail="현재 사업자의 지점을 찾을 수 없습니다")
            await _attendance_audit(connection, business_id, current_user, "attendance.geofence_config",
                                    branch_id, dict(row))
    finally:
        await connection.close()
    return {"business": {"id": business["id"], "name": business["name"]},
            "branch": {key: _json_value(item) for key, item in dict(row).items()}}


@router.get("/{business_id}/{route}/records")
async def workspace_records(
    business_id: str,
    route: str,
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    status: str = Query("전체 상태", max_length=80),
    search: str = Query("", max_length=200),
    limit: int = Query(200, ge=1, le=500),
    offset: Annotated[int, Query(ge=0)] = 0,
    current_user: dict[str, Any] = Depends(get_current_user),
    include_history: bool = Query(False),
) -> dict[str, Any]:
    selected_route = _route(route)
    business = await _business(current_user, business_id)
    own_email = _require_route_read(current_user, selected_route)
    if selected_route in ACCT_SOURCE_ROUTES:
        _filter_source_dates([], date_from, date_to)
        local_rows = await _local_source_rows(selected_route, current_user, business_id, date_from, date_to)
        local_rows = _filter_source_dates(local_rows, date_from, date_to)
        local = _filter([_record(k,r,business["name"]) for k,r in local_rows], search, status)
        records = local[offset:offset+limit]
        quota = limit - len(records)
        remote, source = [], "obys_ledger"
        if quota:
            try:
                remote, source = await acct_source_ledger.source_transactions(
                    current_user, business_id, ACCT_SOURCE_ROUTES[selected_route],
                    date_from=date_from, date_to=date_to, limit=quota,
                    offset=max(0,offset-len(local)), search=search, status=status,
                )
            except HTTPException as exc:
                if exc.status_code != 403:
                    raise
            records.extend(_record("acct-source",r,business["name"]) for r in remote)
        if quota and not remote and source != "obys_ledger":
            source += ":조회조건_전표없음"
        total = len(local) + (int(remote[0].get("source_total_count") or len(remote)) if remote else 0)
        has_more = (offset+len(records) < total) if remote else len(records)==limit
        return {"business": {"id":business["id"],"name":business["name"]},
                "route":selected_route,"records":records,"count":len(records),
                "offset":offset,"has_more":has_more,"next_offset":offset+len(records),
                "source":{"name":source+"+obys_ledger","live":True}}
    source_rows, source = await _source_rows(
        route=selected_route, user=current_user, business_id=business_id,
        date_from=date_from, date_to=date_to, own_email=own_email,
        include_history=include_history,
    )
    if selected_route == "payroll":
        _filter_source_dates([], date_from, date_to)
        if not include_history:
            source_rows = [(k, r) for k, r in source_rows if not _is_payroll_superseded(r)]
    else:
        source_rows = _filter_source_dates(source_rows, date_from, date_to)
    matching = _filter(
        [_record(kind, row, business["name"]) for kind, row in source_rows], search, status
    )
    records = matching[offset:offset+limit]
    return {
        "business": {"id": business["id"], "name": business["name"]},
        "route": selected_route,
        "has_more": offset + len(records) < len(matching),
        "next_offset": offset + len(records),
        "records": records,
        "count": len(records),
        "source": {"name": source, "live": source != "not_configured"},
    }


@router.get("/{business_id}/{route}/records/{record_id}")
async def workspace_record_detail(
    business_id: str,
    route: str,
    record_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    selected_route = _route(route)
    business = await _business(current_user, business_id)
    own_email = _require_route_read(current_user, selected_route)
    if selected_route in ACCT_SOURCE_ROUTES and record_id.startswith("acct:"):
        source_rows, source = await acct_source_ledger.source_transactions(
            current_user, business_id, ACCT_SOURCE_ROUTES[selected_route], record_id=record_id,
        )
        if not source_rows:
            raise HTTPException(status_code=404, detail="현재 사업자의 내역을 찾을 수 없습니다")
        return {
            "business": {"id": business["id"], "name": business["name"]},
            "route": selected_route,
            "record": _record("acct-source", source_rows[0], business["name"]),
            "source": {"name": source, "live": True},
        }
    if selected_route in DERIVED_V41_ROUTES:
        # 목록과 같은 기간 집합으로 상세 상태와 매칭을 다시 계산한다.
        detail_from, detail_to = date_from, date_to
        if selected_route == "reports":
            if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", record_id):
                raise HTTPException(status_code=404, detail="현재 사업자의 내역을 찾을 수 없습니다")
            first = date.fromisoformat(record_id + "-01")
            last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
            detail_from, detail_to = first.isoformat(), min(last, max(first, _kst_today())).isoformat()
            if date_from or date_to:
                start, end = _period_bounds(date_from, date_to)
                start = max(first, start or first)
                end = min(last, end or last)
                if start > end:
                    raise HTTPException(status_code=404, detail="현재 조회 기간의 내역을 찾을 수 없습니다")
                detail_from, detail_to = start.isoformat(), end.isoformat()
        source_rows, source = await _source_rows(
            route=selected_route, user=current_user, business_id=business_id,
            date_from=detail_from, date_to=detail_to, own_email=own_email,
        )
        record = next((_record(kind, row, business["name"]) for kind, row in source_rows
                       if str(row.get("id")) == record_id), None)
        if not record:
            raise HTTPException(status_code=404, detail="현재 사업자의 내역을 찾을 수 없습니다")
        return {"business": {"id": business["id"], "name": business["name"]},
                "route": selected_route, "record": record,
                "source": {"name": source, "live": source != "not_configured"}}
    if selected_route in LEDGER_ROUTES or selected_route in CARD_ROUTES or selected_route in BANK_ROUTES:
        try:
            local_id = UUID(record_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="현재 사업자의 내역을 찾을 수 없습니다") from exc
        categories = (["sales", "purchase"] if selected_route in {"tax-evidence", "tax-gap"}
                      else [_import_category(selected_route)])
        for category in categories:
            try:
                if category in {"sales", "purchase"}:
                    row = await upload_svc.get_manual_entry(user=current_user, category=category, entry_id=local_id)
                    kind = "ledger"
                elif category == "card":
                    row = await upload_svc.get_card_transaction(user=current_user, transaction_id=local_id)
                    kind = "card"
                else:
                    row = await upload_svc.get_bank_transaction(user=current_user, transaction_id=local_id)
                    kind = "bank"
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
                row = await upload_svc.get_ledger_row(user=current_user, business_id=business_id,
                                                     category=category, entry_id=local_id)
                kind = "uploaded"
            if row and row.get("business_id") == business_id:
                return {"business": {"id": business["id"], "name": business["name"]},
                        "route": selected_route, "record": _record(kind, row, business["name"]),
                        "source": {"name": "obys_ledger", "live": True}}
        raise HTTPException(status_code=404, detail="현재 사업자의 내역을 찾을 수 없습니다")
    detail_from, detail_to = None, None
    if selected_route == "margins":
        match = re.fullmatch(r"(\d{4}-\d{2})(?::(\d{4}-\d{2}-\d{2})?\.\.(\d{4}-\d{2}-\d{2})?)?", record_id)
        try:
            if not match:
                raise ValueError("invalid margin id")
            date.fromisoformat(match.group(1) + "-01")
            detail_from, detail_to = match.group(2), match.group(3)
            if ":" in record_id and not (detail_from or detail_to):
                raise ValueError("empty range")
            start = date.fromisoformat(detail_from) if detail_from else None
            end = date.fromisoformat(detail_to) if detail_to else None
            if start and end and start > end:
                raise ValueError("reversed range")
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="현재 사업자의 내역을 찾을 수 없습니다") from exc
    source_rows, source = await _source_rows(
        route=selected_route, user=current_user, business_id=business_id,
        date_from=detail_from, date_to=detail_to, own_email=own_email,
        include_history=True,
    )
    records = [_record(kind, row, business["name"]) for kind, row in source_rows]
    record = next((item for item in records if item["id"] == record_id), None)
    if not record:
        raise HTTPException(status_code=404, detail="현재 사업자의 내역을 찾을 수 없습니다")
    return {
        "business": {"id": business["id"], "name": business["name"]},
        "route": selected_route,
        "record": record,
        "source": {"name": source, "live": source != "not_configured"},
    }


@router.post("/{business_id}/{route}/imports/preview")
async def preview_workspace_import(
    business_id: str,
    route: str,
    file: UploadFile = File(...),
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    selected_route = _route(route)
    await _business(current_user, business_id)
    category = _import_category(selected_route)
    data = await _read_upload(file)
    preview = upload_svc.preview_upload(
        category=category,
        filename=file.filename or "upload.bin",
        content_type=file.content_type or "application/octet-stream",
        data=data,
    )
    tenant_id = upload_svc._tenant(current_user)
    connection = await upload_svc._connect()
    try:
        duplicate_count = await connection.fetchval(
            """SELECT COUNT(*) FROM yeoljeong_uploaded_ledger_rows
                 WHERE tenant_id=$1 AND business_id=$2 AND category=$3
                   AND source_hash=ANY($4::text[])""",
            tenant_id,
            business_id,
            category,
            preview.pop("source_hashes"),
        )
    finally:
        await connection.close()
    preview["duplicate_rows"] += int(duplicate_count or 0)
    preview["accepted_rows"] = max(
        0, int(preview.get("accepted_rows") or 0) - int(preview["duplicate_rows"])
    )
    return {"preview": preview, "route": selected_route, "category": category}


@router.post("/{business_id}/{route}/imports/commit", status_code=201)
async def commit_workspace_import(
    business_id: str,
    route: str,
    file: UploadFile = File(...),
    expected_sha256: str = Form(..., min_length=64, max_length=64),
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    selected_route = _route(route)
    await _business(current_user, business_id)
    category = _import_category(selected_route)
    data = await _read_upload(file)
    preview = upload_svc.preview_upload(
        category=category,
        filename=file.filename or "upload.bin",
        content_type=file.content_type or "application/octet-stream",
        data=data,
    )
    if preview["sha256"] != expected_sha256:
        raise HTTPException(status_code=409, detail="미리보기 이후 파일이 변경되었습니다")
    result = await upload_svc.create_upload(
        user=current_user,
        business_id=business_id,
        category=category,
        filename=file.filename or "upload.bin",
        content_type=file.content_type or "application/octet-stream",
        data=data,
    )
    return {"upload": result, "route": selected_route, "category": category}


@router.post("/{business_id}/{route}/records", status_code=201)
async def create_workspace_record(
    business_id: str,
    route: str,
    payload: WorkspaceManualRecord,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    selected_route = _route(route)
    await _business(current_user, business_id)
    values = payload.model_dump()
    values["business_id"] = business_id
    if selected_route in LEDGER_ROUTES:
        result = await upload_svc.create_manual_entry(
            user=current_user,
            category=(payload.ledger_category or "purchase") if selected_route in {"tax-evidence", "tax-gap"} else LEDGER_ROUTES[selected_route],
            payload=values,
        )
        return {"record": _json_value(result), "source": "obys_manual_ledger"}
    if selected_route in CARD_ROUTES:
        if len(payload.card_last4) != 4 or not payload.card_last4.isdigit():
            raise HTTPException(status_code=422, detail="카드번호 끝 4자리를 입력하십시오")
        result = await upload_svc.create_card_transaction(
            user=current_user,
            payload={
                **values,
                "occurred_at": f"{payload.occurred_on}T00:00:00+09:00",
                "merchant": payload.counterparty,
            },
        )
        return {"record": _json_value(result), "source": "obys_card_transactions"}
    if selected_route in BANK_ROUTES:
        if payload.total_amount != payload.total_amount.to_integral_value():
            raise HTTPException(status_code=422, detail="통장 금액은 원 단위 정수로 입력하십시오")
        result = await upload_svc.create_bank_transaction(
            user=current_user,
            payload={
                **values,
                "occurred_at": f"{payload.occurred_on}T00:00:00+09:00",
                "amount": int(payload.total_amount),
                "balance": None,
                "memo": payload.description,
                "category": "manual",
            },
        )
        return {"record": _json_value(result), "source": "obys_bank_transactions"}
    raise HTTPException(status_code=409, detail="이 화면은 직접 등록 대상이 아닙니다")
