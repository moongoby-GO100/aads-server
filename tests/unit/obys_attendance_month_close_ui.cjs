const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const document={createElement:tag=>new El(tag),activeElement:null};
class El {
 constructor(tag='div'){
   this.tag=tag;
   this.style={};
   this.dataset={};
   this.attributes={};
   this.children=[];
   this.isConnected=true;
   this.value='';
 }
 set innerHTML(value){
   this.html=value;
   this.children=[];
   for(const match of value.matchAll(/<input [^>]*name="([^"]+)"[^>]*>/g)){
     const input=new El('input');
     input.name=match[1];
     input.value=match[0].match(/value="([^"]*)"/)?.[1]||'';
     this.append(input);
   }
 }
 get innerHTML(){return this.html||'';}
 setAttribute(k,v){this.attributes[k]=v;}
 append(...els){this.children.push(...els);for(const e of els)e.parentNode=this;}
 after(e){this.parentNode.append(e);}
 insertBefore(e){this.append(e);}
 showModal(){this.open=true;}
 close(){this.open=false;}
 focus(){document.activeElement=this;}
 scrollIntoView(){}
 reportValidity(){return this.querySelectorAll('input').every(input=>input.value!=='');}
 closest(){return this.hidden?this:this.parentNode?.closest();}
 querySelector(s){
   if(s==='.calendar-grid')return this.calendar;
   if(s.startsWith('[data-day='))return this.days.find(b=>s.includes(b.dataset.day));
   return this.querySelectorAll(s)[0];
 }
 querySelectorAll(s){
   if(s==='[data-day]')return this.days||[];
   if(s.includes('data-absence-action'))return this.absenceButtons||[];
   return this.children.flatMap(child=>[...s.split(',').includes(child.tag)?[child]:[],...child.querySelectorAll(s)]);
 }
}
const context={window:{},document,confirm:()=>true,prompt:()=> '확정 해제 사유',
 FormData:class {constructor(form){return form.querySelectorAll('input').map(el=>[el.name,el.value]);}}};
vm.runInNewContext(fs.readFileSync('app/static/apps/obys/modules/attendance-month-close.js','utf8'),context);
const ui=context.window.ObysAttendanceMonthClose, flush=async()=>{for(let i=0;i<8;i++)await new Promise(setImmediate);};
const button=(el,label)=>el.querySelectorAll('button').find(e=>e.textContent===label);
const content=el=>[el.innerHTML,el.textContent,...el.children.map(content)].join(' ');
const fields=form=>Object.fromEntries(form.querySelectorAll('input').map(el=>[el.name,el]));
const submit=form=>form.onsubmit({preventDefault(){}});
const date='2026-10-02';
const record={id:'r/1',work_date:date,start_at:'09:00:00',end_at:'18:00:00',break_minutes:60,
 status:'approved',employee_email:'a@x',employee_name:'김직원',branch:'본점',hourly_wage:13000};
const schedule={kind:'work',work_date:date,start_time:'09:30',end_time:'17:30',break_minutes:30,employee_email:'a@x'};
const request={id:'c/1',version:2,kind:'new_entry',employee_email:'a@x',status:'pending',
 requested:{work_date:date,start_at:'09:00',end_at:'18:00',break_minutes:60}};
let writes=[],saved=0,mode='',items=[],status;
const reset=()=>{
 writes=[];mode='';items=[];saved=0;
 status={status:'open',can_confirm:true,blockers:{pending_requests:0,open_records:0,unapproved_records:3}};
};
async function setup(role='owner',options={}){
 const host=new El(),parent=new El(),calendar=new El();
 host.calendar=calendar;parent.append(calendar);
 const day=new El('button');day.dataset.day=date;host.days=[day];
 host.absenceButtons=options.absenceButtons;
 await ui.mount(host,{api:async(path,options)=>{
   if(options){
     writes.push({path,method:options.method,payload:JSON.parse(options.body)});
     if(mode==='lost')return {};
     if(mode)throw Object.assign(new Error('확정 대상 변경'),{status:Number(mode)});
     return options.method==='DELETE'?{deleted:true,id:'miss/1'}:{id:'ok'};
   }
   return path.includes('month-close?')?status:{items};
 },businessId:'b/1',month:'2026-10',today:'2026-12-01',role,email:'a@x',employeeName:'김직원',branch:'본점',
 records:[],schedules:[],onSaved:()=>{saved++;},current:()=>true,...options});
 return {host,day,bar:parent.children[1],panel:parent.children.at(-1)};
}
module.exports={El,context,ui,setup,button,content};
if(require.main!==module)return;
async function testBreakSuggestions(){
 for(const scenario of [
   {missing:true,breakMinutes:0,schedules:[schedule],expected:30,suggested:true},
   {missing:true,breakMinutes:60,schedules:[schedule],expected:60,suggested:false},
   {missing:true,breakMinutes:0,schedules:[],expected:0,suggested:false},
   {missing:false,breakMinutes:0,schedules:[schedule],expected:0,suggested:false},
 ]){
   reset();
   const row={...record,break_minutes:scenario.breakMinutes,
     check_in_at:'2026-10-02T09:00:00+09:00',check_out_at:scenario.missing?null:'2026-10-02T18:00:00+09:00'};
   const x=await setup('owner',{records:[row],schedules:scenario.schedules});
   x.day.onclick();
   if(!scenario.missing)button(x.panel,'시간 수정').onclick();
   const form=x.panel.querySelector('form');
   assert.equal(Number(fields(form).break_minutes.value),scenario.expected);
   assert.equal(form.innerHTML.includes('근무표 기준으로 채웠습니다. 실제와 다르면 고치세요.'),scenario.suggested);
   if(!fields(form).end_at.value)fields(form).end_at.value='18:00';
   fields(form).memo.value='시간 확인';
   await submit(form);
   assert.equal(writes[0].payload.break_minutes,scenario.expected);
 }
}
async function testCorrectedAndDuplicate(){
 reset(); status.blockers.open_records=1;
 const corrected={...record,start_at:'10:20',end_at:'16:00',worked_minutes:340,break_minutes:0,check_in_at:'2026-10-02T10:20:00+09:00',check_out_at:null};
 let x=await setup('owner',{records:[corrected],schedules:[{...schedule,start_time:'10:00',end_time:'14:00'}]});
 button(x.bar,'퇴근 누락 1건').onclick();
 assert.match(content(x.panel),/퇴근 시각 확인 필요/); assert.match(content(x.panel),/10:20–16:00/);
 assert.doesNotMatch(content(x.panel),/근무표/);
 let form=x.panel.querySelector('form');
 assert.equal(fields(form).end_at.value,'16:00'); assert.equal(fields(form).break_minutes.value,'0');
 assert(!form.innerHTML.includes('근무표 기준으로'));
 fields(form).memo.value='시각 확인'; await submit(form);
 assert.equal(writes[0].payload.end_at,'16:00'); assert.equal(writes[0].payload.break_minutes,0);
 const missed={...record,id:'miss/1',start_at:'19:14',end_at:'19:14',worked_minutes:0,check_in_at:'2026-10-02T19:14:00+09:00',check_out_at:null};
 for(const error of ['cancel','409','500','lost','success']){
   reset(); status.blockers.open_records=1;
   x=await setup('owner',{records:[record,missed],employeeName:'<김직원>'}); x.day.onclick();
   assert.match(content(x.panel),/이날 다른 근무 기록이 있어요\. 잘못 찍힌 기록이면 지워 주세요\./);
   const forms=x.panel.querySelectorAll('form'); assert(forms.every(f=>f.hidden));
   x.panel.querySelectorAll('button').filter(b=>b.textContent==='시간 수정').at(-1).onclick();
   assert.equal(forms.at(-1).hidden,false);
   let question=''; context.confirm=msg=>{question=msg;return error!=='cancel';};
   mode=['409','500','lost'].includes(error)?error:'';
   await button(x.panel,'잘못 찍힌 기록 지우기').onclick();
   assert.match(question,/<김직원>.*2026-10-02.*19:14/s); assert.match(question,/지운 기록은 근무시간에서 빠집니다/);
   if(error==='cancel')assert.equal(writes.length,0);
   else {assert.equal(writes[0].path,'/b%2F1/attendance/records/miss%2F1'); assert.equal(writes[0].method,'DELETE');}
   if(['409','500','lost'].includes(error))assert.match(content(x.panel),/새로 고침/);
   if(error==='500'||error==='lost'){
     await button(x.panel,'잘못 찍힌 기록 지우기').onclick(); assert.equal(writes.length,1);
   }
   if(error==='success')assert.equal(saved,1);
 }
 context.confirm=()=>true;
 for(const opts of [{status:'confirmed'}, {payroll_locked_employees:[{employee_email:'a@x'}]}, {role:'viewer'}, {readOnly:true}, {legacy:true}]){
   reset(); if(opts.status)status.status=opts.status; if(opts.payroll_locked_employees)status.payroll_locked_employees=opts.payroll_locked_employees;
   x=await setup(opts.role||'owner',{records:[{...missed,legacy_source:opts.legacy?'old':null}],readOnly:opts.readOnly}); x.day.onclick();
   assert(!button(x.panel,'잘못 찍힌 기록 지우기'));
 }
}
async function testSheet(){
 reset();
 items=[{...request,kind:'correction',original:JSON.stringify(record),reason:'<img onerror="bad">'}];
 const absent=new El('button');
 absent.dataset={absenceDay:date,absenceAction:'mark-absent',employeeEmail:'a@x'};
 const open={...record,check_in_at:'2026-10-02T09:00:00+09:00',check_out_at:null,end_at:'09:00:00',worked_minutes:0};
 const options={records:[open],schedules:[schedule],employeeName:'<김직원>',absenceButtons:[absent]};
 status.blockers.open_records=1;
 let x=await setup('owner',options);
 button(x.bar,'퇴근 누락 1건').onclick();
 const dialog=x.panel;
 assert.equal(dialog.attributes.role,'dialog');
 assert.equal(dialog.attributes['aria-modal'],'true');
 assert.match(content(dialog),/&lt;김직원&gt; · 10월 2일 금요일/);
 assert.match(content(dialog),/&lt;img onerror=&quot;bad&quot;&gt;/);
 assert.doesNotMatch(content(dialog),/<img|a@x|pending|approved/);
 assert.match(content(dialog),/근무표 09:30–17:30/);
 assert.match(content(dialog),/원래 시간.*신청 시간.*근무 기록.*결근으로 변경/s);
 assert(!button(dialog,'근무 추가'));
 const form=dialog.querySelectorAll('form').at(-1);
 assert(!form.hidden);
 assert.equal(form.querySelector('input').name,'end_at');
 assert.equal(fields(form).end_at.value,'17:30');
 assert.equal(writes.length,0);
 const dismiss=button(dialog,'닫기');
 assert.equal(document.activeElement,dismiss);
 const tab={key:'Tab',shiftKey:true,preventDefault(){}};
 dialog.onkeydown(tab);
 assert.equal(document.activeElement,button(dialog,'결근으로 변경'));
 dialog.onkeydown({...tab,shiftKey:false});
 assert.equal(document.activeElement,dismiss);
 fields(form).memo.value='  ';
 await submit(form);
 assert.equal(writes.length,0);
 fields(form).memo.value='퇴근 확인';
 dialog.oninput();
 let prompts=0;
 context.confirm=()=>{prompts++;return false;};
 dialog.oncancel({preventDefault(){}});
 assert(dialog.open);
 assert.equal(prompts,1);
 context.confirm=()=>true;
 dialog.oncancel({preventDefault(){}});
 assert(!dialog.open);
 assert.equal(document.activeElement,x.day);
 button(x.bar,'대기 신청 0건').onclick();
 assert(dialog.open);
 dialog.onclick({target:dialog});
 assert(!dialog.open);
 assert.equal(document.activeElement,x.day);

 reset();
 for(const failure of ['409','403','lost']){
   mode=failure;
   x=await setup('owner',options);
   x.day.onclick();
   const form=x.panel.querySelector('form');
   fields(form).memo.value='퇴근 확인';
   const before=writes.length;
   const pending=submit(form);
   await submit(form);
   await pending;
   await flush();
   assert.equal(writes.length,before+1);
   assert(x.panel.open);
   assert.equal(fields(form).memo.value,'퇴근 확인');
   assert.match(content(x.panel),failure==='lost'?/처리 결과/:failure==='403'?/권한/:/새로 고침/);
   if(failure==='lost'){
     await submit(form);
     assert.equal(writes.length,before+1);
     assert(button(x.panel,'기록 수정').disabled);
   }
 }
 assert.equal(saved,0);
 reset();
 x=await setup('owner',options);
 x.host.scrollTop=240;
 x.day.onclick();
 const update=x.panel.querySelector('form');
 fields(update).memo.value='퇴근 확인';
 await submit(update);
 assert.deepEqual(writes[0],{path:'/b%2F1/attendance/records/r%2F1',method:'PUT',payload:{
   employee_email:'a@x',employee_name:'김직원',branch:'본점',work_date:date,status:'approved',
   start_at:'09:00',end_at:'17:30',break_minutes:60,memo:'퇴근 확인',hourly_wage:13000}});
 assert.equal(saved,1);
 assert(!x.panel.open);
 x.host.scrollTop=0;
 const replacement=new El('button');
 replacement.dataset.day=date;
 x.host.days=[replacement];
 await button(x.bar,'새로 고침').onclick();
 assert.equal(x.host.scrollTop,240);
 assert.equal(document.activeElement,replacement);
 assert(!x.panel.open);

 reset();
 status.blockers.open_records=1;
 x=await setup('owner',{records:[{...record,end_at:'09:00',worked_minutes:0}]});
 button(x.bar,'퇴근 누락 1건').onclick();
 assert(x.panel.open);
 assert.equal(fields(x.panel.querySelector('form')).end_at.value,'');
 reset();
 x=await setup('owner',{records:[record]});
 x.day.onclick();
 assert.match(content(x.panel),/확정/);
 assert(x.panel.querySelector('form').hidden);
 button(x.panel,'시간 수정').onclick();
 assert(!x.panel.querySelector('form').hidden);

 for(const [row,label] of [[{...record,status:'pending'},'확인 대기'],[{...record,status:'rejected',memo:'결근(대표 확인)'},'결근']]){
   x=await setup('owner',{records:[row]});
   x.day.onclick();
   assert.match(content(x.panel),new RegExp(label));
   assert(!button(x.panel,'근무 추가'));
 }
 x=await setup('owner',{schedules:[schedule],absenceButtons:[absent]});
 x.day.onclick();
 assert.match(content(x.panel),/근무표대로 출근/);
 assert.match(content(x.panel),/결근으로 변경.*근무 추가/);
 button(x.panel,'근무 추가').onclick();
 const add=x.panel.querySelector('form');
 fields(add).memo.value='근무 확인';
 await submit(add);
 assert.deepEqual(writes[0],{path:'/b%2F1/attendance/records',method:'POST',payload:{
   employee_email:'a@x',employee_name:'김직원',branch:'본점',work_date:date,status:'pending',
   start_at:'09:30',end_at:'17:30',break_minutes:30,memo:'근무 확인'}});
 x.day.onclick();
 context.confirm=()=>false;
 await button(x.panel,'결근으로 변경').onclick();
 assert.equal(writes.length,1);
 context.confirm=()=>true;
 await button(x.panel,'결근으로 변경').onclick();
 assert.deepEqual(writes[1],{path:'/b%2F1/attendance/absence',method:'POST',
   payload:{employee_email:'a@x',work_date:date,action:'mark-absent'}});
 for(const email of ['', 'a***@x','[masked]']){
   x=await setup('owner',{email});
   x.day.onclick();
   assert.match(content(x.panel),/쉬는 날.*이메일/);
   assert(!button(x.panel,'근무 추가'));
 }
 reset();
 items=[request];
 for(const [overrides,notice] of [[{today:'2026-10-01'},'앞으로의'],[{readOnly:true},'조회 전용'],[{},'급여명세'],[{},'확정된 달']]){
   if(notice==='급여명세')status.payroll_locked_employees=[{employee_email:'A@X',status:'paid'}];
   if(notice==='확정된 달')status.status='confirmed';
   x=await setup('owner',{...options,...overrides});
   x.day.onclick();
   assert.match(content(x.panel),new RegExp(notice));
   assert.deepEqual(x.panel.querySelectorAll('button').map(b=>b.textContent),['닫기']);
   assert.equal(x.panel.querySelectorAll('form').length,0);
 }
 reset();
 let visited;
 items=[{...request,employee_email:'other@x'}];
 status.blockers.pending_requests=1;
 x=await setup('owner',{onNavigate:(...args)=>{visited=args;}});
 button(x.bar,'대기 신청 1건').onclick();
 assert.deepEqual(visited,[date,'other@x',undefined]);
 x=await setup('owner',{email:'other@x',selectedDay:date});
 assert(x.panel.open);
 assert(button(x.panel,'승인'));
 reset();
 status.blockers.open_records=1;
 const masked={...open,employee_email:'[MASKED]',employeeKey:'key-B'};
 x=await setup('owner',{employeeKey:'key-A',allRecords:[masked],onNavigate:(...args)=>{visited=args;}});
 button(x.bar,'퇴근 누락 1건').onclick();
 assert.deepEqual(visited,[date,'[MASKED]','key-B']);
 x=await setup('owner',{employeeKey:'key-B',email:'[MASKED]',records:[masked],selectedDay:date,
   resolveEmployee:async()=>({email:'other@x',name:'직원 B',branch:'지점 B'})});
 assert(x.panel.open);
 assert.match(content(x.panel),/직원 B/);
 const resolved=x.panel.querySelector('form');
 fields(resolved).end_at.value='18:00';
 fields(resolved).memo.value='퇴근 확인';
 await submit(resolved);
 assert.equal(writes[0].payload.employee_email,'other@x');
 x=await setup('owner',{email:'[MASKED]',records:[masked]});
 x.day.onclick();
 assert(!x.panel.querySelector('form'));
 assert.match(content(x.panel),/이메일을 확인할 수 없어/);
}
(async()=>{
 reset();
 items=[request];
 status.blockers.pending_requests=1;
 let x=await setup();
 assert(x.day.children[0].textContent.includes('신청 1건'));
 assert(button(x.bar,'이 달 확정').disabled);
 assert(button(x.bar,'대기 신청 1건'));
 x.day.onclick();
 let a=x.panel.querySelector('article');
 assert.equal(a.querySelector('form').hidden,true);
 await button(a,'승인').onclick();
 await flush();
 assert.equal(writes[0].path,'/b%2F1/attendance/corrections/c%2F1/approve');
 assert.equal(writes[0].payload.version,2);
 assert(!x.panel.open);
 assert.equal(saved,1);
 x.day.onclick();
 a=x.panel.querySelector('article');
 button(a,'시간 바꿔 승인').onclick();
 const edit=a.querySelector('form');
 assert.equal(edit.hidden,false);
 await submit(edit);
 await flush();
 assert.equal(writes.length,1);
 assert.match(content(x.panel),/2자 이상/);
 a.querySelector('textarea').value='시간 변경';
 await submit(edit);
 await flush();
 assert.equal(writes[1].payload.start_at,'09:00');
 assert.equal(writes[1].payload.break_minutes,60);
 assert.equal(writes[1].payload.reason,'시간 변경');
 x.day.onclick();
 a=x.panel.querySelector('article');
 await button(a,'반려').onclick();
 assert.equal(writes.length,2);
 a.querySelector('textarea').value='시간 변경';
 await button(a,'반려').onclick();
 await flush();
 assert(writes[2].path.endsWith('/reject'));
 assert.equal(writes[2].payload.reason,'시간 변경');
 reset();
 status.blockers.open_records=1;
 x=await setup();
 assert(button(x.bar,'이 달 확정').disabled);
 assert(button(x.bar,'퇴근 누락 1건'));
 reset();
 x=await setup();
 button(x.bar,'이 달 확정').onclick();
 await flush();
 assert.equal(writes[0].payload.expected_unapproved,3);
 mode='409';
 button(x.bar,'이 달 확정').onclick();
 await flush();
 const error=x.bar.children.find(e=>e.textContent?.startsWith('확정 대상 변경'));
 assert(error?.textContent.includes('새로 고침'));
 assert(!error.textContent.includes('관리자에게'));
 assert(ui.failure({status:409,message:'충돌'}).includes('확정 해제'));
 reset();
 status.status='confirmed';
 status.payroll_locked_employees=[{employee_name:'직원 A',status:'paid'},{employee_name:'직원 B',status:'confirmed'}];
 x=await setup();
 const notice=x.bar.children.findIndex(e=>e.textContent?.includes('직원 A (지급), 직원 B (확정)'));
 assert(notice>=0 && notice<x.bar.children.indexOf(button(x.bar,'확정 해제')));
 assert(!button(x.bar,'이 달 확정'));
 x.day.onclick();
 assert.deepEqual(x.panel.querySelectorAll('button').map(b=>b.textContent),['닫기']);
 button(x.panel,'닫기').onclick();
 button(x.bar,'확정 해제').onclick();
 await flush();
 assert(writes[0].path.endsWith('/reopen'));
 reset();
 x=await setup('viewer');
 assert(!button(x.bar,'이 달 확정'));
 assert(!button(x.bar,'확정 해제'));
 x.day.onclick();
 assert.deepEqual(x.panel.querySelectorAll('button').map(b=>b.textContent),['닫기']);
 await testSheet();
 await testBreakSuggestions();
 await testCorrectedAndDuplicate();
 const html=fs.readFileSync('app/static/apps/obys/admin.html','utf8');
 assert(!html.includes('ObysAttendanceCorrections.mount'));
 assert(html.includes('ObysAttendanceMonthClose.mount'));
 assert(html.includes('const rows=personalAll.filter'));
 assert.equal(ui.allowed({...status,can_confirm:true,blockers:{pending_requests:0,open_records:0}},'2026-12','2026-12-01'),false);
 console.log('PASS month close calendar UI');
})().catch(e=>{console.error(e);process.exitCode=1;});
