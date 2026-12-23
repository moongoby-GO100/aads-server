/* 앱을 열 때만 위치 한 점을 확인한다. 재시도·백그라운드 수집 없음. */
(function (root) {
  "use strict";
  const settingKey = id => `obys_auto_checkin:${id}`;
  const attemptKey = (id, day) => `obys_auto_checkin_attempt:${id}:${day}`;
  function eligible({ enabled, state, permission, attempted, accuracy, verdict }) {
    if (!enabled || state?.consent?.agreed !== true || permission !== "granted" || attempted) return false;
    if (state.open_record || state.can_check_in === false || (state.today || []).some(r => r.check_out_at)) return false;
    if (accuracy !== undefined && (!Number.isFinite(accuracy) || accuracy < 0 || accuracy > 100)) return false;
    if (verdict !== undefined && (verdict.result !== "inside" || !verdict.branch_id ||
        !(state.branches || []).some(b => String(b.id) === String(verdict.branch_id)))) return false;
    return true;
  }
  const checkoutAttemptKey = (id, day) => `obys_auto_checkout_attempt:${id}:${day}`;
  function checkoutEligible({ enabled, state, permission, attempted, accuracy, verdict }) {
    if (!enabled || state?.consent?.agreed !== true || permission !== "granted" || attempted) return false;
    if (!state.open_record || (state.today || []).some(r => r.check_out_at)) return false;
    const elapsed = Date.parse(state.server_time) - Date.parse(state.open_record.check_in_at);
    if (!Number.isFinite(elapsed) || elapsed < 30 * 60 * 1000) return false;
    if (accuracy !== undefined && (!Number.isFinite(accuracy) || accuracy < 0 || accuracy > 100)) return false;
    // 근무 종료 시각이 지난 경우(schedule_end)만 통과. 종료 전 외출(outside)은 퇴근이 아니다.
    if (verdict !== undefined && !(["inside", "outside"].includes(verdict.result) &&
        verdict.auto_checkout_reason === "schedule_end")) return false;
    return true;
  }
  function createRunner({ api, storage, navigator, onSuccess = () => {}, onOutside = () => {}, onError = () => {}, isCurrent = () => true }) {
    let started = false;
    return async function run(businessId, initialState) {
      if (started) return;
      started = true;
      try {
        const state = initialState || await api(`/${encodeURIComponent(businessId)}/attendance/clock/state`);
        if (!state.consent?.agreed) storage.removeItem(settingKey(businessId));
        const permission = await navigator.permissions.query({ name: "geolocation" });
        const day = state.server_time.slice(0, 10); // 서버 KST 날짜
        const checkout = Boolean(state.open_record);
        const allowed = checkout ? checkoutEligible : eligible;
        const key = (checkout ? checkoutAttemptKey : attemptKey)(businessId, day);
        const options = () => ({ enabled: storage.getItem(settingKey(businessId)) === "1", state,
          permission: permission.state, attempted: storage.getItem(key) === "1" });
        const execute = async () => {
          if (!allowed(options()) || !isCurrent()) return;
          // 출근의 기존 시도 정책 유지. 퇴근은 실제 전송 직전에 당일 시도를 기록한다.
          if (!checkout) {
            storage.setItem(key, "1");
            if (storage.getItem(key) !== "1") return;
          }
          let result;
          try {
            const position = await new Promise((resolve, reject) => navigator.geolocation.getCurrentPosition(
              resolve, reject, { enableHighAccuracy: true, timeout: 15000, maximumAge: 0 }));
            const body = { location_consent: true, latitude: position.coords.latitude,
              longitude: position.coords.longitude, accuracy_m: position.coords.accuracy,
              device_info: (navigator.userAgent || "").slice(0, 300), trigger: "auto_open", ...(checkout ? { action: "check_out" } : {}) };
            const ready = { ...options(), attempted: false, accuracy: body.accuracy_m };
            if (!allowed(ready) || !isCurrent()) return;
            const base = `/${encodeURIComponent(businessId)}/attendance`;
            const verdict = await api(`${base}/geofence-check`, { method: "POST", body: JSON.stringify(body) });
            if (checkout && verdict.result === "outside" && !verdict.auto_checkout_reason && isCurrent()) onOutside(verdict);
            if (!allowed({ ...ready, ...options(), attempted: false, verdict }) || !isCurrent()) return;
            if (checkout) {
              storage.setItem(key, "1");
              if (storage.getItem(key) !== "1") return;
            } else body.branch_id = verdict.branch_id;
            result = await api(`${base}/${checkout ? "check-out" : "check-in"}`, { method: "POST", body: JSON.stringify(body) });
          } catch (error) {
            if (Number(error?.status) !== 409 && isCurrent()) await onError(error, { checkout });
            return;
          }
          await onSuccess(result);
        };
        // 탭 간 동시 열기에서도 플래그 검사와 기록을 직렬화한다.
        if (navigator.locks) await navigator.locks.request(key, execute);
        else await execute();
      } catch (_) { /* 자동 실행이 일반 출퇴근 화면을 방해하지 않게 한다. */ }
    };
  }
  function banner(result, document) {
    const record = result.record;
    const section = document.createElement("section");
    section.id = "autoCheckinResult";
    section.setAttribute("role", "status");
    section.style.cssText = "padding:16px;background:#e8f6ef;color:#0f7b52;border-radius:12px;margin:12px;";
    const time = new Date(record.check_out_at || record.check_in_at).toLocaleTimeString("ko-KR", {
      timeZone: "Asia/Seoul", hour: "2-digit", minute: "2-digit", hour12: false });
    section.appendChild(document.createTextNode(`자동 ${record.check_out_at ? "퇴근" : "출근"} 기록됨 · ${time} · ${record.branch} `));
    const link = document.createElement("a");
    link.textContent = "잘못 기록됐나요? 정정 신청";
    link.href = "/static/apps/obys/clock.html#attendanceCorrections";
    link.onclick = () => {
      root.localStorage.setItem("obys_clock_business_id", result.business.id);
    };
    section.appendChild(link);
    (document.querySelector("main") || document.body).prepend(section);
  }
  function outsideNotice(document) {
    const section = document.createElement("section");
    section.id = "autoCheckoutOutsideNotice";
    section.setAttribute("role", "status");
    section.style.cssText = "padding:16px;background:#fff6e0;color:#8a5a00;border-radius:12px;margin:12px;";
    section.appendChild(document.createTextNode("근무 중 외출로 보고 퇴근을 기록하지 않았습니다. 퇴근이면 퇴근 버튼을 누르세요"));
    (document.querySelector("main") || document.body).prepend(section);
  }
  function errorNotice(document, checkout, businessId) {
    document.getElementById("autoCheckinError")?.remove();
    const section = document.createElement("section");
    section.id = "autoCheckinError";
    section.setAttribute("role", "status");
    section.style.cssText = "padding:16px;background:#fff6e0;color:#8a5a00;border-radius:12px;margin:12px;";
    const action = checkout ? "퇴근" : "출근";
    section.appendChild(document.createTextNode(`자동 ${action}에 실패했습니다. 출퇴근 앱에서 기록을 확인한 뒤 직접 ${action}해 주세요. `));
    const link = document.createElement("a");
    link.textContent = "정정·신규 근무 신청하기";
    link.href = "/static/apps/obys/clock.html#attendanceCorrections";
    if (businessId) link.onclick = () => root.localStorage.setItem("obys_clock_business_id", businessId);
    section.appendChild(link);
    (document.querySelector("main") || document.body).prepend(section);
  }
  async function startEmployee() {
    try {
      if (new URLSearchParams(root.location.search).get("preview") === "1") return;
      const storage = root.localStorage;
      const token = ["aads_token", "fb_access_token"].map(k => storage.getItem(k) ||
        root.document.cookie.split(";").map(v => v.trim()).find(v => v.startsWith(k + "="))?.slice(k.length + 1)).find(Boolean);
      if (!token) return;
      async function api(path, options = {}) {
        const response = await root.fetch(`/api/v1/workspaces${path}`, { ...options, cache: "no-store",
          headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
          signal: AbortSignal.timeout(15000) });
        if (!response.ok) throw Object.assign(new Error(String(response.status)), { status: response.status });
        return response.json();
      }
      const session = await api("/session");
      const p = session.permissions || {};
      if (session.entry_tenant_redirect?.tenant_id || p.can_manage_onboarding === true ||
          !(p.role === "employee" || p.employee_request_status === "approved")) return;
      const { businesses } = await api("/businesses");
      const enabled = businesses.filter(b => storage.getItem(settingKey(b.id)) === "1");
      // 여러 사업장 설정 시 저장된 현재 사업장만 사용한다. 임의 사업장 자동 선택 금지.
      const business = enabled.length === 1 ? enabled[0] : enabled.find(b => b.id === storage.getItem("obys_clock_business_id"));
      if (!business) return;
      await createRunner({ api, storage, navigator: root.navigator,
        onSuccess: result => banner(result, root.document),
        onError: (_, { checkout }) => errorNotice(root.document, checkout, business.id),
        onOutside: () => outsideNotice(root.document) })(business.id);
    } catch (_) { /* 앱의 일반 진입에는 영향을 주지 않는다. */ }
  }
  const api = { settingKey, attemptKey, checkoutAttemptKey, eligible, checkoutEligible, createRunner, banner, outsideNotice, errorNotice, startEmployee };
  root.ObysAttendanceAutoCheckin = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (root.document?.currentScript?.hasAttribute("data-employee-auto")) startEmployee();
})(typeof window !== "undefined" ? window : globalThis);
