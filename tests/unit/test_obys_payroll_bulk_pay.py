"""급여 일괄 지급 API와 목록 선택을 격리된 원장 및 Node에서 검증한다."""

import json
import os
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from tests.unit.test_obys_payroll_list_ux import _run as run_list

os.environ.setdefault("JWT_SECRET_KEY", "test-only-secret-key-that-is-at-least-32-bytes-long")

from app.api import obys_finance as api

svc = api.svc
TENANT = "2a1b3c4d-0000-4000-8000-000000000001"
OTHER_TENANT = "2a1b3c4d-0000-4000-8000-000000000002"
PATH = "/api/v1/yeoljeong-finance/payroll/bulk-pay"
MODULE = Path(__file__).resolve().parents[2] / "app/static/apps/obys/modules/payroll-admin.js"


def user(tenant=TENANT, admin=True):
    return {"email": "staff@example.test", "is_admin": admin, "tenant_id": tenant,
            "current_membership": {"tenant_id": tenant, "status": "active"}}


def client(actor):
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    app.dependency_overrides[api.get_current_user] = lambda: actor
    return TestClient(app)


def row(statement_id, *, status="confirmed", tenant=TENANT, net=900, **fields):
    return {"id": statement_id, "status": status, "tenant_id": tenant,
            "business_id": "biz-test", "employee_email": f"{statement_id}@example.test",
            "employee_name": f"직원 {statement_id}", "payroll_month": "2026-11",
            "gross_pay": net + 100, "tax_withholding": 100, "net_pay": net, **fields}


@pytest.fixture(autouse=True)
def payroll_store(monkeypatch, tmp_path):
    monkeypatch.setattr(svc, "DATA_DIR", tmp_path)
    monkeypatch.setattr(svc, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(svc, "_db_available", lambda: False)


def seed(*rows):
    svc._write_file_rows("payroll_statements", list(rows))


def test_bulk_pay_mixed_states_records_net_date_source_and_audit():
    first, second = row("confirmed-1"), row("confirmed-2", net=1300)
    draft, paid = row("draft-001", status="draft"), row("paid-0001", status="paid")
    seed(first, draft, second, paid)
    response = client(user()).post(PATH, json={
        "statement_ids": [item["id"] for item in (first, draft, second, paid)],
        "paid_date": "2026-12-04", "paid_source": "sheet",
    })

    assert response.status_code == 200, response.text
    result = response.json()
    assert {key: result[key] for key in ("paid_count", "skipped_count", "failed_count", "paid_total")} == {
        "paid_count": 2, "skipped_count": 1, "failed_count": 1, "paid_total": 2200,
    }
    assert [(item["outcome"], item["code"]) for item in result["results"]] == [
        ("paid", "paid"), ("failed", "not_confirmed"), ("paid", "paid"), ("skipped", "already_paid"),
    ]
    assert result["results"][-1]["message"] == "이미 지급 완료"
    saved = {item["id"]: item for item in svc._read_hr("payroll_statements", user())}
    for original in (first, second):
        item = saved[original["id"]]
        assert item["status"] == "paid"
        for field in ("gross_pay", "tax_withholding", "net_pay"):
            assert item[field] == original[field]
        assert (item["payout"]["amount"], item["payout"]["date"], item["payout"]["source"]) == (
            original["net_pay"], "2026-12-04", "sheet",
        )
    assert saved[draft["id"]] == draft and saved[paid["id"]] == paid
    audit = svc._read_file_rows(svc.EMPLOYMENT_AUDIT_LOG)
    assert sorted((item["action"], item["resource_id"]) for item in audit) == [
        ("payroll.paid", first["id"]), ("payroll.paid", second["id"]),
    ]


def test_bulk_pay_same_error_for_foreign_and_missing_ids():
    foreign = row("foreign-01", tenant=OTHER_TENANT)
    seed(foreign, row("confirmed-1"))
    response = client(user()).post(PATH, json={"statement_ids": [foreign["id"], "missing-01", "confirmed-1"]})
    assert response.status_code == 200, response.text
    first, second, third = response.json()["results"]
    assert first == {**second, "statement_id": foreign["id"]}
    assert (first["outcome"], first["code"], first["employee_name"]) == ("failed", "not_found", None)
    assert third["outcome"] == "paid"
    assert svc._read_hr("payroll_statements", user(OTHER_TENANT)) == [foreign]


def test_bulk_pay_rejects_entire_request_before_paying():
    original = row("confirmed-1")
    seed(original)
    assert client(user(admin=False)).post(PATH, json={"statement_ids": ["confirmed-1"]}).status_code == 403
    with client(user()) as admin:
        assert admin.post(PATH, json={"statement_ids": []}).status_code == 400
        assert admin.post(PATH, json={"statement_ids": ["confirmed-1"] * 101}).status_code == 400
        assert admin.post(PATH, json={"statement_ids": ["confirmed-1"], "paid_amount": 1}).status_code == 422
    assert svc._read_hr("payroll_statements", user()) == [original]
    assert svc._read_file_rows(svc.EMPLOYMENT_AUDIT_LOG) == []


def test_bulk_pay_deduplicates_and_reports_review_and_superseded_rows():
    seed(row("confirmed-1"), row("review-001", status="needs_review"),
         row("old-00001", status="paid", superseded_by="confirmed-1"))
    ids = ["confirmed-1", "review-001", "confirmed-1", "old-00001"]
    result = svc.bulk_pay_payroll(ids, user())
    assert [(item["statement_id"], item["code"]) for item in result["results"]] == [
        ("confirmed-1", "paid"), ("review-001", "not_confirmed"), ("old-00001", "superseded"),
    ]
    assert result["paid_total"] == 900
    assert len(svc._read_file_rows(svc.EMPLOYMENT_AUDIT_LOG)) == 1
    assert svc.bulk_pay_payroll(["confirmed-1"], user())["skipped_count"] == 1
    assert len(svc._read_file_rows(svc.EMPLOYMENT_AUDIT_LOG)) == 1


def test_bulk_pay_keeps_inherited_payout_of_a_correction_and_totals_recorded_amount():
    inherited = {"amount": 100, "date": "2026-11-30", "source": "bank"}
    seed(row("confirmed-1", payout=inherited), row("confirmed-2", payout=inherited))
    assert svc.pay_payroll("confirmed-1", user())["payout"] == inherited
    result = svc.bulk_pay_payroll(["confirmed-2"], user(), paid_date="2026-12-04")
    assert result["paid_total"] == 100
    second = next(item for item in svc._read_hr("payroll_statements", user()) if item["id"] == "confirmed-2")
    assert (second["payout"]["amount"], second["payout"]["date"], second["payout"]["source"]) == (
        100, "2026-11-30", "bank",
    )


def test_bulk_pay_continues_after_one_write_fails(monkeypatch):
    first, second = row("confirmed-1"), row("confirmed-2")
    seed(first, second)
    original_write = svc._write_hr_record

    def write(table, record, actor):
        if record["id"] == first["id"]:
            raise HTTPException(status_code=404, detail="대상을 찾을 수 없습니다")
        return original_write(table, record, actor)

    monkeypatch.setattr(svc, "_write_hr_record", write)
    result = svc.bulk_pay_payroll([first["id"], second["id"]], user())
    assert [(item["employee_name"], item["outcome"]) for item in result["results"]] == [
        (first["employee_name"], "failed"), (second["employee_name"], "paid"),
    ]
    assert [item["resource_id"] for item in svc._read_file_rows(svc.EMPLOYMENT_AUDIT_LOG)] == [second["id"]]


def test_bulk_pay_list_checkbox_selection_and_filter_reset(tmp_path):
    run_list("global.window = window; global.document = document;\nconst stub = window.ObysPayrollAdmin;\nconst P = require(" +
             json.dumps(str(MODULE)) + ");\n" + r"""
const requests = [];
window.ObysPayrollAdmin = {...stub, bindBulkPay(host, options) {
  P.bindBulkPay(host, {...options, api:async (path, request) => {
    requests.push({path, body:JSON.parse(request.body)});
    return {paid_count:0, skipped_count:0, failed_count:1,
      results:[{statement_id:'p4', outcome:'failed', message:'확정 상태를 확인하세요'}]};
  }});
}};
configs.payroll.data.push(
  mk('p4',{status:'confirmed',branch:'본점',net_pay:340000},'두번째 확정 직원'),
  mk('p5',{status:'confirmed',statement_payload:'{"superseded_by":"p2"}'},'대체된 직원'),
  mk('p6',{status:'needs_review'},'검토 직원'),
);
const button={}, notice={}, masters=[{},{}];
page.querySelector = sel => sel === '[data-payroll-bulk-pay]' ? button :
  sel === '[data-payroll-bulk-result]' ? notice : null;
const previousQuery = page.querySelectorAll.bind(page);
let checks = [];
page.querySelectorAll = sel => {
  if(sel === '[data-payroll-bulk-all]') return masters;
  if(sel === '[data-payroll-bulk-id]') {
    checks = [...page.innerHTML.matchAll(/data-payroll-bulk-id="([^"]*)" data-name="([^"]*)" data-net="([^"]*)"/g)]
      .map(([,payrollBulkId,name,net]) => ({dataset:{payrollBulkId,name,net}}));
    return checks;
  }
  return previousQuery(sel);
};
renderPeopleV41(configs.payroll);
assert.deepEqual(checks.map(el=>el.dataset.payrollBulkId), ['p2','p4']);
assert.equal(button.disabled,true);
assert.match(button.textContent,/0건 · 실수령 합계 0원/);
checks[0].checked=true;
checks[0].onchange();
assert.equal(masters[0].indeterminate,true);
assert.equal(button.disabled,false);
assert.match(button.textContent,/1건 · 실수령 합계 1,800,000원/);
masters[1].checked=true;
masters[1].onchange();
assert.equal(checks.filter(el=>el.checked).length,2);
assert.match(button.textContent,/2건 · 실수령 합계 2,140,000원/);
loadLiveRoute=()=>renderPeopleV41(configs.payroll);
elements.peopleMonth.onchange({target:{value:'2026-10'}});
assert.equal(button.disabled,true);
elements.peopleMonth.onchange({target:{value:'2026-11'}});
assert.equal(button.disabled,true);
assert.equal(checks.filter(el=>el.checked).length,0);
masters[0].checked=true;
masters[0].onchange();
state.peopleBranch='본점';
renderPeopleV41(configs.payroll);
assert.deepEqual(checks.map(el=>el.dataset.payrollBulkId), ['p4']);
assert.equal(button.disabled,true);
let close, dialog;
const dateField = {value:'2026-12-04'};
const cancel = {};
document.createElement = () => (dialog = {
  innerHTML:'', style:{}, setAttribute(){}, remove(){},
  querySelector: sel => sel === '[type="button"]' ? cancel : dateField,
  addEventListener: (_event, listener) => { close=listener; },
  showModal(){}, close(){ close(); },
});
document.body = {appendChild(){}};
masters[0].checked=true;
masters[0].onchange();
const cancelled = button.onclick();
cancel.onclick();
await cancelled;
assert.equal(requests.length,0);
assert.equal(button.disabled,false);
const confirmed = button.onclick();
const kstToday = new Date().toLocaleDateString('sv-SE',{timeZone:'Asia/Seoul'});
assert(dialog.innerHTML.includes(kstToday));
assert(dialog.innerHTML.includes('두번째 확정 직원'));
assert(dialog.innerHTML.includes('1건 · 실수령 합계 340,000원'));
dialog.returnValue='pay';
close();
await confirmed;
assert.deepEqual(requests,[{path:'/payroll/bulk-pay',body:{statement_ids:['p4'],paid_date:'2026-12-04'}}]);
assert.equal(button.disabled,true);
assert.match(notice.innerHTML,/0건 지급완료, 0건 건너뜀, 1건 실패/);
assert.match(notice.innerHTML,/두번째 확정 직원 · 확정 상태를 확인하세요/);
""", tmp_path)
