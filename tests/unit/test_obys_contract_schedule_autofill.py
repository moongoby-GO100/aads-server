"""계약서 근무 일정 자동 생성의 고정 패턴·보존·격리 검증."""
from datetime import date
from pathlib import Path
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
import shutil
import subprocess

import pytest
from fastapi import HTTPException

from app.api import obys_workspaces as api


TENANT = '10000000-0000-0000-0000-000000000001'
OTHER_TENANT = '10000000-0000-0000-0000-000000000002'
STAFF_EMAIL = 'staff@example.test'


@pytest.fixture
def manager():
    return {'tenant_id': TENANT, 'email': 'admin@example.test',
            'current_membership': {'tenant_id': TENANT, 'status': 'active', 'role': 'admin'}}


@pytest.fixture
def contract_storage(monkeypatch):
    # Stub storage while keeping both membership checks and HR tenant filtering in place.
    employee = {'id': 'employee-a', 'tenant_id': TENANT, 'business_id': 'biz-a',
                'email': STAFF_EMAIL, 'status': 'approved', 'employment_status': 'active'}
    hr_rows = [employee]

    def read_hr_file(name):
        assert name == 'employee_join_requests'
        return hr_rows

    monkeypatch.setattr(api.upload_svc, 'list_businesses', AsyncMock(return_value=[{'id': 'biz-a'}]))
    monkeypatch.setattr(api.finance_svc, '_db_available', lambda: False)
    monkeypatch.setattr(api.finance_svc, '_read_file_rows', read_hr_file)
    return hr_rows


def test_daily_schedule():
    result = api.contract_schedule_pattern({'daily_work_schedule': '\n'.join(
        f'{d} 09:00-21:00 (휴게 90분, 실근로 10시간 30분)' for d in '월화수목일')})
    assert set(result) == {0, 1, 2, 3, 6}
    assert all(v == dict(start_time='09:00', end_time='21:00', break_minutes=90, overnight=False) for v in result.values())


def test_overnight_fallback():
    result = api.contract_schedule_pattern({'work_days': '주 2일(월·화)', 'work_time': '22:00-10:00', 'rest_time': '90분'})
    assert set(result) == {0, 1}
    assert result[0]['overnight'] is True


@pytest.mark.parametrize('terms', [
    {'daily_work_schedule': '해당 없음(용역계약). 회차별 수행 일시는 상호 협의로 정한다.', 'work_time': '22:00~익일 10:00'},
    {'work_days': '주 5일', 'work_time': '09:00-18:00', 'rest_time': '60분'},
    {'daily_work_schedule': '월 29:00-18:00 (휴게 60분)'},
])
def test_no_inferred_days(terms):
    assert api.contract_schedule_pattern(terms) == {}


class Connection:
    def __init__(self, terms):
        self.calls = []
        self.terms = terms

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        if 'yeoljeong_contracts' in sql:
            return [dict(employee_email='staff@example.test', employee_name='직원', contract_type='regular',
                         signed_at='2026-10-01', contract_payload=self.terms)]
        return [dict(employee_email='staff@example.test', work_date=date(2026, 10, 26))]

    async def fetchval(self, sql, *args):
        assert 'FROM obys_attendance_month_closes' in sql
        return None

    async def execute(self, sql, *args):
        assert 'pg_advisory_xact_lock' in sql
        assert args[0] in {'obys-schedule:biz-a:staff@example.test', 'correction:biz-a'}
        return 'SELECT 1'

    async def close(self):
        pass


@pytest.mark.asyncio
async def test_preserve_existing_and_scope(monkeypatch, manager, contract_storage):
    conn = Connection({'daily_work_schedule': '월 09:00-21:00 (휴게 90분)'})
    monkeypatch.setattr(api.upload_svc, '_connect', AsyncMock(return_value=conn))
    save = AsyncMock()
    monkeypatch.setattr(api, '_save_work_schedule', save)
    payload = api.ContractSchedulesIn(date_from='2026-10-26', date_to='2026-10-26')
    result = await api._contract_schedules('biz-a', payload, manager, apply=True)
    assert result['employees'][0]['skipped'] == 1
    save.assert_not_awaited()
    sql, args = conn.calls[0]
    assert 'tenant_id=$1::uuid AND business_id=$2' in sql
    assert "status='signed' AND deleted_at IS NULL" in sql
    assert args == (TENANT, 'biz-a', [])
    sql, args = conn.calls[1]
    assert 'business_id=$1 AND deleted_at IS NULL' in sql
    assert args == ('biz-a', date(2026, 10, 26), date(2026, 10, 26))


@pytest.mark.asyncio
async def test_freelancer_reason(monkeypatch, manager, contract_storage):
    conn = Connection({'daily_work_schedule': '상호 협의', 'work_time': '회차별 22:00~익일 10:00'})
    monkeypatch.setattr(api.upload_svc, '_connect', AsyncMock(return_value=conn))
    payload = api.ContractSchedulesIn(date_from='2026-10-26', date_to='2026-10-26')
    result = await api._contract_schedules('biz-a', payload, manager)
    assert result['applied'] is False
    employee = result['employees'][0]
    assert employee['created'] == 0 and employee['unparseable'] == 1
    assert '직접 등록' in employee['reason']
    assert '회차별 22:00~익일 10:00' in employee['basis']


def test_selects_and_design():
    html = Path('app/static/apps/obys/admin.html').read_text()
    assert '<select class="field" name="employee_name"' in html
    assert '<select class="field" name="branch"' in html
    assert '<select class="field" id="peopleSearch"' in html
    assert '.people-screen' in html
    doc = Path('docs/design/20261030_ACCT_오비서 디자인 시스템.md').read_text()
    assert '44px' in doc and 'obys-design-system' in doc


def test_browser_script_syntax(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node 없음')
    import re
    html = Path('app/static/apps/obys/admin.html').read_text()
    script = tmp_path / 'admin.js'
    script.write_text('\n'.join(re.findall(r'<script>(.*?)</script>', html, re.S)))
    subprocess.run([node, '--check', str(script)], check=True, capture_output=True)


@pytest.mark.asyncio
async def test_contract_dates_and_overwrite(monkeypatch, manager, contract_storage):
    conn = Connection({'daily_work_schedule': '\n'.join(f'{day} 09:00-21:00 (휴게 90분)' for day in '일월화'),
                       'start_date': '2026-10-26', 'end_date': '2026-10-26'})
    monkeypatch.setattr(api.upload_svc, '_connect', AsyncMock(return_value=conn))
    save = AsyncMock(return_value={'id': 'existing'})
    monkeypatch.setattr(api, '_save_work_schedule', save)
    payload = api.ContractSchedulesIn(date_from='2026-10-25', date_to='2026-10-28', overwrite=True)
    result = await api._contract_schedules('biz-a', payload, manager, apply=True)
    assert result['employees'][0]['updated'] == 1
    assert save.await_count == 1
    assert save.call_args.args[2].work_date == date(2026, 10, 26)
    assert save.call_args.kwargs == {'preserve_existing': False}
    assert save.call_args.args[2].memo == '계약서 기준(서명일 2026-10-01)'


@pytest.mark.asyncio
async def test_contract_dates_stop_at_separation_and_ignore_foreign_hr_rows(monkeypatch, manager, contract_storage):
    employee = contract_storage[0]
    contract_storage.extend([
        {**employee, 'id': 'other-tenant', 'tenant_id': OTHER_TENANT},
        {**employee, 'id': 'other-business', 'business_id': 'biz-other'},
    ])
    employee.update(employment_status='separated', last_work_date='2026-10-26')
    conn = Connection({'daily_work_schedule': '\n'.join(f'{day} 09:00-21:00 (휴게 90분)' for day in '월화')})
    monkeypatch.setattr(api.upload_svc, '_connect', AsyncMock(return_value=conn))
    save = AsyncMock(return_value={'id': 'last-day'})
    monkeypatch.setattr(api, '_save_work_schedule', save)
    payload = api.ContractSchedulesIn(date_from='2026-10-26', date_to='2026-10-27', overwrite=True)

    preview = await api._contract_schedules('biz-a', payload, manager)
    assert [row['work_date'] for row in preview['employees'][0]['schedules']] == ['2026-10-26']
    save.assert_not_awaited()
    applied = await api._contract_schedules('biz-a', payload, manager, apply=True)
    assert applied['employees'][0]['skipped'] == 1
    save.assert_awaited_once()
    assert save.call_args.args[2].work_date == date(2026, 10, 26)


@pytest.mark.asyncio
@pytest.mark.parametrize('membership', [
    None,
    {'tenant_id': TENANT, 'status': 'inactive', 'role': 'admin'},
    {'tenant_id': OTHER_TENANT, 'status': 'active', 'role': 'admin'},
    {'tenant_id': TENANT, 'status': 'active', 'role': 'member'},
])
async def test_admin_denied_before_database(monkeypatch, manager, membership):
    connect = AsyncMock()
    businesses = AsyncMock()
    monkeypatch.setattr(api.upload_svc, 'list_businesses', businesses)
    monkeypatch.setattr(api.upload_svc, '_connect', connect)
    payload = api.ContractSchedulesIn(date_from='2026-10-26', date_to='2026-10-26')
    with pytest.raises(HTTPException) as error:
        await api._contract_schedules('biz-a', payload, {**manager, 'current_membership': membership}, apply=True)
    assert error.value.status_code == 403
    businesses.assert_not_awaited()
    connect.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_insert_preserves_manual_schedule(monkeypatch):
    class InsertConnection:
        async def execute(self, sql, *args):
            assert 'pg_advisory_xact_lock' in sql
            assert args[0] in {'correction:biz-a', 'obys-schedule:biz-a:staff@example.test'}
            return 'SELECT 1'

        async def fetchval(self, sql, *args):
            assert 'FROM obys_attendance_month_closes' in sql
            return None

        async def fetch(self, sql, *args):
            assert 'FROM yeoljeong_payroll_statements' in sql
            return []

        async def fetchrow(self, sql, *args):
            assert 'DO NOTHING RETURNING *' in sql
            assert 'DO UPDATE' not in sql
            return None
    monkeypatch.setattr(api.upload_svc, '_actor', lambda u: 'actor')
    audit = AsyncMock()
    monkeypatch.setattr(api, '_attendance_audit', audit)
    result = await api._save_work_schedule(InsertConnection(), 'biz-a', api.WorkScheduleIn(
        employee_email='staff@example.test', work_date='2026-10-26', start_time='09:00', end_time='18:00'),
        {'tenant_id': '00000000-0000-0000-0000-000000000001'}, preserve_existing=True)
    assert result is None
    audit.assert_not_awaited()


def test_hour_break_and_daily_priority():
    assert api.contract_schedule_pattern({'work_days': '월·화', 'work_time': '22:00-10:00',
        'rest_time': '1시간 30분'})[0]['break_minutes'] == 90
    result = api.contract_schedule_pattern({'daily_work_schedule': '월 09:00-21:00 (휴게 90분, 실근로 10시간 30분)',
        'work_days': '화·수', 'work_time': '10:00-18:00', 'rest_time': '60분'})
    assert set(result) == {0} and result[0]['break_minutes'] == 90


@pytest.mark.asyncio
async def test_http_preview_apply_and_foreign_business(monkeypatch, manager):
    import httpx
    from fastapi import FastAPI
    from app.auth import get_current_user
    app = FastAPI()
    app.include_router(api.router)
    async def current_user():
        return manager
    app.dependency_overrides[get_current_user] = current_user
    handler = AsyncMock(return_value={'employees': [], 'applied': False})
    monkeypatch.setattr(api, '_contract_schedules', handler)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        path = '/workspaces/biz-a/attendance/schedules/from-contracts'
        assert (await client.get(path, params={'from': '2026-10-01', 'to': '2026-10-31'})).status_code == 200
        assert handler.call_args.args[1].date_from == date(2026, 10, 1)
        assert (await client.post(path, json={'from': '2026-10-01', 'to': '2026-10-31',
                                             'employee_emails': ['staff@example.test']})).status_code == 200
        assert handler.call_args.kwargs == {'apply': True}
        assert handler.call_args.args[1].overwrite is False
    # Real service must reject a foreign business before connecting to contract storage.
    monkeypatch.undo()
    monkeypatch.setattr(api.upload_svc, 'list_businesses', AsyncMock(return_value=[{'id': 'biz-a'}]))
    connect = AsyncMock()
    monkeypatch.setattr(api.upload_svc, '_connect', connect)
    with pytest.raises(HTTPException) as error:
        await api._contract_schedules('foreign', api.ContractSchedulesIn(date_from='2026-10-01', date_to='2026-10-31'), manager)
    assert error.value.status_code == 403
    connect.assert_not_awaited()
