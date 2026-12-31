"""관리자 급여 목록 전용 예상치. 저장용 명세나 초안을 만들지 않는다."""
from __future__ import annotations

from calendar import monthrange
from datetime import datetime
from typing import Any

from app.services.obys_attendance_default import (
    KST,
    default_present_applies,
    default_present_minutes,
)
from app.services.yeoljeong_payroll_deductions import (
    INSURANCE_CODES,
    TAX_CODES,
    apply_statutory_deductions,
    pending_input_codes,
)
from app.services.yeoljeong_payroll_pdf import (
    HELD_RELEASE_CODE,
    HELD_RELEASE_SOURCE,
    SETTLEMENT_PAY_CODE,
    SETTLEMENT_RECOVER_CODE,
    SETTLEMENT_SOURCE,
    freelancer_withholding,
)


def project_work(attendance, schedules, *, now: datetime, last_work_date=None):
    """결근일 제거 후의 근태와 기록이 없는 날의 근무표를 집계한다. 같은 날은 한 번만 센다."""
    now = now.astimezone(KST)
    today = now.date().isoformat()
    worked, remaining, defaults = {}, {}, []
    pending = missing = 0
    for row in attendance:
        day = str(row.get("work_date"))[:10]
        status = str(row.get("status") or "").strip().lower()
        if status not in ("approved", "pending") or (last_work_date and day > last_work_date):
            continue
        # 관리자 수기·추정 승인 기록에는 타각 시각이 없다. 출근만 찍힌 기록만 퇴근 누락이다(초안 규칙과 같다).
        if row.get("check_in_at") and not row.get("check_out_at"):
            missing += 1
            continue
        minutes = int(row.get("worked_minutes") or 0)
        if minutes <= 0 or day > today:
            continue
        # 한 날에 여러 구간을 근무한 경우 일수는 1일, 시간은 초안처럼 합산한다.
        worked[day] = worked.get(day, 0) + minutes
        pending += status == "pending"

    taken = {str(r.get("work_date"))[:10] for r in attendance}
    for schedule in schedules:
        day = str(schedule["work_date"])[:10]
        if (schedule.get("kind") != "work" or schedule.get("deleted_at") or day in taken
                or (last_work_date and day > last_work_date)):
            continue
        taken.add(day)
        minutes = default_present_minutes(schedule)
        if minutes <= 0:
            continue
        if default_present_applies(schedule, now, last_work_date):
            worked[day] = minutes
            defaults.append({"work_date": day, "worked_minutes": minutes, "default_present": True})
        else:
            remaining[day] = minutes

    notes = []
    if pending:
        notes.append(f"승인 전 근태 {pending}건 포함")
    if missing:
        notes.append(f"퇴근 확인 필요 {missing}건")
    return {
        "work_days": len(worked) + len(remaining), "work_minutes": sum(worked.values()) + sum(remaining.values()),
        "remaining_days": len(remaining), "minutes_to_date": sum(worked.values()), "notes": notes,
        "default_rows": defaults,
    }


def _previous_pay(previous):
    gross = int(previous.get("gross_pay") or 0)
    extra = 0
    for item in previous.get("pay_items") or []:
        amount = int(item.get("amount") or 0)
        if (item.get("code") in (SETTLEMENT_PAY_CODE, HELD_RELEASE_CODE)
                or item.get("source") in (SETTLEMENT_SOURCE, HELD_RELEASE_SOURCE)
                or item.get("settlement_of_root_id") or item.get("settlement_of_statement_id")):
            gross -= amount
        elif any("추가지급" in "".join(str(item.get(key) or "").split()) for key in ("label", "calc_note")):
            extra += amount
    return gross, extra


def _previous_other_deduction(previous):
    """일회성 전월 초과지급 회수액을 다시 공제하지 않는다."""
    recovery = sum(int(item.get("amount") or 0) for item in previous.get("deduction_items") or []
                   if item.get("code") == SETTLEMENT_RECOVER_CODE or item.get("source") == SETTLEMENT_SOURCE)
    return max(0, int(previous.get("other_deduction") or 0) - recovery)


def _deductions(month, gross, terms, previous, scheduled_hours):
    tax_type = terms.get("employment_tax_type") or previous.get("employment_tax_type")
    if terms.get("contract_type") == "freelancer" or tax_type == "freelancer_33":
        return freelancer_withholding(gross)["total"], 0, 0, "프리랜서 3.3%", ""
    if tax_type != "four_insurance":
        return None, None, 0, "", "고용 구분 확인 필요"
    if (previous.get("gross_pay") == gross and previous.get("tax_withholding") is not None
            and previous.get("insurance_deduction") is not None
            and not pending_input_codes(previous.get("deduction_items"))):
        return (previous["tax_withholding"], previous["insurance_deduction"],
                _previous_other_deduction(previous), "전월 공제 기준", "")
    items, _ = apply_statutory_deductions(
        [], month=month, taxable_pay=max(0, gross - int(terms.get("non_tax_meal_allowance") or 0)),
        tax_family_count=previous.get("tax_family_count"), monthly_scheduled_hours=scheduled_hours,
    )
    missing = pending_input_codes(items)

    def total(codes):
        if any(code in missing for code in codes):
            return None
        return sum(item["amount"] for item in items if item["code"] in codes)

    return total(TAX_CODES), total(INSURANCE_CODES), 0, "법정 공제 기준", "법정 공제 항목 입력 필요" if missing else ""


def estimate_payroll(*, month: str, now: datetime, terms, fee_basis, work, previous=None,
                     last_work_date=None, scheduled_hours=None, pending_requests=0,
                     contract_conflict=False) -> dict[str, Any]:
    """월말 예상과 현재까지의 발생액을 분리한다. 미산정 금액은 None 이다."""
    terms, previous = terms or {}, previous or {}
    current = now.astimezone(KST).strftime("%Y-%m")
    days, minutes, remaining = work["work_days"], work["work_minutes"], work["remaining_days"]
    notes = list(work["notes"])
    if pending_requests:
        notes.append(f"처리 안 된 근무·정정 신청 {pending_requests}건")
    if contract_conflict:
        notes.append("계약 순서 확인 필요")
    basis = fee_basis or terms.get("wage_type")
    rate = int(terms.get("fee_rate") or terms.get("wage") or 0)
    prior = int(previous.get("gross_pay") or 0)
    gross = earned = tax = insurance = net = None
    deduction_basis = ""
    method, label = "unavailable", "산정 불가"
    if basis in ("hourly", "daily"):
        method, label = "attendance", "시급 × 근무시간" if basis == "hourly" else "일급 × 근무일수"
        if rate <= 0:
            notes.append("계약 단가 확인 필요")
        elif not days:
            notes.append("근무표·기록 없음")
            if month > current:
                earned = 0
        elif basis == "hourly":
            gross = (minutes * rate + 30) // 60
            earned = (work["minutes_to_date"] * rate + 30) // 60
        else:
            gross, earned = days * rate, (days - remaining) * rate
    elif basis == "monthly" and not (contract_conflict and prior > 0):
        method, label = "contract_monthly", "계약 월정액"
        if rate > 0:
            gross, earned = rate, rate if month <= current else None
        else:
            notes.append("계약 월 금액 확인 필요")
        first = month + "-01"
        last = f"{month}-{monthrange(int(month[:4]), int(month[5:]))[1]:02d}"
        start = str(terms.get("start_date") or "")[:10]
        ends = (last_work_date or "", str(terms.get("end_date") or "")[:10])
        if first < start <= last or any(first <= end < last for end in ends):
            notes.append("월중 입사·퇴사 — 일할 계산 없이 월정액 적용, 확인 필요")
        prior_pay = _previous_pay(previous)[0]
        if rate > 0 and prior_pay > 0 and prior_pay != rate:
            notes.append(f"전월 지급액 {prior_pay:,}원과 다름 — 확인 필요")
    elif basis == "lump" and rate > 0 and prior >= 2 * rate and prior % rate == 0:
        method, label = "per_visit", "1회 단가 × 근무일수"
        if days:
            gross, earned = days * rate, (days - remaining) * rate
        else:
            notes.append("근무표·기록 없음")
    elif not terms or basis == "lump" or (basis == "monthly" and contract_conflict):
        prior_pay, extra = _previous_pay(previous)
        if not days:
            notes.append("근무표·기록 없음")
        elif prior_pay > 0:
            method, label = "previous_month", "전월 지급액"
            gross = prior_pay
            # 계약 월정액과 같은 기준으로 당월까지 전액을 발생액에 넣는다.
            earned = gross if month <= current else None
            notes.append("전월 지급액 기준 — 확인 필요")
            if extra:
                notes.append(f"전월 추가 지급 {extra:,}원 포함")
        else:
            notes.append("전월 지급액 없음" if terms else "서명 계약·전월 지급액 없음")
    else:
        notes.append("계약 급여 기준 확인 필요")

    if gross is not None:
        tax, insurance, other, deduction_basis, warning = _deductions(month, gross, terms, previous, scheduled_hours)
        if warning:
            notes.append(warning)
        if tax is not None and insurance is not None:
            net = gross - tax - insurance - other
    return {
        "method": method, "method_label": label, "gross_to_date": earned, "gross_expected": gross,
        "tax_withholding": tax, "insurance_deduction": insurance, "net_expected": net,
        "deduction_basis": deduction_basis, "work_days": days, "work_minutes": minutes,
        "remaining_days": remaining, "needs_review": bool(notes), "notes": notes,
    }


def estimate_summary(people, statements, *, now: datetime, month_closed: bool):
    """명세가 있으면 해당 직원의 추정값 대신 명세 한 건만 반영한다."""
    totals = {"gross_to_date": None, "gross_expected": None, "net_expected": None}
    estimated = unavailable = review = 0
    for person in people:
        statement = statements.get(person["employee_email"])
        if statement:
            amounts = (statement.get("gross_pay"), statement.get("gross_pay"), statement.get("net_pay"))
        else:
            estimate = person["estimate"]
            amounts = tuple(estimate[key] for key in totals)
            estimated += estimate["gross_expected"] is not None
            unavailable += estimate["gross_expected"] is None
            review += estimate["needs_review"]
        for key, amount in zip(totals, amounts):
            if amount is not None:
                totals[key] = (totals[key] or 0) + amount
    return {
        "as_of": now.astimezone(KST).isoformat(timespec="seconds"), "month_closed": month_closed,
        "people_count": len(people), "estimated_count": estimated, "unavailable_count": unavailable,
        "review_count": review, **totals,
    }
