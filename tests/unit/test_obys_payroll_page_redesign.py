"""급여 현황의 근태 연결, 명세 선택과 상태별 행동을 검증한다."""

from tests.unit.test_obys_payroll_employee_link import run_dom
from tests.unit.test_obys_payroll_list_ux import _run


def test_list_attendance_click_mounts_only_the_selected_employee_store_and_month(tmp_path):
    _run(r"""
const calls=[], calendars=[];
const host=document.getElementById("payrollCalendar");
host.isConnected=true;
state.payrollListPeople={business:'b1',month:'2026-11',people:[
  {key:'k1',name:'선택 직원',branch:'본점',emp:{id:'e1',email:'selected@example.test'}},
  {key:'k2',name:'다른 직원',branch:'강남점',emp:{id:'e2',email:'other@example.test'}},
]};
window.ObysAttendanceMonthClose={mount(element,options){calendars.push({element,options});}};
globalThis.workspaceApi=async path=>{
  calls.push(path);
  if(path.includes('/records?'))return {records:[
    {id:'ok',employee_key:'k1',raw:{work_date:'2026-11-01',status:'approved',worked_minutes:480,branch:'본점'}},
    {id:'wrong-employee',employee_key:'k2',raw:{work_date:'2026-11-01',branch:'본점'}},
    {id:'wrong-branch',employee_key:'k1',raw:{work_date:'2026-11-01',branch:'강남점'}},
    {id:'wrong-month',employee_key:'k1',raw:{work_date:'2026-12-01',branch:'본점'}},
  ]};
  return {schedules:[{employee_key:'k1',work_date:'2026-11-01',branch:'본점'}]};
};
renderPeopleV41(configs.payroll);
assert.match(page.innerHTML,/min-height:44px" data-person="k1" data-action="calendar">근태/);
buttons.find(b=>b.dataset.person==='k1'&&b.dataset.action==='calendar').onclick();
await new Promise(resolve=>setImmediate(resolve));
assert.equal(calendars.length,1);
const {element,options}=calendars[0];
assert.equal(element,host);
assert.equal(options.email,'selected@example.test');
assert.equal(options.businessId,'b1');
assert.equal(options.month,'2026-11');
assert.equal(options.readOnly,true);
assert.deepEqual(options.records.map(r=>r.id),['ok']);
assert.equal(options.schedules.length,1);
assert.equal(calls.length,2);
for(const path of calls){
  const url=new URL(path,'https://example.test');
  assert.match(url.pathname,/^\/b1\/attendance\/(records|schedules)$/);
  assert.equal(url.searchParams.get('employee_email'),'selected@example.test');
  assert.equal(url.searchParams.get('from'),'2026-11-01');
  assert.equal(url.searchParams.get('to'),'2026-11-30');
}
assert(!page.innerHTML.includes('selected@example.test'));
""", tmp_path)


def test_editor_fields_empty_state_actions_and_confirmation():
    out = run_dom(r"""
const employees=[person('e1','one@example.test'),person('e2','two@example.test')];
const draft={id:'draft-one',business_id:'b1',employee_request_id:'e1',employee_email:'one@example.test',
  payroll_month:'2026-11',status:'draft',gross_pay:10000,taxable_pay:10000,net_pay:9000,
  non_tax_meal_allowance:0,tax_withholding:1000,insurance_deduction:0,other_deduction:0,
  totals:{total_deductions:1000}};
let row=draft, confirmation='';
const dom=makeHost();
const primary=dom.element('[data-payroll-primary]'),secondary=dom.element('[data-payroll-secondary]');
primary.children=[];secondary.children=[];
for(const parent of [primary,secondary])parent.append=button=>{
  for(const node of [primary,secondary])node.children=node.children.filter(child=>child!==button);
  parent.children.push(button);
};
for(const name of ACTIONS){
  const button=dom.element('[data-payroll-action="'+name+'"]');
  button.classList={toggle(_name,value){button.primary=value;}};
}
const api=async path=>{
  if(path.startsWith('/employees/approved'))return {employees};
  if(path.startsWith('/payroll?'))return {statements:[row,{...draft,id:'foreign',employee_email:'two@example.test',employee_request_id:'other-store'}]};
  if(path.startsWith('/payroll/defaults'))return {source_contract_id:'c2',contract_type:'freelancer',fee_basis:'monthly'};
  if(path.endsWith('/confirm')){row={...row,status:'confirmed'};return {statement:row};}
  throw Error(path);
};
global.confirm=text=>{confirmation=text;return true;};
const mount=(selectedEmployeeId,selectedStatementId)=>P.mount(dom.host,{api,canManage:true,businessId:'b1',month:'2026-11',selectedEmployeeId,selectedStatementId});
const id=await mount('e1','draft-one');
const draftFirst=primary.children[0].dataset.payrollAction;
const draftPrimary=primary.children[0].primary;
const gross=dom.form.elements.gross_pay.value;
dom.element('[data-payroll-action="confirm"]').onclick();
await settle();
const confirmedOrder=primary.children.map(button=>button.dataset.payrollAction);
row={...row,status:'paid'};
await mount('e1');
const paidFirst=primary.children[0].dataset.payrollAction;
await mount('e2','foreign');
await settle();
console.log(JSON.stringify({id,gross,draftFirst,draftPrimary,confirmation,confirmedOrder,paidFirst,
  empty:dom.element('[data-payroll-state]').textContent,formHidden:dom.form.hidden,
  missingActions:primary.children.map(button=>button.dataset.payrollAction),
  foreignInPicker:dom.element('[data-payroll-statement]').innerHTML.includes('foreign')}));
""")
    assert out["id"] == "draft-one" and out["gross"] == "10000"
    assert out["draftFirst"] == "confirm" and out["draftPrimary"]
    assert "총지급 10,000원 · 공제 1,000원 · 실수령 9,000원" in out["confirmation"]
    assert out["confirmedOrder"] == ["pay", "deliver"]
    assert out["paidFirst"] == "pdf"
    assert out["empty"] == "이번 달 명세 없음" and out["formHidden"]
    assert out["missingActions"] == ["settlement"] and not out["foreignInPicker"]


def test_roster_does_not_attach_statement_with_wrong_request_id(tmp_path):
    _run(r"""
configs.payroll.data=[mk('bad',{status:'draft',branch:'본점',employee_request_id:'other-store'},'미연결 명세',{employee_key:'same-hash'})];
state.payrollListPeople={business:'b1',month:'2026-11',people:[
  {key:'same-hash',name:'본점 직원',branch:'본점',emp:{id:'correct-id',email:'staff@example.test'}},
]};
let listed=[];
const original=payrollListHtmlV41;
payrollListHtmlV41=(items,opt)=>{listed=items;return original(items,opt)};
renderPeopleV41(configs.payroll);
assert.equal(listed.length,2);
const person=listed.find(row=>row.name==='본점 직원');
assert.equal(person.status,'none');assert.equal(person.row,null);
assert.equal(listed.find(row=>row.status==='draft').emp,undefined);
""", tmp_path)


def test_list_confirm_targets_the_statement_selected_by_the_editor(tmp_path):
    _run(r"""
let clicks=0, activeId='other-statement';
const editor=document.getElementById('payrollEditor');
editor.isConnected=true;
editor.querySelector=()=>({disabled:false,focus(){},click(){clicks++;}});
window.ObysPayrollAdmin.mount=async()=>activeId;
renderPeopleV41(configs.payroll);
const confirmRow=()=>buttons.find(b=>b.dataset.person==='record:p1'&&b.dataset.action==='confirm').onclick();
const flush=()=>new Promise(resolve=>setImmediate(resolve));
confirmRow();
await flush();
assert.equal(clicks,0);
activeId='p1';
confirmRow();
await flush();
assert.equal(clicks,1);
""", tmp_path)


def test_estimate_refresh_throttles_and_preserves_open_form(tmp_path):
    _run(r"""
const roster=state.payrollListPeople={business:'b1',month:'2026-11',current:'2026-11',loadedAt:Date.now(),people:[]};
payrollRefreshV41('visible');payrollRefreshV41('button');payrollRefreshV41('menu');
assert.equal(loads,0);
roster.loadedAt-=61000;payrollRefreshV41('visible');assert.equal(loads,1);
const input={value:'12345'};
document.querySelector=()=>input;
payrollRefreshV41('button');payrollRefreshV41('visible');
assert.equal(loads,1);assert.equal(input.value,'12345');assert(state.payrollRefreshDeferred);
document.querySelector=()=>null;
renderPeopleV41(configs.payroll);elements.payrollBack.onclick();assert.equal(loads,2);
state.liveError='<조회 실패>';renderPeopleV41(configs.payroll);
assert(page.innerHTML.includes('&lt;조회 실패&gt;')&&page.innerHTML.includes('다시 조회'));
""", tmp_path)


def test_bulk_transfer_preview_uses_only_server_totals(tmp_path):
    from tests.unit.test_obys_payroll_list_ux import _lines

    bulk = _lines(("function openPayrollBulkTransferV41(",))
    _run(bulk + r"""
state.businesses=[{id:'b1',name:'합성 사업장'}];
state.payrollListPeople={summary:{net_expected:98765},people:[{estimate:{net_expected:98765}}]};
const nodes={};
const field=k=>nodes[k]||(nodes[k]={querySelector:field,value:'',checked:false,replaceChildren(){},addEventListener(){}});
field('[name=business]').value='b1';field('[name=month]').value='2026-11';
const dialog={querySelector:field,setAttribute(){},addEventListener(){},showModal(){this.open=true}};
document.createElement=()=>dialog;document.body={append(){}};
let request;
financeApiV41=async(path,opt)=>{request={path,opt};return {verified:true,count:1,total_amount:23456,included:[],excluded:[]}};
openPayrollBulkTransferV41('2026-11');await new Promise(resolve=>setImmediate(resolve));
assert.equal(request.path,'/payroll/bulk-transfer/preview?business_id=b1&month=2026-11&include_draft=false');
assert(!request.opt.body);assert(field('[data-transfer-preview]').innerHTML.includes('23,456원'));
assert(!field('[data-transfer-preview]').innerHTML.includes('98,765원'));
""", tmp_path)
