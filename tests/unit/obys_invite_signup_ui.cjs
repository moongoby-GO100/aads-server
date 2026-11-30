const fs=require('fs'),vm=require('vm'),assert=require('node:assert/strict');
const html=fs.readFileSync('app/static/apps/obys/index.html','utf8');
const admin=fs.readFileSync('app/static/apps/obys/admin.html','utf8');
function extract(text,name){const start=text.indexOf('    '+(text.includes('    async function '+name+'(')?'async ':'')+'function '+name+'('); const next=text.indexOf('\n    ',start+5);return text.slice(start,next);}
(async()=>{
 const holder={};const ctx=vm.createContext({document:{getElementById:()=>holder},state:{businessId:'b',peopleBranch:'둘'},escapeHtml:String,financeApiV41:async()=>({businesses:[{id:'b',name:'회사',branches:[{name:'하나'},{name:'둘'}]}]})});
 vm.runInContext(extract(admin,'loadInviteTargetsV41'),ctx);await vm.runInContext('loadInviteTargetsV41()',ctx);
 assert.match(holder.innerHTML,/checked data-business-id="b" data-branch="둘"/);
 ctx.state.peopleBranch='';await vm.runInContext('loadInviteTargetsV41()',ctx);assert(!holder.innerHTML.includes('checked data-business'));assert.match(holder.innerHTML,/지점을 선택/);
 const saved={};const sessionCtx=vm.createContext({authSession:{user:{id:'u',email:'e',name:'직원'}},persistServerAuthToken:t=>saved.token=t,saveAuthSession:s=>saved.session=s,permissionsFromAuthPayload:()=>({})});
 // Multi-line functions are extracted up to the next function declaration.
 function block(name){const start=html.indexOf('    function '+name+'('); const end=html.indexOf('\n    function ',start+10);const asyncEnd=html.indexOf('\n    async function ',start+10);return html.slice(start,Math.min(end<0?Infinity:end,asyncEnd<0?Infinity:asyncEnd));}
 vm.runInContext(block('sessionFromAuthPayload'),sessionCtx);vm.runInContext(block('applyInviteSession'),sessionCtx);
 vm.runInContext('applyInviteSession({token:"new",tenant_id:"company"})',sessionCtx);
 assert.equal(saved.token,'new');assert.equal(saved.session.token,'new');assert.equal(saved.session.user.tenant_id,'company');assert.equal(saved.session.tenant.id,'company');sessionCtx.authSession=saved.session;vm.runInContext(block('currentTenantId'),sessionCtx);assert.equal(vm.runInContext('currentTenantId()',sessionCtx),'company');
 const login=html.slice(html.indexOf('    async function loginToServer('),html.indexOf('    // 이메일 도메인 오타 확인'));
 assert(login.indexOf('els.loginModal.classList.add("hidden")')<login.indexOf('if (pendingPhoneInviteToken)'));
 assert(login.indexOf('els.loginForm.reset()')<login.indexOf('if (pendingPhoneInviteToken)'));
 assert.match(html,/if \(pendingPhoneInviteToken\) showInviteRecovery\(joinError\);\s*else showToast\(`계정은 만들어졌지만/);
 assert.match(html,/"public-resolve"/);assert.match(html,/!pendingPhoneInviteToken \|\| !pendingPhoneInvite/);
 // Exercise real lookup and login functions with public/full responses and failures.
 function fn(name) {
   const re = new RegExp('^    (?:async )?function '+name+'\\(', 'm');
   const start=html.search(re), tail=html.slice(start+5);
   const next=tail.search(/^    (?:async )?function /m);
   return html.slice(start,next<0?html.length:start+5+next);
 }
 const labels=[{hidden:true},{hidden:true}];
 const form={businessId:{value:'',options:[],closest:()=>labels[0]},branch:{value:'',options:[],closest:()=>labels[1]}};
 let logged=false, route='', reply={invite:{business_name:'회사',branch:'지점',branch_labels:['회사 · 지점']}};
 const lookup=vm.createContext({pendingPhoneInviteToken:'t',pendingPhoneInvite:null,
   els:{gateSignupForm:form},hasServerAuth:()=>logged,
   financeApi:async path=>{route=path;if(reply instanceof Error)throw reply;return reply},
   syncSignupBranchSelects:()=>{},releaseInviteEmailLock:()=>{},renderJoinWorkplaceStatus:()=>{},showToast:()=>{},encodeURIComponent});
 for(const name of ['restoreInviteWorkplaceSelectors','applyPendingInviteToSignupForms','resolvePhoneInviteToken'])vm.runInContext(fn(name),lookup);
 await vm.runInContext('resolvePhoneInviteToken("t")',lookup);
 assert.match(route,/public-resolve/); assert.equal(form.businessId.value,'');
 logged=true;reply={invite:{business_id:'b',phone:'010',email:'e',targets:[{business_id:'b',branch:'지점'}]}};
 await vm.runInContext('resolvePhoneInviteToken("t")',lookup);assert.match(route,/invites\/resolve/);
 for(const status of [404,410,429,undefined]) {
   logged=false;reply=Object.assign(new Error('lookup failed'),{status});
   lookup.pendingPhoneInviteToken='t';labels.forEach(l=>l.hidden=true);
   await assert.rejects(vm.runInContext('resolvePhoneInviteToken("t")',lookup));
   assert(labels.every(l=>!l.hidden));assert.equal(lookup.pendingPhoneInvite,null);
   assert.equal(lookup.pendingPhoneInviteToken,[404,410].includes(status)?'':'t');
 }
 let acceptedBody;
 const acceptCtx=vm.createContext({pendingPhoneInviteToken:'public-token',pendingPhoneInvite:{business_name:'회사',branch_labels:['지점']},
   hasServerAuth:()=>true,financeApi:async(path,opts)=>{acceptedBody=JSON.parse(opts.body);return {token:'new',tenant_id:'company',requests:[]}},
   applyInviteSession:()=>{},releaseInviteEmailLock:()=>{},employeeJoinRequests:[],refreshFinanceSession:async()=>{},
   renderEmployees:()=>{},setView:()=>{},showToast:()=>{}});
 vm.runInContext(fn('acceptPendingPhoneInvite'),acceptCtx);
 await vm.runInContext('acceptPendingPhoneInvite("직원")',acceptCtx);
 assert.equal(acceptedBody.token,'public-token');assert.equal(acceptedBody.phone,'');
 const events=[];
 const loginCtx=vm.createContext({pendingPhoneInviteToken:'expired',pendingPhoneInvite:{},authSession:{user:{name:'관리자'}},
   authApi:async()=>({token:'login'}),persistServerAuthToken:()=>{},saveAuthSession:()=>{},sessionFromAuthPayload:p=>p,
   els:{loginModal:{classList:{add:()=>{}}},loginForm:{reset:()=>{}},gateLoginForm:{reset:()=>{}}},
   acceptPendingPhoneInvite:async()=>{events.push('accept');throw new Error('expired')},
   releaseInviteEmailLock:()=>{},restoreInviteWorkplaceSelectors:()=>{},showToast:()=>{},
   followPostLoginRedirect:()=>{events.push('redirect');return false},
   shouldOpenV41AppVerified:async()=>{events.push('admin verified');return true},openV41App:()=>{events.push('admin opened');return true}});
 vm.runInContext(fn('loginToServer'),loginCtx);await vm.runInContext('loginToServer("admin","pw")',loginCtx);
 assert.deepEqual(events,['accept','redirect','admin verified','admin opened']);assert.equal(loginCtx.pendingPhoneInviteToken,'');
 console.log('PASS invite defaults, direct signup toast, modal cleanup, company session token');
})().catch(e=>{console.error(e);process.exitCode=1});
