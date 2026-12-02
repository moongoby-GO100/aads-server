"""외부 패키지/DB 없이 기존 순수 함수와 운영 스크립트를 검증한다."""
import ast
import asyncio
import re
import unittest
from datetime import date, time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from scripts.ops import acct_presumed_attendance_2026_11 as ops

ROOT = Path(__file__).resolve().parents[2]


def helpers():
    names = {'contract_schedule_pattern', 'contract_schedule_suggestion', '_contract_clock_range',
             '_contract_break_minutes', '_contract_period', 'attendance_worked_minutes',
             'attendance_night_minutes', '_attendance_values'}
    tree = ast.parse((ROOT / 'app/api/obys_workspaces.py').read_text())
    namespace = dict(re=re, date=date, time=time, Any=object, AttendanceRecordIn=object,
        HTTPException=ValueError, _NIGHT_WINDOWS=((0, 360), (1320, 1800), (2760, 3240)),
        _ATTENDANCE_DATE=re.compile(r'^\d{4}-\d{2}-\d{2}$'),
        _ATTENDANCE_TIME=re.compile(r'^(?:[01]\d|2[0-3]):[0-5]\d$'),
        ATTENDANCE_STATUSES={'pending', 'approved', 'rejected'},
        _CONTRACT_CLOCK=re.compile(r'([0-2]\d:[0-5]\d)\s*[-~–]\s*(?:익일\s*)?([0-2]\d:[0-5]\d)'),
        _CONTRACT_WEEKDAYS='월화수목금토일', CONTRACT_SCHEDULE_FIELDS=('근무요일','출근시각','퇴근시각','휴게시간','계약기간'))
    exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names],
                            type_ignores=[]), str(ROOT / 'app/api/obys_workspaces.py'), 'exec'), namespace)
    api = SimpleNamespace(**{k: v for k, v in namespace.items() if k in names})
    api.AttendanceRecordIn = lambda **kw: SimpleNamespace(**kw)
    api._attendance_audit = AsyncMock()
    api._recompute_attendance_week = AsyncMock()
    api.assert_month_open = AsyncMock()
    tree = ast.parse((ROOT / 'app/services/yeoljeong_finance_service.py').read_text())
    namespace = dict(date=date, Any=object)
    exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n, ast.FunctionDef)
        and n.name == 'employee_work_date_allowed'], type_ignores=[]), '<existing retirement rule>', 'exec'), namespace)
    finance = SimpleNamespace(employee_work_date_allowed=namespace['employee_work_date_allowed'],
        _employment_terms_from_contract=lambda c: c,
        _payroll_defaults_from_employment=lambda d: {'hourly_wage': d['employment'].get('wage', 0)})
    return api, finance


class Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeConnection:
    def __init__(self):
        self.rows = []
        self.writes = []
        self.transactions = []

    def transaction(self, **kw):
        self.transactions.append(kw)
        return Transaction()

    async def execute(self, sql, *args):
        self.writes.append((sql, args))
        return 'OK'

    async def fetchrow(self, sql, *args):
        row = dict(id=str(len(self.rows)), business_id=args[0], employee_email=args[1],
                   work_date=args[5], source=args[11], deleted_at=None)
        self.rows.append(row)
        return row

    async def fetch(self, sql, *args):
        if sql.lstrip().startswith('UPDATE'):
            self.writes.append((sql, args))
            selected = [r for r in self.rows if r['source'] == args[0] and not r.get('deleted_at')
                        and r['business_id'] in args[1] and args[2] <= r['work_date'] <= args[3]]
            for r in selected:
                r['deleted_at'] = 'now'
            return selected
        raise AssertionError(sql)


class AttendanceTests(unittest.TestCase):
    def setUp(self):
        self.api, self.finance = helpers()
        self.business = dict(id='biz-mia', name='미아')
        self.employee = dict(id='e1', name='김기훈', email='kim@example.test', status='approved')
        self.contract = dict(id='c1', employee_name='김기훈', status='requested', work_days='월',
            work_time='09:00~18:00', rest_time='60분', start_date='2026-11-01', end_date='', wage=12000)

    def plan(self, schedules=(), existing=()):
        return ops.plan_employee(self.api, self.finance, self.business, self.employee,
                                 self.contract, list(schedules), set(existing))

    def test_schedule_dates_override_contract_weekdays_and_night_minutes(self):
        summary, rows, _ = self.plan([dict(work_date=date(2026, 11, 3), start_time='22:00',
                                         end_time='06:00', break_minutes=60)])
        self.assertEqual([r['work_date'] for r in rows], [date(2026, 11, 3)])
        self.assertEqual(rows[0]['worked_minutes'], 420)
        self.assertEqual(rows[0]['night_minutes'], 420)
        self.assertEqual(summary['basis'], 'schedule')
        self.assertEqual(summary['contract_status'], 'requested')

    def test_contract_weekdays_existing_rejected_is_still_skipped(self):
        summary, rows, _ = self.plan(existing=[date(2026, 11, 2)])
        self.assertEqual(summary['skipped_existing'], 1)
        self.assertEqual([r['work_date'].day for r in rows], [9, 16, 23, 30])

    def test_contract_and_retirement_period(self):
        self.contract.update(start_date='2026-11-08', end_date='2026-11-24')
        self.employee.update(employment_status='separated', last_work_date='2026-11-16')
        self.assertEqual([r['work_date'].day for r in self.plan()[1]], [9, 16])

    def test_exclusions_and_no_fixed_days_and_unknown_time(self):
        for name in ops.EXCLUDED:
            self.employee['name'] = name
            self.assertFalse(self.plan()[1])
            self.assertTrue(self.plan()[2])
        self.employee['name'] = '김기훈'
        self.contract['work_days'] = '상호 협의'
        self.assertFalse(self.plan()[1])
        self.contract['work_days'] = '월'
        self.assertIn('시각 미상', self.plan([dict(work_date=date(2026,11,2), start_time=None,
                                              end_time=None, break_minutes=0)])[2])

    def test_full_planning_dry_run_and_repeat_apply(self):
        async def scenario():
            conn = FakeConnection()
            original_fetch = conn.fetch
            self.contract['contract_type'] = 'part_time'
            self.finance.EMPLOYMENT_SOURCE_CONTRACT_TYPES = {'part_time'}
            self.finance._contract_apply_day = lambda c: date(2026, 11, 1)
            self.finance._contract_belongs_to = lambda c, **kw: True
            self.finance._db_row_to_record = lambda name, r: r

            async def fetch(sql, *args):
                if 'FROM yeoljeong_businesses' in sql:
                    return [dict(id=b, tenant_id='fixture', name=b) for b in ops.BUSINESSES]
                if 'FROM yeoljeong_employee_join_requests' in sql:
                    return [self.employee] if args[0] == 'biz-mia' else []
                if 'FROM yeoljeong_contracts' in sql:
                    return [self.contract] if args[0] == 'biz-mia' else []
                if 'FROM yeoljeong_work_schedules' in sql:
                    return []
                if 'FROM yeoljeong_attendance_records' in sql:
                    self.assertNotIn('status=', sql)
                    return [r for r in conn.rows if r['business_id'] == args[0] and not r.get('deleted_at')]
                return await original_fetch(sql, *args)
            conn.fetch = fetch
            args = SimpleNamespace(apply=False, rollback=False, expect_total=None)
            report, code = await ops.execute(conn, args, self.api, self.finance)
            self.assertEqual((report['total'], code), (5, 0))
            self.assertEqual(conn.writes, [])
            self.assertTrue(conn.transactions[-1]['readonly'])
            import sys
            with patch.dict(sys.modules, {'app.services.obys_attendance_month_close': SimpleNamespace(lock=AsyncMock())}):
                args.apply, args.expect_total = True, 5
                self.assertEqual((await ops.execute(conn, args, self.api, self.finance))[0]['inserted'], 5)
                args.expect_total = 0
                self.assertEqual((await ops.execute(conn, args, self.api, self.finance))[0]['inserted'], 0)
            self.assertEqual(len(conn.rows), 5)
        asyncio.run(scenario())

    def test_apply_mismatch_idempotence_and_rollback_scope(self):
        async def scenario():
            conn = FakeConnection()
            business, value = self.business, self.plan()[1][0]

            async def planner(*args):
                records = [] if any(not r.get('deleted_at') for r in conn.rows) else [(business, value)]
                return dict(total=len(records), by_employee=[], excluded=[]), records

            args = SimpleNamespace(apply=True, rollback=False, expect_total=2)
            # External advisory lock helper is replaced only at the import boundary.
            import sys
            fake_lock = SimpleNamespace(lock=AsyncMock())
            with patch.dict(sys.modules, {'app.services.obys_attendance_month_close': fake_lock}), patch.object(ops, 'plan', planner):
                result, code = await ops.execute(conn, args, self.api, self.finance)
                self.assertEqual(code, 3)
                self.assertEqual(result['inserted'], 0)
                self.assertEqual(conn.rows, [])
                self.api._attendance_audit.assert_not_awaited()
                args.expect_total = 1
                self.assertEqual((await ops.execute(conn, args, self.api, self.finance))[0]['inserted'], 1)
                args.expect_total = 0
                self.assertEqual((await ops.execute(conn, args, self.api, self.finance))[0]['inserted'], 0)
                conn.rows.append(dict(id='real', business_id=business['id'], employee_email='kim@example.test',
                    work_date=date(2026,11,2), source='manual', deleted_at=None))
                args.apply, args.rollback = False, True
                self.assertEqual((await ops.execute(conn, args, self.api, self.finance))[0]['rolled_back'], 1)
                self.assertIsNone(conn.rows[-1]['deleted_at'])
        asyncio.run(scenario())


if __name__ == '__main__':
    unittest.main()
