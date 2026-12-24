(() => {
  "use strict";

  const pending = new Map();
  const manager = role => ["owner", "admin"].includes(role);
  const emailOf = value => String(value || "").trim().toLowerCase();
  const usableEmail = email => /^[^\s@*]+@[^\s@*]+$/.test(email);
  const validDay = value => {
    if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
    const date = new Date(`${value}T00:00:00Z`);
    return !Number.isNaN(date.valueOf()) && date.toISOString().slice(0, 10) === value;
  };
  const scheduleKey = row => `${emailOf(row.employee_email)}|${row.work_date}`;
  const hour = value => /^(?:[01]\d|2[0-3]):[0-5]\d(?::00)?$/.test(value);

  // The host supplies a KST calendar date. UTC arithmetic keeps the browser's timezone out of the range.
  function nextMonth(today) {
    const first = new Date(`${today.slice(0, 7)}-01T00:00:00Z`);
    first.setUTCMonth(first.getUTCMonth() + 1);
    const from = first.toISOString().slice(0, 10);
    first.setUTCMonth(first.getUTCMonth() + 1, 0);
    return {from, to: first.toISOString().slice(0, 10)};
  }

  function contractExclusion(contract, range) {
    if (!contract) return "서명된 계약서 없음";
    const period = contract.contract_period || {};
    if (validDay(period.end_date) && period.end_date < range.from) return "계약 만료";
    if (validDay(period.start_date) && period.start_date > range.to) return "익월 이후 계약 시작";
    if (/상호\s*협의|회차별|해당 없음/.test(contract.basis || "") ||
        (contract.contract_type === "freelancer" && contract.unparseable)) {
      return "협의형·용역 계약";
    }
    const weekdays = contract.suggested?.workdays;
    if (!validDay(period.start_date) || (period.open_ended !== true && !validDay(period.end_date)) ||
        (period.end_date && (!validDay(period.end_date) || period.end_date < period.start_date)) ||
        !Array.isArray(contract.missing) || contract.missing.length ||
        !Array.isArray(weekdays) || !weekdays.length || weekdays.some(day => !contract.pattern?.[day])) {
      const missing = Array.isArray(contract.missing) ? contract.missing.join(", ") : "";
      return missing ? `계약 근무 근거 부족 (${missing})` : "계약 근무 근거 부족";
    }
    return "";
  }

  function buildPlan(employees, contracts, businessId, range, maskEmail) {
    const byEmail = new Map();
    const signed = new Map();
    for (const employee of employees) {
      if (employee.business_id !== businessId || employee.status !== "approved" || employee.deleted_at) continue;
      const email = emailOf(employee.email || employee.employee_email);
      const group = byEmail.get(email) || [];
      group.push(employee);
      byEmail.set(email, group);
    }
    for (const contract of contracts) {
      const email = emailOf(contract.employee_email);
      if (!usableEmail(email) || signed.has(email)) throw new Error("계약서 조회 응답의 직원 정보를 확인할 수 없습니다.");
      signed.set(email, contract);
    }
    const candidates = [], excluded = [];
    let covered = 0;
    for (const email of new Set([...byEmail.keys(), ...signed.keys()])) {
      const group = byEmail.get(email) || [];
      const employee = group[0], contract = signed.get(email);
      const name = employee?.name || employee?.employee_name || contract?.employee_name;
      const label = [name || "이름 미등록", employee?.branch, email && maskEmail(email)].filter(Boolean).join(" · ");
      const reason = !employee ? "현재 사업자 승인 직원 확인 불가" :
        group.some(row => row.employment_status === "separated") ? "퇴사 처리된 직원" :
        group.length !== 1 || !usableEmail(email) ? "직원 식별 근거 부족" : contractExclusion(contract, range);
      if (reason) {
        excluded.push({label, reason});
        continue;
      }

      const {schedules, created, updated, skipped, contract_period: period} = contract;
      if (!Array.isArray(schedules) || created !== schedules.length || updated !== 0 ||
          !Number.isInteger(skipped) || skipped < 0 ||
          new Set(schedules.map(scheduleKey)).size !== schedules.length ||
          schedules.some(row => !validDay(row.work_date) || emailOf(row.employee_email) !== email ||
            row.work_date < range.from || row.work_date > range.to || row.work_date < period.start_date ||
            (period.end_date && row.work_date > period.end_date) || row.kind !== "work" ||
            !hour(row.start_time) || !hour(row.end_time) || !Number.isInteger(row.break_minutes) ||
            row.break_minutes < 0 || row.break_minutes >= 1440)) {
        throw new Error("계약서 조회 응답의 일정 범위를 확인할 수 없습니다.");
      }
      if (schedules.length) {
        candidates.push({email, label, schedules: [...schedules].sort((a, b) => a.work_date.localeCompare(b.work_date))});
      } else if (skipped) {
        covered++;
      } else {
        excluded.push({label, reason: "익월에 해당하는 계약 근무일 없음"});
      }
    }
    return {candidates, excluded, covered};
  }

  async function readPlan({api, financeApi, businessId, maskEmail}, path, range) {
    const [preview, roster] = await Promise.all([
      api(`${path}/from-contracts?${new URLSearchParams(range)}`, {cache: "no-store"}),
      financeApi(`/employees/approved?${new URLSearchParams({business_id: businessId})}`, {cache: "no-store"}),
    ]);
    if (preview.applied !== false || !Array.isArray(preview.employees) || !Array.isArray(roster.employees)) {
      throw new Error("계약서 또는 승인 직원 조회 응답을 확인할 수 없습니다.");
    }
    return buildPlan(roster.employees, preview.employees, businessId, range, maskEmail);
  }

  async function readSaved(api, path, range, selected) {
    const wanted = new Set(selected.flatMap(person => person.schedules.map(scheduleKey)));
    const found = new Set();
    let offset = 0;
    for (;;) {
      const page = await api(`${path}?${new URLSearchParams({...range, offset})}`, {cache: "no-store"});
      if (!Array.isArray(page.schedules) || typeof page.has_more !== "boolean") {
        throw new Error("근무표 재조회 응답을 확인할 수 없습니다.");
      }
      for (const row of page.schedules) {
        const key = scheduleKey(row);
        if (wanted.has(key)) found.add(key);
      }
      if (!page.has_more) return `선택한 ${wanted.size}칸 중 ${found.size}칸 등록 확인`;
      if (!Number.isInteger(page.next_offset) || page.next_offset <= offset) {
        throw new Error("근무표 재조회 위치를 확인할 수 없습니다.");
      }
      offset = page.next_offset;
    }
  }

  function signature(person) {
    return JSON.stringify(person.schedules.map(row =>
      [row.work_date, row.start_time, row.end_time, row.break_minutes, row.branch]));
  }

  function mount(host, options) {
    const {businessId, role, today, api, escapeHtml: esc, current, onSaved} = options;
    if (!host || !businessId || !manager(role)) return;
    const range = nextMonth(today), month = range.from.slice(0, 7);
    const path = `/${encodeURIComponent(businessId)}/attendance/schedules`;
    const selected = new Set();
    let plan = null, busy = false, message = "", problem = "";
    const canAct = () => host.isConnected && current();

    function render() {
      const {candidates = [], excluded = [], covered = 0} = plan || {};
      const total = candidates.reduce((count, person) => count + person.schedules.length, 0);
      const status = plan ? (total ? `누락 ${total}칸 · ${candidates.length}명` : "자동 생성할 누락 일정이 없습니다.") : "";
      host.innerHTML = `<h3>${month} 익월 근무표 점검</h3>
        <p role="status">${esc([message, status, covered ? `추가할 칸 없음 ${covered}명` : ""].filter(Boolean).join(" · "))}</p>
        ${problem ? `<p role="alert">${esc(problem)}</p>` : ""}
        ${candidates.length ? `<p>기존 근무·휴무·휴가를 보존합니다. 직원별 생성안을 확인하고 적용할 직원을 선택하세요.</p>
          <ul>${candidates.map((person, i) => `<li><label class="check-choice"><input type="checkbox" data-next-month-person="${i}" ${selected.has(person.email) ? "checked" : ""} ${busy ? "disabled" : ""}>${esc(person.label)} · ${person.schedules.length}칸</label>
          <details><summary>생성안 보기</summary><ul>${person.schedules.map(row =>
            `<li>${row.work_date} · ${row.start_time.slice(0, 5)}–${row.end_time.slice(0, 5) < row.start_time.slice(0, 5) ? "익일 " : ""}${row.end_time.slice(0, 5)} · 휴게 ${row.break_minutes}분</li>`).join("")}</ul></details></li>`).join("")}</ul>` : ""}
        ${excluded.length ? `<details><summary>자동 생성 제외 ${excluded.length}명</summary><ul>${excluded.map(person =>
          `<li>${esc(person.label)} · ${esc(person.reason)}</li>`).join("")}</ul></details>` : ""}
        <div class="toolbar"><button type="button" class="btn" data-next-month-refresh ${busy ? "disabled" : ""}>다시 점검</button>
        ${candidates.length ? `<button type="button" class="btn primary" data-next-month-apply ${busy || !selected.size ? "disabled" : ""}>선택 직원 일정 생성</button>` : ""}</div>`;
      const applyButton = host.querySelector("[data-next-month-apply]");
      for (const input of host.querySelectorAll("[data-next-month-person]")) {
        input.onchange = () => {
          const email = candidates[Number(input.dataset.nextMonthPerson)].email;
          if (input.checked) selected.add(email);
          else selected.delete(email);
          applyButton.disabled = busy || !selected.size;
        };
      }
      if (applyButton) applyButton.onclick = () => apply(candidates.filter(person => selected.has(person.email)));
      host.querySelector("[data-next-month-refresh]").onclick = () => { if (canAct() && !busy) refresh(); };
    }

    async function refresh() {
      busy = true;
      plan = null;
      selected.clear();
      message = "익월 누락 일정 확인 중…";
      problem = "";
      render();
      try {
        await pending.get(businessId);
        if (!current()) return;
        plan = await readPlan(options, path, range);
      } catch (error) {
        problem = `익월 자동 점검 실패 (${error.message}). 다시 점검하거나 아래 계약서 기준 일정 메뉴를 이용하세요.`;
      } finally {
        busy = false;
        message = "";
        render();
      }
    }

    async function apply(people) {
      if (!people.length || !canAct() || busy || pending.has(businessId)) return;
      const cells = people.reduce((count, person) => count + person.schedules.length, 0);
      if (!window.confirm(`${month} 근무표에 선택 직원 ${people.length}명의 누락 일정 ${cells}칸을 생성할까요? 기존 일정은 보존합니다.`)) return;
      if (!canAct()) return;
      busy = true;
      message = "선택한 생성안 확인 중…";
      problem = "";
      render();
      const operation = async () => {
        const fresh = await readPlan(options, path, range);
        if (!canAct()) {
          message = "화면이 바뀌어 생성 요청을 보내지 않았습니다. 다시 점검하세요.";
          plan = null;
          selected.clear();
          return;
        }
        const currentPlans = new Map(fresh.candidates.map(person => [person.email, signature(person)]));
        if (people.some(person => currentPlans.get(person.email) !== signature(person))) {
          plan = fresh;
          selected.clear();
          message = "계약 또는 근무표가 변경되었습니다. 최신 생성안을 다시 확인하세요.";
          return;
        }

        const employee_emails = people.map(person => person.email);
        let saved = false;
        try {
          const result = await api(`${path}/from-contracts`, {method: "POST", headers: {"Content-Type": "application/json"},
            body: JSON.stringify({...range, employee_emails, overwrite: false})});
          if (result.applied !== true || !Array.isArray(result.employees) ||
              result.employees.some(row => !employee_emails.includes(emailOf(row.employee_email)) || row.updated !== 0 ||
                !Number.isInteger(row.created) || row.created < 0)) throw new Error("서버의 저장 결과를 확인할 수 없습니다.");
          const created = result.employees.reduce((sum, row) => sum + row.created, 0);
          message = `신규 ${created}칸 저장`;
          saved = true;
        } catch (error) {
          message = "";
          problem = `생성 결과 확인 실패 (${error.message}). 재조회 결과를 확인하세요.`;
        }
        selected.clear();
        plan = null;
        if (!current()) return;
        const [savedRows, freshPlan] = await Promise.allSettled([readSaved(api, path, range, people), readPlan(options, path, range)]);
        if (savedRows.status === "fulfilled") message = [message, savedRows.value].filter(Boolean).join(" · ");
        if (savedRows.status === "fulfilled" && freshPlan.status === "fulfilled") plan = freshPlan.value;
        else problem = [problem, "근무표 재조회 실패. 다시 점검하세요."].filter(Boolean).join(" ");
        if (saved && canAct()) onSaved?.(month);
      };
      const request = operation().catch(error => {
        plan = null;
        selected.clear();
        message = "";
        problem = `생성안 재확인 실패 (${error.message}). 다시 점검하세요.`;
      });
      pending.set(businessId, request);
      try {
        await request;
      } finally {
        pending.delete(businessId);
        busy = false;
        render();
      }
    }

    refresh();
  }

  globalThis.ObysAttendanceNextMonth = {mount, nextMonth};
})();
