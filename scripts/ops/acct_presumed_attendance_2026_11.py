"""11월 출근 간주 도구. 운영 실행은 CTO 전용이며 기본은 읽기 전용이다."""
import sys
sys.path.insert(0, '/app')

import argparse
import asyncio
import json
import re
from datetime import date, time, timedelta

BUSINESSES = ('biz-junghwa', 'biz-sungshin', 'biz-mia')
FIRST, LAST = date(2026, 11, 1), date(2026, 11, 30)
SOURCE = 'ceo_presumed_2026-11'
ACTOR = 'system:cto-acc75e55'
MEMO = '대표 지시(2026-12-02) 근태 없는 직원 출근 간주 — 승인 카드 2026-12-03'
WORK_PATTERN_MEMO = MEMO + ' · 기준: 근태설정(work_pattern)'
EXCLUDED = {'양재혁': '일정 협의형 회차 프리랜서', '정윤선': '시간 미정',
            '김영주': '본인 정정신청(obys_attendance_corrections) 사용'}
NO_BREAK = re.compile(r'휴게\s*(?:시간)?\s*없음')
KOREAN_CLOCK = re.compile(r'(오전|오후)?\s*(\d{1,2})시(?:\s*(\d{1,2})분)?\s*[~\-–]\s*(?:익일\s*)?(오전|오후)?\s*(\d{1,2})시(?:\s*(\d{1,2})분)?')


def korean_clock(text):
    """'오전 11시~오후 3시' 형태만 해석한다. 못 읽으면 None."""
    m = KOREAN_CLOCK.search(str(text or ''))
    if not m:
        return None

    def hhmm(ampm, hour, minute):
        h = int(hour) % 12 + (12 if ampm == '오후' else 0) if ampm else int(hour)
        return f'{h:02d}:{int(minute or 0):02d}'
    return dict(start_time=hhmm(m[1], m[2], m[3]), end_time=hhmm(m[4] or m[1], m[5], m[6]))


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
    if not payroll:
        p.add_argument('--employees', default='', help='쉼표로 구분한 대상 직원 이름(미지정=전체)')
    return p


def employee_names(args):
    raw = getattr(args, 'employees', '') or ''
    return {n.strip() for n in raw.split(',') if n.strip()}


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
    setting = api.work_pattern_fields(employee.get('work_pattern'))
    # 우선순위: 근무표 > 계약서 > 근태설정. 근무표가 있으면 계약 근무요일이 없어도 근무표로 간주한다.
    has_roster = any(i.get('kind', 'work') == 'work' for i in schedules)
    weekdays, day_basis = suggested['workdays'], 'contract'
    if not weekdays and not has_roster:
        weekdays, day_basis = setting['weekdays'], 'work_pattern'
    if not weekdays and not has_roster:
        return None, [], '계약에 고정 근무일 없음(패턴 해석 불가)'
    try:
        start = max(FIRST, date.fromisoformat(str(terms.get('start_date') or '')[:10]))
        end = min(LAST, date.fromisoformat(str(terms.get('end_date') or LAST)[:10]))
    except ValueError:
        return None, [], '계약 기간 해석 불가'
    scheduled = {date.fromisoformat(str(i['work_date'])[:10]) for i in schedules}
    candidates = list(schedules)
    for i in range(30):
        day = FIRST + timedelta(days=i)
        if day.weekday() not in weekdays or day in scheduled:
            continue
        item = dict(suggested['weekdays'].get(day.weekday())
                    or (suggested['default'] if day_basis == 'work_pattern' else {}))
        if not (item.get('start_time') and item.get('end_time')):
            item.update(korean_clock(terms.get('work_time')) or {})
        item.update(work_date=day, _basis=day_basis)
        missing_keys = [k for k in ('start_time', 'end_time') if not item.get(k)]
        if missing_keys and setting['skipped_reason']:
            item['_skipped_reason'] = setting['skipped_reason']
        elif any(setting[k] is not None for k in missing_keys):
            item.update({k: setting[k].isoformat()[:5] for k in missing_keys if setting[k] is not None},
                        _basis='work_pattern')
            if item.get('break_minutes') is None:
                item['break_minutes'] = suggested['default']['break_minutes']
        if item['_basis'] == 'work_pattern' and item.get('start_time') and item.get('end_time'):
            clocks = [time.fromisoformat(str(item[k])[:5]) for k in ('start_time', 'end_time')]
            # 근무시간 이상인 계약 휴게는 이 시각에 맞지 않으므로 미상으로 둔다.
            if clocks[0] != clocks[1] and (item.get('break_minutes') or 0) >= api.attendance_worked_minutes(*clocks, 0):
                item['break_minutes'] = None
        candidates.append(item)
    no_break_text = ' '.join(str(terms.get(k) or '') for k in ('rest_time', 'work_time', 'daily_work_schedule'))
    flags = []
    email = str(employee.get('email') or contract.get('employee_email') or '').lower()
    rate = finance._payroll_defaults_from_employment({'contract_id': contract['id'], 'employment': terms}).get('hourly_wage') or 0
    values, skipped, missing, used, skipped_reason = [], 0, 0, set(), None
    for item in candidates:
        if item.get('kind', 'work') != 'work':
            continue
        day = date.fromisoformat(str(item['work_date'])[:10])
        if not start <= day <= end or not finance.employee_work_date_allowed(employee, day):
            continue
        source = item.get('_basis', 'schedule')
        if item.get('_skipped_reason'):
            if day not in existing:
                skipped_reason = item['_skipped_reason']
                continue
        used.add(source)
        if day in existing:
            skipped += 1
            continue
        if not item.get('start_time') or not item.get('end_time'):
            missing += 1
            continue
        break_minutes = item.get('break_minutes')
        if break_minutes is None:
            break_minutes = 0
            if not NO_BREAK.search(no_break_text) and 'break_assumed_zero' not in flags:
                flags.append('break_assumed_zero')
        payload = api.AttendanceRecordIn(employee_name=name, employee_email=email,
            branch=contract.get('branch') or employee.get('branch') or business.get('name') or '',
            work_date=day.isoformat(), start_at=str(item['start_time'])[:5], end_at=str(item['end_time'])[:5],
            break_minutes=break_minutes, hourly_wage=rate, status='pending',
            memo=WORK_PATTERN_MEMO if source == 'work_pattern' else MEMO)
        value = api._attendance_values(business['id'], payload)
        if source == 'work_pattern':
            value['pattern_source'] = source  # insert 는 컬럼을 골라 쓰므로 감사 기록(details)에만 남는다.
        values.append(value)
    basis = ('+'.join(k for k in ('schedule', 'contract', 'work_pattern') if k in used)
             or ('schedule' if has_roster else day_basis))
    dates = sorted(v['work_date'].isoformat() for v in values)
    local, _, domain = email.partition('@')
    summary = dict(business_id=business['id'], branch=contract.get('branch') or business.get('name'),
        employee_name=name, employee_email_masked=f'{local[:1]}***@{domain}', basis=basis,
        contract_status=contract.get('status'), dates_count=len(values), skipped_existing=skipped,
        first_date=dates[0] if dates else None, last_date=dates[-1] if dates else None)
    if flags:
        summary['flags'] = flags
    reasons = [f'시각 미상 {missing}일 제외'] if missing else []
    if skipped_reason:
        summary['skipped_reason'] = skipped_reason
        reasons.append('근태설정의 시작·종료 시각이 같아 제외')
    return summary, values, ', '.join(reasons) or None


async def plan(conn, api, finance, names=None):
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
            if names and employee.get('name') not in names:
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
                entry = dict(name=employee.get('name'), reason=reason)
                if summary and summary.get('skipped_reason'):
                    entry['skipped_reason'] = summary['skipped_reason']
                report['excluded'].append(entry)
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
        names = employee_names(args)
        if args.rollback:
            sql = '''UPDATE yeoljeong_attendance_records SET deleted_at=now(),updated_at=now()
                WHERE source=$1 AND business_id=ANY($2::text[]) AND work_date BETWEEN $3 AND $4
                AND deleted_at IS NULL{} RETURNING id,business_id,employee_email,work_date'''
            params = [SOURCE, list(BUSINESSES), FIRST, LAST]
            if names:
                params.append(sorted(names))
            rows = await conn.fetch(sql.format(' AND employee_name=ANY($5::text[])' if names else ''), *params)
            for row in rows:
                await api._attendance_audit(conn, row['business_id'], {'email': ACTOR}, 'attendance.delete', str(row['id']), {'source': SOURCE})
                await api._recompute_attendance_week(conn, row['business_id'], row['employee_email'], row['work_date'])
            return {'rolled_back': len(rows)}, 0
        report, records = await plan(conn, api, finance, names)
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
