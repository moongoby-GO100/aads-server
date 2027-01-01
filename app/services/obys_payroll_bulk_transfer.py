"""Tenant-scoped payroll previews and bank upload workbooks."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from io import BytesIO
from uuid import UUID

from fastapi import HTTPException
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

from app.services import yeoljeong_finance_service as finance

BUSINESS_FORMATS = {
    "biz-mia": ("미아", "shinhan"),
    "biz-junghwa": ("중화", "ibk"),
    "biz-sungshin": ("성신", "ibk"),
}

BANK_CODES = {
    "신한": "088", "기업": "003", "ibk": "003", "ibk기업": "003",
    "국민": "004", "kb": "004", "kb국민": "004",
    "우리": "020", "하나": "081", "keb하나": "081",
    "농협": "011", "nh농협": "011", "농협중앙회": "011",
    "지역농축협": "012", "농축협": "012", "지역농협": "012",
    "카카오뱅크": "090", "토스뱅크": "092", "케이뱅크": "089",
    "새마을금고": "045", "우체국": "071", "수협": "007", "sh수협": "007",
    "sc제일": "023", "sc": "023", "제일": "023", "씨티": "027", "한국씨티": "027",
    "대구": "031", "im뱅크": "031", "아이엠뱅크": "031", "부산": "032",
    "광주": "034", "제주": "035", "전북": "037", "경남": "039",
    "신협": "048", "산업": "002", "kdb산업": "002",
}

SAMPLE_WARNING = "은행 샘플 양식과 열 순서 대조 전입니다. 업로드 전 미리보기에서 금액·예금주를 확인하세요"

# 2027-01-01 KST 조회한 구버전 공개 안내 기준. 최신 샘플 및 실제 수용 여부는 미검증.
TEMPLATES = {
    "ibk": {
        # https://kiup.ibk.co.kr/IBK/uib/ecb/html/common/fileopen_gide.html
        # PC파일열기 1~2단계 엑셀 예시 대체텍스트는 A~D만 안내한다. E~G는 기존 선택열이다.
        "bank_name": "기업은행",
        "filename_bank": "기업",
        "verified": False,
        "instructions": "IBK PC파일열기 마법사에서 열을 확인하세요. E~G 선택열은 미확인입니다.",
        "columns": (
            ("입금은행", "bank_code", "@"),
            ("입금계좌번호", "account_digits", "@"),
            ("이체금액", "amount", "0"),
            ("받는사람", "account_holder", "@"),
            ("받는분통장표시", "recipient_memo", "@"),
            ("내통장표시", "sender_memo", "@"),
            ("CMS코드", "blank", "@"),
        ),
    },
    "shinhan": {
        # https://img.shinhan.com/cib/ko/data/biz_idx_061013.pdf 3쪽 ①~③, 4쪽
        # https://img.shinhan.com/cib/ko/data/bizbank_total.pdf 자금이체 파일변환 '지정된 필드 순' 및 표
        # 임의 필드지정 예시와 구분해 기본 순서를 적용한다. 고객관리성명은 계약 예금주다.
        "bank_name": "신한은행",
        "filename_bank": "신한",
        "verified": False,
        "instructions": "신한 필드지정 후 계좌확인을 하세요. 고객관리성명은 계약 예금주이며 G열은 빈칸입니다.",
        "columns": (
            ("입금은행", "bank_code", "@"),
            ("입금계좌", "account_number", "@"),
            ("고객관리성명", "account_holder", "@"),
            ("입금액", "amount", "0"),
            ("출금통장표시", "sender_memo", "@"),
            ("입금통장표시", "recipient_memo", "@"),
            ("입금인코드", "blank", "@"),
        ),
    },
}


def bank_code(bank_name: str) -> str | None:
    return BANK_CODES.get(re.sub(r"\s+", "", bank_name).casefold().removesuffix("은행"))


def _account_number(value: str | None) -> str:
    # 계약의 전체 계좌 필드와 같은 문자 집합을 허용한다. 마스킹 문자는 제거해서 복원하지 않는다.
    raw = value or ""
    if not re.fullmatch(r"[0-9\s-]+", raw):
        return ""
    number = re.sub(r"\s+", "", raw)
    return number if 10 <= len(number.replace("-", "")) <= 16 else ""


@dataclass(frozen=True)
class TransferRow:
    employee_name: str
    bank_name: str
    bank_code: str
    account_holder: str
    account_number: str = field(repr=False)
    amount: int


@dataclass
class BulkTransfer:
    tenant_id: str
    business_id: str
    business_name: str
    month: str
    include_draft: bool
    template: str
    included: list[TransferRow]
    excluded: list[dict[str, str]]

    @property
    def total_amount(self) -> int:
        return sum(row.amount for row in self.included)

    def _guidance(self) -> list[tuple[str, str]]:
        template = TEMPLATES[self.template]
        columns = " · ".join(
            f"{letter} {header}"
            for letter, (header, _, _) in zip("ABCDEFG", template["columns"], strict=True)
        )
        data_range = (
            f"헤더 제외 2행~마지막 데이터 행({len(self.included) + 1}행)"
            if self.included else "대상 없음"
        )
        guidance = [
            ("열 순서", columns),
            ("가져올 범위", f"대량이체 시트 {data_range}"),
            ("은행 안내", template["instructions"]),
            ("업로드 전 확인", "최신 양식 미검증. 예금주·금액·건수·합계를 대조하고 다르면 중단하세요."),
        ]
        if self.include_draft:
            guidance.append(("초안 경고", "초안 포함 파일은 검토용입니다. 이체에 사용하지 마세요."))
        return guidance

    def preview(self) -> dict:
        template = TEMPLATES[self.template]
        warning = ""
        if not template["verified"]:
            warning = " ".join([SAMPLE_WARNING, *(message for _, message in self._guidance())])
        return {
            "business_id": self.business_id,
            "month": self.month,
            "include_draft": self.include_draft,
            "template": self.template,
            "template_bank": template["bank_name"],
            "verified": template["verified"],
            "warning": warning,
            "count": len(self.included),
            "total_amount": self.total_amount,
            "included": [
                {
                    "employee_name": row.employee_name,
                    "bank_name": row.bank_name,
                    "account_last4": row.account_number.replace("-", "")[-4:],
                    "amount": row.amount,
                }
                for row in self.included
            ],
            "excluded": self.excluded,
        }


async def _fetch_rows(tenant_id: str, business_id: str, month: str, include_draft: bool) -> list[dict]:
    import asyncpg

    conn = await asyncpg.connect(finance._db_url(), timeout=5)
    try:
        rows = await conn.fetch(
            """
            SELECT p.employee_name, p.status, p.net_pay,
                   account.bank_name, account.account_holder, account.account_number
              FROM yeoljeong_payroll_statements p
              LEFT JOIN LATERAL (
                  SELECT c.contract_payload->>'bank_name' AS bank_name,
                         c.contract_payload->>'bank_account_holder' AS account_holder,
                         c.contract_payload->>'bank_account_number' AS account_number
                    FROM yeoljeong_contracts c
                   WHERE c.tenant_id = p.tenant_id AND c.business_id = p.business_id
                     AND lower(c.employee_email) = lower(p.employee_email)
                     AND lower(p.employee_email) <> ''
                     AND c.deleted_at IS NULL
                     AND (p.status = 'confirmed' OR ($4::boolean AND p.status = 'draft'))
                   ORDER BY c.updated_at DESC, c.id DESC
                   LIMIT 1
              ) account ON true
             WHERE p.tenant_id = $1 AND p.business_id = $2 AND p.payroll_month = $3
               AND p.deleted_at IS NULL
               AND NULLIF(p.statement_payload->>'superseded_by', '') IS NULL
               AND p.status IN ('confirmed', 'draft', 'paid')
               AND p.net_pay > 0
             ORDER BY p.employee_name, p.id
            """,
            UUID(tenant_id), business_id, month, include_draft,
        )
        return [dict(row) for row in rows]
    finally:
        await conn.close()


def load(user: dict, business_id: str, month: str, include_draft: bool = False) -> BulkTransfer:
    tenant_id = finance._tenant_id(user)
    if not finance._is_admin(user):
        raise HTTPException(403, "급여 대량이체 파일은 관리자만 조회할 수 있습니다")
    business_id = business_id.strip()
    if business_id not in BUSINESS_FORMATS:
        raise HTTPException(422, "이 사업장의 대량이체 양식이 설정되지 않았습니다")
    if not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", month) or month.startswith("0000-"):
        raise HTTPException(422, "급여월은 YYYY-MM 형식이어야 합니다")
    allowed = finance._admin_business_ids(user)
    if allowed is not None and business_id not in allowed:
        raise HTTPException(403, "해당 사업장의 급여에 접근할 수 없습니다")
    matched = finance._run_db(finance._db_business_tenant_matches(business_id, tenant_id))
    if matched is None:
        raise HTTPException(503, "사업장 소속을 확인할 수 없습니다")
    if not matched:
        raise HTTPException(403, "테넌트에 귀속되지 않은 사업자입니다")

    rows = finance._run_db(_fetch_rows(tenant_id, business_id, month, include_draft))
    if rows is None:
        raise HTTPException(503, "급여 대량이체 자료를 조회할 수 없습니다")

    business_name, template = BUSINESS_FORMATS[business_id]
    result = BulkTransfer(tenant_id, business_id, business_name, month, include_draft, template, [], [])
    for row in rows:
        name = row["employee_name"]
        bank_name = (row["bank_name"] or "").strip()
        if row["status"] == "paid":
            reason = "지급완료"
        elif row["status"] == "draft" and not include_draft:
            reason = "초안 제외"
        elif not (number := _account_number(row["account_number"])):
            reason = "계좌 미등록"
        elif not (code := bank_code(bank_name)):
            reason = "은행코드 미확인"
        else:
            result.included.append(TransferRow(
                name, bank_name, code, row["account_holder"] or "", number, row["net_pay"],
            ))
            continue
        result.excluded.append({"employee_name": name, "reason": reason})
    return result


def _append_cells(sheet, values, formats) -> None:
    sheet.append([
        ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else value
        for value in values
    ])
    row_number = sheet.max_row
    for column, (value, cell_format) in enumerate(zip(values, formats, strict=True), 1):
        cell = sheet.cell(row_number, column)
        cell.number_format = cell_format
        if isinstance(value, str):
            cell.data_type = "s"


def workbook(
    result: BulkTransfer,
    actor: str,
    recipient_memo: str | None = None,
    sender_memo: str | None = None,
) -> tuple[bytes, str]:
    template = TEMPLATES[result.template]
    month_suffix = f"{int(result.month[-2:])}월급여"
    book = Workbook()
    sheet = book.active
    sheet.title = "대량이체"
    sheet.append([header for header, _, _ in template["columns"]])
    for row in result.included:
        values = {
            "bank_code": row.bank_code,
            "account_digits": row.account_number.replace("-", ""),
            "account_number": row.account_number,
            "amount": row.amount,
            "account_holder": row.account_holder,
            "recipient_memo": (recipient_memo if recipient_memo is not None
                               else result.business_name + month_suffix)[:7],
            "sender_memo": (sender_memo if sender_memo is not None
                            else row.employee_name + month_suffix)[:10],
            "blank": None,
        }
        _append_cells(
            sheet,
            [values[key] for _, key, _ in template["columns"]],
            [cell_format for _, _, cell_format in template["columns"]],
        )
    notes = book.create_sheet("확인사항")
    note_rows = [
        ("대상 월", result.month),
        ("사업장", result.business_name),
        ("포함 건수", len(result.included)),
        ("합계 금액", result.total_amount),
        ("초안 포함", "예 (검토용)" if result.include_draft else "아니오"),
        ("생성 시각(KST)", finance._now_dt().isoformat(timespec="seconds")),
        ("생성자", actor),
        ("제외 직원명", "사유"),
        *((item["employee_name"], item["reason"]) for item in result.excluded),
    ]
    if not template["verified"]:
        note_rows[:0] = [(SAMPLE_WARNING,), *result._guidance()]
    for values in note_rows:
        _append_cells(notes, values, ["General"] * len(values))
    data = BytesIO()
    book.save(data)
    filename = f"급여대량이체_{result.business_name}_{result.month.replace('-', '')}_{template['filename_bank']}.xlsx"
    return data.getvalue(), filename


def export(
    user: dict,
    business_id: str,
    month: str,
    include_draft: bool = False,
    recipient_memo: str | None = None,
    sender_memo: str | None = None,
) -> tuple[bytes, str]:
    result = load(user, business_id, month, include_draft)
    actor = finance._email(user)
    data, filename = workbook(result, actor, recipient_memo, sender_memo)
    if not finance._append_employment_audit(
        tenant_id=result.tenant_id,
        business_id=result.business_id,
        actor=actor,
        action="payroll.bulk_transfer.export",
        resource_type=finance.PAYROLL_AUDIT_RESOURCE,
        resource_id=f"{result.business_id}:{result.month}",
        details={
            "month": result.month,
            "count": len(result.included),
            "total_amount": result.total_amount,
            "include_draft": result.include_draft,
        },
    ):
        raise HTTPException(503, "급여 대량이체 다운로드 감사 기록을 저장할 수 없습니다")
    return data, filename
