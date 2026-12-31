// 직원 본인의 월별 근무와 신청 이력. 실제 근태는 서버 승인 후에만 변경된다.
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

  const shiftMonth = (month, step) => new Date(Date.UTC(
    Number(month.slice(0,4)), Number(month.slice(5,7)) - 1 + step, 1
  )).toISOString().slice(0,7);
  const monthEnd = month => new Date(Date.parse(shiftMonth(month,1)+"-01T00:00:00Z")-86400000).toISOString().slice(0,10);
  const timeText = value => `${hm(value.start_at)} ~ ${hm(value.end_at)} · 휴게 ${value.break_minutes ?? 0}분`;
  function requestedMinutes(value) {
    const minutes = time => Number(time.slice(0,2)) * 60 + Number(time.slice(3,5));
    const diff = minutes(value.end_at) - minutes(value.start_at);
    return Math.max(0, diff + (diff < 0 ? 1440 : 0) - (value.break_minutes ?? 0));
  }

  function mount({api, $, show, openSheet, closeSheet, now, kst, duration, getClock, getBusiness, reload, busy, lock}) {
    let month = "", day = "", locked = false, days = new Map(), latestMissed = "";
    const today = () => kst(now()).slice(0,10);
    const nextLimit = () => shiftMonth(today().slice(0,7),1);
    const cell = date => $("recordList").querySelector(`[data-day="${date}"]`);
    let generation = 0, loading = false, ready = false, editing = null, selected = "";
    let askedOn = "";
    const base = () => `/${encodeURIComponent(getBusiness())}/attendance`;
    const correction = id => `/records/${encodeURIComponent(id)}/corrections`;
    const message = text => { $("recordMessage").textContent = text; };
    const inHistory = () => !$("attendanceCorrections").hidden;
    const current = entry => Boolean(entry.record?.id && getClock()?.open_record?.id === entry.record.id);
    const readOnly = entry => entry.record && (!entry.record.id || entry.record.legacy_source);

    function controls() {
      const disabled = busy() || loading || !ready;
      for (const id of ["addRecord","sendRecord","withdraw","cancelEdit","late","forgot","custom","endAt","breakMinutes","reason"]) {
        $(id).disabled = disabled;
      }
      $("startAt").disabled = disabled || Boolean(editing?.missed && !canReapply(editing.request));
      $("prevMonth").disabled = busy();
      $("nextMonth").disabled = busy() || month >= nextLimit();
      $("recordTodo").disabled = disabled;
      $("dayDetails").inert = disabled;
      $("reloadRecords").disabled = busy() || loading;
      $("sendMissed").disabled = busy();
      $("recordList").inert = disabled;
    }
    function list() {
      editing = null;
      show("dayDetails",true);
      show("addRecord",false);
      show("editRecord",false);
      $("dayMessage").textContent = "";
    }
    function reset() {
      generation++;
      askedOn = month = day = latestMissed = "";
      days.clear();
      locked = false;
      show("recordTodo",false);
      message("");
      ready = loading = false;
      $("recordList").innerHTML = "";
      show("reloadRecords",false);
      list();
      controls();
    }
    async function pages(path, key, active = () => true) {
      const rows = [];
      let offset = 0;
      while (active()) {
        const suffix = offset ? (path.includes("?") ? "&" : "?") + "offset=" + offset : "";
        const result = await api(path + suffix);
        if (!Array.isArray(result[key])) throw new Error();
        rows.push(...result[key]);
        if (!result.has_more || !result[key].length) break;
        const next = result.next_offset ?? offset + result[key].length;
        if (next <= offset) throw new Error();
        offset = next;
      }
      return rows;
    }
    async function requests(active) {
      const items = await pages(base()+"/corrections","items",active);
      // API 순서는 신청일 내림차순이다. 이미 다시 신청한 이전 버전은 제외한다.
      const superseded = new Set(items.map(row => row.supersedes_id).filter(Boolean));
      return items.filter(row => !superseded.has(row.id));
    }
    function collect(records, schedules, items) {
      const clock = getClock();
      const recent = new Map((clock?.recent || []).map(row => [row.id,row]));
      const missed = new Map((clock?.missed_checkouts || []).map(row => [row.id,row]));
      const shifts = new Map(schedules.map(row => [row.work_date,row]));
      const ids = new Set();
      const entries = [];
      for (const row of records) {
        const raw = row.raw || row;
        const id = row.id || raw.id;
        // 월별 응답에 없는 위치·출퇴근 시각을 같은 기록의 상태에서 보완한다.
        const record = {...recent.get(id), ...raw, id, legacy_source:row.legacy_source || raw.legacy_source};
        if (!record.work_date?.startsWith(month+"-")) continue;
        if (id) ids.add(id);
        const request = id && lastRequest(items,id);
        const shift = shifts.get(record.work_date);
        const missing = missed.get(id);
        const open = record.open || (record.check_in_at && !record.check_out_at);
        const enteredCheckout = Boolean(record.start_at && record.end_at &&
          hm(record.start_at) !== hm(record.end_at) && Number(record.worked_minutes) > 0);
        // 열린 기록은 종료 시각이 시작 시각과 같고 근무분이 0이다.
        const needsEnd = !current({record}) && (missing || (!enteredCheckout &&
          (open || !record.end_at ||
            (hm(record.start_at) === hm(record.end_at) && record.worked_minutes === 0))));
        if (needsEnd) {
          record.suggested_end_at = shift?.end_time || missing?.suggested_end_at;
          record.suggested_break_minutes = shift?.break_minutes ?? missing?.suggested_break_minutes ?? record.break_minutes;
        }
        entries.push({record, value:record, request, missed:Boolean(needsEnd)});
      }
      for (const request of items) {
        if (request.status === "approved" || ids.has(request.record_id)) continue;
        if (request.kind !== "new_entry" && !["pending","rejected"].includes(request.status)) continue;
        const value = decoded(request.requested);
        if (value.work_date?.startsWith(month+"-")) entries.push({request,value});
      }
      entries.sort((a,b) => newest(a.value,b.value));
      days = new Map();
      for (const entry of entries) {
        const date = entry.value.work_date;
        if (!days.has(date)) days.set(date,[]);
        days.get(date).push(entry);
      }
      for (const [date,shift] of shifts) {
        if (!days.has(date)) days.set(date,[{shift, value:{
          work_date:date, start_at:shift.start_time, end_at:shift.end_time, break_minutes:shift.break_minutes
        }}]);
      }
    }
    function status(entry) {
      const {record,request,shift,missed} = entry;
      if (request?.status === "pending") return "wait";
      if (request?.status === "rejected") return "rejected";
      if ((shift || record)?.judgment?.labels?.includes("결근")) return "absent";
      if (missed) return "missed";
      if (current(entry)) return "active";
      if (record?.status === "rejected") return "rejected";
      if (record) return record.status === "approved" ? "ok" : "wait";
      if (request) return "withdrawn";
      if (shift?.judgment?.default_present || shift?.default_present) return "default";
      if (shift?.kind === "work") return "planned";
      return shift ? "off" : "empty";
    }
    const labels = {
      missed:"퇴근 시간을 넣어야 해요", rejected:"반려", wait:"사장님 확인 중", active:"근무 중",
      ok:"확정", default:"근무표대로 출근", absent:"결근", off:"쉬는 날", planned:"예정 근무",
      empty:"기록 없음", withdrawn:"신청 취소"
    };
    function renderList(focusDate) {
      const first = new Date(month+"-01T12:00:00Z");
      const last = Number(monthEnd(month).slice(-2));
      const todayDate = today();
      const missed = [];
      const cells = Array(first.getUTCDay()).fill("<span></span>");
      for (let n=1; n<=last; n++) {
        const date = month+"-"+String(n).padStart(2,"0");
        const states = (days.get(date) || [{}]).map(status);
        const mark = ["missed","rejected","wait","active","ok","default"].find(key => states.includes(key));
        if (mark === "missed") missed.push(date);
        const icon = mark === "missed" || mark === "rejected"
          ? `<span class="need">${mark === "missed" ? "퇴근" : "반려"}</span>`
          : mark ? `<span class="dot ${["wait","active"].includes(mark) ? "wait" : "ok"}"></span>` : "";
        const label = [dateLabel(date)+" "+weekday(date)+"요일", ...new Set(states.map(key => labels[key]))].join(", ");
        const selected = focusDate?.startsWith(month+"-") ? date === focusDate
          : date === todayDate || (n === 1 && !todayDate.startsWith(month));
        const style = date === todayDate ? 'class="today" aria-current="date"' : states.includes("off") ? 'class="off"' : "";
        cells.push(`<button data-day="${date}" ${style} tabindex="${selected ? 0 : -1}" aria-label="${label}">${n}${icon}</button>`);
      }
      $("recordList").innerHTML = cells.join("");
      latestMissed = missed.at(-1);
      show("recordTodo",Boolean(latestMissed));
      $("recordTodo").textContent = `퇴근 시간을 넣을 날이 ${missed.length}일 있어요`;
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
    async function refresh(openDate) {
      if (!getBusiness()) return;
      const token = ++generation, business = getBusiness();
      const active = () => token === generation && business === getBusiness();
      const previous = busy() ? day : document.activeElement?.dataset?.day;
      month ||= today().slice(0,7);
      $("monthTitle").textContent = `${month.slice(0,4)}년 ${Number(month.slice(5))}월`;
      list();
      ready = false;
      loading = true;
      controls();
      if (!busy()) show("recordTodo",false);
      show("reloadRecords",false);
      if (!busy()) message("기록을 불러오고 있어요.");
      const last = monthEnd(month);
      const range = `?from=${month}-01&to=${last}`;
      try {
        const [records,schedules,items,close] = await Promise.all([
          pages(base()+"/records"+range+"&limit=500","records",active),
          pages(base()+"/schedules"+range,"schedules",active),
          requests(active),
          api(base()+"/month-close?month="+month).catch(() => null)
        ]);
        if (!active()) return;
        locked = close?.status === "confirmed" || Boolean(close?.payroll_locked_employees?.length);
        collect(records,schedules,items);
        renderList(previous);
        ready = true;
        message("");
      } catch (error) {
        if (!active()) return;
        message(failure(error,false));
        show("reloadRecords",true);
      } finally {
        if (active()) { loading = false; controls(); }
      }
      if (active() && ready && inHistory()) {
        if (openDate) openDay(openDate);
        else if (previous && !busy()) cell(previous)?.focus({preventScroll:true});
      }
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
    function details(entry) {
      const {record,request,value,shift} = entry;
      const key = status(entry);
      if (key === "absent") return "결근";
      if (key === "active") return `출근 ${hm(record.start_at)}
퇴근한 뒤에 고칠 수 있어요`;
      if (key === "missed") return `출근 ${hm(record.start_at)} · 퇴근 기록 없음`;
      if (key === "off") return "쉬는 날이에요.";
      if (key === "empty") return day > today() ? "등록된 근무가 없어요." : "이날은 기록이 없어요.";
      if (shift) return `${labels[key]}
${timeText(value)}`;
      if (request && request.status !== "approved") {
        const requested = decoded(request.requested);
        const original = decoded(request.original);
        const lines = [];
        if (key === "wait") {
          lines.push(`신청한 근무시간 ${duration(requestedMinutes(requested))} · 사장님이 확인하고 있어요.`);
        } else {
          lines.push(key === "rejected" ? "반려된 신청이에요." : "취소한 신청이에요.");
        }
        lines.push(`신청한 시간 · ${timeText(requested)}`, `신청 이유 · ${request.reason}`);
        if (request.kind !== "new_entry" && (original.start_at || record)) {
          const before = original.start_at ? original : record;
          const originalTime = entry.missed ? `출근 ${hm(before.start_at)} · 퇴근 기록 없음` : timeText(before);
          lines.push(`원래 시간 · ${originalTime}`);
        }
        if (request.decision_reason) lines.push(`처리 사유 · ${request.decision_reason}`);
        else if (key === "rejected") lines.push("반려 이유가 등록되지 않았어요.");
        return lines.join("\n");
      }
      const worked = record.end_at ? duration(record.worked_minutes) : "";
      const summary = worked ? `${worked} 근무했어요.` : "";
      const title = key === "ok" ? `확정된 근무예요. ${summary}`
        : key === "wait" ? `${summary} 사장님이 확인하고 있어요.` : "반려된 기록이에요.";
      const location = record.geofence_result === "outside" ? "\n매장 밖에서 기록"
        : record.geofence_result === "unknown" ? "\n위치 확인 안 됨" : "";
      return `${title.trim()}
출근 ${hm(record.start_at)} · 퇴근 ${hm(record.end_at)} · 휴게 ${record.break_minutes ?? 0}분${location}`;
    }

    function action(entry) {
      if (locked || day > today() || readOnly(entry) || current(entry)) return "";
      if (entry.request?.status === "pending") return "신청 취소";
      if (!entry.record && entry.request && entry.request.kind !== "new_entry") return "";
      if (canReapply(entry.request)) return "다시 보내기";
      if (entry.missed) return "퇴근 시간 넣기";
      if (entry.record && status(entry) !== "absent") return "시간 고치기";
      if (entry.shift?.kind === "work" && status(entry) !== "absent") return "실제 시간이 달라요";
      return "";
    }

    function showDay() {
      list();
      const rows = days.get(day) || [{value:{work_date:day}}];
      const blank = rows.length === 1 && ["off","empty"].includes(status(rows[0]));
      show("addRecord",blank && !locked && day < today());
      $("dayDetails").innerHTML = rows.map((entry,index) => {
        const button = action(entry);
        const unavailable = readOnly(entry) || (!entry.record && entry.request && entry.request.kind !== "new_entry");
        const note = unavailable ? "\n사장님께 문의해 주세요" : "";
        return `<section class="dayEntry"><p>${esc(details(entry)+note)}</p>` +
          (button ? `<button class="sec" data-index="${index}">${button}</button>` : "") + "</section>";
      }).join("") + (locked ? "<p>마감된 달이에요. 사장님께 문의해 주세요</p>" : "");
      $("sheetTitle").focus();
    }

    function openDay(date) {
      if (busy() || !ready || !date?.startsWith(month+"-")) return;
      day = date;
      cell(day)?.focus({preventScroll:true});
      openSheet("dayView",`${dateLabel(day)} ${weekday(day)}요일`);
      showDay();
      const rows = days.get(day);
      if (rows?.length === 1 && (status(rows[0]) === "missed" || rows[0].request?.status === "pending")
          && action(rows[0])) edit(rows[0]);
    }

    function edit(entry) {
      if (!entry || busy() || !ready || loading || locked || day > today() || readOnly(entry) || current(entry)) return;
      editing = entry;
      const {record,request} = entry;
      const pending = request?.status === "pending";
      const missed = entry.missed && !canReapply(request) && !pending;
      const value = canReapply(request) ? decoded(request.requested) : entry.value;
      $("recordDetails").textContent = record || request || entry.shift ? details(entry) : "";
      $("dayMessage").textContent = "";
      show("dayDetails",false);
      show("addRecord",false);
      show("editRecord",true);
      show("editFields",!pending);
      show("withdraw",pending);
      show("reasonChoices",!missed);
      $("editTitle").textContent = action(entry) || "근무 추가하기";
      $("workDate").value = day;
      $("startAt").value = hm(value.start_at);
      $("endAt").value = hm(missed ? record.suggested_end_at : value.end_at);
      $("breakMinutes").value = missed ? record.suggested_break_minutes ?? 0 : value.break_minutes ?? 0;
      $("breakDetails").open = false;
      breakLabel();
      $("reason").value = canReapply(request) ? request.reason : "";
      choose(canReapply(request) ? "custom" : "late");
      controls();
      $("editTitle").focus();
    }
    async function write(path, payload, success = "사장님이 확인하면 반영돼요") {
      if (busy()) return;
      const business = getBusiness();
      const scroll = window.scrollY;
      lock(true);
      if (inHistory()) closeSheet();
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
        } else $("notice").textContent = result;
      } finally {
        lock(false);
        if (business === getBusiness() && inHistory() && ready) {
          cell(day)?.focus({preventScroll:true});
          if (scroll !== window.scrollY) window.scrollTo(0,scroll);
        }
      }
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
      const reason = editing.missed && !canReapply(request) ? "퇴근 버튼을 누르지 못했어요"
        : selected === "custom" ? $("reason").value.trim() : $(selected).textContent;
      if (!reason) { $("dayMessage").textContent = "이유를 적어 주세요."; return; }
      write(record ? correction(record.id) : "/corrections", payloadFor(record,request,{
        work_date:day, start_at:$("startAt").value,
        end_at:$("endAt").value, break_minutes:Number($("breakMinutes").value), reason
      }));
    });
    $("withdraw").addEventListener("click", () => {
      const row = editing?.request;
      if (busy() || !ready || row?.status !== "pending") return;
      write(`/corrections/${encodeURIComponent(row.id)}/withdraw`, {version:row.version, reason:"신청을 취소할게요"}, "신청을 취소했어요.");
    });
    function moveMonth(step) {
      const next = shiftMonth(month,step);
      if (busy() || next > nextLimit()) return;
      month = next;
      $("recordList").innerHTML = "";
      refresh();
    }
    $("prevMonth").addEventListener("click", () => moveMonth(-1));
    $("nextMonth").addEventListener("click", () => moveMonth(1));
    $("recordTodo").addEventListener("click", () => openDay(latestMissed));
    $("recordList").addEventListener("click", event => openDay(event.target.closest("[data-day]")?.dataset.day));
    $("recordList").addEventListener("keydown", event => {
      const delta = {ArrowLeft:-1, ArrowRight:1, ArrowUp:-7, ArrowDown:7}[event.key];
      if (!delta || !event.target.dataset.day) return;
      event.preventDefault();
      const date = new Date(Date.parse(event.target.dataset.day) + delta * 86400000).toISOString().slice(0,10);
      const target = cell(date);
      if (target) {
        event.target.tabIndex = -1;
        target.tabIndex = 0;
        target.focus();
      }
    });
    $("dayDetails").addEventListener("click", event => {
      const row = event.target.closest("[data-index]");
      if (row) edit(days.get(day)?.[Number(row.dataset.index)]);
    });
    $("addRecord").addEventListener("click", () => edit({value:{work_date:day}}));
    $("cancelEdit").addEventListener("click", showDay);
    $("reloadRecords").addEventListener("click", () => reload());
    $("breakMinutes").addEventListener("input", breakLabel);
    $("breakMinutes").addEventListener("invalid", () => { $("breakDetails").open = true; });
    for (const id of ["late","forgot","custom"]) $(id).addEventListener("click", () => choose(id));

    function promptMissed() {
      const clock = getClock();
      const row = [...(clock?.missed_checkouts || [])].sort(newest)[0];
      if (!row || inHistory() || !row.id || row.legacy_source) return;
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
