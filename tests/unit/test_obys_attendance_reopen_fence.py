from datetime import datetime
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import obys_attendance_corrections as correction_api
from app.api import obys_workspaces as ws
from app.auth import get_current_user
from app.services import obys_attendance_corrections as corrections
from tests.unit.test_obys_attendance_api import BUSINESS, USER, FakeAttendanceDB, FakeConnection, _payload
from tests.unit.test_obys_attendance_month_close import DB as MonthDB


MONTH = '2025-01'
BASE = f"/api/v1/workspaces/{BUSINESS['id']}/attendance"
A = 'a@example.com'
B = 'b@example.com'


class Connection(FakeConnection):
    def __init__(self, records, month):
        super().__init__(records)
        self.month = month
        self.correction = None

    async def execute(self, sql, *args):
        if sql.startswith('UPDATE obys_attendance_month_closes'):
            await self.month.execute(sql, *args)
            self.month.closed.remove((BUSINESS['id'], MONTH))
            return
        return await super().execute(sql, *args)

    async def fetch(self, sql, *args):
        if 'FROM obys_attendance_month_closes' in sql or 'FROM yeoljeong_payroll_statements' in sql:
            return await self.month.fetch(sql, *args)
        return await super().fetch(sql, *args)

    async def fetchval(self, sql, *args):
        if 'FROM obys_attendance_month_closes' in sql or 'count(*) FROM obys_attendance_corrections' in sql:
            return await self.month.fetchval(sql, *args)
        return await super().fetchval(sql, *args)

    async def fetchrow(self, sql, *args):
        if 'AS unapproved_records' in sql or 'FROM obys_attendance_month_closes' in sql:
            return await self.month.fetchrow(sql, *args)
        if sql.startswith('SELECT * FROM obys_attendance_corrections'):
            return self.correction
        if sql.startswith('SELECT * FROM yeoljeong_attendance_records'):
            return self.db.rows[args[0]]
        return await super().fetchrow(sql, *args)


@pytest.fixture
def attendance(monkeypatch):
    month = MonthDB()
    records = FakeAttendanceDB()
    conn = Connection(records, month)
    monkeypatch.setattr(ws.upload_svc, 'list_businesses', AsyncMock(return_value=[BUSINESS]))
    monkeypatch.setattr(ws.upload_svc, '_require_business', AsyncMock())
    monkeypatch.setattr(ws.upload_svc, '_connect', AsyncMock(return_value=conn))
    app = FastAPI()
    app.include_router(ws.router, prefix='/api/v1')
    app.include_router(correction_api.router, prefix='/api/v1')
    app.dependency_overrides[get_current_user] = lambda: USER
    return TestClient(app), month, conn


def statement(**overrides):
    return {
        'id': 'paid-a',
        'employee_email': A,
        'employee_name': '직원 A',
        'status': 'paid',
        'payroll_month': MONTH + '-01',
        'tenant_id': UUID(USER['tenant_id']),
        'business_id': BUSINESS['id'],
        **overrides,
    }


def body(employee, **overrides):
    return _payload(employee_email=employee, employee_name='직원 A' if employee == A else '직원 B',
                    work_date=MONTH + '-05', **overrides)


def close_month(month):
    month.history.append(dict(id='close', status='confirmed', confirmed_by=USER['email'],
                              confirmed_at=datetime(2025, 2, 1), version=1))
    month.closed.add((BUSINESS['id'], MONTH))


def create(client, employee):
    response = client.post(BASE + '/records', json=body(employee))
    assert response.status_code == 201, response.text  # Existing create endpoint uses 201.
    return response.json()['record']['id']


def reopen(client):
    return client.post(f'{BASE}/month-close/{MONTH}/reopen', json={'reason': '직원 근태 수정'})


def assert_payroll_conflict(response):
    assert response.status_code == 409, response.text
    detail = response.json()['detail']
    reason = detail['reason'] if isinstance(detail, dict) else detail
    assert '직원 A' in reason and '급여명세 정정 후 수정하십시오' in reason


def test_reopen_with_paid_employee_keeps_only_employee_locked(attendance):
    client, month, conn = attendance
    record = create(client, A)
    before = dict(conn.db.rows[record])
    conn.correction = dict(id='req-a', record_id=record, employee_email=A, status='pending', version=1,
                           original=corrections.snapshot(before), reason='정정',
                           requested=dict(work_date=MONTH + '-05', start_at='10:00',
                                          end_at='17:00', break_minutes=60))
    close_month(month)
    month.payroll.extend([
        statement(),
        statement(id='old-a', status='confirmed', statement_payload={'superseded_by': 'paid-a'}),
        statement(employee_email=B, tenant_id=UUID(int=42)),
        statement(employee_email=B, business_id='other-business'),
        statement(employee_email=B, payroll_month='2025-02'),
        statement(employee_email=B, deleted_at=datetime(2025, 2, 1)),
        statement(employee_email=B, status='draft'),
    ])
    expected = [{'employee_email': A, 'employee_name': '직원 A', 'status': 'paid'}]
    assert client.get(f'{BASE}/month-close?month={MONTH}').json()['payroll_locked_employees'] == expected
    response = reopen(client)
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'open'
    assert response.json()['payroll_locked_employees'] == expected

    record_b = create(client, B)
    assert client.put(f'{BASE}/records/{record_b}', json=body(B, end_at='19:00')).status_code == 200
    assert_payroll_conflict(client.post(BASE + '/records', json=body(A, start_at='11:00')))
    assert_payroll_conflict(client.put(f'{BASE}/records/{record}', json=body(A, end_at='19:00')))
    assert_payroll_conflict(client.put(f'{BASE}/records/{record}', json=body(B, end_at='19:00')))
    assert_payroll_conflict(client.put(f'{BASE}/records/{record_b}', json=body(A, end_at='20:00')))
    assert_payroll_conflict(client.delete(f'{BASE}/records/{record}'))
    approval = client.post(f'{BASE}/corrections/req-a/approve', json={'version': 1, 'reason': '확인'})
    assert_payroll_conflict(approval)
    assert approval.json()['detail']['payroll_impact'] == [
        {'id': 'paid-a', 'payroll_month': MONTH + '-01', 'status': 'paid'}]
    assert conn.db.rows[record] == before
    assert conn.correction['status'] == 'pending'

    member = {**USER, 'email': B, 'current_membership': {**USER['current_membership'], 'role': 'member'}}
    client.app.dependency_overrides[get_current_user] = lambda: member
    response = client.get(f'{BASE}/month-close?month={MONTH}')
    assert response.status_code == 200
    assert response.json()['payroll_locked_employees'] == []


def test_superseded_confirmed_statement_does_not_lock_employee(attendance):
    client, month, _ = attendance
    record = create(client, A)
    close_month(month)
    month.payroll.append(statement(status='confirmed', statement_payload={'superseded_by': 'replacement'}))
    response = reopen(client)
    assert response.status_code == 200, response.text
    assert response.json()['payroll_locked_employees'] == []
    assert client.put(f'{BASE}/records/{record}', json=body(A, end_at='19:00')).status_code == 200


def test_confirmed_month_blocks_both_employees(attendance):
    client, month, _ = attendance
    records = {employee: create(client, employee) for employee in (A, B)}
    close_month(month)
    month.payroll.append(statement())
    for employee, record in records.items():
        for response in (client.post(BASE + '/records', json=body(employee, start_at='11:00')),
                         client.put(f'{BASE}/records/{record}', json=body(employee, end_at='19:00'))):
            assert response.status_code == 409
            assert '근태는 확정되었습니다' in response.json()['detail']
