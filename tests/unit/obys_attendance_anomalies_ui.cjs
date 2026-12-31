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
const context={window:{},document,FormData:class {constructor(form){return form.querySelectorAll('input').map(el=>[el.name,el.value]);}},confirm:()=>true,prompt:()=> '확정 해제 사유'};
vm.runInNewContext(fs.readFileSync('app/static/apps/obys/modules/attendance-month-close.js','utf8'),context);
const ui=context.window.ObysAttendanceMonthClose, flush=async()=>{for(let i=0;i<8;i++)await new Promise(setImmediate);};
let writes=[],saved=0,mode='',items=[],status;
let anomalyFail=false;const anomalies=[{record_id:'r1',employee_email:'a@x',work_date:'2026-10-02',kind:'overlong',detail:'장시간 확인'}];
const reset=()=>{writes=[];mode='';items=[];status={status:'open',can_confirm:true,blockers:{pending_requests:0,open_records:0,unapproved_records:3}};};
async function setup(role='owner'){
 const host=new El(),parent=new El(),calendar=new El();host.calendar=calendar;parent.append(calendar);const day=new El('button');day.dataset.day='2026-10-02';host.days=[day];
 await ui.mount(host,{api:async(path,options)=>{if(options){writes.push({path,payload:JSON.parse(options.body)});if(mode)throw Object.assign(new Error('확정 대상 변경'),{status:Number(mode)});return {};}if(path.includes('/anomalies?')){if(anomalyFail)throw Object.assign(new Error('거부'),{status:403});return {items:anomalies};}return path.includes('month-close?')?status:{items};},businessId:'b/1',month:'2026-10',today:'2026-12-01',role,email:'a@x',records:[{id:'r1',work_date:'2026-10-02',start_at:'09:00',end_at:'23:01'}],schedules:[],onSaved:()=>{saved++;},current:()=>true});
 return {host,day,bar:parent.children[1],panel:parent.children.at(-1)};
}
const button=(el,label)=>el.querySelectorAll('button').find(e=>e.textContent===label);
const content=el=>[el.innerHTML,el.textContent,...el.children.map(content)].join(' ');
(async()=>{
 reset();let x=await setup();
 assert(x.day.children.some(e=>e.textContent==='이상 1'));
 assert(x.bar.innerHTML.includes('이상항목 1건(확인 권장)'));
 assert.equal(button(x.bar,'이 달 확정').disabled,false);
 x.day.onclick();assert(content(x.panel).includes('비정상 장시간 · 장시간 확인'));
 button(x.panel,'시간 수정').onclick();
 assert(x.panel.querySelector('form').innerHTML.includes('비정상 장시간'));
 reset();status.status='confirmed';x=await setup();x.day.onclick();
 assert(!x.panel.querySelector('form'));
 anomalyFail=true;reset();x=await setup();
 assert.equal((x.bar.innerHTML.match(/이상항목을 불러오지 못했습니다/g)||[]).length,1);
 assert.equal(button(x.bar,'이 달 확정').disabled,false);
 console.log('PASS attendance anomalies UI');
})().catch(e=>{console.error(e);process.exitCode=1;});
