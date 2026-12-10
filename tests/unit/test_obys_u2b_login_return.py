"""실제 로그인 복귀 및 등록 함수를 Node에서 실행한다."""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

NODE_SCRIPT = r'''
const fs = require('fs'), assert = require('assert'), vm = require('vm');
const Route = require('./app/static/apps/obys/modules/login-route.js');
const admin = fs.readFileSync('app/static/apps/obys/admin.html', 'utf8');
const login = fs.readFileSync('app/static/apps/obys/login.html', 'utf8');
function line(source, prefix) {
  const found = source.split('\n').find(x => x.trim().startsWith(prefix));
  assert(found, 'missing function: ' + prefix);
  return found.trim();
}
function loginFunction(name) {
  const match = login.match(new RegExp('  function ' + name + '\\([^]*?\\n  }'));
  assert(match, 'missing login function: ' + name);
  return match[0];
}
const adminFunctions = [
  'const MANAGER_READ_ROUTES=', 'function canReadRouteV41(',
  'async function workspaceApi(', 'async function loadLiveRoute(',
  'async function advanceRegisterV41(', 'function resetRouteStateV41(', 'function recoverRouteV41(', 'function saveLoginReturnV41(',
  'function clearLoginReturnV41(', 'function showLoginReturnNoticeV41(',
  'function clearAuthAndOpenLogin()', 'async function logoutV41()'
].map(p => line(admin, p)).join('\n');
function setup() {
  const values = new Map(), calls = [], toasts = [];
  const storage = {getItem:k=>values.get(k) ?? null, setItem:(k,v)=>values.set(k,String(v)), removeItem:k=>values.delete(k)};
  const location = {hash:'#sales', replace:p=>calls.push(['replace',p])};
  const state = {route:'sales', readRole:'admin', businessId:'b', step:3, registerMode:'manual', pendingManual:{}, requestId:0};
  const context = {Route, sessionStorage:storage, localStorage:{removeItem(){}}, location,
    window:{ObysLoginRoute:Route,location}, document:{cookie:'', getElementById:id=>id==='nextStep'?{disabled:false}:null},
    state, configs:{sales:{data:[]}}, calls, toasts, URLSearchParams, Date, JSON, Number, Object, Promise, encodeURIComponent,
    redirect:'', authHeaders:()=>({}), renderPageV41:()=>{},
    registerDialog:{close(){}}, showToast:m=>toasts.push(m), globalThis:{},
    side:{classList:{remove(){}}}, backdrop:{classList:{remove(){}}}, history:{replaceState:(_a,_b,h)=>location.hash=h},
    fetch:async (url,opts)=>{calls.push([opts?.method || 'GET',url]); const status=(opts?.method==='POST' && url.includes('/records'))?context.postStatus:context.getStatus; return {status,ok:status===200,json:async()=>status===200?{records:[],metrics:[]}:{detail:'조회 실패'}}},
    postStatus:200, getStatus:200};
  vm.createContext(context);
  vm.runInContext('let registerSavedRefreshV41=false,loginRedirectingV41=false,explicitLogoutV41=false;\n'+adminFunctions+'\n'+loginFunction('go'), context);
  return {context,values,calls,toasts,storage,state,location};
}
(async()=>{
  let x=setup(), c=x.context;
  c.clearAuthAndOpenLogin();
  assert.deepStrictEqual(Object.keys(JSON.parse(x.values.get(Route.RETURN_KEY))).sort(),['hash','saved','savedAt']);
  assert.deepStrictEqual(JSON.parse(x.values.get(Route.RETURN_KEY)).hash,'#sales');
  assert.equal(Route.destinationAfterLogin(null,'',true),Route.ADMIN_PATH+'#home');
  assert.equal(Route.destinationAfterLogin(null,'',false),'');
  assert.equal(c.go({permissions:{role:'manager'}},false),true);
  assert.equal(x.calls.at(-1)[1],Route.ADMIN_PATH+'#sales');
  assert(!x.values.has(Route.RETURN_KEY));
  c.go({permissions:{role:'manager'}},false);
  assert.equal(x.calls.at(-1)[1],Route.ADMIN_PATH+'#home');
  x=setup(); c=x.context; c.clearAuthAndOpenLogin(); c.go({permissions:{role:'employee'}},false);
  assert.equal(x.calls.at(-1)[1],Route.EMPLOYEE_PATH); assert(!x.values.has(Route.RETURN_KEY));
  x=setup(); c=x.context; c.clearAuthAndOpenLogin(); await c.logoutV41(); c.go(null,true);
  assert.equal(x.calls.at(-1)[1],Route.ADMIN_PATH+'#home');
  for (const raw of [JSON.stringify({hash:'#sales',savedAt:Date.now()-31*60*1000,saved:false}),
      ...['#//evil.example','https://evil.example','#a b'].map(hash=>JSON.stringify({hash,savedAt:Date.now(),saved:false})), '{broken']) {
    x=setup(); x.storage.setItem(Route.RETURN_KEY,raw); x.context.go(null,true);
    assert.equal(x.calls.at(-1)[1],Route.ADMIN_PATH+'#home'); assert(!x.values.has(Route.RETURN_KEY));
  }
  x=setup(); x.storage.setItem(Route.RETURN_KEY,JSON.stringify({hash:'#sales',savedAt:Date.now(),saved:false}));
  assert.equal(x.context.go(null,false),false); assert(x.values.has(Route.RETURN_KEY));
  const submitStart=login.indexOf('  form.addEventListener("submit",');
  const submitEnd=login.indexOf('\n  });',submitStart);
  assert(submitStart>=0 && submitEnd>submitStart, 'missing login submit handler');
  c=x.context; c.form={email:{value:'user@example.com'},password:{value:'wrong',focus(){}},keep:{checked:false},addEventListener:(_n,fn)=>c.submitHandler=fn};
  c.submit={}; c.hideError=()=>{}; c.showError=()=>{}; c.postJson=async()=>{throw Error('wrong password')};
  vm.runInContext('var attempt=0;\n'+login.slice(submitStart,submitEnd+'\n  });'.length),c);
  await c.submitHandler({preventDefault(){}}); assert(x.values.has(Route.RETURN_KEY));
  x.context.redirect='/unni-naengmyeon/recipes'; x.context.go(null,true);
  assert.equal(x.calls.at(-1)[1],'/unni-naengmyeon/recipes');
  x=setup(); Object.defineProperty(x.context,'sessionStorage',{get(){throw Error('blocked')}});
  x.context.go(null,true); assert.equal(x.calls.at(-1)[1],Route.ADMIN_PATH+'#home');
  x=setup(); c=x.context; x.state.route='payroll'; x.state.readRole='member'; x.location.hash='#payroll';
  x.state.businessId=''; await c.loadLiveRoute(); assert.equal(x.state.route,'home'); assert.equal(x.location.hash,'#home');
  x=setup(); c=x.context; c.getStatus=401; await c.advanceRegisterV41();
  assert.equal(x.calls.filter(v=>v[0]==='POST').length,1);
  assert.equal(JSON.parse(x.values.get(Route.RETURN_KEY)).saved,true); assert.deepStrictEqual(x.toasts,[]);
  c.go(null,true); assert(!x.values.has(Route.RETURN_KEY)); assert(x.values.has(Route.NOTICE_KEY));
  c.showLoginReturnNoticeV41(); c.showLoginReturnNoticeV41();
  assert.deepStrictEqual(x.toasts,['등록은 저장됐습니다. 목록에서 확인해 주세요.']);
  x=setup(); c=x.context; c.postStatus=401; await c.advanceRegisterV41();
  assert.equal(x.calls.filter(v=>v[0]==='POST').length,1);
  assert.equal(JSON.parse(x.values.get(Route.RETURN_KEY)).saved,false);
  assert(!x.values.has(Route.NOTICE_KEY));
  x=setup(); c=x.context; c.getStatus=500; await c.advanceRegisterV41();
  assert.equal(x.calls.filter(v=>v[0]==='POST').length,1);
  assert.deepStrictEqual(x.toasts,['등록은 저장됐으나 목록 조회에 실패했습니다. 새로고침으로 확인하십시오.']);
  console.log('login return scenarios passed');
})().catch(e=>{console.error(e);process.exitCode=1});
'''


def test_login_return_scenarios():
    result = subprocess.run(["node", "-e", NODE_SCRIPT], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
