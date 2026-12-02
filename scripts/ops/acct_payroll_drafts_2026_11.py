"""11월 급여 초안 도구. 기존 서비스의 차단 조건과 계산을 그대로 사용한다."""
import sys
sys.path.insert(0, '/app')

import asyncio
import copy
import json
from contextlib import ExitStack
from unittest.mock import patch

from scripts.ops import acct_presumed_attendance_2026_11 as attendance

SOURCE = 'cto_draft_2026-11'
MONTH = '2026-11'
POLICY = 'pending 근태 제외: 시급·일급은 월 근태 미확정 또는 pending 근태 잔존 시 차단'


class BorrowedConnection:
    """서비스의 연결 생성/종료를 현재 트랜잭션으로 묶는다."""
    def __init__(self, conn):
        self.conn = conn

    def __getattr__(self, name):
        return getattr(self.conn, name)

    async def close(self):
        pass


async def service_plan(conn, finance, business, employee):
    """실제 서비스 계산을 수행하되 저장/감사 경계에서는 메모리로 수집한다.

    전용 CLI 프로세스에서만 패치한다. HTTP 앱 안에서 이 모듈을 실행하지 않는다.
    모든 DB 조회는 이벤트 루프의 단일 연결을 빌려 실패를 전파한다.
    """
    import asyncpg
    if not finance._db_available():
        raise RuntimeError('급여 서비스 DB 경로 비활성 — 파일 원장 폴백 금지')
    loop = asyncio.get_running_loop()
    writes, audits = [], []
    user = {'tenant_id': str(business['tenant_id']), 'email': attendance.ACTOR, 'user_role': 'system',
            'current_membership': {'tenant_id': str(business['tenant_id']), 'status': 'active', 'role': 'admin'}}

    async def connect(*args, **kwargs):
        return BorrowedConnection(conn)

    def run_db(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result()

    def write(name, record, actor):
        if name != 'payroll_statements' or record.get('status') != 'draft':
            raise RuntimeError('급여 draft 이외의 쓰기 시도 차단')
        writes.append(copy.deepcopy(record))

    def audit(*args, **kwargs):
        audits.append((args, kwargs))
        return True

    def calculate():
        with ExitStack() as stack:
            for owner, name, replacement in (
                (asyncpg, 'connect', connect), (finance, '_run_db', run_db),
                (finance, '_write_hr_record', write), (finance, '_audit_payroll', audit),
                (finance, '_append_employment_audit', audit),
                # The outer serializable transaction/table lock owns execution serialization.
                (finance, '_serialized_employee_write', lambda email, operation, *keys: operation()),
                (finance, '_payroll_locked', lambda email, operation: operation()),
            ):
                stack.enter_context(patch.object(owner, name, replacement))
            email = str(employee.get('email') or '').lower()
            request = dict(business_id=business['id'], employee_email=email,
                employee_request_id=employee['id'], employee_name=employee.get('name'),
                branch=employee.get('branch') or business.get('name'), payroll_month=MONTH,
                pay_date='2026-12-04')
            defaults = finance.payroll_defaults(email, MONTH, user, employee['id'])
            if defaults.get('period_note'):
                raise ValueError(defaults['period_note'])
            if defaults.get('wage_type') in ('hourly', 'daily') or defaults.get('fee_basis') in ('hourly', 'daily'):
                saved = finance.payroll_draft_from_attendance(request, user)
            elif defaults.get('contract_type') == 'freelancer':
                saved = finance.payroll_draft_from_contract(request, user)
            else:
                if not defaults.get('defaults', {}).get('gross_pay'):
                    raise ValueError(defaults.get('reason') or '계약 금액 미정')
                existing = [r for r in finance._read_hr('payroll_statements', user)
                    if r.get('payroll_month') == MONTH and finance._row_in_business(r, business['id'])
                    and str(r.get('employee_email') or '').lower() == email and not r.get('superseded_by')]
                if any(finance._payroll_state(r) not in finance.PAYROLL_LOCKED_STATUSES for r in existing):
                    raise ValueError('기존 11월 초안 존재 — 덮어쓰기 차단')
                if existing:
                    latest = max(existing, key=lambda r: int(r.get('version') or 1))
                    request['id'] = latest['id']
                saved, _ = finance._save_payroll_record({**request, **defaults['defaults']}, user,
                    server_fields={'source': SOURCE})
            if saved.get('status') != 'draft':
                raise ValueError('기존 확정본 반환 — draft 생성 차단')
            if not writes:
                raise ValueError('기존 명세 반환 — 신규 초안 없음')
            return saved, defaults

    saved, defaults = await asyncio.to_thread(calculate)
    # Existing editable drafts must not be relabelled as owned by this script.
    existing = await attendance.ledger(conn, finance, 'payroll_statements', business)
    existing_ids = {r['id'] for r in existing}
    if len(writes) != 1:
        raise RuntimeError('직원당 신규 draft 하나만 허용합니다')
    if any(r['id'] in existing_ids for r in writes):
        raise ValueError('기존 초안 수정 차단')
    for record in writes:
        record['source'] = SOURCE
        record['pay_date'] = '2026-12-04'
    saved = {**saved, 'source': SOURCE}
    return saved, defaults, writes


def flags_for(employee, contracts):
    name = employee.get('name')
    flags = []
    if name == '이승호':
        flags.append('계약 3,000,000원 / 10월 지급 3,200,000원 불일치 — 대표 검토')
    if name == '소창영':
        flags.append(f'계약판 {len(contracts)}개(승인 카드 3개) — 적용 금액 불일치 검토')
    return flags


async def plan(conn, finance, calculator=service_plan):
    report = dict(rows=[], blocked=[], undecided=[], attendance_policy=POLICY)
    records = []
    for business in await attendance.businesses(conn):
        employees = await attendance.ledger(conn, finance, 'employee_join_requests', business)
        contracts = await attendance.ledger(conn, finance, 'contracts', business)
        existing = await attendance.ledger(conn, finance, 'payroll_statements', business)
        seen = set()
        for employee in employees:
            if employee.get('status') != 'approved':
                continue
            name, email = employee.get('name'), str(employee.get('email') or '').lower()
            if not email or email in seen:
                raise RuntimeError('직원 이메일 누락 또는 중복 승인 직원 — 전체 취소')
            seen.add(email)
            identity = dict(branch=employee.get('branch') or business.get('name'), employee_name=name)
            if name in attendance.EXCLUDED:
                report['undecided'].append({**identity, 'reason': attendance.EXCLUDED[name], 'gross_pay': None})
                continue
            if not finance.employee_work_date_allowed(employee, attendance.FIRST):
                report['blocked'].append({**identity, 'reason': '퇴사일 이후 급여월'})
                continue
            if any(r.get('source') == SOURCE and r.get('payroll_month') == MONTH
                   and str(r.get('employee_email') or '').lower() == email for r in existing):
                report['blocked'].append({**identity, 'reason': '이 스크립트의 11월 초안 이미 존재'})
                continue
            matching = [c for c in contracts if finance._contract_belongs_to(c, employee_email=email,
                employee_request_id=str(employee['id']))]
            flags = flags_for(employee, matching)
            try:
                saved, defaults, writes = await calculator(conn, finance, business, employee)
            except Exception as exc:
                # DB/programming failures must abort the whole transaction, not become employee blocks.
                from fastapi import HTTPException
                if not isinstance(exc, (HTTPException, ValueError)) or (isinstance(exc, HTTPException) and exc.status_code >= 500):
                    raise
                report['blocked'].append({**identity, 'reason': str(getattr(exc, 'detail', exc)), 'flags': flags})
                continue
            summary = saved.get('work_summary') or {}
            report['rows'].append({**identity, 'pay_basis': defaults.get('fee_basis') or defaults.get('wage_type'),
                'worked_days': summary.get('work_days', 0), 'worked_minutes': summary.get('work_minutes', 0),
                **{key: saved.get(key, 0) for key in ('gross_pay','tax_withholding','insurance_deduction','other_deduction','net_pay')},
                'flags': flags})
            records.extend(writes)
    return report, records


async def persist(conn, records):
    # Plain INSERT intentionally refuses collisions; existing confirmed/draft rows are immutable here.
    for r in records:
        if r.get('status') != 'draft' or r.get('source') != SOURCE:
            raise RuntimeError('표식 없는 draft 쓰기 차단')
        await conn.execute('''INSERT INTO yeoljeong_payroll_statements
            (id,employee_email,employee_email_masked,employee_name,business_id,branch,payroll_month,
             gross_pay,tax_withholding,insurance_deduction,other_deduction,net_pay,status,created_by,
             tenant_id,statement_payload,updated_at)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,'draft',$13,$14::uuid,$15::jsonb,now())''',
            *[r.get(k) for k in ('id','employee_email','employee_email_masked','employee_name', 'business_id','branch','payroll_month',
            'gross_pay','tax_withholding','insurance_deduction','other_deduction','net_pay')],
            attendance.ACTOR, r['tenant_id'], json.dumps(r, ensure_ascii=False, default=str))
        await conn.execute('''INSERT INTO yeoljeong_audit_logs
            (business_id,actor,action,resource_type,resource_id,details)
            VALUES ($1,$2,'payroll.created','payroll_statement',$3,$4::jsonb)''', r['business_id'], attendance.ACTOR,
            r['id'], json.dumps({'source': SOURCE, 'status': 'draft'}))


async def execute(conn, args, finance=None):
    if finance is None:
        from app.services import yeoljeong_finance_service as finance
    async with conn.transaction(isolation='serializable', readonly=not (args.apply or args.rollback)):
        if args.apply or args.rollback:
            employees = await conn.fetch('''SELECT DISTINCT lower(employee_email) AS email
                FROM yeoljeong_employee_join_requests WHERE business_id=ANY($1::text[])
                AND deleted_at IS NULL ORDER BY email''', list(attendance.BUSINESSES))
            for employee in employees:
                await conn.execute('SELECT pg_advisory_xact_lock(hashtext($1))',
                    'obys-employee-write:' + employee['email'])
            await conn.execute('LOCK TABLE yeoljeong_payroll_statements IN SHARE ROW EXCLUSIVE MODE')
        if args.rollback:
            rows = await conn.fetch('''UPDATE yeoljeong_payroll_statements SET deleted_at=now(),updated_at=now()
                WHERE statement_payload->>'source'=$1 AND status='draft' AND payroll_month=$2
                AND business_id=ANY($3::text[]) AND deleted_at IS NULL RETURNING id''', SOURCE, MONTH, list(attendance.BUSINESSES))
            return {'rolled_back': len(rows)}, 0
        report, records = await plan(conn, finance)
        if args.apply:
            if len(report['rows']) != args.expect_count:
                return {**report, 'error': 'expect-count mismatch', 'inserted': 0}, 3
            await persist(conn, records)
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
    p = attendance.parser(payroll=True)
    args = p.parse_args()
    attendance.validate(p, args, payroll=True)
    report, code = asyncio.run(main_async(args))
    print(json.dumps(report, ensure_ascii=False, default=str))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
