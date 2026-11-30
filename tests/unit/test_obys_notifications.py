import asyncio
import json
import subprocess
import sys
from datetime import date, datetime, time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

if __name__ == '__main__':
    import importlib.util
    spec = importlib.util.spec_from_file_location('obys_notifications', 'app/services/obys_notifications.py')
    svc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(svc)
else:
    from app.services import obys_notifications as svc


def test_registry_and_private_payload():
    assert len(svc.NOTIFICATION_TYPES) == 7
    for key, kind in svc.NOTIFICATION_TYPES.items():
        assert {'name', 'body', 'url', 'target', 'default_on', 'type_key'} <= kind.keys()
        payload = svc.notification_payload(key, 'biz &/?')
        assert 'obys_clock_business_id=biz+' in payload['url']
        assert '@' not in payload['body']


def test_midnight_schedule():
    row = dict(kind='work', work_date=date(2026, 11, 30), start_time=time(22), end_time=time(6))
    assert svc.due_types(row, datetime(2026, 11, 30, 22, 1, tzinfo=svc.KST)) == ['attendance_check_in_reminder']
    assert svc.due_types(row, datetime(2026, 12, 1, 6, 1, tzinfo=svc.KST)) == ['attendance_check_out_reminder']
    assert not svc.due_types(row, datetime(2026, 11, 30, 6, 1, tzinfo=svc.KST))
    assert not svc.due_types(row, datetime(2026, 12, 1, 6, 5, tzinfo=svc.KST))
    assert not svc.due_types(dict(row, kind='off'), datetime.now(svc.KST))


def test_missing_keys(monkeypatch):
    monkeypatch.delenv('OBYS_WEB_PUSH_VAPID_PRIVATE_KEY', raising=False)
    monkeypatch.setenv('OBYS_WEB_PUSH_VAPID_PUBLIC_KEY', 'public')
    assert not svc.configured()
    assert asyncio.run(svc.send('attendance_check_in_reminder', [], {}))['disabled'] == 'vapid_not_configured'
    asyncio.run(svc.scheduler_tick())


def test_atomic_dedup_and_expired(monkeypatch):
    # Isolate the delivery pipeline from the large workspace module and real DB.
    ws = SimpleNamespace(upload_svc=SimpleNamespace(_connect=None))
    monkeypatch.setitem(sys.modules, 'app.api.obys_workspaces', ws)
    import app.api
    monkeypatch.setattr(app.api, 'obys_workspaces', ws, raising=False)
    class Expired(Exception):
        response = SimpleNamespace(status_code=410)
    calls = []
    def webpush(**kwargs):
        calls.append(kwargs)
        raise Expired()
    monkeypatch.setitem(sys.modules, 'pywebpush', SimpleNamespace(webpush=webpush, WebPushException=Expired))
    monkeypatch.setattr(svc, 'configured', lambda: True)
    monkeypatch.setenv('OBYS_WEB_PUSH_VAPID_PRIVATE_KEY', 'test')
    conn = SimpleNamespace(fetch=AsyncMock(side_effect=[[], [{'id': 1, 'subscription': '{}'}], [], [{'id': 1, 'subscription': '{}'}]]),
                           fetchval=AsyncMock(side_effect=[10, None]), execute=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr(ws.upload_svc, '_connect', AsyncMock(return_value=conn))
    async def run():
        await svc.send('notification_test', [('tenant', 'business', 'self@example.test')], {'work_date': date.today()})
        await svc.send('notification_test', [('tenant', 'business', 'self@example.test')], {'work_date': date.today()})
    asyncio.run(run())
    assert len(calls) == 1
    assert conn.execute.call_args_list[0].args[1:] == (1, 410)
    assert '404,410' in conn.execute.call_args_list[0].args[0]
    assert all('ON CONFLICT DO NOTHING RETURNING id' in c.args[0] for c in conn.fetchval.call_args_list)



def test_migration_business_primary_key_reference():
    sql = ''.join(Path('migrations/20261130_obys_notifications.sql').read_text().lower().split())
    assert 'foreignkey(business_id)referencesyeoljeong_business_tenant_mapping(business_id)' in sql
    assert 'foreignkey(business_id,tenant_id)' not in sql
    assert 'referencesyeoljeong_business_tenant_mapping(business_id,tenant_id)' not in sql
    assert 'altertableyeoljeong_business_tenant_mapping' not in sql


def test_approved_employee_with_payload_email(monkeypatch):
    ws = SimpleNamespace(upload_svc=SimpleNamespace(_connect=None))
    monkeypatch.setitem(sys.modules, 'app.api.obys_workspaces', ws)
    import app.api
    monkeypatch.setattr(app.api, 'obys_workspaces', ws, raising=False)
    pushes = []
    monkeypatch.setitem(sys.modules, 'pywebpush', SimpleNamespace(
        webpush=lambda **kwargs: pushes.append(kwargs), WebPushException=type('PushError', (Exception,), {})))
    monkeypatch.setattr(svc, 'configured', lambda: True)
    monkeypatch.setenv('OBYS_WEB_PUSH_VAPID_PRIVATE_KEY', 'test')
    employee = dict(employee_email=None, status='pending',
                    request_payload={'email': ' Payload@Example.Test ', 'status': 'approved'})

    async def fetchval(sql, *args):
        if 'SELECT EXISTS' in sql:
            normalized = ''.join(sql.split())
            assert "lower(trim(COALESCE(NULLIF(request_payload->>'email',''),employee_email)))=$3" in normalized
            assert "COALESCE(NULLIF(request_payload->>'status',''),status)='approved'" in normalized
            assert 'tenant_id=$1ANDbusiness_id=$2' in normalized
            assert 'deleted_atISNULL' in normalized
            email = employee['request_payload'].get('email') or employee['employee_email']
            status = employee['request_payload'].get('status') or employee['status']
            return email.strip().lower() == args[2] and status == 'approved'
        assert 'ON CONFLICT DO NOTHING RETURNING id' in sql
        return 42

    conn = SimpleNamespace(fetch=AsyncMock(side_effect=[
        [{'user_email': 'payload@example.test', 'enabled': True}],
        [{'id': 1, 'subscription': '{}'}]]),
        fetchval=AsyncMock(side_effect=fetchval), execute=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr(ws.upload_svc, '_connect', AsyncMock(return_value=conn))
    result = asyncio.run(svc.send('attendance_check_in_reminder',
        [('tenant', 'business', ' Payload@Example.Test ')], {'work_date': date(2026, 11, 30)}))
    assert result == {'sent': 1}
    assert len(pushes) == 1
    assert conn.fetchval.call_args_list[0].args[1:] == ('tenant', 'business', 'payload@example.test')
    conn.close.assert_awaited_once()


def test_sw_click_deeplink():
    sw = Path('app/static/apps/obys/sw.js').read_text()
    script = r'''
const vm=require('vm'), assert=require('assert');
const handlers={}, opened=[];
const context={URL,Set,Request,Response,fetch,console,
 self:{location:{origin:'https://example.test'},addEventListener:(k,v)=>handlers[k]=v,
 clients:{matchAll:async()=>[],openWindow:async u=>opened.push(u)}}};
vm.runInNewContext(SOURCE,context);
(async()=>{
 let pending;
 handlers.notificationclick({notification:{close(){},data:{url:'/static/apps/obys/clock.html?obys_clock_business_id=abc'}},waitUntil:p=>pending=p});
 await pending; assert.equal(opened[0],'https://example.test/static/apps/obys/clock.html?obys_clock_business_id=abc');
 assert.equal(context.obysNotificationUrl('https://evil.test/x'),'https://example.test/static/apps/obys/clock.html');
 let navigated,focused=false;
 context.self.clients.matchAll=async()=>[{url:'https://example.test/static/apps/obys/clock.html',navigate:async u=>navigated=u,focus:()=>focused=true}];
 handlers.notificationclick({notification:{close(){},data:{url:'/static/apps/obys/clock.html?obys_clock_business_id=next'}},waitUntil:p=>pending=p});
 await pending; assert(navigated.endsWith('=next')); assert(focused);
})().catch(e=>{console.error(e);process.exitCode=1});
'''.replace('SOURCE', json.dumps(sw))
    subprocess.run(['node', '-e', script], check=True)


if __name__ == '__main__':
    # Same assertions can run in minimal sandboxes without pytest or API dependencies.
    import unittest
    from unittest.mock import patch
    class Patches:
        def __init__(self):
            self.items = []
        def apply(self, p):
            p.start()
            self.items.append(p)
        def setenv(self, key, value):
            self.apply(patch.dict('os.environ', {key: value}))
        def delenv(self, key, raising=True):
            import os
            self.apply(patch.dict('os.environ', {k: v for k, v in os.environ.items() if k != key}, clear=True))
        def setitem(self, mapping, key, value):
            self.apply(patch.dict(mapping, {key: value}))
        def setattr(self, obj, key, value, raising=True):
            self.apply(patch.object(obj, key, value, create=not raising))
        def close(self):
            for p in reversed(self.items):
                p.stop()
    class NotificationTests(unittest.TestCase):
        def test_all(self):
            test_migration_business_primary_key_reference()
            test_registry_and_private_payload()
            test_midnight_schedule()
            test_sw_click_deeplink()
            for test in (test_missing_keys, test_atomic_dedup_and_expired, test_approved_employee_with_payload_email):
                patches = Patches()
                try:
                    test(patches)
                finally:
                    patches.close()
    unittest.main()
