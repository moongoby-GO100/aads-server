/* Calendar administration; employee request forms remain independent. */
(() => {
  'use strict';
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const decode = v => typeof v === 'string' ? JSON.parse(v) : (v || {});
  const dates = r => [decode(r.requested).work_date, decode(r.original).work_date].filter(Boolean).map(v=>String(v).slice(0,10));
  const badge = rows => rows.length ? `신청 ${rows.length}건 · 근무 신청 ${rows.filter(r=>r.kind==='new_entry').length} · 정정 ${rows.filter(r=>r.kind!=='new_entry').length}` : '';
  const allowed = (s, month, today) => s.can_confirm === true && s.status !== 'confirmed' && month < today.slice(0,7) && !s.blockers.pending_requests && !s.blockers.open_records;
  function failure(e, admin=false) {
    const reason=e.message || '연결 실패';
    if(Number(e.status)===409) {
      const advice=admin?'':' 확정된 달이면 관리자에게 확정 해제를 요청하세요.';
      return `${reason} · 최신 상태로 새로 고침하세요.${advice}`;
    }
    return `${reason} · ${Number(e.status)===403?'계정·사업자 권한을 확인한 후 새로 고침하세요.':'연결을 확인하고 새로 고침하여 처리 결과를 확인하세요.'}`;
  }
  const dateOf = row => String(row.work_date||'').slice(0,10);
  const address = value => String(value||'').trim().toLowerCase();
  const validEmail = value => /^[^\s@*]+@[^\s@*]+$/.test(value) && !value.includes('[masked]');
  const time = value => String(value||'').slice(0,5);
  const enteredCheckout = row => row.start_at && row.end_at && time(row.start_at)!==time(row.end_at) && Number(row.worked_minutes)>0;
  const absent = row => row.status==='rejected' && row.memo==='결근(대표 확인)';
  const recordStatus = row => absent(row)?'결근':({approved:'확정',pending:'확인 대기',rejected:'반려'}[row.status]||'기록 있음');
  const dayTitle = day => {
    const date=new Date(day+'T00:00:00Z');
    return `${date.getUTCMonth()+1}월 ${date.getUTCDate()}일 ${'일월화수목금토'[date.getUTCDay()]}요일`;
  };
  const hours = row => `${esc(time(row.start_at))}–${esc(time(row.end_at))} · 휴게 ${esc(row.break_minutes??0)}분`;
  const field = (name,label,value,type='time') =>
    `<label>${label}<input required type="${type}" name="${name}" value="${esc(value)}" ${type==='number'?'min="0" max="1439"':''}></label>`;
  function timeFields(row, missing=false) {
    const start=field('start_at','출근',time(row.start_at));
    const end=field('end_at','퇴근',time(row.end_at));
    return `<div class="sheet-fields">${missing?end+start:start+end}${field('break_minutes','휴게(분)',row.break_minutes??0,'number')}</div>`;
  }
  function button(label,action,primary=false) {
    const b=document.createElement('button');
    b.type='button';
    b.textContent=label;
    if(primary)b.className='primary';
    b.onclick=action;
    return b;
  }
  async function mount(host, o) {
    const {api,businessId,month,role,today,records,schedules,email,onSaved,current,allRecords=records,onNavigate,readOnly=false}=o;
    let selectedDay=o.selectedDay;
    const admin=!readOnly&&['owner','admin'].includes(role), base=`/${encodeURIComponent(businessId)}/attendance`;
    const active=()=>host.isConnected && current();
    const bar=document.createElement('section'), panel=document.createElement('dialog');
    bar.className='section';
    panel.className='attendance-sheet';
    panel.setAttribute('role','dialog');
    panel.setAttribute('aria-modal','true');
    panel.setAttribute('aria-labelledby','attendance-sheet-title');
    if(readOnly){
      const first=new Date(month+'-01T00:00:00Z'), days=new Date(Date.UTC(first.getUTCFullYear(),first.getUTCMonth()+1,0)).getUTCDate();
      const statusOf=row=>String(row.status||'').trim().toLowerCase();
      const absentDays=new Set(records.filter(row=>statusOf(row)==='rejected'&&row.memo==='결근(대표 확인)').map(dateOf));
      const worked=records.filter(row=>statusOf(row)==='approved'&&!absentDays.has(dateOf(row))&&Number(row.worked_minutes)>0);
      const minutes=worked.reduce((sum,row)=>sum+Number(row.worked_minutes),0);
      const approvedDays=new Set(worked.map(dateOf)).size;
      const week=['일','월','화','수','목','금','토'];
      host.innerHTML=`<p class="payroll-calendar-summary">승인 근태 <strong>${approvedDays}일 · ${minutes.toLocaleString('ko-KR')}분</strong>${o.statementWork&&o.statementWork!=='-'?` · 명세 근무시간 <strong>${esc(o.statementWork)}</strong>`:''}</p>
        <div class="calendar-grid" aria-label="${esc(month)} 근태 달력">${week.map(day=>`<span>${day}</span>`).join('')}
        ${'<span></span>'.repeat(first.getUTCDay())}${Array.from({length:days},(_,i)=>{
          const day=month+'-'+String(i+1).padStart(2,'0');
          const schedule=schedules.find(r=>dateOf(r)===day);
          const record=records.find(r=>dateOf(r)===day);
          const label=absentDays.has(day)?'결근':schedule?.judgment?.status||(record?recordStatus(record):schedule?'근무 예정':'');
          return `<button type="button" class="btn" data-day="${day}" aria-label="${day} ${esc(label)}"><b>${i+1}</b>${label?`<small>${esc(label)}</small>`:''}</button>`;
        }).join('')}</div>`;
    }
    const calendar=host.querySelector('.calendar-grid'); if(!calendar)return;
    if(!readOnly)calendar.parentNode.insertBefore(bar,calendar);
    calendar.parentNode.append(panel);
    let status=readOnly?{}:null, items=[], anomalies=[], anomalyFailed=false, busy=false;
    const names={order_reversed:'순서역전',overlong:'비정상 장시간',duplicate:'중복 기록'};
    const dayAnomalies=day=>anomalies.filter(r=>dateOf(r)===day&&address(r.employee_email)===employeeEmail);
    const warnings=rows=>rows.map(r=>`<p>${esc(names[r.kind]||'이상항목')} · ${esc(r.detail)}</p>`).join('');
    const oldActions=readOnly?[]:[...host.querySelectorAll('[data-absence-action],#attendanceManual button')];
    let employeeEmail=address(email), employee=null;
    const payrollLocked=()=>status?.payroll_locked_employees?.some(r=>address(r.employee_email)===employeeEmail);
    const lock=v=>oldActions.forEach(b=>{b.hidden=v||!!payrollLocked();b.disabled=b.hidden;});lock(true);
    if(admin&&!validEmail(employeeEmail)&&o.resolveEmployee){
      try {employee=await o.resolveEmployee();}
      catch {employee=null;}
      if(!active())return;
      employeeEmail=address(employee?.email||employee?.employee_email);
    }
    const name=[employee?.name,employee?.employee_name,o.employeeName,records[0]?.employee_name,schedules[0]?.employee_name]
      .find(value=>value && !String(value).includes('@'));
    const employeeName=name||'직원';
    const requestsFor=day=>items.filter(r=>dates(r).includes(day)&&address(r.employee_email)===employeeEmail);
    const message=document.createElement('p');message.setAttribute('role','status');bar.append(message);
    function fit(){bar.querySelectorAll('button').forEach(b=>{b.style.minHeight='44px';b.style.maxWidth='100%';});}
    async function write(path,payload,method='POST'){
      if(busy||!active()||!admin)return;
      busy=true;fit();try{await api(base+path,{method,headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});if(active())await onSaved();}
      catch(e){if(active())message.textContent=failure(e,admin);}finally{busy=false;}
    }
    // 목록에서 타각 시각이 빠진 경우에도 서버의 누락 판정과 미완료 기록을 연결한다.
    function missing(row) {
      if(row.status==='rejected'||row.check_out_at)return false;
      if(row.check_in_at)return true;
      if('check_in_at' in row)return false;
      const schedule=schedules.find(s=>dateOf(s)===dateOf(row)&&(!row.employeeKey||row.employeeKey===o.employeeKey));
      const flagged=schedule?.judgment?.labels?.includes('퇴근누락') || schedule?.judgment?.status?.includes('퇴근누락');
      if(flagged&&String(schedule.action_record?.id)===String(row.id))return true;
      return Boolean(status?.blockers?.open_records&&row.start_at&&time(row.start_at)===time(row.end_at)&&Number(row.worked_minutes)===0);
    }
    function restriction(day) {
      if(readOnly)return '급여 달력은 조회 전용입니다.';
      if(!admin)return '관리자만 근태를 처리할 수 있습니다.';
      if(status.status==='confirmed')return '확정된 달입니다. 수정하려면 이 달을 확정 해제하세요.';
      if(payrollLocked())return '급여명세가 확정 또는 지급되어 근태가 잠겨 있습니다.';
      if(day>today)return '앞으로의 날짜는 조회만 가능합니다.';
      return '';
    }
    function open(day) {
      if(!active()||!status||panel.open)return;
      const trigger=[...host.querySelectorAll('[data-day]')].find(b=>b.dataset.day===day);
      const pending=requestsFor(day), rows=records.filter(r=>dateOf(r)===day);
      const schedule=schedules.find(s=>dateOf(s)===day);
      const work=schedule && (!schedule.kind||schedule.kind==='work');
      const plan=work?{start_at:schedule.start_time,end_at:schedule.end_time,break_minutes:schedule.break_minutes}:null;
      const locked=restriction(day);
      let state=work?(day>today?'근무 예정':'근무표대로 출근'):'쉬는 날';
      if(rows.some(absent)||schedule?.judgment?.labels?.includes('결근'))state='결근';
      else if(rows.some(r=>missing(r)&&enteredCheckout(r)))state='퇴근 시각 확인 필요';
      else if(rows.some(missing))state='퇴근 누락';
      else if(pending.length||rows.some(r=>r.status==='pending'))state='확인 대기';
      else if(rows.length)state=recordStatus(rows[0]);
      let dirty=false, uncertain=false;
      const close=()=>{
        if(busy || dirty && !confirm('입력한 내용을 저장하지 않고 닫을까요?'))return;
        panel.close();
        trigger?.focus({preventScroll:true});
      };
      panel.oncancel=e=>{e.preventDefault();close();};
      panel.onclick=e=>{if(e.target===panel)close();};
      panel.oninput=()=>{dirty=true;};
      panel.onkeydown=e=>{
        if(e.key!=='Tab')return;
        const controls=[...panel.querySelectorAll('button,input,textarea')].filter(el=>!el.disabled&&!el.closest('[hidden]'));
        const first=controls[0], last=controls.at(-1);
        if(document.activeElement===(e.shiftKey?first:last)){
          e.preventDefault();
          (e.shiftKey?last:first).focus();
        }
      };
      panel.innerHTML='';
      const body=document.createElement('div'), header=document.createElement('header');
      body.className='sheet-body';
      header.innerHTML=`<div><h2 id="attendance-sheet-title">${esc(employeeName)} · ${dayTitle(day)}</h2>
        <p class="sheet-state">${state}</p></div>`;
      const dismiss=button('닫기',close);
      header.append(dismiss);
      body.append(header);
      const details=document.createElement('div');
      details.innerHTML=(plan&&!rows.some(r=>missing(r)&&enteredCheckout(r))?`<p>근무표 ${hours(plan)}</p>`:'')+
        (locked?`<p>${locked}</p>`:'')+warnings(dayAnomalies(day));
      body.append(details);
      const error=document.createElement('p');
      error.setAttribute('role','alert');
      function report(text) {
        error.textContent=text;
        error.scrollIntoView({block:'nearest'});
      }
      async function save(path,payload,method='POST') {
        if(busy||uncertain||!active()||!panel.open||restriction(day))return;
        busy=true;
        const controls=panel.querySelectorAll('button,input,textarea');
        controls.forEach(el=>el.disabled=el!==dismiss);
        dismiss.focus({preventScroll:true});
        error.textContent='저장 중입니다…';
        try {
          const saved=await api(base+path,{method,headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
          if(!saved?.record&&!saved?.id&&!saved?.changes)throw new Error('저장 응답을 확인할 수 없습니다.');
        } catch(e) {
          uncertain=!Number(e.status)||Number(e.status)>=500;
          controls.forEach(el=>el.disabled=uncertain&&el!==dismiss);
          report(failure(e,true).replace(/[^\s@]+@[^\s@]+/g,()=>employeeName));
          busy=false;
          return;
        }
        dirty=false;
        busy=false;
        close();
        if(!active())return;
        const positions=[];
        for(let el=host;el;el=el.parentElement)positions.push([el,el.scrollTop,el.scrollLeft]);
        host.obysAttendanceScroll={day,month,employeeEmail,positions};
        try {await onSaved();}
        catch(e){message.textContent='저장했습니다. 달력을 새로 고침하세요.';}
      }
      function block(tag,html) {
        const el=document.createElement(tag);
        el.className='sheet-block';
        el.innerHTML=html;
        body.append(el);
        return el;
      }
      function actions(parent) {
        const group=document.createElement('div');
        group.className='sheet-actions';
        parent.append(group);
        return group;
      }
      function expand(parent,label,form,container=parent) {
        form.hidden=true;
        const toggle=button(label,()=>{
          form.hidden=false;
          toggle.hidden=true;
          form.querySelector('input').focus();
        });
        parent.append(toggle);
        container.append(form);
      }
      for(const r of pending) {
        const req=decode(r.requested), original=decode(r.original);
        const article=block('article',`<h3>${r.kind==='new_entry'?'근무 신청':'정정 신청'}</h3>
          <div class="sheet-compare"><p>원래 시간<br>${original.start_at?hours(original):'기록 없음'}</p>
          <p>신청 시간<br>${esc(req.work_date)}<br>${hours(req)}</p></div><p>${esc(r.reason)}</p>`);
        if(locked)continue;
        const reason=document.createElement('textarea');
        reason.maxLength=1000;
        reason.rows=2;
        const label=document.createElement('label');
        label.textContent='처리·수정 사유';
        label.append(reason);
        article.append(label);
        const edit=document.createElement('form');
        edit.innerHTML=field('work_date','근무일',req.work_date,'date')+timeFields(req);
        function decide(action) {
          const note=reason.value.trim();
          if(action!=='approve'&&note.length<2)return report('처리·수정 사유를 2자 이상 입력하세요.');
          const payload={version:r.version,reason:note||'신청대로 반영'};
          if(action==='edit'){
            if(!edit.reportValidity())return;
            Object.assign(payload,Object.fromEntries(new FormData(edit)));
            payload.break_minutes=Number(payload.break_minutes);
          }
          return save(`/corrections/${encodeURIComponent(r.id)}/${action==='edit'?'approve':action}`,payload);
        }
        const group=actions(article);
        group.append(button('승인',()=>decide('approve'),true));
        expand(group,'시간 바꿔 승인',edit,article);
        group.append(button('반려',()=>decide('reject')));
        const submit=button('수정 승인',null,true);
        submit.type='submit';
        edit.append(submit);
        edit.onsubmit=e=>{e.preventDefault();return decide('edit');};
      }
      function recordForm(parent,row,add=false,duplicate=false) {
        const missed=!add&&missing(row);
        const form=document.createElement('form');
        const suggestBreak=missed&&!enteredCheckout(row)&&Number(row.break_minutes)===0&&schedule?.kind==='work';
        const values=missed&&!enteredCheckout(row)?{...row,end_at:plan?.end_at||'',break_minutes:suggestBreak?plan.break_minutes:row.break_minutes}:row;
        const alerts=add?[]:dayAnomalies(day).filter(a=>String(a.record_id)===String(row.id));
        form.innerHTML=warnings(alerts)+timeFields(values,missed)+
          (suggestBreak?'<p>근무표 기준으로 채웠습니다. 실제와 다르면 고치세요.</p>':'')+
          `<label>${add?'처리':'수정'} 사유<input name="memo" required maxlength="500" minlength="2"></label>`;
        const submit=button(add?'근무 저장':'기록 수정',null,true);
        submit.type='submit';
        form.append(submit);
        form.onsubmit=e=>{
          e.preventDefault();
          if(!form.reportValidity())return;
          const input=Object.fromEntries(new FormData(form));
          if(input.memo.trim().length<2)return report('사유를 2자 이상 입력하세요.');
          const payload={
            employee_email:employeeEmail,employee_name:add?employeeName:row.employee_name||employeeName,
            branch:add?employee?.branch||o.branch||'':row.branch||'',work_date:day,status:add?'pending':row.status,
            ...input,memo:input.memo.trim(),break_minutes:Number(input.break_minutes)
          };
          if(!add)payload.hourly_wage=row.hourly_wage??0;
          return save(add?'/records':'/records/'+encodeURIComponent(row.id),payload,add?'POST':'PUT');
        };
        if(missed&&!duplicate)parent.append(form);
        else expand(parent,add?'근무 추가':'시간 수정',form);
      }
      for(const row of rows) {
        const missed=missing(row);
        const entered=missed&&enteredCheckout(row);
        const duplicate=missed&&rows.some(other=>other!==row&&other.status!=='rejected');
        const record=block('article',`${duplicate?'<p>이날 다른 근무 기록이 있어요. 잘못 찍힌 기록이면 지워 주세요.</p>':''}<h3>근무 기록 · ${entered?'퇴근 시각 확인 필요':missed?'퇴근 누락':recordStatus(row)}</h3>
          <p>${missed&&!entered?esc(time(row.start_at))+' → 퇴근 누락':hours(row)}</p>`);
        if(!locked&&row.id&&!row.legacy_source){
          if(validEmail(employeeEmail))recordForm(record,row,false,duplicate);
          else {
            const notice=document.createElement('p');
            notice.textContent='직원 이메일을 확인할 수 없어 기록을 수정할 수 없습니다.';
            record.append(notice);
          }
          if(missed)record.append(button('잘못 찍힌 기록 지우기',()=>{
            if(confirm(`${employeeName} · ${day} · 출근 ${time(row.start_at)}\n지운 기록은 근무시간에서 빠집니다.`))
              return save('/records/'+encodeURIComponent(row.id),{},'DELETE');
          }));
        }
      }
      if(!locked) {
        const existing=oldActions.find(b=>b.dataset.absenceDay===day);
        if(existing && validEmail(employeeEmail) && address(existing.dataset.employeeEmail)===employeeEmail) {
          const {absenceAction:action,employeeEmail:targetEmail,noSchedule}=existing.dataset;
          const verb={'mark-absent':'결근으로 변경','restore-present':'출근으로 되돌리기','mark-present':'출근으로 처리'}[action];
          if(verb)block('div','').append(button(verb,()=>{
            const note=noSchedule==='true'?'\n근무표 없음 — 09:00 기준으로 기록됩니다':'';
            if(confirm(`${day} ${employeeName} 직원을 ${verb}할까요?${note}`))
              return save('/absence',{employee_email:targetEmail,work_date:day,action});
          }));
        }
        if(day<today&&!rows.length) {
          const extra=block('div','');
          if(!validEmail(employeeEmail))extra.textContent='직원 이메일이 없거나 가려져 있어 근무를 추가할 수 없습니다.';
          else if(!name)extra.textContent='직원 이름을 확인한 후 근무를 추가하세요.';
          else recordForm(extra,plan||{start_at:'09:00',end_at:'18:00',break_minutes:60},true);
        }
      }
      body.append(error);
      panel.append(body);
      panel.showModal();
      panel.scrollTop=0;
      dismiss.focus({preventScroll:true});
      selectedDay=null;
      o.onOpened?.();
    }
    async function refresh(){
      lock(true);status=null;bar.querySelectorAll('button').forEach(b=>b.disabled=true);try{const [s,res,anomalyResult]=await Promise.all([api(base+'/month-close?month='+encodeURIComponent(month)),api(base+'/corrections'),api(base+'/anomalies?month='+encodeURIComponent(month)).then(data=>({data}),()=>({failed:true}))]);if(!active())return;
        anomalies=anomalyResult.data?.items||[];anomalyFailed=!!anomalyResult.failed;
        status=s;items=res.items.filter(r=>r.status==='pending');
        bar.innerHTML=`<h3>월 확정 · ${esc(month)}</h3><p>${s.status==='confirmed'?`확정됨 · ${esc(s.confirmed_by)} · ${esc(s.confirmed_at)}`:'확정 전'}</p><p>${esc(s.reason)}</p><p>확정하면 승인 대기 기록 ${s.blockers.unapproved_records}건도 함께 승인됩니다.</p>`;bar.innerHTML+=anomalyFailed?'<p>이상항목을 불러오지 못했습니다</p>':`<p>이상항목 ${anomalies.length}건(확인 권장)</p>`;bar.append(message);
        const lockedEmployees=s.payroll_locked_employees||[];
        if(admin&&lockedEmployees.length){
          const notice=document.createElement('p');
          const employees=lockedEmployees.map(r=>`${r.employee_name?.includes('@')?'직원':r.employee_name} (${r.status==='paid'?'지급':'확정'})`).join(', ');
          const when=s.status==='confirmed'?'확정 해제 후에도 다음 직원의 근태는 잠겨 있습니다.':'다음 직원의 근태는 잠겨 있습니다.';
          notice.textContent=`${when} ${employees} · 급여명세 정정 후 수정하십시오.`;
          bar.append(notice);
        }
        const jump=(label,n,day,targetEmail,key)=>{
          const b=button(`${label} ${n}건`,()=>{
            if(!day){message.textContent='해당 직원·날짜를 선택해 확인한 후 새로 고침하세요.';return;}
            const date=String(day).slice(0,10);
            const other=key?key!==o.employeeKey:targetEmail&&address(targetEmail)!==employeeEmail;
            if(onNavigate&&other)onNavigate(date,targetEmail||'',key);
            else open(date);
          });
          bar.append(b);
        };
        const pending=items.find(r=>dates(r).some(d=>d.startsWith(month)));
        const missed=allRecords.find(r=>dateOf(r).startsWith(month)&&missing(r));
        jump('대기 신청',s.blockers.pending_requests,pending&&dates(pending).find(d=>d.startsWith(month)),pending?.employee_email);
        jump('퇴근 누락',s.blockers.open_records,missed?.work_date,missed?.employee_email,missed?.employeeKey);
        if(admin){const b=document.createElement('button');b.textContent=s.status==='confirmed'?'확정 해제':'이 달 확정';b.disabled=s.status!=='confirmed'&&!allowed(s,month,today);b.onclick=()=>{if(s.status==='confirmed'){const reason=prompt('확정 해제 사유 (2자 이상)');if(reason?.trim().length>=2)write(`/month-close/${month}/reopen`,{reason:reason.trim()});}else if(confirm(`승인 대기 기록 ${s.blockers.unapproved_records}건을 포함해 ${month}을 확정할까요?`))write(`/month-close/${month}/confirm`,{expected_unapproved:s.blockers.unapproved_records});};bar.append(b);}
        lock(!admin||s.status==='confirmed');
        host.querySelectorAll('[data-day]').forEach(b=>{
          const text=badge(requestsFor(b.dataset.day));
          if(b.obysRequestBadge)b.obysRequestBadge.remove();
          if(text){const span=document.createElement('span');span.textContent=text;b.append(span);b.obysRequestBadge=span;}
          if(b.obysAnomalyBadge)b.obysAnomalyBadge.remove();
          const n=dayAnomalies(b.dataset.day).length;
          if(n){const span=document.createElement('span');span.textContent=`이상 ${n}`;b.append(span);b.obysAnomalyBadge=span;}
          b.onclick=()=>open(b.dataset.day);
        });
        bar.append(retry);
        retry.disabled=false;
        fit();
        const scroll=host.obysAttendanceScroll;
        delete host.obysAttendanceScroll;
        if(scroll?.month===month&&scroll.employeeEmail===employeeEmail){
          host.querySelector(`[data-day="${scroll.day}"]`)?.focus({preventScroll:true});
          for(const [el,top,left] of scroll.positions){el.scrollTop=top;el.scrollLeft=left;}
        }else if(selectedDay?.startsWith(month))open(selectedDay);
      }catch(e){if(active()){message.textContent=failure(e,admin);retry.disabled=false;}}
    }
    if(readOnly){
      host.querySelectorAll('[data-day]').forEach(button=>button.onclick=()=>open(button.dataset.day));
      return;
    }
    const retry=document.createElement('button');retry.textContent='새로 고침';retry.onclick=refresh;message.after(retry);
    await refresh();if(active())bar.append(retry);
  }
  window.ObysAttendanceMonthClose={mount,badge,allowed,failure};
})();
