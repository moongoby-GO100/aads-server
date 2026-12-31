// 직원 본인의 최근 근무와 신청 이력. 실제 근태는 서버 승인 후에만 변경된다.
(() => {
  "use strict";
  const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({
    "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"
  })[c]);
  const hm = value => String(value || "").slice(0,5);
  const decoded = value => typeof value === "string" ? JSON.parse(value) : value || {};
  const dateLabel = day => `${Number(day.slice(5,7))}월 ${Number(day.slice(8,10))}일`;
  const weekday = day => "일월화수목금토"[new Date(day+"T12:00:00Z").getUTCDay()];
  const newest = (a,b) => (b.work_date + b.start_at).localeCompare(a.work_date + a.start_at);
  const canReapply = row => ["rejected","withdrawn"].includes(row?.status);
  const lastRequest = (items, id) => items.find(row => row.record_id === id && row.kind !== "new_entry");

  function mount({api, $, show, openSheet, closeSheet, now, kst, getClock, getBusiness, reload, busy, lock}) {
    let generation = 0, loading = false, ready = false, entries = [], editing = null, selected = "";
    let askedOn = "";
    const base = () => `/${encodeURIComponent(getBusiness())}/attendance`;
    const correction = id => `/records/${encodeURIComponent(id)}/corrections`;
    const message = text => { $("recordMessage").textContent = text; };
    const inHistory = () => !$("attendanceCorrections").hidden;
    const current = entry => entry.record && getClock()?.open_record?.id === entry.record.id;

    function controls() {
      const disabled = busy() || loading || !ready;
      for (const id of ["addRecord","sendRecord","withdraw","cancelEdit","late","forgot","custom","startAt","endAt","breakMinutes","reason"]) {
        $(id).disabled = disabled;
      }
      $("workDate").disabled = disabled || Boolean(editing?.record);
      $("reloadRecords").disabled = busy() || loading;
      $("sendMissed").disabled = busy();
      $("recordList").inert = disabled;
    }
    function list() {
      editing = null;
      show("recordsView",true);
      show("editRecord",false);
      message("");
    }
    function reset() {
      generation++;
      askedOn = "";
      ready = loading = false;
      entries = [];
      $("recordList").innerHTML = "";
      show("reloadRecords",false);
      list();
      controls();
    }
    async function requests() {
      const result = await api(base()+"/corrections");
      if (!Array.isArray(result.items)) throw new Error();
      // API 순서는 신청일 내림차순이다. 이미 다시 신청한 이전 버전은 제외한다.
      const superseded = new Set(result.items.map(row => row.supersedes_id).filter(Boolean));
      return result.items.filter(row => !superseded.has(row.id));
    }
    function renderList(items) {
      const clock = getClock();
      const missed = new Map((clock?.missed_checkouts || []).map(row => [row.id,row]));
      const recent = new Map((clock?.recent || []).map(row => [row.id,row]));
      for (const [id,row] of missed) recent.set(id,row);
      entries = [...recent.values()].map(record => ({
        record, value:record, request:lastRequest(items,record.id), missed:missed.has(record.id)
      }));
      for (const request of items) {
        if (request.status === "approved" || recent.has(request.record_id)) continue;
        if (request.kind !== "new_entry" && request.status !== "pending" && request.status !== "rejected") continue;
        entries.push({request, value:decoded(request.requested)});
      }
      entries.sort((a,b) => newest(a.value,b.value));
      $("recordList").innerHTML = entries.map((entry,index) => {
        const {value,request,record,missed} = entry;
        const pending = request?.status === "pending";
        const fix = missed && !pending;
        const status = pending ? "사장님 확인 중" : fix ? "퇴근 시간 넣기"
          : request?.status === "rejected" || record?.status === "rejected" ? "반려"
          : request?.status === "withdrawn" && !record ? "신청 취소" : record?.status === "approved" ? "확정" : "사장님 확인 중";
        const end = current(entry) ? "근무 중" : record?.open || missed ? "퇴근 기록 없음" : hm(value.end_at);
        const outside = record?.geofence_result === "outside" ? "<small>매장 밖에서 기록</small>" : "";
        return `<button class="rec" data-index="${index}"><span><b>${esc(dateLabel(value.work_date))} ${esc(weekday(value.work_date))}</b>${esc(hm(value.start_at))} ~ ${esc(end)}${outside}</span>` +
          `<em class="${fix ? "fix" : status === "확정" ? "ok" : ""}">${status}</em></button>`;
      }).join("") || "<p>아직 기록이 없어요.</p>";
    }
    function failure(error, writing) {
      if (writing && error.uncertainCommit) return "신청됐을 수 있어요. 다시 보내기 전에 내 기록을 확인해 주세요.";
      if (error.reason) return error.reason;
      if (error.status === 403) return "신청 권한이 없어요. 계정과 매장을 확인해 주세요.";
      if (error.status === 409) return "기록 변경, 중복 신청 또는 급여 마감으로 보낼 수 없어요. 내 기록을 확인해 주세요.";
      if (writing && error.offline) return "인터넷 연결이 끊겨 신청하지 못했어요.";
      if (writing && (!error.status || error.status >= 500)) return "신청됐을 수 있어요. 다시 보내기 전에 내 기록을 확인해 주세요.";
      return writing ? "신청하지 못했어요. 입력한 시간을 확인해 주세요." : "내 기록을 불러오지 못했어요. 다시 시도해 주세요.";
    }
    async function refresh(editId) {
      if (!getBusiness()) return;
      const token = ++generation;
      list();
      ready = false;
      loading = true;
      controls();
      $("recordList").innerHTML = "";
      show("reloadRecords",false);
      message("기록을 불러오고 있어요.");
      try {
        const items = await requests();
        if (token !== generation) return;
        renderList(items);
        ready = true;
        message(getClock() ? "" : "출퇴근 기록을 불러오지 못했어요. 빠진 근무는 추가할 수 있어요.");
        show("reloadRecords", !getClock());
      } catch (error) {
        if (token !== generation) return;
        message(failure(error,false));
        show("reloadRecords",true);
      } finally {
        if (token === generation) { loading = false; controls(); }
      }
      if (ready && editId && inHistory()) edit(entries.find(e => e.record?.id === editId));
    }

    function choose(id) {
      selected = id;
      for (const key of ["late","forgot","custom"]) {
        $(key).classList.toggle("on",key === id);
        $(key).setAttribute("aria-pressed",String(key === id));
      }
      show("reason",id === "custom");
      $("reason").required = id === "custom";
    }
    function breakLabel() {
      $("breakSummary").textContent = `휴게 ${$("breakMinutes").value || 0}분 · 바꾸기`;
    }
    function edit(entry) {
      if (!entry || busy() || !ready || loading) return;
      editing = entry;
      const {record,request,missed} = entry;
      const previous = decoded(request?.requested);
      const pending = request?.status === "pending";
      const unavailable = !record && request && request.kind !== "new_entry";
      const active = current(entry);
      const value = canReapply(request) ? previous : record || {};
      const lines = [];
      if (request && request.status !== "approved") {
        lines.push(`신청한 시간 · ${dateLabel(previous.work_date)} ${hm(previous.start_at)} ~ ${hm(previous.end_at)} · 휴게 ${previous.break_minutes}분`,
          `신청 이유 · ${request.reason}`, `처리 사유 · ${request.decision_reason || (pending ? "사장님 확인 중" : "사유 없음")}`);
      }
      if (active) lines.push("퇴근한 뒤에 고칠 수 있어요");
      else if (unavailable && !pending) lines.push("최근 기록에 없어 사장님께 확인해 주세요.");
      else if (!pending) lines.push(record ? "실제 시간으로 바꿔 주세요" : "빠진 근무를 입력해 주세요");
      $("recordDetails").textContent = lines.join("\n");
      message("");
      show("recordsView",false);
      show("editRecord",true);
      show("dateLine",!record);
      show("editFields",!(pending || unavailable || active));
      show("withdraw",pending);
      $("editTitle").textContent = record ? `${dateLabel(record.work_date)} ${weekday(record.work_date)}요일`
        : request ? "신청한 근무" : "빠진 근무 추가하기";
      $("workDate").value = record?.work_date || value.work_date || "";
      $("startAt").value = hm(value.start_at);
      $("endAt").value = hm(missed && !canReapply(request) ? record.suggested_end_at : value.end_at);
      $("breakMinutes").value = missed && !canReapply(request) ? record.suggested_break_minutes ?? 0 : value.break_minutes ?? 0;
      $("breakDetails").open = false;
      breakLabel();
      $("reason").value = canReapply(request) ? request.reason : "";
      choose(canReapply(request) ? "custom" : "late");
      controls();
      window.scrollTo(0,0);
      $("editTitle").focus();
    }
    async function write(path, payload, success = "사장님이 확인하면 반영돼요") {
      if (busy()) return;
      const business = getBusiness();
      lock(true);
      let result = success;
      try {
        const response = await api(base()+path,{method:"POST",body:JSON.stringify(payload)});
        if (!response?.id) throw new Error();
      } catch (error) {
        result = failure(error,true);
      }
      try {
        if (business !== getBusiness()) return;
        // 쓰기 응답이 사라져도 다시 보내지 않는다. 두 조회는 서로 실패해도 실행한다.
        await reload();
        if (business !== getBusiness()) return;
        if (!inHistory()) await refresh();
        if (inHistory()) {
          message(result + (ready ? "" : " 목록을 다시 조회해 주세요."));
          window.scrollTo(0,0);
        } else $("notice").textContent = result;
      } finally { lock(false); }
    }
    function payloadFor(record, request, values) {
      const payload = {...values};
      if (record && canReapply(request)) payload.supersedes_id = request.id;
      return payload;
    }
    $("editRecord").addEventListener("submit", event => {
      event.preventDefault();
      if (!editing || busy() || loading || !ready || $("editFields").hidden || !$("editRecord").reportValidity()) return;
      const {record,request} = editing;
      const reason = selected === "custom" ? $("reason").value.trim() : $(selected).textContent;
      if (!reason) { message("이유를 적어 주세요."); return; }
      write(record ? correction(record.id) : "/corrections", payloadFor(record,request,{
        work_date:record?.work_date || $("workDate").value, start_at:$("startAt").value,
        end_at:$("endAt").value, break_minutes:Number($("breakMinutes").value), reason
      }));
    });
    $("withdraw").addEventListener("click", () => {
      const row = editing?.request;
      if (busy() || !ready || row?.status !== "pending") return;
      write(`/corrections/${encodeURIComponent(row.id)}/withdraw`, {version:row.version, reason:"신청을 취소할게요"}, "신청을 취소했어요.");
    });
    $("recordList").addEventListener("click", event => {
      const row = event.target.closest("[data-index]");
      if (row) edit(entries[Number(row.dataset.index)]);
    });
    $("addRecord").addEventListener("click", () => edit({}));
    $("cancelEdit").addEventListener("click", list);
    $("reloadRecords").addEventListener("click", () => reload());
    $("breakMinutes").addEventListener("input", breakLabel);
    $("breakMinutes").addEventListener("invalid", () => { $("breakDetails").open = true; });
    for (const id of ["late","forgot","custom"]) $(id).addEventListener("click", () => choose(id));

    function promptMissed() {
      const clock = getClock();
      const row = [...(clock?.missed_checkouts || [])].sort(newest)[0];
      if (!row || inHistory()) return;
      const key = `obys_clock_missed_later:${getBusiness()}:${clock.employee.email_masked || clock.employee.name}`;
      const today = kst(now()).slice(0,10);
      if (askedOn === today || localStorage.getItem(key) === today) return;
      askedOn = today;
      const when = row.work_date === kst(now()-86400000).slice(0,10) ? "어제" : dateLabel(row.work_date);
      $("missedText").textContent = `${dateLabel(row.work_date)} ${hm(row.start_at)}에 출근하고 퇴근 기록이 없어요.`;
      $("missedEnd").value = hm(row.suggested_end_at);
      $("missedBreak").textContent = `휴게 ${row.suggested_break_minutes ?? 0}분`;
      $("later").onclick = () => { localStorage.setItem(key,today); closeSheet(); };
      $("missedView").onsubmit = async event => {
        event.preventDefault();
        if (busy() || !$("missedView").reportValidity() || !$("missedEnd").value) return;
        const end = $("missedEnd").value;
        closeSheet();
        lock(true);
        let previous;
        try {
          previous = lastRequest(await requests(),row.id);
          if (previous?.status === "pending") {
            await reload();
            $("notice").textContent = "이미 사장님이 확인 중이에요.";
            return;
          }
        } catch (error) {
          $("notice").textContent = failure(error,false);
          return;
        } finally { lock(false); }
        await write(correction(row.id),payloadFor(row,previous,{
          work_date:row.work_date, start_at:row.start_at, end_at:end,
          break_minutes:row.suggested_break_minutes ?? 0, reason:"퇴근 버튼을 누르지 못했어요"
        }));
      };
      openSheet("missedView",`${when} 몇 시에\n퇴근하셨어요?`);
    }
    return {refresh, controls, reset, promptMissed};
  }
  window.ObysClockRecords = {mount};
})();
