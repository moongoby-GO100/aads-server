// 실제 HTML의 ID와 두 스크립트로 동작을 검사한다. 네트워크와 기기 위치는 가짜로 제공한다.
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const root = "app/static/apps/obys/";
const html = fs.readFileSync(root+"clock.html","utf8");
const script = html.match(/<script>([\s\S]+?)<\/script>/)[1];
const records = fs.readFileSync(root+"modules/clock-records.js","utf8");
const route = require("../../"+root+"modules/login-route.js");
const path = "/static/apps/obys/clock.html", hash = "#attendanceCorrections";
const flush = () => new Promise(resolve => setImmediate(resolve));
const shift = {kind:"work",start_time:"10:00:00",end_time:"16:00:00",work_date:"2026-12-31"};
const record = {id:"r/1",status:"approved",work_date:"2026-12-31",start_at:"09:52:00",end_at:"16:03:00",
  break_minutes:30,worked_minutes:341,check_in_at:"2026-12-31 09:52:00+09:00",check_out_at:"2026-12-31 16:03:00+09:00"};
const open = {...record,open:true,check_out_at:null,end_at:record.start_at};
const missed = {...open,work_date:"2026-12-30",suggested_end_at:"16:05",suggested_break_minutes:20};
const request = {id:"c/1",record_id:record.id,version:3,requested:JSON.stringify({...record,end_at:"17:15:00"}),
  status:"pending",reason:"늦게 눌렀어요",decision_reason:"<img src=x onerror=alert(1)>"};

async function boot({clock={},items=[],history=false,storage=new Map(),error,detail,auto,denied,expired=false,
  monthly,schedules=[],monthClose={},read}={}) {
  const elements = new Map(), handlers = {}, calls = [];
  const document = {cookie:"",body:{},getElementById(id) {
    if (["autoCheckinError","autoCheckinResult"].includes(id)) return null;
    assert(elements.has(id),"unknown id "+id);
    return elements.get(id);
  }};
  const el = document.getElementById;
  for (const match of html.split("<script>")[0].matchAll(/<\w+[^>]*\bid="([^"]+)"([^>]*)>([^<]*)/g)) {
    const [,id,attrs,label] = match;
    assert(!elements.has(id),"duplicate id "+id);
    elements.set(id,{id,hidden:attrs.includes("hidden"),disabled:attrs.includes("disabled"),textContent:label,
      value:"",innerHTML:"",open:false,style:{setProperty(k,v){this[k]=v;}},
      classList:{toggle(k,v){this[k]=v;}},setAttribute(k,v){this[k]=v;},
      showModal(){this.open=true;},close(){this.open=false;},focus(){document.activeElement=this;},
      reportValidity(){return true;},addEventListener(n,f){this["on"+n]=f;}});
  }
  const state = {business:{id:"biz",name:"<매장>"},employee:{name:"<직원>"},today:[],branches:[],recent:[],
    consent:{agreed:true},server_time:"2026-12-31T13:00:00+09:00",...clock};
  const cells = new Map();
  el("obysNotifications").firstElementChild = {hidden:true};
  el("recordList").querySelector = selector => {
    const day = selector.split('"')[1];
    if (!el("recordList").innerHTML.includes(selector.slice(1,-1))) return null;
    if (!cells.has(day)) cells.set(day,{dataset:{day},focus(){document.activeElement=this;},closest(){return this;}});
    return cells.get(day);
  };
  const location = {pathname:path,search:"",hash:history?hash:"",replace(value){this.redirect=value;}};
  const window = {location,ObysAttendanceAutoCheckin:auto,addEventListener(n,f){handlers[n]=f;},scrollTo(){},
    history:{replaceState(a,b,url){location.hash=url.endsWith(hash)?hash:"";}}};
  let scrolls = 0;
  window.scrollTo = () => { scrolls++; };
  const localStorage = {getItem:k=>storage.get(k) || null,setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)};
  storage.set("aads_token","fake");
  const response = (payload,status=200)=>({ok:status===200,status,json:async()=>structuredClone(payload)});
  async function fetch(url,opts) {
    const body = opts.body && JSON.parse(opts.body);
    calls.push({url,body});
    if (expired) return response({},401);
    if (url.endsWith("/businesses")) return response({businesses:[state.business]});
    if (url.endsWith("/clock/state")) return response(state);
    if (!body) {
      const custom = await read?.(url);
      if (custom) return response(custom);
      if (url.includes("/records?")) return response({records:monthly ?? [...state.recent,...(state.missed_checkouts || [])]});
      if (url.includes("/schedules?")) return response({schedules});
      if (url.includes("/month-close?")) return monthClose ? response(monthClose) : response({},403);
      assert(url.endsWith("/corrections"));
      return response({items});
    }
    if (error==="lost") throw new TypeError("Failed to fetch");
    if (error==="timeout") throw Object.assign(Error("signal is aborted"),{name:"AbortError"});
    if (error==="malformed") return response({});
    if (error) return response({detail},error);
    if (url.endsWith("/consent")) {
      state.consent.agreed=body.agree;
      return response({consent:state.consent});
    }
    if (url.endsWith("/check-in")) {state.open_record=open;return response({record:open});}
    if (url.endsWith("/check-out")) {state.open_record=null;state.today=[record];return response({record});}
    return response({id:"new"});
  }
  let reads=0;
  const navigator={onLine:true,userAgent:"test",geolocation:{getCurrentPosition(ok,fail){
    reads++;
    if (denied) fail({code:denied});
    else ok({coords:{latitude:37,longitude:127,accuracy:5}});
  }}};
  const context=vm.createContext({window,document,localStorage,navigator,fetch,AbortController,setTimeout,clearTimeout,
    matchMedia:()=>({matches:true}),setInterval:fn=>{handlers.tick=fn;return 1;},confirm:()=>true});
  vm.runInContext(records,context);
  vm.runInContext(script,context);
  await flush();
  const click=async id=>{assert(!el(id).disabled,id+" disabled");el(id).focus();el(id).onclick();await flush();};
  const day=async (date=record.work_date)=>{
    const target=el("recordList").querySelector(`[data-day="${date}"]`);
    assert(target,date);
    el("recordList").onclick({target});
    await flush();
  };
  const row=async (index=0)=>{
    if (!el("sheet").open) await day();
    if (!el("editRecord").hidden) return;
    assert(el("dayDetails").innerHTML.includes(`data-index="${index}"`));
    el("dayDetails").onclick({target:{closest:()=>({dataset:{index}})}});
    await flush();
  };
  const send=async (id="editRecord")=>{el(id).onsubmit({preventDefault(){}});await flush();};
  return {el,click,day,row,send,calls,state,storage,handlers,navigator,location,document,
    scrolls:()=>scrolls,reads:()=>reads,posts:()=>calls.filter(c=>c.body)};
}

const cases={
  async privacy() {
    const memo="출근: 매장에서 23m (반경 50m 안) — 관리자 확인 필요";
    const row={...record,memo,geofence_result:"unknown",status:"pending"};
    for (const clock of [
      {today:[{...row,check_out_at:null}]}, {open_record:{...open,memo,geofence_result:"unknown"}},
      {today:[row]}, {today:[row],can_check_in:false,check_in_reason:"근무일이 아니에요"}
    ]) {
      const ui=await boot({clock,monthly:[{id:record.id,raw:row,display:{memo}}]});
      assert.equal(ui.el("todayReason").hidden,clock.can_check_in!==false);
      assert.equal(ui.el("todayReason").textContent,clock.check_in_reason || "");
      assert.match(ui.el("todayBadge").textContent,/위치 확인 안 됨/);
      if (clock.today?.[0].check_out_at) await ui.click("fixToday");
      else { await ui.click("recordsTab"); await ui.day(); }
      assert(ui.el("sheet").open);
      assert.match(ui.el("sheetTitle").textContent,/12월 31일/);
      for (const id of ["todayReason","todayBadge","recordList","dayDetails","recordDetails"]) {
        assert(!ui.el(id).textContent.includes(memo) && !ui.el(id).innerHTML.includes(memo));
      }
    }
    for (const [worked_minutes,label] of [[45,"45분"],[360,"6시간"],[367,"6시간 7분"]]) {
      const ui=await boot({clock:{today:[{...record,worked_minutes}]}});
      assert.equal(ui.el("worked").textContent,label);
    }
  },
  async months() {
    const ui=await boot({history:true,clock:{server_time:"2027-01-05T10:00:00+09:00"},
      schedules:[{...shift,work_date:"2027-02-02"},{kind:"off",work_date:"2027-02-03"}]});
    assert.equal(ui.el("monthTitle").textContent,"2027년 1월");
    const grid=ui.el("recordList");
    assert.equal(grid.innerHTML.match(/data-day=/g).length,31);
    assert(grid.innerHTML.startsWith("<span></span>".repeat(5)));
    assert.match(grid.innerHTML,/2027-01-05" class="today" aria-current="date"/);
    await ui.day("2027-01-02");await ui.click("addRecord");
    assert.equal(ui.el("workDate").value,"2027-01-02");
    ui.el("startAt").value="09:00";ui.el("endAt").value="12:00";
    await ui.send();
    assert.equal(ui.posts()[0].body.work_date,"2027-01-02");
    assert.equal(ui.el("monthTitle").textContent,"2027년 1월");
    await ui.click("nextMonth");
    assert(ui.el("nextMonth").disabled);
    assert.equal(grid.innerHTML.match(/data-day=/g).length,28);
    assert.match(grid.innerHTML,/2027-02-03" class="off"/);
    assert(ui.calls.some(c=>c.url.endsWith("/records?from=2027-02-01&to=2027-02-28&limit=500")));
    assert(ui.calls.some(c=>c.url.endsWith("/schedules?from=2027-02-01&to=2027-02-28")));
    for (const [date,line] of [["2027-02-02","10:00 ~ 16:00"],["2027-02-03","쉬는 날"],["2027-02-04","등록된 근무가 없어요"]]) {
      await ui.day(date);
      assert(ui.el("dayDetails").innerHTML.includes(line));
      assert(!ui.el("dayDetails").innerHTML.includes("<button") && ui.el("addRecord").hidden);
      await ui.click("sheetClose");
      assert.equal(ui.document.activeElement.dataset.day,date);
    }
    grid.onkeydown({key:"ArrowDown",target:ui.document.activeElement,preventDefault(){}});
    assert.equal(ui.document.activeElement.dataset.day,"2027-02-11");
    await ui.click("prevMonth");await ui.click("prevMonth");
    assert.equal(ui.el("monthTitle").textContent,"2026년 12월");
    const leap=await boot({history:true,clock:{server_time:"2028-02-01T12:00:00+09:00"}});
    assert.match(leap.el("recordList").innerHTML,/2028-02-29/);
  },
  async stale() {
    let resolve;
    const delay=()=>new Promise(done=>{resolve=done;});
    const ui=await boot({history:true,read:url=>{
      if (url.includes("/records?from=2026-11") || url.includes("/biz/attendance/records?from=2027-01")) return delay();
    }});
    await ui.click("prevMonth");await ui.click("nextMonth");
    resolve({records:[{...record,status:"rejected"}]});await flush();
    assert.equal(ui.el("monthTitle").textContent,"2026년 12월");
    assert(!ui.el("recordList").innerHTML.includes("반려"));
    await ui.click("nextMonth");
    ui.state.business={id:"other",name:"다른 매장"};
    ui.el("businessSelect").onchange({target:{value:"other",selectedOptions:[{textContent:"다른 매장"}]}});
    await flush();
    resolve({records:[{...record,status:"rejected"}]});await flush();
    assert.equal(ui.el("monthTitle").textContent,"2026년 12월");
    assert(!ui.el("recordList").innerHTML.includes("반려"));
    assert(ui.calls.some(c=>c.url.includes("/other/attendance/records?")));
  },
  async calendarDays() {
    const on=(day,props={})=>({...record,id:day,work_date:"2026-12-"+day,...props});
    const missing=on("30",{end_at:record.start_at,worked_minutes:0,check_out_at:null});
    const entered=on("23",{status:"pending",start_at:"10:20:00",end_at:"16:00:00",worked_minutes:340,
      break_minutes:0,check_in_at:"2026-12-23 10:20:00+09:00",check_out_at:null});
    const monthly=[{id:"a",raw:on("31",{status:"pending",worked_minutes:367})},
      {id:"b",raw:on("31",{worked_minutes:360})},missing,on("29",{worked_minutes:45}),
      on("29",{id:"second",end_at:null}),{id:"entered",raw:entered},{raw:on("28",{id:null})},
      {id:"old",raw:on("27"),legacy_source:true}];
    const schedules=[{...shift,work_date:missing.work_date,break_minutes:15},
      {...shift,work_date:"2026-12-26",judgment:{default_present:true}},
      {...shift,work_date:"2026-12-25",judgment:{labels:["결근"]}},
      {kind:"leave",work_date:"2026-12-24"}];
    const ui=await boot({history:true,monthly,schedules,read:url=>{
      if (url.includes("/records?") && !url.includes("offset=")) return {records:[monthly[0]],has_more:true,next_offset:1};
      if (url.includes("/records?") && url.includes("offset=")) return {records:monthly.slice(1)};
      if (url.includes("/schedules?") && !url.includes("offset=")) return {schedules:schedules.slice(0,2),has_more:true,next_offset:2};
      if (url.includes("/schedules?") && url.includes("offset=")) return {schedules:schedules.slice(2)};
    }});
    const grid=ui.el("recordList").innerHTML;
    assert.match(grid,/12월 30일 수요일, 퇴근 시간을 넣어야 해요/);
    assert.match(grid,/12월 31일 목요일, 사장님 확인 중, 확정[^<]+<span class="dot wait"/);
    assert.match(grid,/12월 26일 토요일, 근무표대로 출근[^<]+<span class="dot ok"/);
    assert.match(grid,/12월 23일 수요일, 사장님 확인 중/);
    assert(!grid.includes("12월 23일 수요일, 퇴근 시간을 넣어야 해요"));
    assert.equal(ui.el("recordTodo").textContent,"퇴근 시간을 넣을 날이 2일 있어요");
    await ui.day();const details=ui.el("dayDetails").innerHTML;
    assert.match(details,/확정된 근무예요. 6시간 근무했어요./);
    assert.match(details,/6시간 7분 근무했어요. 사장님이 확인하고 있어요./);
    assert.equal(details.match(/시간 고치기/g).length,2);
    await ui.click("sheetClose");await ui.day("2026-12-23");
    assert.match(ui.el("dayDetails").innerHTML,/5시간 40분 근무했어요\. 사장님이 확인하고 있어요\./);
    assert.match(ui.el("dayDetails").innerHTML,/출근 10:20 · 퇴근 16:00 · 휴게 0분/);
    await ui.row();
    assert.equal(ui.el("startAt").value,"10:20");
    assert.equal(ui.el("endAt").value,"16:00");
    assert.equal(ui.el("breakMinutes").value,0);
    await ui.click("sheetClose");
    await ui.day("2026-12-29");
    assert.match(ui.el("dayDetails").innerHTML,/45분 근무했어요/);
    assert.match(ui.el("dayDetails").innerHTML,/퇴근 기록 없음/);
    assert(!ui.el("dayDetails").innerHTML.includes("0시간"));
    await ui.click("sheetClose");
    for (const date of ["2026-12-27","2026-12-28","2026-12-25"]) {
      await ui.day(date);
      assert(!ui.el("dayDetails").innerHTML.includes("<button"));
      assert.match(ui.el("dayDetails").innerHTML,date.endsWith("25") ? /결근/ : /사장님께 문의해 주세요/);
      await ui.click("sheetClose");
    }
    await ui.day("2026-12-24");assert(!ui.el("addRecord").hidden);await ui.click("sheetClose");
    await ui.click("recordTodo");
    assert.equal(ui.el("workDate").value,"2026-12-30");
    assert.equal(ui.el("endAt").value,"16:00");assert.equal(ui.el("breakMinutes").value,15);
    assert(ui.el("startAt").disabled);
    const scrolls=ui.scrolls();
    await ui.send();assert(!ui.el("sheet").open);assert.equal(ui.scrolls(),scrolls);
    assert(ui.posts()[0].url.endsWith("/records/30/corrections"));
    assert.deepEqual(ui.posts()[0].body,{work_date:missing.work_date,start_at:"09:52",end_at:"16:00",break_minutes:15,reason:"퇴근 버튼을 누르지 못했어요"});
    await ui.day("2026-12-26");assert.match(ui.el("dayDetails").innerHTML,/실제 시간이 달라요/);
    await ui.row();assert.equal(ui.el("startAt").value,"10:00");assert.equal(ui.el("endAt").value,"16:00");
    await ui.send();assert(ui.posts()[1].url.endsWith("/attendance/corrections"));
    assert.equal(ui.posts()[1].body.work_date,"2026-12-26");
  },
  async calendarRequests() {
    for (const [start_at,end_at,break_minutes,label] of [
      ["10:00","11:00",15,"45분"],["09:00","16:00",60,"6시간"],["22:00","04:37",30,"6시간 7분"]
    ]) {
      const requested={work_date:record.work_date,start_at,end_at,break_minutes};
      const item={...request,requested,original:record,reason:"<x> & 이유"};
      const ui=await boot({history:true,monthly:[record],items:[item]});
      await ui.day();
      const details=ui.el("recordDetails").textContent;
      assert(details.includes("신청한 근무시간 "+label+" · 사장님이 확인하고 있어요."));
      assert.match(details,/원래 시간 · 09:52 ~ 16:03/);
      assert.match(details,/<x> & 이유/);
      assert(!ui.el("recordDetails").innerHTML.includes("<img") && !details.includes("확정된 근무"));
      assert(!ui.el("withdraw").hidden);
    }
    const items=[];
    const ui=await boot({history:true,monthly:[record],items});
    await ui.row();items.push(request);await ui.send();
    assert.match(ui.el("recordList").innerHTML,/12월 31일 목요일, 사장님 확인 중/);
    assert(!ui.el("sheet").open);
    assert.equal(ui.document.activeElement.dataset.day,record.work_date);
    const rejected=await boot({history:true,monthly:[record],items:[{...request,status:"rejected"}]});
    await rejected.day();assert.match(rejected.el("dayDetails").innerHTML,/다시 보내기/);
    assert.match(rejected.el("recordList").innerHTML,/class="need">반려/);
  },
  async calendarLocks() {
    for (const monthClose of [{status:"confirmed"},{payroll_locked_employees:[{status:"confirmed"}]},null]) {
      const ui=await boot({history:true,monthly:[record],monthClose});
      await ui.day();
      if (!monthClose) {
        assert.match(ui.el("dayDetails").innerHTML,/시간 고치기/);
        continue;
      }
      assert.match(ui.el("dayDetails").innerHTML,/마감된 달이에요. 사장님께 문의해 주세요/);
      assert(!ui.el("dayDetails").innerHTML.includes("<button"));
      await ui.click("sheetClose");await ui.day("2026-12-22");
      assert(ui.el("addRecord").hidden);
      assert.equal(ui.posts().length,0);
    }
  },
  async consent() {
    const clock={consent:{agreed:false}};
    const ui=await boot({clock});
    assert(!ui.el("ring").hidden && !ui.el("clockBtn").hidden && !ui.el("sheet").open);
    assert.equal(ui.el("clockBtn").textContent,"출근하기");
    assert.equal(ui.el("whoName").textContent,"<직원> 님,");
    await ui.click("clockBtn");
    assert(ui.el("sheet").open && !ui.el("consentView").hidden);
    assert.equal(ui.reads(),0);
    ui.el("sheet").oncancel({preventDefault(){}});
    assert.equal(ui.document.activeElement.id,"clockBtn");
    await ui.click("clockBtn");await ui.click("consentDeclineBtn");
    assert.equal(ui.storage.get("obys_clock_location_declined"),"1");
    assert.equal(ui.posts().length,1);assert.equal(ui.posts()[0].body.location_consent,false);
    const again=await boot({clock,storage:ui.storage});
    await again.click("clockBtn");
    assert(!again.el("sheet").open);assert.equal(again.reads(),0);assert.equal(again.posts().length,1);
    const yes=await boot({clock:{consent:{agreed:false}}});
    await yes.click("clockBtn");await yes.click("consentAgreeBtn");
    assert.deepEqual(yes.posts().map(c=>c.url.split("/").at(-1)),["consent","check-in"]);
    assert.equal(yes.reads(),1);assert.equal(yes.posts()[1].body.latitude,37);
    for(const error of [403,"lost","malformed"]) {
      const fail=await boot({clock:{consent:{agreed:false}},error});
      await fail.click("clockBtn");await fail.click("consentAgreeBtn");
      assert.equal(fail.reads(),0);assert.equal(fail.posts().length,1);assert(!fail.el("errorView").hidden);
    }
  },
  async schedule() {
    for (const today_shift of [null,{kind:"off"},{kind:"leave"}]) {
      const ui=await boot({clock:{today_shift}});
      assert.equal(ui.el("firstValue").textContent,today_shift?"오늘은 쉬는 날이에요":"오늘 등록된 근무가 없어요");
      await ui.click("clockBtn");assert.equal(ui.posts().length,1);
    }
    const blocked=await boot({clock:{can_check_in:false}});
    assert(blocked.el("clockBtn").disabled && !blocked.el("todayReason").hidden);
    const ui=await boot({clock:{open_record:open,today_shift:shift,next_shift:{...shift,work_date:"2027-01-01"}}});
    assert.equal(ui.el("ring").style["--p"]|0,50);
    await ui.click("clockBtn");
    assert(!ui.el("earlyView").hidden && ui.el("sheet").open);
    assert.equal(ui.reads(),0);assert.equal(ui.posts().length,0);
    await ui.click("confirmEarly");assert.equal(ui.posts().length,1);
    assert(!ui.el("completed").hidden && !ui.el("nextShift").hidden);
    await ui.click("again");assert(ui.posts()[1].url.endsWith("/check-in"));
    for(const today_shift of [null,shift]) {
      const after=await boot({clock:{today_shift,open_record:open,server_time:"2026-12-31T16:01:00+09:00"}});
      await after.click("clockBtn");assert(!after.el("sheet").open);assert(after.posts()[0].url.endsWith("/check-out"));
    }
  },
  async permission() {
    for (const denied of [1,3]) {
      const ui=await boot({denied,clock:{open_record:open,today_shift:shift}});
      await ui.click("clockBtn");await ui.click("confirmEarly");
      assert(ui.el("sheet").open && !ui.el("permissionView").hidden);
      assert.equal(ui.el("permissionHint").hidden,denied!==1);
      assert.equal(ui.el("withoutLocationBtn").textContent,"위치 없이 퇴근하기");
      await ui.click("retryLocationBtn");assert.equal(ui.reads(),2);
      await ui.click("withoutLocationBtn");
      assert.equal(ui.posts().length,1);assert.equal(ui.posts()[0].body.location_consent,false);
    }
  },
  async missed() {
    const clock={missed_checkouts:[{...missed,work_date:"2026-12-27",id:"old"},missed]};
    const ui=await boot({clock});
    assert.match(ui.el("sheetTitle").textContent,/어제/);
    assert.equal(ui.el("missedEnd").value,"16:05");assert.match(ui.el("missedBreak").textContent,/20분/);
    ui.el("missedEnd").value="16:13";
    await ui.send("missedView");
    assert(ui.posts()[0].url.endsWith("/records/r%2F1/corrections"));
    assert.deepEqual(ui.posts()[0].body,{work_date:"2026-12-30",start_at:missed.start_at,end_at:"16:13",break_minutes:20,reason:"퇴근 버튼을 누르지 못했어요"});
    assert(!ui.el("sheet").open);assert.match(ui.el("notice").textContent,/사장님이 확인하면 반영돼요/);
    const blank=await boot({clock:{missed_checkouts:[{...missed,suggested_end_at:null}]}});
    assert.equal(blank.el("missedEnd").value,"");await blank.click("later");
    assert(!blank.el("sheet").open && !blank.el("clockBtn").disabled);
    const again=await boot({clock,storage:blank.storage});
    assert(!again.el("sheet").open);
    await again.click("recordsTab");assert.match(again.el("recordList").innerHTML,/퇴근 시간을 넣어야 해요/);
    const tomorrow=await boot({clock:{...clock,server_time:"2027-01-01T01:00:00+09:00"},storage:blank.storage});
    assert(tomorrow.el("sheet").open);
  },
  async history() {
    const ui=await boot({history:true,clock:{recent:[{...record,id:"z",start_at:"<x>&'",work_date:"2026-12-28"},
      {...record,geofence_result:"outside"}],missed_checkouts:[{...missed,id:"missing"}]}});
    assert(!ui.el("attendanceCorrections").hidden && ui.el("todayView").hidden && !ui.el("sheet").open);
    const list=ui.el("recordList").innerHTML;
    assert(list.indexOf("31일") > list.indexOf("30일") && list.indexOf("30일") > list.indexOf("28일"));
    await ui.day("2026-12-28");
    const details=ui.el("dayDetails").innerHTML;
    assert(!details.includes("<x>"));assert.match(details,/&lt;x&gt;&amp;&#39;/);
    const edit=await boot({history:true,clock:{recent:[{...record,geofence_result:"outside"}]}});
    await edit.day();assert.match(edit.el("dayDetails").innerHTML,/매장 밖에서 기록/);
    await edit.row();assert(edit.el("dateLine").hidden && edit.el("workDate").disabled);
    edit.el("endAt").value="16:30";await edit.click("forgot");
    const first=edit.send();
    assert(edit.el("sendRecord").disabled && edit.el("businessSelect").disabled);
    await edit.send();await first;assert.equal(edit.posts().length,1);
    assert.deepEqual(edit.posts()[0].body,{work_date:record.work_date,start_at:"09:52",end_at:"16:30",break_minutes:30,reason:"깜빡했어요"});
    assert.match(edit.el("recordMessage").textContent,/사장님이 확인하면 반영돼요/);
    await edit.day("2026-12-25");await edit.click("addRecord");
    assert(edit.el("dateLine").hidden && edit.el("workDate").disabled);
    assert.equal(edit.el("workDate").value,"2026-12-25");
    edit.el("startAt").value="10:00";edit.el("endAt").value="18:00";
    await edit.click("custom");edit.el("reason").value="  기록 누락 ";await edit.send();
    assert(edit.posts()[1].url.endsWith("/attendance/corrections"));
    assert.deepEqual(edit.posts()[1].body,{work_date:"2026-12-25",start_at:"10:00",end_at:"18:00",break_minutes:0,reason:"기록 누락"});
    const active=await boot({history:true,clock:{recent:[open],open_record:open}});
    await active.day();assert(active.el("editRecord").hidden);assert.match(active.el("dayDetails").innerHTML,/퇴근한 뒤에/);
  },
  async requests() {
    const fresh=await boot({history:true,items:[{...request,kind:"new_entry",record_id:null,status:"rejected"}]});
    await fresh.row();await fresh.send();
    assert(fresh.posts()[0].url.endsWith("/attendance/corrections"));
    assert(!("supersedes_id" in fresh.posts()[0].body));
    for (const status of ["pending","rejected","withdrawn"]) {
      const ui=await boot({history:true,clock:{recent:[record]},items:[{...request,status}]});
      await ui.row();
      assert.match(ui.el("recordDetails").textContent,/17:15/);
      assert(ui.el("recordDetails").textContent.includes(request.decision_reason));
      assert(!ui.el("recordDetails").innerHTML.includes("<img"));
      if(status==="pending"){
        assert(ui.el("editFields").hidden);await ui.click("withdraw");
        assert(ui.posts()[0].url.endsWith("/corrections/c%2F1/withdraw"));
        assert.deepEqual(ui.posts()[0].body,{version:3,reason:"신청을 취소할게요"});
      } else {
        await ui.send();assert.equal(ui.posts()[0].body.supersedes_id,request.id);
        assert.equal(ui.posts()[0].body.end_at,"17:15");
      }
    }
  },
  async feedback() {
    const reason = "<b>마감된 근무일이에요</b>";
    for (const error of [400,403,409]) {
      const detail = error===400 ? reason : {message:reason};
      const ui=await boot({error,detail,history:true,clock:{recent:[record]}});
      await ui.row();await ui.send();
      assert.equal(ui.el("recordMessage").textContent,reason);
      assert.equal(ui.el("recordMessage").innerHTML,"");
      const punch=await boot({error,detail});await punch.click("clockBtn");
      assert.equal(punch.el("errorText").textContent,reason);
      assert.equal(punch.el("errorText").innerHTML,"");
    }
    for(const error of ["lost","timeout","malformed",500]){
      const ui=await boot({error});await ui.click("clockBtn");
      assert.match(ui.el("errorText").textContent,/기록됐을 수/);
      await ui.click("retryBtn");assert.equal(ui.posts().length,1);
    }
    const blocked=await boot({clock:{can_check_in:false,check_in_block_reason:reason}});
    assert.equal(blocked.el("todayReason").textContent,reason);
    const done=await boot({clock:{can_check_in:false,today:[{...record,memo:reason}]}});
    assert.equal(done.el("todayReason").textContent,"지금은 출근할 수 없어요. 사장님께 확인해 주세요.");
    assert.equal(done.el("todayBadge").textContent,"확정");
    const pending=await boot({clock:{open_record:{...open,status:"pending",geofence_result:"outside"}}});
    assert.equal(pending.el("todayBadge").textContent,"사장님 확인 중 · 매장 밖에서 기록");
    let callbacks;
    const auto={createRunner(opts){callbacks=opts;return async()=>{};},errorNotice(){},banner(){}};
    const ui=await boot({auto});
    callbacks.onError(null,{checkout:false});await callbacks.onSuccess({});
    assert(!ui.el("clockBtn").disabled);
  },
  async timezone() {
    for (const server_time of ["2026-12-30T16:30:00Z","2026-12-31 01:30:00"]) {
      const ui=await boot({clock:{server_time,open_record:{...open,check_in_at:"2026-12-31 01:00:00"},
        today_shift:{kind:"work",start_time:"01:00",end_time:"02:00"}}});
      ui.handlers.tick();await flush();
      assert.equal(ui.calls.filter(c=>c.url.endsWith("/clock/state")).length,1);
      assert.equal(ui.el("firstValue").textContent,"01:00");
      assert.equal(ui.el("todayElapsed").textContent,"0시간 30분째");
      assert.equal(Math.floor(ui.el("ring").style["--p"]),50);
      await ui.click("clockBtn");assert(ui.el("sheet").open && !ui.el("earlyView").hidden);
    }
  },
  async recovery() {
    for(const [error,pattern] of [[403,/권한/],[409,/마감/],["lost",/신청됐을 수/],["timeout",/신청됐을 수/],["malformed",/신청됐을 수/],[500,/신청됐을 수/]]) {
      const ui=await boot({error,history:true,clock:{recent:[record]}});
      await ui.row();await ui.send();
      assert.match(ui.el("recordMessage").textContent,pattern);
      assert.equal(ui.calls.filter(c=>c.url.endsWith("/corrections")&&!c.body).length,2);
      assert.equal(ui.calls.filter(c=>c.url.endsWith("/clock/state")).length,2);
      ui.handlers.online();await flush();assert.equal(ui.posts().length,1);
    }
    const offline=await boot();offline.navigator.onLine=false;await offline.click("clockBtn");
    assert(!offline.el("errorView").hidden);assert.equal(offline.reads(),0);
    offline.navigator.onLine=true;offline.handlers.online();await flush();assert.equal(offline.posts().length,0);
    const conflict=await boot({error:409});await conflict.click("clockBtn");
    assert.equal(conflict.calls.filter(c=>c.url.endsWith("/clock/state")).length,2);
    assert.equal(conflict.posts().length,1);
  },
  async login() {
    for(const suffix of ["",hash]) {
      const url=path+suffix;
      const ui=await boot({expired:true,history:Boolean(suffix)});
      assert(!ui.storage.has("aads_token"));
      assert.equal(ui.location.redirect,route.loginUrl(url));
      assert.equal(route.safeRedirectPath(url),url);
      assert.equal(route.destinationAfterLogin({permissions:{role:"employee"}},route.redirectFromSearch(new URL(ui.location.redirect,"https://example.test").search)),url);
    }
    for(const bad of ["https://example.test"+path,"//evil.test"+path,path+"?",path+"?a=1",path+"#x",path+hash+"?a=1",path+"\\",path+"\n","\r"+path,path+" ",path+"/"]) {
      assert.equal(route.safeRedirectPath(bad),"");assert.equal(route.redirectFromSearch("?redirect="+encodeURIComponent(bad)),"");
    }
    assert.equal(route.safeRedirectPath("/unni-naengmyeon/recipes?a=1"),"/unni-naengmyeon/recipes?a=1");
  }
};
cases[process.argv[2]]().then(()=>console.log("PASS")).catch(error=>{console.error(error);process.exitCode=1;});
