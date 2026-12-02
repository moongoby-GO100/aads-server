"""11월 출근 간주 도구. 운영 실행은 CTO 전용이며 기본은 읽기 전용이다."""
import sys
sys.path.insert(0, '/app')

import argparse
import asyncio
import json
from datetime import date, timedelta

BUSINESSES = ('biz-junghwa', 'biz-sungshin', 'biz-mia')
FIRST, LAST = date(2026, 11, 1), date(2026, 11, 30)
SOURCE = 'ceo_presumed_2026-11'
ACTOR = 'system:cto-acc75e55'
MEMO = '대표 지시(2026-12-02) 근태 없는 직원 출근 간주 — 승인 카드 2026-12-03'
EXCLUDED = {'양재혁': '일정 협의형 회차 프리랜서', '정윤선': '시간 미정'}


def dependencies():
    from app.api import obys_workspaces as api
    from app.services import yeoljeong_finance_service as finance
    return api, finance


def parser(payroll=False):
    p = argparse.ArgumentParser(description=__doc__)
    modes = p.add_mutually_exclusive_group()
    modes.add_argument('--dry-run', action='store_true')
    modes.add_argument('--apply', action='store_true')
    modes.add_argument('--rollback', action='store_true')
    p.add_argument('--expect-count' if payroll else '--expect-total', type=int)
    p.add_argument('--confirm-rollback', action='store_true')
    return p


def validate(p, args, payroll=False):
    expected = args.expect_count if payroll else args.expect_total
    if args.apply and (expected is None or expected < 0):
        p.error('--apply에는 음수가 아닌 예상 건수가 필요합니다')
    if args.rollback and not args.confirm_rollback:
        p.error('--rollback에는 --confirm-rollback이 필요합니다')


async def businesses(conn):
    rows = await conn.fetch('''SELECT id,tenant_id,name FROM yeoljeong_businesses
        WHERE id=ANY($1::text[]) AND deleted_at IS NULL ORDER BY id''', list(BUSINESSES))
    if {r['id'] for r in rows} != set(BUSINESSES):
        raise RuntimeError('대상 사업자 3개의 테넌트를 모두 확인하지 못했습니다')
    return [dict(r) for r in rows]


async def ledger(conn, finance, name, business):
    table = {'contracts': 'yeoljeong_contracts', 'employee_join_requests': 'yeoljeong_employee_join_requests',
             'payroll_statements': 'yeoljeong_payroll_statements'}[name]
    rows = await conn.fetch(f'''SELECT * FROM {table} WHERE business_id=$1
        AND tenant_id=$2::uuid AND deleted_at IS NULL ORDER BY updated_at DESC NULLS LAST, id DESC''',
        business['id'], business['tenant_id'])
    return [finance._db_row_to_record(name, r) for r in rows]


def plan_employee(api, finance, business, employee, contract, schedules, existing):
    name = employee.get('name') or contract.get('employee_name') or ''
    if name in EXCLUDED:
        return None, [], EXCLUDED[name]
    terms = {**contract, **finance._employment_terms_from_contract(contract)}
    suggested, _, _ = api.contract_schedule_suggestion(terms, api.contract_schedule_pattern(terms))
    if not suggested['workdays']:
        return None, [], '계약에 고정 근무일 없음(패턴 해석 불가)'
    try:
        start = max(FIRST, date.fromisoformat(str(terms.get('start_date') or '')[:10]))
        end = min(LAST, date.fromisoformat(str(terms.get('end_date') or LAST)[:10]))
    except ValueError:
        return None, [], '계약 기간 해석 불가'
    basis = 'schedule' if schedules else 'contract'
    candidates = schedules if schedules else [dict(work_date=FIRST + timedelta(days=i),
        **suggested['weekdays'].get((FIRST + timedelta(days=i)).weekday(), {}))
        for i in range(30) if (FIRST + timedelta(days=i)).weekday() in suggested['workdays']]
    email = str(employee.get('email') or contract.get('employee_email') or '').lower()
    rate = finance._payroll_defaults_from_employment({'contract_id': contract['id'], 'employment': terms}).get('hourly_wage') or 0
    values, skipped, missing = [], 0, 0
    for item in candidates:
        if item.get('kind', 'work') != 'work':
            continue
        day = date.fromisoformat(str(item['work_date'])[:10])
        if not start <= day <= end or not finance.employee_work_date_allowed(employee, day):
            continue
        if day in existing:
            skipped += 1
            continue
        if any(item.get(k) is None for k in ('start_time', 'end_time', 'break_minutes')):
            missing += 1
            continue
        payload = api.AttendanceRecordIn(employee_name=name, employee_email=email,
            branch=contract.get('branch') or employee.get('branch') or business.get('name') or '',
            work_date=day.isoformat(), start_at=str(item['start_time'])[:5], end_at=str(item['end_time'])[:5],
            break_minutes=item['break_minutes'], hourly_wage=rate, status='pending', memo=MEMO)
        values.append(api._attendance_values(business['id'], payload))
    dates = sorted(v['work_date'].isoformat() for v in values)
    local, _, domain = email.partition('@')
    summary = dict(business_id=business['id'], branch=contract.get('branch') or business.get('name'),
        employee_name=name, employee_email_masked=f'{local[:1]}***@{domain}', basis=basis,
        contract_status=contract.get('status'), dates_count=len(values), skipped_existing=skipped,
        first_date=dates[0] if dates else None, last_date=dates[-1] if dates else None)
    return summary, values, f'시각 미상 {missing}일 제외' if missing else None


async def plan(conn, api, finance):
    report, records = dict(total=0, by_employee=[], excluded=[]), []
    for business in await businesses(conn):
        employees = await ledger(conn, finance, 'employee_join_requests', business)
        contracts = await ledger(conn, finance, 'contracts', business)
        schedules = await conn.fetch('''SELECT * FROM yeoljeong_work_schedules WHERE business_id=$1
            AND deleted_at IS NULL AND work_date BETWEEN $2 AND $3''', business['id'], FIRST, LAST)
        attendance = await conn.fetch('''SELECT employee_email,work_date FROM yeoljeong_attendance_records
            WHERE business_id=$1 AND deleted_at IS NULL AND work_date BETWEEN $2 AND $3''', business['id'], FIRST, LAST)
        for employee in employees:
            if employee.get('status') != 'approved':
                continue
            email = str(employee.get('email') or '').lower()
            matches = [c for c in contracts if c.get('contract_type') in finance.EMPLOYMENT_SOURCE_CONTRACT_TYPES
                and c.get('status') in ('signed', 'requested')
                and finance._contract_belongs_to(c, employee_email=email,
                employee_request_id=str(employee.get('id') or ''))]
            # Keep requested revisions; do not let signing status outrank a newer revision.
            if not matches:
                report['excluded'].append(dict(name=employee.get('name'), reason='계약 없음'))
                continue
            contract = max(matches, key=lambda c: (finance._contract_apply_day(c),
                str(c.get('updated_at') or ''), str(c.get('id') or '')))
            summary, values, reason = plan_employee(api, finance, business, employee, contract,
                [dict(s) for s in schedules if str(s['employee_email']).lower() == email],
                {r['work_date'] for r in attendance if str(r['employee_email']).lower() == email})
            if summary:
                report['by_employee'].append(summary)
            if reason:
                report['excluded'].append(dict(name=employee.get('name'), reason=reason))
            records.extend((business, v) for v in values)
    report['total'] = len(records)
    return report, records


async def insert(conn, api, business, v):
    row = await conn.fetchrow('''INSERT INTO yeoljeong_attendance_records
        (business_id,employee_email,employee_email_masked,employee_name,branch,work_date,
         start_at,end_at,break_minutes,worked_minutes,hourly_wage,source,status,memo,created_by,night_minutes)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16)
        ON CONFLICT (employee_email,business_id,work_date,start_at) DO UPDATE SET
         end_at=EXCLUDED.end_at,break_minutes=EXCLUDED.break_minutes,worked_minutes=EXCLUDED.worked_minutes,
         night_minutes=EXCLUDED.night_minutes,hourly_wage=EXCLUDED.hourly_wage,source=EXCLUDED.source,
         status=EXCLUDED.status,memo=EXCLUDED.memo,created_by=EXCLUDED.created_by,
         confirmed_by='',confirmed_at=NULL,updated_at=now(),deleted_at=NULL
        WHERE yeoljeong_attendance_records.deleted_at IS NOT NULL RETURNING id''',
        business['id'], *[v[k] for k in ('employee_email','employee_email_masked','employee_name','branch',
        'work_date','start_at','end_at','break_minutes','worked_minutes','hourly_wage')], SOURCE,
        v['status'], v['memo'], ACTOR, v['night_minutes'])
    if not row:
        raise RuntimeError('근태 동시 변경 감지 — 전체 취소')
    await api._attendance_audit(conn, business['id'], {'email': ACTOR}, 'attendance.create', str(row['id']), v)
    await api._recompute_attendance_week(conn, business['id'], v['employee_email'], v['work_date'])


async def execute(conn, args, api=None, finance=None):
    if api is None:
        api, finance = dependencies()
    async with conn.transaction(isolation='serializable', readonly=not (args.apply or args.rollback)):
        if args.apply or args.rollback:
            from app.services.obys_attendance_month_close import lock
            for business_id in sorted(BUSINESSES):
                await lock(conn, business_id)
            await conn.execute('LOCK TABLE yeoljeong_attendance_records IN SHARE ROW EXCLUSIVE MODE')
        if args.rollback:
            rows = await conn.fetch('''UPDATE yeoljeong_attendance_records SET deleted_at=now(),updated_at=now()
                WHERE source=$1 AND business_id=ANY($2::text[]) AND work_date BETWEEN $3 AND $4
                AND deleted_at IS NULL RETURNING id,business_id,employee_email,work_date''', SOURCE, list(BUSINESSES), FIRST, LAST)
            for row in rows:
                await api._attendance_audit(conn, row['business_id'], {'email': ACTOR}, 'attendance.delete', str(row['id']), {'source': SOURCE})
                await api._recompute_attendance_week(conn, row['business_id'], row['employee_email'], row['work_date'])
            return {'rolled_back': len(rows)}, 0
        report, records = await plan(conn, api, finance)
        if args.apply:
            if report['total'] != args.expect_total:
                return {**report, 'error': 'expect-total mismatch', 'inserted': 0}, 3
            for business, values in records:
                await api.assert_month_open(conn, business['id'], values['work_date'].isoformat())
                await insert(conn, api, business, values)
            report['inserted'] = len(records)
        return report, 0


async def main_async(args):
    from app.services.obys_upload_service import _connect
    conn = await _connect()
    try:
        return await execute(conn, args)
    finally:
        await conn.close()


def main():
    p = parser()
    args = p.parse_args()
    validate(p, args)
    report, code = asyncio.run(main_async(args))
    print(json.dumps(report, ensure_ascii=False, default=str))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
