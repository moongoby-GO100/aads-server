"""Archive guard SQL contracts plus opt-in isolated PostgreSQL behavior tests."""
import asyncio
import importlib.util
import os
from pathlib import Path
from unittest.mock import AsyncMock
import uuid
from urllib.parse import urlsplit, urlunsplit

import pytest

ROOT = Path(__file__).resolve().parents[2]
NAME = '20261202_goal_archive_actor_guard'
SQL = (ROOT / f'migrations/{NAME}.sql').read_text()
DOWN = (ROOT / f'migrations/rollback/{NAME}.down.sql').read_text()


def test_sql_contract():
    assert "BEFORE UPDATE OF status ON goals" in SQL
    assert "ERRCODE = 'GA001'" in SQL
    assert "interval '7 days'" in SQL
    for activity in ('mockup_review_revisions', 'pipeline_jobs', 'project_document_revisions'):
        assert f"activity := '{activity}'" in SQL
    assert "j.created_at >= cutoff OR j.updated_at >= cutoff" in SQL
    assert "l.goal_id = NEW.id OR m.goal_id = NEW.id" in SQL
    assert "aads.allow_active_goal_archive" in SQL and "THEN 'override'" in SQL
    assert "unattributed app=%s user=%s" in SQL and 'session_user' in SQL
    assert "NULLIF(a.note, '')" in SQL  # merge must preserve override/fallback
    assert "EXCEPTION WHEN others THEN" in SQL
    assert 'DROP TRIGGER IF EXISTS trg_goal_active_archive_guard' in DOWN
    assert 'CREATE OR REPLACE FUNCTION goal_status_audit_capture' in DOWN


def test_python_paths():
    manager = (ROOT / 'app/services/goal_manager.py').read_text()
    assert 'set_goal_status_provenance(conn, source, _audit_actor(actor))' in manager
    assert 'set_goal_status_provenance(conn, "update_goal", _audit_actor(actor))' in manager
    assert 'set_goal_status_provenance(conn, "goal_progress_reopen")' in manager
    triage = (ROOT / 'app/services/goal_triage.py').read_text()
    assert 'set_goal_status_provenance(conn, AUDIT_SOURCE, actor)' in triage
    assert 'message=str(exc)' in triage and '"GA001"' in triage
    assert 'allow_active_goal_archive' not in triage
    tools = (ROOT / 'app/services/tool_executor.py').read_text()
    assert tools.count('set_goal_status_provenance(conn, "db_safe_write")') == 2


SCHEMA = '''
CREATE TABLE goals(id uuid PRIMARY KEY, tenant_id uuid, status text);
CREATE TABLE goal_status_audit(id bigserial PRIMARY KEY, goal_id uuid, old_status text,
 new_status text, changed_at timestamptz, actor text, source text, tenant_id uuid, note text);
CREATE TABLE mockup_review_heads(id uuid, goal_id uuid, tenant_id uuid);
CREATE TABLE mockup_review_revisions(head_id uuid, created_at timestamptz);
CREATE TABLE milestones(id uuid, goal_id uuid);
CREATE TABLE goal_task_links(milestone_id uuid, task_type text, task_id text, goal_id uuid, tenant_id uuid);
CREATE TABLE pipeline_jobs(job_id text, created_at timestamptz, updated_at timestamptz);
CREATE TABLE project_document_revisions(goal_id uuid, tenant_id uuid, created_at timestamptz);
'''


@pytest.mark.parametrize('activity', ['mockup', 'pipeline_created', 'pipeline_updated', 'pipeline_direct', 'document', 'none', 'old', 'override', 'fallback'])
def test_postgres_archive(activity):
    admin_url = os.getenv('GOAL_GRANT_TEST_ADMIN_URL', '')
    if not admin_url:
        pytest.skip('GOAL_GRANT_TEST_ADMIN_URL required for disposable PostgreSQL DB')

    async def check():
        import asyncpg
        name = 'goal_archive_pg_' + uuid.uuid4().hex[:10]
        admin = await asyncpg.connect(admin_url, timeout=5)
        conn = None
        created = False
        try:
            await admin.execute(f'CREATE DATABASE "{name}"')
            created = True
            url = urlunsplit(urlsplit(admin_url)._replace(path='/' + name))
            conn = await asyncpg.connect(url, timeout=5)
            await conn.execute(SCHEMA)
            original = (ROOT / 'migrations/20260930_goal_status_audit_trigger.sql').read_text()
            await conn.execute(original)
            await conn.execute(SQL)
            await conn.execute(SQL)  # idempotent
            g, t, h, m = [uuid.uuid4() for _ in range(4)]
            await conn.execute("INSERT INTO goals VALUES($1,$2,'active')", g, t)
            if activity in ('mockup', 'override'):
                await conn.execute('INSERT INTO mockup_review_heads VALUES($1,$2,$3)', h, g, t)
                await conn.execute('INSERT INTO mockup_review_revisions VALUES($1,now())', h)
            elif activity.startswith('pipeline'):
                await conn.execute('INSERT INTO milestones VALUES($1,$2)', m, g)
                await conn.execute("INSERT INTO goal_task_links VALUES($1,'pipeline_job','job',$2,$3)",
                                   None if activity == 'pipeline_direct' else m,
                                   g if activity == 'pipeline_direct' else None, t)
                if activity == 'pipeline_updated':
                    await conn.execute("INSERT INTO pipeline_jobs VALUES('job',now()-interval '9 days',now())")
                else:
                    await conn.execute("INSERT INTO pipeline_jobs VALUES('job',now(),NULL)")
            elif activity in ('document', 'old'):
                age = 8 if activity == 'old' else 0
                await conn.execute("INSERT INTO project_document_revisions VALUES($1,$2,now()-$3*interval '1 day')", g, t, age)
            if activity in ('mockup', 'pipeline_created', 'pipeline_updated', 'pipeline_direct', 'document'):
                with pytest.raises(asyncpg.PostgresError) as caught:
                    await conn.execute("UPDATE goals SET status='archived' WHERE id=$1", g)
                assert caught.value.sqlstate == 'GA001'
                assert str(g) in str(caught.value)
                assert await conn.fetchval('SELECT status FROM goals WHERE id=$1', g) == 'active'
                assert await conn.fetchval('SELECT count(*) FROM goal_status_audit') == 0
            else:
                async with conn.transaction():
                    if activity == 'override':
                        await conn.execute("SET LOCAL aads.allow_active_goal_archive='1'")
                    await conn.execute("UPDATE goals SET status='archived' WHERE id=$1", g)
                    if activity == 'override':
                        await conn.execute("INSERT INTO goal_status_audit(goal_id,old_status,new_status,note) VALUES($1,'active','archived','app note')", g)
                note = await conn.fetchval('SELECT note FROM goal_status_audit WHERE goal_id=$1', g)
                assert 'unattributed app=' in note and 'user=' in note
                if activity == 'override':
                    assert 'override' in note and 'app note' in note
            await conn.execute(DOWN)
            await conn.execute(DOWN)
        finally:
            if conn:
                await conn.close()
            if created:
                await admin.execute(f'DROP DATABASE "{name}"')
            await admin.close()
    asyncio.run(check())

@pytest.mark.parametrize('session,actor,expected', [
    ('session-123', 'user:ceo', 'chat_session:session-123'),
    ('', 'user:ceo', 'user:ceo'), ('', None, 'triage_apply'),
])
def test_transaction_local_provenance(monkeypatch, session, actor, expected):
    from contextvars import ContextVar
    from types import SimpleNamespace
    import sys
    spec = importlib.util.spec_from_file_location('archive_provenance', ROOT / 'app/services/goal_status_provenance.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    session_context = ContextVar('archive_test_session')
    session_context.set(session)
    monkeypatch.setitem(sys.modules, 'app.services.tool_executor', SimpleNamespace(
        current_chat_session_id=session_context))
    conn = SimpleNamespace(execute=AsyncMock())
    asyncio.run(module.set_goal_status_provenance(conn, 'triage_apply', actor))
    query, source, identity = conn.execute.call_args.args
    assert "set_config('aads.audit_source', $1, true)" in query
    assert "set_config('aads.audit_actor', $2, true)" in query
    assert (source, identity) == ('triage_apply', expected)


def test_triage_guard_error_returned_after_rollback():
    import ast
    from typing import Any, Optional, Sequence
    tree = ast.parse((ROOT / 'app/services/goal_triage.py').read_text())
    function = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'triage_apply')
    class GuardError(Exception):
        sqlstate = 'GA001'
    class HttpError(Exception):
        def __init__(self, status, error, **extra):
            self.status, self.error, self.extra = status, error, extra
    exits = []
    class Connection:
        def acquire(self):
            return self
        def transaction(self):
            return self
        async def __aenter__(self):
            return self
        async def __aexit__(self, typ, value, tb):
            exits.append(typ)
    ns = dict(Any=Any, Optional=Optional, Sequence=Sequence, _http=HttpError,
              apply_triage=AsyncMock(side_effect=GuardError('goal_id=test activity=mockup_review_revisions')))
    exec(compile(ast.Module(body=[function], type_ignores=[]), '<triage_apply>', 'exec'), ns)
    with pytest.raises(HttpError) as caught:
        asyncio.run(ns['triage_apply'](Connection(), tenant_id='tenant', actor='ceo', keep_p0=[],
                                      actions=[], client_version='v', idempotency_key='key'))
    assert caught.value.status == 409
    assert 'goal_id=test activity=mockup_review_revisions' in caught.value.extra['message']
    assert exits[0] is GuardError


def test_verify_sql_markers_match_migration():
    verify = (ROOT / f'migrations/{NAME}.verify.sql').read_text()
    assert 'RAISE EXCEPTION' in verify
    # 검증 표지는 마이그레이션 본문에 실제로 있어야 한다(항상 실패하는 검증 방지).
    for marker in ('unattributed app=', 'aads.allow_active_goal_archive',
                   "NULLIF(a.note,", "NULLIF(NEW.note,"):
        assert marker in verify and marker in SQL, marker
    merge_body = SQL.split('goal_status_audit_merge()', 1)[1].split('$$;', 1)[0]
    assert "NULLIF(a.note," in merge_body and "NULLIF(NEW.note," in merge_body
    for name in ('goal_status_audit_capture()', 'goal_status_audit_merge()',
                 'goal_active_archive_guard()', 'trg_goal_active_archive_guard'):
        assert name in verify
    assert 'CREATE OR REPLACE TRIGGER trg_goal_active_archive_guard' in SQL
    assert "BEFORE UPDATE OF status ON goals" in SQL
    assert 'NOT tgisinternal' in verify and "to_regclass('goals')" in verify
    assert not any(w in verify.upper() for w in ('INSERT ', 'UPDATE ', 'DELETE ', 'CREATE ', 'DROP ', 'ALTER '))
