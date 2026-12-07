"""Exercise the history SQL and the production HTTP parameter validation."""
import ast
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace
from typing import Literal, Optional
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query
import httpx
import pytest

from app.services.session_auto_approval_history import list_auto_approval_history

TENANT = '00000000-0000-0000-0000-000000000001'
OTHER = '00000000-0000-0000-0000-000000000002'
SESSION = '00000000-0000-0000-0000-000000000003'
SESSION2 = '00000000-0000-0000-0000-000000000004'
DATE = datetime(2026, 12, 7, tzinfo=timezone.utc)


class DB:
    def __init__(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
        CREATE TABLE chat_sessions (id TEXT, tenant_id TEXT, title TEXT);
        CREATE TABLE agent_permission_requests (id TEXT, tenant_id TEXT, requested_by TEXT,
            action_type TEXT, action_summary TEXT, risk_level TEXT, decided_at TEXT, decided_by TEXT);
        ''')
        self.db.executemany('INSERT INTO chat_sessions VALUES (?,?,?)', [
            (SESSION, TENANT, 'First'), (SESSION2, TENANT, 'Second'),
        ])
        self.calls = []

    def add(self, n, tenant=TENANT, session=SESSION, actor='policy:grant', date=DATE, summary='ok'):
        self.db.execute('INSERT INTO agent_permission_requests VALUES (?,?,?,?,?,?,?,?)',
                        (str(UUID(int=n)), tenant, session, 'read', summary, 'low',
                         date.isoformat() if date else None, actor))

    def query(self, sql, args):
        self.calls.append((sql, args))
        sql = re.sub(r'::(?:uuid|text|timestamptz)', '', sql)
        sql = re.sub(r'\$(\d+)', r':p\1', sql)
        values = {f'p{i}': v.isoformat() if isinstance(v, datetime) else str(v) if isinstance(v, UUID) else v
                  for i, v in enumerate(args, 1)}
        return self.db.execute(sql, values)

    async def fetchval(self, sql, *args):
        return self.query(sql, args).fetchone()[0]

    async def fetch(self, sql, *args):
        rows = [dict(row) for row in self.query(sql, args).fetchall()]
        for row in rows:
            if row['decided_at']:
                row['decided_at'] = datetime.fromisoformat(row['decided_at'])
        return rows

    @asynccontextmanager
    async def acquire(self):
        yield self


def run(coro):
    return asyncio.run(coro)


def test_scope_filter_tenant_policy_and_title():
    db = DB()
    db.add(1, summary='x' * 301)
    db.add(2, session=SESSION2)
    db.add(3, tenant=OTHER)
    db.add(4, actor='human')
    db.add(5, session='deleted-session')
    session = run(list_auto_approval_history(db, TENANT, SESSION))
    assert session['total'] == 1
    assert session['items'][0]['session_title'] == 'First'
    assert session['items'][0]['action_summary'] == 'x' * 300
    assert session['next_before_id'] is session['next_before_decided_at'] is None
    all_rows = run(list_auto_approval_history(db, TENANT, SESSION, scope='all'))
    assert all_rows['total'] == 3
    assert {x['session_id'] for x in all_rows['items']} == {SESSION, SESSION2, 'deleted-session'}
    assert all_rows['items'][0]['session_title'] is None
    assert all(TENANT in args and "r.decided_by LIKE 'policy:%'" in sql for sql, args in db.calls)


def test_keyset_same_timestamp_and_null_timestamps():
    db = DB()
    db.add(1, date=None)
    db.add(2, date=None)
    db.add(3)
    db.add(4)
    ids = []
    date = cursor_id = None
    for _ in range(4):
        page = run(list_auto_approval_history(db, TENANT, SESSION, limit=1,
                   before_decided_at=date, before_id=cursor_id))
        assert page['total'] == 4
        ids.append(page['items'][0]['id'])
        date = datetime.fromisoformat(page['next_before_decided_at']) if page['next_before_decided_at'] else None
        cursor_id = UUID(page['next_before_id']) if page['next_before_id'] else None
        if len(ids) < 4:
            assert cursor_id is not None
        else:
            assert date is cursor_id is None
    assert ids == [str(UUID(int=i)) for i in (4, 3, 2, 1)]


def client(monkeypatch, db):
    import app.core.db_pool as pool

    tree = ast.parse(Path('app/routers/chat.py').read_text())
    node = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'get_session_auto_approvals')
    node.decorator_list = []
    async def session_check(session_id, context):
        if str(session_id) != SESSION:
            raise HTTPException(status_code=404)
    def viewer():
        return {'tenant': {'id': TENANT}}
    ns = dict(UUID=UUID, Literal=Literal, Optional=Optional, datetime=datetime, Query=Query,
              Depends=Depends, TenantContext=dict, require_tenant_viewer=viewer,
              HTTPException=HTTPException, _auto_approve_session=session_check,
              _tenant_id=lambda context: context['tenant']['id'])
    exec(compile(ast.Module(body=[node], type_ignores=[]), 'app/routers/chat.py', 'exec'), ns)
    monkeypatch.setattr(pool, 'get_pool', lambda: db)
    app = FastAPI()
    app.add_api_route('/api/v1/chat/sessions/{session_id}/auto-approvals', ns[node.name], methods=['GET'])
    return app


@pytest.mark.parametrize('query', ['limit=0', 'limit=101', 'scope=other',
                                   'before_decided_at=2026-12-07T00:00:00Z',
                                   'before_decided_at=2026-12-07T00:00:00&before_id=00000000-0000-0000-0000-000000000001'])
def test_http_rejects_invalid_queries(monkeypatch, query):
    app = client(monkeypatch, DB())
    async def request():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as c:
            return await c.get(f'/api/v1/chat/sessions/{SESSION}/auto-approvals?{query}')
    assert run(request()).status_code == 422
