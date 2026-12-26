"""입력 허용과 제출 권한을 분리하는 M3 fail-closed 계약."""
import json
import shutil
import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.api import ceo_chat_tools as tools
from app.browser_bridge import aads_adapter as adapter
from app.services import browser_login_autosave as autosave
from app.services import browser_observation_safety as safety
from app.services.tool_executor import current_chat_session_id, current_tenant_id


@pytest.fixture(autouse=True)
def scope():
    chat = current_chat_session_id.set('chat-a')
    tenant = current_tenant_id.set('tenant-a')
    yield
    current_chat_session_id.reset(chat)
    current_tenant_id.reset(tenant)


class Page:
    url = 'https://example.test/login'

    def __init__(self, attrs=None):
        self.attrs = {} if attrs is None else attrs
        self.calls = []

    async def eval_on_selector(self, selector, script):
        return self.attrs

    async def evaluate(self, *args):
        if args and isinstance(args[0], str) and "count: 1" in args[0]:
            self.calls.append(('eval', args[0]))
            return self.attrs
        return {'login': True, 'account': True}

    async def fill(self, selector, value, **kwargs):
        self.calls.append(('fill', selector))

    async def press_key(self, key, **kwargs):
        self.calls.append(('press', key))

    async def click_detailed(self, selector, **kwargs):
        self.calls.append(('click', selector))
        return {'dispatched': True, 'verified': True}


def _make_pc(monkeypatch, *, attrs=None, owner=None):
    # Inject attrs into the page that _probe_attrs actually queries.
    page = Page(attrs)
    page._session = SimpleNamespace(endpoint=SimpleNamespace(metadata={}))
    if owner is not None:
        page._session.endpoint.metadata['aads_input_owner'] = owner
    monkeypatch.setattr(tools, '_is_pc_agent_page', lambda p: p is page)

    async def acquire(*args, **kwargs):
        return SimpleNamespace(pages=[page]), None

    async def on_fill(*args, **kwargs):
        pass

    monkeypatch.setattr(tools, '_acquire_pw_context', acquire)
    monkeypatch.setattr(autosave, 'on_fill', on_fill)
    return page


async def test_submission_without_binding_is_fail_closed():
    assert await tools._submit_guard_error(Page(), browser_work_key='wk') == 'vault_account_state_unverified'


async def test_implicit_pc_submission_checks_acquired_owner(monkeypatch):
    page = _make_pc(monkeypatch, owner=['tenant-a', 'other-chat'])
    assert await tools._submit_guard_error(page) == 'bridge_session_owner_mismatch'
    assert 'bridge_session_owner_mismatch' in await tools.tool_browser_press_key('Enter')
    assert page.calls == []


@pytest.mark.parametrize('owner', [None, ['tenant-a', 'chat-a'], ['tenant-a', 'other-chat'], ['other-tenant', 'chat-a']])
async def test_implicit_pc_fill_only_blocks_other_owner(monkeypatch, owner):
    page = _make_pc(monkeypatch, owner=owner)
    out = await tools.tool_browser_fill('#name', 'example')
    mismatch = owner is not None and owner != ['tenant-a', 'chat-a']
    assert ('bridge_session_owner_mismatch' in out) is mismatch
    assert bool(page.calls) is not mismatch
    if owner is None:
        assert await tools._submit_guard_error(page) == 'bridge_session_owner_unverified'


@pytest.mark.parametrize('attrs', [{}, {'type': 'submit'}, {'type': 'button', 'tag': 'button'}])
async def test_pc_attrs_present_empty_matrix(monkeypatch, attrs):
    page = _make_pc(monkeypatch, attrs=attrs, owner=['tenant-a', 'chat-a'])
    assert await autosave._probe_attrs(page, '#go') == attrs

    async def no_note(*args, **kwargs):
        return ''

    monkeypatch.setattr(autosave, 'on_submit', no_note)
    out = await tools.tool_browser_click('#go')
    guarded = not attrs or attrs['type'] == 'submit'
    assert ('vault_account_state_unverified' in out) is guarded
    assert bool(page.calls) is not guarded


@pytest.mark.parametrize('case,attrs,guarded', [
    # 판정표 1행: submit 가능한 버튼/입력은 폼 안이면 비밀번호와 무관하게 가드한다.
    ('form typeless button', {'count': 1, 'tag': 'button', 'type': 'submit', 'form': True, 'password': False}, True),
    ('form submit input', {'count': 1, 'tag': 'input', 'type': 'submit', 'form': True, 'password': False}, True),
    ('form image input', {'count': 1, 'tag': 'input', 'type': 'image', 'form': True, 'password': False}, True),
    # 판정표 2~3행: 폼 밖 submit 가능 컨트롤은 관련 비밀번호가 있을 때만 가드한다.
    ('loose typeless button', {'count': 1, 'tag': 'button', 'type': 'submit', 'form': False, 'password': False}, False),
    ('loose submit input', {'count': 1, 'tag': 'input', 'type': 'submit', 'form': False, 'password': False}, False),
    ('loose image input with related password', {'count': 1, 'tag': 'input', 'type': 'image', 'form': False, 'password': True}, True),
    # 판정표 4~5행: button/reset 류는 폼 소속과 무관하게 관련 비밀번호만 본다.
    ('form button type button', {'count': 1, 'tag': 'button', 'type': 'button', 'form': True, 'password': False}, False),
    ('loose button type button', {'count': 1, 'tag': 'button', 'type': 'button', 'form': False, 'password': False}, False),
    ('loose button reset', {'count': 1, 'tag': 'button', 'type': 'reset', 'form': False, 'password': False}, False),
    ('form input button', {'count': 1, 'tag': 'input', 'type': 'button', 'form': True, 'password': False}, False),
    ('loose input button', {'count': 1, 'tag': 'input', 'type': 'button', 'form': False, 'password': False}, False),
    ('form input reset', {'count': 1, 'tag': 'input', 'type': 'reset', 'form': True, 'password': False}, False),
    ('loose input reset', {'count': 1, 'tag': 'input', 'type': 'reset', 'form': False, 'password': False}, False),
    ('form button reset with related password', {'count': 1, 'tag': 'button', 'type': 'reset', 'form': True, 'password': True}, True),
    ('loose button with related password', {'count': 1, 'tag': 'button', 'type': 'button', 'form': False, 'password': True}, True),
    ('loose input button with related password', {'count': 1, 'tag': 'input', 'type': 'button', 'form': False, 'password': True}, True),
    ('form input reset with related password', {'count': 1, 'tag': 'input', 'type': 'reset', 'form': True, 'password': True}, True),
    # 판정표 6행: 제출 불가능한 입력 및 그 밖의 요소는 폼/비밀번호가 있어도 일반 클릭이다.
    ('checkbox in password form', {'count': 1, 'tag': 'input', 'type': 'checkbox', 'form': True, 'password': True}, False),
    ('radio in password form', {'count': 1, 'tag': 'input', 'type': 'radio', 'form': True, 'password': True}, False),
    ('text in password form', {'count': 1, 'tag': 'input', 'type': 'text', 'form': True, 'password': True}, False),
    ('select in password form', {'count': 1, 'tag': 'select', 'type': '', 'form': True, 'password': True}, False),
    ('textarea in password form', {'count': 1, 'tag': 'textarea', 'type': '', 'form': True, 'password': True}, False),
    ('anchor in password form', {'count': 1, 'tag': 'a', 'type': '', 'form': True, 'password': True}, False),
    ('other element', {'count': 1, 'tag': 'div', 'type': '', 'form': False, 'password': True}, False),
])
async def test_pc_click_decision_table(monkeypatch, case, attrs, guarded):
    # 판정표의 각 행을 개별 입력으로 고정해 과차단과 누락을 함께 검출한다.
    page = _make_pc(monkeypatch, attrs=attrs, owner=['tenant-a', 'chat-a'])

    async def no_note(*args, **kwargs):
        return ''

    monkeypatch.setattr(autosave, 'on_submit', no_note)
    out = await tools.tool_browser_click('#target')
    assert ('vault_account_state_unverified' in out) is guarded, case
    assert any(call[0] == 'click' for call in page.calls) is not guarded, case


@pytest.mark.parametrize('attrs', [
    {'invalid': True},
    {'count': 0},
    {'count': 2, 'ambiguous': True},
])
async def test_pc_click_invalid_missing_and_strict_ambiguous_are_guarded(monkeypatch, attrs):
    # 판정표 8행: selector 판독 결과가 불명확하면 제출 가드로 fail closed 한다.
    page = _make_pc(monkeypatch, attrs=attrs, owner=['tenant-a', 'chat-a'])
    out = await tools.tool_browser_click('#target', strict=True)
    assert 'vault_account_state_unverified' in out
    assert not any(call[0] == 'click' for call in page.calls)


async def test_unknown_continue_click_does_not_dispatch(monkeypatch):
    page = _make_pc(monkeypatch, owner=['tenant-a', 'chat-a'])
    assert 'vault_account_state_unverified' in await tools.tool_browser_click('#continue')
    assert page.calls == []


async def test_submit_word_selector_skips_probe_and_still_runs_submission_guard(monkeypatch):
    page = _make_pc(monkeypatch, owner=['tenant-a', 'chat-a'])
    probes, guards = [], []

    async def probe(*args, **kwargs):
        probes.append((args, kwargs))
        return {'count': 1, 'tag': 'button', 'type': 'button', 'form': False, 'password': False}

    async def guard(*args, **kwargs):
        guards.append(True)
        return 'vault_account_state_unverified'

    monkeypatch.setattr(autosave, '_probe_attrs', probe)
    monkeypatch.setattr(tools, '_submit_guard_error', guard)

    result = await tools.tool_browser_click('#continue')

    assert 'vault_account_state_unverified' in result
    assert probes == []
    assert guards == [True]
    assert page.calls == []


async def test_pc_click_probe_8_seconds_fits_and_reserves_click_time(monkeypatch):
    page = _make_pc(monkeypatch, attrs={'count': 1, 'type': 'button', 'tag': 'button', 'form': False,
                                        'password': False}, owner=['tenant-a', 'chat-a'])
    real_wait_for = autosave.asyncio.wait_for
    seen = []
    elapsed = []
    command_timeouts = []

    async def simulated_evaluate(_expression, **kwargs):
        command_timeouts.append(kwargs.get('timeout'))
        elapsed.append(8.0)  # model the observed round trip without sleeping
        return page.attrs

    monkeypatch.setattr(page, 'evaluate', simulated_evaluate)

    async def fast_wait(awaitable, timeout):
        seen.append(timeout)
        return await real_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(autosave.asyncio, 'wait_for', fast_wait)
    result = await autosave._probe_click_safety(page, '#go')
    assert result['count'] == 1
    assert elapsed == [8.0]
    assert seen == [autosave._CLICK_PROBE_TIMEOUT_SECONDS]
    assert command_timeouts == [autosave._CLICK_PROBE_MAX_SECONDS * 1000]
    assert seen[0] > command_timeouts[0] / 1000
    assert autosave._CLICK_PROBE_TIMEOUT_SECONDS == 15.0
    assert autosave._CLICK_PROBE_MAX_SECONDS + autosave._CLICK_DISPATCH_RESERVE_SECONDS == 16.0


@pytest.mark.parametrize('form,type_', [(True, ''), (False, 'button')])
async def test_pc_click_submit_button_inner_span_is_guarded_by_actual_button(monkeypatch, form, type_):
    page = _make_pc(monkeypatch, attrs={'count': 1, 'tag': 'button', 'type': type_, 'form': form,
                                        'password': False}, owner=['tenant-a', 'chat-a'])
    async def no_note(*args, **kwargs):
        return ''

    async def probe_eval(expression, **kwargs):
        return await Page.evaluate(page, expression)

    # 판독 기록은 실제 PC 페이지 경로(_run_browser_command 보유)에서만 남는다.
    monkeypatch.setattr(page, '_run_browser_command', probe_eval, raising=False)
    monkeypatch.setattr(page, 'evaluate', probe_eval)
    monkeypatch.setattr(autosave, 'on_submit', no_note)
    result = await tools.tool_browser_click('span.inner')
    assert ('vault_account_state_unverified' in result) is form
    # 폼 밖 type=button 은 일반 버튼이므로 클릭이 전송되어야 한다.
    assert any(call[0] == 'click' for call in page.calls) is not form
    if form:
        assert len([call for call in page.calls if call[0] == 'eval']) == 1


async def test_fill_paths_do_not_use_click_probe(monkeypatch):
    page = _make_pc(monkeypatch, attrs={'type': 'text', 'tag': 'input'}, owner=['tenant-a', 'chat-a'])
    result = await tools.tool_browser_fill('#name', 'example')
    assert '입력 완료' in result
    assert not any(call[0] == 'eval' for call in page.calls)


def test_click_probe_js_executes_in_node_and_matches_click_selector_resolution():
    if not shutil.which('node'):
        pytest.skip('node unavailable')
    from pc_agent.commands.browser_auto import _CLICK_RESOLVE_JS
    probe = autosave._CLICK_SAFETY_PROBE_JS
    # Execute the real probe against a tiny DOM and compare its selected node to the resolver's
    # CSS and text selector candidates. The fake browser objects expose only the APIs both use.
    script = r"""
const probe = __PROBE__, resolver = __RESOLVER__;
function node(tag, text, parent) {
  const e={tagName:tag.toUpperCase(), textContent:text, innerText:text, value:'', id:'', disabled:false,
    parentElement:parent||null, children:[], style:{}, form:null,
    getAttribute(k){return k==='type'?'':(k==='role'?null:null)},
    getBoundingClientRect(){return {width:10,height:10}},
    contains(o){for(let p=o;p;p=p.parentElement)if(p===this)return true;return false},
    closest(s){for(let p=this;p;p=p.parentElement)if(s==='button,input'&&['BUTTON','INPUT'].includes(p.tagName))return p;return null},
    scrollIntoView(){}, click(){}};
  if(parent)parent.children.push(e); return e;
}
const button=node('button','Continue'), span=node('span','Continue',button), other=node('button','Other');
const all=[button,span,other];
global.getComputedStyle=()=>({visibility:'visible',display:'block',opacity:'1'});
global.document={querySelectorAll(s){ if(s==='span.inner')return [span]; if(s.startsWith('a[href'))return [button,other]; return []; },
  querySelector(s){return this.querySelectorAll(s)[0]||null}, elementFromPoint(){return span}, body:{querySelectorAll(){return all}}};
function runProbe(selector){let js=probe.replace('__SPEC__',JSON.stringify({selector,nth:null,strict:true})); return (new Function('document','getComputedStyle','return ('+js+')'))(document,getComputedStyle)}
function runResolver(selector){let js=resolver.replace('__FP_FN__','function __fp(){return "x";}').replace('__SPEC__',JSON.stringify({selector,nth:null,strict:true})); return JSON.parse((new Function('document','getComputedStyle','return ('+js+')'))(document,getComputedStyle));}
for(const sel of ['span.inner','text=Continue','text="Continue"']) {
  const p=runProbe(sel), r=runResolver(sel); if(p.count!==1 || !r.dispatched)throw Error(sel+': '+JSON.stringify({p,r}));
  const clicked=sel==='span.inner'?span.closest('button,input'):button;
  // resolver 는 선택자에 걸린 요소(span)를 보고하고 click 이 버튼으로 버블링한다. 판정 대상(probe)은 감싼 button 이다.
  const described=sel==='span.inner'?'span':'button';
  if(p.tag!==clicked.tagName.toLowerCase() || r.target.tag!==described)throw Error(sel+' target mismatch');
}
console.log('node executed probe and _CLICK_RESOLVE_JS; CSS/text/text exact targets matched');
""".replace('__PROBE__', json.dumps(probe)).replace('__RESOLVER__', json.dumps(_CLICK_RESOLVE_JS))
    proc = subprocess.run(['node', '-e', script], check=False, capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0, proc.stderr


def test_click_probe_and_resolver_choose_same_first_visible_match_in_non_strict_mode():
    if not shutil.which('node'):
        pytest.skip('node unavailable')
    from pc_agent.commands.browser_auto import _CLICK_RESOLVE_JS

    script = r"""
const probe = __PROBE__, resolver = __RESOLVER__;
function node(id, width) {
  return {tagName:'BUTTON', id, textContent:id, innerText:id, value:'', disabled:false, parentElement:null,
    getAttribute(k){return k==='type'?'button':null}, getBoundingClientRect(){return {width,height:10}},
    contains(){return false}, closest(){return null}, scrollIntoView(){}, click(){global.clicked=this}};
}
const hidden=node('hidden',0), first=node('first',10), second=node('second',10);
global.getComputedStyle=()=>({visibility:'visible',display:'block',opacity:'1'});
global.document={querySelectorAll(s){return s==='.candidate'?[hidden,first,second]:[]},
  querySelector(s){return this.querySelectorAll(s)[0]||null}, elementFromPoint(){return first},
  body:{innerText:'',querySelectorAll(){return []}}};
function evaluate(js){return (new Function('document','getComputedStyle','return ('+js+')'))(document,getComputedStyle)}
const spec=JSON.stringify({selector:'.candidate',nth:null,strict:false});
const p=evaluate(probe.replace('__SPEC__',spec));
const r=JSON.parse(evaluate(resolver.replace('__FP_FN__','function __fp(){return "x";}').replace('__SPEC__',spec)));
if(p.count!==1 || p.selected_id!=='first' || r.target.id!=='first' || global.clicked!==first)
  throw Error(JSON.stringify({p,r,clicked:global.clicked&&global.clicked.id}));
console.log('probe and click resolver both selected first visible .candidate');
""".replace('__PROBE__', json.dumps(autosave._CLICK_SAFETY_PROBE_JS)).replace(
        '__RESOLVER__', json.dumps(_CLICK_RESOLVE_JS)
    )
    proc = subprocess.run(['node', '-e', script], check=False, capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0, proc.stderr


def test_click_probe_reports_only_passwords_relevant_to_target_form():
    if not shutil.which('node'):
        pytest.skip('node unavailable')
    script = r"""
const probe=__PROBE__;
function form(id, controls=[]) { return {id,elements:controls}; }
function el(tag,id,type,formRef,width=10) {
  return {tagName:tag.toUpperCase(),id,type,form:formRef,value:'',textContent:id,innerText:id,parentElement:null,
    getAttribute(k){if(k==='type')return type||null;return null},getBoundingClientRect(){return {width,height:10}},
    closest(){return null},contains(){return false}};
}
const login=form('login'), other=form('other'), plain=form('plain');
const passLogin=el('input','pass-login','password',login), passOther=el('input','pass-other','password',other);
const submitLogin=el('button','submit-login','submit',login), submitOther=el('button','submit-other','submit',other);
const submitPlain=el('button','submit-plain','submit',plain);
const formReset=el('button','form-reset','reset',login);
login.elements=[passLogin,submitLogin];
other.elements=[passOther,submitOther]; plain.elements=[el('input','plain-name','text',plain),submitPlain];
const outsidePass=el('input','outside-pass','password',null);
const looseSubmit=el('button','loose-submit','submit',null), reset=el('button','reset','reset',null);
const controls=[passLogin,passOther,submitLogin,submitOther,submitPlain,formReset,outsidePass,looseSubmit,reset];
let passwords=[passLogin,passOther,outsidePass];
global.getComputedStyle=()=>({visibility:'visible',display:'block',opacity:'1'});
global.document={querySelectorAll(s){if(s==='input[type="password"]'||s==='input[type=password]')return passwords;
  return controls.filter(x=>x.id===s.slice(1))},body:{querySelectorAll(){return []}}};
function run(id){const spec=JSON.stringify({selector:'#'+id,nth:null,strict:true});
  return (new Function('document','getComputedStyle','return ('+probe.replace('__SPEC__',spec)+')'))(document,getComputedStyle)}
const rows={
  // Same form always relates; unrelated form with its own submit control does not.
  submitPlain:run('submit-plain').password===false,
  submitLogin:run('submit-login').password===true,
  submitOther:run('submit-other').password===true,
  unrelatedPasswordForm:(()=>{passwords=[passOther]; return run('loose-submit').password===false})(),
  // A password form without a visible submit control relates to an unassociated button.
  looseSubmitRelated:(()=>{passwords=[passLogin]; login.elements=[passLogin]; const v=run('loose-submit').password; login.elements=[passLogin,submitLogin]; return v})(),
  // A form-outside password input also relates to an unassociated button.
  looseSubmitOutside:(()=>{passwords=[outsidePass]; return run('loose-submit').password===true})(),
  // Reset controls can still be submit guarded when a related password exists.
  resetWithPassword:run('reset').password===true,
  formResetWithPassword:(()=>{passwords=[passLogin]; return run('form-reset').password===true})()
};
if(Object.values(rows).some(v=>!v))throw Error(JSON.stringify(rows));
console.log(JSON.stringify(rows));
""".replace('__PROBE__', json.dumps(autosave._CLICK_SAFETY_PROBE_JS))
    proc = subprocess.run(['node', '-e', script], check=False, capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0, proc.stderr


def test_r5_browser_connect_select_does_not_issue():
    session = SimpleNamespace(endpoint=SimpleNamespace(metadata={}))
    assert adapter.claim_bridge_session(session, issue=False) == 'bridge_session_owner_unverified'
    assert session.endpoint.metadata == {}
    assert adapter.claim_bridge_session(session, issue=True) == ''
    assert adapter.claim_bridge_session(session, issue=False) == ''


async def test_connect_select_unregistered_never_activates(monkeypatch):
    from app.browser_bridge import service
    session = SimpleNamespace(endpoint=SimpleNamespace(metadata={}))
    fake = SimpleNamespace(sessions=SimpleNamespace(get=lambda sid: session))
    monkeypatch.setattr(service, 'get_browser_bridge_service', lambda: fake)
    assert 'bridge_session_owner_unverified' in await tools.tool_browser_connect('select', session_id='bridge')
    assert session.endpoint.metadata == {}


async def test_bound_submission_still_validates_account_and_scope():
    page = Page()
    safety.remember_credential(page, {'username': 'synthetic', 'work_key': 'wk'}, 'wk',
                               tenant_id='tenant-a', session_id='chat-a', lane='server')
    assert await tools._submit_guard_error(page, browser_work_key='wk', tenant_id='tenant-a') == ''
    assert await tools._submit_guard_error(page, browser_work_key='other', tenant_id='tenant-a') == 'vault_credential_work_key_mismatch'


@pytest.mark.parametrize('work_key', ['wk', None])
async def test_executor_and_browser_tools_share_server_page(monkeypatch, work_key):
    from app.services.work_recipe.executor import BrowserRecipeExecutor

    contexts = {}
    keys = []

    async def evict(ttl):
        pass

    async def headless(key):
        keys.append(key)
        return contexts.setdefault(key, SimpleNamespace(pages=[Page()]))

    fake = SimpleNamespace(_evict_idle_headless_work_contexts=evict,
                           _headless_work_context=headless,
                           _mark_headless_work_context_used=lambda key: None)
    monkeypatch.setattr(adapter, 'get_browser_bridge_service', lambda: fake)
    executor = BrowserRecipeExecutor(browser_work_key=work_key)
    page = await executor._get_page({'action': 'snapshot'})
    context, error = await tools._acquire_pw_context(browser_work_key=work_key or '')
    assert error is None
    assert page is context.pages[0]
    assert keys == [work_key or 'chat:chat-a'] * 2


async def test_matching_pc_owner_can_submit_only_with_verified_binding(monkeypatch):
    page = _make_pc(monkeypatch, owner=['tenant-a', 'chat-a'])
    assert await tools._submit_guard_error(page) == 'vault_account_state_unverified'
    safety.remember_credential(page, {'username': 'synthetic', 'work_key': 'wk'}, 'wk',
                               tenant_id='tenant-a', session_id='chat-a', lane='pc')
    assert await tools._submit_guard_error(page, browser_work_key='wk', tenant_id='tenant-a') == ''


@pytest.mark.parametrize('owner', [None, ['tenant-a', 'other-chat']])
async def test_explicit_bridge_fill_and_submit_use_registry_owner(monkeypatch, owner):
    from app.browser_bridge import service
    page = Page()
    session = SimpleNamespace(endpoint=SimpleNamespace(metadata={}))
    if owner is not None:
        session.endpoint.metadata['aads_input_owner'] = owner
    monkeypatch.setattr(service, 'get_browser_bridge_service', lambda: SimpleNamespace(
        sessions=SimpleNamespace(get=lambda sid: session)))
    error = tools._bridge_input_error(page, 'tenant-a', 'chat-a', submission=False,
                                      browser_session_id='bridge')
    assert error == ('bridge_session_owner_mismatch' if owner else '')
    assert await tools._submit_guard_error(page, browser_session_id='bridge') == (
        'bridge_session_owner_mismatch' if owner else 'bridge_session_owner_unverified')


def test_bridge_owner_uses_bound_tenant_over_tool_argument():
    session = SimpleNamespace(endpoint=SimpleNamespace(metadata={
        'aads_input_owner': ['other-tenant', 'chat-a']}))
    assert adapter.claim_bridge_session(session, tenant_id='other-tenant') == 'bridge_session_owner_mismatch'


async def test_unbound_acquisition_rejects_before_context_use():
    tenant = current_tenant_id.set('')
    chat = current_chat_session_id.set('')
    session = SimpleNamespace(session_id='bridge', endpoint=SimpleNamespace(metadata={}))
    calls = []

    async def ensure(**kwargs):
        return session

    async def acquire(**kwargs):
        calls.append(kwargs)

    try:
        actual, error = await adapter._acquire_pc_context(
            SimpleNamespace(ensure_work_session=ensure, acquire_playwright_context=acquire,
                            sessions=SimpleNamespace(find_by_work_key=lambda key: None)),
            None, 'wk', 'about:blank')
        assert actual is None and error == 'bridge_session_owner_unverified'
        assert calls == []
        assert session.endpoint.metadata == {}
        assert adapter.claim_bridge_session(session) == 'bridge_session_owner_unverified'
    finally:
        current_tenant_id.reset(tenant)
        current_chat_session_id.reset(chat)


def _real_pc_page(monkeypatch, tmp_path, outcome):
    """실제 _LocalAgentPage + 실제 execute_routed_command. PC 로 나가는 명령만 기록한다."""
    from app.browser_bridge import service as bridge
    from app.services import pc_agent_manager as manager_module

    manager = manager_module.pc_agent_manager
    session = bridge.BrowserBridgeSession(
        session_id='bb-probe', label='probe', work_key='wk-probe', registered_at=datetime.now(timezone.utc),
        endpoint=bridge.BrowserEndpoint(
            kind=bridge.BrowserEndpointKind.LOCAL_AGENT, url=None,
            metadata={'agent_id': 'pc-1', 'port': '9555', 'last_url': 'https://example.test/list',
                      'aads_input_owner': ['tenant-a', 'chat-a']},
        ),
    )
    service = bridge.BrowserBridgeService(sessions=bridge.SessionRegistry(state_dir=tmp_path))
    service.sessions.register(session)
    page = bridge._LocalAgentPage(session, service)
    sent, recoveries, releases = [], [], []

    async def acquire_lease(**kwargs):
        return {'status': 'running', 'lease': {'lease_id': 'l1', 'agent_id': 'pc-1'}}

    async def noop(*args, **kwargs):
        return None

    async def send_command(agent_id, command_type, params):
        sent.append(command_type)
        return f'cmd-{len(sent)}'

    async def get_result(command_id, timeout=30.0):
        if outcome == 'HANG':
            # Model the manager's own command timeout: it returns a timeout result
            # only after the command's declared timeout has elapsed.
            await autosave.asyncio.sleep(timeout)
        if outcome in {'COMMAND_TIMEOUT', 'HANG'}:
            return manager_module.CommandResult(command_id=command_id, agent_id='pc-1', status='timeout', result={})
        return manager_module.CommandResult(
            command_id=command_id, agent_id='pc-1', status='error', result={'error_code': outcome, 'error': outcome})

    async def recover(*args, **kwargs):
        recoveries.append(kwargs.get('reason'))
        return None

    async def release_lease(*args, **kwargs):
        releases.append((args, kwargs))
        return None

    async def no_peer(**kwargs):
        return None

    async def acquire(*args, **kwargs):
        return SimpleNamespace(pages=[page]), None

    for name, fake in (('acquire_lease', acquire_lease), ('heartbeat_lease', noop), ('release_lease', release_lease),
                       ('get_lease', noop), ('send_command', send_command), ('get_result', get_result)):
        monkeypatch.setattr(manager, name, fake)
    monkeypatch.setattr(service, '_recover_local_agent_session', recover)
    monkeypatch.setattr(service, '_execute_pc_agent_route_via_active_api', no_peer)
    monkeypatch.setattr(service, '_route_pc_agent_via_active_api_first', lambda: False)
    monkeypatch.setattr(tools, '_acquire_pw_context', acquire)
    page.lease_releases = releases
    return page, sent, recoveries


@pytest.mark.parametrize('outcome', [
    'CDP_NOT_READY', 'STALE_TARGET', 'COMMAND_TIMEOUT', 'RUNTIME_EVALUATE_TIMEOUT', 'HANG'])
async def test_pc_click_probe_failure_blocks_without_recovery_or_close(monkeypatch, tmp_path, outcome):
    page, sent, recoveries = _real_pc_page(monkeypatch, tmp_path, outcome)
    monkeypatch.setattr(autosave, '_CLICK_PROBE_TIMEOUT_SECONDS', 1.5)
    monkeypatch.setattr(autosave, '_CLICK_PROBE_MAX_SECONDS', 0.1)

    result = await tools.tool_browser_click('#search', browser_lane='pc')

    assert recoveries == []
    assert sent == ['browser_eval']  # launch/close_session/click 0건
    assert 'CLICK_PROBE_FAILED' in result
    if outcome == 'HANG':
        # 판독이 자체 시한으로 끝나면 execute_routed_command 의 정상 timeout 경로가 lease 를 해제한다.
        assert len(page.lease_releases) == 1


@pytest.mark.parametrize('failure', ['deadline', 'missing_evaluate'])
async def test_unreadable_pc_click_probe_blocks_without_guard_recovery_or_click(monkeypatch, failure):
    from app.browser_bridge import pc_agent_budget

    page = _make_pc(monkeypatch, attrs={'count': 1, 'tag': 'button', 'type': 'button',
                                        'form': False, 'password': False}, owner=['tenant-a', 'chat-a'])
    commands, recoveries, guards = [], [], []

    async def run_browser_command(*args, **kwargs):
        commands.append(args[0] if args else 'browser_eval')
        if kwargs.get('recover', True):
            recoveries.append('recover-enabled')
        return page.attrs

    async def evaluate(*args, **kwargs):
        return await run_browser_command('browser_eval', recover=kwargs.get('recover', True))

    async def guard(*args, **kwargs):
        guards.append(True)
        return ''

    page._run_browser_command = run_browser_command
    if failure == 'missing_evaluate':
        page.evaluate = None
    else:
        monkeypatch.setattr(page, 'evaluate', evaluate)
        monkeypatch.setattr(pc_agent_budget, 'remaining_seconds', lambda: 10.0)
    monkeypatch.setattr(tools, '_submit_guard_error', guard)

    result = await tools.tool_browser_click('#plain')

    assert 'CLICK_PROBE_FAILED' in result
    assert guards == []
    assert recoveries == []
    assert commands == []
    assert not any(call[0] == 'click' for call in page.calls)


async def test_pc_non_probe_eval_keeps_recovery(monkeypatch, tmp_path):
    page, sent, recoveries = _real_pc_page(monkeypatch, tmp_path, 'CDP_NOT_READY')
    with pytest.raises(Exception, match='CDP_NOT_READY'):
        await page.evaluate('document.title')
    assert recoveries == ['CDP_NOT_READY']


@pytest.mark.parametrize('tag', ['button', 'input'])
@pytest.mark.parametrize('form,password,guarded', [(False, False, False), (True, False, True), (False, True, True)])
async def test_pc_click_typeless_button_without_form_is_not_a_submit(monkeypatch, tag, form, password, guarded):
    # DOM 은 type 속성이 없는 button 도 .type === 'submit' 으로 보고한다. 폼이 없으면 제출할 대상이 없다.
    page = _make_pc(monkeypatch, attrs={'count': 1, 'tag': tag, 'type': 'submit', 'form': form,
                                        'password': password}, owner=['tenant-a', 'chat-a'])

    async def no_note(*args, **kwargs):
        return ''

    monkeypatch.setattr(autosave, 'on_submit', no_note)
    result = await tools.tool_browser_click('#go')
    assert ('vault_account_state_unverified' in result) is guarded
    assert any(call[0] == 'click' for call in page.calls) is not guarded


async def test_pc_click_probe_timeout_leaves_click_reserve(monkeypatch):
    from app.browser_bridge import pc_agent_budget

    page = _make_pc(monkeypatch, attrs={'count': 1, 'type': 'button', 'tag': 'button'})
    real_wait_for = autosave.asyncio.wait_for
    seen = []
    command_timeouts = []

    async def evaluate(_expression, **kwargs):
        command_timeouts.append(kwargs.get('timeout'))
        return page.attrs

    async def spy(awaitable, timeout):
        seen.append(timeout)
        return await real_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(page, 'evaluate', evaluate)
    monkeypatch.setattr(autosave.asyncio, 'wait_for', spy)
    monkeypatch.setattr(pc_agent_budget, 'remaining_seconds', lambda: 20.0)
    await autosave._probe_click_safety(page, '#go')
    assert seen == [20.0 - autosave._CLICK_DISPATCH_RESERVE_SECONDS]
    assert command_timeouts == [autosave._CLICK_PROBE_MAX_SECONDS * 1000]


_REAL_DOM_HTML = """<!doctype html><body>
<button id="plain"><span id="plain-inner">조회</span></button>
<button type="button" id="typed">다음 페이지</button>
<input type="submit" id="loose-input" value="보기">
<form><button id="form-plain"><span id="form-inner">확인</span></button>
<button type="button" id="form-button">주소 찾기</button><input type="image" id="form-image" alt="go" style="width:20px;height:20px">
<input type="submit" id="form-input" value="전송"></form>
<form id="remote"></form><button form="remote" id="associated">보내기</button>
</body>"""


async def test_click_probe_and_decision_on_real_chromium_dom(monkeypatch):
    playwright = pytest.importorskip('playwright.async_api')
    expected_blocked = {
        '#plain': False, '#plain-inner': False, '#typed': False, '#loose-input': False,
        '#form-plain': True, '#form-inner': True, '#form-button': False, '#form-image': True,
        '#form-input': True, '#associated': True,
    }
    async with playwright.async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(headless=True)
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f'chromium unavailable: {type(exc).__name__}')
        try:
            dom = await browser.new_page()
            await dom.set_content(_REAL_DOM_HTML)
            probed = {}
            for selector in expected_blocked:
                spec = json.dumps({'selector': selector, 'nth': None, 'strict': True})
                probed[selector] = await dom.evaluate(autosave._CLICK_SAFETY_PROBE_JS.replace('__SPEC__', spec))
        finally:
            await browser.close()

    async def no_note(*args, **kwargs):
        return ''

    monkeypatch.setattr(autosave, 'on_submit', no_note)
    actual = {}
    for selector, attrs in probed.items():
        page = _make_pc(monkeypatch, attrs=attrs, owner=['tenant-a', 'chat-a'])
        await tools.tool_browser_click(selector)
        actual[selector] = not any(call[0] == 'click' for call in page.calls)
    assert actual == expected_blocked
