"""직원 화면(employee.html)의 '출퇴근 기록' 진입 버튼·사업장 전달 (ACCT-EMPLOYEE-CLOCK-ENTRY-R2).

clock.html 은 쿼리를 읽지 않고 localStorage "obys_clock_business_id" 로만 사업장을 고른다.
정적 검사는 <style>·주석을 지운 실제 요소를 보고, 동작 검사는 modules/employee-app.js 를
node vm 에서 가짜 DOM·가짜 fetch 로 돌린다(운영 API·DB 접속 없음).
"""
import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

OBYS = Path(__file__).resolve().parents[2] / "app" / "static" / "apps" / "obys"
HTML = (OBYS / "employee.html").read_text(encoding="utf-8")
APP_JS_PATH = OBYS / "modules" / "employee-app.js"
APP_JS = APP_JS_PATH.read_text(encoding="utf-8")
CLOCK = (OBYS / "clock.html").read_text(encoding="utf-8")
NODE = shutil.which("node")

CLOCK_PATH = "/static/apps/obys/clock.html"
MAIN_SECTION_IDS = ("emPicker", "employeePortal", "emSection")


def _markup_only(html: str) -> str:
    """CSS·주석·스크립트 안의 'clock.html' 이 위치 검사에 걸리지 않게 지운다."""
    html = re.sub(r"<!--.*?-->", "", html, flags=re.S)
    return re.sub(r"<(style|script)\b[^>]*>.*?</\1>", "", html, flags=re.S | re.I)


class _Elements(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found = []  # (tag, attrs, 조상 요소의 attrs)
        self._stack = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.found.append((tag, attrs, [a for _, a in self._stack]))
        if tag not in ("meta", "link", "input", "br", "img", "hr"):
            self._stack.append((tag, attrs))

    def handle_endtag(self, tag):
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                return


def _elements():
    parser = _Elements()
    parser.feed(_markup_only(HTML))
    return parser.found


def _clock_links():
    return [(i, attrs, parents) for i, (tag, attrs, parents) in enumerate(_elements())
            if tag == "a" and (attrs.get("href") or "").split("?")[0] == CLOCK_PATH]


def test_clock_link_element_is_before_main_sections():
    links = _clock_links()
    assert len(links) == 1, "직원 화면에 실제 <a href=clock.html> 요소가 하나 있어야 한다"
    index, attrs, parents = links[0]
    ids = {a.get("id"): i for i, (_, a, _p) in enumerate(_elements()) if a.get("id")}
    for section in MAIN_SECTION_IDS:
        assert index < ids[section], section
    # 사업장 로드 전·실패에도 보인다(자신·상위 요소에 hidden 이 없다). 저장할 id 는 아직 없다.
    assert "hidden" not in attrs and not any("hidden" in a for a in parents)
    assert any(a.get("id") == "emClockBar" for a in parents)
    assert "data-business-id" not in attrs
    markup = _markup_only(HTML)
    anchor = re.search(r'<a\b[^>]*href="%s"[^>]*>(.*?)</a>' % re.escape(CLOCK_PATH), markup, re.S)
    assert anchor and anchor.group(1).strip() == "출퇴근 기록"


def test_touch_target_and_preview_hidden():
    assert re.search(r"\.em-clock \.em-btn\{[^}]*min-height:(4[4-9]|[5-9]\d)px", HTML)
    assert "body.em-preview-mode .em-clock{display:none}" in HTML


def test_click_saves_business_id_with_clock_key():
    # clock.html 이 읽는 키 그대로 setItem 한다(키 문자열이 어딘가 있는 것만으로는 통과하지 않는다).
    assert 'const BUSINESS_KEY = "obys_clock_business_id";' in CLOCK
    assert re.search(r'\.setItem\(\s*"obys_clock_business_id"\s*,\s*data\.businessId\s*\)', APP_JS)


def test_module_cache_version_bumped():
    parser = _Elements()
    parser.feed(HTML)
    scripts = [attrs["src"] for tag, attrs, _ in parser.found
               if tag == "script" and attrs.get("src", "").split("?")[0] == "/static/apps/obys/modules/employee-app.js"]
    assert len(scripts) == 1
    version = re.fullmatch(r"/static/apps/obys/modules/employee-app\.js\?v=([0-9]{8})-r([0-9]+)", scripts[0])
    assert version, scripts[0]
    assert tuple(map(int, version.groups())) >= (20261130, 1)


NODE_SCRIPT = r"""
const assert = require('assert');
const { core, createApp } = require(process.argv[1]);

const links = html => [...html.matchAll(/<a\b([^>]*)>([^<]*)<\/a>/g)].map(m => ({
  href: /href="([^"]*)"/.exec(m[1])?.[1],
  id: /data-business-id="([^"]*)"/.exec(m[1])?.[1],
  marked: m[1].includes('data-em-clock-business'),
  text: m[2],
}));

// 순수 함수: 0개 / 1개 / 2개
let out = links(core.clockEntryLinks([]));
assert.deepStrictEqual(out, [{ href: '/static/apps/obys/clock.html', id: undefined, marked: false, text: '출퇴근 기록' }]);
assert.strictEqual(links(core.clockEntryLinks(undefined)).length, 1);
out = links(core.clockEntryLinks([{ id: 'b1', name: '가게' }]));
assert.deepStrictEqual(out, [{ href: '/static/apps/obys/clock.html', id: 'b1', marked: true, text: '출퇴근 기록' }]);
out = links(core.clockEntryLinks([{ id: 'b1', name: '1호점' }, { id: 'b2', name: '<2호점>' }]));
assert.deepStrictEqual(out.map(l => l.id), ['b1', 'b2']);
assert.ok(out.every(l => l.marked && l.href === '/static/apps/obys/clock.html'));
assert.deepStrictEqual(out.map(l => l.text), ['1호점 출퇴근 기록', '&lt;2호점&gt; 출퇴근 기록']);

function setup(businessReply, opts = {}) {
  const els = {};
  const listeners = {};
  const el = () => ({ hidden: false, innerHTML: '', textContent: '', classList: { toggle() {} }, querySelector: () => null, appendChild() {} });
  const document = { cookie: '', body: el(), getElementById: id => (els[id] = els[id] || el()),
    addEventListener: (type, fn) => { (listeners[type] = listeners[type] || []).push(fn); }, querySelector: () => null, createElement: el };
  const mem = init => { const m = new Map(Object.entries(init || {})); return { m, getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k) }; };
  const local = mem({ aads_token: 'tok', obys_clock_business_id: 'old' });
  const fetch = async url => {
    let reply = [200, {}];
    if (url.endsWith('/session')) reply = [200, opts.session || { user: { email: 'emp@x.kr' }, permissions: { role: 'employee', employee_request_status: 'approved' } }];
    if (url === '/api/v1/workspaces/businesses') reply = businessReply;
    return { ok: reply[0] < 300, status: reply[0], json: async () => reply[1] };
  };
  const window = { location: { search: opts.search || '', protocol: 'https:', replace() {} } };
  const app = createApp({ document, window, fetch, portal: { sync() {} }, sessionStorage: mem(), localStorage: local, contractCore: {} });
  app.bind();
  // 실제 DOM 처럼, 처리기의 선택자에 이 속성이 있을 때만 그 링크를 찾는다.
  let prevented = false;
  const click = id => listeners.click.forEach(fn => fn({ preventDefault() { prevented = true; },
    target: { closest: selector => (selector.includes('[data-em-clock-business]') ? { dataset: { emClockBusiness: '', businessId: id } } : null) } }));
  return { app, els, local, click, prevented: () => prevented };
}

(async () => {
  // 1개: 렌더 → 누르면 그 id 저장, 이동은 링크 기본 동작에 맡긴다.
  let t = setup([200, { businesses: [{ id: 'b1', name: '가게' }] }]);
  await t.app.start();
  assert.deepStrictEqual(links(t.els.emClockBar.innerHTML).map(l => l.id), ['b1']);
  assert.strictEqual(t.local.m.get('obys_clock_business_id'), 'old', '누르기 전에는 저장하지 않는다');
  t.click('b1');
  assert.strictEqual(t.local.m.get('obys_clock_business_id'), 'b1');
  assert.strictEqual(t.prevented(), false);

  // 2개: 누른 버튼의 id 가 저장된다.
  t = setup([200, { businesses: [{ id: 'b1', name: '1호점' }, { id: 'b2', name: '2호점' }] }]);
  await t.app.start();
  assert.deepStrictEqual(links(t.els.emClockBar.innerHTML).map(l => l.id), ['b1', 'b2']);
  t.click('b2');
  assert.strictEqual(t.local.m.get('obys_clock_business_id'), 'b2');

  // 목록 실패: 정적 버튼을 건드리지 않고(숨기지 않고) 저장값도 그대로다.
  t = setup([500, { detail: 'db' }]);
  await t.app.start();
  assert.strictEqual(t.els.emClockBar?.innerHTML || '', '');
  assert.strictEqual(t.els.emClockBar?.hidden || false, false);
  assert.strictEqual(t.local.m.get('obys_clock_business_id'), 'old');

  // 관리자 읽기 전용 미리보기: 관리자의 사업장으로 버튼을 그리지 않는다.
  t = setup([200, { businesses: [{ id: 'b1', name: '가게' }] }], { search: '?preview=1', session: { permissions: { can_manage_onboarding: true } } });
  await t.app.start();
  await t.app.openSection('attendance');
  await new Promise(r => setTimeout(r, 0));
  assert.strictEqual(t.els.emClockBar?.innerHTML || '', '');
  console.log(JSON.stringify({ ok: true }));
})().catch(error => { console.error(error); process.exit(1); });
"""


@pytest.mark.skipif(NODE is None, reason="node 없음")
def test_render_and_click_behaviour_in_node():
    result = subprocess.run([NODE, "-e", NODE_SCRIPT, str(APP_JS_PATH)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip().splitlines()[-1]) == {"ok": True}
