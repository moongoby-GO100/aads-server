"""급여 도구의 불변성·차단·예상 건수·표식 롤백 검증."""
import asyncio
import copy
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from scripts.ops import acct_payroll_drafts_2026_11 as ops


class Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class Conn:
    def __init__(self):
        self.writes = []
        self.rows = []

    def transaction(self, **kw):
        return Transaction()

    async def execute(self, sql, *args):
        self.writes.append((sql, args))

    async def fetch(self, sql, *args):
        if sql.lstrip().startswith('SELECT'):
            return []
        assert "status='draft'" in sql and "statement_payload->>'source'=$1" in sql
        selected = [r for r in self.rows if r['status'] == 'draft' and r.get('source') == args[0]
                    and r.get('payroll_month') == args[1] and r.get('business_id') in args[2]
                    and not r.get('deleted_at')]
        for r in selected:
            r['deleted_at'] = 'now'
        return selected


class PayrollTests(unittest.TestCase):
    def test_flags(self):
        self.assertIn('3,200,000', ops.flags_for({'name': '이승호'}, [])[0])
        self.assertIn('3개', ops.flags_for({'name': '소창영'}, [{}, {}, {}])[0])

    def test_mismatch_has_no_statement_or_audit_writes(self):
        async def scenario():
            conn = Conn()
            args = SimpleNamespace(apply=True, rollback=False, expect_count=2)
            with patch.object(ops, 'plan', AsyncMock(return_value=({'rows': [{}]}, [{'id': 'new'}]))):
                report, code = await ops.execute(conn, args, SimpleNamespace())
            self.assertEqual(code, 3)
            self.assertEqual(report['inserted'], 0)
            self.assertTrue(all('INSERT' not in sql and 'UPDATE' not in sql for sql, _ in conn.writes))
        asyncio.run(scenario())

    def test_confirmed_immutable_and_only_owned_drafts_rollback(self):
        async def scenario():
            conn = Conn()
            conn.rows = [dict(id='v2', version=2, status='confirmed', source=ops.SOURCE),
                         dict(id='v3', version=3, status='draft', source=ops.SOURCE),
                         dict(id='other', status='draft', source='manual')]
            for row in conn.rows:
                row.update(payroll_month=ops.MONTH, business_id='biz-mia')
            original = copy.deepcopy(conn.rows[0])
            report, _ = await ops.execute(conn, SimpleNamespace(apply=False, rollback=True), SimpleNamespace())
            self.assertEqual(report['rolled_back'], 1)
            self.assertEqual(conn.rows[0], original)
            self.assertNotIn('deleted_at', conn.rows[2])
        asyncio.run(scenario())

    def test_service_confirmed_v2_creates_v3_without_changing_original(self):
        async def scenario():
            conn = Conn()
            confirmed = dict(id='v2', version=2, status='confirmed', payroll_month=ops.MONTH,
                             employee_email='e@example.test')
            original = copy.deepcopy(confirmed)
            finance = SimpleNamespace(_db_available=lambda: True,
                _run_db=lambda coro: None, _write_hr_record=lambda *a: self.fail('real write'),
                _audit_payroll=lambda *a: self.fail('real audit'), _append_employment_audit=lambda *a: self.fail('real audit'),
                _serialized_employee_write=lambda *a: None, _payroll_locked=lambda *a: None,
                payroll_defaults=lambda *a: {'wage_type': 'monthly', 'defaults': {'gross_pay': 3000000}},
                _read_hr=lambda *a: [confirmed], _row_in_business=lambda *a: True,
                _payroll_state=lambda r: r['status'], PAYROLL_LOCKED_STATUSES={'confirmed', 'paid'})
            def save(request, user, server_fields):
                self.assertEqual(request['id'], 'v2')
                result = {**request, **server_fields, 'id':'v3', 'version':3, 'status':'draft'}
                finance._write_hr_record('payroll_statements', result, user)
                return result, True
            finance._save_payroll_record = save
            async def inline(fn):
                return fn()
            fake_asyncpg = SimpleNamespace(connect=None)
            with patch.object(ops.asyncio, 'to_thread', inline), patch.dict(sys.modules, {'asyncpg': fake_asyncpg}), patch.object(ops.attendance, 'ledger', AsyncMock(return_value=[confirmed])):
                saved, _, writes = await ops.service_plan(conn, finance, {'id':'biz-mia','tenant_id':'t1'},
                                           {'id':'e1','name':'함준호','email':'e@example.test'})
            self.assertEqual(saved['version'], 3)
            self.assertEqual(writes[0]['source'], ops.SOURCE)
            self.assertEqual(confirmed, original)
            self.assertEqual(conn.writes, [])
        asyncio.run(scenario())

    def test_plan_reports_flags_undecided_and_service_blocks(self):
        async def scenario():
            business = {'id':'biz-mia', 'tenant_id':'t', 'name':'미아'}
            employees = [dict(id=str(i), name=name, email=f'e{i}@example.test', status='approved')
                         for i, name in enumerate(('이승호', '소창영', '양재혁', '정윤선', '함준호'))]
            async def ledger(conn, finance, name, biz):
                return employees if name == 'employee_join_requests' else []
            class Blocked(Exception):
                def __init__(self, code, detail):
                    self.status_code, self.detail = code, detail
            async def calculator(conn, finance, biz, employee):
                if employee['name'] == '함준호':
                    raise Blocked(409, '이미 확정된 급여명세가 있습니다')
                saved = dict(gross_pay=3000000, tax_withholding=0, insurance_deduction=0,
                             other_deduction=0, net_pay=3000000)
                return saved, {'wage_type':'monthly'}, [saved]
            finance = SimpleNamespace(employee_work_date_allowed=lambda *a: True,
                                      _contract_belongs_to=lambda *a, **kw: True)
            conn = Conn()
            with patch.dict(sys.modules, {'fastapi': SimpleNamespace(HTTPException=Blocked)}), \
                 patch.object(ops.attendance, 'businesses', AsyncMock(return_value=[business])), \
                 patch.object(ops.attendance, 'ledger', ledger):
                report, records = await ops.plan(conn, finance, calculator)
            self.assertEqual(len(report['rows']), 2)
            self.assertTrue(all(r['flags'] for r in report['rows']))
            self.assertEqual(len(report['undecided']), 2)
            self.assertEqual(report['blocked'][0]['employee_name'], '함준호')
            self.assertEqual(conn.writes, [])
            self.assertEqual(len(records), 2)
        asyncio.run(scenario())

    def test_plain_insert_has_no_update_and_requires_marker(self):
        async def scenario():
            conn = Conn()
            with self.assertRaises(RuntimeError):
                await ops.persist(conn, [{'status':'confirmed','source':ops.SOURCE}])
            row = dict(id='v3', status='draft', source=ops.SOURCE, tenant_id='t', business_id='biz-mia')
            await ops.persist(conn, [row])
            self.assertEqual(len(conn.writes), 2)
            self.assertTrue(all('UPDATE' not in sql for sql, _ in conn.writes))
        asyncio.run(scenario())


if __name__ == '__main__':
    unittest.main()
