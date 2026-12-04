// Execute the real editor handlers with synthetic account data; no production network.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const path = require('node:path');
const root = path.resolve(__dirname, '../../app/static/apps/obys/modules');
const source = fs.readFileSync(path.join(root, 'contract-editor-v41.js'), 'utf8');
const inputs = {};
const sandbox = {window: {}, console, URL, URLSearchParams, setTimeout, clearTimeout,
  testDialog: {querySelector: selector => Object.values(inputs).find(input => selector.includes(`name="${input.name}"`)) || null}};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(root, 'contract-core.js'), 'utf8'), sandbox);
vm.runInContext(source, sandbox);
const t = sandbox.window.obysContractV41._test;
t.configureBankTest(sandbox.testDialog, async () => ({}));
const fields = {bank_name: '테스트은행', bank_account_holder: '합성 직원', bank_account_number: '1002-999-000111', bank_account_masked: '1002-***-**0111'};
const reference = {extract_status: 'extracted', document_id: 'doc', fields};
function editor(values = {}) {
  ['bankName', 'bankAccountHolder', 'bankAccountNumber'].forEach(name => inputs[name] = {name, value: ''});
  return t.openState({employee: {id: 'join'}, target: {business_id: 'biz'}, contract: null,
    values: {bankName: '', bankAccountHolder: '', bankAccountNumber: '', wage: '3200000', workTime: '10:00-19:00', ...values}});
}
function deferred() { let resolve; const promise = new Promise(done => resolve = done); return {promise, resolve}; }
(async () => {
  // Compose the real employee initialization with the real async refresh.
  const employee = {id: 'join', business_id: 'biz', bank_name: 'OLD_BANK',
    bank_account_holder: 'OLD_HOLDER', bank_account_masked: 'old synthetic mask'};
  function initialized() {
    const state = editor();
    state.values = t.valuesFromEmployee(employee);
    return state;
  }
  let e = initialized();
  t.setApi(async () => reference);
  await t.refreshBankReference();
  assert.equal(e.values.bankName, fields.bank_name);
  assert.equal(e.values.bankAccountHolder, fields.bank_account_holder);
  assert.equal(e.values.bankAccountMasked, fields.bank_account_masked);
  const newer = {...reference, fields: {...fields, bank_name: 'NEW_BANK',
    bank_account_number: '1002-888-000222', bank_account_masked: '1002-***-**0222'}};
  t.setApi(async () => newer);
  await t.refreshBankReference();
  assert.equal(e.values.bankAccountNumber, newer.fields.bank_account_number);
  assert.equal(e.values.bankName, 'NEW_BANK');
  assert.equal(e.values.bankAccountMasked, newer.fields.bank_account_masked);
  assert.equal(t.payloadFromDraft(t.draftFromValues(e.values, e.target)).bank_account_number, newer.fields.bank_account_number);

  e = initialized();
  t.setApi(async () => {throw Error('offline');});
  await t.refreshBankReference();
  assert.equal(e.values.bankName, 'OLD_BANK');
  assert.equal(e.values.bankAccountMasked, 'old synthetic mask');
  const delayed = deferred();
  t.setApi(() => delayed.promise);
  const loading = t.refreshBankReference();
  e.values.bankName = 'MANUAL_BANK';
  e.values.bankAccountNumber = '1002-888-000222';
  delayed.resolve(reference); await loading;
  assert.equal(e.values.bankName, 'MANUAL_BANK');
  assert.equal(e.values.bankAccountHolder, 'OLD_HOLDER');
  assert.equal(e.values.bankAccountNumber, '1002-888-000222');
  assert.match(e.bankMessage, /수기 계좌/);

  for (const bad of [{extract_status: 'needs_review', fields: {}},
    {...reference, last_attempt_failed: true}]) {
    e = initialized(); t.setApi(async () => bad);
    await t.refreshBankReference();
    assert.equal(e.values.bankAccountNumber, '');
    assert.doesNotMatch(e.bankMessage, /확인됨/);
  }
  e = initialized(); const manualWait = deferred();
  t.setApi(() => manualWait.promise); const manualPending = t.refreshBankReference();
  e.values.bankAccountHolder = 'MANUAL_HOLDER';
  manualWait.resolve(reference); await manualPending;
  assert.equal(e.values.bankAccountHolder, 'MANUAL_HOLDER');
  assert.equal(e.values.bankName, fields.bank_name);
  assert.equal(e.values.bankAccountNumber, fields.bank_account_number);
  // An explicit edit remains manual even when its final text equals the old default.
  e = initialized(); e.bankManual = new Set(['bankName']);
  t.setApi(async () => reference); await t.refreshBankReference();
  assert.equal(e.values.bankName, 'OLD_BANK');

  e = initialized(); const aba = deferred();
  t.setApi(() => aba.promise); const oldA = t.refreshBankReference();
  editor(); e = initialized(); aba.resolve(reference); await oldA;
  assert.equal(e.values.bankAccountNumber, '');

  e = editor();
  t.setApi(async () => reference);
  await t.refreshBankReference();
  assert.equal(e.values.bankName, fields.bank_name);
  assert.equal(e.values.bankAccountHolder, fields.bank_account_holder);
  assert.equal(e.values.bankAccountNumber, fields.bank_account_number);
  assert.equal(inputs.bankAccountNumber.value, fields.bank_account_number);
  assert.equal(e.values.wage, '3200000');
  assert.equal(e.values.workTime, '10:00-19:00');

  e = editor({bankAccountNumber: '1002-888-000222'});
  await t.refreshBankReference();
  assert.equal(e.values.bankAccountNumber, '1002-888-000222');
  assert.equal(e.values.bankName, ''); // Never mix a different manual account's bank.

  e = editor({bankName: '수기은행'});
  await t.refreshBankReference();
  assert.equal(e.values.bankName, '수기은행');
  assert.equal(e.values.bankAccountHolder, fields.bank_account_holder);
  assert.equal(e.values.bankAccountNumber, fields.bank_account_number);

  e = editor(); const old = deferred();
  t.setApi(() => old.promise); const pending = t.refreshBankReference();
  const next = editor(); old.resolve(reference); await pending;
  assert.equal(next.values.bankAccountNumber, '');

  e = editor(); const first = deferred(); let calls = 0;
  t.setApi(() => ++calls === 1 ? first.promise : Promise.resolve({extract_status: 'needs_review', fields: {}}));
  const stale = t.refreshBankReference(); await t.refreshBankReference();
  first.resolve(reference); await stale;
  assert.equal(e.values.bankAccountNumber, '');

  e = editor(); t.setApi(async () => {throw Error('offline');});
  await t.refreshBankReference(); assert.match(e.bankMessage, /조회 실패/);
  assert.equal(e.values.wage, '3200000');

  e = editor(); const post = deferred(); calls = 0;
  t.setApi(async (url, options) => {
    if (options?.method === 'POST') {calls++; assert.match(url, /update_contracts=false/); return post.promise;}
    return reference;
  });
  let click;
  const button = {dataset: {cv41Reextract: 'doc', extractKind: 'bankbook'}, addEventListener: (_, fn) => click = fn};
  t.wireMissing({querySelectorAll: selector => selector === '[data-cv41-reextract]' ? [button] : [], querySelector: () => null});
  const reread = click(); await click(); assert.equal(calls, 1);
  post.resolve({document: {extract_status: 'extracted'}}); await reread;
  assert.equal(e.values.bankAccountNumber, fields.bank_account_number);
  assert.equal(e.values.wage, '3200000'); assert.equal(e.bankBusy, false);

  e = editor(); e.contract = {status: 'signed'}; calls = 0;
  t.setApi(async () => {calls++; return reference;});
  await t.refreshBankReference(); assert.equal(calls, 0);
  console.log('PASS: real employee defaults, atomic automatic refresh, mask/payload consistency, manual account/holder preservation, in-flight edits, A-B-A, stale responses, needs_review/failure, modal reread, double click, signed contract');
})().catch(error => {console.error(error); process.exitCode = 1;});
