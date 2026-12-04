"""급여 목록과 명세 탭의 지급 항목 표시를 실제 Node 렌더러로 검증한다."""

import json

import pytest

from tests.unit.test_obys_payroll_list_ux import _run


WORKER_ITEMS = [
    {"code": "base", "label": "기본급", "amount": 3_000_000},
    {"code": "meal", "label": "식대", "amount": 200_000},
    {"code": "weekly_holiday", "label": "주휴수당", "amount": 120_000, "calc_note": "4주 × 30,000원"},
]
WORKER_SUMMARY = {"기본급": "3,000,000원", "수당": "120,000원", "비과세 식대": "200,000원"}
SETTLEMENT_ITEMS = [
    {"code": "prior_month_topup", "label": "전월 정산", "amount": 90_000},
    {"code": "prior_month_unpaid_pay", "label": "전월 미지급분", "amount": 80_000},
    {"code": "held_release", "label": "보류금 지급", "amount": 70_000},
    {"code": "other", "source": "settlement", "amount": 60_000},
    {"code": "other", "settlement_of_root_id": "original", "amount": 50_000},
    {"code": "other", "settlement_of_statement_id": "legacy", "amount": 40_000},
]


@pytest.mark.parametrize(
    "raw, list_amounts, detail_amounts, item_cells",
    [
        pytest.param(
            {"employment_tax_type": "four_insurance", "pay_items": WORKER_ITEMS},
            ["3,000,000원", "120,000원"], WORKER_SUMMARY,
            ["주휴수당", "120,000원", "4주 × 30,000원"], id="a-worker",
        ),
        pytest.param(
            {"employment_tax_type": "freelancer_33", "pay_items": [
                {"code": "other", "label": "용역비", "amount": 546_000},
            ]},
            ["용역비 546,000원", "해당 없음"], {"용역비": "546,000원"}, [], id="b-freelancer",
        ),
        pytest.param(
            {"statement_payload": {"employment_tax_type": "freelancer_33", "pay_items": [
                {"code": "other", "label": "용역비", "amount": 3_000_000},
                {"code": "other", "label": "추가 지급(대표 지시)", "amount": 100_000},
                *SETTLEMENT_ITEMS,
            ]}},
            ["용역비 3,100,000원", "해당 없음"], {"용역비": "3,100,000원"},
            ["추가 지급(대표 지시)", "전월 정산", "90,000원"], id="c-freelancer-multiple",
        ),
        pytest.param(
            {}, ["-", "-"], {"기본급": "-", "수당": "-", "비과세 식대": "-"}, [], id="d-no-items",
        ),
        pytest.param(
            {"statement_payload": json.dumps({"pay_items": WORKER_ITEMS + SETTLEMENT_ITEMS})},
            ["3,000,000원", "120,000원"], WORKER_SUMMARY, [], id="e-json-payload",
        ),
        pytest.param(
            {"base_salary": 2_000_000, "allowance": "0", "pay_items": WORKER_ITEMS},
            ["2,000,000원", "0원"], {**WORKER_SUMMARY, "기본급": "2,000,000원", "수당": "0원"},
            [], id="f-legacy-overrides",
        ),
        pytest.param(
            {"pay_items": WORKER_ITEMS + [{"code": "other", "label": "<추가>", "amount": True, "calc_note": "<근거>"}]},
            ["3,000,000원", "-"], {**WORKER_SUMMARY, "수당": "-"},
            ["&lt;추가&gt;", "&lt;근거&gt;", "-"], id="invalid-amount-and-escaped-text",
        ),
    ],
)
def test_pay_items_in_list_and_statement(tmp_path, raw, list_amounts, detail_amounts, item_cells):
    scenario = json.dumps({
        "raw": raw, "listAmounts": list_amounts, "detailAmounts": detail_amounts, "itemCells": item_cells,
    })
    _run(f"const scenario = {scenario};\n" + r"""
const row = mk('p1', {...scenario.raw, status:'confirmed'}, '시험 직원');
configs.payroll.data = [row];
state.payrollDetailKey = 'record:p1';
state.payrollDetailTab = 'statement';
renderPeopleV41(configs.payroll);

const list = page.innerHTML.split('data-row-person="record:p1"')[1].split('</tr>')[0];
const cell = name => list.match(new RegExp('<td class="c-' + name + ' num"[^>]*>([^<]*)</td>'))?.[1];
assert.deepEqual([cell('base'), cell('allowance')], scenario.listAmounts);

const detail = page.innerHTML.split('급여명세 상세')[1].split('id="payrollBasis"')[0];
const summary = Object.fromEntries([...detail.matchAll(/<small>([^<]*)<\/small><b>([^<]*)<\/b>/g)]
  .map(([, label, value]) => [label, value]));
for (const [label, value] of Object.entries(scenario.detailAmounts)) assert.equal(summary[label], value, label);
if (Object.hasOwn(scenario.detailAmounts, '용역비')) {
  assert.equal(payrollPayBreakdownV41(scenario.raw).base, '해당 없음');
  for (const label of ['기본급', '수당', '비과세 식대']) assert(!Object.hasOwn(summary, label), label);
}
assert(!list.includes('비과세 식대'));
if (!scenario.raw.pay_items && !scenario.raw.statement_payload) assert(!detail.includes('<h3>지급 항목</h3>'));
if (scenario.itemCells.length) {
  const items = detail.split('<h3>지급 항목</h3>')[1];
  for (const text of scenario.itemCells) assert(items.includes('>' + text + '</td>'), text);
}
""", tmp_path)
