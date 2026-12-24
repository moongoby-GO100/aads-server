const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const root = path.resolve(__dirname, '../..');
const staticRoot = path.join(root, 'app/static/apps/obys');
require(path.join(staticRoot, 'modules/attendance-next-month.js'));
const {mount, nextMonth} = globalThis.ObysAttendanceNextMonth;
const businessId = 'fixture-a';
const route = `/${businessId}/attendance/schedules`;
const from = '2027-01-01', to = '2027-01-31';
const january = day => `2027-01-${String(day).padStart(2, '0')}`;
const email = name => `${name}@example.test`;
const clock = {start_time: '09:00:00', end_time: '18:00:00', break_minutes: 60};
const work = (name, day, fields = {}) => ({employee_email: email(name), work_date: january(day), kind: 'work', ...clock, ...fields});
const employee = (id, name, fields = {}) => ({email: email(id), name, branch: '시험 지점', business_id: businessId, status: 'approved', ...fields});

function fixture() {
  const definitions = [
    ['partial', [4, 11, 18, 25], {}], ['empty', [4], {}], ['covered', [4], {}],
    ['expired', [], {contract_period: {start_date: '2026-01-01', end_date: '2026-12-31', open_ended: false}}],
    ['separated', [4], {}], ['flexible', [4], {basis: '근무 시간과 날짜는 상호 협의'}],
    ['insufficient', [4], {suggested: {workdays: [0, 2]}}],
    ['missing-period', [4], {contract_period: {open_ended: false}, missing: ['계약기간']}],
    ['ending', [4, 11], {contract_period: {start_date: '2026-01-01', end_date: '2027-01-11', open_ended: false}}],
  ];
  const employees = [employee('partial', '부분 누락'), employee('empty', '전체 누락'), employee('covered', '등록 완료'),
    employee('expired', '만료'), employee('separated', '퇴사', {employment_status: 'separated'}),
    employee('flexible', '협의형'), employee('insufficient', '요일 근거 부족'), employee('missing-period', '기간 근거 부족'),
    employee('ending', '익월 중 계약 종료'), employee('no-contract', '계약 없음'),
    employee('foreign', '다른 사업자 직원', {business_id: 'fixture-b'})];
  const saved = [work('partial', 4, {start_time: '07:00:00', memo: '수동 일정'}),
    work('partial', 11, {kind: 'off'}), work('partial', 18, {kind: 'leave'}), work('covered', 4)];
  const calls = [];
  const flags = {};

  async function api(url, options = {}) {
    const {pathname, searchParams} = new URL(url, 'https://fixture.invalid');
    const post = options.method === 'POST';
    calls.push({path: pathname, method: post ? 'POST' : 'GET', query: Object.fromEntries(searchParams),
      body: post ? JSON.parse(options.body) : null});
    if (pathname.startsWith('/fixture-b/')) return {employees: [], applied: false};
    if (pathname === route) {
      if (flags.readError) throw new Error('재조회 모의 오류');
      const offset = Number(searchParams.get('offset'));
      const withinRange = saved.filter(row => row.work_date >= searchParams.get('from') && row.work_date <= searchParams.get('to'));
      return {schedules: withinRange.slice(offset, offset + 3), counts: {},
        has_more: offset + 3 < withinRange.length, next_offset: offset + 3};
    }
    assert.equal(pathname, `${route}/from-contracts`);
    if (!post && flags.delayPreview) await flags.delayPreview;
    if (!post && flags.previewError) throw new Error('계약 조회 모의 오류');
    if (post && flags.locked) throw Object.assign(new Error('근태는 확정되었습니다'), {status: 409});
    const body = post ? calls.at(-1).body : null;
    assert.deepEqual(post ? {from: body.from, to: body.to} : Object.fromEntries(searchParams), {from, to});
    if (post) assert.equal(body.overwrite, false);
    const contracts = definitions.filter(([id]) => !post || body.employee_emails.includes(email(id))).map(([id, days, fields]) => {
      const schedules = days.map(day => work(id, day)).filter(row =>
        !saved.some(old => old.employee_email === row.employee_email && old.work_date === row.work_date));
      if (post) saved.push(...schedules);
      return {employee_email: email(id), contract_type: 'regular', basis: '월 09:00–18:00 휴게 60분',
        contract_period: {start_date: '2026-12-01', end_date: null, open_ended: true},
        missing: [], suggested: {workdays: [0]}, pattern: {0: clock},
        created: schedules.length, updated: 0, skipped: days.length - schedules.length, schedules, ...fields};
    });
    if (post && flags.dropResponse) throw new Error('저장 후 응답 소실');
    return {employees: contracts, applied: post};
  }

  const financeApi = async (url, options) => {
    calls.push({path: url, method: 'GET'});
    assert.equal(options.cache, 'no-store');
    if (url.endsWith('fixture-b')) return {employees: [employee('foreign', '다른 사업자 직원', {business_id: 'fixture-b'})]};
    assert.equal(url, `/employees/approved?business_id=${businessId}`);
    return {employees};
  };
  return {api, financeApi, employees, saved, calls, flags, writes: () => calls.filter(call => call.method === 'POST')};
}

function mockHost() {
  const host = {isConnected: true};
  let markup = '', buttons = {}, checkboxes = [];
  Object.defineProperty(host, 'innerHTML', {
    get: () => markup,
    set: value => {
      markup = value;
      buttons = Object.fromEntries([...value.matchAll(/<button[^>]*data-next-month-(refresh|apply)([^>]*)>/g)]
        .map(([, action, attr]) => [`[data-next-month-${action}]`, {disabled: attr.includes('disabled')}]));
      checkboxes = [...value.matchAll(/data-next-month-person="(\d+)"([^>]*)>/g)]
        .map(([, index, attr]) => ({dataset: {nextMonthPerson: index}, checked: attr.includes('checked')}));
    },
  });
  host.querySelector = selector => buttons[selector];
  host.querySelectorAll = selector => selector === '[data-next-month-person]' ? checkboxes : [];
  host.select = (index = 0) => {
    checkboxes[index].checked = true;
    checkboxes[index].onchange();
  };
  host.button = action => host.querySelector(`[data-next-month-${action}]`);
  return host;
}

const tick = () => new Promise(resolve => setImmediate(resolve));
function setup(overrides = {}) {
  const example = fixture(), host = mockHost();
  globalThis.window = {confirm: () => true};
  mount(host, {...example, businessId, role: 'admin', today: '2026-12-31', current: () => true,
    escapeHtml: value => String(value).replaceAll('<', '&lt;'), maskEmail: value => value[0] + '***', ...overrides});
  return {...example, host};
}

if (!process.argv.includes('--browser')) {
  test('KST month edge and leap year', () => {
    const kst = iso => new Date(iso).toLocaleDateString('sv-SE', {timeZone: 'Asia/Seoul'});
    assert.deepEqual(nextMonth(kst('2026-12-31T14:59:59Z')), {from, to});
    assert.deepEqual(nextMonth(kst('2026-12-31T15:00:00Z')), {from: '2027-02-01', to: '2027-02-28'});
    assert.deepEqual(nextMonth('2028-01-31'), {from: '2028-02-01', to: '2028-02-29'});
  });

  test('automatic read, exclusions, explicit confirmation, selected scope and existing rows', async () => {
    const {host, calls, writes, saved} = setup();
    const original = structuredClone(saved);
    await tick();
    assert.equal(calls[0].path, `${route}/from-contracts`);
    assert.deepEqual(calls[0].query, {from, to});
    assert.match(host.innerHTML, /누락 4칸 · 3명/);
    for (const reason of ['계약 만료', '퇴사 처리', '협의형·용역 계약', '계약 근무 근거 부족', '계약기간', '서명된 계약서 없음']) {
      assert.ok(host.innerHTML.includes(reason), reason);
    }
    assert.doesNotMatch(host.innerHTML, /다른 사업자 직원|2027-01-18/);
    assert.equal(writes().length, 0);
    assert.equal(host.button('apply').disabled, true);
    host.select();
    assert.equal(host.button('apply').disabled, false);
    globalThis.window.confirm = () => false;
    await host.button('apply').onclick();
    assert.equal(writes().length, 0);
    globalThis.window.confirm = message => {
      assert.match(message, /2027-01.*1명.*1칸/);
      return true;
    };
    const click = host.button('apply').onclick;
    await Promise.all([click(), click()]);
    assert.deepEqual(writes().map(call => call.body), [{from, to, employee_emails: [email('partial')], overwrite: false}]);
    assert.deepEqual(saved.slice(0, original.length), original);
    assert.deepEqual(saved.at(-1), work('partial', 25));
    assert.match(host.innerHTML, /신규 1칸 저장 · 선택한 1칸 중 1칸 등록 확인/);
    assert.match(host.innerHTML, /누락 3칸 · 2명/);
    assert.deepEqual(calls.filter(call => call.path === route).map(call => call.query.offset), ['0', '3']);
    host.button('refresh').onclick();
    await tick();
    assert.doesNotMatch(host.innerHTML, /부분 누락 · 시험 지점 · p\*\*\* · 1칸/);
    assert.equal(writes().length, 1);
  });

  test('employees cannot mount the admin flow; a stale site cannot submit a pending confirmation', async () => {
    const restricted = setup({role: 'member'});
    assert.deepEqual(restricted.calls, []);
    assert.equal(restricted.host.innerHTML, '');
    let current = true, release;
    const {host, flags, writes} = setup({current: () => current});
    await tick();
    host.select();
    flags.delayPreview = new Promise(resolve => { release = resolve; });
    const applying = host.button('apply').onclick();
    current = false;
    release();
    await applying;
    assert.equal(writes().length, 0);
  });

  test('admin wiring retains the preview on rerender and uses the manual fallback without the module', () => {
    const html = fs.readFileSync(path.join(staticRoot, 'admin.html'), 'utf8');
    const binder = html.slice(html.indexOf('    let attendanceNextMonthV41'), html.indexOf('    function renderPeopleV41'));
    assert.match(html, /data-attendance-next-month><p role="status">익월 자동 점검을 불러오지 못했습니다/);
    assert.match(html, /if\(!payroll&&tab==="schedule"\)\{\s*bindAttendanceNextMonthV41\(\);\s*bindWorkSchedulesV41\(\);/);
    assert.match(html, /id="contractPreview">계약서 기준으로 일정 만들기/);
    const state = {workspaceReady: true, route: 'attendance', peopleTab: 'schedule', businessId, readRole: 'admin'};
    const scope = {state, window: {}, workspaceApi: () => {}, financeApiV41: () => {}, escapeHtml: String,
      maskEmployeeEmailV41: String, kstDateV41: () => '2026-12-31'};
    const mounted = [];
    const original = {};
    let host = original, replaced;
    scope.document = {querySelector: () => host, getElementById: () => ({disabled: false})};
    vm.createContext(scope);
    vm.runInContext(binder + '\nbindAttendanceNextMonthV41();', scope);
    assert.deepEqual(mounted, []);
    scope.window.ObysAttendanceNextMonth = {mount: (element, options) => mounted.push({element, options})};
    vm.runInContext('bindAttendanceNextMonthV41();', scope);
    host = {replaceWith: element => { replaced = element; }};
    vm.runInContext('bindAttendanceNextMonthV41();', scope);
    assert.equal(replaced, original);
    assert.equal(mounted.length, 1);
    state.businessId = 'fixture-b';
    assert.equal(mounted[0].options.current(), false);
    vm.runInContext('bindAttendanceNextMonthV41();', scope);
    assert.equal(mounted.length, 2);
    assert.equal(mounted[1].options.businessId, 'fixture-b');
  });

  test('a changed draft requires a new confirmation', async () => {
    const {host, employees, writes} = setup();
    await tick();
    host.select();
    employees[0].employment_status = 'separated';
    await host.button('apply').onclick();
    assert.equal(writes().length, 0);
    assert.match(host.innerHTML, /최신 생성안을 다시 확인/);
    assert.equal(host.button('apply').disabled, true);
  });

  test('lookup failure, month lock, lost response and retry remain distinguishable', async () => {
    const {host, flags, writes, saved} = setup();
    flags.previewError = true;
    await tick();
    assert.match(host.innerHTML, /익월 자동 점검 실패/);
    assert.equal(host.button('apply'), undefined);
    assert.equal(writes().length, 0);
    flags.previewError = false;
    host.button('refresh').onclick();
    await tick();
    host.select();
    flags.locked = true;
    await host.button('apply').onclick();
    assert.match(host.innerHTML, /근태는 확정되었습니다/);
    assert.match(host.innerHTML, /선택한 1칸 중 0칸 등록 확인/);
    assert.equal(saved.length, 4);
    assert.equal(host.button('apply').disabled, true);
    flags.locked = false;
    flags.dropResponse = true;
    host.select();
    await host.button('apply').onclick();
    assert.match(host.innerHTML, /저장 후 응답 소실/);
    assert.match(host.innerHTML, /선택한 1칸 중 1칸 등록 확인/);
    assert.doesNotMatch(host.innerHTML, /신규 1칸 저장/);
    host.button('refresh').onclick();
    await tick();
    assert.match(host.innerHTML, /누락 3칸 · 2명/);
    assert.equal(writes().length, 2);
  });

  test('failed verification blocks reuse until a fresh check', async () => {
    const {host, flags, saved, writes} = setup();
    await tick();
    host.select();
    flags.readError = true;
    await host.button('apply').onclick();
    assert.match(host.innerHTML, /신규 1칸 저장/);
    assert.match(host.innerHTML, /근무표 재조회 실패/);
    assert.equal(host.button('apply'), undefined);
    assert.equal(saved.length, 5);
    flags.readError = false;
    host.button('refresh').onclick();
    await tick();
    assert.match(host.innerHTML, /누락 3칸 · 2명/);
    assert.equal(writes().length, 1);
  });
} else {
  test('admin attendance in Chromium at desktop and mobile widths', async () => {
    const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright-core');
    const evidence = process.env.AADS_E2E_EVIDENCE_DIR;
    if (evidence) fs.mkdirSync(evidence, {recursive: true});
    const browser = await chromium.launch({headless: true, args: ['--no-sandbox'],
      executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE});
    try {
      for (const width of [1440, 390]) {
        const example = fixture();
        const page = await browser.newPage({viewport: {width, height: width === 390 ? 844 : 1000},
          timezoneId: 'America/Los_Angeles', serviceWorkers: 'block'});
        page.setDefaultTimeout(6000);
        await page.clock.setFixedTime(new Date('2026-12-31T14:59:59Z'));
        const errors = [], unexpected = [];
        page.on('pageerror', error => errors.push(error.message));
        await page.route('**/*', async intercepted => {
          const request = intercepted.request(), url = new URL(request.url());
          if (url.origin !== 'https://obys-fixture.invalid') return intercepted.abort();
          const pathname = url.pathname;
          if (pathname.startsWith('/static/apps/obys/')) {
            const file = path.join(staticRoot, pathname.slice('/static/apps/obys/'.length));
            return fs.existsSync(file) ? intercepted.fulfill({path: file}) : intercepted.fulfill({status: 404});
          }
          try {
            let json;
            if (pathname === '/api/v1/auth/me') {
              json = {tenant_id: 'tenant-fixture', membership: {tenant_id: 'tenant-fixture', status: 'active', role: 'admin'}};
            } else if (pathname === '/api/v1/auth/tenants') {
              json = {current_tenant_id: 'tenant-fixture', tenants: [{tenant_id: 'tenant-fixture', name: '모의 테넌트'}]};
            } else if (pathname === '/api/v1/yeoljeong-finance/session') {
              json = {permissions: {can_manage_onboarding: true, role: 'admin'}};
            } else if (pathname === '/api/v1/workspaces/businesses') {
              json = {businesses: [{id: businessId, name: '모의 사업자 A'}, {id: 'fixture-b', name: '모의 사업자 B'}]};
            } else if (pathname === '/api/v1/yeoljeong-finance/employees/approved') {
              json = await example.financeApi(`/employees/approved${url.search}`, {cache: 'no-store'});
            } else if (/^\/api\/v1\/workspaces\/fixture-[ab]\/attendance\/records$/.test(pathname)) {
              json = {records: [], has_more: false, source: {live: true}};
            } else if (pathname === '/api/v1/workspaces/fixture-b/attendance/schedules') {
              json = {schedules: [], has_more: false, counts: {}};
            } else if (pathname.startsWith(`/api/v1/workspaces${route}`) ||
                pathname === '/api/v1/workspaces/fixture-b/attendance/schedules/from-contracts') {
              json = await example.api(pathname.slice('/api/v1/workspaces'.length) + url.search,
                {method: request.method(), body: request.postData()});
            } else {
              unexpected.push(`${request.method()} ${pathname}`);
              return intercepted.fulfill({status: 404, json: {detail: '정의되지 않은 모의 요청'}});
            }
            return intercepted.fulfill({json});
          } catch (error) {
            if (error instanceof assert.AssertionError) unexpected.push(error.message);
            return intercepted.fulfill({status: error.status || 503, json: {detail: error.message}});
          }
        });

        await page.goto('https://obys-fixture.invalid/static/apps/obys/admin.html#attendance');
        await page.getByRole('button', {name: '근무 일정/근무표', exact: true}).click();
        const panel = page.locator('[data-attendance-next-month]');
        await panel.getByText('누락 4칸 · 3명').waitFor();
        assert.equal(await panel.getByRole('heading').textContent(), '2027-01 익월 근무표 점검');
        assert.equal(await panel.getByRole('button', {name: '선택 직원 일정 생성'}).isDisabled(), true);
        assert.equal(example.writes().length, 0);
        await panel.getByRole('checkbox', {name: /부분 누락/}).check();
        await panel.getByText('생성안 보기', {exact: true}).first().click();
        await panel.getByText('2027-01-25 · 09:00–18:00 · 휴게 60분').waitFor();
        await panel.getByText('자동 생성 제외 6명').click();
        assert.equal(await panel.evaluate(element => element.scrollWidth <= element.clientWidth + 1), true);
        if (evidence) await panel.screenshot({path: path.join(evidence, `익월-근무표-미리보기-${width}.png`)});

        page.once('dialog', dialog => dialog.dismiss());
        await panel.getByRole('button', {name: '선택 직원 일정 생성'}).click();
        assert.equal(example.writes().length, 0);
        page.once('dialog', dialog => dialog.accept());
        await panel.getByRole('button', {name: '선택 직원 일정 생성'}).click();
        await panel.getByText(/신규 1칸 저장 · 선택한 1칸 중 1칸 등록 확인/).waitFor();
        assert.deepEqual(example.writes().map(call => call.body),
          [{from, to, employee_emails: [email('partial')], overwrite: false}]);

        example.flags.previewError = true;
        await panel.getByRole('button', {name: '다시 점검'}).click();
        await panel.getByRole('alert').filter({hasText: '익월 자동 점검 실패'}).waitFor();
        assert.equal(await page.locator('#contractPreview').isVisible(), true);
        if (evidence) await panel.screenshot({path: path.join(evidence, `익월-근무표-조회-실패-${width}.png`)});
        example.flags.previewError = false;
        await panel.getByRole('button', {name: '다시 점검'}).click();
        await panel.getByText(/누락 3칸 · 2명/).waitFor();

        await page.locator('#businessSelect').selectOption('fixture-b');
        await panel.getByText('자동 생성할 누락 일정이 없습니다.').waitFor();
        assert.equal(await panel.getByRole('button', {name: '선택 직원 일정 생성'}).count(), 0);
        assert.equal(await panel.getByText('부분 누락', {exact: false}).count(), 0);
        assert.equal(example.writes().length, 1);
        assert.deepEqual(errors, []);
        assert.deepEqual(unexpected, []);
        await page.close();
      }
    } finally {
      await browser.close();
    }
  });
}
