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

async function boot({clock={},items=[],history=false,storage=new Map(),error,detail,auto,denied,expired=false}={}) {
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
  const location = {pathname:path,search:"",hash:history?hash:"",replace(value){this.redirect=value;}};
  const window = {location,ObysAttendanceAutoCheckin:auto,addEventListener(n,f){handlers[n]=f;},scrollTo(){},
    history:{replaceState(a,b,url){location.hash=url.endsWith(hash)?hash:"";}}};
  const localStorage = {getItem:k=>storage.get(k) || null,setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)};
  storage.set("aads_token","fake");
  const response = (payload,status=200)=>({ok:status===200,status,json:async()=>structuredClone(payload)});
  async function fetch(url,opts) {
    const body = opts.body && JSON.parse(opts.body);
    calls.push({url,body});
    if (expired) return response({},401);
    if (url.endsWith("/businesses")) return response({businesses:[state.business]});
    if (url.endsWith("/clock/state")) return response(state);
    if (!body) { assert(url.endsWith("/corrections")); return response({items}); }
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
  const row=async (index=0)=>{el("recordList").onclick({target:{closest:()=>({dataset:{index}})}});await flush();};
  const send=async (id="editRecord")=>{el(id).onsubmit({preventDefault(){}});await flush();};
  return {el,click,row,send,calls,state,storage,handlers,navigator,location,document,reads:()=>reads,posts:()=>calls.filter(c=>c.body)};
}

const cases={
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
    await again.click("recordsTab");assert.match(again.el("recordList").innerHTML,/퇴근 시간 넣기/);
    const tomorrow=await boot({clock:{...clock,server_time:"2027-01-01T01:00:00+09:00"},storage:blank.storage});
    assert(tomorrow.el("sheet").open);
  },
  async history() {
    const ui=await boot({history:true,clock:{recent:[{...record,id:"z",start_at:"<x>&'",work_date:"2026-12-28"},
      {...record,geofence_result:"outside"}],missed_checkouts:[{...missed,id:"missing"}]}});
    assert(!ui.el("attendanceCorrections").hidden && ui.el("todayView").hidden && !ui.el("sheet").open);
    const list=ui.el("recordList").innerHTML;
    assert(list.indexOf("31일") < list.indexOf("30일") && list.indexOf("30일") < list.indexOf("28일"));
    assert(!list.includes("<x>"));assert.match(list,/&lt;x&gt;&amp;&#39;/);
    const edit=await boot({history:true,clock:{recent:[{...record,geofence_result:"outside"}]}});
    assert.match(edit.el("recordList").innerHTML,/매장 밖에서 기록/);
    await edit.row();assert(edit.el("dateLine").hidden && edit.el("workDate").disabled);
    edit.el("endAt").value="16:30";await edit.click("forgot");
    const first=edit.send();
    assert(edit.el("sendRecord").disabled && edit.el("businessSelect").disabled);
    await edit.send();await first;assert.equal(edit.posts().length,1);
    assert.deepEqual(edit.posts()[0].body,{work_date:record.work_date,start_at:"09:52",end_at:"16:30",break_minutes:30,reason:"깜빡했어요"});
    assert.match(edit.el("recordMessage").textContent,/사장님이 확인하면 반영돼요/);
    await edit.click("addRecord");assert(!edit.el("dateLine").hidden && !edit.el("workDate").disabled);
    edit.el("workDate").value="2026-12-25";edit.el("startAt").value="10:00";edit.el("endAt").value="18:00";
    await edit.click("custom");edit.el("reason").value="  기록 누락 ";await edit.send();
    assert(edit.posts()[1].url.endsWith("/attendance/corrections"));
    assert.deepEqual(edit.posts()[1].body,{work_date:"2026-12-25",start_at:"10:00",end_at:"18:00",break_minutes:0,reason:"기록 누락"});
    const active=await boot({history:true,clock:{recent:[open],open_record:open}});
    await active.row();assert(active.el("editFields").hidden);assert.match(active.el("recordDetails").textContent,/퇴근한 뒤에/);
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
    assert.equal(done.el("todayReason").textContent,reason);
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
