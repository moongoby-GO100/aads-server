const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
class El {
 constructor(tag='div'){this.tag=tag;this.style={};this.dataset={};this.children=[];this.isConnected=true;this.value='';}
 set innerHTML(v){this.html=v;this.children=[];this.fields=[...v.matchAll(/data-field="([^"]+)"[^>]*value="([^"]*)"/g)].map(m=>({dataset:{field:m[1]},value:m[2],checkValidity:()=>true}));this.reason={value:''};}
 get innerHTML(){return this.html||'';}
 setAttribute(){} append(...els){this.children.push(...els);for(const e of els)e.parentNode=this;}
 after(e){this.parentNode.append(e);} insertBefore(e){this.append(e);}
 querySelector(s){return s==='[data-reason]'?this.reason:s==='.calendar-grid'?this.calendar:null;}
 querySelectorAll(s){if(s==='[data-field]')return this.fields||[];if(s==='[data-day]')return this.days||[];if(s.includes('data-absence-action'))return [];return this.children.filter(x=>x.tag==='button');}
}
const context={window:{},document:{createElement:t=>new El(t)},confirm:()=>true,prompt:()=> '확정 해제 사유'};
vm.runInNewContext(fs.readFileSync('app/static/apps/obys/modules/attendance-month-close.js','utf8'),context);
const ui=context.window.ObysAttendanceMonthClose, flush=async()=>{for(let i=0;i<8;i++)await new Promise(setImmediate);};
let writes=[],saved=0,mode='',items=[],status;
const reset=()=>{writes=[];mode='';items=[];status={status:'open',can_confirm:true,blockers:{pending_requests:0,open_records:0,unapproved_records:3}};};
async function setup(role='owner'){
 const host=new El(),parent=new El(),calendar=new El();host.calendar=calendar;parent.append(calendar);const day=new El('button');day.dataset.day='2026-10-02';host.days=[day];
 await ui.mount(host,{api:async(path,options)=>{if(options){writes.push({path,payload:JSON.parse(options.body)});if(mode)throw Object.assign(new Error('확정 대상 변경'),{status:Number(mode)});return {};}return path.includes('month-close?')?status:{items};},businessId:'b/1',month:'2026-10',today:'2026-12-01',role,email:'a@x',records:[],schedules:[],onSaved:()=>{saved++;},current:()=>true});
 return {host,day,bar:parent.children[1],panel:parent.children[2]};
}
const button=(el,label)=>el.children.find(e=>e.tag==='button'&&e.textContent===label);
(async()=>{
 reset();items=[{id:'c/1',version:2,kind:'new_entry',employee_email:'a@x',status:'pending',requested:{work_date:'2026-10-02',start_at:'09:00',end_at:'18:00',break_minutes:60}}];status.blockers.pending_requests=1;
 let x=await setup();assert(x.day.children[0].textContent.includes('신청 1건'));assert(button(x.bar,'이 달 확정').disabled);assert(button(x.bar,'대기 신청 1건'));x.day.onclick();let a=x.panel.children.find(e=>e.tag==='article');
 await button(a,'신청대로 반영').onclick();await flush();assert.equal(writes[0].path,'/b%2F1/attendance/corrections/c%2F1/approve');assert.equal(writes[0].payload.version,2);
 button(a,'수정해서 반영').onclick();await flush();assert.equal(writes.length,1);a.reason.value='시간 변경';button(a,'수정해서 반영').onclick();await flush();assert.equal(writes[1].payload.start_at,'09:00');assert.equal(writes[1].payload.break_minutes,60);assert.equal(writes[1].payload.reason,'시간 변경');
 button(a,'반려').onclick();await flush();assert(writes[2].path.endsWith('/reject'));assert.equal(writes[2].payload.reason,'시간 변경');
 reset();status.blockers.open_records=1;x=await setup();assert(button(x.bar,'이 달 확정').disabled);assert(button(x.bar,'퇴근 누락 1건'));
 reset();x=await setup();button(x.bar,'이 달 확정').onclick();await flush();assert.equal(writes[0].payload.expected_unapproved,3);
 mode='409';button(x.bar,'이 달 확정').onclick();await flush();
 const error=x.bar.children.find(e=>e.textContent?.startsWith('확정 대상 변경'));
 assert(error?.textContent.includes('새로 고침'));
 assert(!error.textContent.includes('관리자에게'));
 assert(ui.failure({status:409,message:'충돌'}).includes('확정 해제'));
 reset();status.status='confirmed';status.payroll_locked_employees=[{employee_name:'직원 A',status:'paid'},{employee_name:'직원 B',status:'confirmed'}];
 x=await setup();
 const notice=x.bar.children.findIndex(e=>e.textContent?.includes('직원 A (지급), 직원 B (확정)'));
 assert(notice>=0 && notice<x.bar.children.indexOf(button(x.bar,'확정 해제')));
 assert(!button(x.bar,'이 달 확정'));x.day.onclick();assert(!x.panel.children.some(e=>e.tag==='button'));button(x.bar,'확정 해제').onclick();await flush();assert(writes[0].path.endsWith('/reopen'));
 reset();x=await setup('viewer');assert(!button(x.bar,'이 달 확정'));assert(!button(x.bar,'확정 해제'));x.day.onclick();assert(!x.panel.children.some(e=>e.tag==='button'));
 const html=fs.readFileSync('app/static/apps/obys/admin.html','utf8');assert(!html.includes('ObysAttendanceCorrections.mount'));assert(html.includes('ObysAttendanceMonthClose.mount'));assert(html.includes('const rows=personalAll.filter'));assert.equal(ui.allowed({...status,can_confirm:true,blockers:{pending_requests:0,open_records:0}},'2026-12','2026-12-01'),false);
 console.log('PASS month close calendar UI');
})().catch(e=>{console.error(e);process.exitCode=1;});
