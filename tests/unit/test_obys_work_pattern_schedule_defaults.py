"""근태설정(work_pattern)을 근무표 만들기 기본값으로 쓰는 경로 검증."""
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import date, time
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api import obys_workspaces as api

EMAIL = 'staff@example.test'
SETTING = {'weekdays': [0, 2], 'start_time': '22:00', 'end_time': '10:00'}
FREELANCE = {'daily_work_schedule': '해당 없음(용역계약). 회차별 상호 협의', 'rest_time': '90분'}
FIXED = {'daily_work_schedule': '화 09:00-18:00 (휴게 60분)'}
USER = {'role': 'owner'}


class Connection:
    def __init__(self, terms):
        self.contracts = [] if terms is None else [dict(
            id='c1', employee_email=EMAIL, employee_name='직원', contract_type='freelancer',
            signed_at='2026-10-01', contract_payload=terms)]
        self.statements = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetch(self, sql, *args):
        self.statements.append(sql)
        if 'yeoljeong_contracts' in sql:
            assert 'tenant_id=$1::uuid AND business_id=$2' in sql
            assert args[:2] == ('tenant-a', 'biz-a')
            return self.contracts
        return []

    async def fetchval(self, sql, *args):
        return None

    async def execute(self, sql, *args):
        self.statements.append(sql)
        return 'SELECT 1'

    async def close(self):
        pass


@pytest.fixture
def env(monkeypatch):
    def build(terms=FREELANCE, setting=SETTING, **employee):
        conn = Connection(terms)
        record = dict(id='e1', email=EMAIL, status='approved', business_id='biz-a', **employee)
        if setting is not None:
            record['work_pattern'] = setting
        monkeypatch.setattr(api, '_require_attendance_admin', lambda u: None)
        monkeypatch.setattr(api, '_schedule_business', AsyncMock())
        monkeypatch.setattr(api.upload_svc, '_tenant', lambda u: 'tenant-a')
        monkeypatch.setattr(api.upload_svc, '_connect', AsyncMock(return_value=conn))
        monkeypatch.setattr(api.finance_svc, '_read_hr', lambda name, user: [record])
        written = {}

        async def write(business_id, payloads, user, schedule_id=None, **kwargs):
            written.update(payloads=payloads, **kwargs)
            return [p.model_dump(mode='json') for p in payloads]
        monkeypatch.setattr(api, '_write_work_schedules', write)
        return conn, written
    return build


def bulk(**extra):
    return api.WorkScheduleBulkIn(employees=[{'employee_email': EMAIL}],
                                  date_from='2026-11-02', date_to='2026-11-08', **extra)


async def contract_schedules(**kwargs):
    return (await api._contract_schedules(
        'biz-a', api.ContractSchedulesIn(date_from='2026-11-02', date_to='2026-11-08'), USER, **kwargs))['employees'][0]


NO_CONTRACT = api.contract_schedule_suggestion({}, {})[0]


def source(weekdays, clock, rest):
    return {'weekdays': weekdays, 'time': clock, 'start_time': clock, 'end_time': clock, 'break_minutes': rest}


@pytest.mark.parametrize('start,end,minutes', [('22:00', '10:00', 720), ('09:00', '18:00', 540), ('23:00', '01:00', 120)])
def test_overnight_minutes(start, end, minutes):
    setting = api.work_pattern_fields({'weekdays': [0], 'start_time': start, 'end_time': end})
    value, _, reason = api.merge_schedule_fields(0, {}, NO_CONTRACT, setting)
    assert reason is None
    assert api.attendance_worked_minutes(value['start_time'], value['end_time'], 0) == minutes
    assert api.attendance_worked_minutes(value['start_time'], value['end_time'], 90) == minutes - 90


@pytest.mark.parametrize('setting,reason', [
    (None, None), ({}, None), ({'weekdays': [0], 'start_time': '', 'end_time': ''}, None),
    ({'weekdays': [0], 'start_time': '09:00', 'end_time': '09:00'}, 'work_pattern_start_equals_end')])
def test_unusable_setting(setting, reason):
    fields = api.work_pattern_fields(setting)
    assert (fields['start_time'], fields['end_time'], fields['skipped_reason']) == (None, None, reason)
    assert api.merge_schedule_fields(0, {}, NO_CONTRACT, fields)[2] == reason


SAME = {'weekdays': [0], 'start_time': '09:00', 'end_time': '09:00'}


@pytest.mark.asyncio
@pytest.mark.parametrize('extra', [{}, {'weekdays': [0]}, {'start_time': '08:00'}])
async def test_bulk_start_equals_end_is_reported_not_dropped(env, extra):
    _, written = env(setting=SAME)
    result = await api.bulk_work_schedules('biz-a', bulk(**extra), USER)
    assert result['count'] == 0
    assert result['employees'][0]['skipped_reason'] == 'work_pattern_start_equals_end'
    assert not written  # 건너뛴 직원의 기존 일정은 저장도 정리도 하지 않는다


@pytest.mark.asyncio
async def test_bulk_skipped_employee_is_excluded_from_replacement(env, monkeypatch):
    _, written = env(terms=None)
    records = [dict(id='e1', email=EMAIL, status='approved', business_id='biz-a', work_pattern=SETTING),
               dict(id='e2', email='same@example.test', status='approved', business_id='biz-a', work_pattern=SAME)]
    monkeypatch.setattr(api.finance_svc, '_read_hr', lambda name, user: records)
    payload = api.WorkScheduleBulkIn(
        employees=[{'employee_email': EMAIL}, {'employee_email': 'same@example.test'}],
        date_from='2026-11-02', date_to='2026-11-08', weekdays=[0])
    result = await api.bulk_work_schedules('biz-a', payload, USER)
    assert [e.get('skipped_reason') for e in result['employees']] == [None, 'work_pattern_start_equals_end']
    assert [p.employee_email for p in written['payloads']] == [EMAIL]
    assert [e.employee_email for e in written['replace_pattern'].employees] == [EMAIL]


@pytest.mark.asyncio
async def test_bulk_request_time_ignores_start_equals_end_setting(env):
    _, written = env(setting=SAME)
    result = await api.bulk_work_schedules('biz-a', bulk(start_time='09:00', end_time='18:00'), USER)
    assert result['count'] == 1 and 'skipped_reason' not in result['employees'][0]


@pytest.mark.asyncio
async def test_from_contracts_start_equals_end_is_reported(env):
    env(setting=SAME)
    result = await contract_schedules()
    assert result['skipped_reason'] == 'work_pattern_start_equals_end'
    assert result['schedules'] == [] and '건너뛰었습니다' in result['reason']


@pytest.mark.asyncio
@pytest.mark.parametrize('terms', [FREELANCE, None])
async def test_bulk_weekdays_only_setting_with_request_time(env, terms):
    _, written = env(terms=terms, setting={'weekdays': [0], 'start_time': '', 'end_time': ''})
    result = await api.bulk_work_schedules(
        'biz-a', bulk(start_time='09:00', end_time='18:00', break_minutes=60), USER)
    assert [(p.work_date, p.start_time, p.end_time) for p in written['payloads']] == [
        (date(2026, 11, 2), time(9), time(18))]
    assert result['employees'][0]['pattern_source'] == source('work_pattern', 'request', 'request')


@pytest.mark.asyncio
async def test_bulk_contract_weekdays_with_work_pattern_time(env):
    _, written = env(terms={'work_days': '금', 'rest_time': '60분'},
                     setting={'weekdays': [0], 'start_time': '09:00', 'end_time': '18:00'})
    result = await api.bulk_work_schedules('biz-a', bulk(), USER)
    assert [(p.work_date.day, p.start_time, p.break_minutes) for p in written['payloads']] == [(6, time(9), 60)]
    assert result['employees'][0]['pattern_source'] == source('contract', 'work_pattern', 'contract')


@pytest.mark.asyncio
async def test_bulk_contract_time_beats_work_pattern_time(env):
    _, written = env(terms={'daily_work_schedule': '회차별 상호 협의', 'work_time': '13:00~17:00'})
    result = await api.bulk_work_schedules('biz-a', bulk(), USER)
    assert all((p.start_time, p.end_time) == (time(13), time(17)) for p in written['payloads'])
    assert result['employees'][0]['pattern_source'] == source('work_pattern', 'contract', None)


@pytest.mark.asyncio
async def test_bulk_omitted_break_is_filled_when_defaults_apply(env):
    _, written = env(terms=FIXED)
    result = await api.bulk_work_schedules('biz-a', bulk(weekdays=[1], start_time='10:00'), USER)
    assert [(p.end_time, p.break_minutes) for p in written['payloads']] == [(time(18), 60)]
    assert result['employees'][0]['pattern_source'] == {
        'weekdays': 'request', 'time': 'request+contract', 'start_time': 'request',
        'end_time': 'contract', 'break_minutes': 'contract'}
    # 요일·시각을 모두 보내도 생략한 휴게는 독립적으로 계약 휴게를 채운다.
    result = await api.bulk_work_schedules('biz-a', bulk(weekdays=[1], start_time='10:00', end_time='19:00'), USER)
    assert [(p.work_date.day, p.start_time, p.end_time, p.break_minutes) for p in written['payloads']] == [
        (3, time(10), time(19), 60)]
    assert result['employees'][0]['pattern_source'] == source('request', 'request', 'contract')
    assert written['replace_pattern'] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize('extra', [{'weekdays': [1], 'start_time': '10:00', 'end_time': '19:00'},
                                   {'weekdays': [1]}, {}])
async def test_bulk_explicit_zero_break_is_kept(env, extra):
    _, written = env(terms=FIXED)
    result = await api.bulk_work_schedules('biz-a', bulk(**extra, break_minutes=0), USER)
    assert [p.break_minutes for p in written['payloads']] == [0]
    assert result['employees'][0]['pattern_source']['break_minutes'] == 'request'


@pytest.mark.asyncio
@pytest.mark.parametrize('terms', [FREELANCE | {'rest_time': ''}, None])
async def test_bulk_omitted_break_without_any_source_stays_zero(env, terms):
    _, written = env(terms=terms, setting=None)
    result = await api.bulk_work_schedules('biz-a', bulk(weekdays=[1], start_time='10:00', end_time='19:00'), USER)
    assert [p.break_minutes for p in written['payloads']] == [0]
    assert result['employees'][0]['pattern_source'] == source('request', 'request', None)


@pytest.mark.parametrize('clock', ['09:00', '00:00'])
def test_saving_start_equals_end_is_rejected(clock):
    with pytest.raises(HTTPException) as error:
        api.finance_svc._normalize_work_pattern({'weekdays': [0], 'start_time': clock, 'end_time': clock})
    assert (error.value.status_code, error.value.detail) == (422, '시작과 종료 시각이 같습니다')


@pytest.mark.asyncio
async def test_from_contracts_uses_work_pattern_without_touching_contract(env, monkeypatch):
    conn, _ = env()
    before = deepcopy(conn.contracts)
    save = AsyncMock(return_value={'id': 's'})
    monkeypatch.setattr(api, '_save_work_schedule', save)
    result = await contract_schedules(apply=True)
    assert result['pattern_source'] == source('work_pattern', 'work_pattern', 'contract')
    assert (result['created'], result['unparseable']) == (2, 0)
    assert '근태설정' in result['reason']
    assert result['suggested']['workdays'] == [0, 2]
    assert result['suggested']['default']['start_time'] == '22:00'
    assert result['filled_from_contract']['근무요일'] is False
    items = [call.args[2] for call in save.await_args_list]
    assert [i.work_date for i in items] == [date(2026, 11, 2), date(2026, 11, 4)]
    assert all((i.start_time, i.end_time, i.break_minutes) == (time(22), time(10), 90) for i in items)
    assert api.attendance_worked_minutes(items[0].start_time, items[0].end_time, items[0].break_minutes) == 630
    assert all('work_pattern' in i.memo for i in items)
    # 계약서 본문·서명 데이터는 읽기만 한다.
    assert conn.contracts == before
    assert not [s for s in conn.statements if 'yeoljeong_contracts' in s and not s.lstrip().startswith('SELECT')]


@pytest.mark.asyncio
async def test_from_contracts_prefers_contract(env):
    env(terms=FIXED)
    result = await contract_schedules()
    assert result['pattern_source'] == source('contract', 'contract', 'contract')
    assert [s['work_date'] for s in result['schedules']] == ['2026-11-03']


@pytest.mark.asyncio
async def test_from_contracts_without_setting_is_unchanged(env):
    env(setting=None)
    result = await contract_schedules()
    assert result['pattern_source'] is None and result['pattern'] == {}
    assert (result['created'], result['unparseable']) == (0, 1)
    assert '직접 등록' in result['reason']


@pytest.mark.asyncio
async def test_unapproved_or_other_business_setting_is_ignored(env, monkeypatch):
    env()
    for change in ({'status': 'pending'}, {'business_id': 'biz-mia'}):
        record = dict(id='e1', email=EMAIL, status='approved', business_id='biz-a', work_pattern=SETTING)
        record.update(change)
        monkeypatch.setattr(api.finance_svc, '_read_hr', lambda name, user, r=record: [r])
        assert (await contract_schedules())['pattern_source'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('terms', [FREELANCE, None])
async def test_bulk_defaults_to_work_pattern(env, terms):
    conn, written = env(terms=terms)
    before = deepcopy(conn.contracts)
    result = await api.bulk_work_schedules('biz-a', bulk(), USER)
    assert result['employees'] == [{'employee_email': EMAIL, 'pattern_source': source(
        'work_pattern', 'work_pattern', 'contract' if terms else None)}]
    assert result['count'] == 2
    assert all((p.start_time, p.end_time) == (time(22), time(10)) for p in written['payloads'])
    assert written['payloads'][0].break_minutes == (90 if terms else 0)
    assert written['replace_pattern'] is None  # 기본값 요일로 기존 일정을 지우지 않는다
    assert conn.contracts == before


@pytest.mark.asyncio
async def test_bulk_priority_request_contract_work_pattern(env):
    _, written = env(terms=FIXED)
    result = await api.bulk_work_schedules('biz-a', bulk(), USER)
    assert result['employees'][0]['pattern_source'] == source('contract', 'contract', 'contract')
    assert [(p.work_date.day, p.start_time, p.break_minutes) for p in written['payloads']] == [(3, time(9), 60)]
    result = await api.bulk_work_schedules(
        'biz-a', bulk(weekdays=[4], start_time='13:00', end_time='15:00', break_minutes=0), USER)
    assert result['employees'][0]['pattern_source'] == source('request', 'request', 'request')
    assert [(p.work_date.day, p.start_time, p.break_minutes) for p in written['payloads']] == [(6, time(13), 0)]
    assert written['replace_pattern'] is not None
    # 요청 요일이 계약에 없으면 근태설정 시각을 쓴다.
    result = await api.bulk_work_schedules('biz-a', bulk(weekdays=[4]), USER)
    assert result['employees'][0]['pattern_source'] == source('request', 'work_pattern', 'contract')
    assert written['payloads'][0].start_time == time(22)


@pytest.mark.asyncio
async def test_bulk_request_values_override_defaults(env):
    _, written = env()
    result = await api.bulk_work_schedules('biz-a', bulk(start_time='20:00', break_minutes=30), USER)
    assert result['employees'][0]['pattern_source'] == {
        'weekdays': 'work_pattern', 'time': 'request+work_pattern', 'start_time': 'request',
        'end_time': 'work_pattern', 'break_minutes': 'request'}
    assert all((p.start_time, p.end_time, p.break_minutes) == (time(20), time(10), 30) for p in written['payloads'])


@pytest.mark.asyncio
@pytest.mark.parametrize('extra', [{}, {'weekdays': [0]}])
async def test_bulk_without_any_pattern_still_errors(env, extra):
    _, written = env(setting=None)
    with pytest.raises(HTTPException) as error:
        payloads = await api._expand_default_schedules('biz-a', bulk(**extra), USER)
        api._schedule_values(payloads[0][0])  # 시각 없는 행은 기존 저장 검증이 422 로 막는다
    assert error.value.status_code == 422
    assert not written


@pytest.mark.asyncio
async def test_bulk_defaults_respect_separation(env):
    _, written = env(employment_status='separated', last_work_date='2026-11-02')
    await api.bulk_work_schedules('biz-a', bulk(), USER)
    assert [p.work_date.day for p in written['payloads']] == [2]
