"""월 확정·해제, 쓰기 fence, 수정 반영 승인 회귀."""
import asyncio
import inspect
import json
from contextlib import asynccontextmanager
from datetime import date, datetime, time
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException

from app.services import obys_attendance_month_close as svc
from app.services import obys_attendance_corrections as corrections
from app.api import obys_workspaces as ws


class DB:
    def __init__(self):
        self.history = []
        self.pending = 0
        self.open = 0
        self.open_rows = []
        self.payroll = []
        self.records = [{'id': 'r1', 'employee_email': 'me@x.test', 'work_date': date(2025, 1, 5), 'status': 'pending'}]
        self.queries = []
        self.closed = set()

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, sql, *args):
        self.queries.append((sql, args))
        if sql.startswith('INSERT INTO obys_attendance_month_closes'):
            self.history.append(dict(id=args[0], tenant_id=args[1], business_id=args[2], month=args[3],
                                     status='confirmed', confirmed_by=args[4], confirmed_at=datetime(2025, 2, 1), snapshot=json.loads(args[5]), version=1))
        if sql.startswith('UPDATE obys_attendance_month_closes'):
            self.history[0].update(status='reopened', reopened_by=args[1], reopen_reason=args[2], version=2)

    async def fetchval(self, sql, *args):
        self.queries.append((sql, args))
        if 'count(*) FROM obys_attendance_corrections' in sql:
            return self.pending
        if 'FROM obys_attendance_month_closes' in sql:
            return next((month for month in args[1] if (args[0], month) in self.closed), None)
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        self.queries.append((sql, args))
        if 'AS unapproved_records' in sql:
            return dict(records=len(self.records), open_rows=self.open_rows or [{'check_in_at': '09:00'}] * self.open,
                        unapproved_records=sum(r['status'] not in ('approved', 'rejected')
                                               and r['employee_email'] not in args[3] for r in self.records))
        if 'FROM obys_attendance_month_closes' in sql:
            return next((r for r in self.history if r['status'] == 'confirmed'), None)
        raise AssertionError(sql)

    async def fetch(self, sql, *args):
        self.queries.append((sql, args))
        if 'FROM yeoljeong_payroll_statements' in sql:
            assert "tenant_id=$1 AND business_id=$2 AND left(payroll_month,7)=ANY($3::text[])" in sql
            assert "status IN ('confirmed','paid') AND deleted_at IS NULL" in sql
            assert "NULLIF(btrim(statement_payload->>'superseded_by'),'') IS NULL" in sql
            assert "lower(btrim(employee_email))=ANY($4::text[])" in sql
            tenant, business, months, emails = args
            matches = [r for r in self.payroll if r['tenant_id'] == tenant and r['business_id'] == business
                       and r['payroll_month'][:7] in months and r['status'] in ('confirmed', 'paid')
                       and not r.get('deleted_at') and r['employee_email']
                       and not r.get('statement_payload', {}).get('superseded_by', '').strip()
                       and (emails is None or r['employee_email'] in emails)]
            return sorted(matches, key=lambda row: (row['employee_email'], row['status'] != 'paid'))
        if sql.startswith('SELECT * FROM obys_attendance_month_closes'):
            return self.history
        if sql.startswith('UPDATE yeoljeong_attendance_records'):
            rows = [r for r in self.records if r['status'] not in ('approved', 'rejected')
                    and r['employee_email'] not in args[3]]
            for r in rows:
                r['status'] = 'approved'
            return rows
        raise AssertionError(sql)


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(ws, '_attendance_audit', AsyncMock())
    monkeypatch.setattr(ws, '_recompute_attendance_week', AsyncMock())
    monkeypatch.setattr(ws.upload_svc, '_actor', lambda u: 'admin@x.test')
    return DB()


@pytest.mark.asyncio
@pytest.mark.parametrize('field', ['pending', 'open'])
async def test_blockers(db, field):
    setattr(db, field, 2)
    with pytest.raises(HTTPException) as err:
        await svc.confirm(db, 'tenant', 'biz', '2025-01', {}, 1)
    assert err.value.status_code == 409 and '2건' in err.value.detail
    assert not db.history


@pytest.mark.asyncio
@pytest.mark.parametrize('month', [datetime.now(ZoneInfo('Asia/Seoul')).strftime('%Y-%m'), '9998-12'])
async def test_unfinished_month(db, month):
    with pytest.raises(HTTPException, match='끝난 달'):
        await svc.confirm(db, 'tenant', 'biz', month, {}, 1)


@pytest.mark.asyncio
async def test_confirm_and_duplicate(db):
    result = await svc.confirm(db, 'tenant', 'biz', '2025-01', {}, 1)
    assert result['status'] == 'confirmed'
    assert db.records[0]['status'] == 'approved'
    assert db.history[0]['snapshot']['auto_approved_ids'] == ['r1']
    assert db.history[0]['snapshot']['record_count'] == 1
    assert [c.args[3] for c in ws._attendance_audit.await_args_list] == ['attendance.month_confirm_approve', 'attendance.month_confirmed']
    ws._recompute_attendance_week.assert_awaited_once()
    with pytest.raises(HTTPException) as err:
        await svc.confirm(db, 'tenant', 'biz', '2025-01', {}, 0)
    assert err.value.status_code == 409
    assert len(db.history) == 1


@pytest.mark.asyncio
async def test_expected_count_changed(db):
    with pytest.raises(HTTPException, match='확정 대상이 바뀌었습니다'):
        await svc.confirm(db, 'tenant', 'biz', '2025-01', {}, 0)
    assert not db.history and db.records[0]['status'] == 'pending'


@pytest.mark.asyncio
async def test_reopen_and_preserve_history(db):
    await svc.confirm(db, 'tenant', 'biz', '2025-01', {}, 1)
    with pytest.raises(HTTPException) as err:
        await svc.reopen(db, 'tenant', 'biz', '2025-01', {}, ' ')
    assert err.value.status_code == 400
    db.payroll = [dict(id='p1', tenant_id='tenant', business_id='biz', payroll_month='2025-01', status='paid',
                       employee_email='me@x.test', employee_name='직원')]
    result = await svc.reopen(db, 'tenant', 'biz', '2025-01', {}, '정정')
    assert result['status'] == 'open' and result['history'][0]['status'] == 'reopened'
    assert result['payroll_locked_employees'] == [
        {'employee_email': 'me@x.test', 'employee_name': '직원', 'status': 'paid'}]
    assert db.history[0]['version'] == 2 and db.records[0]['status'] == 'approved'
    await svc.confirm(db, 'tenant', 'biz', '2025-01', {}, 0)
    assert len(db.history) == 2


@pytest.mark.asyncio
async def test_reopen_open_month(db):
    with pytest.raises(HTTPException) as err:
        await svc.reopen(db, 'tenant', 'biz', '2025-01', {}, '정정')
    assert err.value.status_code == 409


@pytest.mark.asyncio
async def test_confirm_only_auto_approves_records_without_payroll_lock(db):
    db.records.append(dict(db.records[0], id='r2', employee_email='other@x.test'))
    db.payroll = [dict(id='p1', tenant_id='tenant', business_id='biz', payroll_month='2025-01',
                       status='confirmed', employee_email='me@x.test', employee_name='직원')]
    await svc.confirm(db, 'tenant', 'biz', '2025-01', {}, 1)
    assert [r['status'] for r in db.records] == ['pending', 'approved']
    assert db.history[0]['snapshot']['auto_approved_ids'] == ['r2']


@pytest.mark.asyncio
async def test_fence_dates_business_and_advisory_lock(db):
    db.closed.add(('biz', '2025-01'))
    await svc.assert_month_open(db, 'other', date(2025, 1, 2))
    await svc.assert_month_open(db, 'biz', date(2025, 2, 1))
    with pytest.raises(HTTPException, match='2025-01 근태는 확정'):
        await svc.assert_month_open(db, 'biz', date(2025, 2, 1), date(2025, 1, 2))
    sql, args = db.queries[-2]
    assert 'pg_advisory_xact_lock(hashtextextended($1,0))' in sql
    assert args == ('correction:biz',)


@pytest.mark.parametrize('fn', [ws.create_attendance_record, ws.update_attendance_record, ws.delete_attendance_record,
    ws.apply_attendance_absence, ws.attendance_check_in, ws.attendance_check_out,
    ws._save_work_schedule, ws.delete_work_schedule,
    ws._retire_excluded_schedule_days, corrections.create_request, corrections.create_new_entry,
    corrections.approve, corrections.approve_new_entry])
def test_every_write_uses_fence(fn):
    assert 'await assert_month_open(' in inspect.getsource(fn)


@pytest.mark.parametrize('kind', ['correction', 'new_entry'])
def test_decision_merge_and_reason(kind):
    requested = dict(work_date='2025-01-05', start_at='09:00', end_at='18:00', break_minutes=60)
    request = dict(kind=kind, requested=requested, reason='누락')
    values = corrections.decision_values(request, corrections.DecisionIn(version=1, reason='조정', start_at='10:00', break_minutes=0))
    assert values['start_at'] == '10:00:00' and values['break_minutes'] == 0
    with pytest.raises(HTTPException) as err:
        corrections.decision_values(request, corrections.DecisionIn(version=1, reason='가', start_at='10:00'))
    assert err.value.status_code == 400
    baseline = corrections.decision_values(request, corrections.DecisionIn(version=1, reason='확인'))
    assert baseline['start_at'] == '09:00:00' and baseline['break_minutes'] == 60


@pytest.mark.asyncio
@pytest.mark.parametrize('role', ['viewer', 'member'])
async def test_non_admin_cannot_confirm(role):
    from app.api.obys_attendance_corrections import _month_operation, MonthConfirmIn
    user = {'tenant_id': '00000000-0000-0000-0000-000000000001', 'email': 'u@x.test',
            'current_membership': {'tenant_id': '00000000-0000-0000-0000-000000000001', 'status': 'active', 'role': role}}
    with pytest.raises(HTTPException) as err:
        await _month_operation(user, 'biz', '2025-01', 'confirm', MonthConfirmIn(expected_unapproved=0))
    assert err.value.status_code == 403


def test_payroll_unconfirmed_blocks(monkeypatch):
    from tests.unit.test_obys_payroll_draft_pending_requests import _install, _draft
    from app.services import yeoljeong_finance_service as finance
    _install(monkeypatch, [])
    monkeypatch.setattr(finance, '_payroll_month_confirmed', lambda *args: False)
    with pytest.raises(HTTPException, match='근태가 확정되지 않았습니다'):
        _draft()
    monkeypatch.setattr(finance, '_payroll_month_confirmed', lambda *args: True)
    assert _draft()['gross_pay'] == 10000


@pytest.fixture
def corrected_row():
    from tests.unit.test_obys_payroll_draft_pending_requests import EMPLOYEE

    row = {'id': 'r1', 'business_id': EMPLOYEE['business_id'], 'employee_email': EMPLOYEE['email'].lower(),
           'work_date': '2026-11-05', 'start_at': '10:20:00', 'end_at': '16:00:00', 'break_minutes': 0,
           'check_in_at': '2026-11-05T01:20:00+00:00', 'check_out_at': None, 'worked_minutes': 340,
           'status': 'pending', 'updated_at': '2026-11-06T00:00:00+00:00'}
    original = dict(row, end_at='10:20:00', worked_minutes=0, deleted_at=None,
                    check_in_at='2026-11-05 10:20:00+09:00')
    applied = {key: row[key] for key in ('work_date', 'start_at', 'end_at', 'break_minutes')}
    row['checkout_evidence'] = {'kind': 'correction', 'status': 'approved', 'version': 2, 'decided_by': 'admin@x.test',
                                'decided_at': row['updated_at'], 'business_id': row['business_id'], 'record_id': row['id'],
                                'employee_email': EMPLOYEE['email'], 'original': original, 'applied': applied}
    return row


@pytest.mark.parametrize('individual', [False, True])
def test_corrected_checkout_month_and_payroll(corrected_row, monkeypatch, individual):
    from app.services import obys_payroll_estimate as estimate
    from app.services import yeoljeong_finance_service as finance
    from tests.unit.test_obys_payroll_draft_pending_requests import _draft, _install

    db = DB()
    row = corrected_row
    db.records = [row]
    db.open_rows = [json.dumps(row)]
    state = asyncio.run(svc.month_status(db, 'tenant', row['business_id'], '2026-11'))
    assert state['blockers'] == {'open_records': 0, 'unapproved_records': 1, 'pending_requests': 0}
    assert state['can_confirm'] and row['status'] == 'pending'
    sql, args = db.queries[-1]
    assert 'c.tenant_id=$5::uuid' in sql and args[4] == 'tenant'
    assert 'c.business_id=a.business_id' in sql and 'c.record_id=a.id' in sql
    assert 'ORDER BY c.decided_at DESC NULLS LAST, c.id DESC LIMIT 1' in sql
    assert "log.action IN ('attendance.month_confirm_approve', 'attendance.update')" in sql
    assert 'log.created_at=a.updated_at' in sql and 'log.resource_id=a.id' in sql
    assert "log.details @> jsonb_build_object(" in sql and "'status', 'approved'" in sql

    work = estimate.project_work([row], [{'work_date': row['work_date'], 'kind': 'work'}], now=datetime.now(estimate.KST))
    assert (work['work_days'], work['work_minutes'], work['minutes_to_date']) == (1, 340, 340)
    assert work['notes'] == ['승인 전 근태 1건 포함']
    _install(monkeypatch, [])
    import asyncpg

    class AttendanceConnection:
        async def fetch(self, sql, *args):
            assert 'c.tenant_id=$5::uuid' in sql and args[4] == 'fixture'
            assert 'c.business_id=a.business_id' in sql and 'c.record_id=a.id' in sql
            assert 'lower(btrim(c.employee_email))=lower(btrim(a.employee_email))' in sql
            return [dict(row, checkout_evidence=json.dumps(row['checkout_evidence']))]

        close = AsyncMock()

    async def fetch_attendance(*args):
        with monkeypatch.context() as scope:
            scope.setattr(asyncpg, 'connect', AsyncMock(return_value=AttendanceConnection()))
            return await finance._db_fetch_payroll_attendance(
                args[0], args[1], date(2026, 11, 1), date(2026, 12, 1), args[3])

    monkeypatch.setattr(finance, '_payroll_attendance_rows', lambda *args: asyncio.run(fetch_attendance(*args)))
    with pytest.raises(HTTPException, match='확정되지 않은 근태'):
        _draft()
    if individual:
        from tests.unit.test_obys_attendance_api import USER, FakeAttendanceDB, FakeConnection

        # 근무 종료 전 개별 승인에서는 원본 퇴근 타각이 NULL로 남는다.
        store = FakeAttendanceDB()
        payload = ws.AttendanceRecordIn(
            employee_name='직원', employee_email=row['employee_email'], work_date=row['work_date'],
            start_at='10:20', end_at='16:00', break_minutes=0, status='approved')
        store.rows[row['id']] = dict(row, **ws._attendance_values(row['business_id'], payload),
                                     created_at=datetime.fromisoformat(row['updated_at']), deleted_at=None)
        monkeypatch.setattr(ws, '_clock_now', lambda: datetime(2026, 11, 5, 15, tzinfo=ws._KST))
        monkeypatch.setattr(ws, '_business', AsyncMock(return_value={'name': '사업장'}))
        monkeypatch.setattr(ws.upload_svc, '_connect', AsyncMock(return_value=FakeConnection(store)))
        asyncio.run(ws.update_attendance_record(row['business_id'], row['id'], payload, USER))
        business, actor, action, record_id, details = store.audit[-1]
        assert (business, actor, action, record_id) == (row['business_id'], USER['email'], 'attendance.update', row['id'])
        audit = json.loads(details)
        assert audit['check_out_at_before'] is audit['check_out_at_after'] is None
        row.update(status=audit['status'], updated_at=audit['updated_at'])
    else:
        row.update(status='approved', updated_at='2026-12-01T00:00:00+00:00')
        audit = row
    # 가상 DB에서 실제 감사 내용과 현재 근태가 일치할 때만 SQL의 EXISTS 결과를 반영한다.
    row['checkout_evidence']['attendance_approved'] = all(
        audit[key] == row[key] for key in ('status', 'work_date', 'start_at', 'end_at', 'break_minutes', 'worked_minutes'))
    db.open_rows = [json.dumps(row)]
    state = asyncio.run(svc.month_status(db, 'tenant', row['business_id'], '2026-11'))
    assert state['blockers'] == {'open_records': 0, 'unapproved_records': 0, 'pending_requests': 0}
    assert state['can_confirm']
    approved = estimate.project_work([row], [], now=datetime.now(estimate.KST))
    assert (approved['work_days'], approved['work_minutes'], approved['minutes_to_date']) == (1, 340, 340)
    draft = _draft()
    assert draft['attendance_basis']['record_ids'] == ['r1']
    assert draft['attendance_basis']['approved_minutes'] == work['work_minutes']
    assert draft['gross_pay'] == 56667 and row['check_out_at'] is None
    assert finance._payroll_list_reasons({'wage_type': 'hourly'}, [row], True, 0) == []
    absent = dict(row, status='rejected', memo='결근(대표 확인)')
    assert finance._payroll_worked_rows([row, absent]) == []
    assert estimate.project_work(finance._payroll_without_absent_days([row, absent]), [],
                                 now=datetime.now(estimate.KST))['work_minutes'] == 0
    monkeypatch.setattr(finance, '_read_hr', lambda table, user: [
        {'payroll_month': '2026-11', 'employee_email': row['employee_email'], 'business_id': row['business_id'], 'status': 'paid'}
    ] if table == 'payroll_statements' else [])
    with pytest.raises(HTTPException, match='이미 확정된 급여명세'):
        _draft()


@pytest.mark.parametrize('changes', [
    {'status': 'pending'}, {'status': 'rejected'}, {'status': 'withdrawn'}, {'kind': 'new_entry'},
    {'decided_by': ''}, {'decided_at': None}, {'version': 1}, {'version': 3}, {'record_id': 'other'},
    {'business_id': 'other'}, {'employee_email': 'other@example.test'}, {'applied': None},
    {'applied': {'work_date': '2026-11-04'}}, {'applied': {'end_at': '17:00:00'}},
    {'original': {'check_in_at': '2026-11-05T01:21:00+00:00'}}, {'original': {'check_out_at': '16:00'}},
    {'row': {'updated_at': '2026-11-07T00:00:00+00:00'}}, {'row': {'worked_minutes': 341}},
    {'attendance_approved': True, 'row': {'updated_at': '2026-11-07T00:00:00+00:00', 'worked_minutes': 341}},
    {'attendance_approved': True, 'row': {'updated_at': '2026-11-07T00:00:00+00:00', 'end_at': '17:00:00'}},
    {'attendance_approved': True, 'row': {'updated_at': '2026-11-04T00:00:00+00:00'}},
    {'row': {'checkout_evidence': None}}, {'row': {'checkout_evidence': 'invalid'}},
])
def test_invalid_checkout_stays_blocked(db, corrected_row, changes, monkeypatch):
    from app.services import obys_payroll_estimate as estimate
    from app.services import yeoljeong_finance_service as finance
    from tests.unit.test_obys_payroll_draft_pending_requests import _draft, _install

    row = corrected_row
    evidence = row['checkout_evidence']
    for key, value in changes.items():
        if key == 'row':
            row.update(value)
        elif isinstance(value, dict):
            evidence[key].update(value)
        else:
            evidence[key] = value
    row['status'] = 'approved'
    db.records = db.open_rows = [row]
    state = asyncio.run(svc.month_status(db, 'tenant', row['business_id'], '2026-11'))
    assert state['blockers']['open_records'] == 1 and not state['can_confirm']
    work = estimate.project_work([row], [], now=datetime.now(estimate.KST))
    assert work['work_minutes'] == 0 and work['notes'] == ['퇴근 확인 필요 1건']
    _install(monkeypatch, [])
    monkeypatch.setattr(finance, '_payroll_attendance_rows', lambda *args: [row])
    with pytest.raises(HTTPException, match='퇴근 확인'):
        _draft()


def test_payroll_unreadable_month_store(monkeypatch):
    from app.services import yeoljeong_finance_service as finance
    monkeypatch.setattr(finance, '_db_available', lambda: False)
    with pytest.raises(HTTPException) as err:
        finance._payroll_month_confirmed('tenant', 'biz', '2025-01')
    assert err.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['create', 'update_into_closed', 'update_from_closed', 'delete', 'absence', 'schedule', 'schedule_update', 'schedule_delete'])
async def test_closed_month_writes_rejected(db, monkeypatch, operation):
    db.closed.add(('biz', '2025-01'))
    db.close = AsyncMock()
    original_fetchrow = db.fetchrow
    async def fetchrow(sql, *args):
        if sql.startswith(('SELECT employee_email,work_date FROM yeoljeong_attendance_records',
                           'SELECT employee_email,work_date,check_in_at,check_out_at FROM yeoljeong_attendance_records',
                           'SELECT employee_email,work_date FROM yeoljeong_work_schedules')):
            return {'employee_email': 'me@x.test', 'work_date': date(2025, 1, 5)}
        return await original_fetchrow(sql, *args)
    db.fetchrow = fetchrow
    monkeypatch.setattr(ws, '_require_attendance_admin', lambda u: None)
    monkeypatch.setattr(ws, '_business', AsyncMock(return_value={'id': 'biz', 'name': '사업자'}))
    monkeypatch.setattr(ws, '_schedule_business', AsyncMock())
    monkeypatch.setattr(ws.upload_svc, '_connect', AsyncMock(return_value=db))
    monkeypatch.setattr(ws.upload_svc, '_tenant', lambda user: 'tenant')
    payload = ws.AttendanceRecordIn(employee_email='me@x.test', employee_name='직원', work_date='2025-01-05',
                                    start_at='09:00', end_at='18:00', break_minutes=60)
    schedule = ws.WorkScheduleIn(employee_email='me@x.test', employee_name='직원', work_date='2025-01-05',
                                start_time='09:00', end_time='18:00', break_minutes=60)
    with pytest.raises(HTTPException) as err:
        if operation == 'create':
            await ws.create_attendance_record('biz', payload, {})
        elif operation.startswith('update'):
            if operation == 'update_from_closed':
                payload.work_date = '2025-02-01'
            await ws.update_attendance_record('biz', 'r1', payload, {})
        elif operation == 'delete':
            await ws.delete_attendance_record('biz', 'r1', {})
        elif operation == 'absence':
            await ws.apply_attendance_absence(db, 'biz', {}, 'me@x.test', date(2025, 1, 5), 'mark-absent')
        elif operation == 'schedule_delete':
            await ws.delete_work_schedule('biz', 's1', {})
        elif operation == 'schedule_update':
            schedule.work_date = date(2025, 2, 1)
            await ws._write_work_schedules('biz', [schedule], {}, 's1')
        else:
            await ws._write_work_schedules('biz', [schedule], {})
    assert err.value.status_code == 409 and '확정되었습니다' in err.value.detail
    assert not any(sql.lstrip().startswith(('INSERT', 'UPDATE', 'DELETE')) for sql, _ in db.queries)


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['create_request', 'create_new', 'approve', 'approve_new'])
async def test_closed_month_requests_rejected(db, operation):
    db.closed.add(('biz', '2025-01'))
    values = dict(work_date='2025-01-05', start_at='09:00', end_at='18:00', break_minutes=60, reason='누락')
    payload = corrections.CorrectionIn(**values)
    request = {'requested': json.loads(payload.model_dump_json(exclude={'reason', 'supersedes_id'})),
               'reason': '누락', 'employee_email': 'me@x.test'}
    with pytest.raises(HTTPException) as err:
        if operation == 'create_request':
            await corrections.create_request(db, 'tenant', 'biz', 'r1', {'email': 'me@x.test'}, payload, {'work_date': '2025-02-05'})
        elif operation == 'create_new':
            await corrections.create_new_entry(db, 'tenant', 'biz', {'email': 'me@x.test'}, corrections.NewEntryIn(**values))
        elif operation == 'approve':
            await corrections.approve(db, 'tenant', 'biz', 'r1',
                                      {'work_date': date(2025, 2, 5), 'employee_email': 'me@x.test'}, request, {})
        else:
            await corrections.approve_new_entry(db, 'tenant', 'biz', request, 'admin@x.test')
    assert err.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['correction', 'new_entry'])
async def test_overridden_values_written_and_applied_saved(monkeypatch, kind):
    from tests.unit.test_obys_attendance_corrections import DB as CorrectionDB
    from tests.unit.test_obys_attendance_self_entry import DB as EntryDB
    conn = CorrectionDB() if kind == 'correction' else EntryDB()
    conn.request = dict(id='c1', kind=kind, record_id='r', employee_email='me@example.com', status='pending', version=1,
                        original=corrections.snapshot(conn.record) if kind == 'correction' else {},
                        requested=dict(work_date='2026-11-02', start_at='09:00', end_at='18:00', break_minutes=60), reason='누락')
    monkeypatch.setattr(corrections, 'assert_month_open', AsyncMock())
    monkeypatch.setattr(ws, '_clock_identity', lambda u: {'email': 'me@example.com'})
    monkeypatch.setattr(ws, '_clock_business', AsyncMock())
    monkeypatch.setattr(ws, '_require_attendance_admin', lambda u: None)
    monkeypatch.setattr(ws.upload_svc, '_tenant', lambda u: 'tenant')
    monkeypatch.setattr(ws.upload_svc, 'tenant_session_for_user', lambda u: {'permissions': {'can_manage_settings': True}})
    monkeypatch.setattr(ws.upload_svc, '_require_business', AsyncMock())
    monkeypatch.setattr(ws.upload_svc, '_connect', AsyncMock(return_value=conn))
    monkeypatch.setattr(ws, '_attendance_audit', AsyncMock())
    monkeypatch.setattr(ws, '_recompute_attendance_week', AsyncMock())
    await corrections.run({}, 'biz', 'approve', correction_id='c1',
                          payload=corrections.DecisionIn(version=1, reason='시간 정정', start_at='10:00', break_minutes=0))
    applied = next(c.args for c in conn.execute.await_args_list if 'SET applied=' in c.args[0])
    assert json.loads(applied[2])['start_at'] == '10:00:00'
    assert json.loads(applied[2])['break_minutes'] == 0
    if kind == 'correction':
        write = next(c.args for c in conn.execute.await_args_list if c.args[0].startswith('UPDATE yeoljeong_attendance_records'))
        assert write[4] == time(10) and write[6] == 0
    else:
        assert conn.attendance_inserts[0][6] == time(10) and conn.attendance_inserts[0][8] == 0


@pytest.mark.parametrize('reason', [None, '', ' ', '가'])
def test_override_requires_reason_400(reason):
    body = {'version': 1, 'start_at': '10:00'}
    if reason is not None:
        body['reason'] = reason
    with pytest.raises(HTTPException) as err:
        corrections.DecisionIn(**body)
    assert err.value.status_code == 400


def test_migration_registered_in_both_gates(monkeypatch):
    import importlib.util
    from pathlib import Path
    name = 'migrations/20261201_obys_attendance_month_close.sql'
    for script, attribute in [('check_migration_txn', 'KNOWN_ACCT_BUSINESS_MIGRATIONS'),
                              ('release_migration_approval', 'MIGRATION_TARGETS')]:
        path = Path('scripts') / (script + '.py')
        spec = importlib.util.spec_from_file_location(script, path)
        module = importlib.util.module_from_spec(spec)
        import sys
        monkeypatch.setitem(sys.modules, script, module)
        spec.loader.exec_module(module)
        if script == 'check_migration_txn':
            assert name in getattr(module, attribute)
        else:
            assert module.migration_target(name) == 'acct_business'


def test_migration_preserves_history_and_rollback_refuses_data():
    from pathlib import Path
    migration = Path('migrations/20261201_obys_attendance_month_close.sql').read_text()
    rollback = Path('migrations/rollback/20261201_obys_attendance_month_close.sql').read_text()
    assert "current_database() <> 'obys'" in migration and "current_database() <> 'obys'" in rollback
    assert 'tenant_id UUID NOT NULL' in migration
    assert "WHERE status='confirmed'" in migration
    assert 'ADD COLUMN IF NOT EXISTS applied JSONB NULL' in migration
    assert 'GRANT SELECT,INSERT,UPDATE' in migration
    assert 'DROP ' not in migration and 'TRUNCATE ' not in migration and 'DELETE' not in migration
    guard = rollback.index('IF EXISTS (SELECT 1 FROM public.obys_attendance_month_closes)')
    assert guard < rollback.index('REVOKE SELECT,INSERT,UPDATE') < rollback.index('DROP COLUMN applied')
    assert 'WHERE applied IS NOT NULL' in rollback and "RAISE EXCEPTION 'month close/applied history exists" in rollback
