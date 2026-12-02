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
let anomalyFail=false;const anomalies=[{record_id:'r1',employee_email:'a@x',work_date:'2026-10-02',kind:'overlong',detail:'장시간 확인'}];
const reset=()=>{writes=[];mode='';items=[];status={status:'open',can_confirm:true,blockers:{pending_requests:0,open_records:0,unapproved_records:3}};};
async function setup(role='owner'){
 const host=new El(),parent=new El(),calendar=new El();host.calendar=calendar;parent.append(calendar);const day=new El('button');day.dataset.day='2026-10-02';host.days=[day];
 await ui.mount(host,{api:async(path,options)=>{if(options){writes.push({path,payload:JSON.parse(options.body)});if(mode)throw Object.assign(new Error('확정 대상 변경'),{status:Number(mode)});return {};}if(path.includes('/anomalies?')){if(anomalyFail)throw Object.assign(new Error('거부'),{status:403});return {items:anomalies};}return path.includes('month-close?')?status:{items};},businessId:'b/1',month:'2026-10',today:'2026-12-01',role,email:'a@x',records:[{id:'r1',work_date:'2026-10-02',start_at:'09:00',end_at:'23:01'}],schedules:[],onSaved:()=>{saved++;},current:()=>true});
 return {host,day,bar:parent.children[1],panel:parent.children[2]};
}
const button=(el,label)=>el.children.find(e=>e.tag==='button'&&e.textContent===label);
(async()=>{
 reset();let x=await setup();
 assert(x.day.children.some(e=>e.textContent==='이상 1'));
 assert(x.bar.innerHTML.includes('이상항목 1건(확인 권장)'));
 assert.equal(button(x.bar,'이 달 확정').disabled,false);
 x.day.onclick();assert(x.panel.innerHTML.includes('비정상 장시간 · 장시간 확인'));
 assert(x.panel.children.find(e=>e.tag==='form').innerHTML.includes('비정상 장시간'));
 reset();status.status='confirmed';x=await setup();x.day.onclick();
 assert(!x.panel.children.some(e=>e.tag==='form'));
 anomalyFail=true;reset();x=await setup();
 assert.equal((x.bar.innerHTML.match(/이상항목을 불러오지 못했습니다/g)||[]).length,1);
 assert.equal(button(x.bar,'이 달 확정').disabled,false);
 console.log('PASS attendance anomalies UI');
})().catch(e=>{console.error(e);process.exitCode=1;});
