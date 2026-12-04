"""급여 상세 공제 분리와 직원별 목록 공제 금액을 실제 렌더러로 검증한다."""
from pathlib import Path
from tempfile import TemporaryDirectory



SCENARIO = r'''
const deductionItems=[
 {code:'income_tax',label:'소득세',amount:100000},
 {code:'local_income_tax',label:'주민세',amount:10000},
 {code:'national_pension',label:'국민연금',amount:150000},
 {code:'health_insurance',label:'건강보험',amount:100000},
 {code:'long_term_care',label:'장기요양보험',amount:15550},
 {code:'employment_insurance',label:'고용보험',amount:36000}
];
const raw=configs.payroll.data[0].__live.raw;
Object.assign(raw,{total_deductions:null,employment_tax_type:'four_insurance',statement_payload:{deduction_items:deductionItems,totals:{total_deductions:411550}}});
state.payrollDetailKey='record:p1';
renderPeopleV41(configs.payroll);
const detail=()=>page.innerHTML.split('급여명세 상세')[1].split('id="payrollBasis"')[0];
for(const label of ['소득세','지방소득세','국민연금','건강보험','장기요양보험','고용보험','공제 합계'])assert(detail().includes(label),label);
assert(!detail().includes('원천세'));
assert(detail().includes('411,550원'));
assert(page.innerHTML.includes('<th class="c-gross num">총지급</th><th class="c-deduction num">공제</th><th class="c-net num">실수령</th>'));
assert(page.innerHTML.includes('<td class="c-deduction num">411,550원</td>'));
assert(page.innerHTML.includes('<td class="c-deduction num">-</td>'));
console.log('PASS (a) 4대보험 상세 6항목·공제 합계');
console.log('PASS (d) 목록 공제 411,550원·명세 없음 -');
// 프리랜서는 세금 명칭을 바꾸고 0원 보험 항목도 숨긴다.
raw.employment_tax_type='freelancer_33';
raw.statement_payload=JSON.stringify({deduction_items:deductionItems.map(i=>({...i,amount:i.code.includes('tax')?i.amount:0})),totals:{total_deductions:110000}});
renderPeopleV41(configs.payroll);
assert(detail().includes('사업소득세')&&detail().includes('지방소득세'));
for(const label of ['국민연금','건강보험','장기요양보험','고용보험','원천세'])assert(!detail().includes(label),label);
console.log('PASS (b) freelancer_33 사업소득세·지방소득세 / 보험 숨김');
// 과거 명세는 합계만 보존하고 세금이나 보험을 추정 분할하지 않는다.
raw.statement_payload={};
Object.assign(raw,{tax_withholding:110000,insurance_deduction:301550,other_deduction:100,total_deductions:null});
renderPeopleV41(configs.payroll);
assert(detail().includes('항목 분리 정보 없음'));
assert(detail().includes('원천세')&&detail().includes('110,000원')&&detail().includes('301,550원'));
assert(!detail().includes('사업소득세')&&!detail().includes('국민연금'));
assert(page.innerHTML.includes('<td class="c-deduction num">411,650원</td>'));
console.log('PASS (c) 과거 명세 합계 유지·항목 분리 정보 없음');
raw.employment_tax_type='four_insurance';
raw.statement_payload={deduction_items:[...deductionItems.slice(0,2),{code:'other',label:'식대 <정산>',amount:1200},{code:'prev_month_overpay_recovery',label:'전월 초과지급분 회수',amount:500}],totals:{total_deductions:111700}};
const before=JSON.stringify(raw);
renderPeopleV41(configs.payroll);
for(const label of ['국민연금','건강보험','장기요양보험','고용보험'])assert(detail().includes(label),label);
assert.equal((detail().match(/<b>0원<\/b>/g)||[]).length,4);
assert(detail().includes('식대 &lt;정산&gt;')&&detail().includes('전월 초과지급분 회수'));
assert.equal(before,JSON.stringify(raw),'표시 과정에서 명세 변경 금지');
console.log('PASS 추가: 보험 0원·기타/정산 label·HTML escaping·원본 불변');

const deductionCell=(value)=>'<td class="c-deduction num">'+value+'</td>';
const detailTotal=(value)=>'<small>공제 합계</small><b>'+value+'</b>';
const summary=()=>page.innerHTML.split('id="payrollSummary"')[1].split('</section>')[0];
raw.statement_payload={};
Object.assign(raw,{tax_withholding:null,insurance_deduction:null,other_deduction:null});
renderPeopleV41(configs.payroll);
assert(detail().includes(detailTotal('-')));
assert.equal(page.innerHTML.split(deductionCell('-')).length-1,2);
assert(summary().includes('<small>공제 합계</small><strong>300,000원</strong><span>공제 정보 없음 1건</span>'));
assert(payrollSummaryHtmlV41([configs.payroll.data[0]],'2026-11').includes('<small>공제 합계</small><strong>-</strong><span>공제 정보 없음 1건</span>'));
console.log("PASS (e) 세 공제 필드 null → '-' · 상단 합계 공제 정보 없음 1건");

Object.assign(raw,{tax_withholding:110000,insurance_deduction:null,other_deduction:0});
renderPeopleV41(configs.payroll);
assert(detail().includes(detailTotal('-')));
assert.equal(page.innerHTML.split(deductionCell('-')).length-1,2);
assert(summary().includes('<small>공제 합계</small><strong>300,000원</strong><span>공제 정보 없음 1건</span>'));
for(const invalid of ['', '  ', false, [], '잘못된 금액']){
  const fields={...raw,insurance_deduction:invalid};
  assert.equal(payrollDeductionTotalV41(fields),null);
  assert.equal(payrollDeductionTotalV41({...fields,total_deductions:invalid,totals:{total_deductions:0}}),0);
}
console.log("PASS (f) 세금 110000·보험 null·기타 0 → '-' · 상단 합계 제외");

raw.total_deductions=0;
renderPeopleV41(configs.payroll);
assert(detail().includes(detailTotal('0원')));
assert(page.innerHTML.includes(deductionCell('0원')));
assert(!summary().includes('공제 정보 없음'));
console.log("PASS (g) 명시 total_deductions=0 → '0원'");
'''


def test_payroll_deduction_breakdown_and_list():
    import subprocess
    import sys

    result = subprocess.run([sys.executable, str(Path(__file__).resolve())],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    for scenario in 'abcdefg':
        assert f'PASS ({scenario})' in result.stdout


if __name__ == '__main__':
    # pytest 미설치 환경에서도 동일한 node 렌더러 검증을 직접 실행한다.
    import ast
    import subprocess

    harness_path = Path(__file__).with_name('test_obys_payroll_list_ux.py')
    constants = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in ast.parse(harness_path.read_text()).body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in ('PRELUDE', 'PREFIXES', 'TAIL')
    }
    source = (Path(__file__).resolve().parents[2] / 'app/static/apps/obys/admin.html').read_text()
    functions = []
    for prefix in constants['PREFIXES']:
        line = next(line for line in source.splitlines() if line.strip().startswith(prefix))
        if line.endswith('{'):
            start = source.index(line)
            end = source.index('\n    }', start) + len('\n    }')
            line = source[start:end]
        functions.append(line)
    renderer = 'function renderPeopleV41(c){' + source.split('function renderPeopleV41(c){', 1)[1].split('function renderPageV41(){', 1)[0]
    script = constants['PRELUDE'] + '\n'.join(functions) + '\n' + renderer + constants['TAIL'] + SCENARIO
    with TemporaryDirectory() as temp:
        target = Path(temp) / 'payroll-deduction-breakdown.cjs'
        target.write_text(script)
        raise SystemExit(subprocess.run(['node', str(target)], timeout=30).returncode)
