"""앱 열기 자동 퇴근: 실제 JS 및 잠금 내 서버 재검증."""
import ast
import asyncio
import importlib.util
import subprocess
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI

from tests.unit.test_obys_attendance_auto_checkin import (
    MODULE, NODE, ROOT, _Client, _auto_body, geofence_api,
)
import tests.unit.test_obys_attendance_auto_checkin as _checkin_m
checkin_api = _checkin_m.checkin_api
_spec = importlib.util.spec_from_file_location("checkout_attendance_default", ROOT / "app/services/obys_attendance_default.py")
attendance_default = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(attendance_default)


@pytest.mark.skipif(NODE is None, reason="node 없음")
def test_checkout_runner_conditions_once_and_banner():
    script = r"""
const assert=require('assert');
const {checkoutEligible:eligible,createRunner,settingKey,checkoutAttemptKey,banner}=require(process.argv[1]);
const state={consent:{agreed:true},server_time:'2026-11-30T18:00:00+09:00',today:[],
  open_record:{check_in_at:'2026-11-30T09:00:00+09:00'}};
const good={enabled:true,state,permission:'granted',attempted:false,accuracy:10,
  verdict:{result:'outside',auto_checkout_reason:'schedule_end'}};
assert(eligible(good));
assert(eligible({...good,verdict:{result:'inside',auto_checkout_reason:'schedule_end'}}));
assert(!eligible({...good,verdict:{result:'outside',auto_checkout_reason:'outside'}}));
assert(!eligible({...good,verdict:{result:'outside',auto_checkout_reason:null}}));
const cases=[{enabled:false},{permission:'prompt'},{permission:'denied'},{attempted:true},
  {state:{...state,consent:{agreed:false}}},{state:{...state,open_record:null}},
  {state:{...state,open_record:{check_in_at:'2026-11-30T17:31:00+09:00'}}},
  {state:{...state,today:[{check_out_at:'done'}]}},{accuracy:101},{accuracy:null},
  {accuracy:NaN},{verdict:{result:'unknown',auto_checkout_reason:'schedule_end'}},
  {verdict:{result:'inside',auto_checkout_reason:null}},
  {verdict:{result:'inside'}},{verdict:{result:'outside',auto_checkout_reason:'outside'}}];
for(const c of cases)assert(!eligible({...good,...c}),JSON.stringify(c));
async function run(change={}) {
  const data=new Map([[settingKey('biz'),'1']]);
  const storage={getItem:k=>data.get(k),setItem:(k,v)=>data.set(k,v),removeItem:k=>data.delete(k)};
  if(change.enabled===false)data.clear();
  if(change.attempted)data.set(checkoutAttemptKey('biz','2026-11-30'),'1');
  let positions=0,success=0;const calls=[];
  const api=async(path,opts)=>{calls.push(path);
    if(path.endsWith('geofence-check')) return change.verdict||good.verdict;
    assert(path.endsWith('check-out'));assert.equal(JSON.parse(opts.body).trigger,'auto_open');
    if(change.conflict)throw Error('409');return {};
  };
  const navigator={permissions:{query:async()=>({state:change.permission||'granted'})},
    geolocation:{getCurrentPosition(ok){positions++;ok({coords:{latitude:37,longitude:127,
      accuracy:Object.hasOwn(change,'accuracy')?change.accuracy:10}});}}};
  const args={api,storage,navigator,onSuccess:()=>success++};
  await createRunner(args)('biz',change.state||state);
  await createRunner(args)('biz',change.state||state);
  return {positions,success,calls};
}
(async()=>{
  for(const c of cases){const t=await run(c);assert.equal(t.success,0);assert(!t.calls.some(p=>p.endsWith('check-out')));}
  for(const verdict of [good.verdict,{result:'inside',auto_checkout_reason:'schedule_end'}]){
    const t=await run({verdict});assert.equal(t.success,1);assert.equal(t.positions,1);
    assert.equal(t.calls.filter(p=>p.endsWith('check-out')).length,1);
  }
  {
    const data=new Map([[settingKey('biz'),'1']]);let ended=false,punches=0;
    const args={storage:{getItem:k=>data.get(k),setItem:(k,v)=>data.set(k,v)},
      navigator:{permissions:{query:async()=>({state:'granted'})},
        geolocation:{getCurrentPosition:ok=>ok({coords:{latitude:37,longitude:127,accuracy:10}})}},
      api:async path=>path.endsWith('geofence-check')?
        {result:'inside',auto_checkout_reason:ended?'schedule_end':null}:(punches++,{})};
    await createRunner(args)('biz',state);assert(!data.has(checkoutAttemptKey('biz','2026-11-30')));
    ended=true;await createRunner(args)('biz',state);assert.equal(punches,1);
  }
  {
    let notices=0,punches=0;const data=new Map([[settingKey('biz'),'1']]);
    const args={storage:{getItem:k=>data.get(k),setItem:(k,v)=>data.set(k,v)},
      navigator:{permissions:{query:async()=>({state:'granted'})},
        geolocation:{getCurrentPosition:ok=>ok({coords:{latitude:37,longitude:127,accuracy:10}})}},
      onOutside:()=>notices++,
      api:async path=>path.endsWith('geofence-check')?{result:'outside',auto_checkout_reason:null}:(punches++,{})};
    await createRunner(args)('biz',state);
    assert.equal(notices,1);assert.equal(punches,0);
  }
  const t=await run({conflict:true});assert.equal(t.positions,1);assert.equal(t.success,0);
  let text='';const section={style:{},setAttribute(){},appendChild(n){text+=n.textContent||'';}};
  const doc={createElement:tag=>tag==='section'?section:{},createTextNode:t=>({textContent:t}),
    querySelector:()=>({prepend(){}})};
  banner({record:{check_out_at:'2026-11-30T18:00:00+09:00',branch:'중화점'}},doc);
  assert(text.includes('자동 퇴근 기록됨 · 18:00 · 중화점'));assert(text.includes('정정 신청'));
  console.log('ok');
})().catch(e=>{console.error(e);process.exit(1)});
"""
    result = subprocess.run([NODE, "-e", script, str(MODULE)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "watchPosition" not in MODULE.read_text()
    assert "setInterval" not in MODULE.read_text()


@pytest.fixture
def checkout_api(checkin_api):
    _, db, consent, scope, _ = checkin_api
    now = datetime(2026, 11, 30, 18, tzinfo=ZoneInfo("Asia/Seoul"))
    record = {"id": "open", "employee_email": "staff@example.com", "branch": "중화점",
              "check_in_at": now - timedelta(hours=9), "work_date": now.date(),
              "start_at": time(9), "break_minutes": 0, "geofence_result": "inside",
              "status": "pending", "memo": ""}
    schedule = {"work_date": now.date(), "kind": "work", "start_time": time(9), "end_time": time(18)}
    async def fetchrow(sql, *args):
        if sql == "schedule-read":
            return schedule or None
        if sql.lstrip().startswith("UPDATE"):
            columns = sql.split("RETURNING ", 1)[1].strip().split(",")
            return {key: value for key, value in {**record, "check_out_at": now}.items() if key in columns}
        assert sql.lstrip().startswith("SELECT ") and " FROM yeoljeong_attendance_records" in sql
        columns = sql.split("SELECT ", 1)[1].split(" FROM ", 1)[0].split(",")
        return {key: value for key, value in record.items() if key in columns} if record else None
    db.fetchrow.side_effect = fetchrow
    db.fetchval.return_value = None
    verdict = scope["_clock_judge"].return_value[2]
    verdict["result"] = "outside"
    scope.update(assert_month_open=AsyncMock(), datetime=datetime, timedelta=timedelta, attendance_default=attendance_default,
                 ABSENCE_SCHEDULE_DAY_SQL="schedule-read", CLOCK_OPEN_WINDOW=timedelta(hours=24),
                 _clock_now=lambda: now, attendance_worked_minutes=lambda *a: 540,
                 attendance_night_minutes=lambda *a: 0, combined_geofence=lambda *a: "outside",
                 _recompute_attendance_week=AsyncMock())
    tree = ast.parse((ROOT / "app/api/obys_workspaces.py").read_text())
    constants = {"ATTENDANCE_COLUMNS", "ATTENDANCE_CLOCK_COLUMNS", "_CLOCK_PRIVATE_KEYS"}
    assignments = [n for n in tree.body if isinstance(n, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id in constants for t in n.targets)]
    exec(compile(ast.Module(body=assignments, type_ignores=[]), "production-columns", "exec"), scope)
    scope.update(date=date, UUID=UUID, Decimal=Decimal)
    names = {"_auto_checkout_reason", "_clock_open_record", "attendance_check_out", "attendance_geofence_check",
             "_json_value", "_clock_view", "_clock_response"}
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    # 기존 라우터의 구 정의 대신 현재 운영 함수를 HTTP로 실행한다.
    from fastapi import APIRouter
    scope["router"] = APIRouter()
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "production-checkout", "exec"), scope)
    app = FastAPI()
    app.include_router(scope["router"])
    return _Client(app), db, consent, scope, record, schedule, verdict


def test_open_record_selects_private_email_separately(checkout_api):
    client, db, _, scope, _, _, _ = checkout_api
    assert "employee_email" not in scope["ATTENDANCE_CLOCK_COLUMNS"].split(",")
    response = client.post("/biz/attendance/geofence-check", json=_auto_body(action="check_out"))
    assert response.status_code == 200
    sql = db.fetchrow.await_args_list[0].args[0]
    assert sql.split("SELECT ", 1)[1].split(" FROM ", 1)[0].split(",") == [
        "employee_email", *scope["ATTENDANCE_CLOCK_COLUMNS"].split(",")]
    assert "employee_email" not in response.json()


def test_auto_checkout_response_hides_email(checkout_api):
    client, _, _, _, _, _, _ = checkout_api
    response = client.post("/biz/attendance/check-out", json=_auto_body())
    assert response.status_code == 200
    assert "employee_email" not in response.json()["record"]


@pytest.mark.parametrize("record_email", [None, "STAFF@EXAMPLE.COM"])
def test_auto_checkout_reason_uses_normalized_email(checkout_api, record_email):
    _, db, _, scope, record, _, verdict = checkout_api
    projected = {key: value for key, value in record.items()
                 if key in scope["ATTENDANCE_CLOCK_COLUMNS"].split(",")}
    if record_email:
        projected["employee_email"] = record_email
    result = asyncio.run(scope["_auto_checkout_reason"](
        db, "biz", {"email": "STAFF@EXAMPLE.COM"}, projected, verdict, scope["_clock_now"]()))
    assert result == "schedule_end"
    assert db.fetchval.await_args.args[2] == "staff@example.com"
    assert db.fetchrow.await_args.args[2] == "staff@example.com"


@pytest.mark.parametrize("result", ["outside", "inside"])
def test_auto_checkout_records_and_audits(checkout_api, result):
    reason = "schedule_end"
    client, db, _, scope, _, _, verdict = checkout_api
    verdict["result"] = result
    response = client.post("/biz/attendance/check-out", json=_auto_body())
    assert response.status_code == 200
    scope["_clock_lock"].assert_awaited_once()
    audit = scope["_attendance_audit"].call_args.args[-1]
    assert audit["trigger"] == "auto_open"
    assert audit["auto_checkout_reason"] == reason
    update = next(c for c in db.fetchrow.call_args_list if c.args[0].lstrip().startswith("UPDATE"))
    assert "자동 퇴근(auto_open" in update.args[12] and reason in update.args[12]


@pytest.mark.parametrize("case", ["no_open", "consent", "early", "accuracy", "unknown", "inside_early",
                                  "outside_early", "outside_no_schedule", "no_schedule", "completed", "overnight"])
def test_server_revalidates_and_returns_409(checkout_api, case):
    client, db, consent, scope, record, schedule, verdict = checkout_api
    if case == "no_open":
        record.clear()
    elif case == "consent":
        consent.return_value = {"agreed": False}
    elif case == "early":
        record["check_in_at"] = scope["_clock_now"]() - timedelta(minutes=29)
    elif case == "accuracy":
        verdict["accuracy_m"] = 101
    elif case == "unknown":
        verdict["result"] = "unknown"
    elif case == "completed":
        db.fetchval.return_value = "completed"
    else:
        verdict["result"] = "outside" if case.startswith("outside") else "inside"
        if case in ("inside_early", "outside_early"):
            schedule["end_time"] = time(19)
        elif case == "outside_no_schedule":
            schedule.clear()
        elif case == "no_schedule":
            schedule.clear()
        else:
            schedule.update(start_time=time(22), end_time=time(6))
    assert client.post("/biz/attendance/check-out", json=_auto_body()).status_code == 409
    assert not any(c.args[0].lstrip().startswith("UPDATE") for c in db.fetchrow.call_args_list)
    scope["_attendance_audit"].assert_not_awaited()


def test_manual_checkout_stays_available(checkout_api):
    client, _, consent, _, record, _, verdict = checkout_api
    consent.return_value = {"agreed": False}
    verdict["result"] = "unknown"
    assert client.post("/biz/attendance/check-out", json=_auto_body(trigger="manual")).status_code == 200


def test_preview_is_readonly_and_checkout_rechecks_consent(checkout_api):
    client, db, consent, scope, _, _, _ = checkout_api
    preview = client.post("/biz/attendance/geofence-check", json=_auto_body(action="check_out"))
    assert preview.status_code == 200
    assert preview.json() == {"result": "outside", "auto_checkout_reason": "schedule_end"}
    scope["_clock_lock"].assert_not_awaited()
    scope["_attendance_audit"].assert_not_awaited()
    assert not any("FOR UPDATE" in c.args[0] for c in db.fetchrow.call_args_list)
    consent.return_value = {"agreed": False}
    assert client.post("/biz/attendance/check-out", json=_auto_body()).status_code == 409
    scope["_clock_lock"].assert_awaited_once()
    assert not any(c.args[0].lstrip().startswith("UPDATE") for c in db.fetchrow.call_args_list)


def test_overnight_schedule_end_and_thirty_minute_boundary(checkout_api):
    client, _, _, scope, record, schedule, verdict = checkout_api
    now = datetime(2026, 12, 1, 6, tzinfo=ZoneInfo("Asia/Seoul"))
    scope["_clock_now"] = lambda: now
    schedule.update(start_time=time(22), end_time=time(6))
    record["check_in_at"] = now - timedelta(minutes=30)
    verdict["result"] = "inside"
    assert client.post("/biz/attendance/check-out", json=_auto_body()).status_code == 200
    assert scope["_attendance_audit"].call_args.args[-1]["auto_checkout_reason"] == "schedule_end"
