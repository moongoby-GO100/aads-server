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
  async function mount(host, o) {
    const {api,businessId,month,role,today,records,schedules,email,onSaved,current,allRecords=records,onNavigate,selectedDay,readOnly=false}=o;
    const admin=!readOnly&&['owner','admin'].includes(role), base=`/${encodeURIComponent(businessId)}/attendance`;
    const active=()=>host.isConnected && current();
    const bar=document.createElement('section'), panel=document.createElement('section');
    bar.className=panel.className='section';panel.style.overflowWrap='anywhere';
    if(readOnly){
      const first=new Date(month+'-01T00:00:00Z'), days=new Date(Date.UTC(first.getUTCFullYear(),first.getUTCMonth()+1,0)).getUTCDate();
      const dateOf=row=>String(row.work_date||'').slice(0,10);
      const statusOf=row=>String(row.status||'').trim().toLowerCase();
      const absent=new Set(records.filter(row=>statusOf(row)==='rejected'&&row.memo==='결근(대표 확인)').map(dateOf));
      const worked=records.filter(row=>statusOf(row)==='approved'&&!absent.has(dateOf(row))&&Number(row.worked_minutes)>0);
      const minutes=worked.reduce((sum,row)=>sum+Number(row.worked_minutes),0);
      const approvedDays=new Set(worked.map(dateOf)).size;
      const week=['일','월','화','수','목','금','토'];
      host.innerHTML=`<p class="payroll-calendar-summary">승인 근태 <strong>${approvedDays}일 · ${minutes.toLocaleString('ko-KR')}분</strong>${o.statementWork&&o.statementWork!=='-'?` · 명세 근무시간 <strong>${esc(o.statementWork)}</strong>`:''}</p>
        <div class="calendar-grid" aria-label="${esc(month)} 근태 달력">${week.map(day=>`<span>${day}</span>`).join('')}
        ${'<span></span>'.repeat(first.getUTCDay())}${Array.from({length:days},(_,i)=>{
          const day=month+'-'+String(i+1).padStart(2,'0');
          const schedule=schedules.find(r=>dateOf(r)===day);
          const record=records.find(r=>dateOf(r)===day);
          const label=absent.has(day)?'결근':schedule?.judgment?.status||({approved:'승인',pending:'확인 대기',rejected:'반려'}[record?.status])||(record?'기록 있음':schedule?'근무 예정':'');
          return `<button type="button" class="btn" data-day="${day}" aria-label="${day} ${esc(label)}"><b>${i+1}</b>${label?`<small>${esc(label)}</small>`:''}</button>`;
        }).join('')}</div>`;
    }
    const calendar=host.querySelector('.calendar-grid'); if(!calendar)return;
    if(!readOnly)calendar.parentNode.insertBefore(bar,calendar);
    calendar.parentNode.append(panel);
    let status=readOnly?{}:null, items=[], anomalies=[], anomalyFailed=false, busy=false;
    const names={order_reversed:'순서역전',overlong:'비정상 장시간',duplicate:'중복 기록'};
    const dayAnomalies=day=>anomalies.filter(r=>String(r.work_date).slice(0,10)===day&&(!email||r.employee_email.toLowerCase()===email.toLowerCase()));
    const warnings=rows=>rows.map(r=>`<p>${esc(names[r.kind]||r.kind)} · ${esc(r.detail)}</p>`).join('');
    const oldActions=[...host.querySelectorAll('[data-absence-action],#attendanceManual button')];
    const lock=v=>oldActions.forEach(b=>{b.hidden=v;b.disabled=v;});lock(true);
    const message=document.createElement('p');message.setAttribute('role','status');bar.append(message);
    function fit(){[...bar.querySelectorAll('button'),...panel.querySelectorAll('button,input,textarea')].forEach(b=>{b.style.minHeight='44px';b.style.maxWidth='100%';});}
    async function write(path,payload,method='POST'){
      if(busy||!active()||!admin)return;
      busy=true;fit();try{await api(base+path,{method,headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});if(active())await onSaved();}
      catch(e){if(active())message.textContent=failure(e,admin);}finally{busy=false;}
    }
    function open(day){
      if(!active()||!status)return;
      const closed=status.status==='confirmed', pending=items.filter(r=>dates(r).includes(day)&&(!email||r.employee_email===email)), rows=records.filter(r=>String(r.work_date).slice(0,10)===day);
      const closedNotice=admin?'확정됨 · 수정하려면 이 달을 확정 해제하세요.':'확정됨 · 수정하려면 관리자에게 확정 해제를 요청하세요.';
      panel.innerHTML=`<h3>${esc(day)} · 기록·근무표·신청</h3>${closed?`<p>${closedNotice}</p>`:''}`+schedules.filter(s=>String(s.work_date).slice(0,10)===day).map(s=>`<p>근무표 ${esc(s.start_time)}–${esc(s.end_time)} · ${esc(s.judgment?.status)}</p>`).join('')+rows.map(r=>`<p>기록 ${esc(r.start_at||r.check_in_at)} → ${esc(r.end_at||r.check_out_at||'퇴근 누락')} · ${esc(r.status)}</p>`).join('');
      if(readOnly&&!rows.length&&!schedules.some(s=>String(s.work_date).slice(0,10)===day))panel.innerHTML+='<p>근태 기록과 근무표가 없습니다.</p>';
      panel.innerHTML+=warnings(dayAnomalies(day));
      if(admin&&!closed&&day<=today){
        const existing=oldActions.find(b=>b.dataset.absenceDay===day);if(existing){const b=existing.cloneNode(true);b.hidden=false;b.disabled=false;b.onclick=()=>existing.click();panel.append(b);}
      }
      if(admin&&!closed&&day<=today)for(const r of rows){
        if(!r.id||r.legacy_source)continue;
        const form=document.createElement('form');
        form.innerHTML=warnings(dayAnomalies(day).filter(a=>String(a.record_id)===String(r.id)))+'<h4>기록 수정</h4>'+['start_at','end_at','break_minutes'].map(k=>`<label>${{start_at:'출근',end_at:'퇴근',break_minutes:'휴게(분)'}[k]}<input name="${k}" type="${k==='break_minutes'?'number':'time'}" value="${esc(k==='break_minutes'?r[k]:String(r[k]||'').slice(0,5))}" required ${k==='break_minutes'?'min="0" max="1439"':''}></label>`).join('')+'<label>수정 사유<input name="memo" required minlength="2"></label><button class="btn" type="submit">기록 수정</button>';
        form.onsubmit=e=>{e.preventDefault();if(!form.reportValidity())return;const values=Object.fromEntries(new FormData(form));write('/records/'+encodeURIComponent(r.id),{...r,...values,break_minutes:Number(values.break_minutes)},'PUT');};panel.append(form);
      }
      for(const r of pending){const req=decode(r.requested), article=document.createElement('article');
        article.innerHTML=`<h4>${esc(r.employee_email)} · ${r.kind==='new_entry'?'근무 신청':'정정 신청'}</h4><p>${esc(req.work_date)} ${esc(req.start_at)}–${esc(req.end_at)} · 휴게 ${esc(req.break_minutes)}분</p><p>${esc(r.reason)}</p>`;
        if(admin&&!closed&&day<=today){
          article.innerHTML+=`<label>처리·수정 사유<textarea data-reason maxlength="1000"></textarea></label>`+['work_date','start_at','end_at','break_minutes'].map(k=>`<label>${{work_date:'근무일',start_at:'출근',end_at:'퇴근',break_minutes:'휴게(분)'}[k]}<input data-field="${k}" type="${k==='work_date'?'date':k==='break_minutes'?'number':'time'}" value="${esc(req[k])}" ${k==='break_minutes'?'min="0" max="1439"':''}></label>`).join('');
          for(const [action,label] of [['approve','신청대로 반영'],['edit','수정해서 반영'],['reject','반려']]){const b=document.createElement('button');b.className='btn';b.textContent=label;b.onclick=()=>{const reason=article.querySelector('[data-reason]').value.trim();if(action!=='approve'&&reason.length<2){message.textContent='처리·수정 사유를 2자 이상 입력하세요.';return;}const payload={version:r.version,reason:reason||'신청대로 반영'};if(action==='edit'){for(const input of article.querySelectorAll('[data-field]')){if(!input.value||!input.checkValidity()){message.textContent='시각·휴게 입력을 확인하세요.';return;}payload[input.dataset.field]=input.dataset.field==='break_minutes'?Number(input.value):input.value;}}write(`/corrections/${encodeURIComponent(r.id)}/${action==='edit'?'approve':action}`,payload);};article.append(b);}
        }panel.append(article);
      }fit();
    }
    async function refresh(){
      lock(true);status=null;bar.querySelectorAll('button').forEach(b=>b.disabled=true);try{const [s,res,anomalyResult]=await Promise.all([api(base+'/month-close?month='+encodeURIComponent(month)),api(base+'/corrections'),api(base+'/anomalies?month='+encodeURIComponent(month)).then(data=>({data}),()=>({failed:true}))]);if(!active())return;
        anomalies=anomalyResult.data?.items||[];anomalyFailed=!!anomalyResult.failed;
        status=s;items=res.items.filter(r=>r.status==='pending');
        bar.innerHTML=`<h3>월 확정 · ${esc(month)}</h3><p>${s.status==='confirmed'?`확정됨 · ${esc(s.confirmed_by)} · ${esc(s.confirmed_at)}`:'확정 전'}</p><p>${esc(s.reason)}</p><p>확정하면 승인 대기 기록 ${s.blockers.unapproved_records}건도 함께 승인됩니다.</p>`;bar.innerHTML+=anomalyFailed?'<p>이상항목을 불러오지 못했습니다</p>':`<p>이상항목 ${anomalies.length}건(확인 권장)</p>`;bar.append(message);
        const payrollLocked=s.payroll_locked_employees||[];
        if(admin&&payrollLocked.length){
          const notice=document.createElement('p');
          const employees=payrollLocked.map(r=>`${r.employee_name} (${r.status==='paid'?'지급':'확정'})`).join(', ');
          const when=s.status==='confirmed'?'확정 해제 후에도 다음 직원의 근태는 잠겨 있습니다.':'다음 직원의 근태는 잠겨 있습니다.';
          notice.textContent=`${when} ${employees} · 급여명세 정정 후 수정하십시오.`;
          bar.append(notice);
        }
        const jump=(label,n,day,employeeEmail)=>{const b=document.createElement('button');b.textContent=`${label} ${n}건`;b.onclick=()=>{if(day){if(onNavigate&&employeeEmail&&employeeEmail!==email)onNavigate(String(day).slice(0,10),employeeEmail);else open(String(day).slice(0,10));}else message.textContent='해당 직원·날짜를 선택해 확인한 후 새로 고침하세요.';};bar.append(b);};
        const pending=items.find(r=>dates(r).some(d=>d.startsWith(month))),missing=allRecords.find(r=>String(r.work_date).startsWith(month)&&r.check_in_at&&!r.check_out_at&&r.status!=='rejected');
        jump('대기 신청',s.blockers.pending_requests,pending&&dates(pending).find(d=>d.startsWith(month)),pending?.employee_email);jump('퇴근 누락',s.blockers.open_records,missing?.work_date,missing?.employee_email);
        if(admin){const b=document.createElement('button');b.textContent=s.status==='confirmed'?'확정 해제':'이 달 확정';b.disabled=s.status!=='confirmed'&&!allowed(s,month,today);b.onclick=()=>{if(s.status==='confirmed'){const reason=prompt('확정 해제 사유 (2자 이상)');if(reason?.trim().length>=2)write(`/month-close/${month}/reopen`,{reason:reason.trim()});}else if(confirm(`승인 대기 기록 ${s.blockers.unapproved_records}건을 포함해 ${month}을 확정할까요?`))write(`/month-close/${month}/confirm`,{expected_unapproved:s.blockers.unapproved_records});};bar.append(b);}
        lock(!admin||s.status==='confirmed');
        host.querySelectorAll('[data-day]').forEach(b=>{const pending=items.filter(r=>dates(r).includes(b.dataset.day)&&(!email||r.employee_email===email));const text=badge(pending);if(b.obysRequestBadge)b.obysRequestBadge.remove();if(text){const span=document.createElement('span');span.textContent=text;b.append(span);b.obysRequestBadge=span;}if(b.obysAnomalyBadge)b.obysAnomalyBadge.remove();const n=dayAnomalies(b.dataset.day).length;if(n){const span=document.createElement('span');span.textContent=`이상 ${n}`;b.append(span);b.obysAnomalyBadge=span;}b.onclick=()=>open(b.dataset.day);});bar.append(retry);retry.disabled=false;if(selectedDay?.startsWith(month))open(selectedDay);fit();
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
