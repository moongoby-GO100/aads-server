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
             'attendance_night_minutes', '_attendance_values', 'work_pattern_fields'}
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
                        and (len(args) < 5 or r.get('employee_name') in args[4])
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
        by_day = {r['work_date']: r for r in rows}
        self.assertEqual(sorted(by_day), [date(2026, 11, d) for d in (2, 3, 9, 16, 23, 30)])
        self.assertEqual(by_day[date(2026, 11, 3)]['worked_minutes'], 420)
        self.assertEqual(by_day[date(2026, 11, 3)]['night_minutes'], 420)
        self.assertEqual(summary['basis'], 'schedule+contract')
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

    def test_no_break_contract_is_zero_without_flag(self):
        self.contract.update(work_days='토,일', work_time='18:00-22:00', rest_time='휴게시간 없음',
            start_date='2026-11-28', daily_work_schedule='토 18:00-22:00 (휴게 없음, 실근로 4시간)\n일 18:00-22:00 (휴게 없음)')
        summary, rows, reason = self.plan()
        self.assertEqual([r['work_date'].day for r in rows], [28, 29])
        self.assertTrue(all(r['break_minutes'] == 0 and r['worked_minutes'] == 240 for r in rows))
        self.assertNotIn('flags', summary)
        self.assertIsNone(reason)

    def test_sodabin_like_two_days_from_28th(self):
        self.contract.update(work_days='토,일', work_time='18:00-22:00', rest_time='휴게시간 없음', start_date='2026-11-28')
        self.assertEqual([r['work_date'].day for r in self.plan()[1]], [28, 29])
        self.contract['start_date'] = '2026-11-29'
        self.assertEqual([r['work_date'].day for r in self.plan()[1]], [29])

    def test_supervision_phrase_is_zero_break_with_flag(self):
        self.contract.update(work_days='월,화,수,목,금', work_time='오전 11시~오후 3시',
            rest_time='근로시간 지휘·감독 대상 아님', start_date='2026-11-20')
        summary, rows, reason = self.plan()
        self.assertEqual([r['work_date'].day for r in rows], [20, 23, 24, 25, 26, 27, 30])
        self.assertTrue(all(r['break_minutes'] == 0 and r['worked_minutes'] == 240 for r in rows))
        self.assertEqual(summary['flags'], ['break_assumed_zero'])
        self.assertIsNone(reason)

    def test_clock_text_with_unparseable_break_flags_zero(self):
        self.contract.update(work_days='월', work_time='09:00~13:00', rest_time='지휘·감독 대상 아님')
        summary, rows, _ = self.plan()
        self.assertEqual(summary['flags'], ['break_assumed_zero'])
        self.assertTrue(all(r['break_minutes'] == 0 for r in rows))

    def test_no_time_at_all_is_still_skipped(self):
        self.contract.update(work_days='월', work_time='', rest_time='휴게 없음')
        summary, rows, reason = self.plan()
        self.assertEqual(rows, [])
        self.assertIn('시각 미상', reason)

    def test_partial_schedule_with_contract_fri_sat_sun(self):
        self.contract.update(work_days='금,토,일', work_time='10:00-14:00', rest_time='휴게 30분')
        summary, rows, _ = self.plan([dict(work_date=date(2026, 11, 1), start_time='10:00',
            end_time='14:00', break_minutes=30)], existing=[date(2026, 11, 1)])
        self.assertEqual(len(rows), 12)  # 2026-11 금·토·일=13일(11/1 포함), 기존 기록 1일 제외
        self.assertNotIn(date(2026, 11, 1), [r['work_date'] for r in rows])
        self.assertEqual(summary['skipped_existing'], 1)
        self.assertEqual(summary['basis'], 'schedule+contract')

    def test_schedule_off_day_is_excluded_from_contract_fill(self):
        _, rows, _ = self.plan([dict(work_date=date(2026, 11, 9), kind='off')])
        self.assertNotIn(date(2026, 11, 9), [r['work_date'] for r in rows])
        self.assertEqual(len(rows), 4)

    def test_work_pattern_is_third_basis(self):
        self.contract.update(work_days='상호 협의', work_time='', rest_time='휴게 90분')
        self.employee['work_pattern'] = dict(weekdays=[0], start_time='22:00', end_time='10:00')
        original = dict(self.contract)
        summary, rows, reason = self.plan()
        self.assertEqual([r['work_date'].day for r in rows], [2, 9, 16, 23, 30])
        self.assertTrue(all(r['worked_minutes'] == 630 and r['pattern_source'] == 'work_pattern' for r in rows))
        self.assertTrue(all(r['memo'] == ops.WORK_PATTERN_MEMO for r in rows))
        self.assertEqual(summary['basis'], 'work_pattern')
        self.assertIsNone(reason)
        self.assertEqual(self.contract, original)
        self.contract['rest_time'] = ''
        summary, rows, _ = self.plan(existing=[date(2026, 11, 2)])
        self.assertTrue(all(r['worked_minutes'] == 720 and r['break_minutes'] == 0 for r in rows))
        self.assertEqual((summary['flags'], summary['skipped_existing']), (['break_assumed_zero'], 1))

    def test_work_pattern_never_outranks_schedule_or_contract(self):
        self.employee['work_pattern'] = dict(weekdays=[6], start_time='01:00', end_time='02:00')
        summary, rows, _ = self.plan()
        self.assertEqual(summary['basis'], 'contract')
        self.assertTrue(all(r['memo'] == ops.MEMO and 'pattern_source' not in r for r in rows))
        self.contract['work_days'] = '상호 협의'
        summary, rows, _ = self.plan([dict(work_date=date(2026, 11, 3), start_time='09:00',
                                           end_time='18:00', break_minutes=60)])
        self.assertEqual([(r['work_date'].day, r['worked_minutes']) for r in rows], [(3, 480)])
        self.assertEqual(summary['basis'], 'schedule')

    def test_roster_without_contract_weekdays_is_presumed(self):
        # 근태설정으로 근무표를 만든 프리랜서: 계약 근무요일이 없어도 근무표 날짜·시각이 기준이다.
        self.contract.update(work_days='상호 협의', work_time='', rest_time='')
        roster = [dict(work_date=date(2026, 11, d), start_time='22:00', end_time='10:00', break_minutes=90)
                  for d in (4, 11)]
        for setting in (None, dict(weekdays=[0], start_time='09:00', end_time='09:00')):
            self.employee['work_pattern'] = setting
            summary, rows, reason = self.plan(roster)
            self.assertEqual([(r['work_date'].day, r['worked_minutes']) for r in rows], [(4, 630), (11, 630)])
            self.assertEqual((summary['basis'], reason), ('schedule', None))
            self.assertNotIn('skipped_reason', summary)

    def test_work_pattern_fields_are_merged_with_contract(self):
        self.contract.update(work_days='월', work_time='', rest_time='휴게 60분')
        self.employee['work_pattern'] = dict(weekdays=[6], start_time='09:00', end_time='18:00')
        summary, rows, _ = self.plan()  # 요일은 계약, 시각은 근태설정
        self.assertEqual([r['work_date'].day for r in rows], [2, 9, 16, 23, 30])
        self.assertEqual(summary['basis'], 'work_pattern')
        self.assertTrue(all(r['worked_minutes'] == 480 for r in rows))
        self.contract.update(work_days='상호 협의', work_time='13:00~17:00', rest_time='휴게 30분')
        self.employee['work_pattern'] = dict(weekdays=[0], start_time='', end_time='')
        _, rows, _ = self.plan()  # 요일은 근태설정, 시각은 계약
        self.assertEqual([r['work_date'].day for r in rows], [2, 9, 16, 23, 30])
        self.assertTrue(all(r['worked_minutes'] == 210 for r in rows))
        self.contract['work_time'] = ''
        self.assertIn('시각 미상', self.plan()[2])

    def test_work_pattern_start_equals_end_is_reported(self):
        self.contract.update(work_days='상호 협의', work_time='', rest_time='')
        self.employee['work_pattern'] = dict(weekdays=[0], start_time='09:00', end_time='09:00')
        summary, rows, reason = self.plan()
        self.assertEqual(rows, [])
        self.assertEqual(summary['skipped_reason'], 'work_pattern_start_equals_end')
        self.assertIn('시작·종료 시각이 같아', reason)

        async def scenario():
            self.contract['contract_type'] = 'part_time'
            self.finance.EMPLOYMENT_SOURCE_CONTRACT_TYPES = {'part_time'}
            self.finance._contract_apply_day = lambda c: date(2026, 11, 1)
            self.finance._contract_belongs_to = lambda c, **kw: True
            self.finance._db_row_to_record = lambda name, r: r
            conn = FakeConnection()

            async def fetch(sql, *args):
                if 'FROM yeoljeong_businesses' in sql:
                    return [dict(id=b, tenant_id='fixture', name=b) for b in ops.BUSINESSES]
                if 'FROM yeoljeong_employee_join_requests' in sql:
                    return [self.employee] if args[0] == 'biz-mia' else []
                if 'FROM yeoljeong_contracts' in sql:
                    return [self.contract] if args[0] == 'biz-mia' else []
                return []
            conn.fetch = fetch
            report, _ = await ops.execute(conn, SimpleNamespace(apply=False, rollback=False, expect_total=None),
                                          self.api, self.finance)
            self.assertEqual(report['total'], 0)
            self.assertEqual(report['excluded'][0]['skipped_reason'], 'work_pattern_start_equals_end')
        asyncio.run(scenario())

    def test_employee_filter_and_scoped_rollback(self):
        self.assertEqual(ops.employee_names(SimpleNamespace(employees=' 김기훈, 소다빈 ,')), {'김기훈', '소다빈'})
        self.assertEqual(ops.employee_names(SimpleNamespace()), set())
        parsed = ops.parser().parse_args(['--dry-run', '--employees', '김기훈,소다빈'])
        self.assertEqual(parsed.employees, '김기훈,소다빈')

        async def scenario():
            conn = FakeConnection()
            self.contract['contract_type'] = 'part_time'
            self.finance.EMPLOYMENT_SOURCE_CONTRACT_TYPES = {'part_time'}
            self.finance._contract_apply_day = lambda c: date(2026, 11, 1)
            self.finance._contract_belongs_to = lambda c, **kw: True
            self.finance._db_row_to_record = lambda name, r: r
            original = conn.fetch

            async def fetch(sql, *args):
                if 'FROM yeoljeong_businesses' in sql:
                    return [dict(id=b, tenant_id='fixture', name=b) for b in ops.BUSINESSES]
                if 'FROM yeoljeong_employee_join_requests' in sql:
                    return [self.employee] if args[0] == 'biz-mia' else []
                if 'FROM yeoljeong_contracts' in sql:
                    return [self.contract] if args[0] == 'biz-mia' else []
                if 'FROM yeoljeong_work_schedules' in sql or 'FROM yeoljeong_attendance_records' in sql:
                    return []
                return await original(sql, *args)
            conn.fetch = fetch
            args = SimpleNamespace(apply=False, rollback=False, expect_total=None, employees='다른사람')
            report, _ = await ops.execute(conn, args, self.api, self.finance)
            self.assertEqual((report['total'], report['by_employee'], report['excluded']), (0, [], []))
            args.employees = '김기훈'
            self.assertEqual((await ops.execute(conn, args, self.api, self.finance))[0]['total'], 5)
            conn.rows += [dict(id='a', business_id='biz-mia', employee_name='김기훈', employee_email='k',
                               work_date=date(2026, 11, 2), source=ops.SOURCE, deleted_at=None),
                          dict(id='b', business_id='biz-mia', employee_name='소다빈', employee_email='s',
                               work_date=date(2026, 11, 2), source=ops.SOURCE, deleted_at=None)]
            import sys
            with patch.dict(sys.modules, {'app.services.obys_attendance_month_close': SimpleNamespace(lock=AsyncMock())}):
                args.rollback = True
                self.assertEqual((await ops.execute(conn, args, self.api, self.finance))[0]['rolled_back'], 1)
            self.assertEqual([r['deleted_at'] for r in conn.rows], ['now', None])
        asyncio.run(scenario())


if __name__ == '__main__':
    unittest.main()
