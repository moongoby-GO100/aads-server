"""합성 근태·계약·명세로 급여 예상 목록과 읽기 경계를 검증한다."""
from datetime import datetime
from unittest.mock import Mock

import asyncpg
import pytest
from fastapi import HTTPException

from app.services import obys_payroll_estimate as estimate
from app.services import yeoljeong_finance_service as svc
from app.services.yeoljeong_payroll_pdf import freelancer_withholding

NOW = datetime(2026, 11, 12, 10, tzinfo=estimate.KST)
MONTH = "2026-11"
TENANT = "00000000-0000-4000-8000-000000000001"
USER = {"tenant_id": TENANT, "current_membership": {"tenant_id": TENANT, "status": "active", "role": "owner"}}
SCOPE = {"business_id": "sample", "tenant_id": TENANT}
FREE = {"wage": 12341, "contract_type": "freelancer", "wage_type": "case_fee"}
REGULAR = {"contract_type": "regular", "wage_type": "monthly", "wage": 2345670,
           "employment_tax_type": "four_insurance"}


def shift(day, **extra):
    return {"work_date": f"{MONTH}-{day:02d}", "kind": "work", "start_time": "11:00",
            "end_time": "13:00", "break_minutes": 15, **extra}


def record(day, **extra):
    return {"work_date": f"{MONTH}-{day:02d}", "status": "approved", "check_in_at": "10:00",
            "check_out_at": "11:00", "worked_minutes": 60, **extra}


def calculate(terms, schedules=(), rows=(), previous=None, now=NOW, last_work_date=None, conflict=False):
    work = estimate.project_work(rows, schedules, now=now, last_work_date=last_work_date)
    fee = svc.freelancer_fee_basis(terms.get("contract_type"), terms.get("wage_type"), terms.get("fee_basis"))
    return estimate.estimate_payroll(month=MONTH, now=now, terms=terms, work=work, fee_basis=fee,
                                     previous=previous, last_work_date=last_work_date, contract_conflict=conflict)


@pytest.mark.parametrize("wage_type", ["hourly", "daily"])
@pytest.mark.parametrize("freelance", [False, True])
def test_attendance_today_before_start_overnight_and_rounding(wage_type, freelance):
    terms = {**FREE, "fee_basis": wage_type} if freelance else {**REGULAR, "wage_type": wage_type, "wage": 12341}
    result = calculate(terms, [shift(1, start_time="23:00", end_time="02:00"), shift(12), shift(13)],
                       [record(2, worked_minutes=61, status="pending")])
    assert (result["work_days"], result["work_minutes"], result["remaining_days"]) == (4, 436, 2)
    assert result["method"] == "attendance"
    assert result["gross_to_date"] == ((226 * 12341 + 30) // 60 if wage_type == "hourly" else 24682)
    assert result["gross_expected"] == ((436 * 12341 + 30) // 60 if wage_type == "hourly" else 49364)
    assert "승인 전 근태 1건 포함" in result["notes"]
    if freelance:
        assert result["tax_withholding"] == freelancer_withholding(result["gross_expected"])["total"]
        assert result["net_expected"] == result["gross_expected"] - result["tax_withholding"]


def test_no_schedule_replacement_for_real_rejected_incomplete_zero_or_separated():
    rows = [record(1), record(2, status="rejected"), record(3, check_out_at=None),
            record(4, worked_minutes=0), record(7)]
    result = calculate({**FREE, "fee_basis": "hourly"}, [shift(d) for d in range(1, 8)] + [shift(5)],
                       rows, last_work_date=MONTH + "-05")
    assert (result["work_days"], result["work_minutes"]) == (2, 165)
    assert result["notes"] == ["퇴근 확인 필요 1건"] and result["needs_review"]


@pytest.mark.parametrize("terms", [REGULAR, {**FREE, "fee_basis": "monthly"}])
def test_monthly_no_proration_and_future(terms):
    result = calculate({**terms, "start_date": MONTH + "-06"}, last_work_date=MONTH + "-16")
    assert result["method"] == "contract_monthly" and result["gross_expected"] == terms["wage"]
    assert result["needs_review"] and "일할 계산 없이" in result["notes"][0]
    assert calculate(terms, now=NOW.replace(month=10))["gross_to_date"] is None
    future = calculate({**terms, "fee_basis": "daily", "wage_type": "daily"}, [shift(3)], now=NOW.replace(month=10))
    assert future["gross_to_date"] == 0 and future["gross_expected"] == terms["wage"]


def test_per_visit_requires_multiple_and_work():
    prior = {"gross_pay": FREE["wage"] * 3}
    result = calculate(FREE, [shift(1), shift(20)], previous=prior)
    assert result["method"] == "per_visit"
    assert (result["gross_to_date"], result["gross_expected"]) == (12341, 24682)
    empty = calculate(FREE, previous=prior)
    assert empty["gross_expected"] is None and "근무표·기록 없음" in empty["notes"]
    for value in (12341, 24683):
        assert calculate(FREE, [shift(1)], previous={"gross_pay": value})["method"] == "previous_month"


def test_prior_excludes_settlement_and_held_release_flags_extra_and_missing_tax_type():
    prior = {"gross_pay": 154321, "pay_items": [{"code": "prior_month_unpaid_pay", "amount": 1234},
             {"source": "held_release", "amount": 2345}, {"label": "추가 지급", "amount": 3456}]}
    result = calculate({}, [shift(4)], previous=prior)
    assert result["method"] == "previous_month" and result["gross_expected"] == 150742
    assert result["needs_review"] and "전월 지급액 기준 — 확인 필요" in result["notes"]
    assert "3,456원" in " ".join(result["notes"])
    assert result["tax_withholding"] is result["insurance_deduction"] is result["net_expected"] is None
    assert calculate({}, previous=prior)["gross_expected"] is None
    assert calculate({}, [shift(4)], previous={**prior, "employment_tax_type": "freelancer_33"})["net_expected"] > 0
    unavailable = calculate({}, [shift(4)])
    assert unavailable["notes"] and unavailable["gross_expected"] is None


def test_previous_and_statutory_deductions_and_missing_inputs():
    prior = {"gross_pay": REGULAR["wage"], "insurance_deduction": 111111, "tax_withholding": 22222}
    same = calculate(REGULAR, previous=prior)
    assert same["deduction_basis"] == "전월 공제 기준"
    assert same["net_expected"] == REGULAR["wage"] - 133333
    fresh = calculate({**REGULAR, "non_tax_meal_allowance": 100000}, previous={**prior, "gross_pay": 1})
    assert fresh["deduction_basis"] == "법정 공제 기준"
    items, _ = estimate.apply_statutory_deductions([], month=MONTH, taxable_pay=2245670)
    assert fresh["net_expected"] == REGULAR["wage"] - sum(item["amount"] for item in items)
    missing = calculate({**REGULAR, "wage": 12000000})
    assert missing["net_expected"] is None and missing["needs_review"] and "입력 필요" in " ".join(missing["notes"])


def test_scoped_read_only_list_latest_statements_and_absence(monkeypatch):
    def employee(key, **extra):
        return {**SCOPE, "id": key, "employee_email": key + "@example.test", "status": "approved",
                "request_payload": extra}

    def statement(key, amount, period=MONTH, **payload):
        return {**SCOPE, "id": str(amount), "employee_email": key + "@example.test", "gross_pay": amount,
                "net_pay": amount - 101, "payroll_month": period,
                "statement_payload": {"employment_tax_type": "freelancer_33", **payload}}

    calls = []
    writers = []
    for name in ("save_payroll", "confirm_payroll", "pay_payroll", "payroll_draft_from_attendance",
                 "payroll_draft_from_contract", "_save_payroll_record"):
        writer = Mock(side_effect=AssertionError(name))
        monkeypatch.setattr(svc, name, writer)
        writers.append(writer)

    class Connection:
        async def fetchval(self, sql, *args):
            assert sql.startswith("SELECT")
            return "business_tenant_mapping" in sql

        async def fetch(self, sql, *args):
            calls.append(sql)
            assert sql.startswith("SELECT")
            if "yeoljeong_attendance_records" in sql:
                assert args[0] == "sample" and "deleted_at IS NULL" in sql
                return [dict(row, employee_email="absent@example.test") for row in
                        [record(1, status="rejected", memo="결근(대표 확인)"), record(1, status="pending")]]
            if "yeoljeong_work_schedules" in sql:
                assert args[0] == "sample" and "kind='work'" in sql and "deleted_at IS NULL" in sql
                return [shift(1, employee_email=k + "@example.test") for k in
                        ("absent", "scheduled", "old", "foreign", "other", "pending", "saved")]
            assert args[:2] == (TENANT, "sample") and "tenant_id=$1" in sql and "business_id=$2" in sql
            if "obys_attendance_corrections" in sql:
                assert "status='pending'" in sql
                return [{"email": "scheduled@example.test", "n": 2}]
            if "yeoljeong_employee_join_requests" in sql:
                return [employee("scheduled"), employee("saved"), employee("statement-only"),
                        employee("old", employment_status="separated", last_work_date="2026-10-31"),
                        {**employee("foreign"), "tenant_id": "other"}, {**employee("other"), "business_id": "elsewhere"},
                        {**employee("pending"), "status": "pending"}]
            if "yeoljeong_contracts" in sql:
                return [{**SCOPE, "id": "c", "employee_email": "saved@example.test", "status": "signed",
                         "contract_type": "freelancer", "contract_payload": {**FREE, "fee_basis": "monthly",
                         "start_date": MONTH+"-01", "contract_date": MONTH+"-01"}}]
            assert "yeoljeong_payroll_statements" in sql and args[2:] == (MONTH, "2026-10")
            assert "ORDER BY updated_at DESC" in sql
            return [statement("saved", 99999, superseded_by="next"), statement("saved", 45678),
                    statement("saved", 7777), statement("statement-only", 56432, employee_request_id="statement-only"),
                    statement("scheduled", 77777, "2026-10", superseded_by="new"),
                    statement("scheduled", 65432, "2026-10"), statement("scheduled", 11111, "2026-10")]

        async def close(self):
            pass

    async def connect(*args, **kwargs):
        return Connection()
    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(svc, "_db_url", lambda: "fixture")
    response = svc.payroll_list_people(USER, "sample", MONTH)
    people = {p["employee_email"].split("@")[0]: p for p in response["people"]}
    assert set(people) == {"scheduled", "saved", "statement-only", "absent"}
    assert people["absent"]["estimate"]["work_days"] == 0
    assert people["saved"]["estimate"]["gross_expected"] == FREE["wage"]
    assert people["scheduled"]["estimate"]["gross_expected"] == 65432
    assert "처리 안 된 근무·정정 신청 2건" in people["scheduled"]["reasons"]
    summary = response["estimate_summary"]
    assert summary["as_of"].endswith("+09:00") and not summary["month_closed"]
    assert summary["people_count"] == 4 and summary["unavailable_count"] == 1 and summary["estimated_count"] == 1
    assert summary["gross_expected"] == 45678 + 56432 + 65432
    assert summary["net_expected"] == 45577 + 56331 + people["scheduled"]["estimate"]["net_expected"]
    assert len(calls) == 6 and all(w.call_count == 0 for w in writers)

    async def broken(*args):
        raise RuntimeError("fixture")
    monkeypatch.setattr(svc, "_db_payroll_list_inputs", broken)
    with pytest.raises(HTTPException) as error:
        svc.payroll_list_people(USER, "sample", MONTH)
    assert error.value.status_code == 503


def test_member_denied_before_read(monkeypatch):
    user = {**USER, "current_membership": {**USER["current_membership"], "role": "member"}}
    read = Mock(side_effect=AssertionError("unexpected read"))
    monkeypatch.setattr(svc, "_run_db", read)
    with pytest.raises(HTTPException) as error:
        svc.payroll_list_people(user, "sample", MONTH)
    assert error.value.status_code == 403
    read.assert_not_called()


def test_past_month_uses_full_work_and_only_recurring_prior_deductions():
    result = calculate(REGULAR, [shift(30)], now=NOW.replace(month=12), previous={
        "gross_pay": REGULAR["wage"], "insurance_deduction": 110321, "tax_withholding": 23456,
        "other_deduction": 5432, "deduction_items": [{"code": "prior_month_overpaid_recover", "amount": 4321}],
    })
    assert result["remaining_days"] == 0 and result["work_days"] == 1
    assert result["net_expected"] == REGULAR["wage"] - 110321 - 23456 - 1111
    assert result["gross_to_date"] == result["gross_expected"]


def test_all_unavailable_totals_remain_unknown():
    summary = estimate.estimate_summary([{"employee_email": "fixture@example.test", "estimate": calculate({})}],
                                        {}, now=NOW, month_closed=True)
    assert summary["unavailable_count"] == summary["review_count"] == 1
    assert summary["gross_expected"] is summary["gross_to_date"] is summary["net_expected"] is None


def test_manual_records_without_clock_times_are_worked_not_missing():
    manual = record(1, check_in_at=None, check_out_at=None, worked_minutes=300)
    result = calculate({**FREE, "fee_basis": "hourly"}, [shift(1)], [manual])
    assert (result["work_days"], result["work_minutes"]) == (1, 300)
    assert result["notes"] == [] and result["needs_review"] is False


def test_contract_order_conflict_uses_previous_month_and_flags_review():
    prior = {"gross_pay": 2000000, "tax_withholding": 1000, "insurance_deduction": 2000}
    result = calculate(REGULAR, [shift(1)], previous=prior, conflict=True)
    assert result["method"] == "previous_month"
    assert result["gross_expected"] == result["gross_to_date"] == 2000000
    assert "계약 순서 확인 필요" in result["notes"] and result["needs_review"]
    without_prior = calculate(REGULAR, [shift(1)], conflict=True)
    assert without_prior["gross_expected"] == REGULAR["wage"] and without_prior["needs_review"]


def test_monthly_contract_different_from_previous_month_is_flagged():
    changed = calculate(REGULAR, previous={"gross_pay": 2000000})
    assert changed["gross_expected"] == REGULAR["wage"]
    assert "전월 지급액 2,000,000원과 다름 — 확인 필요" in changed["notes"]
    same = calculate(REGULAR, previous={"gross_pay": REGULAR["wage"]})
    assert not any("다름" in note for note in same["notes"])
