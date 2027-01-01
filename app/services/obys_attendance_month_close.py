"""사업자별 근태 월 확정. 모든 쓰기와 급여 fence는 같은 사업자 잠금을 사용한다."""
import json
import re
from datetime import date, datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from app.services.obys_attendance_checkout import checkout_evidence_sql, checkout_missing


def bounds(month):
    if not re.fullmatch(r'[0-9]{4}-(0[1-9]|1[0-2])', month):
        raise HTTPException(400, 'month(YYYY-MM)가 필요합니다')
    try:
        first = date.fromisoformat(month + '-01')
        return first, date(first.year + (first.month == 12), first.month % 12 + 1, 1)
    except ValueError as exc:
        raise HTTPException(400, '유효하지 않은 월입니다') from exc


async def lock(conn, business_id):
    await conn.execute('SELECT pg_advisory_xact_lock(hashtextextended($1,0))', 'correction:' + business_id)


# The payroll write trigger takes the same business lock. A plain read here
# avoids waiting on a payroll row held by a writer waiting for that lock.
async def _payroll_locks(conn, tenant, business_id, months, employee_emails=None):
    return await conn.fetch(
        """SELECT id,payroll_month,status,lower(btrim(employee_email)) AS employee_email,employee_name
           FROM yeoljeong_payroll_statements
           WHERE tenant_id=$1 AND business_id=$2 AND left(payroll_month,7)=ANY($3::text[])
             AND status IN ('confirmed','paid') AND deleted_at IS NULL
             AND NULLIF(btrim(statement_payload->>'superseded_by'),'') IS NULL
             AND NULLIF(btrim(employee_email),'') IS NOT NULL
             AND ($4::text[] IS NULL OR lower(btrim(employee_email))=ANY($4::text[]))
           ORDER BY left(payroll_month,7), lower(btrim(employee_email)), (status='paid') DESC, id""",
        tenant, business_id, months, employee_emails)


async def assert_month_open(conn, business_id, *work_dates, tenant=None, employee_emails=(),
                            include_payroll_impact=False):
    await lock(conn, business_id)
    months = sorted({str(day)[:7] for day in work_dates if day is not None})
    if not months:
        return
    closed = await conn.fetchval(
        "SELECT month FROM obys_attendance_month_closes WHERE business_id=$1 "
        "AND month=ANY($2::text[]) AND status='confirmed' ORDER BY month LIMIT 1", business_id, months)
    if closed:
        raise HTTPException(409, f'{closed} 근태는 확정되었습니다. 확정 해제 후 수정하십시오')
    if employee_emails:
        emails = sorted({email.strip().lower() for email in employee_emails})
        locked = await _payroll_locks(conn, tenant, business_id, months, emails)
        if locked:
            name = (locked[0]['employee_name'] or '').strip() or locked[0]['employee_email']
            reason = f'{name} 직원의 근태는 확정·지급된 급여명세로 잠겨 있습니다. 급여명세 정정 후 수정하십시오'
            if include_payroll_impact:
                impact = [{key: row[key] for key in ('id', 'payroll_month', 'status')} for row in locked]
                raise HTTPException(409, {'reason': reason, 'payroll_impact': impact, 'months': months})
            raise HTTPException(409, reason)


async def month_status(conn, tenant, business_id, month, *, employee_scope=None):
    from app.api import obys_workspaces as ws
    first, nxt = bounds(month)
    history = await conn.fetch(
        'SELECT * FROM obys_attendance_month_closes WHERE tenant_id=$1 AND business_id=$2 AND month=$3 '
        'ORDER BY confirmed_at DESC,id DESC', tenant, business_id, month)
    pending = await conn.fetchval(
        "SELECT count(*) FROM obys_attendance_corrections WHERE tenant_id=$1 AND business_id=$2 AND status='pending' "
        "AND ((requested->>'work_date'>=$3 AND requested->>'work_date'<$4) "
        "OR (original->>'work_date'>=$3 AND original->>'work_date'<$4))",
        tenant, business_id, first.isoformat(), nxt.isoformat())
    locked_employees = {}
    for row in await _payroll_locks(conn, tenant, business_id, [month]):
        email = row['employee_email']
        locked_employees.setdefault(email, {'employee_email': email,
                                           'employee_name': (row['employee_name'] or '').strip() or email,
                                           'status': row['status']})
    counts = await conn.fetchrow(
        "SELECT count(*) AS records, array_agg(jsonb_build_object("
        "'id', a.id, 'business_id', a.business_id, 'employee_email', a.employee_email, "
        "'work_date', a.work_date, 'start_at', a.start_at, 'end_at', a.end_at, 'break_minutes', a.break_minutes, "
        "'status', a.status, 'updated_at', a.updated_at, 'worked_minutes', a.worked_minutes, "
        f"'check_in_at', a.check_in_at, 'checkout_evidence', {checkout_evidence_sql('$5')})) "
        "FILTER (WHERE check_in_at IS NOT NULL AND check_out_at IS NULL AND status<>'rejected') AS open_rows, "
        "count(*) FILTER (WHERE status NOT IN ('approved','rejected') "
        "AND COALESCE(lower(btrim(employee_email)),'')<>ALL($4::text[])) "
        'AS unapproved_records FROM yeoljeong_attendance_records a WHERE business_id=$1 '
        'AND work_date >= $2 AND work_date < $3 AND deleted_at IS NULL',
        business_id, first, nxt, list(locked_employees), tenant)
    open_rows = (json.loads(row) if isinstance(row, str) else row for row in counts['open_rows'] or ())
    blockers = {'open_records': sum(checkout_missing(row) for row in open_rows),
                'unapproved_records': int(counts['unapproved_records'])}
    blockers['pending_requests'] = int(pending)
    active = next((dict(r) for r in history if r['status'] == 'confirmed'), None)
    reason = ('이미 확정된 달입니다' if active else
              '끝난 달만 확정할 수 있습니다' if month >= datetime.now(ZoneInfo('Asia/Seoul')).strftime('%Y-%m') else
              f"처리 대기 신청 {pending}건, 퇴근 누락 {blockers['open_records']}건이 있습니다" if pending or blockers['open_records'] else '')
    return {'month': month, 'status': 'confirmed' if active else 'open',
            'confirmed_at': ws._json_value(active['confirmed_at']) if active else None,
            'confirmed_by': active['confirmed_by'] if active else None,
            'history': ws._json_value([dict(r) for r in history]), 'blockers': blockers,
            'payroll_locked_employees': [item for email, item in locked_employees.items()
                                         if employee_scope is None or email == employee_scope],
            'can_confirm': not bool(reason), 'reason': reason, 'record_count': int(counts['records'])}


async def confirm(conn, tenant, business_id, month, actor, expected_unapproved):
    from app.api import obys_workspaces as ws
    async with conn.transaction():
        await lock(conn, business_id)
        state = await month_status(conn, tenant, business_id, month)
        if not state['can_confirm']:
            raise HTTPException(409, state['reason'])
        if expected_unapproved != state['blockers']['unapproved_records']:
            raise HTTPException(409, '확정 대상이 바뀌었습니다. 새로 고침 후 다시 확정하십시오')
        first, nxt = bounds(month)
        rows = await conn.fetch(
            "UPDATE yeoljeong_attendance_records SET status='approved',updated_at=now() WHERE business_id=$1 "
            "AND work_date >= $2 AND work_date < $3 AND deleted_at IS NULL AND status NOT IN ('approved','rejected') "
            "AND COALESCE(lower(btrim(employee_email)),'')<>ALL($4::text[]) RETURNING *",
            business_id, first, nxt, [employee['employee_email'] for employee in state['payroll_locked_employees']])
        weeks = {}
        for row in rows:
            await ws._attendance_audit(conn, business_id, actor, 'attendance.month_confirm_approve', str(row['id']), dict(row))
            weeks[(row['employee_email'], ws.attendance_week_start(row['work_date']))] = row['work_date']
        for (email, _), day in weeks.items():
            await ws._recompute_attendance_week(conn, business_id, email, day)
        snapshot = {'record_count': state['record_count'], 'auto_approved_ids': [str(r['id']) for r in rows], 'blockers': state['blockers']}
        close_id = str(uuid4())
        await conn.execute(
            "INSERT INTO obys_attendance_month_closes (id,tenant_id,business_id,month,status,confirmed_by,snapshot) "
            "VALUES ($1,$2,$3,$4,'confirmed',$5,$6::jsonb)", close_id, tenant, business_id, month,
            ws.upload_svc._actor(actor), json.dumps(snapshot))
        await ws._attendance_audit(conn, business_id, actor, 'attendance.month_confirmed', close_id, snapshot)
        return await month_status(conn, tenant, business_id, month)


async def reopen(conn, tenant, business_id, month, actor, reason):
    from app.api import obys_workspaces as ws
    bounds(month)
    if len(reason.strip()) < 2:
        raise HTTPException(400, '확정 해제 사유를 2자 이상 입력하십시오')
    async with conn.transaction():
        await lock(conn, business_id)
        row = await conn.fetchrow("SELECT * FROM obys_attendance_month_closes WHERE tenant_id=$1 AND business_id=$2 "
                                  "AND month=$3 AND status='confirmed' FOR UPDATE", tenant, business_id, month)
        if not row:
            raise HTTPException(409, '확정된 달이 아닙니다')
        await conn.execute("UPDATE obys_attendance_month_closes SET status='reopened',reopened_by=$2,reopened_at=now(),"
                           'reopen_reason=$3,version=version+1 WHERE id=$1', row['id'], ws.upload_svc._actor(actor), reason.strip())
        await ws._attendance_audit(conn, business_id, actor, 'attendance.month_reopened', row['id'], {'reason': reason.strip()})
        return await month_status(conn, tenant, business_id, month)
