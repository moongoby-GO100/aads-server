"""야간 근무와 기존 열람 권한 회귀 검증."""
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from app.services import obys_attendance_anomalies as svc
from app.api import obys_attendance_corrections as api


def row(id='r1', start='22:00', end='06:00', email='me@x', **kw):
    return dict(id=id, employee_email=email, employee_name='직원', work_date=date(2026, 10, 2),
                start_at=time.fromisoformat(start), end_at=time.fromisoformat(end),
                check_in_at=kw.get('check_in_at'), check_out_at=kw.get('check_out_at'),
                status=kw.get('status', 'approved'), deleted_at=kw.get('deleted_at'))


class DB:
    def __init__(self, rows=()):
        self.rows = rows
        self.queries = []
        self.close = AsyncMock()

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetch(self, sql, *args):
        self.queries.append((sql, args))
        assert "business_id=$1" in sql and "deleted_at IS NULL" in sql and "status<>'rejected'" in sql
        assert args[0] == 'biz'
        return [r for r in self.rows if r['status'] != 'rejected' and r['deleted_at'] is None
                and (len(args) < 4 or r['employee_email'].lower() == args[3])]


@pytest.mark.asyncio
@pytest.mark.parametrize('start,end,kinds', [('22:00','06:00',[]), ('20:00','12:00',['overlong']),
    ('09:00','09:00',['order_reversed']), ('08:00','22:00',[]), ('08:00','22:01',['overlong'])])
async def test_wall(start, end, kinds):
    result = await svc.detect(DB([row(start=start, end=end)]), 'biz', '2026-10')
    assert [i['kind'] for i in result['items']] == kinds


@pytest.mark.asyncio
async def test_clock_and_open_record():
    a = datetime(2026, 10, 2, 9, tzinfo=timezone.utc)
    b = datetime(2026, 10, 2, 8, tzinfo=timezone.utc)
    result = await svc.detect(DB([row(check_in_at=a, check_out_at=b)]), 'biz', '2026-10')
    assert result['counts'] == {'order_reversed': 1}
    result = await svc.detect(DB([row(start='08:00', end='23:00', check_in_at=a), row('r2')]), 'biz', '2026-10')
    assert result['items'] == []


@pytest.mark.asyncio
async def test_overlap_and_grouping():
    result = await svc.detect(DB([row(), row('r2', '23:00', '01:00')]), 'biz', '2026-10')
    assert result['counts'] == {'duplicate': 2}
    assert {i['record_id'] for i in result['items']} == {'r1', 'r2'}
    for rows in ([row(start='09:00',end='12:00'),row('r2','13:00','18:00')],
                 [row(),row('r2',email='other@x')],
                 [row(start='09:00',end='12:00'),row('r2','12:00','18:00')]):
        assert (await svc.detect(DB(rows), 'biz', '2026-10'))['items'] == []


@pytest.mark.asyncio
async def test_filters_and_invalid_month():
    db = DB([row(status='rejected'),row('r2',deleted_at=datetime.now())])
    assert (await svc.detect(db,'biz','2026-10'))['items'] == []
    assert (await svc.detect(db,'biz','2026-10',''))['items'] == []
    with pytest.raises(HTTPException) as err:
        await svc.detect(db,'biz','2026-13')
    assert err.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize('role', ['owner','admin','member','viewer'])
async def test_api_permissions(monkeypatch, role):
    ws = api.ws
    monkeypatch.setattr(ws.upload_svc, 'tenant_session_for_user', lambda u: {'permissions': {'role': role}})
    monkeypatch.setattr(ws, '_clock_business', AsyncMock())
    monkeypatch.setattr(ws.upload_svc, '_tenant', lambda u: 'tenant')
    db = DB([row(start='09:00',end='09:00'),row('r2','09:00','09:00',email='other@x')])
    monkeypatch.setattr(ws.upload_svc, '_connect', AsyncMock(return_value=db))
    monkeypatch.setattr(ws.upload_svc, '_require_business', AsyncMock())
    user = {'email':'ME@X'}
    if role == 'viewer':
        for call in (api.get_anomalies('biz','2026-10',user), api.get_month_close('biz','2026-10',user)):
            with pytest.raises(HTTPException) as err:
                await call
            assert err.value.status_code == 403
        ws._clock_business.assert_not_awaited()
        return
    result = await api.get_anomalies('biz','2026-10',user)
    assert len(result['items']) == (1 if role == 'member' else 2)
    sql, args = db.queries[-1]
    if role == 'member':
        assert 'lower(employee_email)=$4' in sql and args[3] == 'me@x'
    else:
        assert len(args) == 3
    db.close.assert_awaited_once()
    ws.upload_svc._require_business.assert_awaited_once_with(db,'tenant','biz')
    ws.upload_svc._require_business.side_effect = HTTPException(403,'다른 사업자')
    with pytest.raises(HTTPException) as err:
        await api.get_anomalies('biz','2026-10',user)
    assert err.value.status_code == 403
