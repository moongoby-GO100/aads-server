"""주소 기록과 실제 시작 권한 검사를 Node 환경에서 검증한다."""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_navigation_history_and_startup():
    script = r'''const fs=require('fs'),assert=require('assert');
const html=fs.readFileSync('app/static/apps/obys/admin.html','utf8');
const line=s=>html.split('\n').find(x=>x.trim().startsWith(s)).trim();
const block=(a,b)=>html.slice(html.indexOf(a),html.indexOf(b,html.indexOf(a)));
let entries=['#home'],pos=0,toasts=0,loads=0;
const location={hash:'#home'},history={get length(){return entries.length},pushState(a,b,h){entries=entries.slice(0,++pos);entries.push(h);location.hash=h},replaceState(a,b,h){entries[pos]=h;location.hash=h},back(){location.hash=entries[--pos];listeners.popstate()}};
const listeners={},window={addEventListener:(n,f)=>listeners[n]=f};
const state={route:'home',readRole:'admin',businessId:'',selected:{}},configs={home:{},sales:{},orders:{},payroll:{}};
const nav={},side={classList:{remove(){}}},backdrop=side;
const document={getElementById(){return {}}};
const showToast=()=>toasts++,extraRouteV41=()=>null,renderPageV41=()=>{},renderNav=()=>{},handleStartupError=e=>{throw e};
const authHeaders=()=>({});
const fetch=async()=>({ok:true,json:async()=>({tenant_id:'t',membership:{tenant_id:'t',status:'active',role:'viewer'}})});
const loadEmployeePreviewPermissionV41=async()=>{},loadOrganizations=async()=>{},loadBusinesses=async()=>{};
const globalThis={};
const source=[line('const MANAGER_READ_ROUTES='),line('function canReadRouteV41('),line('async function organizationApi('),line('async function loadReadPermissionV41('),line('async function loadLiveRoute('),line('function resetRouteStateV41('),line('function recoverRouteV41('),line('function routeFromHashV41('),line('window.addEventListener("popstate"'),block('    async function startWorkspaceV41(){','    routeFromHashV41();startWorkspaceV41()'),line('nav.onclick=e=>')].join('\n');
eval(source+`\n(async()=>{const click=r=>nav.onclick({target:{closest:s=>s==='[data-route]'?{dataset:{route:r}}:null}});click('sales');click('orders');assert.equal(history.length,3);click('orders');assert.equal(history.length,3);Object.assign(state,{recordOffset:500,search:'stale',status:'stale',tab:'records',selected:{x:1},sourceFailed:true,liveMetrics:[1],liveSource:'stale'});history.back();assert.equal(state.route,'sales');assert.equal(state.recordOffset,0);assert.equal(state.search,'');assert.equal(state.status,'전체 상태');assert.equal(state.tab,'summary');assert.deepEqual(state.selected,{});assert.equal(state.sourceFailed,false);assert.deepEqual(state.liveMetrics,[]);assert.equal(state.liveSource,null);history.back();assert.equal(state.route,'home');location.hash='#missing';routeFromHashV41();assert.equal(location.hash,'#home');assert.equal(toasts,1);toasts=0;location.hash='#payroll';routeFromHashV41();await startWorkspaceV41();assert.equal(state.route,'home');assert.equal(location.hash,'#home');assert.equal(toasts,1);})().catch(e=>{console.error(e);process.exitCode=1});`);
'''
    result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
