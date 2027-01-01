"""관리자 직원별 급여: 월 대상 합집합·사유·지급일·계약 순서 경고."""
import ast
import asyncio
import re
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
from fastapi import HTTPException

def _load_list_service():
    # DB/LLM 패키지 초기화 없이 실제 서비스 함수와 그 순수 의존 함수를 실행한다.
    # 아래 경계 함수만 fixture 에서 대역으로 바꾸며 계약 판정 구현은 그대로 검증한다.
    path = Path(__file__).resolve().parents[2] / "app/services/yeoljeong_finance_service.py"
    tree = ast.parse(path.read_text())
    functions = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    boundaries = {"_tenant_id", "_is_admin", "_require_business_for_tenant", "_read_hr", "_db_available", "_record_business_id",
                  "_run_db", "_payroll_month_confirmed", "_payroll_pending_request_counts",
                  "_db_payroll_list_inputs", "_db_payroll_list_attendance"}
    selected = {"payroll_list_people", "_payroll_list_reasons", "_payroll_contract_order_warnings", "_derive_current_employment"}
    pending = list(selected)
    while pending:
        for node in ast.walk(functions[pending.pop()]):
            if isinstance(node, ast.Name) and node.id in functions and node.id not in selected | boundaries:
                selected.add(node.id)
                pending.append(node.id)
    constants = {"EMPLOYMENT_CONTRACT_TYPES", "EMPLOYMENT_SOURCE_CONTRACT_TYPES", "EMPLOYMENT_SNAPSHOT_FIELDS",
                 "EMPLOYMENT_AMOUNT_FIELDS", "FREELANCER_FEE_BASES", "FREELANCER_ATTENDANCE_FEE_BASES"}
    nodes = [n for n in tree.body if (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in selected)
             or (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in constants for t in n.targets))]
    module = types.ModuleType("payroll_list_service_under_test")
    module.__dict__.update(date=date, datetime=datetime, timedelta=timedelta, timezone=timezone, re=re,
                           HTTPException=HTTPException, KST=timezone(timedelta(hours=9)))
    for name in boundaries:
        module.__dict__[name] = lambda *a, **k: None
    code = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *nodes], type_ignores=[])
    exec(compile(ast.fix_missing_locations(code), str(path), "exec"), module.__dict__)
    return module


svc = _load_list_service()

USER = {"tenant_id": "fixture", "is_admin": True}
MONTH = "2026-11"


def contract(cid="original", email="staff@example.test", **extra):
    return {"id": cid, "employee_email": email, "business_id": "biz-a", "contract_type": "regular",
            "status": "signed", "contract_date": "2026-11-01", "start_date": "2026-11-01",
            "wage_type": "hourly", "wage": 11000, **extra}


def install(monkeypatch, contracts, rows, *, confirmed=False, pending=0, schedules=(), employees=(), statements=()):
    monkeypatch.setattr(svc, "_tenant_id", lambda u: "fixture")
    monkeypatch.setattr(svc, "_is_admin", lambda u: u.get("is_admin", False))
    monkeypatch.setattr(svc, "_require_business_for_tenant", lambda b, u: b)
    monkeypatch.setattr(svc, "_record_business_id", lambda r: r.get("business_id", ""))
    monkeypatch.setattr(svc, "_read_hr", lambda table, u: contracts if table == "contracts" else [])
    monkeypatch.setattr(svc, "_db_available", lambda: True)
    async def inputs(tenant, business, month, previous_month):
        return {"contracts": [{"tenant_id": tenant, **c} for c in contracts],
                "employee_join_requests": employees, "payroll_statements": statements,
                "schedules": schedules, "pending": {"staff@example.test": pending}}
    monkeypatch.setattr(svc, "_db_payroll_list_inputs", inputs)
    async def attendance(*a):
        return rows
    monkeypatch.setattr(svc, "_db_payroll_list_attendance", attendance)
    monkeypatch.setattr(svc, "_run_db", asyncio.run)
    monkeypatch.setattr(svc, "_payroll_month_confirmed", lambda *a: confirmed)
    monkeypatch.setattr(svc, "_payroll_pending_request_counts", lambda *a: {"new_entry": pending})


def people():
    return svc.payroll_list_people(USER, "biz-a", MONTH)["people"]


def test_no_month_close_and_pending_attendance(monkeypatch):
    install(monkeypatch, [contract()], [{"employee_email": "STAFF@example.test", "status": "pending", "work_date": MONTH+"-01"}])
    assert people()[0]["reasons"] == ["근태 월 확정 전", "미확정 근태 1건", "이번 달 근무 0일"]


def test_case_fee_contract_requires_confirmed_amount(monkeypatch):
    install(monkeypatch, [contract(contract_type="freelancer", wage_type="case_fee")], [])
    assert people()[0]["reasons"] == ["용역비 금액 확정 필요(건별 계약)"]


def test_draft_contract_only_attendance_person_is_included(monkeypatch):
    install(monkeypatch, [contract(status="draft")], [{"employee_email": "staff@example.test", "status": "approved", "worked_minutes": 60}], confirmed=True)
    assert people()[0]["reasons"] == ["서명 계약 없음"]


def test_no_work_days(monkeypatch):
    install(monkeypatch, [contract()], [], confirmed=True)
    assert people()[0]["reasons"] == ["이번 달 근무 0일"]


def test_three_contract_order_warning_keeps_ceo_order(monkeypatch):
    contracts = [contract("143cb49d", contract_date="2026-11-04", wage=3500000),
                 contract("d0737905", contract_date="2026-04-21", wage=3000000, amends_contract_id="143cb49d"),
                 contract("a32e9e18", contract_date="2026-10-01", wage=3100000, amends_contract_id="d0737905")]
    install(monkeypatch, contracts, [])
    warnings = people()[0]["contract_warnings"]
    assert warnings == [{"label": "계약 순서 확인 필요", "title": "원계약 143cb49d · 3,500,000원 / 변경계약 d0737905 · 3,000,000원"}]
    assert svc._derive_current_employment(contracts, employee_email="staff@example.test", employee_request_id="", business_id="biz-a", payroll_month=MONTH)["contract_id"] == "143cb49d"


def test_union_deduplicates_email_and_includes_midmonth_ended_contract(monkeypatch):
    install(monkeypatch, [contract(), contract("second", contract_date="2026-11-15"),
                          contract("ended", "ended@example.test", end_date="2026-11-05"),
                          contract("future", "future@example.test", contract_date="2026-12-01"),
                          contract("past", "past@example.test", end_date="2026-10-30"),
                          contract("other", "other@example.test", business_id="biz-b")],
            [{"employee_email": " STAFF@example.test ", "status": "pending"},
             {"employee_email": "no-contract@example.test", "status": "approved"}])
    assert {p["employee_email"] for p in people()} == {"staff@example.test", "ended@example.test", "no-contract@example.test"}
    assert len(people()) == 3
    assert people()[0]["masked_email"] != people()[0]["employee_email"]


def test_pending_requests_and_unavailable_store(monkeypatch):
    install(monkeypatch, [contract()], [], pending=3)
    assert "처리 안 된 근무·정정 신청 3건" in people()[0]["reasons"]
    async def unavailable(*a):
        return None
    monkeypatch.setattr(svc, "_db_payroll_list_attendance", unavailable)
    with pytest.raises(HTTPException) as error:
        people()
    assert error.value.status_code == 503


def test_read_only_api_denies_non_admin(monkeypatch):
    install(monkeypatch, [], [])
    with pytest.raises(HTTPException) as error:
        svc.payroll_list_people({"is_admin": False}, "biz-a", MONTH)
    assert error.value.status_code == 403


def test_node_list_render_reasons_paid_date_and_warning(tmp_path):
    src = (Path(__file__).resolve().parents[2]/"app/static/apps/obys/admin.html").read_text()
    prefixes = ("function escapeHtml(", "function payrollDashV41(", "function payrollActionV41(", "function payrollListHtmlV41(")
    code = "\n".join(next(line.strip() for line in src.splitlines() if line.strip().startswith(prefix)) for prefix in prefixes)
    script = tmp_path/"급여목록검증.cjs"
    script.write_text(code + r'''
const assert=require('node:assert/strict');
const base={key:'masked-person-key',name:'직원',branch:'본점',work:'-',gross:'-',net:'-'};
const none={...base,status:'none',reasons:['근태 월 확정 전','미확정 근태 2건']};
const paid={...base,key:'paid',status:'paid',row:{__live:{raw:{paid_at:'2026-12-03T23:45:36Z',statement_payload:{payout:{date:'2026-11-04'}}}}},contract_warnings:[{label:'계약 순서 확인 필요',title:'원계약 143cb49d · 3,500,000원'}]};
const html=payrollListHtmlV41([none,paid],{admin:true,tab:'all'});
for(const text of ['근태 월 확정 전','미확정 근태 2건','근태 확정하러 가기','지급 완료 · 11/04','지급일 2026-11-04 · 기록 12/04 08:45','계약 순서 확인 필요','143cb49d · 3,500,000원'])assert(html.includes(text),text);
assert(!html.includes('명세 만들기'));
const paidTab=payrollListHtmlV41([none,paid],{admin:true,tab:'paid'});
assert(paidTab.includes('지급일 2026-11-04 · 기록 12/04 08:45'));
paid.row.__live.raw.statement_payload={};
assert(payrollListHtmlV41([paid],{admin:true,tab:'paid'}).includes('지급 완료 · 12/04'));
none.reasons=['서명 계약 없음'];
assert(payrollListHtmlV41([none],{admin:true}).includes('계약서 보기'));
none.reasons=['용역비 금액 확정 필요(건별 계약)'];
assert(!payrollListHtmlV41([none],{admin:true}).includes('명세 만들기'));
none.reasons=[];
assert(payrollListHtmlV41([none],{admin:true}).includes('명세 만들기'));
console.log('사유 배지·지급일·KST 기록·지급 완료 탭·계약 경고·버튼 검증 통과');
''')
    node = shutil.which("node")
    assert node, "Node 검증 실행기가 필요합니다"
    result = subprocess.run([node, str(script)], text=True, capture_output=True)
    print(result.stdout, end="")
    assert result.returncode == 0, result.stderr


def test_node_roster_replaces_approved_fallback_and_deduplicates(tmp_path):
    import importlib.util
    path = Path(__file__).with_name("test_obys_payroll_list_ux.py")
    spec = importlib.util.spec_from_file_location("payroll_existing_renderer", path)
    renderer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(renderer)
    renderer._run(r'''
state.payrollListPeople={business:'b1',month:'2026-11',warnings:{},people:[
 {key:'contract-only',name:'계약만있는직원',branch:'본점',emp:{id:'e10'},reasons:['이번 달 근무 0일']},
 {key:'attendance-only',name:'근태만있는직원',branch:'본점',emp:{},reasons:['서명 계약 없음']},
 {key:'attendance-only',name:'근태만있는직원',branch:'본점',emp:{},reasons:['서명 계약 없음']}
]};
renderPeopleV41(configs.payroll);
assert(page.innerHTML.includes('계약만있는직원'));
assert(page.innerHTML.includes('근태만있는직원'));
assert(!page.innerHTML.includes('명세없는직원'));
assert.equal((page.innerHTML.match(/data-row-person="attendance-only"/g)||[]).length,1);
assert(page.innerHTML.includes('이번 달 근무 0일'));
assert(page.innerHTML.includes('계약서 보기'));
state.payrollListPeople.people.push({key:'email-hash',name:'초안직원',employee_email:'member@example.test',emp:{id:'join-id'},reasons:[]});
configs.payroll.data[0].__live.raw.employee_request_id='join-id';
renderPeopleV41(configs.payroll);
assert(!page.innerHTML.includes('data-row-person="email-hash"'));
''', tmp_path)


def test_default_present_schedule_prevents_false_zero_work(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 11, 3, tzinfo=tz)
    monkeypatch.setattr(svc, "datetime", Clock)
    install(monkeypatch, [contract()], [], confirmed=True, schedules=[
        {"employee_email": "staff@example.test", "work_date": MONTH+"-02", "kind": "work",
         "start_time": "09:00", "end_time": "10:00"}])
    assert people()[0]["reasons"] == []


def test_contract_warning_ignores_unsigned_and_other_business(monkeypatch):
    install(monkeypatch, [contract("original", contract_date="2026-11-04"),
                          contract("draft", status="draft", contract_date="2026-10-01", amends_contract_id="original"),
                          contract("other", business_id="biz-b", contract_date="2026-10-01", amends_contract_id="original")], [])
    assert people()[0]["contract_warnings"] == []


def test_db_absence_memo_excludes_same_day_pending(monkeypatch):
    install(monkeypatch, [contract()], [], confirmed=True)
    tree = ast.parse((Path(__file__).resolve().parents[2]/"app/services/yeoljeong_finance_service.py").read_text())
    function = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_db_payroll_list_attendance")
    namespace = {"_db_url": lambda: "fixture", "_month_bounds": svc._month_bounds, "Any": object}
    exec(compile(ast.Module(body=[function], type_ignores=[]), "db-list", "exec"), namespace)
    records = [
        {"employee_email": "staff@example.test", "work_date": MONTH+"-02", "status": "rejected", "memo": "결근(대표 확인)", "worked_minutes": 0},
        {"employee_email": "staff@example.test", "work_date": MONTH+"-02", "status": "pending", "memo": "", "worked_minutes": 60},
    ]
    closed = []
    class Connection:
        async def fetch(self, query, *args):
            # 실제 SELECT 투영을 재현해 memo 누락 시 회귀 테스트가 실패한다.
            columns = query.split("SELECT ", 1)[1].split(" FROM", 1)[0].split(", ")
            assert "memo" in columns
            assert "deleted_at IS NULL" in query
            assert args == ("biz-a", date(2026, 11, 1), date(2026, 11, 30), USER["tenant_id"])
            return [{key: row.get(key) for key in columns} for row in records]
        async def close(self):
            closed.append(True)
    async def connect(*args, **kwargs):
        return Connection()
    monkeypatch.setitem(sys.modules, "asyncpg", types.SimpleNamespace(connect=connect))
    monkeypatch.setattr(svc, "_db_payroll_list_attendance", namespace["_db_payroll_list_attendance"])
    assert people()[0]["reasons"] == ["이번 달 근무 0일"]
    assert closed == [True]


@pytest.mark.parametrize("status,minutes", [("approved", 0), ("pending", 60), ("rejected", 60)])
def test_only_approved_positive_minutes_count(monkeypatch, status, minutes):
    rows = [{"employee_email": "staff@example.test", "work_date": MONTH+"-02", "status": status, "worked_minutes": minutes}]
    install(monkeypatch, [contract()], rows, confirmed=True)
    assert "이번 달 근무 0일" in people()[0]["reasons"]
    assert svc._payroll_worked_rows(rows) == []


def test_positive_approved_work_allows_draft(monkeypatch):
    rows = [{"employee_email": "staff@example.test", "work_date": MONTH+"-02", "status": "approved", "worked_minutes": 60}]
    install(monkeypatch, [contract()], rows, confirmed=True)
    assert people()[0]["reasons"] == []
    assert svc._payroll_worked_rows(rows) == rows


def test_node_representative_statement_list_detail_click_and_editor_agree(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("payroll_renderer_r3", Path(__file__).with_name("test_obys_payroll_list_ux.py"))
    renderer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(renderer)
    renderer._run(r'''
const key='employee:b1:staff@x.test', identity=r=>r.__live.employee_key;
const make=(id,status,version,updated,superseded)=>mk(id,{id,status,version,updated_at:updated,superseded_by:superseded,gross_pay:status==='paid'?50000:43750,net_pay:status==='paid'?50000:43750},'함준호',{employee_key:key});
const paid=make('paid-50000','paid',1,'2026-11-01T00:00:00Z');
const confirmed=make('confirmed-43750','confirmed',9,'2026-12-04T00:00:00Z');
payrollLinkCacheV41().links[key]={status:'matched',employee:{id:'join-staff'}};
for(const rows of [[paid,confirmed],[confirmed,paid]]){
 configs.payroll.data=rows;state.payrollDetailKey='';state.payrollTab='all';
 let listed=[];const original=payrollListHtmlV41;
 payrollListHtmlV41=(items,opt)=>{listed=items;return original(items,opt)};
 renderPeopleV41(configs.payroll);payrollListHtmlV41=original;
 assert.equal(listed.filter(i=>i.key===key).length,1);
 assert.equal(listed.find(i=>i.key===key).row.__live.raw.id,'paid-50000');
 assert.equal(payrollDetailRowV41(rows,key,identity).__live.raw.id,'paid-50000');
 let clicked=null;const select=payrollSelectRowV41;
 payrollSelectRowV41=row=>{clicked=row;return select(row)};
 buttons.find(b=>b.dataset.person===key&&!b.dataset.action).onclick();
 payrollSelectRowV41=select;
 assert.equal(clicked.__live.raw.id,'paid-50000');
 assert.equal(mounts.at(-1).selectedStatementId,'paid-50000');
 assert(page.innerHTML.includes('함준호 · 급여명세 상세'));
 assert.equal(payrollDetailRowV41(rows,state.payrollDetailKey,identity),listed.find(i=>i.key===key).row);
}
const pick=rows=>payrollDetailRowV41(rows,key,identity).__live.raw.id;
assert.equal(pick([make('old','paid',99,'2026-12-04','new'),confirmed]),'confirmed-43750');
assert.equal(pick([make('v1','paid',1,'2026-12-04'),make('v2','paid',2,'2026-11-01')]),'v2');
assert.equal(pick([make('early','paid',2,'2026-11-01'),make('late','paid',2,'2026-12-04')]),'late');
for(const rows of [[make('a','paid',2,'2026-12-04'),make('b','paid',2,'2026-12-04')],[make('b','paid',2,'2026-12-04'),make('a','paid',2,'2026-12-04')]])assert.equal(pick(rows),'a');
console.log('대표 명세: 목록·상세·클릭·편집기 paid-50000 일치, 순서·상태·버전·수정시각 검증 통과');
''', tmp_path)


def test_node_editor_opens_explicit_representative_id():
    import importlib.util
    spec = importlib.util.spec_from_file_location("payroll_editor_r3", Path(__file__).with_name("test_obys_payroll_employee_link.py"))
    renderer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(renderer)
    renderer.run_dom(r'''
const d=makeHost(), employee=person('e1','staff@x.test');
const statements=[
 {id:'confirmed-43750',business_id:'b1',employee_request_id:'e1',employee_email:'staff@x.test',payroll_month:'2026-11',status:'confirmed',version:2,gross_pay:43750,net_pay:43750},
 {id:'paid-50000',business_id:'b1',employee_request_id:'e1',employee_email:'staff@x.test',payroll_month:'2026-11',status:'paid',version:1,gross_pay:50000,net_pay:50000}
];
const backend=makeApi([employee],statements);
await P.mount(d.host,{api:backend.api,businessId:'b1',month:'2026-11',canManage:true,selectedEmployeeId:'e1',selectedStatementId:'paid-50000'});
assert.equal(d.element('[data-payroll-statement]').value,'paid-50000');
assert.equal(d.form.elements.gross_pay.value,'50000');
''')
