/* 오비서 V4.1 현재 관리자 화면 — 직원 계약 작성·서명요청·서명본 관리.
 *
 * PRD AADS-LAYOUT-025(obys-admin-contract-prd v1.0.1) 구현. 기존 관리화면으로 이동하지 않고
 * 직원 현황(employees)과 계약·인사증빙(hr-docs) 두 진입점이 같은 편집기를 연다.
 *
 * 서버 API (DB 스키마 변경 없음):
 *   GET  /employees/approved                      승인 직원(회사·점포 연결)
 *   GET  /employees/archived                      보관(삭제)된 직원 목록
 *   DELETE /employees/approved/{id}, POST …/{id}/restore  직원 보관·복구
 *   GET  /tenant-registry/businesses              회사(사업자) 목록 — 실패해도 편집기는 열린다
 *   GET  /contracts/creation-reference            작성 권한으로 현재 통장 정보 확인
 *   GET  /contracts, POST /contracts              목록·저장(서버 validator 가 최종 판정)
 *   GET  /contracts/{id}/signature-duplicate-check 발송 전 같은 사업장 중복 계정 경고(차단 아님)
 *   POST /contracts/{id}/request-signature        서명요청 — 계약 결과와 notify.status 가 따로 온다
 *   POST /contracts/{id}/resend-signature-notice  알림만 재전송(계약을 새로 만들지 않는다)
 *   GET  /contracts/{id}/signed-pdf               서명본 PDF
 *   POST /contracts/{id}/signed-pdf/link          서명본 PDF 1회용 열기 링크(휴대폰·앱 안 브라우저)
 *   POST /contracts/{id}/signed-pdf/regenerate    서명본 PDF 재생성
 * 양식·검증·미리보기는 modules/contract-core.js(기존 화면과 같은 코드)를 쓴다.
 *
 * 개인정보는 브라우저 저장소에 남기지 않는다. 작성 중 값은 이 창의 메모리에만 있고,
 * URL 에는 계약/입사요청 ID 만 남긴다(새로고침 시 서버에서 다시 읽는다).
 */
(function () {
  "use strict";
  const C = window.ObysContractCore;
  if (!C) return;
  const esc = C.escapeHtml;
  const SCH = window.ObysContractSchedule || null;
  const AUTO = window.ObysContractAutofill || null;

  const ROUTES = new Set(["employees", "hr-docs"]);
  const S = { ctx: null, employees: [], archived: [], archivedError: "", contracts: [], businesses: [], loadedAt: 0, loading: null, loadError: null, filter: "all" };
  let E = null; // 열린 편집기 상태
  let dialog = null;

  // 화면 표시 이름 = 서버/기존 validator 의 누락 항목 이름. 오류가 오면 이 이름으로 칸을 찾는다.
  const FIELDS = [
    { g: "basic", name: "contractType", label: "계약 유형", type: "select", options: () => Object.entries(C.contractTypeLabels) },
    { g: "basic", name: "contractDate", label: "계약 작성일", type: "date" },
    { g: "basic", name: "startDate", label: "입사일", type: "date", altLabels: ["용역 시작일"] },
    { g: "basic", name: "endDate", label: "계약 종료일", type: "date", hint: "기간의 정함이 없으면 비워 둡니다." },
    { g: "basic", name: "workplace", label: "근무장소", type: "text", altLabels: ["용역 수행장소/방식"] },
    { g: "basic", name: "workplaceSizeCategory", label: "상시근로자 수", type: "select", options: () => [["under_5", "5인 미만"], ["five_plus", "5인 이상"], ["over_5", "5인 이상(기존값)"]] },
    { g: "basic", name: "jobDescription", label: "업무내용", type: "textarea", altLabels: ["용역 업무내용"] },
    { g: "wage", name: "wageType", label: "임금 산정 방식", type: "select", options: () => Object.entries(C.wageTypeLabels) },
    { g: "wage", name: "feeBasis", label: "산정 기준", type: "select", only: "freelancer", options: () => C.FREELANCER_FEE_BASES.map(key => [key, C.feeBasisLabels[key]]) },
    { g: "wage", name: "wage", label: "확정 임금", type: "number", altLabels: ["확정 용역비", "확정 시급", "확정 일급", "월 용역비"], hint: "시급·월급·용역비 금액을 원 단위로 입력합니다. 기본값을 넣지 않습니다." },
    { g: "wage", name: "mealProvision", label: "식사 제공", type: "select", options: () => [["employer_meal", "사용자가 식사 제공"], ["cash_no_meal", "식사 미제공·현금 식대"]] },
    { g: "wage", name: "baseSalary", label: "과세 기본급", type: "number", hint: "월급제에서 확정 임금 − 비과세 식대 − 기타 과세수당으로 자동 계산됩니다(직접 고치지 않습니다)." },
    { g: "wage", name: "nonTaxMealAllowance", label: "비과세 식대", type: "number" },
    { g: "wage", name: "taxableAllowance", label: "기타 과세수당", type: "number" },
    { g: "wage", name: "payDate", label: "급여지급일", type: "text" },
    { g: "wage", name: "bankName", label: "은행명", type: "text" },
    { g: "wage", name: "bankAccountHolder", label: "예금주", type: "text" },
    { g: "wage", name: "bankAccountNumber", label: "계좌번호", type: "text", hint: "통장 판독이 안 되면 직접 입력하십시오. 마스킹된 번호는 저장할 수 없습니다." },
    { g: "wage", name: "payMethod", label: "지급방법", type: "text" },
    { g: "wage", name: "wageComposition", label: "임금 구성/공제", type: "textarea" },
    { g: "wage", name: "probationPeriod", label: "수습", type: "textarea" },
    { g: "work", name: "workDays", label: "근무일/요일", type: "text" },
    { g: "work", name: "workTime", label: "근무시간", type: "text" },
    { g: "work", name: "restTime", label: "휴게시간", type: "text" },
    { g: "work", name: "weeklyHours", label: "주 소정근로시간", type: "text", hint: "예: 주 20시간 — '주 N시간' 형식이면 최저임금 검사가 함께 됩니다." },
    { g: "work", name: "dailyWorkSchedule", label: "근로일별 근로시간", type: "textarea", hint: "단시간 근로자는 요일별 시작·종료·휴게를 적습니다. 점포가 다르면 줄을 나눕니다." },
    { g: "work", name: "holidays", label: "휴일/주휴", type: "text" },
    { g: "work", name: "overtimeTerms", label: "연장·야간·휴일근로", type: "textarea" },
    { g: "work", name: "leaveTerms", label: "연차/휴가/결근", type: "textarea" },
    { g: "terms", name: "employmentTaxType", label: "신고 구분", type: "select", options: () => Object.entries(C.employmentTaxTypeLabels), hint: "계약 유형에 맞춰 자동으로 정해집니다." },
    { g: "terms", name: "insuranceTerms", label: "4대보험/세무 처리", type: "textarea" },
    { g: "terms", name: "mealUniformTerms", label: "식대·유니폼·보건증", type: "textarea" },
    { g: "terms", name: "terminationTerms", label: "계약 해지/기성정산 기준", type: "textarea" },
    { g: "terms", name: "confidentialityTerms", label: "비밀유지/자료보호", type: "textarea" },
    { g: "terms", name: "freelancerScope", label: "용역 업무범위/산출물", type: "textarea", only: "freelancer" },
    { g: "terms", name: "freelancerSettlementTerms", label: "용역비 정산/해지", type: "textarea", only: "freelancer" },
    { g: "terms", name: "terms", label: "추가 특약", type: "textarea" },
    { g: "employee", name: "employeeName", label: "직원명", type: "text" },
    { g: "employee", name: "employeeEmail", label: "직원 이메일", type: "text", readonly: true },
    { g: "employee", name: "employeePhone", label: "근로자 연락처", type: "text" },
    { g: "employee", name: "employeeResidentNo", label: "근로자 주민등록번호", type: "password" },
    { g: "employee", name: "employeeAddress", label: "근로자 주소", type: "text" },
    { g: "employee", name: "employeeNationality", label: "국적", type: "text" },
    { g: "employee", name: "foreignWorker", label: "외국인 근로자", type: "select", options: () => [["false", "해당 없음"], ["true", "외국인 근로자"]] },
    { g: "employee", name: "visaStatus", label: "체류자격", type: "text" },
    { g: "employee", name: "foreignRegistrationNoMasked", label: "외국인등록번호(마스킹)", type: "text" },
    { g: "employee", name: "minorGuardianName", label: "친권자/후견인 성명", type: "text" },
    { g: "employee", name: "minorGuardianPhone", label: "친권자/후견인 연락처", type: "text" },
    { g: "employee", name: "minorGuardianConsent", label: "친권자/후견인 동의서 확인", type: "select", options: () => [["not_applicable", "해당 없음(18세 이상)"], ["confirmed", "동의서 확인함"]] },
    { g: "employer", name: "employerName", label: "사용자 상호", type: "text" },
    { g: "employer", name: "employerRegistrationNo", label: "사업자등록번호", type: "text" },
    { g: "employer", name: "employerRepresentative", label: "대표자", type: "text" },
    { g: "employer", name: "employerPhone", label: "사용자 연락처", type: "text" },
    { g: "employer", name: "employerAddress", label: "사용자 주소", type: "text" }
  ];
  const GROUPS = [
    ["basic", "계약 기본"], ["wage", "임금"], ["work", "근무시간·휴일"], ["terms", "보험·조항"],
    ["employee", "근로자 인적사항 (가입·입사서류에서 자동 채움)"], ["employer", "사용자(사업자) 정보 (비워 두면 사업자 등록정보로 자동 채움)"]
  ];
  const FIELD_BY_LABEL = new Map();
  FIELDS.forEach(f => [f.label, ...(f.altLabels || [])].forEach(label => FIELD_BY_LABEL.set(label, f.name)));
  const NUMERIC = new Set(["wage", "baseSalary", "nonTaxMealAllowance", "taxableAllowance"]);
  const EMPLOYER_FIELDS = ["employerName", "employerRegistrationNo", "employerRepresentative", "employerAddress"];
  // 서버 기본값이 실제 금액을 정하면 안 된다(PRD: 실제 금액 기본값 추정 금지).
  const NO_DEFAULT = new Set(["wage", "baseSalary"]);
  // 월급제 임금 구성(과세 기본급·비과세 식대·기타 과세수당). 월급제가 아니면 숨기고 값을 비운다.
  const WAGE_SPLIT_FIELDS = ["baseSalary", "nonTaxMealAllowance", "taxableAllowance"];
  const WAGE_TRIGGERS = new Set(["wage", "wageType", "feeBasis", "mealProvision", "taxableAllowance", "nonTaxMealAllowance"]);
  // 금액 칸의 표시 이름·안내는 임금 방식을 따른다. 서버 누락 항목 이름("확정 임금")은 FIELDS 의 label 로 계속 찾는다.
  const WAGE_LABELS = {
    hourly: ["시급", "1시간당 금액을 원 단위로 입력합니다. 기본임금·주휴수당·가산수당·월 예상 총액이 자동 계산됩니다."],
    daily: ["일급", "1일 금액을 원 단위로 입력합니다. 근무일 수 기준 월 예상액과 주휴수당이 자동 계산됩니다."],
    monthly: ["월 총액", "식대·수당을 포함한 월 총액을 원 단위로 입력합니다. 과세 기본급은 월 총액 − 비과세 식대 − 기타 과세수당으로 자동 계산됩니다."]
  };
  const SERVICE_LABELS = {startDate:"용역 시작일",endDate:"용역 종료일",workplace:"용역 수행장소/방식",jobDescription:"용역 업무내용",wageType:"용역비 산정 방식",wage:"확정 용역비",payDate:"용역비 지급일",wageComposition:"용역비 구성/원천징수",workDays:"수행 일정",workTime:"수행 시간(별도 합의)",restTime:"휴식",weeklyHours:"수행 회차 기준",dailyWorkSchedule:"수행 일정 상세",holidays:"휴일 규정",overtimeTerms:"추가 수행",leaveTerms:"일정 변경",insuranceTerms:"세무 처리"};
  // 3.3% 용역비 칸의 안내 — 산정 기준별로 금액이 무엇인지, 어떻게 정산되는지 알려 준다.
  const FEE_HINTS = {
    lump: "이번 용역의 확정 금액을 원 단위로 입력합니다. 정산 때마다 확정 금액을 직접 입력합니다.",
    hourly: "1시간당 금액을 원 단위로 입력합니다. 승인된 근태 시간(분 단위)으로 정산하며 2026년 최저임금 10,320원 미만이면 경고합니다.",
    daily: "1일 금액을 원 단위로 입력합니다. 승인된 근태 일수로 정산합니다.",
    monthly: "매월 지급할 정액을 원 단위로 입력합니다. 정산월마다 이 금액이 자동으로 들어갑니다."
  };
  const isFreelancerNow = () => E?.values?.contractType === "freelancer";
  const feeBasisNow = () => C.feeBasisOf("freelancer", E?.values?.wageType, E?.values?.feeBasis);
  function wageLabelOf(field) {
    if (field.name === "wage" && isFreelancerNow()) return C.feeRateLabels[feeBasisNow()] || SERVICE_LABELS.wage;
    if (E?.values?.contractType === "freelancer" && SERVICE_LABELS[field.name]) return SERVICE_LABELS[field.name];
    const pair = field.name === "wage" ? WAGE_LABELS[E?.values?.wageType] : null;
    return pair ? pair[0] : field.label;
  }
  const EMPLOYER_MEAL_NOTE = "회사가 식사를 제공하면 현금 식대는 비과세가 안 됩니다";
  const PASS_THROUGH = ["employeeBirthDate", "residentNoMasked", "bankAccountMasked", "healthCertificateValidUntil", "onboardingDocumentSummary", "amendsContractId"];
  // 추천값이 없는 필수값의 안내. 생년월일·주소·임금은 추정하지 않는다(시급제 최저시급만 버튼으로 제안).
  const NO_SUGGEST_HINT = {
    employeeResidentNo: "13자리를 입력하십시오. 등록된 번호를 사용할 때는 비워 두십시오.",
    employeeAddress: "입사서류(주민등록등본)나 직원에게 확인해 입력하십시오.",
    wage: "실제 임금을 직접 입력하십시오."
  };

  // ---------- 월급제 임금 자동 분배 ----------
  /** 사용자가 직접 고친 값만 manual 로 취급한다(식대). 자동 값은 임금이 바뀌면 따라간다. */
  function wageSplitPatch(values, manual, autoComposition, skipName) {
    const split = C.splitMonthlyWage({
      wageType: values.wageType, wage: values.wage, mealProvision: values.mealProvision,
      taxableAllowance: values.taxableAllowance,
      nonTaxMealAllowance: manual.has("nonTaxMealAllowance") ? values.nonTaxMealAllowance : null
    });
    const patch = {};
    if (!split.applies) return { split, patch };
    patch.baseSalary = split.total > 0 && !split.error ? String(split.base) : "";
    if (split.total > 0) {
      patch.nonTaxMealAllowance = String(split.meal);
      if (String(values.taxableAllowance ?? "").trim() === "") patch.taxableAllowance = "0";
      const current = String(values.wageComposition ?? "").trim();
      const defaults = C.defaultsFor(values.contractType || "part_time", values.employmentTaxType || "four_insurance");
      const isAuto = !current || current === autoComposition || current === String(defaults.wageComposition || "").trim() || (Boolean(split.composition) && current === split.composition);
      if (isAuto && split.composition && !autoOn()) patch.wageComposition = split.composition;
    }
    if (skipName) delete patch[skipName];
    return { split, patch };
  }
  /** 저장된 초안을 열 때: 식대가 자동 규칙값과 다르면 사용자가 정한 값으로 보고 덮어쓰지 않는다. */
  function wageManualFor(values) {
    const manual = new Set();
    const meal = String(values.nonTaxMealAllowance ?? "").trim();
    if (meal !== "" && values.wageType === "monthly" && values.mealProvision === "cash_no_meal") {
      const cap = Math.min(C.NON_TAX_MEAL_LIMIT, Math.round(Number(values.wage) || 0));
      if (Number(meal) !== cap) manual.add("nonTaxMealAllowance");
    }
    return manual;
  }
  function syncWageAuto(skipName) {
    if (!E || readOnly()) return;
    if (E.values.wageType !== "monthly") {
      WAGE_SPLIT_FIELDS.forEach(name => { E.values[name] = ""; });
      E.wageManual.clear();
      return;
    }
    const { patch } = wageSplitPatch(E.values, E.wageManual, E.autoComposition, skipName);
    Object.assign(E.values, patch);
    if (patch.wageComposition !== undefined) E.autoComposition = patch.wageComposition;
  }
  function wageNoteHtml() {
    if (!E || E.values.wageType !== "monthly") return "";
    const { split } = wageSplitPatch(E.values, E.wageManual, E.autoComposition);
    const parts = [];
    if (E.wageNotice) parts.push(`<div class="cv41-alert warn" role="status">${esc(E.wageNotice)}</div>`);
    if (split.error) {
      parts.push(`<div class="cv41-alert bad" role="alert">${esc(split.error)}</div>`);
    } else if (split.total > 0) {
      const sum = ["baseSalary", "nonTaxMealAllowance", "taxableAllowance"].reduce((acc, name) => acc + (Number(E.values[name]) || 0), 0);
      if (sum !== split.total && !readOnly()) {
        parts.push(`<div class="cv41-alert warn" role="status">과세 기본급 + 비과세 식대 + 기타 과세수당(${esc(C.formatMoney(sum))})이 확정 임금(${esc(C.formatMoney(split.total))})과 맞지 않습니다. <button class="btn" type="button" data-cv41-wage-fit>자동 맞춤</button></div>`);
      } else {
        parts.push(`<small>확정 임금 ${esc(C.formatMoney(split.total))} = 과세 기본급 ${esc(C.formatMoney(split.base))} + 비과세 식대 ${esc(C.formatMoney(split.meal))} + 기타 과세수당 ${esc(C.formatMoney(split.allowance))}</small>`);
      }
    }
    return parts.join("");
  }
  function syncWageDom(activeInput) {
    if (!dialog || !E) return;
    [...WAGE_SPLIT_FIELDS, "wageComposition"].forEach(name => {
      const el = dialog.querySelector(`#cv41_${name}`);
      if (el && el !== activeInput) el.value = E.values[name] ?? "";
    });
    const note = dialog.querySelector("#cv41WageNote");
    if (note) { note.innerHTML = wageNoteHtml(); wireWageFit(note); }
  }
  function wireWageFit(root) {
    root?.querySelector("[data-cv41-wage-fit]")?.addEventListener("click", () => {
      syncWageAuto();
      E.wageNotice = "";
      E.dirty = true; E.previewed = false;
      render();
    });
  }

  // ---------- 근무 일정 입력기 ----------
  // 요일·시각 선택값으로 근무일·근무시간·휴게·주 소정근로·근로일별·휴일 문구를 만든다(변환 규칙: contract-schedule.js).
  // 사람이 문구를 직접 고친 칸은 schedManual 에 담아 이후 자동으로 덮어쓰지 않는다.
  const placeholdersOf = values => C.defaultsFor(values.contractType || "part_time", values.employmentTaxType || "four_insurance");
  function schedAvailable(values) { return Boolean(SCH) && (values.contractType || "part_time") !== "freelancer"; }
  /** 입력기 초기 상태(순수 함수). new: 직전 계약서 → 유형 기본값 순으로 채움 / saved: 저장 문구를 읽어 되살림(읽지 못하면 문구 유지). */
  function schedInitState(values, prevValuesList, mode) {
    const out = { sched: SCH.emptySchedule(), manual: new Set(), source: "", unparsed: false, patch: {} };
    if (!schedAvailable(values)) return out;
    const ph = placeholdersOf(values);
    if (mode === "saved") {
      const parsed = SCH.parse(values, ph);
      if (parsed.ok) {
        out.sched = parsed.sched;
        out.manual = SCH.reconcile(parsed.sched, values, ph);
        out.source = "저장된 계약서 문구에서 불러옴";
      } else if (!parsed.empty) {
        out.unparsed = true;
        const real = SCH.realValues(values, ph);
        SCH.GEN_FIELDS.forEach(name => { if (real[name]) out.manual.add(name); });
      }
      return out;
    }
    for (const prev of prevValuesList || []) {
      if (prev.contractType === "freelancer") continue;
      const parsed = SCH.parse(prev, placeholdersOf(prev));
      if (parsed.ok) { out.sched = parsed.sched; out.source = "직전 계약서에서 가져옴"; break; }
    }
    if (!out.sched.days.length) {
      const base = SCH.defaultScheduleFor(values.contractType || "part_time");
      if (base) { out.sched = base; out.source = `기본값(${C.contractTypeLabels[values.contractType] || values.contractType})`; }
    }
    if (out.sched.days.length) out.patch = SCH.patchFor(out.sched, null, ph);
    return out;
  }
  /** 자동 채움으로 바뀔 칸의 새 값. manual 에 든 칸은 포함하지 않는다. */
  function schedPatch(values, sched, manual) { return SCH.patchFor(sched, manual, placeholdersOf(values)); }
  function initSchedule(mode) {
    if (!SCH || !E) return;
    const prevs = mode === "new" && E.employee ? contractsOf(E.employee).map(valuesFromContract) : [];
    const state = schedInitState(E.values, prevs, mode);
    E.sched = state.sched; E.schedManual = state.manual; E.schedSource = state.source; E.schedUnparsed = state.unparsed;
    Object.assign(E.values, state.patch);
  }
  function schedVisible() { return Boolean(E && E.sched && !readOnly() && schedAvailable(E.values)); }
  function applySchedule() {
    if (!SCH || !E?.sched) return;
    const patch = schedPatch(E.values, E.sched, E.schedManual);
    Object.assign(E.values, patch);
    SCH.GEN_FIELDS.forEach(name => {
      const el = dialog?.querySelector(`#cv41_${name}`);
      if (el && patch[name] !== undefined) el.value = patch[name];
    });
  }
  function schedAfterTypeChange(newType) {
    if (!SCH || !E?.sched) return;
    if (newType === "freelancer") {
      const defaults = C.defaultsFor("freelancer", "freelancer_33");
      SCH.GEN_FIELDS.forEach(name => { if (!E.schedManual.has(name)) E.values[name] = String(defaults[name] ?? ""); });
      return;
    }
    if (!E.sched.days.length) {
      const base = SCH.defaultScheduleFor(newType);
      if (base) { E.sched = base; E.schedSource = `기본값(${C.contractTypeLabels[newType] || newType})`; }
    }
    applySchedule();
  }
  function schedBadge(name) {
    if (!schedVisible() || !SCH.GEN_FIELDS.includes(name)) return "";
    return ` <span class="cv41-manual" data-cv41-manual-for="${name}" ${E.schedManual.has(name) ? "" : "hidden"}>직접 수정됨</span>`;
  }
  function updateManualBadges() {
    SCH.GEN_FIELDS.forEach(name => {
      const badge = dialog?.querySelector(`[data-cv41-manual-for="${name}"]`);
      if (badge) badge.hidden = !E.schedManual.has(name);
    });
  }
  function autoRestFor(start, end) { return SCH.minRest(SCH.spanMinutes(start, end) || 0); }
  function timeField(label, attrs, value) {
    return `<label class="cv41-time"><span>${esc(label)}</span><input class="field" type="time" ${attrs} value="${esc(value || "")}"></label>`;
  }
  function restField(attrs, value, auto) {
    return `<label class="cv41-time"><span>휴게(분)</span><input class="field" type="number" min="0" step="5" inputmode="numeric" ${attrs} value="${esc(value ?? "")}" placeholder="자동 ${auto}"></label>`;
  }
  function schedInfoHtml() {
    const result = SCH.build(E.sched);
    const parts = [];
    if (!result.ok) {
      const idle = !E.sched.days.length && !E.sched.start && !E.sched.end;
      parts.push(idle
        ? "<small>요일과 시각을 고르면 아래 근무일·근무시간·휴게·주 소정근로·휴일 칸이 자동으로 채워집니다.</small>"
        : `<div class="cv41-alert warn" role="status">${result.errors.map(esc).join("<br>")}</div>`);
    } else {
      const first = result.plans[0];
      const uniform = E.sched.uniform !== false;
      const detail = uniform ? `하루 실근로 ${SCH.duration(first.net)} · 휴게 ${first.rest}분(법정 최소 ${first.min}분) · ` : "";
      const holiday = result.holiday === null ? "주휴일 없음" : `주휴일 ${SCH.DAYS[result.holiday]}요일`;
      parts.push(`<small class="cv41-sched-sum">${esc(`${detail}${result.fields.weeklyHours} · ${holiday}`)}</small>`);
      if (result.warnings.length) parts.push(`<div class="cv41-alert warn" role="status"><ul>${result.warnings.map(text => `<li>${esc(text)}</li>`).join("")}</ul></div>`);
    }
    if (E.schedUnparsed) parts.push('<small>저장된 문구를 일정으로 읽지 못해 아래 칸을 그대로 두었습니다. 입력기로 새로 만들려면 [다시 자동 채우기]를 누르십시오(기존 문구가 바뀝니다).</small>');
    else if (E.schedManual.size) parts.push('<small>“직접 수정됨” 칸은 입력기를 바꿔도 덮어쓰지 않습니다. 되돌리려면 [다시 자동 채우기]를 누르십시오.</small>');
    return parts.join("");
  }
  function schedHtml() {
    const s = E.sched;
    const uniform = s.uniform !== false;
    const days = [...s.days].sort((a, b) => a - b);
    const chips = SCH.DAYS.map((day, i) => `<button class="cv41-chip" type="button" data-cv41-sch-day="${i}" aria-pressed="${days.includes(i)}" aria-label="${day}요일">${day}</button>`).join("");
    let times;
    if (uniform) {
      times = `<div class="cv41-sched-times">${timeField("시작", 'data-cv41-sch-in="start"', s.start)}${timeField("종료", 'data-cv41-sch-in="end"', s.end)}${restField('data-cv41-sch-in="rest"', s.rest, autoRestFor(s.start, s.end))}${timeField("휴게 시작(선택)", 'data-cv41-sch-in="restStart"', s.restStart)}</div>`;
    } else {
      times = days.length ? days.map(i => {
        const row = s.rows[i] || {};
        const start = row.start || s.start;
        const end = row.end || s.end;
        return `<div class="cv41-sched-times"><b class="cv41-sched-day">${SCH.DAYS[i]}</b>${timeField("시작", `data-cv41-sch-row="${i}:start"`, start)}${timeField("종료", `data-cv41-sch-row="${i}:end"`, end)}${restField(`data-cv41-sch-row="${i}:rest"`, row.rest, autoRestFor(start, end))}</div>`;
      }).join("") : "<small>먼저 근무 요일을 고르십시오.</small>";
    }
    const holiday = SCH.effectiveHoliday(s);
    const offDays = SCH.DAYS.map((day, i) => i).filter(i => !days.includes(i));
    const holidayChips = offDays.length
      ? offDays.map(i => `<button class="cv41-chip" type="button" data-cv41-sch-hol="${i}" aria-pressed="${holiday === i}" aria-label="${SCH.DAYS[i]}요일 주휴일">${SCH.DAYS[i]}</button>`).join("")
      : "<small>쉬는 요일이 없습니다.</small>";
    return `<section class="cv41-sched" id="cv41Sched" aria-label="근무 일정 입력기">
      <div class="cv41-sched-head"><b>근무 일정 입력기</b>${E.schedSource ? ` <span class="cv41-sched-src">출처: ${esc(E.schedSource)}</span>` : ""}<button class="btn" type="button" data-cv41-sch-refill>다시 자동 채우기</button></div>
      <div class="cv41-sched-label" id="cv41SchDaysLabel">근무 요일</div>
      <div class="cv41-chips" role="group" aria-labelledby="cv41SchDaysLabel">${chips}</div>
      <label class="cv41-sched-toggle"><input type="checkbox" data-cv41-sch-uniform ${uniform ? "" : "checked"}> 요일마다 시간이 다름</label>
      ${times}
      <div class="cv41-sched-label" id="cv41SchHolLabel">주휴일(쉬는 요일 중 선택)</div>
      <div class="cv41-chips" role="group" aria-labelledby="cv41SchHolLabel">${holidayChips}</div>
      <div id="cv41SchedInfo" aria-live="polite">${schedInfoHtml()}</div>
    </section>`;
  }
  function refreshSchedInfo() {
    const info = dialog?.querySelector("#cv41SchedInfo");
    if (info) info.innerHTML = schedInfoHtml();
    const s = E.sched;
    dialog?.querySelectorAll("[data-cv41-sch-in='rest']").forEach(el => { el.placeholder = `자동 ${autoRestFor(s.start, s.end)}`; });
    dialog?.querySelectorAll("[data-cv41-sch-row$=':rest']").forEach(el => {
      const i = Number(el.dataset.cv41SchRow.split(":")[0]);
      const row = s.rows[i] || {};
      el.placeholder = `자동 ${autoRestFor(row.start || s.start, row.end || s.end)}`;
    });
  }
  function wireSched() {
    const root = dialog?.querySelector("#cv41Sched");
    if (!root || !E?.sched) return;
    const s = E.sched;
    const changed = (redraw, focusSelector) => {
      E.schedSource = "직접 선택함";
      E.dirty = true; E.previewed = false;
      applySchedule();
      if (AUTO) { autoRun(); autoDomSync(); }
      if (redraw) {
        dialog.querySelector("#cv41Sched").outerHTML = schedHtml();
        wireSched();
        if (focusSelector) dialog.querySelector(focusSelector)?.focus();
      } else {
        refreshSchedInfo();
      }
      refreshMissing();
    };
    root.querySelectorAll("[data-cv41-sch-day]").forEach(button => button.addEventListener("click", () => {
      const i = Number(button.dataset.cv41SchDay);
      if (s.days.includes(i)) s.days = s.days.filter(day => day !== i);
      else {
        s.days = [...s.days, i].sort((a, b) => a - b);
        if (s.uniform === false && !s.rows[i]) s.rows[i] = { start: s.start, end: s.end, rest: null };
      }
      changed(true, `[data-cv41-sch-day="${i}"]`);
    }));
    root.querySelectorAll("[data-cv41-sch-hol]").forEach(button => button.addEventListener("click", () => {
      s.holiday = Number(button.dataset.cv41SchHol);
      changed(true, `[data-cv41-sch-hol="${s.holiday}"]`);
    }));
    root.querySelector("[data-cv41-sch-uniform]")?.addEventListener("change", event => {
      if (event.target.checked) {
        s.uniform = false;
        s.rows = {};
        s.days.forEach(i => { s.rows[i] = { start: s.start, end: s.end, rest: s.rest }; });
      } else {
        const first = s.rows[[...s.days].sort((a, b) => a - b)[0]];
        if (first) { s.start = first.start || s.start; s.end = first.end || s.end; }
        s.uniform = true;
        s.rest = null;
      }
      changed(true, "[data-cv41-sch-uniform]");
    });
    root.querySelectorAll("[data-cv41-sch-in]").forEach(input => input.addEventListener("input", () => {
      const key = input.dataset.cv41SchIn;
      s[key] = key === "rest" ? (input.value === "" ? null : input.value) : input.value;
      changed(false);
    }));
    root.querySelectorAll("[data-cv41-sch-row]").forEach(input => input.addEventListener("input", () => {
      const [idx, key] = input.dataset.cv41SchRow.split(":");
      const row = s.rows[idx] || (s.rows[idx] = { start: s.start, end: s.end, rest: null });
      row[key] = key === "rest" && input.value === "" ? null : input.value;
      changed(false);
    }));
    root.querySelector("[data-cv41-sch-refill]")?.addEventListener("click", () => {
      if (E.schedManual.size && !confirm("직접 수정한 근무 문구를 입력기 내용으로 덮어씁니다. 계속할까요?")) return;
      E.schedManual.clear();
      E.schedUnparsed = false;
      updateManualBadges();
      changed(true, "[data-cv41-sch-refill]");
    });
  }

  // ---------- 자동 계산(기간·근무시간·주휴·월 임금·법정 문구) ----------
  // 계산은 contract-autofill.js(순수 함수)가 한다. 여기서는 입력 선택·읽기 전용 표시·요약 카드만 맡는다.
  // 직접 고친 칸은 autoManual 에 담아 이후 자동으로 덮어쓰지 않는다. 서명 완료 계약은 자동 채움을 하지 않는다.
  const AUTO_SELECTS = [
    { g: "basic", key: "term", label: "계약기간", options: [["", "선택하십시오"], ["none", "기간의 정함 없음"], ["3m", "3개월"], ["6m", "6개월"], ["1y", "1년"], ["2y", "2년"], ["custom", "종료일 직접 입력"]], hint: "입사일과 기간으로 종료일이 자동 계산됩니다." },
    { g: "wage", key: "probation", label: "수습기간", options: [["", "선택하십시오"], ["none", "없음"], ["1", "1개월"], ["2", "2개월"], ["3", "3개월"]], owns: "probationPeriod" },
    { g: "wage", key: "payPeriod", label: "임금 정산기간", options: [["prev", "전월 1일~말일"], ["current", "당월 1일~말일"]], owns: "payDate" },
    { g: "wage", key: "payDay", label: "급여지급일", options: [["", "선택하십시오"], ["5", "5일"], ["10", "10일"], ["15", "15일"], ["20", "20일"], ["25", "25일"], ["last", "말일"]], owns: "payDate" },
    { g: "wage", key: "payMethod", label: "지급방법", options: [["", "선택하십시오"], ["bank", "계좌이체"], ["cash", "현금 직접 지급"]], owns: "payMethod" }
  ];
  const freshAuto = () => ({ term: "none", probation: "", payPeriod: "prev", payDay: "", payMethod: "" });
  function autoOn() { return Boolean(AUTO && E && !AUTO.NON_WORK_TYPES.includes(E.values.contractType || "part_time")); }
  function autoInput() {
    const v = E.values;
    return {
      contractType: v.contractType || "part_time", wageType: v.wageType, feeBasis: v.feeBasis, wage: v.wage, mealProvision: v.mealProvision, taxableAllowance: v.taxableAllowance,
      nonTaxMealAllowance: E.wageManual.has("nonTaxMealAllowance") ? v.nonTaxMealAllowance : null,
      workplaceSizeCategory: v.workplaceSizeCategory, startDate: v.startDate, contractDate: v.contractDate, endDate: v.endDate,
      term: E.auto.term, probation: E.auto.probation, payPeriod: E.auto.payPeriod, payDay: E.auto.payDay, payMethod: E.auto.payMethod,
      sched: E.sched && E.sched.days.length ? E.sched : null, weeklyMinutesFallback: AUTO.parseWeeklyText(v.weeklyHours) || 0,
      jobDescription: v.jobDescription, savedPayDate: v.payDate, savedPayMethod: v.payMethod, birthDate: v.employeeResidentNo ? C.residentNumberIdentity(v.employeeResidentNo)?.birthDate : v.employeeBirthDate, healthCertificateValidUntil: v.healthCertificateValidUntil,
      splitMonthlyWage: C.splitMonthlyWage
    };
  }
  /** 열 때 선택값 복원. 저장된 계약은 문구를 읽어 선택값을 되살리고, 읽지 못하거나 자동 문구와 다른 칸은 직접 수정 상태로 둔다. */
  function initAuto(mode) {
    if (!AUTO || !E) return;
    const v = E.values;
    E.autoManual = new Set();
    E.autoResult = null;
    E.auto = freshAuto();
    if (!autoOn()) return;
    E.auto.term = AUTO.termFromDates(v.startDate, v.endDate);
    if (["fixed_term", "daily"].includes(v.contractType) && !v.endDate) E.auto.term = "custom";
    if (mode !== "saved") {
      const pay = AUTO.parsePayDate(v.payDate);
      if (pay) { E.auto.payPeriod = pay.period; E.auto.payDay = pay.day; }
      E.auto.payMethod = AUTO.parsePayMethod(v.payMethod) || "";
      return;
    }
    E.auto.probation = AUTO.parseProbation(v.probationPeriod) || "";
    const pay = AUTO.parsePayDate(v.payDate);
    if (pay) { E.auto.payPeriod = pay.period; E.auto.payDay = pay.day; }
    E.auto.payMethod = AUTO.parsePayMethod(v.payMethod) || "";
    const result = AUTO.compute(autoInput());
    AUTO.manualFieldsOf(result, v).forEach(name => E.autoManual.add(name));
    const composition = String(v.wageComposition ?? "").trim();
    const standard = String(C.defaultsFor(v.contractType || "part_time", v.employmentTaxType || "four_insurance").wageComposition || "").trim();
    // 예전 버전이 만든 월급 구성 문구는 지금 입력값으로 다시 만든 문구와 한 글자도 다르지 않을 때만 자동 문구로 본다(뒤에 약정을 덧붙였으면 직접 수정).
    const legacy = C.splitMonthlyWage({
      wageType: v.wageType, wage: v.wage, mealProvision: v.mealProvision, taxableAllowance: v.taxableAllowance,
      nonTaxMealAllowance: E.wageManual.has("nonTaxMealAllowance") ? v.nonTaxMealAllowance : null
    }).composition || "";
    if (composition === standard || (legacy && composition === legacy)) E.autoManual.delete("wageComposition");
    if (v.contractType === "freelancer") {
      const defaults = C.defaultsFor("freelancer", "freelancer_33");
      ["freelancerScope", "freelancerSettlementTerms"].forEach(name => {
        if (String(v[name] || "").trim() === String(defaults[name] || "").trim()) E.autoManual.delete(name);
      });
    }
  }
  function autoRun(activeEl) {
    if (!AUTO || !E) return null;
    const result = AUTO.compute(autoInput());
    E.autoResult = result;
    if (result.applies && !readOnly()) {
      Object.entries(AUTO.patchFor(result, E.autoManual, E.auto.term)).forEach(([name, value]) => {
        E.values[name] = value;
        const el = dialog?.querySelector(`#cv41_${name}`);
        if (el && el !== activeEl) el.value = value;
      });
    }
    return result;
  }
  function autoLocked(name) {
    const r = E?.autoResult;
    if (!r || !r.applies || readOnly()) return false;
    if (name === "endDate") return E.auto.term !== "custom";
    return AUTO.AUTO_TEXT_FIELDS.includes(name) && r.texts[name] !== undefined && !E.autoManual.has(name);
  }
  function autoToggleHtml(name) {
    if (!AUTO || !AUTO.AUTO_TEXT_FIELDS.includes(name) || !autoOn() || readOnly()) return "";
    const show = E.autoResult?.texts[name] !== undefined || E.autoManual.has(name);
    return `<label class="cv41-auto-toggle" ${show ? "" : "hidden"}><input type="checkbox" data-cv41-auto-manual="${name}" ${E.autoManual.has(name) ? "checked" : ""}> 직접 수정</label>`;
  }
  function autoInputsHtml(group) {
    if (!autoOn() || readOnly()) return "";
    const freelancer = E.values.contractType === "freelancer";
    const items = AUTO_SELECTS.filter(item => item.g === group && !(freelancer && item.key === "probation"));
    if (!items.length) return "";
    return `<div class="cv41-auto-inputs" role="group" aria-label="자동 계산 입력">${items.map(item => `<div class="form-field"><label for="cv41_auto_${item.key}">${esc(freelancer ? ({term:"용역기간",payPeriod:"용역비 정산기간",payDay:"용역비 지급일"}[item.key] || item.label) : item.label)}</label><select class="field" id="cv41_auto_${item.key}" data-cv41-auto="${item.key}">${item.options.map(([key, label]) => `<option value="${esc(key)}" ${String(E.auto[item.key]) === key ? "selected" : ""}>${esc(label)}</option>`).join("")}</select>${item.hint ? `<small>${esc(item.hint)}</small>` : ""}</div>`).join("")}</div>`;
  }
  const dur = minutes => SCH.duration(Math.round(minutes));
  const hoursText = value => `${Number.isInteger(value) ? value : Math.round(value * 100) / 100}시간`;
  function autoSummaryHtml() {
    const r = E?.autoResult;
    if (!r) return "";
    const head = "<h3>자동 계산 요약</h3>";
    if (!r.applies) return `${head}<p class="cv41-sum-empty">용역·비밀유지 계약은 근로시간·주휴·최저임금을 계산하지 않습니다.</p>`;
    if (r.freelancer) return `${head}<dl class="cv41-sum-grid"><div><dt>용역기간</dt><dd>${esc(E.values.startDate || "시작일 확인 필요")} ~ ${esc(r.period.endDate || "별도 합의")}</dd></div><div><dt>합의 용역비</dt><dd>${r.fee === null ? "금액 확인 필요" : esc(C.formatMoney(r.fee))}</dd></div><div><dt>업무범위</dt><dd>${esc(E.values.freelancerScope || "업무내용을 입력하십시오")}</dd></div></dl><p>용역기간·금액·업무내용 변경이 자동 반영됩니다. 직접 수정한 약정은 보존합니다. 분할 지급·검수·해지 기준은 당사자 합의 내용을 확인하십시오.</p>`;
    const money = C.formatMoney;
    const rows = [];
    const v = E.values;
    rows.push(["계약기간", !v.startDate ? "입사일을 입력하면 계산됩니다"
      : r.period.endDate ? `${v.startDate} ~ ${r.period.endDate}` : `${v.startDate}부터 (기간의 정함 없음)`]);
    const weekly = r.time.weeklyMinutes || 0;
    if (weekly > 0) {
      const first = r.time.first;
      rows.push(["근로일·1일 근로", r.time.ok && first ? `주 ${r.time.plans.length}일 · 1일 실근로 ${dur(first.net)}(휴게 ${first.rest}분)` : `주 소정근로 ${dur(weekly)}`]);
      rows.push(["1주 소정근로", dur(weekly)]);
      rows.push(["주휴", r.holiday.applies ? `유급 ${dur(r.holiday.minutes)}` : r.holiday.ultraShort ? "해당 없음(주 15시간 미만 초단시간)" : "해당 없음"]);
      if (r.time.ok && (r.time.weeklyOvertime > 0 || r.time.weeklyNight > 0)) {
        rows.push(["연장·야간", [r.time.weeklyOvertime > 0 ? `1주 연장 ${dur(r.time.weeklyOvertime)}` : "", r.time.weeklyNight > 0 ? `1주 야간 ${dur(r.time.weeklyNight)}` : ""].filter(Boolean).join(" · ")]);
      }
      rows.push(["월 환산 시간", `${hoursText(r.hours.paid)}(주휴 ${hoursText(r.hours.holiday)} 포함)`]);
    } else {
      rows.push(["근무 일정", "요일과 시각을 고르면 근로시간·주휴·월 환산 시간이 계산됩니다"]);
    }
    const w = r.wage;
    if (w.min.status === "pass") rows.push(["최저임금", `충족(환산 시급 ${money(Math.floor(w.min.hourly))} ≥ ${money(w.min.min)})`]);
    else if (w.min.status === "fail") rows.push(["최저임금", `미달 — 환산 시급 ${money(Math.floor(w.min.hourly))} < ${money(w.min.min)}`]);
    const breakdown = AUTO.wageBreakdown(r);
    const wageTable = breakdown.length
      ? `<table class="cv41-sum-wage"><caption>임금 구분 (${esc(C.wageTypeLabels[w.type] || w.type)}제)</caption><thead><tr><th scope="col">구분</th><th scope="col">계산</th><th scope="col">금액</th></tr></thead><tbody>${breakdown.map(row => `<tr data-wage-row="${esc(row.key)}"><th scope="row">${esc(row.label)}</th><td>${esc(row.basis)}</td><td class="num">${esc(row.amount)}</td></tr>`).join("")}</tbody></table>`
      : "";
    const body = `<dl class="cv41-sum-grid">${rows.map(([k, val], i) => `<div class="${k === "최저임금" && w.min.status === "fail" ? "bad" : ""}" data-sum="${i}"><dt>${esc(k)}</dt><dd>${esc(val)}</dd></div>`).join("")}</dl>${wageTable}`;
    const warn = r.warnings.length ? `<div class="cv41-alert warn" role="status"><ul>${r.warnings.map(t => `<li>${esc(t)}</li>`).join("")}</ul></div>` : "";
    const notes = r.notes.length ? `<ul class="cv41-sum-notes">${r.notes.map(t => `<li>${esc(t)}</li>`).join("")}</ul>` : "";
    return `${head}${body}${warn}${notes}`;
  }
  /** 입력 중 포커스를 빼앗지 않고 읽기 전용 표시·직접 수정 토글·요약 카드만 다시 그린다. */
  function autoDomSync() {
    if (!dialog || !E || !AUTO) return;
    const r = E.autoResult;
    AUTO.AUTO_TEXT_FIELDS.concat("endDate").forEach(name => {
      const el = dialog.querySelector(`#cv41_${name}`);
      if (!el) return;
      el.readOnly = readOnly() || autoLocked(name);
      const box = dialog.querySelector(`[data-cv41-auto-manual="${name}"]`);
      if (box) {
        box.checked = E.autoManual.has(name);
        box.closest("label").hidden = !(r?.applies && (r.texts[name] !== undefined || E.autoManual.has(name)));
      }
    });
    const card = dialog.querySelector("#cv41AutoSummary");
    if (card) card.innerHTML = autoSummaryHtml();
  }
  /** 저장·미리보기를 막는 자동 검사(최저임금 미달). 서명 완료 계약과 계산 대상이 아닌 유형은 제외. */
  function autoBlockMessage() {
    if (!AUTO || !E || !autoOn() || readOnly()) return "";
    return AUTO.compute(autoInput()).blockers[0] || "";
  }
  function wireAuto() {
    dialog.querySelectorAll("[data-cv41-auto]").forEach(select => select.addEventListener("change", () => {
      const key = select.dataset.cv41Auto;
      const owned = AUTO_SELECTS.find(item => item.key === key)?.owns;
      if (owned && E.autoManual.has(owned) && String(E.values[owned] ?? "").trim()) {
        if (!confirm("직접 수정한 문구를 선택한 값으로 바꿉니다. 계속할까요?")) { select.value = E.auto[key]; return; }
        E.autoManual.delete(owned);
      }
      E.auto[key] = select.value;
      E.dirty = true; E.previewed = false;
      autoRun(); autoDomSync(); refreshMissing();
      if (key === "term" && select.value === "custom") dialog.querySelector("#cv41_endDate")?.focus();
    }));
    dialog.querySelectorAll("[data-cv41-auto-manual]").forEach(box => box.addEventListener("change", () => {
      const name = box.dataset.cv41AutoManual;
      if (box.checked) E.autoManual.add(name); else E.autoManual.delete(name);
      E.dirty = true; E.previewed = false;
      autoRun(); autoDomSync(); refreshMissing();
      if (box.checked) dialog.querySelector(`#cv41_${name}`)?.focus();
    }));
  }

  // ---------- 값 변환 ----------
  const snake = key => key.replace(/[A-Z]/g, ch => "_" + ch.toLowerCase());
  const pick = (obj, camel) => {
    const value = obj?.[snake(camel)] ?? obj?.[camel];
    return value === null || value === undefined ? "" : value;
  };
  function statusOf(contract) {
    const key = String(contract?.status || "draft");
    return [key, ...(C.CONTRACT_STATUS[key] || [key, "info"])];
  }
  function employeeKey(employee) { return String(employee?.id || ""); }
  // 화면 위 '조회 사업자'(#businessSelect)와 같은 사업자의 직원·계약만 보인다. 사업자가 하나여도 이 칸은 값이 채워진다.
  function currentBusinessId() {
    const select = document.getElementById("businessSelect");
    return String((select && select.value) || "");
  }
  function inCurrentBusiness(businessId) {
    const current = currentBusinessId();
    return !current || String(businessId || "") === current;
  }
  function visibleEmployees() { return S.employees.filter(item => inCurrentBusiness(item.business_id)); }
  function visibleContracts() { return S.contracts.filter(item => inCurrentBusiness(pick(item, "businessId"))); }
  function scopeNote() {
    const current = currentBusinessId();
    return current ? `<p class="cv41-scope">현재 사업자 <b>${esc(businessName(current))}</b>의 직원·계약만 표시합니다. 다른 사업자는 화면 위 사업자 선택에서 바꾸십시오.</p>` : "";
  }
  function contractsOf(employee) {
    const id = employeeKey(employee);
    const email = String(employee?.email || "").toLowerCase();
    const biz = String(employee?.business_id || "");
    return S.contracts
      .filter(item => String(item.status || "") !== "cancelled")
      .filter(item => String(pick(item, "employeeRequestId")) === id
        || (email && String(pick(item, "employeeEmail")).toLowerCase() === email && String(pick(item, "businessId")) === biz))
      .sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
  }
  function businessName(id) {
    return S.businesses.find(item => String(item.id) === String(id))?.name || id || "사업자 미지정";
  }
  function businessRecord(id) { return S.businesses.find(item => String(item.id) === String(id)) || {}; }
  C.setBusinessResolver(businessRecord);
  function fmtTime(value) { return String(value || "").replace("T", " ").slice(0, 16) || "-"; }

  const bankAutomaticValues = new WeakMap();
  function valuesFromEmployee(employee) {
    const business = businessRecord(employee.business_id);
    const contractType = "part_time";
    const cls = C.classificationFor(contractType);
    const values = { contractType, ...cls };
    Object.entries(C.defaultsFor(contractType, cls.employmentTaxType, business)).forEach(([key, value]) => { if (!NO_DEFAULT.has(key)) values[key] = value; });
    Object.assign(values, {
      contractDate: C.today(),
      startDate: "",
      endDate: "",
      workplace: employee.branch ? `${businessName(employee.business_id)} ${employee.branch}` : values.workplace,
      employeeName: employee.name || "",
      employeeEmail: employee.email || "",
      employeePhone: employee.phone || "",
      employeeBirthDate: employee.birth_date || "",
      residentNoMasked: C.contractResidentMask(employee),
      employeeAddress: employee.address || "",
      employeeNationality: employee.nationality || "대한민국",
      foreignWorker: "false",
      minorGuardianConsent: "not_applicable",
      employerName: business.trade_name || business.tradeName || business.name || "",
      employerRegistrationNo: business.registration_no || "",
      employerRepresentative: business.representative || "",
      employerPhone: business.phone || "",
      employerAddress: business.address || "",
      bankName: employee.bank_name || "",
      bankAccountHolder: employee.bank_account_holder || "",
      bankAccountNumber: "",
      bankAccountMasked: employee.bank_account_masked || "",
      healthCertificateValidUntil: employee.health_certificate_valid_until || "",
      onboardingDocumentSummary: employee.onboarding_document_summary || ""
    });
    bankAutomaticValues.set(values, { ...values });
    return values;
  }
  function valuesFromContract(contract) {
    const values = {};
    [...FIELDS.map(f => f.name), ...PASS_THROUGH].forEach(name => {
      const value = name === "employeeResidentNo" ? "" : pick(contract, name);
      values[name] = name === "foreignWorker" ? String(value === true || value === "true") : String(value ?? "");
    });
    normalizeFreelancerFee(values);
    return values;
  }
  /** 프리랜서는 wageType=case_fee + feeBasis 구조다. 옛 시급 계약(wageType=hourly)은 시급 기준으로 읽고, 서명본 원본은 건드리지 않는다. */
  function normalizeFreelancerFee(values) {
    if (values.contractType === "freelancer") {
      values.feeBasis = C.feeBasisOf("freelancer", values.wageType, values.feeBasis);
      if (values.wageType === "hourly") values.wageType = "case_fee";
    } else if ("feeBasis" in values) {
      values.feeBasis = "";
    }
  }

  /** 편집 값 → 기존 validateContractDraft 가 받는 draft(기존 contractDraftFromForm 과 같은 모양). */
  function draftFromValues(values, target) {
    const draft = {};
    [...FIELDS.map(f => f.name), ...PASS_THROUGH].forEach(name => {
      const raw = values[name];
      draft[name] = NUMERIC.has(name) ? Number(raw || 0) : String(raw ?? "").trim();
    });
    draft.foreignWorker = values.foreignWorker === "true";
    draft.minorGuardianConsent = values.minorGuardianConsent || "not_applicable";
    draft.wageType = draft.wageType || "hourly";
    if (draft.contractType === "freelancer") {
      draft.feeBasis = C.feeBasisOf("freelancer", draft.wageType, draft.feeBasis);
      if (draft.wageType === "hourly") draft.wageType = "case_fee";
      draft.feeRate = draft.wage;
    } else {
      draft.feeBasis = "";
    }
    draft.workplaceSizeCategory = draft.workplaceSizeCategory || businessRecord(target.business_id).workplace_size_category || businessRecord(target.business_id).workplaceSizeCategory || "under_5";
    draft.mealProvision = draft.mealProvision || "employer_meal";
    draft.employeeRequestId = String(target.employee_request_id || "");
    draft.businessId = String(target.business_id || "");
    draft.branch = String(target.branch || "");
    draft.workplace = draft.workplace || draft.branch;
    return draft;
  }
  /** 서버로 보낼 본문 — 기존 화면과 같은 snake_case. 비운 사용자 정보는 서버가 사업자 등록정보로 채운다. */
  function payloadFromDraft(draft, contractId) {
    const body = { id: contractId || null };
    Object.entries(draft).forEach(([key, value]) => {
      if (key !== "residentNoMasked" && key !== "employeeBirthDate") body[snake(key)] = value;
    });
    body.memo = "V4.1 현재 관리자 화면 계약 작성";
    return body;
  }
  function checkLocally(draft) {
    // 사용자(사업자) 정보는 서버가 채우므로 비어 있어도 화면 검증에서는 막지 않는다.
    const probe = { ...draft };
    EMPLOYER_FIELDS.forEach(key => { if (!String(probe[key] || "").trim()) probe[key] = "서버 자동 채움"; });
    return C.checkDraft(probe);
  }
  function missingFromMessage(message) {
    const text = String(message || "");
    const index = text.indexOf("확인하십시오: ");
    return index < 0 ? [] : text.slice(index + "확인하십시오: ".length).split(", ").map(s => s.trim()).filter(Boolean);
  }

  // ---------- API ----------
  async function api(path, options = {}) {
    const fn = S.ctx?.api;
    if (!fn) throw new Error("화면 초기화 전입니다.");
    return fn(path, options);
  }
  async function load(force = false) {
    if (S.loading) return S.loading;
    if (!force && S.loadedAt && Date.now() - S.loadedAt < 15000) return;
    S.loading = (async () => {
      try {
        const [employees, contracts, registry, archived] = await Promise.all([
          api("/employees/approved"),
          api("/contracts"),
          api("/tenant-registry/businesses").catch(() => ({ businesses: [] })),
          api("/employees/archived").catch(error => ({ employees: [], error: error.message }))
        ]);
        S.employees = employees.employees || [];
        S.archived = archived.employees || [];
        S.archivedError = archived.error || "";
        S.contracts = contracts.contracts || [];
        S.businesses = registry.businesses || [];
        S.loadedAt = Date.now();
        S.loadError = null;
      } catch (error) {
        S.loadError = error;
        throw error;
      } finally {
        S.loading = null;
      }
    })();
    return S.loading;
  }
  function errorText(error, action) {
    const status = Number(error?.status || 0);
    if (status === 401) return "로그인이 만료되었습니다. 다시 로그인한 뒤 같은 작업을 다시 누르십시오. 입력한 값은 이 창을 닫지 않는 동안 남아 있습니다.";
    if (status === 403) return `${action} 권한이 없습니다. 대표·운영관리자 계정으로 로그인했는지 확인하십시오. (${error.message})`;
    if (status === 409) return `${error.message} — 최신 상태를 다시 불러왔습니다.`;
    if (status === 429) return error.message;
    if (!status) return `${action} 결과를 확인하지 못했습니다(네트워크). 최신 상태를 다시 불러와 대조합니다.`;
    return error.message || `${action} 실패 (HTTP ${status})`;
  }

  // ---------- 목록 섹션 ----------
  function mount(route, page, ctx) {
    S.ctx = ctx;
    if (!ROUTES.has(route) || !page) return;
    page.querySelector("#contractV41")?.remove();
    const box = document.createElement("section");
    box.className = "section contract-v41";
    box.id = "contractV41";
    box.innerHTML = '<div class="section-head"><h2>…</h2></div><div class="empty">계약 현황을 불러오는 중입니다.</div>';
    const anchor = page.querySelector("#empOnboardV41") || page.querySelector(".hero");
    if (anchor) anchor.after(box); else page.prepend(box);
    renderSection(route, box);
    const businessSelect = document.getElementById("businessSelect");
    if (businessSelect && !businessSelect.dataset.cv41Bound) {
      businessSelect.dataset.cv41Bound = "1";
      businessSelect.addEventListener("change", () => {
        const current = document.getElementById("contractV41");
        const currentRoute = S.ctx?.route?.() || "";
        if (current && ROUTES.has(currentRoute)) renderSection(currentRoute, current);
      });
    }
    // 화면에 들어올 때마다 서버에서 다시 읽는다 — 다른 관리자·직원 서명으로 상태가 바뀌었을 수 있다.
    load(true).then(() => { renderSection(route, box); restoreFromUrl(); }).catch(() => renderSection(route, box));
  }
  function refresh() {
    S.loadedAt = 0;
    const box = document.getElementById("contractV41");
    const route = S.ctx?.route?.() || "";
    return load(true).then(() => { if (box && ROUTES.has(route)) renderSection(route, box); }).catch(() => { if (box && ROUTES.has(route)) renderSection(route, box); });
  }
  function renderSection(route, box) {
    if (!box.isConnected) return;
    const head = route === "employees"
      ? '<div class="section-head"><h2>승인 직원 계약</h2><p>가입을 승인한 직원은 여기서 바로 계약서를 작성하고 서명을 요청합니다.</p></div>'
      : '<div class="section-head"><h2>근로계약 작성·서명 현황</h2><p>계약서 저장, 서명요청, 알림 결과, 서명본 PDF를 한 곳에서 처리합니다.</p><span class="right"><button class="btn primary" type="button" data-cv41-new>새 계약 작성</button></span></div>';
    if (S.loadError && !S.loadedAt) {
      box.innerHTML = `${head}<div class="empty"><b>계약 정보를 불러오지 못했습니다.</b><p>${esc(errorText(S.loadError, "계약 조회"))}</p><button class="btn" type="button" data-cv41-reload>다시 불러오기</button></div>`;
    } else if (!S.loadedAt) {
      box.innerHTML = `${head}<div class="empty">계약 현황을 불러오는 중입니다.</div>`;
    } else {
      box.innerHTML = head + scopeNote() + (route === "employees" ? employeeTable() : contractTable());
    }
    box.querySelector("[data-cv41-reload]")?.addEventListener("click", () => refresh());
    box.querySelector("[data-cv41-new]")?.addEventListener("click", () => openEditor({}));
    box.querySelectorAll("[data-cv41-filter]").forEach(button => button.addEventListener("click", () => { S.filter = button.dataset.cv41Filter; renderSection(route, box); }));
    box.querySelectorAll("[data-cv41-archive], [data-cv41-restore]").forEach(button => button.addEventListener("click", async () => {
      const restore = Boolean(button.dataset.cv41Restore);
      const id = button.dataset.cv41Restore || button.dataset.cv41Archive;
      const employee = (restore ? S.archived : S.employees).find(row => String(row.id) === id);
      if (!employee) return;
      const label = restore ? "복구" : "목록에서 삭제(보관)";
      if (!confirm(`${employee.name || "직원"} · ${employee.branch || businessName(employee.business_id)} 소속을 ${label}하시겠습니까? 계정·계약·급여·서류·근태는 보존됩니다.`)) return;
      button.disabled = true;
      try {
        await api(`/employees/approved/${encodeURIComponent(id)}${restore ? "/restore" : ""}`, { method: restore ? "POST" : "DELETE" });
        await refresh();
        const stillWrong = restore ? S.archived.some(row => String(row.id) === id) : S.employees.some(row => String(row.id) === id);
        if (S.loadError || stillWrong) throw new Error("변경 결과를 확인하지 못했습니다. 다시 조회하십시오.");
        S.ctx?.toast?.(`${label} 완료 · 서버 재조회 확인`);
      } catch (error) { S.ctx?.toast?.(errorText(error, label)); }
      finally { button.disabled = false; }
    }));
    box.querySelectorAll("[data-cv41-employee]").forEach(button => button.addEventListener("click", () => {
      const employee = S.employees.find(item => employeeKey(item) === button.dataset.cv41Employee);
      const latest = employee && contractsOf(employee)[0];
      openEditor(latest ? { contract: latest } : { employee });
    }));
    box.querySelectorAll("[data-cv41-contract]").forEach(button => button.addEventListener("click", () => {
      const contract = S.contracts.find(item => String(item.id) === button.dataset.cv41Contract);
      if (contract) openEditor({ contract });
    }));
    box.querySelectorAll("[data-cv41-pdf]").forEach(button => button.addEventListener("click", () => downloadPdf(button.dataset.cv41Pdf, button)));
    box.querySelectorAll("[data-cv41-amend-row]").forEach(button => button.addEventListener("click", () => {
      const contract = contractById(button.dataset.cv41AmendRow);
      if (contract) { openEditor({ contract }); startAmendment(); }
    }));
    box.querySelectorAll("[data-cv41-preview]").forEach(button => button.addEventListener("click", () => {
      window.obysEmployeePreviewV41?.open({ email: button.dataset.cv41PreviewEmail, name: button.dataset.cv41PreviewName });
    }));
    box.querySelectorAll("[data-cv41-docs]").forEach(button => button.addEventListener("click", () => {
      const employee = S.employees.find(item => employeeKey(item) === button.dataset.cv41Docs);
      if (employee) openDocs(employee);
    }));
  }
  function contractById(id) { return S.contracts.find(item => String(item.id) === String(id)) || null; }
  /** 원계약이면 "이전 계약", 변경 계약이면 "변경 계약(원계약 날짜)". superseded_by 는 서버가 계산해 내려준다. */
  function amendmentBadges(contract) {
    const parts = [];
    if (contract?.superseded_by) parts.push(`<span class="badge info">${esc(contract.superseded_label || "이전 계약")}</span>`);
    const originalId = pick(contract, "amendsContractId");
    if (originalId) {
      const original = contractById(originalId);
      const day = original ? (pick(original, "contractDate") || pick(original, "startDate")) : "";
      parts.push(`<span class="badge info">변경 계약(원계약 ${esc(day || String(originalId).slice(0, 8))})</span>`);
    }
    return parts.length ? ` ${parts.join(" ")}` : "";
  }
  function gapBadge(count) { return count ? ` <span class="badge warn">빈 필수값 ${count}</span>` : ""; }
  /** 작성 전·작성중 계약의 빈 필수값 수. 서명요청 이후 계약은 0(이미 서버 검증 통과). */
  function rowMissingCount(employee, contract) {
    if (contract && statusOf(contract)[0] !== "draft") return 0;
    if (!contract && !employee) return 0;
    const values = contract ? valuesFromContract(contract) : valuesFromEmployee(employee);
    const target = contract
      ? { employee_request_id: pick(contract, "employeeRequestId"), business_id: pick(contract, "businessId"), branch: pick(contract, "branch") }
      : { employee_request_id: employee.id, business_id: employee.business_id, branch: employee.branch };
    try {
      const result = checkLocally(draftFromValues(values, target));
      return result.ok ? 0 : (result.missing.length || 1);
    } catch (_error) { return 1; }
  }
  function badge([, text, tone]) { return `<span class="badge ${esc(tone)}">${esc(text)}</span>`; }
  /** 관리자만, 이메일이 마스킹되지 않은 행에만 '직원 화면 보기' 버튼을 만든다. 이메일은 V4.1 진입 함수에만 넘기고 이 모듈은 저장하지 않는다. */
  function previewButton(email, name) {
    const preview = window.obysEmployeePreviewV41;
    const clean = String(email || "").trim().toLowerCase();
    if (!preview || !preview.canManage() || !clean || clean.includes("*")) return "";
    return ` <button class="btn" type="button" data-cv41-preview data-cv41-preview-email="${esc(clean)}" data-cv41-preview-name="${esc(name || "")}" style="min-height:44px">직원 화면으로 보기</button>`;
  }
  function employeeTable() {
    const employees = visibleEmployees();
    const archived = S.archived.filter(row => inCurrentBusiness(row.business_id));
    const archiveHtml = `<details><summary>삭제(보관)한 직원 ${archived.length}명 · 복구</summary><p>해당 소속만 보관하며 기존 기록은 보존합니다.</p>${S.archivedError ? `<p role="alert">보관 목록 조회 실패: ${esc(S.archivedError)}</p>` : ""}${archived.map(row => `<p>${esc(row.name)} · ${esc(row.branch)} <button class="btn" style="min-height:44px" data-cv41-restore="${esc(row.id)}">복구</button></p>`).join("")}</details>`;
    if (!employees.length) return '<div class="empty">이 사업자에 승인된 직원이 없습니다.</div>' + archiveHtml;
    const rows = employees.map(employee => {
      const latest = contractsOf(employee)[0];
      const [key] = latest ? statusOf(latest) : ["none"];
      const action = !latest ? "계약 작성" : key === "draft" ? "이어서 작성" : key === "requested" ? "서명 현황" : "계약 보기";
      const docs = Number(employee.onboarding_document_count || 0);
      return `<tr>
        <td data-label="직원"><b>${esc(employee.name || "이름 없음")}</b><small>${esc(employee.email_masked || "")}</small>${employee.duplicate_count > 1 ? `<span class="badge warn">${(employee.duplicate_basis || []).includes("phone") ? "중복 의심 · 같은 휴대폰" : "같은 계정·사업자"} ${employee.duplicate_count}건 · 중복 확인</span>` : ""}${employee.phone_missing ? `<span class="badge">휴대폰 미입력</span>` : ""}</td>
        <td data-label="사업자·지점">${esc(businessName(employee.business_id))}<small>${esc(employee.branch || "지점 미정")}</small></td>
        <td data-label="입사서류">${docs ? `${docs}건` : '<span class="badge warn">미제출</span>'}</td>
        <td data-label="계약">${latest ? `${badge(statusOf(latest))}<small>${esc(fmtTime(latest.updated_at))}</small>` : '<span class="badge bad">작성 필요</span>'}${gapBadge(rowMissingCount(employee, latest))}${employee.labor_risk_notice ? `<span class="badge warn">${esc(employee.labor_risk_notice)}</span>` : ""}</td>
        <td data-label="처리"><button class="btn ${latest ? "" : "primary"}" type="button" data-cv41-employee="${esc(employeeKey(employee))}">${action}</button> <button class="btn" type="button" data-cv41-docs="${esc(employeeKey(employee))}">서류 등록</button>${previewButton(employee.email, employee.name)} <button class="btn" style="min-height:44px" type="button" data-cv41-archive="${esc(employee.id)}">삭제</button></td>
      </tr>`;
    }).join("");
    const held = employees.map(employee => rowMissingCount(employee, contractsOf(employee)[0])).filter(Boolean).length;
    const heldNote = held ? `<p class="cv41-alert warn">계약 보류 ${held}건 — 빈 필수값이 있습니다. [계약 작성]·[이어서 작성]을 누르면 빈 칸이 빨갛게 표시되고 추천값을 넣을 수 있습니다.</p>` : "";
    return `${heldNote}${archiveHtml}<div class="table-wrap"><table class="cv41-table"><thead><tr><th>직원</th><th>사업자·지점</th><th>입사서류</th><th>계약</th><th>처리</th></tr></thead><tbody>${rows}</tbody></table></div>`;
  }
  function contractTable() {
    const counts = { all: 0, draft: 0, requested: 0, signed: 0 };
    const contracts = visibleContracts();
    contracts.forEach(item => { counts.all += 1; const key = statusOf(item)[0]; if (key in counts) counts[key] += 1; });
    const filters = [["all", "전체"], ["draft", "작성중"], ["requested", "서명요청"], ["signed", "서명완료"]]
      .map(([key, label]) => `<button class="btn ${S.filter === key ? "primary" : ""}" type="button" data-cv41-filter="${key}" aria-pressed="${S.filter === key}">${label} ${counts[key]}</button>`).join("");
    const list = contracts.filter(item => S.filter === "all" || statusOf(item)[0] === S.filter);
    const rows = list.map(contract => {
      const [key] = statusOf(contract);
      const when = key === "signed" ? `서명 ${fmtTime(contract.signed_at)}` : key === "requested" ? `요청 ${fmtTime(contract.requested_at)}` : `저장 ${fmtTime(contract.updated_at)}`;
      return `<tr>
        <td data-label="직원"><b>${esc(pick(contract, "employeeName") || "-")}</b><small>${esc(contract.employee_email_masked || "")}</small></td>
        <td data-label="사업자·지점">${esc(businessName(pick(contract, "businessId")))}<small>${esc(pick(contract, "branch") || "-")}</small></td>
        <td data-label="계약 유형">${esc(C.contractTypeLabels[pick(contract, "contractType")] || pick(contract, "contractType") || "-")}${pick(contract, "contractType") === "freelancer" && C.feeBasisLabels[contract.fee_basis_effective] ? `<small>${esc(C.feeBasisLabels[contract.fee_basis_effective])} 기준</small>` : ""}${contract.labor_risk_notice ? `<span class="badge warn">${esc(contract.labor_risk_notice)}</span>` : ""}</td>
        <td data-label="상태">${badge(statusOf(contract))}${amendmentBadges(contract)}<small>${esc(when)}</small>${gapBadge(rowMissingCount(null, contract))}</td>
        <td data-label="처리"><button class="btn" type="button" data-cv41-contract="${esc(contract.id)}">${key === "draft" ? "이어서 작성" : "열기"}</button>${key === "signed" ? ` <button class="btn" type="button" data-cv41-pdf="${esc(contract.id)}">서명본 PDF</button> <button class="btn" type="button" data-cv41-amend-row="${esc(contract.id)}">변경 계약 작성</button>` : ""}${previewButton(pick(contract, "employeeEmail"), pick(contract, "employeeName"))}</td>
      </tr>`;
    }).join("");
    return `<div class="toolbar">${filters}</div>${list.length ? `<div class="table-wrap"><table class="cv41-table"><thead><tr><th>직원</th><th>사업자·지점</th><th>계약 유형</th><th>상태</th><th>처리</th></tr></thead><tbody>${rows}</tbody></table></div>` : '<div class="empty">조건에 맞는 계약서가 없습니다. 새 계약 작성으로 시작하십시오.</div>'}`;
  }

  // ---------- 편집기 ----------
  const STEPS = ["대상 확인", "계약조건 입력", "미리보기", "저장·서명요청"];
  function ensureDialog() {
    if (dialog) return dialog;
    dialog = document.createElement("dialog");
    dialog.id = "contractEditorV41";
    dialog.className = "cv41-dialog";
    dialog.setAttribute("aria-labelledby", "cv41Title");
    dialog.addEventListener("cancel", event => { event.preventDefault(); closeEditor(); });
    document.body.append(dialog);
    return dialog;
  }
  function freshEditorState() {
    return {
      previewed: false,
      busy: "",
      error: "",
      missing: [],
      notify: null,
      dupWarnings: [],
      sessionLost: false,
      wageManual: new Set(),
      autoComposition: "",
      wageNotice: "",
      sched: SCH ? SCH.emptySchedule() : null,
      schedManual: new Set(),
      schedSource: "",
      schedUnparsed: false,
      auto: freshAuto(),
      autoManual: new Set(),
      autoResult: null
    };
  }
  function openEditor({ employee = null, contract = null }) {
    const target = contract
      ? { employee_request_id: pick(contract, "employeeRequestId"), business_id: pick(contract, "businessId"), branch: pick(contract, "branch") }
      : employee ? { employee_request_id: employee.id, business_id: employee.business_id, branch: employee.branch } : null;
    E = {
      ...freshEditorState(),
      employee: employee || (contract ? S.employees.find(item => employeeKey(item) === String(pick(contract, "employeeRequestId"))) : null) || null,
      target,
      contract: contract || null,
      values: contract ? valuesFromContract(contract) : employee ? valuesFromEmployee(employee) : {},
      step: contract ? (statusOf(contract)[0] === "draft" ? 1 : 3) : employee ? 1 : 0,
      dirty: false
    };
    if (contract) E.wageManual = wageManualFor(E.values);
    if (contract) initSchedule("saved"); else if (employee) initSchedule("new");
    initAuto(contract ? "saved" : "new");
    setUrl(contract ? { cv41_contract: contract.id } : employee ? { cv41_request: employee.id } : {});
    ensureDialog();
    render();
    if (!dialog.open) dialog.showModal();
    if (!contract && employee) refreshBankReference();
    if (E.step === 3) loadSavedResidentPreview();
  }
  const bankFields = { bank_name: "bankName", bank_account_holder: "bankAccountHolder", bank_account_number: "bankAccountNumber" };
  function bankReferenceHtml() {
    if (!E?.employee || E.contract) return "";
    const ref = E.bankReference;
    const message = E.bankMessage || (ref?.extract_status === "extracted" ? "통장 판독 정보 확인됨" : "통장 판독 정보 확인 중 — 직접 입력할 수 있습니다.");
    return `<small role="status">${esc(message)}</small>${ref?.document_id ? `<button class="btn" type="button" data-cv41-reextract="${esc(ref.document_id)}" data-extract-kind="bankbook" ${E.bankBusy ? "disabled" : ""}>통장 재판독</button>` : ""}<button class="btn" type="button" data-cv41-bank-refresh>등록 정보 다시 확인</button>`;
  }
  function updateBankReferenceUi() {
    const box = dialog?.querySelector("#cv41BankReference");
    if (!box) return;
    box.innerHTML = bankReferenceHtml();
    wireMissing(box);
    box.querySelector("[data-cv41-bank-refresh]")?.addEventListener("click", () => refreshBankReference());
  }
  async function refreshBankReference() {
    const editor = E;
    if (!editor?.employee || editor.contract) return;
    const employeeId = employeeKey(editor.employee);
    const sequence = editor.bankSequence = (editor.bankSequence || 0) + 1;
    try {
      const ref = await api(`/contracts/creation-reference?employee_request_id=${encodeURIComponent(employeeId)}&business_id=${encodeURIComponent(editor.target.business_id)}`);
      if (E !== editor || employeeKey(E.employee || {}) !== employeeId || editor.bankSequence !== sequence || E.contract) return;
      E.bankReference = ref;
      const entries = Object.entries(bankFields);
      const automatic = bankAutomaticValues.get(E.values) || {};
      const manual = name => E.bankManual?.has(name) ||
        (String(E.values[name] || "") !== String(automatic[name] || ""));
      const manualNumber = manual("bankAccountNumber") ? String(E.values.bankAccountNumber || "").replace(/\D/g, "") : "";
      const conflict = !!manualNumber && manualNumber !== String(ref.fields?.bank_account_number || "").replace(/\D/g, "");
      if (ref.extract_status === "extracted" && !ref.last_attempt_failed && !conflict) {
        entries.forEach(([key, name]) => {
          if (!manual(name) && ref.fields?.[key]) {
            E.values[name] = ref.fields[key];
            automatic[name] = ref.fields[key];
            const input = dialog.querySelector(`[data-cv41-field][name="${name}"]`);
            if (input) input.value = ref.fields[key];
            E.dirty = true; E.previewed = false;
          }
        });
        E.values.bankAccountMasked = ref.fields.bank_account_masked || "";
        bankAutomaticValues.set(E.values, automatic);
      }
      E.bankMessage = ref.last_attempt_failed ? "최근 재판독 실패 — 이전 판독값을 확인하거나 직접 입력하십시오."
        : conflict ? "수기 계좌를 유지했습니다. 은행·예금주·계좌번호를 함께 확인하십시오."
        : ref.extract_status === "extracted" ? "통장 판독 정보 확인됨"
        : "통장 판독 정보 없음·확인 필요 — 서류 등록·재판독 또는 직접 입력하십시오.";
    } catch (_error) {
      if (E !== editor || employeeKey(E.employee || {}) !== employeeId || editor.bankSequence !== sequence) return;
      E.bankMessage = "통장 정보 조회 실패 — 다시 확인하거나 직접 입력하십시오.";
    }
    updateBankReferenceUi();
  }
  function closeEditor() {
    if (E?.dirty && !confirm("저장하지 않은 계약 조건이 있습니다. 닫으면 입력값이 사라집니다. 닫을까요?")) return;
    E = null;
    setUrl({});
    dialog?.close();
    dialog?.replaceChildren();
  }
  function setUrl(params) {
    const url = new URL(location.href);
    url.searchParams.delete("cv41_contract");
    url.searchParams.delete("cv41_request");
    Object.entries(params).forEach(([key, value]) => { if (value) url.searchParams.set(key, value); });
    history.replaceState(history.state, "", url.toString());
  }
  function restoreFromUrl() {
    if (E) return;
    const params = new URLSearchParams(location.search);
    const contractId = params.get("cv41_contract");
    const requestId = params.get("cv41_request");
    if (contractId) {
      const contract = S.contracts.find(item => String(item.id) === contractId);
      if (contract) openEditor({ contract }); else { setUrl({}); S.ctx?.toast?.("열려 있던 계약서를 찾을 수 없습니다. 권한이나 삭제 여부를 확인하십시오."); }
    } else if (requestId) {
      const employee = S.employees.find(item => employeeKey(item) === requestId);
      if (employee) openEditor({ employee }); else setUrl({});
    }
  }
  function readOnly() { const key = E.contract ? statusOf(E.contract)[0] : "draft"; return key === "signed"; }

  function render() {
    if (!E || !dialog) return;
    const saved = E.contract;
    const [statusKey] = saved ? statusOf(saved) : ["new"];
    const who = E.values.employeeName || E.employee?.name || "직원 선택 전";
    const where = E.target ? `${businessName(E.target.business_id)} · ${E.target.branch || "지점 미정"}` : "회사·점포 선택 전";
    const steps = STEPS.map((label, index) => `<li class="${index === E.step ? "active" : index < E.step ? "done" : ""}" ${index === E.step ? 'aria-current="step"' : ""}>${index + 1}. ${label}</li>`).join("");
    let body = "";
    if (E.step === 0) body = stepTarget();
    else if (E.step === 1) body = stepConditions();
    else if (E.step === 2) body = stepPreview();
    else body = stepSaved();
    dialog.innerHTML = `
      <div class="modal-head cv41-head"><div><h2 id="cv41Title">근로계약서 ${saved ? "관리" : "작성"}</h2><p>${esc(who)} · ${esc(where)}${saved ? ` · ${badge(statusOf(saved))}` : ""}</p></div><button class="close" type="button" data-cv41-close aria-label="닫기">×</button></div>
      <ol class="cv41-steps">${steps}</ol>
      ${E.sessionLost ? `<div class="cv41-alert bad" role="alert"><b>로그인이 만료되었습니다.</b> 입력값은 이 창에 남아 있습니다. <a href="/static/apps/obys/login.html" target="_blank" rel="noopener">새 창에서 로그인</a>한 뒤 아래 버튼을 다시 누르십시오. 다른 계정으로 로그인하면 이 창을 닫고 새로 여십시오.</div>` : ""}
      ${E.error ? `<div class="cv41-alert bad" role="alert" id="cv41Error">${esc(E.error)}${E.missing.length ? `<ul>${E.missing.map(label => `<li>${esc(label)}</li>`).join("")}</ul>` : ""}</div>` : ""}
      <div class="cv41-body">${body}</div>
      <div class="cv41-foot">${footer(statusKey)}</div>`;
    wire();
  }
  function stepTarget() {
    const options = visibleEmployees().map(employee => {
      const latest = contractsOf(employee)[0];
      return `<option value="${esc(employeeKey(employee))}">${esc(employee.name || "이름 없음")} · ${esc(businessName(employee.business_id))} · ${esc(employee.branch || "지점 미정")}${latest ? ` (계약 ${esc(statusOf(latest)[1])})` : ""}</option>`;
    }).join("");
    const employee = E.employee;
    const latest = employee ? contractsOf(employee)[0] : null;
    const extractionGaps = (employee?.onboarding_documents || []).filter(item => item.extract_status === "needs_review" && ["bankbook", "id_card", "resident_register"].includes(item.document_type));
    const extractionHints = extractionGaps.map(item => `${item.document_type === "bankbook" ? "통장사본 계좌 확인 필요" : "신분증 판독 실패"} — <button class="btn" type="button" data-cv41-reextract="${esc(item.id)}" data-extract-kind="${item.document_type === "bankbook" ? "bankbook" : "identity"}">재판독</button> 또는 직접 입력`).join("<br>");
    const gaps = employee ? [["연락처", employee.phone], ["주민등록번호", employee.resident_no_masked], ["주소", employee.address]].filter(([, v]) => !v).map(([k]) => k) : [];
    return `
      <p class="notice">승인된 입사요청만 계약 대상이 됩니다. 한 직원이 여러 점포에서 일하면 점포(사업자)마다 따로 계약합니다.</p>
      <div class="form-field"><label for="cv41Employee">계약할 승인 직원</label><select id="cv41Employee" class="field"><option value="">직원을 고르십시오</option>${options}</select></div>
      ${visibleEmployees().length ? "" : '<div class="empty">이 사업자에 승인된 직원이 없습니다. 직원 현황에서 가입요청을 먼저 승인하거나 화면 위 사업자 선택을 바꾸십시오.</div>'}
      ${employee ? `<div class="detail-grid cv41-target">
        <div class="detail-cell"><small>직원</small><b>${esc(employee.name || "-")}</b><small>${esc(employee.email_masked || "")}</small></div>
        <div class="detail-cell"><small>사업자(사용자)</small><b>${esc(businessName(employee.business_id))}</b></div>
        <div class="detail-cell"><small>근무 지점</small><b>${esc(employee.branch || "지점 미정")}</b></div>
        <div class="detail-cell"><small>입사서류</small><b>${Number(employee.onboarding_document_count || 0)}건</b><small>${extractionHints}<br>${gaps.length ? `비어 있는 정보: ${esc(gaps.join(", "))} — 계약조건 단계에서 입력합니다.` : "인적사항 확인됨"}</small><button class="btn" type="button" data-cv41-docs-open>서류 등록·확인</button></div>
      </div>${latest ? `<p class="cv41-alert warn">이 직원에게 이미 ${esc(statusOf(latest)[1])} 계약서가 있습니다. <button class="btn" type="button" data-cv41-contract-open="${esc(latest.id)}">기존 계약 열기</button> 새로 작성하면 별도 계약서가 됩니다.</p>` : ""}` : ""}`;
  }
  function fieldControl(field) {
    const value = E.values[field.name] ?? "";
    const monthly = E.values.wageType === "monthly";
    const mealLocked = field.name === "nonTaxMealAllowance" && monthly && E.values.mealProvision !== "cash_no_meal";
    const disabled = readOnly() || field.readonly || (field.name === "baseSalary" && monthly) || autoLocked(field.name) ? "readonly" : mealLocked ? "disabled" : "";
    const wagePair = field.name === "wage" ? WAGE_LABELS[E.values.wageType] : null;
    const hint = mealLocked ? EMPLOYER_MEAL_NOTE : field.name === "wage" && isFreelancerNow() ? FEE_HINTS[feeBasisNow()] : wagePair ? wagePair[1] : field.hint;
    const invalid = E.missing.some(label => FIELD_BY_LABEL.get(label) === field.name) || Boolean(E.live?.has(field.name));
    const suggestion = invalid && !readOnly() ? suggestionFor(field.name) : null;
    const id = `cv41_${field.name}`;
    const common = `id="${id}" name="${field.name}" data-cv41-field ${invalid ? 'aria-invalid="true"' : ""} ${hint ? `aria-describedby="${id}_hint"` : ""}`;
    let control;
    if (field.type === "select") {
      control = `<select class="field" ${common} ${readOnly() ? "disabled" : ""}>${field.options().map(([key, label]) => `<option value="${esc(key)}" ${String(value) === String(key) ? "selected" : ""}>${esc(label)}</option>`).join("")}</select>`;
    } else if (field.type === "textarea") {
      control = `<textarea class="field" rows="3" ${common} ${disabled}>${esc(value)}</textarea>`;
    } else {
      const type = field.type === "number" ? 'type="number" inputmode="numeric" min="0" step="1"' : `type="${field.type}"`;
      const residentField = field.name === "employeeResidentNo";
      const mask = residentField ? C.contractResidentMask(E.values) : "";
      const attributes = residentField ? `inputmode="numeric" maxlength="14" autocomplete="off" placeholder="${esc(mask || "000000-0000000")}"` : "";
      control = `<input class="field" ${type} ${common} value="${esc(residentField ? "" : value)}" ${disabled} ${attributes}>`;
    }
    const scopeButton = field.name === "freelancerScope" && scopePresetEditable()
      ? '<button class="btn primary" type="button" data-cv41-restaurant-scope>배달식당 운영관리 기본안 넣기</button>' : "";
    const suggestHtml = suggestion ? `<button class="btn cv41-suggest" type="button" data-cv41-suggest="${esc(field.name)}">추천값 넣기: ${esc(shortText(suggestion.value))}</button>` : "";
    return `<div class="form-field ${invalid ? "invalid" : ""} ${field.type === "textarea" ? "wide" : ""}"><label for="${id}">${esc(wageLabelOf(field))}${invalid ? ' <span class="cv41-req">필수·비어 있음</span>' : ""}${schedBadge(field.name)}</label>${control}${field.name === "bankAccountNumber" ? `<div id="cv41BankReference">${bankReferenceHtml()}</div>` : ""}${scopeButton}${autoToggleHtml(field.name)}${suggestHtml}${hint ? `<small id="${id}_hint">${esc(hint)}</small>` : ""}${field.name === "baseSalary" ? `<div id="cv41WageNote" aria-live="polite">${wageNoteHtml()}</div>` : ""}</div>`;
  }
  function stepConditions() {
    const type = E.values.contractType || "part_time";
    const monthlyWage = E.values.wageType === "monthly";
    const visible = field => (!field.only || field.only === type) && (monthlyWage || !WAGE_SPLIT_FIELDS.includes(field.name)) && !(type === "freelancer" && ["probationPeriod", "wageType"].includes(field.name));
    if (AUTO) autoRun();
    const live = liveCheck();
    const liveLabels = live.labels;
    E.live = missingNames(liveLabels);
    const groupHtml = GROUPS.map(([key, title]) => {
      const fields = FIELDS.filter(field => field.g === key && visible(field));
      const hasMissing = fields.some(field => E.missing.some(label => FIELD_BY_LABEL.get(label) === field.name) || E.live.has(field.name));
      if (type === "freelancer") title = ({wage:"용역비·정산",work:"수행 일정·추가 약정",employee:"수행자 인적사항 (가입·입사서류에서 자동 채움)",employer:"발주자(사업자) 정보"})[key] || title;
      const collapsible = key === "employee" || key === "employer";
      const picker = key === "work" && schedVisible() ? schedHtml() : "";
      const autoIn = autoInputsHtml(key);
      const minorOpen = key === "employee" && Boolean(E.autoResult?.age?.minor);
      const inner = `${autoIn}${picker}<div class="form-grid">${fields.map(fieldControl).join("")}</div>`;
      return collapsible
        ? `<details class="cv41-group" ${hasMissing || minorOpen ? "open" : ""}><summary>${esc(title)}</summary>${inner}</details>`
        : `<fieldset class="cv41-group"><legend>${esc(title)}</legend>${inner}</fieldset>`;
    }).join("");
    const lockNote = E.contract && statusOf(E.contract)[0] === "requested"
      ? '<p class="cv41-alert warn">서명요청을 보낸 계약서입니다. 조건을 바꿔 저장하면 보낸 서명 링크가 무효가 되고 서명요청을 다시 보내야 합니다.</p>' : "";
    return `${lockNote}${amendNoteHtml()}${type === "freelancer" ? `<div id="cv41FeeNotice" aria-live="polite">${feeNoticeHtml()}</div>` : ""}${type === "freelancer" ? '<p class="notice">용역 시작일·기간·확정 용역비·업무내용을 입력하면 기간·정산·업무범위가 자동 반영됩니다. 직접 수정한 약정은 보존합니다. 검수·분할 지급·해지 정산은 합의 내용을 확인하십시오.</p>' : ''}<p class="notice" ${type === "freelancer" ? 'hidden' : ''}>표준 조항은 초안입니다. 실제 근무표·임금으로 고쳐 쓰십시오. 임금 금액은 자동으로 넣지 않습니다. 임금 방식과 금액을 넣으면 기본임금·주휴수당·연장/야간 가산·월 예상 총액과 임금 구성/공제 문구가 자동 계산됩니다(월급제는 과세 기본급·비과세 식대·기타 과세수당도). <button class="btn" type="button" data-cv41-defaults ${readOnly() ? "disabled" : ""}>빈 칸을 표준 조항으로 채우기</button></p>${AUTO ? `<section class="cv41-autosum" id="cv41AutoSummary" aria-live="polite" aria-label="자동 계산 요약">${autoSummaryHtml()}</section>` : ""}${readOnly() ? "" : `<div id="cv41Missing">${missingPanelHtml(liveLabels, live.blocker)}</div>`}${groupHtml}`;
  }
  /** 막지 않는 안내: 시급 최저임금 미달과 근로자성 위험. 화면 글자로 보여 주고 title 속성에만 두지 않는다. */
  function feeNoticeHtml() {
    if (!isFreelancerNow()) return "";
    const basis = feeBasisNow();
    const employee = (S.employees || []).find(row => String(row.id) === String(E.target?.employee_request_id || ""));
    const notices = [...C.feeWarnings("freelancer", basis, E.values.wage), C.laborRiskNotice("freelancer", basis, employee?.work_pattern?.weekdays)].filter(Boolean);
    return notices.map(text => `<p class="cv41-alert warn" role="status">${esc(text)}</p>`).join("");
  }
  function amendNoteHtml() {
    const originalId = E.values.amendsContractId;
    if (!originalId) return "";
    const original = contractById(originalId);
    const day = original ? (pick(original, "contractDate") || pick(original, "startDate")) : "";
    return `<p class="cv41-alert warn" role="status"><b>변경 계약입니다.</b> 원계약(${esc(day || String(originalId).slice(0, 8))})의 서명본은 바뀌지 않고 ‘이전 계약’으로 표시됩니다. 입사일(시작일)·종료일과 임금·근무 조건은 원계약 값으로 채웠습니다. 계약일자는 오늘로 채웠으니 변경 조건을 적용할 날짜로 고쳐 쓰십시오 — 이 날짜부터 바뀐 조건이 적용됩니다. 입사일은 바꾸지 마십시오.</p>`;
  }
  /** 서명 완료 계약을 복사해 새 draft 로 연다. 입사일(시작일)·종료일은 원계약 값을 그대로 쓰고, 계약일자(변경 조건 적용일)는 오늘로 채운다.
   *  예전에는 세 날짜를 비워 직접 입력하게 했고, 입사일 칸에 작성일이 들어가는 오기재가 생겼다(2026-11-03 김정환 170bf607). */
  function startAmendment() {
    const original = E?.contract;
    if (!original || statusOf(original)[0] !== "signed" || E.busy) return;
    const employee = S.employees.find(item => employeeKey(item) === String(pick(original, "employeeRequestId"))) || null;
    E = {
      ...freshEditorState(),
      employee,
      target: { employee_request_id: pick(original, "employeeRequestId"), business_id: pick(original, "businessId"), branch: pick(original, "branch") },
      contract: null,
      values: { ...valuesFromContract(original),
        residentNoMasked: C.contractResidentMask(employee), employeeBirthDate: employee?.birth_date || "",
        amendsContractId: String(original.id), contractDate: C.today(),
        startDate: String(pick(original, "startDate")), endDate: String(pick(original, "endDate")) },
      step: 1,
      dirty: true
    };
    E.wageManual = wageManualFor(E.values);
    initSchedule("saved");
    initAuto("saved");
    setUrl(employee ? { cv41_request: employee.id } : {});
    render();
  }
  function currentDraft() { return draftFromValues(E.values, E.target || {}); }
  function stepPreview() {
    const html = C.contractPreviewHtml({ ...currentDraft(), ...E.residentPreview });
    return `<p class="notice">아래는 입력한 조건 그대로의 계약서입니다. 사용자 정보가 비어 있으면 저장할 때 사업자 등록정보로 채워지고, 저장 후 화면에 서버 기준 계약서가 다시 표시됩니다.</p><div class="cv41-guidance">${C.contractDraftGuidanceHtml(currentDraft())}</div><article class="cv41-paper">${html}</article>`;
  }
  function dupWarningHtml() {
    return (E.dupWarnings || []).map(item => `<div class="cv41-alert warn" role="status"><b>중복 계정 경고</b> ${esc(item.message)}</div>`).join("");
  }
  function notifyHtml() {
    if (!E.notify) return dupWarningHtml();
    const status = String(E.notify.status || "");
    const ok = status === "sent" || status === "success" || status === "ok";
    const channels = (E.notify.channels || []).map(item => `<li>${esc(item.channel || "-")}: ${esc(item.status || "-")}${item.target_masked ? ` (${esc(item.target_masked)})` : ""}${item.error_detail ? ` — ${esc(String(item.error_detail).slice(0, 120))}` : ""}</li>`).join("");
    return `<div class="cv41-alert ${ok ? "good" : "warn"}" role="status"><b>${ok ? "직원에게 서명 알림을 보냈습니다." : "서명요청은 저장됐지만 알림 전송은 확인되지 않았습니다."}</b>${ok ? "" : " 서명 링크를 복사해 직접 보내거나 ‘알림 다시 보내기’를 누르십시오."}${channels ? `<ul>${channels}</ul>` : ""}</div>${dupWarningHtml()}`;
  }
  function stepSaved() {
    const contract = E.contract;
    if (!contract) return '<div class="empty">아직 저장되지 않았습니다.</div>';
    const [key] = statusOf(contract);
    const rows = [
      ["계약서 번호", contract.id], ["상태", statusOf(contract)[1]], ["마지막 저장", fmtTime(contract.updated_at)],
      ["서명요청", fmtTime(contract.requested_at)], ["서명 완료", fmtTime(contract.signed_at)],
      ["서명본 PDF", key === "signed" ? (contract.signed_pdf_path ? "준비됨" : "미생성 — 다시 만들기 가능") : "서명 후 생성"]
    ];
    const next = key === "draft" ? "다음 단계: 서명 요청 보내기" : key === "requested" ? "직원 본인 서명을 기다리는 중입니다." : key === "signed" ? "서명이 끝났습니다. 서명본 PDF를 내려받아 보관하십시오." : "";
    return `${E.dirty ? '<p class="cv41-alert warn">저장 후 조건을 바꿨습니다. 다시 저장해야 서명요청을 보낼 수 있습니다.</p>' : ""}
      <div class="detail-grid">${rows.map(([k, v]) => `<div class="detail-cell"><small>${esc(k)}</small><b>${esc(v || "-")}</b></div>`).join("")}</div>
      <p class="notice"><b>${esc(next)}</b></p>${notifyHtml()}
      ${key === "signed" ? "" : `<div class="cv41-guidance">${C.contractDraftGuidanceHtml(contract)}</div>`}
      <article class="cv41-paper">${C.contractPreviewHtml({ ...contract, ...E.residentPreview })}</article>`;
  }
  function footer(statusKey) {
    const busy = E.busy;
    const dis = flag => (busy || flag ? "disabled" : "");
    const parts = [];
    if (E.step === 0) parts.push(`<button class="btn primary" type="button" data-cv41-go="1" ${dis(!E.employee)}>계약조건 입력</button>`);
    if (E.step === 1) {
      parts.push(`<button class="btn" type="button" data-cv41-go="${E.contract ? 3 : 0}" ${dis(false)}>${E.contract ? "저장된 계약 보기" : "대상 다시 고르기"}</button>`);
      parts.push(`<button class="btn primary" type="button" data-cv41-preview ${dis(readOnly())}>미리보기</button>`);
    }
    if (E.step === 2) {
      parts.push(`<button class="btn" type="button" data-cv41-go="1" ${dis(false)}>조건 수정</button>`);
      parts.push(`<button class="btn primary" type="button" data-cv41-save ${dis(readOnly())}>${busy === "save" ? "저장 중…" : "이 내용으로 저장"}</button>`);
    }
    if (E.step === 3 && E.contract) {
      if (statusKey !== "signed") parts.push(`<button class="btn" type="button" data-cv41-go="1" ${dis(false)}>조건 수정</button>`);
      if (statusKey === "draft") parts.push(`<button class="btn primary" type="button" data-cv41-request ${dis(E.dirty)}>${busy === "request" ? "요청 중…" : "서명 요청 보내기"}</button>`);
      if (statusKey === "requested") {
        parts.push(`<button class="btn" type="button" data-cv41-copy ${dis(!E.contract.sign_token)}>서명 링크 복사</button>`);
        parts.push(`<button class="btn primary" type="button" data-cv41-resend ${dis(false)}>${busy === "resend" ? "보내는 중…" : "알림 다시 보내기"}</button>`);
      }
      if (statusKey === "signed") {
        parts.push(`<button class="btn" type="button" data-cv41-amend ${dis(false)}>변경 계약 작성</button>`);
        parts.push(`<button class="btn" type="button" data-cv41-regen ${dis(false)}>${busy === "regen" ? "만드는 중…" : "PDF 다시 만들기"}</button>`);
        parts.push(`<button class="btn primary" type="button" data-cv41-pdf-now ${dis(false)}>${busy === "pdf" ? "내려받는 중…" : "서명본 PDF 내려받기"}</button>`);
      }
    }
    parts.push(`<button class="btn" type="button" data-cv41-close>닫기</button>`);
    return parts.join("");
  }
  function scopePresetEditable() {
    return !readOnly() && E.values.contractType === "freelancer" && (!E.contract || E.contract.status === "draft");
  }
  function wire() {
    const residentField = dialog.querySelector("#cv41_employeeResidentNo");
    if (residentField && !readOnly()) residentField.value = E.values.employeeResidentNo || "";
    dialog.querySelector("[data-cv41-restaurant-scope]")?.addEventListener("click", () => {
      if (!scopePresetEditable()) return;
      if (String(E.values.freelancerScope || "").trim() && !confirm("기존 업무범위를 배달식당 운영관리 기본안으로 교체하시겠습니까?")) return;
      Object.assign(E.values, C.deliveryRestaurantDefaults(businessRecord(E.target?.business_id), { ...E.values, branch: E.target?.branch }));
      E.autoManual.add("freelancerScope");
      E.dirty = true; E.previewed = false;
      render();
    });
    dialog.querySelectorAll("[data-cv41-close]").forEach(button => button.addEventListener("click", closeEditor));
    dialog.querySelector("#cv41Employee")?.addEventListener("change", event => {
      const employee = S.employees.find(item => employeeKey(item) === event.target.value) || null;
      E.bankSelection = Symbol("employment");
      E.bankSequence = (E.bankSequence || 0) + 1;
      E.bankReference = null; E.bankMessage = ""; E.bankBusy = false; E.bankManual = new Set();
      E.employee = employee;
      E.target = employee ? { employee_request_id: employee.id, business_id: employee.business_id, branch: employee.branch } : null;
      E.values = employee ? valuesFromEmployee(employee) : {};
      E.wageManual = new Set(); E.autoComposition = ""; E.wageNotice = "";
      E.contract = null;
      E.sched = SCH ? SCH.emptySchedule() : null; E.schedManual = new Set(); E.schedSource = ""; E.schedUnparsed = false;
      if (employee) initSchedule("new");
      initAuto("new");
      setUrl(employee ? { cv41_request: employee.id } : {});
      render();
      dialog.querySelector("#cv41Employee").value = employee ? employeeKey(employee) : "";
      if (employee) refreshBankReference();
    });
    if (E.employee && dialog.querySelector("#cv41Employee")) dialog.querySelector("#cv41Employee").value = employeeKey(E.employee);
    dialog.querySelector("[data-cv41-contract-open]")?.addEventListener("click", event => {
      const contract = S.contracts.find(item => String(item.id) === event.target.dataset.cv41ContractOpen);
      if (contract) openEditor({ contract });
    });
    dialog.querySelectorAll("[data-cv41-field]").forEach(input => {
      const handler = () => {
        const prevType = E.values.contractType || "part_time";
        const prevTax = E.values.employmentTaxType || "four_insurance";
        E.values[input.name] = input.value;
        if (Object.values(bankFields).includes(input.name)) {
          (E.bankManual ||= new Set()).add(input.name);
          if (input.name === "bankAccountNumber") E.values.bankAccountMasked = "";
        }
        E.dirty = true;
        E.previewed = false;
        if (input.name === "nonTaxMealAllowance") {
          if (String(input.value).trim() === "") E.wageManual.delete(input.name); else E.wageManual.add(input.name);
        }
        if (input.name === "mealProvision") E.wageManual.delete("nonTaxMealAllowance");
        E.wageNotice = "";
        if (schedVisible() && SCH.GEN_FIELDS.includes(input.name)) {
          if (String(input.value).trim() === "") E.schedManual.delete(input.name); else E.schedManual.add(input.name);
          updateManualBadges();
        }
        if (AUTO && AUTO.AUTO_TEXT_FIELDS.includes(input.name) && autoOn()) {
          if (String(input.value).trim() === "") E.autoManual.delete(input.name); else E.autoManual.add(input.name);
        }
        if (input.name === "contractType") {
          switchContractType(input.value, prevType, prevTax);
          syncWageAuto();
          schedAfterTypeChange(input.value);
          render();
          return;
        }
        if (WAGE_TRIGGERS.has(input.name)) {
          // 입력 중인 칸은 덮어쓰지 않는다(blur 시 change 에서 정리).
          syncWageAuto(input.tagName === "SELECT" ? null : input.name);
          if (input.tagName === "SELECT") { render(); return; }
          syncWageDom(input);
        }
        const feeBox = dialog.querySelector("#cv41FeeNotice");
        if (feeBox) feeBox.innerHTML = feeNoticeHtml();
        if (AUTO) { autoRun(input); autoDomSync(); }
      };
      input.addEventListener(input.tagName === "SELECT" ? "change" : "input", handler);
      if (WAGE_TRIGGERS.has(input.name) && input.tagName !== "SELECT") {
        input.addEventListener("change", () => {
          const before = E.values[input.name];
          syncWageAuto();
          if (input.name === "nonTaxMealAllowance" && String(before ?? "").trim() !== "" && String(E.values[input.name]) !== String(before)) {
            E.wageNotice = `비과세 식대는 월 ${C.formatMoney(C.NON_TAX_MEAL_LIMIT)}과 확정 임금 중 작은 금액까지만 넣을 수 있어 조정했습니다.`;
          }
          syncWageDom(null);
          if (AUTO) { autoRun(); autoDomSync(); }
        });
      }
      if (input.name !== "contractType") input.addEventListener("change", refreshMissing);
    });
    wireMissing(dialog);
    dialog.querySelector("[data-cv41-bank-refresh]")?.addEventListener("click", () => refreshBankReference());
    wireSched();
    wireAuto();
    wireWageFit(dialog.querySelector("#cv41WageNote"));
    dialog.querySelectorAll("[data-cv41-docs-open]").forEach(button => button.addEventListener("click", () => { if (E.employee) openDocs(E.employee); }));
    dialog.querySelector("[data-cv41-defaults]")?.addEventListener("click", () => { applyDefaults(false); E.dirty = true; render(); });
    dialog.querySelectorAll("[data-cv41-go]").forEach(button => button.addEventListener("click", () => {
      E.step = Number(button.dataset.cv41Go);
      E.error = "";
      E.residentPreview = null;
      render();
      if (E.step === 3) loadSavedResidentPreview();
    }));
    dialog.querySelector("[data-cv41-preview]")?.addEventListener("click", previewStep);
    dialog.querySelector("[data-cv41-save]")?.addEventListener("click", save);
    dialog.querySelector("[data-cv41-request]")?.addEventListener("click", requestSignature);
    dialog.querySelector("[data-cv41-resend]")?.addEventListener("click", resendNotice);
    dialog.querySelector("[data-cv41-copy]")?.addEventListener("click", copyLink);
    dialog.querySelector("[data-cv41-amend]")?.addEventListener("click", startAmendment);
    dialog.querySelector("[data-cv41-regen]")?.addEventListener("click", regeneratePdf);
    dialog.querySelector("[data-cv41-pdf-now]")?.addEventListener("click", event => downloadPdf(E.contract.id, event.target));
    const firstInvalid = E.missing.length ? dialog.querySelector('[aria-invalid="true"]') : null;
    if (firstInvalid) firstInvalid.focus();
  }

  // ---------- 빈 필수값 표시·추천값 ----------
  function shortText(value) { const text = String(value ?? ""); return text.length > 30 ? `${text.slice(0, 30)}…` : text; }
  /** 비어 있는 필수값에 넣을 추천값. 누를 때만 들어간다(자동 입력 아님). */
  function suggestionFor(name) {
    if (!E) return null;
    const employee = E.employee || {};
    const business = businessRecord(E.target?.business_id);
    const from = (value, note) => (String(value ?? "").trim() ? { value: String(value), note } : null);
    switch (name) {
      case "contractDate": return from(C.today(), "오늘");
      case "startDate": {
        // 변경 계약의 입사일은 원계약 입사일이다. 계약일자(적용일)를 입사일로 추천하지 않는다.
        const original = E.values.amendsContractId ? contractById(E.values.amendsContractId) : null;
        if (original) return from(pick(original, "startDate"), "원계약 입사일");
        return from(E.values.contractDate || C.today(), "계약 작성일");
      }
      case "workplace": return E.target?.branch ? from(`${businessName(E.target.business_id)} ${E.target.branch}`, "근무 지점") : null;
      case "employeeName": return from(employee.name, "가입 정보");
      case "employeePhone": return from(employee.phone, "가입 정보");
      case "employeeAddress": return from(employee.address, "입사서류");
      case "employeeNationality": return from("대한민국", "기본값");
      case "employerName": return from(business.trade_name || business.tradeName || business.name, "사업자 등록정보");
      case "employerRegistrationNo": return from(business.registration_no, "사업자 등록정보");
      case "employerRepresentative": return from(business.representative, "사업자 등록정보");
      case "employerPhone": return from(business.phone, "사업자 등록정보");
      case "employerAddress": return from(business.address, "사업자 등록정보");
      case "wage": return (isFreelancerNow() ? feeBasisNow() : E.values.wageType || "hourly") === "hourly" ? from(C.MINIMUM_HOURLY_WAGE_2026, "2026년 최저시급 — 실제 시급인지 확인") : null;
      default: break;
    }
    if (NO_DEFAULT.has(name)) return null;
    const defaults = C.defaultsFor(E.values.contractType || "part_time", E.values.employmentTaxType || "four_insurance", { ...businessRecord(E.target?.business_id), id: E.target?.business_id, branch: E.target?.branch });
    return from(defaults[name], "표준 조항");
  }
  function liveCheck() {
    if (!E || readOnly()) return { labels: [], blocker: "" };
    try {
      const result = checkLocally(currentDraft());
      if (result.ok) return { labels: [], blocker: autoBlockMessage() };
      return { labels: result.missing, blocker: result.missing.length ? "" : (result.message || "계약 조건을 확인하십시오.") };
    } catch (error) { return { labels: [], blocker: String(error?.message || error) }; }
  }
  function liveMissing() { return liveCheck().labels; }
  const FIXED_WORK_RE = /(출퇴근|근무표|주\s*\d+\s*시간|월\/화|화\/수|수\/목|목\/금|금\/토|토\/일|상시|교대)/;
  /** 3.3% 용역계약의 유형 충돌을 한꺼번에 찾는다(검사는 첫 번째 충돌만 알려 주므로 하나 고치면 다음 것이 또 막았다). */
  function freelancerConflicts() {
    const v = E?.values || {};
    if (String(v.contractType || "") !== "freelancer") return [];
    const out = [];
    if (v.employmentTaxType !== "freelancer_33" || !C.FREELANCER_WAGE_TYPES.includes(v.wageType)) out.push("wage");
    if (FIXED_WORK_RE.test([v.workTime, v.weeklyHours, v.workDays].join(" "))) out.push("schedule");
    return out;
  }
  function freelancerBlockerHtml(conflicts) {
    const reasons = [];
    if (conflicts.includes("wage")) reasons.push(`임금 방식이 '${esc(C.wageTypeLabels[E.values.wageType] || E.values.wageType || "미지정")}'입니다. 3.3% 용역계약은 건별/용역비 방식으로 작성하고, 시급·일급·월정액은 [산정 기준]에서 고릅니다. 건별/용역비로 바꾸면 기존 금액은 1회 용역비가 아니므로 [확정 용역비]를 비웁니다.`);
    if (conflicts.includes("schedule")) reasons.push("근무일·근무시간·주 소정근로시간에 고정 요일·시간 표현이 있습니다. 정해진 요일·시간에 일하면 근로자로 판정될 수 있습니다.");
    const fixes = conflicts.length > 1
      ? [["freelancer_all", "3.3% 조건으로 모두 고치기"]]
      : conflicts.includes("wage") ? [["case_fee", "임금 방식을 건별/용역비로 바꾸기"]] : [["clear_schedule", "근무일·근무시간·주 소정근로시간 문구 지우기"]];
    fixes.push(["to_part_time", "단시간 근로계약으로 바꾸기"]);
    return `<div class="cv41-alert bad" role="alert" id="cv41Blocker"><b>미리보기·저장이 막힌 이유 ${conflicts.length}가지</b><ul>${reasons.map(text => `<li>${text}</li>`).join("")}</ul><div class="cv41-fixes">${fixes.map(([key, label]) => `<button class="btn primary" type="button" data-cv41-fix="${key}">${esc(label)}</button>`).join(" ")}</div></div>`;
  }
  /** 빈 칸이 아닌 이유로 막힐 때의 안내와 한 번에 고치는 버튼. */
  function blockerHtml(message) {
    if (!message) return "";
    const conflicts = freelancerConflicts();
    if (conflicts.length && (message.includes("건별/용역비") || message.includes("고정 근무표"))) return freelancerBlockerHtml(conflicts);
    const fixes = [];
    if (message.includes("건별/용역비")) {
      fixes.push(['case_fee', "임금 방식을 건별/용역비로 바꾸기"]);
    }
    if (message.includes("고정 근무표")) {
      fixes.push(['clear_schedule', "근무일·근무시간·주 소정근로시간 문구 지우기"]);
      fixes.push(['to_part_time', "단시간 근로계약으로 바꾸기"]);
    }
    if (message.includes("4대보험 가입 근로자")) fixes.push(['four_insurance', "신고 구분을 4대보험 근로자로 바꾸기"]);
    const hint = message.includes("건별/용역비")
      ? "3.3% 용역계약은 임금 방식을 건별/용역비로 두고 [산정 기준]에서 건별·시급·일급·월정액을 고르십시오. 건별/용역비로 바꾸면 [확정 용역비]에 1회 금액을 넣으십시오."
      : message.includes("고정 근무표")
        ? "정해진 요일·시간에 매장에서 일하면 계약 이름과 관계없이 근로자로 판정될 수 있습니다. 실제 운영이 그렇다면 근로계약이 맞습니다."
        : "";
    return `<div class="cv41-alert bad" role="alert" id="cv41Blocker"><b>미리보기·저장이 막힌 이유</b><p>${esc(message)}</p>${hint ? `<small>${esc(hint)}</small>` : ""}${fixes.length ? `<div class="cv41-fixes">${fixes.map(([key, label]) => `<button class="btn primary" type="button" data-cv41-fix="${key}">${esc(label)}</button>`).join(" ")}</div>` : ""}</div>`;
  }
  function applyFix(key) {
    if (key === "case_fee" || key === "freelancer_all") {
      // 월급·시급 금액을 1회 용역비로 넘기지 않는다 — 비워서 직접 입력하게 한다.
      if (E.values.wageType !== "case_fee") ["wage", "baseSalary", "nonTaxMealAllowance", "taxableAllowance"].forEach(name => { E.values[name] = ""; });
      Object.assign(E.values, { wageType: "case_fee", employmentTaxType: "freelancer_33" });
    }
    if (key === "clear_schedule" || key === "freelancer_all") ["workDays", "workTime", "weeklyHours"].forEach(name => { E.values[name] = ""; });
    if (key === "to_part_time") switchContractType("part_time", E.values.contractType || "freelancer", E.values.employmentTaxType || "freelancer_33");
    if (key === "four_insurance") E.values.employmentTaxType = "four_insurance";
    E.error = ""; E.missing = []; E.dirty = true; E.previewed = false;
  }
  function missingNames(labels) { return new Set(labels.map(label => FIELD_BY_LABEL.get(label)).filter(Boolean)); }
  function missingPanelHtml(labels, blocker = "") {
    if (blocker) return blockerHtml(blocker) + (labels.length ? missingPanelHtml(labels) : "");
    if (!labels.length) return '<div class="cv41-alert good" role="status">필수값이 모두 채워졌습니다. 내용을 확인하고 미리보기를 누르십시오.</div>';
    let suggestable = 0;
    const items = labels.map(label => {
      const name = FIELD_BY_LABEL.get(label);
      const suggestion = name ? suggestionFor(name) : null;
      if (suggestion) suggestable += 1;
      const action = suggestion
        ? `<button class="btn" type="button" data-cv41-suggest="${esc(name)}">추천값 넣기</button> <small>${esc(suggestion.note)}: ${esc(shortText(suggestion.value))}</small>`
        : name
          ? `<button class="btn" type="button" data-cv41-focus="${esc(name)}">직접 입력</button> <small>${esc(NO_SUGGEST_HINT[name] || "추천값이 없습니다. 직접 입력하십시오.")}</small>${(name === "employeeResidentNo" || name === "employeeAddress") && E?.employee ? ' <button class="btn" type="button" data-cv41-docs-open>입사서류 확인</button>' : ""}`
          : "";
      return `<li><b>${esc(label)}</b> ${action}</li>`;
    }).join("");
    return `<div class="cv41-alert warn" role="status"><b>비어 있는 필수값 ${labels.length}개</b>${suggestable ? ` <button class="btn primary" type="button" data-cv41-suggest-all>추천값 ${suggestable}개 모두 넣기</button>` : ""}<ul class="cv41-missing">${items}</ul><small>추천값은 누를 때만 들어갑니다. 넣은 뒤 실제 조건과 맞는지 확인하십시오.</small></div>`;
  }
  function applySuggestion(name) {
    const suggestion = suggestionFor(name);
    if (!suggestion) return false;
    E.values[name] = suggestion.value;
    E.missing = E.missing.filter(label => FIELD_BY_LABEL.get(label) !== name);
    if (!E.missing.length) E.error = "";
    E.dirty = true;
    E.previewed = false;
    return true;
  }
  function wireMissing(root) {
    if (!root) return;
    root.querySelectorAll("[data-cv41-reextract]").forEach(button => button.addEventListener("click", async () => {
      const editor = E;
      const employeeId = employeeKey(editor?.employee || {});
      const selection = editor?.bankSelection;
      if (!editor || editor.bankBusy || readOnly()) return;
      const busyToken = Symbol("bankbook-reread");
      editor.bankBusy = busyToken;
      button.disabled = true;
      try {
        const suffix = button.dataset.extractKind === "bankbook" ? "?update_contracts=false" : "";
        const result = await api(`/onboarding/documents/${encodeURIComponent(button.dataset.cv41Reextract)}/${button.dataset.extractKind}-extract${suffix}`, { method: "POST" });
        if (E !== editor || employeeKey(E.employee || {}) !== employeeId || editor.bankSelection !== selection) return;
        button.textContent = result.document?.extract_status === "extracted" && !result.document?.extract_last_failed_at ? "판독 완료" : "판독 확인 필요 — 직접 입력";
        await refreshBankReference();
      } catch (_error) {
        if (E === editor && employeeKey(E.employee || {}) === employeeId && editor.bankSelection === selection) {
          E.bankMessage = "재판독 실패 — 다시 시도하거나 직접 입력하십시오.";
          button.textContent = E.bankMessage;
        }
      } finally {
        if (editor.bankBusy === busyToken) editor.bankBusy = false;
        button.disabled = false;
        if (E === editor && employeeKey(E.employee || {}) === employeeId) updateBankReferenceUi();
      }
    }));
    root.querySelectorAll("[data-cv41-suggest]").forEach(button => button.addEventListener("click", () => { applySuggestion(button.dataset.cv41Suggest); render(); }));
    root.querySelector("[data-cv41-suggest-all]")?.addEventListener("click", () => {
      liveMissing().forEach(label => { const name = FIELD_BY_LABEL.get(label); if (name) applySuggestion(name); });
      render();
    });
    root.querySelectorAll("[data-cv41-fix]").forEach(button => button.addEventListener("click", () => { applyFix(button.dataset.cv41Fix); render(); }));
    root.querySelectorAll("[data-cv41-focus]").forEach(button => button.addEventListener("click", () => {
      const input = dialog.querySelector(`#cv41_${button.dataset.cv41Focus}`);
      input?.closest("details")?.setAttribute("open", "");
      input?.focus();
    }));
    if (root !== dialog) root.querySelectorAll("[data-cv41-docs-open]").forEach(button => button.addEventListener("click", () => { if (E?.employee) openDocs(E.employee); }));
  }
  /** 입력칸을 벗어날 때 요약·빨간 표시만 다시 그린다(입력 중 포커스를 빼앗지 않는다). */
  function refreshMissing() {
    const box = dialog?.querySelector("#cv41Missing");
    if (!box || !E || E.step !== 1) return;
    const { labels, blocker } = liveCheck();
    E.live = missingNames(labels);
    box.innerHTML = missingPanelHtml(labels, blocker);
    wireMissing(box);
    dialog.querySelectorAll("[data-cv41-field]").forEach(input => {
      const bad = E.live.has(input.name) || E.missing.some(label => FIELD_BY_LABEL.get(label) === input.name);
      const wrap = input.closest(".form-field");
      wrap?.classList.toggle("invalid", bad);
      if (bad) input.setAttribute("aria-invalid", "true"); else input.removeAttribute("aria-invalid");
      if (!bad) { wrap?.querySelector(".cv41-req")?.remove(); wrap?.querySelector(".cv41-suggest")?.remove(); }
    });
  }
  /** 계약 유형 변경 — 이전 유형의 표준 문구를 그대로 둔 칸만 새 유형 문구로 바꾼다(직접 고친 칸은 유지).
   *  예: 단시간 근로계약 근무일 기본값 "월/화/…" 이 3.3% 용역계약에 남아 고정 근무표 검사에 걸리던 문제. */
  function switchContractType(newType, prevType, prevTax) {
    const cls = { ...C.classificationFor(newType) };
    // 시급으로 쓰던 계약을 3.3% 용역계약으로 바꿔도 시급은 그대로 둔다(서버도 시급 용역계약을 받는다).
    if (newType === "freelancer" && E.values.wageType === "hourly") cls.wageType = "hourly";
    const business = { ...businessRecord(E.target?.business_id), id: E.target?.business_id, branch: E.target?.branch };
    const before = C.defaultsFor(prevType, prevTax, business);
    const after = C.defaultsFor(newType, cls.employmentTaxType || prevTax, business);
    Object.entries(before).forEach(([key, value]) => {
      if (NO_DEFAULT.has(key)) return;
      if (String(E.values[key] ?? "").trim() === String(value ?? "").trim()) E.values[key] = after[key] !== undefined ? String(after[key]) : "";
    });
    Object.assign(E.values, cls, { contractType: newType });
    normalizeFreelancerFee(E.values);
    if (E.auto && ["fixed_term", "daily"].includes(newType) && !E.values.endDate) E.auto.term = "custom";
    applyDefaults(false);
    if (newType === "freelancer" && C.isDeliveryRestaurant(business)) E.autoManual.add("freelancerScope");
  }
  function applyDefaults(overwrite) {
    const defaults = C.defaultsFor(E.values.contractType || "part_time", E.values.employmentTaxType || "four_insurance", { ...businessRecord(E.target?.business_id), id: E.target?.business_id, branch: E.target?.branch });
    Object.entries(defaults).forEach(([key, value]) => {
      if (NO_DEFAULT.has(key)) return;
      const current = String(E.values[key] ?? "").trim();
      if (overwrite || !current) E.values[key] = String(value);
    });
  }
  async function fetchResidentPreview(editor, editing, entered = "") {
    const result = await api("/contracts/resident-number-preview", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        ...editor.target, contract_id: editor.contract?.id, editing, use_entered_number: Boolean(entered)
      })
    });
    return {
      contract_show_full_rrn: result.contract_show_full_rrn,
      contract_resident_no: result.contract_show_full_rrn ? entered || result.resident_no : ""
    };
  }
  async function loadSavedResidentPreview() {
    const editor = E;
    const contract = editor?.contract;
    if (!contract || contract.status === "signed" || !contract.contract_show_full_rrn) return;
    try {
      const preview = await fetchResidentPreview(editor, false);
      if (E !== editor || E.contract !== contract || E.step !== 3) return;
      E.residentPreview = preview;
    } catch (_error) {
      if (E !== editor || E.contract !== contract || E.step !== 3) return;
      E.error = "계약서 미리보기의 전체 주민등록번호를 불러오지 못했습니다.";
    }
    render();
  }
  async function previewStep() {
    if (E.busy) return;
    const result = checkLocally(currentDraft());
    const gate = result.ok ? autoBlockMessage() : "";
    if (!result.ok || gate) {
      E.error = gate || (result.missing.length ? "저장 전에 빈 칸을 채우십시오." : result.message);
      E.missing = result.missing;
      E.step = 1;
      render();
      return;
    }
    E.error = "";
    E.missing = [];
    const editor = E;
    const target = editor.target;
    const entered = editor.values.employeeResidentNo || "";
    editor.busy = "preview";
    render();
    try {
      const preview = await fetchResidentPreview(editor, true, entered);
      if (E !== editor || E.target !== target || (E.values.employeeResidentNo || "") !== entered || E.step !== 1) return;
      E.residentPreview = preview;
      E.previewed = true;
      E.step = 2;
    } catch (_error) {
      if (E === editor) E.error = "계약서 미리보기의 주민등록번호 표시 설정을 불러오지 못했습니다.";
    } finally {
      if (E === editor) { E.busy = ""; render(); }
    }
  }
  async function save() {
    if (E.busy) return;
    const requested = E.contract && statusOf(E.contract)[0] === "requested";
    if (requested && !confirm("서명요청을 보낸 계약서입니다. 저장하면 보낸 서명 링크가 무효가 되고 서명요청을 다시 보내야 합니다. 저장할까요?")) return;
    const draft = currentDraft();
    const result = checkLocally(draft);
    const gate = result.ok ? autoBlockMessage() : "";
    if (!result.ok || gate) { E.error = gate || result.message; E.missing = result.missing; E.step = 1; render(); return; }
    const startedAt = new Date().toISOString();
    E.busy = "save"; E.error = ""; render();
    try {
      const response = await api("/contracts", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payloadFromDraft(draft, E.contract?.id)) });
      adopt(response.contract);
      E.dirty = false; E.notify = null; E.dupWarnings = []; E.sessionLost = false; E.step = 3;
      S.ctx?.toast?.(`계약서를 저장했습니다 (번호 ${String(response.contract?.id || "").slice(0, 8)}).`);
    } catch (error) {
      await handleError(error, "계약서 저장");
      if (!error.status) {
        // 저장 성공 여부를 모르면 목록에서 같은 계약을 찾아 대조한다(중복 저장 방지).
        const match = S.contracts.find(item => (E.contract?.id && item.id === E.contract.id && String(item.updated_at || "") >= startedAt)
          || (!E.contract && String(pick(item, "employeeRequestId")) === String(draft.employeeRequestId) && String(item.created_at || "") >= startedAt));
        if (match) { adopt(match); E.dirty = false; E.step = 3; E.error = "네트워크가 끊겼지만 서버에 저장된 계약서를 확인했습니다."; }
      }
      if (Number(error.status) === 400) { E.missing = missingFromMessage(error.message); E.step = E.missing.length ? 1 : E.step; }
    } finally {
      E.busy = ""; render(); rerenderSection();
      if (E.step === 3) loadSavedResidentPreview();
    }
  }
  function adopt(contract) {
    if (!contract) return;
    E.contract = contract;
    E.residentPreview = null;
    E.values = valuesFromContract(contract);
    E.target = { employee_request_id: pick(contract, "employeeRequestId"), business_id: pick(contract, "businessId"), branch: pick(contract, "branch") };
    S.contracts = [contract, ...S.contracts.filter(item => item.id !== contract.id)];
    setUrl({ cv41_contract: contract.id });
  }
  function warningsOf(response) {
    const list = Array.isArray(response?.warnings) ? response.warnings : (response?.warning ? [response.warning] : []);
    return list.filter(item => item && item.message);
  }
  async function requestSignature() {
    if (E.busy || !E.contract || E.dirty) return;
    E.busy = "request"; E.error = ""; render();
    try {
      const contractPath = `/contracts/${encodeURIComponent(E.contract.id)}`;
      // 발송 전에 같은 사업장 중복 계정을 확인한다. 조회가 실패해도 발송은 막지 않는다(응답에도 같은 경고가 온다).
      let precheck = [];
      try { precheck = warningsOf(await api(`${contractPath}/signature-duplicate-check`)); } catch (_error) { precheck = []; }
      if (precheck.length && !confirm(`${precheck.map(item => item.message).join("\n\n")}\n\n그래도 서명요청을 보낼까요?`)) return;
      const response = await api(`${contractPath}/request-signature`, { method: "POST" });
      adopt(response.contract);
      E.notify = response.notify || null;
      E.dupWarnings = warningsOf(response);
      E.sessionLost = false;
      S.ctx?.toast?.(E.dupWarnings.length ? "서명요청을 저장했습니다. 중복 계정 경고를 확인하십시오." : "서명요청을 저장했습니다. 알림 결과를 확인하십시오.");
    } catch (error) {
      await handleError(error, "서명 요청");
    } finally {
      E.busy = ""; render(); rerenderSection();
      if (E.step === 3 && !E.residentPreview) loadSavedResidentPreview();
    }
  }
  async function resendNotice() {
    if (E.busy || !E.contract) return;
    E.busy = "resend"; E.error = ""; render();
    try {
      const response = await api(`/contracts/${encodeURIComponent(E.contract.id)}/resend-signature-notice`, { method: "POST" });
      E.notify = response.notify || null;
      E.sessionLost = false;
    } catch (error) {
      await handleError(error, "알림 재전송");
    } finally {
      E.busy = ""; render();
    }
  }
  function signLink(contract) {
    return `${location.origin}/static/apps/obys/index.html?yf_contract_token=${encodeURIComponent(contract.sign_token || "")}`;
  }
  async function copyLink() {
    if (!E.contract?.sign_token) return;
    const link = signLink(E.contract);
    const name = pick(E.contract, "employeeName") || "직원";
    const message = `${name}님 근로계약서 서명 요청입니다.\n아래 링크에서 본인 계정으로 로그인한 뒤 내용을 확인하고 서명해 주세요.\n${link}`;
    try { await navigator.clipboard.writeText(message); S.ctx?.toast?.("서명 링크를 복사했습니다. 문자나 카톡으로 보내십시오."); }
    catch (_error) { window.prompt("아래 서명 링크를 복사하십시오.", link); }
  }
  async function regeneratePdf() {
    if (E.busy || !E.contract) return;
    E.busy = "regen"; E.error = ""; render();
    try {
      await api(`/contracts/${encodeURIComponent(E.contract.id)}/signed-pdf/regenerate`, { method: "POST" });
      await load(true);
      const fresh = S.contracts.find(item => item.id === E.contract.id);
      if (fresh) adopt(fresh);
      S.ctx?.toast?.("서명본 PDF를 다시 만들었습니다.");
    } catch (error) {
      await handleError(error, "PDF 재생성");
    } finally {
      E.busy = ""; render();
    }
  }
  /** 휴대폰·앱 안 브라우저 판정. blob URL + download 속성 저장이 막히는 환경을 가려낸다. */
  function pdfClientKind(ua = navigator.userAgent || "") {
    const inAppName = /KAKAOTALK/i.test(ua) ? "kakaotalk"
      : /NAVER/i.test(ua) ? "naver"
      : /Instagram/i.test(ua) ? "instagram"
      : /FBAN|FBAV/i.test(ua) ? "facebook"
      : /\bLine\//i.test(ua) ? "line"
      : /;\s*wv\)/i.test(ua) ? "webview" : "";
    const ios = /iPhone|iPad|iPod/i.test(ua);
    const android = /Android/i.test(ua);
    return { inApp: Boolean(inAppName), inAppName, ios, android, mobile: ios || android };
  }
  async function readPdfError(response, fallback) {
    let detail = "";
    try { detail = (await response.json()).detail || ""; } catch (_error) {}
    const error = new Error(detail || `${fallback} (HTTP ${response.status})`);
    error.status = response.status;
    return error;
  }
  async function requestPdfLink(contractId) {
    const response = await fetch(`/api/v1/yeoljeong-finance/contracts/${encodeURIComponent(contractId)}/signed-pdf/link`, {
      method: "POST", credentials: "same-origin", headers: { ...(S.ctx?.headers?.() || {}) }
    });
    if (!response.ok) throw await readPdfError(response, "서명본 PDF 열기 링크를 만들 수 없습니다");
    const data = await response.json();
    return new URL(data.url, location.origin).href;
  }
  /** 새 창으로 열고, 팝업이 막히면 현재 창에서 연다. */
  function openPdfWindow(url) {
    const opened = window.open(url, "_blank");
    if (!opened) location.href = url;
  }
  function externalBrowserUrl(url, kind) {
    if (kind.android) {
      const target = new URL(url);
      return `intent://${target.host}${target.pathname}${target.search}#Intent;scheme=https;package=com.android.chrome;end`;
    }
    if (kind.inAppName === "kakaotalk") return `kakaotalk://web/openExternal?url=${encodeURIComponent(url)}`;
    return "";
  }
  async function copyPdfLink(url) {
    try { await navigator.clipboard.writeText(url); return true; } catch (_error) {}
    const field = document.createElement("textarea");
    field.value = url; field.setAttribute("readonly", ""); field.style.cssText = "position:fixed;opacity:0;";
    document.body.append(field); field.select();
    let done = false;
    try { done = document.execCommand("copy"); } catch (_error) {}
    field.remove();
    return done;
  }
  /** 앱 안 브라우저 안내. 링크는 5분·1회용이라 세 버튼 중 처음 열린 곳에서만 PDF 가 열린다. */
  function showInAppPdfGuide(url, kind) {
    const sheet = document.createElement("dialog");
    sheet.setAttribute("aria-label", "서명본 PDF 열기 안내");
    sheet.style.cssText = "max-width:min(92vw,420px);width:100%;border:0;border-radius:14px;padding:18px;";
    const text = document.createElement("p");
    text.style.cssText = "margin:0 0 6px;font-weight:700;";
    text.textContent = "이 앱 안에서는 저장이 안 될 수 있습니다. 다른 브라우저로 열기";
    const note = document.createElement("p");
    note.style.cssText = "margin:0 0 14px;font-size:13px;line-height:1.5;";
    note.textContent = "아래 링크는 5분 안에 한 번만 열립니다. 세 가지 중 하나만 누르십시오.";
    const status = document.createElement("p");
    status.setAttribute("role", "status");
    status.style.cssText = "margin:10px 0 0;font-size:13px;min-height:1.2em;";
    sheet.append(text, note);
    const addButton = (label, handler) => {
      const button = document.createElement("button");
      button.type = "button"; button.textContent = label;
      button.style.cssText = "display:block;width:100%;min-height:48px;margin:0 0 8px;font-size:15px;";
      button.addEventListener("click", handler);
      sheet.append(button);
      return button;
    };
    const external = externalBrowserUrl(url, kind);
    if (external) addButton("다른 브라우저로 열기", () => { location.href = external; });
    addButton("링크 복사", async () => {
      status.textContent = (await copyPdfLink(url)) ? "링크를 복사했습니다. 크롬·사파리 주소창에 붙여넣어 여십시오." : "복사하지 못했습니다. 직접 길게 눌러 복사하십시오.";
    });
    addButton("이 화면에서 열기", () => { sheet.close(); openPdfWindow(url); });
    addButton("닫기", () => sheet.close());
    sheet.append(status);
    sheet.addEventListener("close", () => sheet.remove());
    document.body.append(sheet);
    sheet.showModal();
  }
  async function downloadPdfBlob(contractId) {
    const response = await fetch(`/api/v1/yeoljeong-finance/contracts/${encodeURIComponent(contractId)}/signed-pdf`, { credentials: "same-origin", headers: { ...(S.ctx?.headers?.() || {}) } });
    const type = response.headers.get("content-type") || "";
    if (!response.ok || !type.includes("application/pdf")) throw await readPdfError(response, "서명본 PDF를 받을 수 없습니다");
    const blob = await response.blob();
    const match = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(response.headers.get("content-disposition") || "");
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = match ? decodeURIComponent(match[1]) : `contract-${contractId}.pdf`;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
    S.ctx?.toast?.(`서명본 PDF를 내려받았습니다 (${Math.round(blob.size / 1024)}KB).`);
  }
  async function downloadPdf(contractId, button) {
    if (button) button.disabled = true;
    if (E) { E.busy = "pdf"; }
    try {
      const kind = pdfClientKind();
      if (!kind.mobile && !kind.inApp) {
        await downloadPdfBlob(contractId);
      } else {
        let url = "";
        try {
          url = await requestPdfLink(contractId);
        } catch (error) {
          // 링크 기능이 아직 없는 서버(404/405/503)에서는 종전 방식으로 되돌아간다. 권한·세션 오류는 그대로 올린다.
          if (![404, 405, 503].includes(Number(error.status))) throw error;
          await downloadPdfBlob(contractId);
          return;
        }
        if (kind.inApp) {
          showInAppPdfGuide(url, kind);
        } else {
          openPdfWindow(url);
          S.ctx?.toast?.("서명본 PDF를 열었습니다. 저장은 PDF 화면의 공유·저장 버튼을 쓰십시오.");
        }
      }
    } catch (error) {
      const text = errorText(error, "서명본 PDF 다운로드");
      if (E) { E.error = `${text} 서명본이 아직 없으면 ‘PDF 다시 만들기’를 누르십시오.`; if (Number(error.status) === 401) E.sessionLost = true; }
      else S.ctx?.toast?.(text);
    } finally {
      if (button) button.disabled = false;
      if (E) { E.busy = ""; render(); }
    }
  }
  async function handleError(error, action) {
    const status = Number(error?.status || 0);
    E.error = errorText(error, action);
    E.missing = [];
    if (status === 401) E.sessionLost = true;
    if (status === 409 || !status) {
      try {
        await load(true);
        const fresh = E.contract && S.contracts.find(item => item.id === E.contract.id);
        if (fresh) { E.contract = fresh; if (!E.dirty) E.values = valuesFromContract(fresh); }
      } catch (_error) { /* 재조회 실패는 원래 오류 메시지로 충분하다 */ }
    }
  }
  function rerenderSection() {
    const box = document.getElementById("contractV41");
    const route = S.ctx?.route?.() || "";
    if (box && ROUTES.has(route)) renderSection(route, box);
  }

  // ---------- 직원 입사서류 등록(관리자) ----------
  // 서버 API 는 기존 것을 쓴다: GET /onboarding/document-types, GET /onboarding/documents,
  // POST /onboarding/documents(관리자는 직원 이메일로 대리 등록 가능), GET .../{id}/download.
  const DOC_MAX_BYTES = 10 * 1024 * 1024;
  const DOC_ACCEPT = ".pdf,.jpg,.jpeg,.png,.webp,.heic,.tif,.tiff,.hwp,.doc,.docx";
  const EXPIRY_REQUIRED = new Set(["health_certificate", "foreign_registration", "visa_status_certificate", "work_permission_confirmation"]);
  let docsDialog = null;
  const D = { employee: null, types: [], docs: [], busy: false, error: "", loading: false };
  function ensureDocsDialog() {
    if (docsDialog) return docsDialog;
    docsDialog = document.createElement("dialog");
    docsDialog.id = "staffDocsV41";
    docsDialog.className = "cv41-dialog cv41-docs";
    docsDialog.setAttribute("aria-labelledby", "cv41DocsTitle");
    docsDialog.addEventListener("cancel", event => { event.preventDefault(); docsDialog.close(); });
    document.body.append(docsDialog);
    return docsDialog;
  }
  function docsOfEmployee(list, employee) {
    const email = String(employee.email || "").toLowerCase();
    const requestId = String(employee.id || "");
    return (list || []).filter(item => String(item.status || "") !== "superseded" && String(item.status || "") !== "deleted")
      .filter(item => requestId && item.employee_request_id ? String(item.employee_request_id) === requestId : Boolean(email && String(item.employee_email || "").toLowerCase() === email))
      .filter(item => !employee.business_id || String(item.business_id || "") === String(employee.business_id))
      .sort((a, b) => String(b.uploaded_at || b.created_at || "").localeCompare(String(a.uploaded_at || a.created_at || "")));
  }
  async function openDocs(employee) {
    D.employee = employee; D.error = ""; D.busy = false; D.loading = true; D.docs = [];
    ensureDocsDialog();
    renderDocs();
    if (!docsDialog.open) docsDialog.showModal();
    try {
      const [types, docs] = await Promise.all([
        D.types.length ? Promise.resolve({ document_types: D.types }) : api("/onboarding/document-types"),
        api(`/onboarding/documents${employee.business_id ? `?business_id=${encodeURIComponent(employee.business_id)}` : ""}`)
      ]);
      D.types = types.document_types || [];
      D.docs = docsOfEmployee(docs.documents, employee);
    } catch (error) {
      D.error = errorText(error, "입사서류 조회");
    } finally {
      D.loading = false; renderDocs();
    }
  }
  function missingRequiredDocs() {
    const have = new Set(D.docs.map(item => String(item.document_type || "")));
    return D.types.filter(item => String(item.requirement || "") === "필수" && !have.has(String(item.type)));
  }
  function renderDocs() {
    if (!docsDialog || !D.employee) return;
    const employee = D.employee;
    const missing = missingRequiredDocs();
    const options = D.types.map(item => `<option value="${esc(item.type)}">${esc(item.label)} (${esc(item.requirement || "")})${missing.some(m => m.type === item.type) ? " — 미제출" : ""}</option>`).join("");
    const rows = D.docs.map(item => `<tr>
        <td data-label="서류"><b>${esc(item.document_label || item.document_type || "-")}</b><small>${esc(item.original_filename || "")}</small></td>
        <td data-label="상태">${esc(item.status_label || item.status || "-")}${item.expiry_label ? ` <span class="badge warn">${esc(item.expiry_label)}</span>` : ""}</td>
        <td data-label="발급·만료">${esc(String(item.issue_date || "").slice(0, 10) || "-")}${item.expires_at ? ` ~ ${esc(String(item.expires_at).slice(0, 10))}` : ""}</td>
        <td data-label="처리"><button class="btn" type="button" data-cv41-doc-view="${esc(item.id)}">바로보기</button> <button class="btn" type="button" data-cv41-doc-dl="${esc(item.id)}">내려받기</button></td>
      </tr>`).join("");
    docsDialog.innerHTML = `
      <div class="modal-head cv41-head"><div><h2 id="cv41DocsTitle">직원 입사서류 등록</h2><p>${esc(employee.name || "이름 없음")} · ${esc(businessName(employee.business_id))} · ${esc(employee.branch || "지점 미정")}</p></div><button class="close" type="button" data-cv41-docs-close aria-label="닫기">×</button></div>
      ${D.error ? `<div class="cv41-alert bad" role="alert">${esc(D.error)}</div>` : ""}
      <div class="cv41-body">
        ${D.loading ? '<div class="empty">서류 목록을 불러오는 중입니다.</div>' : `
        ${missing.length ? `<div class="cv41-alert warn" role="status"><b>미제출 필수서류 ${missing.length}개</b><ul class="cv41-missing">${missing.map(item => `<li><b>${esc(item.label)}</b> <button class="btn" type="button" data-cv41-doc-pick="${esc(item.type)}">이 서류 올리기</button>${item.notice ? ` <small>${esc(item.notice)}</small>` : ""}</li>`).join("")}</ul></div>` : (D.types.length ? '<div class="cv41-alert good" role="status">필수 입사서류가 모두 등록돼 있습니다.</div>' : "")}
        <fieldset class="cv41-group"><legend>서류 올리기 (관리자가 직원 대신 등록)</legend>
          <div class="form-grid">
            <div class="form-field"><label for="cv41DocType">서류 종류</label><select id="cv41DocType" class="field">${options}</select></div>
            <div class="form-field"><label for="cv41DocIssue">발급일</label><input id="cv41DocIssue" class="field" type="date"></div>
            <div class="form-field"><label for="cv41DocExpire">만료일 <span id="cv41DocExpireReq" class="cv41-req" hidden>필수</span></label><input id="cv41DocExpire" class="field" type="date"><small>보건증·외국인등록증·체류자격·취업허가는 만료일이 필수입니다.</small></div>
            <div class="form-field wide"><label for="cv41DocFile">파일 (PDF·이미지·한글·워드, 10MB 이하)</label><input id="cv41DocFile" class="field" type="file" accept="${DOC_ACCEPT}"></div>
            <div class="form-field wide"><label for="cv41DocMemo">메모</label><input id="cv41DocMemo" class="field" type="text" maxlength="500" placeholder="예: 원본 확인함, 주민번호 뒷자리 마스킹본"></div>
          </div>
        </fieldset>
        <h3 class="cv41-subhead">등록된 서류 ${D.docs.length}건</h3>
        ${D.docs.length ? `<div class="table-wrap contract-v41"><table class="cv41-table"><thead><tr><th>서류</th><th>상태</th><th>발급·만료</th><th>처리</th></tr></thead><tbody>${rows}</tbody></table></div>` : '<div class="empty">등록된 입사서류가 없습니다.</div>'}`}
      </div>
      <div class="cv41-foot"><button class="btn primary" type="button" data-cv41-doc-upload ${D.busy || D.loading ? "disabled" : ""}>${D.busy ? "올리는 중…" : "서류 올리기"}</button><button class="btn" type="button" data-cv41-docs-close>닫기</button></div>`;
    docsDialog.querySelectorAll("[data-cv41-docs-close]").forEach(button => button.addEventListener("click", () => docsDialog.close()));
    const typeSelect = docsDialog.querySelector("#cv41DocType");
    const syncExpiry = () => { const req = docsDialog.querySelector("#cv41DocExpireReq"); if (req && typeSelect) req.hidden = !EXPIRY_REQUIRED.has(typeSelect.value); };
    if (typeSelect && missing.length) typeSelect.value = missing[0].type;
    typeSelect?.addEventListener("change", syncExpiry);
    syncExpiry();
    docsDialog.querySelectorAll("[data-cv41-doc-pick]").forEach(button => button.addEventListener("click", () => { typeSelect.value = button.dataset.cv41DocPick; syncExpiry(); docsDialog.querySelector("#cv41DocFile")?.focus(); }));
    docsDialog.querySelector("[data-cv41-doc-upload]")?.addEventListener("click", uploadDoc);
    docsDialog.querySelectorAll("[data-cv41-doc-view]").forEach(button => button.addEventListener("click", () => downloadDoc(button.dataset.cv41DocView, button, true)));
    docsDialog.querySelectorAll("[data-cv41-doc-dl]").forEach(button => button.addEventListener("click", () => downloadDoc(button.dataset.cv41DocDl, button)));
  }
  async function uploadDoc() {
    if (D.busy || !D.employee) return;
    const type = docsDialog.querySelector("#cv41DocType")?.value || "";
    const file = docsDialog.querySelector("#cv41DocFile")?.files?.[0];
    const issue = docsDialog.querySelector("#cv41DocIssue")?.value || "";
    const expires = docsDialog.querySelector("#cv41DocExpire")?.value || "";
    const memo = docsDialog.querySelector("#cv41DocMemo")?.value || "";
    const problems = [];
    if (!type) problems.push("서류 종류");
    if (!file) problems.push("파일");
    if (EXPIRY_REQUIRED.has(type) && !expires) problems.push("만료일");
    if (!String(D.employee.email || "").trim()) problems.push("직원 이메일(가입 정보에 없음)");
    if (problems.length) { D.error = `필수값을 채우십시오: ${problems.join(", ")}`; renderDocs(); return; }
    if (file.size > DOC_MAX_BYTES) { D.error = "파일은 10MB 이하여야 합니다."; renderDocs(); return; }
    const form = new FormData();
    form.append("employee_name", D.employee.name || "");
    form.append("employee_email", D.employee.email || "");
    form.append("employee_request_id", D.employee.id || "");
    form.append("business_id", D.employee.business_id || "");
    form.append("branch", D.employee.branch || "");
    form.append("document_type", type);
    form.append("issue_date", issue);
    form.append("expires_at", expires);
    form.append("memo", memo);
    form.append("file", file);
    D.busy = true; D.error = ""; renderDocs();
    try {
      await api("/onboarding/documents", { method: "POST", body: form });
      S.ctx?.toast?.("입사서류를 등록했습니다.");
      const employee = D.employee;
      D.busy = false;
      await openDocs(employee);
      refresh();
    } catch (error) {
      D.busy = false;
      D.error = errorText(error, "입사서류 등록");
      renderDocs();
    }
  }
  async function downloadDoc(documentId, button, inline = false) {
    const viewer = inline ? window.open("about:blank", "_blank") : null;
    if (viewer) viewer.opener = null;
    if (button) button.disabled = true;
    try {
      const endpoint = inline
        ? `/api/v1/yeoljeong-finance/onboarding/documents/${encodeURIComponent(documentId)}/preview`
        : `/api/v1/yeoljeong-finance/onboarding/documents/${encodeURIComponent(documentId)}/download`;
      const response = await fetch(endpoint, { credentials: "same-origin", headers: { ...(S.ctx?.headers?.() || {}) } });
      if (!response.ok) { const error = new Error(`서류를 받을 수 없습니다 (HTTP ${response.status})`); error.status = response.status; throw error; }
      const blob = await response.blob();
      const match = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(response.headers.get("content-disposition") || "");
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      if (inline && viewer) viewer.location.replace(url);
      else if (inline) { URL.revokeObjectURL(url); throw new Error("팝업을 허용한 뒤 바로보기를 다시 눌러주십시오"); }
      else { link.download = match ? decodeURIComponent(match[1]) : `document-${documentId}`; document.body.append(link); link.click(); link.remove(); }
      setTimeout(() => URL.revokeObjectURL(url), 30000);
    } catch (error) {
      viewer?.close();
      D.error = errorText(error, "서류 바로보기·내려받기"); renderDocs();
    } finally {
      if (button) button.disabled = false;
    }
  }

  window.obysContractV41 = {
    mount, refresh, open: openEditor, openDocs,
    rerender() {
      const box = document.getElementById("contractV41");
      const route = S.ctx?.route?.() || "";
      if (box && ROUTES.has(route)) renderSection(route, box);
    },
    // 단위 검증용(브라우저 밖 node 테스트)
    _test: { refreshBankReference, wireMissing, valuesFromEmployee, configureBankTest: (testDialog, fn) => { dialog = testDialog; S.ctx = {api: fn}; }, setApi: fn => (S.ctx = {api: fn}), switchContractType, scopePresetEditable, fieldControl, schedAvailable, schedInitState, schedPatch, wageSplitPatch, wageManualFor, draftFromValues, payloadFromDraft, checkLocally, missingFromMessage, valuesFromContract, FIELD_BY_LABEL, docsOfEmployee, autoInput, initAuto, autoBlockMessage, autoRun, openState: next => (E = { ...freshEditorState(), ...next }) }
  };
})();
