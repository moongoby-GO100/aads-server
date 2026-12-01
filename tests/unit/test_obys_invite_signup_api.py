"""초대 공개 조회와 수락 세션 회귀: 운영 DB 없이 실제 함수 본문 실행."""
import ast
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import logging
import threading
import unittest
from unittest.mock import patch
import sys


class HTTPException(Exception):
    def __init__(self, status_code, detail):
        self.status_code, self.detail = status_code, detail


def functions(path, names, env):
    tree = ast.parse(Path(path).read_text())
    selected = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    for node in selected:
        node.decorator_list = []
    exec(compile(ast.Module(body=selected, type_ignores=[]), path, 'exec'), env)
    return env


def run(coro):
    # All external awaits are deterministic in-memory fakes; no event loop or sockets.
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    raise AssertionError("unexpected asynchronous I/O in isolated test")


SERVICE = 'app/services/yeoljeong_finance_service.py'
API = 'app/api/obys_finance.py'


class InviteSignupTests(unittest.TestCase):
    def service(self):
        invite = dict(token='secret', email='raw@example.com', phone='01012345678',
                      tenant_id='private', name='직원', status='pending',
                      expires_at=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat())
        env = dict(Any=object, HTTPException=HTTPException, datetime=datetime, KST=timezone.utc,
                   _read=lambda _: [invite], _mask_phone=lambda _: "010****5678", _invite_view=lambda row, _: dict(row, business_name='회사',
                   branch='지점', branch_labels=['회사 · 지점'], email_masked='r***@e***', phone_masked='010****5678'))
        functions(SERVICE, {'_find_invite', '_invite_expired', 'resolve_invite', 'public_resolve_invite'}, env)
        return invite, env

    def test_public_success_and_sensitive_allowlist(self):
        _, env = self.service()
        result = env['public_resolve_invite']('secret')
        self.assertEqual(result['business_name'], '회사')
        self.assertFalse({'email', 'phone', 'token', 'tenant_id', 'targets'} & result.keys())

    def test_expired_revoked_missing(self):
        row, env = self.service()
        for status, expiry, code in [('pending', '2000-01-01T00:00:00+00:00', 410),
                                     ('revoked', '', 404)]:
            row.update(status=status, expires_at=expiry)
            with self.assertRaises(HTTPException) as caught:
                env['public_resolve_invite']('secret')
            self.assertEqual(caught.exception.status_code, code)
        with self.assertRaises(HTTPException):
            env['public_resolve_invite']('missing')

    def test_proxy_ip_separation_and_429(self):
        env = dict(Request=object, HTTPException=HTTPException, threading=threading,
                   _invite_public_hits={}, _invite_public_lock=threading.Lock(), _INVITE_PUBLIC_LIMIT=2)
        functions(API, {'_invite_client_ip', '_limit_public_invite'}, env)
        def req(peer, real):
            return SimpleNamespace(client=SimpleNamespace(host=peer), headers={'x-real-ip': real})
        a, b = req('172.18.0.1', '203.0.113.1'), req('172.18.0.1', '203.0.113.2')
        self.assertNotEqual(env['_invite_client_ip'](a), env['_invite_client_ip'](b))
        self.assertEqual(env['_invite_client_ip'](req('203.0.113.3', '1.1.1.1')), '203.0.113.3')
        env['_limit_public_invite'](a); env['_limit_public_invite'](a)
        env['_limit_public_invite'](b)
        with self.assertRaises(HTTPException) as caught:
            env['_limit_public_invite'](a)
        self.assertEqual(caught.exception.status_code, 429)
        self.assertIn('잠시', caught.exception.detail)

    def test_accept_switch_failure_preserves_success(self):
        async def approve(row): return dict(request=row, approved=True)
        async def switch(*_): raise RuntimeError('unavailable')
        async def inline(func, *args): return func(*args)
        env = dict(Any=object, asyncio=SimpleNamespace(to_thread=inline), logger=logging.getLogger(__name__),
                   accept_invite=lambda *_: {'requests': [{'id':'saved', 'tenant_id':'company'}]},
                   _find_invite=lambda _: {'email':'e@example.com', 'tenant_id':'company'},
                   auto_approve_join_request=approve, _auto_approve_summary=lambda _: {'approved':True},
                   join_request_warnings=lambda _: [], _switch_invite_session=switch)
        functions(SERVICE, {'accept_invite_with_auto_approval'}, env)
        result = run(env['accept_invite_with_auto_approval']({'token':'t'}, {}))
        self.assertEqual(result['request']['id'], 'saved')
        self.assertEqual(result['session_switch'], 'failed')

    def test_session_switch_token_and_default(self):
        state = {}
        async def switch(uid, tenant):
            state['default_tenant_id'] = tenant
            return {'user': {'name':'직원'}}
        async def version(_): return 7
        async def archive(*_): return False
        auth = SimpleNamespace(switch_user_tenant=switch, session_version_for=version,
                               create_token=lambda *a, **kw: state.update(kw) or 'new-token')
        env = dict(Any=object, logger=logging.getLogger(__name__), _email=lambda u:u['email'], _archive_invite_personal_tenant=archive)
        functions(SERVICE, {'_switch_invite_session'}, env)
        with patch.dict(sys.modules, {'app':SimpleNamespace(auth=auth)}):
            result = run(env['_switch_invite_session']({'user_id':'u','email':'e','tenant_id':'personal'}, 'company'))
        self.assertEqual(state['default_tenant_id'], 'company')
        self.assertEqual(state['session_version'], 7)
        self.assertEqual(result['token'], 'new-token')
        self.assertEqual(result['tenant_id'], 'company')

    def test_archive_exception_still_returns_company_token(self):
        async def switch(*_): return {'user': {'name': '직원'}}
        async def version(*_): return 8
        async def archive(*_): raise TimeoutError('business DB unavailable')
        auth = SimpleNamespace(switch_user_tenant=switch, session_version_for=version,
                               create_token=lambda *a, **kw: 'company-token')
        env = dict(Any=object, logger=logging.getLogger(__name__), _email=lambda u: u['email'],
                   _archive_invite_personal_tenant=archive)
        functions(SERVICE, {'_switch_invite_session'}, env)
        with patch.dict(sys.modules, {'app': SimpleNamespace(auth=auth)}):
            result = run(env['_switch_invite_session']({'user_id': 'u', 'email': 'e'}, 'company'))
        self.assertEqual(result['token'], 'company-token')
        self.assertEqual(result['tenant_id'], 'company')
        self.assertEqual(result['session_switch'], 'ok')
        self.assertEqual(result['personal_tenant_archive'], 'failed')

    def test_archive_eligible_and_ineligible(self):
        for eligible in (True, False):
            writes = []
            class Conn:
                @asynccontextmanager
                async def transaction(self): yield
                async def fetchrow(self, *_): return {'id':'personal'}
                async def fetchval(self, sql, *_):
                    for condition in ("t.kind='customer'", "interval '24 hours'", "m.role='owner'", 'tenant_invites', "count(*)"):
                        self_outer.assertIn(condition, sql)
                    return eligible
                async def execute(self, sql, *_): writes.append(sql)
            self_outer = self
            class Pool:
                @asynccontextmanager
                async def acquire(self): yield Conn()
            async def pool(): return Pool()
            async def mapped(_): return False
            env = dict(_personal_tenant_has_business=mapped, logger=logging.getLogger(__name__))
            functions(SERVICE, {'_archive_invite_personal_tenant'}, env)
            with patch.dict(sys.modules, {'app':SimpleNamespace(auth=SimpleNamespace(_ensure_pool=pool))}):
                result = run(env['_archive_invite_personal_tenant']('u','personal','company'))
            self.assertEqual(result, eligible)
            self.assertEqual(len(writes), 2 if eligible else 0)
            self.assertFalse(any('DELETE FROM' in sql for sql in writes))


# ── ACCT 운영 앱(app.yeoljeong_main) 인증 미들웨어 통과 ─────────────────
_PUBLIC_RESOLVE = "/api/v1/yeoljeong-finance/employees/invites/public-resolve"


def _acct_client():
    from fastapi.testclient import TestClient
    from app import yeoljeong_main

    return TestClient(yeoljeong_main.app, raise_server_exceptions=False)


def test_acct_public_resolve_wrong_token_is_404_not_401():
    from app.services import yeoljeong_finance_service as svc

    with patch.object(svc, "_read", lambda _name: []):
        res = _acct_client().get(_PUBLIC_RESOLVE, params={"token": "wrong"})
    assert res.status_code == 404
    assert res.json()["detail"] == "초대를 찾을 수 없습니다"


def test_acct_public_resolve_valid_invite_returns_allowlist_only():
    from app.services import yeoljeong_finance_service as svc

    invite = {
        "token": "good-token", "status": "pending", "name": "홍길동", "email": "hong@example.com",
        "phone": "01012345678", "tenant_id": "t-1", "invite_id": "i-1",
        "expires_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
    }
    with patch.object(svc, "_read", lambda _name: [invite]):
        res = _acct_client().get(_PUBLIC_RESOLVE, params={"token": "good-token"})
    assert res.status_code == 200
    body = res.json()["invite"]
    assert set(body) <= {"business_name", "branch", "branch_labels", "name", "email_masked", "phone_masked"}
    assert "token" not in body and "email" not in body and "phone" not in body


def test_acct_resolve_and_accept_still_require_login():
    client = _acct_client()
    assert client.get("/api/v1/yeoljeong-finance/employees/invites/resolve", params={"token": "x"}).status_code == 401
    assert client.post("/api/v1/yeoljeong-finance/employees/invites/accept", json={"token": "x"}).status_code == 401


if __name__ == '__main__':
    unittest.main()
