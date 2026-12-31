"""자동 출근: 실제 JS 실행과 운영 함수의 격리 HTTP 검증(DB 쓰기 없음)."""
import ast
import asyncio
import math
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import AsyncMock

import pytest
from fastapi import APIRouter, Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[2]
OBYS = ROOT / "app/static/apps/obys"
MODULE = OBYS / "modules/attendance-auto-checkin.js"
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node 없음")
def test_auto_checkin_conditions_and_once_execution():
    script = r"""
const assert = require('assert');
const { eligible, createRunner, settingKey, attemptKey } = require(process.argv[1]);
const good = { enabled:true, permission:'granted', attempted:false, accuracy:10,
  verdict:{result:'inside',branch_id:'b1'}, state:{consent:{agreed:true},can_check_in:true,
  open_record:null,today:[],branches:[{id:'b1'},{id:'b2'}],server_time:'2026-11-30T09:00:00+09:00'} };
assert(eligible(good));
const cases = [
  {enabled:false}, {state:{...good.state,consent:{agreed:false}}}, {permission:'prompt'},
  {permission:'denied'}, {state:{...good.state,open_record:{id:'open'}}},
  {state:{...good.state,today:[{check_out_at:'done'}]}}, {state:{...good.state,can_check_in:false}},
  {accuracy:101}, {accuracy:null}, {accuracy:NaN}, {verdict:{result:'outside'}},
  {verdict:{result:'unknown'}}, {verdict:{result:'inside',branch_id:null}},
  {verdict:{result:'inside',branch_id:'foreign'}}, {attempted:true}
];
for (const c of cases) assert.strictEqual(eligible({...good,...c}),false,JSON.stringify(c));
function setup(change = {}) {
  const data = new Map([[settingKey('biz'),'1']]);
  const storage = {getItem:k=>data.get(k)||null,setItem:(k,v)=>data.set(k,v),removeItem:k=>data.delete(k)};
  const calls=[]; let positions=0, successes=0;
  const state = change.state || good.state;
  const nav={userAgent:'test',permissions:{query:async()=>({state:change.permission||'granted'})},
    geolocation:{getCurrentPosition:(ok,fail)=>{positions++; if(change.positionError) fail(new Error('denied'));
      else ok({coords:{latitude:37,longitude:127,accuracy:change.accuracy??10}});}}};
  const api=async(path,opts)=>{ calls.push({path,opts});
    if(path.endsWith('/state')) return state;
    if(path.endsWith('/geofence-check')) return change.verdict||good.verdict;
    if(change.conflict) throw Object.assign(new Error('duplicate'),{status:409});
    return {record:{check_in_at:'2026-11-30T09:00:00+09:00',branch:'중화점'}};
  };
  const args={api,storage,navigator:nav,onSuccess:()=>{successes++;}};
  if(change.disabled) storage.removeItem(settingKey('biz'));
  if(change.attempted) storage.setItem(attemptKey('biz','2026-11-30'),'1');
  return {data,calls,args,run:createRunner(args),positions:()=>positions,successes:()=>successes};
}
(async()=>{
  for(const change of [{disabled:true},{permission:'prompt'},{permission:'denied'},
    {state:{...good.state,consent:{agreed:false}}},{state:{...good.state,open_record:{}}},
    {state:{...good.state,today:[{check_out_at:'done'}]}},{state:{...good.state,can_check_in:false}},
    {attempted:true}]) {
    const t=setup(change); await t.run('biz'); assert.strictEqual(t.positions(),0);
    assert(!t.calls.some(c=>c.path.endsWith('/check-in')));
  }
  for(const change of [{accuracy:101},{verdict:{result:'outside'}},{verdict:{result:'unknown'}},
    {verdict:{result:'inside',branch_id:null}},{positionError:true}]) {
    const t=setup(change); await t.run('biz'); await createRunner(t.args)('biz');
    assert.strictEqual(t.positions(),1); assert(!t.calls.some(c=>c.path.endsWith('/check-in')));
  }
  const t=setup(); await t.run('biz'); await t.run('biz'); await createRunner(t.args)('biz');
  assert.strictEqual(t.positions(),1); assert.strictEqual(t.successes(),1);
  const punches=t.calls.filter(c=>c.path.endsWith('/check-in')); assert.strictEqual(punches.length,1);
  assert.strictEqual(JSON.parse(punches[0].opts.body).trigger,'auto_open');
  assert.strictEqual(JSON.parse(punches[0].opts.body).branch_id,'b1');
  assert(!t.calls.some(c=>c.path.includes('check-out')));
  const conflict=setup({conflict:true}); await conflict.run('biz'); await createRunner(conflict.args)('biz');
  assert.strictEqual(conflict.positions(),1); assert.strictEqual(conflict.successes(),0);
  // 위치 조회 중 설정을 끈 경우 기록 금지.
  const off=setup(); off.args.navigator.geolocation.getCurrentPosition=ok=>{
    off.args.storage.removeItem(settingKey('biz'));ok({coords:{latitude:37,longitude:127,accuracy:10}});};
  await off.run('biz'); assert(!off.calls.some(c=>c.path.endsWith('/check-in')));
  console.log('ok');
})().catch(e=>{console.error(e);process.exit(1)});
"""
    result = subprocess.run([NODE, "-e", script, str(MODULE)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


class _Client:
    # ASGI transport로 직접 호출: 샌드박스의 별도 TestClient 스레드/소켓 불필요.
    def __init__(self, app):
        self.app = app

    def post(self, path, **kwargs):
        async def request():
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as client:
                return await client.post(path, **kwargs)
        return asyncio.run(request())


@pytest.fixture
def geofence_api():
    # 큰 라우터의 외부 서비스 import 없이 실제 모델·판정·엔드포인트 정의를 그대로 실행.
    source = ast.parse((ROOT / "app/api/obys_workspaces.py").read_text())
    names = {"AttendanceClockIn", "haversine_m", "geofence_radius_m", "judge_geofence",
             "auto_checkin_geofence", "attendance_geofence_check", "attendance_check_out"}
    nodes = [node for node in source.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
             and node.name in names]
    async def user():
        return {"email": "staff@example.com"}
    db = SimpleNamespace(fetch=AsyncMock(return_value=[{
        "id": "b1", "name": "중화점", "latitude": 37, "longitude": 127}]), close=AsyncMock())
    consent = AsyncMock(return_value={"agreed": True})
    scope = dict(Any=Any, Literal=Literal, BaseModel=BaseModel, Field=Field, math=math,
                 router=APIRouter(), Depends=Depends, get_current_user=user,
                 _clock_identity=lambda u: None, _clock_business=AsyncMock(),
                 _clock_consent=consent, upload_svc=SimpleNamespace(_connect=AsyncMock(return_value=db)),
                 _BRANCH_GEOFENCE_SQL="branch-read", GEOFENCE_DEFAULT_RADIUS_M=50,
                 GEOFENCE_MAX_RADIUS_M=50, _EARTH_RADIUS_M=6371008.8)
    from fastapi import HTTPException
    scope["HTTPException"] = HTTPException
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "production-geofence", "exec"), scope)
    app = FastAPI()
    app.include_router(scope["router"])
    return _Client(app), db, consent, scope


@pytest.mark.parametrize(("latitude", "accuracy", "expected"), [
    (37, 10, "inside"), (37.01, 10, "outside"), (37, 101, "unknown"), (37, None, "unknown")])
def test_readonly_geofence_endpoint(geofence_api, latitude, accuracy, expected):
    client, db, _, _ = geofence_api
    response = client.post("/biz/attendance/geofence-check", json={
        "location_consent": True, "latitude": latitude, "longitude": 127, "accuracy_m": accuracy})
    assert response.status_code == 200
    assert response.json() == {"result": expected, "branch_id": "b1" if expected == "inside" else None}
    db.close.assert_awaited_once()
    # DB mock는 fetch/close만 제공: 위치·감사·근태 쓰기를 시도하면 테스트 실패.


def test_consent_and_ambiguous_branches(geofence_api):
    client, db, consent, _ = geofence_api
    body = {"location_consent": True, "latitude": 37, "longitude": 127, "accuracy_m": 10}
    consent.return_value = {"agreed": False}
    assert client.post("/biz/attendance/geofence-check", json=body).json()["result"] == "unknown"
    consent.return_value = {"agreed": True}
    db.fetch.return_value.append({"id": "b2", "latitude": 37, "longitude": 127})
    assert client.post("/biz/attendance/geofence-check", json=body).json()["branch_id"] is None
    db.fetch.return_value[1]["latitude"] = 38
    assert client.post("/biz/attendance/geofence-check", json=body).json() == {"result": "inside", "branch_id": "b1"}


def test_clock_payload_accepts_auto_trigger(geofence_api):
    _, _, _, scope = geofence_api
    assert scope["AttendanceClockIn"](trigger="auto_open").trigger == "auto_open"


def test_load_ui_and_no_tracking():
    js = MODULE.read_text()
    clock = (OBYS / "clock.html").read_text()
    employee = (OBYS / "employee.html").read_text()
    index = (OBYS / "index.html").read_text()
    assert 'if (shouldOpenEmployeeApp(session))' in index
    assert 'attendance-auto-checkin.js?v=20261223-r1' in clock
    assert 'attendance-auto-checkin.js?v=20261223-r1' in employee
    assert 'autoCheckin.setAttribute("data-employee-auto", "")' in employee
    assert '다음부터 앱을 열면 자동으로 출퇴근 기록' in clock
    assert '출근: 매장 안에서 앱을 열 때 / 퇴근: 근무 종료 시각이 지난 뒤 앱을 열 때. 앱을 열지 않으면 기록되지 않습니다.' in clock
    assert 'if (!consentAgreed()) localStorage.removeItem(autoKey)' in clock
    assert 'type="checkbox"' in clock and 'id="autoCheckinSettings" class="panel" hidden' in clock
    assert 'watchPosition' not in js + clock
    assert 'setInterval' not in js and 'visibilitychange' not in js
    assert 'clock.html#attendanceCorrections' in js
    assert 'timeZone: "Asia/Seoul"' in js


@pytest.fixture
def checkin_api(geofence_api):
    from contextlib import asynccontextmanager
    from datetime import datetime, time
    from zoneinfo import ZoneInfo

    from app.api import obys_workspaces as api

    _, db, consent, scope = geofence_api
    branches = db.fetch.return_value
    history = []

    async def fetch(sql, *args):
        if sql == "branch-read":
            return branches
        return history if "FROM yeoljeong_attendance_records" in sql else []

    @asynccontextmanager
    async def transaction():
        yield

    db.fetch.side_effect = fetch
    db.transaction = transaction
    db.fetchval = AsyncMock(return_value=None)
    db.fetchrow = AsyncMock(return_value={"id": "record"})
    verdict = scope["judge_geofence"](consent=True, latitude=37, longitude=127, accuracy_m=10, branch=branches[0])
    scope.update(
        _clock_identity=lambda u: {"email": u["email"], "masked": "s***@example.com", "name": "직원"},
        _clock_business=AsyncMock(return_value={"id": "biz", "name": "가게"}),
        _clock_employee_name=AsyncMock(return_value="직원"),
        _clock_now=lambda: datetime(2026, 11, 30, 9, tzinfo=ZoneInfo("Asia/Seoul")), time=time,
        run_in_threadpool=AsyncMock(return_value=True), finance_svc=SimpleNamespace(attendance_employee_allowed=None),
        _clock_lock=AsyncMock(), _clock_judge=AsyncMock(return_value=(branches[0], "consented", verdict)),
        _clock_context=api._clock_context, _clock_pending_past=api._clock_pending_past,
        clock_missed_checkout=api.clock_missed_checkout,
        assert_month_open=AsyncMock(),
        _attendance_audit=AsyncMock(), ATTENDANCE_CLOCK_COLUMNS="test-columns",
        _clock_response=lambda business, row, verdict: {"record": row},
        asyncpg=SimpleNamespace(UniqueViolationError=type("UniqueViolationError", (Exception,), {})),
    )
    scope["upload_svc"]._actor = lambda u: u["email"]
    scope["upload_svc"]._tenant = lambda u: "tenant"
    source = ast.parse((ROOT / "app/api/obys_workspaces.py").read_text())
    nodes = [n for n in source.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
             and n.name in {"attendance_check_in", "_clock_memo", "_clock_audit"}]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "production-checkin", "exec"), scope)
    app = FastAPI()
    app.include_router(scope["router"])
    return _Client(app), db, consent, scope, history


def _auto_body(**changes):
    return {"trigger": "auto_open", "location_consent": True, "branch_id": "b1",
            "latitude": 37, "longitude": 127, "accuracy_m": 10, **changes}


def test_auto_record_memo_and_audit(checkin_api):
    client, db, _, scope, _ = checkin_api
    assert client.post("/biz/attendance/check-in", json=_auto_body()).status_code == 201
    assert "auto_open" in db.fetchrow.call_args.args[9]
    assert scope["_attendance_audit"].call_args.args[-1]["trigger"] == "auto_open"
    scope["_clock_lock"].assert_awaited_once()


def test_checkin_saves_approved_roster_name(checkin_api):
    from app.api import obys_workspaces as api

    client, db, _, scope, _ = checkin_api
    scope["_clock_employee_name"] = api._clock_employee_name
    db.fetchrow.side_effect = [{"employee_name": "김영주"}, {"id": "record"}]
    assert client.post("/biz/attendance/check-in", json=_auto_body()).status_code == 201
    assert db.fetchrow.await_args_list[0].args[0] == api.ABSENCE_EMPLOYEE_ROSTER_SQL
    assert "김영주" in db.fetchrow.await_args_list[1].args


@pytest.mark.parametrize("changes", [
    {"latitude": 38}, {"accuracy_m": 101}, {"branch_id": "foreign"}, {"location_consent": False}])
def test_auto_server_rejects_invalid_location(checkin_api, changes):
    client, db, _, _, _ = checkin_api
    assert client.post("/biz/attendance/check-in", json=_auto_body(**changes)).status_code == 409
    db.fetchrow.assert_not_awaited()


def test_auto_server_rejects_withdrawn_consent(checkin_api):
    client, db, consent, _, _ = checkin_api
    consent.return_value = {"agreed": False}
    assert client.post("/biz/attendance/check-in", json=_auto_body()).status_code == 409
    db.fetchrow.assert_not_awaited()


@pytest.mark.parametrize("hours_ago,closed", [(2, True), (10, False)])
def test_auto_server_rejects_completed_today_or_existing_open(checkin_api, hours_ago, closed):
    from datetime import timedelta

    client, db, _, scope, history = checkin_api
    now = scope["_clock_now"]()
    check_in = now - timedelta(hours=hours_ago)
    history.append({"id": "existing", "source": "pwa", "work_date": check_in.date(),
                    "check_in_at": check_in, "check_out_at": now if closed else None})
    assert client.post("/biz/attendance/check-in", json=_auto_body()).status_code == 409
    db.fetchrow.assert_not_awaited()


@pytest.mark.skipif(NODE is None, reason="node 없음")
def test_auto_failure_callback_and_notice():
    script = r"""
const assert = require('node:assert/strict');
const { createRunner, errorNotice, settingKey } = require(process.argv[1]);
const docs = new Map();
const element = () => ({style:{}, children:[], setAttribute(k,v){this[k]=v;},
  appendChild(child){this.children.push(child);}, remove(){docs.delete(this.id);}});
const main = {prepend(node){docs.set(node.id,node);}};
const document = {createElement:element, createTextNode:text=>({textContent:text}),
  getElementById:id=>docs.get(id), querySelector:()=>main};
async function check(checkout, failure, stage, permission='granted') {
  const state = {consent:{agreed:true},today:[],can_check_in:true,branches:[{id:'b1'}],
    server_time:'2026-12-23T18:00:00+09:00',
    open_record:checkout?{check_in_at:'2026-12-23T09:00:00+09:00'}:null};
  const store = new Map([[settingKey('biz'),'1']]);
  const storage = {getItem:k=>store.get(k),setItem:(k,v)=>store.set(k,v),removeItem:k=>store.delete(k)};
  const calls=[], errors=[];
  const api = async path => {
    calls.push(path);
    if(path.endsWith(stage)) throw failure;
    return {result:'inside',branch_id:'b1',auto_checkout_reason:'schedule_end'};
  };
  const navigator = {permissions:{query:async()=>({state:permission})},geolocation:{
    getCurrentPosition(ok,reject){
      if(stage==='position') reject(failure);
      else ok({coords:{latitude:37,longitude:127,accuracy:10}});
    }}};
  const run = createRunner({api,storage,navigator,onError:(error,context)=>{
    errors.push({error,context}); errorNotice(document,context.checkout);
  }});
  await run('biz',state); await run('biz',state);
  const punch = '/check-'+(checkout?'out':'in');
  assert.equal(calls.filter(path=>path.endsWith(punch)).length,stage===punch && permission==='granted'?1:0);
  if(failure.status===409 || permission!=='granted') {
    assert.deepEqual(errors,[]);assert(!docs.has('autoCheckinError'));return;
  }
  assert.deepEqual(errors,[{error:failure,context:{checkout}}]);
  const notice = docs.get('autoCheckinError');
  assert.equal(notice.role,'status');
  assert(notice.children[0].textContent.includes(checkout?'직접 퇴근':'직접 출근'));
  assert.equal(notice.children[1].href,'/static/apps/obys/clock.html#attendanceCorrections');
  assert.equal(notice.children[1].textContent,'정정·신규 근무 신청하기');
  notice.remove();
}
(async()=>{
  for(const checkout of [false,true]) {
    const punch = '/check-'+(checkout?'out':'in');
    await check(checkout,Object.assign(new Error('internal'),{status:500}),punch);
    await check(checkout,new TypeError('lost response'),punch);
    await check(checkout,new TypeError('network failure'),'/geofence-check');
    await check(checkout,new Error('location timeout'),'position');
    await check(checkout,Object.assign(new Error('conflict'),{status:409}),punch);
    await check(checkout,new Error('disabled'),'position','prompt');
  }
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
    result = subprocess.run([NODE, "-e", script, str(MODULE)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(NODE is None, reason="node 없음")
@pytest.mark.parametrize("auto_fails", [False, True])
def test_clock_auto_result_restores_buttons_and_withdrawal_disables_setting(auto_fails):
    script = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const elements=new Map(),calls=[];
function el(id){ if(!elements.has(id)) elements.set(id,{id,hidden:true,disabled:false,value:'',
  textContent:'',innerHTML:'',style:{setProperty(){}},classList:{toggle(){}},addEventListener(n,f){this[n]=f;},
  remove(){elements.delete(id);},after(){},setAttribute(){},appendChild(){},prepend(node){elements.set(node.id,node);}});
  return elements.get(id); }
const document={cookie:'',getElementById:el,body:el('body'),querySelector:()=>el('main'),
  createTextNode:text=>({textContent:text}),createElement:()=>({style:{},setAttribute(){},appendChild(){},querySelector:()=>({}),
    remove(){elements.delete(this.id);}})};
const data=new Map([['aads_token','token'],['obys_auto_checkin:biz','1']]);
const autoFails=process.argv[3]==='1';
const storage={getItem:k=>data.get(k)||null,setItem:(k,v)=>data.set(k,v),removeItem:k=>data.delete(k)};
let opened=false,agreed=true,positions=0;
const record={check_in_at:'2026-11-30T09:00:00+09:00',branch:'중화점'};
const fetch=async(path,opts)=>{calls.push(path);let out;
  if(path.endsWith('/businesses'))out={businesses:[{id:'biz',name:'가게'}]};
  else if(path.endsWith('/clock/state'))out={business:{id:'biz',name:'가게'},employee:{name:'직원'},
    consent:{agreed},server_time:'2026-11-30T09:00:00+09:00',branches:[{id:'b1'}],today:[],open_record:opened?record:null};
  else if(path.endsWith('/geofence-check'))out={result:'inside',branch_id:'b1'};
  else if(path.endsWith('/check-in')){
    if(autoFails)return {ok:false,status:500,json:async()=>({detail:'서버 오류'})};
    opened=true;out={business:{id:'biz'},record};
  }
  else if(path.endsWith('/consent')){agreed=JSON.parse(opts.body).agree;out={consent:{agreed}};}
  else throw Error(path);
  return {ok:true,status:200,json:async()=>out};
};
const navigator={onLine:true,userAgent:'test',permissions:{query:async()=>({state:'granted'})},
  geolocation:{getCurrentPosition(ok){positions++;ok({coords:{latitude:37,longitude:127,accuracy:10}});}}};
const window={document,localStorage:storage,navigator,location:{},addEventListener(){},
  scrollTo(){}};
const context={window,document,navigator,localStorage:storage,fetch,Date,Promise,Error,console,
  AbortController,encodeURIComponent,decodeURIComponent,setTimeout,clearTimeout,
  setInterval:()=>1,clearInterval(){},matchMedia:()=>({matches:true}),confirm:()=>true};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1],'utf8'),context);
vm.runInContext(fs.readFileSync(require('path').join(require('path').dirname(process.argv[1]),'clock-records.js'),'utf8'),context);
const html=fs.readFileSync(process.argv[2],'utf8');
vm.runInContext(html.match(/<script>([\s\S]*?)<\/script>/)[1],context);
(async()=>{
  for(let i=0;i<30;i++)await new Promise(r=>setImmediate(r));
  assert.equal(positions,1);assert.equal(calls.filter(p=>p.endsWith('/check-in')).length,1);
  assert.equal(el('clockBtn').textContent,autoFails?'출근하기':'퇴근하기');
  assert.equal(el('clockBtn').disabled,false);assert.equal(el('manualClockBtn').disabled,false);
  assert(elements.has(autoFails?'autoCheckinError':'autoCheckinResult'));
  await el('refreshBtn').click();assert.equal(positions,1);
  assert(!elements.has('autoCheckinError'));
  await el('consentToggleBtn').click();
  for(let i=0;i<10;i++)await new Promise(r=>setImmediate(r));
  assert.equal(data.has('obys_auto_checkin:biz'),false);assert.equal(el('autoCheckinSettings').hidden,true);
  console.log('ok');
})().catch(e=>{console.error(e);process.exit(1)});
"""
    result = subprocess.run([NODE, "-e", script, str(MODULE), str(OBYS / "clock.html"), str(int(auto_fails))],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
