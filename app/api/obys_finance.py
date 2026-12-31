"""API routes for the Yeoljeong store assistant app."""
from __future__ import annotations

import hashlib
import json
import logging
import threading
from decimal import Decimal
from functools import partial
from typing import Annotated, Any
from urllib.parse import quote
from uuid import UUID

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    Query,
    UploadFile,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field, StrictBool

from app.auth import get_current_user
from app.core.access_log_redact import install_access_log_redaction
from app.core.obys_tenant import is_legacy_obys_tenant, require_legacy_obys_access
from app.services import obys_payroll_bulk_transfer as bulk_transfer
from app.services import obys_registration_ocr as registration_ocr
from app.services import obys_resident_number as resident_number
from app.services import obys_upload_service as upload_svc
from app.services import yeoljeong_finance_service as svc
from app.services.obys_client_summary import summarize_client
from app.services.yeoljeong_bank_collector_harness import (
    run_shinhan_windows_collector_harness,
)


class FinanceResponse(JSONResponse):
    def render(self, content: Any) -> bytes:
        return super().render(resident_number.without_ciphertext(content))


router = APIRouter(
    default_response_class=FinanceResponse,
    prefix="/yeoljeong-finance",
    tags=["yeoljeong-finance"],
    dependencies=[Depends(require_legacy_obys_access)],
)
logger = logging.getLogger(__name__)
install_access_log_redaction()

# 로그인 전 가입 화면용 읽기 전용 목록. 사업자명·근무지명만 내보내므로 인증 의존성을 걸지 않는다.
public_router = APIRouter(prefix="/yeoljeong-finance/public", tags=["yeoljeong-finance-public"])

# 1회용 서명본 PDF 링크. 쿠키·헤더 없이 열려야 하므로 로그인 의존성이 없다 — 토큰 자체가 인증이다.
signed_pdf_link_router = APIRouter(prefix="/yeoljeong-finance", tags=["yeoljeong-finance-signed-pdf-link"])


class JoinEmailCheck(BaseModel):
    email: str = ""


@public_router.post("/join-email-check")
async def public_join_email_check(payload: JoinEmailCheck) -> dict[str, str]:
    """가입 전 이메일 도메인 오타 후보만 돌려준다. 계정 존재 여부·DB 조회 없음, 응답은 suggestion 하나."""
    email = str(payload.email or "").strip().lower()
    if len(email) > 254:
        raise HTTPException(status_code=400, detail="이메일이 너무 깁니다")
    domain = email.rsplit("@", 1)[1] if "@" in email else ""
    return {"suggestion": svc.suggest_email_domain(domain)}


@public_router.get("/join-workplaces")
async def public_join_workplaces() -> dict[str, Any]:
    return resident_number.without_ciphertext(await svc.list_join_workplaces())


async def _private_json_object(request: Request) -> dict[str, Any]:
    # Validation errors for these write requests must not echo the request body or field values.
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "요청 본문 형식을 확인하십시오") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "요청 본문 형식을 확인하십시오")
    return body


class GenericPayload(BaseModel):
    model_config = {"extra": "allow"}


class PayrollBulkPayPayload(BaseModel):
    model_config = {"extra": "forbid"}
    statement_ids: list[str] = Field(default_factory=list)
    paid_date: str | None = None
    paid_source: str | None = None


class PayrollBankPayment(BaseModel):
    model_config = {"extra": "forbid"}
    bank_item_ids: list[UUID] = Field(min_length=1)


def _payroll_payment_body(payload: GenericPayload | None) -> dict[str, Any]:
    body = payload.model_dump() if payload else {}
    if {"recorded_by", "paid_by", "bank_item_ids", "match_rule", "payout"} & body.keys():
        raise HTTPException(400, "지급 기록자와 거래 근거는 서버에서 지정합니다")
    return body


class ManualLedgerPayload(BaseModel):
    model_config = {"extra": "forbid"}
    business_id: str = Field(min_length=3, max_length=64)
    occurred_on: str = Field(min_length=10, max_length=10)
    counterparty: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=500)
    supply_amount: Decimal = Field(default=Decimal("0"), ge=0, le=Decimal("9999999999999999.99"), allow_inf_nan=False)
    tax_amount: Decimal = Field(default=Decimal("0"), ge=0, le=Decimal("9999999999999999.99"), allow_inf_nan=False)
    total_amount: Decimal = Field(ge=0, le=Decimal("9999999999999999.99"), allow_inf_nan=False)


class ManualLedgerUpdatePayload(BaseModel):
    model_config = {"extra": "forbid"}
    occurred_on: str | None = Field(default=None, min_length=10, max_length=10)
    counterparty: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=500)
    supply_amount: Decimal | None = Field(default=None, ge=0, le=Decimal("9999999999999999.99"), allow_inf_nan=False)
    tax_amount: Decimal | None = Field(default=None, ge=0, le=Decimal("9999999999999999.99"), allow_inf_nan=False)
    total_amount: Decimal | None = Field(default=None, ge=0, le=Decimal("9999999999999999.99"), allow_inf_nan=False)


class CardTransactionPayload(BaseModel):
    model_config = {"extra": "forbid"}
    business_id: str = Field(min_length=3, max_length=64)
    occurred_at: str = Field(min_length=10, max_length=40)
    merchant: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=500)
    supply_amount: Decimal = Field(default=Decimal("0"), ge=0, le=Decimal("9999999999999999.99"), allow_inf_nan=False)
    tax_amount: Decimal = Field(default=Decimal("0"), ge=0, le=Decimal("9999999999999999.99"), allow_inf_nan=False)
    total_amount: Decimal = Field(ge=0, le=Decimal("9999999999999999.99"), allow_inf_nan=False)
    card_last4: str = Field(pattern=r"^\d{4}$")


class CardTransactionUpdatePayload(BaseModel):
    model_config = {"extra": "forbid"}
    occurred_at: str | None = Field(default=None, min_length=10, max_length=40)
    merchant: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=500)
    supply_amount: Decimal | None = Field(default=None, ge=0, le=Decimal("9999999999999999.99"), allow_inf_nan=False)
    tax_amount: Decimal | None = Field(default=None, ge=0, le=Decimal("9999999999999999.99"), allow_inf_nan=False)
    total_amount: Decimal | None = Field(default=None, ge=0, le=Decimal("9999999999999999.99"), allow_inf_nan=False)
    card_last4: str | None = Field(default=None, pattern=r"^\d{4}$")


class ManualBankTransactionPayload(BaseModel):
    model_config = {"extra": "forbid"}
    business_id: str = Field(min_length=3, max_length=64)
    occurred_at: str = Field(min_length=10, max_length=40)
    direction: str = Field(pattern=r"^(in|out)$")
    amount: int = Field(ge=0, le=9_999_999_999_999_999)
    balance: int | None = Field(default=None, ge=0, le=9_999_999_999_999_999)
    counterparty: str = Field(default="", max_length=200)
    memo: str = Field(default="", max_length=500)
    category: str = Field(default="", max_length=100)
    account_label: str = Field(default="", max_length=100)


class ManualBankTransactionUpdatePayload(BaseModel):
    model_config = {"extra": "forbid"}
    occurred_at: str | None = Field(default=None, min_length=10, max_length=40)
    direction: str | None = Field(default=None, pattern=r"^(in|out)$")
    amount: int | None = Field(default=None, ge=0, le=9_999_999_999_999_999)
    balance: int | None = Field(default=None, ge=0, le=9_999_999_999_999_999)
    counterparty: str | None = Field(default=None, max_length=200)
    memo: str | None = Field(default=None, max_length=500)
    category: str | None = Field(default=None, max_length=100)
    account_label: str | None = Field(default=None, max_length=100)


class JournalSourcePayload(BaseModel):
    model_config = {"extra": "forbid"}
    business_id: str = Field(min_length=3, max_length=64)
    source_type: str = Field(pattern=r"^(uploaded_ledger_row|manual_ledger_entry|card_transaction|bank_transaction)$")
    source_id: UUID


class JournalLinePayload(BaseModel):
    model_config = {"extra": "forbid"}
    side: str = Field(pattern=r"^(debit|credit)$")
    account_code: str = Field(min_length=1, max_length=40)
    account_name: str = Field(min_length=1, max_length=120)
    amount: Decimal = Field(gt=0, le=Decimal("9999999999999999.99"), allow_inf_nan=False)
    tax_code: str = Field(default="", max_length=40)
    memo: str = Field(default="", max_length=500)


class JournalUpdatePayload(BaseModel):
    model_config = {"extra": "forbid"}
    description: str = Field(default="", max_length=500)
    lines: list[JournalLinePayload] = Field(min_length=2, max_length=100)


class JournalTransitionPayload(BaseModel):
    model_config = {"extra": "forbid"}
    action: str = Field(pattern=r"^(approve|post)$")


class TenantBusinessPayload(BaseModel):
    model_config = {"extra": "forbid"}
    id: str = ""
    name: str
    entity_type: str = "individual"
    registration_no: str = ""
    representative: str = ""
    tax_type: str = ""
    opened_at: str = ""
    address: str = ""
    memo: str = ""


class TenantBusinessUpdatePayload(BaseModel):
    model_config = {"extra": "forbid"}
    name: str | None = None
    entity_type: str | None = None
    registration_no: str | None = None
    representative: str | None = None
    tax_type: str | None = None
    opened_at: str | None = None
    address: str | None = None
    memo: str | None = None
    trade_name: str | None = None


class InviteTarget(BaseModel):
    business_id: str
    branch: str = ""


class InviteCreate(BaseModel):
    phone: str = ""
    name: str = ""
    email: str = ""
    branch: str = ""
    targets: list[InviteTarget] = []
    role: str = "member"
    expires_in_hours: int = 72
    memo: str = ""
    email_domain_confirmed: bool = False


class InviteAccept(BaseModel):
    token: str
    name: str = ""
    phone: str = ""
    branch: str = ""
    resident_no: str | None = None
    memo: str = ""
    email_domain_confirmed: bool = False


class JoinRequestCreate(BaseModel):
    name: str
    email: str = ""
    business_id: str = ""
    branch: str = ""
    phone: str = ""
    address: str = ""
    birth_date: str = ""
    resident_no: str | None = None
    nationality: str = "대한민국"
    memo: str = ""
    email_domain_confirmed: bool = False


class ReviewPayload(BaseModel):
    action: str = Field(default="approved")
    memo: str = ""
    duplicate_resolution: str = ""


class EmployeeRoleUpdate(BaseModel):
    role: str
    memo: str = ""


class EmployeeAssignmentUpdate(BaseModel):
    business_id: str = ""
    branch: str | None = None
    memo: str = ""


class EmployeeJoinPolicyUpdate(BaseModel):
    employee_join_auto_approve: bool


class DocumentReviewPayload(BaseModel):
    status: str = "approved"
    memo: str = ""


class ContractSignPayload(BaseModel):
    model_config = {"extra": "forbid"}
    token: str
    signer_name: str = Field(min_length=1, max_length=100)
    consent: bool
    consent_version: str = Field(default="yeoljeong-contract-sign-v1", max_length=80)
    signature_data_uri: str = Field(min_length=100, max_length=350_000)
    bundle_contract_ids: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(default_factory=list, max_length=20)


class AccountUpsertPayload(BaseModel):
    model_config = {"extra": "forbid"}
    account_id: str = ""
    server_account_id: str = ""
    service: str
    username: str = ""
    password: str = Field(
        default="",
        repr=False,
        json_schema_extra={"writeOnly": True},
    )
    api_key: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    client_secret: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    certificate_password: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    account_no: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    account_password: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    business_registration_no: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    label: str = ""
    login_url: str = ""
    business_id: str = "biz-mia"
    branch: str = "열정국밥_미아점"
    institution_code: str = ""
    account_no_masked: str = ""
    business_registration_no_masked: str = ""
    merchant_no: str = ""
    settlement_cycle: str = ""
    collection_mode: str = "browser-automation"
    category: str = ""
    data_scope: str = ""
    required_proof: str = ""
    auth_owner: str = ""
    mfa_method: str = ""
    credential_expires_at: str = ""
    fallback_auth: str = ""
    sync_scope: str = ""
    permission_scope: str = ""
    failure_fallback: str = ""
    memo: str = ""
    auto_sync: bool = False


class SyncPayload(BaseModel):
    services: list[str] = Field(default_factory=list)
    account_id: str = ""
    server_account_id: str = ""
    business_id: str = "biz-mia"
    branch: str = "열정국밥_미아점"
    date_from: str = ""
    date_to: str = ""
    all_businesses: bool = False
    mode: str = ""
    collection_mode: str = ""
    max_orders: int = Field(default=300, ge=1, le=300)
    max_reviews: int = Field(default=300, ge=1, le=300)
    window_days: int = Field(default=1, ge=1, le=7)
    max_backfill_runs: int = Field(default=1, ge=1, le=4)
    checkpoint: dict[str, Any] = Field(default_factory=dict)
    browser_session_id: str = ""
    browser_agent_id: str = ""
    browser_preferred_port: int | None = None
    storage_state_path: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    background: bool = False
    sync_job_id: str = ""
    queued_run_ids: dict[str, str] = Field(default_factory=dict)
    captcha_value: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    captcha_values: dict[str, str] = Field(default_factory=dict, repr=False, json_schema_extra={"writeOnly": True})
    operator_approved: bool = False
    captcha_auto_approved: bool = False
    captcha_approval_scope: dict[str, Any] = Field(default_factory=dict)
    approved_input: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    force_recreate_portal_sessions: bool = False
    force_recreate_bank_browser: bool = False
    force_recreate_browser: bool = False
    close_portal_browser_on_complete: bool = True
    keep_browser_open: bool = False
    require_pc_agent: bool = False
    allow_server_headless_fallback: bool = False
    allowServerHeadlessFallback: bool = False
    auto_open_bank_browser: bool = True
    skip_financial_accounts: bool = False


class ShinhanWindowsCollectorPayload(BaseModel):
    business_id: str = "biz-mia"
    branch: str = "열정국밥_미아점"
    date_from: str = ""
    date_to: str = ""
    bank_account_id: str = ""
    browser_agent_id: str = ""
    pc_agent_id: str = ""
    browser_session_id: str = ""
    browser_preferred_port: int | None = None
    bank_browser_work_key: str = ""
    bank_browser_timeout_seconds: int = Field(default=600, ge=600, le=3600)
    attempt_timeout_seconds: int = Field(default=900, ge=600, le=7200)
    force_recreate_bank_browser: bool = True
    auto_open_bank_browser: bool = True
    close_portal_browser_on_complete: bool = False
    operator_approved: bool = False
    approved_input: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    queue_only: bool = False
    dry_run: bool = False
    skip_security_preflight: bool = False


def _run_delivery_sync_background(payload: dict[str, Any], current_user: dict[str, Any]) -> None:
    try:
        svc.sync_delivery(payload, current_user)
    except Exception as exc:
        logger.exception("yeoljeong_delivery_background_sync_failed: %s", exc)


def _start_delivery_sync_background(payload: dict[str, Any], current_user: dict[str, Any]) -> None:
    worker = threading.Thread(
        target=_run_delivery_sync_background,
        args=(dict(payload), dict(current_user)),
        name=f"yeoljeong-delivery-sync-{str(payload.get('sync_job_id') or 'job')[:24]}",
        daemon=True,
    )
    worker.start()


class CsvImportPayload(BaseModel):
    service: str
    csv_text: str = ""
    filename: str = "settlement.csv"
    business_id: str = "biz-mia"
    branch: str = "열정국밥_미아점"


class DeliveryPortalImportPayload(BaseModel):
    service: str = "baemin"
    record_type: str = "settlements"
    source_text: str
    filename: str = "pc-browser-copy.html"
    business_id: str = "biz-mia"
    branch: str = "열정국밥_미아점"
    date_from: str = ""
    date_to: str = ""


class TransactionCsvImportPayload(BaseModel):
    service: str
    csv_text: str = ""
    filename: str = "transactions.csv"
    business_id: str = "biz-mia"
    branch: str = "열정국밥_미아점"
    source_account_id: str = ""


class BankAccountCreatePayload(BaseModel):
    model_config = {"extra": "forbid"}
    business_id: str
    branch_id: str = ""
    bank_code: str = ""
    bank_name: str = ""
    # 원본 계좌번호는 저장하지 않는다. 마스킹 처리 후 폐기한다.
    account_number: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    account_number_masked: str = ""
    account_holder: str = ""
    account_alias: str = ""
    connection_type: str = "mock"
    connector_type: str = ""
    status: str = "needs_auth"
    institution_code: str = ""
    memo: str = ""
    auto_sync: bool = False
    last_synced_at: str = ""


class BankAccountUpdatePayload(BaseModel):
    model_config = {"extra": "forbid"}
    branch_id: str | None = None
    bank_code: str | None = None
    bank_name: str | None = None
    account_number: str | None = Field(default=None, repr=False, json_schema_extra={"writeOnly": True})
    account_number_masked: str | None = None
    account_holder: str | None = None
    account_alias: str | None = None
    connection_type: str | None = None
    connector_type: str | None = None
    status: str | None = None
    institution_code: str | None = None
    memo: str | None = None
    auto_sync: bool | None = None
    last_synced_at: str | None = None


class BankAccountCredentialPayload(BaseModel):
    model_config = {"extra": "forbid"}
    login_id: str = ""
    username: str = ""
    login_password: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    account_no: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    account_password: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    business_registration_no: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    certificate_password: str = Field(default="", repr=False, json_schema_extra={"writeOnly": True})
    auth_owner: str = ""
    mfa_method: str = ""
    credential_expires_at: str = ""


class BankTransactionEntry(BaseModel):
    model_config = {"extra": "forbid"}
    id: str = ""
    occurred_at: str
    posted_at: str = ""
    direction: str
    amount: float | int | str = 0
    balance: float | int | str | None = None
    counterparty: str = ""
    memo: str = ""
    raw_memo: str = ""
    category: str = ""
    platform_match: str = ""
    settlement_match: str = ""
    source: str = ""
    source_hash: str = ""


class BankTransactionImportPayload(BaseModel):
    model_config = {"extra": "forbid"}
    business_id: str = "biz-mia"
    branch_id: str = ""
    bank_account_id: str
    source: str = "manual"
    transactions: list[BankTransactionEntry] = Field(default_factory=list)


class BankTransactionCsvImportPayload(BaseModel):
    model_config = {"extra": "forbid"}
    business_id: str = "biz-mia"
    branch_id: str = ""
    bank_account_id: str
    source: str = "csv"
    filename: str = "bank-transactions.csv"
    csv_text: str = ""


class BankAccountCollectPayload(BaseModel):
    model_config = {"extra": "forbid"}
    business_id: str = "biz-mia"
    branch_id: str = ""
    date_from: str = ""
    date_to: str = ""
    source: str = "manual"
    transactions: list[BankTransactionEntry] = Field(default_factory=list)
    browser_session_id: str = Field(default="", repr=False)
    browser_work_key: str = ""
    auto_open_browser: bool = False
    browser_agent_id: str = ""
    browser_preferred_port: int | None = None
    force_recreate_browser: bool = False
    browser_timeout_seconds: float = Field(default=120, ge=5, le=300)


class BankQuickInquiryPayload(BaseModel):
    """Secret-free request contract for queued bank quick/simple inquiries."""

    model_config = {"extra": "forbid"}
    business_id: str = ""
    branch_id: str = ""
    date_from: str = ""
    date_to: str = ""
    browser_agent_id: str = ""
    browser_work_key: str = ""
    auto_open_browser: bool = True
    force_recreate_browser: bool = False


@router.get("/session")
async def get_session(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    legacy_access = is_legacy_obys_tenant(current_user)
    if not legacy_access:
        session = await upload_svc.session_for_current_user(current_user)
    else:
        session = await run_in_threadpool(svc.session_for_user, current_user)
    return {**session, "legacy_access": legacy_access}


@router.get("/onboarding/document-types")
async def list_document_types(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"document_types": await run_in_threadpool(svc.list_document_types)}


@router.get("/employees/resignations")
async def list_resignations(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"resignations": await run_in_threadpool(svc.list_resignations, current_user)}


@router.post("/employees/{request_id}/separation")
async def separate_employee(request_id: str, payload: GenericPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await svc.separate_employee(request_id, payload.model_dump(), current_user)


@router.post("/employees/{request_id}/separation/cancel")
async def cancel_employee_separation(request_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await svc.separate_employee(request_id, {}, current_user, cancel=True)


@router.post("/me/resignation")
async def submit_resignation(payload: GenericPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"resignation": await run_in_threadpool(svc.submit_resignation, payload.model_dump(), current_user)}


@router.get("/employees/invites")
async def list_employee_invites(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"invites": await run_in_threadpool(svc.list_invites, current_user)}


@router.post("/employees/invites")
async def create_employee_invite(payload: InviteCreate, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"invite": await run_in_threadpool(svc.create_invite, payload.model_dump(), current_user)}


@router.delete("/employees/invites/{invite_id}")
async def revoke_employee_invite(invite_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"invite": await run_in_threadpool(svc.revoke_invite, invite_id, current_user)}


# This router is already mounted without the legacy/auth dependency.
_INVITE_PUBLIC_LIMIT = 30
_invite_public_hits: dict[str, list[float]] = {}
_invite_public_lock = threading.Lock()


def _invite_client_ip(request: Request) -> str:
    from ipaddress import ip_address, ip_network

    peer = request.client.host if request.client else "unknown"
    try:
        address = ip_address(peer)
        trusted = address.is_loopback or address in ip_network("172.16.0.0/12")
        real = request.headers.get("x-real-ip", "")
        return str(ip_address(real)) if trusted and real else str(address)
    except ValueError:
        return peer


def _limit_public_invite(request: Request) -> None:
    import time

    now = time.monotonic()
    key = _invite_client_ip(request)
    with _invite_public_lock:
        for old_key in list(_invite_public_hits):
            hits = [stamp for stamp in _invite_public_hits[old_key] if now - stamp < 60]
            if hits:
                _invite_public_hits[old_key] = hits
            else:
                del _invite_public_hits[old_key]
        hits = _invite_public_hits.setdefault(key, [])
        if len(hits) >= _INVITE_PUBLIC_LIMIT:
            raise HTTPException(status_code=429, detail="초대 조회가 너무 많습니다. 잠시 후 다시 시도해 주십시오.")
        hits.append(now)


@signed_pdf_link_router.get("/employees/invites/public-resolve")
async def public_resolve_employee_invite(request: Request, token: str = Query(max_length=256)) -> dict[str, Any]:
    _limit_public_invite(request)
    return resident_number.without_ciphertext({"invite": await run_in_threadpool(svc.public_resolve_invite, token)})


@router.get("/employees/invites/resolve")
async def resolve_employee_invite(token: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"invite": await run_in_threadpool(svc.resolve_invite, token)}


@router.post("/employees/invites/accept")
async def accept_employee_invite(request: Request, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    body = await _private_json_object(request)
    try:
        payload = InviteAccept.model_validate(body)
    except ValueError:
        raise HTTPException(400, "직원 정보 입력 형식을 확인하십시오") from None
    result = await svc.accept_invite_with_auto_approval(
        {**payload.model_dump(), "require_resident_no": True}, current_user
    )
    return resident_number.without_ciphertext({key: result[key] for key in (
        "request", "requests", "payroll_link", "auto_approve", "token", "tenant_id",
        "session_version", "user_id", "email", "name", "session_switch", "personal_tenant_archive", "message"
    ) if key in result})


@router.get("/employees/join-requests")
async def list_employee_join_requests(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return resident_number.without_ciphertext({"requests": await run_in_threadpool(svc.list_join_requests, current_user)})


@router.post("/employees/join-requests")
async def create_employee_join_request(request: Request, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    # 저장 직후 자동승인(스위치 on · 본인 계정 요청 · 직원 역할). 자동승인 실패는 가입 응답을 실패시키지 않는다.
    body = await _private_json_object(request)
    try:
        payload = JoinRequestCreate.model_validate(body)
    except ValueError:
        raise HTTPException(400, "직원 정보 입력 형식을 확인하십시오") from None
    return resident_number.without_ciphertext(await svc.create_join_request_with_auto_approval(
        {**payload.model_dump(), "require_resident_no": True}, current_user
    ))


@router.patch("/employees/join-requests/{request_id}")
async def review_employee_join_request(request_id: str, payload: ReviewPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    # 승인 → 고용주 테넌트 member 연결, 반려 → 회수. 결과는 membership 에 담는다.
    return resident_number.without_ciphertext(await svc.review_join_request_with_membership(
        request_id, payload.action, payload.memo, current_user, duplicate_resolution=payload.duplicate_resolution
    ))


@router.get("/employees/approved")
async def list_approved_employees(
    business_id: str | None = None,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    return {"employees": await run_in_threadpool(svc.list_approved_employees, current_user, business_id)}


@router.put("/employees/approved/{request_id}/resident-number")
async def update_employee_resident_number(
    request_id: str, request: Request, current_user: dict = Depends(get_current_user),
) -> dict[str, str]:
    payload = await _private_json_object(request)
    return await run_in_threadpool(
        svc.update_employee_resident_number, request_id, payload.get("resident_no"), current_user,
        confirmed_birth_date=payload.get("confirmed_birth_date"),
    )


@router.post("/employees/approved/{request_id}/resident-number/reveal")
async def reveal_employee_resident_number(
    request_id: str, response: Response, current_user: dict = Depends(get_current_user),
) -> dict[str, str]:
    number = await run_in_threadpool(svc.reveal_employee_resident_number, request_id, current_user)
    response.headers["Cache-Control"] = "private, no-store"
    return {"resident_no": number}


@router.post("/employees/approved/{request_id}/resident-number/suggest/{document_id}")
async def suggest_employee_resident_number(
    request_id: str, document_id: str, response: Response, current_user: dict = Depends(get_current_user),
) -> dict[str, str]:
    response.headers["Cache-Control"] = "private, no-store"
    number = await svc.suggest_employee_resident_number(request_id, document_id, current_user)
    return {"resident_no": number}


@router.get("/employees/archived")
async def archived_employees(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"employees": await run_in_threadpool(svc.list_archived_employees, current_user)}


@router.delete("/employees/approved/{request_id}")
async def archive_employee(request_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await svc._run_shielded(svc.archive_employee(request_id, current_user))


@router.post("/employees/approved/{request_id}/restore")
async def restore_employee(request_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await svc._run_shielded(svc.archive_employee(request_id, current_user, restore=True))


@router.patch("/employees/approved/{request_id}/role")
async def update_approved_employee_role(
    request_id: str,
    payload: EmployeeRoleUpdate,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    return {
        "employee": await svc.update_approved_employee_role_serialized(
            request_id,
            payload.role,
            payload.memo,
            current_user,
        )
    }


@router.patch("/employees/approved/{request_id}/assignment")
async def update_approved_employee_assignment(
    request_id: str,
    payload: EmployeeAssignmentUpdate,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    # 승인된 직원의 사업자·지점 변경(관리자만). 다른 고용주 테넌트로 이동하면 양쪽 관리자 권한이 필요하다.
    return await svc.reassign_approved_employee(request_id, payload.model_dump(), current_user)


@router.get("/employees/assignment-targets")
async def list_employee_assignment_targets(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"targets": await svc.list_assignment_targets(current_user)}


@router.get("/employees/join-policy")
async def get_employee_join_policy(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(svc.get_employee_join_policy, current_user)


@router.put("/employees/join-policy")
async def set_employee_join_policy(payload: EmployeeJoinPolicyUpdate, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(svc.set_employee_join_policy, payload.model_dump(), current_user)


@router.post("/employees/approved/{request_id}/resync-employment")
async def resync_employee_employment(request_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    # 서명 완료 계약서에서 고용조건 스냅샷을 다시 만든다. 관리자만.
    return await run_in_threadpool(svc.resync_employee_employment, request_id, current_user)


@router.get("/employees/approved/{request_id}/employment-history")
async def employee_employment_history(request_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(svc.employee_employment_history, request_id, current_user)


@router.get("/employees/approved/{request_id}/work-pattern")
async def get_employee_work_pattern(request_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(svc.get_employee_work_pattern, request_id, current_user)


@router.put("/employees/approved/{request_id}/work-pattern")
async def set_employee_work_pattern(request_id: str, payload: GenericPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    # 근태설정의 직원별 근무 요일·예정 시간대. 계약서 본문에는 쓰지 않는다.
    return await run_in_threadpool(svc.set_employee_work_pattern, request_id, payload.model_dump(), current_user)


@router.get("/employees/approved/{request_id}/work-pattern/gaps")
async def employee_work_pattern_gaps(
    request_id: str, payroll_month: str = "", current_user: dict = Depends(get_current_user)
) -> dict[str, Any]:
    return await run_in_threadpool(svc.employee_work_pattern_gaps, request_id, payroll_month, current_user)


@router.get("/onboarding/documents")
async def list_onboarding_documents(
    business_id: str | None = None,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    return {"documents": await run_in_threadpool(svc.list_onboarding_documents, current_user, business_id)}


@router.post("/onboarding/documents")
async def upload_onboarding_document(
    employee_name: str = Form(...),
    employee_email: str = Form(...),
    branch: str = Form(""),
    employee_request_id: str = Form(""),
    business_id: str = Form(""),
    document_type: str = Form(...),
    issue_date: str = Form(""),
    expires_at: str = Form(""),
    memo: str = Form(""),
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    document = await svc.save_onboarding_document(
        employee_name=employee_name,
        employee_email=employee_email,
        branch=branch,
        employee_request_id=employee_request_id,
        business_id=business_id,
        document_type=document_type,
        issue_date=issue_date,
        expires_at=expires_at,
        memo=memo,
        upload=file,
        user=current_user,
    )
    return {"document": document}


@router.get("/onboarding/documents/{document_id}/download")
async def download_onboarding_document(document_id: str, current_user: dict = Depends(get_current_user)) -> FileResponse:
    document, path = await run_in_threadpool(svc.get_onboarding_document, document_id, current_user)
    return FileResponse(path, media_type=document.get("content_type") or "application/octet-stream", filename=document.get("original_filename") or path.name)


@router.get("/onboarding/documents/{document_id}/preview")
async def preview_onboarding_document(document_id: str, current_user: Annotated[dict, Depends(get_current_user)]) -> FileResponse:
    document, path = await run_in_threadpool(svc.get_onboarding_document, document_id, current_user)
    media_type = str(document.get("content_type") or "").split(";", 1)[0].lower()
    if media_type not in {"application/pdf", "image/jpeg", "image/png", "image/webp"}:
        raise HTTPException(status_code=415, detail="바로보기를 지원하지 않는 형식입니다. 내려받기를 이용하십시오")
    return FileResponse(
        path, media_type=media_type, filename=document.get("original_filename") or path.name,
        content_disposition_type="inline",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.post("/onboarding/documents/{document_id}/bankbook-extract")
async def reextract_bankbook_document(document_id: str, update_contracts: bool = True, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"document": await svc.reextract_bankbook_document(document_id, current_user, update_contracts=update_contracts)}


@router.patch("/onboarding/documents/{document_id}/review")
async def review_onboarding_document(document_id: str, payload: DocumentReviewPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"document": await run_in_threadpool(svc.review_onboarding_document, document_id, payload.status, payload.memo, current_user)}


@router.delete("/onboarding/documents/{document_id}")
async def delete_onboarding_document(document_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, bool]:
    await run_in_threadpool(svc.delete_onboarding_document, document_id, current_user)
    return {"ok": True}


class BusinessDocumentUpdatePayload(BaseModel):
    model_config = {"extra": "forbid"}
    # 파일 교체는 재업로드로만 한다. 여기서는 메타만 고친다.
    document_type: str | None = Field(default=None, max_length=64)
    issue_date: str | None = Field(default=None, max_length=10)
    expires_at: str | None = Field(default=None, max_length=10)
    memo: str | None = Field(default=None, max_length=1000)


@router.get("/business-documents")
async def list_business_documents(
    business_id: str | None = None,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    return await run_in_threadpool(svc.list_business_documents, current_user, business_id)


@router.post("/business-documents", status_code=201)
async def upload_business_document(
    business_id: str = Form(...),
    document_type: str = Form(...),
    issue_date: str = Form(""),
    expires_at: str = Form(""),
    memo: str = Form(""),
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    # 권한·소속을 먼저 본다 — 비관리자·타 사업자의 본문은 읽지도 않는다.
    await run_in_threadpool(svc._business_document_scope, business_id, current_user)
    data = await _read_limited_upload(file)
    document = await run_in_threadpool(
        partial(
            svc.save_business_document,
            business_id=business_id,
            document_type=document_type,
            issue_date=issue_date,
            expires_at=expires_at,
            memo=memo,
            filename=file.filename or "document.bin",
            content_type=file.content_type or "application/octet-stream",
            data=data,
            user=current_user,
        )
    )
    return {"document": document}


@router.get("/business-documents/{document_id}/download")
async def download_business_document(document_id: str, current_user: dict = Depends(get_current_user)) -> FileResponse:
    document, path = await run_in_threadpool(svc.get_business_document_file, document_id, current_user)
    return FileResponse(
        path,
        media_type=document.get("content_type") or "application/octet-stream",
        filename=document.get("original_filename") or path.name,
        headers={"Cache-Control": "no-store"},
    )


@router.patch("/business-documents/{document_id}")
async def update_business_document(
    document_id: str,
    payload: BusinessDocumentUpdatePayload,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    changes = payload.model_dump(exclude_unset=True)
    return {"document": await run_in_threadpool(svc.update_business_document, document_id, changes, current_user)}


@router.delete("/business-documents/{document_id}")
async def delete_business_document(document_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, bool]:
    await run_in_threadpool(svc.delete_business_document, document_id, current_user)
    return {"ok": True}


class ContractRrnSetting(BaseModel):
    contract_show_full_rrn: StrictBool


@router.put("/businesses/{business_id}/contract-rrn-setting")
async def set_contract_rrn_setting(
    business_id: str, payload: ContractRrnSetting, current_user: dict = Depends(get_current_user),
) -> dict[str, bool]:
    return await run_in_threadpool(svc.set_contract_rrn_setting, business_id, payload.contract_show_full_rrn, current_user)


@router.get("/contracts")
async def list_contracts(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"contracts": await run_in_threadpool(svc.list_contracts, current_user)}


@router.get("/contracts/creation-reference")
async def contract_creation_reference(employee_request_id: str, business_id: str, response: Response,
                                      current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    response.headers["Cache-Control"] = "private, no-store"
    return await run_in_threadpool(svc.contract_creation_reference, employee_request_id, business_id, current_user)


@router.post("/contracts")
async def save_contract(request: Request, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    payload = await _private_json_object(request)
    return {"contract": await run_in_threadpool(svc.save_contract, payload, current_user)}


@router.post("/contracts/resident-number-preview")
async def contract_resident_number_preview(
    request: Request, response: Response, current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "private, no-store"
    payload = await _private_json_object(request)
    return await run_in_threadpool(svc.contract_resident_number_preview, payload, current_user)


@router.post("/contracts/{contract_id}/request-signature")
async def request_contract_signature(contract_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    # 알림 실패는 200 을 유지하고 notify.status 로만 알린다.
    return await run_in_threadpool(svc.request_contract_signature_with_notice, contract_id, current_user)


@router.get("/contracts/{contract_id}/signature-duplicate-check")
async def check_contract_signature_duplicates(contract_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(svc.contract_signature_duplicate_check, contract_id, current_user)


@router.post("/contracts/{contract_id}/resend-signature-notice")
async def resend_contract_signature_notice(contract_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(svc.resend_contract_signature_notice, contract_id, current_user)


@router.get("/contracts/{contract_id}/signed-pdf")
async def download_signed_contract_pdf(
    contract_id: str, request: Request, current_user: dict = Depends(get_current_user)
) -> FileResponse:
    client = summarize_client(request.headers.get("user-agent"))
    path, filename = await run_in_threadpool(svc.signed_contract_pdf_for_download, contract_id, current_user, client)
    return FileResponse(path, media_type="application/pdf", filename=filename, headers={"Cache-Control": "no-store"})


@router.post("/contracts/{contract_id}/signed-pdf/link")
async def create_signed_contract_pdf_link(
    contract_id: str, request: Request, current_user: dict = Depends(get_current_user)
) -> Response:
    client = summarize_client(request.headers.get("user-agent"))
    link = await run_in_threadpool(svc.issue_signed_pdf_link, contract_id, current_user, client)
    return Response(
        content=json.dumps(resident_number.without_ciphertext(link), ensure_ascii=False),
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


@signed_pdf_link_router.get("/contracts/signed-pdf/t/{token}")
async def open_signed_contract_pdf_by_link(token: str, request: Request) -> FileResponse:
    client = summarize_client(request.headers.get("user-agent"))
    # X-Forwarded-For 의 마지막 항목은 앞단 Apache 가 붙인 실제 접속 주소다 — 첫 항목은 요청자가 쓸 수 있다.
    forwarded_for = str(request.headers.get("x-forwarded-for") or "").rsplit(",", 1)[-1].strip()
    client_ip = forwarded_for or (request.client.host if request.client else "")
    path, filename = await run_in_threadpool(
        svc.redeem_signed_pdf_link, token, client, "range" in request.headers, client_ip
    )
    return FileResponse(
        path,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(filename, safe='')}",
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/contracts/{contract_id}/signed-pdf/regenerate")
async def regenerate_signed_contract_pdf(contract_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(svc.regenerate_signed_contract_pdf, contract_id, current_user)


@router.get("/contracts/pending-signature")
async def list_pending_signature_contracts(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(svc.list_pending_signature_contracts, current_user)


@router.post("/contracts/signing-renewal")
async def request_contract_signature_renewal(payload: GenericPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(svc.request_contract_signature_renewal, payload.model_dump(), current_user)


@router.get("/contracts/{contract_id}/signing-view")
async def get_contract_signing_view_by_id(
    contract_id: str, response: Response, current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "private, no-store"
    return await run_in_threadpool(svc.get_contract_signing_view_by_id, contract_id, current_user)


@router.get("/contracts/signing/{token}")
async def get_contract_signing(
    token: str, response: Response, current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "private, no-store"
    return await run_in_threadpool(svc.get_contract_signing_view, token, current_user)


@router.post("/contracts/signing")
async def sign_contract(
    payload: ContractSignPayload,
    request: Request,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    forwarded_for = str(request.headers.get("x-forwarded-for") or "").split(",", 1)[0].strip()
    client_ip = forwarded_for or (request.client.host if request.client else "")
    sign_payload = {
        **payload.model_dump(),
        "audit_ip": client_ip[:64],
        "audit_user_agent": str(request.headers.get("user-agent") or "")[:512],
    }
    return await run_in_threadpool(svc.sign_contract_and_deliver, sign_payload, current_user)


@router.delete("/contracts/{contract_id}")
async def delete_contract(contract_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, bool]:
    await run_in_threadpool(svc.delete_contract, contract_id, current_user)
    return {"ok": True}


@router.get("/payroll")
async def list_payroll(
    payroll_month: str = "",
    include_history: bool = False,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    return {"statements": await run_in_threadpool(svc.list_payroll, current_user, payroll_month, include_history)}


@router.get("/payroll/list-people")
async def payroll_list_people(
    business_id: str, payroll_month: str, current_user: dict = Depends(get_current_user)
) -> dict[str, Any]:
    return await run_in_threadpool(svc.payroll_list_people, current_user, business_id, payroll_month)


@router.get("/payroll/bank-matches")
async def payroll_bank_matches(
    business_id: str, payroll_month: str, response: Response, current_user: Annotated[dict, Depends(get_current_user)],
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(svc.payroll_bank_matches, current_user, business_id, payroll_month)


@router.post("/payroll/{statement_id}/pay-from-bank")
async def pay_payroll_from_bank(
    statement_id: str, payload: PayrollBankPayment, response: Response, current_user: Annotated[dict, Depends(get_current_user)],
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return {"statement": await run_in_threadpool(
        svc.pay_payroll_from_bank, statement_id, current_user, [str(key) for key in payload.bank_item_ids],
    )}


@router.get("/payroll/bulk-transfer/preview")
async def payroll_bulk_transfer_preview(
    business_id: str, month: str, include_draft: bool = False,
    current_user: dict = Depends(get_current_user),
) -> JSONResponse:
    result = await run_in_threadpool(bulk_transfer.load, current_user, business_id, month, include_draft)
    return JSONResponse(resident_number.without_ciphertext(result.preview()), headers={"Cache-Control": "no-store"})


@router.get("/payroll/bulk-transfer")
async def payroll_bulk_transfer_download(
    business_id: str, month: str, include_draft: bool = False,
    recipient_memo: str | None = None, sender_memo: str | None = None,
    current_user: dict = Depends(get_current_user),
) -> Response:
    data, filename = await run_in_threadpool(
        bulk_transfer.export, current_user, business_id, month, include_draft, recipient_memo, sender_memo,
    )
    return Response(
        data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
            "Cache-Control": "no-store",
        },
    )


@router.get("/payroll/defaults")
async def payroll_defaults(
    employee_email: str,
    payroll_month: str = "",
    employee_request_id: str = "",
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    # 계약 기본값과 근거만 돌려준다. 저장·확정은 하지 않는다.
    return await run_in_threadpool(svc.payroll_defaults, employee_email, payroll_month, current_user, employee_request_id)


@router.post("/payroll")
async def save_payroll(payload: GenericPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"statement": await run_in_threadpool(svc.save_payroll, payload.model_dump(), current_user)}


@router.post("/payroll/deductions/preview")
async def preview_payroll_deductions(payload: GenericPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    # 저장하지 않는다. 화면이 입력을 바꿀 때마다 공제를 서버 정본 계산으로 다시 보여 준다.
    return await run_in_threadpool(svc.preview_payroll_deductions, payload.model_dump(), current_user)


@router.post("/payroll/draft-from-attendance")
async def payroll_draft_from_attendance(payload: GenericPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"statement": await run_in_threadpool(svc.payroll_draft_from_attendance, payload.model_dump(), current_user)}


@router.post("/payroll/draft-from-contract")
async def payroll_draft_from_contract(payload: GenericPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"statement": await run_in_threadpool(svc.payroll_draft_from_contract, payload.model_dump(), current_user)}


@router.post("/payroll/delivery-consent")
async def payroll_delivery_consent(payload: GenericPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"consent": await run_in_threadpool(svc.record_payroll_delivery_consent, payload.model_dump(), current_user)}


@router.post("/payroll/bulk-pay")
async def bulk_pay_payroll(payload: PayrollBulkPayPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(
        svc.bulk_pay_payroll, payload.statement_ids, current_user, payload.paid_date, payload.paid_source,
    )


@router.post("/payroll/{statement_id}/confirm")
async def confirm_payroll(statement_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"statement": await run_in_threadpool(svc.confirm_payroll, statement_id, current_user)}


@router.post("/payroll/{statement_id}/unconfirm")
async def unconfirm_payroll(
    statement_id: str, payload: GenericPayload | None = None, current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    result = await run_in_threadpool(svc.unconfirm_payroll, statement_id, payload.model_dump() if payload else {}, current_user)
    delivered_warning = result.pop("delivered_warning", False)
    warning = result.pop("warning", "")
    return {"statement": result, "delivered_warning": delivered_warning, **({"warning": warning} if warning else {})}


@router.post("/payroll/{statement_id}/pay")
async def pay_payroll(
    statement_id: str, payload: GenericPayload | None = None, current_user: dict = Depends(get_current_user)
) -> dict[str, Any]:
    body = _payroll_payment_body(payload)
    return {"statement": await run_in_threadpool(
        svc.pay_payroll, statement_id, current_user, body.get("paid_amount"), body.get("paid_date"), body.get("paid_source"),
    )}


@router.post("/payroll/{statement_id}/payout")
async def record_payroll_payout(statement_id: str, payload: GenericPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    body = _payroll_payment_body(payload)
    return {"statement": await run_in_threadpool(
        svc.record_payroll_payout, statement_id, current_user, body.get("paid_amount"), body.get("paid_date"), body.get("paid_source"),
    )}


@router.post("/payroll/{statement_id}/payout-diff-resolution")
async def set_payroll_payout_diff_resolution(statement_id: str, payload: GenericPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"statement": await run_in_threadpool(svc.set_payroll_payout_diff_resolution, statement_id, current_user, payload.model_dump())}


@router.delete("/payroll/{statement_id}/payout-diff-resolution")
async def cancel_payroll_payout_diff_resolution(statement_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"statement": await run_in_threadpool(svc.cancel_payroll_payout_diff_resolution, statement_id, current_user)}


@router.post("/payroll/{statement_id}/payout-diff-resolution/complete")
async def complete_payroll_payout_diff_resolution(statement_id: str, payload: GenericPayload | None = None, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    body = payload.model_dump() if payload else {}
    return {"statement": await run_in_threadpool(svc.complete_payroll_payout_diff_resolution, statement_id, current_user, body.get("date"))}


@router.get("/payroll/{statement_id}/versions")
async def payroll_versions(statement_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"versions": await run_in_threadpool(svc.payroll_versions, statement_id, current_user)}


@router.get("/payroll/{statement_id}/pdf")
async def payroll_pdf(statement_id: str, current_user: dict = Depends(get_current_user)) -> Response:
    data, filename = await run_in_threadpool(svc.payroll_pdf_for_download, statement_id, current_user)
    headers = {"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"}
    return Response(content=data, media_type="application/pdf", headers=headers)


@router.post("/payroll/{statement_id}/deliver")
async def deliver_payroll(statement_id: str, resend: bool = False, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(partial(svc.deliver_payroll, statement_id, current_user, resend=resend))


@router.delete("/payroll/{statement_id}")
async def delete_payroll(statement_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, bool]:
    await run_in_threadpool(svc.delete_payroll, statement_id, current_user)
    return {"ok": True}


@router.get("/accounts")
async def list_accounts(business_id: str | None = None, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"accounts": await run_in_threadpool(svc.list_accounts, current_user, business_id)}


@router.get("/settings")
async def get_settings(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await svc.get_settings_persisted(current_user)


@router.put("/settings")
async def save_settings(payload: GenericPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await svc.save_settings_persisted(payload.model_dump(), current_user)


@router.get("/tenant-registry/businesses")
async def list_tenant_businesses(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    businesses = await upload_svc.list_businesses(user=current_user)
    return {"businesses": businesses, "count": len(businesses)}


@router.post("/tenant-registry/businesses", status_code=201)
async def create_tenant_business(
    payload: TenantBusinessPayload,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    return {"business": await upload_svc.create_business(user=current_user, payload=payload.model_dump())}


@router.patch("/tenant-registry/businesses/{business_id}")
async def update_tenant_business(
    business_id: str,
    payload: TenantBusinessUpdatePayload,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    return {"business": await upload_svc.update_business(user=current_user, business_id=business_id, payload=payload.model_dump(exclude_unset=True))}


@router.get("/storage-status")
async def get_storage_status(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await svc.get_storage_status(current_user)


@router.post("/accounts")
async def upsert_account(
    payload: AccountUpsertPayload,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    data = payload.model_dump()
    account = await run_in_threadpool(svc.upsert_account, data, current_user)
    response: dict[str, Any] = {"account": account}
    service = str(data.get("service") or "")
    if data.get("auto_sync") and service in svc.PLATFORM_LABELS:
        sync_payload = {
            "services": [service],
            "account_id": account.get("id") or data.get("account_id") or data.get("server_account_id") or "",
            "business_id": account.get("business_id") or data.get("business_id") or "biz-mia",
            "branch": account.get("branch") or data.get("branch") or "열정국밥_미아점",
        }
        queued = await run_in_threadpool(svc.queue_delivery_sync, sync_payload, current_user)
        _start_delivery_sync_background(
            {
                **sync_payload,
                "sync_job_id": queued.get("job_id") or "",
                "queued_run_ids": queued.get("queued_run_ids") or {},
            },
            current_user,
        )
        response["sync"] = queued
    elif data.get("auto_sync") and service in svc.FINANCIAL_TRANSACTION_SERVICES:
        response["sync"] = await run_in_threadpool(
            svc.sync_financial_transactions,
            {
                "services": [service],
                "account_id": account.get("id") or data.get("account_id") or data.get("server_account_id") or "",
                "business_id": data.get("business_id") or account.get("business_id") or "biz-mia",
                "branch": data.get("branch") or account.get("branch") or "열정국밥_미아점",
            },
            current_user,
        )
    return response


@router.delete("/accounts/{account_id}")
async def delete_account(account_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, bool]:
    await run_in_threadpool(svc.delete_account, account_id, current_user)
    return {"ok": True}


@router.get("/settlements")
async def list_settlements(business_id: str | None = None, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"settlements": await run_in_threadpool(svc.list_settlements, current_user, business_id)}


@router.get("/integration-evidence")
async def list_integration_evidence(
    business_id: str | None = None,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    return {"evidence": await run_in_threadpool(svc.list_integration_evidence, current_user, business_id)}


@router.post("/integration-evidence")
async def upload_integration_evidence(
    service: str = Form(...),
    business_id: str = Form("biz-mia"),
    branch: str = Form(""),
    document_kind: str = Form("other"),
    vendor: str = Form(""),
    amount: int = Form(0),
    memo: str = Form(""),
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    return await svc.save_integration_evidence(
        service=service,
        business_id=business_id,
        branch=branch,
        document_kind=document_kind,
        vendor=vendor,
        amount=amount,
        memo=memo,
        upload=file,
        user=current_user,
    )


@router.get("/integration-evidence/{evidence_id}/download")
async def download_integration_evidence(evidence_id: str, current_user: dict = Depends(get_current_user)) -> FileResponse:
    document, path = await run_in_threadpool(svc.get_integration_evidence, evidence_id, current_user)
    return FileResponse(path, media_type=document.get("content_type") or "application/octet-stream", filename=document.get("original_filename") or path.name)


@router.get("/sales")
async def list_sales(business_id: str | None = None, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"sales": await run_in_threadpool(svc.list_sales, current_user, business_id)}


async def _read_limited_upload(file: UploadFile) -> bytes:
    chunks: list[bytes] = []
    size = 0
    try:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > upload_svc.MAX_BYTES:
                raise HTTPException(status_code=413, detail="파일은 10MB 이하여야 합니다")
            chunks.append(chunk)
    finally:
        await file.close()
    return b"".join(chunks)


@router.post("/uploads", status_code=201)
async def upload_ledger_file(
    business_id: str = Form(...),
    category: str = Form(...),
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    data = await _read_limited_upload(file)
    return await upload_svc.create_upload(user=current_user, business_id=business_id, category=category, filename=file.filename or "upload.bin", content_type=file.content_type or "application/octet-stream", data=data)


@router.post("/uploads/preview")
async def preview_ledger_file(
    business_id: str = Form(...),
    category: str = Form(...),
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    # Business scope is checked without persisting the file or parsed rows.
    data = await _read_limited_upload(file)
    preview = upload_svc.preview_upload(category=category, filename=file.filename or "upload.bin", content_type=file.content_type or "application/octet-stream", data=data)
    tenant_id = upload_svc._tenant(current_user)
    conn = await upload_svc._connect()
    try:
        await upload_svc._require_business(conn, tenant_id, business_id)
        existing = await conn.fetchval(
            "SELECT COUNT(*) FROM yeoljeong_uploaded_ledger_rows WHERE tenant_id=$1 AND business_id=$2 AND category=$3 AND source_hash=ANY($4::text[])",
            tenant_id, business_id, category, preview.pop("source_hashes"),
        )
    finally:
        await conn.close()
    preview["duplicate_rows"] += int(existing or 0)
    return preview


@router.post("/uploads/commit", status_code=201)
async def commit_ledger_file(
    business_id: str = Form(...),
    category: str = Form(...),
    confirmed_sha256: str = Form(...),
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    data = await _read_limited_upload(file)
    if hashlib.sha256(data).hexdigest() != confirmed_sha256:
        raise HTTPException(status_code=409, detail="미리보기 이후 파일이 변경되었습니다. 다시 검증하십시오")
    return await upload_svc.create_upload(
        user=current_user, business_id=business_id, category=category,
        filename=file.filename or "upload.bin", content_type=file.content_type or "application/octet-stream", data=data,
    )


@router.get("/uploads")
async def list_ledger_uploads(
    business_id: str,
    category: str | None = None,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    uploads = await upload_svc.list_uploads(user=current_user, business_id=business_id, category=category)
    return {"uploads": uploads, "count": len(uploads)}


@router.post("/card-uploads", status_code=201)
async def upload_card_file(
    business_id: str = Form(...),
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    data = await _read_limited_upload(file)
    return await upload_svc.create_card_upload(
        user=current_user, business_id=business_id,
        filename=file.filename or "card-upload.bin",
        content_type=file.content_type or "application/octet-stream", data=data,
    )


@router.get("/card-uploads")
async def list_card_uploads(
    business_id: str,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    uploads = await upload_svc.list_card_uploads(user=current_user, business_id=business_id)
    return {"uploads": uploads, "count": len(uploads)}


@router.get("/card-uploads/{upload_id}/download")
async def download_card_upload(upload_id: UUID, current_user: dict = Depends(get_current_user)) -> FileResponse:
    path, filename, content_type = await upload_svc.download_card_upload(user=current_user, upload_id=upload_id)
    return FileResponse(path, media_type=content_type, filename=filename)


@router.delete("/card-uploads/{upload_id}")
async def delete_card_upload(upload_id: UUID, current_user: dict = Depends(get_current_user)) -> dict[str, bool]:
    await upload_svc.delete_card_upload(user=current_user, upload_id=upload_id)
    return {"ok": True}


async def _read_registration_upload(file: UploadFile) -> bytes:
    try:
        return await _read_limited_upload(file)
    except HTTPException as exc:
        raise HTTPException(status_code=400, detail=exc.detail) from exc


@router.post("/businesses/{business_id}/registration-document", status_code=201)
async def upload_business_registration_document(
    business_id: str,
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    upload_svc._require_admin(current_user)
    data = await _read_registration_upload(file)
    document = await upload_svc.create_registration_document(
        user=current_user, business_id=business_id,
        filename=file.filename or "registration.bin",
        content_type=file.content_type or "application/octet-stream", data=data,
    )
    return {"document": document}


@router.get("/businesses/{business_id}/registration-document")
async def list_business_registration_documents(
    business_id: str,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    return await upload_svc.list_registration_documents(user=current_user, business_id=business_id)


@router.get("/businesses/{business_id}/registration-document/{document_id}/download")
async def download_business_registration_document(
    business_id: str,
    document_id: UUID,
    current_user: dict = Depends(get_current_user),
) -> FileResponse:
    path, filename, content_type = await upload_svc.registration_document_download(
        user=current_user, business_id=business_id, document_id=document_id,
    )
    return FileResponse(path, media_type=content_type, filename=filename, headers={"Cache-Control": "no-store"})


@router.post("/businesses/{business_id}/registration-document/{document_id}/ocr")
async def suggest_business_registration_from_ocr(
    business_id: str,
    document_id: UUID,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    # 제안 전용. 사업자 레코드는 바꾸지 않는다 — 저장은 관리자가 확인 후 기존 경로로 한다.
    return await registration_ocr.suggest_from_document(
        user=current_user, business_id=business_id, document_id=document_id,
    )


@router.delete("/businesses/{business_id}/registration-document/{document_id}")
async def delete_business_registration_document(
    business_id: str,
    document_id: UUID,
    current_user: dict = Depends(get_current_user),
) -> dict[str, bool]:
    await upload_svc.delete_registration_document(user=current_user, business_id=business_id, document_id=document_id)
    return {"ok": True}


@router.get("/uploaded-ledger")
async def list_uploaded_ledger(
    business_id: str,
    category: str,
    limit: int = 500,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    rows = await upload_svc.list_ledger_rows(user=current_user, business_id=business_id, category=category, limit=limit)
    return {"rows": rows, "count": len(rows)}


@router.get("/ledger-entries")
async def list_manual_ledger_entries(business_id: str, category: str, date_from: str | None = None, date_to: str | None = None, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    rows = await upload_svc.list_manual_entries(user=current_user, business_id=business_id, category=category, date_from=date_from, date_to=date_to)
    return {"entries": rows, "count": len(rows)}


@router.post("/ledger-entries/{category}", status_code=201)
async def create_manual_ledger_entry(category: str, payload: ManualLedgerPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"entry": await upload_svc.create_manual_entry(user=current_user, category=category, payload=payload.model_dump())}


@router.get("/ledger-entries/{category}/{entry_id}")
async def get_manual_ledger_entry(category: str, entry_id: UUID, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"entry": await upload_svc.get_manual_entry(user=current_user, category=category, entry_id=entry_id)}


@router.patch("/ledger-entries/{category}/{entry_id}")
async def update_manual_ledger_entry(category: str, entry_id: UUID, payload: ManualLedgerUpdatePayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"entry": await upload_svc.update_manual_entry(user=current_user, category=category, entry_id=entry_id, payload=payload.model_dump(exclude_unset=True))}


@router.delete("/ledger-entries/{category}/{entry_id}")
async def delete_manual_ledger_entry(category: str, entry_id: UUID, current_user: dict = Depends(get_current_user)) -> dict[str, bool]:
    await upload_svc.delete_manual_entry(user=current_user, category=category, entry_id=entry_id)
    return {"ok": True}


@router.get("/card-transactions")
async def list_card_transactions(business_id: str, date_from: str | None = None, date_to: str | None = None, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    rows = await upload_svc.list_card_transactions(user=current_user, business_id=business_id, date_from=date_from, date_to=date_to)
    return {"card_transactions": rows, "count": len(rows)}


@router.post("/card-transactions", status_code=201)
async def create_card_transaction(payload: CardTransactionPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"card_transaction": await upload_svc.create_card_transaction(user=current_user, payload=payload.model_dump())}


@router.get("/card-transactions/{transaction_id}")
async def get_card_transaction(transaction_id: UUID, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"card_transaction": await upload_svc.get_card_transaction(user=current_user, transaction_id=transaction_id)}


@router.patch("/card-transactions/{transaction_id}")
async def update_card_transaction(transaction_id: UUID, payload: CardTransactionUpdatePayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"card_transaction": await upload_svc.update_card_transaction(user=current_user, transaction_id=transaction_id, payload=payload.model_dump(exclude_unset=True))}


@router.delete("/card-transactions/{transaction_id}")
async def delete_card_transaction(transaction_id: UUID, current_user: dict = Depends(get_current_user)) -> dict[str, bool]:
    await upload_svc.delete_card_transaction(user=current_user, transaction_id=transaction_id)
    return {"ok": True}


@router.get("/ledger-bank-transactions")
async def list_manual_bank_transactions(
    business_id: str,
    date_from: str | None = None,
    date_to: str | None = None,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    rows = await upload_svc.list_bank_transactions(
        user=current_user, business_id=business_id, date_from=date_from, date_to=date_to
    )
    return {"bank_transactions": rows, "count": len(rows)}


@router.post("/ledger-bank-transactions", status_code=201)
async def create_manual_bank_transaction(
    payload: ManualBankTransactionPayload,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    row = await upload_svc.create_bank_transaction(user=current_user, payload=payload.model_dump())
    return {"bank_transaction": row}


@router.get("/ledger-bank-transactions/{transaction_id}")
async def get_manual_bank_transaction(
    transaction_id: UUID,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    row = await upload_svc.get_bank_transaction(user=current_user, transaction_id=transaction_id)
    return {"bank_transaction": row}


@router.patch("/ledger-bank-transactions/{transaction_id}")
async def update_manual_bank_transaction(
    transaction_id: UUID,
    payload: ManualBankTransactionUpdatePayload,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    row = await upload_svc.update_bank_transaction(
        user=current_user, transaction_id=transaction_id, payload=payload.model_dump(exclude_unset=True)
    )
    return {"bank_transaction": row}


@router.delete("/ledger-bank-transactions/{transaction_id}")
async def delete_manual_bank_transaction(
    transaction_id: UUID,
    current_user: dict = Depends(get_current_user),
) -> dict[str, bool]:
    await upload_svc.delete_bank_transaction(user=current_user, transaction_id=transaction_id)
    return {"ok": True}


@router.get("/uploads/{upload_id}/download")
async def download_ledger_upload(upload_id: UUID, current_user: dict = Depends(get_current_user)) -> FileResponse:
    path, filename, content_type = await upload_svc.download_path(user=current_user, upload_id=upload_id)
    return FileResponse(path, media_type=content_type, filename=filename)


@router.delete("/uploads/{upload_id}")
async def delete_ledger_upload(upload_id: UUID, current_user: dict = Depends(get_current_user)) -> dict[str, bool]:
    await upload_svc.delete_upload(user=current_user, upload_id=upload_id)
    return {"ok": True}


@router.get("/journals")
async def list_journal_vouchers(business_id: str, status: str | None = None, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    rows = await upload_svc.list_journals(user=current_user, business_id=business_id, status=status)
    return {"journals": rows, "count": len(rows), "integration": {"acct": "not_connected", "export_status": "not_exported"}}


@router.post("/journals", status_code=201)
async def create_journal_voucher(payload: JournalSourcePayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"journal": await upload_svc.create_journal(user=current_user, **payload.model_dump())}


@router.put("/journals/{voucher_id}")
async def update_journal_voucher(voucher_id: UUID, payload: JournalUpdatePayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"journal": await upload_svc.update_journal(user=current_user, voucher_id=voucher_id, payload=payload.model_dump())}


@router.post("/journals/{voucher_id}/transition")
async def transition_journal_voucher(voucher_id: UUID, payload: JournalTransitionPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"journal": await upload_svc.transition_journal(user=current_user, voucher_id=voucher_id, action=payload.action)}


@router.post("/journals/{voucher_id}/reverse", status_code=201)
async def reverse_journal_voucher(voucher_id: UUID, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"journal": await upload_svc.reverse_journal(user=current_user, voucher_id=voucher_id)}


@router.get("/reviews")
async def list_reviews(business_id: str | None = None, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"reviews": await run_in_threadpool(svc.list_reviews, current_user, business_id)}


@router.get("/ads")
async def list_ads(business_id: str | None = None, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"ads": await run_in_threadpool(svc.list_ads, current_user, business_id)}


@router.get("/collection-status")
async def list_collection_status(business_id: str | None = None, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"statuses": await run_in_threadpool(svc.list_collection_status, current_user, business_id)}


@router.get("/delivery-collection/gate")
async def delivery_collection_gate_view(
    business_id: str | None = None,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    """자동수집이 멈춘 이유와 사용자 조치 필요 목록. 읽기 전용."""
    from app.services import delivery_collection_gate as gate

    statuses = await run_in_threadpool(svc.list_collection_status, current_user, business_id)
    return {
        "user_actions": gate.user_actions_from_statuses(statuses),
        "gate_states": await gate.read_gate_states(),
    }


@router.get("/completion-matrix")
async def completion_matrix(business_id: str | None = None, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"matrix": await run_in_threadpool(svc.delivery_completion_matrix, current_user, business_id)}


@router.get("/automation")
async def get_automation_status(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(svc.automation_status, current_user)


@router.post("/sync")
async def sync_delivery(
    payload: SyncPayload,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    data = payload.model_dump()
    if data.get("background"):
        queued = await run_in_threadpool(svc.queue_delivery_sync, data, current_user)
        _start_delivery_sync_background(
            {
                **data,
                "background": False,
                "sync_job_id": queued.get("job_id") or "",
                "queued_run_ids": queued.get("queued_run_ids") or {},
            },
            current_user,
        )
        return queued
    return await run_in_threadpool(svc.sync_delivery, data, current_user)


@router.get("/transactions")
async def list_transactions(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"transactions": await run_in_threadpool(svc.list_transactions_for_user, current_user)}


@router.post("/transactions/import")
async def import_transactions(payload: TransactionCsvImportPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(svc.import_transaction_csv, payload.model_dump(), current_user)


@router.post("/transactions/sync")
async def sync_financial_transactions(payload: SyncPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(svc.sync_financial_transactions, payload.model_dump(), current_user)


@router.post("/settlements/import")
async def import_settlements(payload: CsvImportPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(
        partial(
            svc.import_settlement_csv,
            payload.csv_text,
            current_user,
            service=payload.service,
            business_id=payload.business_id,
            branch=payload.branch,
            filename=payload.filename,
        )
    )


@router.post("/delivery/import")
async def import_delivery_portal(payload: DeliveryPortalImportPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(svc.import_delivery_portal_text, payload.model_dump(), current_user)


@router.get("/bank-accounts")
async def list_bank_accounts(
    business_id: str | None = None,
    branch_id: str | None = None,
    status: str | None = None,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    accounts = await run_in_threadpool(
        partial(svc.list_bank_accounts, current_user, business_id, branch_id=branch_id, status=status)
    )
    return {"bank_accounts": accounts}


@router.post("/bank-accounts")
async def create_bank_account(payload: BankAccountCreatePayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"bank_account": await run_in_threadpool(svc.create_bank_account, payload.model_dump(), current_user)}


@router.patch("/bank-accounts/{account_id}")
async def update_bank_account(
    account_id: str,
    payload: BankAccountUpdatePayload,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    account = await run_in_threadpool(
        svc.update_bank_account,
        account_id,
        payload.model_dump(exclude_unset=True),
        current_user,
    )
    return {"bank_account": account}


@router.post("/bank-accounts/{account_id}/credentials")
async def save_bank_account_credentials(
    account_id: str,
    payload: BankAccountCredentialPayload,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    return await run_in_threadpool(
        svc.save_bank_credentials,
        account_id,
        payload.model_dump(),
        current_user,
    )


@router.post("/bank-accounts/{account_id}/collect")
async def collect_bank_account_transactions(
    account_id: str,
    payload: BankAccountCollectPayload,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    return await run_in_threadpool(svc.collect_bank_account_transactions, account_id, payload.model_dump(), current_user)


@router.post("/bank-accounts/{account_id}/quick-inquiries", status_code=202)
async def enqueue_bank_quick_inquiry(
    account_id: str,
    payload: BankQuickInquiryPayload,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    inquiry = await run_in_threadpool(
        svc.enqueue_bank_quick_inquiry,
        account_id,
        payload.model_dump(),
        current_user,
    )
    return {"quick_inquiry": inquiry}


@router.get("/bank-quick-inquiries/{job_id}")
async def get_bank_quick_inquiry(
    job_id: str,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    inquiry = await run_in_threadpool(svc.get_bank_quick_inquiry, job_id, current_user)
    return {"quick_inquiry": inquiry}


@router.post("/bank-collector/shinhan-easyview/run")
async def run_shinhan_windows_collector(
    payload: ShinhanWindowsCollectorPayload,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    body = payload.model_dump()
    return await run_in_threadpool(
        run_shinhan_windows_collector_harness,
        body,
        current_user,
        queue_only=bool(body.pop("queue_only", False)),
        dry_run=bool(body.pop("dry_run", False)),
        skip_security_preflight=bool(body.pop("skip_security_preflight", False)),
    )


@router.get("/bank-transactions")
async def list_bank_transactions(
    business_id: str | None = None,
    branch_id: str | None = None,
    bank_account_id: str | None = None,
    direction: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    transactions = await run_in_threadpool(
        partial(
            svc.list_bank_transactions,
            current_user,
            business_id=business_id,
            branch_id=branch_id,
            bank_account_id=bank_account_id,
            direction=direction,
            date_from=date_from,
            date_to=date_to,
        )
    )
    return {"bank_transactions": transactions}


@router.post("/bank-transactions")
async def import_bank_transactions(payload: BankTransactionImportPayload, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return await run_in_threadpool(svc.record_bank_transactions, payload.model_dump(), current_user)


@router.post("/bank-transactions/import")
async def import_bank_transaction_csv(
    payload: BankTransactionCsvImportPayload,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    return await run_in_threadpool(svc.import_bank_transaction_csv, payload.model_dump(), current_user)


@router.post("/bank-transactions/upload")
async def upload_bank_transaction_file(
    business_id: str = Form(...),
    branch_id: str = Form(""),
    bank_account_id: str = Form(...),
    source: str = Form("file-upload"),
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    filename = file.filename or "bank-transactions.csv"
    content_type = file.content_type or ""
    chunks: list[bytes] = []
    size = 0
    try:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > svc.BANK_STATEMENT_MAX_BYTES:
                raise HTTPException(status_code=413, detail="은행 파일은 10MB 이하여야 합니다")
            chunks.append(chunk)
    finally:
        await file.close()
    return await run_in_threadpool(
        svc.import_bank_transaction_file,
        {
            "business_id": business_id,
            "branch_id": branch_id,
            "bank_account_id": bank_account_id,
            "source": source,
            "filename": filename,
            "content_type": content_type,
        },
        b"".join(chunks),
        current_user,
    )


@router.get("/bank-summary")
async def get_bank_summary(
    business_id: str | None = None,
    branch_id: str | None = None,
    bank_account_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    return await run_in_threadpool(
        partial(
            svc.bank_summary,
            current_user,
            business_id=business_id,
            branch_id=branch_id,
            bank_account_id=bank_account_id,
            date_from=date_from,
            date_to=date_to,
        )
    )


@router.post("/onboarding/documents/{document_id}/identity-extract")
async def reextract_identity_document(document_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"document": await svc.reextract_identity_document(document_id, current_user)}


@router.get("/account-master")
async def list_account_master(
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=500, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    """현재 회사의 계정과목 기준정보 조회(쓰기 없음)."""
    from app.services.obys_account_master import list_accounts

    return await list_accounts(current_user, query=q, limit=limit, offset=offset)
