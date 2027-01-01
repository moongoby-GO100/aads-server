"""JSON-backed store for the Yeoljeong store assistant app.

The app is a static SPA, so this service keeps the first operational HR flow
small and explicit: employee join requests, onboarding documents, contracts,
payroll statements, and delivery account status.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import calendar
import copy
import csv
import fcntl
import hashlib
import io
import json
import logging
import math
import mimetypes
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

from fastapi import HTTPException, UploadFile
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from PIL import Image, ImageChops
from app.services import obys_bankbook_extract as bankbook_extract
from app.services import obys_identity_extract as identity_extract
from app.services import obys_payroll_bank_match as bank_match
from app.services import obys_resident_number as resident_number
from app.services import yeoljeong_company_seal
from app.services.auth_challenge_orchestrator import approved_operator_input, classify_portal_state, make_resume_token
from app.services.browser_collection_audit import SITE_STAGE_LOG_SCHEMA, append_site_stage_log
from app.services.yeoljeong_payroll_pdf import (
    DEDUCTION_ITEM_CODES,
    OTHER_DEDUCTION_CODES,
    PAY_ITEM_CODES,
    SETTLEMENT_ITEM_CODES,
    SETTLEMENT_PAY_CODE,
    SETTLEMENT_RECOVER_CODE,
    SETTLEMENT_SOURCE,
    hourly_calc as _hourly_calc,
    hourly_note as _hourly_note,
)

KST = timezone(timedelta(hours=9))
DATA_DIR = Path(os.getenv("YEOLJEONG_FINANCE_DATA_DIR", "app/data/yeoljeong_finance"))
UPLOAD_DIR = DATA_DIR / "uploads" / "onboarding"
EVIDENCE_UPLOAD_DIR = DATA_DIR / "uploads" / "evidence"
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
MAX_SIGNATURE_BYTES = 256 * 1024
MAX_SIGNATURE_SIDE_PX = 4096
MAX_SIGNATURE_PIXELS = 8_000_000
# 클라이언트 최소 획 길이(60 CSS px, 선폭 2.4~3)면 잉크가 144픽셀 이상 — 그 절반 아래만 거른다.
SIGNATURE_MIN_INK_PIXELS = 60
SIGNATURE_MIN_INK_BBOX_PX = 20
SIGNATURE_MIN_INK_BBOX_SHORT_PX = 2
# 흰 배경에 합성한 뒤 가장 어두운 채널이 이 값 이하이면 잉크(흰색과 48 이상 차이).
SIGNATURE_INK_CHANNEL_MAX = 207
SIGNATURE_BLANK_DETAIL = "자필서명이 비어 있거나 너무 짧습니다. 서명을 다시 입력하십시오"
DELIVERY_SYNC_STALE_AFTER = timedelta(minutes=15)
DELIVERY_BACKFILL_STALE_AFTER = timedelta(
    minutes=max(20, int(os.getenv("YEOLJEONG_DELIVERY_BACKFILL_STALE_MINUTES", "60")))
)
DELIVERY_BACKFILL_MAX_ATTEMPTS = max(1, int(os.getenv("YEOLJEONG_DELIVERY_BACKFILL_MAX_ATTEMPTS", "3")))
DELIVERY_CHALLENGE_TIMEOUT = timedelta(minutes=20)
DELIVERY_CHALLENGE_MAX_ATTEMPTS = 3
DELIVERY_OPERATOR_ACTION_COOLDOWN_MINUTES = max(
    1,
    int(os.getenv("YEOLJEONG_DELIVERY_OPERATOR_ACTION_COOLDOWN_MINUTES", "45")),
)
DELIVERY_OPERATOR_ACTION_COOLDOWN_CODES = {
    "BAEMIN_SECURITY_BLOCKED",
    "COUPANGEATS_SECURITY_BLOCKED",
    "DDANGYO_NUMERIC_CAPTCHA_REQUIRED",
    "MISSING_CREDENTIALS",
    "PC_AGENT_LOGIN_REQUIRED",
    "PC_AGENT_SESSION_REQUIRED",
    "PORTAL_AUTH_CHALLENGE",
    "PORTAL_BLOCKED",
}
BAEMIN_SECURITY_BLOCK_COOLDOWN_MINUTES = max(
    1,
    int(os.getenv("YEOLJEONG_BAEMIN_SECURITY_BLOCK_COOLDOWN_MINUTES", "45")),
)
BAEMIN_SECURITY_BLOCK_CODES = {"BAEMIN_SECURITY_BLOCKED", "PORTAL_BLOCKED", "SECURITY_BLOCKED"}
CONTRACT_SIGNATURE_CONSENT_VERSION = "yeoljeong-contract-sign-v1"
try:
    CONTRACT_SIGN_LINK_TTL_DAYS = max(1, int(os.getenv("OBYS_CONTRACT_SIGN_LINK_TTL_DAYS", "14")))
except ValueError:
    CONTRACT_SIGN_LINK_TTL_DAYS = 14
_CONTRACT_SIGN_LOCK = threading.Lock()
_CONTRACT_FILE_COMMIT_LOCK = threading.Lock()  # 파일 모드(개발용)의 읽기-검사-쓰기만 직렬화한다. DB 모드의 이중 서명 방어는 조건부 UPDATE 다.

DOCUMENT_TYPES: list[dict[str, str]] = [
    {
        "type": "resident_register",
        "label": "주민등록등본",
        "requirement": "필수",
        "notice": "주민등록번호 뒷자리와 가족정보는 마스킹본을 원칙으로 합니다.",
    },
    {"type": "id_card", "label": "신분증", "requirement": "필수", "notice": "주민등록번호 뒷자리는 마스킹합니다."},
    {"type": "bankbook", "label": "통장사본", "requirement": "필수", "notice": "급여 입금 계좌 확인용입니다."},
    {"type": "health_certificate", "label": "보건증", "requirement": "필수", "notice": "식품위생 업종 제출 서류입니다."},
    {"type": "employment_contract_info", "label": "계약 정보 확인서", "requirement": "선택", "notice": "근무조건 확인용입니다."},
    {"type": "foreign_registration", "label": "외국인등록증", "requirement": "외국인 조건부", "notice": "체류자격과 취업 가능 여부를 확인합니다."},
    {"type": "visa_status_certificate", "label": "체류자격 증빙", "requirement": "외국인 조건부", "notice": "비자 유형별 취업 가능 범위를 확인합니다."},
    {"type": "work_permission_confirmation", "label": "취업활동 가능 확인", "requirement": "외국인 조건부", "notice": "고용허가/시간제취업 허가 등을 확인합니다."},
    {"type": "foreign_employment_report", "label": "외국인 고용 신고/변동 확인", "requirement": "외국인 조건부", "notice": "신고 대상 여부와 처리일을 기록합니다."},
    {"type": "other", "label": "기타 서류", "requirement": "선택", "notice": "수집 사유를 메모에 남깁니다."},
]

CONNECTOR_LABELS = {
    "baemin": "배민셀프서비스",
    "coupangeats": "쿠팡이츠",
    "yogiyo": "요기요",
    "ddangyo": "땡겨요",
    "matepos": "메이트포스",
    "shinhan_business": "신한은행 기업",
    "ibk_business": "기업은행 기업",
    "coupang_supplier": "쿠팡 매입처",
    "marketbom": "마켓봄",
    "newtong": "뉴통",
    "baljugo": "발주고",
    "supplier_custom_portal": "기타 매입처 주문프로그램",
    "supplier_statement_upload": "거래내역서/영수증 업로드",
    "hometax": "홈택스",
    "tax_invoice_upload": "계산서/증빙 업로드",
    "card_pg": "카드사/PG 매출",
    "utility_bills": "공과금 고지서",
    "accountant_tax_agent": "세무대리인/회계프로그램",
}
PLATFORM_LABELS = {
    key: CONNECTOR_LABELS[key]
    for key in ("baemin", "coupangeats", "yogiyo", "ddangyo")
}
DELIVERY_AGENT_VAULT_ORIGINS: dict[str, tuple[str, ...]] = {
    "baemin": ("https://biz-member.baemin.com", "https://self.baemin.com"),
    "coupangeats": (
        "https://store.coupangeats.com",
        "https://xauth.coupang.com",
        "https://login.coupang.com",
    ),
    "yogiyo": ("https://ceo.yogiyo.co.kr",),
    "ddangyo": ("https://boss.ddangyo.com",),
}
DELIVERY_UPLOAD_COLLECTION_MODES = {"portal-csv", "csv-upload", "statement-upload", "upload_queue", "manual"}
DELIVERY_COLLECTION_STATUSES = {"queued", "running", "succeeded", "partial", "action_required", "failed"}
DELIVERY_ACTION_REQUIRED_STATUSES = {
    "blocked",
    "credential_required",
    "credentials_missing",
    "connector_not_configured",
    "portal_action_required",
    "upload_required",
}
FINANCIAL_TRANSACTION_SERVICES = {
    "shinhan_business",
    "ibk_business",
    "card_pg",
}
TRANSACTION_SOURCE_BY_SERVICE = {
    "shinhan_business": "bank",
    "ibk_business": "bank",
    "card_pg": "card",
}
BANK_QUICK_SERVICE_CONFIG = {
    "shinhan_business": {
        "label": "신한은행 간편서비스",
        "login_url": "https://bank.shinhan.com/rib/easy/index.jsp#210000000000",
        "enrollment": "기업뱅킹에서 간편조회 허용 계좌 등록 후 간편서비스 계좌조회로 거래내역을 확인합니다.",
    },
    "ibk_business": {
        "label": "IBK기업은행 빠른서비스",
        "login_url": "https://kiup.ibk.co.kr/uib/jsp/guest/qcs/qcs10/qcs1010/PQCS101000_i.jsp",
        "enrollment": "기업뱅킹의 빠른조회서비스 신청/해제에서 대상 계좌를 등록한 뒤 빠른조회로 거래내역을 확인합니다.",
    },
}
BANK_AGENT_VAULT_ORIGINS: dict[str, tuple[str, ...]] = {
    # Keep the legacy corporate origin because CEO Password Manager imports
    # were saved before the collector moved to Shinhan EasyView.
    "shinhan_business": (
        "https://bank.shinhan.com",
        "https://bizbank.shinhan.com",
    ),
    "ibk_business": (
        "https://kiup.ibk.co.kr",
        "https://mybank.ibk.co.kr",
    ),
}


def _normalize_bank_quick_login_url(service: str, login_url: Any) -> str:
    """Keep Shinhan quick-service runs on the corporate simple-account page."""
    configured = BANK_QUICK_SERVICE_CONFIG.get(service, {})
    fallback = str(configured.get("login_url") or "").strip()
    raw = str(login_url or "").strip()
    if service == "shinhan_business":
        if not raw or "bizbank.shinhan.com" in raw or "bank.shinhan.com/rib/easy/index.jsp" in raw:
            return fallback
    if service == "ibk_business":
        if not raw or "mybank.ibk.co.kr" in raw or "PQCS102000" in raw:
            return fallback
    return raw or fallback

DEFAULT_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("식자재", ("쌀", "백미", "고춧가루", "소스", "김치", "대파", "양파", "고기", "식자재")),
    ("배달앱", ("배민", "배달의민족", "요기요", "쿠팡이츠", "정산")),
    ("임차료", ("월세", "임대료", "관리비")),
    ("인건비", ("급여", "4대보험", "고용", "알바", "직원")),
    ("공과금", ("전기", "가스", "수도", "통신", "인터넷")),
    ("카드수수료", ("카드수수료", "수수료")),
    ("비품", ("비품", "소모품", "주방", "용기", "포장")),
)

SETTINGS_TABLES = ("yeoljeong_businesses", "yeoljeong_branches", "yeoljeong_settings")
HR_LEDGER_TABLES = (
    "yeoljeong_employee_join_requests",
    "yeoljeong_onboarding_documents",
    "yeoljeong_contracts",
    "yeoljeong_payroll_statements",
)
DELIVERY_LEDGER_TABLES = (
    "yeoljeong_platform_accounts",
    "yeoljeong_delivery_sales",
    "yeoljeong_delivery_settlements",
    "yeoljeong_delivery_reviews",
    "yeoljeong_delivery_ads",
    "yeoljeong_delivery_collection_status",
)
DELIVERY_RECORD_TYPES = ("sales", "settlements", "reviews", "ads")
DELIVERY_DATA_LEDGER_NAMES = {
    "delivery_sales",
    "delivery_settlements",
    "delivery_reviews",
    "delivery_ads",
}


def _delivery_empty_counts() -> dict[str, int]:
    return {kind: 0 for kind in DELIVERY_RECORD_TYPES}


def _delivery_empty_record_lists() -> dict[str, list[dict[str, Any]]]:
    return {kind: [] for kind in DELIVERY_RECORD_TYPES}


def _delivery_record_kind_from_ledger_name(name: str) -> str:
    if name.startswith("delivery_"):
        return name.removeprefix("delivery_")
    return name


def _delivery_int_value(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    text = re.sub(r"[^0-9.-]", "", str(value or ""))
    if not text or text in {"-", ".", "-."}:
        return 0
    try:
        return int(round(float(text)))
    except ValueError:
        return 0


def _delivery_record_has_text(record: dict[str, Any], *fields: str) -> bool:
    return any(str(record.get(field) or "").strip() for field in fields)


def _delivery_record_is_meaningful(kind: str, record: dict[str, Any]) -> bool:
    """Reject placeholder rows parsed from portal chrome or empty tables."""
    normalized_kind = _delivery_record_kind_from_ledger_name(str(kind or ""))
    if normalized_kind == "sales":
        return _delivery_int_value(record.get("gross_amount")) > 0 and _delivery_record_has_text(
            record,
            "order_id",
            "order_no",
            "source_id",
        )
    if normalized_kind == "settlements":
        amount = max(
            _delivery_int_value(record.get("settlement_amount")),
            _delivery_int_value(record.get("sales_amount")),
        )
        return amount > 0 and _delivery_record_has_text(record, "settlement_id", "order_id", "order_no", "source_id")
    if normalized_kind == "reviews":
        return bool(str(record.get("review_text") or "").strip()) or _delivery_int_value(record.get("rating")) > 0
    if normalized_kind == "ads":
        return _delivery_record_has_text(record, "campaign_name", "ad_product") or max(
            _delivery_int_value(record.get("cost_amount")),
            _delivery_int_value(record.get("impressions")),
            _delivery_int_value(record.get("clicks")),
            _delivery_int_value(record.get("orders")),
            _delivery_int_value(record.get("sales_amount")),
        ) > 0
    return True


def _delivery_filter_meaningful_records(
    records: Any,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
    filtered = _delivery_empty_record_lists()
    rejected = _delivery_empty_counts()
    if not isinstance(records, dict):
        return filtered, rejected
    for kind in DELIVERY_RECORD_TYPES:
        rows = records.get(kind) or []
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                rejected[kind] += 1
                continue
            if _delivery_record_is_meaningful(kind, row):
                filtered[kind].append(row)
            else:
                rejected[kind] += 1
    return filtered, rejected
JSON_LEDGER_FILES = (
    "employee_join_requests",
    "onboarding_documents",
    "contracts",
    "payroll_statements",
)
DB_LEDGER_TABLE_BY_NAME = {
    "employee_join_requests": "yeoljeong_employee_join_requests",
    "onboarding_documents": "yeoljeong_onboarding_documents",
    "contracts": "yeoljeong_contracts",
    "payroll_statements": "yeoljeong_payroll_statements",
    "platform_accounts": "yeoljeong_platform_accounts",
    "delivery_sales": "yeoljeong_delivery_sales",
    "delivery_settlements": "yeoljeong_delivery_settlements",
    "delivery_reviews": "yeoljeong_delivery_reviews",
    "delivery_ads": "yeoljeong_delivery_ads",
    "delivery_collection_status": "yeoljeong_delivery_collection_status",
}
GENERIC_DB_LEDGER_NAMES = {
    "platform_accounts",
    "delivery_sales",
    "delivery_settlements",
    "delivery_reviews",
    "delivery_ads",
    "delivery_collection_status",
}

CONTRACT_TEMPLATE_META = {
    "freelancer": {
        "document_kind": "freelancer_service_contract",
        "template_version": "majangbiseo-freelancer-2026-07-identity-table-v4",
        "print_title": "3.3% 프리랜서 용역계약서",
    },
    "confidentiality": {
        "document_kind": "confidentiality_agreement",
        "template_version": "majangbiseo-confidentiality-2026-07-identity-table-v4",
        "print_title": "보안 및 개인정보 보호 서약서",
    },
    "fixed_term": {
        "document_kind": "standard_employment_contract",
        "template_version": "majangbiseo-employment-2026-07-identity-table-v4",
        "print_title": "기간제 근로계약서",
    },
    "daily": {
        "document_kind": "standard_employment_contract",
        "template_version": "majangbiseo-employment-2026-07-identity-table-v4",
        "print_title": "일용 근로계약서",
    },
    "default": {
        "document_kind": "standard_employment_contract",
        "template_version": "majangbiseo-employment-2026-07-identity-table-v4",
        "print_title": "표준근로계약서",
    },
}

EMPLOYMENT_CONTRACT_TYPES = {"part_time", "regular", "manager", "fixed_term", "daily"}
VALID_CONTRACT_TYPES = EMPLOYMENT_CONTRACT_TYPES | {"freelancer", "confidentiality"}
# 3.3% 프리랜서 용역비 산정 기준. 계약의 wage_type 은 항상 case_fee 이고(근로자 월급 계산과 섞지 않는다),
# 기준은 fee_basis 로 구분한다. 시급·일급은 승인된 근태로, 월정액은 계약 금액으로 산정하고 건별은 확정 금액을 직접 입력한다.
FREELANCER_FEE_BASES = ("lump", "hourly", "daily", "monthly")
FREELANCER_ATTENDANCE_FEE_BASES = ("hourly", "daily")
FREELANCER_FEE_MISSING_LABELS = {
    "lump": "확정 용역비", "hourly": "확정 시급", "daily": "확정 일급", "monthly": "월 용역비",
}
FREELANCER_PAY_ITEM_LABELS = {
    "lump": "용역비", "hourly": "용역비(시급)", "daily": "용역비(일급)", "monthly": "용역비(월정액)",
}
FREELANCER_LABOR_RISK_NOTICE = "정해진 요일·시간에 지시를 받고 일하면 근로자로 판정될 수 있습니다 — 노무 확인 권장"
CONTRACT_SNAPSHOT_EXCLUDED_FIELDS = {
    "sign_token",
    "sign_token_hash",
    "signed_snapshot",
    "signed_snapshot_sha256",
    "signature_data_uri",
    "updated_at",
    # 서명 뒤에 붙는 보관·교부 메타. 봉인 스냅샷에 섞이면 해시가 흔들린다.
    "signed_pdf_path",
    "signed_pdf_sha256",
    "signed_pdf_bytes",
    "signed_pdf_generated_at",
    "signed_pdf_error",
    # 재생성 때 밀려난 이전 PDF 의 sha·경로(append-only). 이 키를 제외하지 않으면 정상 재생성 뒤 해시 재계산이 어긋난다.
    "signed_pdf_history",
    # 서명 시점에 서버가 정한 도장 입력. 클라이언트 값은 저장·서명 때 버려지므로 스냅샷 해시와 무관하다.
    "signed_pdf_seal",
    "delivered_at",
    "delivery_channel",
        "terminated_at", "termination_reason", "effective_end_date", "termination_history",
        "separation_processed_at", "separation_original_end_date",
}

# 서명 뒤에도 바뀔 수 있는 키. 해시 제외 목록의 진부분집합이어야 한다(나머지 6개는 서명 원본이라 불변).
CONTRACT_POST_SIGN_MUTABLE_FIELDS = frozenset(
    {
        "updated_at",
        "signed_pdf_path",
        "signed_pdf_sha256",
        "signed_pdf_bytes",
        "signed_pdf_generated_at",
        "signed_pdf_error",
        "signed_pdf_history",
        "delivered_at",
        "delivery_channel",
        "terminated_at", "termination_reason", "effective_end_date", "termination_history",
        "separation_processed_at", "separation_original_end_date",
    }
)

CANONICAL_BUSINESSES: list[dict[str, Any]] = [
    {
        "id": "biz-junghwa",
        "entityType": "corporation",
        "name": "열정국밥 중화점",
        "registrationNo": "710-86-04499",
        "representative": "오윤희",
        "taxType": "일반과세",
        "openedAt": "2026-07-01",
        "address": "서울특별시 중랑구 봉화산로27길 8, 1층(중화동)",
        "memo": "법인사업자 / 법인등록번호 110111-0961922 / 주류판매신고번호 146-5-11334",
    },
    {
        "id": "biz-sungshin",
        "entityType": "individual",
        "name": "열정국밥 성신여대점",
        "registrationNo": "",
        "representative": "",
        "taxType": "일반과세",
        "openedAt": "",
        "address": "",
        "memo": "개인사업자 2",
    },
    {
        "id": "biz-eonni-naengmyeon",
        "entityType": "individual",
        "name": "언니냉면",
        "registrationNo": "",
        "representative": "",
        "taxType": "일반과세",
        "openedAt": "",
        "address": "",
        "memo": "계정표 기준 자동수집 사업자",
    },
    {
        "id": "biz-mia",
        "entityType": "individual",
        "name": "열정국밥_미아점",
        "registrationNo": "874-21-02160",
        "representative": "최미미",
        "taxType": "일반과세",
        "openedAt": "2025-04-01",
        "address": "서울특별시 강북구 도봉로76길 42, 1층 점포일부(좌측)",
        "memo": "개인사업자 3 / 주류판매신고번호 210-5-62608",
    },
]

CANONICAL_BRANCHES: list[dict[str, Any]] = [
    {"id": "branch-junghwa", "name": "중화점", "businessId": "biz-junghwa", "status": "active", "phone": "", "address": "서울특별시 중랑구 봉화산로27길 8, 1층(중화동)"},
    {"id": "branch-sungshin", "name": "성신여대점", "businessId": "biz-sungshin", "status": "active", "phone": "", "address": ""},
    {"id": "branch-gangbuk-mia", "name": "열정국밥_미아점", "businessId": "biz-mia", "status": "active", "phone": "", "address": "서울특별시 강북구 도봉로76길 42, 1층 점포일부(좌측)"},
]

# 사업자등록증 기준 미비 여부를 판정하는 항목(설정 JSON 키). 자리표시자는 값이 아니라
# 상태이므로 needs_registration_info / missing_registration_fields 로만 내보낸다.
BUSINESS_REGISTRATION_FIELDS = ("registrationNo", "representative", "openedAt", "address")
CANONICAL_BUSINESS_IDS = {item["id"] for item in CANONICAL_BUSINESSES}

# 사업자 등록 4항목의 자리표시자. 값이 아니라 "아직 없음" 이므로 설정 동기화(save_settings_persisted)
# 에서는 빈 값과 같게 취급한다 — 들어오는 쪽도, DB 에 이미 들어 있는 쪽도.
BUSINESS_PLACEHOLDER_VALUES = ("기초등록 필요", "미등록")
# 설정 동기화가 "비어 있을 때만" 채우는 컬럼. 관리자 직접 수정(obys_upload_service.update_business)은 별개 경로.
BUSINESS_FILL_ONLY_COLUMNS = ("registration_no", "representative", "opened_at", "address")


def _business_registration_value(value: Any) -> str:
    text = str(value or "").strip()
    return "" if text in BUSINESS_PLACEHOLDER_VALUES else text


def _build_business_settings_upsert_sql() -> str:
    placeholders = ", ".join("'" + value.replace("'", "''") + "'" for value in BUSINESS_PLACEHOLDER_VALUES)
    fill_only = ",\n".join(
        f"""                               {column} = CASE
                                   WHEN COALESCE(TRIM(yeoljeong_businesses.{column}), '') = ''
                                     OR TRIM(yeoljeong_businesses.{column}) IN ({placeholders})
                                   THEN EXCLUDED.{column}
                                   ELSE yeoljeong_businesses.{column}
                               END"""
        for column in BUSINESS_FILL_ONLY_COLUMNS
    )
    return f"""
                        INSERT INTO yeoljeong_businesses
                            (id, entity_type, name, registration_no, representative, tax_type,
                             opened_at, address, memo, sort_order, updated_by)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                        ON CONFLICT (id) DO UPDATE
                           SET entity_type = EXCLUDED.entity_type,
                               name = EXCLUDED.name,
{fill_only},
                               tax_type = EXCLUDED.tax_type,
                               memo = EXCLUDED.memo,
                               sort_order = EXCLUDED.sort_order,
                               updated_by = EXCLUDED.updated_by,
                               updated_at = NOW(),
                               deleted_at = NULL
                        """


BUSINESS_SETTINGS_UPSERT_SQL = _build_business_settings_upsert_sql()
CANONICAL_BRANCH_NAMES = {item["name"] for item in CANONICAL_BRANCHES}
MIA_BUSINESS_ID = "biz-mia"
MIA_BRANCH_NAME = "열정국밥_미아점"
BRANCH_ALIASES = {
    "열정국밥 강북미아점": MIA_BRANCH_NAME,
    "강북미아점": MIA_BRANCH_NAME,
    "미아점": MIA_BRANCH_NAME,
}
BUSINESS_BY_BRANCH = {
    **{item["name"]: item["businessId"] for item in CANONICAL_BRANCHES},
    "성신여대역점": "biz-eonni-naengmyeon",
}

# 사업자 근무 형태. branches=매장형(등록된 활성 지점 중 선택), office=사무실·이커머스형(근무지는 '사무실' 하나).
# 명시값이 없으면 활성 지점이 하나라도 있을 때 branches, 하나도 없으면 office 로 판정한다.
OFFICE_WORKPLACE = "사무실"
WORKPLACE_MODES = ("branches", "office")


def _now_dt() -> datetime:
    """서비스의 단일 시계. 링크 만료·쿨다운·기록 시각이 모두 이 값을 쓴다 — 테스트는 이것 하나만 고정하면 된다."""
    return datetime.now(KST)


def _now() -> str:
    return _now_dt().isoformat(timespec="seconds")


def _delivery_baemin_security_cooldown_until(reference: datetime | None = None) -> str:
    base = reference or datetime.now(KST)
    return (base + timedelta(minutes=BAEMIN_SECURITY_BLOCK_COOLDOWN_MINUTES)).isoformat(timespec="seconds")


def _delivery_operator_action_cooldown_until(reference: datetime | None = None) -> str:
    base = reference or datetime.now(KST)
    return (base + timedelta(minutes=DELIVERY_OPERATOR_ACTION_COOLDOWN_MINUTES)).isoformat(timespec="seconds")


def _delivery_result_requires_operator_cooldown(public_status: str, public_error_code: str) -> bool:
    return (
        str(public_status or "").strip() == "action_required"
        and str(public_error_code or "").strip().upper() in DELIVERY_OPERATOR_ACTION_COOLDOWN_CODES
    )


def _ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    _evidence_upload_dir().mkdir(parents=True, exist_ok=True)


def _evidence_upload_dir() -> Path:
    return DATA_DIR / "uploads" / "evidence"


def _path(name: str) -> Path:
    _ensure_dirs()
    return DATA_DIR / f"{name}.json"


def _read_file_rows(name: str) -> list[dict[str, Any]]:
    path = _path(name)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        raise HTTPException(status_code=500, detail=f"{name} 저장소 JSON이 손상되었습니다")
    if isinstance(data, dict):
        data = data.get(name) or data.get("items") or data.get("records") or []
    return data if isinstance(data, list) else []


def _write_file_rows(name: str, rows: list[dict[str, Any]]) -> None:
    path = _path(name)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _read_json_object(name: str) -> dict[str, Any]:
    path = _path(name)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        raise HTTPException(status_code=500, detail=f"{name} 저장소 JSON이 손상되었습니다")
    return data if isinstance(data, dict) else {}


def _write_json_object(name: str, data: dict[str, Any]) -> None:
    path = _path(name)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


logger = logging.getLogger(__name__)


def _db_url() -> str:
    """오비서 업무 DSN 만 본다. AADS ``DATABASE_URL`` 로 폴백하지 않는다.

    폴백을 두면 환경변수 하나가 빠졌을 때 오비서가 조용히 aads DB 의
    ``yeoljeong_*`` 를 읽고 쓰게 되고, 두 DB 가 갈라진 뒤에야 드러난다.
    같은 이유로 ``app/core/obys_db.py`` 는 2026-09-19 에 이미 폴백을 걷어냈는데
    이 경로만 남아 있었다. 진아서버 이전에서는 이 경로가 그대로 교차 쓰기가
    되므로 여기서 끊는다.
    """
    url = (
        os.getenv("YEOLJEONG_FINANCE_DATABASE_URL")
        or os.getenv("OBYS_DATABASE_URL")
        or ""
    ).strip()
    if not url:
        logger.error(
            "yeoljeong_finance: OBYS_DATABASE_URL 미설정 — aads DB 로 폴백하지 않고 "
            "DB 경로를 비활성화한다"
        )
        return ""
    return url.replace("postgresql://", "postgres://")


def _db_available() -> bool:
    return bool(_db_url())


def _run_db(coro: Any) -> Any:
    if not _db_available():
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        return None
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        return None
    try:
        return asyncio.run(coro)
    except HTTPException:
        # 급여명세 무결성 위반처럼 사용자에게 알려야 하는 오류는 삼키지 않는다(404 둔갑 방지).
        raise
    except Exception:
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        return None


def _run_async(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        return None
    try:
        return asyncio.run(coro)
    except Exception:
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        return None


async def _db_table_exists(table: str) -> bool:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        return bool(await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{table}"))
    finally:
        await conn.close()


def _table_ready(table: str) -> bool:
    return bool(_run_db(_db_table_exists(table)))


def _iso(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat(timespec="seconds")
        except TypeError:
            return value.isoformat()
    return str(value)


def _pg_ts(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(KST)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
            try:
                parsed = datetime.strptime(text, fmt)
                return parsed.replace(tzinfo=KST)
            except ValueError:
                continue
    return None


def _payload_dict(value: Any) -> dict[str, Any]:
    parsed = _jsonb_object(value)
    return parsed if isinstance(parsed, dict) else {}


HR_TENANT_LEDGER_NAMES = {
    "employee_join_requests",
    "onboarding_documents",
    "contracts",
    "payroll_statements",
}
PAYROLL_AMOUNT_LIMIT = 9_000_000_000_000_000


def _tenant_id(user: dict[str, Any] | None) -> str:
    """Return only a verified active membership tenant; never fall back to user.tenant_id."""
    membership = (user or {}).get("current_membership")
    user_tenant = str((user or {}).get("tenant_id") or "").strip()
    if not isinstance(membership, dict):
        raise HTTPException(status_code=403, detail="활성 테넌트 멤버십이 필요합니다")
    membership_tenant = str(membership.get("tenant_id") or "").strip()
    if (
        str(membership.get("status") or "").strip().lower() != "active"
        or not membership_tenant
        or not user_tenant
        or membership_tenant != user_tenant
    ):
        raise HTTPException(status_code=403, detail="활성 테넌트 멤버십이 필요합니다")
    try:
        UUID(membership_tenant)
    except (TypeError, ValueError, AttributeError):
        raise HTTPException(status_code=403, detail="유효한 테넌트 멤버십이 필요합니다") from None
    return membership_tenant


def _record_tenant_uuid(record: dict[str, Any]) -> UUID | None:
    value = str(record.get("tenant_id") or "").strip()
    try:
        return UUID(value) if value else None
    except (TypeError, ValueError, AttributeError):
        return None


def _payroll_integer(value: Any, *, field: str, default: int = 0) -> int:
    """Parse an exact payroll integer without accepting bool, float, exponent, or truncation."""
    if value is None or value == "":
        return default
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f"{field}: exact integer required")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        parsed = int(value.strip())
    else:
        raise ValueError(f"{field}: exact integer required")
    if abs(parsed) > PAYROLL_AMOUNT_LIMIT:
        raise ValueError(f"{field}: out of range")
    return parsed


def _payroll_integer_for_api(value: Any, *, field: str, default: int = 0) -> int:
    try:
        return _payroll_integer(value, field=field, default=default)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field}은 범위 내 정수로 입력하십시오") from None


def _db_row_to_record(name: str, row: Any) -> dict[str, Any]:
    item = dict(row)
    if name in GENERIC_DB_LEDGER_NAMES:
        payload = _payload_dict(item.get("payload"))
        return {
            **payload,
            "id": str(payload.get("id") or item.get("row_id") or ""),
            "business_id": payload.get("business_id") or item.get("business_id") or "",
            "branch": payload.get("branch") or item.get("branch") or "",
            "created_at": payload.get("created_at") or _iso(item.get("created_at")),
            "updated_at": payload.get("updated_at") or _iso(item.get("updated_at")),
        }
    if name == "employee_join_requests":
        payload = _payload_dict(item.get("request_payload"))
        email = str(payload.get("email") or item.get("employee_email") or "").strip().lower()
        return {
            **payload,
            "id": str(payload.get("id") or item.get("id") or ""),
            "email": email,
            "email_masked": payload.get("email_masked") or item.get("employee_email_masked") or _mask_email(email),
            "name": payload.get("name") or item.get("employee_name") or "",
            "phone": payload.get("phone") or item.get("phone") or "",
            "business_id": item.get("business_id") or "",
            "branch": payload.get("branch") or item.get("branch") or "",
            "role": payload.get("role") or item.get("role") or "employee",
            "status": payload.get("status") or item.get("status") or "pending",
            "review_memo": payload.get("review_memo") or item.get("review_memo") or "",
            "requested_by": payload.get("requested_by") or item.get("requested_by") or "",
            "reviewed_by": payload.get("reviewed_by") or item.get("reviewed_by") or "",
            "requested_at": payload.get("requested_at") or _iso(item.get("requested_at")),
            "reviewed_at": payload.get("reviewed_at") or _iso(item.get("reviewed_at")),
            "created_at": payload.get("created_at") or _iso(item.get("created_at")),
            "updated_at": payload.get("updated_at") or _iso(item.get("updated_at")),
            "tenant_id": str(item.get("tenant_id") or ""),
        }
    if name == "onboarding_documents":
        payload = _payload_dict(item.get("metadata"))
        email = str(payload.get("employee_email") or item.get("employee_email") or "").strip().lower()
        return {
            **payload,
            "id": str(payload.get("id") or item.get("id") or ""),
            "employee_request_id": payload.get("employee_request_id") or item.get("employee_request_id") or "",
            "employee_email": email,
            "employee_email_masked": payload.get("employee_email_masked") or item.get("employee_email_masked") or _mask_email(email),
            "employee_name": payload.get("employee_name") or item.get("employee_name") or "",
            "business_id": item.get("business_id") or "",
            "branch": payload.get("branch") or item.get("branch") or "",
            "document_type": payload.get("document_type") or item.get("document_type") or "",
            "document_label": payload.get("document_label") or item.get("document_label") or "",
            "requirement": payload.get("requirement") or item.get("requirement") or "",
            "status": payload.get("status") or item.get("status") or "uploaded",
            "original_filename": payload.get("original_filename") or item.get("original_filename") or "",
            "stored_filename": payload.get("stored_filename") or item.get("stored_filename") or "",
            "content_type": payload.get("content_type") or item.get("content_type") or "",
            "size_bytes": payload.get("size_bytes") if payload.get("size_bytes") is not None else int(item.get("size_bytes") or 0),
            "issue_date": payload.get("issue_date") or item.get("issue_date") or "",
            "memo": payload.get("memo") or item.get("memo") or "",
            "review_memo": payload.get("review_memo") or item.get("review_memo") or "",
            "uploaded_by": payload.get("uploaded_by") or item.get("uploaded_by") or "",
            "reviewed_by": payload.get("reviewed_by") or item.get("reviewed_by") or "",
            "uploaded_at": payload.get("uploaded_at") or _iso(item.get("uploaded_at")),
            "reviewed_at": payload.get("reviewed_at") or _iso(item.get("reviewed_at")),
            "created_at": payload.get("created_at") or _iso(item.get("created_at")),
            "updated_at": payload.get("updated_at") or _iso(item.get("updated_at")),
            "tenant_id": str(item.get("tenant_id") or ""),
            # 무결성·이력 필드는 물리 컬럼이 원본이다. metadata 에 같은 키가 있어도 컬럼이 이긴다.
            "expires_at": _iso(item.get("expires_at")) or str(payload.get("expires_at") or ""),
            "sha256": str(item.get("sha256") or payload.get("sha256") or ""),
            "stored_path": str(item.get("stored_path") or payload.get("stored_path") or ""),
            "superseded_by": str(item.get("superseded_by") or payload.get("superseded_by") or ""),
        }
    if name == "contracts":
        payload = _payload_dict(item.get("contract_payload"))
        email = str(payload.get("employee_email") or item.get("employee_email") or "").strip().lower()
        return {
            **payload,
            "id": str(payload.get("id") or item.get("id") or ""),
            "employee_email": email,
            "employee_email_masked": payload.get("employee_email_masked") or item.get("employee_email_masked") or _mask_email(email),
            "employee_name": payload.get("employee_name") or item.get("employee_name") or "",
            "business_id": item.get("business_id") or "",
            "branch": payload.get("branch") or item.get("branch") or "",
            "contract_type": payload.get("contract_type") or item.get("contract_type") or "part_time",
            "document_kind": payload.get("document_kind") or item.get("document_kind") or "standard_employment_contract",
            "template_version": payload.get("template_version") or item.get("template_version") or "",
            "print_title": payload.get("print_title") or item.get("print_title") or "",
            "status": payload.get("status") or item.get("status") or "draft",
            "requested_at": payload.get("requested_at") or _iso(item.get("requested_at")),
            "signed_at": payload.get("signed_at") or _iso(item.get("signed_at")),
            "created_at": payload.get("created_at") or _iso(item.get("created_at")),
            "updated_at": payload.get("updated_at") or _iso(item.get("updated_at")),
            "tenant_id": str(item.get("tenant_id") or ""),
        }
    if name == "payroll_statements":
        payload = _payload_dict(item.get("statement_payload"))
        email = str(payload.get("employee_email") or item.get("employee_email") or "").strip().lower()
        amounts: dict[str, int | None] = {}
        invalid_amount_fields: list[str] = []
        for field in ("gross_pay", "tax_withholding", "insurance_deduction", "other_deduction", "net_pay"):
            try:
                amounts[field] = _payroll_integer(item.get(field), field=field)
            except ValueError:
                amounts[field] = None
                invalid_amount_fields.append(field)
        return {
            **payload,
            "id": str(payload.get("id") or item.get("id") or ""),
            "employee_email": email,
            "employee_email_masked": payload.get("employee_email_masked") or item.get("employee_email_masked") or _mask_email(email),
            "email_pending": not email,
            "employee_name": payload.get("employee_name") or item.get("employee_name") or "",
            "tenant_id": str(item.get("tenant_id") or ""),
            "business_id": item.get("business_id") or "",
            "branch": payload.get("branch") or item.get("branch") or "",
            "payroll_month": item.get("payroll_month") or "",
            **amounts,
            "payroll_validation_errors": invalid_amount_fields,
            "status": item.get("status") or "draft",
            "created_at": payload.get("created_at") or _iso(item.get("created_at")),
            "updated_at": payload.get("updated_at") or _iso(item.get("updated_at")),
        }
    return item


async def _db_fetch_ledger(name: str, tenant_id: str | None = None) -> list[dict[str, Any]] | None:
    import asyncpg

    table = DB_LEDGER_TABLE_BY_NAME.get(name)
    if not table:
        return None
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        ready = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{table}")
        if not ready:
            return None
        key = "row_id" if name in GENERIC_DB_LEDGER_NAMES else "id"
        if name in HR_TENANT_LEDGER_NAMES:
            if not tenant_id:
                return []
            rows = await conn.fetch(
                f"SELECT * FROM {table} h WHERE h.deleted_at IS NULL AND h.tenant_id = $1::uuid "
                "AND EXISTS (SELECT 1 FROM yeoljeong_business_tenant_mapping m "
                "WHERE m.business_id = h.business_id AND m.tenant_id = h.tenant_id) "
                f"ORDER BY updated_at DESC NULLS LAST, created_at DESC NULLS LAST, {key} DESC",
                UUID(tenant_id),
            )
        else:
            rows = await conn.fetch(f"SELECT * FROM {table} WHERE deleted_at IS NULL ORDER BY updated_at DESC NULLS LAST, created_at DESC NULLS LAST, {key} DESC")
        return [_db_row_to_record(name, row) for row in rows]
    finally:
        await conn.close()


def _db_payload_record(name: str, record: dict[str, Any]) -> dict[str, Any]:
    if name == "platform_accounts":
        return {key: value for key, value in record.items() if key not in _ACCOUNT_SECRET_FIELDS}
    return record


def _attach_local_account_secrets(
    db_rows: list[dict[str, Any]], file_rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Restore account secrets from the protected file without copying them to DB."""
    file_by_id = {str(row.get("id") or ""): row for row in file_rows if row.get("id")}
    merged_rows: list[dict[str, Any]] = []
    for db_row in db_rows:
        merged = {**db_row}
        local = file_by_id.get(str(db_row.get("id") or ""), {})
        for field in _ACCOUNT_SECRET_FIELDS:
            if local.get(field):
                merged[field] = local[field]
        merged_rows.append(merged)
    return merged_rows


async def _db_upsert_ledger(
    name: str, record: dict[str, Any], *, conn: Any = None, protect_signed: bool = False
) -> bool:
    import asyncpg

    table = DB_LEDGER_TABLE_BY_NAME.get(name)
    if not table:
        return False
    if name in DELIVERY_DATA_LEDGER_NAMES and not _delivery_record_is_meaningful(name, record):
        return False
    owns_connection = conn is None
    if owns_connection:
        conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        ready = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{table}")
        if not ready:
            return False
        payload = json.dumps(_db_payload_record(name, record), ensure_ascii=False)
        record_id = str(record.get("id") or uuid4())
        now = _now()
        if name in GENERIC_DB_LEDGER_NAMES:
            await conn.execute(
                f"""
                INSERT INTO {table} (row_id, business_id, branch, created_at, updated_at, payload)
                VALUES ($1, $2, $3, $4::timestamptz, $5::timestamptz, $6::jsonb)
                ON CONFLICT (row_id) DO UPDATE SET
                    business_id = EXCLUDED.business_id,
                    branch = EXCLUDED.branch,
                    updated_at = EXCLUDED.updated_at,
                    deleted_at = NULL,
                    payload = EXCLUDED.payload
                """,
                record_id,
                str(record.get("business_id") or ""),
                str(record.get("branch") or ""),
                _pg_ts(record.get("created_at") or now),
                _pg_ts(record.get("updated_at") or now),
                payload,
            )
            return True
        if name == "employee_join_requests":
            result = await conn.execute(
                """
                INSERT INTO yeoljeong_employee_join_requests
                    (id, employee_email, employee_email_masked, employee_name, phone, business_id, branch, role, status,
                     tenant_id, request_payload, review_memo, requested_by, reviewed_by, requested_at, reviewed_at, updated_at, deleted_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::uuid, $11::jsonb, $12, $13, $14, $15::timestamptz, $16::timestamptz, $17::timestamptz, NULL)
                ON CONFLICT (id) DO UPDATE SET
                    employee_email = EXCLUDED.employee_email,
                    employee_email_masked = EXCLUDED.employee_email_masked,
                    employee_name = EXCLUDED.employee_name,
                    phone = EXCLUDED.phone,
                    business_id = EXCLUDED.business_id,
                    branch = EXCLUDED.branch,
                    role = EXCLUDED.role,
                    status = EXCLUDED.status,
                    request_payload = EXCLUDED.request_payload,
                    review_memo = EXCLUDED.review_memo,
                    requested_by = EXCLUDED.requested_by,
                    reviewed_by = EXCLUDED.reviewed_by,
                    requested_at = EXCLUDED.requested_at,
                    reviewed_at = EXCLUDED.reviewed_at,
                    updated_at = EXCLUDED.updated_at,
                    deleted_at = NULL
                WHERE yeoljeong_employee_join_requests.tenant_id = EXCLUDED.tenant_id
                """,
                record_id,
                str(record.get("email") or record.get("employee_email") or "").strip().lower(),
                str(record.get("email_masked") or record.get("employee_email_masked") or ""),
                str(record.get("name") or record.get("employee_name") or ""),
                str(record.get("phone") or ""),
                str(record.get("business_id") or ""),
                str(record.get("branch") or ""),
                str(record.get("role") or "employee"),
                str(record.get("status") or "pending"),
                _record_tenant_uuid(record),
                payload,
                str(record.get("review_memo") or ""),
                str(record.get("requested_by") or ""),
                str(record.get("reviewed_by") or ""),
                _pg_ts(record.get("requested_at") or record.get("created_at") or now),
                _pg_ts(record.get("reviewed_at")),
                _pg_ts(record.get("updated_at") or now),
            )
            return result != "INSERT 0 0"
        if name == "onboarding_documents":
            result = await conn.execute(
                """
                INSERT INTO yeoljeong_onboarding_documents
                    (id, employee_request_id, employee_email, employee_email_masked, employee_name, business_id, branch,
                     document_type, document_label, requirement, status, original_filename, stored_filename, content_type,
                     size_bytes, issue_date, memo, review_memo, uploaded_by, reviewed_by, uploaded_at, reviewed_at, updated_at, tenant_id, metadata,
                     expires_at, sha256, stored_path, superseded_by, deleted_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20,
                        $21::timestamptz, $22::timestamptz, $23::timestamptz, $24::uuid, $25::jsonb,
                        $26::date, $27, $28, $29, NULL)
                ON CONFLICT (id) DO UPDATE SET
                    employee_request_id = EXCLUDED.employee_request_id,
                    employee_email = EXCLUDED.employee_email,
                    employee_email_masked = EXCLUDED.employee_email_masked,
                    employee_name = EXCLUDED.employee_name,
                    business_id = EXCLUDED.business_id,
                    branch = EXCLUDED.branch,
                    document_type = EXCLUDED.document_type,
                    document_label = EXCLUDED.document_label,
                    requirement = EXCLUDED.requirement,
                    status = EXCLUDED.status,
                    original_filename = EXCLUDED.original_filename,
                    stored_filename = EXCLUDED.stored_filename,
                    content_type = EXCLUDED.content_type,
                    size_bytes = EXCLUDED.size_bytes,
                    issue_date = EXCLUDED.issue_date,
                    memo = EXCLUDED.memo,
                    review_memo = EXCLUDED.review_memo,
                    uploaded_by = EXCLUDED.uploaded_by,
                    reviewed_by = EXCLUDED.reviewed_by,
                    uploaded_at = EXCLUDED.uploaded_at,
                    reviewed_at = EXCLUDED.reviewed_at,
                    updated_at = EXCLUDED.updated_at,
                    metadata = EXCLUDED.metadata,
                    expires_at = EXCLUDED.expires_at,
                    sha256 = EXCLUDED.sha256,
                    stored_path = EXCLUDED.stored_path,
                    superseded_by = EXCLUDED.superseded_by,
                    deleted_at = NULL
                WHERE yeoljeong_onboarding_documents.tenant_id = EXCLUDED.tenant_id
                """,
                record_id,
                str(record.get("employee_request_id") or ""),
                str(record.get("employee_email") or "").strip().lower(),
                str(record.get("employee_email_masked") or ""),
                str(record.get("employee_name") or ""),
                str(record.get("business_id") or ""),
                str(record.get("branch") or ""),
                str(record.get("document_type") or ""),
                str(record.get("document_label") or ""),
                str(record.get("requirement") or ""),
                str(record.get("status") or "uploaded"),
                str(record.get("original_filename") or ""),
                str(record.get("stored_filename") or ""),
                str(record.get("content_type") or ""),
                int(record.get("size_bytes") or 0),
                str(record.get("issue_date") or ""),
                str(record.get("memo") or ""),
                str(record.get("review_memo") or ""),
                str(record.get("uploaded_by") or ""),
                str(record.get("reviewed_by") or ""),
                _pg_ts(record.get("uploaded_at") or record.get("created_at") or now),
                _pg_ts(record.get("reviewed_at")),
                _pg_ts(record.get("updated_at") or now),
                _record_tenant_uuid(record),
                payload,
                _pg_date(record.get("expires_at")),
                str(record.get("sha256") or ""),
                str(record.get("stored_path") or ""),
                str(record.get("superseded_by") or ""),
            )
            return result != "INSERT 0 0"
        if name == "contracts":
            token = str(record.get("sign_token") or "")
            token_hash = str(record.get("sign_token_hash") or "")
            result = await conn.execute(
                """
                INSERT INTO yeoljeong_contracts
                    (id, employee_email, employee_email_masked, employee_name, business_id, branch, contract_type,
                     document_kind, template_version, print_title, status, sign_token_hash, requested_at, signed_at,
                     created_by, requested_by, signer_email, signer_name, tenant_id, contract_payload, updated_at, deleted_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13::timestamptz, $14::timestamptz,
                        $15, $16, $17, $18, $19::uuid, $20::jsonb, $21::timestamptz, NULL)
                ON CONFLICT (id) DO UPDATE SET
                    employee_email = EXCLUDED.employee_email,
                    employee_email_masked = EXCLUDED.employee_email_masked,
                    employee_name = EXCLUDED.employee_name,
                    business_id = EXCLUDED.business_id,
                    branch = EXCLUDED.branch,
                    contract_type = EXCLUDED.contract_type,
                    document_kind = EXCLUDED.document_kind,
                    template_version = EXCLUDED.template_version,
                    print_title = EXCLUDED.print_title,
                    status = EXCLUDED.status,
                    sign_token_hash = EXCLUDED.sign_token_hash,
                    requested_at = EXCLUDED.requested_at,
                    signed_at = EXCLUDED.signed_at,
                    created_by = EXCLUDED.created_by,
                    requested_by = EXCLUDED.requested_by,
                    signer_email = EXCLUDED.signer_email,
                    signer_name = EXCLUDED.signer_name,
                    contract_payload = EXCLUDED.contract_payload,
                    updated_at = EXCLUDED.updated_at,
                    deleted_at = NULL
                WHERE yeoljeong_contracts.tenant_id = EXCLUDED.tenant_id
                  AND (NOT $22::boolean OR yeoljeong_contracts.status <> 'signed')
                """,
                record_id,
                str(record.get("employee_email") or "").strip().lower(),
                str(record.get("employee_email_masked") or ""),
                str(record.get("employee_name") or ""),
                str(record.get("business_id") or ""),
                str(record.get("branch") or ""),
                str(record.get("contract_type") or "part_time"),
                str(record.get("document_kind") or "standard_employment_contract"),
                str(record.get("template_version") or ""),
                str(record.get("print_title") or ""),
                str(record.get("status") or "draft"),
                hashlib.sha256(token.encode("utf-8")).hexdigest() if token else token_hash,
                _pg_ts(record.get("requested_at")),
                _pg_ts(record.get("signed_at")),
                str(record.get("created_by") or ""),
                str(record.get("requested_by") or ""),
                str(record.get("signer_email") or ""),
                str(record.get("signer_name") or ""),
                _record_tenant_uuid(record),
                payload,
                _pg_ts(record.get("updated_at") or now),
                protect_signed,
            )
            return result != "INSERT 0 0"
        if name == "payroll_statements":
            try:
                result = await conn.execute(
                    """
                    INSERT INTO yeoljeong_payroll_statements
                        (id, employee_email, employee_email_masked, employee_name, business_id, branch, payroll_month,
                         gross_pay, tax_withholding, insurance_deduction, other_deduction, net_pay, status, created_by,
                         confirmed_by, confirmed_at, tenant_id, statement_payload, updated_at, deleted_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16::timestamptz,
                            $17::uuid, $18::jsonb, $19::timestamptz, NULL)
                    ON CONFLICT (id) DO UPDATE SET
                        employee_email = EXCLUDED.employee_email,
                        employee_email_masked = EXCLUDED.employee_email_masked,
                        employee_name = EXCLUDED.employee_name,
                        business_id = EXCLUDED.business_id,
                        branch = EXCLUDED.branch,
                        payroll_month = EXCLUDED.payroll_month,
                        gross_pay = EXCLUDED.gross_pay,
                        tax_withholding = EXCLUDED.tax_withholding,
                        insurance_deduction = EXCLUDED.insurance_deduction,
                        other_deduction = EXCLUDED.other_deduction,
                        net_pay = EXCLUDED.net_pay,
                        status = EXCLUDED.status,
                        created_by = EXCLUDED.created_by,
                        confirmed_by = EXCLUDED.confirmed_by,
                        confirmed_at = EXCLUDED.confirmed_at,
                        statement_payload = EXCLUDED.statement_payload,
                        updated_at = EXCLUDED.updated_at,
                        deleted_at = NULL
                    WHERE yeoljeong_payroll_statements.tenant_id = EXCLUDED.tenant_id
                      AND (
                        yeoljeong_payroll_statements.status NOT IN ('confirmed', 'paid')
                        OR (
                            EXCLUDED.status IN ('confirmed', 'paid')
                            AND (yeoljeong_payroll_statements.status <> 'paid' OR EXCLUDED.status = 'paid')
                            AND yeoljeong_payroll_statements.payroll_month = EXCLUDED.payroll_month
                            AND yeoljeong_payroll_statements.gross_pay = EXCLUDED.gross_pay
                            AND yeoljeong_payroll_statements.tax_withholding = EXCLUDED.tax_withholding
                            AND yeoljeong_payroll_statements.insurance_deduction = EXCLUDED.insurance_deduction
                            AND yeoljeong_payroll_statements.other_deduction = EXCLUDED.other_deduction
                            AND yeoljeong_payroll_statements.net_pay = EXCLUDED.net_pay
                        )
                      )
                    """,
                    record_id,
                    str(record.get("employee_email") or "").strip().lower() or None,
                    str(record.get("employee_email_masked") or ""),
                    str(record.get("employee_name") or ""),
                    str(record.get("business_id") or ""),
                    str(record.get("branch") or ""),
                    str(record.get("payroll_month") or ""),
                    int(record.get("gross_pay") or 0),
                    int(record.get("tax_withholding") or 0),
                    int(record.get("insurance_deduction") or 0),
                    int(record.get("other_deduction") or 0),
                    int(record.get("net_pay") or 0),
                    str(record.get("status") or "draft"),
                    str(record.get("created_by") or ""),
                    str(record.get("confirmed_by") or ""),
                    _pg_ts(record.get("confirmed_at")),
                    _record_tenant_uuid(record),
                    payload,
                    _pg_ts(record.get("updated_at") or now),
                )
            except asyncpg.IntegrityConstraintViolationError as exc:
                logger.warning("payroll_statements 저장 무결성 위반 id=%s: %s", record_id, exc)
                raise HTTPException(
                    status_code=409, detail="급여명세를 저장할 수 없습니다. 직원 이메일 등 필수 항목을 확인하십시오",
                ) from None
            return result != "INSERT 0 0"
        return False
    finally:
        if owns_connection:
            await conn.close()


async def _db_delete_ledger(name: str, row_id: str) -> bool:
    import asyncpg

    table = DB_LEDGER_TABLE_BY_NAME.get(name)
    if not table:
        return False
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        ready = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{table}")
        if not ready:
            return False
        key = "row_id" if name in GENERIC_DB_LEDGER_NAMES else "id"
        await conn.execute(f"UPDATE {table} SET deleted_at = NOW() WHERE {key} = $1", str(row_id))
        return True
    finally:
        await conn.close()


async def _db_delete_hr_ledger(name: str, row_id: str, tenant_id: str) -> bool:
    import asyncpg

    table = DB_LEDGER_TABLE_BY_NAME.get(name)
    if name not in HR_TENANT_LEDGER_NAMES or not table:
        return False
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        result = await conn.execute(
            f"UPDATE {table} SET deleted_at = NOW() WHERE id = $1 AND tenant_id = $2::uuid AND deleted_at IS NULL",
            str(row_id), UUID(tenant_id),
        )
        return result.endswith(" 1")
    finally:
        await conn.close()


def _read(name: str) -> list[dict[str, Any]]:
    file_rows = _read_file_rows(name)
    if name not in DB_LEDGER_TABLE_BY_NAME:
        return file_rows
    db_rows = _run_db(_db_fetch_ledger(name))
    if isinstance(db_rows, list):
        if name == "platform_accounts":
            db_rows = _attach_local_account_secrets(db_rows, file_rows)
        if db_rows:
            db_ids = {str(row.get("id") or "") for row in db_rows}
            missing_rows = [row for row in file_rows if str(row.get("id") or "") and str(row.get("id") or "") not in db_ids]
            if missing_rows:
                for row in missing_rows:
                    _run_db(_db_upsert_ledger(name, row))
                merged = _run_db(_db_fetch_ledger(name))
                if isinstance(merged, list) and merged:
                    if name == "platform_accounts":
                        merged = _attach_local_account_secrets(merged, file_rows)
                    return merged
            return db_rows
        if file_rows:
            for row in file_rows:
                _run_db(_db_upsert_ledger(name, row))
            seeded = _run_db(_db_fetch_ledger(name))
            if isinstance(seeded, list) and seeded:
                if name == "platform_accounts":
                    seeded = _attach_local_account_secrets(seeded, file_rows)
                return seeded
    return file_rows


def _read_hr(name: str, user: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Read HR rows with the tenant predicate in SQL; legacy NULL rows stay invisible."""
    if name not in HR_TENANT_LEDGER_NAMES:
        raise ValueError(f"not an HR tenant ledger: {name}")
    tenant_id = _tenant_id(user)
    if _db_available():
        rows = _run_db(_db_fetch_ledger(name, tenant_id))
        return rows if isinstance(rows, list) else []
    return [
        row
        for row in _read_file_rows(name)
        if str(row.get("tenant_id") or "").strip() == tenant_id and not row.get("deleted_at")
    ]


async def _db_business_tenant_matches(business_id: str, tenant_id: str) -> bool:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        return bool(await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM yeoljeong_business_tenant_mapping WHERE business_id = $1 AND tenant_id = $2::uuid)",
            business_id, UUID(tenant_id),
        ))
    finally:
        await conn.close()


def _require_business_for_tenant(business_id: Any, user: dict[str, Any] | None) -> str:
    tenant_id = _tenant_id(user)
    normalized = str(business_id or "").strip()
    if not normalized:
        raise HTTPException(status_code=400, detail="테넌트에 귀속된 사업자가 필요합니다")
    if _db_available() and not _run_db(_db_business_tenant_matches(normalized, tenant_id)):
        raise HTTPException(status_code=403, detail="테넌트에 귀속되지 않은 사업자입니다")
    return normalized


async def _db_business_tenant_id(business_id: str) -> str | None:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        value = await conn.fetchval(
            "SELECT tenant_id::text FROM yeoljeong_business_tenant_mapping WHERE business_id = $1",
            business_id,
        )
        return str(value) if value else None
    finally:
        await conn.close()


async def _db_business_invite_info(business_id: str) -> dict[str, Any] | None:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        row = await conn.fetchrow(
            "SELECT name, address FROM yeoljeong_businesses WHERE id = $1 AND deleted_at IS NULL",
            business_id,
        )
        if row is None:
            return None
        rows = await conn.fetch(
            "SELECT name FROM yeoljeong_branches WHERE business_id = $1 AND deleted_at IS NULL "
            "AND LOWER(COALESCE(NULLIF(TRIM(status), ''), 'active')) = 'active' ORDER BY sort_order, id",
            business_id,
        )
        modes = await _db_workplace_modes(conn)
        return {
            "name": str(row["name"]),
            "address": str(row["address"] or ""),
            "branches": [str(item["name"]) for item in rows],
            "workplace_mode": modes.get(business_id, ""),
        }
    finally:
        await conn.close()


async def _db_workplace_modes(conn: Any) -> dict[str, str]:
    """yeoljeong_settings(scope='ui') 에 저장된 사업자별 명시 근무 형태 {business_id: mode}."""
    data = await conn.fetchval("SELECT data FROM yeoljeong_settings WHERE scope = 'ui'")
    modes = _jsonb_object(data).get("workplace_modes")
    if not isinstance(modes, dict):
        return {}
    return {str(key): str(value) for key, value in modes.items() if str(value) in WORKPLACE_MODES}


async def _db_join_workplace_businesses() -> list[dict[str, Any]]:
    """가입 화면 공개 목록의 원자료: 테넌트에 연결된 사업자와 그 활성 지점. 민감 컬럼은 읽지 않는다."""
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        businesses = await conn.fetch(
            """
            SELECT biz.id, biz.name
              FROM yeoljeong_businesses biz
              JOIN yeoljeong_business_tenant_mapping m ON m.business_id = biz.id
             WHERE biz.deleted_at IS NULL
             ORDER BY biz.sort_order, biz.id
            """
        )
        branches = await conn.fetch(
            """
            SELECT business_id, name
              FROM yeoljeong_branches
             WHERE deleted_at IS NULL
               AND LOWER(COALESCE(NULLIF(TRIM(status), ''), 'active')) = 'active'
             ORDER BY sort_order, id
            """
        )
        modes = await _db_workplace_modes(conn)
        by_business: dict[str, list[str]] = {}
        for row in branches:
            by_business.setdefault(row["business_id"], []).append(str(row["name"]))
        return [
            {
                "id": row["id"],
                "name": str(row["name"]),
                "branches": by_business.get(row["id"], []),
                "workplace_mode": modes.get(row["id"], ""),
            }
            for row in businesses
        ]
    finally:
        await conn.close()


async def _db_business_ids_by_branch_name(branch: str) -> list[str]:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        rows = await conn.fetch(
            """SELECT DISTINCT b.business_id
                 FROM yeoljeong_branches b
                 JOIN yeoljeong_businesses biz ON biz.id = b.business_id AND biz.deleted_at IS NULL
                WHERE b.name = $1 AND b.deleted_at IS NULL
                ORDER BY b.business_id""",
            branch,
        )
        return [str(row["business_id"]) for row in rows]
    finally:
        await conn.close()


async def _db_hr_record_tenant(name: str, row_id: str) -> str | None:
    import asyncpg

    table = DB_LEDGER_TABLE_BY_NAME.get(name)
    if name not in HR_TENANT_LEDGER_NAMES or not table:
        return None
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        value = await conn.fetchval(
            f"SELECT tenant_id::text FROM {table} WHERE id = $1 AND deleted_at IS NULL",
            str(row_id),
        )
        return str(value) if value else None
    finally:
        await conn.close()


async def _db_fetch_join_requests_by_email(email: str) -> list[dict[str, Any]] | None:
    import asyncpg

    table = DB_LEDGER_TABLE_BY_NAME["employee_join_requests"]
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        ready = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{table}")
        if not ready:
            return None
        rows = await conn.fetch(
            f"SELECT * FROM {table} h WHERE h.deleted_at IS NULL AND h.tenant_id IS NOT NULL "
            "AND lower(h.employee_email) = $1 "
            "AND EXISTS (SELECT 1 FROM yeoljeong_business_tenant_mapping m "
            "WHERE m.business_id = h.business_id AND m.tenant_id = h.tenant_id) "
            "ORDER BY updated_at DESC NULLS LAST, created_at DESC NULLS LAST, id DESC",
            email,
        )
        return [_db_row_to_record("employee_join_requests", row) for row in rows]
    finally:
        await conn.close()


def _employer_scope_user(user: dict[str, Any], employer_tenant_id: str) -> dict[str, Any]:
    """가입요청 한 건을 고용주 테넌트에 읽고 쓰기 위한 범위 한정용 사용자 사본.

    호출자는 그 테넌트의 멤버가 아니다 — 이 사본은 upsert_join_request 안에서만 쓰고,
    권한 판정(_is_admin 등)에는 절대 넘기지 않는다.
    """
    scoped = dict(user)
    scoped["tenant_id"] = employer_tenant_id
    scoped["current_membership"] = {"tenant_id": employer_tenant_id, "status": "active", "role": "applicant"}
    return scoped


def _join_request_scope(business_id: str, email: str, user: dict[str, Any]) -> dict[str, Any]:
    """대상 사업자의 고용주 테넌트로 가입요청을 귀속시킬 범위를 정한다.

    호출자 JWT 테넌트가 아니라 yeoljeong_business_tenant_mapping 의 테넌트가 기준이다.
    다른 테넌트의 사업자에는 본인 이메일 요청만 낼 수 있다(남을 대신해 남의 테넌트에 쓰지 못한다).
    DB 가 없는 파일 모드에는 매핑이 없어 종전처럼 호출자 테넌트를 쓴다(_require_business_for_tenant 와 같은 규칙).
    """
    caller_tenant = _tenant_id(user)
    if not _db_available():
        return user
    employer = _run_db(_db_business_tenant_id(business_id))
    if not employer:
        raise HTTPException(status_code=400, detail="등록되지 않은 사업자입니다")
    employer = str(employer).strip()
    if employer == caller_tenant:
        return user
    if not email or email != _email(user):
        raise HTTPException(status_code=403, detail="다른 사업자에는 본인 가입요청만 등록할 수 있습니다")
    return _employer_scope_user(user, employer)


def _join_request_owner_tenant(request_id: str) -> str:
    if _db_available():
        return str(_run_db(_db_hr_record_tenant("employee_join_requests", request_id)) or "").strip()
    record = _find(_read_file_rows("employee_join_requests"), request_id)
    return str((record or {}).get("tenant_id") or "").strip()


def _require_review_tenant(request_id: str, user: dict[str, Any]) -> str:
    """가입요청의 귀속 테넌트와 호출자 테넌트가 같을 때만 승인·반려를 허용한다(다르면 403)."""
    tenant_id = _tenant_id(user)
    owner = _join_request_owner_tenant(request_id)
    if owner and owner != tenant_id:
        raise HTTPException(status_code=403, detail="다른 테넌트의 가입요청은 처리할 수 없습니다")
    return tenant_id


def _read_join_requests_by_email(email: str) -> list[dict[str, Any]]:
    """직원 본인 이메일의 가입요청을 고용주 테넌트와 무관하게 읽는다(본인 레코드만)."""
    if _db_available():
        rows = _run_db(_db_fetch_join_requests_by_email(email))
        return [row for row in rows if row.get("status") != "archived"] if isinstance(rows, list) else []
    return [
        row
        for row in _read_file_rows("employee_join_requests")
        if row.get("status") != "archived" and str(row.get("tenant_id") or "").strip() and str(row.get("email") or "").strip().lower() == email
    ]


def _require_hr_record(record: dict[str, Any] | None, user: dict[str, Any] | None, *, detail: str) -> dict[str, Any]:
    tenant_id = _tenant_id(user)
    if not record or str(record.get("tenant_id") or "").strip() != tenant_id:
        # Do not reveal whether the identifier exists in another tenant.
        raise HTTPException(status_code=404, detail=detail)
    return record


def _owned_hr_record(record: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    owned = dict(record)
    owned["tenant_id"] = _tenant_id(user)
    owned["business_id"] = _require_business_for_tenant(owned.get("business_id"), user)
    return owned


def _write(name: str, rows: list[dict[str, Any]]) -> None:
    _write_file_rows(name, rows)
    if name not in DB_LEDGER_TABLE_BY_NAME:
        return
    for row in rows:
        _run_db(_db_upsert_ledger(name, row))


def _write_hr_record(name: str, record: dict[str, Any], user: dict[str, Any] | None) -> None:
    tenant_id = _tenant_id(user)
    if str(record.get("tenant_id") or "").strip() != tenant_id:
        raise HTTPException(status_code=403, detail="다른 테넌트의 데이터는 저장할 수 없습니다")
    if _db_available():
        if not _run_db(_db_upsert_ledger(name, record)):
            raise HTTPException(status_code=404, detail="대상을 찾을 수 없습니다")
        return
    rows = _read_file_rows(name)
    existing = _find(rows, str(record.get("id") or ""))
    if existing and str(existing.get("tenant_id") or "").strip() != tenant_id:
        raise HTTPException(status_code=404, detail="대상을 찾을 수 없습니다")
    if existing:
        existing.clear()
        existing.update(record)
    else:
        rows.insert(0, record)
    _write_file_rows(name, rows)


def _delete_hr_record(name: str, row_id: str, user: dict[str, Any] | None) -> None:
    tenant_id = _tenant_id(user)
    if _db_available():
        if not _run_db(_db_delete_hr_ledger(name, row_id, tenant_id)):
            raise HTTPException(status_code=404, detail="대상을 찾을 수 없습니다")
        return
    rows = _read_file_rows(name)
    matched = next(
        (
            row
            for row in rows
            if str(row.get("id")) == str(row_id)
            and str(row.get("tenant_id") or "") == tenant_id
            and not row.get("deleted_at")
        ),
        None,
    )
    if not matched:
        raise HTTPException(status_code=404, detail="대상을 찾을 수 없습니다")
    if name == "onboarding_documents":
        # DB 모드(deleted_at)와 같게 행을 남긴다. 입사서류는 노무 분쟁의 근거다.
        now = _now()
        matched["deleted_at"] = now
        matched["updated_at"] = now
        _write_file_rows(name, rows)
        return
    _write_file_rows(name, [row for row in rows if row is not matched])


def _delete(name: str, row_id: str) -> None:
    _write_file_rows(name, [row for row in _read_file_rows(name) if str(row.get("id") or "") != str(row_id)])
    if name in DB_LEDGER_TABLE_BY_NAME:
        _run_db(_db_delete_ledger(name, row_id))


def _merge_by_id(current_items: Any, default_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    current = {str(item.get("id")): item for item in current_items if isinstance(item, dict)} if isinstance(current_items, list) else {}
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for default_item in default_items:
        item = {**default_item, **current.get(default_item["id"], {})}
        item["id"] = default_item["id"]
        merged.append(item)
        seen.add(default_item["id"])
    if isinstance(current_items, list):
        for current_item in current_items:
            if not isinstance(current_item, dict):
                continue
            current_id = str(current_item.get("id") or "").strip()
            if not current_id or current_id in seen:
                continue
            merged.append({**current_item, "id": current_id})
            seen.add(current_id)
    return merged


def _canonicalize_ui_settings(settings: dict[str, Any]) -> dict[str, Any]:
    from app.services.obys_upload_service import registration_info_gaps

    businesses = _merge_by_id(settings.get("businesses"), CANONICAL_BUSINESSES)
    canonical_names = {item["id"]: item["name"] for item in CANONICAL_BUSINESSES}
    for item in businesses:
        item["entityType"] = item.get("entityType") or "individual"
        # 저장된 상호가 이긴다. canonical 상호는 저장값이 비었을 때만 쓴다(id 는 그대로).
        item["name"] = str(item.get("name") or "").strip() or canonical_names.get(item["id"], "")
        item["status"] = item.get("status") or "active"
        item["workplaceMode"] = _clean_workplace_mode(item.get("workplaceMode"))
        missing = registration_info_gaps(item, BUSINESS_REGISTRATION_FIELDS)
        item["needs_registration_info"] = bool(missing)
        item["missing_registration_fields"] = missing

    branches = _merge_by_id(settings.get("branches"), CANONICAL_BRANCHES)
    canonical_branch_names = {item["id"]: item["name"] for item in CANONICAL_BRANCHES}
    canonical_branch_businesses = {item["id"]: item["businessId"] for item in CANONICAL_BRANCHES}
    all_business_ids = {str(item.get("id") or "") for item in businesses}
    normalized_branches: list[dict[str, Any]] = []
    for item in branches:
        if item["id"] in canonical_branch_names:
            item["name"] = str(item.get("name") or "").strip() or canonical_branch_names[item["id"]]
            item["businessId"] = canonical_branch_businesses[item["id"]]
        else:
            item["name"] = str(item.get("name") or "").strip()
            business_id = str(item.get("businessId") or item.get("business_id") or "").strip()
            if not item["name"] or business_id not in all_business_ids:
                continue
            item["businessId"] = business_id
        item["status"] = item.get("status") or "active"
        normalized_branches.append(item)
    branches = normalized_branches
    all_branch_names = {str(item.get("name") or "") for item in branches}

    def normalize_business_ref(item: dict[str, Any]) -> dict[str, Any]:
        next_item = {**item}
        business_id = str(next_item.get("businessId") or next_item.get("business_id") or "").strip()
        if business_id not in all_business_ids:
            business_id = MIA_BUSINESS_ID
        next_item["businessId"] = business_id
        if "business_id" in next_item:
            next_item["business_id"] = business_id
        branch = str(next_item.get("branch") or "").strip()
        if branch and branch not in all_branch_names:
            next_item["branch"] = MIA_BRANCH_NAME
        service = str(next_item.get("service") or "").strip()
        if service in CONNECTOR_LABELS:
            next_item["service"] = service
            next_item["label"] = str(next_item.get("label") or CONNECTOR_LABELS[service]).strip()
            next_item["category"] = str(next_item.get("category") or "").strip()
            next_item["collectionMode"] = str(
                next_item.get("collectionMode") or next_item.get("collection_mode") or "browser-automation"
            ).strip()
            next_item["dataScope"] = str(next_item.get("dataScope") or next_item.get("data_scope") or "").strip()
            next_item["requiredProof"] = str(
                next_item.get("requiredProof") or next_item.get("required_proof") or ""
            ).strip()
            next_item["loginUrl"] = str(next_item.get("loginUrl") or next_item.get("login_url") or "").strip()
            next_item["username"] = str(next_item.get("username") or "").strip()
            next_item["businessRegistrationNoMasked"] = str(
                next_item.get("businessRegistrationNoMasked")
                or next_item.get("business_registration_no_masked")
                or ""
            ).strip()
            next_item["status"] = str(next_item.get("status") or "ready").strip()
        return next_item

    return {
        "businesses": businesses,
        "branches": branches,
        "accounts": [normalize_business_ref(item) for item in settings.get("accounts", []) if isinstance(item, dict)],
        "staff": [item for item in settings.get("staff", []) if isinstance(item, dict)],
        "integrations": [normalize_business_ref(item) for item in settings.get("integrations", []) if isinstance(item, dict)],
    }


def _jsonb_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _encrypt_secret(value: str) -> str:
    try:
        from app.core.credential_vault import encrypt_value

        return encrypt_value(value)
    except Exception as exc:
        raise HTTPException(status_code=500, detail="계정 비밀번호 암호화에 실패했습니다") from exc


def _decrypt_secret(value: str) -> str:
    if not value:
        return ""
    try:
        from app.core.credential_vault import decrypt_value

        return decrypt_value(value)
    except Exception:
        return ""


def _normalize_origin(value: Any) -> str:
    text = str(value or "").strip().rstrip("/")
    if not text:
        return ""
    parsed = urlparse(text)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    if parsed.netloc:
        return f"https://{parsed.netloc.lower()}"
    return text.lower()


def _delivery_service_for_vault_origin(origin: Any) -> str:
    normalized = _normalize_origin(origin)
    for service, origins in DELIVERY_AGENT_VAULT_ORIGINS.items():
        if normalized in {_normalize_origin(item) for item in origins}:
            return service
    return ""


async def _db_fetch_delivery_agent_vault_credentials() -> list[dict[str, Any]] | None:
    import asyncpg

    origins = sorted(
        {_normalize_origin(origin) for service_origins in DELIVERY_AGENT_VAULT_ORIGINS.values() for origin in service_origins}
    )
    if not origins:
        return []
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        ready = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", "public.agent_vault_credentials")
        if not ready:
            return []
        rows = await conn.fetch(
            """
            SELECT id, work_key, origin, label, username_enc, password_enc, metadata
              FROM agent_vault_credentials
             WHERE is_active = TRUE
               AND origin = ANY($1::text[])
             ORDER BY work_key, origin, label
            """,
            origins,
        )
        return [dict(row) for row in rows]
    finally:
        await conn.close()


async def _db_fetch_bank_agent_vault_credentials(
    service: str,
    tenant_id: str,
) -> list[dict[str, Any]]:
    """Fetch encrypted bank login rows for one tenant and approved origins."""
    import asyncpg

    origins = sorted({_normalize_origin(value) for value in BANK_AGENT_VAULT_ORIGINS.get(service, ())})
    if not origins or not tenant_id:
        return []
    try:
        tenant_uuid = UUID(str(tenant_id))
    except (TypeError, ValueError, AttributeError):
        return []
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        ready = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", "public.agent_vault_credentials")
        if not ready:
            return []
        rows = await conn.fetch(
            """
            SELECT id, work_key, origin, label, username_enc, password_enc, metadata
              FROM agent_vault_credentials
             WHERE tenant_id = $1
               AND is_active = TRUE
               AND origin = ANY($2::text[])
             ORDER BY updated_at DESC, label
            """,
            tenant_uuid,
            origins,
        )
        return [dict(row) for row in rows]
    finally:
        await conn.close()


def _bank_login_from_agent_vault(
    *,
    service: str,
    tenant_id: str,
    expected_username: str,
    business_id: str,
    branch_names: set[str],
) -> dict[str, str]:
    """Resolve a Password Manager login without crossing tenant boundaries."""
    if not tenant_id or not _db_available():
        return {}
    rows = _run_db(_db_fetch_bank_agent_vault_credentials(service, tenant_id))
    if not isinstance(rows, list) or not rows:
        return {}
    expected = str(expected_username or "").strip().lower()

    def _rank(row: dict[str, Any]) -> tuple[int, int, int, str]:
        metadata = _jsonb_object(row.get("metadata"))
        username = _decrypt_secret(str(row.get("username_enc") or "")).strip().lower()
        row_business = str(metadata.get("business_id") or metadata.get("businessId") or "").strip()
        row_branch = str(metadata.get("branch") or "").strip()
        return (
            1 if expected and username == expected else 0,
            1 if business_id and row_business == business_id else 0,
            1 if branch_names and row_branch in branch_names else 0,
            str(row.get("id") or ""),
        )

    ranked = sorted(rows, key=_rank, reverse=True)
    best = ranked[0]
    best_rank = _rank(best)
    # A non-singleton Vault set needs at least one positive identity/scope match.
    if len(ranked) > 1 and not any(best_rank[:3]):
        return {}
    username = _decrypt_secret(str(best.get("username_enc") or "")).strip()
    password = _decrypt_secret(str(best.get("password_enc") or ""))
    if not username or not password:
        return {}
    return {
        "login_username": username,
        "login_password": password,
        "agent_vault_credential_id": str(best.get("id") or ""),
        "agent_vault_origin": _normalize_origin(best.get("origin")),
    }


def _hydrate_delivery_account_passwords_from_agent_vault(rows: list[dict[str, Any]]) -> int:
    """Copy matching Agent Vault password ciphertexts into delivery accounts.

    Platform accounts keep usernames in the Yeoljeong settings file, while
    Agent Vault stores imported browser credentials by origin. Matching by
    service origin and username lets automatic collection reuse already
    approved Vault credentials without exposing plaintext passwords.
    """
    targets = [
        row
        for row in rows
        if str(row.get("service") or "") in PLATFORM_LABELS
        and str(row.get("username") or "").strip()
        and not _has_secret_value(row, "password")
    ]
    if not targets or not _db_available():
        return 0

    vault_rows = _run_db(_db_fetch_delivery_agent_vault_credentials())
    if not isinstance(vault_rows, list) or not vault_rows:
        return 0

    by_service_scope: dict[tuple[str, str, str], dict[str, Any]] = {}
    by_service_username: dict[tuple[str, str], dict[str, Any]] = {}
    for vault_row in vault_rows:
        metadata = _jsonb_object(vault_row.get("metadata"))
        service = str(metadata.get("service") or "").strip() or _delivery_service_for_vault_origin(vault_row.get("origin"))
        encrypted_password = str(vault_row.get("password_enc") or "")
        if not service or not encrypted_password:
            continue
        business_id = str(metadata.get("business_id") or metadata.get("businessId") or "").strip()
        branch = BRANCH_ALIASES.get(
            str(metadata.get("branch") or "").strip(),
            str(metadata.get("branch") or "").strip(),
        )
        if business_id and branch:
            by_service_scope.setdefault((service, business_id, branch), vault_row)
        username = _decrypt_secret(str(vault_row.get("username_enc") or "")).strip()
        if not username:
            continue
        key = (service, username.lower())
        if key not in by_service_username:
            by_service_username[key] = vault_row

    if not by_service_scope and not by_service_username:
        return 0

    synced_at = _now()
    changed = 0
    for row in targets:
        service = str(row.get("service") or "").strip()
        username = str(row.get("username") or "").strip().lower()
        business_id = str(row.get("business_id") or "").strip()
        branch = BRANCH_ALIASES.get(str(row.get("branch") or "").strip(), str(row.get("branch") or "").strip())
        vault_row = by_service_scope.get((service, business_id, branch)) or by_service_username.get((service, username))
        if not vault_row:
            continue
        row["password_enc"] = str(vault_row.get("password_enc") or "")
        row["password_source"] = "agent_vault"
        row["agent_vault_credential_id"] = str(vault_row.get("id") or "")
        row["agent_vault_origin"] = _normalize_origin(vault_row.get("origin"))
        row["updated_at"] = synced_at
        if str(row.get("portal_status") or "") in {"action_required", "credential_required"}:
            row["portal_status"] = "credential_registered"
            row["portal_message"] = "Agent Vault 자격증명과 매칭되어 자동수집 비밀번호를 반영했습니다."
        changed += 1
    return changed


_ACCOUNT_SECRET_FIELD_MAP: dict[str, str] = {
    "password": "password_enc",
    "api_key": "api_key_enc",
    "client_secret": "client_secret_enc",
    "certificate_password": "certificate_password_enc",
    "account_no": "account_no_enc",
    "account_password": "account_password_enc",
    "business_registration_no": "business_registration_no_enc",
}


def _migrate_platform_account_secrets(rows: list[dict[str, Any]]) -> bool:
    changed = False
    for row in rows:
        for plaintext_field, encrypted_field in _ACCOUNT_SECRET_FIELD_MAP.items():
            plaintext = str(row.get(plaintext_field) or "")
            if not plaintext:
                continue
            if not row.get(encrypted_field):
                row[encrypted_field] = _encrypt_secret(plaintext)
            row.pop(plaintext_field, None)
            changed = True
    return changed


def _has_account_secret(row: dict[str, Any]) -> bool:
    return any(bool(row.get(field)) for field in _ACCOUNT_SECRET_FIELDS)


def _masked_digits(value: Any, *, visible_tail: int = 4) -> str:
    digits = re.sub(r"\D+", "", str(value or ""))
    if not digits:
        return ""
    if len(digits) <= visible_tail:
        return "*" * len(digits)
    return f"{'*' * max(3, len(digits) - visible_tail)}{digits[-visible_tail:]}"


def _has_secret_value(row: dict[str, Any], plaintext_field: str) -> bool:
    encrypted_field = _ACCOUNT_SECRET_FIELD_MAP.get(plaintext_field, "")
    return bool(encrypted_field and row.get(encrypted_field))


def _public_platform_account_status(row: dict[str, Any]) -> str:
    status = str(row.get("status") or "ready").strip()
    sync_status = str(row.get("last_sync_status") or row.get("portal_status") or "").strip()
    service = str(row.get("service") or "").strip()
    collection_mode = str(row.get("collection_mode") or row.get("collectionMode") or "").strip()
    has_browser_state = bool(
        str(row.get("storage_state_path") or row.get("browser_storage_state_path") or row.get("baemin_storage_state_path") or "").strip()
    )
    if sync_status in {"queued", "succeeded", "partial", "action_required", "failed"}:
        return sync_status
    if sync_status == "running":
        started_text = str(row.get("last_sync_at") or row.get("updated_at") or "").strip()
        try:
            started_at = datetime.fromisoformat(started_text.replace("Z", "+00:00"))
        except ValueError:
            started_at = None
        if started_at and datetime.now(started_at.tzinfo or KST) - started_at < timedelta(seconds=60):
            return "running"
        if service in PLATFORM_LABELS and collection_mode in DELIVERY_UPLOAD_COLLECTION_MODES and not has_browser_state:
            return "upload_required"
        return "credential_required" if service in PLATFORM_LABELS and not has_browser_state else "blocked"
    if service in PLATFORM_LABELS and not _has_secret_value(row, "password") and not has_browser_state:
        return "credential_required"
    if service in PLATFORM_LABELS and collection_mode in DELIVERY_UPLOAD_COLLECTION_MODES:
        return "upload_required"
    if service in BANK_QUICK_SERVICE_CONFIG and collection_mode == "bank-quick-service":
        for key in ("password", "account_no", "account_password", "business_registration_no"):
            if not _has_secret_value(row, key):
                return "credential_required"
    if service in FINANCIAL_TRANSACTION_SERVICES and collection_mode in {"bank-excel", "card-pg-report", "statement-upload"}:
        return "upload_required"
    return status


def _missing_connector_requirements(row: dict[str, Any]) -> list[str]:
    service = str(row.get("service") or "").strip()
    collection_mode = str(row.get("collection_mode") or row.get("collectionMode") or "").strip()
    missing: list[str] = []
    if service in PLATFORM_LABELS:
        if not str(row.get("username") or "").strip():
            missing.append("아이디")
        has_browser_state = bool(
            str(row.get("storage_state_path") or row.get("browser_storage_state_path") or row.get("baemin_storage_state_path") or "").strip()
        )
        if not _has_secret_value(row, "password") and not has_browser_state:
            missing.append("비밀번호 또는 PC Agent 로그인 세션")
        if collection_mode in DELIVERY_UPLOAD_COLLECTION_MODES and not has_browser_state:
            missing.append("브라우저 자동화 방식 선택 또는 포털 CSV/엑셀 업로드")
    if service in BANK_QUICK_SERVICE_CONFIG and collection_mode == "bank-quick-service":
        for label, key in (
            ("로그인 비밀번호", "password"),
            ("조회용 계좌번호", "account_no"),
            ("계좌비밀번호", "account_password"),
            ("사업자번호", "business_registration_no"),
        ):
            if not _has_secret_value(row, key):
                missing.append(label)
    return list(dict.fromkeys(missing))


def _mark_platform_account_sync_state(account: dict[str, Any], *, status: str, message: str, synced_at: str) -> None:
    account["last_sync_status"] = status
    account["portal_status"] = status
    account["portal_message"] = message
    account["last_sync_at"] = synced_at
    account["updated_at"] = synced_at
    account_id = str(account.get("id") or "")
    if not account_id:
        return
    rows = _read("platform_accounts")
    for row in rows:
        if str(row.get("id") or "") == account_id:
            row.update(
                {
                    "last_sync_status": status,
                    "portal_status": status,
                    "portal_message": message,
                    "last_sync_at": synced_at,
                    "updated_at": synced_at,
                }
            )
            _write("platform_accounts", rows)
            break


def _delivery_public_collection_status(status: Any) -> str:
    raw = str(status or "").strip().lower()
    if raw in DELIVERY_COLLECTION_STATUSES:
        return raw
    if raw in {"completed", "success"}:
        return "succeeded"
    if raw in {"no_records", "empty", "authenticated_no_rows"}:
        return "partial"
    if raw in DELIVERY_ACTION_REQUIRED_STATUSES:
        return "action_required"
    if raw in {"stale", "error"}:
        return "failed"
    return "failed" if raw else "failed"


def _delivery_public_error_code(status: str, error_code: Any) -> str:
    raw = str(error_code or "").strip()
    upper = raw.upper()
    if upper in {"", "NONE", "NULL"}:
        if status == "partial":
            return "AUTHENTICATED_NO_ROWS"
        return ""
    if upper == "PC_AGENT_SESSION_REQUIRED":
        return "PC_AGENT_SESSION_REQUIRED"
    if upper in {"ACCOUNT_NOT_REGISTERED", "CREDENTIAL_REQUIRED", "CREDENTIALS_MISSING"}:
        return "MISSING_CREDENTIALS"
    if upper == "BAEMIN_SECURITY_BLOCKED":
        return "BAEMIN_SECURITY_BLOCKED"
    if upper.endswith("_SECURITY_BLOCKED") or upper in {"SECURITY_BLOCKED", "PORTAL_BLOCKED"}:
        return "PORTAL_BLOCKED"
    if upper == "DDANGYO_NUMERIC_CAPTCHA_REQUIRED":
        return "DDANGYO_NUMERIC_CAPTCHA_REQUIRED"
    if upper in {"MFA_REQUIRED", "CAPTCHA_REQUIRED", "PORTAL_AUTH_CHALLENGE"}:
        return "PORTAL_AUTH_CHALLENGE"
    if upper in {"NO_RECORDS", "NO_ROWS", "AUTHENTICATED_NO_ROWS"}:
        return "AUTHENTICATED_NO_ROWS"
    return upper


# Fields that must never appear in API responses or logs.
_ACCOUNT_SECRET_FIELDS: frozenset[str] = frozenset(
    set(_ACCOUNT_SECRET_FIELD_MAP) | set(_ACCOUNT_SECRET_FIELD_MAP.values())
)


def _normalize_delivery_scope(business_id: Any, branch: Any) -> tuple[str, str]:
    normalized_branch = BRANCH_ALIASES.get(str(branch or "").strip(), str(branch or "").strip())
    normalized_business = str(business_id or "").strip()
    expected_business = BUSINESS_BY_BRANCH.get(normalized_branch)
    if normalized_business not in CANONICAL_BUSINESS_IDS:
        raise HTTPException(status_code=400, detail="등록되지 않은 사업자입니다")
    if not expected_business or expected_business != normalized_business:
        raise HTTPException(status_code=400, detail="사업자와 지점 연결이 일치하지 않습니다")
    return normalized_business, normalized_branch


def _normalize_connector_scope(service: str, business_id: Any, branch: Any) -> tuple[str, str]:
    if service in PLATFORM_LABELS:
        return _normalize_delivery_scope(business_id, branch)
    normalized_business = str(business_id or "").strip()
    normalized_branch = BRANCH_ALIASES.get(str(branch or "").strip(), str(branch or "").strip())
    if normalized_business not in CANONICAL_BUSINESS_IDS:
        raise HTTPException(status_code=400, detail="등록되지 않은 사업자입니다")
    if normalized_branch:
        expected_business = BUSINESS_BY_BRANCH.get(normalized_branch)
        if not expected_business or expected_business != normalized_business:
            raise HTTPException(status_code=400, detail="사업자와 지점 연결이 일치하지 않습니다")
    return normalized_business, normalized_branch


def _get_pool_or_none() -> Any | None:
    try:
        from app.core.db_pool import get_pool

        return get_pool()
    except Exception:
        return None


async def get_storage_status(user: dict[str, Any]) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="저장소 상태 확인 권한이 없습니다")
    ledger_files = sorted(set(JSON_LEDGER_FILES) | GENERIC_DB_LEDGER_NAMES)
    json_ledgers = []
    for name in ledger_files:
        path = _path(name)
        file_rows = _read_file_rows(name) if path.exists() else []
        json_ledgers.append(
            {
                "name": name,
                "path": str(path),
                "exists": path.exists(),
                "records": len(file_rows),
            }
        )

    pool = _get_pool_or_none()
    db_tables = {name: False for name in (*SETTINGS_TABLES, *HR_LEDGER_TABLES, *DELIVERY_LEDGER_TABLES)}
    if pool is not None:
        try:
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT table_name
                      FROM information_schema.tables
                     WHERE table_schema = 'public'
                       AND table_name = ANY($1::text[])
                    """,
                    list(db_tables),
                )
            existing = {row["table_name"] for row in rows}
            db_tables = {name: name in existing for name in db_tables}
        except Exception:
            pass
    elif _db_available():
        try:
            import asyncpg

            conn = await asyncpg.connect(_db_url(), timeout=5)
            try:
                rows = await conn.fetch(
                    """
                    SELECT table_name
                      FROM information_schema.tables
                     WHERE table_schema = 'public'
                       AND table_name = ANY($1::text[])
                    """,
                    list(db_tables),
                )
            finally:
                await conn.close()
            existing = {row["table_name"] for row in rows}
            db_tables = {name: name in existing for name in db_tables}
        except Exception:
            pass

    settings_db_ready = all(db_tables[name] for name in SETTINGS_TABLES)
    hr_db_ready = all(db_tables[name] for name in HR_LEDGER_TABLES)
    delivery_db_ready = all(db_tables[name] for name in DELIVERY_LEDGER_TABLES)
    return {
        "checked_at": _now(),
        "mode": "database+json-fallback" if any([settings_db_ready, hr_db_ready, delivery_db_ready]) else "json-only",
        "settings": {
            "source": "database" if settings_db_ready else "json",
            "tables": {name: db_tables[name] for name in SETTINGS_TABLES},
        },
        "hr_ledgers": {
            "source": "database" if hr_db_ready else "json",
            "tables": {name: db_tables[name] for name in HR_LEDGER_TABLES},
            "json_files": json_ledgers,
        },
        "delivery_ledgers": {
            "source": "database" if delivery_db_ready else "json",
            "tables": {name: db_tables[name] for name in DELIVERY_LEDGER_TABLES},
        },
        "migration": {
            "settings": "113_yeoljeong_finance_settings.sql",
            "hr_ledgers": "115_yeoljeong_finance_hr_ledgers.sql",
            "delivery_ledgers": "116_yeoljeong_finance_delivery_ledgers.sql",
            "hr_db_ready": hr_db_ready,
            "delivery_db_ready": delivery_db_ready,
            "note": "각 DB 테이블이 실제 적용되기 전까지 해당 원장은 기존 JSON 파일을 유지합니다.",
        },
    }


def _mask_email(email: str) -> str:
    email = str(email or "").strip().lower()
    if "@" not in email:
        return email
    local, domain = email.split("@", 1)
    if len(local) <= 2:
        masked = local[:1] + "*"
    else:
        masked = local[:2] + "*" * max(1, len(local) - 2)
    return f"{masked}@{domain}"


def _mask_phone(phone: str) -> str:
    digits = re.sub(r"\D+", "", str(phone or ""))
    if len(digits) < 7:
        return phone
    return f"{digits[:3]}-****-{digits[-4:]}"


def _safe_filename(filename: str) -> str:
    name = Path(filename or "upload.bin").name
    name = re.sub(r"[^A-Za-z0-9_.가-힣 -]+", "_", name).strip(" .")
    return name or "upload.bin"


def _find(rows: list[dict[str, Any]], item_id: str) -> dict[str, Any] | None:
    return next((row for row in rows if str(row.get("id")) == str(item_id)), None)


EMPLOYEE_ACCESS_ROLES: dict[str, dict[str, Any]] = {
    "employee": {
        "label": "직원",
        "can_edit_local_data": False,
        "can_manage_settings": False,
        "can_manage_automation": False,
        "can_import_settlements": False,
        "can_manage_onboarding": False,
    },
    "viewer": {
        "label": "조회 전용",
        "can_edit_local_data": False,
        "can_manage_settings": False,
        "can_manage_automation": False,
        "can_import_settlements": False,
        "can_manage_onboarding": False,
    },
    "member": {
        "label": "운영 입력자",
        "can_edit_local_data": True,
        "can_manage_settings": False,
        "can_manage_automation": False,
        "can_import_settlements": True,
        "can_manage_onboarding": False,
    },
    "admin": {
        "label": "운영 관리자",
        "can_edit_local_data": True,
        "can_manage_settings": True,
        "can_manage_automation": True,
        "can_import_settlements": True,
        "can_manage_onboarding": True,
    },
}


def _employee_access_role(role: Any) -> str:
    normalized = str(role or "employee").strip().lower()
    return normalized if normalized in EMPLOYEE_ACCESS_ROLES else "employee"


def _is_admin(user: dict[str, Any]) -> bool:
    email = _email(user)
    user_role = str(user.get("user_role") or "").strip().lower()
    privileged_principal = bool(user.get("is_internal_admin")) or user_role in {"ceo", "admin", "system"}
    if email and not privileged_principal:
        membership = user.get("current_membership")
        membership_valid = (
            isinstance(membership, dict)
            and str(membership.get("status") or "").strip().lower() == "active"
            and str(membership.get("tenant_id") or "").strip() == str(user.get("tenant_id") or "").strip()
        )
        employee_record = next(
            (
                row
                for row in (_read_hr("employee_join_requests", user) if membership_valid else [])
                if str(row.get("email") or "").strip().lower() == email
                and str(row.get("status") or "").strip().lower() == "approved"
            ),
            None,
        )
        if employee_record:
            return _employee_access_role(employee_record.get("role")) == "admin"
    tenant_role = str(user.get("tenant_role") or "").strip().lower()
    membership_role = str((user.get("current_membership") or {}).get("role") or "").strip().lower()
    return bool(
        user.get("is_admin")
        or user.get("is_internal_admin")
        or tenant_role in {"owner", "admin"}
        or membership_role in {"owner", "admin"}
        or user_role in {"ceo", "admin", "system"}
    )


def _email(user: dict[str, Any]) -> str:
    return str(user.get("email") or "").strip().lower()


def _filter_user(rows: list[dict[str, Any]], user: dict[str, Any], *email_keys: str) -> list[dict[str, Any]]:
    if _is_admin(user):
        return rows
    email = _email(user)
    if not email:
        # 빈 이메일 == 빈 이메일 매칭 금지 — 이메일 없는 행(NULL/'')이 이메일 없는 계정에 보이면 안 된다.
        return []
    return [row for row in rows if any(str(row.get(key) or "").strip().lower() == email for key in email_keys)]


def _document_meta(document_type: str) -> dict[str, str]:
    return next((item for item in DOCUMENT_TYPES if item["type"] == document_type), DOCUMENT_TYPES[-1])


def _required_document_types() -> list[dict[str, str]]:
    return [item for item in DOCUMENT_TYPES if item.get("requirement") == "필수"]


def list_document_types() -> list[dict[str, str]]:
    return DOCUMENT_TYPES


def employee_request_permissions(own: dict[str, Any]) -> dict[str, Any]:
    """직원 가입요청 한 건에서 /session permissions 를 만든다. 레거시·비레거시 테넌트가 같은 규칙을 쓴다."""
    status = str(own.get("status") or "pending").strip().lower()
    if status == "approved":
        access_role = _employee_access_role(own.get("role"))
        role_config = EMPLOYEE_ACCESS_ROLES[access_role]
        return {
            "role": access_role,
            "role_label": role_config["label"],
            "employee_request_status": status,
            "employee_request_id": own.get("id"),
            "can_view": True,
            "can_edit_local_data": role_config["can_edit_local_data"],
            "can_manage_settings": role_config["can_manage_settings"],
            "can_manage_automation": role_config["can_manage_automation"],
            "can_import_settlements": role_config["can_import_settlements"],
            "can_manage_onboarding": role_config["can_manage_onboarding"],
            "can_upload_own_documents": True,
        }
    return {
        "role": f"employee_{status}",
        "role_label": "직원 가입 반려" if status == "rejected" else "직원 가입요청",
        "employee_request_status": status,
        "employee_request_id": own.get("id"),
        "can_view": True,
        "can_edit_local_data": False,
        "can_manage_settings": False,
        "can_manage_automation": False,
        "can_import_settlements": False,
        "can_manage_onboarding": False,
        "can_upload_own_documents": status != "rejected",
    }


def session_for_user(user: dict[str, Any]) -> dict[str, Any]:
    _tenant_id(user)
    email = _email(user)
    joins = [row for row in _read_hr("employee_join_requests", user) if row.get("status") != "archived"]
    own = next((row for row in joins if str(row.get("email") or "").strip().lower() == email), None)
    user_role = str(user.get("user_role") or "").strip().lower()
    privileged_principal = bool(user.get("is_internal_admin")) or user_role in {"ceo", "admin", "system"}
    admin = _is_admin(user)
    if own and not privileged_principal:
        permissions = employee_request_permissions(own)
    elif admin:
        permissions = {
            "role": "owner",
            "role_label": "총괄 운영관리자",
            "can_view": True,
            "can_edit_local_data": True,
            "can_manage_settings": True,
            "can_manage_automation": True,
            "can_import_settlements": True,
            "can_manage_onboarding": True,
            "can_upload_own_documents": True,
        }
    else:
        permissions = {
            "role": "member",
            "role_label": "운영관리자",
            "can_view": True,
            "can_edit_local_data": True,
            "can_manage_settings": False,
            "can_manage_automation": False,
            "can_import_settlements": False,
            "can_manage_onboarding": False,
            "can_upload_own_documents": True,
        }
    return {
        "user": {
            "id": user.get("user_id"),
            "email": email,
            "name": user.get("name") or "",
            "tenant_id": user.get("tenant_id") or "",
            "is_admin": admin,
        },
        "tenant": user.get("current_tenant") or {"id": user.get("tenant_id")},
        "permissions": permissions,
    }


INVITE_BUSINESS_ERROR = "초대할 수 없는 사업자입니다"


def _business_invite_info(business_id: str) -> dict[str, Any] | None:
    """사업자 상호·사업장 주소·활성 지점명 목록·명시 근무 형태. DB 모드는 DB 가 기준, 파일 모드는 기본 사업자·지점 목록이 기준이다."""
    if _db_available():
        info = _run_db(_db_business_invite_info(business_id))
        return info if isinstance(info, dict) else None
    business = next((item for item in CANONICAL_BUSINESSES if item["id"] == business_id), None)
    if not business:
        return None
    branches = [item["name"] for item in CANONICAL_BRANCHES if item["businessId"] == business_id]
    branches += [name for name, owner in BUSINESS_BY_BRANCH.items() if owner == business_id and name not in branches]
    ui_businesses = _read_json_object("settings").get("ui_settings", {}).get("businesses")
    saved = next((item for item in ui_businesses or [] if isinstance(item, dict) and item.get("id") == business_id), {})
    return {
        "name": business["name"],
        "address": str(saved.get("address") or business.get("address") or ""),
        "branches": branches,
        "workplace_mode": _clean_workplace_mode(saved.get("workplaceMode")),
    }


def _clean_workplace_mode(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in WORKPLACE_MODES else ""


def _effective_workplace_mode(explicit: Any, active_branch_count: int) -> str:
    return _clean_workplace_mode(explicit) or ("branches" if active_branch_count > 0 else "office")


def _workplace_choices(name: str, branches: list[str], explicit_mode: Any) -> dict[str, Any]:
    mode = _effective_workplace_mode(explicit_mode, len(branches))
    return {"mode": mode, "workplaces": [OFFICE_WORKPLACE] if mode == "office" else list(branches)}


def _business_workplaces(business_id: str) -> dict[str, Any] | None:
    """가입요청이 받을 수 있는 근무지. office 사업자는 '사무실' 하나, 매장형은 활성 지점 전부."""
    info = _business_invite_info(business_id)
    if info is None:
        return None
    branches = [str(item) for item in info.get("branches") or []]
    return {
        "name": str(info.get("name") or ""),
        "address": str(info.get("address") or ""),
        **_workplace_choices(str(info.get("name") or ""), branches, info.get("workplace_mode")),
    }


def _normalize_office_workplace(business_id: str, branch: str) -> str:
    """office 사업자의 근무지는 '사무실' 하나다. 빈 값과 예전 방식(사업자명을 지점 칸에 적음)을 '사무실' 로 맞춘다."""
    if not (business_id and _db_available()):
        return branch
    view = _business_workplaces(business_id)
    if view and view["mode"] == "office" and branch in ("", view["name"]):
        return OFFICE_WORKPLACE
    return branch


async def list_join_workplaces() -> dict[str, Any]:
    """로그인 전 가입 화면용 사업자·근무지 목록. 사업자명·근무지명만 내보낸다(사업자번호·주소 제외).

    DB 모드는 고용주 테넌트에 연결된 사업자만, 파일 모드는 기본 사업자 목록을 쓴다.
    """
    items: list[dict[str, Any]] = []
    if _db_available():
        for row in await _db_join_workplace_businesses():
            if _is_e2e_test_business(row.get("id"), row.get("name")):
                continue
            branches = [str(item) for item in row.get("branches") or []]
            items.append(
                {"business_id": str(row["id"]), "business_name": str(row["name"]), **_workplace_choices(str(row["name"]), branches, row.get("workplace_mode"))}
            )
    else:
        for business in CANONICAL_BUSINESSES:
            view = _business_workplaces(business["id"])
            if view:
                items.append({"business_id": business["id"], "business_name": view["name"], "mode": view["mode"], "workplaces": view["workplaces"]})
    return {
        "businesses": [
            {
                "business_id": item["business_id"],
                "business_name": item["business_name"],
                "mode": item["mode"],
                "workplaces": [{"branch": name, "label": name} for name in item["workplaces"]],
            }
            for item in items
        ]
    }


def _invite_target_label(business_name: str, branch: str) -> str:
    return f"{business_name} · {branch}" if branch else business_name


def _clean_invite_targets(raw: Any) -> list[dict[str, str]]:
    cleaned: list[dict[str, str]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        business_id = str(item.get("business_id") or "").strip()
        branch = str(item.get("branch") or "").strip()
        branch = BRANCH_ALIASES.get(branch, branch)
        if {"business_id": business_id, "branch": branch} not in cleaned:
            cleaned.append({"business_id": business_id, "branch": branch})
    return cleaned


def _validated_invite_targets(payload: dict[str, Any], user: dict[str, Any]) -> list[dict[str, str]]:
    caller_tenant = _tenant_id(user)
    strict_tenant = not _is_legacy_caller(user)
    targets = _clean_invite_targets(payload.get("targets"))
    legacy = not targets
    if legacy:
        # 하위호환: targets 없이 branch 만 오면 종전처럼 지점명으로 사업자를 정한다.
        branch = str(payload.get("branch") or "").strip()
        branch = BRANCH_ALIASES.get(branch, branch)
        business_id = str(BUSINESS_BY_BRANCH.get(branch) or "")
        if not business_id:
            if strict_tenant:
                raise HTTPException(status_code=400, detail=INVITE_BUSINESS_ERROR)
            return []
        targets = [{"business_id": business_id, "branch": branch}]
    business_ids = [target["business_id"] for target in targets]
    if len(set(business_ids)) != len(business_ids):
        # 가입요청의 키는 (이메일, 사업자)라 같은 사업자의 지점 둘은 요청 하나로 합쳐진다.
        raise HTTPException(status_code=400, detail="한 사업자에서는 매장을 하나만 고를 수 있습니다")
    for target in targets:
        business_id, branch = target["business_id"], target["branch"]
        if not business_id:
            raise HTTPException(status_code=400, detail=INVITE_BUSINESS_ERROR)
        if _db_available():
            owner = _run_db(_db_business_tenant_id(business_id))
            if not owner or str(owner).strip() != caller_tenant:
                # 레거시 테넌트는 종전 400, 그 밖의 테넌트는 타 테넌트 사업자 존재 여부를 드러내지 않는 403.
                raise HTTPException(
                    status_code=403 if strict_tenant else 400,
                    detail=INVITE_BUSINESS_ERROR,
                )
        elif business_id not in CANONICAL_BUSINESS_IDS:
            raise HTTPException(status_code=400, detail=INVITE_BUSINESS_ERROR)
        info = _business_invite_info(business_id)
        if info is None:
            raise HTTPException(status_code=400, detail=INVITE_BUSINESS_ERROR)
        if branch and not legacy and branch not in _business_workplaces(business_id)["workplaces"]:
            raise HTTPException(status_code=400, detail=f"{info['name']}의 지점이 아닙니다: {branch}")
    return targets


def _invite_view(invite: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
    """저장된 초대에 사업자 상호·매장 표시 문자열을 붙인다. 예전 초대(targets 없음)는 지점명에서 유추한다."""
    view = dict(invite)
    # 초대 이메일 원문은 응답에 내보내지 않는다 — 마스킹본만.
    invite_email = str(view.pop("email", "") or "").strip().lower()
    view["email_masked"] = _mask_email(invite_email) if invite_email else ""
    targets = _clean_invite_targets(invite.get("targets"))
    if not targets:
        branch = str(invite.get("branch") or "").strip()
        branch = BRANCH_ALIASES.get(branch, branch)
        business_id = str(invite.get("business_id") or BUSINESS_BY_BRANCH.get(branch) or "").strip()
        targets = [{"business_id": business_id, "branch": branch}] if (business_id or branch) else []
    labels: list[str] = []
    for target in targets:
        business_id = target["business_id"]
        if business_id and business_id not in names:
            info = _business_invite_info(business_id)
            names[business_id] = str(info["name"]) if info else ""
        business_name = names.get(business_id) or str(invite.get("business_name") or "") or business_id
        labels.append(_invite_target_label(business_name, target["branch"]) if business_name else target["branch"])
    first_id = targets[0]["business_id"] if targets else ""
    view["targets"] = targets
    view["business_id"] = first_id
    view["business_name"] = (names.get(first_id) or str(invite.get("business_name") or "")) if first_id else ""
    view["branch_labels"] = labels
    return view


def _is_legacy_caller(user: dict[str, Any]) -> bool:
    from app.core.obys_tenant import is_legacy_obys_tenant

    return is_legacy_obys_tenant(user)


def _invite_scope_tenant(user: dict[str, Any]) -> str | None:
    """초대 열람·취소 범위. None 은 내부관리자(전체 열람), 그 밖에는 호출자의 검증된 테넌트."""
    role = str(user.get("user_role") or "").strip().lower()
    if user.get("is_internal_admin") or role in {"ceo", "admin", "system"}:
        return None
    return _tenant_id(user)


def _require_owner_path_admin(user: dict[str, Any], detail: str) -> None:
    """게이트가 신규 테넌트 대표에게 여는 경로의 서비스측 관문. 레거시 테넌트는 종전 판정 그대로, 그 밖에는 관리자만(직원 member 403)."""
    tenant_id = _tenant_id(user)
    if _is_legacy_caller({"tenant_id": tenant_id}):
        return
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail=detail)


def _approved_own_employee_request(user: dict[str, Any]) -> dict[str, Any] | None:
    """호출자 테넌트에서 본인 이메일의 가장 최근 직원 가입요청이 approved 일 때만 그 레코드를 돌려준다(/session 과 같은 판정)."""
    user_role = str(user.get("user_role") or "").strip().lower()
    email = _email(user)
    if not email or user.get("is_internal_admin") or user_role in {"ceo", "admin", "system"}:
        return None
    own = [row for row in _read_hr("employee_join_requests", user) if row.get("status") != "archived" and str(row.get("email") or "").strip().lower() == email]
    if not own:
        return None
    own.sort(key=lambda row: str(row.get("updated_at") or row.get("reviewed_at") or row.get("requested_at") or ""), reverse=True)
    latest = own[0]
    if employee_request_permissions(latest)["employee_request_status"] != "approved":
        return None
    return latest


def _require_onboarding_reader(user: dict[str, Any], detail: str) -> None:
    """입사서류 조회 관문: 관리자(종전 판정)이거나 승인된 직원 본인. 그 밖(미승인 member·직원 기록 없음)은 403."""
    try:
        _require_owner_path_admin(user, detail)
        return
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
    if _approved_own_employee_request(user) is None:
        raise HTTPException(status_code=403, detail=detail)


def _invite_owner_tenants(invite: dict[str, Any]) -> set[str]:
    """초대 대상 사업자들의 소유 테넌트. _validated_invite_targets 와 같은 _db_business_tenant_id 판정을 쓴다."""
    targets = _clean_invite_targets(invite.get("targets"))
    if not targets:
        branch = str(invite.get("branch") or "").strip()
        branch = BRANCH_ALIASES.get(branch, branch)
        targets = [{"business_id": str(invite.get("business_id") or BUSINESS_BY_BRANCH.get(branch) or "").strip(), "branch": branch}]
    owners: set[str] = set()
    if not _db_available():
        return owners
    for target in targets:
        if target["business_id"]:
            owner = _run_db(_db_business_tenant_id(target["business_id"]))
            if owner and str(owner).strip():
                owners.add(str(owner).strip())
    return owners


def _invite_in_scope(invite: dict[str, Any], scope_tenant: str | None, *, strict: bool = False) -> bool:
    if scope_tenant is None:
        return True
    owners = _invite_owner_tenants(invite)
    if strict:
        # 비레거시 테넌트: 소유 테넌트가 호출자로 확인되는 초대만. 귀속을 특정할 수 없으면 숨긴다.
        return scope_tenant in owners
    # 테넌트를 특정할 수 없는 레거시 초대(매핑 없음·파일 모드)는 종전처럼 관리자에게 그대로 보인다.
    return not owners or scope_tenant in owners


def list_invites(user: dict[str, Any]) -> list[dict[str, Any]]:
    if not _is_admin(user):
        return []
    scope_tenant = _invite_scope_tenant(user)
    names: dict[str, str] = {}
    rows = sorted(_read("employee_invites"), key=lambda row: row.get("created_at", ""), reverse=True)
    strict = not _is_legacy_caller(user)
    return [_invite_view(row, names) for row in rows if _invite_in_scope(row, scope_tenant, strict=strict)]


def revoke_invite(invite_id: str, user: dict[str, Any]) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="직원 초대 취소 권한이 없습니다")
    rows = _read("employee_invites")
    invite = _find(rows, invite_id)
    if not invite:
        raise HTTPException(status_code=404, detail="초대를 찾을 수 없습니다")
    if not _invite_in_scope(invite, _invite_scope_tenant(user), strict=not _is_legacy_caller(user)):
        raise HTTPException(status_code=403, detail="다른 사업자의 초대는 취소할 수 없습니다")
    status = str(invite.get("status") or "").strip().lower()
    if status == "accepted":
        raise HTTPException(status_code=409, detail="이미 수락된 초대는 취소할 수 없습니다. 가입요청을 반려하십시오.")
    if status == "revoked":
        return _invite_view(invite, {})
    invite["status"] = "revoked"
    invite["revoked_at"] = _now()
    invite["revoked_by"] = _email(user)
    invite.pop("token", None)
    _write("employee_invites", rows)
    return _invite_view(invite, {})


INVITE_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+$")


# ---------------------------------------------------------------------------
# 직원 가입 규칙 (OBYS-JOIN-RULES-20261104)
#
# 2026-11-04 실측: 오타 도메인(naver.comc)이 INVITE_EMAIL_RE 를 통과해 10/22 자동승인됐고,
# 초대 링크(empal, 휴대폰 빈칸)와 직접 가입(gmail)이 한 사람에게 계정 둘을 만들었다.
# 이메일·휴대폰 검증은 가입(_prepare_join_request)·초대(create_invite)·초대수락이 모두 아래 함수를 쓴다.
# ---------------------------------------------------------------------------
JOIN_TRUSTED_EMAIL_DOMAINS = (
    "naver.com", "gmail.com", "daum.net", "hanmail.net", "kakao.com",
    "nate.com", "hotmail.com", "outlook.com", "icloud.com", "empal.com",
)
# 신뢰 도메인과 철자가 가까워도 실재하는 도메인 — 오타로 오인해 막지 않는다.
JOIN_KNOWN_EMAIL_DOMAINS = frozenset({
    "mail.com", "email.com", "msn.com", "live.com", "me.com", "mac.com", "yahoo.com", "yahoo.co.kr",
    "protonmail.com", "proton.me", "korea.com", "hanmir.com", "dreamwiz.com", "paran.com", "lycos.co.kr",
    "kakao.co.kr", "hotmail.co.kr", "outlook.kr", "outlook.co.kr",
})
JOIN_TEST_EMAIL_DOMAINS = frozenset({"obys.invalid", "example.test", "aads.dev"})
JOIN_RESERVED_EMAIL_SUFFIXES = (".invalid", ".test", ".example", ".localhost")
JOIN_PHONE_REQUIRED_ERROR = "휴대폰 번호를 입력해 주십시오"
JOIN_PHONE_FORMAT_ERROR = "휴대폰 번호 형식이 올바르지 않습니다 (예: 010-1234-5678)"


def _edit_distance(left: str, right: str) -> int:
    previous = list(range(len(right) + 1))
    before_previous = previous
    for i, a in enumerate(left, 1):
        current = [i]
        for j, b in enumerate(right, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (a != b)))
            # 인접 글자 맞바꿈(gmial↔gmail)은 한 번의 실수로 센다.
            if i > 1 and j > 1 and a == right[j - 2] and left[i - 2] == b:
                current[j] = min(current[j], before_previous[j - 2] + 1)
        before_previous, previous = previous, current
    return previous[-1]


def _extra_email_domains() -> frozenset[str]:
    """OBYS_JOIN_EXTRA_EMAIL_DOMAINS(쉼표 구분)로 운영자가 추가한 신뢰 도메인."""
    raw = os.environ.get("OBYS_JOIN_EXTRA_EMAIL_DOMAINS", "")
    return frozenset(item.strip().lower() for item in raw.split(",") if item.strip())


def suggest_email_domain(domain: str) -> str:
    """주요 도메인의 오타로 보이면 맞는 도메인을, 아니면 ''. 신뢰·실재·시험·추가 도메인은 항상 ''."""
    domain = str(domain or "").strip().lower()
    if (
        not domain
        or domain in _extra_email_domains()
        or domain in JOIN_TRUSTED_EMAIL_DOMAINS
        or domain in JOIN_KNOWN_EMAIL_DOMAINS
        or domain in JOIN_TEST_EMAIL_DOMAINS
        or domain.endswith(JOIN_RESERVED_EMAIL_SUFFIXES)
    ):
        return ""
    best, best_distance = "", 3
    for trusted in JOIN_TRUSTED_EMAIL_DOMAINS:
        # TLD 뒤에 글자가 붙은 형태(naver.comc, gmail.comm) — 편집거리가 3 이상이어도 잡는다.
        if domain.startswith(trusted) and domain[len(trusted)] != ".":
            return trusted
        distance = _edit_distance(domain, trusted)
        # 점 앞이 5글자 이하인 짧은 도메인은 편집거리 1 이내만 후보 — 실재 도메인을 오타로 오인하지 않는다.
        if len(domain.split(".", 1)[0]) <= 5 and distance > 1:
            continue
        if distance < best_distance:
            best, best_distance = trusted, distance
    return best


def validate_join_email(
    raw: Any,
    *,
    required: bool = True,
    format_error: str = "이메일 형식이 올바르지 않습니다",
    domain_confirmed: bool = False,
) -> str:
    """가입·초대·가입요청 공통 이메일 검증. 소문자 정규화한 값을 돌려준다.

    required=False 이고 비어 있으면 ''. 형식 오류·주요 도메인 오타는 400(오타면 "혹시 naver.com 인가요?").
    domain_confirmed=True 이면 사용자가 도메인을 확인했으므로 오타 후보로는 막지 않는다(형식 검사는 그대로).
    """
    email = str(raw or "").strip().lower()
    if not email:
        if required:
            raise HTTPException(status_code=400, detail="이메일을 입력해 주십시오")
        return ""
    if len(email) > 254 or not INVITE_EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail=format_error)
    domain = email.rsplit("@", 1)[1]
    tld = domain.rsplit(".", 1)[1]
    if len(tld) < 2 or not tld.isalpha():
        raise HTTPException(status_code=400, detail=format_error)
    suggestion = "" if domain_confirmed else suggest_email_domain(domain)
    if suggestion:
        raise HTTPException(
            status_code=400,
            detail=f"이메일 도메인 '{domain}' 이(가) 올바르지 않은 것 같습니다. 혹시 {suggestion} 인가요?",
        )
    return email


def normalize_kr_mobile(raw: Any) -> str:
    """휴대폰 숫자 정규화: 01 로 시작하는 10~11자리(+82 접두는 0 으로 환원). 아니면 ''."""
    digits = re.sub(r"\D+", "", str(raw or ""))
    if digits.startswith("82") and digits[2:3] == "1":
        digits = "0" + digits[2:]
    return digits if digits.startswith("01") and len(digits) in (10, 11) else ""


def validate_join_phone(raw: Any, *, required: bool = True) -> str:
    """정규화된 휴대폰 숫자. 비어 있으면 required 일 때 400, 아니면 ''. 형식이 틀리면 항상 400."""
    if not re.sub(r"\D+", "", str(raw or "")):
        if required:
            raise HTTPException(status_code=400, detail=JOIN_PHONE_REQUIRED_ERROR)
        return ""
    normalized = normalize_kr_mobile(raw)
    if not normalized:
        raise HTTPException(status_code=400, detail=JOIN_PHONE_FORMAT_ERROR)
    return normalized


def _normalize_invite_email(raw: Any, *, domain_confirmed: bool = False) -> str:
    """초대 이메일 검증·소문자 정규화. 비어 있으면 ''(이메일 없는 예전 방식 초대)."""
    return validate_join_email(
        raw, required=False, format_error="초대 이메일 형식이 올바르지 않습니다", domain_confirmed=domain_confirmed
    )


def _join_phone_key(row: dict[str, Any]) -> str:
    return normalize_kr_mobile(row.get("phone") or row.get("employee_phone"))


def _join_name_key(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).lower()


def _join_row_in_business(row: dict[str, Any], business_id: str) -> bool:
    return bool(business_id) and (
        str(row.get("business_id") or "").strip() == business_id or _record_business_id(row) == business_id
    )


def _join_duplicate_matches(
    rows: list[dict[str, Any]], *, email: str, business_id: str, name: str, phone_key: str
) -> dict[str, list[dict[str, Any]]]:
    """같은 사업장의 approved/pending 중 이메일이 다른 계정을 휴대폰 일치(phone)·이름만 일치(name)로 나눈다."""
    result: dict[str, list[dict[str, Any]]] = {"phone": [], "name": []}
    name_key = _join_name_key(name)
    for row in rows:
        if row.get("deleted_at") or str(row.get("status") or "").strip().lower() not in {"approved", "pending"}:
            continue
        if str(row.get("email") or "").strip().lower() == email or not _join_row_in_business(row, business_id):
            continue
        other_phone = _join_phone_key(row)
        if phone_key and other_phone == phone_key:
            result["phone"].append(row)
        elif name_key and _join_name_key(row.get("name")) == name_key:
            result["name"].append(row)
    return result


def _join_duplicate_account_view(row: dict[str, Any]) -> dict[str, Any]:
    email = str(row.get("email") or "").strip().lower()
    return {
        "id": str(row.get("id") or ""),
        "email_masked": _mask_email(email),
        "status": str(row.get("status") or ""),
        "name": str(row.get("name") or ""),
    }


def _masked_emails(rows: list[dict[str, Any]]) -> str:
    return ", ".join(sorted({_mask_email(str(row.get("email") or "").strip().lower()) for row in rows}))


def _enforce_join_phone_rules(
    record: dict[str, Any],
    payload: dict[str, Any],
    existing: dict[str, Any] | None,
    rows: list[dict[str, Any]],
    *,
    self_signup: bool,
) -> None:
    """휴대폰 필수·중복 가입 차단. 본인 가입(직접·초대)에만 필수와 409 를 적용한다 — 관리자 대리 등록은 형식만 본다.

    같은 사업장에 같은 정규화 휴대폰의 approved/pending 이 다른 이메일로 있으면 409(저장·자동승인 없음).
    이름만 같고 휴대폰이 다르면 record['duplicate_warning'] 에 경고만 남긴다.
    """
    phone_input = str(payload.get("phone") or record.get("phone") or "").strip()
    legacy_blank = bool(existing) and str(existing.get("status") or "").strip().lower() == "approved" and not phone_input
    phone_key = validate_join_phone(phone_input, required=self_signup and not legacy_blank)
    record.pop("duplicate_warning", None)
    if not self_signup:
        return
    email = str(record.get("email") or "").strip().lower()
    matches = _join_duplicate_matches(
        rows, email=email, business_id=str(record.get("business_id") or ""), name=str(record.get("name") or ""), phone_key=phone_key
    )
    if phone_key and matches["phone"]:
        raise HTTPException(
            status_code=409,
            detail=f"이미 {_masked_emails(matches['phone'])} 계정으로 가입돼 있습니다. 그 계정으로 로그인하세요",
        )
    if matches["name"]:
        record["duplicate_warning"] = {
            "type": "same_name_different_phone",
            "accounts": [_join_duplicate_account_view(row) for row in matches["name"]],
        }


def join_request_warnings(record: dict[str, Any]) -> list[dict[str, Any]]:
    warning = record.get("duplicate_warning")
    if not isinstance(warning, dict) or not warning.get("accounts"):
        return []
    masked = ", ".join(str(item.get("email_masked") or "") for item in warning["accounts"])
    return [
        {
            "code": "same_name_different_phone",
            "message": f"같은 이름의 다른 계정({masked})이 있습니다. 같은 분이면 기존 계정으로 로그인하고, 아니면 관리자 확인을 기다려 주십시오",
            "accounts": warning["accounts"],
        }
    ]


def create_invite(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="직원 초대 권한이 없습니다")
    invite_email = _normalize_invite_email(
        payload.get("email"), domain_confirmed=bool(payload.get("email_domain_confirmed"))
    )
    targets = _validated_invite_targets(payload, user)
    rows = _read("employee_invites")
    now = _now()
    token = secrets.token_urlsafe(24)
    branch = targets[0]["branch"] if targets else str(payload.get("branch") or "").strip()
    invite = {
        "id": str(uuid4()),
        "token": token,
        "tenant_id": str(user.get("tenant_id") or _run_db(_db_business_tenant_id(targets[0]["business_id"])) or ""),
        "phone": str(payload.get("phone") or "").strip(),
        "phone_masked": _mask_phone(str(payload.get("phone") or "")),
        "name": str(payload.get("name") or "").strip(),
        "email": invite_email,
        "email_masked": _mask_email(invite_email) if invite_email else "",
        "branch": branch,
        "role": str(payload.get("role") or "member"),
        "status": "pending",
        "memo": str(payload.get("memo") or ""),
        "created_by": _email(user),
        "created_at": now,
        "expires_at": (datetime.now(KST) + timedelta(hours=int(payload.get("expires_in_hours") or 72))).isoformat(timespec="seconds"),
    }
    invite.update(_invite_view({**invite, "targets": targets}, {}))
    rows.insert(0, invite)
    _write("employee_invites", rows)
    # 저장본에는 이메일 원문이 있고, 응답에는 마스킹본만 나간다.
    return _invite_view(invite, {})


def _invite_expired(invite: dict[str, Any]) -> bool:
    """expires_at 이 지난 초대인가. 값이 없거나 해석할 수 없는 예전 초대는 만료로 보지 않는다."""
    raw = str(invite.get("expires_at") or "").strip()
    if not raw:
        return False
    try:
        expires = datetime.fromisoformat(raw)
    except ValueError:
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=KST)
    return expires < datetime.now(KST)


def _find_invite(token: str) -> dict[str, Any]:
    token = str(token or "").strip()
    invite = next((row for row in _read("employee_invites") if token and row.get("token") == token), None)
    if not invite:
        raise HTTPException(status_code=404, detail="초대를 찾을 수 없습니다")
    if str(invite.get("status") or "").strip().lower() == "revoked":
        raise HTTPException(status_code=404, detail="취소된 초대입니다")
    if _invite_expired(invite):
        raise HTTPException(status_code=410, detail="만료된 초대입니다")
    return invite


def resolve_invite(token: str) -> dict[str, Any]:
    view = _invite_view(_find_invite(token), {})
    view.pop("token", None)
    return view


def public_resolve_invite(token: str) -> dict[str, Any]:
    """Public response is an allowlist; never expose contact originals or internal IDs."""
    invite = _find_invite(token)
    try:
        expires = datetime.fromisoformat(str(invite.get("expires_at") or ""))
    except ValueError:
        raise HTTPException(status_code=410, detail="유효기간을 확인할 수 없는 초대입니다")
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=KST)
    if expires <= datetime.now(KST):
        raise HTTPException(status_code=410, detail="만료된 초대입니다")
    view = _invite_view(invite, {})
    view["phone_masked"] = _mask_phone(str(invite.get("phone") or ""))
    return {key: view.get(key, "") for key in (
        "business_name", "branch", "branch_labels", "name", "email_masked", "phone_masked"
    )}


async def _personal_tenant_has_business(tenant_id: str) -> bool:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        return bool(await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM yeoljeong_business_tenant_mapping WHERE tenant_id=$1::uuid)", tenant_id
        ))
    finally:
        await conn.close()


async def _archive_invite_personal_tenant(user_id: str, personal: str, company: str) -> bool:
    from app import auth

    if not personal or personal == company or await _personal_tenant_has_business(personal):
        logger.info("invite personal tenant archive skipped: mapped or same tenant")
        return False
    pool = await auth._ensure_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            tenant = await conn.fetchrow("SELECT id FROM tenants WHERE id=$1::uuid FOR UPDATE", personal)
            if not tenant:
                return False
            eligible = await conn.fetchval("""
                SELECT EXISTS(SELECT 1 FROM tenants t WHERE t.id=$1::uuid
                  AND t.kind='customer' AND t.status='active' AND t.deleted_at IS NULL
                  AND t.created_at >= now()-interval '24 hours'
                  AND (SELECT count(*) FROM tenant_memberships m
                       WHERE m.tenant_id=t.id AND m.status='active')=1
                  AND EXISTS(SELECT 1 FROM tenant_memberships m WHERE m.tenant_id=t.id
                       AND m.user_id=$2 AND m.status='active' AND m.role='owner')
                  AND NOT EXISTS(SELECT 1 FROM tenant_invites i WHERE i.tenant_id=t.id))
            """, personal, user_id)
            if not eligible:
                logger.info("invite personal tenant archive skipped: eligibility")
                return False
            await conn.execute("""UPDATE tenants SET status='archived', deleted_at=now(),
                metadata=COALESCE(metadata,'{}'::jsonb)||'{"archived_reason":"employee_invite_accepted"}'::jsonb
                WHERE id=$1::uuid""", personal)
            await conn.execute("""UPDATE tenant_memberships SET status='removed', updated_at=now()
                WHERE tenant_id=$1::uuid AND user_id=$2 AND status='active'""", personal, user_id)
    return True


async def _switch_invite_session(user: dict[str, Any], company: str) -> dict[str, Any]:
    from app import auth

    user_id = str(user.get("user_id") or user.get("id") or "")
    switched = await auth.switch_user_tenant(user_id, company)
    version = await auth.session_version_for(user_id)
    token = auth.create_token(user_id, _email(user), is_admin=bool(user.get("is_admin")),
                              tenant_id=company, session_version=version)
    archive_status = "skipped"
    try:
        if await _archive_invite_personal_tenant(user_id, str(user.get("tenant_id") or ""), company):
            archive_status = "ok"
    except Exception:
        archive_status = "failed"
        logger.exception("초대 개인 테넌트 보관 실패: user_id=%s", user_id)
    return {"token": token, "tenant_id": company, "session_version": version,
            "user_id": user_id, "email": _email(user), "name": switched["user"].get("name") or "",
            "session_switch": "ok", "personal_tenant_archive": archive_status}


def _rollback_join_requests(done: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]]) -> None:
    for scope_user, saved, previous in reversed(done):
        try:
            if previous:
                _write_hr_record("employee_join_requests", previous, scope_user)
            else:
                _delete_hr_record("employee_join_requests", str(saved.get("id") or ""), scope_user)
        except Exception:
            logger.exception("초대 수락 롤백 실패: %s", saved.get("id"))


def _name_key(value: Any) -> str:
    return " ".join(str(value or "").split())


def _link_payroll_by_invite(invite: dict[str, Any], targets: list[dict[str, str]], user: dict[str, Any]) -> dict[str, Any]:
    """수락 성공 뒤, 이름만 있던 급여내역서(employee_email 없음)를 초대 이메일 계정에 연결한다.

    초대 이메일이 있을 때만 한다 — 이메일 없는 초대는 아무 계정이나 수락할 수 있어 이름만으로 남의 급여를 가져가게 된다.
    이름이 정확히 같은 행만 대상이고(괄호 별칭·부분일치 제외), confirmed 행은 건드리지 않는다.
    같은 이름이 두 사람 이상으로 보이면 한 건도 연결하지 않는다. 멱등: 이미 연결된 행은 다음 호출에서 후보가 아니다.
    """
    email = _email(user)
    name = _name_key(invite.get("name"))
    result: dict[str, Any] = {"linked": 0, "linked_ids": [], "reason": ""}
    if not str(invite.get("email") or "").strip():
        result["reason"] = "invite_without_email"
        return result
    if not name:
        result["reason"] = "invite_without_name"
        return result
    linked_at = _now()
    for target in targets:
        business_id = target.get("business_id") or ""
        if not business_id:
            continue
        try:
            scope_user = _join_request_scope(business_id, email, user)
            rows = _read_hr("payroll_statements", scope_user)
        except HTTPException:
            result["reason"] = result["reason"] or "business_scope_unavailable"
            continue
        candidates = [
            row
            for row in rows
            if str(row.get("business_id") or "").strip() == business_id
            and not str(row.get("employee_email") or "").strip()
            and str(row.get("status") or "").strip().lower() != "confirmed"
            and not row.get("payroll_validation_errors")
            and _name_key(row.get("employee_name")) == name
        ]
        if not candidates:
            result["reason"] = result["reason"] or "no_matching_statement"
            continue
        identities = {
            str(row.get("employee_request_id") or row.get("employee_id") or row.get("employee_no") or "").strip()
            for row in candidates
        } - {""}
        month_branch = [(str(row.get("payroll_month") or ""), str(row.get("branch") or "")) for row in candidates]
        # 같은 달·같은 지점에 같은 이름의 내역서가 둘 이상이면 한 사람의 겸직이 아니라 동명이인이 의심된다.
        if len(identities) > 1 or len(set(month_branch)) != len(month_branch):
            logger.warning("초대 급여 연결 보류(동명이인 의심): business=%s name=%s", business_id, name)
            result["reason"] = "ambiguous_name"
            continue
        for row in candidates:
            updated = {
                **row,
                "employee_email": email,
                "employee_email_masked": _mask_email(email),
                "email_pending": False,
                "linked_by_invite": {"invite_id": invite.get("id"), "statement_id": row.get("id"), "linked_at": linked_at},
                "updated_at": linked_at,
            }
            _write_hr_record("payroll_statements", updated, scope_user)
            result["linked"] += 1
            result["linked_ids"].append(str(row.get("id") or ""))
    if result["linked"]:
        result["reason"] = ""
    return result


def accept_invite(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    invite = _find_invite(str(payload.get("token") or ""))
    invite_email = str(invite.get("email") or "").strip().lower()
    if invite_email and invite_email != _email(user):
        # 어느 회사·점포의 초대인지 알려 주지 않는다.
        raise HTTPException(status_code=403, detail="초대받은 이메일로 로그인/가입해 주십시오")
    if str(invite.get("status") or "").strip().lower() == "accepted" and str(invite.get("accepted_email") or "").strip().lower() != _email(user):
        raise HTTPException(status_code=409, detail="이미 다른 계정이 수락한 초대입니다")
    # 초대 토큰이 가리키는 매장이 기준이다 — 본문 branch 로 다른 사업자에 갈아타지 못한다.
    # upsert_join_request 가 그 사업자의 고용주 테넌트(매핑)에 요청을 귀속한다.
    stored_targets = _clean_invite_targets(invite.get("targets"))
    if stored_targets:
        targets = stored_targets
    else:
        targets = [{"business_id": "", "branch": str(invite.get("branch") or payload.get("branch") or "")}]
    requests_payloads = []
    for target in targets:
        item = {
            "name": payload.get("name") or invite.get("name") or "",
            "email": _email(user),
            "branch": target["branch"],
            "phone": payload.get("phone") or invite.get("phone") or "",
            "resident_no": payload.get("resident_no"),
            "require_resident_no": payload.get("require_resident_no", False),
            "memo": payload.get("memo") or "전화번호 초대 링크로 회원가입",
            "invite_id": invite.get("id"),
            "email_domain_confirmed": bool(payload.get("email_domain_confirmed")),
        }
        if target["business_id"]:
            item["business_id"] = target["business_id"]
        requests_payloads.append(item)

    def _reject(exc: HTTPException, item: dict[str, Any]) -> HTTPException:
        if exc.detail == JOIN_RESIDENT_NUMBER_REQUIRED_ERROR:
            return HTTPException(status_code=400, detail=exc.detail)
        where = item.get("branch") or item.get("business_id") or ""
        if item.get("resident_no"):
            # A supplied branch in a legacy invite must never be reflected with the number.
            return HTTPException(status_code=exc.status_code, detail=exc.detail)
        status = 409 if exc.status_code == 409 and item.get("phone") else 400
        return HTTPException(status_code=status, detail=f"초대 수락 실패({where}): {exc.detail}" if where else str(exc.detail))

    # 1단계: 저장 없이 전 매장을 먼저 검증한다 — 한 곳이라도 안 되면 아무것도 만들지 않는다.
    for item in requests_payloads:
        try:
            _prepare_join_request(item, user)
        except HTTPException as exc:
            raise _reject(exc, item) from exc
    # 2단계: 저장. 중간에 실패하면 이미 만든 요청을 되돌린다.
    created: list[dict[str, Any]] = []
    done: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]] = []
    for item in requests_payloads:
        try:
            _record, scope_user, previous = _prepare_join_request(item, user)
            saved = upsert_join_request(item, user)
        except Exception as exc:
            _rollback_join_requests(done)
            if isinstance(exc, HTTPException):
                raise _reject(exc, item) from exc
            raise
        created.append(saved)
        done.append((scope_user, saved, previous))
    rows = _read("employee_invites")
    target = _find(rows, invite["id"])
    if target:
        target["status"] = "accepted"
        target["accepted_at"] = _now()
        target["accepted_email"] = _email(user)
        _write("employee_invites", rows)
    # 급여 연결 실패가 수락 자체를 되돌리지는 않는다 — 가입요청은 이미 만들어졌다.
    try:
        payroll_link = _link_payroll_by_invite(invite, stored_targets, user)
    except Exception:
        logger.exception("초대 수락 후 급여내역서 연결 실패: invite=%s", invite.get("id"))
        payroll_link = {"linked": 0, "linked_ids": [], "reason": "link_failed"}
    # 단일 매장 호출부 호환: 첫 가입요청의 필드를 최상위에도 펼친다.
    return {**created[0], "requests": created, "request": created[0], "payroll_link": payroll_link}


def _annotate_join_request_duplicates(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """관리자 검토용: 대기 요청마다 같은 사업장·같은 휴대폰의 다른 계정(마스킹)과 휴대폰 미입력 여부를 붙인다."""
    annotated = []
    for row in rows:
        phone_key = _join_phone_key(row)
        item = dict(row)
        item["phone_missing"] = not re.sub(r"\D+", "", str(row.get("phone") or ""))
        if str(row.get("status") or "").strip().lower() == "pending" and phone_key:
            others = _join_duplicate_matches(
                rows,
                email=str(row.get("email") or "").strip().lower(),
                business_id=str(row.get("business_id") or "").strip() or _record_business_id(row),
                name="",
                phone_key=phone_key,
            )["phone"]
            item["duplicate_suspect"] = bool(others)
            item["duplicate_accounts"] = [_join_duplicate_account_view(other) for other in others]
        annotated.append(item)
    return annotated


def list_join_requests(user: dict[str, Any]) -> list[dict[str, Any]]:
    return _annotate_join_request_duplicates(_list_join_requests(user))


def _list_join_requests(user: dict[str, Any]) -> list[dict[str, Any]]:
    from app.core.obys_tenant import is_legacy_obys_tenant

    if is_legacy_obys_tenant(user):
        rows = [row for row in _read_hr("employee_join_requests", user) if row.get("status") != "archived"]
        return sorted(_filter_user(rows, user, "email"), key=lambda row: row.get("requested_at", ""), reverse=True)
    # 레거시가 아닌 테넌트의 owner/admin 은 자기 테넌트에 귀속된 가입요청 전체를 본다(삭제 제외).
    # 신규 가입자는 누구나 자기 개인 테넌트의 owner 이므로(직원도 포함) 본인 이메일의 가입요청
    # (고용주 테넌트에 귀속)도 항상 합친다. 다른 사람의 타 테넌트 요청은 섞이지 않는다.
    tenant_id = _tenant_id(user)
    email = _email(user)
    rows: dict[str, dict[str, Any]] = {}
    if _is_admin(user):
        for row in _read_hr("employee_join_requests", user):
            if str(row.get("tenant_id") or "").strip() == tenant_id and not row.get("deleted_at") and row.get("status") != "archived":
                rows[str(row.get("id") or "")] = row
    if email:
        for row in _read_join_requests_by_email(email):
            rows.setdefault(str(row.get("id") or ""), row)
    return sorted(rows.values(), key=lambda row: row.get("requested_at", ""), reverse=True)


JOIN_BRANCH_MISMATCH_ERROR = "직원의 사업자와 지점 연결이 일치하지 않습니다"
JOIN_NAME_REQUIRED_ERROR = "직원 이름(실명)을 입력해 주십시오"
JOIN_NAME_EMAIL_ERROR = "이름에 이메일 아이디를 넣지 말고 실명을 입력해 주십시오"
JOIN_RESIDENT_NUMBER_REQUIRED_ERROR = "주민등록번호를 입력해 주십시오"


E2E_BUSINESS_ID_PREFIX = "biz-e2e-"
E2E_BUSINESS_NAME_PREFIX = "E2E-"
UNKNOWN_JOIN_BUSINESS_ERROR = "등록되지 않은 사업자입니다"


def _is_e2e_test_business(business_id: Any, name: Any = "") -> bool:
    """E2E 시험 사업자(id 접두 'biz-e2e-' 또는 상호 'E2E-' 시작). 가입 화면 공개 목록과 가입 검증이 같은 기준을 쓴다."""
    return str(business_id or "").strip().startswith(E2E_BUSINESS_ID_PREFIX) or str(name or "").strip().startswith(E2E_BUSINESS_NAME_PREFIX)


def _validate_join_business_branch(business_id: str, branch: str, *, require_branch: bool = False) -> None:
    """가입요청의 (사업자, 근무지) 조합이 가입 화면 목록에 있는지 판정한다. accept_invite 도 _prepare_join_request 로 여기를 거친다.

    DB 모드는 yeoljeong_businesses/branches 가 기준이라 새로 만든 사업자·지점도 통과한다.
    office 사업자의 근무지는 '사무실' 하나뿐이다(_normalize_office_workplace 가 먼저 맞춘다).
    파일 모드(DB 없음)는 종전 코드 상수 판정을 그대로 쓴다. 테넌트 격리 판정은 여기가 아니라
    _join_request_scope·_owned_hr_record 가 맡는다.
    """
    if _is_e2e_test_business(business_id):
        raise HTTPException(status_code=400, detail=UNKNOWN_JOIN_BUSINESS_ERROR)
    if not (business_id and _db_available()):
        if branch and (business_id not in CANONICAL_BUSINESS_IDS or BUSINESS_BY_BRANCH.get(branch) != business_id):
            raise HTTPException(status_code=400, detail=JOIN_BRANCH_MISMATCH_ERROR)
        return
    view = _business_workplaces(business_id)
    if view is None or _is_e2e_test_business(business_id, view["name"]):
        raise HTTPException(status_code=400, detail=UNKNOWN_JOIN_BUSINESS_ERROR)
    if not branch:
        if require_branch:
            raise HTTPException(status_code=400, detail="근무 점포를 선택해 주십시오")
        return
    if branch in view["workplaces"]:
        return
    raise HTTPException(status_code=400, detail=JOIN_BRANCH_MISMATCH_ERROR)


def _resolve_join_business_by_branch(branch: str) -> str:
    """상수 BUSINESS_BY_BRANCH 에 없는 지점 이름을 DB 로 사업자에 해석한다. 파일 모드·미등록 지점은 빈 문자열."""
    if not (branch and _db_available()):
        return ""
    found = _run_db(_db_business_ids_by_branch_name(branch))
    business_ids = sorted({str(item).strip() for item in (found or []) if str(item).strip()})
    if len(business_ids) > 1:
        raise HTTPException(
            status_code=400,
            detail="같은 이름의 지점이 여러 사업자에 있습니다 — 사업자를 지정해 주십시오",
        )
    return business_ids[0] if business_ids else ""


def _is_join_proxy_registration(user: dict[str, Any], email: str) -> bool:
    """관리자가 다른 직원 이메일로 대신 등록하는 경우만 True. 일반 member 가 남의 이메일을 보내는 것은 대리 등록이 아니다."""
    requester_email = _email(user)
    return bool(requester_email and requester_email != email and _is_admin(user))


def _prepare_join_request(
    payload: dict[str, Any], user: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """가입요청 레코드를 검증·구성만 한다(저장 없음). (record, scope_user, 기존 레코드)를 돌려준다."""
    _tenant_id(user)
    rrn = payload.get("resident_no")
    if isinstance(rrn, str):
        rrn = rrn.strip()
    identity = None
    if rrn is not None and rrn != "":
        identity = resident_number.parse(rrn)
        resident_number.reject_duplicate({key: value for key, value in payload.items() if key != "resident_no"}, identity[0])
    email = str(payload.get("email") or _email(user)).strip().lower()
    if not email:
        raise HTTPException(status_code=400, detail="직원 이메일이 필요합니다")
    email = validate_join_email(email, domain_confirmed=bool(payload.get("email_domain_confirmed")))
    # 겸직: 가입요청의 식별 키는 (email, business_id) 다. 사업자가 다르면 별개 고용주라 별개 요청이다.
    payload_branch = str(payload.get("branch") or "").strip()
    payload_branch = BRANCH_ALIASES.get(payload_branch, payload_branch)
    payload_business_id = (
        str(payload.get("business_id") or "").strip()
        or str(BUSINESS_BY_BRANCH.get(payload_branch) or "")
        or _resolve_join_business_by_branch(payload_branch)
    )
    # 요청 레코드는 호출자(직원)의 새 테넌트가 아니라 대상 사업자의 고용주 테넌트에 귀속한다.
    scope_user = _join_request_scope(payload_business_id, email, user) if payload_business_id else user
    rows = _read_hr("employee_join_requests", scope_user)
    same_email_rows = [row for row in rows if str(row.get("email") or "").strip().lower() == email]
    existing = None
    if not payload_business_id:
        # payload 가 사업자를 특정하지 않으면 종전처럼 이메일만으로 매칭한다.
        existing = next(iter(same_email_rows), None)
    else:
        existing = next(
            (row for row in same_email_rows if str(row.get("business_id") or "").strip() == payload_business_id),
            None,
        )
        if existing is None:
            legacy_blank_rows = [row for row in same_email_rows if not str(row.get("business_id") or "").strip()]
            if len(legacy_blank_rows) == 1:
                # business_id 가 비어 있던 기존 1건에 채운다 — 새 행을 만들면 유령 요청이 남는다.
                existing = legacy_blank_rows[0]
            elif len(legacy_blank_rows) > 1:
                raise HTTPException(
                    status_code=400,
                    detail="같은 이메일의 사업자 미지정 가입요청이 2건 이상이라 자동으로 연결할 수 없습니다 — 수동 정리가 필요합니다",
                )
    now = _now()
    record = dict(existing) if existing else {"id": str(uuid4()), "requested_at": now}
    real_name = str(payload.get("name") or record.get("name") or "").strip()
    if not real_name:
        raise HTTPException(status_code=400, detail=JOIN_NAME_REQUIRED_ERROR)
    if "@" in real_name or real_name.lower() == email.split("@")[0]:
        raise HTTPException(status_code=400, detail=JOIN_NAME_EMAIL_ERROR)
    branch = BRANCH_ALIASES.get(
        str(payload.get("branch") or record.get("branch") or "").strip(),
        str(payload.get("branch") or record.get("branch") or "").strip(),
    )
    business_id = str(
        payload.get("business_id") or record.get("business_id") or BUSINESS_BY_BRANCH.get(branch) or payload_business_id
    ).strip()
    if not business_id:
        raise HTTPException(status_code=400, detail="회사(사업자)와 근무 점포를 선택해 주십시오")
    branch = _normalize_office_workplace(business_id, branch)
    # 초대 수락은 사업자만 정한 매장 단위 초대를 허용한다. 그 밖의 가입요청은 근무지까지 목록에서 골라야 한다.
    _validate_join_business_branch(
        business_id, branch, require_branch=not (payload.get("invite_id") or record.get("invite_id"))
    )
    if business_id and business_id != payload_business_id:
        # 기존 요청에서 이어받은 사업자 — 읽은 테넌트와 다르면 다른 테넌트에 쓰지 않는다.
        if _tenant_id(_join_request_scope(business_id, email, user)) != _tenant_id(scope_user):
            raise HTTPException(status_code=403, detail="다른 테넌트의 데이터는 저장할 수 없습니다")
    legacy_birth = str(payload.get("birth_date") or "").strip()
    if legacy_birth and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", legacy_birth):
        raise HTTPException(400, "생년월일 입력 형식을 확인하십시오")
    self_signup = not _is_join_proxy_registration(user, email)
    if payload.get("require_resident_no") and self_signup and not existing and identity is None:
        raise HTTPException(400, JOIN_RESIDENT_NUMBER_REQUIRED_ERROR)
    if identity:
        number, birth = identity
        if birth > datetime.now(KST).date():
            raise HTTPException(400, "주민등록번호의 생년월일을 확인하십시오")
        # Same employer scope and write lock as the phone uniqueness check. Multiple businesses
        # can share the same employee account, and a mask alone does not identify a duplicate.
        mask = number[:8] + "******"
        for row in rows:
            if (str(row.get("email") or "").strip().lower() != email
                    and row.get("resident_no_masked") == mask
                    and row.get("resident_no_enc")
                    and resident_number.decrypt(row["resident_no_enc"]) == number):
                raise HTTPException(409, "이미 다른 직원 계정에 등록된 주민등록번호입니다")
        record.update(resident_number.encrypt(number), birth_date=birth.isoformat())
    record.update(
        {
            "name": real_name,
            "email": email,
            "email_masked": _mask_email(email),
            "phone": str(payload.get("phone") or record.get("phone") or "").strip(),
            "phone_masked": _mask_phone(str(payload.get("phone") or record.get("phone") or "")),
            "address": str(payload.get("address") or record.get("address") or "").strip(),
            "birth_date": (record["birth_date"] if record.get("resident_no_enc") else
                           legacy_birth or str(record.get("birth_date") or "").strip()),
            "nationality": str(payload.get("nationality") or record.get("nationality") or "대한민국").strip(),
            "business_id": business_id,
            "branch": branch,
            "memo": str(payload.get("memo") or record.get("memo") or ""),
            "invite_id": payload.get("invite_id") or record.get("invite_id") or "",
            "status": record.get("status") if existing else "pending",
            "updated_at": now,
        }
    )
    # 신원 고정: 본인 로그인 이메일로 낸 요청만 요청자 계정(JWT user_id)을 남긴다.
    # 승인 시 고용주 테넌트 멤버십은 이 값으로만 연결된다 — 본문 email 만으로는
    # 남의 계정을 연결하거나(승인) 회수하지(반려) 못한다.
    requester_email = _email(user)
    requester_user_id = str(user.get("user_id") or user.get("id") or "").strip()
    if requester_email and requester_email == email and requester_user_id:
        record["requester_user_id"] = requester_user_id
        record["requester_email"] = requester_email
        record["requested_by"] = requester_email
    elif not existing:
        record["registered_by"] = requester_email
    _enforce_join_phone_rules(
        record, payload, existing, rows,
        self_signup=self_signup,
    )
    record = _owned_hr_record(record, scope_user)
    return record, scope_user, existing


@asynccontextmanager
async def _employee_write_lock(email: str, *extra_keys: str):
    """One identity lock for signup, archiving and settlement across API slots.

    extra_keys 는 이메일과 함께 잡는 추가 잠금이다(예: 가입 휴대폰 중복 검사용 테넌트 키). 교착을 피하려고
    모든 키를 정렬해 같은 순서로 잡는다.
    """
    if not _db_available():
        _ensure_dirs()
        lock = open(DATA_DIR / ".employee-write.lock", "a+")
        await asyncio.to_thread(fcntl.flock, lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()
        return
    import asyncpg
    keys = sorted({"obys-employee-write:" + email, *extra_keys})
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('lock_timeout', '10s', true)")
            for key in keys:
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", key)
            yield
    finally:
        await conn.close()


def _serialized_employee_write(email: str, operation, *extra_keys: str):
    async def locked():
        async with _employee_write_lock(email, *extra_keys):
            return await asyncio.to_thread(operation)
    return asyncio.run(locked())


def _join_signup_lock_key(payload: dict[str, Any], email: str, user: dict[str, Any]) -> str:
    """가입 휴대폰 중복 검사(_enforce_join_phone_rules)가 읽는 행 집합 = 대상 사업자 고용주 테넌트의 가입요청 전체.

    그래서 이메일이 아니라 그 테넌트를 잠근다. 서로 다른 이메일의 동시 가입이 같은 목록을 읽고 둘 다 저장하는 것을 막는다.
    """
    branch = str(payload.get("branch") or "").strip()
    branch = BRANCH_ALIASES.get(branch, branch)
    business_id = (
        str(payload.get("business_id") or "").strip()
        or str(BUSINESS_BY_BRANCH.get(branch) or "")
        or _resolve_join_business_by_branch(branch)
    )
    scope_user = _join_request_scope(business_id, email, user) if business_id else user
    return "obys-join-signup:" + _tenant_id(scope_user)


def upsert_join_request(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    email = str(payload.get("email") or _email(user)).strip().lower()
    # The account identity is fixed before the read/insert pair. Both API slots
    # share this DB lock, so simultaneous signup cannot insert a second row.
    def write():
        record, scope_user, existing = _prepare_join_request(payload, user)
        if existing and existing.get("status") == "archived":
            raise HTTPException(status_code=409, detail="보관 처리된 소속입니다. 관리자에게 복구를 요청하십시오")
        _write_hr_record("employee_join_requests", record, scope_user)
        return record
    return _serialized_employee_write(email, write, _join_signup_lock_key(payload, email, user))


def review_join_request(
    request_id: str,
    action: str,
    memo: str,
    user: dict[str, Any],
    *,
    auto: bool = False,
    duplicate_resolution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _require_review_tenant(request_id, user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="가입요청 승인 권한이 없습니다")
    record = _require_hr_record(_find(_read_hr("employee_join_requests", user), request_id), user, detail="가입요청을 찾을 수 없습니다")
    if action not in {"approved", "rejected"}:
        raise HTTPException(status_code=400, detail="action은 approved 또는 rejected여야 합니다")
    _reject_if_transfer_in_progress(record)
    record["status"] = action
    record["review_memo"] = memo
    record["reviewed_by"] = _email(user)
    record["reviewed_at"] = _now()
    record["updated_at"] = record["reviewed_at"]
    if duplicate_resolution:
        record["duplicate_resolution"] = duplicate_resolution
        if duplicate_resolution.get("choice") == "link_existing":
            record["linked_to_request_id"] = str(duplicate_resolution.get("linked_request_id") or "")
    if auto:
        record["auto_approved"] = True
        record["auto_approved_at"] = record["reviewed_at"]
        # 승인 저장 ~ 멤버십 연결 사이에 프로세스가 죽으면 이 표시가 남는다 — 목록에서 '연결 확인 필요' 로 보인다.
        record["auto_approve_link_pending"] = True
        record.pop("auto_approve_error", None)
    else:
        # 관리자가 직접 처리하면 자동승인 표시를 걷는다 — 반려된 자동승인 건이 계속 '자동승인됨' 으로 보이지 않게.
        record.pop("auto_approved", None)
        record.pop("auto_approved_at", None)
        record.pop("auto_approve_link_pending", None)
        record.pop("auto_approve_error", None)
    _write_hr_record("employee_join_requests", record, user)
    return record


# ---------------------------------------------------------------------------
# 직원 승인 ↔ 고용주 테넌트 멤버십 (AADS-OBYS-EMPLOYEE-TENANT-MEMBERSHIP-20260930)
#
# 2026-09-30 진아서버 실측: 승인 직원 7명 중 고용주 테넌트(tenant_memberships)
# 소속은 0명이었다. 직원은 가입 때 자동 생성된 개인 워크스페이스로만 로그인해
# _read_hr 가 계약서를 못 찾았고, 그 워크스페이스에서는 owner 라 _is_admin 이
# 참이 되어 서명이 막혔다. 승인이 멤버십(role=member)을 만들고, 반려·퇴사가
# 그 승인이 만든 멤버십만 회수(status=removed)한다. 멤버십은 AADS 인증 DB,
# 가입요청·감사는 오비서 DB 라 한 트랜잭션이 아니다 — 승인 자체는 멤버십
# 실패와 무관하게 성공으로 남기고 결과를 응답과 감사에 담는다.
#
# 신원: 본인 로그인으로 제출한 요청은 upsert_join_request 가 남긴
# requester_user_id 로 연결한다(이메일이 바뀌었으면 identity_mismatch).
# 그 고정이 없는 요청 — 관리자 대리 등록·초대 흐름·예전 요청 — 은 요청
# 이메일로 saas_users 를 찾는다. 직원은 개인 워크스페이스 JWT 로 고용주
# 테넌트에 요청을 낼 수 없어(obys_tenant 게이트) 실제 요청 대부분이 이쪽이고,
# 이메일은 승인하는 owner/admin 이 보증한다. requester_* 가 남았는데 요청
# 이메일과 어긋나면(남의 이메일로 낸 흔적) 이메일로 찾지 않고 pending_identity.
# ---------------------------------------------------------------------------
MEMBERSHIP_AUDIT_LOG = "tenant_membership_audit"
MEMBERSHIP_AUDIT_LEDGER = "tenant_memberships"
_MEMBERSHIP_AUDIT_CLASSIFICATION = {
    "linked": "membership_linked",
    "unchanged": "membership_unchanged",
    "pending_account": "membership_pending",
    "pending_identity": "membership_pending",
    "identity_mismatch": "membership_skipped",
    "removed": "membership_removed",
    "kept_elevated": "membership_skipped",
    "not_member": "membership_skipped",
    "skipped": "membership_skipped",
    "error": "membership_failed",
}


def _join_request_account_id(record: dict[str, Any]) -> str:
    """본인이 제출한 가입요청이면 그 계정 id. 아니면 빈 문자열."""
    requester_id = str(record.get("requester_user_id") or "").strip()
    requester_email = str(record.get("requester_email") or "").strip().lower()
    email = str(record.get("email") or "").strip().lower()
    return requester_id if requester_id and requester_email and requester_email == email else ""


def _join_request_allows_email_lookup(record: dict[str, Any]) -> bool:
    """본인 제출 고정이 없는 요청(관리자 대리 등록·초대 흐름·예전 요청)은 승인자가 이메일을 보증한다.

    requester_* 가 남아 있는데 요청 이메일과 어긋나면 누군가 남의 이메일로 낸 흔적이다 —
    그때는 이메일로 계정을 찾지 않는다.
    """
    if _join_request_account_id(record):
        return False
    return not str(record.get("requester_user_id") or "").strip() and not str(record.get("requester_email") or "").strip()


def _membership_audit_row(
    link: dict[str, Any],
    *,
    action: str,
    source: str,
    record: dict[str, Any],
    actor_user_id: str,
    actor_email: str,
) -> dict[str, Any]:
    status = str(link.get("status") or "error")
    return {
        "id": str(uuid4()),
        "ledger_table": MEMBERSHIP_AUDIT_LEDGER,
        "classification": _MEMBERSHIP_AUDIT_CLASSIFICATION.get(status, "membership_failed"),
        "reason": f"{action}:{status}" + (f":{link['reason']}" if link.get("reason") else ""),
        "source": source,
        "business_id": str(record.get("business_id") or ""),
        "tenant_id": str(link.get("tenant_id") or record.get("tenant_id") or ""),
        "action": action,
        "actor_user_id": actor_user_id,
        "actor_email": actor_email,
        "employee_email": str(link.get("employee_email") or record.get("email") or "").strip().lower(),
        "employee_user_id": str(link.get("user_id") or ""),
        "join_request_id": str(record.get("id") or ""),
        "before_state": link.get("before"),
        "after_state": link.get("after"),
        "classified_at": _now(),
    }


async def _db_insert_membership_audit(row: dict[str, Any]) -> bool:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        await conn.execute(
            """
            INSERT INTO yeoljeong_hr_tenant_attribution_audit
                (ledger_table, row_id, classification, reason, source, business_id, tenant_id,
                 action, actor_user_id, actor_email, employee_email, employee_user_id, join_request_id,
                 before_state, after_state, classified_at)
            VALUES ($1, $2, $3, $4, $5, NULLIF($6, ''), NULLIF($7, '')::uuid,
                    $8, NULLIF($9, ''), NULLIF($10, ''), $11, NULLIF($12, ''), NULLIF($13, ''),
                    $14::jsonb, $15::jsonb, $16::timestamptz)
            """,
            row["ledger_table"],
            row["id"],
            row["classification"],
            row["reason"],
            row["source"],
            row["business_id"],
            row["tenant_id"],
            row["action"],
            row["actor_user_id"],
            row["actor_email"],
            row["employee_email"],
            row["employee_user_id"],
            row["join_request_id"],
            json.dumps(row["before_state"], ensure_ascii=False, default=str) if row["before_state"] is not None else None,
            json.dumps(row["after_state"], ensure_ascii=False, default=str) if row["after_state"] is not None else None,
            _pg_ts(row["classified_at"]),
        )
        return True
    finally:
        await conn.close()


def _append_membership_audit_file(row: dict[str, Any]) -> None:
    """파일 원장 추가. 읽고-다시-쓰기 사이를 flock 으로 묶어 동시 승인에서 행이 사라지지 않게 한다."""
    safe_row = json.loads(json.dumps(row, ensure_ascii=False, default=str))
    lock_path = _path(MEMBERSHIP_AUDIT_LOG).with_suffix(".lock")
    with open(lock_path, "a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            _write_file_rows(MEMBERSHIP_AUDIT_LOG, [safe_row] + _read_file_rows(MEMBERSHIP_AUDIT_LOG))
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _record_membership_audit_sync(row: dict[str, Any]) -> bool:
    """스레드에서 부른다. DB 가 있으면 감사 테이블, 없으면 파일 원장."""
    if _db_available():
        # _run_db 는 워커 스레드(이벤트 루프 없음)에서 asyncio.run 으로 돌리고 실패는 None 이다.
        if _run_db(_db_insert_membership_audit(row)):
            return True
        # 20260930 감사 마이그레이션은 자동 적용 HOLD 다. 코드가 먼저 나가 컬럼·CHECK 가
        # 없으면 INSERT 가 실패한다 — 그 사이 이벤트를 잃지 않도록 파일 원장에 남긴다.
        logger.error("membership audit DB insert failed, falling back to file: request=%s", row.get("join_request_id"))
        try:
            _append_membership_audit_file({**row, "db_insert_failed": True})
        except Exception as exc:  # noqa: BLE001
            logger.error("membership audit not recorded: request=%s err=%s", row.get("join_request_id"), exc)
            return False
        return True
    _append_membership_audit_file(row)
    return True


async def record_membership_audit(row: dict[str, Any]) -> bool:
    """감사 1행. 파일·DB I/O 는 이벤트 루프 밖(스레드)에서 한다 — 감사 실패가 승인을 되돌리지 않는다."""
    try:
        return await asyncio.to_thread(_record_membership_audit_sync, row)
    except Exception as exc:  # noqa: BLE001
        logger.error("membership audit not recorded: request=%s err=%s", row.get("join_request_id"), exc)
        return False


def _save_membership_link(request_id: str, link: dict[str, Any], user: dict[str, Any]) -> dict[str, Any] | None:
    """가입요청에 '이 승인이 만든 멤버십' 표시를 남긴다 — 반려가 회수할 수 있는 유일한 근거."""
    record = _find(_read_hr("employee_join_requests", user), request_id)
    if not record:
        return None
    status = link.get("status")
    marker = dict(record.get("membership_link") or {})
    if status == "linked" and link.get("owned_by_request"):
        marker = {
            "tenant_id": str(link.get("tenant_id") or ""),
            "user_id": str(link.get("user_id") or ""),
            "membership_id": str((link.get("after") or {}).get("membership_id") or ""),
            "linked_by": str(user.get("user_id") or user.get("id") or ""),
            "linked_at": _now(),
        }
    elif status == "removed":
        marker["revoked_at"] = _now()
    else:
        return record
    record["membership_link"] = marker
    _write_hr_record("employee_join_requests", record, user)
    return record


def _membership_revoke_target(record: dict[str, Any], previous_status: str, tenant_id: str) -> tuple[dict[str, Any], str]:
    """반려가 회수해도 되는 멤버십인가 — (표시, 거절 사유). 사유가 비어야 회수한다."""
    if str(previous_status or "").strip().lower() != "approved":
        return {}, "request_was_not_approved"
    marker = record.get("membership_link") or {}
    if not isinstance(marker, dict) or not marker.get("membership_id") or not marker.get("user_id"):
        return {}, "membership_not_linked_by_request"
    if marker.get("revoked_at"):
        return {}, "membership_already_revoked"
    if str(marker.get("tenant_id") or "") != tenant_id:
        return {}, "membership_linked_in_other_tenant"
    account_id = _join_request_account_id(record)
    if account_id and account_id != str(marker.get("user_id")):
        return {}, "membership_user_differs_from_requester"
    return marker, ""


async def sync_employee_tenant_membership(
    record: dict[str, Any],
    action: str,
    user: dict[str, Any],
    *,
    previous_status: str = "",
    source: str = "review_join_request",
    conn: Any = None,
) -> dict[str, Any]:
    """승인이면 고용주 테넌트 member 연결, 반려·퇴사면 이 요청이 만든 멤버십만 회수.

    실패해도 예외를 올리지 않는다(결과·감사에 error 로 남긴다).  ``conn`` 은
    employee_membership_lock 이 내준 연결 — 멤버십 변경을 그 락 트랜잭션 안에서 한다.
    """
    from app import auth as auth_module

    tenant_id = _tenant_id(user)
    employee_email = str(record.get("email") or record.get("employee_email") or "").strip().lower()
    actor_user_id = str(user.get("user_id") or user.get("id") or "")
    base = {"tenant_id": tenant_id, "employee_email": employee_email, "user_id": None, "before": None, "after": None}
    try:
        if action == "approved":
            allow_email_lookup = _join_request_allows_email_lookup(record)
            if allow_email_lookup:
                # 이메일 조회의 전제(요청 테넌트 == 가입요청 테넌트·사업자)를 여기서도 다시 확인한다.
                await asyncio.to_thread(_require_employee_membership_context, record, user)
            link = await auth_module.link_employee_tenant_membership(
                tenant_id=tenant_id,
                employee_user_id=_join_request_account_id(record) or None,
                employee_email=employee_email,
                invited_by=actor_user_id or None,
                allow_email_lookup=allow_email_lookup,
                context_tenant_id=tenant_id,
                conn=conn,
            )
        else:
            marker, reason = _membership_revoke_target(record, previous_status, tenant_id)
            if reason:
                link = {**base, "status": "skipped", "reason": reason}
            else:
                link = await auth_module.revoke_employee_tenant_membership(
                    tenant_id=tenant_id,
                    user_id=str(marker["user_id"]),
                    membership_id=str(marker["membership_id"]),
                    employee_email=employee_email,
                    conn=conn,
                )
                link.setdefault("employee_email", employee_email)
    except Exception as exc:  # noqa: BLE001
        logger.error("employee membership sync failed: request=%s action=%s err=%s", record.get("id"), action, exc)
        reason = "tenant_context_mismatch" if isinstance(exc, (auth_module.EmployeeTenantContextError, HTTPException)) else type(exc).__name__
        link = {**base, "status": "error", "reason": reason}
    audit = _membership_audit_row(
        link,
        action=action,
        source=source,
        record=record,
        actor_user_id=actor_user_id,
        actor_email=_email(user),
    )
    recorded = await record_membership_audit(audit)
    try:
        saved = await asyncio.to_thread(_save_membership_link, str(record.get("id") or ""), link, user)
    except Exception as exc:  # noqa: BLE001
        logger.error("membership link marker not saved: request=%s err=%s", record.get("id"), exc)
        saved = None
    if saved:
        record.update(saved)
    return {
        "status": link.get("status"),
        "reason": link.get("reason") or "",
        "tenant_id": tenant_id,
        "user_id": link.get("user_id"),
        "role": (link.get("after") or {}).get("role"),
        "membership_status": (link.get("after") or link.get("before") or {}).get("status"),
        "default_tenant": link.get("default_tenant"),
        "audit_recorded": recorded,
    }


def _require_employee_membership_context(record: dict[str, Any], user: dict[str, Any]) -> str:
    """이메일로 직원 계정을 찾기 전의 전제를 코드로 강제한다 — 부재·불일치는 예외.

    ① 요청에 검증된 테넌트 컨텍스트(JWT tenant + 활성 멤버십)가 있어야 하고(_tenant_id),
    ② 가입요청 레코드가 그 테넌트 것이어야 하며(_require_hr_record),
    ③ 가입요청의 사업자가 그 테넌트에 귀속돼 있어야 한다(_require_business_for_tenant).
    예전엔 "레거시 테넌트 JWT 컨텍스트가 이미 잡혀 있다" 를 주석으로만 전제했다.
    """
    tenant_id = _tenant_id(user)
    _require_hr_record(record, user, detail="가입요청을 찾을 수 없습니다")
    _require_business_for_tenant(record.get("business_id"), user)
    return tenant_id


def _precheck_join_review(request_id: str, action: str, user: dict[str, Any]) -> str:
    """검토 전에 락 키(직원 이메일)를 정하고, 승인이면 이메일 조회 전제를 먼저 확인한다.

    승인 저장 뒤에 컨텍스트 오류가 나면 '승인됐는데 멤버십 없음' 이 남는다 — 그래서
    저장 전에 막는다(403/404, 아무것도 저장되지 않음).
    """
    _require_review_tenant(request_id, user)
    record = _find(_read_hr("employee_join_requests", user), request_id)
    if record and action == "approved" and _join_request_allows_email_lookup(record):
        _require_employee_membership_context(record, user)
    return str((record or {}).get("email") or (record or {}).get("employee_email") or "").strip().lower()


JOIN_DUPLICATE_RESOLUTIONS = {"link_existing": "기존 계정에 연결", "separate": "별도 승인"}
JOIN_DUPLICATE_AUDIT_ACTION = "join_request.duplicate_resolved"
JOIN_DUPLICATE_AUDIT_TYPE = "employee_join_request"


def _duplicate_phone_accounts(record: dict[str, Any], user: dict[str, Any]) -> list[dict[str, Any]]:
    """같은 사업장에서 같은 정규화 휴대폰을 쓰는 다른 이메일의 approved/pending 가입요청."""
    phone_key = _join_phone_key(record)
    business_id = str(record.get("business_id") or "").strip() or _record_business_id(record)
    if not phone_key or not business_id:
        return []
    matches = _join_duplicate_matches(
        _read_hr("employee_join_requests", user),
        email=str(record.get("email") or "").strip().lower(),
        business_id=business_id,
        name="",
        phone_key=phone_key,
    )
    return matches["phone"]


def _resolve_join_duplicate_review(
    request_id: str, action: str, memo: str, duplicate_resolution: str, user: dict[str, Any]
) -> tuple[str, str, dict[str, Any] | None]:
    """승인 전에 같은 휴대폰의 다른 계정이 있는지 보고 관리자의 선택을 요구한다.

    반환 (action, memo, 기록할 선택). link_existing 은 이 요청을 반려로 닫고 기존 계정을 가리킨다.
    관리자가 아니거나 요청이 없으면 아무것도 하지 않는다(뒤 단계가 403/404 를 낸다).
    """
    if action != "approved" or not _is_admin(user):
        return action, memo, None
    record = _find(_read_hr("employee_join_requests", user), request_id)
    if not record:
        return action, memo, None
    others = _duplicate_phone_accounts(record, user)
    if not others:
        return action, memo, None
    choice = str(duplicate_resolution or "").strip().lower()
    masked = _masked_emails(others)
    if choice not in JOIN_DUPLICATE_RESOLUTIONS:
        raise HTTPException(
            status_code=409,
            detail=(
                f"같은 휴대폰으로 이미 가입된 계정({masked})이 있습니다. "
                "'기존 계정에 연결'(link_existing) 또는 '별도 승인'(separate) 중 하나를 선택해 주십시오"
            ),
        )
    linked = next((row for row in others if str(row.get("status") or "").strip().lower() == "approved"), None)
    if choice == "link_existing":
        if str(record.get("status") or "").strip().lower() != "pending":
            raise HTTPException(status_code=409, detail="대기 중인 가입요청만 기존 계정에 연결할 수 있습니다")
        if not linked:
            raise HTTPException(status_code=409, detail="연결할 승인된 기존 계정이 없습니다. '별도 승인'을 선택해 주십시오")
    info = {
        "choice": choice,
        "choice_label": JOIN_DUPLICATE_RESOLUTIONS[choice],
        "other_request_ids": [str(row.get("id") or "") for row in others],
        "other_emails_masked": masked,
        "linked_request_id": str((linked or {}).get("id") or "") if choice == "link_existing" else "",
        "resolved_by": _email(user),
        "resolved_at": _now(),
    }
    if choice == "link_existing":
        memo = f"기존 계정에 연결({_mask_email(str(linked.get('email') or ''))})" + (f" · {memo}" if memo else "")
        return "rejected", memo, info
    return action, memo, info


def _audit_join_duplicate_resolution(record: dict[str, Any], info: dict[str, Any], user: dict[str, Any]) -> bool:
    return _append_employment_audit(
        tenant_id=str(record.get("tenant_id") or ""),
        business_id=str(record.get("business_id") or ""),
        actor=_email(user),
        action=JOIN_DUPLICATE_AUDIT_ACTION,
        resource_type=JOIN_DUPLICATE_AUDIT_TYPE,
        resource_id=str(record.get("id") or ""),
        details={
            "choice": info["choice"],
            "result_status": str(record.get("status") or ""),
            "other_request_ids": info["other_request_ids"],
            "other_emails_masked": info["other_emails_masked"],
        },
        log_name="join_request_audit_logs",
    )


def _review_join_request_with_previous(
    request_id: str,
    action: str,
    memo: str,
    user: dict[str, Any],
    auto: bool = False,
    duplicate_resolution: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    previous = _find(_read_hr("employee_join_requests", user), request_id) or {}
    previous_status = str(previous.get("status") or "")
    if auto and previous_status.strip().lower() != "pending":
        # 락 안에서 다시 본다 — 그 사이 관리자가 반려·승인했으면 자동승인이 덮어쓰지 않는다.
        raise HTTPException(status_code=409, detail="대기 중인 가입요청만 자동승인할 수 있습니다")
    return review_join_request(request_id, action, memo, user, auto=auto, duplicate_resolution=duplicate_resolution), previous_status


async def review_join_request_with_membership(
    request_id: str,
    action: str,
    memo: str,
    user: dict[str, Any],
    *,
    auto: bool = False,
    duplicate_resolution: str = "",
) -> dict[str, Any]:
    """가입요청 승인·반려 + 고용주 테넌트 멤버십 연결·회수.

    승인 판정(review_join_request)은 그대로 두고, 저장이 끝난 뒤에만 멤버십을
    바꾼다 — 권한·검증 실패로 승인이 안 됐는데 멤버십만 생기는 일이 없다.
    반려는 직전 상태가 approved 이고 그 승인이 남긴 membership_link 가 있을 때만 회수한다.

    직전 상태 읽기 → 저장 → 멤버십 연결·회수는 (고용주 테넌트, 직원 이메일) 단위
    pg_advisory_xact_lock 으로 한 줄로 세운다.  예) 승인 A 와 반려 B 가 동시에 돌면 B 가
    직전 상태를 pending 으로 읽어 회수를 건너뛰고, 그 사이 A 가 멤버십을 만들어
    '반려됐는데 멤버' 가 남는다.  락은 blue/green 두 컨테이너가 같이 보는 AADS 인증 DB 에
    건다(파일 flock 은 컨테이너마다 파일시스템이 달라 서로를 못 본다).
    인증 DB 에 닿지 못하면 락 없이 진행한다 — 그때 멤버십 변경도 같은 DB 라 실패하고
    error 로 감사에 남으며, 승인 자체는 되돌리지 않는다.

    ``auto=True`` 는 자동승인 경로다(호출자는 시스템 actor). 같은 본체를 쓰되 ① 직전 상태가
    pending 일 때만 ② 감사 source 가 auto_approve_join_request ③ 멤버십 연결이 실패하면
    승인을 되돌려 요청을 pending 으로 남기고 오류를 기록한다.
    """
    from app import auth as auth_module

    tenant_id = _tenant_id(user)
    employee_email = await asyncio.to_thread(_precheck_join_review, request_id, action, user)
    resolution: dict[str, Any] | None = None
    if not auto:
        action, memo, resolution = await asyncio.to_thread(
            _resolve_join_duplicate_review, request_id, action, memo, duplicate_resolution, user
        )
    try:
        async with AsyncExitStack() as stack:
            conn = None
            try:
                conn = await stack.enter_async_context(auth_module.employee_membership_lock(tenant_id, employee_email))
            except Exception as exc:  # noqa: BLE001
                logger.error("employee membership lock unavailable: request=%s err=%s", request_id, exc)
            record, previous_status = await asyncio.to_thread(
                _review_join_request_with_previous, request_id, action, memo, user, auto, resolution
            )
            try:
                membership = await sync_employee_tenant_membership(
                    record,
                    action,
                    user,
                    previous_status=previous_status,
                    source=AUTO_APPROVE_SOURCE if auto else "review_join_request",
                    conn=conn,
                )
            except Exception:
                if auto:
                    # 연결 단계가 예외로 끝나면 승인만 남지 않게 되돌리고 예외를 올린다(락 블록 롤백).
                    await asyncio.to_thread(
                        _revert_auto_approval, request_id, previous_status, {"status": "error", "reason": "sync_exception"}, user
                    )
                raise
            if auto and membership.get("status") not in AUTO_APPROVE_OK_LINK_STATUSES:
                record = await asyncio.to_thread(_revert_auto_approval, request_id, previous_status, membership, user)
                # 예외로 락 블록을 나가 인증 DB 트랜잭션을 롤백한다 — 멤버십 연결이 일부만 남았어도 함께 사라진다.
                raise _AutoApprovalNotLinked(record, membership)
            if auto:
                try:
                    record = await asyncio.to_thread(_clear_auto_link_pending, request_id, user) or record
                except Exception:  # noqa: BLE001
                    # 연결은 끝났다 — 표시를 못 걷었다고 락 블록을 예외로 나가 멤버십을 롤백하면 안 된다(표시가 남아 보인다).
                    logger.exception("auto approve: link-pending flag not cleared: request=%s", request_id)
    except _AutoApprovalNotLinked as failed:
        return {"request": failed.record, "membership": failed.membership, "auto_approved": False}
    if resolution:
        await asyncio.to_thread(_audit_join_duplicate_resolution, record, resolution, user)
    return {"request": record, "membership": membership, **({"auto_approved": True} if auto else {})}


class _AutoApprovalNotLinked(Exception):
    def __init__(self, record: dict[str, Any], membership: dict[str, Any]):
        super().__init__("auto approval reverted: membership not linked")
        self.record = record
        self.membership = membership


# ---------------------------------------------------------------------------
# 직원 가입요청 자동승인 (ACCT-OBYS-JOIN-AUTO-APPROVE-REASSIGN-20261009)
#
# 승인 본체는 review_join_request_with_membership 하나다 — 자동승인은 그것을 시스템 actor 로
# 부를 뿐이다(일반 PATCH 의 관리자 검사는 그대로).  본인 계정에 묶인 요청(requester_user_id)의
# 직원 역할 요청만 대상이다: 관리자 대리 등록·이메일만 있는 요청은 사람이 본다.
# 멤버십은 언제나 member 로만 연결된다(auth.link_employee_tenant_membership) — 관리자 권한은
# 자동으로 생기지 않는다.
# ---------------------------------------------------------------------------
AUTO_APPROVE_SOURCE = "auto_approve_join_request"
AUTO_APPROVE_ACTOR_ID = "system:auto-approve"
AUTO_APPROVE_ACTOR_EMAIL = "auto-approve@obys.system"
AUTO_APPROVE_OK_LINK_STATUSES = frozenset({"linked", "unchanged"})
EMPLOYEE_JOIN_POLICY_KEY = "employee_join_auto_approve"
# 기본값 true 는 CEO 지시(2026-10-09 "가입요청 승인은 자동승인으로 바꿔놔")다. 스위치를 끈 적 없는 테넌트도
# 본인 계정으로 낸 직원 역할 요청은 즉시 승인된다. 끄려면 PUT /employees/join-policy 로 false 를 저장한다.
EMPLOYEE_JOIN_AUTO_APPROVE_DEFAULT = True
EMPLOYEE_JOIN_POLICY_FILE_KEY = "employee_join_policy"


def _join_policy_scope(tenant_id: str) -> str:
    return f"employee_join:{tenant_id}"


async def _db_get_join_policy(tenant_id: str) -> dict[str, Any]:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        if not await conn.fetchval("SELECT to_regclass('public.yeoljeong_settings') IS NOT NULL"):
            return {}
        value = await conn.fetchval("SELECT data FROM yeoljeong_settings WHERE scope = $1", _join_policy_scope(tenant_id))
        return _jsonb_object(value) if value is not None else {}
    finally:
        await conn.close()


async def _db_set_join_policy(tenant_id: str, enabled: bool, updated_by: str) -> bool:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        await conn.execute(
            """
            INSERT INTO yeoljeong_settings (scope, data, updated_by)
            VALUES ($1, $2::jsonb, $3)
            ON CONFLICT (scope) DO UPDATE
               SET data = EXCLUDED.data, updated_by = EXCLUDED.updated_by, updated_at = NOW()
            """,
            _join_policy_scope(tenant_id),
            json.dumps({EMPLOYEE_JOIN_POLICY_KEY: bool(enabled)}),
            updated_by,
        )
        return True
    finally:
        await conn.close()


def _join_policy_enabled(data: Any) -> bool:
    if isinstance(data, dict) and EMPLOYEE_JOIN_POLICY_KEY in data:
        return bool(data[EMPLOYEE_JOIN_POLICY_KEY])
    return EMPLOYEE_JOIN_AUTO_APPROVE_DEFAULT


def _file_join_policy(tenant_id: str) -> Any:
    policy = _read_json_object("settings").get(EMPLOYEE_JOIN_POLICY_FILE_KEY)
    return policy.get(tenant_id) if isinstance(policy, dict) else None


def employee_join_auto_approve_enabled(tenant_id: str) -> bool:
    """테넌트의 자동승인 스위치(동기 — 워커 스레드·threadpool 전용).

    설정이 없으면 EMPLOYEE_JOIN_AUTO_APPROVE_DEFAULT(true). DB 모드에서 읽기에 실패하면 false(사람이 승인한다).
    이벤트 루프 안에서 부르면 _run_db 가 조용히 None 을 돌려 '끔' 으로 오판하므로 RuntimeError 로 막는다 —
    루프 안에서는 employee_join_auto_approve_enabled_async 를 쓴다.
    """
    if _db_available():
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("employee_join_auto_approve_enabled 는 동기 전용입니다 — 비동기 코드는 *_async 를 쓰십시오")
        data = _run_db(_db_get_join_policy(tenant_id))
        return _join_policy_enabled(data) if isinstance(data, dict) else False
    return _join_policy_enabled(_file_join_policy(tenant_id))


async def employee_join_auto_approve_enabled_async(tenant_id: str) -> bool:
    """이벤트 루프 안에서 쓰는 스위치 조회. DB 읽기 실패는 false(사람이 승인한다)."""
    if _db_available():
        try:
            data = await _db_get_join_policy(tenant_id)
        except Exception as exc:  # noqa: BLE001
            logger.error("join policy read failed: tenant=%s err=%s", tenant_id, type(exc).__name__)
            return False
        return _join_policy_enabled(data) if isinstance(data, dict) else False
    return _join_policy_enabled(await asyncio.to_thread(_file_join_policy, tenant_id))


def get_employee_join_policy(user: dict[str, Any]) -> dict[str, Any]:
    tenant_id = _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="가입 정책 조회 권한이 없습니다")
    return {EMPLOYEE_JOIN_POLICY_KEY: employee_join_auto_approve_enabled(tenant_id)}


def set_employee_join_policy(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    tenant_id = _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="가입 정책 변경 권한이 없습니다")
    if not isinstance(payload.get(EMPLOYEE_JOIN_POLICY_KEY), bool):
        raise HTTPException(status_code=400, detail=f"{EMPLOYEE_JOIN_POLICY_KEY} 는 true/false 여야 합니다")
    enabled = bool(payload[EMPLOYEE_JOIN_POLICY_KEY])
    if _db_available():
        if not _run_db(_db_set_join_policy(tenant_id, enabled, _email(user))):
            raise HTTPException(status_code=503, detail="가입 정책을 저장하지 못했습니다")
    else:
        data = _read_json_object("settings")
        policy = data.get(EMPLOYEE_JOIN_POLICY_FILE_KEY)
        policy = dict(policy) if isinstance(policy, dict) else {}
        policy[tenant_id] = {EMPLOYEE_JOIN_POLICY_KEY: enabled, "updated_by": _email(user), "updated_at": _now()}
        data[EMPLOYEE_JOIN_POLICY_FILE_KEY] = policy
        _write_json_object("settings", data)
    return {EMPLOYEE_JOIN_POLICY_KEY: enabled}


def _auto_approve_actor(tenant_id: str) -> dict[str, Any]:
    """자동승인 전용 시스템 actor — 가입요청이 귀속된 고용주 테넌트 컨텍스트로만 만든다."""
    return {
        "user_id": AUTO_APPROVE_ACTOR_ID,
        "email": AUTO_APPROVE_ACTOR_EMAIL,
        "is_admin": False,
        "tenant_id": tenant_id,
        "tenant_role": "system",
        "user_role": "system",
        "current_membership": {"tenant_id": tenant_id, "status": "active", "role": "system"},
    }


def _auto_approve_skip_reason(record: dict[str, Any]) -> str:
    """정책 스위치를 제외한 자동승인 대상 조건. 대상이 아니면 사유, 대상이면 빈 문자열."""
    if str(record.get("status") or "").strip().lower() != "pending":
        return "not_pending"
    if str(record.get("role") or "employee").strip().lower() != "employee":
        return "role_not_employee"
    if not _join_request_account_id(record):
        return "identity_not_bound"
    return ""


def _revert_auto_approval(
    request_id: str, previous_status: str, membership: dict[str, Any], user: dict[str, Any]
) -> dict[str, Any]:
    """멤버십 연결이 안 된 자동승인을 되돌린다 — 요청은 대기로 남고 오류가 기록된다."""
    record = _find(_read_hr("employee_join_requests", user), request_id)
    if not record:
        return {}
    for key in ("auto_approved", "auto_approved_at", "auto_approve_link_pending", "reviewed_by", "reviewed_at", "review_memo"):
        record.pop(key, None)
    now = _now()
    record["status"] = previous_status or "pending"
    record["auto_approve_error"] = {
        "at": now,
        "membership_status": str(membership.get("status") or ""),
        "reason": str(membership.get("reason") or membership.get("status") or "membership_not_linked"),
    }
    record["updated_at"] = now
    _write_hr_record("employee_join_requests", record, user)
    return record


def _clear_auto_link_pending(request_id: str, user: dict[str, Any]) -> dict[str, Any] | None:
    """멤버십 연결까지 끝났으면 '연결 대기' 표시를 걷는다. 멤버십 마커가 저장된 최신 레코드를 읽어 쓴다."""
    record = _find(_read_hr("employee_join_requests", user), request_id)
    if not record or "auto_approve_link_pending" not in record:
        return record
    record.pop("auto_approve_link_pending", None)
    _write_hr_record("employee_join_requests", record, user)
    return record


def _record_auto_approve_error(request_id: str, user: dict[str, Any], reason: str) -> dict[str, Any] | None:
    record = _find(_read_hr("employee_join_requests", user), request_id)
    if not record:
        return None
    now = _now()
    record["auto_approve_error"] = {"at": now, "membership_status": "", "reason": reason}
    record["updated_at"] = now
    _write_hr_record("employee_join_requests", record, user)
    return record


def _auto_approve_admin_emails(actor: dict[str, Any]) -> list[str]:
    """알림 수신자 — 가입요청이 귀속된 테넌트의 승인된 관리자 직원만. 행의 테넌트를 한 번 더 확인한다."""
    tenant_id = _tenant_id(actor)
    return sorted(
        {
            str(row.get("email") or "").strip().lower()
            for row in _read_hr("employee_join_requests", actor)
            if str(row.get("tenant_id") or "").strip() == tenant_id
            and str(row.get("status") or "").strip().lower() == "approved"
            and _employee_access_role(row.get("role")) == "admin"
            and str(row.get("email") or "").strip()
        }
    )


async def _notify_admins_auto_approved(record: dict[str, Any], actor: dict[str, Any]) -> int:
    """관리자에게 '자동승인됨' 인앱 알림. 실패는 기록만 한다 — 승인 결과와 무관하다."""
    sent = 0
    try:
        admin_emails = await asyncio.to_thread(_auto_approve_admin_emails, actor)
    except Exception as exc:  # noqa: BLE001
        logger.warning("auto approve notify: admin lookup failed: request=%s err=%s", record.get("id"), type(exc).__name__)
        return 0
    name = str(record.get("name") or "").strip() or "직원"
    where = str(record.get("branch") or "").strip()
    for admin_email in admin_emails:
        try:
            from app.services import yeoljeong_ops_service

            await yeoljeong_ops_service.create_notification(
                business_id=str(record.get("business_id") or ""),
                target_user=admin_email,
                notification_type="employee_join_auto_approved",
                title=f"{name}님 가입 자동승인",
                body=(
                    f"{name}님{f'({where})' if where else ''}의 가입요청이 자동승인되었습니다. "
                    "잘못 가입했다면 가입요청에서 반려하거나 직원 목록에서 사업자·지점을 변경해 주십시오."
                ),
                reference_type="employee_join_request",
                reference_id=str(record.get("id") or ""),
            )
            sent += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("auto approve notify failed: request=%s err=%s", record.get("id"), type(exc).__name__)
    return sent


_BACKGROUND_TASKS: set[asyncio.Task] = set()


async def _run_shielded(coro: Any) -> Any:
    """클라이언트 연결이 끊겨 요청이 취소돼도 다단계 쓰기는 끝까지 간다 — 중간에 끊겨 반쪽 상태가 남지 않게."""
    task = asyncio.ensure_future(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return await asyncio.shield(task)


async def auto_approve_join_request(record: dict[str, Any]) -> dict[str, Any]:
    """방금 저장된 가입요청을 자동승인한다. 어떤 실패도 가입 자체를 실패시키지 않는다.

    반환: {"approved": bool, "reason": str, "request": 최신 레코드, "notified": 알림 건수}
    """
    request_id = str(record.get("id") or "")
    tenant_id = str(record.get("tenant_id") or "").strip()
    outcome: dict[str, Any] = {"approved": False, "reason": "", "request": record, "notified": 0}
    actor: dict[str, Any] | None = None
    try:
        actor = _auto_approve_actor(tenant_id)
        reason = _auto_approve_skip_reason(record)
        if not reason and not await employee_join_auto_approve_enabled_async(tenant_id):
            reason = "auto_approve_disabled"
        if not reason:
            try:
                if await asyncio.to_thread(_duplicate_phone_accounts, record, actor):
                    reason = "duplicate_phone_suspect"
            except Exception:  # noqa: BLE001
                logger.exception("join request duplicate check failed: request=%s", request_id)
                reason = "duplicate_check_failed"
        if reason:
            return {**outcome, "reason": reason}
        result = await _run_shielded(review_join_request_with_membership(request_id, "approved", "자동승인", actor, auto=True))
    except HTTPException as exc:
        if exc.status_code == 409:
            return {**outcome, "reason": "not_pending"}
        logger.error("join request auto approve rejected: request=%s status=%s", request_id, exc.status_code)
        return await _auto_approve_failed(outcome, request_id, actor, f"http_{exc.status_code}")
    except Exception as exc:  # noqa: BLE001
        logger.exception("join request auto approve failed: request=%s", request_id)
        return await _auto_approve_failed(outcome, request_id, actor, type(exc).__name__)
    outcome["request"] = result.get("request") or record
    if not result.get("auto_approved"):
        outcome["reason"] = str((result.get("membership") or {}).get("reason") or (result.get("membership") or {}).get("status") or "membership_not_linked")
        return outcome
    outcome["approved"] = True
    outcome["notified"] = await _notify_admins_auto_approved(outcome["request"], actor)
    return outcome


async def _auto_approve_failed(
    outcome: dict[str, Any], request_id: str, actor: dict[str, Any] | None, reason: str
) -> dict[str, Any]:
    outcome["reason"] = reason
    if actor is not None:
        try:
            saved = await asyncio.to_thread(_record_auto_approve_error, request_id, actor, reason)
            if saved:
                outcome["request"] = saved
        except Exception:  # noqa: BLE001
            logger.exception("auto approve error not recorded: request=%s", request_id)
    return outcome


def _auto_approve_summary(outcome: dict[str, Any]) -> dict[str, Any]:
    return {"approved": bool(outcome.get("approved")), "reason": str(outcome.get("reason") or "")}


async def create_join_request_with_auto_approval(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    record = await asyncio.to_thread(upsert_join_request, payload, user)
    outcome = await auto_approve_join_request(record)
    return {
        "request": outcome["request"],
        "auto_approve": _auto_approve_summary(outcome),
        "warnings": join_request_warnings(outcome["request"]),
    }


async def accept_invite_with_auto_approval(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    result = await asyncio.to_thread(accept_invite, payload, user)
    requests: list[dict[str, Any]] = []
    summaries: list[dict[str, Any]] = []
    # 링크만 전달한 초대는 실제 신청자를 관리자가 확인한 뒤 승인한다.
    invite = await asyncio.to_thread(_find_invite, str(payload.get("token") or ""))
    email_bound = bool(str(invite.get("email") or "").strip())
    for created in result["requests"]:
        if email_bound:
            outcome = await auto_approve_join_request(created)
        else:
            outcome = {"approved": False, "reason": "invite_without_email", "request": created}
        requests.append(outcome["request"])
        summaries.append(_auto_approve_summary(outcome))
    warnings = [warning for item in requests for warning in join_request_warnings(item)]
    response = {**result, "request": requests[0], "requests": requests, "auto_approve": summaries, "warnings": warnings}
    try:
        company = str(invite.get("tenant_id") or requests[0].get("tenant_id") or "")
        if not company:
            raise ValueError("invite company missing")
        response.update(await _switch_invite_session(user, company))
    except Exception:
        logger.exception("invite accepted but session switch failed: invite=%s", invite.get("id"))
        response.update(session_switch="failed", message="초대 수락은 완료됐습니다. 회사 조직으로 연결하려면 다시 로그인해 주십시오.")
    return response


def update_approved_employee_role(request_id: str, role: str, memo: str, user: dict[str, Any]) -> dict[str, Any]:
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="직원 권한 변경 권한이 없습니다")
    access_role = _employee_access_role(role)
    if access_role != str(role or "").strip().lower():
        raise HTTPException(status_code=400, detail="지원하지 않는 직원 권한입니다")
    record = _require_hr_record(_find(_read_hr("employee_join_requests", user), request_id), user, detail="직원을 찾을 수 없습니다")
    if str(record.get("status") or "").strip().lower() != "approved":
        raise HTTPException(status_code=400, detail="승인 완료 직원만 권한을 변경할 수 있습니다")
    _reject_if_transfer_in_progress(record)
    now = _now()
    record["role"] = access_role
    record["access_role_label"] = EMPLOYEE_ACCESS_ROLES[access_role]["label"]
    record["access_memo"] = str(memo or "")
    record["access_updated_by"] = _email(user)
    record["access_updated_at"] = now
    record["updated_at"] = now
    _write_hr_record("employee_join_requests", record, user)
    return record


def _employee_lock_email(request_id: str, user: dict[str, Any]) -> str:
    record = _find(_read_hr("employee_join_requests", user), request_id)
    return str((record or {}).get("email") or "").strip().lower()


async def update_approved_employee_role_serialized(
    request_id: str, role: str, memo: str, user: dict[str, Any]
) -> dict[str, Any]:
    """역할 변경을 사업자·지점 변경·승인·반려와 같은 (테넌트, 이메일) 락으로 직렬화한다 — 서로의 변경을 덮어쓰지 않게."""
    tenant_id = ""
    email = ""
    try:
        tenant_id = _tenant_id(user)
        email = await asyncio.to_thread(_employee_lock_email, request_id, user)
    except HTTPException:
        pass  # 테넌트·대상을 못 정하면 락 없이 본 함수에 맡긴다 — 거기서 같은 오류가 올바른 상태코드로 나간다
    async with AsyncExitStack() as stack:
        if email:
            await _open_membership_locks(stack, [(tenant_id, email)], strict=False)
        return await asyncio.to_thread(update_approved_employee_role, request_id, role, memo, user)


# ---------------------------------------------------------------------------
# 승인된 직원의 사업자·지점 변경 (ACCT-OBYS-JOIN-AUTO-APPROVE-REASSIGN-20261009)
#
# 같은 고용주 테넌트 안이면 가입요청의 business_id/branch 만 바꾼다.  다른 고용주 테넌트로의
# 이동은 ① 새 테넌트에 approved 요청 + member 연결 ② 기존 요청 transferred ③ 기존 멤버십 회수
# 순서이고, 어느 단계에서 실패해도 앞 단계를 되돌린다.  이미 발송·서명된 계약서는 건드리지 않고,
# 서명 대기 계약서만 경고로 돌려준다.  감사 분류는 기존 CHECK 값(membership_*)을 그대로 쓴다.
# ---------------------------------------------------------------------------
ASSIGNMENT_AUDIT_SOURCE = "reassign_employee"
ASSIGNMENT_ADMIN_TENANT_ROLES = frozenset({"owner", "admin"})


def _is_platform_principal(user: dict[str, Any]) -> bool:
    user_role = str(user.get("user_role") or "").strip().lower()
    return bool(user.get("is_admin") or user.get("is_internal_admin")) or user_role in {"ceo", "admin", "system"}


def _employee_pending_contract_warnings(record: dict[str, Any], user: dict[str, Any]) -> list[dict[str, Any]]:
    email = str(record.get("email") or "").strip().lower()
    request_id = str(record.get("id") or "")
    warnings: list[dict[str, Any]] = []
    for row in _read_hr("contracts", user):
        if row.get("deleted_at") or str(row.get("status") or "") != "requested":
            continue
        same_person = str(row.get("employee_request_id") or "").strip() == request_id or (
            email and str(row.get("employee_email") or "").strip().lower() == email
        )
        if not same_person:
            continue
        meta = CONTRACT_TEMPLATE_META.get(str(row.get("contract_type") or ""), CONTRACT_TEMPLATE_META["default"])
        warnings.append(
            {
                "contract_id": str(row.get("id") or ""),
                "title": str(row.get("print_title") or meta["print_title"]),
                "branch": str(row.get("branch") or ""),
                "business_id": str(_contract_payload_value(row, "business_id", "businessId") or ""),
                "message": "서명 대기 중인 계약서가 이전 사업자·지점 기준으로 남아 있습니다. 필요하면 다시 발송해 주십시오.",
            }
        )
    return warnings


def _assignment_fingerprint(record: dict[str, Any]) -> tuple[str, ...]:
    return tuple(str(record.get(key) or "") for key in ("status", "role", "business_id", "branch", "updated_at"))


def _reject_if_transfer_in_progress(record: dict[str, Any]) -> None:
    if record.get("transfer_intent"):
        raise HTTPException(
            status_code=409,
            detail="다른 사업자로의 이동이 끝나지 않은 직원입니다. 사업자·지점 변경을 같은 대상으로 다시 실행해 이동을 마무리해 주십시오",
        )


def _plan_employee_assignment(request_id: str, payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """검증·권한 확인용 계획. 락 밖에서 만든 스냅샷이므로 쓰기 직전에 _load_fresh_for_assignment 로 다시 읽는다."""
    tenant_id = _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="직원 사업자·지점 변경 권한이 없습니다")
    record = _require_hr_record(
        _find(_read_hr("employee_join_requests", user), request_id), user, detail="직원을 찾을 수 없습니다"
    )
    if str(record.get("status") or "").strip().lower() != "approved":
        raise HTTPException(status_code=400, detail="승인 완료 직원만 사업자·지점을 변경할 수 있습니다")
    current_business = _record_business_id(record) or str(record.get("business_id") or "").strip()
    current_branch = BRANCH_ALIASES.get(str(record.get("branch") or "").strip(), str(record.get("branch") or "").strip())
    target_business = str(payload.get("business_id") or "").strip() or current_business
    business_changed = target_business != current_business
    raw_branch = payload.get("branch")
    target_branch = (
        BRANCH_ALIASES.get(str(raw_branch).strip(), str(raw_branch).strip()) if raw_branch is not None else ("" if business_changed else current_branch)
    )
    if not target_business:
        raise HTTPException(status_code=400, detail="사업자를 선택해 주십시오")
    target_branch = _normalize_office_workplace(target_business, target_branch)
    if target_business == current_business and target_branch == current_branch:
        raise HTTPException(status_code=400, detail="변경할 사업자 또는 지점을 선택해 주십시오")
    _validate_join_business_branch(target_business, target_branch)
    info = _business_invite_info(target_business) or {}
    if not target_branch and info.get("branches") and _business_workplaces(target_business)["mode"] == "branches":
        raise HTTPException(status_code=400, detail="이동할 지점을 선택해 주십시오")
    target_tenant = tenant_id
    if _db_available():
        mapped = _run_db(_db_business_tenant_id(target_business))
        if not mapped:
            raise HTTPException(status_code=400, detail="등록되지 않은 사업자입니다")
        target_tenant = str(mapped).strip()
    return {
        "request_id": str(record.get("id") or request_id),
        "email": str(record.get("email") or "").strip().lower(),
        "tenant_id": tenant_id,
        "fingerprint": _assignment_fingerprint(record),
        "current": {"business_id": current_business, "branch": current_branch},
        "target": {"business_id": target_business, "branch": target_branch, "business_name": str(info.get("name") or "")},
        "target_tenant": target_tenant,
        "same_tenant": target_tenant == tenant_id,
        "memo": str(payload.get("memo") or ""),
        "pending_contracts": _employee_pending_contract_warnings(record, user),
    }


def _load_fresh_for_assignment(plan: dict[str, Any], user: dict[str, Any], *, resume_transfer: bool) -> dict[str, Any]:
    """락을 잡은 뒤 가입요청을 다시 읽는다 — 계획 이후 다른 관리자가 바꿨으면 덮어쓰지 않고 409.

    resume_transfer=True 는 끝나지 않은 같은 대상으로의 이동을 이어서 마무리하는 호출이다.
    """
    record = _require_hr_record(
        _find(_read_hr("employee_join_requests", user), plan["request_id"]), user, detail="직원을 찾을 수 없습니다"
    )
    intent = record.get("transfer_intent")
    if intent:
        same_target = (
            resume_transfer
            and isinstance(intent, dict)
            and str(intent.get("business_id") or "") == plan["target"]["business_id"]
            and str(intent.get("branch") or "") == plan["target"]["branch"]
        )
        if not same_target:
            _reject_if_transfer_in_progress(record)
    if _assignment_fingerprint(record) != plan["fingerprint"]:
        raise HTTPException(
            status_code=409,
            detail="다른 관리자가 먼저 이 직원을 변경했습니다. 목록을 새로고침한 뒤 다시 시도해 주십시오",
        )
    return record


def _assignment_audit_link(
    tenant_id: str, record: dict[str, Any], before: dict[str, Any], after: dict[str, Any], status: str = "unchanged"
) -> dict[str, Any]:
    return {
        "status": status,
        "tenant_id": tenant_id,
        "employee_email": str(record.get("email") or "").strip().lower(),
        "user_id": str((record.get("membership_link") or {}).get("user_id") or "") or None,
        "before": before,
        "after": after,
    }


def _apply_same_tenant_assignment(plan: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    record = dict(_load_fresh_for_assignment(plan, user, resume_transfer=False))
    now = _now()
    history = list(record.get("assignment_history") or [])
    history.append(
        {"at": now, "by": _email(user), "before": plan["current"], "after": {k: plan["target"][k] for k in ("business_id", "branch")}, "memo": plan["memo"]}
    )
    record.update(
        {
            "business_id": plan["target"]["business_id"],
            "branch": plan["target"]["branch"],
            "assignment_history": history[-20:],
            "assignment_updated_by": _email(user),
            "assignment_updated_at": now,
            "updated_at": now,
        }
    )
    record = _owned_hr_record(record, user)
    _write_hr_record("employee_join_requests", record, user)
    return record


def _employee_assignment_response(
    plan: dict[str, Any], employee: dict[str, Any], *, moved_tenant: bool, membership: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "employee": employee,
        "moved_tenant": moved_tenant,
        "previous": plan["current"],
        "current": {"business_id": plan["target"]["business_id"], "branch": plan["target"]["branch"]},
        "membership": membership or {},
        "warnings": {"pending_contracts": plan["pending_contracts"]},
    }


async def _require_admin_of_tenant(user: dict[str, Any], target_tenant: str, business_name: str) -> None:
    if _is_platform_principal(user):
        return
    from app import auth as auth_module

    user_id = str(user.get("user_id") or user.get("id") or "").strip()
    try:
        tenants = await auth_module.list_user_tenants(user_id) if user_id else []
    except Exception as exc:  # noqa: BLE001
        logger.error("assignment target admin lookup failed: user=%s err=%s", user_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail="이동할 사업자의 관리자 권한을 확인하지 못했습니다. 잠시 후 다시 시도해 주십시오") from exc
    role = next(
        (str(t.get("role") or "").strip().lower() for t in tenants if str(t.get("tenant_id") or "").strip() == target_tenant),
        "",
    )
    if role not in ASSIGNMENT_ADMIN_TENANT_ROLES:
        where = f"'{business_name}'" if business_name else "선택한 사업자"
        raise HTTPException(
            status_code=403,
            detail=f"{where}의 관리자 권한이 없어 직원을 이동할 수 없습니다. 이동하려면 양쪽 사업자의 관리자이거나 플랫폼 관리자여야 합니다",
        )


class _TransferStepError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


async def _open_membership_locks(stack: AsyncExitStack, pairs: list[tuple[str, str]], *, strict: bool) -> Any:
    """(테넌트, 이메일) 락을 한 연결·한 트랜잭션에 건다. strict 면 못 잡을 때 503, 아니면 락 없이 진행(연결=None)."""
    from app import auth as auth_module

    try:
        return await stack.enter_async_context(auth_module.employee_membership_locks(pairs))
    except Exception as exc:  # noqa: BLE001
        logger.error("employee membership locks unavailable: err=%s", type(exc).__name__)
        if strict:
            raise HTTPException(
                status_code=503, detail="직원 계정 연결을 직렬화하지 못해 변경하지 않았습니다(인증 DB). 잠시 후 다시 시도해 주십시오"
            ) from exc
        return None


def _write_transfer_intent(fresh: dict[str, Any], plan: dict[str, Any], user: dict[str, Any]) -> None:
    """이동 시작 표시를 기존 요청에 남긴다 — 프로세스가 중간에 죽어도 '끝나지 않은 이동' 이 보이고 재실행으로 이어진다."""
    record = dict(fresh)
    record["transfer_intent"] = {
        "started_at": _now(),
        "started_by": _email(user),
        "tenant_id": plan["target_tenant"],
        "business_id": plan["target"]["business_id"],
        "branch": plan["target"]["branch"],
    }
    _write_hr_record("employee_join_requests", record, user)


def _create_transfer_target(
    plan: dict[str, Any], old: dict[str, Any], scoped: dict[str, Any], user: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """이동 대상 테넌트에 가입요청을 만든다(또는 같은 (이메일, 사업자)의 기존 행을 되살린다).

    (이메일, 사업자) 단위 락 안에서만 호출된다 — 같은 직원에 대한 동시 이동·승인과 겹치지 않는다.
    새 행은 멤버십 연결이 끝나기 전까지 transfer_pending 이라 승인 직원 목록에 보이지 않는다.
    기존 행을 되살리면 (롤백이 원래 모습으로 복구하도록) 덮어쓰기 전 모습을 돌려준다.
    """
    email = str(old.get("email") or "").strip().lower()
    target_business = plan["target"]["business_id"]
    existing = next(
        (
            row
            for row in _read_hr("employee_join_requests", scoped)
            if str(row.get("email") or "").strip().lower() == email
            and str(row.get("business_id") or "").strip() == target_business
        ),
        None,
    )
    resumed = bool(existing) and str((existing.get("transferred_from") or {}).get("request_id") or "") == str(old.get("id") or "")
    if existing and str(existing.get("status") or "").strip().lower() == "approved" and not resumed:
        raise HTTPException(status_code=409, detail="이미 이동할 사업자에 승인된 같은 직원이 있습니다")
    now = _now()
    carried = {
        key: old.get(key)
        for key in (
            "name", "email", "email_masked", "phone", "phone_masked", "address", "birth_date", "nationality",
            "requester_user_id", "requester_email", "requested_by", "registered_by", "invite_id",
        )
        if old.get(key) not in (None, "")
    }
    role = _employee_access_role(old.get("role"))
    record = {
        **(existing or {}),
        **carried,
        "id": (existing or {}).get("id") or str(uuid4()),
        "requested_at": (existing or {}).get("requested_at") or old.get("requested_at") or now,
        "business_id": target_business,
        "branch": plan["target"]["branch"],
        "status": "transfer_pending",
        # 관리자 권한은 이동으로 따라가지 않는다 — 새 사업자에서 다시 부여한다.
        "role": "employee" if role == "admin" else role,
        "reviewed_by": _email(user),
        "reviewed_at": now,
        "review_memo": plan["memo"] or "사업자 이동",
        "transferred_from": {
            "request_id": str(old.get("id") or ""),
            "tenant_id": plan["tenant_id"],
            "business_id": plan["current"]["business_id"],
            "branch": plan["current"]["branch"],
        },
        "updated_at": now,
    }
    if not resumed:
        # 이어서 하는 경우에는 앞선 시도가 남긴 멤버십 표시를 지키지 않으면 롤백이 회수 근거를 잃는다.
        record.pop("membership_link", None)
    record.pop("auto_approved", None)
    record.pop("auto_approve_link_pending", None)
    record = _owned_hr_record(record, scoped)
    _write_hr_record("employee_join_requests", record, scoped)
    return record, existing


def _revoke_basis(fresh: dict[str, Any]) -> dict[str, Any]:
    """회수 근거 레코드. 앞선 시도가 인증 DB 롤백 전에 revoked_at 만 남겼을 수 있어 그 표시는 믿지 않는다."""
    basis = dict(fresh)
    marker = basis.get("membership_link")
    if isinstance(marker, dict) and "revoked_at" in marker:
        basis["membership_link"] = {k: v for k, v in marker.items() if k != "revoked_at"}
    return basis


def _finalize_transfer(
    plan: dict[str, Any], new_id: str, scoped: dict[str, Any], user: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """멤버십 이동이 커밋된 뒤 요청 상태를 확정한다: 새 요청 approved, 기존 요청 transferred(+이동 표시 제거)."""
    now = _now()
    new_record = _require_hr_record(
        _find(_read_hr("employee_join_requests", scoped), new_id), scoped, detail="이동한 가입요청을 찾을 수 없습니다"
    )
    new_record["status"] = "approved"
    new_record["updated_at"] = now
    _write_hr_record("employee_join_requests", new_record, scoped)
    old = _require_hr_record(
        _find(_read_hr("employee_join_requests", user), plan["request_id"]), user, detail="직원을 찾을 수 없습니다"
    )
    old.update(
        {
            "status": "transferred",
            "transferred_to": {
                "request_id": new_id,
                "tenant_id": plan["target_tenant"],
                "business_id": plan["target"]["business_id"],
                "branch": plan["target"]["branch"],
            },
            "transferred_at": now,
            "transferred_by": _email(user),
            "updated_at": now,
        }
    )
    old.pop("transfer_intent", None)
    _write_hr_record("employee_join_requests", old, user)
    return old, new_record


def _restore_hr_request(record: dict[str, Any], scoped: dict[str, Any]) -> None:
    _write_hr_record("employee_join_requests", record, scoped)


def _discard_hr_request(request_id: str, scoped: dict[str, Any]) -> None:
    _delete_hr_record("employee_join_requests", request_id, scoped)


async def _compensate_transfer(
    *,
    fresh: dict[str, Any],
    new_record: dict[str, Any] | None,
    previous_row: dict[str, Any] | None,
    scoped: dict[str, Any],
    user: dict[str, Any],
    conn: Any,
) -> list[str]:
    """실패한 이동을 되돌린다: 새 멤버십 회수 → 새 요청 복구/삭제 → 기존 요청 원상복구.

    각 단계의 실패는 삼키지 않고 목록으로 돌려준다(호출자가 500·감사로 드러낸다).  인증 DB 쪽은
    호출자가 락 블록을 예외로 나가며 트랜잭션도 롤백한다.
    """
    errors: list[str] = []
    if new_record is not None:
        try:
            result = await sync_employee_tenant_membership(
                new_record, "transfer_rollback", scoped, previous_status="approved", source=ASSIGNMENT_AUDIT_SOURCE, conn=conn
            )
            if result.get("status") == "error":
                errors.append(f"새 사업자 멤버십 회수 실패({result.get('reason') or 'error'})")
        except Exception as exc:  # noqa: BLE001
            logger.exception("transfer rollback: membership revoke failed: request=%s", new_record.get("id"))
            errors.append(f"새 사업자 멤버십 회수 실패({type(exc).__name__})")
        try:
            if previous_row:
                await asyncio.to_thread(_restore_hr_request, previous_row, scoped)
            else:
                await asyncio.to_thread(_discard_hr_request, str(new_record.get("id") or ""), scoped)
        except Exception as exc:  # noqa: BLE001
            logger.exception("transfer rollback: target request restore failed: request=%s", new_record.get("id"))
            errors.append(f"새 사업자 가입요청 복구 실패({type(exc).__name__})")
    try:
        await asyncio.to_thread(_restore_hr_request, fresh, user)
    except Exception as exc:  # noqa: BLE001
        logger.exception("transfer rollback: old request restore failed: request=%s", fresh.get("id"))
        errors.append(f"기존 가입요청 복구 실패({type(exc).__name__})")
    return errors


def _transfer_failure(exc: Exception, errors: list[str]) -> HTTPException:
    if errors:
        return HTTPException(
            status_code=500,
            detail=f"사업자 이동에 실패했고 복구도 일부 실패했습니다({'; '.join(errors)}). 관리자 확인이 필요합니다",
        )
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, _TransferStepError):
        return HTTPException(status_code=exc.status_code, detail=exc.detail)
    return HTTPException(status_code=500, detail="사업자 이동 중 오류가 나 변경하지 않았습니다")


async def _transfer_across_tenants(plan: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """다른 고용주 테넌트로 이동.

    (기존 테넌트, 이메일)·(새 테넌트, 이메일) 락을 한 인증 DB 트랜잭션에 걸고, 그 안에서
    ① 이동 시작 표시(기존 요청) ② 새 요청(transfer_pending) ③ 새 멤버십 연결 ④ 기존 멤버십 회수를 한다.
    어느 단계든 실패하면 오비서 DB 쪽을 되돌리고 예외로 블록을 나가 인증 DB 변경을 롤백한다.
    커밋 뒤 ⑤ 요청 상태를 확정한다(새 요청 approved, 기존 요청 transferred).  ⑤ 전에 프로세스가
    죽으면 기존 요청에 이동 시작 표시가 남고, 같은 대상으로 다시 실행하면 처음부터가 아니라
    이어서 마무리한다(연결·회수는 멱등).
    """
    scoped = _employer_scope_user(user, plan["target_tenant"])
    new_record: dict[str, Any] | None = None
    previous_row: dict[str, Any] | None = None
    async with AsyncExitStack() as stack:
        conn = await _open_membership_locks(
            stack, [(plan["tenant_id"], plan["email"]), (plan["target_tenant"], plan["email"])], strict=True
        )
        fresh = await asyncio.to_thread(_load_fresh_for_assignment, plan, user, resume_transfer=True)
        try:
            await asyncio.to_thread(_write_transfer_intent, fresh, plan, user)
            new_record, previous_row = await asyncio.to_thread(_create_transfer_target, plan, fresh, scoped, user)
            link = await sync_employee_tenant_membership(
                new_record, "approved", scoped, source=ASSIGNMENT_AUDIT_SOURCE, conn=conn
            )
            if link.get("status") not in AUTO_APPROVE_OK_LINK_STATUSES:
                raise _TransferStepError(
                    409, f"이동할 사업자에 직원 계정을 연결하지 못해 변경하지 않았습니다({link.get('reason') or link.get('status')})"
                )
            revoked = await sync_employee_tenant_membership(
                _revoke_basis(fresh), "transferred", user, previous_status="approved", source=ASSIGNMENT_AUDIT_SOURCE, conn=conn
            )
            if revoked.get("status") == "error":
                raise _TransferStepError(
                    502, f"기존 사업자의 직원 권한을 회수하지 못해 변경하지 않았습니다({revoked.get('reason') or 'error'})"
                )
        except Exception as exc:  # noqa: BLE001
            if not isinstance(exc, (HTTPException, _TransferStepError)):
                logger.exception("transfer failed: request=%s", plan["request_id"])
            errors = await _compensate_transfer(
                fresh=fresh, new_record=new_record, previous_row=previous_row, scoped=scoped, user=user, conn=conn
            )
            if errors:
                logger.error("transfer rollback incomplete: request=%s errors=%s", plan["request_id"], errors)
                await record_membership_audit(
                    _membership_audit_row(
                        {
                            "status": "error",
                            "reason": "rollback_incomplete",
                            "tenant_id": plan["tenant_id"],
                            "employee_email": plan["email"],
                            "before": {"errors": errors},
                            "after": None,
                        },
                        action="transfer_rollback",
                        source=ASSIGNMENT_AUDIT_SOURCE,
                        record=fresh,
                        actor_user_id=str(user.get("user_id") or user.get("id") or ""),
                        actor_email=_email(user),
                    )
                )
            raise _transfer_failure(exc, errors) from exc
    try:
        transferred, final_record = await asyncio.to_thread(_finalize_transfer, plan, str(new_record["id"]), scoped, user)
    except Exception as exc:  # noqa: BLE001
        logger.exception("transfer: memberships moved but requests not finalized: request=%s", plan["request_id"])
        raise HTTPException(
            status_code=500,
            detail="멤버십은 새 사업자로 이동했으나 가입요청 상태를 확정하지 못했습니다. 같은 변경을 다시 실행하면 이어서 마무리합니다",
        ) from exc
    return _employee_assignment_response(
        plan, final_record, moved_tenant=True, membership={"linked": link, "revoked": revoked}
    )


async def _reassign_same_tenant(plan: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    async with AsyncExitStack() as stack:
        await _open_membership_locks(stack, [(plan["tenant_id"], plan["email"])], strict=False)
        updated = await asyncio.to_thread(_apply_same_tenant_assignment, plan, user)
    audit = _membership_audit_row(
        _assignment_audit_link(
            plan["tenant_id"],
            updated,
            plan["current"],
            {"business_id": plan["target"]["business_id"], "branch": plan["target"]["branch"]},
        ),
        action="assignment_changed",
        source=ASSIGNMENT_AUDIT_SOURCE,
        record=updated,
        actor_user_id=str(user.get("user_id") or user.get("id") or ""),
        actor_email=_email(user),
    )
    recorded = await record_membership_audit(audit)
    return _employee_assignment_response(plan, updated, moved_tenant=False, membership={"audit_recorded": recorded})


async def reassign_approved_employee(request_id: str, payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    plan = await asyncio.to_thread(_plan_employee_assignment, request_id, payload, user)
    if plan["same_tenant"]:
        return await _reassign_same_tenant(plan, user)
    # 다른 고용주 테넌트로 이동 — 양쪽 관리자(또는 플랫폼 관리자)만. 아무것도 쓰기 전에 막는다.
    await _require_admin_of_tenant(user, plan["target_tenant"], plan["target"]["business_name"])
    return await _run_shielded(_transfer_across_tenants(plan, user))


async def _db_assignment_targets(tenant_ids: list[str] | None) -> list[dict[str, Any]]:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        rows = await conn.fetch(
            """
            SELECT m.business_id, m.tenant_id::text AS tenant_id, biz.name
              FROM yeoljeong_business_tenant_mapping m
              JOIN yeoljeong_businesses biz ON biz.id = m.business_id AND biz.deleted_at IS NULL
             WHERE ($1::uuid[] IS NULL OR m.tenant_id = ANY($1::uuid[]))
             ORDER BY biz.sort_order, biz.id
            """,
            [UUID(item) for item in tenant_ids] if tenant_ids is not None else None,
        )
        result: list[dict[str, Any]] = []
        modes = await _db_workplace_modes(conn)
        for row in rows:
            branches = await conn.fetch(
                "SELECT name FROM yeoljeong_branches WHERE business_id = $1 AND deleted_at IS NULL ORDER BY sort_order, id",
                row["business_id"],
            )
            choices = _workplace_choices(
                str(row["name"]), [str(b["name"]) for b in branches], modes.get(str(row["business_id"]))
            )
            result.append(
                {
                    "business_id": row["business_id"],
                    "business_name": str(row["name"]),
                    "tenant_id": row["tenant_id"],
                    "workplace_mode": choices["mode"],
                    "branches": choices["workplaces"],
                }
            )
        return result
    finally:
        await conn.close()


async def list_assignment_targets(user: dict[str, Any]) -> list[dict[str, Any]]:
    """사업자·지점 변경 시트의 선택지. 내 테넌트와 내가 관리자인 테넌트의 사업자만(플랫폼 관리자는 전체)."""
    tenant_id = _tenant_id(user)
    if not await asyncio.to_thread(_is_admin, user):
        raise HTTPException(status_code=403, detail="직원 사업자·지점 변경 권한이 없습니다")
    if not _db_available():
        # 파일 모드에는 사업자↔테넌트 매핑이 없다 — _plan_employee_assignment 도 모든 사업자를 같은 테넌트로
        # 보므로 선택지도 same_tenant 로 맞춘다(권한 구분 없이 같은 목록, 이동은 항상 지점·사업자 변경 경로).
        file_targets = []
        for item in CANONICAL_BUSINESSES:
            view = _business_workplaces(item["id"]) or {"mode": "office", "workplaces": []}
            file_targets.append(
                {
                    "business_id": item["id"],
                    "business_name": item["name"],
                    "tenant_id": tenant_id,
                    "same_tenant": True,
                    "workplace_mode": view["mode"],
                    "branches": view["workplaces"],
                }
            )
        return file_targets
    allowed: list[str] | None
    if _is_platform_principal(user):
        allowed = None
    else:
        from app import auth as auth_module

        user_id = str(user.get("user_id") or user.get("id") or "").strip()
        tenants = await auth_module.list_user_tenants(user_id) if user_id else []
        allowed = sorted(
            {tenant_id}
            | {
                str(t.get("tenant_id") or "").strip()
                for t in tenants
                if str(t.get("role") or "").strip().lower() in ASSIGNMENT_ADMIN_TENANT_ROLES
            }
        )
    targets = await _db_assignment_targets(allowed)
    for item in targets:
        item["same_tenant"] = item["tenant_id"] == tenant_id
    return targets


def _record_business_id(record: dict[str, Any]) -> str:
    branch = BRANCH_ALIASES.get(str(record.get("branch") or "").strip(), str(record.get("branch") or "").strip())
    explicit = str(record.get("business_id") or record.get("businessId") or "").strip()
    if explicit and branch == OFFICE_WORKPLACE:
        # 사무실 근무자는 지점 이름으로 사업자를 유추할 수 없다(근무지 이름이 모든 office 사업자에 같다).
        return explicit
    if explicit in CANONICAL_BUSINESS_IDS:
        return explicit
    derived = str(BUSINESS_BY_BRANCH.get(branch) or "")
    if derived:
        return derived
    # 신규 테넌트가 DB 에 등록한 사업자(코드 상수에 없음). 레거시 테넌트·테넌트 미상 레코드는 종전처럼 비워 둔다.
    tenant_id = str(record.get("tenant_id") or "").strip()
    if explicit and tenant_id and not _is_legacy_caller({"tenant_id": tenant_id}):
        return explicit
    return ""


def _row_in_business(row: dict[str, Any], business_id: str) -> bool:
    """business_id 가 비어 있으면 스코프하지 않는다(종전 동작). 행의 사업자를 못 정하는 레거시 행은 제외하지 않는다."""
    wanted = str(business_id or "").strip()
    if not wanted:
        return True
    row_business = _record_business_id(row)
    if not row_business:
        snapshot = row.get("signed_snapshot") if isinstance(row.get("signed_snapshot"), dict) else {}
        row_business = _record_business_id(snapshot) if snapshot else ""
    return not row_business or row_business == wanted


ONBOARDING_PROFILE_FIELDS = (
    "address",
    "birth_date",
    "nationality",
    "bank_name",
    "bank_account_holder",
    "bank_account_masked",
    "health_certificate_issue_date",
    "health_certificate_valid_until",
)
# 계약서 작성 시 서버가 직접 채우는 값이다. 직원 목록 등 계약서 밖 응답에는 복사하지 않는다.
ONBOARDING_PROFILE_PRIVATE_FIELDS = ("bank_account_number",)


def _employee_onboarding_profile(
    documents: list[dict[str, Any]],
    *,
    employee_email: str,
    employee_request_id: str,
    business_id: str = "",
) -> dict[str, Any]:
    """Return privacy-minimised fields verified from an employee's uploaded documents."""
    email = str(employee_email or "").strip().lower()
    request_id = str(employee_request_id or "").strip()
    matched = [
        row
        for row in documents
        if str(row.get("status") or "").strip().lower() not in {"missing", "superseded", "deleted", "rejected"}
        and (not business_id or _record_business_id(row) == business_id)
        and (
            str(row.get("employee_request_id") or "").strip() == request_id
            if request_id and row.get("employee_request_id")
            else bool(email and str(row.get("employee_email") or "").strip().lower() == email)
        )
    ]
    profile: dict[str, Any] = {}
    summaries: list[dict[str, str]] = []
    for row in matched:
        extracted = row.get("extracted_fields")
        if not isinstance(extracted, dict):
            extracted = {}
        for field in (*ONBOARDING_PROFILE_FIELDS, *ONBOARDING_PROFILE_PRIVATE_FIELDS):
            value = extracted.get(field)
            if value and not profile.get(field):
                profile[field] = value
        summaries.append(
            {
                "id": str(row.get("id") or ""),
                "extract_status": str(row.get("extract_status") or ""),
                "extract_reason": str(row.get("extract_reason") or ""),
                "document_type": str(row.get("document_type") or ""),
                "document_label": str(row.get("document_label") or ""),
                "status": str(row.get("status") or "uploaded"),
                "issue_date": str(row.get("issue_date") or ""),
                "valid_until": str(
                    extracted.get("health_certificate_valid_until")
                    or row.get("valid_until")
                    or ""
                ),
            }
        )
    summaries.sort(key=lambda item: (item["document_label"], item["issue_date"]))
    profile["onboarding_documents"] = summaries
    summary_items: list[str] = []
    for item in summaries:
        valid_until = f"~{item['valid_until']}" if item["valid_until"] else ""
        summary_items.append(
            f"{item['document_label'] or item['document_type']}"
            f"({item['issue_date'] or '발급일 미입력'}{valid_until}, {item['status']})"
        )
    profile["onboarding_document_summary"] = ", ".join(summary_items)
    return profile


def list_archived_employees(user: dict[str, Any]) -> list[dict[str, Any]]:
    _tenant_id(user)
    _require_owner_path_admin(user, "보관 직원 목록은 관리자만 조회할 수 있습니다")
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="직원 정리 권한이 없습니다")
    return [row for row in _read_hr("employee_join_requests", user) if row.get("status") == "archived"]


async def archive_employee(request_id: str, user: dict[str, Any], *, restore: bool = False) -> dict[str, Any]:
    """Archive one employment, leaving account, contracts, payroll and evidence intact."""
    from app import auth as auth_module
    _tenant_id(user)
    _require_owner_path_admin(user, "직원 삭제·복구는 관리자만 할 수 있습니다")
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="직원 정리 권한이 없습니다")
    def lookup():
        row = _find(_read_hr("employee_join_requests", user), request_id)
        if not row:
            raise HTTPException(status_code=404, detail="직원 소속을 찾을 수 없습니다")
        _require_business_for_tenant(_record_business_id(row), user)
        if _employee_access_role(row.get("role")) == "admin":
            raise HTTPException(status_code=409, detail="관리자 소속은 직원 정리에서 삭제할 수 없습니다")
        return row
    original = await asyncio.to_thread(lookup)
    email = str(original.get("email") or "").strip().lower()
    # Reuse the membership lock held by approval/role changes. Unavailable lock
    # is an error: never advertise an archive whose access change is unverified.
    async with _employee_write_lock(email):
        async with auth_module.employee_membership_lock(_tenant_id(user), email) as conn:
            original = await asyncio.to_thread(lookup)
            target = "approved" if restore else "archived"
            if original.get("status") == target:
                return {"employee": original, "changed": False}
            expected = "archived" if restore else "approved"
            if original.get("status") != expected:
                raise HTTPException(status_code=409, detail="직원 상태가 바뀌었습니다. 다시 조회하십시오")
            row = copy.deepcopy(original)
            row["status"] = target
            row["updated_at"] = _now()
            row["archive_history"] = [*row.get("archive_history", []), {
                "action": "restored" if restore else "archived", "at": row["updated_at"], "actor": _email(user)}]
            if not restore:
                row["archived_at"] = row["updated_at"]
            else:
                row.pop("archived_at", None)
            await asyncio.to_thread(_write_hr_record, "employee_join_requests", row, user)
            try:
                remaining = [r for r in await asyncio.to_thread(_read_hr, "employee_join_requests", user)
                             if r.get("status") == "approved" and str(r.get("email") or "").strip().lower() == email
                             and str(r.get("id")) != request_id]
                if not restore and remaining:
                    # Membership belongs to the person/tenant. Transfer its ownership
                    # evidence so deleting a duplicate cannot revoke another employment.
                    marker = row.get("membership_link") or {}
                    if marker.get("membership_id") and not marker.get("revoked_at"):
                        keeper = copy.deepcopy(remaining[0])
                        if not (keeper.get("membership_link") or {}).get("membership_id"):
                            keeper["membership_link"] = copy.deepcopy(marker)
                            await asyncio.to_thread(_write_hr_record, "employee_join_requests", keeper, user)
                    membership = {"status": "preserved", "reason": "other_approved_employment"}
                else:
                    membership = await sync_employee_tenant_membership(
                        row, "approved" if restore else "rejected", user,
                        previous_status="approved" if not restore else "archived", source="employee_archive", conn=conn)
                    if membership.get("status") == "error":
                        raise HTTPException(status_code=503, detail="직원 접근권한 반영에 실패해 소속 변경을 취소했습니다")
            except BaseException:
                await asyncio.to_thread(_write_hr_record, "employee_join_requests", original, user)
                raise
            return {"employee": row, "changed": True, "membership": membership,
                    "preserved": ["account", "contracts", "payroll", "documents", "attendance"]}

def list_approved_employees(user: dict[str, Any], business_id: str | None = None) -> list[dict[str, Any]]:
    _tenant_id(user)
    _require_owner_path_admin(user, "승인 직원 목록은 관리자만 조회할 수 있습니다")
    if not _is_admin(user):
        return []
    docs = _read_hr("onboarding_documents", user)
    contracts = _read_hr("contracts", user)
    payroll = _read_hr("payroll_statements", user)

    result = []
    employee_rows = _read_hr("employee_join_requests", user)
    for row in employee_rows:
        if row.get("status") != "approved":
            continue
        employee_business_id = _record_business_id(row)
        if business_id and employee_business_id != business_id:
            continue
        email = str(row.get("email") or "").strip().lower()
        employee = dict(row)
        employee["business_id"] = employee_business_id
        phone_key = _join_phone_key(row)
        same_business = [
            other for other in employee_rows
            if other.get("status") == "approved" and _record_business_id(other) == employee_business_id
        ]
        same_email = [other for other in same_business if str(other.get("email") or "").strip().lower() == email] if email else []
        same_phone = [
            other for other in same_business
            if phone_key and _join_phone_key(other) == phone_key and str(other.get("email") or "").strip().lower() != email
        ]
        # 이메일이 같거나 정규화 휴대폰이 같은 승인 계정 수(자기 포함). 휴대폰이 다른 이메일은 같은 사람일 수 있어 합친다.
        employee["duplicate_count"] = (len(same_email) if email else 1) + len(same_phone)
        employee["duplicate_suspect"] = employee["duplicate_count"] > 1
        employee["duplicate_basis"] = (["email"] if len(same_email) > 1 else []) + (["phone"] if same_phone else [])
        employee["duplicate_accounts"] = [_join_duplicate_account_view(other) for other in same_phone]
        employee["phone_missing"] = not re.sub(r"\D+", "", str(row.get("phone") or ""))
        employee["phone_missing_label"] = "휴대폰 미입력" if employee["phone_missing"] else ""
        employee["branch"] = BRANCH_ALIASES.get(str(employee.get("branch") or ""), str(employee.get("branch") or ""))
        employee["email_masked"] = employee.get("email_masked") or _mask_email(email)
        document_profile = _employee_onboarding_profile(
            docs,
            employee_email=email,
            employee_request_id=str(employee.get("id") or ""),
            business_id=employee_business_id,
        )
        for field in ONBOARDING_PROFILE_FIELDS:
            if not employee.get(field) and document_profile.get(field):
                employee[field] = document_profile[field]
        employee["onboarding_documents"] = document_profile["onboarding_documents"]
        employee["onboarding_document_summary"] = document_profile["onboarding_document_summary"]
        # 겸직 직원은 매장(사업자)마다 별개 고용이다 — 다른 매장 서류가 이 매장의 "있음"으로 섞이지 않게 집계한다.
        employee["onboarding_document_count"] = sum(
            1
            for item in docs
            if email
            and str(item.get("employee_email") or "").strip().lower() == email
            and str(item.get("status") or "").strip().lower() != "superseded"
            and _row_in_business(item, employee_business_id)
        )
        employee["contract_count"] = sum(
            1
            for item in contracts
            if email
            and str(item.get("employee_email") or "").strip().lower() == email
            and _row_in_business(item, employee_business_id)
        )
        employee["payroll_statement_count"] = sum(
            1
            for item in payroll
            if email
            and str(item.get("employee_email") or "").strip().lower() == email
            and _row_in_business(item, employee_business_id)
        )
        employee["needs_onboarding_documents"] = employee["onboarding_document_count"] == 0
        employee["needs_contract"] = employee["contract_count"] == 0
        employee["needs_payroll"] = employee["payroll_statement_count"] == 0
        derived = _derive_current_employment(
            contracts,
            employee_email=email,
            employee_request_id=str(employee.get("id") or ""),
            business_id=employee_business_id,
        )
        employee["current_employment"] = employee.get("current_employment") or None
        employee["current_employment_contract_id"] = employee.get("current_employment_contract_id") or ""
        employee["needs_employment_sync"] = not _employment_snapshot_is_current(employee, derived)
        derived_terms = (derived or {}).get("employment") or {}
        employee["labor_risk_notice"] = freelancer_labor_risk_notice(
            derived_terms.get("contract_type"), derived_terms.get("wage_type"), derived_terms.get("fee_basis"),
            employee.get("work_pattern"))
        result.append(employee)
    return sorted(result, key=lambda row: row.get("reviewed_at") or row.get("updated_at") or row.get("requested_at") or "", reverse=True)


ONBOARDING_DOCUMENT_EXPIRY_WARNING_DAYS = 30
# 보건증·외국인 체류 관련 서류는 만료일이 실무상 필수다. 외국인 고용 신고/변동 확인(foreign_employment_report)은
# 처리일을 적는 서류라 만료 개념이 없어 뺀다.
ONBOARDING_EXPIRY_REQUIRED_TYPES = frozenset(
    {"health_certificate", "foreign_registration", "visa_status_certificate", "work_permission_confirmation"}
)
ONBOARDING_SUPERSEDABLE_STATUSES = ("uploaded", "approved", "needs_fix", "rejected")
ONBOARDING_RESUBMIT_STATUSES = frozenset({"rejected", "needs_fix"})
_DOCUMENT_HEIC_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"})
_DOCUMENT_HEAD_BYTES = 16


def _normalize_document_mime(content_type: Any, original_filename: str) -> str:
    guessed = mimetypes.guess_type(original_filename)[0] or "application/octet-stream"
    declared = str(content_type or "").strip().lower()
    if re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", declared) and declared != "application/octet-stream":
        return declared
    return guessed


def _document_signature_ok(suffix: str, head: bytes) -> bool:
    """pdf·이미지는 선두 바이트가 포맷 시그니처여야 한다. 그 밖의 확장자는 확인하지 않는다."""
    if suffix == ".pdf":
        return head.startswith(b"%PDF-")
    if suffix in {".jpg", ".jpeg"}:
        return head.startswith(b"\xff\xd8\xff")
    if suffix == ".png":
        return head.startswith(b"\x89PNG")
    if suffix == ".webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if suffix in {".tif", ".tiff"}:
        return head[:4] in {b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"}
    if suffix == ".heic":
        return head[4:8] == b"ftyp" and head[8:12] in _DOCUMENT_HEIC_BRANDS
    return True


def _document_expiry_fields(expires_at: Any, warning_days: int, today: date | None = None) -> dict[str, Any]:
    expiry_status, expiry_label, days_left = "", "", None
    expires = str(expires_at or "")[:10]
    if expires:
        try:
            days_left = (date.fromisoformat(expires) - (today or datetime.now(KST).date())).days
        except ValueError:
            days_left = None
        if days_left is not None and days_left < 0:
            expiry_status, expiry_label = "expired", "만료"
        elif days_left is not None and days_left <= warning_days:
            expiry_status, expiry_label = "expiring", "만료 임박"
    return {
        "expiry_status": expiry_status,
        "expiry_label": expiry_label,
        "days_until_expiry": days_left,
        "is_expired": expiry_status == "expired",
        "is_expiring": expiry_status == "expiring",
    }


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


BANKBOOK_DOCUMENT_TYPE = "bankbook"


def _onboarding_document_view(record: dict[str, Any], today: date | None = None) -> dict[str, Any]:
    row = dict(record)
    row.pop("stored_path", None)
    if isinstance(row.get("extracted_fields"), dict):
        # 전체 계좌번호는 계약서 작성에만 쓴다 — 서류 목록·업로드·재판독 응답에는 마스킹 값만 내보낸다.
        row["extracted_fields"] = {
            key: value for key, value in row["extracted_fields"].items() if key not in ONBOARDING_PROFILE_PRIVATE_FIELDS
        }
    if (
        str(row.get("document_type") or "") == BANKBOOK_DOCUMENT_TYPE
        and row.get("extract_status") == bankbook_extract.STATUS_NEEDS_REVIEW
        and str(row.get("status") or "").strip().lower() != "superseded"
    ):
        # 화면은 review_memo 를 상태 배지 아래에 이미 표시한다 — 응답에서만 채우고 저장하지 않는다.
        row["extract_status_label"] = bankbook_extract.NEEDS_REVIEW_LABEL
        if not row.get("review_memo"):
            row["review_memo"] = bankbook_extract.NEEDS_REVIEW_LABEL
    row["expires_at"] = str(row.get("expires_at") or "")[:10]
    row.update(_document_expiry_fields(row["expires_at"], ONBOARDING_DOCUMENT_EXPIRY_WARNING_DAYS, today))
    if str(row.get("status") or "").strip().lower() == "superseded":
        # 대체된 이전본의 만료는 더 이상 조치 대상이 아니다.
        row.update(expiry_status="", expiry_label="", is_expired=False, is_expiring=False)
    return row


def _onboarding_document_path(record: dict[str, Any]) -> Path | None:
    relative = str(record.get("stored_path") or record.get("stored_filename") or "")
    if not relative:
        return None
    root = UPLOAD_DIR.resolve()
    path = (root / relative).resolve()
    if root not in path.parents or not path.is_file():
        return None
    return path


def _admin_business_ids(user: dict[str, Any]) -> set[str] | None:
    """None 이면 테넌트의 모든 사업장. 승인된 직원 레코드로 관리자가 된 사용자는 그 사업장만 본다."""
    user_role = str(user.get("user_role") or "").strip().lower()
    email = _email(user)
    if bool(user.get("is_internal_admin")) or user_role in {"ceo", "admin", "system"} or not email:
        return None
    own = [
        row
        for row in _read_hr("employee_join_requests", user)
        if str(row.get("email") or "").strip().lower() == email
        and str(row.get("status") or "").strip().lower() == "approved"
    ]
    if not own:
        return None
    return {
        _record_business_id(row)
        for row in own
        if _employee_access_role(row.get("role")) == "admin" and _record_business_id(row)
    }


def _require_onboarding_business_scope(record: dict[str, Any], user: dict[str, Any]) -> None:
    """관리자가 자기 사업장 밖의 입사서류를 열람·검수·삭제하지 못하게 한다. 직원 본인 접근은 호출부가 막는다."""
    if not _is_admin(user):
        return
    allowed = _admin_business_ids(user)
    if allowed is not None and _record_business_id(record) not in allowed:
        raise HTTPException(status_code=403, detail="해당 사업장의 서류에 접근할 수 없습니다")


async def _db_supersede_onboarding_documents(record: dict[str, Any]) -> int:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        result = await conn.execute(
            """
            UPDATE yeoljeong_onboarding_documents
               SET status = 'superseded', superseded_by = $1, updated_at = $2::timestamptz,
                   metadata = metadata || jsonb_build_object('status', 'superseded', 'superseded_by', $1::text, 'updated_at', $3::text)
             WHERE tenant_id = $4::uuid AND business_id = $5 AND lower(employee_email) = $6
               AND document_type = $7 AND id <> $1 AND deleted_at IS NULL
               AND status = ANY($8::text[])
               AND (uploaded_at, id) < ($9::timestamptz, $1)
               AND COALESCE(metadata->>'employee_request_id', '') = $10
            """,
            str(record["id"]),
            _pg_ts(record.get("updated_at")),
            str(record.get("updated_at") or ""),
            UUID(str(record["tenant_id"])),
            str(record.get("business_id") or ""),
            str(record.get("employee_email") or "").strip().lower(),
            str(record.get("document_type") or ""),
            list(ONBOARDING_SUPERSEDABLE_STATUSES),
            _pg_ts(record.get("uploaded_at")),
            str(record.get("employee_request_id") or ""),
        )
        return int(result.rsplit(" ", 1)[-1])
    finally:
        await conn.close()


def _supersede_onboarding_file_rows(rows: list[dict[str, Any]], record: dict[str, Any]) -> list[str]:
    superseded: list[str] = []
    wanted_email = str(record.get("employee_email") or "").strip().lower()
    for row in rows:
        if (
            row.get("deleted_at")
            or str(row.get("id")) == str(record["id"])
            or str(row.get("tenant_id") or "") != str(record["tenant_id"])
            or _record_business_id(row) != str(record.get("business_id") or "")
            or str(row.get("employee_request_id") or "") != str(record.get("employee_request_id") or "")
            or str(row.get("employee_email") or "").strip().lower() != wanted_email
            or str(row.get("document_type") or "") != str(record.get("document_type") or "")
            or str(row.get("status") or "uploaded").strip().lower() not in ONBOARDING_SUPERSEDABLE_STATUSES
        ):
            continue
        row["status"] = "superseded"
        row["superseded_by"] = record["id"]
        row["updated_at"] = record["updated_at"]
        superseded.append(str(row.get("id")))
    return superseded


async def save_onboarding_document(
    *,
    employee_name: str,
    employee_email: str,
    branch: str,
    document_type: str,
    issue_date: str,
    memo: str,
    upload: UploadFile,
    user: dict[str, Any],
    expires_at: str = "",
    employee_request_id: str = "",
    business_id: str = "",
) -> dict[str, Any]:
    tenant_id = _tenant_id(user)
    _require_owner_path_admin(user, "입사서류 등록은 관리자만 할 수 있습니다")
    email = str(employee_email or _email(user)).strip().lower()
    if not email:
        raise HTTPException(status_code=400, detail="직원 이메일이 필요합니다")
    if not _is_admin(user) and email != _email(user):
        raise HTTPException(status_code=403, detail="본인 서류만 업로드할 수 있습니다")
    employee_rows = (
        await _db_fetch_ledger("employee_join_requests", tenant_id)
        if _db_available()
        else _read_hr("employee_join_requests", user)
    )
    request_id = str(employee_request_id or "").strip()
    selected_business = str(business_id or "").strip()
    selected_branch = BRANCH_ALIASES.get(branch.strip(), branch.strip())
    candidates = [row for row in (employee_rows or [])
                  if str(row.get("email") or "").strip().lower() == email
                  and str(row.get("status") or "pending").strip().lower() != "rejected"
                  and (not request_id or str(row.get("id") or "") == request_id)
                  and (not selected_business or _record_business_id(row) == selected_business)
                  and (not selected_branch or BRANCH_ALIASES.get(str(row.get("branch") or "").strip(),
                       str(row.get("branch") or "").strip()) == selected_branch)]
    if (request_id or selected_business) and not candidates:
        raise HTTPException(status_code=404, detail="해당 직원의 입사요청과 근무 점포를 찾을 수 없습니다")
    if len(candidates) > 1:
        raise HTTPException(status_code=409, detail="입사요청이 여러 개입니다. 직원과 근무 점포를 다시 선택하십시오")
    employee = candidates[0] if candidates else None
    employee_branch = str((employee or {}).get("branch") or "").strip()
    normalized_branch = BRANCH_ALIASES.get(employee_branch or branch.strip(), employee_branch or branch.strip())
    business_id = _record_business_id(employee or {"branch": normalized_branch})
    if not business_id or (_db_available() and not await _db_business_tenant_matches(business_id, tenant_id)):
        raise HTTPException(status_code=403, detail="테넌트에 귀속되지 않은 사업자입니다")
    _require_onboarding_business_scope({"business_id": business_id}, user)
    meta = _document_meta(document_type)
    issued, expires = _business_document_dates(issue_date, expires_at)
    if str(document_type or "").strip() in ONBOARDING_EXPIRY_REQUIRED_TYPES and not expires:
        raise HTTPException(status_code=400, detail=f"{meta['label']}은(는) 만료일을 입력해야 합니다")
    original = _safe_filename(upload.filename or "document.bin")
    suffix = Path(original).suffix.lower()
    if suffix not in ONBOARDING_DOCUMENT_EXTENSIONS:
        raise HTTPException(status_code=400, detail="PDF·이미지·한글/워드 문서만 등록할 수 있습니다")
    mime = _normalize_document_mime(upload.content_type, original)
    doc_id = str(uuid4())
    stored_name = f"{doc_id}{suffix}"
    destination = UPLOAD_DIR / stored_name
    _ensure_dirs()
    tmp = destination.with_name(f"{stored_name}.{secrets.token_hex(4)}.tmp")
    digest = hashlib.sha256()
    size = 0
    head = b""
    try:
        with tmp.open("wb") as out:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="파일은 최대 15MB까지 업로드할 수 있습니다")
                if len(head) < _DOCUMENT_HEAD_BYTES:
                    head = (head + chunk)[:_DOCUMENT_HEAD_BYTES]
                digest.update(chunk)
                out.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="빈 파일은 등록할 수 없습니다")
        if not _document_signature_ok(suffix, head):
            raise HTTPException(status_code=400, detail="파일 내용이 확장자와 일치하지 않습니다")
        os.chmod(tmp, 0o600)
        tmp.replace(destination)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    now = _now()
    record = {
        "id": doc_id,
        "employee_request_id": str((employee or {}).get("id") or ""),
        "employee_name": employee_name.strip() or str((employee or {}).get("name") or ""),
        "employee_email": email,
        "employee_email_masked": _mask_email(email),
        "business_id": business_id,
        "branch": normalized_branch,
        "document_type": document_type,
        "document_label": meta["label"],
        "requirement": meta["requirement"],
        "issue_date": issued,
        "expires_at": expires,
        "memo": memo,
        "original_filename": original,
        "stored_filename": stored_name,
        "stored_path": stored_name,
        "sha256": digest.hexdigest(),
        "superseded_by": "",
        "content_type": mime,
        "size_bytes": size,
        "status": "uploaded",
        "uploaded_by": _email(user),
        "uploaded_at": now,
        "updated_at": now,
        "tenant_id": tenant_id,
    }
    if str(document_type or "").strip() == BANKBOOK_DOCUMENT_TYPE:
        # 판독 실패가 업로드를 막지 않는다 — needs_review 로 남기고 관리자가 확인한다.
        bankbook_extract.apply_to_record(
            record,
            await bankbook_extract.extract_bankbook_bounded(await asyncio.to_thread(destination.read_bytes)),
        )
    if document_type in identity_extract.DOCUMENT_TYPES:
        identity_extract.apply_to_record(record, await identity_extract.extract_identity_bounded(
            await asyncio.to_thread(destination.read_bytes), document_type=document_type,
            employee_name=record.get("employee_name", "")))
    try:
        if _db_available():
            if not await _db_upsert_ledger("onboarding_documents", record):
                raise HTTPException(status_code=404, detail="입사서류를 저장할 수 없습니다")
            try:
                await _db_supersede_onboarding_documents(record)
            except Exception:
                # 새 서류는 이미 저장됐다. 이전본 정리만 실패한 것이므로 다음 업로드가 다시 정리한다.
                logger.exception("onboarding document supersede failed: document=%s", doc_id)
        else:
            rows = _read_file_rows("onboarding_documents")
            _supersede_onboarding_file_rows(rows, record)
            rows.insert(0, record)
            _write_file_rows("onboarding_documents", rows)
    except Exception:
        # 메타를 못 남긴 원본은 고아가 된다 — 지우고 실패를 그대로 올린다.
        destination.unlink(missing_ok=True)
        raise
    if str(document_type or "").strip() == BANKBOOK_DOCUMENT_TYPE:
        await _autofill_contracts_from_bankbook(record, tenant_id, source="bankbook_upload")
    return _onboarding_document_view(record)


def _evidence_kind_label(kind: str) -> str:
    return {
        "bank_statement": "은행 거래내역",
        "supplier_statement": "매입처 거래내역서",
        "receipt_photo": "영수증 사진",
        "tax_invoice": "세금계산서",
        "utility_bill": "공과금 고지서",
        "card_pg_report": "카드/PG 리포트",
        "other": "기타 증빙",
    }.get(kind, kind or "기타 증빙")


def list_integration_evidence(user: dict[str, Any], business_id: str | None = None) -> list[dict[str, Any]]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="연동 증빙 조회 권한이 없습니다")
    rows = _read("integration_evidence")
    if business_id:
        rows = [row for row in rows if str(row.get("business_id") or "") == business_id]
    return sorted(rows, key=lambda row: str(row.get("uploaded_at") or row.get("created_at") or ""), reverse=True)


async def save_integration_evidence(
    *,
    service: str,
    business_id: str,
    branch: str,
    document_kind: str,
    vendor: str,
    amount: int,
    memo: str,
    upload: UploadFile,
    user: dict[str, Any],
) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="연동 증빙 업로드 권한이 없습니다")
    normalized_service = str(service or "").strip()
    if normalized_service not in CONNECTOR_LABELS:
        raise HTTPException(status_code=400, detail="지원하지 않는 연동 서비스입니다")
    normalized_business, normalized_branch = _normalize_connector_scope(normalized_service, business_id, branch)
    original = _safe_filename(upload.filename or "evidence.bin")
    suffix = Path(original).suffix.lower()
    evidence_id = str(uuid4())
    stored_name = f"{evidence_id}{suffix or '.bin'}"
    destination = _evidence_upload_dir() / stored_name
    _ensure_dirs()
    size = 0
    with destination.open("wb") as out:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_UPLOAD_BYTES:
                destination.unlink(missing_ok=True)
                raise HTTPException(status_code=413, detail="파일은 최대 15MB까지 업로드할 수 있습니다")
            out.write(chunk)
    now = _now()
    content_type = upload.content_type or mimetypes.guess_type(original)[0] or "application/octet-stream"
    record = {
        "id": evidence_id,
        "service": normalized_service,
        "service_label": CONNECTOR_LABELS.get(normalized_service, normalized_service),
        "business_id": normalized_business,
        "branch": normalized_branch,
        "document_kind": document_kind or "other",
        "document_label": _evidence_kind_label(document_kind or "other"),
        "vendor": vendor.strip() or CONNECTOR_LABELS.get(normalized_service, normalized_service),
        "amount": int(amount or 0),
        "memo": memo,
        "original_filename": original,
        "stored_filename": stored_name,
        "content_type": content_type,
        "size_bytes": size,
        "status": "pending_review",
        "uploaded_by": _email(user),
        "uploaded_at": now,
        "created_at": now,
        "updated_at": now,
    }
    evidence_rows = _read("integration_evidence")
    evidence_rows.insert(0, record)
    _write("integration_evidence", evidence_rows)

    transaction = create_transaction(
        {
            "transaction_date": now[:10],
            "source_type": "integration_evidence",
            "source_file": original,
            "description": f"{record['service_label']} {record['document_label']} 업로드",
            "amount": record["amount"],
            "direction": "expense" if normalized_service not in PLATFORM_LABELS else "income",
            "category": _transaction_category(" ".join([record["service_label"], record["document_label"], record["vendor"], memo])),
            "approval_number": "",
            "order_number": "",
            "account_name": record["vendor"],
            "business_id": normalized_business,
            "branch": normalized_branch,
            "evidence_id": evidence_id,
            "status": "pending",
            "memo": memo or "업로드 증빙 확인 필요",
        }
    )
    return {"evidence": record, "transaction": transaction}


def get_integration_evidence(evidence_id: str, user: dict[str, Any]) -> tuple[dict[str, Any], Path]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="연동 증빙 다운로드 권한이 없습니다")
    document = _find(_read("integration_evidence"), evidence_id)
    if not document:
        raise HTTPException(status_code=404, detail="연동 증빙을 찾을 수 없습니다")
    stored = _safe_filename(str(document.get("stored_filename") or ""))
    path = _evidence_upload_dir() / stored
    if not path.exists():
        raise HTTPException(status_code=404, detail="연동 증빙 파일이 없습니다")
    return document, path


def _onboarding_missing_document_rows(
    *,
    existing_rows: list[dict[str, Any]],
    user: dict[str, Any],
    business_id: str | None = None,
) -> list[dict[str, Any]]:
    email_filter = "" if _is_admin(user) else _email(user)
    live_rows = [row for row in existing_rows if not row.get("deleted_at")]
    # 반려·보완요청·대체된 행은 "제출됨"이 아니다. 제출로 치는 것은 검수를 통과했거나 검수 대기 중인 행뿐이다.
    existing_keys = {
        (
            str(row.get("employee_email") or "").strip().lower(),
            str(row.get("document_type") or "").strip(),
        )
        for row in live_rows
        if str(row.get("status") or "uploaded").strip().lower() not in ONBOARDING_RESUBMIT_STATUSES | {"superseded"}
    }
    resubmit_rows: dict[tuple[str, str], dict[str, Any]] = {}
    for row in sorted(live_rows, key=lambda item: str(item.get("uploaded_at") or ""), reverse=True):
        if str(row.get("status") or "").strip().lower() in ONBOARDING_RESUBMIT_STATUSES:
            resubmit_rows.setdefault(
                (str(row.get("employee_email") or "").strip().lower(), str(row.get("document_type") or "").strip()),
                row,
            )
    rows: list[dict[str, Any]] = []
    admin_view = _is_admin(user)
    for employee in _read_hr("employee_join_requests", user):
        status = str(employee.get("status") or "pending").strip().lower()
        if status == "rejected":
            continue
        if admin_view and status != "approved":
            continue
        employee_email = str(employee.get("email") or "").strip().lower()
        if not employee_email:
            continue
        if email_filter and employee_email != email_filter:
            continue
        employee_business_id = _record_business_id(employee)
        if business_id and employee_business_id != business_id:
            continue
        employee_id = str(employee.get("id") or employee_email)
        for meta in _required_document_types():
            document_type = meta["type"]
            if (employee_email, document_type) in existing_keys:
                continue
            previous = resubmit_rows.get((employee_email, document_type))
            rows.append(
                {
                    "id": f"missing-{employee_id}-{document_type}",
                    "employee_request_id": employee_id,
                    "employee_name": employee.get("name") or "",
                    "employee_email": employee_email,
                    "employee_email_masked": employee.get("email_masked") or _mask_email(employee_email),
                    "business_id": employee_business_id,
                    "branch": BRANCH_ALIASES.get(str(employee.get("branch") or ""), str(employee.get("branch") or "")),
                    "document_type": document_type,
                    "document_label": meta["label"],
                    "requirement": meta["requirement"],
                    "status": "resubmit_required" if previous else "missing",
                    "status_label": "재제출 필요" if previous else "작성 필요",
                    "previous_document_id": str(previous.get("id") or "") if previous else "",
                    "previous_status": str(previous.get("status") or "") if previous else "",
                    "review_memo": str(previous.get("review_memo") or "") if previous else "",
                    "original_filename": "",
                    "size_bytes": 0,
                    "uploaded_at": "",
                    "updated_at": employee.get("reviewed_at") or employee.get("updated_at") or employee.get("requested_at") or "",
                    "is_placeholder": True,
                    "missing_document": True,
                    "employee_request_status": status,
                    **_document_expiry_fields("", ONBOARDING_DOCUMENT_EXPIRY_WARNING_DAYS),
                    "expires_at": "",
                }
            )
    return rows


def list_onboarding_documents(user: dict[str, Any], business_id: str | None = None) -> list[dict[str, Any]]:
    _require_onboarding_reader(user, "입사서류 목록은 관리자 또는 승인된 직원 본인만 조회할 수 있습니다")
    stored_rows = _read_hr("onboarding_documents", user)
    visible_rows = _filter_user(stored_rows, user, "employee_email", "uploaded_by")
    normalized_rows = []
    for item in visible_rows:
        row = dict(item)
        row["business_id"] = _record_business_id(row)
        row["branch"] = BRANCH_ALIASES.get(str(row.get("branch") or ""), str(row.get("branch") or ""))
        if business_id and _is_admin(user) and row["business_id"] != business_id:
            continue
        normalized_rows.append(_onboarding_document_view(row))
    rows = normalized_rows + _onboarding_missing_document_rows(
        existing_rows=stored_rows,
        user=user,
        business_id=business_id if _is_admin(user) else None,
    )
    return sorted(rows, key=lambda row: row.get("uploaded_at") or row.get("updated_at") or "", reverse=True)


def get_onboarding_document(document_id: str, user: dict[str, Any]) -> tuple[dict[str, Any], Path]:
    _require_onboarding_reader(user, "입사서류는 관리자 또는 승인된 직원 본인만 열람할 수 있습니다")
    record = _require_hr_record(_find(_read_hr("onboarding_documents", user), document_id), user, detail="입사서류를 찾을 수 없습니다")
    _require_onboarding_business_scope(record, user)
    if not _is_admin(user) and str(record.get("employee_email") or "").strip().lower() != _email(user):
        raise HTTPException(status_code=404, detail="입사서류를 찾을 수 없습니다")
    path = _onboarding_document_path(record)
    if path is None:
        raise HTTPException(status_code=404, detail="업로드 파일이 없습니다")
    expected_sha256 = str(record.get("sha256") or "")
    if expected_sha256 and _file_sha256(path) != expected_sha256:
        logger.error("onboarding document hash mismatch: document=%s", record.get("id"))
        raise HTTPException(status_code=409, detail="입사서류 원본이 등록 당시와 다릅니다")
    return record, path


async def reextract_bankbook_document(document_id: str, user: dict[str, Any], *, update_contracts: bool = True) -> dict[str, Any]:
    # Serialize across slots; creation-only successful rereads have a short cooldown.
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="통장사본 재판독 권한이 없습니다")
    async with _employee_write_lock(f"bankbook:{_tenant_id(user)}:{document_id}"):
        record, _ = await asyncio.to_thread(get_onboarding_document, document_id, user)
        if record.get("document_type") != BANKBOOK_DOCUMENT_TYPE:
            raise HTTPException(status_code=400, detail="통장사본만 재판독할 수 있습니다")
        if record.get("deleted_at") or str(record.get("status") or "").strip().lower() == "superseded":
            raise HTTPException(status_code=409, detail="삭제되거나 대체된 통장사본은 재판독할 수 없습니다")
        # The creation-only guard must not change the existing contract autofill path.
        if not update_contracts:
            employee = _find(await asyncio.to_thread(_read_hr, "employee_join_requests", user), str(record.get("employee_request_id") or ""))
            if not employee or employee.get("status") != "approved" or _record_business_id(employee) != _record_business_id(record):
                raise HTTPException(status_code=404, detail="승인된 계약 대상을 찾을 수 없습니다")
            await asyncio.to_thread(_require_business_for_tenant, _record_business_id(employee), user)
            last = record.get("bankbook_reextract_success_at")
            if last and time.time() - float(last) < 30:
                raise HTTPException(status_code=429, detail="최근 판독이 완료되었습니다. 등록 정보를 다시 확인하십시오")
        result = await _reextract_bankbook_document(document_id, user, update_contracts=update_contracts)
        if not update_contracts and result.get("extract_status") == "extracted" and not result.get("extract_last_failed_at"):
            record, _ = await asyncio.to_thread(get_onboarding_document, document_id, user)
            record["bankbook_reextract_success_at"] = time.time()
            await asyncio.to_thread(_write_hr_record, "onboarding_documents", record, user)
        return result


async def _reextract_bankbook_document(document_id: str, user: dict[str, Any], *, update_contracts: bool = True) -> dict[str, Any]:
    """이미 올라온 통장사본을 다시 판독한다. 직원별 현재본(대체되지 않은 1건)만 대상이며 같은 입력이면 같은 결과로 덮어쓴다."""
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="통장사본 재판독 권한이 없습니다")
    record, path = await asyncio.to_thread(get_onboarding_document, document_id, user)
    if str(record.get("document_type") or "") != BANKBOOK_DOCUMENT_TYPE:
        raise HTTPException(status_code=400, detail="통장사본만 재판독할 수 있습니다")
    if record.get("deleted_at") or str(record.get("status") or "").strip().lower() == "superseded":
        raise HTTPException(status_code=409, detail="현재 유효 통장사본만 재판독할 수 있습니다")
    result = await bankbook_extract.extract_bankbook_bounded(await asyncio.to_thread(path.read_bytes))
    bankbook_extract.apply_to_record(record, result)
    record["updated_at"] = _now()
    await asyncio.to_thread(_write_hr_record, "onboarding_documents", record, user)
    if update_contracts:
        await _autofill_contracts_from_bankbook(record, _tenant_id(user), source="bankbook_reextract")
    return _onboarding_document_view(record)


async def reextract_identity_document(document_id: str, user: dict[str, Any]) -> dict[str, Any]:
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="신분증 재판독 권한이 없습니다")
    record, path = await asyncio.to_thread(get_onboarding_document, document_id, user)
    if record.get("document_type") not in identity_extract.DOCUMENT_TYPES:
        raise HTTPException(status_code=400, detail="신분증·등본만 재판독할 수 있습니다")
    if record.get("deleted_at") or record.get("status") in {"superseded", "deleted", "rejected", "missing"}:
        raise HTTPException(status_code=409, detail="현재본만 재판독할 수 있습니다")
    result = await identity_extract.extract_identity_bounded(
        await asyncio.to_thread(path.read_bytes), document_type=record["document_type"],
        employee_name=record.get("employee_name", ""))
    identity_extract.apply_to_record(record, result)
    record["updated_at"] = _now()
    await asyncio.to_thread(_write_hr_record, "onboarding_documents", record, user)
    return _onboarding_document_view(record)


async def suggest_employee_resident_number(request_id: str, document_id: str, user: dict[str, Any]) -> str:
    employee = await asyncio.to_thread(_resident_number_employee, request_id, user)
    record, path = await asyncio.to_thread(get_onboarding_document, document_id, user)
    document_request_id = str(record.get("employee_request_id") or "")
    employee_email = str(employee.get("email") or "").strip().lower()
    belongs_to_employee = document_request_id == request_id if document_request_id else (
        bool(employee_email) and str(record.get("employee_email") or "").strip().lower() == employee_email
    )
    if not belongs_to_employee or _record_business_id(record) != _record_business_id(employee):
        raise HTTPException(403, "해당 직원의 서류에 접근할 수 없습니다")
    if record.get("document_type") not in identity_extract.RESIDENT_NUMBER_DOCUMENT_TYPES:
        raise HTTPException(400, "신분증·등본·외국인등록증만 판독할 수 있습니다")
    if record.get("deleted_at") or str(record.get("status") or "").strip().lower() in {
        "superseded", "deleted", "rejected", "missing",
    }:
        raise HTTPException(409, "현재 서류만 판독할 수 있습니다")
    try:
        data = await asyncio.to_thread(path.read_bytes)
    except OSError:
        return ""
    number = await identity_extract.suggest_resident_number(
        data, document_type=record["document_type"], employee_name=str(employee.get("name") or ""),
    )
    if number:
        await asyncio.to_thread(
            _audit_resident_number_access, employee, user,
            "employee.resident_number_suggested", "employee",
        )
    return number


def review_onboarding_document(document_id: str, status: str, memo: str, user: dict[str, Any]) -> dict[str, Any]:
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="서류 검수 권한이 없습니다")
    record = _require_hr_record(_find(_read_hr("onboarding_documents", user), document_id), user, detail="입사서류를 찾을 수 없습니다")
    _require_onboarding_business_scope(record, user)
    if status not in {"approved", "rejected", "needs_fix", "uploaded"}:
        raise HTTPException(status_code=400, detail="올바르지 않은 서류 상태입니다")
    if str(record.get("status") or "").strip().lower() == "superseded":
        raise HTTPException(status_code=409, detail="재제출로 대체된 이전본은 검수할 수 없습니다")
    record["status"] = status
    record["review_memo"] = memo
    record["reviewed_by"] = _email(user)
    record["reviewed_at"] = _now()
    record["updated_at"] = record["reviewed_at"]
    _write_hr_record("onboarding_documents", record, user)
    return _onboarding_document_view(record)


def delete_onboarding_document(document_id: str, user: dict[str, Any]) -> None:
    record = _require_hr_record(_find(_read_hr("onboarding_documents", user), document_id), user, detail="입사서류를 찾을 수 없습니다")
    _require_onboarding_business_scope(record, user)
    if not _is_admin(user) and str(record.get("employee_email") or "").strip().lower() != _email(user):
        raise HTTPException(status_code=403, detail="본인 서류만 삭제할 수 있습니다")
    _delete_hr_record("onboarding_documents", document_id, user)


# --- 사업자 서류 (AADS-OBYS-BUSINESS-DOCUMENTS-20260930) ----------------------
# 사업자(법인/개인) 단위 서류. 원본은 디스크(OBYS_UPLOAD_ROOT)에, DB 에는 경로·해시만 둔다.
# 같은 종류를 다시 올리면 이전 건을 지우지 않고 superseded 로 남긴다 — 세무·노무 분쟁의 근거다.
# 서류 종류 목록은 여기가 원본이다. 화면은 목록 응답의 document_types 를 받아 쓴다.
BUSINESS_DOCUMENT_TYPES: list[dict[str, str]] = [
    {"type": "business_registration", "label": "사업자등록증", "requirement": "필수", "notice": "세무서 발급본. 정정 발급 시 새로 올립니다."},
    {"type": "business_permit", "label": "영업신고증", "requirement": "선택", "notice": "구청 위생과 발급본입니다."},
    {"type": "bankbook", "label": "통장사본", "requirement": "선택", "notice": "사업용 계좌 확인용입니다."},
    {"type": "lease_contract", "label": "임대차계약서", "requirement": "선택", "notice": "계약 만료일을 만료일에 적습니다."},
    {"type": "hygiene_training", "label": "위생교육수료증", "requirement": "선택", "notice": "영업자 위생교육 수료증입니다."},
    {"type": "fire_insurance", "label": "화재보험증서", "requirement": "선택", "notice": "보험 만기일을 만료일에 적습니다."},
    {"type": "corporate_registry", "label": "법인등기부등본", "requirement": "법인 조건부", "notice": "법인 사업자만 해당합니다."},
    {"type": "seal_certificate", "label": "인감증명서", "requirement": "선택", "notice": "발급일로부터 3개월 이내본을 권장합니다."},
    {"type": "representative_id", "label": "대표자신분증", "requirement": "선택", "notice": "주민등록번호 뒷자리는 마스킹합니다."},
    {"type": "tax_agent_delegation", "label": "세무대리인위임장", "requirement": "선택", "notice": "세무대리인 수임 동의 서류입니다."},
    {"type": "mail_order_report", "label": "통신판매업신고증", "requirement": "선택", "notice": "온라인 판매 시 해당합니다."},
    {"type": "other", "label": "기타", "requirement": "선택", "notice": "서류 이름을 메모에 남깁니다."},
]
BUSINESS_DOCUMENT_TYPE_CODES = {item["type"] for item in BUSINESS_DOCUMENT_TYPES}
BUSINESS_DOCUMENT_REQUIRED_TYPE = "business_registration"
BUSINESS_DOCUMENT_EXPIRY_WARNING_DAYS = 30
BUSINESS_DOCUMENT_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png", ".webp", ".heic", ".tif", ".tiff", ".hwp", ".doc", ".docx"}
ONBOARDING_DOCUMENT_EXTENSIONS = set(BUSINESS_DOCUMENT_EXTENSIONS)
BUSINESS_DOCUMENT_MEMO_MAX = 1000
BUSINESS_DOCUMENT_TABLE = "yeoljeong_business_documents"


def list_business_document_types() -> list[dict[str, str]]:
    return BUSINESS_DOCUMENT_TYPES


def _business_document_meta(document_type: str) -> dict[str, str]:
    code = str(document_type or "").strip()
    meta = next((item for item in BUSINESS_DOCUMENT_TYPES if item["type"] == code), None)
    if not meta:
        raise HTTPException(status_code=400, detail="지원하지 않는 서류 종류입니다")
    return meta


def _business_document_date(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{label}은 YYYY-MM-DD 형식이어야 합니다") from None


def _business_document_dates(issue_date: Any, expires_at: Any) -> tuple[str, str]:
    issued = _business_document_date(issue_date, "발급일")
    expires = _business_document_date(expires_at, "만료일")
    if issued and expires and expires < issued:
        raise HTTPException(status_code=400, detail="만료일이 발급일보다 빠릅니다")
    return issued, expires


def _business_document_memo(value: Any) -> str:
    memo = str(value or "").strip()
    if len(memo) > BUSINESS_DOCUMENT_MEMO_MAX:
        raise HTTPException(status_code=400, detail=f"메모는 {BUSINESS_DOCUMENT_MEMO_MAX}자 이하여야 합니다")
    return memo


def _business_document_scope(business_id: Any, user: dict[str, Any]) -> tuple[str, str]:
    """관리자 + 테넌트 + 사업자 소속을 코드에서 강제한다. SQL WHERE 에도 같은 조건이 들어간다."""
    tenant_id = _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="사업자 서류는 관리자만 다룰 수 있습니다")
    normalized = str(business_id or "").strip()
    if not normalized:
        raise HTTPException(status_code=400, detail="사업자를 선택하십시오")
    if _db_available():
        matched = _run_db(_db_business_tenant_matches(normalized, tenant_id))
        if matched is None:
            raise HTTPException(status_code=503, detail="사업자 소속을 확인할 수 없습니다")
        if not matched:
            raise HTTPException(status_code=403, detail="테넌트에 귀속되지 않은 사업자입니다")
        return tenant_id, normalized
    # 파일 모드의 사업자 목록은 레거시 설정 파일뿐이다 — 테넌트 매핑이 없으니 신규 테넌트에는 닫는다.
    if not _is_legacy_caller(user):
        raise HTTPException(status_code=403, detail="테넌트에 귀속되지 않은 사업자입니다")
    known = {str(item.get("id") or "") for item in get_settings(user)["settings"].get("businesses") or []}
    if normalized not in known:
        raise HTTPException(status_code=403, detail="테넌트에 귀속되지 않은 사업자입니다")
    return tenant_id, normalized


def _business_document_relpath(tenant_id: str, document_id: str, suffix: str) -> Path:
    # 계약서 PDF 와 같은 루트(OBYS_UPLOAD_ROOT)·같은 <tenant>/<종류>/ 배치, 파일명은 입사서류처럼 <id><ext>.
    return Path(str(UUID(tenant_id))) / "business_documents" / f"{document_id}{suffix}"


def _business_document_file(record: dict[str, Any]) -> Path | None:
    relative = str(record.get("stored_path") or "")
    if not relative:
        return None
    root = _contract_pdf_root().resolve()
    path = (root / relative).resolve()
    if root not in path.parents or not path.is_file():
        return None
    return path


def _business_document_view(record: dict[str, Any], today: date | None = None) -> dict[str, Any]:
    row = dict(record)
    row.pop("stored_path", None)
    meta = next((item for item in BUSINESS_DOCUMENT_TYPES if item["type"] == row.get("document_type")), None)
    row["document_label"] = (meta or {}).get("label") or row.get("document_label") or "기타"
    row["requirement"] = (meta or {}).get("requirement") or "선택"
    row["status_label"] = {"current": "최신", "superseded": "이전본", "deleted": "삭제"}.get(str(row.get("status") or ""), "")
    row.update(_document_expiry_fields(row.get("expires_at"), BUSINESS_DOCUMENT_EXPIRY_WARNING_DAYS, today))
    return row


def _business_document_restatus(rows: list[dict[str, Any]], tenant_id: str, business_id: str, document_types: set[str]) -> None:
    """(사업자, 종류)마다 삭제되지 않은 최신 1건만 current, 나머지는 superseded."""
    for document_type in document_types:
        group = [
            row for row in rows
            if str(row.get("tenant_id") or "") == tenant_id
            and str(row.get("business_id") or "") == business_id
            and str(row.get("document_type") or "") == document_type
            and not row.get("deleted_at")
        ]
        group.sort(key=lambda row: (str(row.get("uploaded_at") or ""), str(row.get("id") or "")), reverse=True)
        for index, row in enumerate(group):
            row["status"] = "current" if index == 0 else "superseded"


_BUSINESS_DOCUMENT_COLUMNS = (
    "id, tenant_id, business_id, document_type, document_label, original_filename, content_type, stored_path, "
    "sha256, byte_size, issue_date, expires_at, memo, status, uploaded_by, uploaded_at, updated_at, deleted_at"
)


def _db_business_document_record(row: Any) -> dict[str, Any]:
    item = dict(row)
    return {
        **item,
        "id": str(item.get("id") or ""),
        "tenant_id": str(item.get("tenant_id") or ""),
        "issue_date": item["issue_date"].isoformat() if item.get("issue_date") else "",
        "expires_at": item["expires_at"].isoformat() if item.get("expires_at") else "",
        "byte_size": int(item.get("byte_size") or 0),
        "uploaded_at": _iso(item.get("uploaded_at")),
        "updated_at": _iso(item.get("updated_at")),
        "deleted_at": _iso(item.get("deleted_at")) if item.get("deleted_at") else "",
    }


async def _db_business_documents_restatus(conn: Any, tenant_id: UUID, business_id: str, document_type: str) -> None:
    # 두 단계로 나눈다. 한 문장으로 current 를 옮기면 부분 유일 인덱스가 행 단위로 검사돼 중간에 충돌한다.
    await conn.execute(
        f"UPDATE {BUSINESS_DOCUMENT_TABLE} SET status = 'superseded' "
        "WHERE tenant_id = $1 AND business_id = $2 AND document_type = $3 AND deleted_at IS NULL AND status <> 'superseded'",
        tenant_id, business_id, document_type,
    )
    await conn.execute(
        f"UPDATE {BUSINESS_DOCUMENT_TABLE} SET status = 'current' WHERE id = ("
        f"SELECT l.id FROM {BUSINESS_DOCUMENT_TABLE} l "
        "WHERE l.tenant_id = $1 AND l.business_id = $2 AND l.document_type = $3 AND l.deleted_at IS NULL "
        "ORDER BY l.uploaded_at DESC, l.id DESC LIMIT 1)",
        tenant_id, business_id, document_type,
    )


async def _db_business_documents_fetch(tenant_id: str, business_id: str | None) -> list[dict[str, Any]] | None:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        if not await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{BUSINESS_DOCUMENT_TABLE}"):
            return None
        rows = await conn.fetch(
            f"SELECT {_BUSINESS_DOCUMENT_COLUMNS} FROM {BUSINESS_DOCUMENT_TABLE} d "
            "WHERE d.tenant_id = $1 AND d.deleted_at IS NULL AND ($2::text IS NULL OR d.business_id = $2) "
            "AND EXISTS (SELECT 1 FROM yeoljeong_business_tenant_mapping m "
            "WHERE m.business_id = d.business_id AND m.tenant_id = d.tenant_id) "
            "ORDER BY d.uploaded_at DESC, d.id DESC",
            UUID(tenant_id), business_id,
        )
        return [_db_business_document_record(row) for row in rows]
    finally:
        await conn.close()


async def _db_business_document_get(tenant_id: str, document_id: str) -> dict[str, Any] | None | bool:
    """테넌트 안의 행을 돌려준다. 없으면 None, 다른 테넌트 행이면 False."""
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        row = await conn.fetchrow(
            f"SELECT {_BUSINESS_DOCUMENT_COLUMNS} FROM {BUSINESS_DOCUMENT_TABLE} WHERE id = $1 AND deleted_at IS NULL",
            UUID(document_id),
        )
        if not row:
            return None
        if str(row["tenant_id"]) != tenant_id:
            return False
        return _db_business_document_record(row)
    finally:
        await conn.close()


async def _db_business_document_insert(record: dict[str, Any]) -> bool:
    import asyncpg

    tenant_id = UUID(record["tenant_id"])
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        async with conn.transaction():
            # 같은 사업자에 대한 동시 업로드가 current 를 둘 만들지 않게 직렬화한다.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"{tenant_id}|{record['business_id']}")
            await conn.execute(
                f"INSERT INTO {BUSINESS_DOCUMENT_TABLE} ({_BUSINESS_DOCUMENT_COLUMNS}) VALUES "
                "($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::date, $12::date, $13, $14, $15, "
                "$16::timestamptz, $17::timestamptz, NULL)",
                UUID(record["id"]), tenant_id, record["business_id"], record["document_type"], record["document_label"],
                record["original_filename"], record["content_type"], record["stored_path"], record["sha256"],
                int(record["byte_size"]), _pg_date(record.get("issue_date")), _pg_date(record.get("expires_at")),
                record["memo"], "superseded", record["uploaded_by"],
                _pg_ts(record["uploaded_at"]), _pg_ts(record["updated_at"]),
            )
            await _db_business_documents_restatus(conn, tenant_id, record["business_id"], record["document_type"])
        return True
    finally:
        await conn.close()


async def _db_business_document_update(record: dict[str, Any], previous_type: str) -> bool:
    import asyncpg

    tenant_id = UUID(record["tenant_id"])
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"{tenant_id}|{record['business_id']}")
            # 파일 관련 열(stored_path·sha256·byte_size·original_filename)은 여기서 바꾸지 않는다.
            result = await conn.execute(
                f"UPDATE {BUSINESS_DOCUMENT_TABLE} SET document_type = $4, document_label = $5, issue_date = $6::date, "
                "expires_at = $7::date, memo = $8, updated_at = $9::timestamptz, status = 'superseded' "
                "WHERE id = $1 AND tenant_id = $2 AND business_id = $3 AND deleted_at IS NULL",
                UUID(record["id"]), tenant_id, record["business_id"], record["document_type"], record["document_label"],
                _pg_date(record.get("issue_date")), _pg_date(record.get("expires_at")), record["memo"],
                _pg_ts(record["updated_at"]),
            )
            if not result.endswith(" 1"):
                return False
            # 위에서 잠시 superseded 로 내렸다. 두 종류 모두 최신 1건을 다시 current 로 세운다.
            for document_type in {previous_type, record["document_type"]}:
                await _db_business_documents_restatus(conn, tenant_id, record["business_id"], document_type)
        return True
    finally:
        await conn.close()


async def _db_business_document_soft_delete(record: dict[str, Any], deleted_at: str) -> bool:
    import asyncpg

    tenant_id = UUID(record["tenant_id"])
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"{tenant_id}|{record['business_id']}")
            result = await conn.execute(
                f"UPDATE {BUSINESS_DOCUMENT_TABLE} SET deleted_at = $4::timestamptz, updated_at = $4::timestamptz, "
                "status = 'deleted' WHERE id = $1 AND tenant_id = $2 AND business_id = $3 AND deleted_at IS NULL",
                UUID(record["id"]), tenant_id, record["business_id"], _pg_ts(deleted_at),
            )
            if not result.endswith(" 1"):
                return False
            # 현행본을 지우면 바로 앞 리비전이 다시 현행이 된다.
            await _db_business_documents_restatus(conn, tenant_id, record["business_id"], record["document_type"])
        return True
    finally:
        await conn.close()


def _pg_date(value: Any) -> date | None:
    text = str(value or "").strip()
    return date.fromisoformat(text[:10]) if text else None


def _business_document_rows(tenant_id: str, business_id: str | None) -> list[dict[str, Any]]:
    if _db_available():
        rows = _run_db(_db_business_documents_fetch(tenant_id, business_id))
        if rows is None:
            raise HTTPException(status_code=503, detail="사업자 서류 저장소를 읽을 수 없습니다")
        return rows
    return [
        row for row in _read_file_rows("business_documents")
        if str(row.get("tenant_id") or "") == tenant_id
        and not row.get("deleted_at")
        and (business_id is None or str(row.get("business_id") or "") == business_id)
    ]


def _business_document_record(document_id: str, user: dict[str, Any]) -> dict[str, Any]:
    """문서 1건을 찾아 테넌트·관리자·사업자 소속을 다시 확인한다."""
    tenant_id = _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="사업자 서류는 관리자만 다룰 수 있습니다")
    try:
        normalized_id = str(UUID(str(document_id)))
    except (TypeError, ValueError, AttributeError):
        raise HTTPException(status_code=404, detail="사업자 서류를 찾을 수 없습니다") from None
    if _db_available():
        found = _run_db(_db_business_document_get(tenant_id, normalized_id))
    else:
        row = next(
            (item for item in _read_file_rows("business_documents")
             if str(item.get("id") or "") == normalized_id and not item.get("deleted_at")),
            None,
        )
        found = None if row is None else (row if str(row.get("tenant_id") or "") == tenant_id else False)
    if found is False:
        raise HTTPException(status_code=403, detail="다른 테넌트의 사업자 서류입니다")
    if not found:
        raise HTTPException(status_code=404, detail="사업자 서류를 찾을 수 없습니다")
    _business_document_scope(found.get("business_id"), user)
    return found


def _business_document_summary(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    summary: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = summary.setdefault(str(row.get("business_id") or ""), {"count": 0, "has_required": False, "expiring": 0, "expired": 0})
        item["count"] += 1
        if row.get("status") != "current":
            continue
        if row.get("document_type") == BUSINESS_DOCUMENT_REQUIRED_TYPE:
            item["has_required"] = True
        if row.get("expiry_status") == "expiring":
            item["expiring"] += 1
        elif row.get("expiry_status") == "expired":
            item["expired"] += 1
    for item in summary.values():
        item["needs_documents"] = not item["has_required"]
    return summary


def list_business_documents(user: dict[str, Any], business_id: str | None = None) -> dict[str, Any]:
    tenant_id = _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="사업자 서류는 관리자만 조회할 수 있습니다")
    scoped = _business_document_scope(business_id, user)[1] if str(business_id or "").strip() else None
    rows = _business_document_rows(tenant_id, scoped)
    if scoped is None and not _db_available():
        # 파일 모드는 테넌트-사업자 매핑 표가 없으므로 설정에 등록된 사업자만 보여준다.
        known = {str(item.get("id") or "") for item in get_settings(user)["settings"].get("businesses") or []}
        rows = [row for row in rows if str(row.get("business_id") or "") in known]
    today = datetime.now(KST).date()
    documents = sorted(
        (_business_document_view(row, today) for row in rows),
        key=lambda row: (str(row.get("uploaded_at") or ""), str(row.get("id") or "")),
        reverse=True,
    )
    return {
        "documents": documents,
        "document_types": BUSINESS_DOCUMENT_TYPES,
        "required_document_type": BUSINESS_DOCUMENT_REQUIRED_TYPE,
        "summary": _business_document_summary(documents),
    }


def save_business_document(
    *,
    business_id: str,
    document_type: str,
    issue_date: str,
    expires_at: str,
    memo: str,
    filename: str,
    content_type: str,
    data: bytes,
    user: dict[str, Any],
) -> dict[str, Any]:
    tenant_id, normalized_business = _business_document_scope(business_id, user)
    meta = _business_document_meta(document_type)
    issued, expires = _business_document_dates(issue_date, expires_at)
    clean_memo = _business_document_memo(memo)
    if not data:
        raise HTTPException(status_code=400, detail="빈 파일은 등록할 수 없습니다")
    if len(data) > _business_document_upload_limit():
        raise HTTPException(status_code=413, detail="파일은 10MB 이하여야 합니다")
    original = _safe_filename(filename or "document.bin")
    suffix = Path(original).suffix.lower()
    if suffix not in BUSINESS_DOCUMENT_EXTENSIONS:
        raise HTTPException(status_code=400, detail="PDF·이미지·한글/워드 문서만 등록할 수 있습니다")
    mime = _normalize_document_mime(content_type, original)
    document_id = str(uuid4())
    relative = _business_document_relpath(tenant_id, document_id, suffix)
    path = _contract_pdf_root() / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    now = _now()
    record = {
        "id": document_id,
        "tenant_id": tenant_id,
        "business_id": normalized_business,
        "document_type": meta["type"],
        "document_label": meta["label"],
        "original_filename": original,
        "content_type": mime,
        "stored_path": str(relative),
        "sha256": hashlib.sha256(data).hexdigest(),
        "byte_size": len(data),
        "issue_date": issued,
        "expires_at": expires,
        "memo": clean_memo,
        "status": "current",
        "uploaded_by": _email(user),
        "uploaded_at": now,
        "updated_at": now,
        "deleted_at": "",
    }
    if _db_available():
        if not _run_db(_db_business_document_insert(record)):
            # 메타를 못 남긴 원본은 고아가 된다 — 지우고 실패를 그대로 올린다(거짓 성공 금지).
            path.unlink(missing_ok=True)
            raise HTTPException(status_code=503, detail="사업자 서류를 저장하지 못했습니다")
    else:
        rows = _read_file_rows("business_documents")
        rows.insert(0, record)
        _business_document_restatus(rows, tenant_id, normalized_business, {meta["type"]})
        _write_file_rows("business_documents", rows)
    stored = next(
        (row for row in _business_document_rows(tenant_id, normalized_business) if str(row.get("id")) == document_id),
        record,
    )
    return _business_document_view(stored)


def _business_document_upload_limit() -> int:
    # 업로드 상한의 원본은 obys_upload_service.MAX_BYTES(10MB) — API 의 _read_limited_upload 와 같은 값.
    from app.services.obys_upload_service import MAX_BYTES

    return MAX_BYTES


def update_business_document(document_id: str, payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    record = _business_document_record(document_id, user)
    tenant_id = str(record["tenant_id"])
    previous_type = str(record.get("document_type") or "")
    updated = dict(record)
    if "document_type" in payload and payload["document_type"] is not None:
        meta = _business_document_meta(payload["document_type"])
        updated["document_type"], updated["document_label"] = meta["type"], meta["label"]
    issued, expires = _business_document_dates(
        payload["issue_date"] if payload.get("issue_date") is not None else record.get("issue_date"),
        payload["expires_at"] if payload.get("expires_at") is not None else record.get("expires_at"),
    )
    updated["issue_date"], updated["expires_at"] = issued, expires
    if payload.get("memo") is not None:
        updated["memo"] = _business_document_memo(payload["memo"])
    updated["updated_at"] = _now()
    if _db_available():
        if not _run_db(_db_business_document_update(updated, previous_type)):
            raise HTTPException(status_code=503, detail="사업자 서류를 수정하지 못했습니다")
    else:
        rows = _read_file_rows("business_documents")
        target = next(
            (row for row in rows if str(row.get("id")) == str(record["id"])
             and str(row.get("tenant_id") or "") == tenant_id
             and str(row.get("business_id") or "") == str(record["business_id"])
             and not row.get("deleted_at")),
            None,
        )
        if target is None:
            raise HTTPException(status_code=404, detail="사업자 서류를 찾을 수 없습니다")
        for key in ("document_type", "document_label", "issue_date", "expires_at", "memo", "updated_at"):
            target[key] = updated[key]
        _business_document_restatus(rows, tenant_id, str(record["business_id"]), {previous_type, updated["document_type"]})
        _write_file_rows("business_documents", rows)
    return _business_document_view(_business_document_record(str(record["id"]), user))


def delete_business_document(document_id: str, user: dict[str, Any]) -> None:
    """soft delete 만 한다. 행과 원본 파일은 남는다."""
    record = _business_document_record(document_id, user)
    tenant_id = str(record["tenant_id"])
    now = _now()
    if _db_available():
        if not _run_db(_db_business_document_soft_delete(record, now)):
            raise HTTPException(status_code=503, detail="사업자 서류를 삭제하지 못했습니다")
        return
    rows = _read_file_rows("business_documents")
    target = next(
        (row for row in rows if str(row.get("id")) == str(record["id"])
         and str(row.get("tenant_id") or "") == tenant_id
         and str(row.get("business_id") or "") == str(record["business_id"])
         and not row.get("deleted_at")),
        None,
    )
    if target is None:
        raise HTTPException(status_code=404, detail="사업자 서류를 찾을 수 없습니다")
    target["deleted_at"] = now
    target["updated_at"] = now
    target["status"] = "deleted"
    _business_document_restatus(rows, tenant_id, str(record["business_id"]), {str(record.get("document_type") or "")})
    _write_file_rows("business_documents", rows)


def get_business_document_file(document_id: str, user: dict[str, Any]) -> tuple[dict[str, Any], Path]:
    record = _business_document_record(document_id, user)
    path = _business_document_file(record)
    if path is None:
        raise HTTPException(status_code=404, detail="사업자 서류 원본 파일이 없습니다")
    if hashlib.sha256(path.read_bytes()).hexdigest() != str(record.get("sha256") or ""):
        logger.error("business document hash mismatch: document=%s", record.get("id"))
        raise HTTPException(status_code=409, detail="사업자 서류 원본이 등록 당시와 다릅니다")
    return record, path


def _contract_business(
    payload: dict[str, Any],
    employee: dict[str, Any] | None,
    user: dict[str, Any] | None = None,
) -> tuple[str, str]:
    employee = employee or {}
    employee_branch = BRANCH_ALIASES.get(str(employee.get("branch") or "").strip(), str(employee.get("branch") or "").strip())
    employee_business_id = _record_business_id(employee)
    branch = BRANCH_ALIASES.get(
        str(payload.get("branch") or employee_branch or "").strip(),
        str(payload.get("branch") or employee_branch or "").strip(),
    )
    business_id = str(payload.get("business_id") or payload.get("businessId") or BUSINESS_BY_BRANCH.get(branch) or employee_business_id).strip()
    if branch == OFFICE_WORKPLACE:
        office_view = _business_workplaces(business_id) if business_id else None
        if not office_view or OFFICE_WORKPLACE not in office_view["workplaces"]:
            raise HTTPException(status_code=400, detail="계약서의 사업자와 지점 연결이 일치하지 않습니다")
    elif (
        branch
        and business_id
        and business_id not in CANONICAL_BUSINESS_IDS
        and user is not None
        and not _is_legacy_caller(user)
        and _db_available()
    ):
        # 신규 테넌트의 DB 등록 사업자: 지점은 DB 의 활성 지점이어야 한다. 소유 테넌트 확인은 save_contract 가 먼저 한다.
        view = _business_workplaces(business_id)
        if not view or branch not in view["workplaces"]:
            raise HTTPException(status_code=400, detail="계약서의 사업자와 지점 연결이 일치하지 않습니다")
    elif branch and (business_id not in CANONICAL_BUSINESS_IDS or BUSINESS_BY_BRANCH.get(branch) != business_id):
        raise HTTPException(status_code=400, detail="계약서의 사업자와 지점 연결이 일치하지 않습니다")
    if employee and employee_business_id != business_id:
        raise HTTPException(status_code=400, detail="선택 직원은 해당 사업자 소속이 아닙니다")
    return business_id, branch


def _contract_bankbook_profile(employee: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """Select one current employment's latest bankbook; never combine accounts."""
    if str(employee.get("business_id") or _record_business_id(employee)) != _record_business_id(employee):
        return {"extract_status": "missing", "fields": {}}
    rows = [row for row in _read_hr("onboarding_documents", user)
            if row.get("document_type") == BANKBOOK_DOCUMENT_TYPE
            and str(row.get("employee_request_id") or "") == str(employee["id"])
            and _record_business_id(row) == _record_business_id(employee)
            and str(row.get("business_id") or _record_business_id(row)) == _record_business_id(employee)
            and not row.get("deleted_at")
            and row.get("status") in {"uploaded", "approved"}]
    rows.sort(key=lambda row: (str(row.get("uploaded_at") or ""), str(row.get("created_at") or ""), str(row.get("id") or "")), reverse=True)
    if not rows:
        return {"extract_status": "missing", "fields": {}}
    row = rows[0]
    _require_onboarding_business_scope(row, user)
    fields = row.get("extracted_fields") if isinstance(row.get("extracted_fields"), dict) else {}
    number = str(fields.get("bank_account_number") or "").strip()
    complete = (row.get("extract_status") in {None, "", "extracted"}
                and all(fields.get(key) for key in ("bank_name", "bank_account_holder"))
                and bool(re.fullmatch(r"[0-9][0-9 -]*", number))
                and 8 <= len(re.sub(r"\D", "", number)) <= 20)
    return {"document_id": row["id"],
            "extract_status": "extracted" if complete else "needs_review",
            "last_attempt_failed": bool(row.get("extract_last_failed_at")),
            "fields": {**{key: fields.get(key, "") for key in ("bank_name", "bank_account_holder", "bank_account_number")},
                       "bank_account_masked": bankbook_extract.mask_account_number(number)}
            if complete and not row.get("extract_last_failed_at") else {}}


def contract_creation_reference(request_id: str, business_id: str, user: dict[str, Any]) -> dict[str, Any]:
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="계약서 작성 권한이 없습니다")
    employee = _find(_read_hr("employee_join_requests", user), request_id)
    if not employee or employee.get("status") != "approved" or _record_business_id(employee) != business_id:
        raise HTTPException(status_code=404, detail="승인된 계약 대상을 찾을 수 없습니다")
    if str(employee.get("business_id") or business_id) != business_id:
        raise HTTPException(status_code=404, detail="승인된 계약 대상을 찾을 수 없습니다")
    _require_business_for_tenant(business_id, user)
    _require_onboarding_business_scope(employee, user)
    return _contract_bankbook_profile(employee, user)


def _fill_contract_reference_data(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    result = dict(payload)
    request_id = str(result.get("employee_request_id") or result.get("employeeRequestId") or "").strip()
    employee = None
    if request_id:
        employee = _find(_read_hr("employee_join_requests", user), request_id)
        if not employee or str(employee.get("status") or "").lower() != "approved":
            raise HTTPException(status_code=400, detail="승인된 가입 직원만 계약서에 선택할 수 있습니다")

    business_id, branch = _contract_business(result, employee, user)
    result["business_id"] = business_id
    result["branch"] = branch
    if employee:
        document_profile = _employee_onboarding_profile(
            _read_hr("onboarding_documents", user),
            employee_email=str(employee.get("email") or ""),
            employee_request_id=request_id,
            business_id=business_id,
        )
        # Account fields must originate from the same current document as the editor.
        for key in (*ONBOARDING_PROFILE_PRIVATE_FIELDS, "bank_name", "bank_account_holder", "bank_account_masked"):
            document_profile.pop(key, None)
        bank = _contract_bankbook_profile(employee, user)["fields"]
        # A different explicit account identifies another account; names alone do not.
        manual_number = str(_contract_payload_value(result, "bank_account_number", "bankAccountNumber") or "").strip()
        if manual_number and re.sub(r"\D", "", manual_number) != re.sub(r"\D", "", str(bank.get("bank_account_number") or "")):
            bank = {}
        current_mask = str(_contract_payload_value(result, "bank_account_masked", "bankAccountMasked") or "").strip()
        if current_mask and bank.get("bank_account_number") and not bankbook_extract.account_matches_masked(bank["bank_account_number"], current_mask):
            bank = {}
        document_profile.update(bank)
        if bank.get("bank_account_number"):
            document_profile["bank_account_masked"] = bankbook_extract.mask_account_number(bank["bank_account_number"])
        employee_defaults = {
            "employee_request_id": request_id,
            "employee_name": employee.get("name") or "",
            "employee_email": employee.get("email") or "",
            "employee_address": employee.get("address") or document_profile.get("address") or "",
            "employee_phone": employee.get("phone") or "",
            "employee_birth_date": employee.get("birth_date") or document_profile.get("birth_date") or "",
            "employee_nationality": employee.get("nationality") or document_profile.get("nationality") or "대한민국",
            "bank_name": document_profile.get("bank_name") or "",
            "bank_account_holder": document_profile.get("bank_account_holder") or "",
            "bank_account_masked": document_profile.get("bank_account_masked") or "",
            "health_certificate_issue_date": document_profile.get("health_certificate_issue_date") or "",
            "health_certificate_valid_until": document_profile.get("health_certificate_valid_until") or "",
            "onboarding_document_summary": document_profile.get("onboarding_document_summary") or "",
        }
        for key, value in employee_defaults.items():
            camel_key = key.split("_")[0] + "".join(part.title() for part in key.split("_")[1:])
            if not str(_contract_payload_value(result, key, camel_key) or "").strip() and value:
                result[key] = value
        profile_number = str(document_profile.get("bank_account_number") or "").strip()
        if profile_number and not _contract_account_number(result):
            current_masked = str(_contract_payload_value(result, "bank_account_masked", "bankAccountMasked") or "").strip()
            # 이미 다른 계좌의 마스킹 값이 적혀 있으면(관리자가 직접 입력) 서류의 번호로 덮지 않는다.
            if not current_masked or bankbook_extract.account_matches_masked(profile_number, current_masked):
                result["bank_account_number"] = profile_number

    settings = get_settings(user).get("settings") or {}
    businesses = settings.get("businesses") if isinstance(settings.get("businesses"), list) else []
    business = next((item for item in businesses if item.get("id") == business_id), None)
    if not business:
        business = next((item for item in CANONICAL_BUSINESSES if item.get("id") == business_id), {})
    business_defaults = {
        "employer_name": business.get("name") or "",
        "employer_registration_no": business.get("registrationNo") or "",
        "employer_representative": business.get("representative") or "",
        "employer_address": business.get("address") or "",
        "employer_phone": business.get("phone") or "",
        # 사무실형 사업자는 별도 근무지가 없으므로 근무장소 기본값을 사업장 주소로 둔다(없으면 '사무실').
        "workplace": (business.get("address") or branch) if branch == OFFICE_WORKPLACE else branch,
    }
    for key, value in business_defaults.items():
        if not str(result.get(key) or "").strip() and value:
            result[key] = value
    return result


def _contract_payload_value(payload: dict[str, Any], snake_key: str, camel_key: str = "") -> Any:
    value = payload.get(snake_key)
    if value is None and camel_key:
        value = payload.get(camel_key)
    return value


MIN_WAGE_2026 = 10320


def _monthly_paid_hours(weekly_hours: float) -> float:
    """주 소정근로시간에서 월 유급환산시간(주휴 포함)을 구한다."""
    return (weekly_hours + min(8, weekly_hours / 5)) * 365 / 7 / 12


def _probation_wage_rate(payload: dict[str, Any]) -> float | None:
    """수습기간 임금 감액률(%). 감액이 없으면 None 을 돌려준다.

    명시 필드(probation_wage_rate)를 먼저 보고, 없으면 수습기간 자유기재
    문구에서 '90%' 같은 표기를 읽는다. 프런트에 숫자 입력칸이 생기기 전에도
    최저임금 미만 감액이 저장되지 않게 하기 위함이다.
    """
    raw = _contract_payload_value(payload, "probation_wage_rate", "probationWageRate")
    rate: float | None = None
    if raw is not None and str(raw).strip() != "":
        try:
            rate = float(str(raw).strip().rstrip("%"))
        except ValueError:
            raise HTTPException(status_code=400, detail="수습기간 임금 감액률은 숫자로 입력하십시오")
    else:
        text = str(_contract_payload_value(payload, "probation_period", "probationPeriod") or "")
        match = re.search(r"(\d{1,3}(?:\.\d+)?)\s*%", text)
        if match:
            rate = float(match.group(1))
    if rate is None:
        return None
    if rate <= 0 or rate > 100:
        raise HTTPException(
            status_code=400,
            detail="수습기간 임금 감액률은 0 초과 100 이하로 입력하십시오",
        )
    if rate >= 100:
        return None
    return rate


def _missing_contract_value(value: Any) -> bool:
    return str(value or "").strip() in {"", "-", "미등록", "기초등록 필요"}


def freelancer_fee_basis(contract_type: Any, wage_type: Any, fee_basis: Any = None) -> str:
    """프리랜서 용역비 산정 기준(lump/hourly/daily/monthly). 프리랜서가 아니면 빈 문자열.

    fee_basis 가 없던 옛 계약은 wage_type 으로 해석한다: hourly → 시급, 그 밖에는 건별. 저장된 계약은 바꾸지 않고 읽을 때만 해석한다.
    """
    if str(contract_type or "").strip() != "freelancer":
        return ""
    basis = str(fee_basis or "").strip()
    if basis in FREELANCER_FEE_BASES:
        return basis
    return "hourly" if str(wage_type or "").strip() == "hourly" else "lump"


def freelancer_fee_warnings(contract_type: Any, wage_type: Any, fee_basis: Any, wage: Any) -> list[str]:
    """비차단 경고. 시급 용역비가 최저임금보다 낮으면 근로자로 판정될 때 최저임금 미달이 된다."""
    if freelancer_fee_basis(contract_type, wage_type, fee_basis) != "hourly":
        return []
    amount = _employment_amount(wage)
    if amount is not None and 0 < amount < MIN_WAGE_2026:
        return [f"시급 {amount:,}원은 2026년 최저임금 {MIN_WAGE_2026:,}원보다 낮습니다 — 근로자로 판정되면 최저임금 미달이 됩니다"]
    return []


def freelancer_labor_risk_notice(contract_type: Any, wage_type: Any, fee_basis: Any = None, work_pattern: Any = None) -> str:
    """프리랜서인데 시급·일급이거나 근무 요일이 정해져 있으면 근로자성 경고 문구. 막지 않고 숨기지 않는다."""
    basis = freelancer_fee_basis(contract_type, wage_type, fee_basis)
    if not basis:
        return ""
    weekdays = work_pattern.get("weekdays") if isinstance(work_pattern, dict) else None
    return FREELANCER_LABOR_RISK_NOTICE if basis in FREELANCER_ATTENDANCE_FEE_BASES or weekdays else ""


def _normalize_freelancer_fee_structure(payload: dict[str, Any]) -> dict[str, Any]:
    """저장 직전 정규화: 프리랜서는 wage_type=case_fee + fee_basis + fee_rate(=wage). 그 밖의 계약은 두 필드를 지운다.

    옛 구조(wage_type=hourly)의 서명 전 초안을 다시 저장할 때만 새 구조로 바뀐다. 서명 완료 계약은 save_contract 가 막는다.
    """
    result = dict(payload)
    contract_type = str(_contract_payload_value(result, "contract_type", "contractType") or "").strip()
    raw_basis = _contract_payload_value(result, "fee_basis", "feeBasis")
    raw_rate = _contract_payload_value(result, "fee_rate", "feeRate")
    for key in ("feeBasis", "feeRate", "fee_basis", "fee_rate"):
        result.pop(key, None)
    if contract_type != "freelancer":
        return result
    wage_type = str(_contract_payload_value(result, "wage_type", "wageType") or "").strip()
    if str(raw_basis or "").strip() and str(raw_basis).strip() not in FREELANCER_FEE_BASES:
        raise HTTPException(status_code=400, detail="용역비 산정 기준은 건별·시급·일급·월정액 중에서 고르십시오")
    basis = freelancer_fee_basis(contract_type, wage_type, raw_basis)
    if str(raw_basis or "").strip() and wage_type == "hourly" and basis != "hourly":
        raise HTTPException(status_code=400, detail="용역비 산정 기준과 임금 산정 방식이 맞지 않습니다")
    wage = _employment_amount(result.get("wage"))
    rate = _employment_amount(raw_rate)
    if rate is not None and rate > 0 and wage is not None and wage > 0 and rate != wage:
        raise HTTPException(status_code=400, detail="용역비 단가(fee_rate)와 확정 용역비(wage)가 서로 다릅니다")
    if (wage is None or wage <= 0) and rate is not None and rate > 0:
        wage = rate
        result["wage"] = rate
    result.pop("wageType", None)
    result["wage_type"] = "case_fee"
    result["fee_basis"] = basis
    result["fee_rate"] = wage if wage is not None and wage > 0 else 0
    return result


def _validate_contract_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate legal/operational invariants before a contract is persisted."""
    result = dict(payload)
    contract_type = str(_contract_payload_value(result, "contract_type", "contractType") or "").strip()
    if contract_type not in VALID_CONTRACT_TYPES:
        raise HTTPException(status_code=400, detail="지원하지 않는 계약 유형입니다")

    employee_name = str(_contract_payload_value(result, "employee_name", "employeeName") or "").strip()
    employee_email = str(_contract_payload_value(result, "employee_email", "employeeEmail") or "").strip().lower()
    employee_request_id = str(_contract_payload_value(result, "employee_request_id", "employeeRequestId") or "").strip()
    business_id = str(_contract_payload_value(result, "business_id", "businessId") or "").strip()
    branch = str(result.get("branch") or "").strip()
    contract_date = str(_contract_payload_value(result, "contract_date", "contractDate") or "").strip()
    employee_address = str(_contract_payload_value(result, "employee_address", "employeeAddress") or "").strip()
    employee_phone = str(_contract_payload_value(result, "employee_phone", "employeePhone") or "").strip()
    employee_birth_date = str(_contract_payload_value(result, "employee_birth_date", "employeeBirthDate") or "").strip()

    missing: list[str] = []
    for label, value in (
        ("승인 직원", employee_request_id),
        ("직원명", employee_name),
        ("직원 이메일", employee_email),
        ("근로자 주소", employee_address),
        ("근로자 연락처", employee_phone),
        ("근로자 생년월일", employee_birth_date),
        ("사업자", business_id),
        ("근무 지점", branch),
        ("계약 작성일", contract_date),
        ("사용자 상호", _contract_payload_value(result, "employer_name", "employerName")),
        ("사업자등록번호", _contract_payload_value(result, "employer_registration_no", "employerRegistrationNo")),
        ("대표자", _contract_payload_value(result, "employer_representative", "employerRepresentative")),
        ("사용자 주소", _contract_payload_value(result, "employer_address", "employerAddress")),
    ):
        if _missing_contract_value(value):
            missing.append(label)

    if employee_email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", employee_email):
        raise HTTPException(status_code=400, detail="직원 이메일 형식이 올바르지 않습니다")
    if employee_phone and len(re.sub(r"\D", "", employee_phone)) < 9:
        raise HTTPException(status_code=400, detail="근로자 연락처 형식이 올바르지 않습니다")
    employer_registration_no = str(
        _contract_payload_value(result, "employer_registration_no", "employerRegistrationNo") or ""
    ).strip()
    if not _missing_contract_value(employer_registration_no) and not re.fullmatch(
        r"\d{3}-?\d{2}-?\d{5}", employer_registration_no
    ):
        raise HTTPException(status_code=400, detail="사업자등록번호 형식이 올바르지 않습니다")

    start_date = str(_contract_payload_value(result, "start_date", "startDate") or "").strip()
    end_date = str(_contract_payload_value(result, "end_date", "endDate") or "").strip()
    if contract_type in {"fixed_term", "daily"} and end_date:
        try:
            date.fromisoformat(end_date)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="계약 종료일 형식이 올바르지 않습니다") from exc
    if start_date and end_date and end_date < start_date:
        raise HTTPException(status_code=400, detail="계약 종료일은 입사일보다 빠를 수 없습니다")

    birth_date_value: date | None = None
    if employee_birth_date:
        try:
            birth_date_value = date.fromisoformat(employee_birth_date)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="근로자 생년월일 형식이 올바르지 않습니다") from exc
        reference_text = start_date or contract_date
        try:
            reference_date = date.fromisoformat(reference_text)
        except ValueError:
            reference_date = datetime.now(KST).date()
        if birth_date_value > reference_date:
            raise HTTPException(status_code=400, detail="근로자 생년월일은 계약일보다 늦을 수 없습니다")
        age = reference_date.year - birth_date_value.year - (
            (reference_date.month, reference_date.day) < (birth_date_value.month, birth_date_value.day)
        )
        if age < 18:
            for label, key, camel in (
                ("친권자/후견인 성명", "minor_guardian_name", "minorGuardianName"),
                ("친권자/후견인 연락처", "minor_guardian_phone", "minorGuardianPhone"),
            ):
                if _missing_contract_value(_contract_payload_value(result, key, camel)):
                    missing.append(label)
            consent = str(
                _contract_payload_value(result, "minor_guardian_consent", "minorGuardianConsent") or ""
            ).strip()
            if consent != "confirmed":
                missing.append("친권자/후견인 동의서 확인")

    employment_tax_type = str(
        _contract_payload_value(result, "employment_tax_type", "employmentTaxType") or ""
    ).strip()
    wage_type = str(_contract_payload_value(result, "wage_type", "wageType") or "").strip()
    try:
        wage = float(result.get("wage") or 0)
    except (TypeError, ValueError):
        wage = 0

    if contract_type in EMPLOYMENT_CONTRACT_TYPES:
        if employment_tax_type != "four_insurance":
            raise HTTPException(status_code=400, detail="근로계약서는 4대보험 가입 근로자 구분으로 작성해야 합니다")
        for label, key, camel in (
            ("입사일", "start_date", "startDate"),
            ("근무장소", "workplace", "workplace"),
            ("업무내용", "job_description", "jobDescription"),
            ("근무시간", "work_time", "workTime"),
            ("휴게시간", "rest_time", "restTime"),
            ("주 소정근로시간", "weekly_hours", "weeklyHours"),
            ("근무일/요일", "work_days", "workDays"),
            ("휴일/주휴", "holidays", "holidays"),
            ("급여지급일", "pay_date", "payDate"),
            ("지급방법", "pay_method", "payMethod"),
            ("임금 구성/공제", "wage_composition", "wageComposition"),
            ("연장·야간·휴일근로", "overtime_terms", "overtimeTerms"),
            ("연차/휴가/결근", "leave_terms", "leaveTerms"),
            ("4대보험/세무 처리", "insurance_terms", "insuranceTerms"),
        ):
            if _missing_contract_value(_contract_payload_value(result, key, camel)):
                missing.append(label)
        if contract_type in {"fixed_term", "daily"} and _missing_contract_value(
            _contract_payload_value(result, "end_date", "endDate")
        ):
            missing.append("계약 종료일")
        if contract_type == "daily" and wage_type != "daily":
            raise HTTPException(status_code=400, detail="일용 근로계약서는 일급으로 작성해야 합니다")
        if contract_type == "part_time" and _missing_contract_value(
            _contract_payload_value(result, "daily_work_schedule", "dailyWorkSchedule")
        ):
            missing.append("근로일별 근로시간")
        if wage_type not in {"hourly", "monthly", "daily"}:
            raise HTTPException(status_code=400, detail="근로계약서의 임금 산정 방식을 확인하십시오")
        if wage <= 0:
            missing.append("확정 임금")
        component_values = []
        for snake, camel in (
            ("base_salary", "baseSalary"),
            ("non_tax_meal_allowance", "nonTaxMealAllowance"),
            ("taxable_allowance", "taxableAllowance"),
        ):
            raw_value = _contract_payload_value(result, snake, camel)
            try:
                component_values.append(float(raw_value or 0))
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="급여 구성 금액을 숫자로 입력하십시오")
        base_salary, non_tax_meal, taxable_allowance = component_values
        component_total = base_salary + non_tax_meal + taxable_allowance
        if component_total and abs(component_total - wage) >= 1:
            raise HTTPException(status_code=400, detail="기본급·비과세 식대·기타 과세수당 합계가 월 총액과 일치해야 합니다")
        if non_tax_meal < 0 or non_tax_meal > 200000:
            raise HTTPException(status_code=400, detail="비과세 식대는 월 200,000원 이내로 입력하십시오")
        meal_provision = str(_contract_payload_value(result, "meal_provision", "mealProvision") or "").strip()
        if non_tax_meal > 0 and meal_provision != "cash_no_meal":
            raise HTTPException(status_code=400, detail="사용자가 식사를 제공하는 경우 현금 식대를 비과세로 분류할 수 없습니다")
        workplace_size = str(
            _contract_payload_value(result, "workplace_size_category", "workplaceSizeCategory") or ""
        ).strip()
        weekly_hours_text = str(_contract_payload_value(result, "weekly_hours", "weeklyHours") or "")
        weekly_match = re.search(r"주\s*(\d+)시간(?:\s*(\d+)분)?", weekly_hours_text)
        contract_date_year = contract_date[:4]
        if (
            contract_type == "regular"
            and workplace_size == "under_5"
            and weekly_match
            and base_salary > 0
            and contract_date_year == "2026"
        ):
            weekly_hours = float(weekly_match.group(1)) + float(weekly_match.group(2) or 0) / 60
            monthly_paid_hours = (weekly_hours + min(8, weekly_hours / 5)) * 365 / 7 / 12
            conservative_hourly = base_salary / monthly_paid_hours
            if conservative_hourly < 10320:
                raise HTTPException(
                    status_code=400,
                    detail=f"과세 기본급 기준 환산시급 {int(conservative_hourly):,}원은 2026년 최저임금 10,320원보다 낮습니다",
                )
        # 수습 감액은 감액 후 환산시급이 최저임금 이상일 때만 허용한다.
        # 최저임금법 제5조②(수습 감액 특례)는 단순노무 직종에 적용되지 않으므로,
        # 음식점에서 쓸 수 있는 것은 '계약임금을 낮추되 최저임금은 넘는' 경우뿐이다.
        probation_rate = _probation_wage_rate(result)
        if probation_rate is not None and weekly_match and base_salary > 0 and contract_date_year == "2026":
            probation_weekly = float(weekly_match.group(1)) + float(weekly_match.group(2) or 0) / 60
            probation_paid_hours = _monthly_paid_hours(probation_weekly)
            probation_hourly = (base_salary * probation_rate / 100) / probation_paid_hours
            if probation_hourly < MIN_WAGE_2026:
                min_base = math.ceil(MIN_WAGE_2026 * probation_paid_hours * 100 / probation_rate)
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"수습 {probation_rate:g}% 적용 시 환산시급 {int(probation_hourly):,}원으로 "
                        f"2026년 최저임금 {MIN_WAGE_2026:,}원에 미달합니다. "
                        f"이 감액률을 쓰려면 계약 월급이 최소 {min_base:,}원 이상이어야 합니다"
                    ),
                )
        foreign_worker = str(
            _contract_payload_value(result, "foreign_worker", "foreignWorker") or ""
        ).strip().lower() in {"true", "1", "yes"}
        if foreign_worker:
            for label, key, camel in (
                ("국적", "employee_nationality", "employeeNationality"),
                ("체류자격", "visa_status", "visaStatus"),
                ("외국인등록번호(마스킹)", "foreign_registration_no_masked", "foreignRegistrationNoMasked"),
            ):
                if _missing_contract_value(_contract_payload_value(result, key, camel)):
                    missing.append(label)
    elif contract_type == "freelancer":
        if employment_tax_type != "freelancer_33":
            raise HTTPException(status_code=400, detail="프리랜서 용역계약서는 3.3% 원천징수 구분으로 작성해야 합니다")
        if wage_type not in {"case_fee", "hourly"}:
            raise HTTPException(status_code=400, detail="프리랜서 용역계약서는 시급 또는 건별/용역비 방식으로 작성해야 합니다")
        raw_fee_basis = str(_contract_payload_value(result, "fee_basis", "feeBasis") or "").strip()
        if raw_fee_basis and raw_fee_basis not in FREELANCER_FEE_BASES:
            raise HTTPException(status_code=400, detail="용역비 산정 기준은 건별·시급·일급·월정액 중에서 고르십시오")
        if raw_fee_basis and wage_type == "hourly" and raw_fee_basis != "hourly":
            raise HTTPException(status_code=400, detail="용역비 산정 기준과 임금 산정 방식이 맞지 않습니다")
        fee_basis = freelancer_fee_basis(contract_type, wage_type, raw_fee_basis)
        for label, key, camel in (
            ("용역 시작일", "start_date", "startDate"),
            ("용역 업무범위/산출물", "freelancer_scope", "freelancerScope"),
            ("용역비 정산/해지", "freelancer_settlement_terms", "freelancerSettlementTerms"),
        ):
            if _missing_contract_value(_contract_payload_value(result, key, camel)):
                missing.append(label)
        if wage <= 0:
            missing.append(FREELANCER_FEE_MISSING_LABELS[fee_basis])

    if missing:
        unique_missing = list(dict.fromkeys(missing))
        raise HTTPException(status_code=400, detail=f"계약서 필수 입력값을 확인하십시오: {', '.join(unique_missing)}")
    return result


def _signed_contract_snapshot(contract: dict[str, Any]) -> tuple[dict[str, Any], str]:
    snapshot = {key: value for key, value in contract.items() if key not in CONTRACT_SNAPSHOT_EXCLUDED_FIELDS}
    encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return snapshot, hashlib.sha256(encoded).hexdigest()


def _mask_contract_account(value: Any) -> str:
    """계약서에는 계좌 원문을 남기지 않는다 — 이미 가려진 값('*' 포함)은 그대로, 숫자 8자리 이상 원문은 끝 4자리만 남긴다."""
    text = str(value or "").strip()
    digits = re.sub(r"\D", "", text)
    if not text or "*" in text or len(digits) < 8:
        return text
    keep_from = len(digits) - 4
    seen = 0
    out: list[str] = []
    for ch in text:
        if ch.isdigit():
            out.append(ch if seen >= keep_from else "*")
            seen += 1
        else:
            out.append(ch)
    return "".join(out)


def _contract_account_number(payload: dict[str, Any]) -> str:
    """계약 payload 의 전체 계좌번호(하이픈 포함 원형). 숫자·하이픈·공백 외 문자나 8~20자리를 벗어난 값은 400."""
    text = str(_contract_payload_value(payload, "bank_account_number", "bankAccountNumber") or "").strip()
    if not text:
        return ""
    digits = re.sub(r"\D", "", text)
    if not re.fullmatch(r"[0-9][0-9\- ]*", text) or not 8 <= len(digits) <= 20:
        raise HTTPException(status_code=400, detail="계좌번호는 숫자와 하이픈만 8~20자리로 입력하십시오")
    return text


def _contract_defaults(payload: dict[str, Any]) -> dict[str, Any]:
    now = _now()
    contract_id = str(payload.get("id") or uuid4())
    employee_email = str(payload.get("employee_email") or payload.get("employeeEmail") or "").strip().lower()
    contract_type = str(payload.get("contract_type") or payload.get("contractType") or "part_time")
    meta = CONTRACT_TEMPLATE_META.get(contract_type, CONTRACT_TEMPLATE_META["default"])
    contract = {
        **payload,
        "id": contract_id,
        "contract_type": contract_type,
        "document_kind": str(payload.get("document_kind") or payload.get("documentKind") or meta["document_kind"]),
        "template_version": str(payload.get("template_version") or payload.get("templateVersion") or meta["template_version"]),
        "print_title": str(payload.get("print_title") or payload.get("printTitle") or meta["print_title"]),
        "employee_email": employee_email,
        "employee_email_masked": _mask_email(employee_email),
        "employee_name": str(payload.get("employee_name") or payload.get("employeeName") or "").strip(),
        "status": str(payload.get("status") or "draft"),
        "created_at": payload.get("created_at") or now,
        "updated_at": now,
    }
    for account_key in ("bank_account_masked", "bankAccountMasked"):
        if account_key in contract:
            contract[account_key] = _mask_contract_account(contract[account_key])
    account_number = _contract_account_number(contract)
    contract.pop("bankAccountNumber", None)
    if account_number:
        # 근로계약서에는 전체 번호를 찍는다. 목록·알림용 마스킹 값은 전체 번호에서 파생해 둘이 어긋나지 않게 한다.
        contract["bank_account_number"] = account_number
        contract["bank_account_masked"] = bankbook_extract.mask_account_number(account_number)
        contract.pop("bankAccountMasked", None)
    else:
        contract.pop("bank_account_number", None)
    return contract


CONTRACT_SUPERSEDED_LABEL = "이전 계약"
# 서버가 계산해 내려주는 값이다 — 저장 본문으로 들어와도 버린다(원계약 레코드에 기록하지 않는다).
CONTRACT_COMPUTED_AMENDMENT_FIELDS = (
    "superseded_by", "supersededBy", "superseded_label", "supersededLabel",
    "fee_basis_effective", "labor_risk_notice", "pay_basis_warnings",
)


def _amendments_by_original(contracts: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """원계약 id -> 그 원계약을 변경한 '서명 완료' 계약 전부(같은 직원 것만)."""
    by_id = {str(row.get("id") or ""): row for row in contracts}
    found: dict[str, list[dict[str, Any]]] = {}
    for row in contracts:
        original_id = str(row.get("amends_contract_id") or "").strip()
        original = by_id.get(original_id)
        if not original_id or original is None or not _contract_is_live_signed(row):
            continue
        if not _contract_belongs_to(
            row,
            employee_email=str(original.get("employee_email") or ""),
            employee_request_id=str(_contract_payload_value(original, "employee_request_id", "employeeRequestId") or ""),
        ):
            continue
        found.setdefault(original_id, []).append(row)
    return found


def _superseded_by_map(contracts: list[dict[str, Any]]) -> dict[str, str]:
    """원계약 id -> 그 원계약을 변경한 '서명 완료' 계약 id. 여럿이면 시작일·서명이 늦은 쪽(표시용)."""
    return {
        original_id: str(max(rows, key=_effective_contract_sort_key).get("id") or "")
        for original_id, rows in _amendments_by_original(contracts).items()
    }


def _with_amendment_marks(contracts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """응답용 사본에만 superseded_by·표시 라벨을 붙인다. 저장된 원계약(서명본·스냅샷)은 건드리지 않는다."""
    superseded = _superseded_by_map(contracts)
    marked: list[dict[str, Any]] = []
    for row in contracts:
        replacement = superseded.get(str(row.get("id") or ""))
        if replacement:
            row = {**row, "superseded_by": replacement, "superseded_label": CONTRACT_SUPERSEDED_LABEL}
        marked.append(row)
    return marked


def _normalize_contract_amendment(
    contract: dict[str, Any], rows: list[dict[str, Any]], own_id: str
) -> dict[str, Any]:
    """amends_contract_id 를 snake 키 하나로 정리하고 검증한다. 같은 직원·같은 사업자·삭제 안 된 계약만 가리킬 수 있다."""
    result = {key: value for key, value in contract.items() if key not in CONTRACT_COMPUTED_AMENDMENT_FIELDS}
    camel = result.pop("amendsContractId", None)
    amends = str(result.get("amends_contract_id") or camel or "").strip()
    if not amends:
        result.pop("amends_contract_id", None)
        return result
    if own_id and amends == own_id:
        raise HTTPException(status_code=400, detail="계약서가 자기 자신을 변경 대상 원계약으로 가리킬 수 없습니다")
    original = _find(rows, amends)
    if not original or original.get("deleted_at"):
        raise HTTPException(status_code=400, detail="변경 대상 원계약을 찾을 수 없거나 삭제된 계약입니다")
    if not _contract_belongs_to(
        original,
        employee_email=str(result.get("employee_email") or ""),
        employee_request_id=str(_contract_payload_value(result, "employee_request_id", "employeeRequestId") or ""),
    ):
        raise HTTPException(status_code=400, detail="변경 대상 원계약은 같은 직원의 계약이어야 합니다")
    original_business = _record_business_id(original)
    contract_business = _record_business_id(result)
    if not original_business or original_business != contract_business:
        raise HTTPException(status_code=400, detail="변경 대상 원계약은 같은 사업자의 계약이어야 합니다")
    by_id = {str(row.get("id") or ""): row for row in rows}
    seen = {amends}
    cursor = str(original.get("amends_contract_id") or "").strip()
    while cursor and cursor not in seen:
        if own_id and cursor == own_id:
            raise HTTPException(status_code=400, detail="변경 계약이 서로를 원계약으로 가리키는 순환 연결은 만들 수 없습니다")
        seen.add(cursor)
        cursor = str((by_id.get(cursor) or {}).get("amends_contract_id") or "").strip()
    result["amends_contract_id"] = amends
    return result


def _with_freelancer_contract_marks(row: dict[str, Any], patterns: dict[str, Any] | None) -> dict[str, Any]:
    """프리랜서 계약의 비차단 경고(최저임금·근로자성)를 응답에만 붙인다. 저장값은 바꾸지 않는다."""
    contract_type = _contract_payload_value(row, "contract_type", "contractType")
    if str(contract_type or "") != "freelancer":
        return row
    wage_type = _contract_payload_value(row, "wage_type", "wageType")
    basis = _contract_payload_value(row, "fee_basis", "feeBasis")
    request_id = str(_contract_payload_value(row, "employee_request_id", "employeeRequestId") or "")
    notice = freelancer_labor_risk_notice(contract_type, wage_type, basis, (patterns or {}).get(request_id))
    warnings = freelancer_fee_warnings(contract_type, wage_type, basis, row.get("wage"))
    marks: dict[str, Any] = {"fee_basis_effective": freelancer_fee_basis(contract_type, wage_type, basis)}
    if notice:
        marks["labor_risk_notice"] = notice
    if warnings:
        marks["pay_basis_warnings"] = warnings
    return {**row, **marks}


def list_contracts(user: dict[str, Any]) -> list[dict[str, Any]]:
    _require_owner_path_admin(user, "계약서 목록은 관리자만 조회할 수 있습니다")
    rows = _with_amendment_marks(_read_hr("contracts", user))
    patterns = {str(emp.get("id") or ""): emp.get("work_pattern") for emp in _read_hr("employee_join_requests", user)
                if emp.get("work_pattern")}
    marked = [_with_freelancer_contract_marks(row, patterns) for row in _filter_user(rows, user, "employee_email")]
    return sorted(marked, key=lambda row: row.get("updated_at", ""), reverse=True)


def contract_resident_number_preview(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """Return the resident number for a single unsigned contract preview."""
    detail = "계약서 미리보기 권한이 없습니다"
    _require_owner_path_admin(user, detail)
    if not _is_admin(user):
        raise HTTPException(403, detail)
    request_id = str(payload.get("employee_request_id") or "")
    business_id = str(payload.get("business_id") or "")
    employee = _resident_number_employee(request_id, user)
    if _record_business_id(employee) != business_id:
        raise HTTPException(403, detail)
    _require_business_for_tenant(business_id, user)
    contract_id = str(payload.get("contract_id") or "")
    contract = None
    if contract_id:
        contract = _require_hr_record(_find(_read_hr("contracts", user), contract_id), user, detail=detail)
        if (
            str(_contract_payload_value(contract, "employee_request_id", "employeeRequestId") or "") != request_id
            or _record_business_id(contract) != business_id
            or contract.get("status") == "signed"
        ):
            raise HTTPException(403, detail)
    editing = payload.get("editing") is True
    if not contract and not editing:
        raise HTTPException(400, "미리볼 계약을 선택하십시오")
    full = (
        _contract_show_full_rrn(business_id, user) if editing
        else contract.get("contract_show_full_rrn") is True
    )
    number = ""
    if full and not (editing and payload.get("use_entered_number") is True):
        if contract and contract.get("resident_no_enc"):
            number = _contract_preview_resident_number({**contract, "contract_show_full_rrn": True}, user)
        elif editing and employee.get("resident_no_enc"):
            number = reveal_employee_resident_number(request_id, user)
    return {"contract_show_full_rrn": full, "resident_no": number}


RESIDENT_NUMBER_PREVIEW_ACTION = "contract.resident_number_previewed"
RESIDENT_NUMBER_AUDIT_UNAVAILABLE = "audit_unavailable"


def _contract_preview_resident_number(contract: dict[str, Any], user: dict[str, Any]) -> str:
    ciphertext = contract.get("resident_no_enc")
    if contract.get("contract_show_full_rrn") is not True or not ciphertext:
        return ""
    number = resident_number.decrypt(ciphertext)
    _audit_resident_number_access(contract, user, RESIDENT_NUMBER_PREVIEW_ACTION, "contract")
    return number


def _signing_view_resident_row(row: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """서명 화면 응답용 행. 감사를 남기지 못하면 원문 없이(마스킹값만) 내보내고 서명은 막지 않는다."""
    try:
        number = _contract_preview_resident_number(row, user)
    except Exception as exc:  # noqa: BLE001
        # 복호화 실패(키 오류 등)는 종전대로 올린다. 감사 실패만 숨김으로 바꾼다.
        if not getattr(exc, "resident_audit_failed", False):
            raise
        _alert_resident_number_audit_unavailable(row, RESIDENT_NUMBER_PREVIEW_ACTION)
        return {**row, "resident_number_hidden_reason": RESIDENT_NUMBER_AUDIT_UNAVAILABLE}
    return {**row, "contract_resident_no": number} if number else row


def _alert_resident_number_audit_unavailable(record: dict[str, Any], action: str) -> None:
    """경고 로그와 오비스 알림(기존 창구). 번호·마스킹값·암호문은 싣지 않는다. 알림 실패는 서명 화면을 막지 않는다."""
    detail = f"contract_id={record.get('id')} business_id={_record_business_id(record)} action={action}"
    logger.warning("resident_number_audit_unavailable %s", detail)
    try:
        from anyio import from_thread

        from app.services import ohvis_alert

        async def schedule() -> None:
            # 알림 저장을 기다리지 않는다 — DB 장애 중에도 화면 응답이 늦어지지 않게.
            task = asyncio.ensure_future(ohvis_alert.notify(
                "오비서 주민번호 열람 감사 기록 실패",
                f"서명 화면에서 주민번호를 숨기고 서명은 계속 허용했습니다. {detail}",
                severity=ohvis_alert.WARNING, category="obys_privacy", dedupe_minutes=60,
            ))
            _BACKGROUND_TASKS.add(task)
            task.add_done_callback(_BACKGROUND_TASKS.discard)

        from_thread.run(schedule)
    except Exception as exc:  # noqa: BLE001
        logger.warning("resident_number_audit_alert_not_sent %s err=%s", detail, type(exc).__name__)


def _revoke_contract_signature_request(contract: dict[str, Any]) -> None:
    """내용이 바뀐 미서명 계약의 기존 서명 링크를 죽인다. 다시 보내려면 request_contract_signature 로 새 토큰을 받는다."""
    for key in ("sign_token", "sign_token_hash", "requested_at"):
        contract.pop(key, None)


def _require_contract_target_ownership(payload: dict[str, Any], user: dict[str, Any]) -> None:
    """비레거시 호출자의 계약 작성·수정: 대상 직원과 사업자가 호출자 테넌트 소유가 아니면 403(타 테넌트 존재 여부 비노출).

    직원은 _read_hr(JWT 테넌트 SQL 스코프)로, 사업자는 DB 사업자-테넌트 매핑으로 확인한다.
    DB 가 설정돼 있는데 매핑을 읽지 못하면(None) 닫는다. 레거시 테넌트는 종전 판정(400)을 그대로 탄다.
    """
    if _is_legacy_caller(user):
        return
    denied = HTTPException(status_code=403, detail="이 테넌트에 속한 직원·사업자의 계약서만 작성할 수 있습니다")
    request_id = str(payload.get("employee_request_id") or payload.get("employeeRequestId") or "").strip()
    if request_id and _find(_read_hr("employee_join_requests", user), request_id) is None:
        raise denied
    business_id = str(payload.get("business_id") or payload.get("businessId") or "").strip()
    if business_id and _db_available() and _run_db(_db_business_tenant_matches(business_id, _tenant_id(user))) is not True:
        raise denied


CONTRACT_AUDIT_LOG = "contract_audit_logs"
CONTRACT_AUDIT_TYPE = "contract"


def _append_contract_audit(
    contract: dict[str, Any], user: dict[str, Any] | None, action: str, details: dict[str, Any] | None = None
) -> bool:
    """계약 상태 전이 감사 행 1건. 서명 이미지 본문은 넣지 않는다(sha 만). 실패해도 예외를 올리지 않는다."""
    return _append_employment_audit(
        tenant_id=str(contract.get("tenant_id") or ""),
        business_id=str(contract.get("business_id") or ""),
        actor=_email(user) if user else "",
        action=action,
        resource_type=CONTRACT_AUDIT_TYPE,
        resource_id=str(contract.get("id") or ""),
        details=details or {},
        log_name=CONTRACT_AUDIT_LOG,
    )


async def _db_save_contract_identity(contract: dict[str, Any], employee: dict[str, Any], identity: dict[str, str]) -> bool:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        async with conn.transaction():
            if not await _db_upsert_ledger("contracts", contract, conn=conn, protect_signed=True):
                raise HTTPException(409, "계약서 상태가 변경되었습니다")
            if identity:
                result = await conn.execute(
                    """UPDATE yeoljeong_employee_join_requests
                          SET request_payload = COALESCE(request_payload, '{}'::jsonb) || $1::jsonb,
                              updated_at = NOW()
                        WHERE id = $2 AND tenant_id = $3::uuid AND business_id = $4
                          AND status = 'approved' AND deleted_at IS NULL""",
                    json.dumps(identity), employee["id"], UUID(contract["tenant_id"]), contract["business_id"],
                )
                if result != "UPDATE 1":
                    raise HTTPException(409, "계약 대상 직원의 상태가 변경되었습니다")
        return True
    finally:
        await conn.close()


def _persist_contract_identity(contract: dict[str, Any], employee: dict[str, Any],
                               identity: dict[str, str], user: dict[str, Any]) -> None:
    def write():
        current = _find_employee_record(user, employee_request_id=employee["id"])
        if not current or _record_business_id(current) != contract["business_id"]:
            raise HTTPException(409, "계약 대상 직원의 상태가 변경되었습니다")
        if _db_available():
            if not _run_db(_db_save_contract_identity(contract, current, identity)):
                raise HTTPException(503, "계약서를 저장할 수 없습니다")
            return
        with _CONTRACT_SIGN_LOCK:
            previous_contract = _find(_read_hr("contracts", user), contract["id"])
            if previous_contract and previous_contract.get("status") == "signed":
                raise HTTPException(409, "계약서 상태가 변경되었습니다")
            if identity:
                _write_hr_record("employee_join_requests", {**current, **identity, "updated_at": _now()}, user)
            try:
                _write_hr_record("contracts", contract, user)
            except Exception:
                if identity:
                    _write_hr_record("employee_join_requests", current, user)
                raise

    _serialized_employee_write(str(employee["email"]), write)


def save_contract(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="계약서 작성 권한이 없습니다")
    _require_contract_target_ownership(payload, user)
    rows = _read_hr("contracts", user)
    requested_id = str(payload.get("id") or "").strip()
    existing = _find(rows, requested_id) if requested_id else None
    if existing and str(existing.get("status") or "") == "signed":
        raise HTTPException(status_code=409, detail="서명 완료 계약서는 수정할 수 없습니다. 정정 계약서를 새로 작성하십시오")
    clean = dict(payload)
    camel_number = clean.pop("employeeResidentNo", None)
    raw_number = clean.pop("employee_resident_no", camel_number)
    for key in ("resident_no", "resident_no_enc", "resident_no_masked", "residentNoMasked",
                "contract_resident_no", "contractResidentNo", "resident_number_hidden_reason",
                "contract_show_full_rrn", "signed_snapshot", "signed_snapshot_sha256"):
        clean.pop(key, None)
    reference = _fill_contract_reference_data(clean, user)
    request_id = str(_contract_payload_value(reference, "employee_request_id", "employeeRequestId") or "")
    employee = _find_employee_record(user, employee_request_id=request_id) if request_id else None
    identity = {}
    if raw_number is not None and raw_number != "":
        number, birth = resident_number.parse(raw_number)
        resident_number.reject_duplicate(reference, number)
        if birth > datetime.now(KST).date():
            raise HTTPException(400, "주민등록번호의 생년월일을 확인하십시오")
        identity = {**resident_number.encrypt(number), "birth_date": birth.isoformat()}
        reference["employee_birth_date"] = identity["birth_date"]
        reference.pop("employeeBirthDate", None)
    else:
        source = existing if (existing and existing.get("resident_no_enc") and
                              str(_contract_payload_value(existing, "employee_request_id", "employeeRequestId")) == request_id) else employee
        if not source or not source.get("resident_no_enc"):
            raise HTTPException(400, "계약서 필수 입력값을 확인하십시오: 근로자 주민등록번호")
        number, birth = resident_number.parse(resident_number.decrypt(source["resident_no_enc"]))
        resident_number.reject_duplicate(reference, number)
        reference.update(employee_birth_date=birth.isoformat())
        reference.pop("employeeBirthDate", None)
        reference.update(resident_no_enc=source["resident_no_enc"], resident_no_masked=number[:8] + "******")
    if employee is None:
        raise HTTPException(400, "승인된 계약 대상을 선택하십시오")
    if identity:
        reference.update({key: identity[key] for key in ("resident_no_enc", "resident_no_masked")})
    _require_onboarding_business_scope(employee, user)
    reference["contract_show_full_rrn"] = _contract_show_full_rrn(reference["business_id"], user)
    contract = _owned_hr_record(_contract_defaults(_validate_contract_payload(
        _normalize_freelancer_fee_structure(reference))), user)
    # signed_pdf_seal 은 서명 때 서버만 만든다. 작성자가 보낸 값으로 도장 상호·대표자를 고정하지 못하게 버린다.
    contract.pop("signed_pdf_seal", None)
    contract = _normalize_contract_amendment(contract, rows, str(contract["id"]))
    existing = _find(rows, contract["id"])
    if existing:
        if str(existing.get("status") or "") == "requested":
            contract["status"] = "draft"
            _revoke_contract_signature_request(contract)
        existing.pop("signed_pdf_seal", None)
        existing.update(contract)
        if "amends_contract_id" not in contract:
            existing.pop("amends_contract_id", None)
        if "bank_account_number" not in contract:
            existing.pop("bank_account_number", None)
        for key in ("fee_basis", "fee_rate"):
            if key not in contract:
                existing.pop(key, None)
        if existing.get("status") == "draft":
            _revoke_contract_signature_request(existing)
        saved = existing
    else:
        contract["status"] = "draft"
        rows.insert(0, contract)
        saved = contract
    _persist_contract_identity(saved, employee, identity, user)
    return _with_freelancer_contract_marks(saved, None)


def request_contract_signature(contract_id: str, user: dict[str, Any]) -> dict[str, Any]:
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="서명 요청 권한이 없습니다")
    contract = _require_hr_record(_find(_read_hr("contracts", user), contract_id), user, detail="계약서를 찾을 수 없습니다")
    if str(contract.get("status") or "") == "signed":
        raise HTTPException(status_code=409, detail="서명 완료 계약서는 다시 서명 요청할 수 없습니다")
    _validate_contract_payload(contract)
    previous_status = str(contract.get("status") or "")
    if previous_status != "requested" and contract.get("resident_no_enc"):
        # Freeze the display setting before the signer can see or accept the contract.
        contract["contract_show_full_rrn"] = _contract_show_full_rrn(_record_business_id(contract), user)
    contract["status"] = "requested"
    contract["sign_token"] = contract.get("sign_token") or secrets.token_urlsafe(24)
    contract["requested_at"] = _now()
    contract["updated_at"] = contract["requested_at"]
    _write_hr_record("contracts", contract, user)
    _append_contract_audit(
        contract, user, "contract.requested", {"from": previous_status, "to": "requested", "requested_at": contract["requested_at"]}
    )
    return contract


def _contract_signer_email(contract: dict[str, Any], user: dict[str, Any] | None) -> str:
    if not user or not _email(user):
        raise HTTPException(status_code=401, detail="직원 계정 로그인이 필요합니다")
    if _is_admin(user):
        raise HTTPException(status_code=403, detail="관리자는 직원 대신 계약서에 서명할 수 없습니다")
    _require_hr_record(contract, user, detail="서명 요청 계약서를 찾을 수 없습니다")
    signer_email = _email(user)
    employee_email = str(contract.get("employee_email") or "").strip().lower()
    if not employee_email or signer_email != employee_email:
        raise HTTPException(status_code=403, detail="서명 대상 직원 계정이 아닙니다")
    return signer_email


def _validated_signature_image(data_uri: Any) -> tuple[str, str]:
    value = str(data_uri or "").strip()
    prefix = "data:image/png;base64,"
    if not value.startswith(prefix):
        raise HTTPException(status_code=400, detail="자필서명은 PNG 이미지 형식이어야 합니다")
    try:
        raw = base64.b64decode(value[len(prefix) :], validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail="자필서명 이미지가 올바르지 않습니다") from None
    if len(raw) < 100 or len(raw) > MAX_SIGNATURE_BYTES or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(status_code=400, detail="자필서명 이미지 크기 또는 형식을 확인하십시오")
    _require_signature_ink(raw)
    return value, hashlib.sha256(raw).hexdigest()


def _require_signature_ink(raw: bytes) -> None:
    """PNG 를 디코딩해 서명 잉크 픽셀 수와 바운딩박스가 하한 이상인지 본다(빈 서명·점 하나 차단)."""
    blank = HTTPException(status_code=400, detail=SIGNATURE_BLANK_DETAIL)
    try:
        with Image.open(io.BytesIO(raw)) as image:
            width, height = image.size
            if width < 1 or height < 1 or width > MAX_SIGNATURE_SIDE_PX or height > MAX_SIGNATURE_SIDE_PX:
                raise HTTPException(status_code=400, detail="자필서명 이미지 크기 또는 형식을 확인하십시오")
            if width * height > MAX_SIGNATURE_PIXELS:
                raise HTTPException(status_code=400, detail="자필서명 이미지 크기 또는 형식을 확인하십시오")
            rgba = image.convert("RGBA")
    except HTTPException:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise HTTPException(status_code=400, detail="자필서명 이미지가 올바르지 않습니다") from None
    white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
    red, green, blue, _alpha = Image.alpha_composite(white, rgba).split()
    darkest = ImageChops.darker(red, ImageChops.darker(green, blue))
    ink = darkest.point(lambda value: 255 if value <= SIGNATURE_INK_CHANNEL_MAX else 0)
    box = ink.getbbox()
    if not box:
        raise blank
    if ink.histogram()[255] < SIGNATURE_MIN_INK_PIXELS:
        raise blank
    box_width, box_height = box[2] - box[0], box[3] - box[1]
    if max(box_width, box_height) < SIGNATURE_MIN_INK_BBOX_PX or min(box_width, box_height) < SIGNATURE_MIN_INK_BBOX_SHORT_PX:
        raise blank


def _signing_contract_for_token(rows: list[dict[str, Any]], token: str) -> dict[str, Any]:
    """rows 는 _read_hr 결과(JWT 테넌트 SQL 스코프)다. 다른 테넌트 토큰은 여기서 안 보인다.

    토큰이 없거나 다른 테넌트 것이면 존재 여부를 드러내지 않고 똑같이 403.
    """
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest() if token else ""
    # 서명 뒤에는 sign_token 이 지워지고 해시만 남는다 — 같은 링크 재제출을 "찾을 수 없음"(403)이 아니라 "이미 서명"(409)으로 알리려고 해시로도 찾는다.
    contract = next(
        (row for row in rows if token and (row.get("sign_token") == token or (digest and row.get("sign_token_hash") == digest))),
        None,
    )
    if not contract:
        raise HTTPException(status_code=403, detail="서명 요청 계약서를 찾을 수 없거나 접근 권한이 없습니다")
    return contract


def _require_sign_link_alive(contract: dict[str, Any]) -> None:
    requested_at = _pg_ts(contract.get("requested_at"))
    if requested_at is None:
        return
    if _now_dt() - requested_at > timedelta(days=CONTRACT_SIGN_LINK_TTL_DAYS):
        raise HTTPException(
            status_code=410,
            detail=f"서명 링크가 만료되었습니다({CONTRACT_SIGN_LINK_TTL_DAYS}일). 관리자에게 서명 요청을 다시 받으십시오",
        )


def _require_employee_still_approved(contract: dict[str, Any], user: dict[str, Any] | None) -> None:
    request_id = str(contract.get("employee_request_id") or "").strip()
    if not request_id:
        return
    join = _find(_read_hr("employee_join_requests", user), request_id)
    if not join or join.get("employment_status") == "separated" or str(join.get("status") or "").strip().lower() != "approved":
        raise HTTPException(status_code=403, detail="직원 가입 승인이 확인되지 않아 계약서에 서명할 수 없습니다")


def _contract_business_id(contract: dict[str, Any]) -> str:
    return str(_contract_payload_value(contract, "business_id", "businessId") or contract.get("business_id") or "").strip()


def _is_same_person_other_account(contract: dict[str, Any], employee_email: str, user: dict[str, Any]) -> bool:
    """서명 링크를 연 계정이 계약 수신 계정과 같은 사람인가 — 같은 사업장·같은 정규화 휴대폰일 때만 참.

    판정에 실패하면 False(기존 안내 문구)다. 안내 문구를 바꾸는 용도라 오류가 403 을 500 으로 바꾸면 안 된다.
    """
    try:
        business_id = _contract_business_id(contract)
        viewer_email = _email(user)
        rows = [
            row for row in _read_hr("employee_join_requests", user)
            if not row.get("deleted_at")
            and str(row.get("status") or "").strip().lower() in {"approved", "pending"}
            and _row_in_business(row, business_id)
        ]
        viewer_phones = {_join_phone_key(row) for row in rows if str(row.get("email") or "").strip().lower() == viewer_email}
        target_phones = {_join_phone_key(row) for row in rows if str(row.get("email") or "").strip().lower() == employee_email}
        target_phones.add(normalize_kr_mobile(contract.get("employee_phone")))
        return bool((viewer_phones & target_phones) - {""})
    except Exception:  # noqa: BLE001
        logger.exception("same-person check failed: contract=%s", contract.get("id"))
        return False


def _require_signing_account(contract: dict[str, Any], user: dict[str, Any] | None) -> None:
    """다른 직원 계정으로 열었으면 어느 계정으로 보냈는지 가린 이메일로 알린다(원문 이메일은 노출 금지)."""
    if user and _email(user) and not _is_admin(user):
        employee_email = str(contract.get("employee_email") or "").strip().lower()
        if employee_email and _email(user) != employee_email:
            if _is_same_person_other_account(contract, employee_email, user):
                raise HTTPException(
                    status_code=403,
                    detail=f"이 계약서는 {_mask_email(employee_email)} 계정 앞으로 발송됐습니다. 그 계정으로 다시 로그인하세요",
                )
            raise HTTPException(
                status_code=403,
                detail=f"이 계약서는 {_mask_email(employee_email)} 계정으로 보냈습니다. 해당 계정으로 로그인해 주십시오",
            )


def _checked_signing_contract(contract: dict[str, Any], user: dict[str, Any] | None) -> dict[str, Any]:
    _require_signing_account(contract, user)
    _contract_signer_email(contract, user)
    if str(contract.get("status") or "") == "signed":
        raise HTTPException(status_code=409, detail="이미 서명 완료된 계약서입니다")
    if str(contract.get("status") or "") != "requested":
        raise HTTPException(status_code=409, detail="서명 요청된 계약서가 아닙니다")
    _require_employee_still_approved(contract, user)
    _require_sign_link_alive(contract)
    return contract


def get_contract_by_token(token: str, user: dict[str, Any] | None = None) -> dict[str, Any]:
    return _checked_signing_contract(_signing_contract_for_token(_read_hr("contracts", user), token), user)


def sign_contract(payload: dict[str, Any], user: dict[str, Any] | None = None) -> dict[str, Any]:
    # 더블클릭·두 탭 동시 제출이 둘 다 "requested" 를 읽고 서명본을 두 번 쓰지 못하게 프로세스 안에서 직렬화한다.
    with _CONTRACT_SIGN_LOCK:
        return _sign_contract_locked(payload, user)


def _check_signature_payload(payload: dict[str, Any], contract: dict[str, Any]) -> tuple[str, str, str, str]:
    """동의·이름·서명 이미지 검사. (signer_name, consent_version, data_uri, image_sha256)."""
    if payload.get("consent") is not True:
        raise HTTPException(status_code=400, detail="계약 내용 확인 및 전자서명 동의가 필요합니다")
    consent_version = str(payload.get("consent_version") or "").strip()
    if consent_version != CONTRACT_SIGNATURE_CONSENT_VERSION:
        raise HTTPException(status_code=400, detail="전자서명 동의 문구를 새로 확인하십시오")
    signer_name = str(payload.get("signer_name") or "").strip()
    employee_name = str(contract.get("employee_name") or "").strip()
    if not signer_name or re.sub(r"\s+", "", signer_name) != re.sub(r"\s+", "", employee_name):
        raise HTTPException(status_code=400, detail="계약 대상 직원 이름을 정확히 입력하십시오")
    signature_data_uri, signature_sha256 = _validated_signature_image(payload.get("signature_data_uri"))
    return signer_name, consent_version, signature_data_uri, signature_sha256


def _apply_contract_signature(
    contract: dict[str, Any],
    *,
    payload: dict[str, Any],
    signed_at: str,
    signer_name: str,
    signer_email: str,
    consent_version: str,
    signature_data_uri: str,
    signature_sha256: str,
    token_hash: str,
    audit_extra: dict[str, Any] | None = None,
) -> None:
    contract["status"] = "signed"
    contract["signed_at"] = signed_at
    contract["signer_name"] = signer_name
    contract["signer_email"] = signer_email
    contract["signature_data_uri"] = signature_data_uri
    contract["signature_sha256"] = signature_sha256
    contract["signature_consent"] = {
        "accepted": True,
        "version": consent_version,
        "accepted_at": signed_at,
    }
    contract["signature_audit"] = {
        "authenticated_email": signer_email,
        "client_ip": str(payload.get("audit_ip") or "")[:64],
        "user_agent": str(payload.get("audit_user_agent") or "")[:512],
        "signed_at": signed_at,
        **(audit_extra or {}),
    }
    contract["sign_token_hash"] = token_hash
    contract.pop("sign_token", None)
    contract["updated_at"] = signed_at
    # 도장 입력은 서명 시점에 서버가 정해 고정한다. 이전 값(작성자가 보낸 것 포함)은 믿지 않고 버린다.
    contract.pop("signed_pdf_seal", None)
    seal = _contract_seal_inputs(contract)
    if seal and str(seal.get("company_name") or "").strip():
        contract["signed_pdf_seal"] = seal
    snapshot, snapshot_sha256 = _signed_contract_snapshot(contract)
    contract["signed_snapshot"] = snapshot
    contract["signed_snapshot_sha256"] = snapshot_sha256


class _ContractSignConflict(Exception):
    """조건부 서명 UPDATE 가 0행이다 — 이미 서명됐거나 요청 상태·토큰이 바뀌었다."""


def _stored_sign_token_hash(contract: dict[str, Any]) -> str:
    """서명 전 계약이 저장돼 있는 sign_token_hash 컬럼 값(_db_upsert_ledger 와 같은 규칙)."""
    token = str(contract.get("sign_token") or "")
    return hashlib.sha256(token.encode("utf-8")).hexdigest() if token else str(contract.get("sign_token_hash") or "")


def _signed_audit_entry(contract: dict[str, Any]) -> dict[str, Any]:
    audit = contract.get("signature_audit") if isinstance(contract.get("signature_audit"), dict) else {}
    details: dict[str, Any] = {
        "from": "requested",
        "to": "signed",
        "signed_at": str(contract.get("signed_at") or ""),
        "signature_sha256": str(contract.get("signature_sha256") or ""),
        "signed_snapshot_sha256": str(contract.get("signed_snapshot_sha256") or ""),
        "tenant_id": str(contract.get("tenant_id") or ""),
    }
    if audit.get("bundle_id"):
        details["bundle_id"] = str(audit["bundle_id"])
    return details


async def _db_sign_contracts_atomic(items: list[tuple[dict[str, Any], str]], *, actor: str) -> None:
    """requested → signed 를 한 트랜잭션에서 조건부로 쓴다. 하나라도 0행이면 예외 → 전체 롤백.

    프로세스 로컬 Lock 이 아니라 DB 의 ``status='requested' AND sign_token_hash`` 조건이 이중 서명을 막는다.
    커밋 전에는 어떤 행도 signed 가 아니므로 서명 뒤 되쓰기(보상 쓰기)가 없다. 감사 행도 같은 트랜잭션이다.
    """
    import asyncpg

    from app.services.yeoljeong_ops_service import _insert_audit_log_conn

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        if not await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", "public.yeoljeong_contracts"):
            raise RuntimeError("yeoljeong_contracts 테이블이 없습니다")
        audit_ready = bool(await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", "public.yeoljeong_audit_logs"))
        async with conn.transaction():
            for contract, expected_token_hash in items:
                row = await conn.fetchrow(
                    """
                    UPDATE yeoljeong_contracts
                       SET status = 'signed', signed_at = $4::timestamptz, signer_email = $5, signer_name = $6,
                           sign_token_hash = $7, contract_payload = $8::jsonb, updated_at = $9::timestamptz
                     WHERE id = $1 AND tenant_id = $2::uuid AND status = 'requested' AND deleted_at IS NULL
                       AND (COALESCE(sign_token_hash, '') = '' OR sign_token_hash = $3)
                 RETURNING id
                    """,
                    str(contract.get("id") or ""),
                    _record_tenant_uuid(contract),
                    expected_token_hash,
                    _pg_ts(contract.get("signed_at")),
                    str(contract.get("signer_email") or ""),
                    str(contract.get("signer_name") or ""),
                    str(contract.get("sign_token_hash") or ""),
                    json.dumps(_db_payload_record("contracts", contract), ensure_ascii=False),
                    _pg_ts(contract.get("updated_at") or contract.get("signed_at")),
                )
                if row is None:
                    raise _ContractSignConflict(str(contract.get("id") or ""))
                if audit_ready:
                    await _insert_audit_log_conn(
                        conn,
                        business_id=str(contract.get("business_id") or ""),
                        actor=actor,
                        action="contract.signed",
                        resource_type=CONTRACT_AUDIT_TYPE,
                        resource_id=str(contract.get("id") or ""),
                        details=_signed_audit_entry(contract),
                    )
    finally:
        await conn.close()


def _commit_signed_contracts(items: list[tuple[dict[str, Any], str]], user: dict[str, Any] | None) -> None:
    """서명된 계약 1건 이상을 전부 아니면 전무로 저장한다. 충돌은 409, 저장 실패는 예외(아무것도 저장되지 않은 상태).

    items: (서명 적용 후 계약, 서명 전 저장돼 있던 sign_token_hash).
    """
    tenant_id = _tenant_id(user)
    for contract, _ in items:
        if str(contract.get("tenant_id") or "").strip() != tenant_id:
            raise HTTPException(status_code=403, detail="다른 테넌트의 데이터는 저장할 수 없습니다")
    conflict = HTTPException(
        status_code=409, detail="이미 서명되었거나 서명 요청이 바뀐 계약서입니다 — 한 건도 서명되지 않았습니다. 화면을 새로고침해 주십시오"
    )
    if _db_available():
        try:
            _run_coroutine(_db_sign_contracts_atomic(items, actor=_email(user) if user else ""))
        except _ContractSignConflict:
            raise conflict from None
        return
    with _CONTRACT_FILE_COMMIT_LOCK:
        rows = _read_file_rows("contracts")
        replaced: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for contract, expected_token_hash in items:
            existing = _find(rows, str(contract.get("id") or ""))
            stored_hash = _stored_sign_token_hash(existing) if existing else ""
            if (
                not existing
                or existing.get("deleted_at")
                or str(existing.get("tenant_id") or "").strip() != tenant_id
                or str(existing.get("status") or "") != "requested"
                or (stored_hash and stored_hash != expected_token_hash)
            ):
                raise conflict
            replaced.append((existing, contract))
        for existing, contract in replaced:
            existing.clear()
            existing.update(contract)
        _write_file_rows("contracts", rows)
    for contract, _ in items:
        _append_contract_audit(contract, user, "contract.signed", _signed_audit_entry(contract))


def _sign_contract_locked(payload: dict[str, Any], user: dict[str, Any] | None = None) -> dict[str, Any]:
    if _bundle_contract_ids(payload):
        raise HTTPException(status_code=400, detail="묶음 서명은 sign_contract_bundle 로만 처리합니다")
    token = str(payload.get("token") or "")
    contract = _signing_contract_for_token(_read_hr("contracts", user), token)
    signer_email = _contract_signer_email(contract, user)
    if str(contract.get("status") or "") == "signed":
        raise HTTPException(status_code=409, detail="이미 서명 완료된 계약서입니다")
    if str(contract.get("status") or "") != "requested":
        raise HTTPException(status_code=409, detail="서명 요청된 계약서만 서명할 수 있습니다")
    _require_employee_still_approved(contract, user)
    _require_sign_link_alive(contract)
    signer_name, consent_version, signature_data_uri, signature_sha256 = _check_signature_payload(payload, contract)
    _validate_contract_payload(contract)
    expected_token_hash = _stored_sign_token_hash(contract)
    _apply_contract_signature(
        contract,
        payload=payload,
        signed_at=_now(),
        signer_name=signer_name,
        signer_email=signer_email,
        consent_version=consent_version,
        signature_data_uri=signature_data_uri,
        signature_sha256=signature_sha256,
        token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
    )
    try:
        _commit_signed_contracts([(contract, expected_token_hash)], user)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 아무것도 저장되지 않았다
        logger.error("contract sign not stored: contract=%s err=%s", contract.get("id"), exc)
        raise HTTPException(status_code=503, detail="서명을 저장하지 못했습니다. 잠시 후 다시 시도하십시오") from None
    return contract


# ---------------------------------------------------------------------------
# 묶음 서명 — 같은 직원의 서명요청 계약 여러 건을 서명 1회로 각각 서명 처리한다.
# 계약서는 건별로 유지된다: 계약마다 자기 signed_at·snapshot·서명본 PDF 를 따로 가진다.
# ---------------------------------------------------------------------------
CONTRACT_BUNDLE_MAX = 20
CONTRACT_BUNDLE_HIDDEN_FIELDS = ("sign_token", "sign_token_hash", "signature_data_uri", "signed_snapshot")


def _bundle_contract_ids(payload: dict[str, Any]) -> list[str]:
    raw = payload.get("bundle_contract_ids")
    if raw is None or raw == "" or raw == []:
        return []
    if not isinstance(raw, (list, tuple)):
        raise HTTPException(status_code=400, detail="bundle_contract_ids 는 계약서 id 목록이어야 합니다")
    ids: list[str] = []
    for item in raw:
        value = str(item or "").strip()
        if not value:
            raise HTTPException(status_code=400, detail="bundle_contract_ids 에 빈 값이 있습니다")
        if value not in ids:
            ids.append(value)
    if len(ids) > CONTRACT_BUNDLE_MAX:
        raise HTTPException(status_code=400, detail=f"한 번에 서명할 수 있는 계약서는 최대 {CONTRACT_BUNDLE_MAX}건입니다")
    return ids


def _contract_bundle_sort_key(contract: dict[str, Any]) -> tuple[str, str, str, str]:
    start = str(_contract_payload_value(contract, "start_date", "startDate") or "").strip() or "9999-12-31"
    contract_date = str(_contract_payload_value(contract, "contract_date", "contractDate") or "").strip()
    return start, contract_date, str(contract.get("created_at") or ""), str(contract.get("id") or "")


def _same_signing_party(base: dict[str, Any], other: dict[str, Any]) -> bool:
    """같은 테넌트·같은 사업자·같은 직원(이메일 일치, 가입요청 id 가 있으면 그것도 일치)."""
    tenant = str(base.get("tenant_id") or "").strip()
    if not tenant or str(other.get("tenant_id") or "").strip() != tenant:
        return False
    email = str(base.get("employee_email") or "").strip().lower()
    if not email or str(other.get("employee_email") or "").strip().lower() != email:
        return False
    business = str(_contract_payload_value(base, "business_id", "businessId") or "").strip()
    if not business or str(_contract_payload_value(other, "business_id", "businessId") or "").strip() != business:
        return False
    request_id = str(_contract_payload_value(base, "employee_request_id", "employeeRequestId") or "").strip()
    other_request_id = str(_contract_payload_value(other, "employee_request_id", "employeeRequestId") or "").strip()
    return not (request_id and other_request_id and request_id != other_request_id)


def _requested_siblings(contract: dict[str, Any], rows: list[dict[str, Any]], *, only_alive: bool) -> list[dict[str, Any]]:
    siblings: list[dict[str, Any]] = []
    for row in rows:
        if str(row.get("id") or "") == str(contract.get("id") or "") or row.get("deleted_at"):
            continue
        if str(row.get("status") or "") != "requested" or not _same_signing_party(contract, row):
            continue
        if only_alive:
            try:
                _require_sign_link_alive(row)
            except HTTPException:
                continue
        siblings.append(row)
    return siblings


def _bundle_item(contract: dict[str, Any], current_id: str) -> dict[str, Any]:
    meta = CONTRACT_TEMPLATE_META.get(str(contract.get("contract_type") or ""), CONTRACT_TEMPLATE_META["default"])
    return {
        "id": str(contract.get("id") or ""),
        "title": str(contract.get("print_title") or meta["print_title"]),
        "contract_type": str(contract.get("contract_type") or ""),
        "start_date": str(_contract_payload_value(contract, "start_date", "startDate") or ""),
        "end_date": str(_contract_payload_value(contract, "end_date", "endDate") or ""),
        "contract_date": str(_contract_payload_value(contract, "contract_date", "contractDate") or ""),
        "amends_contract_id": str(contract.get("amends_contract_id") or ""),
        "is_current": str(contract.get("id") or "") == current_id,
        "contract": {key: value for key, value in contract.items() if key not in CONTRACT_BUNDLE_HIDDEN_FIELDS},
    }


def _signing_view(contract: dict[str, Any], user: dict[str, Any] | None) -> dict[str, Any]:
    members = [contract, *_requested_siblings(contract, _read_hr("contracts", user), only_alive=True)]
    if user is not None:
        # Attach the value only to this authenticated rendering response. The ledger rows stay untouched.
        members = [_signing_view_resident_row(row, user) for row in members]
    members.sort(key=_contract_bundle_sort_key)
    current_id = str(contract.get("id") or "")
    contract = next(row for row in members if str(row.get("id") or "") == current_id)
    return {"contract": contract, "bundle": [_bundle_item(member, current_id) for member in members]}


def get_contract_signing_view(token: str, user: dict[str, Any] | None = None) -> dict[str, Any]:
    """서명 화면용: 토큰 계약 + 같은 직원·사업자의 서명요청 계약(자기 포함, start_date 오름차순)."""
    return _signing_view(get_contract_by_token(token, user), user)


def get_contract_signing_view_by_id(contract_id: str, user: dict[str, Any] | None = None) -> dict[str, Any]:
    """로그인 직후 안내 시트용: 링크 없이 본인 계약 id 로 같은 서명 화면 데이터를 받는다. 검사는 토큰 경로와 같다."""
    contract = _find(_read_hr("contracts", user), str(contract_id or ""))
    if not contract or contract.get("deleted_at"):
        raise HTTPException(status_code=403, detail="서명 요청 계약서를 찾을 수 없거나 접근 권한이 없습니다")
    return _signing_view(_checked_signing_contract(contract, user), user)


def _sign_link_expires_at(contract: dict[str, Any]) -> datetime | None:
    requested_at = _pg_ts(contract.get("requested_at"))
    return requested_at + timedelta(days=CONTRACT_SIGN_LINK_TTL_DAYS) if requested_at else None


def list_pending_signature_contracts(user: dict[str, Any]) -> dict[str, Any]:
    """로그인한 직원 본인의 '서명할 계약서'. sign_token 은 응답에 넣지 않는다. 관리자·사장 계정은 항상 빈 목록."""
    _tenant_id(user)
    empty: dict[str, Any] = {"pending": [], "groups": [], "count": 0}
    email = _email(user)
    if not email or _is_admin(user):
        return empty
    now = _now_dt()
    approved_requests = {
        str(row.get("id") or "")
        for row in _read_hr("employee_join_requests", user)
        if str(row.get("status") or "").strip().lower() == "approved"
    }
    items: list[dict[str, Any]] = []
    for row in _read_hr("contracts", user):
        if row.get("deleted_at") or str(row.get("status") or "") != "requested":
            continue
        if str(row.get("employee_email") or "").strip().lower() != email:
            continue
        request_id = str(row.get("employee_request_id") or "").strip()
        if request_id and request_id not in approved_requests:
            continue
        expires_at = _sign_link_expires_at(row)
        if expires_at is not None and now > expires_at:
            continue
        meta = CONTRACT_TEMPLATE_META.get(str(row.get("contract_type") or ""), CONTRACT_TEMPLATE_META["default"])
        items.append(
            {
                "id": str(row.get("id") or ""),
                "business_id": str(_contract_payload_value(row, "business_id", "businessId") or ""),
                "business_name": str(row.get("branch") or row.get("employer_name") or ""),
                "title": str(row.get("print_title") or meta["print_title"]),
                "contract_type": str(row.get("contract_type") or ""),
                "requested_at": str(row.get("requested_at") or ""),
                "expires_at": expires_at.isoformat() if expires_at else "",
                "days_left": (expires_at.astimezone(KST).date() - now.date()).days if expires_at else None,
                "_sort": _contract_bundle_sort_key(row),
            }
        )

    def due_key(item: dict[str, Any]) -> tuple[str, str]:
        return item["expires_at"] or "9999-12-31T00:00:00", item["business_id"]

    groups: dict[str, list[dict[str, Any]]] = {}
    for item in sorted(items, key=due_key):
        groups.setdefault(item["business_id"], []).append(item)
    ordered_groups = sorted(groups.values(), key=lambda members: min(due_key(member) for member in members))
    pending: list[dict[str, Any]] = []
    group_rows: list[dict[str, Any]] = []
    for members in ordered_groups:
        members.sort(key=lambda item: item["_sort"])
        pending.extend(members)
        group_rows.append(
            {
                "business_id": members[0]["business_id"],
                "business_name": members[0]["business_name"],
                "count": len(members),
                "days_left": min((m["days_left"] for m in members if m["days_left"] is not None), default=None),
                "contract_ids": [m["id"] for m in members],
            }
        )
    for item in pending:
        item.pop("_sort", None)
    return {"pending": pending, "groups": group_rows, "count": len(pending)}


CONTRACT_RENEWAL_COOLDOWN_SECONDS = 3600


def request_contract_signature_renewal(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """기한이 지난 서명 링크를 직원이 다시 요청한다. 관리자 알림만 만들고 서명요청을 자동 재발송하지 않는다."""
    tenant_id = _tenant_id(user)
    rows = _read_hr("contracts", user)
    token = str(payload.get("token") or "").strip()
    contract_id = str(payload.get("contract_id") or "").strip()
    contract = _signing_contract_for_token(rows, token) if token else _find(rows, contract_id)
    if not contract or contract.get("deleted_at"):
        raise HTTPException(status_code=403, detail="서명 요청 계약서를 찾을 수 없거나 접근 권한이 없습니다")
    _require_signing_account(contract, user)
    _contract_signer_email(contract, user)
    if str(contract.get("status") or "") != "requested":
        raise HTTPException(status_code=409, detail="서명 요청 상태의 계약서만 다시 요청할 수 있습니다")
    try:
        _require_sign_link_alive(contract)
    except HTTPException:
        pass
    else:
        raise HTTPException(status_code=409, detail="서명 링크가 아직 유효합니다. 바로 서명하십시오")
    event = "signature_renewal_requested"
    history = _contract_notification_history(tenant_id, str(contract.get("id") or ""))
    if history is None:
        raise HTTPException(status_code=503, detail="요청 이력을 확인할 수 없어 지금은 다시 요청할 수 없습니다")
    stamps = [stamp for stamp in (_pg_ts(row.get("created_at")) for row in history if row.get("event") == event) if stamp]
    if stamps and (_now_dt() - max(stamps)).total_seconds() < CONTRACT_RENEWAL_COOLDOWN_SECONDS:
        raise HTTPException(status_code=429, detail="이미 관리자에게 다시 요청했습니다. 잠시 후 확인해 주십시오")
    admin_emails = sorted(
        {
            str(row.get("email") or "").strip().lower()
            for row in _read_hr("employee_join_requests", user)
            if str(row.get("status") or "").strip().lower() == "approved"
            and _employee_access_role(row.get("role")) == "admin"
            and str(row.get("email") or "").strip()
        }
    )
    title = str(contract.get("print_title") or "계약서")
    name = str(contract.get("employee_name") or "").strip() or "직원"
    results: list[dict[str, Any]] = []
    for admin_email in admin_emails:
        try:
            from app.services import yeoljeong_ops_service

            _run_coroutine(
                yeoljeong_ops_service.create_notification(
                    business_id=str(contract.get("business_id") or ""),
                    target_user=admin_email,
                    notification_type="contract_signature_renewal_requested",
                    title=f"{title} 서명 다시 요청",
                    body=f"{name}님이 기한이 지난 {title} 서명 링크의 재요청을 보냈습니다. 계약서 메뉴에서 서명 요청을 다시 보내 주십시오.",
                    reference_type="contract",
                    reference_id=str(contract.get("id") or ""),
                )
            )
            results.append({"channel": "inapp", "status": "sent", "target_masked": _mask_email(admin_email), "error_detail": ""})
        except Exception as exc:  # noqa: BLE001 — 알림 실패는 기록만 한다
            logger.warning("contract renewal notify failed: contract=%s err=%s", contract.get("id"), type(exc).__name__)
            results.append(
                {"channel": "inapp", "status": "failed", "target_masked": _mask_email(admin_email), "error_detail": f"{type(exc).__name__}: {exc}"[:500]}
            )
    if not results:
        results.append({"channel": "inapp", "status": "skipped", "target_masked": "", "error_detail": "no_admin_recipient"})
    try:
        _append_contract_notification_logs(contract, event, results)
    except Exception as exc:  # noqa: BLE001
        logger.warning("contract renewal log failed: contract=%s err=%s", contract.get("id"), exc)
    _append_contract_audit(
        contract, user, "contract.signature_renewal_requested", {"from": "requested", "to": "requested", "admins_notified": sum(1 for item in results if item["status"] == "sent")}
    )
    sent = sum(1 for item in results if item["status"] == "sent")
    return {"contract_id": str(contract.get("id") or ""), "notified": sent, "status": "sent" if sent else "not_delivered"}


def _monotonic_signed_at(previous: str | None) -> str:
    current = _now()
    previous_dt, current_dt = _pg_ts(previous), _pg_ts(current)
    if previous_dt is not None and current_dt is not None and current_dt <= previous_dt:
        return (previous_dt + timedelta(microseconds=1)).isoformat(timespec="microseconds")
    return current


def _bundle_member_for_signing(
    member: dict[str, Any], primary: dict[str, Any], payload: dict[str, Any], user: dict[str, Any] | None
) -> str:
    """묶음 대상 한 건에 단건 서명의 검사를 그대로 적용한다. 어느 하나라도 걸리면 409."""
    label = str(member.get("id") or "")[:8]
    try:
        if not _same_signing_party(primary, member):
            raise HTTPException(status_code=409, detail="같은 직원·사업자의 계약서가 아닙니다")
        signer_email = _contract_signer_email(member, user)
        if str(member.get("status") or "") != "requested":
            raise HTTPException(status_code=409, detail="서명 요청 상태가 아닙니다")
        _require_employee_still_approved(member, user)
        _require_sign_link_alive(member)
        _check_signature_payload(payload, member)
        _validate_contract_payload(member)
        return signer_email
    except HTTPException as exc:
        raise HTTPException(
            status_code=409,
            detail=f"함께 서명할 계약서({label}) 확인 실패 — 한 건도 서명되지 않았습니다: {exc.detail}",
        ) from None


def sign_contract_bundle(payload: dict[str, Any], user: dict[str, Any] | None = None) -> dict[str, Any]:
    with _CONTRACT_SIGN_LOCK:
        return _sign_contract_bundle_locked(payload, user)


def _sign_contract_bundle_locked(payload: dict[str, Any], user: dict[str, Any] | None = None) -> dict[str, Any]:
    """전부 아니면 전무: 모든 건을 먼저 검사하고, 한 트랜잭션(파일 모드는 단일 파일 교체)으로 저장한다."""
    token = str(payload.get("token") or "")
    rows = _read_hr("contracts", user)
    primary = _signing_contract_for_token(rows, token)
    extra_ids = [item for item in _bundle_contract_ids(payload) if item != str(primary.get("id") or "")]
    if not extra_ids:
        single = _sign_contract_locked({**payload, "bundle_contract_ids": []}, user)
        return {"bundle_id": "", "contract_ids": [single["id"]], "contracts": [single], "primary_id": single["id"]}

    signer_email = _contract_signer_email(primary, user)
    if str(primary.get("status") or "") == "signed":
        raise HTTPException(status_code=409, detail="이미 서명 완료된 계약서입니다")
    if str(primary.get("status") or "") != "requested":
        raise HTTPException(status_code=409, detail="서명 요청된 계약서만 서명할 수 있습니다")
    _require_employee_still_approved(primary, user)
    _require_sign_link_alive(primary)
    signer_name, consent_version, signature_data_uri, signature_sha256 = _check_signature_payload(payload, primary)
    _validate_contract_payload(primary)

    by_id = {str(row.get("id") or ""): row for row in rows}
    members: list[dict[str, Any]] = []
    for member_id in extra_ids:
        member = by_id.get(member_id)
        if member is None or member.get("deleted_at"):
            raise HTTPException(status_code=409, detail="함께 서명할 계약서를 찾을 수 없습니다 — 한 건도 서명되지 않았습니다")
        _bundle_member_for_signing(member, primary, payload, user)
        members.append(member)

    ordered = sorted([primary, *members], key=_contract_bundle_sort_key)
    bundle_id = str(uuid4())
    contract_ids = [str(item.get("id") or "") for item in ordered]
    primary_id = str(primary.get("id") or "")
    signed_items: list[dict[str, Any]] = []
    commit_items: list[tuple[dict[str, Any], str]] = []
    previous: str | None = None
    for item in ordered:
        signed_at = _monotonic_signed_at(previous)
        previous = signed_at
        own_token = str(item.get("sign_token") or "")
        token_hash = (
            hashlib.sha256(token.encode("utf-8")).hexdigest()
            if item is primary
            else (hashlib.sha256(own_token.encode("utf-8")).hexdigest() if own_token else str(item.get("sign_token_hash") or ""))
        )
        expected_token_hash = _stored_sign_token_hash(item)
        signed = copy.deepcopy(item)
        _apply_contract_signature(
            signed,
            payload=payload,
            signed_at=signed_at,
            signer_name=signer_name,
            signer_email=signer_email,
            consent_version=consent_version,
            signature_data_uri=signature_data_uri,
            signature_sha256=signature_sha256,
            token_hash=token_hash,
            audit_extra={"bundle_id": bundle_id, "bundle_contract_ids": contract_ids},
        )
        signed_items.append(signed)
        commit_items.append((signed, expected_token_hash))
    try:
        _commit_signed_contracts(commit_items, user)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 한 트랜잭션이 롤백됐으므로 일부만 서명된 상태가 없다
        logger.error("contract bundle sign failed, transaction rolled back: bundle=%s err=%s", bundle_id, exc)
        raise HTTPException(
            status_code=409, detail="묶음 서명 저장 중 오류가 발생해 한 건도 서명되지 않았습니다. 다시 시도하십시오"
        ) from None
    return {
        "bundle_id": bundle_id,
        "contract_ids": contract_ids,
        "contracts": signed_items,
        "primary_id": primary_id,
    }


def delete_contract(contract_id: str, user: dict[str, Any]) -> None:
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="계약서 삭제 권한이 없습니다")
    contract = _require_hr_record(_find(_read_hr("contracts", user), contract_id), user, detail="계약서를 찾을 수 없습니다")
    if str(contract.get("status") or "") == "signed":
        raise HTTPException(status_code=409, detail="서명 완료 계약서는 삭제할 수 없습니다")
    _delete_hr_record("contracts", contract_id, user)
    _append_contract_audit(contract, user, "contract.deleted", {"from": str(contract.get("status") or ""), "to": "deleted"})


# ---------------------------------------------------------------------------
# 계약서 서명요청 알림 · 서명본 PDF 보관/교부
#
# 알림과 PDF 는 서명요청·서명 트랜잭션이 끝난 **뒤에** 돈다. 어느 쪽이 실패해도
# 서명요청/서명 자체는 성공으로 남는다 — 서명은 이미 봉인된 법적 행위이고,
# 알림은 부가 수단이다. 실패는 이력(sent/failed/skipped)과 signed_pdf_error 로 남긴다.
# ---------------------------------------------------------------------------
CONTRACT_NOTIFICATION_LOG = "contract_notifications"
CONTRACT_NOTIFICATION_TABLE = "yeoljeong_contract_notifications"
CONTRACT_NOTICE_RESEND_COOLDOWN_SECONDS = 300
CONTRACT_DELIVERY_COLUMNS = ("signed_pdf_path", "signed_pdf_sha256", "signed_pdf_bytes", "delivered_at", "delivery_channel")


def _run_coroutine(coro: Any) -> Any:
    """sync 서비스에서 코루틴을 돌린다. ``_run_db`` 와 달리 예외를 삼키지 않는다."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


async def _db_insert_contract_notifications(rows: list[dict[str, Any]]) -> bool:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        if not await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{CONTRACT_NOTIFICATION_TABLE}"):
            return False
        await conn.executemany(
            """
            INSERT INTO yeoljeong_contract_notifications
                (tenant_id, contract_id, event, channel, status, target_masked, error_detail)
            VALUES ($1::uuid, $2, $3, $4, $5, $6, $7)
            """,
            [
                (
                    UUID(row["tenant_id"]),
                    row["contract_id"],
                    row["event"],
                    row["channel"],
                    row["status"],
                    row["target_masked"],
                    row["error_detail"],
                )
                for row in rows
            ],
        )
        return True
    finally:
        await conn.close()


async def _db_fetch_contract_notifications(tenant_id: str, contract_id: str) -> list[dict[str, Any]] | None:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        if not await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{CONTRACT_NOTIFICATION_TABLE}"):
            return None
        rows = await conn.fetch(
            """
            SELECT id, tenant_id, contract_id, event, channel, status, target_masked, error_detail, created_at
              FROM yeoljeong_contract_notifications
             WHERE tenant_id = $1::uuid AND contract_id = $2
             ORDER BY created_at DESC, id DESC
             LIMIT 100
            """,
            UUID(tenant_id),
            contract_id,
        )
        return [{**dict(row), "id": str(row["id"]), "tenant_id": str(row["tenant_id"]), "created_at": _iso(row["created_at"])} for row in rows]
    finally:
        await conn.close()


async def _db_update_contract_delivery_columns(contract: dict[str, Any]) -> bool:
    """마이그레이션이 적용된 경우에만 계약서 컬럼에도 보관·교부 메타를 쓴다.

    값의 원본은 contract_payload 이고, 컬럼은 조회 쿼리용 사본이다. 컬럼이 아직
    없을 때 upsert 에 섞으면 계약서 저장 전체가 깨지므로 따로 갱신한다.
    """
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        present = await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'yeoljeong_contracts' AND column_name = ANY($1::text[])",
            list(CONTRACT_DELIVERY_COLUMNS),
        )
        if int(present or 0) < len(CONTRACT_DELIVERY_COLUMNS):
            return False
        result = await conn.execute(
            """
            UPDATE yeoljeong_contracts
               SET signed_pdf_path = $3, signed_pdf_sha256 = $4, signed_pdf_bytes = $5,
                   delivery_channel = CASE WHEN delivered_at IS NULL THEN $7 ELSE delivery_channel END,
                   delivered_at = COALESCE(delivered_at, $6::timestamptz)
             WHERE id = $1 AND tenant_id = $2::uuid AND deleted_at IS NULL
            """,
            str(contract.get("id") or ""),
            UUID(str(contract.get("tenant_id") or "")),
            str(contract.get("signed_pdf_path") or "") or None,
            str(contract.get("signed_pdf_sha256") or "") or None,
            int(contract.get("signed_pdf_bytes") or 0) or None,
            _pg_ts(contract.get("delivered_at")),
            str(contract.get("delivery_channel") or "") or None,
        )
        return result.endswith(" 1")
    finally:
        await conn.close()


def _append_contract_notification_logs(contract: dict[str, Any], event: str, results: list[dict[str, Any]]) -> bool:
    now = _now()
    rows = [
        {
            "id": str(uuid4()),
            "tenant_id": str(contract.get("tenant_id") or ""),
            "contract_id": str(contract.get("id") or ""),
            "event": event,
            "channel": str(item.get("channel") or ""),
            "status": str(item.get("status") or "failed"),
            "target_masked": str(item.get("target_masked") or ""),
            "error_detail": str(item.get("error_detail") or "")[:500],
            "created_at": now,
        }
        for item in results
    ]
    if not rows:
        return True
    if _db_available():
        return bool(_run_db(_db_insert_contract_notifications(rows)))
    _write_file_rows(CONTRACT_NOTIFICATION_LOG, rows + _read_file_rows(CONTRACT_NOTIFICATION_LOG))
    return True


def _contract_notification_history(tenant_id: str, contract_id: str) -> list[dict[str, Any]] | None:
    """최신순 이력. 저장소를 확인할 수 없으면 None."""
    if _db_available():
        rows = _run_db(_db_fetch_contract_notifications(tenant_id, contract_id))
        return rows if isinstance(rows, list) else None
    rows = [
        row
        for row in _read_file_rows(CONTRACT_NOTIFICATION_LOG)
        if str(row.get("tenant_id") or "") == tenant_id and str(row.get("contract_id") or "") == contract_id
    ]
    return sorted(rows, key=lambda row: str(row.get("created_at") or ""), reverse=True)


def _notify_contract_event(contract: dict[str, Any], event: str) -> dict[str, Any]:
    """알림 발송 + 이력 기록. 어떤 실패도 예외로 올리지 않는다."""
    try:
        from app.services import yeoljeong_contract_notify as contract_notify

        results = _run_coroutine(contract_notify.dispatch(contract, event))
        status = contract_notify.summarize(results)
    except Exception as exc:  # noqa: BLE001 — 알림 실패가 서명 흐름을 깨면 안 된다
        logger.warning("contract notify dispatch failed: contract=%s event=%s err=%s", contract.get("id"), event, exc)
        results = [{"channel": "dispatch", "status": "failed", "target_masked": "", "error_detail": f"{type(exc).__name__}: {exc}"[:500]}]
        status = "failed"
    try:
        logged = _append_contract_notification_logs(contract, event, results)
    except Exception as exc:  # noqa: BLE001
        logger.warning("contract notify log failed: contract=%s err=%s", contract.get("id"), exc)
        logged = False
    if not logged:
        logger.warning("contract notify history not stored: contract=%s event=%s", contract.get("id"), event)
    return {"event": event, "status": status, "channels": results, "logged": logged}


def _contract_duplicate_account_warning(contract: dict[str, Any], user: dict[str, Any]) -> dict[str, Any] | None:
    """같은 사업장에 같은 이름 또는 같은 정규화 휴대폰의 승인 계정이 2개 이상이면 경고(마스킹 목록). 발송은 막지 않는다."""
    business_id = _contract_business_id(contract)
    target_email = str(contract.get("employee_email") or "").strip().lower()
    approved = [
        row for row in _read_hr("employee_join_requests", user)
        if not row.get("deleted_at")
        and str(row.get("status") or "").strip().lower() == "approved"
        and _row_in_business(row, business_id)
    ]
    target_name = _join_name_key(contract.get("employee_name"))
    target_phones = {_join_phone_key(row) for row in approved if str(row.get("email") or "").strip().lower() == target_email}
    target_phones.add(normalize_kr_mobile(contract.get("employee_phone")))
    target_phones.discard("")
    accounts: dict[str, dict[str, Any]] = {}
    for row in approved:
        email = str(row.get("email") or "").strip().lower()
        matched = []
        if target_name and _join_name_key(row.get("name")) == target_name:
            matched.append("name")
        if _join_phone_key(row) in target_phones:
            matched.append("phone")
        if email == target_email:
            matched = matched or ["target"]
        if not matched:
            continue
        entry = accounts.setdefault(
            email,
            {
                "email_masked": _mask_email(email),
                "name": str(row.get("name") or ""),
                "phone_masked": _mask_phone(str(row.get("phone") or "")),
                "is_target": email == target_email,
                "matched_by": [],
            },
        )
        entry["matched_by"] = sorted(set(entry["matched_by"]) | set(matched))
    if len(accounts) < 2:
        return None
    listing = ", ".join(item["email_masked"] for item in accounts.values())
    return {
        "code": "duplicate_accounts",
        "message": (
            f"같은 사업장에 같은 이름 또는 같은 휴대폰의 승인 계정이 {len(accounts)}개 있습니다({listing}). "
            f"계약서는 {_mask_email(target_email)} 계정 앞으로 발송됩니다. 직원 본인이 쓰는 계정이 맞는지 확인해 주십시오"
        ),
        "accounts": list(accounts.values()),
    }


def contract_signature_duplicate_check(contract_id: str, user: dict[str, Any]) -> dict[str, Any]:
    """발송 전 화면 확인용 — 서명 요청 상태를 바꾸지 않고 중복 계정 경고만 돌려준다."""
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="서명 요청 권한이 없습니다")
    contract = _require_hr_record(_find(_read_hr("contracts", user), contract_id), user, detail="계약서를 찾을 수 없습니다")
    warning = _contract_duplicate_account_warning(contract, user)
    return {"warning": warning, "warnings": [warning] if warning else []}


def request_contract_signature_with_notice(contract_id: str, user: dict[str, Any]) -> dict[str, Any]:
    contract = request_contract_signature(contract_id, user)
    try:
        warning = _contract_duplicate_account_warning(contract, user)
    except Exception:  # noqa: BLE001
        logger.exception("contract duplicate-account warning failed: contract=%s", contract.get("id"))
        warning = None
    return {
        "contract": contract,
        "notify": _notify_contract_event(contract, "signature_requested"),
        "bundle_notice": _signature_bundle_notice(contract, user),
        "warning": warning,
        "warnings": [warning] if warning else [],
    }


def _signature_bundle_notice(contract: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """같은 직원·사업자의 서명요청 계약이 이미 있으면 직원이 한 번에 서명한다는 안내. 실패해도 발송은 영향받지 않는다."""
    try:
        siblings = _requested_siblings(contract, _read_hr("contracts", user), only_alive=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("contract bundle notice failed: contract=%s err=%s", contract.get("id"), exc)
        return {"count": 1, "contract_ids": [str(contract.get("id") or "")], "message": ""}
    ids = [str(contract.get("id") or ""), *[str(row.get("id") or "") for row in siblings]]
    message = f"직원은 {len(ids)}건을 한 번에 서명합니다" if len(ids) > 1 else ""
    return {"count": len(ids), "contract_ids": ids, "message": message}


# ---------------------------------------------------------------------------
# 통장사본 판독 번호 → 미서명 계약서 자동 반영 (ACCT-OBYS-BANKBOOK-OCR-AUTO-APPLY-20261010)
#
# 통장사본 업로드·재판독·백필 스크립트가 모두 이 함수들을 쓴다. 전체 번호는 로그·감사·반환 행에
# 남기지 않는다(끝 4자리만). 서명 완료 계약은 읽기 대상도 아니다. 동기 함수이므로 이벤트 루프 안에서는
# asyncio.to_thread 로 부른다(_run_db 는 실행 중인 루프 안에서는 조용히 None 을 돌려준다).
# ---------------------------------------------------------------------------
BANKBOOK_AUTOFILL_ACTOR = "acct-bankbook-autofill@system.local"
BANKBOOK_AUTOFILL_STATUSES = frozenset({"draft", "requested"})
CONTRACT_AUDIT_RESOURCE = "contract"
BANKBOOK_AUTOFILL_ACTION = "contract.bank_account_autofilled"


def account_last4(number: Any) -> str:
    digits = re.sub(r"\D", "", str(number or ""))
    return f"…{digits[-4:]}" if len(digits) >= 4 else "…"


def bankbook_autofill_actor(tenant_id: str) -> dict[str, Any]:
    """자동 반영을 수행하는 시스템 주체. 지정한 테넌트의 계약만 읽고 쓴다."""
    return {
        "email": BANKBOOK_AUTOFILL_ACTOR,
        "user_role": "system",
        "is_admin": True,
        "tenant_id": tenant_id,
        "current_membership": {"tenant_id": tenant_id, "status": "active", "role": "admin"},
    }


def contract_account_autofill_skip_reason(contract: dict[str, Any], number: str | None, *, tenant_id: str) -> str:
    """자동 반영 대상이 아니면 사유 코드, 대상이면 빈 문자열. 서명 완료 등 draft/requested 밖은 항상 제외.

    number 가 None 이면 번호와 무관한 대상 여부만 본다(번호를 읽기 전에 판독 비용을 아끼는 용도)."""
    if contract.get("deleted_at"):
        return "deleted"
    if str(contract.get("tenant_id") or "").strip() != tenant_id:
        return "tenant_mismatch"
    status = str(contract.get("status") or "").strip().lower()
    if status not in BANKBOOK_AUTOFILL_STATUSES:
        return f"status_{status or 'unknown'}"
    if str(contract.get("bank_account_number") or "").strip():
        return "already_has_number"
    masked = str(contract.get("bank_account_masked") or "").strip()
    if not masked:
        return "no_masked"
    if number is None:
        return ""
    if not str(number).strip():
        return "unreadable"
    if not bankbook_extract.account_matches_masked(number, masked):
        return "mismatch"
    return ""


def autofill_contract_bank_account(
    contract: dict[str, Any],
    number: str,
    user: dict[str, Any],
    *,
    source: str,
    apply: bool = True,
    reissue: bool = True,
) -> dict[str, Any]:
    """계약 한 건에 판독된 전체 계좌번호를 채운다. 입력 contract 는 바꾸지 않는다.

    requested 계약은 내용이 바뀌므로 draft 로 되돌리고 기존 서명 토큰을 죽인 뒤 같은 서명요청 경로로
    새 요청을 자동 재발행한다. 재발행이 실패해도 번호 반영은 유지되고 행에 reissue_error 가 남는다.
    """
    tenant_id = _tenant_id(user)
    previous_status = str(contract.get("status") or "").strip().lower()
    row: dict[str, Any] = {
        "contract_id": str(contract.get("id") or ""),
        "employee": str(contract.get("employee_name") or ""),
        "status": str(contract.get("status") or ""),
        "action": "skip",
        "reason": "",
        "last4": "",
        "revoked_request": False,
        "reissued": False,
        "reissue_error": "",
    }
    reason = contract_account_autofill_skip_reason(contract, number, tenant_id=tenant_id)
    if not reason:
        try:
            normalized = _contract_account_number({"bank_account_number": number})
        except HTTPException:
            reason = "invalid_number"
    if reason:
        row["reason"] = reason
        return row
    row["last4"] = account_last4(normalized)
    row["revoked_request"] = previous_status == "requested"
    if not apply:
        row["action"] = "would_fill"
        return row
    updated = dict(contract)
    updated["bank_account_number"] = normalized
    if row["revoked_request"]:
        updated["status"] = "draft"
        _revoke_contract_signature_request(updated)
    updated["updated_at"] = _now()
    _write_hr_record("contracts", updated, user)
    row["action"] = "fill"
    if row["revoked_request"] and reissue:
        try:
            request_contract_signature_with_notice(row["contract_id"], user)
            row["reissued"] = True
        except Exception as exc:  # noqa: BLE001 — 재발행 실패가 이미 반영된 번호를 되돌리지 않는다
            row["reissue_error"] = type(exc).__name__
            logger.warning("bankbook autofill reissue failed: contract=%s err=%s", row["contract_id"], type(exc).__name__)
    _append_employment_audit(
        tenant_id=tenant_id,
        business_id=str(updated.get("business_id") or ""),
        actor=_email(user),
        action=BANKBOOK_AUTOFILL_ACTION,
        resource_type=CONTRACT_AUDIT_RESOURCE,
        resource_id=row["contract_id"],
        details={
            "source": source,
            "bank_account_last4": row["last4"],
            "previous_status": previous_status,
            "signature_request_revoked": row["revoked_request"],
            "signature_reissued": row["reissued"],
            "signature_reissue_error": row["reissue_error"],
        },
    )
    logger.info(
        "bankbook autofill: contract=%s last4=%s reissued=%s source=%s",
        row["contract_id"], row["last4"], row["reissued"], source,
    )
    return row


def autofill_employee_contract_accounts(
    number: str,
    *,
    employee_request_id: str,
    employee_email: str,
    user: dict[str, Any],
    source: str,
    contracts: list[dict[str, Any]] | None = None,
    apply: bool = True,
) -> list[dict[str, Any]]:
    """같은 직원(가입요청 id 또는 이메일)의 draft/requested 계약에 번호를 채운다. 대상 계약마다 한 행."""
    _tenant_id(user)
    rows = contracts if contracts is not None else _read_hr("contracts", user)
    return [
        autofill_contract_bank_account(contract, number, user, source=source, apply=apply)
        for contract in rows
        if _contract_belongs_to(contract, employee_email=employee_email, employee_request_id=employee_request_id)
    ]


def _bankbook_autofill_timeout_sec() -> float:
    try:
        return max(1.0, float(os.getenv("OBYS_BANKBOOK_AUTOFILL_TIMEOUT_SEC") or 20.0))
    except ValueError:
        return 20.0


async def _autofill_contracts_from_bankbook(record: dict[str, Any], tenant_id: str, *, source: str) -> list[dict[str, Any]]:
    """판독이 끝난 통장사본 레코드로 계약을 채운다. 업로드 응답을 붙잡지 않도록 시간 상한을 걸고 어떤 실패도 올리지 않는다."""
    fields = record.get("extracted_fields") if isinstance(record.get("extracted_fields"), dict) else {}
    number = str(fields.get("bank_account_number") or "").strip()
    if (
        record.get("extract_status") != bankbook_extract.STATUS_EXTRACTED
        or not number
        or str(record.get("status") or "").strip().lower() == "superseded"
    ):
        return []
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                autofill_employee_contract_accounts,
                number,
                employee_request_id=str(record.get("employee_request_id") or ""),
                employee_email=str(record.get("employee_email") or ""),
                user=bankbook_autofill_actor(tenant_id),
                source=source,
            ),
            timeout=_bankbook_autofill_timeout_sec(),
        )
    except asyncio.TimeoutError:
        logger.warning("bankbook autofill timed out: document=%s", record.get("id"))
    except Exception as exc:  # noqa: BLE001 — 자동 반영 실패가 업로드·재판독을 막지 않는다
        logger.warning("bankbook autofill failed: document=%s err=%s", record.get("id"), type(exc).__name__)
    return []


def resend_contract_signature_notice(contract_id: str, user: dict[str, Any]) -> dict[str, Any]:
    tenant_id = _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="서명 요청 재발송 권한이 없습니다")
    contract = _require_hr_record(_find(_read_hr("contracts", user), contract_id), user, detail="계약서를 찾을 수 없습니다")
    if str(contract.get("status") or "") != "requested":
        raise HTTPException(status_code=409, detail="서명 요청 상태의 계약서만 알림을 재발송할 수 있습니다")
    history = _contract_notification_history(tenant_id, str(contract.get("id") or ""))
    if history is None:
        # 이력을 못 읽으면 rate limit 도 못 건다 — 열어두지 않고 막는다.
        raise HTTPException(status_code=503, detail="알림 발송 이력을 확인할 수 없어 재발송할 수 없습니다")
    stamps = [
        stamp
        for stamp in (_pg_ts(row.get("created_at")) for row in history if row.get("event") == "signature_requested")
        if stamp
    ]
    if stamps:
        last_sent = max(stamps)
        elapsed = (_now_dt() - last_sent).total_seconds()
        if elapsed < CONTRACT_NOTICE_RESEND_COOLDOWN_SECONDS:
            wait = int(CONTRACT_NOTICE_RESEND_COOLDOWN_SECONDS - elapsed) + 1
            raise HTTPException(status_code=429, detail=f"서명 요청 알림은 5분에 한 번만 보낼 수 있습니다. {wait}초 후 다시 시도하십시오")
    return {"contract_id": str(contract.get("id") or ""), "notify": _notify_contract_event(contract, "signature_requested")}


def _contract_pdf_root() -> Path:
    configured = str(os.getenv("OBYS_UPLOAD_ROOT") or "").strip()
    return Path(configured) if configured else DATA_DIR / "uploads" / "ledgers"


def _contract_pdf_relpath(contract: dict[str, Any]) -> Path:
    tenant = str(UUID(str(contract.get("tenant_id") or "")))
    digest = hashlib.sha256(str(contract.get("id") or "").encode("utf-8")).hexdigest()[:32]
    return Path(tenant) / "contracts" / f"{digest}.signed.pdf"


def _verified_signed_pdf_path(contract: dict[str, Any]) -> Path | None:
    relative = str(contract.get("signed_pdf_path") or "")
    expected = str(contract.get("signed_pdf_sha256") or "")
    if not relative or not expected:
        return None
    root = _contract_pdf_root().resolve()
    path = (root / relative).resolve()
    if root not in path.parents or not path.is_file():
        return None
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        logger.error("signed contract pdf hash mismatch: contract=%s", contract.get("id"))
        return None
    return path


CONTRACT_PDF_PATCH_FIELDS = (
    "signed_pdf_path",
    "signed_pdf_sha256",
    "signed_pdf_bytes",
    "signed_pdf_generated_at",
    "signed_pdf_error",
)


async def _db_persist_contract_delivery(
    contract: dict[str, Any], new_history: list[dict[str, Any]], delivered_at: str, delivery_channel: str
) -> bool:
    """서명 뒤 가변 메타만 서명된 행에 합친다. 서명 원본 필드는 SET 에 없고, 이력은 `||` 로 덧붙이며, 교부 시각은 처음 한 번만 쓴다."""
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        if not await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", "public.yeoljeong_contracts"):
            return False
        patch = {key: contract[key] for key in CONTRACT_PDF_PATCH_FIELDS if key in contract}
        row = await conn.fetchrow(
            """
            UPDATE yeoljeong_contracts
               SET contract_payload = jsonb_set(
                       (contract_payload || $3::jsonb)
                       || CASE WHEN COALESCE(contract_payload->>'delivered_at', '') = '' AND $5::text <> ''
                               THEN jsonb_build_object('delivered_at', $5::text, 'delivery_channel', $6::text)
                               ELSE '{}'::jsonb END,
                       '{signed_pdf_history}',
                       COALESCE(contract_payload->'signed_pdf_history', '[]'::jsonb) || $4::jsonb,
                       true),
                   updated_at = $7::timestamptz
             WHERE id = $1 AND tenant_id = $2::uuid AND status = 'signed' AND deleted_at IS NULL
         RETURNING id
            """,
            str(contract.get("id") or ""),
            _record_tenant_uuid(contract),
            json.dumps(patch, ensure_ascii=False),
            json.dumps(new_history, ensure_ascii=False),
            delivered_at,
            delivery_channel,
            _pg_ts(_now()),
        )
        return row is not None
    finally:
        await conn.close()


def _persist_contract_delivery(
    contract: dict[str, Any], user: dict[str, Any] | None, new_history: list[dict[str, Any]] | None = None
) -> None:
    """서명된 계약의 PDF·교부 메타만 저장한다. 전체 행 덮어쓰기(upsert)가 아니므로 서명 원본·이미지·서명 시각을 건드릴 수 없다."""
    tenant_id = _tenant_id(user)
    if str(contract.get("tenant_id") or "").strip() != tenant_id:
        raise HTTPException(status_code=403, detail="다른 테넌트의 데이터는 저장할 수 없습니다")
    history = list(new_history or [])
    delivered_at = str(contract.get("delivered_at") or "")
    delivery_channel = str(contract.get("delivery_channel") or "")
    if _db_available():
        if not _run_coroutine(_db_persist_contract_delivery(contract, history, delivered_at, delivery_channel)):
            raise HTTPException(status_code=404, detail="서명 완료된 계약서를 찾을 수 없습니다")
        _run_db(_db_update_contract_delivery_columns(contract))
        return
    with _CONTRACT_FILE_COMMIT_LOCK:
        rows = _read_file_rows("contracts")
        stored = _find(rows, str(contract.get("id") or ""))
        if (
            not stored
            or stored.get("deleted_at")
            or str(stored.get("tenant_id") or "").strip() != tenant_id
            or str(stored.get("status") or "") != "signed"
        ):
            raise HTTPException(status_code=404, detail="서명 완료된 계약서를 찾을 수 없습니다")
        for key in CONTRACT_PDF_PATCH_FIELDS:
            if key in contract:
                stored[key] = contract[key]
        if history:
            stored["signed_pdf_history"] = list(stored.get("signed_pdf_history") or []) + history
        if delivered_at and not stored.get("delivered_at"):
            stored["delivered_at"] = delivered_at
            stored["delivery_channel"] = delivery_channel
        _write_file_rows("contracts", rows)


def _snapshot_digest(snapshot: dict[str, Any]) -> str:
    encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _contract_integrity_problems(contract: dict[str, Any]) -> tuple[list[str], list[str], str]:
    """서명된 계약의 봉인 해시를 현재 저장 내용에서 다시 계산한다. (문제 코드, 달라진 키, 현재 해시).

    스냅샷과 해시가 둘 다 없는 옛 서명본은 비교할 기준이 없어 위반으로 보지 않는다(PDF 모듈이 따로 거절한다).
    """
    recorded = str(contract.get("signed_snapshot_sha256") or "")
    snapshot = contract.get("signed_snapshot")
    if not recorded and not snapshot:
        return [], [], ""
    problems: list[str] = []
    if not recorded or not isinstance(snapshot, dict) or not snapshot:
        return ["snapshot_missing"], [], ""
    if _snapshot_digest(snapshot) != recorded:
        problems.append("snapshot_hash_mismatch")
    current, current_sha = _signed_contract_snapshot(contract)
    changed: list[str] = []
    if current_sha != recorded:
        problems.append("payload_diverged_from_snapshot")
        changed = sorted(key for key in set(current) | set(snapshot) if current.get(key) != snapshot.get(key))
    # signature_data_uri 는 스냅샷 해시에서 빠져 있다. 이미지 자체는 스냅샷에 봉인된 signature_sha256 과 대조한다.
    sealed_image_sha = str(snapshot.get("signature_sha256") or "")
    prefix = "data:image/png;base64,"
    uri = str(contract.get("signature_data_uri") or "")
    try:
        image_sha = hashlib.sha256(base64.b64decode(uri[len(prefix) :], validate=True)).hexdigest() if uri.startswith(prefix) else ""
    except (binascii.Error, ValueError):
        image_sha = ""
    if sealed_image_sha and image_sha != sealed_image_sha:
        problems.append("signature_image_mismatch")
        changed = sorted({*changed, "signature_data_uri"})
    return problems, changed, current_sha


def _enforce_contract_integrity(contract: dict[str, Any], user: dict[str, Any] | None, *, action: str) -> None:
    """서명 후 내용이 바뀌었으면 409 와 감사 행 `contract.integrity_violation` 을 남긴다. 값은 적지 않고 키 이름만 적는다."""
    problems, changed, current_sha = _contract_integrity_problems(contract)
    if not problems:
        return
    _append_contract_audit(
        contract,
        user,
        "contract.integrity_violation",
        {
            "attempted": action,
            "problems": problems,
            "changed_fields": changed,
            "expected_sha256": str(contract.get("signed_snapshot_sha256") or ""),
            "actual_sha256": current_sha,
        },
    )
    logger.error("contract integrity violation: contract=%s action=%s problems=%s", contract.get("id"), action, problems)
    raise HTTPException(
        status_code=409,
        detail="서명 이후 계약서 내용이 변경된 흔적이 있어 PDF 를 제공하지 않습니다. 관리자에게 문의하십시오",
    )


def _write_private_contract_pdf(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(data)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _archive_prior_signed_pdf(contract: dict[str, Any]) -> dict[str, Any] | None:
    """덮어쓰기 직전 PDF 를 sha 이름의 사본으로 보존하고 이력 항목을 만든다. 직전 PDF 가 없으면 None."""
    prior_sha = str(contract.get("signed_pdf_sha256") or "")
    prior_rel = str(contract.get("signed_pdf_path") or "")
    if not prior_sha:
        return None
    entry: dict[str, Any] = {
        "sha256": prior_sha,
        "path": prior_rel,
        "bytes": int(contract.get("signed_pdf_bytes") or 0),
        "generated_at": str(contract.get("signed_pdf_generated_at") or ""),
        "archived": False,
    }
    try:
        root = _contract_pdf_root().resolve()
        source = (root / prior_rel).resolve()
        if prior_rel and root in source.parents and source.is_file():
            data = source.read_bytes()
            actual = hashlib.sha256(data).hexdigest()
            relative = Path(prior_rel)
            archive_rel = relative.with_name(f"{relative.stem}.{actual[:16]}.prev.pdf")
            archive = root / archive_rel
            if not archive.exists():
                _write_private_contract_pdf(archive, data)
            entry["path"] = str(archive_rel)
            entry["archived"] = True
            if actual != prior_sha:
                entry["file_sha256"] = actual
    except Exception as exc:  # noqa: BLE001 — 보존 실패가 재생성을 막지 않는다. 이력에는 sha 와 실패가 남는다
        logger.error("prior signed pdf not archived: contract=%s err=%s", contract.get("id"), exc)
        entry["archive_error"] = f"{type(exc).__name__}"[:80]
    return entry


async def _db_business_trade_name(business_id: str, tenant_id: UUID) -> dict[str, Any]:
    """사업장의 사업자등록증 상호. 행이 있으면 {"trade_name": 값|None}, 없으면 {}. 컬럼이 아직 없어도 읽기는 깨지지 않는다."""
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        row = await conn.fetchrow(
            "SELECT to_jsonb(b)->>'trade_name' AS trade_name FROM yeoljeong_businesses b "
            "WHERE b.id = $1 AND b.tenant_id = $2 AND b.deleted_at IS NULL",
            business_id,
            tenant_id,
        )
    finally:
        await conn.close()
    return {} if row is None else {"trade_name": row["trade_name"]}


def _business_trade_name(business_id: str, tenant_id: str, record: dict[str, Any]) -> str:
    """도장 상호 1순위. DB 에서 사업장 행을 찾았으면 DB 가 정본이다(비워 둔 것도 정본 — 파일 설정의 옛 값으로 되돌아가지 않는다).

    DB 를 쓸 수 없을 때만 설정 파일 사업장 레코드의 tradeName 을 본다.
    """
    if business_id and tenant_id:
        try:
            tenant_uuid = UUID(tenant_id)
        except ValueError:
            tenant_uuid = None
        if tenant_uuid is not None:
            found = _run_db(_db_business_trade_name(business_id, tenant_uuid))
            if isinstance(found, dict) and found:
                return str(found.get("trade_name") or "").strip()
    return str(record.get("tradeName") or record.get("trade_name") or "").strip()


def _contract_seal_inputs(contract: dict[str, Any], *, registered_trade_name: bool = True) -> dict[str, Any] | None:
    """서명 시점의 사용자 도장 입력. 상호는 사업장 trade_name → 계약서 employer_name → 사업장 name 순이다.

    사업자등록증 상호가 저장된 계약서 값보다 우선한다(CEO 지시 2026-10-16). 찾지 못해도 PDF 는 만든다.
    registered_trade_name=False 는 trade_name 이 생기기 전에 서명돼 고정값이 없는 계약서의 재생성용이다.
    """
    try:
        snapshot = contract.get("signed_snapshot") if isinstance(contract.get("signed_snapshot"), dict) else {}

        def pick(*keys: str) -> str:
            for source in (snapshot, contract):
                for key in keys:
                    value = str(source.get(key) or "").strip()
                    if value:
                        return value
            return ""

        business_id = pick("business_id", "businessId")
        business = _business_record_for_id(business_id)
        tenant_id = str(contract.get("tenant_id") or snapshot.get("tenant_id") or "").strip()
        company_name = (
            (_business_trade_name(business_id, tenant_id, business) if registered_trade_name else "")
            or pick("employer_name", "employerName")
            or str(business.get("name") or "").strip()
        )
        representative = pick("employer_representative", "employerRepresentative") or str(business.get("representative") or "").strip()
        entity_type = pick("employer_entity_type", "employerEntityType") or _business_entity_type(business)
        return {
            "kind": yeoljeong_company_seal.kind_for(entity_type, company_name),
            # 밑줄→공백은 서명 시점에 고정하는 값에만 적용한다. 고정값이 없는 옛 서명본(registered_trade_name=False)은 원문 그대로다.
            "company_name": yeoljeong_company_seal.display_name(company_name) if registered_trade_name else company_name,
            "representative": representative,
        }
    except Exception as exc:  # noqa: BLE001 — 도장 정보를 못 찾아도 서명본 PDF 는 만든다
        logger.warning("contract seal inputs unavailable: contract=%s err=%s", contract.get("id"), exc)
        return None


def _frozen_contract_seal(contract: dict[str, Any]) -> dict[str, Any] | None:
    """서명 시점에 서버가 고정한 도장 입력(_apply_contract_signature). 저장 API 는 이 필드를 버리므로 서버 값이다."""
    saved = contract.get("signed_pdf_seal")
    if isinstance(saved, dict) and str(saved.get("company_name") or "").strip():
        return {key: str(saved.get(key) or "") for key in ("kind", "company_name", "representative")}
    return None


def _store_signed_contract_pdf(
    contract: dict[str, Any], user: dict[str, Any] | None, *, reason: str = "post_sign"
) -> dict[str, Any]:
    """봉인 스냅샷으로 PDF 를 만들어 보관하고 계약서에 메타를 남긴다. 예외를 올리지 않는다.

    직전 PDF 가 있으면 덮어쓰기 전에 사본을 보존하고 append-only signed_pdf_history 와 감사 행에 남긴다.
    """
    result: dict[str, Any]
    new_history: list[dict[str, Any]] = []
    try:
        from app.services import yeoljeong_contract_pdf as contract_pdf

        # 서명 후 사업장 상호가 바뀌어도 이미 서명된 계약서의 도장은 바뀌지 않는다.
        # 고정값이 없는 서명본은 trade_name 도입 전에 서명된 것이라 현재 trade_name 을 쓰지 않는다.
        seal_inputs = _frozen_contract_seal(contract) or _contract_seal_inputs(contract, registered_trade_name=False)
        data = contract_pdf.render_signed_contract_pdf(contract, seal=seal_inputs)
        relative = _contract_pdf_relpath(contract)
        path = _contract_pdf_root() / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(data).hexdigest()
        prior = _archive_prior_signed_pdf(contract)
        if prior is not None:
            prior.update({"replaced_at": _now(), "replaced_by_sha256": digest, "reason": reason})
            new_history.append(prior)
            contract["signed_pdf_history"] = list(contract.get("signed_pdf_history") or []) + [prior]
        _write_private_contract_pdf(path, data)
        contract["signed_pdf_path"] = str(relative)
        contract["signed_pdf_sha256"] = digest
        contract["signed_pdf_bytes"] = len(data)
        contract["signed_pdf_generated_at"] = _now()
        contract["signed_pdf_error"] = ""
        result = {"status": "stored", "sha256": digest, "bytes": len(data)}
    except Exception as exc:  # noqa: BLE001 — 서명은 유지하고 실패만 기록한다
        error = type(exc).__name__
        snapshot = contract.get("signed_snapshot")
        full = isinstance(snapshot, dict) and snapshot.get("contract_show_full_rrn") is True
        if not full and contract.get("contract_show_full_rrn") is not True:
            error = f"{error}: {exc}"
        logger.error("signed contract pdf failed: contract=%s err=%s", contract.get("id"), error)
        contract["signed_pdf_error"] = f"{_now()} {error}"[:500]
        result = {"status": "failed", "error": contract["signed_pdf_error"]}
    try:
        _persist_contract_delivery(contract, user, new_history)
    except Exception as exc:  # noqa: BLE001
        logger.error("signed contract pdf meta not recorded: contract=%s err=%s", contract.get("id"), exc)
        result = {**result, "recorded": False}
        return result
    for entry in new_history:
        _append_contract_audit(
            contract,
            user,
            "contract.pdf_regenerated",
            {
                "from_sha256": entry.get("sha256", ""),
                "to_sha256": entry.get("replaced_by_sha256", ""),
                "archived_path": entry.get("path", ""),
                "archived": bool(entry.get("archived")),
                "reason": reason,
            },
        )
    return result


def _deliver_signed_contract(contract: dict[str, Any], user: dict[str, Any] | None) -> dict[str, Any]:
    signed_pdf = _store_signed_contract_pdf(contract, user)
    employment = _sync_employment_after_signature(contract, user)
    return {
        "contract": contract,
        "signed_pdf": signed_pdf,
        "employment": employment,
        "notify": _notify_contract_event(contract, "signed"),
    }


def sign_contract_and_deliver(payload: dict[str, Any], user: dict[str, Any] | None = None) -> dict[str, Any]:
    if _bundle_contract_ids(payload):
        signed = sign_contract_bundle(payload, user)
        results = [_deliver_signed_contract(contract, user) for contract in signed["contracts"]]
        primary = next(item for item in results if item["contract"].get("id") == signed["primary_id"])
        if len(results) == 1:
            return primary
        return {
            **primary,
            "bundle": {
                "bundle_id": signed["bundle_id"],
                "contract_ids": signed["contract_ids"],
                "results": [
                    {
                        "contract_id": item["contract"].get("id"),
                        "signed_at": item["contract"].get("signed_at"),
                        "signed_pdf": item["signed_pdf"],
                        "employment": item["employment"],
                        "notify": item["notify"],
                    }
                    for item in results
                ],
            },
        }
    return _deliver_signed_contract(sign_contract(payload, user), user)


def regenerate_signed_contract_pdf(contract_id: str, user: dict[str, Any]) -> dict[str, Any]:
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="서명본 PDF 재생성 권한이 없습니다")
    contract = _require_hr_record(_find(_read_hr("contracts", user), contract_id), user, detail="계약서를 찾을 수 없습니다")
    if str(contract.get("status") or "") != "signed":
        raise HTTPException(status_code=409, detail="서명 완료 계약서만 PDF 를 만들 수 있습니다")
    _enforce_contract_integrity(contract, user, action="regenerate")
    return {
        "contract_id": str(contract.get("id") or ""),
        "signed_pdf": _store_signed_contract_pdf(contract, user, reason="admin_regenerate"),
    }


def _authorize_signed_pdf(contract_id: str, user: dict[str, Any]) -> tuple[dict[str, Any], Path, str, bool]:
    """서명본 PDF 접근 권한 검사. (계약, 파일, 파일명, 당사자 본인 교부 여부) 를 돌려준다. 교부 기록은 남기지 않는다."""
    denied = HTTPException(status_code=403, detail="이 계약서 PDF 에 접근할 권한이 없습니다")
    _tenant_id(user)
    _require_owner_path_admin(user, "이 계약서 PDF 에 접근할 권한이 없습니다")
    try:
        contract = _require_hr_record(_find(_read_hr("contracts", user), contract_id), user, detail="")
    except HTTPException as exc:
        if exc.status_code == 404:
            raise denied from None
        raise
    email = _email(user)
    admin = _is_admin(user)
    is_party = bool(email) and email == str(contract.get("employee_email") or "").strip().lower()
    if not admin and not is_party:
        raise denied
    if str(contract.get("status") or "") != "signed":
        raise HTTPException(status_code=409, detail="서명 완료 계약서만 PDF 를 내려받을 수 있습니다")
    _enforce_contract_integrity(contract, user, action="download")
    path = _verified_signed_pdf_path(contract)
    if path is None:
        stored = _store_signed_contract_pdf(contract, user, reason="download_repair")
        path = _verified_signed_pdf_path(contract) if stored.get("status") == "stored" else None
        if path is None:
            raise HTTPException(status_code=503, detail="서명본 PDF 를 준비하지 못했습니다. 관리자에게 재생성을 요청하십시오")
    return contract, path, _signed_pdf_filename(contract), is_party and not admin


def _signed_pdf_filename(contract: dict[str, Any]) -> str:
    title = str(contract.get("print_title") or "계약서")
    filename = f"{_safe_filename(title)}_{str(contract.get('employee_name') or '').strip() or 'signed'}_서명본.pdf"
    return _safe_filename(filename)


def _record_signed_pdf_delivery(contract: dict[str, Any], user: dict[str, Any], email: str) -> None:
    """교부 기록: 최초 교부 시각은 덮어쓰지 않고, 매 다운로드는 이력에 남긴다."""
    if not contract.get("delivered_at"):
        contract["delivered_at"] = _now()
        contract["delivery_channel"] = "download"
        try:
            _persist_contract_delivery(contract, user)
        except Exception as exc:  # noqa: BLE001
            logger.error("contract delivery not recorded: contract=%s err=%s", contract.get("id"), exc)
    try:
        from app.services.yeoljeong_contract_notify import mask_email

        _append_contract_notification_logs(
            contract, "delivered", [{"channel": "download", "status": "sent", "target_masked": mask_email(email)}]
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("contract delivery log failed: contract=%s err=%s", contract.get("id"), exc)


def signed_contract_pdf_for_download(
    contract_id: str, user: dict[str, Any], client: dict[str, Any] | None = None
) -> tuple[Path, str]:
    """관리자와 계약 당사자 본인만. 다른 테넌트·제3자는 존재 여부와 무관하게 403."""
    contract, path, filename, party_only = _authorize_signed_pdf(contract_id, user)
    if party_only:
        _record_signed_pdf_delivery(contract, user, _email(user))
    _append_contract_audit(contract, user, "contract.signed_pdf_access", {"channel": "direct", "client": client or {}})
    return path, filename


# ---------------------------------------------------------------------------
# 서명본 PDF 1회용 다운로드 링크
#
# 카카오톡·네이버 앱 안 브라우저(WebView)와 일부 iOS Safari 는 blob URL + download 속성 저장이
# 동작하지 않는다. 화면은 이 링크를 새 창으로 열어 휴대폰 PDF 보기로 넘긴다.
# 토큰은 서버에 sha256 해시만 두고, 5분 안에 한 번만 열린다. 권한 검사는 발급 시점에
# signed_contract_pdf_for_download 와 같은 _authorize_signed_pdf 로 한다.
# ---------------------------------------------------------------------------
SIGNED_PDF_LINK_LOG = "contract_pdf_links"
SIGNED_PDF_LINK_TABLE = "yeoljeong_contract_pdf_links"
SIGNED_PDF_LINK_TTL_SECONDS = 300
SIGNED_PDF_LINK_RANGE_GRACE_SECONDS = 60
SIGNED_PDF_LINK_RANGE_MAX_HITS = 16
SIGNED_PDF_LINK_PATH = "/api/v1/yeoljeong-finance/contracts/signed-pdf/t/"
_SIGNED_PDF_LINK_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,128}")
_SIGNED_PDF_LINK_LOCK = threading.Lock()


def _signed_pdf_link_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def _db_insert_signed_pdf_link(row: dict[str, Any]) -> bool:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        if not await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{SIGNED_PDF_LINK_TABLE}"):
            return False
        await conn.execute(
            "DELETE FROM yeoljeong_contract_pdf_links WHERE expires_at < $1::timestamptz",
            row["created_at"] - timedelta(days=1),
        )
        await conn.execute(
            """
            INSERT INTO yeoljeong_contract_pdf_links
                (token_hash, tenant_id, contract_id, record_delivery, expires_at, created_at)
            VALUES ($1, $2::uuid, $3, $4, $5::timestamptz, $6::timestamptz)
            """,
            row["token_hash"], UUID(row["tenant_id"]), row["contract_id"], row["record_delivery"],
            row["expires_at"], row["created_at"],
        )
        return True
    finally:
        await conn.close()


def _classify_signed_pdf_link(used_at: Any, expires_at: Any, now: datetime) -> str:
    """ok(미사용) / used_recent(사용 직후 Range 이어받기 유예 안) / gone(만료·재사용)."""
    expires = _pg_ts(expires_at)
    if expires is None or expires <= now:
        return "gone"
    if not used_at:
        return "ok"
    used = _pg_ts(used_at)
    if used is not None and used + timedelta(seconds=SIGNED_PDF_LINK_RANGE_GRACE_SECONDS) > now:
        return "used_recent"
    return "gone"


async def _db_peek_signed_pdf_link(token_hash: str, now: datetime) -> tuple[str, dict[str, Any] | None]:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        if not await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{SIGNED_PDF_LINK_TABLE}"):
            return "missing", None
        row = await conn.fetchrow(
            "SELECT tenant_id, contract_id, record_delivery, used_at, expires_at "
            "FROM yeoljeong_contract_pdf_links WHERE token_hash = $1",
            token_hash,
        )
        if row is None:
            return "missing", None
        status = _classify_signed_pdf_link(row["used_at"], row["expires_at"], now)
        return status, {
            "tenant_id": str(row["tenant_id"]),
            "contract_id": str(row["contract_id"]),
            "record_delivery": bool(row["record_delivery"]),
        }
    finally:
        await conn.close()


async def _db_consume_signed_pdf_link(token_hash: str, now: datetime, client_key: str) -> bool:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        row = await conn.fetchrow(
            """
            UPDATE yeoljeong_contract_pdf_links
               SET used_at = $2::timestamptz, used_by = $3
             WHERE token_hash = $1 AND used_at IS NULL AND expires_at > $2::timestamptz
            RETURNING 1
            """,
            token_hash, now, client_key,
        )
        return row is not None
    finally:
        await conn.close()


async def _db_grant_signed_pdf_link_range(token_hash: str, now: datetime, client_key: str) -> int:
    """사용 직후 유예 안에서, 같은 요청자에게, 상한 안에서만 허용하고 허용 횟수(1부터)를 돌려준다. 거절은 0."""
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        hits = await conn.fetchval(
            """
            UPDATE yeoljeong_contract_pdf_links
               SET range_hits = range_hits + 1
             WHERE token_hash = $1
               AND used_at IS NOT NULL
               AND expires_at > $2::timestamptz
               AND used_at > $2::timestamptz - make_interval(secs => $5::double precision)
               AND used_by = $3 AND used_by <> ''
               AND range_hits < $4
            RETURNING range_hits
            """,
            token_hash, now, client_key, SIGNED_PDF_LINK_RANGE_MAX_HITS, float(SIGNED_PDF_LINK_RANGE_GRACE_SECONDS),
        )
        return int(hits or 0)
    finally:
        await conn.close()


def _peek_signed_pdf_link(token_hash: str) -> tuple[str, dict[str, Any] | None]:
    """소모하지 않고 상태만 본다. ok / used_recent / gone / missing."""
    now = _now_dt()
    if _db_available():
        try:
            return _run_coroutine(_db_peek_signed_pdf_link(token_hash, now))
        except Exception as exc:  # noqa: BLE001
            logger.error("signed pdf link lookup failed: %s", type(exc).__name__)
            raise HTTPException(status_code=503, detail="다운로드 링크를 확인하지 못했습니다. 잠시 뒤 다시 시도하십시오") from None
    with _SIGNED_PDF_LINK_LOCK:
        row = next((item for item in _read_file_rows(SIGNED_PDF_LINK_LOG) if item.get("token_hash") == token_hash), None)
    if row is None:
        return "missing", None
    return _classify_signed_pdf_link(row.get("used_at"), row.get("expires_at"), now), {
        "tenant_id": str(row.get("tenant_id") or ""),
        "contract_id": str(row.get("contract_id") or ""),
        "record_delivery": bool(row.get("record_delivery")),
    }


def _consume_signed_pdf_link(token_hash: str, client_key: str) -> bool:
    """원자적으로 한 번만 True. 파일·계약 검증이 모두 끝난 뒤에만 부른다."""
    now = _now_dt()
    if _db_available():
        try:
            return _run_coroutine(_db_consume_signed_pdf_link(token_hash, now, client_key))
        except Exception as exc:  # noqa: BLE001
            logger.error("signed pdf link consume failed: %s", type(exc).__name__)
            raise HTTPException(status_code=503, detail="다운로드 링크를 확인하지 못했습니다. 잠시 뒤 다시 시도하십시오") from None
    with _SIGNED_PDF_LINK_LOCK:
        rows = _read_file_rows(SIGNED_PDF_LINK_LOG)
        row = next((item for item in rows if item.get("token_hash") == token_hash), None)
        if row is None or row.get("used_at") or _classify_signed_pdf_link(None, row.get("expires_at"), now) != "ok":
            return False
        row["used_at"] = now.isoformat(timespec="seconds")
        row["used_by"] = client_key
        _write_file_rows(SIGNED_PDF_LINK_LOG, rows)
        return True


def _grant_signed_pdf_link_range(token_hash: str, client_key: str) -> int:
    """사용 뒤 Range 이어받기 허용. 만료·유예·요청자·횟수를 원자적으로 다시 검사한다. 거절은 0."""
    now = _now_dt()
    if not client_key:
        return 0
    if _db_available():
        try:
            return _run_coroutine(_db_grant_signed_pdf_link_range(token_hash, now, client_key))
        except Exception as exc:  # noqa: BLE001
            logger.error("signed pdf link range grant failed: %s", type(exc).__name__)
            raise HTTPException(status_code=503, detail="다운로드 링크를 확인하지 못했습니다. 잠시 뒤 다시 시도하십시오") from None
    with _SIGNED_PDF_LINK_LOCK:
        rows = _read_file_rows(SIGNED_PDF_LINK_LOG)
        row = next((item for item in rows if item.get("token_hash") == token_hash), None)
        if (
            row is None
            or _classify_signed_pdf_link(row.get("used_at"), row.get("expires_at"), now) != "used_recent"
            or row.get("used_by") != client_key
            or int(row.get("range_hits") or 0) >= SIGNED_PDF_LINK_RANGE_MAX_HITS
        ):
            return 0
        row["range_hits"] = int(row.get("range_hits") or 0) + 1
        _write_file_rows(SIGNED_PDF_LINK_LOG, rows)
        return row["range_hits"]


def signed_pdf_link_client_key(client_ip: str | None) -> str:
    """요청자 식별은 네트워크 주소의 sha256 하나 — 원문 주소는 어디에도 저장하지 않는다."""
    ip = str(client_ip or "").strip()[:64]
    return hashlib.sha256(ip.encode("utf-8")).hexdigest() if ip else ""


def issue_signed_pdf_link(contract_id: str, user: dict[str, Any], client: dict[str, Any] | None = None) -> dict[str, Any]:
    contract, _path, filename, party_only = _authorize_signed_pdf(contract_id, user)
    token = secrets.token_urlsafe(32)
    now = _now_dt()
    expires = now + timedelta(seconds=SIGNED_PDF_LINK_TTL_SECONDS)
    row = {
        "token_hash": _signed_pdf_link_hash(token),
        "tenant_id": str(contract.get("tenant_id") or ""),
        "contract_id": str(contract.get("id") or ""),
        "record_delivery": party_only,
        "expires_at": expires,
        "created_at": now,
    }
    unavailable = HTTPException(status_code=503, detail="다운로드 링크를 만들지 못했습니다. 잠시 뒤 다시 시도하십시오")
    if _db_available():
        try:
            stored = _run_coroutine(_db_insert_signed_pdf_link(row))
        except Exception as exc:  # noqa: BLE001
            logger.error("signed pdf link not stored: %s", type(exc).__name__)
            raise unavailable from None
        if not stored:
            logger.error("signed pdf link table missing: %s", SIGNED_PDF_LINK_TABLE)
            raise unavailable
    else:
        file_row = {**row, "expires_at": expires.isoformat(timespec="seconds"), "created_at": now.isoformat(timespec="seconds"), "used_at": "", "used_by": "", "range_hits": 0}
        with _SIGNED_PDF_LINK_LOCK:
            kept = [item for item in _read_file_rows(SIGNED_PDF_LINK_LOG) if (_pg_ts(item.get("expires_at")) or now) > now - timedelta(days=1)]
            _write_file_rows(SIGNED_PDF_LINK_LOG, kept + [file_row])
    _append_contract_audit(
        contract, user, "contract.signed_pdf_link_issued",
        {"client": client or {}, "expires_at": expires.isoformat(timespec="seconds")},
    )
    return {
        "url": SIGNED_PDF_LINK_PATH + token,
        "expires_at": expires.isoformat(timespec="seconds"),
        "expires_in": SIGNED_PDF_LINK_TTL_SECONDS,
        "filename": filename,
    }


def redeem_signed_pdf_link(
    token: str, client: dict[str, Any] | None = None, range_request: bool = False, client_ip: str | None = None
) -> tuple[Path, str]:
    """로그인 없이 열리는 유일한 서명본 PDF 경로. 위조 404 · 만료/재사용 410 · 1회 사용 시 교부 기록 1건.

    토큰은 계약·파일 검증이 끝난 뒤에 소모한다 — 검증 실패(409/503)로 링크를 잃지 않게 한다.
    PDF 뷰어는 첫 요청 뒤 Range 로 나머지를 이어받으므로, 사용 직후 짧은 유예 안에서 최초 사용자와
    같은 요청자의 Range 요청만 횟수 상한까지 허용한다. 허용마다 감사 기록을 남기고, 유예·만료·요청자·횟수는
    허용 시점에 DB 에서 원자적으로 다시 검사한다. Range 없는 재요청은 항상 410 이다.
    """
    token = str(token or "")
    if not _SIGNED_PDF_LINK_TOKEN.fullmatch(token):
        raise HTTPException(status_code=404, detail="다운로드 링크를 찾을 수 없습니다")
    token_hash = _signed_pdf_link_hash(token)
    status, record = _peek_signed_pdf_link(token_hash)
    if status == "missing" or record is None:
        raise HTTPException(status_code=404, detail="다운로드 링크를 찾을 수 없습니다")
    gone = HTTPException(status_code=410, detail="다운로드 링크가 만료되었거나 이미 사용되었습니다. 앱 화면에서 다시 받으십시오")
    if status == "gone" or (status == "used_recent" and not range_request):
        raise gone
    tenant_id = record["tenant_id"]
    link_user = {"tenant_id": tenant_id, "current_membership": {"tenant_id": tenant_id, "status": "active"}}
    contract = _find(_read_hr("contracts", link_user), record["contract_id"])
    if not contract or str(contract.get("tenant_id") or "").strip() != tenant_id:
        raise HTTPException(status_code=404, detail="다운로드 링크를 찾을 수 없습니다")
    if str(contract.get("status") or "") != "signed":
        raise HTTPException(status_code=409, detail="서명 완료 계약서만 PDF 를 내려받을 수 있습니다")
    _enforce_contract_integrity(contract, link_user, action="download")
    path = _verified_signed_pdf_path(contract)
    if path is None:
        raise HTTPException(status_code=503, detail="서명본 PDF 를 준비하지 못했습니다. 관리자에게 재생성을 요청하십시오")
    client_key = signed_pdf_link_client_key(client_ip)
    if status == "ok" and _consume_signed_pdf_link(token_hash, client_key):
        if record["record_delivery"]:
            _record_signed_pdf_delivery(contract, link_user, str(contract.get("employee_email") or "").strip().lower())
        _append_contract_audit(
            contract, link_user, "contract.signed_pdf_access",
            {"channel": "link", "client": client or {}, "delivery_recorded": bool(record["record_delivery"])},
        )
        return path, _signed_pdf_filename(contract)
    # 이미 사용됐거나, 동시에 들어온 다른 요청이 먼저 소모했다. Range 만 같은 요청자에게 이어받기를 허용한다.
    hits = _grant_signed_pdf_link_range(token_hash, client_key) if range_request else 0
    if not hits:
        raise gone
    _append_contract_audit(
        contract, link_user, "contract.signed_pdf_range_access",
        {"channel": "link", "client": client or {}, "range_hit": hits},
    )
    return path, _signed_pdf_filename(contract)


# ---------------------------------------------------------------------------
# 서명 완료 계약 → 직원 고용조건 스냅샷 → 급여 기준값
#
# 원본은 서명 완료 계약서 하나뿐이다. 직원 레코드의 current_employment 는
# 최신 서명 근로·용역 계약을 가리키는 파생 스냅샷이고, 계약서에서 언제든 다시
# 만들 수 있다(resync). 서명 완료 계약서는 불변이므로 계약서 체인이 이력이고,
# 스냅샷 교체는 yeoljeong_audit_logs 에 남긴다. 급여는 기본값만 채운다 —
# 관리자가 보낸 값이 항상 우선이고, 시급·일급제 월 총액은 추정하지 않는다.
# ---------------------------------------------------------------------------
EMPLOYMENT_SOURCE_CONTRACT_TYPES = EMPLOYMENT_CONTRACT_TYPES | {"freelancer"}
EMPLOYMENT_SNAPSHOT_FIELDS = (
    ("contract_type", "contractType"),
    ("employment_tax_type", "employmentTaxType"),
    ("wage", "wage"),
    ("wage_type", "wageType"),
    ("base_salary", "baseSalary"),
    ("non_tax_meal_allowance", "nonTaxMealAllowance"),
    ("taxable_allowance", "taxableAllowance"),
    ("meal_provision", "mealProvision"),
    ("start_date", "startDate"),
    ("end_date", "endDate"),
    ("work_days", "workDays"),
    ("work_time", "workTime"),
    ("rest_time", "restTime"),
    ("weekly_hours", "weeklyHours"),
    ("pay_date", "payDate"),
    ("pay_method", "payMethod"),
    ("freelancer_scope", "freelancerScope"),
    ("freelancer_settlement_terms", "freelancerSettlementTerms"),
    ("workplace", "workplace"),
    ("business_id", "businessId"),
    ("branch", "branch"),
)
EMPLOYMENT_AMOUNT_FIELDS = {"wage", "base_salary", "non_tax_meal_allowance", "taxable_allowance"}
EMPLOYMENT_AUDIT_RESOURCE = "employee_employment"
PAYROLL_AUDIT_RESOURCE = "payroll_statement"
EMPLOYMENT_AUDIT_LOG = "employment_audit_logs"
PAYROLL_DEFAULT_FIELDS = ("gross_pay", "taxable_pay", "non_tax_meal_allowance", "meal_provision", "employment_tax_type")
PAYROLL_AMOUNT_DEFAULT_FIELDS = {"gross_pay", "taxable_pay", "non_tax_meal_allowance"}


def _employment_amount(value: Any) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        return int(round(float(str(value).replace(",", "").strip())))
    except (TypeError, ValueError):
        return None


def _contract_is_live_signed(contract: dict[str, Any]) -> bool:
    return str(contract.get("status") or "") == "signed" and not contract.get("deleted_at")


def _contract_belongs_to(contract: dict[str, Any], *, employee_email: str, employee_request_id: str) -> bool:
    request_id = str(_contract_payload_value(contract, "employee_request_id", "employeeRequestId") or "").strip()
    email = str(contract.get("employee_email") or "").strip().lower()
    if employee_request_id and request_id:
        return request_id == employee_request_id
    return bool(employee_email) and email == employee_email


def _signed_contract_sort_key(contract: dict[str, Any]) -> tuple[datetime, str]:
    stamp = _pg_ts(contract.get("signed_at")) or datetime.min.replace(tzinfo=KST)
    return stamp, str(contract.get("id") or "")


def _employee_signed_contracts(
    contracts: list[dict[str, Any]], *, employee_email: str, employee_request_id: str, business_id: str = ""
) -> list[dict[str, Any]]:
    """직원의 서명 완료 계약서(삭제 제외)를 서명 시각 오름차순으로. business_id 가 있으면 그 사업자 계약만."""
    email = str(employee_email or "").strip().lower()
    request_id = str(employee_request_id or "").strip()
    rows = [
        row
        for row in contracts
        if _contract_is_live_signed(row)
        and _contract_belongs_to(row, employee_email=email, employee_request_id=request_id)
        and _row_in_business(row, business_id)
    ]
    return sorted(rows, key=_signed_contract_sort_key)


def _employment_terms_from_contract(contract: dict[str, Any]) -> dict[str, Any]:
    # 봉인 스냅샷이 있으면 그것을 읽는다 — 서명 이후 붙은 메타가 섞이지 않는다.
    source = contract.get("signed_snapshot") if isinstance(contract.get("signed_snapshot"), dict) else contract
    terms: dict[str, Any] = {}
    for snake, camel in EMPLOYMENT_SNAPSHOT_FIELDS:
        value = _contract_payload_value(source, snake, camel)
        if snake in EMPLOYMENT_AMOUNT_FIELDS:
            terms[snake] = _employment_amount(value)
        else:
            terms[snake] = str(value).strip() if value is not None else ""
    # 새 구조(fee_basis)로 저장된 프리랜서 계약에만 두 필드를 싣는다. 옛 계약은 읽을 때 wage_type 으로 해석한다.
    raw_basis = str(_contract_payload_value(source, "fee_basis", "feeBasis") or "").strip()
    if terms.get("contract_type") == "freelancer" and raw_basis in FREELANCER_FEE_BASES:
        terms["fee_basis"] = raw_basis
        terms["fee_rate"] = _employment_amount(_contract_payload_value(source, "fee_rate", "feeRate")) or terms.get("wage")
    return terms


def _contract_start_day(contract: dict[str, Any]) -> date:
    """계약 시작일. 비어 있거나 읽을 수 없으면 서명일(KST), 그것도 없으면 가장 이른 날로 본다."""
    source = contract.get("signed_snapshot") if isinstance(contract.get("signed_snapshot"), dict) else contract
    raw = str(_contract_payload_value(source, "start_date", "startDate") or "").strip()[:10]
    try:
        return date.fromisoformat(raw)
    except ValueError:
        stamp = _pg_ts(contract.get("signed_at"))
        return stamp.astimezone(KST).date() if stamp else date.min


def _contract_end_day(contract: dict[str, Any]) -> date | None:
    source = contract.get("signed_snapshot") if isinstance(contract.get("signed_snapshot"), dict) else contract
    raw = str(_contract_payload_value(source, "end_date", "endDate") or "").strip()[:10]
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def _effective_contract_sort_key(contract: dict[str, Any]) -> tuple[date, datetime, str]:
    stamp, contract_id = _signed_contract_sort_key(contract)
    return _contract_start_day(contract), stamp, contract_id


def _contract_apply_day(contract: dict[str, Any]) -> date:
    """계약조건 적용일 = 계약서의 계약일자(contract_date). CEO 규칙: 별도 '변경 적용일'은 없다.

    계약일자가 비었거나 읽을 수 없으면 시작일, 그것도 없으면 서명일(KST), 없으면 가장 이른 날로 본다.
    """
    source = contract.get("signed_snapshot") if isinstance(contract.get("signed_snapshot"), dict) else contract
    raw = str(_contract_payload_value(source, "contract_date", "contractDate") or "").strip()[:10]
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return _contract_start_day(contract)


def _applied_contract_sort_key(contract: dict[str, Any]) -> tuple[date, datetime, str]:
    stamp, contract_id = _signed_contract_sort_key(contract)
    return _contract_apply_day(contract), stamp, contract_id


def _month_bounds(month: str) -> tuple[date, date]:
    first = date.fromisoformat(f"{month}-01")
    return first, (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def _contract_effective_periods(
    sources: list[dict[str, Any]], day_of: Any = None
) -> dict[str, dict[str, Any]]:
    """계약 id -> {applies_from, applies_to, superseded_by}. 같은 사업자·같은 직원의 서명 계약(sources)만 넣는다.

    CEO 규칙: 계약서의 계약일자가 계약조건 적용일이고, 나중 계약이 현재 계약이다. 그래서 변경 이력
    (amends_contract_id)을 따라가지 않고 적용일 순으로 줄 세운다. 각 계약은 다음 계약 적용일 전날에 끝난다.
    같은 날 계약이 둘이면 나중에 서명한 쪽만 남는다(앞 계약은 applies_to < applies_from 이 되어 적용되지 않는다).
    분기·형제 변경계약이 있어도 이전 계약이 되살아나지 않는다. 계약 자체의 종료일은 여기 섞지 않는다.
    """
    day_of = day_of or _contract_apply_day

    def key(row: dict[str, Any]) -> tuple[date, datetime, str]:
        stamp, contract_id = _signed_contract_sort_key(row)
        return day_of(row), stamp, contract_id

    ordered = sorted(sources, key=key)
    periods: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(ordered):
        following = ordered[index + 1] if index + 1 < len(ordered) else None
        applies_to = None
        if following is not None and day_of(following) > date.min:
            applies_to = day_of(following) - timedelta(days=1)
        periods[str(row.get("id") or "")] = {
            "applies_from": day_of(row),
            "applies_to": applies_to,
            "superseded_by": str(following.get("id") or "") if following is not None else "",
        }
    return periods


def _derive_current_employment(
    contracts: list[dict[str, Any]],
    *,
    employee_email: str,
    employee_request_id: str,
    business_id: str = "",
    today: date | None = None,
    payroll_month: str = "",
) -> dict[str, Any] | None:
    """효력이 있는 서명 근로·용역 계약 1건에서 고용조건을 만든다. 비밀유지 서약은 원본이 아니다.

    적용일은 계약일자(contract_date)다. 변경계약이 원계약을 대체하면 원계약은 변경계약 계약일자 전날까지만 적용된다.
    payroll_month(YYYY-MM)가 있으면 그 달 말일 기준: 계약일자 <= 말일 이고 대체되지 않은 계약 중 가장 늦은 것.
      그 달에 적용할 계약이 하나도 없으면(첫 계약 이전 달) None — 엉뚱한 계약 조건을 채우지 않는다.
      종료일이 지난 계약뿐이면 가장 늦은 계약으로 폴백한다(period_note 로 알린다).
    없으면 오늘(today) 기준(기존 의미 유지): 시작일 <= 오늘 이고 종료일이 없거나 >= 오늘 인 계약 중 적용일이 가장 늦은 것.
      해당 계약이 없으면 대체되지 않은 계약 중 적용일이 가장 늦은 것으로 폴백한다. 서명 순서는 판정에 쓰지 않는다.
    business_id 가 있으면 그 사업자의 서명계약만(겸직 직원의 매장별 고용조건), 없으면 전체.
    """
    sources = [
        row
        for row in _employee_signed_contracts(
            contracts,
            employee_email=employee_email,
            employee_request_id=employee_request_id,
            business_id=business_id,
        )
        if str(row.get("contract_type") or "") in EMPLOYMENT_SOURCE_CONTRACT_TYPES
    ]
    if not sources:
        return None
    # 급여월 모드는 계약일자(contract_date), 오늘 기준 모드는 기존대로 시작일이 적용일이다.
    periods = _contract_effective_periods(sources, _contract_apply_day if payroll_month else _contract_start_day)

    def period(row: dict[str, Any]) -> dict[str, Any]:
        return periods[str(row.get("id") or "")]

    if payroll_month:
        first, day = _month_bounds(payroll_month)
        # 대체는 변경계약 계약일자가 말일 이전일 때만 그 달에 영향을 준다.
        applicable = [
            row for row in sources
            if period(row)["applies_from"] <= day and (period(row)["applies_to"] is None or period(row)["applies_to"] >= day)
        ]
        if not applicable:
            return None
        active = [row for row in applicable if _contract_end_day(row) is None or _contract_end_day(row) >= first]
        latest = max(active or applicable, key=_applied_contract_sort_key)
    else:
        day = today or datetime.now(KST).date()
        live = [row for row in sources if period(row)["applies_to"] is None or period(row)["applies_to"] >= day] or sources
        active = [
            row
            for row in live
            if period(row)["applies_from"] <= day and (_contract_end_day(row) is None or _contract_end_day(row) >= day)
        ]
        latest = max(active or live, key=_effective_contract_sort_key)
    employment = _employment_terms_from_contract(latest)
    chosen = period(latest)
    return {
        "contract_id": str(latest.get("id") or ""),
        "signed_at": str(latest.get("signed_at") or ""),
        "effective_from": employment.get("start_date") or str(latest.get("signed_at") or ""),
        "applies_from": chosen["applies_from"].isoformat() if chosen["applies_from"] != date.min else "",
        "effective_to": chosen["applies_to"].isoformat() if chosen["applies_to"] else "",
        "superseded_by": chosen["superseded_by"],
        "employment": employment,
    }


def _employment_snapshot_is_current(employee: dict[str, Any], derived: dict[str, Any] | None) -> bool:
    if derived is None:
        return True
    return (
        str(employee.get("current_employment_contract_id") or "") == derived["contract_id"]
        and employee.get("current_employment") == derived["employment"]
        and not employee.get("current_employment_error")
    )


def _append_employment_audit(
    *,
    tenant_id: str,
    business_id: str,
    actor: str,
    action: str,
    resource_type: str,
    resource_id: str,
    details: dict[str, Any],
    log_name: str = "employment_audit_logs",
) -> bool:
    """감사로그 한 줄. DB 는 ops 서비스의 _insert_audit_log_conn 을 재사용한다. 예외를 올리지 않는다.

    log_name 은 파일 모드(DB 없음)에서만 쓰는 저장 파일 이름이다.
    """
    entry_details = {**details, "tenant_id": tenant_id}
    try:
        if _db_available():
            return bool(_run_db(_db_insert_employment_audit(
                business_id=business_id, actor=actor, action=action,
                resource_type=resource_type, resource_id=resource_id, details=entry_details,
            )))
        row = {
            "id": f"aud-{uuid4().hex[:12]}",
            "business_id": business_id,
            "actor": actor,
            "action": action,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "details": entry_details,
            "created_at": _now(),
        }
        _write_file_rows(log_name, [row] + _read_file_rows(log_name))
        return True
    except Exception as exc:  # noqa: BLE001 — 감사로그 실패가 서명·급여 저장을 되돌리면 안 된다
        logger.error("employment audit not recorded: action=%s resource=%s err=%s", action, resource_id, exc)
        return False


async def _db_insert_employment_audit(**kwargs: Any) -> dict[str, Any]:
    import asyncpg

    from app.services.yeoljeong_ops_service import _insert_audit_log_conn

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        return await _insert_audit_log_conn(conn, **kwargs)
    finally:
        await conn.close()


def _employment_audit_rows(tenant_id: str, business_id: str, request_id: str) -> list[dict[str, Any]]:
    if _db_available():
        from app.services import yeoljeong_ops_service as ops

        fetched = _run_db(ops.list_audit_logs(business_id, resource_type=EMPLOYMENT_AUDIT_RESOURCE, limit=1000))
        rows = fetched if isinstance(fetched, list) else []
    else:
        rows = [row for row in _read_file_rows(EMPLOYMENT_AUDIT_LOG) if row.get("business_id") == business_id]
    result = []
    for row in rows:
        details = _payload_dict(row.get("details"))
        if (
            row.get("resource_type") == EMPLOYMENT_AUDIT_RESOURCE
            and str(row.get("resource_id") or "") == request_id
            and str(details.get("tenant_id") or "") == tenant_id
        ):
            result.append({**row, "details": details, "created_at": _iso(row.get("created_at"))})
    return result


def _find_employee_record(
    user: dict[str, Any] | None, *, employee_email: str = "", employee_request_id: str = ""
) -> dict[str, Any] | None:
    email = str(employee_email or "").strip().lower()
    request_id = str(employee_request_id or "").strip()
    rows = [row for row in _read_hr("employee_join_requests", user) if str(row.get("status") or "").lower() == "approved"]
    if request_id:
        found = _find(rows, request_id)
        if found and email and str(found.get("email") or "").strip().lower() != email:
            raise HTTPException(status_code=403, detail="직원 ID와 이메일이 다릅니다")
        return found
    if email:
        return next((row for row in rows if str(row.get("email") or "").strip().lower() == email), None)
    return None


def _employment_changes(before: dict[str, Any], after: dict[str, Any]) -> dict[str, dict[str, Any]]:
    keys = sorted(set(before) | set(after))
    return {key: {"before": before.get(key), "after": after.get(key)} for key in keys if before.get(key) != after.get(key)}


def _sync_employee_employment(
    employee: dict[str, Any], user: dict[str, Any] | None, *, actor: str, trigger: str
) -> dict[str, Any]:
    """계약서에서 스냅샷을 다시 만든다. 바뀐 게 없으면 쓰지 않는다."""
    tenant_id = _tenant_id(user)
    request_id = str(employee.get("id") or "")
    derived = _derive_current_employment(
        _read_hr("contracts", user),
        employee_email=str(employee.get("email") or ""),
        employee_request_id=request_id,
        business_id=_record_business_id(employee),
    )
    if derived is None:
        # 원본이 없으면 기존 스냅샷도 지우지 않는다(이력 보존).
        return {"status": "no_source", "employee_request_id": request_id}
    if _employment_snapshot_is_current(employee, derived):
        return {"status": "unchanged", "employee_request_id": request_id, "contract_id": derived["contract_id"]}

    previous_contract_id = str(employee.get("current_employment_contract_id") or "")
    previous = employee.get("current_employment") if isinstance(employee.get("current_employment"), dict) else {}
    now = _now()
    record = dict(employee)
    record.update(
        {
            "current_employment": derived["employment"],
            "current_employment_contract_id": derived["contract_id"],
            "current_employment_signed_at": derived["signed_at"],
            "current_employment_effective_from": derived["effective_from"],
            "current_employment_synced_at": now,
            "current_employment_error": "",
            "updated_at": now,
        }
    )
    if previous_contract_id and previous_contract_id != derived["contract_id"]:
        record["previous_employment_contract_id"] = previous_contract_id
    _write_hr_record("employee_join_requests", record, user)
    employee.clear()
    employee.update(record)

    if trigger == "resync":
        action = "employment.snapshot_resynced"
    elif previous_contract_id and previous_contract_id != derived["contract_id"]:
        action = "employment.snapshot_replaced"
    else:
        action = "employment.snapshot_created"
    audited = _append_employment_audit(
        tenant_id=tenant_id,
        business_id=_record_business_id(record) or str(record.get("business_id") or ""),
        actor=actor,
        action=action,
        resource_type=EMPLOYMENT_AUDIT_RESOURCE,
        resource_id=request_id,
        details={
            "trigger": trigger,
            "employee_email_masked": _mask_email(str(record.get("email") or "")),
            "previous_contract_id": previous_contract_id,
            "contract_id": derived["contract_id"],
            "contract_signed_at": derived["signed_at"],
            "effective_from": derived["effective_from"],
            "changes": _employment_changes(previous, derived["employment"]),
        },
    )
    return {
        "status": "updated",
        "action": action,
        "employee_request_id": request_id,
        "contract_id": derived["contract_id"],
        "previous_contract_id": previous_contract_id,
        "audit_logged": audited,
    }


def _record_employment_sync_error(employee_ref: dict[str, str], user: dict[str, Any] | None, error: str) -> bool:
    try:
        employee = _find_employee_record(user, **employee_ref)
        if not employee:
            return False
        employee = dict(employee)
        employee["current_employment_error"] = error
        employee["current_employment_error_at"] = _now()
        _write_hr_record("employee_join_requests", employee, user)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("employment sync error not recorded: employee=%s err=%s", employee_ref, exc)
        return False


def _sync_employment_after_signature(contract: dict[str, Any], user: dict[str, Any] | None) -> dict[str, Any]:
    """서명 직후 훅. 서명은 이미 성립했다 — 실패는 current_employment_error 로만 남긴다."""
    employee_ref = {
        "employee_email": str(contract.get("employee_email") or ""),
        "employee_request_id": str(_contract_payload_value(contract, "employee_request_id", "employeeRequestId") or ""),
    }
    if str(contract.get("contract_type") or "") not in EMPLOYMENT_SOURCE_CONTRACT_TYPES:
        return {"status": "skipped", "reason": "고용조건 원본이 아닌 계약 유형", "contract_type": contract.get("contract_type")}
    try:
        employee = _find_employee_record(user, **employee_ref)
        if not employee:
            raise LookupError("승인 직원 레코드를 찾을 수 없습니다")
        return _sync_employee_employment(
            employee, user, actor=str(contract.get("signer_email") or _email(user or {})), trigger="contract_signed"
        )
    except Exception as exc:  # noqa: BLE001
        error = f"{_now()} {type(exc).__name__}: {exc}"[:500]
        logger.error("employment snapshot failed: contract=%s err=%s", contract.get("id"), exc)
        return {"status": "failed", "error": error, "error_recorded": _record_employment_sync_error(employee_ref, user, error)}


def _employee_for_admin_or_403(request_id: str, user: dict[str, Any], *, detail: str) -> dict[str, Any]:
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail=detail)
    employee = _find_employee_record(user, employee_request_id=request_id)
    if not employee or str(employee.get("id") or "") != str(request_id):
        # 다른 테넌트의 식별자 존재 여부를 드러내지 않는다.
        raise HTTPException(status_code=403, detail=detail)
    return employee


def _resident_number_employee(request_id: str, user: dict[str, Any]) -> dict[str, Any]:
    detail = "직원 주민등록번호에 접근할 권한이 없습니다"
    _require_owner_path_admin(user, detail)
    employee = _employee_for_admin_or_403(request_id, user, detail=detail)
    _require_onboarding_business_scope(employee, user)
    if not _email(user):
        raise HTTPException(403, detail)
    return employee


def reveal_employee_resident_number(request_id: str, user: dict[str, Any]) -> str:
    """Scoped decryption and fail-closed audit for the employee detail and tax reporting."""
    employee = _resident_number_employee(request_id, user)
    ciphertext = employee.get("resident_no_enc")
    if not ciphertext:
        raise HTTPException(404, "등록된 주민등록번호가 없습니다")
    number = resident_number.decrypt(ciphertext)
    _audit_resident_number_access(employee, user, "employee.resident_number_viewed", "employee")
    return number


def _audit_resident_number_access(
    record: dict[str, Any], user: dict[str, Any], action: str, resource_type: str,
) -> None:
    def audit():
        return _append_employment_audit(
            tenant_id=_tenant_id(user), business_id=_record_business_id(record), actor=_email(user),
            action=action, resource_type=resource_type, resource_id=str(record["id"]),
            details={}, log_name="resident_number_audit_logs",
        )

    try:
        recorded = audit() if _db_available() else _serialized_employee_write("resident-number-audit", audit)
    except Exception as exc:
        # 예외 종류·응답은 그대로 두고 '감사 저장 단계의 실패'라는 표시만 붙인다.
        exc.resident_audit_failed = True
        raise
    if not recorded:
        denied = HTTPException(503, "주민등록번호 조회 감사 기록을 저장할 수 없습니다")
        denied.resident_audit_failed = True
        raise denied


def update_employee_resident_number(
    request_id: str, value: Any, user: dict[str, Any], *, confirmed_birth_date: Any = None,
) -> dict[str, str]:
    employee = _resident_number_employee(request_id, user)
    number, birth = resident_number.parse(value)
    if birth > datetime.now(KST).date():
        raise HTTPException(400, "주민등록번호의 생년월일을 확인하십시오")
    identity = resident_number.encrypt(number)

    def write():
        current = _resident_number_employee(request_id, user)
        previous_birth = str(current.get("birth_date") or "")[:10]
        if previous_birth and previous_birth != birth.isoformat() and confirmed_birth_date != previous_birth:
            raise HTTPException(409, "기존 생년월일과 다릅니다. 직원 정보를 다시 불러와 확인하십시오")
        existing = current.get("resident_no_enc")
        if existing:
            try:
                if resident_number.decrypt(existing) == number:
                    return False
            except Exception:  # noqa: BLE001 — 복호화 불가한 기존 값은 변경으로 취급한다
                pass
        action = "employee.resident_number_changed" if existing else "employee.resident_number_registered"
        if not _append_employment_audit(
            tenant_id=_tenant_id(user), business_id=_record_business_id(current), actor=_email(user),
            action=action, resource_type="employee", resource_id=str(current["id"]),
            details={}, log_name="resident_number_audit_logs",
        ):
            raise HTTPException(503, "주민등록번호 등록 감사 기록을 저장할 수 없습니다")
        _write_hr_record("employee_join_requests", {
            **current, **identity, "birth_date": birth.isoformat(), "updated_at": _now(),
        }, user)
        return True

    _serialized_employee_write(str(employee["email"]), write)
    return {"resident_no_masked": identity["resident_no_masked"], "birth_date": birth.isoformat()}


def employee_work_date_allowed(employee: dict[str, Any], work_date: date | str) -> bool:
    if employee.get("employment_status") != "separated":
        return True
    return bool(employee.get("last_work_date")) and str(work_date)[:10] <= employee["last_work_date"]


def attendance_employee_allowed(user: dict[str, Any], business_id: str, work_date: date | str) -> bool:
    employees = [row for row in _read_hr("employee_join_requests", user)
                 if str(row.get("email") or "").lower() == _email(user)
                 and row.get("status") == "approved" and not row.get("deleted_at")
                 and _row_in_business(row, business_id)]
    # Legacy attendance accounts without a join request retain their existing access.
    return not employees or any(employee_work_date_allowed(row, work_date) for row in employees)


def _separation_day(value: Any) -> str:
    try:
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise HTTPException(status_code=422, detail="마지막 근무일(YYYY-MM-DD)이 필요합니다")


def _separation_contracts(employee: dict[str, Any], user: dict[str, Any]) -> list[dict[str, Any]]:
    return [row for row in _read_hr("contracts", user)
            if _row_in_business(row, _record_business_id(employee))
            and _contract_belongs_to(row, employee_email=str(employee.get("email") or "").lower(),
                                    employee_request_id=str(employee["id"]))]


def _final_separation_settlement(employee: dict[str, Any], contracts: list[dict[str, Any]], user: dict[str, Any]) -> dict[str, Any]:
    last = date.fromisoformat(employee["last_work_date"])
    signed = sorted([c for c in contracts if _contract_is_live_signed(c)
                     and c.get("contract_type") in EMPLOYMENT_SOURCE_CONTRACT_TYPES], key=_signed_contract_sort_key)
    freelancer = bool(signed and signed[-1].get("contract_type") == "freelancer")
    if not signed:
        freelancer = employee.get("separation_type") == "freelancer_termination"
    intervals = []
    for contract in signed:
        terms = _employment_terms_from_contract(contract)
        if terms.get("contract_type") == "freelancer":
            continue
        try:
            start = date.fromisoformat(str(terms.get("start_date") or ""))
            end = date.fromisoformat(str(terms.get("end_date"))) if terms.get("end_date") else last
            intervals.append((start, min(end, last)))
        except ValueError:
            continue
    continuous_start = continuous_end = None
    for start, end in sorted(intervals):
        if end < start:
            continue
        if continuous_end is None or start > continuous_end + timedelta(days=1):
            continuous_start = start
        continuous_end = max(continuous_end, end) if continuous_end and start <= continuous_end + timedelta(days=1) else end
    eligible = False
    if not freelancer and continuous_start and continuous_end == last:
        try:
            anniversary = continuous_start.replace(year=continuous_start.year + 1)
        except ValueError:
            anniversary = continuous_start.replace(year=continuous_start.year + 1, day=28)
        eligible = last + timedelta(days=1) >= anniversary
    held = sum(amount for _, amount in _held_ledger(_read_hr("payroll_statements", user), None,
               owner={"employee_email": employee.get("email"), "business_id": _record_business_id(employee)}))
    checklist = (["사업소득 3.3% 원천징수 신고 확인", "용역 대금 정산"] if freelancer else
                 ["4대보험 상실신고", "원천징수 퇴직소득·중도퇴사 연말정산", "사직서·해고 서면통지 보관"])
    if eligible:
        checklist.append("퇴직금 지급")
    return {"proration_review_required": last.day != calendar.monthrange(last.year, last.month)[1],
            "held_balance": held, "warning": "보류금 잔액을 확인하고 최종 정산하십시오" if held else "",
            "severance_eligible": eligible, "checklist": checklist}


async def separate_employee(request_id: str, payload: dict[str, Any], user: dict[str, Any], *, cancel: bool = False) -> dict[str, Any]:
    from app import auth as auth_module

    _require_owner_path_admin(user, "퇴사·계약해지 처리 권한이 없습니다")
    employee = await asyncio.to_thread(_employee_for_admin_or_403, request_id, user, detail="퇴사·계약해지 처리 권한이 없습니다")
    email = str(employee.get("email") or "").strip().lower()
    async with _employee_write_lock(email):
        original = None
        originals = []
        hr_changed = False
        try:
            async with auth_module.employee_membership_lock(_tenant_id(user), email) as conn:
                employee = await asyncio.to_thread(_employee_for_admin_or_403, request_id, user, detail="퇴사·계약해지 처리 권한이 없습니다")
                original = copy.deepcopy(employee)
                separated = employee.get("employment_status") == "separated"
                if cancel:
                    if not separated:
                        return employee.get("separation_cancel_result") or {"request": employee, "membership": {"status": "preserved"}}
                    employee["employment_status"] = "active"
                else:
                    day = _separation_day(payload.get("last_work_date"))
                    kind = payload.get("separation_type", employee.get("separation_type"))
                    if kind not in {"resignation", "dismissal", "contract_end", "freelancer_termination"}:
                        raise HTTPException(422, "퇴사·계약해지 유형을 확인하십시오")
                    if separated:
                        for key, value in payload.items():
                            if key != "last_work_date" and value != employee.get(key):
                                raise HTTPException(409, "퇴사 처리 후에는 마지막 근무일만 변경할 수 있습니다")
                        if day == employee.get("last_work_date"):
                            return employee["separation_result"]
                    letter = payload.get("resignation_letter")
                    if letter is not None and (not isinstance(letter, dict) or set(letter) - {"submitted_at", "document_id"}):
                        raise HTTPException(422, "사직서 접수 정보를 확인하십시오")
                    employee.update(employment_status="separated", separated_at=employee.get("separated_at") if separated else _now(),
                                    separation_type=kind, last_work_date=day, reason=payload.get("reason", employee.get("reason", "")),
                                    processed_by=_email(user))
                    if letter is not None:
                        employee["resignation_letter"] = letter
                    if employee.get("resignation_submission"):
                        employee["resignation_submission"] = {**employee["resignation_submission"], "status": "processed"}
                contracts = await asyncio.to_thread(_separation_contracts, employee, user)
                originals = copy.deepcopy(contracts)
                try:
                    hr_changed = True
                    for contract in contracts:
                        history = list(contract.get("termination_history") or [])
                        history.append({"action": "cancel" if cancel else "separation", "at": _now(),
                                        "last_work_date": employee.get("last_work_date"), "processed_by": _email(user),
                                        "separation_type": employee.get("separation_type"),
                                        "termination_reason": contract.get("termination_reason") if cancel else employee.get("reason"),
                                        "terminated_at": contract.get("terminated_at") if cancel else employee.get("separated_at"),
                                        "effective_end_date": employee.get("last_work_date"),
                                        "separation_original_end_date": contract.get("separation_original_end_date",
                                            _contract_payload_value(contract, "end_date", "endDate"))})
                        contract["termination_history"] = history
                        if cancel:
                            for key in ("terminated_at", "termination_reason", "effective_end_date", "separation_processed_at"):
                                contract.pop(key, None)
                        else:
                            contract.setdefault("separation_original_end_date", _contract_payload_value(contract, "end_date", "endDate"))
                            contract.update(terminated_at=employee["separated_at"], termination_reason=employee["reason"],
                                            effective_end_date=employee["last_work_date"], separation_processed_at=_now())
                            if contract.get("status") == "requested":
                                _revoke_contract_signature_request(contract)
                                contract["status"] = "draft"
                        await asyncio.to_thread(_write_hr_record, "contracts", contract, user)
                    await asyncio.to_thread(_write_hr_record, "employee_join_requests", employee, user)
                    others = await asyncio.to_thread(_read_hr, "employee_join_requests", user)
                    preserve = any(row.get("id") != request_id and row.get("status") == "approved"
                                   and row.get("employment_status") != "separated" and not row.get("deleted_at")
                                   and str(row.get("email") or "").strip().lower() == email for row in others)
                    if not cancel and (preserve or separated):
                        membership = {"status": "preserved"} if preserve else original["separation_result"]["membership"]
                    elif cancel and original.get("separation_result", {}).get("membership", {}).get("status") in {"preserved", "skipped"}:
                        membership = {"status": "preserved"}
                    else:
                        membership = await sync_employee_tenant_membership(employee, "approved" if cancel else "rejected", user,
                                     previous_status="approved", source="employee_separation_cancel" if cancel else "employee_separation", conn=conn)
                    if membership.get("status") == "error" or (cancel and membership.get("status") not in {"linked", "unchanged", "preserved"}):
                        raise HTTPException(503, "접근 권한 변경에 실패하여 퇴사 처리를 되돌렸습니다")
                    result = {"request": {k: v for k, v in employee.items() if k not in {"separation_result", "separation_cancel_result"}},
                              "membership": membership}
                    if not cancel:
                        result["final_settlement"] = await asyncio.to_thread(_final_separation_settlement, employee, contracts, user)
                    employee["separation_cancel_result" if cancel else "separation_result"] = copy.deepcopy(result)
                    await asyncio.to_thread(_write_hr_record, "employee_join_requests", employee, user)
                    return result
                except Exception:
                    for contract in originals:
                        await asyncio.to_thread(_write_hr_record, "contracts", contract, user)
                    await asyncio.to_thread(_write_hr_record, "employee_join_requests", original, user)
                    hr_changed = False
                    raise
        except HTTPException:
            raise
        except Exception as exc:
            # The auth transaction can also fail while committing on context exit.
            if hr_changed:
                for contract in originals:
                    await asyncio.to_thread(_write_hr_record, "contracts", contract, user)
                await asyncio.to_thread(_write_hr_record, "employee_join_requests", original, user)
            raise HTTPException(503, "퇴사 처리 중 접근 권한 저장소에 연결할 수 없습니다") from exc


def submit_resignation(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    if _is_admin(user):
        raise HTTPException(403, "직원 본인만 사직서를 제출할 수 있습니다")
    def save():
        employee = _approved_own_employee_request(user)
        if not employee or employee.get("employment_status") == "separated":
            raise HTTPException(403, "재직 중인 직원 본인만 사직서를 제출할 수 있습니다")
        submission = {"last_work_date": _separation_day(payload.get("last_work_date")),
                      "reason": str(payload.get("reason") or ""), "submitted_at": _now(),
                      "submitted_by": _email(user), "status": "received"}
        employee["resignation_submission"] = submission
        _write_hr_record("employee_join_requests", employee, user)
        return submission
    return _serialized_employee_write(_email(user), save)


def list_resignations(user: dict[str, Any]) -> list[dict[str, Any]]:
    _require_owner_path_admin(user, "사직서 조회 권한이 없습니다")
    if not _is_admin(user):
        raise HTTPException(403, "사직서 조회 권한이 없습니다")
    return [{"employee_request_id": row["id"], "employee_name": row.get("name"), **row["resignation_submission"]}
            for row in _read_hr("employee_join_requests", user) if row.get("resignation_submission")]


def resync_employee_employment(request_id: str, user: dict[str, Any]) -> dict[str, Any]:
    employee = _employee_for_admin_or_403(request_id, user, detail="고용조건 재동기화 권한이 없습니다")
    result = _sync_employee_employment(employee, user, actor=_email(user), trigger="resync")
    return {
        "result": result,
        "current_employment": employee.get("current_employment"),
        "current_employment_contract_id": employee.get("current_employment_contract_id") or "",
        "current_employment_effective_from": employee.get("current_employment_effective_from") or "",
        "current_employment_synced_at": employee.get("current_employment_synced_at") or "",
        "current_employment_error": employee.get("current_employment_error") or "",
    }


def employee_employment_history(request_id: str, user: dict[str, Any]) -> dict[str, Any]:
    """관리자와 본인만. 서명 계약서 체인 + 스냅샷 감사로그를 시간순으로."""
    denied = HTTPException(status_code=403, detail="이 직원의 고용 이력에 접근할 권한이 없습니다")
    tenant_id = _tenant_id(user)
    employee = _find_employee_record(user, employee_request_id=request_id)
    if not employee or str(employee.get("id") or "") != str(request_id):
        raise denied
    email = str(employee.get("email") or "").strip().lower()
    if not _is_admin(user) and (not _email(user) or _email(user) != email):
        raise denied
    contracts = []
    all_contracts = _read_hr("contracts", user)
    superseded_map = _superseded_by_map(all_contracts)
    signed_chain = sorted(
        _employee_signed_contracts(
            all_contracts,
            employee_email=email,
            employee_request_id=request_id,
            business_id=_record_business_id(employee),
        ),
        key=_effective_contract_sort_key,
    )
    for row in signed_chain:
        terms = _employment_terms_from_contract(row)
        contracts.append(
            {
                "amends_contract_id": str(row.get("amends_contract_id") or ""),
                "superseded_by": superseded_map.get(str(row.get("id") or ""), ""),
                "contract_id": str(row.get("id") or ""),
                "contract_type": str(row.get("contract_type") or ""),
                "print_title": str(row.get("print_title") or ""),
                "signed_at": str(row.get("signed_at") or ""),
                "employment_source": str(row.get("contract_type") or "") in EMPLOYMENT_SOURCE_CONTRACT_TYPES,
                "signed_snapshot_sha256": str(row.get("signed_snapshot_sha256") or ""),
                "terms": terms,
            }
        )
    business_id = _record_business_id(employee) or str(employee.get("business_id") or "")
    audit_logs = _employment_audit_rows(tenant_id, business_id, str(employee.get("id") or ""))
    timeline = [
        {"at": item["signed_at"], "kind": "contract_signed", "contract_id": item["contract_id"],
         "contract_type": item["contract_type"], "employment_source": item["employment_source"]}
        for item in contracts
    ] + [
        {"at": row["created_at"], "kind": "audit", "action": row.get("action"), "actor": row.get("actor"),
         "contract_id": row["details"].get("contract_id"), "previous_contract_id": row["details"].get("previous_contract_id")}
        for row in audit_logs
    ]
    timeline.sort(key=lambda item: _pg_ts(item["at"]) or datetime.min.replace(tzinfo=KST))
    return {
        "employee_request_id": str(employee.get("id") or ""),
        "current_employment": employee.get("current_employment"),
        "current_employment_contract_id": employee.get("current_employment_contract_id") or "",
        "current_employment_effective_from": employee.get("current_employment_effective_from") or "",
        "contracts": contracts,
        "audit_logs": sorted(audit_logs, key=lambda row: _pg_ts(row["created_at"]) or datetime.min.replace(tzinfo=KST)),
        "timeline": timeline,
    }


def _payroll_defaults_from_employment(derived: dict[str, Any] | None) -> dict[str, Any]:
    """급여 기본값과 근거. 시급·일급제는 월 총액을 추정하지 않는다."""
    if derived is None:
        return {
            "source_contract_id": "",
            "wage_type": "",
            "contract_type": "",
            "estimated": False,
            "defaults": {},
            "contract_terms": {},
            "basis": "",
            "reason": "서명 완료된 근로·용역 계약서가 없어 기본값이 없습니다",
        }
    terms = derived["employment"]
    contract_type = terms.get("contract_type") or ""
    wage_type = terms.get("wage_type") or ""
    wage = terms.get("wage")
    result: dict[str, Any] = {
        "source_contract_id": derived["contract_id"],
        "wage_type": wage_type,
        "contract_type": contract_type,
        "estimated": False,
        "defaults": {},
        "contract_terms": {
            "wage": wage,
            "weekly_hours": terms.get("weekly_hours") or "",
            "work_days": terms.get("work_days") or "",
            "work_time": terms.get("work_time") or "",
            "start_date": terms.get("start_date") or "",
            "end_date": terms.get("end_date") or "",
            "pay_date": terms.get("pay_date") or "",
            "freelancer_scope": terms.get("freelancer_scope") or "",
            "freelancer_settlement_terms": terms.get("freelancer_settlement_terms") or "",
        },
        "basis": "",
        "reason": "",
    }
    defaults: dict[str, Any] = result["defaults"]
    fee_basis = freelancer_fee_basis(contract_type, wage_type, terms.get("fee_basis"))
    if fee_basis:
        result["fee_basis"] = fee_basis
    if fee_basis == "monthly" and wage:
        # 3.3% 프리랜서 월정액 — 계약 금액이 그대로 총지급액. 근로자 월급 계산(식대 비과세·4대보험)과 섞지 않는다.
        defaults["employment_tax_type"] = "freelancer_33"
        defaults["gross_pay"] = wage
        defaults["taxable_pay"] = wage
        defaults["non_tax_meal_allowance"] = 0
        result["basis"] = f"프리랜서 월정액 용역계약({derived['contract_id']}) 월 용역비 {wage:,}원 — 3.3% 원천징수, 4대보험 없음"
        return result
    freelancer_hourly = fee_basis in FREELANCER_ATTENDANCE_FEE_BASES
    if freelancer_hourly:
        # 3.3% 프리랜서 시급·일급제 — 4대보험 없이 근태 확정 후 단가×승인 근태로 산정한다(월급 분기로 가지 않는다).
        defaults["employment_tax_type"] = "freelancer_33"
        wage_type = fee_basis
    elif contract_type == "freelancer" or wage_type == "case_fee":
        defaults["employment_tax_type"] = "freelancer_33"
        result["basis"] = f"프리랜서 용역계약({derived['contract_id']}) — 3.3% 원천징수 구분만 채움"
        result["reason"] = "용역비는 건별로 확정되므로 총지급액 기본값이 없습니다"
        return result
    if not freelancer_hourly and terms.get("employment_tax_type"):
        defaults["employment_tax_type"] = terms["employment_tax_type"]
    if terms.get("meal_provision") and not freelancer_hourly:
        defaults["meal_provision"] = terms["meal_provision"]
    if wage_type == "monthly" and wage:
        non_tax = terms.get("non_tax_meal_allowance") or 0
        defaults["gross_pay"] = wage
        defaults["taxable_pay"] = wage - non_tax
        defaults["non_tax_meal_allowance"] = non_tax
        result["basis"] = (
            f"월급제 계약({derived['contract_id']}) 임금 {wage:,}원 = 과세 {wage - non_tax:,}원 + 비과세 식대 {non_tax:,}원"
        )
        return result
    if wage_type == "hourly":
        result["hourly_wage"] = wage
        result["contract_terms"]["hourly_wage"] = wage
    elif wage_type == "daily":
        result["daily_wage"] = wage
        result["contract_terms"]["daily_wage"] = wage
    result["weekly_hours"] = terms.get("weekly_hours") or ""
    result["reason"] = "시급제는 근태 확정 후 산정" if wage_type == "hourly" else "일급제는 근태 확정 후 산정"
    result["basis"] = f"{wage_type} 계약({derived['contract_id']}) 단가 {wage or 0:,}원 — 월 총액은 근태 확정 후 관리자가 입력"
    return result


def _payroll_contract_link(derived: dict[str, Any] | None, month: str = "") -> dict[str, Any]:
    """급여 초안이 어느 계약의 어떤 적용 기간에 연결됐는지. 계약이 없으면 빈 dict(기존 연결을 지우지 않는다).

    non_tax_meal_allowance_basis 는 계약서에 비과세 식대가 있을 때만 정수, 없거나 해석 불가하면 None 이다.
    None 을 0 으로 바꾸지 않는다 — '비과세 근거가 없으면 재계산하지 않는다' 보호 분기가 이 값으로 판단한다.
    """
    if not derived:
        return {}
    return {
        "contract_id": derived["contract_id"],
        "contract_applies_from": derived.get("applies_from") or "",
        "contract_applies_to": derived.get("effective_to") or "",
        "contract_payroll_month": month,
        "non_tax_meal_allowance_basis": _employment_amount(derived["employment"].get("non_tax_meal_allowance")),
    }


def payroll_defaults(employee_email: str, payroll_month: str, user: dict[str, Any], employee_request_id: str = "") -> dict[str, Any]:
    denied = HTTPException(status_code=403, detail="급여 기준값 조회 권한이 없습니다")
    _tenant_id(user)
    if not _is_admin(user):
        raise denied
    month = str(payroll_month or "").strip()
    if month and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise HTTPException(status_code=400, detail="payroll_month 는 YYYY-MM 형식이어야 합니다")
    employee = _find_employee_record(user, employee_email=employee_email, employee_request_id=employee_request_id)
    if not employee:
        raise denied
    derived = _derive_current_employment(
        _read_hr("contracts", user),
        employee_email=str(employee.get("email") or ""),
        employee_request_id=str(employee.get("id") or ""),
        business_id=_record_business_id(employee),
        payroll_month=month,
    )
    result = _payroll_defaults_from_employment(derived)
    result["employee_email"] = str(employee.get("email") or "")
    result["employee_request_id"] = str(employee.get("id") or "")
    result["payroll_month"] = month
    result["employment_snapshot_in_sync"] = _employment_snapshot_is_current(employee, derived)
    # 전월 차액 정산(다음 달 지급·회수). pending 이 남은 것만 — 미리보기이고, 실제 항목은 저장할 때 서버가 다시 계산한다.
    if month:
        pay_items, deduction_items = _settlement_draft_parts(
            _read_hr("payroll_statements", user), email=str(employee.get("email") or ""),
            business_id=_record_business_id(employee), month=month,
        )
        result["settlement_items"] = {"pay_items": pay_items, "deduction_items": deduction_items}
    if derived and month:
        start = str(derived["employment"].get("start_date") or "")[:7]
        end = str(derived["employment"].get("end_date") or "")[:7]
        if (start and month < start) or (end and month > end):
            result["period_note"] = "급여 월이 계약 기간 밖입니다"
    return result


def _payroll_value_missing(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


def _payroll_payload_with_items(payload: dict[str, Any]) -> dict[str, Any]:
    """pay_items·deduction_items·work_summary 를 검증·정리하고, 비어 있는 합계 칸만 항목 합계로 채운다."""
    from app.services.yeoljeong_payroll_pdf import (
        INSURANCE_DEDUCTION_CODES,
        TAX_DEDUCTION_CODES,
        PayrollItemError,
        normalize_payroll_items,
    )

    try:
        items = normalize_payroll_items(payload)
    except PayrollItemError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    result = {key: value for key, value in payload.items() if key not in {"pay_items", "deduction_items", "work_summary"}}
    result.update(items)
    if "pay_items" in items and _payroll_value_missing(result.get("gross_pay")):
        result["gross_pay"] = sum(item["amount"] for item in items["pay_items"])
    for field, codes in (
        ("tax_withholding", TAX_DEDUCTION_CODES), ("insurance_deduction", INSURANCE_DEDUCTION_CODES), ("other_deduction", ("other",)),
    ):
        if "deduction_items" in items and _payroll_value_missing(result.get(field)):
            result[field] = sum(item["amount"] for item in items["deduction_items"] if item["code"] in codes)
    return result


def _payroll_employee_identity(employee: dict[str, Any] | None) -> dict[str, str]:
    """임금명세서 전용 식별 필드에는 생년월일과 마스킹된 주민등록번호만 옮긴다."""
    if not employee:
        return {}
    identity: dict[str, str] = {}
    number = str(employee.get("employee_no") or employee.get("id") or "").strip()
    if number and not re.search(r"\d{6}\s*-?\s*\d{7}", number):
        identity["employee_no"] = number
    birth = str(employee.get("birth_date") or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", birth):
        identity["employee_birth_date"] = birth
    mask = resident_number.masked(employee.get("resident_no_masked"))
    if mask:
        identity["resident_no_masked"] = mask
    return identity


def _apply_payroll_contract_defaults(
    payload: dict[str, Any], plan: dict[str, Any]
) -> tuple[dict[str, Any], list[str], dict[str, dict[str, Any]]]:
    """비어 있는 칸만 채운다. 관리자가 보낸 값은 그대로 두고, 계약과 다르면 이탈로 기록한다."""
    result = dict(payload)
    defaults = plan.get("defaults") or {}
    applied: list[str] = []
    deviation: dict[str, dict[str, Any]] = {}
    contract_pay_date = str((plan.get("contract_terms") or {}).get("pay_date") or "").strip()
    if contract_pay_date and _payroll_value_missing(result.get("pay_date")):
        result["pay_date"] = contract_pay_date
        applied.append("pay_date")
    for field in ("meal_provision", "employment_tax_type"):
        if field not in defaults:
            continue
        if _payroll_value_missing(result.get(field)):
            result[field] = defaults[field]
            applied.append(field)
        elif str(result.get(field)).strip() != str(defaults[field]):
            deviation[field] = {"contract": defaults[field], "input": result.get(field)}
    if "gross_pay" in defaults:
        if _payroll_value_missing(result.get("gross_pay")):
            result["gross_pay"] = defaults["gross_pay"]
            applied.append("gross_pay")
        # 과세/비과세 분할은 둘 다 비었고 총지급액이 계약 임금일 때만 채운다 —
        # 관리자가 총액을 바꿨는데 계약 분할을 끼우면 합계 검증이 깨진다.
        gross_matches = _employment_amount(result.get("gross_pay")) == defaults["gross_pay"]
        if gross_matches and all(_payroll_value_missing(result.get(key)) for key in ("taxable_pay", "non_tax_meal_allowance")):
            result["taxable_pay"] = defaults["taxable_pay"]
            result["non_tax_meal_allowance"] = defaults["non_tax_meal_allowance"]
            applied.extend(["taxable_pay", "non_tax_meal_allowance"])
        for field in ("gross_pay", "taxable_pay", "non_tax_meal_allowance"):
            if field in applied or _payroll_value_missing(result.get(field)):
                continue
            if _employment_amount(result.get(field)) != defaults[field]:
                deviation[field] = {"contract": defaults[field], "input": result.get(field)}
    return result, applied, deviation


def ensure_payroll_deliverable(statement: dict[str, Any]) -> None:
    """급여명세서 교부·알림·PDF 발송 진입점의 공통 관문. 확정(confirmed)은 막지 않고 교부만 막는다."""
    if not str((statement or {}).get("employee_email") or "").strip():
        raise HTTPException(status_code=409, detail="직원 계정 연결 전에는 교부할 수 없습니다")


# 직원에게 보여 줄 급여명세 상태(allow-list). draft·빈 값·cancelled·모르는 상태는 숨긴다.
PAYROLL_EMPLOYEE_VISIBLE_STATUSES = frozenset({"confirmed", "paid"})
PAYROLL_LOCKED_STATUSES = PAYROLL_EMPLOYEE_VISIBLE_STATUSES
PAYROLL_EDITABLE_STATUSES = frozenset({"", "draft"})
PAYROLL_UNCONFIRM_FIELDS = ("unconfirmed_by", "unconfirmed_at", "unconfirm_reason")
# 서버만 정하는 필드. 클라이언트가 보내도 버린다 — 상태·확정 주체·버전 체인·발송 이력을 위조할 수 없어야 한다.
PAYROLL_SERVER_FIELDS = frozenset({
    "status", "confirmed_by", "confirmed_at", "paid_by", "paid_at", "version", "root_id", "supersedes_id",
    "superseded_by", "superseded_at", "attendance_basis", "deliveries", "created_by", "created_at", "updated_at",
    "net_pay", "email_pending", "employee_email_masked", "source_contract_id", "contract_defaults_applied",
    "contract_deviation", "settlement_basis", "deleted_at", "tenant_id", "totals", "payroll_validation_errors",
    "employee_no", "employee_birth_date", "source_kind", "import_task", "statement_payload", "deduction_basis",
    "resident_no_masked", "resident_no_enc", "resident_no", "residentNoMasked", "residentNoEnc", "residentNo",
    "employee_resident_no", "employeeResidentNo",
    "contract_id", "contract_applies_from", "contract_applies_to", "contract_payroll_month", "non_tax_meal_allowance_basis",
    "payout", "payout_diff_resolution", "payout_diff_completions", "settlement_warnings",
    "pending_amount", "settled_amount", "settled_in", "claimed_amount", "claimed_in", "resolution_invalid",
    "held_amount", "held_applied", "held_balance", "held_origin_unreported", "held_balance_total", "held_employee_key",
    *PAYROLL_UNCONFIRM_FIELDS,
})
PAYROLL_CONTENT_FIELDS = (
    "employee_name", "business_id", "branch", "payroll_month", "pay_date", "employment_tax_type", "meal_provision",
    "gross_pay", "taxable_pay", "non_tax_meal_allowance", "tax_withholding", "insurance_deduction", "other_deduction",
    "net_pay", "memo", "pay_items", "deduction_items", "work_summary", "deduction_basis",
    "report_status", "unreported_reason", "held_items", "held_release_amount",
)
# 보류 금액 입력(클라이언트가 보내는 값). 요청에 없으면 이전 버전·초안의 값을 이어 간다.
HELD_INPUT_FIELDS = ("report_status", "unreported_reason", "held_items", "held_release_amount")
PAYROLL_DELIVERY_CONSENT_VERSION = "payroll-delivery-v1"
PAYROLL_ATTENDANCE_WAGE_TYPES = ("hourly", "daily")
_PAYROLL_DELIVERY_LOCK = threading.Lock()


def _payroll_state(row: dict[str, Any]) -> str:
    return str(row.get("status") or "").strip().lower()


def _normalize_payroll_month(payload: dict[str, Any]) -> str:
    """폼은 period, 서버·월 필터는 payroll_month 를 쓴다. 둘 다 받아 YYYY-MM 하나로 정규화한다."""
    found: dict[str, str] = {}
    for key in ("payroll_month", "period"):
        text = str(payload.get(key) or "").strip()
        if not text:
            continue
        match = re.fullmatch(r"(\d{4})[-./]?(0[1-9]|1[0-2])(?:[-./]?(?:0[1-9]|[12]\d|3[01]))?", text)
        if not match:
            raise HTTPException(status_code=400, detail=f"{key} 는 YYYY-MM 형식이어야 합니다")
        found[key] = f"{match.group(1)}-{match.group(2)}"
    if len(set(found.values())) > 1:
        raise HTTPException(status_code=400, detail="payroll_month 와 period 가 서로 다른 월입니다")
    return next(iter(found.values()), "")


def _int_or_zero(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _payroll_content(record: dict[str, Any]) -> dict[str, Any]:
    content: dict[str, Any] = {}
    for field in PAYROLL_CONTENT_FIELDS:
        value = record.get(field)
        if field == "report_status":
            content[field] = "unreported" if str(value or "").strip().lower() == "unreported" else "reported"
        elif field == "held_release_amount":
            content[field] = _int_or_zero(value)
        elif isinstance(value, (list, dict)):
            content[field] = json.dumps(value, ensure_ascii=False, sort_keys=True) if value else ""
        else:
            content[field] = value if isinstance(value, int) and not isinstance(value, bool) else str(value or "").strip()
    return content


def _payroll_changes(before: dict[str, Any], after: dict[str, Any]) -> dict[str, dict[str, Any]]:
    old, new = _payroll_content(before), _payroll_content(after)
    return {
        key: {"before": str(old[key])[:200], "after": str(new[key])[:200]} if key in {"memo", "pay_items", "deduction_items", "work_summary", "held_items"} else {"before": old[key], "after": new[key]}
        for key in PAYROLL_CONTENT_FIELDS
        if old[key] != new[key]
    }


def _audit_payroll(user: dict[str, Any], record: dict[str, Any], action: str, details: dict[str, Any] | None = None) -> bool:
    return _append_employment_audit(
        tenant_id=str(record.get("tenant_id") or ""),
        business_id=str(record.get("business_id") or ""),
        actor=_email(user),
        action=action,
        resource_type=PAYROLL_AUDIT_RESOURCE,
        resource_id=str(record.get("id") or ""),
        details={
            "payroll_month": str(record.get("payroll_month") or ""),
            "version": int(record.get("version") or 1),
            "status": _payroll_state(record) or "draft",
            **(details or {}),
        },
    )


def _payroll_with_totals(row: dict[str, Any]) -> dict[str, Any]:
    from app.services.yeoljeong_payroll_pdf import payroll_totals

    return {**row, "totals": payroll_totals(row)}


def _with_freelancer_labor_risk(rows: list[dict[str, Any]], user: dict[str, Any]) -> list[dict[str, Any]]:
    """관리자 급여 목록에 프리랜서 근로자성 경고 문구를 붙인다(저장값은 바꾸지 않는다)."""
    if not any(str(row.get("employment_tax_type") or "") == "freelancer_33" for row in rows):
        return rows
    contracts = {str(c.get("id") or ""): c for c in _read_hr("contracts", user)}
    patterns = {str(emp.get("id") or ""): emp.get("work_pattern") for emp in _read_hr("employee_join_requests", user)}
    out = []
    for row in rows:
        if str(row.get("employment_tax_type") or "") != "freelancer_33":
            out.append(row)
            continue
        contract = contracts.get(str(row.get("source_contract_id") or row.get("contract_id") or ""), {})
        basis = (row.get("settlement_basis") or {}).get("fee_basis") or (row.get("attendance_basis") or {}).get("fee_basis")
        wage_type = ((row.get("attendance_basis") or {}).get("wage_type") or _contract_payload_value(contract, "wage_type", "wageType"))
        basis = basis or _contract_payload_value(contract, "fee_basis", "feeBasis")
        notice = freelancer_labor_risk_notice("freelancer", wage_type, basis, patterns.get(str(row.get("employee_request_id") or "")))
        out.append({**row, "labor_risk_notice": notice} if notice else row)
    return out


def list_payroll(user: dict[str, Any], payroll_month: str = "", include_history: bool = False) -> list[dict[str, Any]]:
    """본인(관리자는 테넌트 전체) 급여명세. 직원에게는 확정 이상만, 새 버전으로 대체된 이전 버전은 이력 조회에서만 보인다."""
    all_rows = _read_hr("payroll_statements", user)
    rows = _filter_user(all_rows, user, "employee_email")
    if _is_admin(user):
        states, held_states = _settlement_states(all_rows), _held_states(all_rows)
        rows = [{**row, **states.get(str(row.get("id") or ""), {}), **held_states.get(str(row.get("id") or ""), {})} for row in rows]
        rows = _with_freelancer_labor_risk(rows, user)
    else:
        # 차액 처리 메모·경고는 관리자 내부 기록이다 — 직원 응답에는 싣지 않는다.
        hidden = {"payout_diff_resolution", "payout_diff_completions", "settlement_warnings", "settlement_opt_out",
                  *PAYROLL_UNCONFIRM_FIELDS}
        rows = [
            {key: value for key, value in row.items() if key not in hidden}
            for row in rows if _payroll_state(row) in PAYROLL_EMPLOYEE_VISIBLE_STATUSES
        ]
    if not include_history:
        rows = [row for row in rows if not row.get("superseded_by")]
    month = _normalize_payroll_month({"payroll_month": payroll_month}) if str(payroll_month or "").strip() else ""
    if month:
        rows = [row for row in rows if str(row.get("payroll_month") or "") == month]
    return sorted((_payroll_with_totals(row) for row in rows), key=lambda row: row.get("updated_at", ""), reverse=True)


async def _db_payroll_list_attendance(business_id: str, month: str, tenant: str) -> list[dict[str, Any]]:
    """목록 대상 합집합용 사업장·월 근태. 쓰기 경로의 개인별 조회는 유지한다."""
    import asyncpg

    from app.services.obys_attendance_checkout import checkout_evidence_sql

    first, last = _month_bounds(month)
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        rows = await conn.fetch(
            "SELECT employee_email, employee_name, branch, work_date, status, memo, worked_minutes, check_in_at, check_out_at, "
            "id, business_id, start_at, end_at, break_minutes, updated_at, "
            f"CASE WHEN check_in_at IS NOT NULL AND check_out_at IS NULL THEN {checkout_evidence_sql('$4')} "
            "END AS checkout_evidence "
            "FROM yeoljeong_attendance_records a WHERE business_id=$1 AND work_date >= $2 AND work_date <= $3 "
            "AND deleted_at IS NULL", business_id, first, last, tenant,
        )
        return [dict(row) for row in rows]
    finally:
        await conn.close()


def _payroll_without_absent_days(attendance):
    absent_days = {str(row.get("work_date"))[:10] for row in attendance
                   if str(row.get("status") or "").strip().lower() == "rejected"
                   and row.get("memo") == "결근(대표 확인)"}
    return [row for row in attendance if str(row.get("work_date"))[:10] not in absent_days]


def _payroll_worked_rows(attendance, default_rows=()):
    """초안과 목록이 공유하는 실근무 판정. 기본 출근 행은 기존 생성 규칙을 따른다."""
    from app.services.obys_attendance_checkout import checkout_missing

    return [row for row in _payroll_without_absent_days(attendance)
            if str(row.get("status") or "").strip().lower() == "approved"
            and not checkout_missing(row)
            and int(row.get("worked_minutes") or 0) > 0] + [
                row for row in default_rows if int(row.get("worked_minutes") or 0) > 0]


def _payroll_list_reasons(terms, attendance, month_confirmed, pending_count, default_rows=()):
    from app.services.obys_attendance_checkout import checkout_missing

    attendance = _payroll_without_absent_days(attendance)
    reasons = []
    if not terms:
        reasons.append("서명 계약 없음")
    basis = freelancer_fee_basis(terms.get("contract_type"), terms.get("wage_type"), terms.get("fee_basis")) if terms else ""
    if basis == "lump":
        reasons.append("용역비 금액 확정 필요(건별 계약)")
    # 월정액·건별 용역의 계약 기반 정산은 근태 월 확정과 무관하다.
    attendance_based = not basis or basis in FREELANCER_ATTENDANCE_FEE_BASES
    if attendance_based:
        if not month_confirmed:
            reasons.append("근태 월 확정 전")
        unconfirmed = sum(str(r.get("status") or "").strip().lower() not in {"approved", "rejected"}
                          or checkout_missing(r)
                          for r in attendance)
        if unconfirmed:
            reasons.append(f"미확정 근태 {unconfirmed}건")
        if pending_count:
            reasons.append(f"처리 안 된 근무·정정 신청 {pending_count}건")
        if not _payroll_worked_rows(attendance, default_rows):
            reasons.append("이번 달 근무 0일")
    return reasons


def _payroll_contract_order_warnings(contracts):
    by_id = {str(r.get("id")): r for r in contracts}
    warnings = []
    for amendment in contracts:
        original = by_id.get(str(amendment.get("amends_contract_id") or ""))
        def contract_date(row):
            source = row.get("signed_snapshot") if isinstance(row.get("signed_snapshot"), dict) else row
            try:
                return date.fromisoformat(str(_contract_payload_value(source, "contract_date", "contractDate") or "")[:10])
            except ValueError:
                return None
        original_date = contract_date(original) if original else None
        amendment_date = contract_date(amendment)
        if original_date and amendment_date and original_date > amendment_date:
            def describe(row):
                amount = _employment_terms_from_contract(row).get("wage") or 0
                return f"{str(row.get('id') or '')[:8]} · {amount:,}원"
            warnings.append({"label": "계약 순서 확인 필요", "title": f"원계약 {describe(original)} / 변경계약 {describe(amendment)}"})
    return warnings


async def _db_payroll_list_inputs(tenant, business_id, month, previous_month):
    """직원 수와 무관하게 목록 자료를 사업장 단위로 한 번씩 읽는다."""
    import asyncpg

    first, last = _month_bounds(month)
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        schedules = await conn.fetch(
            "SELECT employee_email, work_date, start_time, end_time, break_minutes, kind "
            "FROM yeoljeong_work_schedules WHERE business_id=$1 AND work_date BETWEEN $2 AND $3 "
            "AND deleted_at IS NULL AND kind='work'", business_id, first, last,
        )
        pending = await conn.fetch(
            "SELECT lower(trim(employee_email)) AS email, count(*) AS n FROM obys_attendance_corrections "
            "WHERE tenant_id=$1::uuid AND business_id=$2 AND status='pending' AND kind IN ('new_entry','correction') "
            "AND ((requested->>'work_date' BETWEEN $3 AND $4) OR (original->>'work_date' BETWEEN $3 AND $4)) "
            "GROUP BY lower(trim(employee_email))", tenant, business_id, first.isoformat(), last.isoformat(),
        )
        result = {"schedules": [dict(r) for r in schedules], "pending": {r["email"]: r["n"] for r in pending}}
        for name in ("contracts", "employee_join_requests", "payroll_statements"):
            table = DB_LEDGER_TABLE_BY_NAME[name]
            sql = f"SELECT * FROM {table} WHERE tenant_id=$1::uuid AND business_id=$2 AND deleted_at IS NULL "
            args = [tenant, business_id]
            if name == "payroll_statements":
                sql += "AND payroll_month IN ($3,$4) "
                args.extend([month, previous_month])
            rows = await conn.fetch(sql + "ORDER BY updated_at DESC NULLS LAST, created_at DESC NULLS LAST, id DESC", *args)
            result[name] = [_db_row_to_record(name, row) for row in rows]
        return result
    finally:
        await conn.close()


def payroll_list_people(user: dict[str, Any], business_id: str, payroll_month: str) -> dict[str, Any]:
    """관리자 급여 목록의 계약·근태·근무표·명세 대상과 읽기 전용 예상액."""
    tenant = _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(403, "급여 목록 조회 권한이 없습니다")
    business_id = _require_business_for_tenant(business_id, user)
    month = _normalize_payroll_month({"payroll_month": payroll_month})
    if not month:
        raise HTTPException(400, "급여월이 필요합니다")
    first, last = _month_bounds(month)
    from app.services.obys_payroll_estimate import estimate_payroll, estimate_summary, project_work

    previous_month = (first - timedelta(days=1)).isoformat()[:7]
    attendance = _run_db(_db_payroll_list_attendance(business_id, month, tenant)) if _db_available() else None
    if not isinstance(attendance, list):
        raise HTTPException(503, "급여 목록 근태 저장소를 읽을 수 없습니다")
    inputs = _run_db(_db_payroll_list_inputs(tenant, business_id, month, previous_month))
    if inputs is None:
        raise HTTPException(503, "급여 목록 근무표·신청·인사 자료를 읽을 수 없습니다")
    confirmed = _payroll_month_confirmed(tenant, business_id, month)
    now = datetime.now(KST)

    def email_of(row):
        return str(row.get("employee_email") or row.get("email") or "").strip().lower()

    def in_scope(row):
        return (not row.get("deleted_at") and str(row.get("business_id")) == business_id
                and str(row.get("tenant_id")) == tenant)

    employees, by_id = {}, {}
    for row in inputs["employee_join_requests"]:
        if in_scope(row) and email_of(row):
            by_id[str(row["id"])] = row
            if row.get("status") == "approved":
                employees.setdefault(email_of(row), row)

    def linked_email(row):
        request_id = str(row.get("employee_request_id") or "")
        email = email_of(row)
        if not request_id:
            return email
        owner = by_id.get(request_id)
        if owner is None or (email and email != email_of(owner)):
            return ""
        return email_of(owner)

    # SQL의 최신순을 유지하고 대체된 버전은 당월·전월 모두 제외한다.
    statements = {month: {}, previous_month: {}}
    for row in inputs["payroll_statements"]:
        period = row.get("payroll_month")
        if not in_scope(row) or row.get("superseded_by") or period not in statements:
            continue
        email = linked_email(row)
        if email:
            statements[period].setdefault(email, row)

    grouped, records, schedules = {}, {}, {}
    for contract in inputs["contracts"]:
        if (in_scope(contract) and _contract_is_live_signed(contract)
                and contract.get("contract_type") in EMPLOYMENT_SOURCE_CONTRACT_TYPES):
            email = linked_email(contract)
            if email:
                grouped.setdefault(email, []).append({**contract, "employee_email": email})
    for row in attendance:
        if email_of(row):
            records.setdefault(email_of(row), []).append(row)
    for row in inputs["schedules"]:
        if row.get("kind") == "work" and not row.get("deleted_at"):
            schedules.setdefault(email_of(row), []).append(row)

    target_emails = set(records) | (set(employees) & (set(schedules) | set(statements[month])))
    for email, sources in grouped.items():
        periods = _contract_effective_periods(sources)
        if any(periods[str(r.get("id") or "")]["applies_from"] <= last
               and (periods[str(r.get("id") or "")]["applies_to"] is None or periods[str(r.get("id") or "")]["applies_to"] >= first)
               and (_contract_end_day(r) is None or _contract_end_day(r) >= first) for r in sources):
            target_emails.add(email)

    people = []
    for email in sorted(target_emails):
        employee = employees.get(email, {})
        if not employee_work_date_allowed(employee, first):
            continue
        sources = grouped.get(email, [])
        derived = _derive_current_employment(sources, employee_email=email, employee_request_id="", business_id=business_id, payroll_month=month)
        terms = derived["employment"] if derived else None
        if terms and terms.get("end_date") and terms["end_date"][:10] < first.isoformat():
            terms = None  # 다른 조회에서 허용하는 만료 계약 폴백을 예상액에 쓰지 않는다.
        pending = inputs["pending"].get(email, 0)
        sample = employee or (records[email][0] if email in records else sources[-1])
        rows = [r for r in records.get(email, []) if employee_work_date_allowed(employee, r.get("work_date", ""))]
        basis = freelancer_fee_basis(terms.get("contract_type"), terms.get("wage_type"), terms.get("fee_basis")) if terms else ""
        last_work_date = employee.get("last_work_date") if employee.get("employment_status") == "separated" else None
        # 결근 표지를 걷어낸 뒤에도 그 날짜에 기본 출근이 생기지 않도록 원본 날짜로 막는다.
        taken = {str(r.get("work_date"))[:10] for r in rows}
        open_shifts = [s for s in schedules.get(email, []) if str(s["work_date"])[:10] not in taken]
        work = project_work(_payroll_without_absent_days(rows), open_shifts, now=now, last_work_date=last_work_date)
        reasons = _payroll_list_reasons(terms, rows, confirmed, pending, work["default_rows"])
        estimate = estimate_payroll(
            month=month, now=now, terms=terms, fee_basis=basis, work=work, previous=statements[previous_month].get(email),
            last_work_date=last_work_date, scheduled_hours=_monthly_scheduled_hours(terms), pending_requests=pending,
            contract_conflict=bool(_payroll_contract_order_warnings(sources)),
        )
        people.append({"employee_email": email, "masked_email": _mask_email(email),
                       "employee_request_id": employee.get("id") or "", "name": sample.get("name") or sample.get("employee_name") or "이름 미등록",
                       "branch": sample.get("branch") or "", "reasons": reasons, "estimate": estimate,
                       "contract_warnings": _payroll_contract_order_warnings(sources)})
    return {"people": people, "payroll_month": month, "business_id": business_id,
            "has_activity": bool(records or schedules),
            "estimate_summary": estimate_summary(people, statements[month], now=now, month_closed=confirmed),
            "contract_warnings": [{"employee_email": email, "warnings": _payroll_contract_order_warnings(sources)}
                                  for email, sources in grouped.items()]}


def _admin_payroll_row(statement_id: str, user: dict[str, Any], *, action_label: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail=f"급여내역서 {action_label} 권한이 없습니다")
    rows = _read_hr("payroll_statements", user)
    row = _require_hr_record(_find(rows, statement_id), user, detail="급여내역서를 찾을 수 없습니다")
    return rows, row


def payroll_versions(statement_id: str, user: dict[str, Any]) -> list[dict[str, Any]]:
    """같은 명세의 모든 버전(대체된 것 포함)을 버전 오름차순으로."""
    rows, row = _admin_payroll_row(statement_id, user, action_label="이력 조회")
    root = str(row.get("root_id") or row.get("id") or "")
    chain = [item for item in rows if str(item.get("root_id") or item.get("id") or "") == root]
    state = _settlement_state(chain, _settlement_book(rows)) or {}
    return [{**_payroll_with_totals(item), **state} for item in sorted(chain, key=lambda item: (int(item.get("version") or 1), str(item.get("id"))))]


def _validated_payroll_amounts(payload: dict[str, Any], *, enforce_deduction_cap: bool = True) -> dict[str, int]:
    amounts = {
        field: _payroll_integer_for_api(payload.get(field), field=field)
        for field in ("gross_pay", "taxable_pay", "non_tax_meal_allowance", "tax_withholding", "insurance_deduction", "other_deduction")
    }
    for field, value in amounts.items():
        if value < 0:
            raise HTTPException(status_code=400, detail=f"{field}은 0 이상이어야 합니다")
    gross, taxable_pay, non_tax_meal = amounts["gross_pay"], amounts["taxable_pay"], amounts["non_tax_meal_allowance"]
    if taxable_pay or non_tax_meal:
        # 전월 정산 지급분은 이미 기준월에 신고된 금액이라 과세 기준(과세급여+비과세)에 들어가지 않는다.
        if taxable_pay + non_tax_meal + _settlement_pay_total(payload) + _held_release_lines_total(payload) != gross:
            raise HTTPException(status_code=400, detail="과세급여와 비과세 식대 합계가 총지급액과 일치해야 합니다")
        if non_tax_meal > 200000:
            raise HTTPException(status_code=400, detail="비과세 식대는 월 200,000원 이내로 입력하십시오")
        if non_tax_meal > 0 and str(payload.get("meal_provision") or "") != "cash_no_meal":
            raise HTTPException(status_code=400, detail="사용자가 식사를 제공하는 경우 현금 식대를 비과세로 분류할 수 없습니다")
    deductions = amounts["tax_withholding"] + amounts["insurance_deduction"] + amounts["other_deduction"]
    if enforce_deduction_cap and deductions > gross:
        raise HTTPException(status_code=400, detail="공제 합계가 총지급액을 넘을 수 없습니다")
    return amounts


def save_payroll(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """저장. 확정(confirmed)·지급(paid) 명세는 덮어쓰지 않고 새 버전(draft)으로만 고친다.

    status 는 서버만 정한다. 클라이언트의 status="confirmed" 는 확정 요청으로만 읽고, 확정자·시각은 서버가 채운다.
    """
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="급여내역서 작성 권한이 없습니다")
    wants_confirm = str(payload.get("status") or "").strip().lower() == "confirmed"
    email = str(payload.get("employee_email") or "").strip().lower()
    request_id = str(payload.get("employee_request_id") or "").strip()
    if not email and request_id:
        employee = _find_employee_record(user, employee_email="", employee_request_id=request_id)
        email = str((employee or {}).get("email") or "").strip().lower()

    def write() -> dict[str, Any]:
        saved, changed = _save_payroll_record(payload, user)
        if wants_confirm and changed and _payroll_state(saved) in PAYROLL_EDITABLE_STATUSES:
            return _confirm_payroll_unlocked(str(saved["id"]), user)
        return saved
    return _payroll_locked(email, write)


def _payroll_locked(email: str, operation, *extra_keys: str):
    """급여 명세 쓰기를 직원 쓰기 잠금 안에서 수행한다. 계약 연결 백필·초안 생성과 같은 잠금이다.

    이메일 연결 전 명세들은 빈 이메일 키를 공유한다. 중첩 호출 금지(같은 잠금을 두 번 잡지 않는다).
    """
    return _serialized_employee_write(email, operation, *extra_keys)


def _payroll_lock_email(row: dict[str, Any]) -> str:
    return str(row.get("employee_email") or "").strip().lower()


def _monthly_scheduled_hours(employment: dict[str, Any] | None) -> float | None:
    """계약 weekly_hours("주 10시간 30분"·"주 10.5시간"·"주10시간")에서 월 소정근로시간(주휴 제외)을 구한다.

    계약이 없거나 읽을 수 없으면 None."""
    text = str(((employment or {}).get("weekly_hours")) or "")
    match = re.search(r"주\s*(\d+(?:\.\d+)?)\s*시간(?:\s*(\d+)\s*분)?", text)
    if not match:
        return None
    weekly = float(match.group(1)) + float(match.group(2) or 0) / 60
    return weekly * 365 / 7 / 12


def preview_payroll_deductions(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """저장 없이 공제 항목을 계산해 돌려준다(DB 쓰기 없음). 수동 보존·단시간 가입 제외 판정은 저장과 같은 함수를 쓴다."""
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="급여 공제 미리보기 권한이 없습니다")
    from app.services.yeoljeong_payroll_deductions import (
        INSURANCE_CODES, TAX_CODES, apply_statutory_deductions, formula_amount, formula_inputs, pending_input_codes,
    )
    from app.services.yeoljeong_payroll_pdf import PayrollItemError, normalize_payroll_items

    month = str(payload.get("payroll_month") or payload.get("month") or "").strip()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise HTTPException(status_code=400, detail="payroll_month 는 YYYY-MM 형식이어야 합니다")
    taxable = _payroll_integer_for_api(payload.get("taxable_pay"), field="taxable_pay")
    # 월 소정근로시간은 요청값을 받지 않는다(요청에 monthly_scheduled_hours 가 있어도 무시). 저장 경로와 같게 계약에서만 읽는다.
    hours: float | None = None
    email = str(payload.get("employee_email") or "").strip().lower()
    request_id = str(payload.get("employee_request_id") or "").strip()
    if email or request_id:
        employee = _find_employee_record(user, employee_email=email, employee_request_id=request_id)
        if not employee:
            raise HTTPException(status_code=403, detail="급여 공제 미리보기 권한이 없습니다")
        derived = _derive_current_employment(
            _read_hr("contracts", user), employee_email=str(employee.get("email") or ""),
            employee_request_id=str(employee.get("id") or ""), business_id=_record_business_id(employee),
            payroll_month=month,
        )
        hours = _monthly_scheduled_hours((derived or {}).get("employment"))
    raw_items = payload.get("deduction_items") or []
    if not isinstance(raw_items, list) or not all(isinstance(item, dict) for item in raw_items):
        raise HTTPException(status_code=400, detail="deduction_items 는 항목 목록이어야 합니다")
    typed: dict[str, dict[str, Any]] = {}  # 계산식 입력값을 고친 항목: code → 요청 formula
    prepared: list[dict[str, Any]] = []
    for raw in raw_items:
        if raw.get("source") == SETTLEMENT_SOURCE or raw.get("settlement_of_root_id"):
            continue  # 정산 항목은 법정 공제 계산 대상이 아니다
        item = {key: value for key, value in raw.items() if key not in {"formula", "note_manual"}}
        formula = raw.get("formula")
        if isinstance(formula, dict) and formula.get("edited"):
            amount = formula_amount(formula.get("base"), formula.get("rate_pct"))
            if amount is None:
                raise HTTPException(status_code=400, detail="기준금액은 0 이상 정수, 요율은 0~100(%) 숫자여야 합니다")
            # 관리자가 직접 쓴 메모(note_manual)는 자동 문구로 덮어쓰지 않는다. 판정은 화면이 보낸 표시만 쓴다(접두사 추측 금지).
            written = bool(raw.get("note_manual")) and bool(str(raw.get("calc_note") or "").strip())
            item.update(
                amount=amount, source="manual",
                calc_note=str(raw.get("calc_note")) if written else f"기준금액 {int(str(formula['base']).strip()):,}원 × {Decimal(str(formula['rate_pct']).strip()).normalize():f}%, 10원 미만 절사(관리자 수정)",
            )
            typed.setdefault(str(item.get("code")), {"base": int(str(formula["base"]).strip()), "rate_pct": float(formula["rate_pct"])})
        prepared.append(item)
    try:
        current = normalize_payroll_items({"deduction_items": prepared}).get("deduction_items") or []
    except PayrollItemError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    items, basis = apply_statutory_deductions(
        current, month=month, taxable_pay=taxable, tax_family_count=payload.get("family", payload.get("tax_family_count")),
        monthly_scheduled_hours=hours, trust_auto=True,
    )
    health = next((i for i in items if i["code"] == "health_insurance"), None)
    formulas = formula_inputs(month, taxable, int(health["amount"]) if health else None)
    out = []
    for item in items:
        row = dict(item)
        row["needs_input"] = bool(row.get("needs_input")) and not row.get("confirmed")
        row["calc_note"] = str(row.get("calc_note") or "")
        shown = typed.get(row["code"]) if row.get("source") == "manual" and row["code"] in typed else formulas.get(row["code"])
        if shown and not (hours is not None and row["code"] in {"national_pension", "health_insurance", "long_term_care"} and basis.get("short_time_exclusion")):
            row["formula"] = shown
        out.append(row)
    sums = {name: sum(int(i["amount"]) for i in items if i["code"] in codes) for name, codes in (
        ("tax_withholding", TAX_CODES), ("insurance_deduction", INSURANCE_CODES), ("other_deduction", OTHER_DEDUCTION_CODES))}
    return {
        "deduction_items": out, **sums, "total_deductions": sum(sums.values()),
        "pending_codes": pending_input_codes(items), "monthly_scheduled_hours": None if hours is None else round(hours, 2),
        "short_time_exclusion": bool(basis.get("short_time_exclusion")), "deduction_basis": basis,
    }


def _apply_statutory_payroll_deductions(
    statement: dict[str, Any], target: dict[str, Any] | None, monthly_scheduled_hours: float | None = None,
) -> None:
    """four_insurance 명세의 4대보험·소득세 항목을 항목 단위로 채우고 합계·실수령액을 다시 맞춘다(제자리 수정).

    프리랜서(3.3%)·기타 구분은 건드리지 않는다. 관리자가 고친 항목은 보존하고 자동 항목만 현재 과세급여로 재계산한다."""
    if str(statement.get("employment_tax_type") or "").strip() != "four_insurance":
        return
    from app.services.yeoljeong_payroll_deductions import INSURANCE_CODES, TAX_CODES, apply_statutory_deductions
    from app.services.yeoljeong_payroll_pdf import PayrollItemError, normalize_payroll_items, payroll_items_errors

    try:
        current = normalize_payroll_items(statement).get("deduction_items") or []
    except PayrollItemError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    # 정산 항목은 법정 공제 계산에 넣지 않고 그대로 뒤에 다시 붙인다.
    settlement_items = [item for item in current if item.get("source") == SETTLEMENT_SOURCE]
    current = [item for item in current if item.get("source") != SETTLEMENT_SOURCE]
    entered = {field: statement.get(field) for field in ("tax_withholding", "insurance_deduction", "other_deduction")}
    entered["other_deduction"] = int(entered["other_deduction"] or 0) - sum(item["amount"] for item in settlement_items)
    taxable = _payroll_integer_for_api(statement.get("gross_pay"), field="gross_pay") - _payroll_integer_for_api(
        statement.get("non_tax_meal_allowance"), field="non_tax_meal_allowance"
    ) - _settlement_pay_total(statement) - _held_release_lines_total(statement)  # 전월 정산·보류금 지급분은 과세 기준에서 제외
    items, basis = apply_statutory_deductions(
        current,
        month=str(statement.get("payroll_month") or ""),
        taxable_pay=taxable,
        previous_basis=(target or {}).get("deduction_basis") or None,
        totals=entered,
        tax_family_count=statement.get("tax_family_count"),
        monthly_scheduled_hours=monthly_scheduled_hours,
    )
    try:
        items = normalize_payroll_items({"deduction_items": [*items, *settlement_items]})["deduction_items"]
    except PayrollItemError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    statement["deduction_items"] = items
    statement["deduction_basis"] = basis
    for field, codes in (("tax_withholding", TAX_CODES), ("insurance_deduction", INSURANCE_CODES), ("other_deduction", OTHER_DEDUCTION_CODES)):
        statement[field] = sum(item["amount"] for item in items if item["code"] in codes)
    amounts = _validated_payroll_amounts(statement)
    statement.update(amounts)
    statement["net_pay"] = amounts["gross_pay"] - amounts["tax_withholding"] - amounts["insurance_deduction"] - amounts["other_deduction"]
    errors = payroll_items_errors(statement)
    if errors:
        raise HTTPException(status_code=400, detail=errors[0])


def _save_payroll_record(
    raw_payload: dict[str, Any], user: dict[str, Any], *, server_fields: dict[str, Any] | None = None,
    employment_override: dict[str, Any] | None = None
) -> tuple[dict[str, Any], bool]:
    """(저장된 레코드, 쓰기 여부). 잠긴 명세와 내용이 같으면 아무것도 쓰지 않는다."""
    payload = {key: value for key, value in raw_payload.items() if key not in PAYROLL_SERVER_FIELDS}
    requested_id = str(raw_payload.get("id") or "").strip()
    rows = _read_hr("payroll_statements", user)
    requested_row = _find(rows, requested_id) if requested_id else None
    fact_row = _chain_fact_row(rows, _payroll_root(requested_row)) if requested_row else None
    payload = _strip_client_held_lines(payload)
    payload, requested_settlements = _strip_client_settlement_items(
        payload, rows, facts=_settlement_lines(fact_row, {str(row.get("id") or ""): row for row in rows}) if fact_row else [],
    )
    email = str(payload.get("employee_email") or "").strip().lower()
    request_id = str(payload.get("employee_request_id") or "").strip()
    # 이메일도 직원 요청 ID 도 없으면 직원 계정과 연결할 수 없다 — 조회·계약 기본값을 건너뛰고 이름으로만 저장한다.
    employee = _find_employee_record(user, employee_email=email, employee_request_id=request_id) if (email or request_id) else None
    if not email and employee:
        email = str(employee.get("email") or "").strip().lower()
    if not email and not _name_key(payload.get("employee_name")):
        raise HTTPException(status_code=400, detail="이메일이 없으면 직원 이름이 필요합니다")
    month = _normalize_payroll_month(payload)
    derived = employment_override or (
        _derive_current_employment(
            _read_hr("contracts", user),
            employee_email=str(employee.get("email") or ""),
            employee_request_id=str(employee.get("id") or ""),
            business_id=_record_business_id(employee),
            payroll_month=month,
        )
        if employee
        else None
    )
    plan = _payroll_defaults_from_employment(derived)
    scheduled_hours = _monthly_scheduled_hours((derived or {}).get("employment"))
    payload = _payroll_payload_with_items(payload)
    payload, defaults_applied, deviation = _apply_payroll_contract_defaults(payload, plan)
    # 4대보험 근로자는 자동 항목을 저장 직전에 다시 계산하므로, 요청에 실려 온 이전 공제 합계로 지급액 초과를
    # 판단하면 총지급액을 낮추는 정상 수정이 막힌다. 초과 검증은 재계산 뒤 합계로 _apply_statutory_payroll_deductions 가 한다.
    amounts = _validated_payroll_amounts(
        payload, enforce_deduction_cap=str(payload.get("employment_tax_type") or "").strip() != "four_insurance",
    )
    from app.services.yeoljeong_payroll_pdf import payroll_items_errors

    item_errors = payroll_items_errors({**payload, **amounts})
    if item_errors:
        raise HTTPException(status_code=400, detail=item_errors[0])
    net_pay = amounts["gross_pay"] - amounts["tax_withholding"] - amounts["insurance_deduction"] - amounts["other_deduction"]

    existing = _find(rows, requested_id) if requested_id else None
    target = existing
    mode = "create"
    if existing:
        state = _payroll_state(existing)
        if state in PAYROLL_EDITABLE_STATUSES:
            mode = "update_draft"
        elif state in PAYROLL_LOCKED_STATUSES:
            if existing.get("superseded_by"):
                raise HTTPException(status_code=409, detail="이미 새 버전으로 대체된 명세입니다. 최신 버전을 수정하십시오")
            successor = next(
                (item for item in rows if str(item.get("supersedes_id") or "") == str(existing.get("id")) and _payroll_state(item) in PAYROLL_EDITABLE_STATUSES),
                None,
            )
            mode, target = ("update_draft", successor) if successor else ("new_version", existing)
        else:
            raise HTTPException(status_code=409, detail="수정할 수 없는 상태의 급여명세입니다")

    now = _now()
    actor = _email(user)
    statement = {
        **payload,
        "employee_email": email,
        "employee_email_masked": _mask_email(email),
        "email_pending": not email,
        **amounts,
        "net_pay": net_pay,
        "payroll_month": month,
        **_payroll_contract_link(derived, month),
        "source_contract_id": plan["source_contract_id"],
        "contract_defaults_applied": defaults_applied,
        "contract_deviation": deviation,
        "status": "draft",
        "updated_at": now,
    }
    statement.pop("period", None)
    if month:
        statement["period"] = month
    statement.update(_payroll_employee_identity(employee))
    if mode == "create":
        statement_id = requested_id or str(uuid4())
        statement.update(id=statement_id, version=1, root_id=statement_id, created_by=actor, created_at=now)
    elif mode == "update_draft":
        statement.update(
            id=target["id"], version=int(target.get("version") or 1), root_id=target.get("root_id") or target["id"],
            created_by=target.get("created_by") or actor, created_at=target.get("created_at") or now,
        )
        if target.get("supersedes_id"):
            statement["supersedes_id"] = target["supersedes_id"]
        if target.get("attendance_basis"):
            statement["attendance_basis"] = target["attendance_basis"]
        if target.get("unconfirmed_at"):
            for field in (*PAYROLL_UNCONFIRM_FIELDS, "deliveries"):
                if field in target:
                    statement[field] = copy.deepcopy(target[field])
    else:
        statement.update(
            id=str(uuid4()), version=int(existing.get("version") or 1) + 1, root_id=existing.get("root_id") or existing["id"],
            supersedes_id=existing["id"], created_by=actor, created_at=now,
        )
    if target and target.get("settlement_basis"):
        statement["settlement_basis"] = copy.deepcopy(target["settlement_basis"])
    if server_fields:
        statement.update(server_fields)
    if target:
        # 지급 기록은 서버 필드라 요청에 없다. 정정해도 체인의 지급 사실은 그대로이므로 옮겨 온다.
        statement.update({field: copy.deepcopy(target[field]) for field in PAYROLL_CHAIN_FIELDS if field in target})
        for field in ("raw_net", "bank_paid_amount"):
            if field in target:
                statement.setdefault(field, target[field])
    statement = _owned_hr_record(statement, user)
    settlement_opt_out = _settlement_opt_out(payload, target)
    # 내용이 같은지는 사실 줄까지만 보고 판단한다. 남은 차액의 청구 줄만으로 지급된 명세에 정정 초안이 생기면 안 된다.
    baseline = copy.deepcopy(statement) if mode == "new_version" and not server_fields else None
    has_settlement = _attach_settlement_items(statement, rows, requested=requested_settlements, opt_out=settlement_opt_out)
    if has_settlement and not (raw_payload.get("pay_items") or raw_payload.get("deduction_items")):
        # 합계에는 이미 사실 금액이 들어 있을 수 있다. 항목 없이 서버가 줄을 다시 붙이면 이중 합산되므로 거부한다(저장 전).
        raise HTTPException(status_code=400, detail="정산 항목이 있는 명세는 지급·공제 항목을 함께 보내야 합니다")

    if baseline is not None:
        _attach_settlement_items(baseline, rows, requested={}, opt_out=settlement_opt_out, claims=False)
        # 자동 산정 이전의 내용이 같으면(과거 항목 없는 확정 명세 재저장 포함) 새 버전을 만들지 않는다.
        probe = {**baseline, "deduction_basis": existing["deduction_basis"]} if existing.get("deduction_basis") else baseline
        if not _payroll_changes(existing, probe):
            return existing, False
        _apply_statutory_payroll_deductions(baseline, target, scheduled_hours)
        _apply_held_amounts(baseline, rows, target=target, fact_row=_chain_fact_row(rows, _payroll_root(baseline)), enforce=False)
        if not _payroll_changes(existing, baseline):
            return existing, False
    _apply_statutory_payroll_deductions(statement, target, scheduled_hours)
    if has_settlement:
        _assert_settlement_fits(statement)
    _apply_held_amounts(
        statement, rows, target=target, fact_row=_chain_fact_row(rows, _payroll_root(statement)),
        items_sent=bool(raw_payload.get("pay_items")),
    )

    _set_settlement_warnings(statement)
    _fill_four_insurance_pay_items(statement)
    _write_hr_record("payroll_statements", statement, user)
    action = {"create": "payroll.created", "update_draft": "payroll.updated", "new_version": "payroll.version_created"}[mode]
    details: dict[str, Any] = {"changes": _payroll_changes(target or {}, statement) if target else {}}
    if mode == "new_version":
        details["previous_id"] = existing["id"]
        details["previous_version"] = int(existing.get("version") or 1)
    _audit_payroll(user, statement, action, details)
    for audit_action, key, value in (
        ("payroll.contract_defaults_applied", "fields", defaults_applied),
        ("payroll.contract_deviation", "deviation", deviation),
    ):
        if value:
            _append_employment_audit(
                tenant_id=str(statement.get("tenant_id") or ""),
                business_id=str(statement.get("business_id") or ""),
                actor=actor,
                action=audit_action,
                resource_type=PAYROLL_AUDIT_RESOURCE,
                resource_id=str(statement["id"]),
                details={
                    key: value,
                    "source_contract_id": plan["source_contract_id"],
                    "employee_request_id": str((employee or {}).get("id") or ""),
                    "payroll_month": str(statement.get("payroll_month") or ""),
                },
            )
    return statement, True


def confirm_payroll(statement_id: str, user: dict[str, Any]) -> dict[str, Any]:
    """draft → confirmed. 확정자·시각은 서버가 채운다. 이전 버전이 있으면 그 버전을 대체 표시한다."""
    _, row = _admin_payroll_row(statement_id, user, action_label="확정")
    return _payroll_locked(_payroll_lock_email(row), lambda: _confirm_payroll_unlocked(statement_id, user))


def _confirm_payroll_unlocked(statement_id: str, user: dict[str, Any]) -> dict[str, Any]:
    rows, row = _admin_payroll_row(statement_id, user, action_label="확정")
    state = _payroll_state(row)
    if state not in PAYROLL_EDITABLE_STATUSES:
        raise HTTPException(status_code=409, detail="작성중(draft) 명세만 확정할 수 있습니다")
    from app.services.yeoljeong_payroll_pdf import payroll_totals, wage_statement_required_errors

    draft_row = row
    row = _row_with_current_claims(row, rows)
    row = _row_with_current_held(row, rows)
    required_errors = wage_statement_required_errors(row)
    if required_errors:
        raise HTTPException(status_code=409, detail=required_errors[0])
    totals = payroll_totals(row)
    if totals["item_errors"]:
        raise HTTPException(status_code=409, detail=f"항목과 합계가 달라 확정할 수 없습니다: {totals['item_errors'][0]}")
    if row.get("payroll_validation_errors") or not totals["consistent"]:
        raise HTTPException(status_code=409, detail="금액이 올바르지 않거나 실수령액이 총지급액-공제 합계와 달라 확정할 수 없습니다")
    now = _now()
    previous_id = str(row.get("supersedes_id") or "")
    previous = _find(rows, previous_id) if previous_id else None
    confirmed = {**row, "status": "confirmed", "confirmed_by": _email(user), "confirmed_at": now, "updated_at": now}
    if previous:
        # 초안을 만든 뒤 이전 버전에서 지급액·차액 처리가 바뀌었을 수 있다. 확정 시점의 값을 이어받는다.
        for field in PAYROLL_CHAIN_FIELDS:
            confirmed.pop(field, None)
            if field in previous:
                confirmed[field] = copy.deepcopy(previous[field])
    _write_hr_record("payroll_statements", confirmed, user)
    _audit_payroll(user, confirmed, "payroll.confirmed", {"net_pay": confirmed.get("net_pay")})
    if row is not draft_row:
        _audit_payroll(user, confirmed, "payroll.settlement_recalculated", {"changes": _payroll_changes(draft_row, confirmed)})
    if previous and not previous.get("superseded_by"):
        marked = {**previous, "superseded_by": confirmed["id"], "superseded_at": now, "updated_at": now}
        _write_hr_record("payroll_statements", marked, user)
        _audit_payroll(user, marked, "payroll.superseded", {"superseded_by": confirmed["id"]})
    return confirmed


def unconfirm_payroll(statement_id: str, payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """지급 기록이 없는 최신 확정 명세를 초안으로 되돌린다."""
    _, row = _admin_payroll_row(statement_id, user, action_label="확정 취소")
    return _payroll_locked(_payroll_lock_email(row), lambda: _unconfirm_payroll_unlocked(statement_id, payload, user))


def _validate_payroll_unconfirmation(row: dict[str, Any]) -> None:
    state = _payroll_state(row)
    if state == "paid" or any(row.get(field) for field in PAYROLL_CHAIN_FIELDS):
        raise HTTPException(409, "지급 기록이 있어 확정 취소할 수 없습니다. 정정 명세로 처리하십시오")
    if row.get("superseded_by"):
        raise HTTPException(409, "이미 새 버전으로 대체된 명세는 확정 취소할 수 없습니다")
    if state != "confirmed":
        raise HTTPException(409, "확정된 명세만 확정 취소할 수 있습니다")


def _unconfirm_payroll_unlocked(statement_id: str, payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    _, row = _admin_payroll_row(statement_id, user, action_label="확정 취소")
    allowed = _admin_business_ids(user)
    if allowed is not None and row.get("business_id") not in allowed:
        raise HTTPException(403, "해당 사업장의 급여에 접근할 수 없습니다")
    reason = (payload or {}).get("reason")
    if not isinstance(reason, str) or len("".join(reason.split())) < 2:
        raise HTTPException(400, "확정 취소 사유를 공백 제외 2자 이상 입력하십시오")

    now = _now()
    changes = {"status": "draft", "updated_at": now, "unconfirmed_at": now,
               "unconfirmed_by": _email(user), "unconfirm_reason": reason.strip()}
    previous_id = str(row.get("supersedes_id") or "")
    if _db_available():
        row, restored = asyncio.run(_db_unconfirm_payroll(row, previous_id, changes))
    else:
        records = _read_file_rows("payroll_statements")
        scoped = [item for item in records if item.get("tenant_id") == row.get("tenant_id")
                  and item.get("business_id") == row.get("business_id") and not item.get("deleted_at")]
        target = _find(scoped, statement_id)
        if target is None:
            raise HTTPException(404, "급여내역서를 찾을 수 없습니다")
        row = dict(target)
        _validate_payroll_unconfirmation(row)
        previous_id = str(row.get("supersedes_id") or "")
        previous = _find(scoped, previous_id) if previous_id else None
        restored = None
        if previous and previous.get("superseded_by") == statement_id:
            restored = {**previous, "updated_at": now}
            restored.pop("superseded_by")
            restored.pop("superseded_at", None)
            previous.clear()
            previous.update(restored)
        target.clear()
        target.update(_unconfirmed_payroll_row(row, changes))
        _write_file_rows("payroll_statements", records)

    draft = _unconfirmed_payroll_row(row, changes)
    details = {"reason": changes["unconfirm_reason"], "net_pay": row.get("net_pay"),
               "previous_confirmed_at": row.get("confirmed_at")}
    delivered = any(isinstance(item, dict) and item.get("status") == "sent" for item in row.get("deliveries") or [])
    warning = {}
    if delivered:
        warning = {
            "delivered_warning": True,
            "warning": "이미 직원에게 발송된 명세입니다. 직원에게 확정 취소를 안내하고 재확정 후 명세를 다시 발송하십시오.",
        }
        details.update(warning)
    _audit_payroll(user, draft, "payroll.unconfirmed", details)
    if restored:
        _audit_payroll(user, restored, "payroll.supersede_reverted", {"previous_superseded_by": statement_id})
    return {**draft, **warning}


def _unconfirmed_payroll_row(row: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    draft = {**row, **changes}
    draft.pop("confirmed_by", None)
    draft.pop("confirmed_at", None)
    return draft


async def _db_unconfirm_payroll(
    row: dict[str, Any], previous_id: str, changes: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    import asyncpg

    statement_id, tenant_id, business_id = str(row["id"]), UUID(row["tenant_id"]), row["business_id"]
    now = _pg_ts(changes["updated_at"])
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        async with conn.transaction():
            records = await conn.fetch(
                """SELECT p.* FROM yeoljeong_payroll_statements p
                   WHERE p.tenant_id=$1 AND p.business_id=$2 AND p.id=ANY($3::text[]) AND p.deleted_at IS NULL
                     AND EXISTS (SELECT 1 FROM yeoljeong_business_tenant_mapping m
                                 WHERE m.tenant_id=p.tenant_id AND m.business_id=p.business_id)
                   ORDER BY p.id FOR UPDATE""",
                tenant_id, business_id, [statement_id, previous_id] if previous_id else [statement_id],
            )
            by_id = {record["id"]: record for record in records}
            current = by_id.get(statement_id)
            if current is None:
                raise HTTPException(404, "급여내역서를 찾을 수 없습니다")
            confirmed = _db_row_to_record("payroll_statements", current)
            _validate_payroll_unconfirmation(confirmed)
            if str(confirmed.get("supersedes_id") or "") != previous_id:
                raise HTTPException(409, "급여명세 버전이 변경되었습니다. 다시 조회하십시오")
            confirmed["confirmed_at"] = confirmed.get("confirmed_at") or _iso(current["confirmed_at"])
            await conn.execute(
                """UPDATE yeoljeong_payroll_statements
                   SET status='draft', confirmed_by='', confirmed_at=NULL, updated_at=$2,
                       statement_payload=(statement_payload - 'confirmed_by' - 'confirmed_at') || $3::jsonb
                   WHERE id=$1""",
                statement_id, now, json.dumps(changes, ensure_ascii=False),
            )
            restored = None
            if previous_id in by_id:
                previous = await conn.fetchrow(
                    """UPDATE yeoljeong_payroll_statements
                       SET updated_at=$3, statement_payload=(statement_payload - 'superseded_by' - 'superseded_at')
                           || jsonb_build_object('updated_at', $4::text)
                       WHERE id=$1 AND statement_payload->>'superseded_by'=$2
                       RETURNING *""",
                    previous_id, statement_id, now, changes["updated_at"],
                )
                if previous is not None:
                    restored = _db_row_to_record("payroll_statements", previous)
            return confirmed, restored
    finally:
        await conn.close()


PAYOUT_SOURCES = ("bank", "sheet", "manual")
PAYOUT_UNDER_METHODS = ("extra_pay", "next_month_pay")  # 차액 < 0: 덜 지급
PAYOUT_OVER_METHODS = ("next_month_recover", "direct_refund")  # 차액 > 0: 더 지급
PAYOUT_NEXT_MONTH_METHODS = ("next_month_pay", "next_month_recover")
PAYOUT_DIRECT_METHODS = ("extra_pay", "direct_refund")
# 구 키 settlement_of_statement_id 는 저장본을 읽을 때만 root 로 바꿔 쓴다. 새로 쓰지 않는다.
SETTLEMENT_ITEM_KEYS = ("settlement_of_root_id", "settlement_of_statement_id")
SETTLEMENT_OPT_OUT_LIMIT = 50
SETTLEMENT_TOPUP_LABEL = "전월 차액 추가 정산"  # 정정 초안에서 사실 줄과 따로 붙는 잔액 청구 줄
# 체인(root_id)에 속한 지급 기록. 정정 버전으로 그대로 옮겨 간다.
PAYROLL_CHAIN_FIELDS = ("payout", "payout_diff_resolution", "payout_diff_completions")


def _payout_amount(value: Any) -> int:
    if isinstance(value, bool) or isinstance(value, float):
        raise HTTPException(status_code=400, detail="지급액은 원 단위 정수로 입력하십시오")
    if isinstance(value, int):
        amount = value
    elif isinstance(value, str) and re.fullmatch(r"\d+", value.strip()):
        amount = int(value.strip())
    else:
        raise HTTPException(status_code=400, detail="지급액은 원 단위 정수로 입력하십시오")
    if amount < 0 or amount > PAYROLL_AMOUNT_LIMIT:
        raise HTTPException(status_code=400, detail="지급액은 0원 이상 허용 범위 안의 정수여야 합니다")
    return amount


def _payout_date(value: Any, default: str = "") -> str:
    text = str(value or "").strip()
    if not text:
        return default
    try:
        date.fromisoformat(text)
    except ValueError:
        raise HTTPException(status_code=400, detail="날짜는 YYYY-MM-DD 형식이어야 합니다") from None
    return text


def payroll_payout_compare(row: dict[str, Any]) -> dict[str, Any] | None:
    """기준명세 실수령 대비 실제 지급액. 비교값 우선순위: payout.amount → bank_paid_amount → raw_net. 없으면 None.

    diff_amount = 실제 지급액 − 기준명세 실수령(net_pay). 음수는 덜 지급, 양수는 더 지급이다."""
    payout = row.get("payout")
    candidates = (
        ("payout", payout.get("amount") if isinstance(payout, dict) else None),
        ("bank", row.get("bank_paid_amount")),
        ("sheet", row.get("raw_net")),
    )
    for basis, value in candidates:
        if value is None or isinstance(value, bool) or (isinstance(value, str) and not value.strip()):
            continue
        try:
            amount = int(Decimal(str(value).replace(",", "")))
        except (InvalidOperation, ValueError):
            continue
        net = int(row.get("net_pay") or 0)
        return {"basis": basis, "compared_amount": amount, "base_net": net, "diff_amount": amount - net}
    return None


def _assert_resolution_compatible(row: dict[str, Any]) -> None:
    """차액 처리가 있는 명세의 실제 지급액이 바뀌면 처리 기록과 어긋난다 — 처리를 먼저 취소하게 한다.

    비교 지급액만 본다. 기준명세 정정으로 net_pay 가 바뀐 것은 어긋남이 아니라 pending 재계산으로 해소된다."""
    resolution = row.get("payout_diff_resolution")
    if not isinstance(resolution, dict):
        return
    compare = payroll_payout_compare(row)
    if not compare or compare["compared_amount"] != int(resolution.get("compared_amount") or 0):
        raise HTTPException(status_code=409, detail="이미 차액 처리가 기록돼 있어 지급액을 바꿀 수 없습니다. 차액 처리를 먼저 취소하십시오")


def _is_settlement_item(item: Any) -> bool:
    return isinstance(item, dict) and (
        str(item.get("code") or "") in SETTLEMENT_ITEM_CODES or any(str(item.get(key) or "").strip() for key in SETTLEMENT_ITEM_KEYS)
    )


def _item_amount(item: dict[str, Any]) -> int:
    try:
        return int(item.get("amount") or 0)
    except (TypeError, ValueError):
        return 0


def _settlement_pay_total(payload: dict[str, Any]) -> int:
    """전월 정산 지급 항목의 합계. 과세 기준에서 제외되는 금액이다."""
    items = payload.get("pay_items")
    if not isinstance(items, list):
        return 0
    return sum(_item_amount(item) for item in items if _is_settlement_item(item))


def _strip_settlement_items(items: Any) -> list[dict[str, Any]]:
    return [dict(item) for item in (items or []) if isinstance(item, dict) and not _is_settlement_item(item)]


def _month_shift(month: str, delta: int) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    index = year * 12 + (mon - 1) + delta
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def _payroll_root(row: dict[str, Any]) -> str:
    return str(row.get("root_id") or row.get("id") or "")


def _payroll_chains(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    chains: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if not row.get("deleted_at"):
            chains.setdefault(_payroll_root(row), []).append(row)
    return chains


def _chain_latest(chain: list[dict[str, Any]], states: frozenset[str]) -> dict[str, Any] | None:
    found = [row for row in chain if _payroll_state(row) in states]
    return max(found, key=lambda row: (int(row.get("version") or 1), str(row.get("updated_at") or "")), default=None)


def _chain_fact_row(rows: list[dict[str, Any]], root: str) -> dict[str, Any] | None:
    """체인의 사실 기준 버전(I1·I2): 최신 confirmed/paid 버전 하나."""
    return _chain_latest([row for row in rows if _payroll_root(row) == root and not row.get("deleted_at")], PAYROLL_LOCKED_STATUSES)


def _item_settlement_root(item: Any, by_id: dict[str, dict[str, Any]]) -> str:
    if not isinstance(item, dict):
        return ""
    root = str(item.get("settlement_of_root_id") or "").strip()
    if root:
        return root
    legacy = str(item.get("settlement_of_statement_id") or "").strip()
    return _payroll_root(by_id[legacy]) if legacy in by_id else legacy


def _settlement_refs(statement: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> dict[str, int]:
    """명세가 정산한 금액을 정산 대상 체인별로 모은다. 부호는 차액과 같다(지급 항목 −, 회수 항목 +)."""
    refs: dict[str, int] = {}
    for field, sign in (("pay_items", -1), ("deduction_items", 1)):
        for item in statement.get(field) or []:
            root = _item_settlement_root(item, by_id)
            if root:
                refs[root] = refs.get(root, 0) + sign * _item_amount(item)
    return refs


def _settlement_lines(statement: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """명세의 정산 줄 사본. 금액·부호·참조는 그대로 두고, 구 키만 현재 형식(root 참조·정산 code)으로 읽는다."""
    lines: list[dict[str, Any]] = []
    for field, code in (("pay_items", SETTLEMENT_PAY_CODE), ("deduction_items", SETTLEMENT_RECOVER_CODE)):
        for item in statement.get(field) or []:
            root = _item_settlement_root(item, by_id)
            if root:
                kept = {key: copy.deepcopy(value) for key, value in item.items() if key not in SETTLEMENT_ITEM_KEYS}
                lines.append({**kept, "code": code, "source": SETTLEMENT_SOURCE, "settlement_of_root_id": root})
    return lines


def _settlement_book(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """대상 체인 R → R 을 정산하는 항목. kind=fact 는 체인의 최신 confirmed/paid 버전(I1·I2), kind=claim 은 초안(I4)이다.

    정정 초안에는 사실 줄 사본이 들어 있으므로 청구액은 초안 합계에서 사실 합계를 뺀 값이다. 그래서 사실이 두 번 세지지 않는다."""
    by_id = {str(row.get("id") or ""): row for row in rows}
    book: dict[str, list[dict[str, Any]]] = {}

    def add(kind: str, chain_root: str, row: dict[str, Any], root: str, amount: int) -> None:
        book.setdefault(root, []).append({
            "kind": kind, "chain": chain_root, "statement_id": str(row.get("id") or ""),
            "payroll_month": str(row.get("payroll_month") or ""), "amount": amount,
        })

    for chain_root, chain in _payroll_chains(rows).items():
        fact_row = _chain_latest(chain, PAYROLL_LOCKED_STATUSES)
        facts = _settlement_refs(fact_row, by_id) if fact_row else {}
        for root, amount in facts.items():
            add("fact", chain_root, fact_row, root, amount)
        draft = _chain_latest(chain, PAYROLL_EDITABLE_STATUSES)
        if draft and (not fact_row or int(draft.get("version") or 1) > int(fact_row.get("version") or 1)):
            for root, amount in _settlement_refs(draft, by_id).items():
                if amount != facts.get(root, 0):
                    add("claim", chain_root, draft, root, amount - facts.get(root, 0))
    return book


def _resolution_invalid(resolution: Any, pending: int) -> bool:
    """남은 금액이 기존 처리로는 풀리지 않으면 무효다. 완료된 직접 처리이거나 방향이 반대인 경우."""
    if not isinstance(resolution, dict) or not pending:
        return False
    if resolution.get("completed_at"):
        return True
    return resolution.get("method") not in (PAYOUT_UNDER_METHODS if pending < 0 else PAYOUT_OVER_METHODS)


def _settlement_state(chain: list[dict[str, Any]], book: dict[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
    """체인 R 의 정산 상태를 계산한다. 저장하지 않는다.

    settled = 모든 체인의 사실 합계(I2). pending = (최신 확정 버전의 비교 지급액 − 그 버전 net_pay) − settled − 직접 처리 완료 합계(I3).
    부호는 차액과 같다 — 양수는 더 지급(받을 돈), 음수는 덜 지급(줄 돈). 초안의 청구는 claimed 로 따로 보이고 pending 을 줄이지 않는다."""
    basis = _chain_latest(chain, PAYROLL_LOCKED_STATUSES)
    compare = payroll_payout_compare(basis) if basis else None
    if not compare:
        return None
    entries = book.get(_payroll_root(basis), [])
    facts = [entry for entry in entries if entry["kind"] == "fact"]
    claims = [entry for entry in entries if entry["kind"] == "claim"]
    settled = sum(entry["amount"] for entry in facts)
    completed = sum(int(entry.get("amount") or 0) for entry in basis.get("payout_diff_completions") or [])
    pending = compare["diff_amount"] - settled - completed

    def where(items: list[dict[str, Any]]) -> list[dict[str, str]]:
        return [{"statement_id": entry["statement_id"], "payroll_month": entry["payroll_month"]} for entry in items]

    return {
        "pending_amount": pending, "settled_amount": settled, "settled_in": where(facts),
        "claimed_amount": sum(entry["amount"] for entry in claims), "claimed_in": where(claims),
        "resolution_invalid": _resolution_invalid(basis.get("payout_diff_resolution"), pending),
    }


def _settlement_states(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    book = _settlement_book(rows)
    states: dict[str, dict[str, Any]] = {}
    for chain in _payroll_chains(rows).values():
        state = _settlement_state(chain, book)
        if state:
            states.update({str(row.get("id") or ""): state for row in chain})
    return states


def payroll_settlement_states(user: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """명세 id → 계산한 정산 상태. 목록 화면이 DB 행에 얹어 쓴다."""
    rows = _read_hr("payroll_statements", user)
    states, held = _settlement_states(rows), _held_states(rows)
    return {row_id: {**states.get(row_id, {}), **held.get(row_id, {})} for row_id in {*states, *held}}


def _row_settlement_state(rows: list[dict[str, Any]], row: dict[str, Any]) -> dict[str, Any] | None:
    root = _payroll_root(row)
    return _settlement_state([item for item in rows if _payroll_root(item) == root], _settlement_book(rows))


def _statement_with_settlement(row: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    return {**row, **(_row_settlement_state(_read_hr("payroll_statements", user), row) or {})}


def _settlement_item(origin: dict[str, Any], method: str, pending: int) -> dict[str, Any] | None:
    """pending 을 없애는 정산 항목 하나. 방향이 처리 방법과 다르면(무효 처리) 만들지 않는다."""
    if (method == "next_month_pay" and pending >= 0) or (method == "next_month_recover" and pending <= 0):
        return None
    month = str(origin.get("payroll_month") or "")
    pay = method == "next_month_pay"
    code = SETTLEMENT_PAY_CODE if pay else SETTLEMENT_RECOVER_CODE
    label = PAY_ITEM_CODES[code] if pay else DEDUCTION_ITEM_CODES[code]
    note = f"{month} 기준명세 실수령보다 {'덜' if pay else '더'} 지급한 금액(과세 기준 제외)"
    return {"code": code, "label": label, "amount": abs(pending), "calc_note": note,
            "source": SETTLEMENT_SOURCE, "settlement_of_root_id": _payroll_root(origin)}


def _settlement_plan(
    rows: list[dict[str, Any]], *, email: str, business_id: str, month: str, chain_root: str = "", only_roots: set[str] | None = None,
) -> list[dict[str, Any]]:
    """이 급여월 명세(체인 chain_root)에 넣을 청구 항목. pending 이 0 이거나 처리 방법과 방향이 다른 차액은 만들지 않는다(I5).

    다른 초안 체인이 이미 청구 중인 R 은 건너뛴다(I4). 다른 체인의 사실은 막지 않는다 — 잔액을 새 체인이 정산하는 것은 정상이다.
    '이번 달 제외'로 넘긴 차액도 다음에 저장되는 명세에 실려야 하므로 바로 다음 달로 한정하지 않는다."""
    email = str(email or "").strip().lower()
    if not email or not re.fullmatch(r"\d{4}-\d{2}", str(month or "")):
        return []
    book = _settlement_book(rows)
    plan: list[tuple[str, str, dict[str, Any]]] = []
    for root, chain in _payroll_chains(rows).items():
        if root == chain_root or (only_roots is not None and root not in only_roots):
            continue
        origin = _chain_latest(chain, PAYROLL_LOCKED_STATUSES)
        resolution = (origin or {}).get("payout_diff_resolution")
        if (
            not isinstance(resolution, dict) or resolution.get("method") not in PAYOUT_NEXT_MONTH_METHODS
            or not str(origin.get("payroll_month") or "") or str(origin.get("payroll_month"))[:7] >= month
            or str(origin.get("employee_email") or "").strip().lower() != email
            or not _row_in_business(origin, business_id)
            or any(entry["kind"] == "claim" and entry["chain"] != chain_root for entry in book.get(root, []))
        ):
            continue
        state = _settlement_state(chain, book)
        item = _settlement_item(origin, str(resolution["method"]), state["pending_amount"]) if state else None
        if item:
            plan.append((str(origin.get("payroll_month") or ""), root, item))
    return [item for _, _, item in sorted(plan, key=lambda entry: entry[:2])]


def _settlement_draft_parts(
    rows: list[dict[str, Any]], *, email: str, business_id: str, month: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    plan = _settlement_plan(rows, email=email, business_id=business_id, month=month)
    return [item for item in plan if item["code"] == SETTLEMENT_PAY_CODE], [item for item in plan if item["code"] == SETTLEMENT_RECOVER_CODE]


def _held_release_lines_total(payload: dict[str, Any]) -> int:
    """보류금 지급 항목의 합계. 이미 지급 대상으로 정해진 금액이라 과세 기준에서 제외된다."""
    from app.services.yeoljeong_payroll_pdf import held_release_total

    return held_release_total(payload)


def _is_held_line(item: Any) -> bool:
    from app.services.yeoljeong_payroll_pdf import HELD_RELEASE_CODE, HELD_RELEASE_SOURCE

    return isinstance(item, dict) and (
        str(item.get("code") or "").strip() == HELD_RELEASE_CODE or str(item.get("source") or "").strip().lower() == HELD_RELEASE_SOURCE
    )


def _strip_client_held_lines(payload: dict[str, Any]) -> dict[str, Any]:
    """보류금 지급 항목은 서버만 만든다. 클라이언트가 보낸 것은 버리고, 합계에 이미 포함돼 있으면 총지급액에서도 뺀다."""
    items = payload.get("pay_items")
    if not isinstance(items, list):
        return payload
    kept = [item for item in items if not _is_held_line(item)]
    dropped = sum(_item_amount(item) for item in items if _is_held_line(item))
    if len(kept) == len(items):
        return payload
    result = {**payload, "pay_items": kept}
    if not _payroll_value_missing(payload.get("gross_pay")):
        gross = _payroll_integer_for_api(payload.get("gross_pay"), field="gross_pay")
        if gross - dropped == sum(_item_amount(item) for item in kept if isinstance(item, dict)):
            result["gross_pay"] = gross - dropped
    return result


def _held_owner_key(row: dict[str, Any]) -> str:
    email = str(row.get("employee_email") or "").strip().lower()
    return email or f"name:{_name_key(row.get('employee_name'))}"


def _held_contribution(row: dict[str, Any]) -> int:
    """체인의 최신 확정 버전이 보류 잔액에 더하는 금액 = 새 보류 - 보류금 지급 - 법정 공제 충당."""
    from app.services.yeoljeong_payroll_pdf import held_amount_of, held_release_total

    return held_amount_of(row) - held_release_total(row) - max(_int_or_zero(row.get("held_applied")), 0)


def _held_activity(row: dict[str, Any] | None) -> bool:
    if not row:
        return False
    from app.services.yeoljeong_payroll_pdf import report_status_of

    return bool(
        report_status_of(row) == "unreported" or row.get("held_items") or _int_or_zero(row.get("held_release_amount"))
        or _held_release_lines_total(row) or _int_or_zero(row.get("held_applied")) or row.get("held_origin_unreported")
    )


def _held_ledger(rows: list[dict[str, Any]], candidate: dict[str, Any] | None, *, owner: dict[str, Any]) -> list[tuple[str, int]]:
    """직원 한 명의 보류 원장 [(정산월, 금액)]. 체인마다 최신 확정/지급 버전 하나만 세고, candidate 가 있으면 그 체인은 candidate 로 바꿔 센다."""
    key, business = _held_owner_key(owner), _record_business_id(owner)
    skip = _payroll_root(candidate) if candidate else ""
    entries: list[tuple[str, int]] = []
    for root, chain in _payroll_chains(rows).items():
        if root == skip:
            continue
        fact = _chain_latest(chain, PAYROLL_LOCKED_STATUSES)
        if fact and _held_owner_key(fact) == key and _record_business_id(fact) == business:
            amount = _held_contribution(fact)
            if amount:
                entries.append((str(fact.get("payroll_month") or ""), amount))
    if candidate is not None:
        entries.append((str(candidate.get("payroll_month") or ""), _held_contribution(candidate)))
    return entries


def _assert_held_ledger(rows: list[dict[str, Any]], statement: dict[str, Any], *, enforce: bool = True) -> int:
    """이 명세를 반영한 정산월 기준 보류 잔액을 돌려준다. 정산월 기준·전체 잔액 어느 쪽이든 음수면 409 (잔액은 음수가 될 수 없다)."""
    entries = _held_ledger(rows, statement, owner=statement)
    month = str(statement.get("payroll_month") or "")
    as_of = sum(amount for entry_month, amount in entries if entry_month <= month)
    total = sum(amount for _, amount in entries)
    if enforce and as_of < 0:
        raise HTTPException(
            status_code=409, detail=f"보류금 지급·충당액이 보류 잔액을 넘습니다. 이 명세를 반영하면 잔액이 {as_of:,}원이 됩니다",
        )
    if enforce and total < 0:
        raise HTTPException(
            status_code=409, detail=f"이후 달 명세의 보류금 지급과 합치면 보류 잔액을 넘습니다. 반영하면 전체 잔액이 {total:,}원이 됩니다",
        )
    return as_of


def _held_states(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """명세 id → 직원별 보류 누계 잔액(확정/지급 기준). 보류 이력이 있는 직원의 모든 명세에 같은 값을 얹는다."""
    owners: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        if row.get("deleted_at"):
            continue
        owner = (_record_business_id(row), _held_owner_key(row))
        owners.setdefault(owner, {"balance": 0, "active": False, "ids": []})["ids"].append(str(row.get("id") or ""))
    for chain in _payroll_chains(rows).values():
        fact = _chain_latest(chain, PAYROLL_LOCKED_STATUSES)
        if not fact:
            continue
        owner = owners.get((_record_business_id(fact), _held_owner_key(fact)))
        if owner is not None:
            owner["balance"] += _held_contribution(fact)
            owner["active"] = owner["active"] or _held_activity(fact)
    states: dict[str, dict[str, Any]] = {}
    for (_, key), owner in owners.items():
        if owner["active"]:
            states.update({row_id: {"held_balance_total": owner["balance"], "held_employee_key": key} for row_id in owner["ids"]})
    return states


def _apply_held_amounts(
    statement: dict[str, Any], rows: list[dict[str, Any]], *, target: dict[str, Any] | None, fact_row: dict[str, Any] | None,
    enforce: bool = True, items_sent: bool = True,
) -> None:
    """신고 상태·보류 금액·보류금 지급을 명세에 반영하고 실수령액을 다시 맞춘다(제자리 수정, 반복 호출해도 같은 결과).

    net_pay = 총지급액 - 법정 공제 - 보류 금액 + 보류금 충당. 보류 금액은 공제 항목·세금 항목에 들어가지 않는다.
    신고 미처리였던 체인이 신고 처리로 정정되면 보류 금액이 법정 공제(소득세·4대보험)를 먼저 충당하고, 남는 금액은 지급 항목이 된다.
    이 함수가 만드는 보류금 지급 항목(source=held_release)은 과세 기준에서 제외된다."""
    from app.services.yeoljeong_payroll_pdf import (
        HELD_RELEASE_CODE,
        HELD_RELEASE_SOURCE,
        PayrollItemError,
        held_errors,
        held_release_total,
        normalize_held_items,
        normalize_payroll_items,
        report_status_of,
    )

    for field in HELD_INPUT_FIELDS:
        if field not in statement and target and field in target:
            statement[field] = copy.deepcopy(target[field])
    if not (_held_activity(statement) or _held_activity(fact_row) or (fact_row and _held_contribution(fact_row))):
        return
    statement.pop("held_applied", None)
    statement.pop("held_amount", None)
    errors = held_errors(statement)
    if errors:
        raise HTTPException(status_code=400, detail=errors[0])
    try:
        items = normalize_held_items(statement.get("held_items"))
        manual = _payroll_integer_for_api(statement.get("held_release_amount"), field="held_release_amount")
    except PayrollItemError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if manual < 0:
        raise HTTPException(status_code=400, detail="held_release_amount 는 0 이상이어야 합니다")
    status = report_status_of(statement)
    statement["report_status"] = status
    reason = str(statement.get("unreported_reason") or "").strip()
    if status == "unreported":
        statement["unreported_reason"] = reason
    else:
        statement.pop("unreported_reason", None)
    for field, value in (("held_items", items), ("held_release_amount", manual)):
        if value:
            statement[field] = value
        else:
            statement.pop(field, None)

    gross = _int_or_zero(statement.get("gross_pay")) - held_release_total(statement)
    pay = [item for item in (statement.get("pay_items") or []) if not _is_held_line(item)]
    if pay:
        statement["pay_items"] = pay
    else:
        statement.pop("pay_items", None)
    statement["gross_pay"] = gross

    held = sum(item["amount"] for item in items or [])
    statutory = _int_or_zero(statement.get("tax_withholding")) + _int_or_zero(statement.get("insurance_deduction"))
    origin = bool(fact_row and (report_status_of(fact_row) == "unreported" or fact_row.get("held_origin_unreported")))
    applied = conversion = 0
    if status == "reported" and origin and held:
        applied = min(held, statutory)
        conversion = held - applied
    if status == "unreported" or origin:
        statement["held_origin_unreported"] = True
    else:
        statement.pop("held_origin_unreported", None)

    lines: list[dict[str, Any]] = []
    if conversion:
        lines.append({
            "code": HELD_RELEASE_CODE, "label": "보류금 지급(신고 전환 잔액)", "amount": conversion, "source": HELD_RELEASE_SOURCE,
            "calc_note": "신고 처리로 정정: 보류 금액에서 법정 공제를 충당하고 남은 금액",
        })
    if manual:
        lines.append({
            "code": HELD_RELEASE_CODE, "label": "보류금 지급", "amount": manual, "source": HELD_RELEASE_SOURCE,
            "calc_note": "이전 달 보류 금액 지급",
        })
    if lines:
        if not items_sent and fact_row and held_release_total(fact_row):
            raise HTTPException(status_code=400, detail="보류금 지급 항목이 있는 명세는 지급 항목을 함께 보내야 합니다")
        base = statement.get("pay_items") or _simple_pay_items(statement)
        try:
            statement["pay_items"] = normalize_payroll_items({"pay_items": [*base, *lines]})["pay_items"]
        except PayrollItemError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        statement["gross_pay"] = gross + conversion + manual

    for field, value in (("held_amount", held), ("held_applied", applied)):
        if value:
            statement[field] = value
        else:
            statement.pop(field, None)
    net = (
        statement["gross_pay"] - _int_or_zero(statement.get("tax_withholding")) - _int_or_zero(statement.get("insurance_deduction"))
        - _int_or_zero(statement.get("other_deduction")) - held + applied
    )
    if net < 0:
        raise HTTPException(status_code=400, detail="보류 금액을 빼면 실수령액이 0원보다 작아집니다. 보류 금액을 확인하십시오")
    statement["net_pay"] = net
    balance = _assert_held_ledger(rows, statement, enforce=enforce)
    if _held_activity(statement) or balance:
        statement["held_balance"] = balance
    else:
        statement.pop("held_balance", None)


def _row_with_current_held(row: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """확정 직전, 잠금 안에서 보류 잔액·충당을 다시 계산한 명세. 달라진 것이 없으면 받은 row 를 그대로 돌려준다."""
    fact_row = _chain_fact_row(rows, _payroll_root(row))
    if not (_held_activity(row) or _held_activity(fact_row) or (fact_row and _held_contribution(fact_row))):
        return row
    fresh = copy.deepcopy(row)
    _apply_held_amounts(fresh, rows, target=row, fact_row=fact_row)
    derived = ("held_balance", "held_amount", "held_applied", "held_origin_unreported")
    return fresh if _payroll_changes(row, fresh) or any(fresh.get(key) != row.get(key) for key in derived) else row


def _strip_client_settlement_items(
    payload: dict[str, Any], rows: list[dict[str, Any]], *, facts: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    """정산 항목은 서버만 만든다. 클라이언트가 보낸 것은 버리고 합계에서도 뺀다. (정리한 payload, 대상 체인별 요청 줄 수).

    버리는 대상은 두 정산 code 와, 정산 항목 모양인 code=other + 정산 키다 — 남겨 두면 서버가 다시 만든 항목과 이중 지급된다.
    그 밖의 code(법정 공제 등)는 항목을 살리고 정산 키만 지운다.
    facts 는 이 체인의 사실 줄이다. 클라이언트가 사실 줄을 고치거나 지우면서 합계는 그대로 둔 경우에도 그 변경을 무시해야 하므로,
    합계에서 사실 금액을 뺀 값이 남은 항목 합계와 맞으면 보낸 금액 대신 사실 금액을 뺀다."""
    by_id = {str(row.get("id") or ""): row for row in rows}
    result = dict(payload)
    requested: dict[str, int] = {}
    for field, total_field, code, total_codes in (
        ("pay_items", "gross_pay", SETTLEMENT_PAY_CODE, None), ("deduction_items", "other_deduction", SETTLEMENT_RECOVER_CODE, ("other",)),
    ):
        items = payload.get(field)
        if not isinstance(items, list):
            continue
        kept: list[Any] = []
        dropped = 0
        for item in items:
            if not isinstance(item, dict):
                kept.append(item)
                continue
            item_code = str(item.get("code") or "").strip()
            forged_source = str(item.get("source") or "").strip().lower() == SETTLEMENT_SOURCE
            tagged = forged_source or any(str(item.get(key) or "").strip() for key in SETTLEMENT_ITEM_KEYS)
            if item_code in SETTLEMENT_ITEM_CODES or (item_code == "other" and tagged):
                root = _item_settlement_root(item, by_id)
                if root:
                    requested[root] = requested.get(root, 0) + 1
                dropped += _item_amount(item)
                continue
            clean = {key: value for key, value in item.items() if key not in SETTLEMENT_ITEM_KEYS}
            if forged_source:
                clean.pop("source", None)
            kept.append(clean)
        result[field] = kept
        carried = sum(_item_amount(line) for line in facts or [] if line["code"] == code)
        if (dropped or carried) and not _payroll_value_missing(payload.get(total_field)):
            total = _payroll_integer_for_api(payload.get(total_field), field=total_field)
            kept_total = sum(
                _item_amount(item) for item in kept if isinstance(item, dict) and (total_codes is None or item.get("code") in total_codes)
            )
            result[total_field] = max(total - (carried if carried and total - carried == kept_total else dropped), 0)
    return result, requested


def _settlement_opt_out(payload: dict[str, Any], target: dict[str, Any] | None) -> set[str]:
    """'이번 달 제외' 대상 체인. 요청에 없으면(근태 초안 재생성 등) 기존 선택을 이어 간다."""
    value = payload["settlement_opt_out"] if "settlement_opt_out" in payload else (target or {}).get("settlement_opt_out")
    if value in (None, ""):
        return set()
    if not isinstance(value, list) or len(value) > SETTLEMENT_OPT_OUT_LIMIT:
        raise HTTPException(status_code=400, detail="settlement_opt_out 은 명세 root_id 목록이어야 합니다")
    return {str(root).strip() for root in value if str(root).strip()}


def _fill_four_insurance_pay_items(statement: dict[str, Any]) -> None:
    """4대보험 근로자 명세에 지급 항목이 비어 있으면 간편입력 규칙으로 채운다(금액 불변). 프리랜서·과거 일괄 등록 제외."""
    from app.services.yeoljeong_payroll_pdf import is_freelancer, is_legacy_import_statement

    if str(statement.get("employment_tax_type") or "").strip() != "four_insurance":
        return
    if is_freelancer(statement) or is_legacy_import_statement(statement) or statement.get("pay_items"):
        return
    if int(statement.get("gross_pay") or 0) <= 0:
        return
    statement["pay_items"] = _simple_pay_items(statement)


def _simple_pay_items(statement: dict[str, Any]) -> list[dict[str, Any]]:
    """간편 입력(항목 없이 합계만)한 총지급액을 항목으로 옮긴다. 정산 항목만 있으면 항목 합계가 총지급액과 어긋난다."""
    meal = int(statement.get("non_tax_meal_allowance") or 0)
    base = statement["gross_pay"] - meal
    return [
        *([{"code": "base", "label": "기본급", "amount": base, "calc_note": ""}] if base > 0 else []),
        *([{"code": "meal", "label": "식대", "amount": meal, "calc_note": ""}] if meal > 0 else []),
    ]


def _settlement_target(
    statement: dict[str, Any], rows: list[dict[str, Any]], opt_out: set[str], *, claims: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[str], set[str]]:
    """이 명세에 있어야 할 정산 줄. (사실 줄, 청구 줄, 제외 대상, 제외 전 청구 대상).

    사실 줄은 체인의 최신 confirmed/paid 버전에서 그대로 복사한다(I1). 정정 초안의 청구는 그 버전이 이미 들고 있던 차액의 잔액뿐이다(I6) —
    지급이 끝난 명세를 고친다고 새 차액이 끼어들면 안 된다. 사실 줄은 '이번 달 제외'로 뺄 수 없고, 잔액 청구 줄만 뺄 수 있다."""
    by_id = {str(row.get("id") or ""): row for row in rows}
    chain_root = _payroll_root(statement)
    fact_row = _chain_fact_row(rows, chain_root)
    facts = _settlement_lines(fact_row, by_id) if fact_row else []
    fact_roots = {line["settlement_of_root_id"] for line in facts}
    plan = _settlement_plan(
        rows, email=str(statement.get("employee_email") or ""), business_id=_record_business_id(statement),
        month=str(statement.get("payroll_month") or ""), chain_root=chain_root, only_roots=fact_roots if fact_row else None,
    ) if claims else []
    planned = {item["settlement_of_root_id"] for item in plan}
    excluded = (opt_out & {_payroll_root(row) for row in rows}) - (fact_roots - planned)
    kept = [
        {**item, "label": SETTLEMENT_TOPUP_LABEL} if item["settlement_of_root_id"] in fact_roots else item
        for item in plan if item["settlement_of_root_id"] not in excluded
    ]
    return facts, kept, excluded, planned


def _attach_settlement_items(
    statement: dict[str, Any], rows: list[dict[str, Any]], *, requested: dict[str, int], opt_out: set[str], claims: bool = True,
) -> bool:
    """사실 줄과 서버가 계산한 청구 줄을 명세에 붙이고 합계를 맞춘다(제자리 수정). 붙인 줄이 있으면 True.

    statement 에는 정산 줄이 없어야 한다. 직원 잠금 안에서 호출되므로 판정과 저장 사이에 다른 쓰기가 끼어들지 못한다(I7).
    클라이언트가 만들 수 없는 정산 줄을 강제로 보내면 409 다(I4). 자기 사실 줄을 되보낸 것과, 재계산으로 사라지는 자기 청구는 충돌이 아니다."""
    facts, plan, excluded, planned = _settlement_target(statement, rows, opt_out, claims=claims)
    chain_root = _payroll_root(statement)
    fact_counts: dict[str, int] = {}
    for line in facts:
        fact_counts[line["settlement_of_root_id"]] = fact_counts.get(line["settlement_of_root_id"], 0) + 1
    book = _settlement_book(rows)
    for root, count in requested.items():
        entries = book.get(root, [])
        if root in planned or root in excluded or count <= fact_counts.get(root, 0):
            continue
        if any(entry["chain"] == chain_root and entry["kind"] == "claim" for entry in entries):
            continue
        if any(entry["chain"] != chain_root for entry in entries):
            raise HTTPException(status_code=409, detail="이미 다른 급여명세에 반영된 전월 차액입니다")
    if excluded:
        statement["settlement_opt_out"] = sorted(excluded)
    else:
        statement.pop("settlement_opt_out", None)
    lines = [*facts, *plan]
    pay = [item for item in lines if item["code"] == SETTLEMENT_PAY_CODE]
    recover = [item for item in lines if item["code"] == SETTLEMENT_RECOVER_CODE]
    if pay:
        statement["pay_items"] = [*(statement.get("pay_items") or _simple_pay_items(statement)), *pay]
        statement["gross_pay"] += sum(item["amount"] for item in pay)
    if recover:
        simple = [{"code": "other", "label": "기타 공제", "amount": statement["other_deduction"]}] if statement["other_deduction"] else []
        statement["deduction_items"] = [*(statement.get("deduction_items") or simple), *recover]
        statement["other_deduction"] += sum(item["amount"] for item in recover)
    statement["net_pay"] = (
        statement["gross_pay"] - statement["tax_withholding"] - statement["insurance_deduction"] - statement["other_deduction"]
    )
    return bool(lines)


def _assert_settlement_fits(statement: dict[str, Any]) -> None:
    """정산 줄을 얹은 뒤의 합계로 다시 본다. 회수액이 지급액을 넘거나 간편 입력(항목 없음)과 섞이면 저장·확정하지 않는다."""
    from app.services.yeoljeong_payroll_pdf import payroll_items_errors

    _validated_payroll_amounts(statement)
    errors = payroll_items_errors(statement)
    if errors:
        raise HTTPException(
            status_code=400,
            detail=f"전월 차액을 함께 저장할 수 없습니다. 공제 항목을 입력하거나 이번 달 제외를 선택하십시오: {errors[0]}",
        )


def _row_with_current_claims(row: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """확정 직전, 잠금 안에서 청구를 다시 계산한 명세(I7). 정산 줄이 그대로면 받은 row 를 그대로 돌려준다 — 정산과 무관한 초안은 손대지 않는다."""
    by_id = {str(item.get("id") or ""): item for item in rows}
    opt_out = _settlement_opt_out(row, None)
    facts, plan, _, _ = _settlement_target(row, rows, opt_out)

    def keys(lines: list[dict[str, Any]]) -> list[tuple[str, str, int]]:
        return sorted((line["code"], line["settlement_of_root_id"], _item_amount(line)) for line in lines)

    if keys([*facts, *plan]) == keys(_settlement_lines(row, by_id)):
        return row
    statement, _ = _strip_client_settlement_items(_strip_client_held_lines(row), rows)
    statement.update({
        field: _payroll_integer_for_api(statement.get(field), field=field)
        for field in ("gross_pay", "tax_withholding", "insurance_deduction", "other_deduction")
    })
    _attach_settlement_items(statement, rows, requested={}, opt_out=opt_out)
    _assert_settlement_fits(statement)
    _set_settlement_warnings(statement)
    return statement


def _settlement_warnings(statement: dict[str, Any]) -> list[str]:
    recover = sum(
        int(item.get("amount") or 0) for item in statement.get("deduction_items") or []
        if isinstance(item, dict) and item.get("code") == SETTLEMENT_RECOVER_CODE
    )
    net = int(statement.get("net_pay") or 0)
    if recover > 0 and recover * 2 > net:
        return [f"전월 초과지급분 회수 {recover:,}원이 이번 달 실수령 {net:,}원의 절반을 넘습니다. 금액을 확인하십시오"]
    return []


def _set_settlement_warnings(statement: dict[str, Any]) -> None:
    warnings = _settlement_warnings(statement)
    if warnings:
        statement["settlement_warnings"] = warnings
    else:
        statement.pop("settlement_warnings", None)


class _PayrollPayConflict(HTTPException):
    def __init__(self, row: dict[str, Any]):
        super().__init__(status_code=409, detail="확정(confirmed)된 최신 명세만 지급 처리할 수 있습니다")
        self.row = row


def pay_payroll(
    statement_id: str, user: dict[str, Any], paid_amount: Any = None, paid_date: Any = None, paid_source: Any = None,
    *, bulk: bool = False,
) -> dict[str, Any]:
    """confirmed → paid. 명세 금액은 건드리지 않는다. 지급 입력이 없으면 실수령 전액 지급으로 기록한다."""
    _, row = _admin_payroll_row(statement_id, user, action_label="지급 처리")
    return _payroll_locked(
        _payroll_lock_email(row),
        lambda: _pay_payroll_unlocked(statement_id, user, paid_amount, paid_date, paid_source, bulk=bulk),
    )


def bulk_pay_payroll(
    statement_ids: list[str], user: dict[str, Any], paid_date: Any = None, paid_source: Any = None,
) -> dict[str, Any]:
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="급여내역서 지급 처리 권한이 없습니다")
    if not isinstance(statement_ids, list) or not 1 <= len(statement_ids) <= 100:
        raise HTTPException(status_code=400, detail="급여내역서를 1건 이상 100건 이하로 선택하세요")
    if any(not isinstance(item, str) or not item.strip() for item in statement_ids):
        raise HTTPException(status_code=400, detail="올바른 급여내역서 ID를 입력하세요")

    names = {row.get("id"): row.get("employee_name") for row in _read_hr("payroll_statements", user)}
    results = []
    counts = {"paid": 0, "skipped": 0, "failed": 0}
    paid_total = 0
    for statement_id in dict.fromkeys(item.strip() for item in statement_ids):
        name = names.get(statement_id)
        try:
            paid = pay_payroll(statement_id, user, paid_date=paid_date, paid_source=paid_source, bulk=True)
        except _PayrollPayConflict as exc:
            name = exc.row.get("employee_name")
            status = _payroll_state(exc.row)
            if exc.row.get("superseded_by") or status == "superseded":
                outcome, code, message = "failed", "superseded", "새 버전으로 대체된 급여내역서입니다"
            elif status == "paid":
                outcome, code, message = "skipped", "already_paid", "이미 지급 완료"
            else:
                outcome, code, message = "failed", "not_confirmed", exc.detail
        except HTTPException as exc:
            code = {400: "invalid_payment", 403: "forbidden", 404: "not_found", 409: "payment_conflict"}.get(exc.status_code)
            outcome, code, message = "failed", code or "payment_failed", exc.detail if code else "지급 처리에 실패했습니다"
        except Exception:
            logger.exception("Bulk payroll payment failed for statement %r", statement_id)
            outcome, code, message = "failed", "payment_failed", "지급 결과를 확인할 수 없습니다. 목록에서 상태를 확인하세요"
        else:
            name = paid.get("employee_name")
            paid_total += paid["payout"]["amount"]
            outcome, code, message = "paid", "paid", "지급 완료"
        counts[outcome] += 1
        results.append({"statement_id": statement_id, "employee_name": name, "outcome": outcome,
                        "code": code, "message": message})
    return {"results": results, "paid_total": paid_total,
            **{f"{outcome}_count": count for outcome, count in counts.items()}}


def _build_payout(row: dict[str, Any], user: dict[str, Any], amount: Any, paid_date: Any, source: Any, *, default_amount: int) -> dict[str, Any]:
    now = _now()
    src = str(source or "").strip().lower() or "manual"
    if src not in PAYOUT_SOURCES:
        raise HTTPException(status_code=400, detail="지급액 출처는 bank, sheet, manual 중 하나여야 합니다")
    blank = amount is None or (isinstance(amount, str) and not amount.strip())
    return {
        "amount": default_amount if blank else _payout_amount(amount),
        "date": _payout_date(paid_date, now[:10]), "source": src, "recorded_by": _email(user), "recorded_at": now,
    }


def _pay_payroll_unlocked(
    statement_id: str, user: dict[str, Any], paid_amount: Any = None, paid_date: Any = None, paid_source: Any = None,
    *, bulk: bool = False, bank_item_ids: list[str] | None = None, match_rule: str = "",
) -> dict[str, Any]:
    if _email(user) == bank_match.SYSTEM_ACTOR and not (bank_item_ids and match_rule == "auto"):
        raise HTTPException(403, "시스템 지급 주체를 지정할 수 없습니다")
    _, row = _admin_payroll_row(statement_id, user, action_label="지급 처리")
    if _payroll_state(row) != "confirmed" or row.get("superseded_by"):
        raise _PayrollPayConflict(row)
    inherited = row.get("payout") if isinstance(row.get("payout"), dict) else None
    blank = paid_amount is None or (isinstance(paid_amount, str) and not paid_amount.strip())
    # 입력이 없으면(단건·일괄 공통) 정정 버전이 이어받은 기존 지급 기록을 유지한다.
    payout = inherited if inherited and blank else _build_payout(row, user, paid_amount, paid_date, paid_source, default_amount=int(row.get("net_pay") or 0))
    if bank_item_ids:
        payout = {**payout, "bank_item_ids": bank_item_ids, "match_rule": match_rule}
    now = _now()
    paid = {**row, "status": "paid", "paid_by": _email(user), "paid_at": now, "updated_at": now, "payout": payout}
    _assert_resolution_compatible(paid)
    _write_hr_record("payroll_statements", paid, user)
    _audit_payroll(user, paid, "payroll.paid", {"payout": payout})
    return paid if bulk else _statement_with_settlement(paid, user)


def _bank_collection_state(states):
    # 최신 성공 시각과 별개로 한 연결이라도 미수집·지연이면 경고한다.
    statuses = {s["status"] or "unknown" for s in states}
    successes = [s["last_success_at"] for s in states if s["last_success_at"]]
    return {
        "status": "partial" if len(statuses) > 1 else next(iter(statuses), "unknown"),
        "last_success_at": max(successes, default=None),
        "updated_at": max((s["updated_at"] for s in states if s["updated_at"]), default=None),
        "stale": not successes or len(successes) != len(states) or _now_dt() - min(successes) > timedelta(hours=24),
    }


async def _db_payroll_bank_inputs(tenant: str, business: str, month: str = ""):
    import asyncpg

    scope = (UUID(tenant), business)
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            states = await conn.fetch(
                """SELECT s.status, s.last_success_at, s.updated_at
                   FROM obys_clobe_company_link l LEFT JOIN obys_clobe_collection_state s
                     ON s.clobe_company_id=l.clobe_company_id AND s.data_kind='bank_transaction'
                   WHERE l.tenant_id=$1 AND l.business_id=$2 AND l.link_status='linked'""", *scope)
            state = _bank_collection_state(states)
            # 대체·삭제된 명세의 거래도 소비된 상태다. 사용 여부를 조회 월로 자르지 않는다.
            statements = await conn.fetch(
                """SELECT id, tenant_id, business_id, payroll_month, status, deleted_at, net_pay,
                          COALESCE(NULLIF(statement_payload->>'employee_name',''),employee_name) AS employee_name,
                          statement_payload->>'superseded_by' AS superseded_by, statement_payload->'payout' AS payout
                   FROM yeoljeong_payroll_statements WHERE tenant_id=$1 AND business_id=$2
                     AND (status IN ('confirmed','paid') OR statement_payload->'payout'->'bank_item_ids' IS NOT NULL)""", *scope)
            rows = [{**r, "payout": _payload_dict(r["payout"])} for r in statements]
            # 한 달 조회·잠금 안 재검사 때도 앞뒤 달의 경쟁 명세와 모든 지급 근거는 유지한다.
            months = {r["payroll_month"] for r in rows if r["status"] == "confirmed"
                      and not r["deleted_at"] and not r["superseded_by"] and (r["net_pay"] or 0) > 0
                      and re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", r["payroll_month"] or "")}
            if month:
                months.intersection_update({month})
            if not months:
                return rows, [], [], dict(state or {})
            first = date.fromisoformat(min(months) + "-01")
            end = date.fromisoformat(_month_shift(max(months), 2) + "-01")
            employees = await conn.fetch(
                """SELECT tenant_id, business_id, status, COALESCE(NULLIF(request_payload->>'name',''),employee_name) AS name
                   FROM yeoljeong_employee_join_requests WHERE tenant_id=$1 AND business_id=$2
                     AND deleted_at IS NULL AND status='approved'""", *scope)
            # 정정 전후 id·원천 키는 기간 밖에서도 필요하다. 유효 후보와 후속 입금만 상세 값을 읽는다.
            items = await conn.fetch(
                """SELECT tenant_id, business_id, item_id, data_kind, source_key, supersedes_item_id, stage,
                          direction, occurred_on, amount,
                          CASE WHEN in_window THEN counterparty END AS counterparty,
                          CASE WHEN in_window THEN payload->>'transactionAt' END AS transaction_at
                   FROM (SELECT i.*, stage <> 'superseded' AND occurred_on >= $3
                                 AND (direction='IN' OR (direction='OUT' AND occurred_on < $4)) AS in_window
                         FROM obys_clobe_item i
                         WHERE tenant_id=$1 AND business_id=$2 AND data_kind='bank_transaction') scoped""",
                *scope, first, end)
            return rows, items, employees, dict(state or {})
    finally:
        await conn.close()


def _payroll_bank_snapshot(user: dict[str, Any], business: str, month: str = "") -> dict[str, Any]:
    tenant = _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(403, "급여 출금 대조 권한이 없습니다")
    business = _require_business_for_tenant(business, user)
    inputs = _run_db(_db_payroll_bank_inputs(tenant, business, month))
    if inputs is None:
        raise HTTPException(503, "급여 출금 자료를 읽을 수 없습니다")
    rows, items, employees, state = inputs
    success = state.get("last_success_at")
    return {
        "matches": bank_match.match_payroll(tenant, business, rows, items, employees),
        "collection": {
            "status": state.get("status") or "unknown", "last_success_at": _iso(success),
            "updated_at": _iso(state.get("updated_at")),
            "stale": state.get("stale", False) or not success or _now_dt() - success > timedelta(hours=24),
        },
    }


def payroll_bank_matches(user: dict[str, Any], business_id: str, payroll_month: str) -> dict[str, Any]:
    month = _normalize_payroll_month({"payroll_month": payroll_month})
    if not month:
        raise HTTPException(400, "급여월이 필요합니다")
    snapshot = _payroll_bank_snapshot(user, business_id, month)
    return {"collection": snapshot["collection"], "matches": [
        {k: v for k, v in match.items() if k != "_versions"}
        for match in snapshot["matches"] if match["payroll_month"] == month
    ]}


def pay_payroll_from_bank(statement_id: str, user: dict[str, Any], bank_item_ids: list[str]) -> dict[str, Any]:
    if _email(user) == bank_match.SYSTEM_ACTOR:
        raise HTTPException(403, "시스템 지급 주체를 지정할 수 없습니다")
    return _pay_bank_match(statement_id, user, bank_item_ids, automatic=False)


def _pay_bank_match(
    statement_id: str, user: dict[str, Any], bank_item_ids: list[str], *, automatic: bool,
) -> dict[str, Any]:
    _, original = _admin_payroll_row(statement_id, user, action_label="출금 확인")
    business = _require_business_for_tenant(original.get("business_id"), user)
    email = _payroll_lock_email(original)
    if not bank_item_ids or len(bank_item_ids) != len(set(bank_item_ids)):
        raise HTTPException(400, "중복 없이 출금 거래를 선택하세요")

    def apply():
        # 직원 잠금만으로는 다른 직원이 같은 거래를 먼저 사용하는 경우를 막지 못한다.
        _, current = _admin_payroll_row(statement_id, user, action_label="출금 확인")
        if current.get("business_id") != business or _payroll_lock_email(current) != email:
            raise HTTPException(409, "명세가 변경되었습니다. 다시 조회하세요")
        snapshot = _payroll_bank_snapshot(user, business, current["payroll_month"])
        match = next((m for m in snapshot["matches"] if m["statement_id"] == statement_id), None)
        rule = "auto" if automatic else "review"
        if not match or match["decision"] != rule:
            raise HTTPException(409, "출금 대조 결과가 변경되었습니다. 다시 조회하세요")
        selected = [t for t in match["transactions"] if t["item_id"] in bank_item_ids]
        versions = {match["_versions"][t["item_id"]] for t in selected}
        if len(versions) != len(bank_item_ids):
            raise HTTPException(409, "사용할 수 없거나 중복된 출금 거래입니다")
        if automatic and (os.getenv("OBYS_PAYROLL_BANK_AUTO_PAID") != "1" or _email(user) != bank_match.SYSTEM_ACTOR):
            raise HTTPException(403, "자동 지급 처리가 꺼져 있습니다")
        return _pay_payroll_unlocked(
            statement_id, user, sum(t["amount"] for t in selected), max(t["date"] for t in selected),
            "bank", bank_item_ids=[t["item_id"] for t in selected], match_rule=rule,
        )

    return _payroll_locked(email, apply, f"obys-payroll-bank:{_tenant_id(user)}:{business}")


def run_payroll_bank_match(tenant: str, business: str, *, dry_run: bool) -> dict[str, Any]:
    """스케줄러 전용. 외부 응답에 이름·금액·계좌·거래 키를 내보내지 않는다."""
    user = {"tenant_id": tenant, "current_membership": {"tenant_id": tenant, "status": "active"},
            "email": bank_match.SYSTEM_ACTOR, "user_role": "system"}
    snapshot = _payroll_bank_snapshot(user, business)
    counts = {"auto": 0, "review": 0, "none": 0, "paid": 0, "conflicts": 0}
    details = []
    for match in snapshot["matches"]:
        decision = match["decision"]
        counts[decision] += 1
        if dry_run:
            details.append({"statement_id": match["statement_id"][:8], "decision": decision, "reason": match["reason"]})
        elif decision == "auto" and os.getenv("OBYS_PAYROLL_BANK_AUTO_PAID") == "1":
            try:
                _pay_bank_match(match["statement_id"], user, [match["transactions"][0]["item_id"]], automatic=True)
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise
                counts["conflicts"] += 1
            else:
                counts["paid"] += 1
    return {"counts": counts, "matches": details, "collection": snapshot["collection"]}


def record_payroll_payout(statement_id: str, user: dict[str, Any], paid_amount: Any, paid_date: Any = None, paid_source: Any = None) -> dict[str, Any]:
    """이미 지급된 명세의 실제 지급액만 정정한다. 명세 금액(gross/공제/net_pay)과 status 는 바뀌지 않는다."""
    _, row = _admin_payroll_row(statement_id, user, action_label="지급액 정정")
    return _payroll_locked(_payroll_lock_email(row), lambda: _record_payroll_payout_unlocked(statement_id, user, paid_amount, paid_date, paid_source))


def _record_payroll_payout_unlocked(statement_id: str, user: dict[str, Any], paid_amount: Any, paid_date: Any, paid_source: Any) -> dict[str, Any]:
    _, row = _admin_payroll_row(statement_id, user, action_label="지급액 정정")
    if _payroll_state(row) != "paid" or row.get("superseded_by"):
        raise HTTPException(status_code=409, detail="지급 완료된 최신 명세만 지급액을 정정할 수 있습니다")
    if paid_amount is None or (isinstance(paid_amount, str) and not paid_amount.strip()):
        raise HTTPException(status_code=400, detail="정정할 지급액을 입력하십시오")
    previous = row.get("payout") if isinstance(row.get("payout"), dict) else None
    payout = _build_payout(row, user, paid_amount, paid_date or (previous or {}).get("date"), paid_source or (previous or {}).get("source"), default_amount=0)
    if _email(user) == bank_match.SYSTEM_ACTOR:
        raise HTTPException(403, "시스템 지급 주체를 지정할 수 없습니다")
    if previous and previous.get("bank_item_ids"):
        # 지급액을 정정해도 사용한 거래가 다시 후보가 되어서는 안 된다.
        payout["bank_item_ids"] = previous["bank_item_ids"]
        payout["match_rule"] = previous.get("match_rule")
    updated = {**row, "payout": payout, "updated_at": _now()}
    _assert_resolution_compatible(updated)
    _write_hr_record("payroll_statements", updated, user)
    _audit_payroll(user, updated, "payroll.payout_corrected", {"before": previous, "after": payout})
    return _statement_with_settlement(updated, user)


def set_payroll_payout_diff_resolution(statement_id: str, user: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """기준명세 실수령과 실제 지급액의 차액을 어떻게 정리할지 기록한다. 명세 금액·status 는 바꾸지 않는다."""
    _, row = _admin_payroll_row(statement_id, user, action_label="차액 처리")
    return _payroll_locked(_payroll_lock_email(row), lambda: _set_payout_diff_unlocked(statement_id, user, payload or {}))


def _set_payout_diff_unlocked(statement_id: str, user: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    rows, row = _admin_payroll_row(statement_id, user, action_label="차액 처리")
    state = _payroll_state(row)
    if state in PAYROLL_EDITABLE_STATUSES:
        raise HTTPException(status_code=409, detail="기준명세를 먼저 확정하세요. 확정된 명세에서만 지급 차액을 처리할 수 있습니다")
    if state not in PAYROLL_LOCKED_STATUSES or row.get("superseded_by"):
        raise HTTPException(status_code=409, detail="확정 또는 지급된 최신 명세만 차액을 처리할 수 있습니다")
    compare = payroll_payout_compare(row)
    if not compare:
        raise HTTPException(status_code=400, detail="비교할 실제 지급액이 없습니다. 지급액을 먼저 기록하십시오")
    ledger = _row_settlement_state(rows, row) or {}
    diff = int(ledger.get("pending_amount") or 0)  # 이미 정산·처리한 금액을 뺀 나머지만 다룬다
    if diff == 0:
        raise HTTPException(status_code=400, detail="지급액이 기준명세 실수령과 같아 처리할 차액이 없습니다")
    method = str(payload.get("method") or "").strip()
    allowed = PAYOUT_UNDER_METHODS if diff < 0 else PAYOUT_OVER_METHODS
    if method not in PAYOUT_UNDER_METHODS + PAYOUT_OVER_METHODS:
        raise HTTPException(status_code=400, detail="처리 방법이 올바르지 않습니다")
    if method not in allowed:
        raise HTTPException(
            status_code=400,
            detail="덜 지급한 차액은 추가 지급 또는 다음 달 함께 지급으로만 처리할 수 있습니다" if diff < 0
            else "더 지급한 차액은 다음 달 급여에서 회수 또는 직원 반환으로만 처리할 수 있습니다",
        )
    previous = row.get("payout_diff_resolution")
    if isinstance(previous, dict) and not ledger.get("resolution_invalid") and (
        ledger.get("settled_amount") or ledger.get("claimed_amount") or previous.get("completed_at")
    ):
        raise HTTPException(status_code=409, detail="이미 정산에 반영되었거나 완료된 차액 처리는 바꿀 수 없습니다")
    memo = str(payload.get("memo") or "").strip()
    if len(memo) > 200:
        raise HTTPException(status_code=400, detail="메모는 200자 이내로 입력하십시오")
    now = _now()
    resolution: dict[str, Any] = {
        "method": method, "diff_amount": diff, "basis": compare["basis"], "compared_amount": compare["compared_amount"],
        "base_net": compare["base_net"], "decided_by": _email(user), "decided_at": now,
    }
    if memo:
        resolution["memo"] = memo
    if method in PAYOUT_DIRECT_METHODS:
        scheduled = _payout_date(payload.get("scheduled_date"))
        if scheduled:
            resolution["scheduled_date"] = scheduled
    else:
        resolution["settle_month"] = _month_shift(str(row.get("payroll_month") or ""), 1) if row.get("payroll_month") else ""
    updated = {**row, "payout_diff_resolution": resolution, "updated_at": now}
    _write_hr_record("payroll_statements", updated, user)
    _audit_payroll(user, updated, "payroll.payout_diff_resolved", {"resolution": resolution, "previous": previous if isinstance(previous, dict) else None})
    return _statement_with_settlement(updated, user)


def cancel_payroll_payout_diff_resolution(statement_id: str, user: dict[str, Any]) -> dict[str, Any]:
    _, row = _admin_payroll_row(statement_id, user, action_label="차액 처리 취소")
    return _payroll_locked(_payroll_lock_email(row), lambda: _cancel_payout_diff_unlocked(statement_id, user))


def _cancel_payout_diff_unlocked(statement_id: str, user: dict[str, Any]) -> dict[str, Any]:
    rows, row = _admin_payroll_row(statement_id, user, action_label="차액 처리 취소")
    resolution = row.get("payout_diff_resolution")
    if not isinstance(resolution, dict):
        raise HTTPException(status_code=404, detail="취소할 차액 처리가 없습니다")
    if row.get("superseded_by"):
        raise HTTPException(status_code=409, detail="새 버전으로 대체된 명세의 차액 처리는 취소할 수 없습니다. 최신 버전에서 처리하십시오")
    ledger = _row_settlement_state(rows, row) or {}
    if ledger.get("settled_amount") or ledger.get("claimed_amount") or resolution.get("completed_at"):
        raise HTTPException(status_code=409, detail="이미 정산에 반영되었거나 완료된 차액 처리는 취소할 수 없습니다")
    updated = {key: value for key, value in row.items() if key != "payout_diff_resolution"}
    updated["updated_at"] = _now()
    _write_hr_record("payroll_statements", updated, user)
    _audit_payroll(user, updated, "payroll.payout_diff_cancelled", {"resolution": resolution})
    return _statement_with_settlement(updated, user)


def complete_payroll_payout_diff_resolution(statement_id: str, user: dict[str, Any], completed_date: Any = None) -> dict[str, Any]:
    """추가 지급·직원 반환 처리의 완료일을 기록한다."""
    _, row = _admin_payroll_row(statement_id, user, action_label="차액 처리 완료")
    return _payroll_locked(_payroll_lock_email(row), lambda: _complete_payout_diff_unlocked(statement_id, user, completed_date))


def _complete_payout_diff_unlocked(statement_id: str, user: dict[str, Any], completed_date: Any) -> dict[str, Any]:
    rows, row = _admin_payroll_row(statement_id, user, action_label="차액 처리 완료")
    resolution = row.get("payout_diff_resolution")
    if not isinstance(resolution, dict):
        raise HTTPException(status_code=404, detail="완료할 차액 처리가 없습니다")
    if row.get("superseded_by"):
        raise HTTPException(status_code=409, detail="새 버전으로 대체된 명세의 차액 처리는 완료할 수 없습니다. 최신 버전에서 처리하십시오")
    if resolution.get("method") not in PAYOUT_DIRECT_METHODS:
        raise HTTPException(status_code=400, detail="다음 달 정산 방식은 다음 급여 초안 반영으로 처리됩니다. 완료 처리 대상이 아닙니다")
    if resolution.get("completed_at"):
        raise HTTPException(status_code=409, detail="이미 완료 처리된 차액입니다")
    ledger = _row_settlement_state(rows, row) or {}
    pending = int(ledger.get("pending_amount") or 0)
    if not pending or ledger.get("resolution_invalid"):
        raise HTTPException(status_code=409, detail="남은 차액이 이 처리 방법과 맞지 않습니다. 처리 방법을 다시 선택하십시오")
    now = _now()
    done = {**resolution, "completed_date": _payout_date(completed_date, now[:10]), "completed_by": _email(user), "completed_at": now}
    # 완료 금액은 체인의 원장 기록이다. 처리 방법을 다시 고르더라도 지워지지 않게 별도 목록에 쌓는다.
    entry = {"method": resolution.get("method"), "amount": pending, "date": done["completed_date"], "recorded_by": done["completed_by"], "recorded_at": now}
    updated = {**row, "payout_diff_resolution": done, "payout_diff_completions": [*(row.get("payout_diff_completions") or []), entry], "updated_at": now}
    _write_hr_record("payroll_statements", updated, user)
    _audit_payroll(user, updated, "payroll.payout_diff_completed", {"completed_date": done["completed_date"], "amount": pending})
    return _statement_with_settlement(updated, user)


def delete_payroll(statement_id: str, user: dict[str, Any]) -> None:
    _, row = _admin_payroll_row(statement_id, user, action_label="삭제")
    _payroll_locked(_payroll_lock_email(row), lambda: _delete_payroll_unlocked(statement_id, user))


def _delete_payroll_unlocked(statement_id: str, user: dict[str, Any]) -> None:
    _, row = _admin_payroll_row(statement_id, user, action_label="삭제")
    if _payroll_state(row) not in PAYROLL_EDITABLE_STATUSES:
        _audit_payroll(user, row, "payroll.delete_rejected", {"reason": "locked"})
        raise HTTPException(status_code=409, detail="확정·지급된 급여명세는 삭제할 수 없습니다. 정정은 새 버전으로 작성하십시오")
    snapshot = _payroll_content(row)
    if not _audit_payroll(user, row, "payroll.deleted", {"snapshot": snapshot}):
        raise HTTPException(status_code=503, detail="감사 기록을 남길 수 없어 삭제하지 않았습니다")
    _delete_hr_record("payroll_statements", statement_id, user)


async def _db_fetch_payroll_attendance(business_id: str, employee_email: str, first_day: date,
                                       next_first_day: date, tenant: str) -> list[dict[str, Any]]:
    import asyncpg

    from app.services.obys_attendance_checkout import checkout_evidence_sql

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        rows = await conn.fetch(
            "SELECT id, work_date, worked_minutes, hourly_wage, status, memo, check_in_at, check_out_at, "
            "business_id, employee_email, start_at, end_at, break_minutes, updated_at, "
            f"CASE WHEN check_in_at IS NOT NULL AND check_out_at IS NULL THEN {checkout_evidence_sql('$5')} "
            "END AS checkout_evidence FROM yeoljeong_attendance_records a "
            "WHERE business_id = $1 AND employee_email = $2 AND work_date >= $3 AND work_date < $4 AND deleted_at IS NULL "
            "ORDER BY work_date, start_at",
            business_id, employee_email, first_day, next_first_day, tenant,
        )
        return [dict(row) for row in rows]
    finally:
        await conn.close()


async def _db_fetch_payroll_pending_requests(business_id: str, employee_email: str, first_day: date, next_first_day: date) -> dict[str, int]:
    """직원이 올린 처리 전(pending) 근무·정정 신청을 kind 별 건수로 센다. 신청·원본 근무일 중 하나가 해당 월이면 센다."""
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        rows = await conn.fetch(
            "SELECT kind, count(*) AS n FROM obys_attendance_corrections "
            "WHERE business_id = $1 AND lower(employee_email) = $2 AND status = 'pending' "
            "AND ((requested->>'work_date' >= $3 AND requested->>'work_date' < $4) "
            "OR (original->>'work_date' >= $3 AND original->>'work_date' < $4)) "
            "GROUP BY kind",
            business_id, employee_email.strip().lower(), first_day.isoformat(), next_first_day.isoformat(),
        )
        return {str(row["kind"]): int(row["n"]) for row in rows}
    finally:
        await conn.close()


async def _db_payroll_month_confirmed(tenant, business_id, month):
    import asyncpg
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        return await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM obys_attendance_month_closes WHERE tenant_id=$1 "
            "AND business_id=$2 AND month=$3 AND status='confirmed')", tenant, business_id, month)
    finally:
        await conn.close()


def _payroll_month_confirmed(tenant, business_id, month):
    try:
        result = _run_db(_db_payroll_month_confirmed(tenant, business_id, month)) if _db_available() else None
    except Exception:
        result = None
    if not isinstance(result, bool):
        raise HTTPException(503, '근태 월 확정 저장소를 읽을 수 없습니다')
    return result


def _payroll_pending_request_counts(business_id: str, employee_email: str, month: str) -> dict[str, int]:
    year, mon = int(month[:4]), int(month[5:7])
    first_day = date(year, mon, 1)
    next_first_day = date(year + (mon == 12), mon % 12 + 1, 1)
    try:
        counts = _run_db(_db_fetch_payroll_pending_requests(business_id, employee_email, first_day, next_first_day)) if _db_available() else None
    except Exception:
        counts = None
    if not isinstance(counts, dict):
        raise HTTPException(status_code=503, detail="근무·정정 신청 저장소를 읽을 수 없어 급여 초안을 만들 수 없습니다")
    return counts


async def _db_fetch_payroll_schedules(business_id: str, employee_email: str, first_day: date, next_first_day: date) -> list[dict[str, Any]]:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        rows = await conn.fetch(
            "SELECT work_date, start_time, end_time, break_minutes, kind FROM yeoljeong_work_schedules "
            "WHERE business_id = $1 AND employee_email = $2 AND work_date >= $3 AND work_date < $4 "
            "AND deleted_at IS NULL AND kind = 'work' ORDER BY work_date",
            business_id, employee_email, first_day, next_first_day,
        )
        return [dict(row) for row in rows]
    finally:
        await conn.close()


def separated_last_work_dates(user: dict[str, Any], business_id: str) -> dict[str, str]:
    """사업자의 퇴사 처리된 승인 직원의 {이메일(소문자): 마지막 근무일}. 읽지 못하면 예외를 그대로 올린다."""
    result: dict[str, str] = {}
    if _db_available():
        # _read_hr 는 DB 실패를 빈 목록으로 삼키므로 직접 조회해 실패를 드러낸다.
        fetched = _run_db(_db_fetch_ledger("employee_join_requests", _tenant_id(user)))
        if not isinstance(fetched, list):
            raise RuntimeError("직원 퇴사 정보를 읽을 수 없습니다")
        hr_rows = fetched
    else:
        hr_rows = _read_hr("employee_join_requests", user)
    for row in hr_rows:
        if (row.get("status") == "approved" and row.get("employment_status") == "separated"
                and not row.get("deleted_at") and row.get("last_work_date") and _row_in_business(row, business_id)):
            result[str(row.get("email") or "").strip().lower()] = str(row["last_work_date"])[:10]
    return result


def _payroll_default_present_rows(business_id: str, employee_email: str, month: str, employee: dict[str, Any],
                                  attendance: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """근무표만 있고 기록이 없는 지난 근무일을 '출근(기본)' 행으로 만든다(결근 지정일·퇴사 이후 제외)."""
    from app.services import obys_attendance_default as default_present

    year, mon = int(month[:4]), int(month[5:7])
    first_day = date(year, mon, 1)
    next_first_day = date(year + (mon == 12), mon % 12 + 1, 1)
    schedules = _run_db(_db_fetch_payroll_schedules(business_id, employee_email, first_day, next_first_day)) if _db_available() else None
    if not isinstance(schedules, list):
        raise HTTPException(status_code=503, detail="근무표 저장소를 읽을 수 없어 급여 초안을 만들 수 없습니다")
    taken = {str(row.get("work_date"))[:10] for row in attendance}
    last_work_date = employee.get("last_work_date") if employee.get("employment_status") == "separated" else None
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo("Asia/Seoul"))
    return [default_present.default_present_record(schedule) for schedule in schedules
            if str(schedule.get("work_date"))[:10] not in taken
            and default_present.default_present_applies(schedule, now, last_work_date)]


def _payroll_attendance_rows(business_id: str, employee_email: str, month: str, tenant: str) -> list[dict[str, Any]]:
    year, mon = int(month[:4]), int(month[5:7])
    first_day = date(year, mon, 1)
    next_first_day = date(year + (mon == 12), mon % 12 + 1, 1)
    rows = (_run_db(_db_fetch_payroll_attendance(business_id, employee_email, first_day, next_first_day, tenant))
            if _db_available() else None)
    if not isinstance(rows, list):
        raise HTTPException(status_code=503, detail="근태 저장소를 읽을 수 없어 급여 초안을 만들 수 없습니다")
    return rows


def payroll_draft_from_contract(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """Freelancer settlement, with an explicitly confirmed amount and one draft per contract/month."""
    _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="용역 정산 초안 생성 권한이 없습니다")
    employee = _find_employee_record(user, employee_email=str(payload.get("employee_email") or ""),
                                     employee_request_id=str(payload.get("employee_request_id") or ""))
    if not employee:
        raise HTTPException(status_code=404, detail="승인된 직원을 찾을 수 없습니다")
    business_id = _require_business_for_tenant(_record_business_id(employee), user)
    if str(payload.get("business_id") or "") != business_id:
        raise HTTPException(status_code=403, detail="직원의 사업자와 정산 사업자가 다릅니다")
    month = _normalize_payroll_month(payload)
    if not month:
        raise HTTPException(status_code=400, detail="정산월이 필요합니다")
    if not employee_work_date_allowed(employee, month + "-01"):
        raise HTTPException(409, "퇴사일 이후 정산월의 초안은 만들 수 없습니다")
    raw = payload.get("gross_pay")
    # 금액을 보내지 않으면 월정액 계약의 계약 금액을 쓴다(건별·시급·일급은 아래에서 안내와 함께 거절한다).
    use_contract_amount = raw is None or (isinstance(raw, str) and not raw.strip())
    if not use_contract_amount:
        if isinstance(raw, bool) or not re.fullmatch(r"[0-9]+", str(raw or "")) or int(raw) <= 0 or int(raw) > 10**12:
            raise HTTPException(status_code=400, detail="이번 지급의 확정 용역비를 원 단위 양수로 입력하십시오")
        if payload.get("amount_confirmed") is not True:
            raise HTTPException(status_code=400, detail="이번 지급금액 확인이 필요합니다")
    email = str(employee.get("email") or "").strip().lower()
    def create():
        first = date.fromisoformat(month + "-01")
        last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        derived = _derive_current_employment(_read_hr("contracts", user), employee_email=email,
                    employee_request_id=str(employee["id"]), business_id=business_id, payroll_month=month)
        if not derived or derived["employment"].get("contract_type") != "freelancer":
            raise HTTPException(status_code=409, detail="서명 완료된 프리랜서 용역계약서가 필요합니다")
        terms = derived["employment"]
        try:
            contract_start = date.fromisoformat(str(terms.get("start_date") or ""))
            contract_end = date.fromisoformat(str(terms["end_date"])) if terms.get("end_date") else last
        except ValueError:
            raise HTTPException(status_code=409, detail="용역계약 기간을 확인하십시오")
        if employee.get("employment_status") == "separated":
            contract_end = min(contract_end, date.fromisoformat(employee["last_work_date"]))
        period_start, period_end = max(first, contract_start), min(last, contract_end)
        if period_end < period_start:
            raise HTTPException(status_code=409, detail="정산월이 용역기간과 겹치지 않습니다")
        fee_basis = freelancer_fee_basis("freelancer", terms.get("wage_type"), terms.get("fee_basis"))
        if use_contract_amount:
            if fee_basis in FREELANCER_ATTENDANCE_FEE_BASES:
                raise HTTPException(status_code=400, detail="시급·일급 용역은 승인된 근태로 산정합니다. 근태 기반 초안을 만드십시오")
            if fee_basis != "monthly":
                raise HTTPException(status_code=400, detail="이번 지급의 확정 용역비를 원 단위 양수로 입력하십시오")
            gross = _employment_amount(terms.get("wage")) or 0
            if gross <= 0:
                raise HTTPException(status_code=409, detail="계약서에 월 용역비가 없어 정산 초안을 만들 수 없습니다")
        else:
            gross = int(raw)
        existing = [row for row in _read_hr("payroll_statements", user)
                    if row.get("source_contract_id") == derived["contract_id"]
                    and row.get("employee_request_id") == employee["id"]
                    and row.get("payroll_month") == month and _record_business_id(row) == business_id]
        if existing:
            latest = max(existing, key=lambda row: (int(row.get("version") or 1), str(row.get("updated_at") or "")))
            if int(latest.get("gross_pay") or 0) - _settlement_pay_total(latest) != gross:
                raise HTTPException(status_code=409, detail="이미 생성된 정산이 있습니다. 기존 초안을 선택해 수정하십시오")
            return _payroll_with_totals(latest)
        basis = {"source": "signed_freelancer_contract", "contract_id": derived["contract_id"],
                 "period_start": period_start.isoformat(), "period_end": period_end.isoformat(),
                 "fee_basis": fee_basis, "agreed_fee": terms.get("wage"), "confirmed_amount": gross,
                 "scope": terms.get("freelancer_scope") or "", "terms": terms.get("freelancer_settlement_terms") or "",
                 "confirmed_by": _email(user), "confirmed_at": _now()}
        # Freelancer mode is 3.3% (소득세 3% + 지방소득세 소득세의 10%, 각 10원 미만 절사). This is a draft;
        # administrators can inspect and adjust the withholding before confirmation, payment or send.
        from app.services.yeoljeong_payroll_pdf import freelancer_withholding

        tax = freelancer_withholding(gross)
        record, _ = _save_payroll_record({"business_id": business_id, "employee_email": email,
            "employee_request_id": employee["id"], "employee_name": employee.get("name") or "",
            "branch": employee.get("branch") or "", "payroll_month": month,
            "employment_tax_type": "freelancer_33", "pay_date": terms.get("pay_date") or "",
            "gross_pay": gross, "taxable_pay": gross, "non_tax_meal_allowance": 0,
            "pay_items": [{
                "code": "other", "label": FREELANCER_PAY_ITEM_LABELS["monthly"] if use_contract_amount else "용역비",
                "amount": gross,
                "calc_note": f"용역비(월 {gross:,}원 정액, 계약 금액)" if use_contract_amount else "확인한 이번 지급 용역비",
            }],
            "deduction_items": [
                {"code": "income_tax", "label": "사업소득세(3%)", "amount": tax["income_tax"]},
                {"code": "local_income_tax", "label": "지방소득세(0.3%)", "amount": tax["local_income_tax"]},
            ],
            "tax_withholding": tax["total"], "insurance_deduction": 0, "other_deduction": 0},
            user, server_fields={"settlement_basis": basis}, employment_override=derived)
        return _payroll_with_totals(record)
    return _serialized_employee_write(email, create)


def payroll_draft_from_attendance(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """확정(approved) 근태로 시급·일급제 급여 초안을 만든다. 미확정 근태가 남아 있거나 확정 근태가 없으면 거부한다."""
    from app.services.obys_attendance_checkout import checkout_missing

    tenant = _tenant_id(user)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="급여 초안 생성 권한이 없습니다")
    month = _normalize_payroll_month({"payroll_month": payload.get("payroll_month")})
    if not month:
        raise HTTPException(status_code=400, detail="payroll_month(YYYY-MM)가 필요합니다")
    employee = _find_employee_record(
        user, employee_email=str(payload.get("employee_email") or ""), employee_request_id=str(payload.get("employee_request_id") or "")
    )
    if not employee:
        raise HTTPException(status_code=404, detail="승인된 직원을 찾을 수 없습니다")
    if not employee_work_date_allowed(employee, month + "-01"):
        raise HTTPException(409, "퇴사일 이후 급여월의 초안은 만들 수 없습니다")
    email = str(employee.get("email") or "").strip().lower()
    business_id = _require_business_for_tenant(_record_business_id(employee), user)
    derived = _derive_current_employment(
        _read_hr("contracts", user), employee_email=email, employee_request_id=str(employee.get("id") or ""), business_id=business_id,
        payroll_month=month,
    )
    if derived is None:
        raise HTTPException(status_code=409, detail="서명 완료된 계약서가 없어 급여 초안을 만들 수 없습니다")
    terms = derived["employment"]
    wage_type = str(terms.get("wage_type") or "")
    # 프리랜서는 wage_type=case_fee 이고 산정 기준은 fee_basis 에 있다(옛 hourly 계약은 읽을 때 시급으로 해석).
    fee_basis = freelancer_fee_basis(terms.get("contract_type"), wage_type, terms.get("fee_basis"))
    if fee_basis:
        wage_type = fee_basis
    rate = int(terms.get("wage") or 0)
    if wage_type not in PAYROLL_ATTENDANCE_WAGE_TYPES:
        raise HTTPException(status_code=400, detail="근태 기반 초안은 시급제·일급제 계약만 만들 수 있습니다")
    if rate <= 0:
        raise HTTPException(status_code=409, detail="계약서에 단가가 없어 급여 초안을 만들 수 없습니다")

    if not _payroll_month_confirmed(tenant, business_id, month):
        raise HTTPException(409, f'{month} 근태가 확정되지 않았습니다. 근태현황에서 월 확정 후 급여 초안을 만드십시오')

    pending = _payroll_pending_request_counts(business_id, email, month)
    pending_new, pending_fix = int(pending.get("new_entry", 0)), int(pending.get("correction", 0))
    if pending_new + pending_fix > 0:
        raise HTTPException(
            status_code=409,
            detail=f"처리되지 않은 근무·정정 신청 {pending_new + pending_fix}건(근무 신청 {pending_new}건, 정정 {pending_fix}건)이 있어 "
                   "급여 초안을 만들 수 없습니다. 근태현황에서 반영 또는 반려하십시오",
        )

    attendance = [row for row in _payroll_attendance_rows(business_id, email, month, tenant)
                  if employee_work_date_allowed(employee, row.get("work_date", ""))]
    # 대표가 결근으로 지정한 날은 그날의 모든 기록을 급여에서 뺀다.
    attendance_all = attendance
    attendance = _payroll_without_absent_days(attendance)
    incomplete = [row for row in attendance if checkout_missing(row)]
    if incomplete:
        raise HTTPException(status_code=409, detail=f"퇴근 확인이 필요한 근태 {len(incomplete)}건이 남아 있어 급여 초안을 만들 수 없습니다")
    unconfirmed = [row for row in attendance if str(row.get("status") or "").strip().lower() not in {"approved", "rejected"}]
    if unconfirmed:
        raise HTTPException(status_code=409, detail=f"확정되지 않은 근태 {len(unconfirmed)}건이 남아 있어 급여 초안을 만들 수 없습니다")
    default_rows = _payroll_default_present_rows(business_id, email, month, employee, attendance_all)
    worked = _payroll_worked_rows(attendance, default_rows)
    if not worked:
        raise HTTPException(status_code=409, detail="확정된 근태가 없어 급여 초안을 만들 수 없습니다")
    real_worked = [row for row in worked if not row.get("default_present")]

    minutes = sum(int(row["worked_minutes"]) for row in worked)
    days = len({str(row.get("work_date")) for row in worked})
    gross = (minutes * rate + 30) // 60 if wage_type == "hourly" else days * rate
    basis = {
        "source": "yeoljeong_attendance_records",
        "wage_type": wage_type,
        "rate": rate,
        "approved_minutes": minutes,
        "approved_days": days,
        "record_ids": [str(row.get("id")) for row in real_worked],
        "default_present_days": len(default_rows),
        "default_present_dates": sorted(str(row["work_date"]) for row in default_rows),
        "rate_mismatch_records": sum(1 for row in real_worked if wage_type == "hourly" and int(row.get("hourly_wage") or 0) not in (0, rate)),
        "generated_at": _now(),
    }
    existing = [
        row for row in _read_hr("payroll_statements", user)
        if str(row.get("payroll_month") or "") == month
        and str(row.get("employee_email") or "").strip().lower() == email
        and _row_in_business(row, business_id)
        and not row.get("superseded_by")
    ]
    if any(_payroll_state(row) in PAYROLL_LOCKED_STATUSES for row in existing):
        raise HTTPException(status_code=409, detail="이미 확정된 급여명세가 있습니다. 정정은 해당 명세를 수정해 새 버전으로 작성하십시오")
    draft = next((row for row in existing if _payroll_state(row) in PAYROLL_EDITABLE_STATUSES), None)
    freelancer_hourly = bool(fee_basis)
    # 기존 초안의 전월 정산 회수분은 빼고 시작한다. 정산 항목은 저장 경로가 다시 계산해 붙인다.
    draft_other_base = max(int((draft or {}).get("other_deduction") or 0) - sum(
        int(item.get("amount") or 0) for item in ((draft or {}).get("deduction_items") or []) if _is_settlement_item(item)), 0)
    request = {
        "id": draft["id"] if draft else "",
        "employee_request_id": str(employee.get("id") or ""),
        "employee_email": email,
        "employee_name": str(employee.get("name") or ""),
        "business_id": business_id,
        "branch": str(employee.get("branch") or ""),
        "payroll_month": month,
        "pay_date": str((draft or {}).get("pay_date") or ""),
        "gross_pay": gross,
        "taxable_pay": gross,
        "non_tax_meal_allowance": 0,
        "tax_withholding": int((draft or {}).get("tax_withholding") or 0),
        "insurance_deduction": int((draft or {}).get("insurance_deduction") or 0),
        "other_deduction": draft_other_base,
        "memo": str((draft or {}).get("memo") or ""),
        "pay_items": [{
            "code": "base", "label": "기본급", "amount": gross,
            "calc_note": _hourly_note(rate, minutes) if wage_type == "hourly"
            else f"일급 {rate:,}원 × 근로 {days}일",
            **({"calc": _hourly_calc(rate, minutes)} if wage_type == "hourly" else {}),
        }],
        "work_summary": {"work_days": days, "work_minutes": minutes},
    }
    if freelancer_hourly:
        # 3.3% 프리랜서: 소득세 3% + 지방소득세 0.3%(각 10원 미만 절사), 4대보험 0. 총지급액이 바뀌므로 항상 재계산한다.
        from app.services.yeoljeong_payroll_pdf import freelancer_withholding

        tax = freelancer_withholding(gross)
        request["employment_tax_type"] = "freelancer_33"
        request["non_tax_meal_allowance"] = 0
        request["tax_withholding"] = tax["total"]
        request["insurance_deduction"] = 0
        request["pay_items"] = [{
            "code": "other", "label": FREELANCER_PAY_ITEM_LABELS[wage_type], "amount": gross,
            "calc_note": (_hourly_note(rate, minutes, True) if wage_type == "hourly"
                          else f"용역비(일급 {rate:,}원 × 승인 {days}일)"),
            **({"calc": _hourly_calc(rate, minutes)} if wage_type == "hourly" else {}),
        }]
        # 기존 초안의 기타 공제(code=other)는 금액·항목 모두 유지해야 항목 합계와 other_deduction 이 일치한다.
        other_items = [dict(item) for item in ((draft or {}).get("deduction_items") or [])
                       if isinstance(item, dict) and str(item.get("code") or "") == "other" and not _is_settlement_item(item)]
        other_total = draft_other_base
        if not other_items and other_total > 0:
            other_items = [{"code": "other", "label": "기타 공제", "amount": other_total}]
        request["deduction_items"] = [
            {"code": "income_tax", "label": "사업소득세(3%)", "amount": tax["income_tax"]},
            {"code": "local_income_tax", "label": "지방소득세(0.3%)", "amount": tax["local_income_tax"]},
            *other_items,
        ]
    elif (draft or {}).get("deduction_items"):
        request["deduction_items"] = _strip_settlement_items(draft["deduction_items"])
    saved, _ = _payroll_locked(email, lambda: _save_payroll_record(request, user, server_fields={"attendance_basis": basis}))
    _audit_payroll(user, saved, "payroll.draft_from_attendance", {
        "approved_minutes": minutes, "approved_days": days, "rate": rate, "gross_pay": gross, "wage_type": wage_type,
    })
    return saved


_WORK_PATTERN_TIME_RE = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


def _normalize_work_pattern(payload: dict[str, Any]) -> dict[str, Any]:
    """직원별 예정 근무 요일(월=0 … 일=6)과 선택 시간대. 계약서 본문에는 쓰지 않는다."""
    raw_days = payload.get("weekdays")
    if raw_days is None:
        raw_days = []
    if not isinstance(raw_days, list) or len(raw_days) > 7:
        raise HTTPException(status_code=400, detail="근무 요일은 월요일 0부터 일요일 6까지의 목록이어야 합니다")
    days: set[int] = set()
    for day in raw_days:
        if isinstance(day, bool) or not isinstance(day, int) or day not in range(7):
            raise HTTPException(status_code=400, detail="근무 요일은 월요일 0부터 일요일 6까지의 정수여야 합니다")
        days.add(day)
    start = str(payload.get("start_time") or "").strip()
    end = str(payload.get("end_time") or "").strip()
    if bool(start) != bool(end):
        raise HTTPException(status_code=400, detail="예정 시간대는 시작 시각과 종료 시각을 함께 입력하십시오")
    if start and not (_WORK_PATTERN_TIME_RE.fullmatch(start) and _WORK_PATTERN_TIME_RE.fullmatch(end)):
        raise HTTPException(status_code=400, detail="예정 시간대는 HH:MM 형식이어야 합니다")
    if not days and start:
        raise HTTPException(status_code=400, detail="근무 요일을 먼저 선택하십시오")
    return {"weekdays": sorted(days), "start_time": start, "end_time": end}


def set_employee_work_pattern(request_id: str, payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """근태설정: 직원별 근무 요일·예정 시간대 저장(관리자만). 서명한 계약서는 건드리지 않는다."""
    pattern = _normalize_work_pattern(payload)
    employee = _employee_for_admin_or_403(request_id, user, detail="근무 요일 설정 권한이 없습니다")
    email = str(employee.get("email") or "").strip().lower()

    def save():
        rows = _read_hr("employee_join_requests", user)
        current = _find(rows, str(employee.get("id") or "")) or employee
        before = current.get("work_pattern") or {}
        now = _now()
        stored = {**pattern, "updated_at": now, "updated_by": _email(user)}
        _write_hr_record("employee_join_requests", {**current, "work_pattern": stored, "updated_at": now}, user)
        _append_employment_audit(
            tenant_id=str(current.get("tenant_id") or ""), business_id=_record_business_id(current), actor=_email(user),
            action="attendance.work_pattern_set", resource_type=EMPLOYMENT_AUDIT_RESOURCE,
            resource_id=str(current.get("id") or ""),
            details={"before": {k: before.get(k) for k in ("weekdays", "start_time", "end_time")}, "after": pattern},
        )
        return stored

    stored = _serialized_employee_write(email, save) if email else save()
    derived = _derive_current_employment(
        _read_hr("contracts", user), employee_email=email, employee_request_id=str(employee.get("id") or ""),
        business_id=_record_business_id(employee),
    )
    terms = (derived or {}).get("employment") or {}
    return {"work_pattern": stored,
            "labor_risk_notice": freelancer_labor_risk_notice(terms.get("contract_type"), terms.get("wage_type"), terms.get("fee_basis"), stored)}


def get_employee_work_pattern(request_id: str, user: dict[str, Any]) -> dict[str, Any]:
    employee = _employee_for_admin_or_403(request_id, user, detail="근무 요일 조회 권한이 없습니다")
    email = str(employee.get("email") or "").strip().lower()
    pattern = employee.get("work_pattern") or {"weekdays": [], "start_time": "", "end_time": ""}
    derived = _derive_current_employment(
        _read_hr("contracts", user), employee_email=email, employee_request_id=str(employee.get("id") or ""),
        business_id=_record_business_id(employee),
    )
    terms = (derived or {}).get("employment") or {}
    return {"work_pattern": pattern,
            "labor_risk_notice": freelancer_labor_risk_notice(terms.get("contract_type"), terms.get("wage_type"), terms.get("fee_basis"), pattern)}


def employee_work_pattern_gaps(request_id: str, month: str, user: dict[str, Any]) -> dict[str, Any]:
    """예정 근무일 중 출근 기록이 없는 날(오늘 이전만). 급여 산정에는 쓰지 않고 근태 화면 표시용이다."""
    employee = _employee_for_admin_or_403(request_id, user, detail="근무 요일 조회 권한이 없습니다")
    today = datetime.now(KST).date()
    target = _normalize_payroll_month({"payroll_month": month}) if str(month or "").strip() else today.strftime("%Y-%m")
    if not target:
        raise HTTPException(status_code=400, detail="payroll_month(YYYY-MM)가 필요합니다")
    pattern = employee.get("work_pattern") or {}
    weekdays = {int(day) for day in (pattern.get("weekdays") or [])}
    first = date.fromisoformat(target + "-01")
    last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    result: dict[str, Any] = {"month": target, "weekdays": sorted(weekdays), "start_time": pattern.get("start_time") or "",
                              "end_time": pattern.get("end_time") or "", "scheduled_days": [], "missing_days": []}
    if not weekdays:
        return result
    email = str(employee.get("email") or "").strip().lower()
    business_id = _record_business_id(employee)
    derived = _derive_current_employment(
        _read_hr("contracts", user), employee_email=email, employee_request_id=str(employee.get("id") or ""),
        business_id=business_id, payroll_month=target,
    )
    terms = (derived or {}).get("employment") or {}
    lower, upper = first, min(last, today - timedelta(days=1))
    for key, clip in (("start_date", "lower"), ("end_date", "upper")):
        try:
            bound = date.fromisoformat(str(terms.get(key) or ""))
        except ValueError:
            continue
        lower, upper = (max(lower, bound), upper) if clip == "lower" else (lower, min(upper, bound))
    scheduled = [(lower + timedelta(days=i)).isoformat() for i in range(max((upper - lower).days + 1, 0))
                 if (lower + timedelta(days=i)).weekday() in weekdays]
    attended = {str(row.get("work_date"))[:10] for row in _payroll_attendance_rows(business_id, email, target, _tenant_id(user))
                if row.get("check_in_at") and str(row.get("status") or "").strip().lower() != "rejected"}
    result["scheduled_days"] = scheduled
    result["missing_days"] = [day for day in scheduled if day not in attended]
    return result


def _payroll_delivery_consent_ok(employee: dict[str, Any] | None) -> bool:
    consent = (employee or {}).get("payroll_delivery_consent")
    return (
        isinstance(consent, dict)
        and consent.get("agreed") is True
        and consent.get("version") == PAYROLL_DELIVERY_CONSENT_VERSION
        and not consent.get("revoked_at")
    )


def record_payroll_delivery_consent(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """직원 본인이 전자 급여명세 수신에 동의(또는 철회)한다. 발송 게이트가 읽는 유일한 동의 근거다."""
    _tenant_id(user)
    email = _email(user)
    employee = _find_employee_record(user, employee_email=email) if email else None
    if not employee:
        raise HTTPException(status_code=404, detail="승인된 직원 정보를 찾을 수 없습니다")
    if payload.get("consent_version") != PAYROLL_DELIVERY_CONSENT_VERSION:
        raise HTTPException(status_code=400, detail="수신 동의 문구를 새로 확인하십시오")
    now = _now()
    agreed = payload.get("agree") is True
    consent = (
        {"agreed": True, "version": PAYROLL_DELIVERY_CONSENT_VERSION, "agreed_at": now, "revoked_at": ""}
        if agreed
        else {**(employee.get("payroll_delivery_consent") or {}), "agreed": False, "revoked_at": now}
    )
    updated = {**employee, "payroll_delivery_consent": consent, "updated_at": now}
    _write_hr_record("employee_join_requests", updated, user)
    _append_employment_audit(
        tenant_id=str(updated.get("tenant_id") or ""),
        business_id=str(updated.get("business_id") or ""),
        actor=email,
        action="payroll.delivery_consent_agreed" if agreed else "payroll.delivery_consent_revoked",
        resource_type=EMPLOYMENT_AUDIT_RESOURCE,
        resource_id=str(updated.get("id") or ""),
        details={"version": PAYROLL_DELIVERY_CONSENT_VERSION},
    )
    return {"agreed": agreed, "version": PAYROLL_DELIVERY_CONSENT_VERSION}


def _send_payroll_notice(statement: dict[str, Any], pdf_sha256: str) -> dict[str, Any]:
    """직원에게 명세 도착을 알린다. 사내 알림센터만 쓴다 — SMS·알림톡 같은 외부 채널은 이 경로에 없다."""
    email = str(statement.get("employee_email") or "").strip().lower()
    masked = _mask_email(email)
    try:
        from app.services import yeoljeong_ops_service

        _run_coroutine(yeoljeong_ops_service.create_notification(
            business_id=str(statement.get("business_id") or ""),
            target_user=email,
            notification_type="payroll_statement_ready",
            title=f"{statement.get('payroll_month') or ''} 급여명세서가 도착했습니다",
            body="급여명세 화면에서 확인하십시오.",
            reference_type="payroll_statement",
            reference_id=str(statement.get("id") or ""),
        ))
        return {"channel": "inapp", "status": "sent", "target_masked": masked, "error_detail": ""}
    except Exception as exc:  # noqa: BLE001 — 실패는 발송 이력에 남기고 호출자에게는 상태로 돌려준다
        logger.warning("payroll notice failed: statement=%s err=%s", statement.get("id"), type(exc).__name__)
        return {"channel": "inapp", "status": "failed", "target_masked": masked, "error_detail": f"{type(exc).__name__}: {exc}"[:300]}


def deliver_payroll(statement_id: str, user: dict[str, Any], *, resend: bool = False) -> dict[str, Any]:
    """확정 이상 명세를 직원에게 교부한다. 직원 수신 동의가 있어야 하고, 명세 버전당 최초 발송은 1회만 나간다."""
    _, row = _admin_payroll_row(statement_id, user, action_label="발송")
    return _payroll_locked(_payroll_lock_email(row), lambda: _deliver_payroll_unlocked(statement_id, user, resend=resend))


def _deliver_payroll_unlocked(statement_id: str, user: dict[str, Any], *, resend: bool) -> dict[str, Any]:
    from app.services.yeoljeong_payroll_pdf import PayrollPdfError, payroll_totals, render_payroll_statement_pdf

    with _PAYROLL_DELIVERY_LOCK:
        _, row = _admin_payroll_row(statement_id, user, action_label="발송")
        if _payroll_state(row) not in PAYROLL_LOCKED_STATUSES:
            raise HTTPException(status_code=409, detail="확정된 급여명세만 발송할 수 있습니다")
        if row.get("superseded_by"):
            raise HTTPException(status_code=409, detail="새 버전으로 대체된 명세는 발송할 수 없습니다")
        ensure_payroll_deliverable(row)
        employee = _find_employee_record(user, employee_email=str(row.get("employee_email") or ""))
        if not _payroll_delivery_consent_ok(employee):
            raise HTTPException(status_code=409, detail="직원의 전자 급여명세 수신 동의가 없어 발송할 수 없습니다")
        if not payroll_totals(row)["consistent"]:
            raise HTTPException(status_code=409, detail="실수령액이 총지급액-공제 합계와 달라 발송할 수 없습니다")

        deliveries = [dict(item) for item in (row.get("deliveries") or []) if isinstance(item, dict)]
        sent = [item for item in deliveries if item.get("status") == "sent"]
        version = int(row.get("version") or 1)
        initial_key = f"payroll:{row['id']}:v{version}:initial"
        if resend:
            if not any(item.get("idempotency_key") == initial_key for item in sent):
                raise HTTPException(status_code=409, detail="최초 발송 전에는 재발송할 수 없습니다")
            key, kind = f"payroll:{row['id']}:v{version}:resend:{len(sent)}", "resend"
        else:
            duplicate = next((item for item in sent if item.get("idempotency_key") == initial_key), None)
            if duplicate:
                return {"status": "duplicate", "duplicate": True, "delivery": duplicate, "delivery_count": len(sent)}
            key, kind = initial_key, "initial"
        try:
            pdf = render_payroll_statement_pdf(_payroll_for_pdf(row, user))
        except PayrollPdfError as exc:
            raise HTTPException(status_code=503, detail=f"급여명세 PDF 를 만들 수 없습니다: {exc}") from None
        digest = hashlib.sha256(pdf).hexdigest()
        result = _send_payroll_notice(row, digest)
        entry = {
            "idempotency_key": key,
            "kind": kind,
            "channel": result.get("channel", ""),
            "status": result.get("status", "failed"),
            "target_masked": result.get("target_masked", ""),
            "error_detail": result.get("error_detail", ""),
            "pdf_sha256": digest,
            "net_pay": payroll_totals(row)["net_pay"],
            "version": version,
            "sent_by": _email(user),
            "at": _now(),
        }
        updated = {**row, "deliveries": deliveries + [entry], "updated_at": entry["at"]}
        _write_hr_record("payroll_statements", updated, user)
        _audit_payroll(user, updated, "payroll.delivered" if entry["status"] == "sent" else "payroll.delivery_failed", {
            "kind": kind, "idempotency_key": key, "channel": entry["channel"], "pdf_sha256": digest,
        })
        return {"status": entry["status"], "duplicate": False, "delivery": entry, "delivery_count": len(sent) + (entry["status"] == "sent")}


def _payroll_for_pdf(row: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """저장 시점 근로자 식별이 없는 과거 명세는 직원 기록에서 사원번호·생년월일을 보충한다. 명세에 있는 값이 우선한다."""
    if row.get("employee_no") and row.get("employee_birth_date") and row.get("resident_no_masked"):
        return row
    try:
        employee = _find_employee_record(
            user, employee_email=str(row.get("employee_email") or ""), employee_request_id=str(row.get("employee_request_id") or "")
        )
    except HTTPException:
        employee = None
    if employee and _record_business_id(row) and _record_business_id(employee) != _record_business_id(row):
        employee = None
    supplement = _payroll_employee_identity(employee)
    return {**supplement, **{key: value for key, value in row.items() if not (key in supplement and _payroll_value_missing(value))}}


def payroll_pdf_for_download(statement_id: str, user: dict[str, Any]) -> tuple[bytes, str]:
    """관리자는 테넌트 내 확정 이상 명세, 직원은 본인 확정 이상 명세만. 숫자는 화면과 같은 payroll_totals 에서 나온다."""
    from app.services.yeoljeong_payroll_pdf import PayrollPdfError, render_payroll_statement_pdf

    rows = _filter_user(_read_hr("payroll_statements", user), user, "employee_email")
    row = _find(rows, statement_id)
    if not row or _payroll_state(row) not in PAYROLL_LOCKED_STATUSES:
        raise HTTPException(status_code=404, detail="급여내역서를 찾을 수 없습니다")
    try:
        data = render_payroll_statement_pdf(_payroll_for_pdf(row, user))
    except PayrollPdfError as exc:
        raise HTTPException(status_code=503, detail=f"급여명세 PDF 를 만들 수 없습니다: {exc}") from None
    return data, f"payroll-{row.get('payroll_month') or 'statement'}-v{int(row.get('version') or 1)}.pdf"


def _decode_csv(content: bytes) -> str:
    for encoding in ("utf-8-sig", "cp949", "euc-kr"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise HTTPException(status_code=400, detail="CSV 문자 인코딩을 확인할 수 없습니다")


def _csv_delimiter(text: str) -> str:
    sample_lines = [line for line in text.splitlines()[:30] if line.strip()]
    counts = {delimiter: max((line.count(delimiter) for line in sample_lines), default=0) for delimiter in (",", "\t", ";")}
    return max(counts, key=counts.get)


def _first_present(row: dict[str, str], *keys: str) -> str:
    for key in keys:
        value = row.get(key)
        if value not in (None, ""):
            return value
    return ""


def _amount(value: Any) -> int:
    cleaned = re.sub(r"[^0-9.-]", "", str(value or ""))
    if cleaned in {"", "-", ".", "-."}:
        return 0
    try:
        return int(round(float(cleaned)))
    except ValueError:
        return 0


def _transaction_date(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    normalized = text.replace("/", "-").replace(".", "-")
    normalized = re.sub(r"\s+", " ", normalized)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(normalized, fmt)
            return parsed.strftime("%Y-%m-%d %H:%M:%S") if "%H" in fmt else parsed.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return text


def _transaction_category(text: str) -> str:
    lowered = str(text or "").lower()
    for category, keywords in DEFAULT_CATEGORY_RULES:
        if any(keyword.lower() in lowered for keyword in keywords):
            return category
    return "미분류"


def list_transactions() -> list[dict[str, Any]]:
    return sorted(_read("transactions"), key=lambda row: str(row.get("transaction_date") or ""), reverse=True)


def list_transactions_for_user(user: dict[str, Any]) -> list[dict[str, Any]]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="거래 원장 조회 권한이 없습니다")
    return list_transactions()


def create_transaction(payload: dict[str, Any]) -> dict[str, Any]:
    rows = _read("transactions")
    now = _now()
    record = {
        **payload,
        "id": str(payload.get("id") or uuid4()),
        "transaction_date": _transaction_date(payload.get("transaction_date")),
        "amount": _amount(payload.get("amount")),
        "created_at": payload.get("created_at") or now,
        "updated_at": now,
    }
    rows.insert(0, record)
    _write("transactions", rows)
    return record


def import_file(
    filename: str,
    content: bytes,
    source_type: str,
    *,
    business_id: str = "",
    branch: str = "",
    service: str = "",
    source_account_id: str = "",
) -> dict[str, Any]:
    normalized_source = str(source_type or "other").strip().lower()
    if normalized_source not in {"bank", "card", "other"}:
        raise HTTPException(status_code=400, detail="source_type은 bank, card, other 중 하나여야 합니다")
    normalized_business = str(business_id or "").strip()
    normalized_branch = BRANCH_ALIASES.get(str(branch or "").strip(), str(branch or "").strip())
    normalized_service = str(service or "").strip()
    decoded = _decode_csv(content)
    reader = csv.DictReader(decoded.splitlines(), delimiter=_csv_delimiter(decoded))
    existing = _read("transactions")
    existing_ids = {str(row.get("id") or "") for row in existing}
    imported: list[dict[str, Any]] = []
    duplicate_rows = 0
    now = _now()
    for source_row in reader:
        raw = {str(key or "").strip(): str(value or "").strip() for key, value in source_row.items()}
        if not any(raw.values()):
            continue
        fingerprint = json.dumps(
            {
                "source_type": normalized_source,
                "service": normalized_service,
                "business_id": normalized_business,
                "branch": normalized_branch,
                "row": raw,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        record_id = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()
        if record_id in existing_ids:
            duplicate_rows += 1
            continue
        incoming = _amount(_first_present(raw, "입금액", "입금", "입금금액", "맡기신금액", "받으신금액"))
        outgoing = _amount(_first_present(raw, "출금액", "출금", "출금금액", "찾으신금액", "지급금액"))
        amount = incoming or outgoing or _amount(
            raw.get("합계금액") or raw.get("결제금액") or raw.get("거래금액") or raw.get("금액")
        )
        direction = "income" if incoming > 0 else "expense"
        description = (
            raw.get("상품명")
            or raw.get("적요")
            or raw.get("거래내용")
            or raw.get("내용")
            or raw.get("기재내용")
            or raw.get("보낸분/받는분")
            or raw.get("보낸분")
            or raw.get("받는분")
            or raw.get("거래처")
            or raw.get("판매자상호")
            or ""
        )
        transaction_datetime = (
            raw.get("거래일시")
            or " ".join(
                item
                for item in (raw.get("거래일자") or raw.get("거래일") or raw.get("일자") or "", raw.get("거래시간") or "")
                if item
            )
        )
        searchable = " ".join([description, *raw.values()])
        record = {
            "id": record_id,
            "source_type": normalized_source,
            "service": normalized_service,
            "business_id": normalized_business,
            "branch": normalized_branch,
            "source_account_id": str(source_account_id or ""),
            "source_file": Path(filename or "upload.csv").name,
            "transaction_date": _transaction_date(transaction_datetime),
            "description": description,
            "amount": amount,
            "direction": direction,
            "category": _transaction_category(searchable),
            "approval_number": raw.get("승인번호") or "",
            "order_number": raw.get("주문번호") or "",
            "account_name": raw.get("계좌명") or raw.get("계좌번호") or raw.get("계좌") or "",
            "created_at": now,
            "updated_at": now,
        }
        imported.append(record)
        existing_ids.add(record_id)
    if imported:
        _write("transactions", imported + existing)
    return {
        "import": {
            "filename": Path(filename or "upload.csv").name,
            "source_type": normalized_source,
            "imported_rows": len(imported),
            "duplicate_rows": duplicate_rows,
        },
        "rows": imported,
    }


def list_accounts(user: dict[str, Any], business_id: str | None = None) -> list[dict[str, Any]]:
    if not _is_admin(user):
        return []
    rows = _read("platform_accounts")
    changed = _migrate_platform_account_secrets(rows)
    changed = bool(_hydrate_delivery_account_passwords_from_agent_vault(rows)) or changed
    now = _now()
    for row in rows:
        public_status = _public_platform_account_status(row)
        raw_sync_status = str(row.get("last_sync_status") or row.get("portal_status") or "").strip()
        if raw_sync_status == "running" and public_status != "running":
            row["last_sync_status"] = public_status
            row["portal_status"] = public_status
            row["portal_message"] = (
                row.get("portal_message")
                or "이전 연동 실행이 완료 응답 없이 종료되어 연결 상태 확인이 필요합니다."
            )
            row["updated_at"] = now
            changed = True
    if changed:
        _write("platform_accounts", rows)
    result = []
    for row in rows:
        row_business = str(row.get("business_id") or "")
        if business_id and row_business != business_id:
            continue
        item = {k: v for k, v in row.items() if k not in _ACCOUNT_SECRET_FIELDS}
        item["branch"] = BRANCH_ALIASES.get(str(item.get("branch") or ""), str(item.get("branch") or ""))
        item["password_masked"] = "********" if _has_account_secret(row) else ""
        item["status"] = _public_platform_account_status(row)
        item["credential_requirements"] = _missing_connector_requirements(row)
        result.append(item)
    return result


async def _db_contract_rrn_settings(conn: Any) -> dict[str, Any]:
    value = await conn.fetchval("SELECT data->'contract_show_full_rrn' FROM yeoljeong_settings WHERE scope = 'ui'")
    return _jsonb_object(value)


async def _db_contract_show_full_rrn(business_id: str, tenant_id: str = "") -> bool:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        flags = await _db_contract_rrn_settings(conn)
        key = f"{tenant_id}:{business_id}"
        if key in flags:
            return flags[key] is True
        return flags.get(business_id, True) is True  # 예전 키(business_id 만) 하위 호환
    finally:
        await conn.close()


def _contract_show_full_rrn(business_id: str, user: dict[str, Any]) -> bool:
    if _db_available():
        return _run_db(_db_contract_show_full_rrn(business_id, _tenant_id(user))) is True
    return _read_json_object("contract_rrn_settings").get(f"{_tenant_id(user)}:{business_id}", True) is True


async def _db_set_contract_rrn_setting(business_id: str, enabled: bool, actor: str, tenant_id: str = "") -> bool:
    import asyncpg

    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        await conn.execute(
            """INSERT INTO yeoljeong_settings (scope, data, updated_by)
               VALUES ('ui', jsonb_build_object('contract_show_full_rrn', jsonb_build_object($1::text, $2::boolean)), $3)
               ON CONFLICT (scope) DO UPDATE
                  SET data = jsonb_set(yeoljeong_settings.data, '{contract_show_full_rrn}',
                                       COALESCE(yeoljeong_settings.data->'contract_show_full_rrn', '{}'::jsonb)
                                       || jsonb_build_object($1::text, $2::boolean)),
                      updated_by = EXCLUDED.updated_by,
                      updated_at = NOW()""",
            f"{tenant_id}:{business_id}", enabled, actor,
        )
        return True
    finally:
        await conn.close()


def set_contract_rrn_setting(business_id: str, enabled: bool, user: dict[str, Any]) -> dict[str, bool]:
    if not _is_admin(user):
        raise HTTPException(403, "사업장의 계약서 설정에 접근할 수 없습니다")
    business_id = _require_business_for_tenant(business_id, user)
    _require_onboarding_business_scope({"business_id": business_id, "tenant_id": _tenant_id(user)}, user)
    if _db_available():
        if not _run_db(_db_set_contract_rrn_setting(business_id, enabled, _email(user), _tenant_id(user))):
            raise HTTPException(503, "사업장의 계약서 설정을 저장할 수 없습니다")
    else:
        def write():
            settings = _read_json_object("contract_rrn_settings")
            settings[f"{_tenant_id(user)}:{business_id}"] = enabled
            _write_json_object("contract_rrn_settings", settings)

        _serialized_employee_write(_email(user), write)
    return {"contract_show_full_rrn": enabled}


def _settings_rrn_tenant_id(user: dict[str, Any]) -> str:
    """설정 조회용 테넌트 — 계약 적용과 같은 _tenant_id 판정. 활성 멤버십이 없으면 조회는 막지 않고 테넌트 키만 비운다."""
    try:
        return _tenant_id(user)
    except HTTPException:
        return ""


def get_settings(user: dict[str, Any]) -> dict[str, Any]:
    data = _read_json_object("settings")
    ui_settings = data.get("ui_settings")
    if not isinstance(ui_settings, dict):
        ui_settings = {}
    ui_settings = _canonicalize_ui_settings(ui_settings)
    rrn_settings = _read_json_object("contract_rrn_settings")
    rrn_tenant = _settings_rrn_tenant_id(user)
    for item in ui_settings["businesses"]:
        item["contract_show_full_rrn"] = rrn_settings.get(f"{rrn_tenant}:{item['id']}", True) is True
    return {
        "settings": ui_settings,
        "meta": {
            "updated_at": data.get("ui_settings_updated_at") or "",
            "updated_by": data.get("ui_settings_updated_by") or "",
            "source": "server-file",
        },
    }


def save_settings(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="기초설정 저장 권한이 없습니다")
    settings = payload.get("settings") if isinstance(payload, dict) else payload
    if not isinstance(settings, dict):
        raise HTTPException(status_code=400, detail="settings 객체가 필요합니다")
    allowed = {"businesses", "branches", "accounts", "staff", "integrations"}
    raw = {
        key: value
        for key, value in settings.items()
        if key in allowed and isinstance(value, list)
    }
    data = _read_json_object("settings")
    cleaned = _canonicalize_ui_settings(raw)
    now = _now()
    data["ui_settings"] = cleaned
    data["ui_settings_updated_at"] = now
    data["ui_settings_updated_by"] = _email(user)
    _write_json_object("settings", data)
    return {"settings": cleaned, "meta": {"updated_at": now, "updated_by": _email(user), "source": "server-file"}}


async def get_settings_persisted(user: dict[str, Any]) -> dict[str, Any]:
    pool = _get_pool_or_none()
    if pool is None:
        return get_settings(user)
    try:
        async with pool.acquire() as conn:
            ready = await conn.fetchval("SELECT to_regclass('public.yeoljeong_businesses') IS NOT NULL")
            if not ready:
                return get_settings(user)
            business_rows = await conn.fetch(
                """
                SELECT id, entity_type, name, registration_no, representative, tax_type,
                       opened_at, address, memo,
                       to_jsonb(yeoljeong_businesses)->>'trade_name' AS trade_name
                  FROM yeoljeong_businesses
                 WHERE deleted_at IS NULL
                 ORDER BY sort_order, id
                """
            )
            branch_rows = await conn.fetch(
                """
                SELECT id, business_id, name, status, phone, address
                  FROM yeoljeong_branches
                 WHERE deleted_at IS NULL
                 ORDER BY sort_order, id
                """
            )
            extra_row = await conn.fetchrow(
                "SELECT data, updated_at, updated_by FROM yeoljeong_settings WHERE scope = 'ui'"
            )
        extra = _jsonb_object(extra_row["data"]) if extra_row else {}
        stored_modes = extra.get("workplace_modes") if isinstance(extra.get("workplace_modes"), dict) else {}
        rrn_flags = extra.get("contract_show_full_rrn")
        rrn_flags = rrn_flags if isinstance(rrn_flags, dict) else {}
        rrn_tenant = _settings_rrn_tenant_id(user)
        settings = {
            "businesses": [
                {
                    "contract_show_full_rrn": rrn_flags.get(f"{rrn_tenant}:{row['id']}", rrn_flags.get(row["id"], True)) is True,
                    "workplaceMode": _clean_workplace_mode(stored_modes.get(row["id"])),
                    "id": row["id"],
                    "entityType": row["entity_type"],
                    "name": row["name"],
                    "registrationNo": row["registration_no"],
                    "representative": row["representative"],
                    "taxType": row["tax_type"],
                    "openedAt": row["opened_at"] or "",
                    "address": row["address"] or "",
                    "memo": row["memo"] or "",
                    "tradeName": row.get("trade_name") or "",
                }
                for row in business_rows
            ],
            "branches": [
                {
                    "id": row["id"],
                    "businessId": row["business_id"],
                    "name": row["name"],
                    "status": row["status"],
                    "phone": row["phone"] or "",
                    "address": row["address"] or "",
                }
                for row in branch_rows
            ],
            "accounts": extra.get("accounts") if isinstance(extra.get("accounts"), list) else [],
            "staff": extra.get("staff") if isinstance(extra.get("staff"), list) else [],
            "integrations": extra.get("integrations") if isinstance(extra.get("integrations"), list) else [],
        }
        return {
            "settings": _canonicalize_ui_settings(settings),
            "meta": {
                "updated_at": extra_row["updated_at"].isoformat(timespec="seconds") if extra_row and extra_row["updated_at"] else "",
                "updated_by": extra_row["updated_by"] if extra_row else "",
                "source": "database",
            },
        }
    except Exception:
        return get_settings(user)


async def save_settings_persisted(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    file_result = save_settings(payload, user)
    pool = _get_pool_or_none()
    if pool is None:
        return file_result
    settings = file_result["settings"]
    raw_settings = payload.get("settings") if isinstance(payload, dict) else payload
    raw_businesses = raw_settings.get("businesses") if isinstance(raw_settings, dict) else None
    payload_businesses = [
        {"id": str(item.get("id") or ""), **({"workplaceMode": item["workplaceMode"]} if "workplaceMode" in item else {})}
        for item in (raw_businesses if isinstance(raw_businesses, list) else [])
        if isinstance(item, dict)
    ]
    now = _now()
    updated_by = _email(user)
    try:
        async with pool.acquire() as conn:
            ready = await conn.fetchval("SELECT to_regclass('public.yeoljeong_businesses') IS NOT NULL")
            if not ready:
                return file_result
            async with conn.transaction():
                for sort_order, item in enumerate(settings["businesses"], start=1):
                    await conn.execute(
                        BUSINESS_SETTINGS_UPSERT_SQL,
                        item["id"],
                        item.get("entityType") or "individual",
                        item["name"],
                        _business_registration_value(item.get("registrationNo")),
                        _business_registration_value(item.get("representative")),
                        item.get("taxType") or "",
                        _business_registration_value(item.get("openedAt")),
                        _business_registration_value(item.get("address")),
                        item.get("memo") or "",
                        sort_order,
                        updated_by,
                    )
                for sort_order, item in enumerate(settings["branches"], start=1):
                    await conn.execute(
                        """
                        INSERT INTO yeoljeong_branches
                            (id, business_id, name, status, phone, address, sort_order, updated_by)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                        ON CONFLICT (id) DO UPDATE
                           SET business_id = EXCLUDED.business_id,
                               name = EXCLUDED.name,
                               status = EXCLUDED.status,
                               phone = EXCLUDED.phone,
                               address = EXCLUDED.address,
                               sort_order = EXCLUDED.sort_order,
                               updated_by = EXCLUDED.updated_by,
                               updated_at = NOW(),
                               deleted_at = NULL
                        """,
                        item["id"],
                        item["businessId"],
                        item["name"],
                        item.get("status") or "active",
                        item.get("phone") or "",
                        item.get("address") or "",
                        sort_order,
                        updated_by,
                    )
                business_ids = [str(item["id"]) for item in settings["businesses"]]
                branch_ids = [str(item["id"]) for item in settings["branches"]]
                await conn.execute(
                    """
                    UPDATE yeoljeong_branches
                       SET deleted_at = NOW(),
                           updated_at = NOW(),
                           updated_by = $2
                     WHERE deleted_at IS NULL
                       AND NOT (id = ANY($1::text[]))
                    """,
                    branch_ids,
                    updated_by,
                )
                await conn.execute(
                    """
                    UPDATE yeoljeong_businesses
                       SET deleted_at = NOW(),
                           updated_at = NOW(),
                           updated_by = $2
                     WHERE deleted_at IS NULL
                       AND NOT (id = ANY($1::text[]))
                    """,
                    business_ids,
                    updated_by,
                )
                # 근무 형태는 사업자 테이블에 컬럼이 없어 ui 설정 JSON 에 둔다(마이그레이션 없음).
                # 구버전 화면이 workplaceMode 키 없이 저장해도 이미 정한 값은 지우지 않는다.
                previous_modes = await _db_workplace_modes(conn)
                sent_keys = {str(item["id"]): "workplaceMode" in item for item in payload_businesses}
                workplace_modes = {}
                for item in settings["businesses"]:
                    business_key = str(item["id"])
                    mode = _clean_workplace_mode(item.get("workplaceMode"))
                    if not mode and not sent_keys.get(business_key):
                        mode = previous_modes.get(business_key, "")
                    item["workplaceMode"] = mode
                    if mode:
                        workplace_modes[business_key] = mode
                extra = {
                    "accounts": settings["accounts"],
                    "staff": settings["staff"],
                    "integrations": settings["integrations"],
                    "workplace_modes": workplace_modes,
                }
                await conn.execute(
                    """
                    INSERT INTO yeoljeong_settings (scope, data, updated_by)
                    VALUES ('ui', $1::jsonb, $2)
                    ON CONFLICT (scope) DO UPDATE
                       SET data = EXCLUDED.data ||
                                  CASE WHEN yeoljeong_settings.data ? 'contract_show_full_rrn'
                                       THEN jsonb_build_object('contract_show_full_rrn', yeoljeong_settings.data->'contract_show_full_rrn')
                                       ELSE '{}'::jsonb END,
                           updated_by = EXCLUDED.updated_by,
                           updated_at = NOW()
                    """,
                    json.dumps(extra, ensure_ascii=False),
                    updated_by,
                )
        return {"settings": settings, "meta": {"updated_at": now, "updated_by": updated_by, "source": "database"}}
    except Exception:
        return file_result


def upsert_account(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="계정 등록 권한이 없습니다")
    rows = _read("platform_accounts")
    account_id = str(payload.get("account_id") or payload.get("server_account_id") or "").strip()
    service = str(payload.get("service") or "").strip()
    username = str(payload.get("username") or "").strip()
    if not service or not username:
        raise HTTPException(status_code=400, detail="연동 서비스와 아이디가 필요합니다")
    if service not in CONNECTOR_LABELS:
        raise HTTPException(status_code=400, detail="지원하지 않는 연동 서비스입니다")
    business_id, branch = _normalize_connector_scope(service, payload.get("business_id"), payload.get("branch"))
    existing = None
    if account_id:
        existing = next((row for row in rows if str(row.get("id") or "") == account_id), None)
        if not existing:
            raise HTTPException(status_code=404, detail="수정할 연동 계정을 찾지 못했습니다")
    if existing is None:
        existing = next(
            (
                row
                for row in rows
                if row.get("service") == service
                and row.get("username") == username
                and BRANCH_ALIASES.get(str(row.get("branch") or ""), str(row.get("branch") or "")) == branch
                and str(row.get("business_id") or "") == business_id
            ),
            None,
        )
    now = _now()
    record = existing or {"id": str(uuid4()), "created_at": now}
    collection_mode = str(payload.get("collection_mode") or "browser-automation").strip()
    if service in BANK_QUICK_SERVICE_CONFIG and collection_mode in {"bank-openbanking", "browser-automation"}:
        collection_mode = "bank-quick-service"
    secret_payload = False
    for plaintext_field, encrypted_field in _ACCOUNT_SECRET_FIELD_MAP.items():
        incoming_secret = str(payload.get(plaintext_field) or "")
        if incoming_secret:
            record[encrypted_field] = _encrypt_secret(incoming_secret)
            record.pop(plaintext_field, None)
            secret_payload = True
    if not secret_payload:
        _migrate_platform_account_secrets([record])
    if service in BANK_QUICK_SERVICE_CONFIG and collection_mode == "bank-quick-service":
        required_secret_fields = [
            ("조회용 계좌번호", "account_no"),
            ("계좌비밀번호", "account_password"),
            ("사업자번호", "business_registration_no"),
        ]
        if service == "shinhan_business":
            required_secret_fields.insert(0, ("로그인 비밀번호", "password"))
        missing = [label for label, key in required_secret_fields if not _has_secret_value(record, key)]
        if missing:
            raise HTTPException(status_code=400, detail=f"은행 간편/빠른조회 필수값을 확인하십시오: {', '.join(missing)}")
    bank_quick_config = BANK_QUICK_SERVICE_CONFIG.get(service) or {}
    account_no_masked = (
        str(payload.get("account_no_masked") or "").strip()
        or _masked_digits(payload.get("account_no"))
        or str(record.get("account_no_masked") or "").strip()
    )
    business_no_masked = (
        str(payload.get("business_registration_no_masked") or "").strip()
        or _masked_digits(payload.get("business_registration_no"))
        or str(record.get("business_registration_no_masked") or "").strip()
    )
    record.update(
        {
            "service": service,
            "label": payload.get("label") or CONNECTOR_LABELS.get(service, service),
            "login_url": _normalize_bank_quick_login_url(
                service,
                payload.get("login_url") or bank_quick_config.get("login_url") or "",
            ),
            "username": username,
            "business_id": business_id,
            "branch": branch,
            "institution_code": str(payload.get("institution_code") or "").strip(),
            "account_no_masked": account_no_masked,
            "business_registration_no_masked": business_no_masked,
            "merchant_no": str(payload.get("merchant_no") or "").strip(),
            "settlement_cycle": str(payload.get("settlement_cycle") or "").strip(),
            "collection_mode": collection_mode,
            "category": str(payload.get("category") or "").strip(),
            "data_scope": str(payload.get("data_scope") or "").strip(),
            "required_proof": str(payload.get("required_proof") or "").strip(),
            "auth_owner": str(payload.get("auth_owner") or "").strip(),
            "mfa_method": str(payload.get("mfa_method") or "").strip(),
            "credential_expires_at": str(payload.get("credential_expires_at") or "").strip(),
            "fallback_auth": str(payload.get("fallback_auth") or "").strip(),
            "sync_scope": str(payload.get("sync_scope") or "").strip(),
            "permission_scope": str(payload.get("permission_scope") or "").strip(),
            "failure_fallback": str(payload.get("failure_fallback") or "").strip(),
            "status": "credential_registered",
            "last_sync_status": record.get("last_sync_status") or "not_started",
            "auto_sync": bool(payload.get("auto_sync")),
            "memo": payload.get("memo") or bank_quick_config.get("enrollment") or "",
            "updated_at": now,
        }
    )
    if not existing:
        rows.insert(0, record)
    _write("platform_accounts", rows)
    public = {k: v for k, v in record.items() if k not in _ACCOUNT_SECRET_FIELDS}
    public["password_masked"] = "********" if _has_account_secret(record) else ""
    return public


def delete_account(account_id: str, user: dict) -> None:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="외부계정 삭제 권한이 없습니다")
    k = str(account_id or "").strip()
    if not k:
        raise HTTPException(status_code=400, detail="삭제할 계정 ID가 없습니다")
    rows = _read("platform_accounts")
    if not any(str(r.get("id") or "") == k for r in rows):
        raise HTTPException(status_code=404, detail="삭제할 외부계정을 찾지 못했습니다")
    _delete("platform_accounts", k)


def list_settlements(user: dict[str, Any], business_id: str | None = None) -> list[dict[str, Any]]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="정산 원장 조회 권한이 없습니다")
    rows = _read("delivery_settlements")
    if business_id:
        rows = [row for row in rows if str(row.get("business_id") or "") == business_id]
    return rows


def list_sales(user: dict[str, Any], business_id: str | None = None) -> list[dict[str, Any]]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="매출 원장 조회 권한이 없습니다")
    rows = _read("delivery_sales")
    if business_id:
        rows = [row for row in rows if str(row.get("business_id") or "") == business_id]
    return rows


def list_reviews(user: dict[str, Any], business_id: str | None = None) -> list[dict[str, Any]]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="리뷰 원장 조회 권한이 없습니다")
    rows = _read("delivery_reviews")
    if business_id:
        rows = [row for row in rows if str(row.get("business_id") or "") == business_id]
    return rows


def list_ads(user: dict[str, Any], business_id: str | None = None) -> list[dict[str, Any]]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="광고 원장 조회 권한이 없습니다")
    rows = _read("delivery_ads")
    if business_id:
        rows = [row for row in rows if str(row.get("business_id") or "") == business_id]
    return rows


def delivery_completion_matrix(user: dict[str, Any], business_id: str | None = None) -> list[dict[str, Any]]:
    """Return completion per account/channel/ledger type."""
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="판매채널 완료 매트릭스 조회 권한이 없습니다")
    accounts = _read("platform_accounts")
    if business_id:
        accounts = [row for row in accounts if str(row.get("business_id") or "") == business_id]
    ledgers = {kind: _read(f"delivery_{kind}") for kind in DELIVERY_RECORD_TYPES}
    statuses = _read("delivery_collection_status")
    latest: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in sorted(statuses, key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""), reverse=True):
        key = (
            str(row.get("service") or ""),
            str(row.get("business_id") or ""),
            str(row.get("branch") or ""),
        )
        latest.setdefault(key, row)
    matrix: list[dict[str, Any]] = []
    for account in accounts:
        service = str(account.get("service") or "")
        scope = (service, str(account.get("business_id") or ""), str(account.get("branch") or ""))
        status_row = latest.get(scope) or {}
        kinds: dict[str, str] = {}
        for kind, rows in ledgers.items():
            has_rows = any(
                str(row.get("service") or "") == service
                and str(row.get("business_id") or "") == scope[1]
                and str(row.get("branch") or "") == scope[2]
                for row in rows
            )
            if has_rows:
                kinds[kind] = "complete"
            elif str(status_row.get("status") or "") == "action_required":
                kinds[kind] = "action_required"
            else:
                kinds[kind] = "incomplete"
        matrix.append(
            {
                "account_id": str(account.get("id") or ""),
                "service": service,
                "business_id": scope[1],
                "branch": scope[2],
                "status": "complete"
                if all(value == "complete" for value in kinds.values())
                else ("action_required" if "action_required" in kinds.values() else "incomplete"),
                "kinds": kinds,
                "last_collection_status": str(status_row.get("status") or "not_started"),
                "run_id": str(status_row.get("id") or ""),
            }
        )
    return matrix


def list_collection_status(user: dict[str, Any], business_id: str | None = None) -> list[dict[str, Any]]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="수집 상태 조회 권한이 없습니다")
    rows = _read("delivery_collection_status")
    if _normalize_stale_delivery_collection_statuses(rows):
        stale_rows = [row for row in rows if str(row.get("error_code") or "") == "BACKGROUND_SYNC_STALE"]
        _write_delivery_collection_statuses(rows)
        for row in stale_rows:
            _run_db(_db_upsert_ledger("delivery_collection_status", row))
    if business_id:
        rows = [row for row in rows if str(row.get("business_id") or "") == business_id]
    return rows


def _normalize_stale_delivery_collection_statuses(rows: list[dict[str, Any]]) -> bool:
    now_dt = datetime.now(KST)
    now_text = now_dt.isoformat(timespec="seconds")
    changed = False
    for row in rows:
        if str(row.get("status") or "").strip() not in {"queued", "running"}:
            continue
        started_at = (
            _pg_ts(row.get("started_at"))
            or _pg_ts(row.get("queued_at"))
            or _pg_ts(row.get("updated_at"))
            or _pg_ts(row.get("created_at"))
        )
        stale_after = _delivery_stale_after_for_status(row)
        if not started_at or now_dt - started_at < stale_after:
            continue
        row["status"] = "failed"
        row["raw_status"] = "stale"
        row["error_code"] = "BACKGROUND_SYNC_STALE"
        row["message"] = (
            f"백그라운드 수집 작업이 {int(stale_after.total_seconds() // 60)}분 이상 "
            "완료 갱신 없이 멈춰 상태를 정리했습니다. 다시 수집 실행이 필요합니다."
        )
        row["finished_at"] = now_text
        row["updated_at"] = now_text
        row.setdefault("counts", _delivery_empty_counts())
        changed = True
    return changed


def _settle_stale_delivery_collection_statuses() -> None:
    statuses = _read("delivery_collection_status")
    if not _normalize_stale_delivery_collection_statuses(statuses):
        return
    _write_delivery_collection_statuses(statuses)
    for row in statuses:
        if str(row.get("error_code") or "") == "BACKGROUND_SYNC_STALE":
            _run_db(_db_upsert_ledger("delivery_collection_status", row))


def _delivery_sync_window(payload: dict[str, Any]) -> tuple[date, date]:
    today = datetime.now(KST).date()
    default_from = today.replace(day=1).isoformat()
    date_from_text = str(payload.get("date_from") or default_from)
    date_to_text = str(payload.get("date_to") or today.isoformat())
    try:
        date_from = date.fromisoformat(date_from_text)
        date_to = date.fromisoformat(date_to_text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="수집 기간은 YYYY-MM-DD 형식이어야 합니다") from exc
    full_backfill = _delivery_full_backfill_requested(payload)
    if date_from > date_to or (not full_backfill and (date_to - date_from).days > 62):
        raise HTTPException(status_code=400, detail="수집 기간은 시작일 이후 최대 63일입니다")
    return date_from, date_to


def _delivery_requested_services(payload: dict[str, Any]) -> list[str]:
    from app.services.yeoljeong_delivery_collectors import PORTAL_CONFIG

    services = [str(item) for item in (payload.get("services") or []) if str(item).strip()]
    requested_services = services or sorted(PORTAL_CONFIG)
    unsupported = sorted(set(requested_services) - set(PORTAL_CONFIG))
    if unsupported:
        raise HTTPException(status_code=400, detail=f"지원하지 않는 플랫폼: {', '.join(unsupported)}")
    return requested_services


def _delivery_platform_label(service: str) -> str:
    return PLATFORM_LABELS.get(service, service or "배달플랫폼")


def _delivery_all_scope_requested(payload: dict[str, Any]) -> bool:
    markers = {"all", "*", "__all__", "전체"}
    business = str(payload.get("business_id") or payload.get("businessId") or "").strip().lower()
    branch = str(payload.get("branch") or "").strip().lower()
    return bool(payload.get("all_businesses")) or business in markers or branch in markers


def _delivery_full_backfill_requested(payload: dict[str, Any]) -> bool:
    return str(payload.get("mode") or payload.get("collection_mode") or "").strip().lower() == "full_backfill"


def _delivery_backfill_window_days(payload: dict[str, Any]) -> int:
    raw = payload.get("window_days") or payload.get("backfill_window_days") or os.getenv(
        "YEOLJEONG_BAEMIN_BACKFILL_WINDOW_DAYS", "1"
    )
    try:
        return max(1, min(7, int(raw)))
    except (TypeError, ValueError):
        return 1


def _delivery_backfill_batch_limit(payload: dict[str, Any]) -> int:
    raw = payload.get("max_backfill_runs") or payload.get("backfill_batch_limit") or os.getenv(
        "YEOLJEONG_BAEMIN_BACKFILL_BATCH_LIMIT", "1"
    )
    try:
        return max(1, min(4, int(raw)))
    except (TypeError, ValueError):
        return 1


def _delivery_backfill_max_orders(payload: dict[str, Any]) -> int:
    raw = payload.get("max_orders") or payload.get("maxOrders") or 80
    try:
        return max(1, min(300, int(raw)))
    except (TypeError, ValueError):
        return 80


def _delivery_backfill_max_reviews(payload: dict[str, Any]) -> int:
    raw = payload.get("max_reviews") or payload.get("maxReviews") or 80
    try:
        return max(1, min(300, int(raw)))
    except (TypeError, ValueError):
        return 80


def _delivery_backfill_row_payload(
    payload: dict[str, Any],
    *,
    date_from: date,
    date_to: date,
    checkpoint: dict[str, Any] | None = None,
    retry_of: str = "",
    attempt_count: int = 0,
) -> dict[str, Any]:
    return {
        "mode": "full_backfill",
        "window": {
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
            "window_days": _delivery_backfill_window_days(payload),
        },
        "checkpoint": checkpoint or {},
        "limits": {
            "concurrency": 1,
            "store_sequence": True,
            "max_orders": _delivery_backfill_max_orders(payload),
            "max_reviews": _delivery_backfill_max_reviews(payload),
            "max_runtime_seconds": int(DELIVERY_BACKFILL_STALE_AFTER.total_seconds()),
        },
        "retry": {
            "retry_of": retry_of,
            "attempt_count": attempt_count,
            "max_attempts": DELIVERY_BACKFILL_MAX_ATTEMPTS,
        },
    }


def _delivery_backfill_status_is_full(row: dict[str, Any]) -> bool:
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    return str(row.get("service") or "") == "baemin" and str(payload.get("mode") or "") == "full_backfill"


def _delivery_backfill_status_order_key(row: dict[str, Any]) -> tuple[str, str]:
    return (
        str(row.get("date_to") or ""),
        str(row.get("queued_at") or row.get("created_at") or row.get("updated_at") or ""),
    )


def _delivery_backfill_window_from_status(row: dict[str, Any], fallback_from: date, fallback_to: date) -> tuple[date, date]:
    try:
        run_from = date.fromisoformat(str(row.get("date_from") or ""))
        run_to = date.fromisoformat(str(row.get("date_to") or ""))
        return run_from, run_to
    except ValueError:
        return fallback_from, fallback_to


def _delivery_stale_after_for_status(row: dict[str, Any]) -> timedelta:
    return DELIVERY_BACKFILL_STALE_AFTER if _delivery_backfill_status_is_full(row) else DELIVERY_SYNC_STALE_AFTER


def _delivery_clamp_backfill_retry_window(
    run_from: date,
    run_to: date,
    *,
    full_from: date,
    window_days: int,
) -> tuple[date, date]:
    if run_to < full_from:
        return run_from, run_to
    if (run_to - run_from).days + 1 <= window_days:
        return run_from, run_to
    return max(full_from, run_to - timedelta(days=window_days - 1)), run_to


def _delivery_enqueue_baemin_backfill_status(
    statuses: list[dict[str, Any]],
    payload: dict[str, Any],
    *,
    job_id: str,
    business_id: str,
    branch: str,
    date_from: date,
    date_to: date,
    checkpoint: dict[str, Any] | None = None,
    retry_of: str = "",
    attempt_count: int = 0,
) -> dict[str, Any]:
    queued_at = _now()
    existing = [
        row
        for row in statuses
        if _delivery_backfill_status_is_full(row)
        and str(row.get("status") or "") == "queued"
        and str(row.get("business_id") or "") == business_id
        and str(row.get("branch") or "") == branch
        and str(row.get("date_from") or "") == date_from.isoformat()
        and str(row.get("date_to") or "") == date_to.isoformat()
    ]
    if existing:
        return existing[0]
    status_record = {
        "id": str(uuid4()),
        "job_id": job_id,
        "service": "baemin",
        "business_id": business_id,
        "branch": branch,
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "status": "queued",
        "counts": _delivery_empty_counts(),
        "payload": _delivery_backfill_row_payload(
            payload,
            date_from=date_from,
            date_to=date_to,
            checkpoint=checkpoint,
            retry_of=retry_of,
            attempt_count=attempt_count,
        ),
        "error_code": "",
        "message": f"{branch} 배민 백필 대기 중입니다. window={date_from.isoformat()}~{date_to.isoformat()}",
        "queued_at": queued_at,
        "created_at": queued_at,
        "updated_at": queued_at,
    }
    statuses.insert(0, status_record)
    _run_db(_db_upsert_ledger("delivery_collection_status", status_record))
    return status_record


def _delivery_ensure_baemin_backfill_queue(
    statuses: list[dict[str, Any]],
    payload: dict[str, Any],
    scopes: list[tuple[str, str]],
    full_from: date,
    full_to: date,
    job_id: str,
) -> None:
    if not _delivery_full_backfill_requested(payload):
        return
    window_days = _delivery_backfill_window_days(payload)
    retryable_error_codes = {"BACKGROUND_SYNC_STALE", "ATTEMPT_TIMEOUT", "PC_AGENT_CDP_TIMEOUT"}
    for business_id, branch in scopes:
        scope_rows = [
            row
            for row in statuses
            if _delivery_backfill_status_is_full(row)
            and str(row.get("business_id") or "") == business_id
            and str(row.get("branch") or "") == branch
        ]
        if any(str(row.get("status") or "") in {"queued", "running"} for row in scope_rows):
            continue
        latest = max(scope_rows, key=_delivery_backfill_status_order_key) if scope_rows else {}
        latest_status = str(latest.get("status") or "")
        latest_error = str(latest.get("error_code") or "")
        latest_payload = latest.get("payload") if isinstance(latest.get("payload"), dict) else {}
        latest_retry = latest_payload.get("retry") if isinstance(latest_payload.get("retry"), dict) else {}
        latest_attempt = int(latest.get("attempt_count") or latest_retry.get("attempt_count") or 0)
        latest_from, latest_to = _delivery_backfill_window_from_status(latest, full_from, full_to) if latest else (full_to, full_to)
        retry_of = ""
        checkpoint = payload.get("checkpoint") if isinstance(payload.get("checkpoint"), dict) else None
        if latest_status in {"failed", "action_required"}:
            if latest_error not in retryable_error_codes or latest_attempt >= DELIVERY_BACKFILL_MAX_ATTEMPTS:
                continue
            run_from, run_to = latest_from, latest_to
            run_from, run_to = _delivery_clamp_backfill_retry_window(
                run_from,
                run_to,
                full_from=full_from,
                window_days=window_days,
            )
            checkpoint = latest_payload.get("checkpoint") if isinstance(latest_payload.get("checkpoint"), dict) else None
            retry_of = str(latest.get("id") or "")
            latest_attempt += 1
        elif latest_status in {"succeeded", "partial"}:
            run_to = latest_from - timedelta(days=1)
            if run_to < full_from:
                continue
            run_from = max(full_from, run_to - timedelta(days=window_days - 1))
            checkpoint = {}
            latest_attempt = 0
        else:
            run_to = full_to
            run_from = max(full_from, run_to - timedelta(days=window_days - 1))
            latest_attempt = 0
        _delivery_enqueue_baemin_backfill_status(
            statuses,
            payload,
            job_id=job_id,
            business_id=business_id,
            branch=branch,
            date_from=run_from,
            date_to=run_to,
            checkpoint=checkpoint,
            retry_of=retry_of,
            attempt_count=latest_attempt,
        )


def _delivery_select_baemin_backfill_statuses(
    statuses: list[dict[str, Any]],
    payload: dict[str, Any],
    scopes: list[tuple[str, str]],
) -> list[dict[str, Any]]:
    scope_set = set(scopes)
    queued = [
        row
        for row in statuses
        if _delivery_backfill_status_is_full(row)
        and str(row.get("status") or "") == "queued"
        and (str(row.get("business_id") or ""), str(row.get("branch") or "")) in scope_set
    ]
    queued.sort(key=_delivery_backfill_status_order_key, reverse=True)
    if not queued:
        return []
    # 큐 행은 요청 기간과 무관한 과거 작업일 수 있다 — 행에 저장된 실제 실행 기간으로 승인을 다시 확인한다.
    from app.services import obys_backfill_approval as approval

    fallback_from, fallback_to = _delivery_sync_window(payload)
    limit = _delivery_backfill_batch_limit(payload)
    selected: list[dict[str, Any]] = []
    denied: approval.BackfillNotApproved | None = None
    for row in queued:
        run_from, run_to = _delivery_backfill_window_from_status(row, fallback_from, fallback_to)
        try:
            approval.require_approved_sync(
                approval.SOURCE_DELIVERY,
                str(row.get("business_id") or ""),
                str(row.get("service") or "baemin"),
                run_from,
                run_to,
                branch=str(row.get("branch") or ""),
            )
        except approval.BackfillNotApproved as exc:
            denied = denied or exc
            continue
        selected.append(row)
        if len(selected) >= limit:
            break
    if not selected and denied is not None:
        raise HTTPException(status_code=denied.status, detail=denied.message)
    return selected


def _delivery_enqueue_baemin_backfill_continuation(
    statuses: list[dict[str, Any]],
    payload: dict[str, Any],
    *,
    current: dict[str, Any],
    result: dict[str, Any],
    public_status: str,
    public_error_code: str,
    attempt_count: int,
) -> dict[str, Any] | None:
    if not _delivery_backfill_status_is_full(current):
        return None
    full_from, _full_to = _delivery_sync_window(payload)
    run_from, run_to = _delivery_backfill_window_from_status(current, full_from, _full_to)
    diagnostics = result.get("diagnostics") if isinstance(result.get("diagnostics"), dict) else {}
    checkpoint = diagnostics.get("checkpoint") or diagnostics.get("checkpoint_out") or {}
    max_orders = _delivery_backfill_max_orders(payload)
    orders_saved = int(diagnostics.get("order_history_orders_saved") or diagnostics.get("orders_saved") or 0)
    retryable_error_codes = {"BACKGROUND_SYNC_STALE", "ATTEMPT_TIMEOUT", "PC_AGENT_CDP_TIMEOUT"}
    if public_error_code in retryable_error_codes and attempt_count < DELIVERY_BACKFILL_MAX_ATTEMPTS:
        return _delivery_enqueue_baemin_backfill_status(
            statuses,
            payload,
            job_id=str(current.get("job_id") or payload.get("sync_job_id") or ""),
            business_id=str(current.get("business_id") or ""),
            branch=str(current.get("branch") or ""),
            date_from=run_from,
            date_to=run_to,
            checkpoint=checkpoint,
            retry_of=str(current.get("id") or ""),
            attempt_count=attempt_count,
        )
    if public_status in {"action_required", "failed"}:
        return None
    if orders_saved >= max_orders and checkpoint:
        next_from, next_to = run_from, run_to
    else:
        next_to = run_from - timedelta(days=1)
        if next_to < full_from:
            return None
        next_from = max(full_from, next_to - timedelta(days=_delivery_backfill_window_days(payload) - 1))
        checkpoint = {}
    return _delivery_enqueue_baemin_backfill_status(
        statuses,
        payload,
        job_id=str(current.get("job_id") or payload.get("sync_job_id") or ""),
        business_id=str(current.get("business_id") or ""),
        branch=str(current.get("branch") or ""),
        date_from=next_from,
        date_to=next_to,
        checkpoint=checkpoint,
    )


def _delivery_backfill_status_payload(payload: dict[str, Any], result: dict[str, Any] | None = None) -> dict[str, Any]:
    if not _delivery_full_backfill_requested(payload):
        return {}
    diagnostics = result.get("diagnostics") if isinstance(result, dict) and isinstance(result.get("diagnostics"), dict) else {}
    return {
        "mode": "full_backfill",
        "window": {
            "date_from": str(payload.get("date_from") or ""),
            "date_to": str(payload.get("date_to") or ""),
            "window_days": _delivery_backfill_window_days(payload),
        },
        "checkpoint": diagnostics.get("checkpoint") or diagnostics.get("checkpoint_out") or {},
        "metrics": {
            "orders_seen": diagnostics.get("order_history_orders_seen") or diagnostics.get("orders_seen") or 0,
            "orders_saved": diagnostics.get("order_history_orders_saved") or diagnostics.get("orders_saved") or 0,
            "reviews_saved": diagnostics.get("review_backfill_reviews_saved") or 0,
            "ads_saved": diagnostics.get("ads_backfill_ads_saved") or 0,
            "detail_failed": diagnostics.get("order_history_detail_failed") or diagnostics.get("detail_failed") or 0,
            "settlement_pending": diagnostics.get("order_history_settlement_pending") or diagnostics.get("settlement_pending") or 0,
        },
        "limits": {
            "concurrency": 1,
            "store_sequence": True,
            "order_detail_jitter_seconds": [1.0, 1.8],
            "page_jitter_seconds": [2.0, 4.0],
            "max_orders": _delivery_backfill_max_orders(payload),
            "max_reviews": _delivery_backfill_max_reviews(payload),
            "max_runtime_seconds": int(DELIVERY_BACKFILL_STALE_AFTER.total_seconds()),
        },
    }


def _delivery_sync_scopes(
    payload: dict[str, Any],
    requested_services: list[str],
    all_accounts: list[dict[str, Any]],
) -> list[tuple[str, str]]:
    if not _delivery_all_scope_requested(payload):
        return [
            _normalize_delivery_scope(
                str(payload.get("business_id") or MIA_BUSINESS_ID),
                str(payload.get("branch") or MIA_BRANCH_NAME),
            )
        ]

    canonical_scopes = [(str(item["businessId"]), str(item["name"])) for item in CANONICAL_BRANCHES]
    account_scopes: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    requested = set(requested_services)
    for row in all_accounts:
        service = str(row.get("service") or "").strip()
        if service not in requested:
            continue
        branch = BRANCH_ALIASES.get(str(row.get("branch") or "").strip(), str(row.get("branch") or "").strip())
        business_id = str(row.get("business_id") or BUSINESS_BY_BRANCH.get(branch) or "").strip()
        if business_id not in CANONICAL_BUSINESS_IDS or BUSINESS_BY_BRANCH.get(branch) != business_id:
            continue
        scope = (business_id, branch)
        if scope not in seen:
            seen.add(scope)
            account_scopes.append(scope)
    if _delivery_full_backfill_requested(payload):
        return account_scopes or canonical_scopes
    return account_scopes or canonical_scopes


def _delivery_run_key(service: str, business_id: str, branch: str) -> str:
    return f"{business_id}|{branch}|{service}"


def _write_delivery_collection_statuses(rows: list[dict[str, Any]], current: dict[str, Any] | None = None) -> None:
    _write_file_rows("delivery_collection_status", rows)
    if current and current.get("id"):
        _run_db(_db_upsert_ledger("delivery_collection_status", current))


def _try_acquire_delivery_sync_lock() -> int | None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(DATA_DIR / ".delivery_sync.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except Exception:
        os.close(fd)
        raise
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()} {_now()}\n".encode("utf-8"))
    return fd


def _release_delivery_sync_lock(fd: int | None) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _delivery_sync_busy_result(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    requested_services = _delivery_requested_services(payload)
    date_from, date_to = _delivery_sync_window(payload)
    all_accounts = _read("platform_accounts")
    scopes = _delivery_sync_scopes(payload, requested_services, all_accounts)
    now_text = _now()
    statuses = _read("delivery_collection_status")
    message = "다른 배달 자동수집 작업이 실행 중이라 중복 실행을 차단했습니다. 현재 작업 완료 후 다시 실행하세요."
    summary: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    for business_id, branch in scopes:
        for service in requested_services:
            status_record = {
                "id": str(uuid4()),
                "job_id": str(payload.get("sync_job_id") or ""),
                "service": service,
                "business_id": business_id,
                "branch": branch,
                "date_from": date_from.isoformat(),
                "date_to": date_to.isoformat(),
                "status": "action_required",
                "raw_status": "busy",
                "counts": _delivery_empty_counts(),
                "payload": _delivery_backfill_status_payload(payload),
                "error_code": "COLLECTION_ALREADY_RUNNING",
                "message": message,
                "started_at": now_text,
                "finished_at": now_text,
                "created_at": now_text,
                "updated_at": now_text,
            }
            statuses.insert(0, status_record)
            records.append(status_record)
            summary.append(
                {
                    "service": service,
                    "status": "action_required",
                    "portal_status": "action_required",
                    "error_code": "COLLECTION_ALREADY_RUNNING",
                    "counts": _delivery_empty_counts(),
                    "run_id": status_record["id"],
                    "account_id": "",
                    "business_id": business_id,
                    "branch": branch,
                    "message": message,
                    "portal_message": message,
                }
            )
    _write_delivery_collection_statuses(statuses)
    for status_record in records:
        _run_db(_db_upsert_ledger("delivery_collection_status", status_record))
    return {
        "queued": False,
        "synced_at": now_text,
        "business_id": scopes[0][0] if len(scopes) == 1 else "all",
        "branch": scopes[0][1] if len(scopes) == 1 else "전체",
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "totals": _delivery_empty_counts(),
        "summary": summary,
        "sales": [],
        "settlements": [],
        "reviews": [],
        "records": [],
    }


DELIVERY_REGULAR_SYNC_LOOKBACK_DAYS = 62


def _delivery_is_backfill_request(payload: dict[str, Any], date_from: date) -> bool:
    """mode=full_backfill 이거나, 정기 수집이 닿는 범위(오늘 기준 62일 전)보다 과거를 요청하면 백필이다.

    mode 를 생략하고 63일 이하로 쪼개 과거를 긁는 우회를 막는다. 정기 수집(월초~오늘, 3일 겹침)은 이 범위 안이다.
    """
    if _delivery_full_backfill_requested(payload):
        return True
    return date_from < datetime.now(KST).date() - timedelta(days=DELIVERY_REGULAR_SYNC_LOOKBACK_DAYS)


def _require_delivery_backfill_approval(payload: dict[str, Any]) -> None:
    """백필은 승인된 사업자·매장·플랫폼·기간만 실행한다. 정기 수집은 이 검사를 지나지 않는다."""
    date_from, date_to = _delivery_sync_window(payload)
    if not _delivery_is_backfill_request(payload, date_from):
        return
    from app.services import obys_backfill_approval as approval

    services = _delivery_requested_services(payload)
    accounts = _read("platform_accounts") if _delivery_all_scope_requested(payload) else []
    try:
        for business_id, branch in _delivery_sync_scopes(payload, services, accounts):
            for service in services:
                approval.require_approved_sync(
                    approval.SOURCE_DELIVERY, business_id, service, date_from, date_to, branch=branch)
    except approval.BackfillNotApproved as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from None


def queue_delivery_sync(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="자동 수집 실행 권한이 없습니다")
    _require_delivery_backfill_approval(payload)

    requested_services = _delivery_requested_services(payload)
    date_from, date_to = _delivery_sync_window(payload)
    all_accounts = _read("platform_accounts")
    scopes = _delivery_sync_scopes(payload, requested_services, all_accounts)
    queued_at = _now()
    job_id = str(payload.get("sync_job_id") or f"delivery-sync-{uuid4().hex[:12]}")
    statuses = _read("delivery_collection_status")
    queued_run_ids: dict[str, str] = {}
    summary: list[dict[str, Any]] = []
    queued_records: list[dict[str, Any]] = []

    for business_id, branch in scopes:
        for service in requested_services:
            run_id = str(uuid4())
            run_key = _delivery_run_key(service, business_id, branch)
            queued_run_ids[run_key] = run_id
            if len(scopes) == 1:
                queued_run_ids[service] = run_id
            run_date_from, run_date_to = date_from, date_to
            status_payload = _delivery_backfill_status_payload(payload)
            if service == "baemin" and _delivery_full_backfill_requested(payload):
                run_date_to = date_to
                run_date_from = max(date_from, run_date_to - timedelta(days=_delivery_backfill_window_days(payload) - 1))
                status_payload = _delivery_backfill_row_payload(
                    payload,
                    date_from=run_date_from,
                    date_to=run_date_to,
                )
            message = (
                f"{branch} {_delivery_platform_label(service)} 백그라운드 수집 대기 중입니다."
                f" window={run_date_from.isoformat()}~{run_date_to.isoformat()}"
            )
            statuses.insert(
                0,
                status_record := {
                    "id": run_id,
                    "job_id": job_id,
                    "service": service,
                    "business_id": business_id,
                    "branch": branch,
                    "date_from": run_date_from.isoformat(),
                    "date_to": run_date_to.isoformat(),
                    "status": "queued",
                    "counts": _delivery_empty_counts(),
                    "payload": status_payload,
                    "error_code": "",
                    "message": message,
                    "queued_at": queued_at,
                    "created_at": queued_at,
                    "updated_at": queued_at,
                },
            )
            queued_records.append(status_record)
            summary.append(
                {
                    "service": service,
                    "status": "queued",
                    "portal_status": "queued",
                    "error_code": "",
                    "counts": _delivery_empty_counts(),
                    "run_id": run_id,
                    "job_id": job_id,
                    "account_id": str(payload.get("account_id") or payload.get("server_account_id") or ""),
                    "business_id": business_id,
                    "branch": branch,
                    "message": message,
                    "portal_message": message,
                }
            )

    _write_delivery_collection_statuses(statuses)
    for status_record in queued_records:
        _run_db(_db_upsert_ledger("delivery_collection_status", status_record))
    return {
        "queued": True,
        "job_id": job_id,
        "queued_run_ids": queued_run_ids,
        "synced_at": queued_at,
        "queued_at": queued_at,
        "business_id": scopes[0][0] if len(scopes) == 1 else "all",
        "branch": scopes[0][1] if len(scopes) == 1 else "전체",
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "summary": summary,
        "records": [],
        "sales": [],
        "settlements": [],
        "reviews": [],
        "totals": _delivery_empty_counts(),
    }


def _delivery_entry_record(record: dict[str, Any]) -> dict[str, Any]:
    service = str(record.get("service") or "")
    record_type = str(record.get("record_type") or "")
    amount = int(record.get("gross_amount") or record.get("settlement_amount") or 0)
    label = CONNECTOR_LABELS.get(service, service or "배달플랫폼")
    date_value = str(record.get("occurred_on") or datetime.now(KST).date().isoformat())
    if record_type == "settlements":
        entry_type = "bank"
        vendor = f"{label} 정산입금"
        memo = str(record.get("settlement_status") or record.get("settlement_id") or "")
    else:
        entry_type = "sales"
        vendor = f"{label} 매출"
        memo = str(record.get("order_status") or record.get("order_id") or "")
    return {
        "id": f"entry-{record.get('id') or uuid4()}",
        "source_record_id": record.get("id") or "",
        "source_type": "delivery",
        "type": entry_type,
        "service": service,
        "business_id": record.get("business_id") or "",
        "branch": record.get("branch") or "",
        "date": date_value,
        "vendor": vendor,
        "amount": amount,
        "status": "confirmed",
        "memo": memo,
    }


def automation_status(user: dict[str, Any]) -> dict[str, Any]:
    return {
        "enabled": True,
        "mode": "browser-automation",
        "status": "available",
        "message": "계정 기반 포털 수집과 CSV 정산서 가져오기를 사용할 수 있습니다. CAPTCHA·2차 인증은 사용자 조치가 필요합니다.",
        "checked_at": _now(),
    }


def _matching_accounts(
    *,
    services: list[str],
    business_id: str,
    branch: str,
    account_id: str = "",
) -> dict[str, dict[str, Any]]:
    rows = _read("platform_accounts")
    if _migrate_platform_account_secrets(rows):
        _write("platform_accounts", rows)
    requested_account_id = str(account_id or "").strip()
    candidates = [
        row
        for row in rows
        if str(row.get("service") or "") in services
        and (not requested_account_id or str(row.get("id") or "") == requested_account_id)
        and str(row.get("business_id") or "") == business_id
        and (
            not branch
            or not str(row.get("branch") or "").strip()
            or BRANCH_ALIASES.get(str(row.get("branch") or ""), str(row.get("branch") or "")) == branch
        )
    ]
    candidates.sort(key=lambda row: str(row.get("updated_at") or row.get("created_at") or ""), reverse=True)
    accounts_by_service: dict[str, dict[str, Any]] = {}
    for service in services:
        service_rows = [row for row in candidates if str(row.get("service") or "") == service]
        if service_rows:
            accounts_by_service[service] = next((row for row in service_rows if _has_account_secret(row)), service_rows[0])
    return accounts_by_service


def import_transaction_csv(
    payload: dict[str, Any],
    user: dict[str, Any],
) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="거래내역 가져오기 권한이 없습니다")
    service = str(payload.get("service") or "").strip()
    if service not in FINANCIAL_TRANSACTION_SERVICES:
        raise HTTPException(status_code=400, detail="은행/카드 거래 연동 서비스만 가져올 수 있습니다")
    business_id, branch = _normalize_connector_scope(service, payload.get("business_id"), payload.get("branch"))
    csv_text = str(payload.get("csv_text") or "")
    if not csv_text.strip():
        raise HTTPException(status_code=400, detail="거래내역 CSV 내용이 필요합니다")
    result = import_file(
        str(payload.get("filename") or "transactions.csv"),
        csv_text.encode("utf-8-sig"),
        TRANSACTION_SOURCE_BY_SERVICE[service],
        business_id=business_id,
        branch=branch,
        service=service,
        source_account_id=str(payload.get("source_account_id") or ""),
    )
    return {
        **result,
        "business_id": business_id,
        "branch": branch,
        "service": service,
        "transactions": result["rows"],
    }


def sync_financial_transactions(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="은행/카드 자동연동 실행 권한이 없습니다")
    services = [str(item) for item in (payload.get("services") or []) if str(item).strip()]
    requested_services = services or sorted(FINANCIAL_TRANSACTION_SERVICES)
    unsupported = sorted(set(requested_services) - FINANCIAL_TRANSACTION_SERVICES)
    if unsupported:
        raise HTTPException(status_code=400, detail=f"지원하지 않는 은행/카드 연동: {', '.join(unsupported)}")
    today = datetime.now(KST).date()
    default_from = today.replace(day=1).isoformat()
    date_from_text = str(payload.get("date_from") or default_from)
    date_to_text = str(payload.get("date_to") or today.isoformat())
    try:
        date_from = date.fromisoformat(date_from_text)
        date_to = date.fromisoformat(date_to_text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="연동 기간은 YYYY-MM-DD 형식이어야 합니다") from exc
    if date_from > date_to or (date_to - date_from).days > 92:
        raise HTTPException(status_code=400, detail="은행/카드 연동 기간은 시작일 이후 최대 93일입니다")
    business_id, branch = _normalize_connector_scope(
        "shinhan_business",
        payload.get("business_id") or MIA_BUSINESS_ID,
        payload.get("branch") or MIA_BRANCH_NAME,
    )
    accounts_by_service = _matching_accounts(
        services=requested_services,
        business_id=business_id,
        branch=branch,
        account_id=str(payload.get("account_id") or payload.get("server_account_id") or "").strip(),
    )
    synced_at = _now()
    transactions = _read("transactions")
    by_id = {str(row.get("id") or ""): row for row in transactions if row.get("id")}
    summary: list[dict[str, Any]] = []
    imported_rows: list[dict[str, Any]] = []
    response_rows: list[dict[str, Any]] = []

    for service in requested_services:
        account = accounts_by_service.get(service)
        if not account:
            summary.append(
                {
                    "service": service,
                    "status": "skipped",
                    "message": "해당 사업자/지점에 등록된 자동수집 대상 계좌가 없어 실행하지 않았습니다.",
                    "error_code": "BANK_ACCOUNT_NOT_PRESENT_FOR_SCOPE",
                    "imported_rows": 0,
                }
            )
            continue
        collection_mode = str(account.get("collection_mode") or "").strip()
        if service in BANK_QUICK_SERVICE_CONFIG and collection_mode == "bank-quick-service":
            quick_missing = [
                label
                for label, key in (
                    ("로그인 비밀번호", "password"),
                    ("조회용 계좌번호", "account_no"),
                    ("계좌비밀번호", "account_password"),
                    ("사업자번호", "business_registration_no"),
                )
                if not _has_secret_value(account, key)
            ]
            if quick_missing:
                summary.append(
                    {
                        "service": service,
                        "status": "skipped",
                        "message": "은행 간편/빠른조회 필수값이 없어 실행하지 않았습니다.",
                        "error_code": "BANK_QUICK_ACCOUNT_NOT_COLLECTABLE",
                        "missing_requirements": quick_missing,
                        "account_id": account.get("id") or "",
                        "collection_mode": collection_mode,
                        "imported_rows": 0,
                    }
                )
                continue
        if collection_mode in {"bank-excel", "card-pg-report", "statement-upload"}:
            summary.append(
                {
                    "service": service,
                    "status": "upload_required",
                    "message": "현재 연동 방식은 파일 업로드입니다. 거래내역 CSV/리포트를 업로드하면 거래원장에 반영됩니다.",
                    "account_id": account.get("id") or "",
                    "imported_rows": 0,
                }
            )
            continue
        if collection_mode in {"api", "bank-openbanking", "browser-automation", "bank-quick-service"}:
            quick_missing = []
            if collection_mode == "bank-quick-service":
                quick_missing = [
                    label
                    for label, key in (
                        ("로그인 비밀번호", "password"),
                        ("조회용 계좌번호", "account_no"),
                        ("계좌비밀번호", "account_password"),
                        ("사업자번호", "business_registration_no"),
                    )
                    if not _has_secret_value(account, key)
                ]
            if not _has_account_secret(account) or quick_missing:
                status = "credential_required"
                message = (
                    f"은행 간편/빠른조회 필수값 누락: {', '.join(quick_missing)}"
                    if quick_missing
                    else "API 키, 인증서 비밀번호 또는 로그인 비밀번호를 설정에서 등록해야 합니다."
                )
                summary.append(
                    {
                        "service": service,
                        "status": status,
                        "message": message,
                        "account_id": account.get("id") or "",
                        "collection_mode": collection_mode,
                        "imported_rows": 0,
                    }
                )
                _mark_platform_account_sync_state(account, status=status, message=message, synced_at=synced_at)
                continue
            if collection_mode == "bank-quick-service":
                branch_id = _branch_id_for_financial_scope(business_id, branch)
                bank_account = _bank_account_for_financial_service(
                    service,
                    business_id=business_id,
                    branch_id=branch_id,
                )
                if bank_account:
                    collect_result = _collect_bank_via_browser(
                        bank_account,
                        {
                            "business_id": business_id,
                            "branch_id": branch_id,
                            "date_from": date_from.isoformat(),
                            "date_to": date_to.isoformat(),
                            "auto_open_browser": True,
                        },
                        business_id=business_id,
                        branch_id=branch_id,
                        date_from=date_from.isoformat(),
                        date_to=date_to.isoformat(),
                        user=user,
                    )
                    collection = collect_result.get("collection") or {}
                    collected_transactions = [
                        row for row in (collect_result.get("transactions") or []) if isinstance(row, dict)
                    ]
                    response_rows.extend(collected_transactions)
                    status = str(collection.get("status") or "failed")
                    message = str(collection.get("message") or "")
                    imported_count = int(collection.get("imported_rows") or 0)
                    summary.append(
                        {
                            "service": service,
                            "status": status,
                            "message": message,
                            "account_id": account.get("id") or "",
                            "bank_account_id": bank_account.get("id") or "",
                            "collection_mode": collection_mode,
                            "imported_rows": imported_count,
                            "duplicate_rows": int(collection.get("duplicate_rows") or 0),
                            "error_code": str(collection.get("error_code") or ""),
                        }
                    )
                    _mark_platform_account_sync_state(account, status=status, message=message, synced_at=synced_at)
                    continue
                status = "connector_not_configured"
                message = "은행계좌 원장에 연결된 브라우저 수집 계좌가 없습니다. 은행 계좌 연결을 먼저 저장하십시오."
            else:
                status = "connector_not_configured"
                message = "자격증명은 저장됐지만 해당 기관 실조회 커넥터가 아직 연결되지 않았습니다. 파일 업로드로 대체 수집할 수 있습니다."
            summary.append(
                {
                    "service": service,
                    "status": status,
                    "message": message,
                    "account_id": account.get("id") or "",
                    "collection_mode": collection_mode,
                    "imported_rows": 0,
                }
            )
            _mark_platform_account_sync_state(account, status=status, message=message, synced_at=synced_at)
            continue
        sample_rows = account.get("last_download_rows") if isinstance(account.get("last_download_rows"), list) else []
        count = 0
        for row in sample_rows:
            record = {
                **row,
                "service": service,
                "source_type": TRANSACTION_SOURCE_BY_SERVICE[service],
                "business_id": business_id,
                "branch": branch,
                "source_account_id": account.get("id") or "",
                "updated_at": synced_at,
            }
            record["id"] = str(record.get("id") or hashlib.sha256(json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest())
            by_id[record["id"]] = record
            imported_rows.append(record)
            response_rows.append(record)
            count += 1
        summary.append(
            {
                "service": service,
                "status": "completed" if count else "no_records",
                "message": "저장된 다운로드 거래를 반영했습니다." if count else "반영할 신규 거래가 없습니다.",
                "account_id": account.get("id") or "",
                "imported_rows": count,
            }
        )
        status = "completed" if count else "no_records"
        message = "저장된 다운로드 거래를 반영했습니다." if count else "반영할 신규 거래가 없습니다."
        _mark_platform_account_sync_state(account, status=status, message=message, synced_at=synced_at)

    if imported_rows:
        _write("transactions", list(by_id.values()))
    return {
        "synced_at": synced_at,
        "business_id": business_id,
        "branch": branch,
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "summary": summary,
        "transactions": response_rows,
        "totals": {"transactions": len(response_rows)},
    }


# ---------------------------------------------------------------------------
# 매장비서 은행자동연동 1단계 (AADS/FOOD)
#
# 기존 platform_accounts / transactions 원장을 건드리지 않고, 사업자별 은행계좌
# 등록과 은행거래 원장을 별도 파일 저장소로 분리한다. 계좌번호/비밀번호/OTP/인증서
# 같은 민감정보는 절대 평문 저장하지 않으며, 마스킹·추상 상태 정보만 유지한다.
# 외부 은행 실연동(오픈뱅킹/스크래핑)은 이 단계에서 구현하지 않고, 수동/CSV/목업
# 입력만 원장에 멱등 반영한다.
# ---------------------------------------------------------------------------

BANK_ACCOUNTS_LEDGER = "bank_accounts"
BANK_TRANSACTIONS_LEDGER = "bank_transactions"
BANK_CONNECTION_TYPES = ("open_banking", "csv", "manual", "mock", "browser")
BANK_ACCOUNT_STATUSES = ("active", "paused", "error", "needs_auth")
BANK_TRANSACTION_DIRECTIONS = ("in", "out")
BANK_STATEMENT_MAX_BYTES = 10 * 1024 * 1024
BANK_STATEMENT_MAX_ROWS = 50_000
BANK_STATEMENT_MAX_COLUMNS = 100
BANK_STATEMENT_MAX_EXPANDED_BYTES = 100 * 1024 * 1024
BANK_STATEMENT_EXTENSIONS = {".csv", ".xlsx", ".xlsm"}
BANK_STATEMENT_MIME_TYPES = {
    ".csv": {"", "application/octet-stream", "text/csv", "text/plain", "application/csv", "application/vnd.ms-excel"},
    ".xlsx": {"", "application/octet-stream", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
    ".xlsm": {"", "application/octet-stream", "application/vnd.ms-excel.sheet.macroenabled.12"},
}
BANK_DATE_HEADERS = {"거래일시", "거래일자", "거래일", "일시", "일자", "날짜", "date", "datetime"}
BANK_AMOUNT_HEADERS = {
    "입금액", "입금", "입금금액", "맡기신금액", "받으신금액", "출금액", "출금", "출금금액",
    "찾으신금액", "지급금액", "거래금액", "금액", "amount", "deposit", "credit", "withdrawal", "debit",
}
BANK_CONFIGURED_COLLECTION_TYPES = ("csv", "manual", "mock", "browser")
BANK_SERVICE_CODE_ALIASES: dict[str, tuple[str, str]] = {
    "shinhan_business": ("088", "신한은행"),
    "ibk_business": ("003", "IBK기업은행"),
}
BANK_SERVICE_NAME_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("shinhan_business", "신한"),
    ("ibk_business", "ibk"),
    ("ibk_business", "기업"),
)

# 은행계좌 파일에 저장을 허용하는 필드 화이트리스트. 원본 계좌번호/비밀번호/인증정보는
# 절대 포함하지 않는다(민감정보 제외 원칙).
_BANK_ACCOUNT_PUBLIC_FIELDS = (
    "id",
    "business_id",
    "branch_id",
    "bank_code",
    "bank_name",
    "account_number_masked",
    "account_holder",
    "account_alias",
    "connection_type",
    "connector_type",
    "status",
    "institution_code",
    "auto_sync",
    "memo",
    "last_synced_at",
    "created_at",
    "updated_at",
    # 은행 간편/빠른조회 인증정보 연결 메타 (비밀값은 platform_accounts에 암호화 저장)
    "platform_account_id",
    "credential_service",
    "credential_username",
    "credentials_registered_at",
)
# 어떤 경로로 들어와도 은행계좌 저장소에 남기면 안 되는 민감 키.
_BANK_ACCOUNT_FORBIDDEN_FIELDS = frozenset(
    {
        "account_number",
        "account_no",
        "account_number_raw",
        "password",
        "account_password",
        "login_password",
        "pin",
        "otp",
        "certificate",
        "certificate_password",
        "secret",
        "client_secret",
        "api_key",
        "credential",
        "credentials",
        "access_token",
        "refresh_token",
    }
)

CANONICAL_BRANCH_BY_ID: dict[str, dict[str, Any]] = {item["id"]: item for item in CANONICAL_BRANCHES}


def _write_secure_file_rows(name: str, rows: list[dict[str, Any]]) -> None:
    """Persist a ledger file with 0600 permissions (owner read/write only)."""
    path = _path(name)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _normalize_bank_scope(business_id: Any, branch_id: Any) -> tuple[str, str]:
    normalized_business = str(business_id or "").strip()
    ui_settings = _canonicalize_ui_settings((_read_json_object("settings").get("ui_settings") or {}))
    business_ids = {str(item.get("id") or "") for item in ui_settings.get("businesses", []) if isinstance(item, dict)}
    branch_businesses = {
        str(item.get("id") or ""): str(item.get("businessId") or "")
        for item in ui_settings.get("branches", [])
        if isinstance(item, dict)
    }
    if normalized_business not in business_ids:
        raise HTTPException(status_code=400, detail="등록되지 않은 사업자입니다")
    normalized_branch = str(branch_id or "").strip()
    if normalized_branch:
        if branch_businesses.get(normalized_branch) != normalized_business:
            raise HTTPException(status_code=400, detail="사업자와 지점 연결이 일치하지 않습니다")
    return normalized_business, normalized_branch


def _bank_connection_type(value: Any, *, default: str = "mock") -> str:
    text = str(value or "").strip().lower()
    if not text:
        return default
    if text not in BANK_CONNECTION_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"연동 방식은 {', '.join(BANK_CONNECTION_TYPES)} 중 하나여야 합니다",
        )
    return text


def _bank_account_status(value: Any, *, default: str = "needs_auth") -> str:
    text = str(value or "").strip().lower()
    if not text:
        return default
    if text not in BANK_ACCOUNT_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"계좌 상태는 {', '.join(BANK_ACCOUNT_STATUSES)} 중 하나여야 합니다",
        )
    return text


def _bank_direction(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"in", "income", "deposit", "credit", "입금", "입금액", "받으신금액", "맡기신금액"}:
        return "in"
    if text in {"out", "expense", "withdrawal", "debit", "출금", "출금액", "찾으신금액", "지급금액"}:
        return "out"
    return ""


def _bank_date_key(value: Any) -> str:
    """Return the YYYY-MM-DD prefix used for range comparisons."""
    normalized = _transaction_date(value)
    return normalized[:10] if normalized else ""


def _bank_within_range(occurred_at: Any, date_from: str, date_to: str) -> bool:
    key = _bank_date_key(occurred_at)
    if not key:
        # Keep undated rows visible unless an explicit range is requested.
        return not (date_from or date_to)
    if date_from and key < date_from:
        return False
    if date_to and key > date_to:
        return False
    return True


def _valid_range_bounds(date_from: Any, date_to: Any) -> tuple[str, str]:
    def _check(label: str, value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"{label}은 YYYY-MM-DD 형식이어야 합니다") from exc

    start = _check("조회 시작일", date_from)
    end = _check("조회 종료일", date_to)
    if start and end and start > end:
        raise HTTPException(status_code=400, detail="조회 시작일은 종료일보다 이후일 수 없습니다")
    return start, end


def _sanitize_bank_account(record: dict[str, Any]) -> dict[str, Any]:
    """Keep only whitelisted, non-sensitive fields for persistence and output."""
    return {key: record[key] for key in _BANK_ACCOUNT_PUBLIC_FIELDS if key in record}


def _bank_account_number_masked(payload: dict[str, Any], existing: dict[str, Any] | None) -> str:
    provided_mask = str(payload.get("account_number_masked") or "").strip()
    if provided_mask:
        return provided_mask
    raw = str(payload.get("account_number") or "").strip()
    if raw:
        return _masked_digits(raw)
    return str((existing or {}).get("account_number_masked") or "").strip()


def _infer_bank_service_code(*values: Any) -> str:
    for value in values:
        text = str(value or "").strip()
        lowered = text.lower()
        if lowered in BANK_SERVICE_CODE_ALIASES:
            return lowered
        for service_code, keyword in BANK_SERVICE_NAME_KEYWORDS:
            if keyword in lowered or keyword in text:
                return service_code
    return ""


def _same_bank_account_key(account: dict[str, Any], *, business_id: str, branch_id: str, service_code: str, mask: str) -> bool:
    if str(account.get("business_id") or "").strip() != business_id:
        return False
    if str(account.get("branch_id") or "").strip() != branch_id:
        return False
    account_service = _infer_bank_service_code(
        account.get("institution_code"),
        account.get("bank_code"),
        account.get("bank_name"),
    )
    if service_code and account_service != service_code:
        return False
    account_mask = str(account.get("account_number_masked") or "").strip()
    return bool(mask and account_mask and account_mask == mask)


def _find_existing_bank_account_by_key(
    rows: list[dict[str, Any]],
    *,
    business_id: str,
    branch_id: str,
    payload: dict[str, Any],
) -> dict[str, Any] | None:
    connection_type = str(payload.get("connection_type") or "").strip().lower()
    connector_type = str(payload.get("connector_type") or "").strip().lower()
    memo = str(payload.get("memo") or "").strip()
    auto_sync = payload.get("auto_sync") is True
    is_auto_browser_account = connection_type == "browser" and (
        auto_sync
        or connector_type in {"bank-browser", "bank-quick-service"}
        or "platform_accounts" in memo
    )
    if not is_auto_browser_account:
        return None
    service_code = _infer_bank_service_code(
        payload.get("institution_code"),
        payload.get("bank_code"),
        payload.get("bank_name"),
    )
    mask = _bank_account_number_masked(payload, None)
    if not business_id or not branch_id or not service_code or not mask:
        return None
    for row in rows:
        if _same_bank_account_key(
            row,
            business_id=business_id,
            branch_id=branch_id,
            service_code=service_code,
            mask=mask,
        ):
            return row
    return None


def _bank_numeric_code_for_service(service_code: str) -> str:
    return BANK_SERVICE_CODE_ALIASES.get(service_code, ("", ""))[0]


def _apply_bank_account_fields(
    record: dict[str, Any],
    payload: dict[str, Any],
    *,
    creating: bool,
) -> dict[str, Any]:
    inferred_service = _infer_bank_service_code(
        payload.get("institution_code"),
        payload.get("bank_code"),
        payload.get("bank_name"),
        record.get("institution_code"),
        record.get("bank_code"),
        record.get("bank_name"),
    )
    if creating or payload.get("bank_code") is not None:
        bank_code = str(payload.get("bank_code") or record.get("bank_code") or "").strip()
        record["bank_code"] = bank_code or _bank_numeric_code_for_service(inferred_service)
    if creating or payload.get("bank_name") is not None:
        record["bank_name"] = str(payload.get("bank_name") or record.get("bank_name") or "").strip()
    if creating or payload.get("account_holder") is not None:
        record["account_holder"] = str(payload.get("account_holder") or record.get("account_holder") or "").strip()
    if creating or payload.get("account_alias") is not None:
        record["account_alias"] = str(payload.get("account_alias") or record.get("account_alias") or "").strip()
    if creating or payload.get("institution_code") is not None:
        record["institution_code"] = (
            str(payload.get("institution_code") or record.get("institution_code") or "").strip()
            or inferred_service
        )
    if creating or payload.get("memo") is not None:
        record["memo"] = str(payload.get("memo") or record.get("memo") or "").strip()
    if creating or payload.get("connection_type") is not None:
        record["connection_type"] = _bank_connection_type(
            payload.get("connection_type"),
            default=str(record.get("connection_type") or "mock"),
        )
    if creating or payload.get("status") is not None:
        record["status"] = _bank_account_status(
            payload.get("status"),
            default=str(record.get("status") or "needs_auth"),
        )
    if creating or payload.get("auto_sync") is not None:
        record["auto_sync"] = bool(payload.get("auto_sync"))
    if creating or payload.get("connector_type") is not None:
        connector_type = str(payload.get("connector_type") or record.get("connector_type") or "").strip()
        # 허용된 connector_type 값만 저장
        if connector_type not in {"", "bank-browser", "manual", "csv", "mock"}:
            connector_type = ""
        record["connector_type"] = connector_type
    if payload.get("last_synced_at") is not None:
        record["last_synced_at"] = str(payload.get("last_synced_at") or "").strip()
    mask = _bank_account_number_masked(payload, record)
    if creating or mask:
        record["account_number_masked"] = mask
    return record


def list_bank_accounts(
    user: dict[str, Any],
    business_id: str | None = None,
    *,
    branch_id: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="은행계좌 조회 권한이 없습니다")
    rows = _read_file_rows(BANK_ACCOUNTS_LEDGER)
    result: list[dict[str, Any]] = []
    for row in rows:
        if business_id and str(row.get("business_id") or "") != business_id:
            continue
        if branch_id and str(row.get("branch_id") or "") != branch_id:
            continue
        if status and str(row.get("status") or "") != status:
            continue
        result.append(_sanitize_bank_account(row))
    result.sort(key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""), reverse=True)
    return result


def _find_bank_account(rows: list[dict[str, Any]], account_id: str) -> dict[str, Any] | None:
    target = str(account_id or "").strip()
    return next((row for row in rows if str(row.get("id") or "") == target), None)


def _bank_account_matches_scope(account: dict[str, Any], business_id: str, branch_id: str = "") -> bool:
    if str(account.get("business_id") or "") != business_id:
        return False
    account_branch = str(account.get("branch_id") or "")
    return not branch_id or not account_branch or account_branch == branch_id


def _bank_unconfigured_collect_result(
    account: dict[str, Any],
    *,
    business_id: str,
    branch_id: str,
    date_from: str,
    date_to: str,
    reason: str,
    status: str = "needs_auth",
) -> dict[str, Any]:
    return {
        "collection": {
            "bank_account_id": str(account.get("id") or ""),
            "business_id": business_id,
            "branch_id": branch_id,
            "status": status,
            "connector_status": "NOT_CONFIGURED",
            "connection_type": str(account.get("connection_type") or ""),
            "message": reason,
            "collected_rows": 0,
            "imported_rows": 0,
            "duplicate_rows": 0,
            "matched_count": 0,
            "unmatched_count": 0,
            "last_collected_at": str(account.get("last_synced_at") or ""),
            "date_from": date_from,
            "date_to": date_to,
        },
        "transactions": [],
    }


def create_bank_account(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="은행계좌 등록 권한이 없습니다")
    business_id, branch_id = _normalize_bank_scope(payload.get("business_id"), payload.get("branch_id"))
    rows = _read_file_rows(BANK_ACCOUNTS_LEDGER)
    existing = _find_existing_bank_account_by_key(
        rows,
        business_id=business_id,
        branch_id=branch_id,
        payload=payload,
    )
    if existing is not None:
        return _sanitize_bank_account(existing)
    now = _now()
    record: dict[str, Any] = {
        "id": str(uuid4()),
        "business_id": business_id,
        "branch_id": branch_id,
        "created_at": now,
        "updated_at": now,
    }
    _apply_bank_account_fields(record, payload, creating=True)
    record = _sanitize_bank_account(record)
    rows.insert(0, record)
    _write_secure_file_rows(BANK_ACCOUNTS_LEDGER, rows)
    return _sanitize_bank_account(record)


def update_bank_account(account_id: str, payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="은행계좌 수정 권한이 없습니다")
    rows = _read_file_rows(BANK_ACCOUNTS_LEDGER)
    record = _find_bank_account(rows, account_id)
    if record is None:
        raise HTTPException(status_code=404, detail="수정할 은행계좌를 찾지 못했습니다")
    if payload.get("branch_id") is not None:
        _normalize_bank_scope(record.get("business_id"), payload.get("branch_id"))
        record["branch_id"] = str(payload.get("branch_id") or "").strip()
    _apply_bank_account_fields(record, payload, creating=False)
    record["updated_at"] = _now()
    sanitized = _sanitize_bank_account(record)
    rows = [sanitized if str(row.get("id") or "") == str(account_id) else row for row in rows]
    _write_secure_file_rows(BANK_ACCOUNTS_LEDGER, rows)
    return _sanitize_bank_account(sanitized)


BANK_CREDENTIAL_INPUT_FIELDS: tuple[tuple[str, str], ...] = (
    ("login_password", "password"),
    ("account_no", "account_no"),
    ("account_password", "account_password"),
    ("business_registration_no", "business_registration_no"),
    ("certificate_password", "certificate_password"),
)


def _branch_name_for_bank_account(branch_id: str) -> str:
    """Resolve a bank-account branch_id into the branch name used by platform_accounts."""
    branch_key = str(branch_id or "").strip()
    if not branch_key:
        return ""
    canonical = CANONICAL_BRANCH_BY_ID.get(branch_key)
    if isinstance(canonical, dict):
        name = str(canonical.get("name") or "").strip()
        if name:
            return name
    settings_data = _read_json_object("settings")
    ui_settings = settings_data.get("ui_settings") if isinstance(settings_data.get("ui_settings"), dict) else {}
    settings = _canonicalize_ui_settings(ui_settings)
    branches = settings.get("branches") if isinstance(settings.get("branches"), list) else []
    for item in branches:
        if isinstance(item, dict) and str(item.get("id") or "").strip() == branch_key:
            return str(item.get("name") or "").strip()
    return ""


def save_bank_credentials(account_id: str, payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """Encrypt and persist bank quick-service credentials for a registered bank account.

    Secrets are never written to the bank_accounts ledger.  They are encrypted with
    ``_encrypt_secret`` on a linked ``platform_accounts`` row whose ``collection_mode``
    is ``bank-quick-service`` so PC Agent browser automation can read them through
    ``_bank_quick_credentials_for_account``.
    """
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="은행 인증정보 등록 권한이 없습니다")
    account_key = str(account_id or "").strip()
    rows = _read_file_rows(BANK_ACCOUNTS_LEDGER)
    account = _find_bank_account(rows, account_key)
    if account is None:
        raise HTTPException(status_code=404, detail="인증정보를 등록할 은행계좌를 찾지 못했습니다")
    service_code = _bank_service_code_for_account(account)
    if service_code not in BANK_QUICK_SERVICE_CONFIG:
        raise HTTPException(status_code=400, detail="간편/빠른조회를 지원하지 않는 은행계좌입니다")

    business_id = str(account.get("business_id") or "").strip()
    branch_id = str(account.get("branch_id") or "").strip()
    quick_config = BANK_QUICK_SERVICE_CONFIG[service_code]
    account_mask = str(account.get("account_number_masked") or "").strip()
    login_id = str(payload.get("login_id") or payload.get("username") or "").strip()
    if not login_id:
        login_id = "|".join(
            part
            for part in (
                service_code,
                business_id,
                branch_id,
                account_mask,
            )
            if part
        )
    if not login_id:
        raise HTTPException(status_code=400, detail="은행 인증정보 식별값을 만들 수 없습니다")

    account_payload: dict[str, Any] = {
        "service": service_code,
        "username": login_id,
        "business_id": business_id,
        "branch": _branch_name_for_bank_account(branch_id),
        "institution_code": service_code,
        "collection_mode": "bank-quick-service",
        "label": str(quick_config.get("label") or service_code),
        "login_url": str(quick_config.get("login_url") or ""),
        "category": "bank",
        "auth_owner": str(payload.get("auth_owner") or "").strip(),
        "mfa_method": str(payload.get("mfa_method") or "").strip(),
        "credential_expires_at": str(payload.get("credential_expires_at") or "").strip(),
    }
    registered_fields: list[str] = []
    for input_field, secret_field in BANK_CREDENTIAL_INPUT_FIELDS:
        value = str(payload.get(input_field) or "").strip()
        if value:
            account_payload[secret_field] = value
            registered_fields.append(input_field)

    saved = upsert_account(account_payload, user)

    now = _now()
    rows = _read_file_rows(BANK_ACCOUNTS_LEDGER)
    record = _find_bank_account(rows, account_key)
    if record is None:
        raise HTTPException(status_code=404, detail="인증정보를 등록할 은행계좌를 찾지 못했습니다")
    record["platform_account_id"] = str(saved.get("id") or "")
    record["credential_service"] = service_code
    record["credential_username"] = login_id
    record["credentials_registered_at"] = now
    record["connection_type"] = "browser"
    record["connector_type"] = "bank-quick-service"
    if str(record.get("status") or "").strip() in {"", "needs_auth", "error"}:
        record["status"] = "ready"
    record["updated_at"] = now
    sanitized = _sanitize_bank_account(record)
    rows = [sanitized if str(row.get("id") or "") == account_key else row for row in rows]
    _write_secure_file_rows(BANK_ACCOUNTS_LEDGER, rows)
    return {
        "ok": True,
        "bank_account": sanitized,
        "platform_account_id": str(saved.get("id") or ""),
        "service": service_code,
        "registered_fields": registered_fields,
    }


def _bank_transaction_matches_existing_transaction(bank_row: dict[str, Any], ledger_row: dict[str, Any]) -> bool:
    bank_date = _bank_date_key(bank_row.get("occurred_at"))
    ledger_date = _bank_date_key(ledger_row.get("date") or ledger_row.get("occurred_at"))
    if bank_date and ledger_date and bank_date != ledger_date:
        return False
    bank_amount = int(bank_row.get("amount") or 0)
    ledger_amount = int(abs(_amount(ledger_row.get("amount"))))
    if bank_amount != ledger_amount:
        return False
    bank_text = " ".join(
        str(bank_row.get(key) or "") for key in ("counterparty", "memo", "raw_memo", "category")
    ).lower()
    ledger_text = " ".join(
        str(ledger_row.get(key) or "") for key in ("vendor", "memo", "channel", "category", "source")
    ).lower()
    if not bank_text or not ledger_text:
        return True
    tokens = [token for token in re.split(r"\s+", bank_text) if len(token) >= 2]
    return any(token in ledger_text for token in tokens[:4])


def _annotate_bank_matches(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, int]:
    if not rows:
        return rows, 0, 0
    existing_transactions = _read_file_rows("transactions")
    annotated: list[dict[str, Any]] = []
    matched = 0
    for row in rows:
        record = dict(row)
        if any(_bank_transaction_matches_existing_transaction(record, candidate) for candidate in existing_transactions):
            record["settlement_match"] = record.get("settlement_match") or "matched_existing_transaction"
            matched += 1
        else:
            record["settlement_match"] = record.get("settlement_match") or "unmatched"
        annotated.append(record)
    return annotated, matched, len(annotated) - matched


def _bank_transaction_source_hash(record: dict[str, Any]) -> str:
    fingerprint = json.dumps(
        {
            "business_id": record.get("business_id") or "",
            "bank_account_id": record.get("bank_account_id") or "",
            "occurred_at": record.get("occurred_at") or "",
            "direction": record.get("direction") or "",
            "amount": record.get("amount") or 0,
            "counterparty": record.get("counterparty") or "",
            "raw_memo": record.get("raw_memo") or record.get("memo") or "",
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()


def _coerce_bank_db_value(value: Any, pg_type: str) -> Any:
    """Coerce a bank-ledger value to the codec expected by the live PostgreSQL column."""
    if value is None:
        return None
    if pg_type in {"text", "varchar", "bpchar"}:
        return str(value)
    if value == "":
        return None if pg_type in {"date", "timestamp", "timestamptz", "uuid"} else value
    if pg_type == "uuid":
        return value if isinstance(value, UUID) else UUID(str(value))
    if pg_type == "date":
        parsed = _pg_ts(value)
        return parsed.date() if parsed else None
    if pg_type in {"timestamp", "timestamptz"}:
        return _pg_ts(value)
    if pg_type in {"int2", "int4", "int8"}:
        return int(value)
    return value


async def _db_insert_bank_transactions(records: list[dict[str, Any]]) -> set[str] | None:
    """Insert canonical rows into the operational ledger using its installed columns."""
    if not records:
        return set()
    import asyncpg

    table = "yeoljeong_bank_transactions"
    allowed_values = {
        "id": lambda row: row.get("id"),
        "business_id": lambda row: row.get("business_id"),
        "branch_id": lambda row: row.get("branch_id"),
        "bank_account_id": lambda row: row.get("bank_account_id"),
        "occurred_at": lambda row: row.get("occurred_at"),
        "occurred_date": lambda row: row.get("occurred_at"),
        "posted_at": lambda row: row.get("posted_at"),
        "direction": lambda row: row.get("direction"),
        "amount": lambda row: row.get("amount"),
        "balance": lambda row: row.get("balance"),
        "counterparty": lambda row: row.get("counterparty"),
        "memo": lambda row: row.get("memo"),
        "raw_memo": lambda row: row.get("raw_memo"),
        "category": lambda row: row.get("category"),
        "platform_match": lambda row: row.get("platform_match"),
        "settlement_match": lambda row: row.get("settlement_match"),
        "source": lambda row: row.get("source"),
        "source_hash": lambda row: row.get("source_hash"),
        "imported_at": lambda row: row.get("imported_at"),
        "created_at": lambda row: row.get("imported_at"),
        "updated_at": lambda row: row.get("imported_at"),
    }
    conn = await asyncpg.connect(_db_url(), timeout=5)
    try:
        column_rows = await conn.fetch(
            """
            SELECT column_name, data_type, udt_name, is_nullable, column_default,
                   identity_generation, is_generated
              FROM information_schema.columns
             WHERE table_schema = 'public' AND table_name = $1
            """,
            table,
        )
        column_types = {str(row["column_name"]): str(row["udt_name"] or row["data_type"] or "") for row in column_rows}
        required_columns = {"id", "business_id", "bank_account_id", "occurred_at", "direction", "amount", "source_hash"}
        if not required_columns.issubset(column_types):
            return None
        unsupported_required = {
            str(row["column_name"])
            for row in column_rows
            if str(row.get("is_nullable") or "").upper() == "NO"
            and row.get("column_default") is None
            and not row.get("identity_generation")
            and str(row.get("is_generated") or "NEVER").upper() == "NEVER"
            and str(row["column_name"]) not in allowed_values
        }
        if unsupported_required:
            return None
        columns = [name for name in allowed_values if name in column_types]
        non_nullable = {
            str(row["column_name"])
            for row in column_rows
            if str(row.get("is_nullable") or "").upper() == "NO"
            and row.get("column_default") is None
            and not row.get("identity_generation")
            and str(row.get("is_generated") or "NEVER").upper() == "NEVER"
        }
        placeholders = ", ".join(f"${index}" for index in range(1, len(columns) + 1))
        query = (
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders}) "
            "ON CONFLICT DO NOTHING RETURNING source_hash"
        )
        prepared_values: list[list[Any]] = []
        for record in records:
            values = [
                _coerce_bank_db_value(allowed_values[column](record), column_types[column])
                for column in columns
            ]
            if any(value is None for column, value in zip(columns, values) if column in non_nullable):
                return None
            prepared_values.append(values)
        inserted_hashes: set[str] = set()
        async with conn.transaction():
            for values in prepared_values:
                inserted = await conn.fetchval(query, *values)
                if inserted:
                    inserted_hashes.add(str(inserted))
        return inserted_hashes
    finally:
        await conn.close()


def _normalize_bank_transaction(
    entry: dict[str, Any],
    *,
    business_id: str,
    branch_id: str,
    bank_account_id: str,
    source: str,
    now: str,
) -> dict[str, Any]:
    direction = _bank_direction(entry.get("direction"))
    if direction not in BANK_TRANSACTION_DIRECTIONS:
        raise HTTPException(status_code=400, detail="거래 방향(direction)은 in 또는 out 이어야 합니다")
    occurred_at = _transaction_date(entry.get("occurred_at"))
    if not occurred_at:
        raise HTTPException(status_code=400, detail="거래 발생일시(occurred_at)가 필요합니다")
    balance_value = entry.get("balance")
    record = {
        "id": str(entry.get("id") or uuid4()),
        "business_id": business_id,
        "branch_id": branch_id,
        "bank_account_id": bank_account_id,
        "occurred_at": occurred_at,
        "posted_at": _transaction_date(entry.get("posted_at")) if entry.get("posted_at") else "",
        "direction": direction,
        "amount": abs(_amount(entry.get("amount"))),
        "balance": _amount(balance_value) if balance_value not in (None, "") else None,
        "counterparty": str(entry.get("counterparty") or "").strip(),
        "memo": str(entry.get("memo") or "").strip(),
        "raw_memo": str(entry.get("raw_memo") or entry.get("memo") or "").strip(),
        "category": str(entry.get("category") or "").strip()
        or _transaction_category(" ".join(str(entry.get(k) or "") for k in ("counterparty", "memo", "raw_memo"))),
        "platform_match": str(entry.get("platform_match") or "").strip(),
        "settlement_match": str(entry.get("settlement_match") or "").strip(),
        "source": str(entry.get("source") or source or "manual").strip(),
        "imported_at": now,
    }
    # Incoming hashes are untrusted and older hashes were not account-scoped.
    # Always derive the canonical key after the server has fixed the scope.
    record["source_hash"] = _bank_transaction_source_hash(record)
    return record


def record_bank_transactions(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """Idempotently append bank ledger rows (manual/CSV/mock). Dedup by source_hash."""
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="은행거래 원장 기록 권한이 없습니다")
    business_id, branch_id = _normalize_bank_scope(payload.get("business_id"), payload.get("branch_id"))
    bank_account_id = str(payload.get("bank_account_id") or "").strip()
    if not bank_account_id:
        raise HTTPException(status_code=400, detail="bank_account_id가 필요합니다")
    accounts = _read_file_rows(BANK_ACCOUNTS_LEDGER)
    account = _find_bank_account(accounts, bank_account_id)
    if account is None or str(account.get("business_id") or "") != business_id:
        raise HTTPException(status_code=404, detail="등록된 은행계좌를 찾지 못했습니다")
    if branch_id and not _bank_account_matches_scope(account, business_id, branch_id):
        raise HTTPException(status_code=400, detail="선택한 은행계좌와 지점 범위가 일치하지 않습니다")
    entries = payload.get("transactions") or payload.get("rows") or []
    if not isinstance(entries, list):
        raise HTTPException(status_code=400, detail="transactions는 배열이어야 합니다")
    existing = _read_file_rows(BANK_TRANSACTIONS_LEDGER)
    existing_hashes = {str(row.get("source_hash") or "") for row in existing}
    db_enabled = _db_available()
    candidate_hashes: set[str] = set()
    now = _now()
    imported: list[dict[str, Any]] = []
    duplicate_rows = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        record = _normalize_bank_transaction(
            entry,
            business_id=business_id,
            branch_id=branch_id or str(account.get("branch_id") or ""),
            bank_account_id=bank_account_id,
            source=str(payload.get("source") or "manual"),
            now=now,
        )
        if record["source_hash"] in candidate_hashes or (not db_enabled and record["source_hash"] in existing_hashes):
            duplicate_rows += 1
            continue
        candidate_hashes.add(record["source_hash"])
        imported.append(record)
    if imported and db_enabled:
        db_inserted_hashes = _run_db(_db_insert_bank_transactions(imported))
        if db_inserted_hashes is None:
            raise HTTPException(status_code=503, detail="은행거래 DB 원장 반영에 실패했습니다")
        db_duplicate_rows = len(imported) - len(db_inserted_hashes)
        if db_duplicate_rows:
            duplicate_rows += db_duplicate_rows
            imported = [row for row in imported if row["source_hash"] in db_inserted_hashes]
    if imported:
        mirror_rows = [row for row in imported if row["source_hash"] not in existing_hashes]
        if mirror_rows:
            _write_secure_file_rows(BANK_TRANSACTIONS_LEDGER, mirror_rows + existing)
        for row in accounts:
            if str(row.get("id") or "") == bank_account_id:
                row["last_synced_at"] = now
                row["updated_at"] = now
                break
        _write_secure_file_rows(BANK_ACCOUNTS_LEDGER, accounts)
    return {
        "import": {
            "bank_account_id": bank_account_id,
            "business_id": business_id,
            "imported_rows": len(imported),
            "duplicate_rows": duplicate_rows,
        },
        "transactions": imported,
    }


def _bank_transaction_from_csv_row(raw: dict[str, str], *, source: str) -> dict[str, Any]:
    incoming = _amount(
        _first_present(raw, "입금액", "입금", "입금금액", "맡기신금액", "받으신금액", "deposit", "credit")
    )
    outgoing = _amount(
        _first_present(raw, "출금액", "출금", "출금금액", "찾으신금액", "지급금액", "withdrawal", "debit")
    )
    signed_amount = _amount(_first_present(raw, "거래금액", "금액", "amount"))
    if incoming:
        direction = "in"
        amount = incoming
    elif outgoing:
        direction = "out"
        amount = outgoing
    elif signed_amount < 0:
        direction = "out"
        amount = abs(signed_amount)
    else:
        direction = _bank_direction(_first_present(raw, "입출금", "구분", "거래구분", "direction")) or "in"
        amount = abs(signed_amount)
    occurred_at = (
        raw.get("거래일시")
        or raw.get("일시")
        or " ".join(
            item
            for item in (
                raw.get("거래일자") or raw.get("거래일") or raw.get("일자") or raw.get("날짜") or "",
                raw.get("거래시간") or raw.get("시간") or "",
            )
            if item
        )
    )
    memo = (
        raw.get("적요")
        or raw.get("거래내용")
        or raw.get("내용")
        or raw.get("기재내용")
        or raw.get("메모")
        or raw.get("memo")
        or ""
    )
    counterparty = (
        raw.get("보낸분/받는분")
        or raw.get("보낸분")
        or raw.get("받는분")
        or raw.get("거래처")
        or raw.get("상대계좌예금주")
        or raw.get("counterparty")
        or ""
    )
    return {
        "occurred_at": occurred_at,
        "posted_at": raw.get("기산일") or raw.get("처리일") or "",
        "direction": direction,
        "amount": amount,
        "balance": _first_present(raw, "잔액", "balance"),
        "counterparty": counterparty,
        "memo": memo,
        "raw_memo": memo or " / ".join(value for value in raw.values() if value),
        "category": raw.get("분류") or raw.get("카테고리") or "",
        "source": source,
    }


def _bank_header_key(value: Any) -> str:
    return re.sub(r"[\s\n\r\t()\[\]{}_-]+", "", str(value or "").strip()).lower()


_BANK_CANONICAL_HEADER_BY_KEY = {
    _bank_header_key(header): header
    for header in (
        *BANK_DATE_HEADERS,
        *BANK_AMOUNT_HEADERS,
        "거래시간", "시간", "입출금", "구분", "거래구분", "direction",
        "적요", "거래내용", "내용", "기재내용", "메모", "memo",
        "보낸분/받는분", "보낸분", "받는분", "거래처", "상대계좌예금주", "counterparty",
        "기산일", "처리일", "잔액", "balance", "분류", "카테고리",
    )
}


def _bank_canonical_header(value: Any) -> str:
    original = str(value or "").strip()
    return _BANK_CANONICAL_HEADER_BY_KEY.get(_bank_header_key(original), original)


def _bank_header_indexes(row: tuple[Any, ...] | list[Any]) -> tuple[list[str], bool]:
    headers = [_bank_canonical_header(value) for value in row]
    keys = {_bank_header_key(value) for value in headers if value not in (None, "")}
    date_keys = {_bank_header_key(value) for value in BANK_DATE_HEADERS}
    amount_keys = {_bank_header_key(value) for value in BANK_AMOUNT_HEADERS}
    return headers, bool(keys & date_keys) and bool(keys & amount_keys)


def _bank_rows_from_table(rows: Any, *, source: str) -> list[dict[str, Any]]:
    header: list[str] | None = None
    transactions: list[dict[str, Any]] = []
    for row_number, values in enumerate(rows, start=1):
        if row_number > BANK_STATEMENT_MAX_ROWS + 1:
            raise HTTPException(status_code=400, detail=f"은행 파일은 최대 {BANK_STATEMENT_MAX_ROWS:,}행까지 지원합니다")
        cells = list(values)
        if len(cells) > BANK_STATEMENT_MAX_COLUMNS:
            raise HTTPException(status_code=400, detail=f"은행 파일은 최대 {BANK_STATEMENT_MAX_COLUMNS}열까지 지원합니다")
        if header is None:
            candidate, valid = _bank_header_indexes(cells)
            if valid:
                header = candidate
            continue
        raw = {
            key: str(cells[index] if index < len(cells) and cells[index] is not None else "").strip()
            for index, key in enumerate(header)
            if key
        }
        if any(raw.values()):
            transactions.append(_bank_transaction_from_csv_row(raw, source=source))
    if header is None:
        raise HTTPException(status_code=400, detail="은행 파일에 거래일과 금액 필수 헤더가 필요합니다")
    return transactions


def _validate_bank_statement_file(filename: Any, content_type: Any, data: bytes) -> tuple[str, str]:
    safe_name = Path(str(filename or "bank-transactions.csv")).name
    extension = Path(safe_name).suffix.lower()
    if extension == ".xls":
        raise HTTPException(status_code=400, detail=".xls 파일은 .xlsx 또는 CSV로 저장한 뒤 업로드하십시오")
    if extension not in BANK_STATEMENT_EXTENSIONS:
        raise HTTPException(status_code=400, detail="은행 파일은 CSV, XLSX, XLSM 형식만 지원합니다")
    mime = str(content_type or "").split(";", 1)[0].strip().lower()
    if mime not in BANK_STATEMENT_MIME_TYPES[extension]:
        raise HTTPException(status_code=400, detail="파일 확장자와 MIME 형식이 일치하지 않습니다")
    if not data:
        raise HTTPException(status_code=400, detail="빈 은행 파일은 업로드할 수 없습니다")
    if len(data) > BANK_STATEMENT_MAX_BYTES:
        raise HTTPException(status_code=413, detail="은행 파일은 10MB 이하여야 합니다")
    return safe_name, extension


def _validate_excel_archive(data: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            total_size = 0
            for item in archive.infolist():
                total_size += item.file_size
                if total_size > BANK_STATEMENT_MAX_EXPANDED_BYTES:
                    raise HTTPException(status_code=400, detail="압축 해제 크기가 너무 큰 Excel 파일입니다")
                if item.file_size > 1_000_000 and item.compress_size > 0 and item.file_size / item.compress_size > 200:
                    raise HTTPException(status_code=400, detail="비정상 압축률의 Excel 파일입니다")
    except HTTPException:
        raise
    except (zipfile.BadZipFile, OSError) as exc:
        raise HTTPException(status_code=400, detail="손상되었거나 암호화된 Excel 파일입니다") from exc


def import_bank_transaction_file(
    payload: dict[str, Any], data: bytes, user: dict[str, Any]
) -> dict[str, Any]:
    """Parse a bank statement from bytes and persist through the canonical ledger path."""
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="은행거래 파일 반영 권한이 없습니다")
    filename, extension = _validate_bank_statement_file(payload.get("filename"), payload.get("content_type"), data)
    source = str(payload.get("source") or "file-upload").strip() or "file-upload"
    sheet_count = 1
    if extension == ".csv":
        decoded = _decode_csv(data)
        delimiter = _csv_delimiter(decoded)
        transactions = _bank_rows_from_table(csv.reader(decoded.splitlines(), delimiter=delimiter), source=source)
    else:
        _validate_excel_archive(data)
        try:
            workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_vba=False)
        except (InvalidFileException, OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
            raise HTTPException(status_code=400, detail="손상되었거나 암호화된 Excel 파일입니다") from exc
        try:
            sheet_count = len(workbook.worksheets)
            transactions = []
            header_error: HTTPException | None = None
            for sheet in workbook.worksheets:
                if sheet.max_row > BANK_STATEMENT_MAX_ROWS + 1 or sheet.max_column > BANK_STATEMENT_MAX_COLUMNS:
                    raise HTTPException(status_code=400, detail="Excel 행 또는 열 상한을 초과했습니다")
                try:
                    transactions.extend(_bank_rows_from_table(sheet.iter_rows(values_only=True), source=source))
                except HTTPException as exc:
                    if "필수 헤더" not in str(exc.detail):
                        raise
                    header_error = exc
            if not transactions and header_error:
                raise header_error
        finally:
            workbook.close()
    result = record_bank_transactions(
        {
            "business_id": payload.get("business_id") or MIA_BUSINESS_ID,
            "branch_id": payload.get("branch_id") or "",
            "bank_account_id": payload.get("bank_account_id") or "",
            "source": source,
            "transactions": transactions,
        },
        user,
    )
    metadata = {
        "filename": filename,
        "format": extension.removeprefix("."),
        "sheet_count": sheet_count,
        "parsed_rows": len(transactions),
        "imported_rows": result["import"]["imported_rows"],
        "duplicate_rows": result["import"]["duplicate_rows"],
    }
    return {**result, **metadata, "import": {**result["import"], **metadata, "source": source}}


def import_bank_transaction_csv(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="은행거래 CSV 반영 권한이 없습니다")
    csv_text = str(payload.get("csv_text") or "")
    if not csv_text.strip():
        raise HTTPException(status_code=400, detail="은행 거래 CSV 내용이 필요합니다")
    filename = Path(str(payload.get("filename") or "bank-transactions.csv")).name
    source = str(payload.get("source") or "csv").strip() or "csv"
    decoded = _decode_csv(csv_text.encode("utf-8-sig"))
    transactions = _bank_rows_from_table(
        csv.reader(decoded.splitlines(), delimiter=_csv_delimiter(decoded)),
        source=source,
    )
    result = record_bank_transactions(
        {
            "business_id": payload.get("business_id") or MIA_BUSINESS_ID,
            "branch_id": payload.get("branch_id") or "",
            "bank_account_id": payload.get("bank_account_id") or "",
            "source": source,
            "transactions": transactions,
        },
        user,
    )
    return {
        **result,
        "import": {
            **result["import"],
            "filename": filename,
            "source": source,
            "parsed_rows": len(transactions),
        },
    }


def collect_bank_account_transactions(account_id: str, payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """Run the configured safe bank connector for one account.

    Real bank login/open-banking connectors intentionally return NOT_CONFIGURED until
    a certified provider or vetted browser connector is attached.
    connection_type="browser" routes to the PC Agent / Browser Bridge connector.
    """
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="은행 자동수집 실행 권한이 없습니다")
    accounts = _read_file_rows(BANK_ACCOUNTS_LEDGER)
    account = _find_bank_account(accounts, account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="수집할 은행계좌를 찾지 못했습니다")
    business_id, requested_branch_id = _normalize_bank_scope(
        payload.get("business_id") or account.get("business_id"),
        payload.get("branch_id") or account.get("branch_id") or "",
    )
    if not _bank_account_matches_scope(account, business_id, requested_branch_id):
        raise HTTPException(status_code=404, detail="사업자/지점 범위에 맞는 은행계좌를 찾지 못했습니다")

    date_from, date_to = _valid_range_bounds(payload.get("date_from"), payload.get("date_to"))
    connection_type = _bank_connection_type(account.get("connection_type"), default="mock")
    branch_id = requested_branch_id or str(account.get("branch_id") or "")

    if str(account.get("status") or "") in {"paused", "error"}:
        return _bank_unconfigured_collect_result(
            account,
            business_id=business_id,
            branch_id=branch_id,
            date_from=date_from,
            date_to=date_to,
            status=str(account.get("status") or "paused"),
            reason="계좌 상태가 active가 아니어서 자동수집을 실행하지 않았습니다.",
        )
    if connection_type not in BANK_CONFIGURED_COLLECTION_TYPES:
        return _bank_unconfigured_collect_result(
            account,
            business_id=business_id,
            branch_id=branch_id,
            date_from=date_from,
            date_to=date_to,
            reason="오픈뱅킹/은행 실시간 조회 커넥터가 아직 연결되지 않았습니다. CSV/수동 대체 수집을 사용하십시오.",
        )

    # ── Browser connector path ───────────────────────────────────────────────
    if connection_type == "browser":
        return _collect_bank_via_browser(
            account,
            payload,
            business_id=business_id,
            branch_id=branch_id,
            date_from=date_from,
            date_to=date_to,
            user=user,
        )

    entries = payload.get("transactions") or payload.get("rows") or []
    if not isinstance(entries, list):
        raise HTTPException(status_code=400, detail="transactions는 배열이어야 합니다")
    # mock 커넥터: 페이로드에 거래 없으면 테스트용 결정적 데이터를 자동 생성.
    if connection_type == "mock" and not entries:
        effective_date = date_from or _bank_date_key(_now())
        entries = [
            {
                "occurred_at": effective_date + " 10:00:00",
                "direction": "in",
                "amount": 1_000_000,
                "counterparty": "mock-deposit",
                "memo": "Mock 입금 테스트",
                "raw_memo": "Mock 입금 테스트",
                "source": "mock",
            },
            {
                "occurred_at": effective_date + " 14:00:00",
                "direction": "out",
                "amount": 300_000,
                "counterparty": "mock-withdrawal",
                "memo": "Mock 출금 테스트",
                "raw_memo": "Mock 출금 테스트",
                "source": "mock",
            },
        ]
    scoped_entries = [
        entry
        for entry in entries
        if isinstance(entry, dict) and _bank_within_range(entry.get("occurred_at"), date_from, date_to)
    ]
    annotated_entries, matched_count, unmatched_count = _annotate_bank_matches(scoped_entries)
    result = record_bank_transactions(
        {
            "business_id": business_id,
            "branch_id": branch_id,
            "bank_account_id": account_id,
            "source": str(payload.get("source") or connection_type),
            "transactions": annotated_entries,
        },
        user,
    )
    imported_rows = int(result.get("import", {}).get("imported_rows") or 0)
    duplicate_rows = int(result.get("import", {}).get("duplicate_rows") or 0)
    account_after = _find_bank_account(_read_file_rows(BANK_ACCOUNTS_LEDGER), account_id) or account
    imported_transactions = result.get("transactions") or []
    total_in = sum(int(row.get("amount") or 0) for row in imported_transactions if row.get("direction") == "in")
    total_out = sum(int(row.get("amount") or 0) for row in imported_transactions if row.get("direction") == "out")
    status = "completed" if imported_rows else "no_records"
    return {
        **result,
        "collection": {
            "bank_account_id": account_id,
            "business_id": business_id,
            "branch_id": branch_id,
            "status": status,
            "connector_status": "CONFIGURED",
            "connection_type": connection_type,
            "message": "은행 거래 수집이 완료되었습니다." if imported_rows else "신규 수집 거래가 없습니다.",
            "collected_rows": len(scoped_entries),
            "imported_rows": imported_rows,
            "duplicate_rows": duplicate_rows,
            "matched_count": matched_count,
            "unmatched_count": unmatched_count,
            "total_in": total_in,
            "total_out": total_out,
            "net_amount": total_in - total_out,
            "last_collected_at": str(account_after.get("last_synced_at") or ""),
            "date_from": date_from,
            "date_to": date_to,
        },
    }


def _run_bank_browser_async(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    close = getattr(coro, "close", None)
    if callable(close):
        close()
    raise RuntimeError("bank browser automation cannot run inside an active event loop")


async def _with_bank_browser_timeout(coro_factory: Any, timeout_seconds: float) -> Any:
    return await asyncio.wait_for(coro_factory(), timeout=max(1.0, float(timeout_seconds or 1.0)))


def _bank_service_code_for_account(account: dict[str, Any]) -> str:
    institution_code = str(account.get("institution_code") or "").strip()
    if institution_code in BANK_QUICK_SERVICE_CONFIG:
        return institution_code
    bank_code = str(account.get("bank_code") or "").strip()
    bank_name = str(account.get("bank_name") or "").strip()
    if bank_code == "088" or "신한" in bank_name:
        return "shinhan_business"
    if bank_code == "003" or "기업" in bank_name or "IBK" in bank_name.upper():
        return "ibk_business"
    return ""


def _pc_agent_route_execute_json(payload: dict[str, Any], timeout_seconds: float = 25.0) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    urls = [
        str(os.getenv("AADS_PC_AGENT_ROUTE_EXECUTE_URL") or "").strip(),
        "http://127.0.0.1:8080/api/v1/pc-agent/route-execute",
        "http://aads-server:8080/api/v1/pc-agent/route-execute",
        "http://aads-server-green:8080/api/v1/pc-agent/route-execute",
    ]
    seen: set[str] = set()
    for url in [u for u in urls if u and not (u in seen or seen.add(u))]:
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=max(1.0, float(timeout_seconds or 1.0))) as response:
                parsed = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                parsed = json.loads(exc.read().decode("utf-8", errors="ignore"))
            except Exception:
                continue
            detail = parsed.get("detail") if isinstance(parsed, dict) else None
            if isinstance(detail, dict):
                return detail
            if isinstance(parsed, dict):
                return parsed
            continue
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def _bank_browser_tabs_from_route_result(result: dict[str, Any]) -> list[dict[str, Any]]:
    candidates = [
        result.get("tabs"),
        (result.get("result") or {}).get("tabs") if isinstance(result.get("result"), dict) else None,
        ((result.get("result") or {}).get("result") or {}).get("tabs")
        if isinstance(result.get("result"), dict) and isinstance((result.get("result") or {}).get("result"), dict)
        else None,
    ]
    for candidate in candidates:
        if isinstance(candidate, list):
            return [item for item in candidate if isinstance(item, dict)]
    return []


def _reset_shinhan_timeout_probe_to_idpw(
    *,
    browser_work_key: str,
    browser_agent_id: str,
    portal_url: str,
    browser_preferred_port: int | None,
    timeout_seconds: float,
) -> dict[str, str]:
    diagnostics: dict[str, str] = {"attempted": "1"}
    close_payload = {
        "command_type": "browser_close_tab",
        "agent_id": browser_agent_id,
        "job_type": "financial_exclusive",
        "required_capabilities": ["interactive_browser"],
        "queue_if_busy": True,
        "wait_for_turn": True,
        "queue_wait_timeout_seconds": min(45.0, max(10.0, timeout_seconds / 4.0)),
        "lease_ttl_seconds": 90,
        "command_timeout_seconds": 15,
        "params": {
            "work_key": browser_work_key,
            "url_pattern": "fincert|yeskey|cert",
            "keep_last": False,
        },
    }
    close_result = _pc_agent_route_execute_json(close_payload, timeout_seconds=min(75.0, max(25.0, timeout_seconds / 2.0)))
    diagnostics["certificate_tab_close_status"] = str(close_result.get("status") or "")[:40]
    close_tabs = _bank_browser_tabs_from_route_result(close_result)
    if close_tabs:
        diagnostics["certificate_tab_close_remaining_tabs"] = str(len(close_tabs))
    close_data = close_result.get("data") if isinstance(close_result.get("data"), dict) else {}
    close_nested = close_result.get("result") if isinstance(close_result.get("result"), dict) else {}
    if not close_data and isinstance(close_nested.get("result"), dict):
        close_data = close_nested.get("result") or {}
    elif not close_data and isinstance(close_nested.get("data"), dict):
        close_data = close_nested.get("data") or {}
    if isinstance(close_data, dict) and "closed" in close_data:
        diagnostics["certificate_tab_closed"] = str(int(close_data.get("closed") or 0))

    launch_params: dict[str, Any] = {
        "work_key": browser_work_key,
        "url": portal_url,
        "new_window": False,
        "ready_timeout_seconds": 20,
    }
    if browser_preferred_port:
        launch_params["preferred_port"] = browser_preferred_port
    launch_result = _pc_agent_route_execute_json(
        {
            "command_type": "browser_launch",
            "agent_id": browser_agent_id,
            "job_type": "financial_exclusive",
            "required_capabilities": ["interactive_browser"],
            "queue_if_busy": True,
            "wait_for_turn": True,
            "queue_wait_timeout_seconds": min(60.0, max(15.0, timeout_seconds / 3.0)),
            "lease_ttl_seconds": 120,
            "command_timeout_seconds": 35,
            "params": launch_params,
        },
        timeout_seconds=min(110.0, max(55.0, timeout_seconds / 2.0)),
    )
    diagnostics["work_key_relaunch_status"] = str(launch_result.get("status") or "")[:40]
    launch_result_block = launch_result.get("result") if isinstance(launch_result.get("result"), dict) else {}
    launch_data = launch_result.get("data") if isinstance(launch_result.get("data"), dict) else {}
    if not launch_data and isinstance(launch_result_block.get("result"), dict):
        launch_data = launch_result_block.get("result") or {}
    elif not launch_data and isinstance(launch_result_block.get("data"), dict):
        launch_data = launch_result_block.get("data") or {}
    if isinstance(launch_data, dict):
        diagnostics["work_key_relaunch_cdp_ready"] = "1" if launch_data.get("cdp_ready") else "0"
        diagnostics["work_key_relaunch_navigated"] = "1" if launch_data.get("navigated") else "0"
    return diagnostics


def _probe_bank_browser_timeout_state(
    *,
    browser_work_key: str,
    browser_agent_id: str,
    timeout_seconds: float,
    prefer_saved_idpw_login: bool = False,
    portal_url: str = "",
    browser_preferred_port: int | None = None,
) -> dict[str, Any] | None:
    if not browser_work_key or not browser_agent_id:
        return None
    route_result = _pc_agent_route_execute_json(
        {
            "command_type": "browser_tabs",
            "agent_id": browser_agent_id,
            "job_type": "financial_exclusive",
            "required_capabilities": ["interactive_browser"],
            "queue_if_busy": True,
            "wait_for_turn": True,
            "queue_wait_timeout_seconds": min(45.0, max(10.0, float(timeout_seconds or 20.0) / 4.0)),
            "lease_ttl_seconds": 90,
            "command_timeout_seconds": min(20.0, max(5.0, float(timeout_seconds or 20.0))),
            "params": {
                "work_key": browser_work_key,
                "timeout": min(20.0, max(5.0, float(timeout_seconds or 20.0))),
            },
        },
        timeout_seconds=min(75.0, max(25.0, float(timeout_seconds or 25.0) / 2.0)),
    )
    tabs = _bank_browser_tabs_from_route_result(route_result)
    tab_text = " ".join(
        f"{str(tab.get('title') or '')} {str(tab.get('url') or '')}".lower()
        for tab in tabs
    )
    if "4user.yeskey.or.kr/fincert" in tab_text or "fincert" in tab_text:
        reset_diagnostics: dict[str, str] = {}
        if prefer_saved_idpw_login:
            reset_diagnostics = _reset_shinhan_timeout_probe_to_idpw(
                browser_work_key=browser_work_key,
                browser_agent_id=browser_agent_id,
                portal_url=portal_url or BANK_QUICK_SERVICE_CONFIG["shinhan_business"]["login_url"],
                browser_preferred_port=browser_preferred_port,
                timeout_seconds=timeout_seconds,
            )
            return {
                "status": "action_required",
                "error_code": "BANK_BROWSER_IDPW_RETRY_REQUIRED",
                "rows": [],
                "row_count": 0,
                "diagnostics": {
                    "browser_work_key": browser_work_key,
                    "browser_agent_id": browser_agent_id,
                    "browser_timeout_seconds": str(int(timeout_seconds)),
                    "last_observed_stage": "financial certificate iframe",
                    "screen_state": "login_required",
                    "screen_reason_code": "SHINHAN_FINCERT_TIMEOUT_BUT_IDPW_CONFIGURED",
                    "screen_requires_operator": "0",
                    "screen_suggested_action": "retry_saved_idpw_login_same_work_key",
                    "suggested_action": "retry_saved_idpw_login_same_work_key",
                    "shinhan_auth_challenge_policy": "prefer_saved_idpw_login",
                    "shinhan_timeout_idpw_reset": reset_diagnostics,
                    "pc_agent_probe_status": str(route_result.get("status") or ""),
                    "pc_agent_probe_tab_count": str(len(tabs)),
                },
                "message": "신한 금융인증서 탭이 감지됐지만 저장된 ID/PW 로그인 설정이 있으므로 금융인증서 완료 대신 같은 work key에서 ID/PW 로그인으로 재시도하십시오.",
            }
        return {
            "status": "action_required",
            "error_code": "BANK_BROWSER_AUTH_CHALLENGE_DETECTED",
            "rows": [],
            "row_count": 0,
            "diagnostics": {
                "browser_work_key": browser_work_key,
                "browser_agent_id": browser_agent_id,
                "browser_timeout_seconds": str(int(timeout_seconds)),
                "last_observed_stage": "financial certificate iframe",
                "screen_state": "certificate_password_required",
                "screen_reason_code": "SHINHAN_FINCERT_IFRAME_DETECTED_AFTER_TIMEOUT",
                "screen_requires_operator": "1",
                "screen_suggested_action": "complete_financial_certificate_then_retry_same_work_key",
                "suggested_action": "complete_financial_certificate_then_retry_same_work_key",
                "pc_agent_probe_status": str(route_result.get("status") or ""),
                "pc_agent_probe_tab_count": str(len(tabs)),
            },
            "message": "신한 금융인증서 입력 화면이 감지됐습니다. 전용 PC에서 인증을 완료한 뒤 같은 work key로 재시도하십시오.",
        }
    return None


def _branch_names_for_bank_match(branch_id: str) -> set[str]:
    branch_text = str(branch_id or "").strip()
    names = {branch_text} if branch_text else set()
    for item in CANONICAL_BRANCHES:
        if str(item.get("id") or "") == branch_text:
            names.add(str(item.get("name") or ""))
            names.add(str(item.get("label") or ""))
    return {name for name in names if name}


def _branch_id_for_financial_scope(business_id: str, branch: str) -> str:
    business_key = str(business_id or "").strip()
    branch_text = BRANCH_ALIASES.get(str(branch or "").strip(), str(branch or "").strip())
    if not business_key or not branch_text:
        return ""
    settings_data = _read_json_object("settings")
    ui_settings = settings_data.get("ui_settings") if isinstance(settings_data.get("ui_settings"), dict) else {}
    settings = _canonicalize_ui_settings(ui_settings)
    branches = settings.get("branches") if isinstance(settings.get("branches"), list) else []
    for item in [*branches, *CANONICAL_BRANCHES]:
        if not isinstance(item, dict):
            continue
        item_business = str(item.get("businessId") or item.get("business_id") or "").strip()
        item_id = str(item.get("id") or "").strip()
        item_name = BRANCH_ALIASES.get(str(item.get("name") or "").strip(), str(item.get("name") or "").strip())
        if item_business == business_key and branch_text in {item_id, item_name}:
            return item_id
    return ""


def _bank_account_for_financial_service(
    service_code: str,
    *,
    business_id: str,
    branch_id: str,
) -> dict[str, Any] | None:
    rows = _read_file_rows(BANK_ACCOUNTS_LEDGER)
    candidates: list[dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else []:
        if str(row.get("business_id") or "").strip() != business_id:
            continue
        row_branch_id = str(row.get("branch_id") or "").strip()
        if branch_id and row_branch_id and row_branch_id != branch_id:
            continue
        if str(row.get("status") or "active").strip() not in {"active", ""}:
            continue
        if _bank_service_code_for_account(row) != service_code:
            continue
        candidates.append(row)
    if not candidates:
        return None
    candidates.sort(
        key=lambda row: (
            str(row.get("connection_type") or "") == "browser",
            bool(row.get("auto_sync")),
            str(row.get("updated_at") or row.get("created_at") or ""),
        ),
        reverse=True,
    )
    return candidates[0]


def _bank_quick_credentials_for_account(
    account: dict[str, Any],
    *,
    business_id: str,
    branch_id: str,
    tenant_id: str = "",
) -> dict[str, str]:
    """Return decrypted read-only bank quick-service credentials for browser fill.

    Values are used only inside PC Agent browser automation and must not be
    copied into diagnostics, logs, or API responses.
    """
    service_code = _bank_service_code_for_account(account)
    if not service_code:
        return {}
    branch_names = _branch_names_for_bank_match(branch_id or str(account.get("branch_id") or ""))
    rows = _read("platform_accounts")
    candidates: list[dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else []:
        if str(row.get("service") or "").strip() != service_code:
            continue
        if str(row.get("collection_mode") or "").strip() != "bank-quick-service":
            continue
        if business_id and str(row.get("business_id") or "").strip() != business_id:
            continue
        row_branch = str(row.get("branch") or "").strip()
        if branch_names and row_branch and row_branch not in branch_names:
            continue
        candidates.append(row)
    if not candidates:
        return {}
    linked_platform_id = str(account.get("platform_account_id") or "").strip()
    credential_username = str(account.get("credential_username") or "").strip().lower()
    account_mask = str(account.get("account_number_masked") or "").strip()

    def _candidate_rank(row: dict[str, Any]) -> tuple[int, int, int, str]:
        """Prefer the explicitly linked Vault row before scope-only matches.

        Older data can have several bank quick-service rows for one branch.  The
        previous "first row wins" behavior could therefore decrypt another
        account's credentials.  The rank is deterministic and never compares
        plaintext secrets.
        """
        row_id = str(row.get("id") or "").strip()
        row_username = str(row.get("username") or "").strip().lower()
        row_mask = str(row.get("account_no_masked") or "").strip()
        return (
            1 if linked_platform_id and row_id == linked_platform_id else 0,
            1 if credential_username and row_username == credential_username else 0,
            1 if account_mask and row_mask and account_mask == row_mask else 0,
            str(row.get("updated_at") or row.get("created_at") or ""),
        )

    candidates.sort(key=_candidate_rank, reverse=True)
    selected = candidates[0]
    credentials: dict[str, str] = {
        "quick_account_configured": "1",
        "login_username": str(selected.get("username") or "").strip(),
        "portal_url": _normalize_bank_quick_login_url(service_code, selected.get("login_url")),
    }
    for plaintext_field, encrypted_field in (
        ("login_password", "password_enc"),
        ("account_no", "account_no_enc"),
        ("account_password", "account_password_enc"),
        ("business_registration_no", "business_registration_no_enc"),
        ("certificate_password", "certificate_password_enc"),
    ):
        encrypted = str(selected.get(encrypted_field) or "")
        if encrypted:
            credentials[plaintext_field] = _decrypt_secret(encrypted)
    if not credentials.get("login_username") or not credentials.get("login_password"):
        vault_login = _bank_login_from_agent_vault(
            service=service_code,
            tenant_id=tenant_id,
            expected_username=str(credentials.get("login_username") or selected.get("username") or ""),
            business_id=business_id,
            branch_names=branch_names,
        )
        if vault_login:
            credentials["login_username"] = vault_login["login_username"]
            credentials["login_password"] = vault_login["login_password"]
    return credentials


def _public_bank_quick_job(item: dict[str, Any], *, account_id: str = "") -> dict[str, Any]:
    """Return a secret-free quick-inquiry job contract for API clients."""
    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    result = item.get("result") if isinstance(item.get("result"), dict) else {}
    collections = result.get("bank_collections") if isinstance(result.get("bank_collections"), list) else []
    collection = next(
        (
            row
            for row in collections
            if isinstance(row, dict)
            and (not account_id or str(row.get("bank_account_id") or "") == account_id)
        ),
        {},
    )
    retry_after_seconds = 0
    next_run_at = str(item.get("next_run_at") or "").strip()
    if next_run_at and str(item.get("status") or "") in {"queued", "action_required"}:
        try:
            parsed = datetime.fromisoformat(next_run_at.replace("Z", "+00:00"))
            now = datetime.now(parsed.tzinfo or KST)
            retry_after_seconds = max(0, int((parsed - now).total_seconds()))
        except ValueError:
            retry_after_seconds = 0
    status = str(item.get("status") or "queued")
    return {
        "job_id": str(item.get("id") or ""),
        "status": status,
        "action_required": status == "action_required",
        "bank_account_id": account_id or str(payload.get("bank_account_id") or ""),
        "service": str(item.get("service") or payload.get("service") or ""),
        "business_id": str(item.get("business_id") or payload.get("business_id") or ""),
        "branch_id": str(item.get("branch") or payload.get("branch") or ""),
        "date_from": str(payload.get("date_from") or ""),
        "date_to": str(payload.get("date_to") or ""),
        "attempt_count": int(item.get("attempt_count") or 0),
        "retry_after_seconds": retry_after_seconds,
        "next_run_at": next_run_at,
        "error_code": str(item.get("error_code") or collection.get("error_code") or ""),
        "message": str(item.get("message") or collection.get("message") or ""),
        "created_at": str(item.get("created_at") or ""),
        "updated_at": str(item.get("updated_at") or ""),
        "started_at": str(item.get("started_at") or ""),
        "finished_at": str(item.get("finished_at") or ""),
        "result": {
            "collected_rows": int(collection.get("collected_rows") or 0),
            "imported_rows": int(collection.get("imported_rows") or 0),
            "duplicate_rows": int(collection.get("duplicate_rows") or 0),
            "verified_no_records": str(collection.get("status") or "") == "no_records",
            "last_collected_at": str(collection.get("last_collected_at") or ""),
        },
    }


def enqueue_bank_quick_inquiry(
    account_id: str,
    payload: dict[str, Any],
    user: dict[str, Any],
) -> dict[str, Any]:
    """Queue a bank quick/simple inquiry without putting secrets in the job."""
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="은행 빠른조회 실행 권한이 없습니다")
    account_key = str(account_id or "").strip()
    account = _find_bank_account(_read_file_rows(BANK_ACCOUNTS_LEDGER), account_key)
    if account is None:
        raise HTTPException(status_code=404, detail="조회할 은행계좌를 찾지 못했습니다")
    service_code = _bank_service_code_for_account(account)
    if service_code not in BANK_QUICK_SERVICE_CONFIG:
        raise HTTPException(status_code=400, detail="빠른조회/간편조회를 지원하지 않는 은행계좌입니다")
    business_id, requested_branch_id = _normalize_bank_scope(
        payload.get("business_id") or account.get("business_id"),
        payload.get("branch_id") or account.get("branch_id") or "",
    )
    if not _bank_account_matches_scope(account, business_id, requested_branch_id):
        raise HTTPException(status_code=404, detail="사업자/지점 범위에 맞는 은행계좌를 찾지 못했습니다")
    date_from, date_to = _valid_range_bounds(payload.get("date_from"), payload.get("date_to"))
    today = datetime.now(KST).date().isoformat()
    date_from = date_from or today
    date_to = date_to or today
    branch_id = requested_branch_id or str(account.get("branch_id") or "")
    browser_agent_id = str(payload.get("browser_agent_id") or "").strip()
    work_key = str(payload.get("browser_work_key") or "").strip() or (
        f"yeoljeong-bank-{service_code}-{business_id}-{branch_id or 'common'}"
    )
    sync_job_id = f"bank-quick-{uuid4().hex[:16]}"
    queue_payload = {
        "services": [service_code],
        "service": service_code,
        "bank_account_id": account_key,
        "business_id": business_id,
        "branch": branch_id,
        "all_businesses": False,
        "bank_only": True,
        "skip_financial_accounts": False,
        "date_from": date_from,
        "date_to": date_to,
        "source": "bank-quick-api",
        "prefer_pc_agent": True,
        "require_pc_agent": True,
        "auto_open_bank_browser": bool(payload.get("auto_open_browser", True)),
        "force_recreate_bank_browser": bool(payload.get("force_recreate_browser", False)),
        "bank_browser_work_key": work_key,
        "browser_agent_id": browser_agent_id,
        "pc_agent_id": browser_agent_id,
        "required_browser_agent_id": browser_agent_id,
        "sync_job_id": sync_job_id,
    }
    from app.services.pc_agent_collection_queue import enqueue_collection_item

    queued = enqueue_collection_item(
        {
            "tenant_id": str(user.get("tenant_id") or "").strip(),
            "queue_type": "bank",
            "site_key": f"bank:{service_code}",
            "service": service_code,
            "business_id": business_id,
            "branch": branch_id,
            "work_key": work_key,
            "runtime": "pc_agent",
            "priority": 10,
            "min_interval_seconds": 300,
            "latest_only": True,
            "payload": queue_payload,
            "created_by": str(user.get("email") or user.get("id") or "bank-quick-api"),
        }
    )
    return _public_bank_quick_job(queued, account_id=account_key)


def get_bank_quick_inquiry(job_id: str, user: dict[str, Any]) -> dict[str, Any]:
    """Read one quick-inquiry status/result while enforcing tenant scope."""
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="은행 빠른조회 상태 조회 권한이 없습니다")
    from app.services.pc_agent_collection_queue import queue_snapshot

    target = str(job_id or "").strip()
    item = next((row for row in queue_snapshot(200) if str(row.get("id") or "") == target), None)
    if item is None:
        raise HTTPException(status_code=404, detail="은행 빠른조회 작업을 찾지 못했습니다")
    if str(item.get("queue_type") or "") != "bank":
        raise HTTPException(status_code=404, detail="은행 빠른조회 작업을 찾지 못했습니다")
    tenant_id = str(user.get("tenant_id") or "").strip()
    item_tenant_id = str(item.get("tenant_id") or "").strip()
    if tenant_id and item_tenant_id and tenant_id != item_tenant_id:
        raise HTTPException(status_code=404, detail="은행 빠른조회 작업을 찾지 못했습니다")
    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    return _public_bank_quick_job(item, account_id=str(payload.get("bank_account_id") or ""))


def _business_record_for_id(business_id: str) -> dict[str, Any]:
    business_key = str(business_id or "").strip()
    if not business_key:
        return {}
    settings_data = _read_json_object("settings")
    ui_settings = settings_data.get("ui_settings") if isinstance(settings_data.get("ui_settings"), dict) else {}
    settings = _canonicalize_ui_settings(ui_settings)
    businesses = settings.get("businesses") if isinstance(settings.get("businesses"), list) else []
    for item in [*businesses, *CANONICAL_BUSINESSES]:
        if isinstance(item, dict) and str(item.get("id") or "").strip() == business_key:
            return item
    return {}


def _business_entity_type(item: dict[str, Any]) -> str:
    return str(
        item.get("entityType")
        or item.get("entity_type")
        or item.get("business_type")
        or item.get("businessType")
        or ""
    ).strip()


def _business_entity_type_for_bank_scope(business_id: str) -> str:
    return _business_entity_type(_business_record_for_id(business_id))


def _collect_bank_via_browser(
    account: dict[str, Any],
    payload: dict[str, Any],
    *,
    business_id: str,
    branch_id: str,
    date_from: str,
    date_to: str,
    user: dict[str, Any],
) -> dict[str, Any]:
    """Orchestrate a bank browser collection via PC Agent / Browser Bridge.

    Security: never attempts headless login.  Credential fields from payload
    are used only as routing keys (session_id / work_key) and are not stored.
    """
    from app.services.yeoljeong_bank_browser_connector import (
        bank_browser_work_key,
        collect_bank_via_browser_session_async,
        ibk_business_browser_work_key,
        shinhan_individual_browser_work_key,
    )

    account_id = str(account.get("id") or "")
    browser_session_id = str(payload.get("browser_session_id") or "").strip()
    browser_work_key_val = str(payload.get("browser_work_key") or "").strip()
    business_entity_type = _business_entity_type_for_bank_scope(business_id)
    service_code = _bank_service_code_for_account(account)
    if not browser_work_key_val:
        if service_code == "shinhan_business" and business_entity_type not in {"corporation", "corporate", "법인"}:
            browser_work_key_val = shinhan_individual_browser_work_key(business_id, branch_id)
        elif service_code == "ibk_business":
            browser_work_key_val = ibk_business_browser_work_key(business_id, branch_id)
        else:
            browser_work_key_val = bank_browser_work_key(account_id, business_id, branch_id)
    bank_credentials = _bank_quick_credentials_for_account(
        account,
        business_id=business_id,
        branch_id=branch_id,
        tenant_id=str(user.get("tenant_id") or ""),
    )
    if service_code in {"shinhan_business", "ibk_business"} and bank_credentials.get("quick_account_configured") == "1":
        required_fields = {
            "account_no": "조회용 계좌번호",
            "account_password": "계좌비밀번호",
            "business_registration_no": "사업자번호",
        }
        if service_code == "shinhan_business":
            required_fields = {"login_password": "로그인 비밀번호", **required_fields}
        missing_labels = [
            label
            for field, label in required_fields.items()
            if not str(bank_credentials.get(field) or "").strip()
        ]
        if missing_labels:
            return {
                "collection": {
                    "bank_account_id": account_id,
                    "business_id": business_id,
                    "branch_id": branch_id,
                    "status": "credential_required",
                    "connector_status": "ACTION_REQUIRED",
                    "connection_type": "browser",
                    "message": "은행 간편/빠른조회 필수값 누락: " + ", ".join(missing_labels),
                    "error_code": "MISSING_CREDENTIALS",
                    "diagnostics": {
                        "auth_mode": "pc_agent_browser",
                        "connector": "bank_browser",
                        "bank_account_id": account_id,
                        "bank_code": str(account.get("bank_code") or ""),
                        "institution_code": service_code,
                        "saved_login_username": "1" if str(bank_credentials.get("login_username") or "").strip() else "0",
                        "saved_login_secret": "1" if str(bank_credentials.get("login_password") or "").strip() else "0",
                        "saved_account_no": "1" if str(bank_credentials.get("account_no") or "").strip() else "0",
                        "saved_account_secret": "1" if str(bank_credentials.get("account_password") or "").strip() else "0",
                        "saved_business_registration_no": "1" if str(bank_credentials.get("business_registration_no") or "").strip() else "0",
                    },
                    "collected_rows": 0,
                    "imported_rows": 0,
                    "duplicate_rows": 0,
                    "matched_count": 0,
                    "unmatched_count": 0,
                    "last_collected_at": str(account.get("last_synced_at") or ""),
                    "date_from": date_from,
                    "date_to": date_to,
                },
                "transactions": [],
            }
    browser_preferred_port_raw = payload.get("browser_preferred_port")
    browser_agent_id_val = str(payload.get("browser_agent_id") or "").strip()
    try:
        browser_preferred_port = int(browser_preferred_port_raw) if browser_preferred_port_raw else None
    except (TypeError, ValueError):
        browser_preferred_port = None

    try:
        timeout_seconds = float(payload.get("browser_timeout_seconds") or 120)
        def _make_browser_coro() -> Any:
            return collect_bank_via_browser_session_async(
                account,
                browser_session_id=browser_session_id,
                browser_work_key=browser_work_key_val,
                date_from=date_from,
                date_to=date_to,
                portal_url=str(payload.get("portal_url") or bank_credentials.get("portal_url") or ""),
                auto_open_browser=bool(payload.get("auto_open_browser")),
                browser_agent_id=browser_agent_id_val,
                browser_preferred_port=browser_preferred_port,
                force_recreate_browser=bool(payload.get("force_recreate_browser")),
                login_username=str(bank_credentials.get("login_username") or ""),
                login_password=str(bank_credentials.get("login_password") or ""),
                account_no=str(bank_credentials.get("account_no") or ""),
                account_password=str(bank_credentials.get("account_password") or ""),
                business_registration_no=str(bank_credentials.get("business_registration_no") or ""),
                business_entity_type=business_entity_type,
                browser_timeout_seconds=timeout_seconds,
            )

        browser_result = _run_bank_browser_async(
            _with_bank_browser_timeout(
                _make_browser_coro,
                timeout_seconds,
            )
        )
    except RuntimeError as exc:
        browser_result = {
            "status": "failed",
            "error_code": "BANK_BROWSER_EVENT_LOOP_ERROR",
            "rows": [],
            "row_count": 0,
            "diagnostics": {"browser_work_key": browser_work_key_val},
            "message": f"은행 브라우저 수집은 이벤트 루프 외부에서만 실행됩니다: {exc!s:.200}",
        }
    except TimeoutError:
        timeout_probe_result = _probe_bank_browser_timeout_state(
            browser_work_key=browser_work_key_val,
            browser_agent_id=browser_agent_id_val,
            timeout_seconds=timeout_seconds,
            portal_url=str(payload.get("portal_url") or bank_credentials.get("portal_url") or ""),
            browser_preferred_port=browser_preferred_port,
            prefer_saved_idpw_login=(
                service_code == "shinhan_business"
                and bool(str(bank_credentials.get("login_username") or "").strip())
                and bool(str(bank_credentials.get("login_password") or "").strip())
            ),
        )
        if (
            timeout_probe_result
            and str(timeout_probe_result.get("error_code") or "") == "BANK_BROWSER_IDPW_RETRY_REQUIRED"
        ):
            retry_timeout_seconds = max(timeout_seconds, 180)
            try:
                browser_result = _run_bank_browser_async(
                    _with_bank_browser_timeout(
                        lambda: collect_bank_via_browser_session_async(
                            account,
                            browser_session_id=browser_session_id,
                            browser_work_key=browser_work_key_val,
                            date_from=date_from,
                            date_to=date_to,
                            portal_url=str(payload.get("portal_url") or bank_credentials.get("portal_url") or ""),
                            auto_open_browser=False,
                            browser_agent_id=browser_agent_id_val,
                            browser_preferred_port=browser_preferred_port,
                            force_recreate_browser=False,
                            login_username=str(bank_credentials.get("login_username") or ""),
                            login_password=str(bank_credentials.get("login_password") or ""),
                            account_no=str(bank_credentials.get("account_no") or ""),
                            account_password=str(bank_credentials.get("account_password") or ""),
                            business_registration_no=str(bank_credentials.get("business_registration_no") or ""),
                            business_entity_type=business_entity_type,
                            browser_timeout_seconds=retry_timeout_seconds,
                        ),
                        retry_timeout_seconds,
                    )
                )
                retry_diag = browser_result.setdefault("diagnostics", {})
                if isinstance(retry_diag, dict):
                    retry_diag["shinhan_idpw_retry_after_timeout"] = "1"
                    retry_diag["previous_timeout_error_code"] = "BANK_BROWSER_IDPW_RETRY_REQUIRED"
                    retry_diag["shinhan_idpw_retry_session_policy"] = "reuse_existing_work_key"
            except TimeoutError:
                browser_result = timeout_probe_result
                diagnostics = browser_result.setdefault("diagnostics", {})
                if isinstance(diagnostics, dict):
                    diagnostics["shinhan_idpw_retry_after_timeout"] = "timeout"
            except Exception as exc:
                browser_result = timeout_probe_result
                diagnostics = browser_result.setdefault("diagnostics", {})
                if isinstance(diagnostics, dict):
                    diagnostics["shinhan_idpw_retry_after_timeout"] = "failed"
                    diagnostics["shinhan_idpw_retry_error_type"] = exc.__class__.__name__[:80]
        else:
            browser_result = timeout_probe_result or {
            "status": "failed",
            "error_code": "BANK_BROWSER_PC_AGENT_TIMEOUT",
            "rows": [],
            "row_count": 0,
            "diagnostics": {
                "browser_work_key": browser_work_key_val,
                "browser_agent_id": browser_agent_id_val,
                "browser_timeout_seconds": str(int(timeout_seconds)),
                "last_observed_stage": "login page",
                "session_recovery_plan": "connect_pc_agent_then_retry_same_work_key",
            },
            "message": f"은행 브라우저 수집이 {int(timeout_seconds)}초 안에 완료되지 않았습니다.",
        }

    br_status = str(browser_result.get("status") or "")
    diagnostics = dict(browser_result.get("diagnostics") or {})

    if br_status != "collected":
        collection_status = (
            br_status
            if br_status in {"action_required", "connector_not_ready", "failed"}
            else "failed"
        )
        connector_status = (
            "ACTION_REQUIRED"
            if collection_status in {"action_required", "connector_not_ready"}
            else "FAILED"
        )
        return {
            "collection": {
                "bank_account_id": account_id,
                "business_id": business_id,
                "branch_id": branch_id,
                "status": collection_status,
                "connector_status": connector_status,
                "connection_type": "browser",
                "message": str(browser_result.get("message") or ""),
                "error_code": str(browser_result.get("error_code") or ""),
                "diagnostics": diagnostics,
                "collected_rows": 0,
                "imported_rows": 0,
                "duplicate_rows": 0,
                "matched_count": 0,
                "unmatched_count": 0,
                "last_collected_at": str(account.get("last_synced_at") or ""),
                "date_from": date_from,
                "date_to": date_to,
            },
            "transactions": [],
        }

    raw_rows = browser_result.get("rows") or []
    entries = [
        {**row, "source": str(row.get("source") or "bank-browser")}
        for row in raw_rows
        if isinstance(row, dict)
    ]
    scoped_entries = [
        entry
        for entry in entries
        if _bank_within_range(entry.get("occurred_at"), date_from, date_to)
    ]
    annotated_entries, matched_count, unmatched_count = _annotate_bank_matches(scoped_entries)
    import_result = record_bank_transactions(
        {
            "business_id": business_id,
            "branch_id": branch_id,
            "bank_account_id": account_id,
            "source": str(diagnostics.get("download_parser") and "bank-browser-download" or "bank-browser"),
            "transactions": annotated_entries,
        },
        user,
    )
    imported_rows = int(import_result.get("import", {}).get("imported_rows") or 0)
    duplicate_rows = int(import_result.get("import", {}).get("duplicate_rows") or 0)
    account_after = _find_bank_account(_read_file_rows(BANK_ACCOUNTS_LEDGER), account_id) or account
    imported_transactions = import_result.get("transactions") or []
    total_in = sum(int(r.get("amount") or 0) for r in imported_transactions if r.get("direction") == "in")
    total_out = sum(int(r.get("amount") or 0) for r in imported_transactions if r.get("direction") == "out")
    final_status = "completed" if imported_rows else "no_records"

    diagnostics["row_count"] = str(len(raw_rows))
    return {
        **import_result,
        "collection": {
            "bank_account_id": account_id,
            "business_id": business_id,
            "branch_id": branch_id,
            "status": final_status,
            "connector_status": "CONFIGURED",
            "connection_type": "browser",
            "message": (
                "은행 브라우저 거래 수집이 완료되었습니다."
                if imported_rows
                else "신규 수집 거래가 없습니다."
            ),
            "collected_rows": len(scoped_entries),
            "imported_rows": imported_rows,
            "duplicate_rows": duplicate_rows,
            "matched_count": matched_count,
            "unmatched_count": unmatched_count,
            "total_in": total_in,
            "total_out": total_out,
            "net_amount": total_in - total_out,
            "last_collected_at": str(account_after.get("last_synced_at") or ""),
            "date_from": date_from,
            "date_to": date_to,
            "browser_work_key": browser_work_key_val,
            "diagnostics": diagnostics,
        },
    }


def match_bank_to_settlements(
    bank_transactions: list[dict[str, Any]],
    settlements: list[dict[str, Any]],
    *,
    tolerance: int = 0,
) -> dict[str, Any]:
    """Match bank 'in' transactions to delivery settlement records by date + amount."""
    matched: list[dict[str, Any]] = []
    unmatched_bank: list[dict[str, Any]] = []
    used_settlement_ids: set[str] = set()
    for txn in bank_transactions:
        txn_date = _bank_date_key(txn.get("occurred_at"))
        txn_amount = int(txn.get("amount") or 0)
        best: dict[str, Any] | None = None
        for settlement in settlements:
            sid = str(settlement.get("id") or "")
            if sid in used_settlement_ids:
                continue
            s_date = _bank_date_key(
                settlement.get("occurred_on") or settlement.get("settled_at") or ""
            )
            s_amount = int(
                settlement.get("settlement_amount") or settlement.get("amount") or 0
            )
            if txn_date == s_date and abs(txn_amount - s_amount) <= tolerance:
                best = settlement
                break
        if best:
            used_settlement_ids.add(str(best.get("id") or ""))
            matched.append(
                {
                    "bank_transaction_id": str(txn.get("id") or ""),
                    "settlement_id": str(best.get("id") or ""),
                    "amount": txn_amount,
                    "matched_on": "date+amount",
                }
            )
        else:
            unmatched_bank.append(txn)
    return {
        "matched": matched,
        "unmatched_bank_transactions": unmatched_bank,
        "unmatched_settlement_count": len(settlements) - len(matched),
        "match_count": len(matched),
    }


def list_bank_transactions(
    user: dict[str, Any],
    *,
    business_id: str | None = None,
    branch_id: str | None = None,
    bank_account_id: str | None = None,
    direction: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> list[dict[str, Any]]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="은행거래 원장 조회 권한이 없습니다")
    start, end = _valid_range_bounds(date_from, date_to)
    wanted_direction = _bank_direction(direction) if direction else ""
    rows = _read_file_rows(BANK_TRANSACTIONS_LEDGER)
    result: list[dict[str, Any]] = []
    for row in rows:
        if business_id and str(row.get("business_id") or "") != business_id:
            continue
        if branch_id and str(row.get("branch_id") or "") not in {"", branch_id}:
            continue
        if bank_account_id and str(row.get("bank_account_id") or "") != bank_account_id:
            continue
        if wanted_direction and str(row.get("direction") or "") != wanted_direction:
            continue
        if not _bank_within_range(row.get("occurred_at"), start, end):
            continue
        result.append(row)
    result.sort(key=lambda item: str(item.get("occurred_at") or ""), reverse=True)
    return result


def bank_summary(
    user: dict[str, Any],
    *,
    business_id: str | None = None,
    branch_id: str | None = None,
    bank_account_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="은행 요약 조회 권한이 없습니다")
    start, end = _valid_range_bounds(date_from, date_to)
    accounts = _read_file_rows(BANK_ACCOUNTS_LEDGER)
    transactions = list_bank_transactions(
        user,
        business_id=business_id,
        branch_id=branch_id,
        bank_account_id=bank_account_id,
        date_from=start or None,
        date_to=end or None,
    )

    total_in = sum(int(row.get("amount") or 0) for row in transactions if row.get("direction") == "in")
    total_out = sum(int(row.get("amount") or 0) for row in transactions if row.get("direction") == "out")

    per_account: dict[str, dict[str, Any]] = {}
    for account in accounts:
        acct_id = str(account.get("id") or "")
        if business_id and str(account.get("business_id") or "") != business_id:
            continue
        if branch_id and str(account.get("branch_id") or "") not in {"", branch_id}:
            continue
        if bank_account_id and acct_id != bank_account_id:
            continue
        per_account[acct_id] = {
            "bank_account_id": acct_id,
            "business_id": str(account.get("business_id") or ""),
            "branch_id": str(account.get("branch_id") or ""),
            "account_alias": str(account.get("account_alias") or ""),
            "bank_name": str(account.get("bank_name") or ""),
            "account_number_masked": str(account.get("account_number_masked") or ""),
            "connection_type": str(account.get("connection_type") or ""),
            "status": str(account.get("status") or ""),
            "last_synced_at": str(account.get("last_synced_at") or ""),
            "transaction_count": 0,
            "total_in": 0,
            "total_out": 0,
            "net": 0,
        }

    for row in transactions:
        acct_id = str(row.get("bank_account_id") or "")
        bucket = per_account.get(acct_id)
        if bucket is None:
            # Ledger rows whose account was removed still count toward totals.
            bucket = per_account.setdefault(
                acct_id,
                {
                    "bank_account_id": acct_id,
                    "business_id": str(row.get("business_id") or ""),
                    "branch_id": str(row.get("branch_id") or ""),
                    "account_alias": "",
                    "bank_name": "",
                    "account_number_masked": "",
                    "connection_type": "",
                    "status": "unknown",
                    "last_synced_at": "",
                    "transaction_count": 0,
                    "total_in": 0,
                    "total_out": 0,
                    "net": 0,
                },
            )
        amount = int(row.get("amount") or 0)
        bucket["transaction_count"] += 1
        if row.get("direction") == "in":
            bucket["total_in"] += amount
        else:
            bucket["total_out"] += amount
        bucket["net"] = bucket["total_in"] - bucket["total_out"]

    status_counts: dict[str, int] = {}
    for bucket in per_account.values():
        status_counts[bucket["status"]] = status_counts.get(bucket["status"], 0) + 1

    return {
        "business_id": business_id or "",
        "branch_id": branch_id or "",
        "date_from": start,
        "date_to": end,
        "totals": {
            "total_in": total_in,
            "total_out": total_out,
            "net": total_in - total_out,
            "transaction_count": len(transactions),
            "account_count": len(per_account),
        },
        "account_status_counts": status_counts,
        "accounts": sorted(
            per_account.values(),
            key=lambda item: (str(item.get("account_alias") or ""), str(item.get("bank_account_id") or "")),
        ),
    }


def _delivery_browser_auth_options(payload: dict[str, Any]) -> dict[str, str]:
    storage_state_path = str(payload.get("storage_state_path") or "").strip()
    browser_session_id = str(payload.get("browser_session_id") or "").strip()
    explicit_browser_session_id = browser_session_id
    bridge_mode = ""
    if not storage_state_path:
        try:
            from app.browser_bridge.e2e_adapter import build_e2e_config

            config = build_e2e_config(session_id=browser_session_id or None)
            bridge_mode = str(config.get("mode") or "")
            browser_session_id = browser_session_id or str(config.get("session_id") or "").strip()
            storage_state_path = str(config.get("storage_state_path") or "").strip()
        except Exception:
            storage_state_path = ""
    return {
        "storage_state_path": storage_state_path if storage_state_path and Path(storage_state_path).is_file() else "",
        "browser_session_id": browser_session_id,
        "browser_bridge_mode": bridge_mode,
        "browser_session_id_explicit": "1" if explicit_browser_session_id else "",
    }


def _delivery_browser_auth_for_account(
    payload: dict[str, Any],
    account: dict[str, Any],
    service: str,
    business_id: str,
    branch: str,
) -> dict[str, str]:
    auth = dict(_delivery_browser_auth_options(payload))
    legacy_explicit_session = "browser_session_id_explicit" not in auth and bool(auth.get("browser_session_id"))
    if auth.get("storage_state_path") or auth.get("browser_session_id_explicit") or legacy_explicit_session:
        return auth
    collection_mode = str(account.get("collection_mode") or account.get("collectionMode") or "").strip()
    prefer_pc_agent = bool(
        payload.get("prefer_pc_agent")
        or payload.get("preferPcAgent")
        or payload.get("force_pc_agent")
        or payload.get("forcePcAgent")
        or payload.get("require_pc_agent")
        or payload.get("requirePcAgent")
    )
    force_recreate_session = bool(
        payload.get("force_recreate_portal_sessions")
        or payload.get("forceRecreatePortalSessions")
        or payload.get("force_recreate_sessions")
        or payload.get("refresh_portal_sessions")
        or payload.get("refreshPortalSessions")
    )
    if (
        not _has_secret_value(account, "password")
        and not prefer_pc_agent
    ):
        auth["browser_session_id"] = ""
        auth["browser_bridge_mode"] = ""
        auth["browser_auth_strategy"] = "missing_password_no_pc_agent"
        return auth
    if (
        _has_secret_value(account, "password")
        and not prefer_pc_agent
        and service != "ddangyo"
        and (
            collection_mode != "browser-automation"
            or payload.get("allow_server_headless_fallback")
            or payload.get("allowServerHeadlessFallback")
        )
    ):
        auth["browser_session_id"] = ""
        auth["browser_bridge_mode"] = ""
        auth["browser_auth_strategy"] = "server_headless_password_first"
        return auth
    ambient_browser_session_id = str(auth.get("browser_session_id") or "").strip()
    if ambient_browser_session_id:
        auth["ambient_browser_session_id"] = ambient_browser_session_id
        auth["browser_session_id"] = ""
        auth["ambient_browser_bridge_mode"] = str(auth.get("browser_bridge_mode") or "")
        auth["browser_bridge_mode"] = ""
    if payload.get("disable_pc_agent") or payload.get("disablePcAgent"):
        return auth

    try:
        from app.browser_bridge.service import get_browser_bridge_service
        from app.services.yeoljeong_delivery_collectors import PORTAL_CONFIG

        config = PORTAL_CONFIG.get(service) or {}
        label = _delivery_platform_label(service)
        url = str(
            account.get("portal_home_url")
            or account.get("home_url")
            or account.get("login_url")
            or config.get("login_url")
            or "about:blank"
        )
        work_key = _delivery_browser_work_key(service, business_id, branch)
        auth["browser_service"] = service
        auth["browser_target_url"] = url
        pc_agent_id = str(
            payload.get("pc_agent_id")
            or payload.get("pcAgentId")
            or account.get("pc_agent_id")
            or os.getenv("YEOLJEONG_DELIVERY_PC_AGENT_ID", "")
            or ""
        ).strip()
        bridge_service = get_browser_bridge_service()
        session = None
        errors: list[str] = []
        close_flag = payload.get("close_portal_browser_on_complete")
        if close_flag is None:
            close_flag = payload.get("closePortalBrowserOnComplete")
        close_on_complete = True if close_flag is None else bool(close_flag)
        for attempt in range(3):
            try:
                ensure_kwargs: dict[str, Any] = {
                    "work_key": work_key,
                    "label": f"열정국밥 {branch} {label} 자동수집",
                    "url": url,
                    "force_recreate": force_recreate_session or attempt > 0,
                }
                if pc_agent_id:
                    ensure_kwargs["agent_id"] = pc_agent_id
                session = _run_delivery_browser_async(
                    bridge_service.ensure_work_session(**ensure_kwargs)
                )
                if force_recreate_session:
                    auth["browser_bridge_recovered"] = "force_recreate_requested"
                elif attempt > 0:
                    auth["browser_bridge_recovered"] = f"force_recreate_attempt_{attempt + 1}"
                break
            except Exception as exc:
                errors.append(str(exc)[:300])
                auth["browser_bridge_error"] = errors[-1]
                auth["browser_bridge_errors"] = " | ".join(errors)[-900:]
                if attempt < 2:
                    time.sleep(2 + attempt)
                    continue
                raise
        if session is not None:
            auth["browser_session_id"] = str(getattr(session, "session_id", "") or "")
            auth["browser_bridge_mode"] = "local_agent"
            auth["browser_work_key"] = work_key
            auth["browser_close_on_complete"] = "1" if close_on_complete else ""
            if pc_agent_id:
                auth["browser_agent_id"] = pc_agent_id
            if force_recreate_session:
                auth["browser_session_recreated"] = "1"
            if service == "baemin":
                auth["browser_session_policy"] = "shared_reuse"
            _append_delivery_browser_session_event(
                "session_ensured",
                {
                    "service": service,
                    "business_id": business_id,
                    "branch": branch,
                    "session_id": auth["browser_session_id"],
                    "work_key": work_key,
                    "agent_id": pc_agent_id,
                    "close_on_complete": auth["browser_close_on_complete"],
                    "recovered": auth.get("browser_bridge_recovered") or "",
                    "recreated": auth.get("browser_session_recreated") or "",
                    "session_policy": auth.get("browser_session_policy") or "",
                },
            )
    except Exception as exc:
        auth["browser_bridge_error"] = str(exc)[:300]
    return auth


def _delivery_browser_work_key(service: str, business_id: str, branch: str) -> str:
    normalized_service = re.sub(r"[^a-z0-9._:-]+", "-", str(service or "").strip().lower()).strip("-")
    if normalized_service == "baemin":
        shared_key = os.getenv("YEOLJEONG_BAEMIN_BROWSER_WORK_KEY", "yeoljeong-delivery-baemin-shared")
        return re.sub(r"[^a-z0-9._:-]+", "-", shared_key.strip().lower()).strip("-") or "yeoljeong-delivery-baemin-shared"
    normalized_business = re.sub(r"[^a-z0-9._:-]+", "-", str(business_id or "").strip().lower()).strip("-")
    branch_hash = hashlib.sha256(str(branch or "").encode("utf-8")).hexdigest()[:10]
    return f"yeoljeong-delivery-{normalized_service or 'portal'}-{normalized_business or 'business'}-{branch_hash}"


def _append_delivery_browser_session_event(event: str, payload: dict[str, Any]) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        record = {
            "event": event,
            "recorded_at": _now(),
            **{
                key: value
                for key, value in payload.items()
                if value not in (None, "")
            },
        }
        with (DATA_DIR / "delivery_browser_session_events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    except Exception:
        return


def _append_delivery_stage_log(
    stage_logs: list[dict[str, str]],
    *,
    service: str,
    stage: str,
    status: str,
    started_at: float,
    error_code: str = "",
    reason: str = "",
    **fields: Any,
) -> None:
    service_key = re.sub(r"[^a-z0-9_:-]+", "_", str(service or "portal").strip().lower()).strip("_") or "portal"
    append_site_stage_log(
        stage_logs,
        stage=f"{service_key}_{stage}",
        status=status,
        started_at=started_at,
        event_name="delivery_browser_collection_stage",
        error_code=error_code,
        reason=reason,
        **fields,
    )


def _delivery_browser_diagnostics(
    browser_auth: dict[str, Any],
    session_id: str,
    *,
    url: str = "",
    stage_logs: list[dict[str, str]] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    diagnostics: dict[str, Any] = {
        "auth_mode": "pc_agent_browser",
        "browser_session_id": session_id,
        "browser_work_key": str(browser_auth.get("browser_work_key") or ""),
        "browser_bridge_mode": str(browser_auth.get("browser_bridge_mode") or ""),
    }
    if url:
        diagnostics["url"] = url
    if stage_logs is not None:
        diagnostics["browser_stage_logs"] = stage_logs
        diagnostics["browser_stage_log_schema"] = SITE_STAGE_LOG_SCHEMA
    if extra:
        diagnostics.update(extra)
    return diagnostics


def _run_delivery_browser_async(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    close = getattr(coro, "close", None)
    if callable(close):
        close()
    raise RuntimeError("delivery browser automation cannot run inside an active event loop")


async def _close_delivery_browser_work_session_async(
    browser_auth: dict[str, Any],
    *,
    reason: str,
) -> None:
    if str(browser_auth.get("browser_close_on_complete") or "") != "1":
        return
    session_id = str(browser_auth.get("browser_session_id") or "").strip()
    work_key = str(browser_auth.get("browser_work_key") or "").strip()
    if not session_id and not work_key:
        return
    try:
        from app.browser_bridge.service import get_browser_bridge_service
        from app.services.pc_agent_manager import pc_agent_manager

        bridge = get_browser_bridge_service()
        session = bridge.sessions.get(session_id) if session_id else None
        metadata = dict(getattr(getattr(session, "endpoint", None), "metadata", None) or {})
        agent_id = str(browser_auth.get("browser_agent_id") or metadata.get("agent_id") or "").strip()
        close_work_key = work_key or str(metadata.get("work_key") or "").strip()
        browser_service = str(browser_auth.get("browser_service") or "").strip()
        if agent_id and close_work_key:
            close_params = {
                "work_key": close_work_key,
                "close_browser": True,
                "close_tabs": True,
                "reason": reason,
                "command_timeout_seconds": 10,
            }
            cleanup_job_type = f"browser_bridge_cleanup_{session_id or close_work_key}"
            route_first = bool(
                getattr(bridge, "_route_pc_agent_via_active_api_first", lambda: False)()
            )
            close_result: dict[str, Any] | None = None
            if route_first:
                close_result = await bridge._execute_pc_agent_route_via_active_api(
                    command_type="browser_close_session",
                    params=close_params,
                    agent_id=agent_id,
                    job_type=cleanup_job_type,
                    required_capabilities=["interactive_browser"],
                    queue_wait_timeout_seconds=10,
                    lease_ttl_seconds=30,
                    command_timeout_seconds=10,
                )
            if not route_first or close_result is None:
                close_result = await pc_agent_manager.execute_routed_command(
                    command_type="browser_close_session",
                    params=close_params,
                    agent_id=agent_id,
                    job_type=cleanup_job_type,
                    required_capabilities=["interactive_browser"],
                    queue_if_busy=True,
                    wait_for_turn=True,
                    queue_wait_timeout_seconds=10,
                    lease_ttl_seconds=30,
                    command_timeout_seconds=10,
                )
                if (
                    isinstance(close_result, dict)
                    and close_result.get("status") != "success"
                    and str(close_result.get("error_code") or "") in {"PC_AGENT_OFFLINE", "NO_CAPABLE_AGENT"}
                ):
                    await bridge._execute_pc_agent_route_via_active_api(
                        command_type="browser_close_session",
                        params=close_params,
                        agent_id=agent_id,
                        job_type=cleanup_job_type,
                        required_capabilities=["interactive_browser"],
                        queue_wait_timeout_seconds=10,
                        lease_ttl_seconds=30,
                        command_timeout_seconds=10,
                    )
            close_payload: dict[str, Any] = {}
            if isinstance(close_result, dict):
                raw_command_result = close_result.get("result") if isinstance(close_result.get("result"), dict) else {}
                raw_payload = raw_command_result.get("result") if isinstance(raw_command_result, dict) else None
                if isinstance(raw_payload, dict):
                    close_payload = raw_payload
            close_process = close_payload.get("process") if isinstance(close_payload, dict) else {}
            close_process = close_process if isinstance(close_process, dict) else {}
            if (
                browser_service == "baemin"
                and close_payload.get("session_released") is False
                and str(close_process.get("reason") or "") == "session_not_found"
            ):
                orphan_params = {
                    "url_pattern": "self.baemin.com",
                    "keep_last": False,
                    "command_timeout_seconds": 15,
                }
                orphan_job_type = f"browser_bridge_orphan_cleanup_{session_id or close_work_key}"
                orphan_result: dict[str, Any] | None = None
                if route_first:
                    orphan_result = await bridge._execute_pc_agent_route_via_active_api(
                        command_type="browser_close_tab",
                        params=orphan_params,
                        agent_id=agent_id,
                        job_type=orphan_job_type,
                        required_capabilities=["interactive_browser"],
                        queue_wait_timeout_seconds=10,
                        lease_ttl_seconds=30,
                        command_timeout_seconds=15,
                    )
                if not route_first or orphan_result is None:
                    orphan_result = await pc_agent_manager.execute_routed_command(
                        command_type="browser_close_tab",
                        params=orphan_params,
                        agent_id=agent_id,
                        job_type=orphan_job_type,
                        required_capabilities=["interactive_browser"],
                        queue_if_busy=True,
                        wait_for_turn=True,
                        queue_wait_timeout_seconds=10,
                        lease_ttl_seconds=30,
                        command_timeout_seconds=15,
                    )
                _append_delivery_browser_session_event(
                    "orphan_tabs_close_requested",
                    {
                        "reason": reason,
                        "agent_id": agent_id,
                        "session_id": session_id,
                        "work_key": close_work_key,
                        "status": orphan_result.get("status") if isinstance(orphan_result, dict) else "",
                        "error_code": orphan_result.get("error_code") if isinstance(orphan_result, dict) else "",
                        "message": orphan_result.get("message") if isinstance(orphan_result, dict) else "",
                    },
                )
            _append_delivery_browser_session_event(
                "close_requested",
                {
                    "reason": reason,
                    "agent_id": agent_id,
                    "session_id": session_id,
                    "work_key": close_work_key,
                    "status": close_result.get("status") if isinstance(close_result, dict) else "",
                    "error_code": close_result.get("error_code") if isinstance(close_result, dict) else "",
                    "message": close_result.get("message") if isinstance(close_result, dict) else "",
                },
            )
        if session_id:
            bridge.sessions.retire_session(
                session_id,
                stale_reason=reason,
                clear_work_key=True,
                clear_active=False,
                clear_lease=True,
            )
    except Exception as exc:
        _append_delivery_browser_session_event(
            "close_failed",
            {
                "reason": reason,
                "session_id": session_id,
                "work_key": work_key,
                "error": str(exc)[:300],
            },
        )
        return


_DELIVERY_SERVICE_URL_MARKERS = {
    "baemin": ("baemin.com",),
    "coupangeats": ("coupangeats.com",),
    "yogiyo": ("yogiyo.co.kr",),
    "ddangyo": ("ddangyo.com",),
}


_DELIVERY_LOGIN_SELECTORS = {
    "baemin": {
        "username": (
            "input[autocomplete='username']",
            "input[name='id']",
            "input[name*='id' i]",
            "input[name*='user' i]",
            "input[type='email']",
            "input[type='text']",
        ),
        "password": (
            "input[autocomplete='current-password']",
            "input[name='password']",
            "input[name*='pw' i]",
            "input[type='password']",
        ),
        "submit": (
            "button[type='submit']",
            "input[type='submit']",
            "button:has-text('로그인')",
            "text=로그인",
        ),
    },
    "coupangeats": {
        "username": (
            "#loginId",
            "input[autocomplete='username']",
            "input[name*='email' i]",
            "input[name*='id' i]",
            "input[name*='user' i]",
            "input[placeholder*='아이디']",
            "input[placeholder*='이메일']",
            "input[type='email']",
            "input[type='text']",
        ),
        "password": (
            "#password",
            "input[autocomplete='current-password']",
            "input[name*='password' i]",
            "input[name*='pw' i]",
            "input[placeholder*='비밀번호']",
            "input[type='password']",
        ),
        "submit": (
            "button[type='submit']",
            "input[type='submit']",
            "button:has-text('로그인')",
            "text=로그인",
        ),
    },
    "yogiyo": {
        "username": (
            "input[autocomplete='username']",
            "input[name*='id' i]",
            "input[name*='email' i]",
            "input[name*='user' i]",
            "input[placeholder*='아이디']",
            "input[placeholder*='이메일']",
            "input[type='email']",
            "input[type='text']",
        ),
        "password": (
            "input[autocomplete='current-password']",
            "input[name*='password' i]",
            "input[name*='pw' i]",
            "input[placeholder*='비밀번호']",
            "input[type='password']",
        ),
        "submit": (
            "button[type='submit']",
            "input[type='submit']",
            "button:has-text('로그인')",
            "text=로그인",
        ),
    },
    "ddangyo": {
        "username": (
            "#mf_wfm_login_id",
            "#mf_ipt_usrId",
            "#userId",
            "input[name*='user' i]",
            "input[name*='id' i]",
            "input[placeholder*='아이디']",
            "input[type='text']",
        ),
        "password": (
            "#mf_wfm_login_pw",
            "#mf_ipt_pw",
            "#password",
            "input[name*='password' i]",
            "input[name*='pw' i]",
            "input[placeholder*='비밀번호']",
            "input[type='password']",
        ),
        "submit": (
            "#mf_btn_webLogin",
            "input[type='button'][value*='로그인']",
            "button[type='submit']",
            "input[type='submit']",
            "button:has-text('로그인')",
            "text=로그인",
        ),
    },
}

_DELIVERY_CAPTCHA_SELECTORS = {
    "ddangyo": (
        "#mf_wfm_login_captcha",
        "#mf_ipt_captcha",
        "#captcha",
        "input[name*='captcha' i]",
        "input[id*='captcha' i]",
        "input[placeholder*='보안문자']",
        "input[placeholder*='자동입력방지']",
        "input[placeholder*='숫자']",
        "input[type='text']",
    ),
}


def _delivery_login_selectors(service: str) -> dict[str, tuple[str, ...]]:
    fallback = {
        "username": (
            "input[autocomplete='username']",
            "input[name*='id' i]",
            "input[name*='user' i]",
            "input[type='email']",
            "input[type='text']",
        ),
        "password": ("input[autocomplete='current-password']", "input[type='password']"),
        "submit": (
            "button[type='submit']",
            "input[type='submit']",
            "input[type='button'][value*='로그인']",
            "button:has-text('로그인')",
            "text=로그인",
        ),
    }
    configured = _DELIVERY_LOGIN_SELECTORS.get(str(service or "").strip().lower(), {})
    return {
        "username": tuple(configured.get("username") or fallback["username"]),
        "password": tuple(configured.get("password") or fallback["password"]),
        "submit": tuple(configured.get("submit") or fallback["submit"]),
    }


def _delivery_result_is_wrong_portal(service: str, result: dict[str, Any]) -> bool:
    diagnostics = result.get("diagnostics") if isinstance(result.get("diagnostics"), dict) else {}
    url = str(diagnostics.get("url") or "").lower()
    if not url:
        return False
    markers = _DELIVERY_SERVICE_URL_MARKERS.get(service, ())
    return bool(markers and not any(marker in url for marker in markers))


def _delivery_result_has_no_visible_source(result: dict[str, Any]) -> bool:
    error_code = str(result.get("error_code") or "").upper()
    if error_code not in {"AUTHENTICATED_NO_ROWS", "EMPTY_SOURCE", "NO_PARSEABLE_ROWS"}:
        return False
    diagnostics = result.get("diagnostics") if isinstance(result.get("diagnostics"), dict) else {}
    has_section_diagnostics = any(kind in diagnostics for kind in DELIVERY_RECORD_TYPES)
    section_values = [str(diagnostics.get(kind) or "").upper() for kind in DELIVERY_RECORD_TYPES]
    if has_section_diagnostics and all(value in {"SECTION_NOT_FOUND", "NO_EXPORT_OR_TABLE", "NO_PARSEABLE_ROWS", ""} for value in section_values):
        return True
    return error_code in {"EMPTY_SOURCE", "NO_PARSEABLE_ROWS"} and str(diagnostics.get("auth_mode") or "") == "pc_agent_browser"


async def _delivery_bridge_page_for_service(context: Any, service: str) -> Any:
    pages = list(getattr(context, "pages", None) or [])
    markers = _DELIVERY_SERVICE_URL_MARKERS.get(str(service or "").strip(), ())
    for page in pages:
        try:
            url = str(await page.evaluate("window.location.href") or getattr(page, "url", "") or "").lower()
        except Exception:
            url = str(getattr(page, "url", "") or "").lower()
        if markers and any(marker in url for marker in markers):
            return page
    if markers:
        return await context.new_page()
    return pages[0] if pages else await context.new_page()


def _baemin_bridge_page_kind(text: str) -> str:
    lowered = text.lower()
    if "리뷰" in text or "review" in lowered:
        return "reviews"
    if "정산" in text or "입금" in text or "settlement" in lowered:
        return "settlements"
    return "sales"


def _delivery_bridge_page_kind(text: str) -> str:
    lowered = str(text or "").lower()
    if "리뷰" in text or "review" in lowered:
        return "reviews"
    if any(term in text for term in ("정산", "입금", "지급")) or any(
        term in lowered for term in ("settlement", "deposit", "payout")
    ):
        return "settlements"
    return "sales"


def _money_from_text(value: str) -> int:
    digits = re.sub(r"[^0-9]", "", str(value or ""))
    return int(digits or 0)


def _baemin_dashboard_records(text: str, business_id: str, branch: str) -> dict[str, list[dict[str, Any]]]:
    """Capture summary data visible on the authenticated Baemin home dashboard."""
    compact = re.sub(r"\r\n?", "\n", str(text or ""))
    compact = "\n".join(line.strip() for line in compact.splitlines() if line.strip())
    today = datetime.now(KST).date()
    yesterday = today - timedelta(days=1)
    collected_at = _now()
    records = _delivery_empty_record_lists()

    sales_match = re.search(r"어제\s*주문금액\s*([0-9,]+)\s*원.*?어제\s*주문수\s*([0-9,]+)\s*건", compact, re.S)
    if sales_match:
        amount = _money_from_text(sales_match.group(1))
        order_count = _money_from_text(sales_match.group(2))
        source_id = f"baemin-dashboard-sales-{yesterday.isoformat()}"
        records["sales"].append(
            {
                "id": hashlib.sha256(f"{business_id}|{branch}|{source_id}".encode("utf-8")).hexdigest(),
                "source_id": source_id,
                "business_id": business_id,
                "branch": branch,
                "service": "baemin",
                "platform": "baemin",
                "record_type": "sales",
                "occurred_on": yesterday.isoformat(),
                "gross_amount": amount,
                "order_count": order_count,
                "order_status": "dashboard_summary",
                "collected_at": collected_at,
            }
        )

    settlement_match = re.search(r"입금\s*예정\s*금액\s*([0-9,]+)\s*원", compact)
    if settlement_match:
        amount = _money_from_text(settlement_match.group(1))
        source_id = f"baemin-dashboard-settlement-{today.isoformat()}"
        records["settlements"].append(
            {
                "id": hashlib.sha256(f"{business_id}|{branch}|{source_id}".encode("utf-8")).hexdigest(),
                "source_id": source_id,
                "settlement_id": source_id,
                "business_id": business_id,
                "branch": branch,
                "service": "baemin",
                "platform": "baemin",
                "record_type": "settlements",
                "occurred_on": today.isoformat(),
                "settlement_amount": amount,
                "settlement_status": "입금예정",
                "collected_at": collected_at,
            }
        )

    review_matches = re.finditer(r"(오늘|어제)\n(.{8,800}?)\n열정국밥\s+중랑구중화점", compact, re.S)
    for index, match in enumerate(review_matches, start=1):
        review_text = re.sub(r"\s+", " ", match.group(2)).strip()
        if not review_text or review_text == "열정국밥 중랑구중화점":
            continue
        occurred_on = today if match.group(1) == "오늘" else yesterday
        source_material = f"baemin-dashboard-review-{occurred_on.isoformat()}-{index}-{review_text[:80]}"
        source_id = hashlib.sha256(source_material.encode("utf-8")).hexdigest()[:32]
        records["reviews"].append(
            {
                "id": hashlib.sha256(f"{business_id}|{branch}|baemin|reviews|{source_id}".encode("utf-8")).hexdigest(),
                "source_id": source_id,
                "review_id": source_id,
                "business_id": business_id,
                "branch": branch,
                "service": "baemin",
                "platform": "baemin",
                "record_type": "reviews",
                "occurred_on": occurred_on.isoformat(),
                "rating": 0,
                "review_text": review_text[:4000],
                "reply_status": "",
                "collected_at": collected_at,
            }
        )
    return records


def _baemin_bridge_login_state(url: str, text: str) -> str:
    lowered_url = str(url or "").lower()
    lowered_text = str(text or "").lower()
    if any(
        term in lowered_text
        for term in (
            "보안 위배 접근 제한",
            "올바르지 않은 요청",
            "잠시 이용이 제한",
            "비정상 동작",
            "비정상적인 동작",
            "잠시 후 다시 시도",
            "access denied",
            "forbidden",
        )
    ):
        return "blocked"
    if any(term in lowered_text for term in ("captcha", "캡차", "보안문자", "2차 인증", "추가 인증", "본인인증", "휴대폰 인증", "기기 인증", "인증번호")):
        return "challenge"
    if "login" in lowered_url or all(marker in text for marker in ("로그인", "회원가입")):
        return "login"
    return "authenticated"


def _delivery_bridge_login_state(url: str, text: str) -> str:
    decision = classify_portal_state(url, text)
    if decision.state == "portal_error":
        return "blocked"
    if decision.state in {"captcha_required", "otp_required"}:
        return "challenge"
    if decision.state == "login_required":
        return "login"
    return "authenticated" if decision.state == "collectable_page" else "challenge"


def _delivery_bridge_challenge_code(service: str, text: str) -> str:
    lowered_text = str(text or "").lower()
    if service == "ddangyo" and any(
        term in lowered_text for term in ("captcha", "캡차", "보안문자", "자동입력방지", "숫자를 입력")
    ):
        return "DDANGYO_NUMERIC_CAPTCHA_REQUIRED"
    return "PORTAL_AUTH_CHALLENGE"


def _delivery_captcha_value_for_account(
    payload: dict[str, Any],
    account: dict[str, Any],
    service: str,
    business_id: str,
    branch: str,
) -> str:
    if service != "ddangyo" or payload.get("operator_approved") is not True:
        return ""
    values = payload.get("captcha_values") if isinstance(payload.get("captcha_values"), dict) else {}
    run_key = _delivery_run_key(service, business_id, branch)
    candidates = (
        approved_operator_input(payload),
        payload.get("captcha_value"),
        payload.get("captcha"),
        values.get(run_key),
        values.get(str(account.get("id") or "")),
        values.get(service),
    )
    for candidate in candidates:
        digits = re.sub(r"[^0-9]", "", str(candidate or ""))
        if 3 <= len(digits) <= 8:
            return digits
    return ""


def _url_origin(value: str) -> str:
    parsed = urlparse(str(value or ""))
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    return str(value or "").strip().lower()


def _delivery_captcha_automation_approval(
    payload: dict[str, Any],
    user: dict[str, Any],
    service: str,
    business_id: str,
    branch: str,
) -> dict[str, Any]:
    if service != "ddangyo":
        return {}
    approved = payload.get("captcha_auto_approved") is True
    manual_value = _delivery_captcha_value_for_account(payload, {}, service, business_id, branch)
    if not approved and payload.get("operator_approved") is True and not manual_value:
        approved = True
    if not approved:
        return {}
    scope = payload.get("captcha_approval_scope") if isinstance(payload.get("captcha_approval_scope"), dict) else {}
    allowed_origins = scope.get("origins") if isinstance(scope.get("origins"), list) else []
    return {
        "approved": True,
        "approved_by": str(scope.get("approved_by") or user.get("email") or user.get("id") or "unknown"),
        "approved_at": _now(),
        "approval_source": str(scope.get("approval_source") or "operator_request"),
        "service": service,
        "business_id": business_id,
        "branch": branch,
        "origin": _url_origin(str(scope.get("origin") or scope.get("page_url") or "https://boss.ddangyo.com/")),
        "origins": [_url_origin(str(item)) for item in allowed_origins if str(item).strip()],
        "challenge_kind": "captcha",
        "automation": "llm_vision_read_and_fill",
        "max_executions": max(1, min(int(scope.get("max_executions") or 1), 10)),
    }


def _delivery_captcha_automation_allowed(approval: dict[str, Any], page_url: str) -> tuple[bool, str]:
    if not approval or approval.get("approved") is not True:
        return False, "captcha_auto_approval_missing"
    actual_origin = _url_origin(page_url)
    approved_origin = _url_origin(str(approval.get("origin") or ""))
    allowed_origins = {
        _url_origin(str(item))
        for item in approval.get("origins", [])
        if str(item).strip()
    }
    if approved_origin and actual_origin != approved_origin:
        return False, "captcha_auto_origin_out_of_scope"
    if allowed_origins and actual_origin not in allowed_origins:
        return False, "captcha_auto_origin_out_of_scope"
    if str(approval.get("challenge_kind") or "") != "captcha":
        return False, "captcha_auto_challenge_kind_out_of_scope"
    return True, "captcha_auto_approval_scope_match"


def _record_delivery_captcha_automation_event(
    event: str,
    approval: dict[str, Any],
    *,
    url: str,
    session_id: str,
    work_key: str,
    run_id: str = "",
    reason: str = "",
) -> None:
    _append_delivery_browser_session_event(
        event,
        {
            "service": approval.get("service") or "ddangyo",
            "business_id": approval.get("business_id") or "",
            "branch": approval.get("branch") or "",
            "run_id": run_id,
            "session_id": session_id,
            "work_key": work_key,
            "approved_by": approval.get("approved_by") or "",
            "approved_at": approval.get("approved_at") or "",
            "approval_source": approval.get("approval_source") or "",
            "approved_origin": approval.get("origin") or "",
            "actual_origin": _url_origin(url),
            "challenge_kind": "captcha",
            "automation": approval.get("automation") or "llm_vision_read_and_fill",
            "reason": reason,
        },
    )


def _delivery_challenge_message(service: str, service_label: str) -> str:
    if service == "ddangyo":
        return (
            "땡겨요 ID/PW 자동입력은 완료됐고 숫자 캡챠 승인이 필요합니다. "
            "승인 범위가 있으면 같은 세션에서 모델 판독과 입력을 자동 수행하고, 승인 범위가 없으면 대기합니다."
        )
    return f"{service_label} 포털이 추가 인증을 요구합니다. PC 브라우저에서 인증을 완료한 뒤 다시 수집해야 합니다."


async def _delivery_bridge_fill_ddangyo_numeric_captcha(page: Any, captcha_value: str) -> bool:
    digits = re.sub(r"[^0-9]", "", str(captcha_value or ""))
    if not (3 <= len(digits) <= 8):
        return False
    selectors = _DELIVERY_CAPTCHA_SELECTORS.get("ddangyo", ())
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            if hasattr(locator, "count") and hasattr(locator, "is_visible"):
                if not await locator.count() or not await locator.is_visible(timeout=700):
                    continue
            await locator.fill(digits)
            clicked = await _delivery_bridge_click_login(page, "ddangyo")
            if not clicked and hasattr(locator, "press"):
                await locator.press("Enter")
            await page.wait_for_timeout(3000)
            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass
            return True
        except Exception:
            continue
    try:
        result = await page.evaluate(
            r"""
            ({digits, selectors}) => {
              const visible = element => {
                if (!element) return false;
                const style = window.getComputedStyle(element);
                const rect = element.getBoundingClientRect();
                return style.visibility !== 'hidden'
                  && style.display !== 'none'
                  && rect.width > 0
                  && rect.height > 0
                  && element.type !== 'hidden'
                  && !element.disabled;
              };
              const setNativeValue = (element, value) => {
                const descriptor = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(element), 'value');
                if (descriptor && descriptor.set) descriptor.set.call(element, value);
                else element.value = value;
                element.dispatchEvent(new Event('input', {bubbles: true}));
                element.dispatchEvent(new Event('change', {bubbles: true}));
                element.dispatchEvent(new KeyboardEvent('keyup', {bubbles: true, key: 'Unidentified'}));
              };
              let input = null;
              for (const selector of selectors) {
                try {
                  input = [...document.querySelectorAll(selector)].find(visible);
                  if (input) break;
                } catch (_) {}
              }
              if (!input) return {filled: false, reason: 'CAPTCHA_INPUT_NOT_FOUND'};
              input.focus();
              setNativeValue(input, digits);
              const submit = [...document.querySelectorAll('button,a,[role="button"],input[type="button"],input[type="submit"]')]
                .find(element => {
                  if (!visible(element)) return false;
                  const text = String(element.innerText || element.textContent || element.value || '').trim().toLowerCase();
                  return ['로그인', '확인', 'login', 'sign in'].some(label => text.includes(label));
                });
              if (submit) submit.click();
              else input.dispatchEvent(new KeyboardEvent('keydown', {bubbles: true, key: 'Enter', code: 'Enter'}));
              return {filled: true, clicked: Boolean(submit), reason: ''};
            }
            """,
            {"digits": digits, "selectors": list(selectors)},
        )
        if not (isinstance(result, dict) and result.get("filled")):
            return False
        await page.wait_for_timeout(3000)
        try:
            await page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        return True
    except Exception:
        return False


def _delivery_challenge_screenshot_path(service: str, business_id: str, branch: str, session_id: str) -> Path:
    safe_service = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(service or "portal")).strip("-") or "portal"
    safe_business = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(business_id or "business")).strip("-") or "business"
    branch_hash = hashlib.sha256(str(branch or "").encode("utf-8")).hexdigest()[:10]
    session_hash = hashlib.sha256(str(session_id or "").encode("utf-8")).hexdigest()[:10]
    timestamp = datetime.now(KST).strftime("%Y%m%d-%H%M%S")
    return DATA_DIR / "delivery_auth_challenges" / f"{timestamp}-{safe_service}-{safe_business}-{branch_hash}-{session_hash}.png"


async def _capture_delivery_challenge_screenshot(
    page: Any,
    *,
    service: str,
    business_id: str,
    branch: str,
    session_id: str,
) -> str:
    try:
        image = await page.screenshot(full_page=True)
    except Exception:
        return ""
    if not image:
        return ""
    path = _delivery_challenge_screenshot_path(service, business_id, branch, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(image)
    return str(path)


async def _baemin_bridge_first_visible(page: Any, selectors: tuple[str, ...]) -> Any | None:
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            if not hasattr(locator, "count") or not hasattr(locator, "is_visible"):
                return locator
            if await locator.count() and await locator.is_visible(timeout=700):
                return locator
        except Exception:
            continue
    return None


async def _baemin_bridge_fill_first(page: Any, selectors: tuple[str, ...], value: str) -> bool:
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            if hasattr(locator, "count") and hasattr(locator, "is_visible"):
                if not await locator.count() or not await locator.is_visible(timeout=700):
                    continue
            await locator.fill(value)
            return True
        except Exception:
            continue
    return False


async def _delivery_bridge_fill_login_dom(page: Any, service: str, username: str, password: str) -> dict[str, Any]:
    selectors = _delivery_login_selectors(service)
    try:
        result = await page.evaluate(
            r"""
            ({username, password, usernameSelectors, passwordSelectors, submitSelectors}) => {
              const visible = element => {
                if (!element) return false;
                const style = window.getComputedStyle(element);
                const rect = element.getBoundingClientRect();
                return style.visibility !== 'hidden'
                  && style.display !== 'none'
                  && rect.width > 0
                  && rect.height > 0
                  && element.type !== 'hidden'
                  && !element.disabled;
              };
              const firstVisible = selectors => {
                for (const selector of selectors) {
                  try {
                    const match = [...document.querySelectorAll(selector)].find(visible);
                    if (match) return match;
                  } catch (_) {}
                }
                return null;
              };
              const setNativeValue = (element, value) => {
                const prototype = Object.getPrototypeOf(element);
                const descriptor = Object.getOwnPropertyDescriptor(prototype, 'value');
                if (descriptor && descriptor.set) descriptor.set.call(element, value);
                else element.value = value;
                element.dispatchEvent(new Event('input', {bubbles: true}));
                element.dispatchEvent(new Event('change', {bubbles: true}));
                element.dispatchEvent(new KeyboardEvent('keyup', {bubbles: true, key: 'Unidentified'}));
              };
              const userInput = firstVisible(usernameSelectors);
              const passwordInput = firstVisible(passwordSelectors);
              if (!userInput || !passwordInput) {
                return {filled: false, clicked: false, reason: 'LOGIN_FORM_NOT_FOUND'};
              }
              userInput.focus();
              setNativeValue(userInput, username);
              passwordInput.focus();
              setNativeValue(passwordInput, password);

              let submit = firstVisible(submitSelectors);
              if (!submit) {
                const labels = ['로그인', 'login', 'sign in', '확인'];
                submit = [...document.querySelectorAll('button,a,[role="button"],input[type="button"],input[type="submit"]')]
                  .find(element => {
                    if (!visible(element)) return false;
                    const text = String(element.innerText || element.textContent || element.value || '').trim().toLowerCase();
                    return labels.some(label => text.includes(label));
                  });
              }
              if (submit) {
                submit.click();
                return {filled: true, clicked: true, reason: ''};
              }
              const form = passwordInput.closest('form') || userInput.closest('form');
              if (form) {
                if (typeof form.requestSubmit === 'function') form.requestSubmit();
                else form.submit();
                return {filled: true, clicked: true, reason: 'FORM_SUBMIT'};
              }
              passwordInput.dispatchEvent(new KeyboardEvent('keydown', {bubbles: true, key: 'Enter', code: 'Enter'}));
              passwordInput.dispatchEvent(new KeyboardEvent('keyup', {bubbles: true, key: 'Enter', code: 'Enter'}));
              return {filled: true, clicked: false, reason: 'ENTER_DISPATCHED'};
            }
            """,
            {
                "username": username,
                "password": password,
                "usernameSelectors": list(selectors["username"]),
                "passwordSelectors": list(selectors["password"]),
                "submitSelectors": list(selectors["submit"]),
            },
        )
        return result if isinstance(result, dict) else {"filled": bool(result), "clicked": False, "reason": ""}
    except Exception as exc:
        return {"filled": False, "clicked": False, "reason": exc.__class__.__name__}


async def _delivery_bridge_click_login(page: Any, service: str = "") -> bool:
    for selector in _delivery_login_selectors(service)["submit"]:
        locator = page.locator(selector).first
        try:
            if hasattr(locator, "count") and hasattr(locator, "is_visible"):
                if not await locator.count() or not await locator.is_visible(timeout=700):
                    continue
            await locator.click(timeout=4000)
            return True
        except Exception:
            continue
    try:
        result = await page.evaluate(
            r"""
            () => {
              const visible = element => {
                const style = window.getComputedStyle(element);
                const rect = element.getBoundingClientRect();
                return style.visibility !== 'hidden'
                  && style.display !== 'none'
                  && rect.width > 0
                  && rect.height > 0;
              };
              const buttons = [
                ...document.querySelectorAll('button,input[type="submit"],input[type="button"],a,[role="button"]')
              ];
              const target = buttons.find(element => {
                if (!visible(element) || element.disabled) return false;
                const text = String(element.innerText || element.textContent || element.value || '').trim().toLowerCase();
                return element.type === 'submit'
                  || text.includes('로그인')
                  || text.includes('login')
                  || text.includes('sign in');
              });
              if (target) {
                target.click();
                return true;
              }
              const password = [...document.querySelectorAll('input[type="password"]')].find(visible);
              if (!password) return false;
              password.dispatchEvent(new KeyboardEvent('keydown', {bubbles: true, key: 'Enter', code: 'Enter'}));
              password.dispatchEvent(new KeyboardEvent('keyup', {bubbles: true, key: 'Enter', code: 'Enter'}));
              return true;
            }
            """
        )
        return result is True
    except Exception:
        return False
    return False


async def _baemin_bridge_click_login(page: Any) -> bool:
    return await _delivery_bridge_click_login(page, "baemin")


async def _baemin_bridge_login_with_saved_secret(page: Any, account: dict[str, Any]) -> dict[str, Any] | None:
    username = str(account.get("username") or "").strip()
    password = _decrypt_secret(str(account.get("password_enc") or "")) if _has_secret_value(account, "password") else ""
    if not username or not password:
        return {
            "status": "credential_required",
            "error_code": "PC_AGENT_LOGIN_REQUIRED",
            "records": {},
            "message": "PC Agent 브라우저가 배민 로그인 화면입니다. 저장된 배민 계정 비밀번호가 필요합니다.",
        }
    try:
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass
        try:
            await page.wait_for_selector("input[type='password']", state="visible", timeout=8000)
        except Exception:
            pass
        selectors = _delivery_login_selectors("baemin")
        username_filled = await _baemin_bridge_fill_first(
            page,
            selectors["username"],
            username,
        )
        password_filled = await _baemin_bridge_fill_first(
            page,
            selectors["password"],
            password,
        )
        if not username_filled or not password_filled:
            dom_result = await _delivery_bridge_fill_login_dom(page, "baemin", username, password)
            if not dom_result.get("filled"):
                return {
                    "status": "portal_action_required",
                    "error_code": "LOGIN_FORM_NOT_FOUND",
                    "records": {},
                    "diagnostics": {"login_automation": "dom_fallback_failed", "login_reason": str(dom_result.get("reason") or "")},
                }
            clicked = bool(dom_result.get("clicked"))
        else:
            clicked = await _baemin_bridge_click_login(page)
        if not clicked:
            password_input = await _baemin_bridge_first_visible(
                page,
                selectors["password"],
            )
            if password_input is not None and hasattr(password_input, "press"):
                await password_input.press("Enter")
            elif hasattr(page, "press_key"):
                await page.press_key("Enter")
        await page.wait_for_timeout(5000)
        try:
            await page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
    finally:
        password = ""
    return None


async def _delivery_bridge_login_with_saved_secret(
    page: Any,
    account: dict[str, Any],
    service_label: str,
) -> dict[str, Any] | None:
    service = str(account.get("service") or "").strip()
    username = str(account.get("username") or "").strip()
    password = _decrypt_secret(str(account.get("password_enc") or "")) if _has_secret_value(account, "password") else ""
    if not username or not password:
        return {
            "status": "credential_required",
            "error_code": "PC_AGENT_LOGIN_REQUIRED",
            "records": {},
            "message": f"PC Agent 브라우저가 {service_label} 로그인 화면입니다. 저장된 계정 ID/PW가 필요합니다.",
        }
    try:
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass
        try:
            await page.wait_for_selector("input[type='password']", state="visible", timeout=8000)
        except Exception:
            pass
        selectors = _delivery_login_selectors(service)
        username_filled = await _baemin_bridge_fill_first(
            page,
            selectors["username"],
            username,
        )
        password_filled = await _baemin_bridge_fill_first(
            page,
            selectors["password"],
            password,
        )
        if not username_filled or not password_filled:
            dom_result = await _delivery_bridge_fill_login_dom(page, service, username, password)
            if not dom_result.get("filled"):
                return {
                    "status": "portal_action_required",
                    "error_code": "LOGIN_FORM_NOT_FOUND",
                    "records": {},
                    "diagnostics": {"login_automation": "dom_fallback_failed", "login_reason": str(dom_result.get("reason") or "")},
                }
            clicked = bool(dom_result.get("clicked"))
        else:
            clicked = await _delivery_bridge_click_login(page, service)
        if not clicked:
            password_input = await _baemin_bridge_first_visible(
                page,
                selectors["password"],
            )
            if password_input is not None and hasattr(password_input, "press"):
                await password_input.press("Enter")
            elif hasattr(page, "press_key"):
                await page.press_key("Enter")
        await page.wait_for_timeout(5000)
        try:
            await page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
    finally:
        password = ""
    return None


async def _delivery_bridge_click_first(page: Any, labels: tuple[str, ...], timeout: int = 2500) -> bool:
    if not hasattr(page, "get_by_role"):
        try:
            clicked = await page.evaluate(
                r"""
                labels => {
                  const normalizedLabels = labels.map(value => String(value || '').toLowerCase());
                  const candidates = [
                    ...document.querySelectorAll('button,a,[role="button"],input[type="button"],input[type="submit"],li,span,div')
                  ];
                  const visible = element => {
                    const style = window.getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.visibility !== 'hidden' && style.display !== 'none' && rect.width > 0 && rect.height > 0;
                  };
                  const textOf = element => String(element.innerText || element.textContent || element.value || '').trim().toLowerCase();
                  const target = candidates.find(element => {
                    if (!visible(element)) return false;
                    const text = textOf(element);
                    return text && normalizedLabels.some(label => text.includes(label));
                  });
                  if (!target) return false;
                  target.click();
                  return true;
                }
                """,
                list(labels),
            )
            if clicked:
                await page.wait_for_timeout(800)
                return True
        except Exception:
            return False
    for label in labels:
        pattern = re.compile(re.escape(label), re.I)
        for role in ("button", "link", None):
            try:
                matches = page.get_by_role(role, name=pattern) if role else page.get_by_text(pattern)
                count = await matches.count() if hasattr(matches, "count") else 0
            except Exception:
                continue
            for index in range(min(count, 20)):
                locator = matches.nth(index)
                try:
                    if await locator.is_visible(timeout=500):
                        await locator.click(timeout=timeout)
                        await page.wait_for_timeout(800)
                        return True
                except Exception:
                    continue
    return False


async def _delivery_bridge_set_period(page: Any, date_from: str, date_to: str) -> None:
    try:
        if not hasattr(page.locator("body"), "count"):
            await page.evaluate(
                r"""
                ({dateFrom, dateTo}) => {
                  const dateInputs = [...document.querySelectorAll('input[type="date"]')];
                  if (dateInputs[0]) dateInputs[0].value = dateFrom;
                  if (dateInputs[1]) dateInputs[1].value = dateTo;
                  const startInputs = [...document.querySelectorAll('input[title*="시작 날짜"],input[placeholder*="시작"]')];
                  const endInputs = [...document.querySelectorAll('input[title*="종료 날짜"],input[placeholder*="종료"]')];
                  if (!dateInputs[0] && startInputs[0]) startInputs[0].value = dateFrom;
                  if (!dateInputs[1] && endInputs[0]) endInputs[0].value = dateTo;
                  [...dateInputs, ...startInputs, ...endInputs].forEach(input => {
                    input.dispatchEvent(new Event('input', {bubbles: true}));
                    input.dispatchEvent(new Event('change', {bubbles: true}));
                  });
                }
                """,
                {"dateFrom": date_from, "dateTo": date_to},
            )
            await _delivery_bridge_click_first(page, ("조회", "검색", "적용"), timeout=2500)
            return
        date_inputs = page.locator("input[type='date']")
        count = await date_inputs.count()
        if count >= 1:
            await date_inputs.nth(0).fill(date_from)
        if count >= 2:
            await date_inputs.nth(1).fill(date_to)
        if count < 2:
            for selector, value in (("input[title*='시작 날짜']", date_from), ("input[title*='종료 날짜']", date_to)):
                locator = page.locator(selector).first
                try:
                    if await locator.count() and await locator.is_visible(timeout=400):
                        await locator.fill(value)
                except Exception:
                    continue
        await _delivery_bridge_click_first(page, ("조회", "검색", "적용"), timeout=2500)
    except Exception:
        return


async def _collect_delivery_from_browser_bridge_session_async(
    account: dict[str, Any],
    browser_auth: dict[str, str],
    date_from: str,
    date_to: str,
) -> dict[str, Any]:
    service = str(account.get("service") or "").strip()
    session_id = str(browser_auth.get("browser_session_id") or "").strip()
    stage_logs: list[dict[str, str]] = []
    if not session_id:
        started_at = time.monotonic()
        _append_delivery_stage_log(
            stage_logs,
            service=service,
            stage="browser_session",
            status="failed",
            started_at=started_at,
            error_code="PC_AGENT_SESSION_REQUIRED",
            reason="session_id_missing",
        )
        return {
            "status": "credential_required",
            "error_code": "PC_AGENT_SESSION_REQUIRED",
            "records": {},
            "diagnostics": _delivery_browser_diagnostics(browser_auth, session_id, stage_logs=stage_logs),
        }
    try:
        from app.browser_bridge.service import get_browser_bridge_service
        from app.services.yeoljeong_delivery_collectors import PORTAL_CONFIG, parse_portal_export

        config = PORTAL_CONFIG.get(service)
        if not config:
            return {"status": "failed", "error_code": "UNSUPPORTED_PLATFORM", "records": {}}
        service_label = _delivery_platform_label(service)
        bridge = get_browser_bridge_service()
        session = bridge.sessions.get(session_id)
        if not session:
            started_at = time.monotonic()
            _append_delivery_stage_log(
                stage_logs,
                service=service,
                stage="browser_session",
                status="failed",
                started_at=started_at,
                error_code="PC_AGENT_SESSION_NOT_FOUND",
                reason="session_not_found",
            )
            return {
                "status": "credential_required",
                "error_code": "PC_AGENT_SESSION_NOT_FOUND",
                "records": {},
                "diagnostics": _delivery_browser_diagnostics(browser_auth, session_id, stage_logs=stage_logs),
            }
        session_started_at = time.monotonic()
        _append_delivery_stage_log(
            stage_logs,
            service=service,
            stage="browser_session",
            status="success",
            started_at=session_started_at,
            reason="session_ready",
        )
        context = await bridge._context_for_session(session)
        page = await _delivery_bridge_page_for_service(context, service)

        if service == "baemin":
            home_url = "https://self.baemin.com/"
        else:
            home_url = str(account.get("portal_home_url") or account.get("home_url") or account.get("login_url") or config["login_url"])
        site_started_at = time.monotonic()
        try:
            await page.goto(home_url, wait_until="domcontentloaded", timeout=45000)
            _append_delivery_stage_log(
                stage_logs,
                service=service,
                stage="site_access",
                status="success",
                started_at=site_started_at,
                reason="goto_domcontentloaded",
                timeout_ms=45000,
            )
        except Exception:
            _append_delivery_stage_log(
                stage_logs,
                service=service,
                stage="site_access",
                status="failed",
                started_at=site_started_at,
                error_code="PORTAL_NAVIGATION_FAILED",
                reason="page_goto_failed",
                timeout_ms=45000,
            )
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass

        url = ""
        text = ""
        html = ""
        try:
            url = str(await page.evaluate("window.location.href") or "")
            text = str(await page.evaluate("document.body ? document.body.innerText : ''") or "")
            html = str(await page.evaluate("document.body ? document.body.innerHTML : ''") or "")
        except Exception:
            pass

        auth_diagnostics: dict[str, str] = {}
        login_state = _baemin_bridge_login_state(url, text) if service == "baemin" else _delivery_bridge_login_state(url, text)
        _append_delivery_stage_log(
            stage_logs,
            service=service,
            stage="auth_state",
            status="success" if login_state == "authenticated" else "pending",
            started_at=time.monotonic(),
            reason=login_state,
            current_url=url[:120],
        )
        if login_state == "login":
            login_result = (
                await _baemin_bridge_login_with_saved_secret(page, account)
                if service == "baemin"
                else await _delivery_bridge_login_with_saved_secret(page, account, service_label)
            )
            if login_result is not None:
                login_result.setdefault("diagnostics", {}).update(
                    {
                        "auth_mode": "pc_agent_browser",
                        "browser_session_id": session_id,
                        "browser_work_key": str(browser_auth.get("browser_work_key") or ""),
                        "url": url,
                        "browser_stage_logs": stage_logs,
                        "browser_stage_log_schema": SITE_STAGE_LOG_SCHEMA,
                    }
                )
                return login_result
            try:
                url = str(await page.evaluate("window.location.href") or url)
                text = str(await page.evaluate("document.body ? document.body.innerText : ''") or "")
                html = str(await page.evaluate("document.body ? document.body.innerHTML : ''") or "")
            except Exception:
                pass
            login_state = _baemin_bridge_login_state(url, text) if service == "baemin" else _delivery_bridge_login_state(url, text)
        if login_state == "blocked":
            return {
                "status": "portal_action_required",
                "error_code": f"{service.upper()}_SECURITY_BLOCKED",
                "records": {},
                "diagnostics": _delivery_browser_diagnostics(browser_auth, session_id, url=url, stage_logs=stage_logs),
                "message": f"{service_label} 포털이 접속을 보안 정책으로 차단했습니다. PC 브라우저에서 인증 또는 정산 CSV 업로드가 필요합니다.",
            }
        if login_state == "challenge":
            challenge_code = _delivery_bridge_challenge_code(service, text)
            challenge_screenshot = await _capture_delivery_challenge_screenshot(
                page,
                service=service,
                business_id=str(account.get("business_id") or ""),
                branch=str(account.get("branch") or ""),
                session_id=session_id,
            )
            diagnostics = {
                "auth_mode": "pc_agent_browser",
                "browser_session_id": session_id,
                "browser_work_key": str(browser_auth.get("browser_work_key") or ""),
                "url": url,
                "browser_stage_logs": stage_logs,
                "browser_stage_log_schema": SITE_STAGE_LOG_SCHEMA,
            }
            if challenge_screenshot:
                diagnostics["challenge_screenshot_path"] = challenge_screenshot
            captcha_value = str(account.get("captcha_value") or "")
            captcha_approval = account.get("_captcha_approval") if isinstance(account.get("_captcha_approval"), dict) else {}
            captcha_auto_allowed, captcha_auto_reason = _delivery_captcha_automation_allowed(captcha_approval, url)
            if captcha_approval:
                diagnostics["captcha_auto_approval"] = captcha_auto_reason
                diagnostics["captcha_approved_by"] = str(captcha_approval.get("approved_by") or "")
                diagnostics["captcha_approved_at"] = str(captcha_approval.get("approved_at") or "")
                diagnostics["captcha_approved_origin"] = str(captcha_approval.get("origin") or "")
            if challenge_code == "DDANGYO_NUMERIC_CAPTCHA_REQUIRED" and not captcha_value:
                if captcha_auto_allowed:
                    _record_delivery_captcha_automation_event(
                        "captcha_auto_approval_used",
                        captcha_approval,
                        url=url,
                        session_id=session_id,
                        work_key=str(browser_auth.get("browser_work_key") or ""),
                        run_id=str(account.get("_run_id") or ""),
                        reason=captcha_auto_reason,
                    )
                    try:
                        from app.services.captcha_vision_solver import solve_captcha_with_vision

                        captcha_value = await solve_captcha_with_vision(
                            page,
                            screenshot_path=str(challenge_screenshot or ""),
                            approval_context={**captcha_approval, "page_url": url},
                        )
                        if captcha_value:
                            diagnostics["captcha_mode"] = "approved_vision_auto_solved"
                            diagnostics["captcha_source"] = "approved_vision_model"
                        else:
                            diagnostics["captcha_vision"] = "no_digits"
                    except Exception as _captcha_vision_exc:
                        diagnostics["captcha_vision_error"] = str(_captcha_vision_exc)[:150]
                else:
                    diagnostics["captcha_vision"] = "approval_required"
            if challenge_code == "DDANGYO_NUMERIC_CAPTCHA_REQUIRED":
                if not captcha_value:
                    diagnostics["captcha_input"] = "operator_input_required"
                    return {
                        "status": "portal_action_required",
                        "error_code": challenge_code,
                        "message": "땡겨요 숫자 캡챠 자동입력 승인이 필요합니다. 승인 범위를 전달하면 같은 PC Agent 세션에서 모델 판독과 입력을 자동 수행합니다.",
                        "records": {},
                        "diagnostics": diagnostics,
                    }
                captcha_accepted = False
                _cred_username = str(account.get("username") or "").strip()
                _cred_password = _decrypt_secret(str(account.get("password_enc") or "")) if _has_secret_value(account, "password") else ""
                for _captcha_attempt in range(3):
                    if not captcha_value:
                        break
                    if _cred_username and _cred_password:
                        _login_sels = _delivery_login_selectors(service)
                        await _baemin_bridge_fill_first(page, _login_sels["username"], _cred_username)
                        await _baemin_bridge_fill_first(page, _login_sels["password"], _cred_password)
                    if not await _delivery_bridge_fill_ddangyo_numeric_captcha(page, captcha_value):
                        diagnostics["captcha_input"] = "input_failed"
                        break
                    try:
                        url = str(await page.evaluate("window.location.href") or url)
                        text = str(await page.evaluate("document.body ? document.body.innerText : ''") or "")
                        html = str(await page.evaluate("document.body ? document.body.innerHTML : ''") or "")
                    except Exception:
                        pass
                    login_state = _delivery_bridge_login_state(url, text)
                    diagnostics.update({"captcha_input": "submitted", "url": url})
                    if not diagnostics.get("captcha_mode"):
                        diagnostics["captcha_mode"] = "operator_confirmed_input"
                    if login_state == "challenge":
                        diagnostics["captcha_input"] = f"rejected_attempt_{_captcha_attempt + 1}"
                        if captcha_auto_allowed:
                            _record_delivery_captcha_automation_event(
                                "captcha_auto_retry_approval_used",
                                captcha_approval,
                                url=url,
                                session_id=session_id,
                                work_key=str(browser_auth.get("browser_work_key") or ""),
                                run_id=str(account.get("_run_id") or ""),
                                reason=f"{captcha_auto_reason}:retry_{_captcha_attempt + 1}",
                            )
                            try:
                                from app.services.captcha_vision_solver import solve_captcha_with_vision

                                captcha_value = await solve_captcha_with_vision(
                                    page,
                                    max_retries=1,
                                    approval_context={**captcha_approval, "page_url": url},
                                )
                                diagnostics["captcha_source"] = "approved_vision_model_retry"
                            except Exception as _captcha_retry_exc:
                                diagnostics["captcha_vision_error"] = str(_captcha_retry_exc)[:150]
                                captcha_value = ""
                        else:
                            captcha_value = ""
                        continue
                    if login_state != "authenticated":
                        diagnostics["captcha_input"] = f"submitted_{login_state}"
                        return {
                            "status": "portal_action_required",
                            "error_code": _delivery_bridge_challenge_code(service, text),
                            "records": {},
                            "diagnostics": diagnostics,
                            "message": _delivery_challenge_message(service, service_label),
                        }
                    diagnostics["captcha_input"] = "accepted"
                    auth_diagnostics.update({key: str(value) for key, value in diagnostics.items()})
                    captcha_accepted = True
                    break
                if not captcha_accepted:
                    return {
                        "status": "portal_action_required",
                        "error_code": challenge_code,
                        "records": {},
                        "diagnostics": diagnostics,
                        "message": _delivery_challenge_message(service, service_label),
                    }
            else:
                return {
                    "status": "portal_action_required",
                    "error_code": challenge_code,
                    "records": {},
                    "diagnostics": diagnostics,
                    "message": _delivery_challenge_message(service, service_label),
                }
        if login_state == "login":
            login_diagnostics: dict[str, str] = {
                "auth_mode": "pc_agent_browser",
                "browser_session_id": session_id,
                "browser_work_key": str(browser_auth.get("browser_work_key") or ""),
                "url": url,
                "browser_stage_log_schema": SITE_STAGE_LOG_SCHEMA,
            }
            login_diagnostics["browser_stage_logs"] = stage_logs
            login_screenshot = await _capture_delivery_challenge_screenshot(
                page,
                service=service,
                business_id=str(account.get("business_id") or ""),
                branch=str(account.get("branch") or ""),
                session_id=session_id,
            )
            if login_screenshot:
                login_diagnostics["login_failure_screenshot_path"] = login_screenshot
            return {
                "status": "credential_required",
                "error_code": "PC_AGENT_LOGIN_REQUIRED",
                "records": {},
                "diagnostics": login_diagnostics,
                "message": f"PC Agent 브라우저가 {service_label} 로그인 화면입니다. 먼저 해당 포털 로그인이 필요합니다.",
            }

        records = _delivery_empty_record_lists()
        diagnostics = _delivery_browser_diagnostics(browser_auth, session_id, url=url, stage_logs=stage_logs)
        diagnostics.update(auth_diagnostics)
        if service == "baemin":
            dashboard_records = _baemin_dashboard_records(
                text,
                str(account.get("business_id") or ""),
                str(account.get("branch") or ""),
            )
            for name, rows in dashboard_records.items():
                if rows:
                    records[name] = rows
            diagnostics["dashboard_sales"] = str(len(dashboard_records["sales"]))
            diagnostics["dashboard_settlements"] = str(len(dashboard_records["settlements"]))
            diagnostics["dashboard_reviews"] = str(len(dashboard_records["reviews"]))

        for kind, labels in config["sections"].items():
            section_started_at = time.monotonic()
            clicked = await _delivery_bridge_click_first(page, tuple(labels), timeout=3500)
            if clicked:
                await _delivery_bridge_set_period(page, date_from, date_to)
                try:
                    await page.wait_for_load_state("networkidle", timeout=5000)
                except Exception:
                    pass
            try:
                section_text = str(await page.evaluate("document.body ? document.body.innerText : ''") or "")
                section_html = str(await page.evaluate("document.body ? document.body.innerHTML : ''") or "")
            except Exception:
                section_text = text
                section_html = html
            parsed = parse_portal_export(
                service,
                kind,
                section_html or section_text,
                str(account.get("business_id") or ""),
                str(account.get("branch") or ""),
            )
            incoming = parsed.get("records", {}).get(kind) or []
            if incoming:
                records[kind] = incoming
            diagnostics[kind] = str(parsed.get("diagnostics", {}).get("source") or ("clicked" if clicked else "section_not_found"))
            _append_delivery_stage_log(
                stage_logs,
                service=service,
                stage=f"{kind}_data_collection",
                status="success" if incoming else "failed",
                started_at=section_started_at,
                error_code="" if incoming else str(parsed.get("error_code") or "NO_PARSEABLE_ROWS"),
                reason="rows_parsed" if incoming else diagnostics[kind],
                row_count=str(len(incoming)),
                timeout_ms=8500,
            )

        total_records = sum(len(rows) for rows in records.values())
        _append_delivery_stage_log(
            stage_logs,
            service=service,
            stage="data_collection",
            status="success" if total_records else "failed",
            started_at=time.monotonic(),
            error_code="" if total_records else "AUTHENTICATED_NO_ROWS",
            reason="records_found" if total_records else "authenticated_no_rows",
            row_count=str(total_records),
        )
        return {
            "status": "succeeded" if total_records else "partial",
            "error_code": "" if total_records else "AUTHENTICATED_NO_ROWS",
            "records": records,
            "diagnostics": diagnostics,
            "message": "" if total_records else f"{service_label} 로그인은 확인됐지만 조회 구간에서 표 데이터를 찾지 못했습니다.",
        }
    except Exception as exc:
        _append_delivery_stage_log(
            stage_logs,
            service=service,
            stage="collector_exception",
            status="failed",
            started_at=time.monotonic(),
            error_code=f"PC_AGENT_COLLECTOR_{exc.__class__.__name__.upper()}",
            reason=str(exc)[:160],
        )
        return {
            "status": "failed",
            "error_code": f"PC_AGENT_COLLECTOR_{exc.__class__.__name__.upper()}",
            "records": {},
            "diagnostics": _delivery_browser_diagnostics(browser_auth, session_id, stage_logs=stage_logs),
            "message": str(exc)[:300],
        }
    finally:
        await _close_delivery_browser_work_session_async(
            browser_auth,
            reason=f"delivery_collect_complete_{service or 'portal'}",
        )


async def _collect_baemin_from_browser_bridge_session_async(
    account: dict[str, Any],
    browser_auth: dict[str, str],
    backfill: dict[str, Any] | None = None,
) -> dict[str, Any]:
    session_id = str(browser_auth.get("browser_session_id") or "").strip()
    stage_logs: list[dict[str, str]] = []
    if not session_id:
        _append_delivery_stage_log(
            stage_logs,
            service="baemin",
            stage="browser_session",
            status="failed",
            started_at=time.monotonic(),
            error_code="PC_AGENT_SESSION_REQUIRED",
            reason="session_id_missing",
        )
        return {
            "status": "credential_required",
            "error_code": "PC_AGENT_SESSION_REQUIRED",
            "records": {},
            "diagnostics": _delivery_browser_diagnostics(browser_auth, session_id, stage_logs=stage_logs),
        }
    try:
        from app.browser_bridge.service import get_browser_bridge_service
        from app.services.baemin_order_history_collector import BackfillLimits, collect_baemin_order_history
        from app.services.baemin_review_collector import collect_reviews
        from app.services.baemin_ads_collector import collect_ads
        from app.services.yeoljeong_delivery_collectors import parse_portal_export

        bridge = get_browser_bridge_service()
        session = bridge.sessions.get(session_id)
        if not session:
            _append_delivery_stage_log(
                stage_logs,
                service="baemin",
                stage="browser_session",
                status="failed",
                started_at=time.monotonic(),
                error_code="PC_AGENT_SESSION_NOT_FOUND",
                reason="session_not_found",
            )
            return {
                "status": "credential_required",
                "error_code": "PC_AGENT_SESSION_NOT_FOUND",
                "records": {},
                "diagnostics": _delivery_browser_diagnostics(browser_auth, session_id, stage_logs=stage_logs),
            }
        _append_delivery_stage_log(
            stage_logs,
            service="baemin",
            stage="browser_session",
            status="success",
            started_at=time.monotonic(),
            reason="session_ready",
        )
        context = await bridge._context_for_session(session)
        page = await _delivery_bridge_page_for_service(context, "baemin")
        url = str(getattr(page, "url", "") or "")
        try:
            url = str(await page.evaluate("window.location.href") or url)
        except Exception:
            pass
        if "baemin.com" not in url.lower():
            site_started_at = time.monotonic()
            try:
                await page.goto("https://self.baemin.com/", wait_until="domcontentloaded", timeout=45000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                url = str(await page.evaluate("window.location.href") or "")
                _append_delivery_stage_log(
                    stage_logs,
                    service="baemin",
                    stage="site_access",
                    status="success",
                    started_at=site_started_at,
                    reason="goto_domcontentloaded",
                    timeout_ms=45000,
                    current_url=url[:120],
                )
            except Exception:
                _append_delivery_stage_log(
                    stage_logs,
                    service="baemin",
                    stage="site_access",
                    status="failed",
                    started_at=site_started_at,
                    error_code="PORTAL_NAVIGATION_FAILED",
                    reason="page_goto_failed",
                    timeout_ms=45000,
                )
        else:
            _append_delivery_stage_log(
                stage_logs,
                service="baemin",
                stage="site_access",
                status="success",
                started_at=time.monotonic(),
                reason="reused_baemin_tab",
                current_url=url[:120],
            )
        text = ""
        html = ""
        try:
            text = str(await page.evaluate("document.body ? document.body.innerText : ''") or "")
        except Exception:
            text = ""
        try:
            html = str(await page.evaluate("document.body ? document.body.innerHTML : ''") or "")
        except Exception:
            html = text
        login_state = _baemin_bridge_login_state(url, text)
        _append_delivery_stage_log(
            stage_logs,
            service="baemin",
            stage="auth_state",
            status="success" if login_state == "authenticated" else "pending",
            started_at=time.monotonic(),
            reason=login_state,
            current_url=url[:120],
        )
        if login_state == "blocked":
            return {
                "status": "portal_action_required",
                "error_code": "BAEMIN_SECURITY_BLOCKED",
                "records": {},
                "diagnostics": _delivery_browser_diagnostics(browser_auth, session_id, url=url, stage_logs=stage_logs),
                "message": "배민 포털이 접속을 보안 정책으로 차단했습니다. PC 브라우저에서 직접 인증 또는 정산 CSV 업로드가 필요합니다.",
            }
        if login_state == "challenge":
            challenge_screenshot = await _capture_delivery_challenge_screenshot(
                page,
                service="baemin",
                business_id=str(account.get("business_id") or ""),
                branch=str(account.get("branch") or ""),
                session_id=session_id,
            )
            diagnostics = {
                "auth_mode": "pc_agent_browser",
                "browser_session_id": session_id,
                "browser_work_key": str(browser_auth.get("browser_work_key") or ""),
                "browser_bridge_mode": str(browser_auth.get("browser_bridge_mode") or ""),
                "url": url,
                "browser_stage_logs": stage_logs,
                "browser_stage_log_schema": SITE_STAGE_LOG_SCHEMA,
            }
            if challenge_screenshot:
                diagnostics["challenge_screenshot_path"] = challenge_screenshot
            return {
                "status": "portal_action_required",
                "error_code": "PORTAL_AUTH_CHALLENGE",
                "records": {},
                "diagnostics": diagnostics,
                "message": "배민 포털이 추가 인증을 요구합니다. PC 브라우저에서 인증을 완료한 뒤 다시 수집해야 합니다.",
            }
        if login_state == "login":
            login_result = await _baemin_bridge_login_with_saved_secret(page, account)
            if login_result is not None:
                login_result.setdefault("diagnostics", {}).update(
                    {
                        "auth_mode": "pc_agent_browser",
                        "browser_session_id": session_id,
                        "browser_work_key": str(browser_auth.get("browser_work_key") or ""),
                        "browser_bridge_mode": str(browser_auth.get("browser_bridge_mode") or ""),
                        "url": url,
                        "browser_stage_logs": stage_logs,
                        "browser_stage_log_schema": SITE_STAGE_LOG_SCHEMA,
                    }
                )
                return login_result
            try:
                url = str(await page.evaluate("window.location.href") or url)
            except Exception:
                pass
            try:
                text = str(await page.evaluate("document.body ? document.body.innerText : ''") or "")
            except Exception:
                text = ""
            try:
                html = str(await page.evaluate("document.body ? document.body.innerHTML : ''") or "")
            except Exception:
                html = text
            login_state = _baemin_bridge_login_state(url, text)
        if login_state == "login":
            return {
                "status": "credential_required",
                "error_code": "PC_AGENT_LOGIN_REQUIRED",
                "records": {},
                "diagnostics": _delivery_browser_diagnostics(browser_auth, session_id, url=url, stage_logs=stage_logs),
                "message": "PC Agent 브라우저가 배민 로그인 화면입니다. 먼저 해당 브라우저에서 배민 관리자 로그인이 필요합니다.",
            }
        if login_state == "challenge":
            challenge_screenshot = await _capture_delivery_challenge_screenshot(
                page,
                service="baemin",
                business_id=str(account.get("business_id") or ""),
                branch=str(account.get("branch") or ""),
                session_id=session_id,
            )
            diagnostics = {
                "auth_mode": "pc_agent_browser",
                "browser_session_id": session_id,
                "browser_work_key": str(browser_auth.get("browser_work_key") or ""),
                "browser_bridge_mode": str(browser_auth.get("browser_bridge_mode") or ""),
                "url": url,
                "browser_stage_logs": stage_logs,
                "browser_stage_log_schema": SITE_STAGE_LOG_SCHEMA,
            }
            if challenge_screenshot:
                diagnostics["challenge_screenshot_path"] = challenge_screenshot
            return {
                "status": "portal_action_required",
                "error_code": "PORTAL_AUTH_CHALLENGE",
                "records": {},
                "diagnostics": diagnostics,
                "message": "배민 포털이 추가 인증을 요구합니다. PC 브라우저에서 인증을 완료한 뒤 다시 수집해야 합니다.",
            }
        if login_state == "blocked":
            return {
                "status": "portal_action_required",
                "error_code": "BAEMIN_SECURITY_BLOCKED",
                "records": {},
                "diagnostics": _delivery_browser_diagnostics(browser_auth, session_id, url=url, stage_logs=stage_logs),
                "message": "배민 포털이 접속을 보안 정책으로 차단했습니다. PC 브라우저에서 직접 인증 또는 정산 CSV 업로드가 필요합니다.",
            }
        full_backfill = bool(backfill and backfill.get("mode") == "full_backfill")
        max_orders = min(300, max(1, int((backfill or {}).get("max_orders") or account.get("_max_orders") or 300)))
        history_result = await collect_baemin_order_history(
            page,
            account,
            str(account.get("_date_from") or ""),
            str(account.get("_date_to") or ""),
            {
                "max_orders": max_orders,
                "checkpoint": (backfill or {}).get("checkpoint") or {},
                "limits": BackfillLimits(max_records=max_orders, max_runtime_seconds=12 * 60),
            },
        )
        history_records = history_result.get("records") if isinstance(history_result, dict) else {}
        history_total = sum(
            len(rows)
            for rows in (history_records or {}).values()
            if isinstance(rows, list)
        )
        _append_delivery_stage_log(
            stage_logs,
            service="baemin",
            stage="order_history_data_collection",
            status="success" if history_total else "failed",
            started_at=time.monotonic(),
            error_code="" if history_total else str((history_result or {}).get("error_code") or "NO_ORDER_HISTORY_ROWS"),
            reason="rows_parsed" if history_total else str((history_result or {}).get("status") or "empty"),
            row_count=str(history_total),
        )

        source = html or text
        dashboard_records = _baemin_dashboard_records(
            text,
            str(account.get("business_id") or ""),
            str(account.get("branch") or ""),
        )
        kind = _baemin_bridge_page_kind(text)
        parsed = parse_portal_export(
            "baemin",
            kind,
            source,
            str(account.get("business_id") or ""),
            str(account.get("branch") or ""),
        )
        records = _delivery_empty_record_lists()
        if history_total:
            for name, rows in (history_records or {}).items():
                if rows:
                    records[name] = list(rows)
        review_result: dict[str, Any] = {}
        ads_result: dict[str, Any] = {}
        if full_backfill:
            max_reviews = min(300, max(1, int((backfill or {}).get("max_reviews") or 300)))
            review_result = await collect_reviews(
                page,
                business_id=str(account.get("business_id") or ""),
                branch=str(account.get("branch") or ""),
                max_records=max_reviews,
            )
            ads_result = await collect_ads(
                page,
                business_id=str(account.get("business_id") or ""),
                branch=str(account.get("branch") or ""),
            )
            _append_delivery_stage_log(
                stage_logs,
                service="baemin",
                stage="review_data_collection",
                status="success" if ((review_result or {}).get("records") or {}).get("reviews") else "failed",
                started_at=time.monotonic(),
                error_code="" if ((review_result or {}).get("records") or {}).get("reviews") else str((review_result or {}).get("error_code") or "NO_REVIEW_ROWS"),
                reason=str((review_result or {}).get("status") or ""),
                row_count=str(len(((review_result or {}).get("records") or {}).get("reviews") or [])),
            )
            _append_delivery_stage_log(
                stage_logs,
                service="baemin",
                stage="ads_data_collection",
                status="success" if ((ads_result or {}).get("records") or {}).get("ads") else "failed",
                started_at=time.monotonic(),
                error_code="" if ((ads_result or {}).get("records") or {}).get("ads") else str((ads_result or {}).get("error_code") or "NO_ADS_ROWS"),
                reason=str((ads_result or {}).get("status") or ""),
                row_count=str(len(((ads_result or {}).get("records") or {}).get("ads") or [])),
            )
            for name, rows in (review_result.get("records") or {}).items():
                if rows:
                    records[name] = list(rows)
            for name, rows in (ads_result.get("records") or {}).items():
                if rows:
                    records[name] = list(rows)
        for name, rows in dashboard_records.items():
            if rows and not records.get(name):
                records[name] = rows
        for name, rows in (parsed.get("records") or {}).items():
            if rows and not records.get(name):
                records[name] = rows
        total_records = sum(len(rows) for rows in records.values())
        _append_delivery_stage_log(
            stage_logs,
            service="baemin",
            stage="data_collection",
            status="success" if total_records else "failed",
            started_at=time.monotonic(),
            error_code="" if total_records else str(parsed.get("error_code") or "NO_PARSEABLE_ROWS"),
            reason="records_found" if total_records else str(parsed.get("status") or "empty"),
            row_count=str(total_records),
        )
        status = "succeeded" if total_records else str(parsed.get("status") or "partial")
        error_code = "" if total_records else str(parsed.get("error_code") or "")
        diagnostics = dict(parsed.get("diagnostics") or {})
        diagnostics.update(
            {
                "auth_mode": "pc_agent_browser",
                "browser_session_id": session_id,
                "browser_work_key": str(browser_auth.get("browser_work_key") or ""),
                "browser_bridge_mode": str(browser_auth.get("browser_bridge_mode") or ""),
                "url": url,
                "parsed_page_kind": kind,
                "order_history_status": str((history_result or {}).get("status") or ""),
                "order_history_error_code": str((history_result or {}).get("error_code") or ""),
                "order_history_orders_seen": str(
                    ((history_result or {}).get("diagnostics") or {}).get("orders_seen") or 0
                ),
                "order_history_orders_saved": str(
                    ((history_result or {}).get("diagnostics") or {}).get("orders_saved") or 0
                ),
                "order_history_detail_failed": str(
                    ((history_result or {}).get("diagnostics") or {}).get("detail_failed") or 0
                ),
                "order_history_settlement_pending": str(
                    ((history_result or {}).get("diagnostics") or {}).get("settlement_pending") or 0
                ),
                "checkpoint": ((history_result or {}).get("diagnostics") or {}).get("checkpoint_out") or {},
                "review_backfill_status": str((review_result or {}).get("status") or ""),
                "review_backfill_reviews_saved": len(((review_result or {}).get("records") or {}).get("reviews") or []),
                "ads_backfill_status": str((ads_result or {}).get("status") or ""),
                "ads_backfill_ads_saved": len(((ads_result or {}).get("records") or {}).get("ads") or []),
                "dashboard_sales": str(len(dashboard_records["sales"])),
                "dashboard_settlements": str(len(dashboard_records["settlements"])),
                "dashboard_reviews": str(len(dashboard_records["reviews"])),
                "browser_stage_logs": stage_logs,
                "browser_stage_log_schema": SITE_STAGE_LOG_SCHEMA,
            }
        )
        return {
            "status": status,
            "error_code": error_code,
            "records": records,
            "diagnostics": diagnostics,
            "message": parsed.get("message") or "",
        }
    except Exception as exc:
        _append_delivery_stage_log(
            stage_logs,
            service="baemin",
            stage="collector_exception",
            status="failed",
            started_at=time.monotonic(),
            error_code=f"PC_AGENT_COLLECTOR_{exc.__class__.__name__.upper()}",
            reason=str(exc)[:160],
        )
        return {
            "status": "failed",
            "error_code": f"PC_AGENT_COLLECTOR_{exc.__class__.__name__.upper()}",
            "records": {},
            "diagnostics": _delivery_browser_diagnostics(browser_auth, session_id, stage_logs=stage_logs),
            "message": str(exc)[:300],
        }
    finally:
        await _close_delivery_browser_work_session_async(
            browser_auth,
            reason="delivery_collect_complete_baemin",
        )


def _collect_baemin_from_browser_bridge_session(
    account: dict[str, Any],
    browser_auth: dict[str, str],
    backfill: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if str(browser_auth.get("browser_bridge_mode") or "") != "local_agent":
        return None
    if not str(browser_auth.get("browser_session_id") or "").strip():
        return None
    return _run_async(_collect_baemin_from_browser_bridge_session_async(account, browser_auth, backfill))


def _collect_delivery_from_browser_bridge_session(
    account: dict[str, Any],
    browser_auth: dict[str, str],
    date_from: str,
    date_to: str,
) -> dict[str, Any] | None:
    if str(browser_auth.get("browser_bridge_mode") or "") != "local_agent":
        return None
    if not str(browser_auth.get("browser_session_id") or "").strip():
        return None
    return _run_async(_collect_delivery_from_browser_bridge_session_async(account, browser_auth, date_from, date_to))


def _normalize_delivery_collection_result(service: str, result: dict[str, Any]) -> dict[str, Any]:
    if service == "ddangyo" and str(result.get("error_code") or "").upper() == "DDANGYO_NUMERIC_CAPTCHA_REQUIRED":
        diagnostics = result.get("diagnostics") if isinstance(result.get("diagnostics"), dict) else {}
        return {
            **result,
            "status": "portal_action_required",
            "error_code": "DDANGYO_NUMERIC_CAPTCHA_REQUIRED",
            "message": _delivery_challenge_message("ddangyo", _delivery_platform_label("ddangyo")),
            "diagnostics": diagnostics,
        }
    if _delivery_result_is_wrong_portal(service, result):
        label = _delivery_platform_label(service)
        diagnostics = result.get("diagnostics") if isinstance(result.get("diagnostics"), dict) else {}
        rejected_counts = {
            kind: len(result.get("records", {}).get(kind) or [])
            for kind in DELIVERY_RECORD_TYPES
        }
        diagnostics = {**diagnostics, "wrong_portal_rejected_counts": rejected_counts}
        return {
            **result,
            "status": "portal_action_required",
            "error_code": "PC_AGENT_WRONG_PORTAL_SESSION",
            "records": _delivery_empty_record_lists(),
            "message": (
                f"{label} 자동수집 세션이 다른 포털 화면에 연결됐습니다. "
                "플랫폼별 PC Agent 작업 세션을 다시 생성한 뒤 재수집해야 합니다."
            ),
            "diagnostics": diagnostics,
        }
    if _delivery_result_has_no_visible_source(result):
        label = _delivery_platform_label(service)
        diagnostics = result.get("diagnostics") if isinstance(result.get("diagnostics"), dict) else {}
        return {
            **result,
            "status": "portal_action_required",
            "error_code": "PORTAL_TABLE_NOT_FOUND",
            "message": (
                f"{label} 로그인은 확인됐지만 매출/정산/리뷰 표를 찾지 못했습니다. "
                "포털 메뉴 구조 또는 조회 조건 확인 후 PC Agent 세션에서 다시 수집해야 합니다."
            ),
            "diagnostics": diagnostics,
        }
    if service != "baemin" and str(result.get("error_code") or "") == "BAEMIN_SECURITY_BLOCKED":
        label = _delivery_platform_label(service)
        result = {**result}
        result["error_code"] = f"{service.upper()}_SECURITY_BLOCKED"
        result["message"] = f"{label} 포털이 서버 자동접속을 보안 정책으로 차단했습니다. PC 인증 세션 또는 정산 CSV 업로드가 필요합니다."
    filtered_records, rejected_counts = _delivery_filter_meaningful_records(result.get("records"))
    rejected_total = sum(rejected_counts.values())
    if rejected_total:
        diagnostics = result.get("diagnostics") if isinstance(result.get("diagnostics"), dict) else {}
        result = {**result, "records": filtered_records}
        result["diagnostics"] = {
            **diagnostics,
            "invalid_record_rejected_counts": rejected_counts,
        }
        if not any(filtered_records.values()):
            label = _delivery_platform_label(service)
            result["status"] = "portal_action_required"
            result["error_code"] = "PORTAL_EMPTY_RECORDS_REJECTED"
            result["message"] = (
                f"{label} 포털에서 금액·주문번호 없는 빈 데이터만 감지되어 저장을 차단했습니다. "
                "조회 기간, 포털 메뉴, 엑셀/CSV 원본을 확인한 뒤 다시 수집해야 합니다."
            )
    return result


def sync_delivery(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="자동 수집 실행 권한이 없습니다")
    _require_delivery_backfill_approval(payload)
    _settle_stale_delivery_collection_statuses()
    from app.services.bank_collection_lock import bank_lock_is_active, default_bank_lock_path
    bank_lock_path = os.getenv("YEOLJEONG_BANK_AUTO_COLLECT_LOCK_PATH", default_bank_lock_path())
    if bank_lock_is_active(bank_lock_path):
        return {
            "queued": False,
            "status": "deferred",
            "error_code": "DELIVERY_DEFERRED_DUE_TO_BANK_LOCK",
            "summary": [],
            "totals": _delivery_empty_counts(),
            "diagnostics": {"delivery_deferred_due_to_bank_lock": "1"},
            "message": "은행 전용 PC Agent 수집 중이어서 배달 브라우저 수집을 보류했습니다.",
        }
    lock_fd = _try_acquire_delivery_sync_lock()
    if lock_fd is None:
        return _delivery_sync_busy_result(payload, user)
    try:
        return _sync_delivery_unlocked(payload, user)
    finally:
        _release_delivery_sync_lock(lock_fd)


def _sync_delivery_unlocked(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    from app.services.yeoljeong_delivery_collectors import collect_account

    requested_services = _delivery_requested_services(payload)
    date_from, date_to = _delivery_sync_window(payload)
    requested_account_id = str(payload.get("account_id") or payload.get("server_account_id") or "").strip()
    queued_run_ids = payload.get("queued_run_ids") if isinstance(payload.get("queued_run_ids"), dict) else {}
    sync_job_id = str(payload.get("sync_job_id") or "").strip()

    all_accounts = _read("platform_accounts")
    accounts_changed = _migrate_platform_account_secrets(all_accounts)
    accounts_changed = bool(_hydrate_delivery_account_passwords_from_agent_vault(all_accounts)) or accounts_changed
    if accounts_changed:
        _write("platform_accounts", all_accounts)
    def _delivery_account_score(row: dict[str, Any], service: str) -> tuple[int, int, int, int, int, str]:
        mode = str(row.get("collection_mode") or row.get("collectionMode") or "").strip()
        upload_mode = mode in DELIVERY_UPLOAD_COLLECTION_MODES
        has_password = _has_secret_value(row, "password")
        has_any_secret = _has_account_secret(row)
        is_canonical_account = str(row.get("id") or "") == f"acct-{service}"
        is_canonical_upload = str(row.get("id") or "") == f"acct-{service}" and upload_mode
        return (
            1 if has_password and not upload_mode else 0,
            1 if has_any_secret and not upload_mode else 0,
            1 if not upload_mode else 0,
            1 if is_canonical_account else 0,
            0 if is_canonical_upload else 1,
            str(row.get("updated_at") or row.get("created_at") or ""),
        )

    scopes = _delivery_sync_scopes(payload, requested_services, all_accounts)
    synced_at = _now()
    summary = []
    ledger_names = {kind: f"delivery_{kind}" for kind in DELIVERY_RECORD_TYPES}
    ledgers = {name: _read(name) for name in ledger_names.values()}
    statuses = _read("delivery_collection_status")
    full_baemin_backfill = _delivery_full_backfill_requested(payload) and requested_services == ["baemin"]
    selected_backfill_statuses: dict[tuple[str, str], dict[str, Any]] = {}
    if full_baemin_backfill:
        effective_job_id = sync_job_id or f"delivery-backfill-{uuid4().hex[:12]}"
        if not sync_job_id:
            sync_job_id = effective_job_id
        _delivery_ensure_baemin_backfill_queue(statuses, payload, scopes, date_from, date_to, effective_job_id)
        queued_statuses = _delivery_select_baemin_backfill_statuses(statuses, payload, scopes)
        selected_backfill_statuses = {
            (str(row.get("business_id") or ""), str(row.get("branch") or "")): row
            for row in queued_statuses
        }
        if selected_backfill_statuses:
            scopes = list(selected_backfill_statuses)
    response_ledgers = _delivery_empty_record_lists()
    response_records: list[dict[str, Any]] = []
    baemin_security_blocked = False

    for business_id, branch in scopes:
        candidates = [
            row
            for row in all_accounts
            if (not requested_services or row.get("service") in requested_services)
            and (not requested_account_id or str(row.get("id") or "") == requested_account_id)
            and str(row.get("business_id") or BUSINESS_BY_BRANCH.get(str(row.get("branch") or "")) or "") == business_id
            and BRANCH_ALIASES.get(str(row.get("branch") or ""), str(row.get("branch") or "")) == branch
        ]
        candidates.sort(key=lambda row: str(row.get("updated_at") or row.get("created_at") or ""), reverse=True)
        accounts_by_service: dict[str, dict[str, Any]] = {}
        for requested_service in requested_services:
            service_rows = [row for row in candidates if str(row.get("service") or "") == requested_service]
            if requested_account_id and service_rows:
                accounts_by_service[requested_service] = service_rows[0]
            elif service_rows:
                accounts_by_service[requested_service] = max(
                    service_rows,
                    key=lambda row: _delivery_account_score(row, requested_service),
                )

        for service in requested_services:
            if service == "baemin" and baemin_security_blocked:
                continue
            account = accounts_by_service.get(service)
            selected_backfill_status = selected_backfill_statuses.get((business_id, branch))
            run_date_from, run_date_to = date_from, date_to
            if selected_backfill_status:
                run_date_from, run_date_to = _delivery_backfill_window_from_status(
                    selected_backfill_status,
                    date_from,
                    date_to,
                )
            run_id = str(
                queued_run_ids.get(_delivery_run_key(service, business_id, branch))
                or (queued_run_ids.get(service) if len(scopes) == 1 else "")
                or (selected_backfill_status.get("id") if selected_backfill_status else "")
                or uuid4()
            )
            queued_status = next((row for row in statuses if str(row.get("id") or "") == run_id), None)
            status_record = {
                "id": run_id,
                "job_id": sync_job_id,
                "service": service,
                "business_id": business_id,
                "branch": branch,
                "date_from": run_date_from.isoformat(),
                "date_to": run_date_to.isoformat(),
                "status": "running",
                "counts": _delivery_empty_counts(),
                "payload": _delivery_backfill_row_payload(
                    payload,
                    date_from=run_date_from,
                    date_to=run_date_to,
                    checkpoint=(
                        (selected_backfill_status.get("payload") or {}).get("checkpoint")
                        if selected_backfill_status and isinstance(selected_backfill_status.get("payload"), dict)
                        else None
                    ),
                    attempt_count=int((selected_backfill_status or {}).get("attempt_count") or 0),
                )
                if full_baemin_backfill
                else _delivery_backfill_status_payload(payload),
                "error_code": "",
                "started_at": synced_at,
                "created_at": synced_at,
                "updated_at": synced_at,
            }
            if queued_status:
                queued_status.update(status_record)
                status_record = queued_status
            else:
                statuses.insert(0, status_record)
            _write_delivery_collection_statuses(statuses, status_record)
            if not account:
                result = {"status": "credential_required", "error_code": "ACCOUNT_NOT_REGISTERED", "records": {}}
            else:
                collection_mode = str(account.get("collection_mode") or account.get("collectionMode") or "").strip()
                collection_account = dict(account)
                collection_account["_date_from"] = run_date_from.isoformat()
                collection_account["_date_to"] = run_date_to.isoformat()
                collection_account["_max_orders"] = _delivery_backfill_max_orders(payload)
                collection_account["_max_reviews"] = _delivery_backfill_max_reviews(payload)
                collection_account["_mode"] = str(payload.get("mode") or "")
                collection_account["_run_id"] = run_id
                captcha_value = _delivery_captcha_value_for_account(payload, collection_account, service, business_id, branch)
                if captcha_value:
                    collection_account["captcha_value"] = captcha_value
                captcha_approval = _delivery_captcha_automation_approval(payload, user, service, business_id, branch)
                if captcha_approval:
                    collection_account["_captcha_approval"] = captcha_approval
                browser_auth = _delivery_browser_auth_for_account(payload, collection_account, service, business_id, branch)
                if browser_auth["storage_state_path"]:
                    collection_account["storage_state_path"] = browser_auth["storage_state_path"]
                can_use_browser_auth = bool(browser_auth["storage_state_path"] or browser_auth["browser_session_id"])
                bridge_result = None
                if can_use_browser_auth:
                    backfill_context = (
                        {
                            "mode": "full_backfill",
                            "date_from": run_date_from.isoformat(),
                            "date_to": run_date_to.isoformat(),
                            "max_orders": _delivery_backfill_max_orders(payload),
                            "max_reviews": _delivery_backfill_max_reviews(payload),
                            "checkpoint": (
                                (selected_backfill_status.get("payload") or {}).get("checkpoint")
                                if selected_backfill_status and isinstance(selected_backfill_status.get("payload"), dict)
                                else (payload.get("checkpoint") if isinstance(payload.get("checkpoint"), dict) else {})
                            ),
                        }
                        if service == "baemin" and _delivery_full_backfill_requested(payload)
                        else None
                    )
                    bridge_result = (
                        (
                            _collect_baemin_from_browser_bridge_session(collection_account, browser_auth, backfill_context)
                            if backfill_context
                            else _collect_baemin_from_browser_bridge_session(collection_account, browser_auth)
                        )
                        if service == "baemin"
                        else _collect_delivery_from_browser_bridge_session(
                            collection_account,
                            browser_auth,
                            date_from.isoformat(),
                            date_to.isoformat(),
                        )
                    )
                if bridge_result is not None:
                    result = bridge_result
                elif collection_mode in DELIVERY_UPLOAD_COLLECTION_MODES and not can_use_browser_auth:
                    label = _delivery_platform_label(service)
                    result = {
                        "status": "upload_required",
                        "error_code": "CSV_UPLOAD_REQUIRED",
                        "records": {},
                        "diagnostics": {"collection_mode": collection_mode},
                        "message": f"{label} 포털 CSV/엑셀 정산서 업로드가 필요한 계정입니다.",
                    }
                elif (
                    collection_mode == "browser-automation"
                    and not can_use_browser_auth
                    and not _has_secret_value(account, "password")
                    and payload.get("require_pc_agent")
                ):
                    label = _delivery_platform_label(service)
                    result = {
                        "status": "credential_required",
                        "error_code": "PC_AGENT_SESSION_REQUIRED",
                        "records": {},
                        "diagnostics": {
                            "collection_mode": collection_mode,
                            "browser_bridge_error": browser_auth.get("browser_bridge_error") or "",
                            "ambient_browser_session_id": browser_auth.get("ambient_browser_session_id") or "",
                            "ambient_browser_bridge_mode": browser_auth.get("ambient_browser_bridge_mode") or "",
                        },
                        "message": f"{label} 자동수집은 저장된 비밀번호 또는 PC Agent 전용 세션이 필요합니다.",
                    }
                elif (
                    collection_mode == "browser-automation"
                    and not can_use_browser_auth
                    and _has_secret_value(account, "password")
                    and not payload.get("allow_server_headless_fallback")
                    and not payload.get("allowServerHeadlessFallback")
                ):
                    label = _delivery_platform_label(service)
                    if service == "ddangyo":
                        message = "땡겨요는 숫자 캡챠 입력이 필요하므로 PC Agent 브라우저 세션이 연결되어야 자동로그인과 수집을 계속할 수 있습니다."
                    else:
                        message = f"{label} 자동수집은 PC Agent 전용 브라우저 세션 생성 후 실행해야 합니다."
                    result = {
                        "status": "credential_required",
                        "error_code": "PC_AGENT_SESSION_REQUIRED",
                        "records": {},
                        "diagnostics": {
                            "collection_mode": collection_mode,
                            "browser_bridge_error": browser_auth.get("browser_bridge_error") or "",
                            "browser_auth_strategy": browser_auth.get("browser_auth_strategy") or "",
                        },
                        "message": message,
                    }
                elif not _has_secret_value(account, "password") and not can_use_browser_auth:
                    label = _delivery_platform_label(service)
                    result = {
                        "status": "credential_required",
                        "error_code": "CREDENTIAL_REQUIRED",
                        "records": {},
                        "message": f"{label} 계정 비밀번호가 등록되지 않았습니다.",
                    }
                elif service == "ddangyo" and not can_use_browser_auth:
                    result = {
                        "status": "portal_action_required",
                        "error_code": "PC_AGENT_SESSION_REQUIRED",
                        "records": {},
                        "diagnostics": {
                            "collection_mode": collection_mode,
                            "browser_bridge_error": browser_auth.get("browser_bridge_error") or "",
                            "browser_auth_strategy": browser_auth.get("browser_auth_strategy") or "",
                        },
                        "message": "땡겨요는 숫자 캡챠 입력이 필요하므로 PC Agent 브라우저 세션이 연결되어야 자동로그인과 수집을 계속할 수 있습니다.",
                    }
                else:
                    secret = _decrypt_secret(str(account.get("password_enc") or "")) if _has_secret_value(account, "password") else ""
                    result = collect_account(collection_account, secret, date_from.isoformat(), date_to.isoformat())
                    if browser_auth["browser_session_id"]:
                        result.setdefault("diagnostics", {})["browser_session_id"] = browser_auth["browser_session_id"]
                    if browser_auth.get("browser_work_key"):
                        result.setdefault("diagnostics", {})["browser_work_key"] = browser_auth["browser_work_key"]
                    if browser_auth["browser_bridge_mode"]:
                        result.setdefault("diagnostics", {})["browser_bridge_mode"] = browser_auth["browser_bridge_mode"]
                    if browser_auth.get("browser_bridge_error"):
                        result.setdefault("diagnostics", {})["browser_bridge_error"] = browser_auth["browser_bridge_error"]
                result = _normalize_delivery_collection_result(service, result)
                if (
                    browser_auth.get("browser_session_id")
                    and str(browser_auth.get("browser_close_on_complete") or "") == "1"
                ):
                    _run_delivery_browser_async(
                        _close_delivery_browser_work_session_async(
                            browser_auth,
                            reason=f"delivery_sync_result_{service}",
                        )
                    )

            counts = _delivery_empty_counts()
            for kind, ledger_name in ledger_names.items():
                incoming = result.get("records", {}).get(kind) or []
                by_id = {str(row.get("id") or ""): row for row in ledgers[ledger_name] if row.get("id")}
                for record in incoming:
                    by_id[str(record["id"])] = record
                ledgers[ledger_name] = list(by_id.values())
                counts[kind] = len(incoming)
                response_ledgers[kind].extend(incoming)
                if kind in {"sales", "settlements"}:
                    response_records.extend(_delivery_entry_record(record) for record in incoming)
            finished_at = _now()
            public_status = _delivery_public_collection_status(result.get("status"))
            public_error_code = _delivery_public_error_code(public_status, result.get("error_code"))
            baemin_security_blocked_result = (
                service == "baemin"
                and str(result.get("error_code") or "").strip().upper()
                in BAEMIN_SECURITY_BLOCK_CODES
            )
            result_diagnostics = dict(result.get("diagnostics") or {})
            if baemin_security_blocked_result:
                result_diagnostics["hard_stop_remaining_baemin_scopes"] = True
                result_diagnostics["cooldown_minutes"] = BAEMIN_SECURITY_BLOCK_COOLDOWN_MINUTES
                result_diagnostics["cooldown_until"] = _delivery_baemin_security_cooldown_until(finished_at and datetime.fromisoformat(finished_at))
            elif _delivery_result_requires_operator_cooldown(public_status, public_error_code):
                result_diagnostics["cooldown_minutes"] = DELIVERY_OPERATOR_ACTION_COOLDOWN_MINUTES
                result_diagnostics["cooldown_until"] = _delivery_operator_action_cooldown_until(
                    finished_at and datetime.fromisoformat(finished_at)
                )
            browser_session_id = str(browser_auth.get("browser_session_id") or "").strip()
            browser_work_key = str(browser_auth.get("browser_work_key") or "").strip()
            if browser_session_id:
                result_diagnostics["browser_session_id"] = browser_session_id
            if browser_work_key:
                result_diagnostics["browser_work_key"] = browser_work_key
            if browser_session_id or browser_work_key:
                result_diagnostics["resume_token"] = make_resume_token(browser_work_key, browser_session_id, run_id)
                _append_delivery_browser_session_event(
                    "collection_result",
                    {
                        "service": service,
                        "business_id": business_id,
                        "branch": branch,
                        "run_id": run_id,
                        "session_id": browser_session_id,
                        "work_key": browser_work_key,
                        "status": public_status,
                        "raw_status": result.get("status") or "",
                        "error_code": public_error_code,
                        "message": result.get("message") or "",
                        "counts": counts,
                        "hard_stop_remaining_baemin_scopes": result_diagnostics.get("hard_stop_remaining_baemin_scopes") or False,
                        "cooldown_until": result_diagnostics.get("cooldown_until") or "",
                    },
                )
            previous_attempts = int(status_record.get("attempt_count") or 0)
            attempt_count = previous_attempts + 1
            if public_status == "action_required" and attempt_count >= DELIVERY_CHALLENGE_MAX_ATTEMPTS:
                public_status = "failed"
                public_error_code = "CHALLENGE_MAX_ATTEMPTS_EXCEEDED"
                result_diagnostics["challenge_terminal"] = "max_attempts"
            continuation = _delivery_enqueue_baemin_backfill_continuation(
                statuses,
                {
                    **payload,
                    "date_from": date_from.isoformat(),
                    "date_to": date_to.isoformat(),
                },
                current={
                    **status_record,
                    "date_from": run_date_from.isoformat(),
                    "date_to": run_date_to.isoformat(),
                },
                result={**result, "diagnostics": result_diagnostics},
                public_status=public_status,
                public_error_code=public_error_code,
                attempt_count=attempt_count,
            )
            status_record.update(
                {
                    "status": public_status,
                    "raw_status": result.get("status") or "",
                    "counts": counts,
                    "payload": (
                        {
                            **_delivery_backfill_status_payload(
                                {
                                    **payload,
                                    "date_from": run_date_from.isoformat(),
                                    "date_to": run_date_to.isoformat(),
                                },
                                result,
                            ),
                            "continuation_run_id": continuation.get("id") if continuation else "",
                        }
                        if full_baemin_backfill
                        else _delivery_backfill_status_payload(payload, result)
                    ),
                    "error_code": public_error_code,
                    "diagnostics": result_diagnostics,
                    "cooldown_until": result_diagnostics.get("cooldown_until") or "",
                    "attempt_count": attempt_count,
                    "max_attempts": DELIVERY_CHALLENGE_MAX_ATTEMPTS,
                    "challenge_timeout_seconds": int(DELIVERY_CHALLENGE_TIMEOUT.total_seconds()),
                    "resume_token": result_diagnostics.get("resume_token") or status_record.get("resume_token") or "",
                    "message": result.get("message") or "",
                    "finished_at": finished_at,
                    "updated_at": finished_at,
                }
            )
            _write_delivery_collection_statuses(statuses, status_record)
            if account:
                account["last_sync_status"] = status_record["status"]
                account["portal_status"] = status_record["status"]
                account["portal_message"] = status_record["message"] or status_record["error_code"]
                account["last_sync_at"] = finished_at
                account["updated_at"] = finished_at
            summary.append(
                {
                    "service": service,
                    "status": status_record["status"],
                    "portal_status": status_record["status"],
                    "error_code": status_record["error_code"],
                    "counts": counts,
                    "run_id": run_id,
                    "account_id": account.get("id") if account else "",
                    "collection_mode": str(account.get("collection_mode") or account.get("collectionMode") or "") if account else "",
                    "business_id": business_id,
                    "branch": branch,
                    "message": status_record["message"],
                    "portal_message": status_record["message"],
                    "cooldown_until": status_record.get("cooldown_until") or "",
                }
            )
            if baemin_security_blocked_result:
                baemin_security_blocked = True

    for kind, ledger_name in ledger_names.items():
        _write_file_rows(ledger_name, ledgers[ledger_name])
        if ledger_name in DB_LEDGER_TABLE_BY_NAME:
            for record in response_ledgers[kind]:
                _run_db(_db_upsert_ledger(ledger_name, record))
    _write("platform_accounts", all_accounts)
    _write_delivery_collection_statuses(statuses)
    return {
        "synced_at": synced_at,
        "business_id": scopes[0][0] if len(scopes) == 1 else "all",
        "branch": scopes[0][1] if len(scopes) == 1 else "전체",
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "summary": summary,
        "records": response_records,
        "sales": response_ledgers["sales"],
        "settlements": response_ledgers["settlements"],
        "reviews": response_ledgers["reviews"],
        "ads": response_ledgers["ads"],
        "totals": {kind: sum(item["counts"].get(kind, 0) for item in summary) for kind in DELIVERY_RECORD_TYPES},
    }


def import_delivery_portal_text(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="배달 포털 파싱 반영 권한이 없습니다")
    from app.services.yeoljeong_delivery_collectors import PORTAL_CONFIG, parse_portal_export

    service = str(payload.get("service") or "").strip()
    record_type = str(payload.get("record_type") or payload.get("recordType") or "").strip()
    if service not in PORTAL_CONFIG:
        raise HTTPException(status_code=400, detail="지원하지 않는 배달 플랫폼입니다")
    if record_type not in DELIVERY_RECORD_TYPES:
        raise HTTPException(status_code=400, detail="반영 구분은 sales, settlements, reviews, ads 중 하나여야 합니다")

    business_id, branch = _normalize_delivery_scope(payload.get("business_id"), payload.get("branch"))
    source_text = str(payload.get("source_text") or payload.get("sourceText") or "")
    parsed = parse_portal_export(service, record_type, source_text, business_id, branch)
    parsed_records, rejected_counts = _delivery_filter_meaningful_records(parsed.get("records"))
    ledger_names = {kind: f"delivery_{kind}" for kind in DELIVERY_RECORD_TYPES}
    ledger_name = ledger_names[record_type]
    existing_rows = _read(ledger_name)
    by_id = {str(row.get("id") or ""): row for row in existing_rows if row.get("id")}
    imported: list[dict[str, Any]] = []
    duplicate_rows = 0
    now = _now()
    for record in parsed_records.get(record_type) or []:
        record["source_file"] = Path(str(payload.get("filename") or "pc-browser-copy.html")).name
        record["collection_mode"] = "pc-browser-parse"
        record["created_at"] = record.get("created_at") or now
        record["updated_at"] = now
        record_id = str(record.get("id") or "")
        if record_id in by_id:
            duplicate_rows += 1
        by_id[record_id] = record
        imported.append(record)
    if imported or parsed.get("status") != "succeeded":
        _write(ledger_name, list(by_id.values()))

    statuses = _read("delivery_collection_status")
    counts = _delivery_empty_counts()
    counts[record_type] = len(imported)
    run_id = str(uuid4())
    status = parsed.get("status") or "failed"
    error_code = parsed.get("error_code") or ""
    message = parsed.get("message") or "PC에서 로그인 후 복사/저장한 배민 화면 데이터를 파싱해 반영했습니다."
    rejected_total = sum(rejected_counts.values())
    if rejected_total and not imported:
        status = "portal_action_required"
        error_code = "PORTAL_EMPTY_RECORDS_REJECTED"
        message = (
            f"{_delivery_platform_label(service)} 포털에서 금액·식별자 없는 빈 데이터만 감지되어 저장을 차단했습니다. "
            "원본 파일 또는 복사 화면을 확인한 뒤 다시 반영해야 합니다."
        )
    statuses.insert(
        0,
        {
            "id": run_id,
            "service": service,
            "business_id": business_id,
            "branch": branch,
            "date_from": str(payload.get("date_from") or ""),
            "date_to": str(payload.get("date_to") or ""),
            "status": status,
            "counts": counts,
            "error_code": error_code,
            "diagnostics": {
                **(parsed.get("diagnostics") or {}),
                "collection_mode": "pc-browser-parse",
                "record_type": record_type,
                "duplicate_rows": duplicate_rows,
                "invalid_record_rejected_counts": rejected_counts,
            },
            "message": message,
            "started_at": now,
            "finished_at": now,
            "created_at": now,
            "updated_at": now,
        },
    )
    _write_delivery_collection_statuses(statuses, statuses[0] if statuses else None)

    response_ledgers = _delivery_empty_record_lists()
    response_ledgers[record_type] = imported
    records = [_delivery_entry_record(record) for record in imported if record_type in {"sales", "settlements"}]
    return {
        "synced_at": now,
        "business_id": business_id,
        "branch": branch,
        "summary": [
            {
                "service": service,
                "status": status,
                "portal_status": status,
                "error_code": error_code,
                "counts": counts,
                "run_id": run_id,
                "collection_mode": "pc-browser-parse",
                "message": message,
                "portal_message": message,
            }
        ],
        "records": records,
        "sales": response_ledgers["sales"],
        "settlements": response_ledgers["settlements"],
        "reviews": response_ledgers["reviews"],
        "ads": response_ledgers["ads"],
        "totals": counts,
        "import": {"imported": len(imported), "duplicate_rows": duplicate_rows},
    }


def import_settlement_csv(
    text: str,
    user: dict[str, Any],
    *,
    service: str,
    business_id: str,
    branch: str,
    filename: str = "settlement.csv",
) -> dict[str, Any]:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="정산서 가져오기 권한이 없습니다")
    from app.services.yeoljeong_delivery_collectors import PORTAL_CONFIG, normalize_record

    normalized_service = str(service or "").strip()
    if normalized_service not in PORTAL_CONFIG:
        raise HTTPException(status_code=400, detail="지원하지 않는 배달 플랫폼입니다")
    normalized_business, normalized_branch = _normalize_delivery_scope(business_id, branch)
    rows = _read("delivery_settlements")
    reader = csv.DictReader(text.splitlines())
    by_id = {str(row.get("id") or ""): row for row in rows if row.get("id")}
    imported: list[dict[str, Any]] = []
    duplicate_rows = 0
    now = _now()
    for raw in reader:
        source_row = {str(key or "").strip(): value for key, value in raw.items()}
        if not any(str(value or "").strip() for value in source_row.values()):
            continue
        record = normalize_record(
            normalized_service,
            "settlements",
            source_row,
            normalized_business,
            normalized_branch,
        )
        record["source_file"] = Path(filename or "settlement.csv").name
        record["created_at"] = now
        record["updated_at"] = now
        if str(record["id"]) in by_id:
            duplicate_rows += 1
            continue
        by_id[str(record["id"])] = record
        imported.append(record)
    if imported:
        _write("delivery_settlements", list(by_id.values()))
    return {
        "imported": len(imported),
        "duplicate_rows": duplicate_rows,
        "business_id": normalized_business,
        "branch": normalized_branch,
        "service": normalized_service,
        "records": imported,
        "settlements": imported,
    }


def reset_data_for_tests() -> None:
    if DATA_DIR.exists():
        shutil.rmtree(DATA_DIR)
