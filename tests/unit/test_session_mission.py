"""Mission versions, fixed budget, feature isolation, and TODO/triage regressions."""
import ast
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock
import types
import uuid

import pytest

import importlib.util

_spec = importlib.util.spec_from_file_location('session_mission_under_test', 'app/services/session_mission.py')
svc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(svc)


@asynccontextmanager
async def transaction():
    yield


class MissionConn:
    def __init__(self):
        self.versions = []

    transaction = staticmethod(transaction)

    async def fetchrow(self, sql, *args):
        if 'FOR UPDATE' in sql:
            return {'tenant_id': uuid.uuid4()}
        if sql.startswith('SELECT * FROM session_missions'):
            return self.versions[-1] if self.versions else None
        assert 'INSERT INTO session_missions' in sql
        row = dict(version=args[2], mission_text=args[3])
        self.versions.append(row)
        return row


@pytest.mark.asyncio
async def test_append_versions_and_absent_idempotency():
    conn = MissionConn()
    first = await svc.upsert_mission(conn, uuid.uuid4(), 'first')
    second = await svc.upsert_mission(conn, uuid.uuid4(), 'second')
    unchanged = await svc.upsert_mission(conn, uuid.uuid4(), 'ignored', only_if_absent=True)
    assert [first['version'], second['version'], unchanged['version']] == [1, 2, 2]
    assert first['mission_text'] == 'first'


def test_render_budget_and_order():
    block, provenance = svc.render_sections(
        {'mission_text': '헌장' * 5000}, ['판단' * 5000], ['자료' * 5000],
        [{'status': 'pending', 'title': '업무' * 5000}], 9)
    assert len(block) <= 1500
    assert block.startswith('<mission_charter>')
    assert list(provenance) == ['mission_charter', 'responsibility_ledger', 'responsibility_materials', 'responsibility_todos']
    assert sum(provenance.values()) == len(block)


def test_scope_48_hours_five_and_other_sessions():
    now = datetime.now(timezone.utc)
    rows = [dict(id=i, session_id='s', status='pending', title=str(i), created_at=now - timedelta(hours=i)) for i in range(8)]
    rows += [dict(id=10, session_id='s', status='pending', created_at=now-timedelta(hours=49)),
             dict(id=11, session_id='other', status='pending', created_at=now)]
    items, extra = svc.scoped_todos(rows, 's', now)
    assert [r['id'] for r in items] == [0, 1, 2, 3, 4]
    assert extra == 5


@pytest.mark.asyncio
async def test_off_does_not_access_db(monkeypatch):
    monkeypatch.delenv('MISSION_CHARTER', raising=False)
    monkeypatch.delenv('MEMORY_RESPONSIBILITY_LEDGER', raising=False)
    assert await svc.build_responsibility_context(object(), 's') == ('', {})
    assert await svc.ensure_mission(object(), 's', 'task') is None


def test_triage_same_hash_seven_day_window():
    now = datetime.now(timezone.utc)
    row = dict(milestone_status='blocked', session_id='s')
    links = [dict(task_id='1', status='active')]
    fingerprint = svc.triage_fingerprint(row, links, 'decision')
    previous = dict(metadata={'triage_fingerprint': fingerprint}, updated_at=now-timedelta(days=6))
    assert svc.suppress_triage(previous, fingerprint, now)
    assert not svc.suppress_triage(previous, svc.triage_fingerprint(row, links, 'changed'), now)
    assert not svc.suppress_triage(previous, svc.triage_fingerprint(row, [], 'decision'), now)
    assert not svc.suppress_triage(previous, svc.triage_fingerprint(dict(row, milestone_status='review'), links, 'decision'), now)
    previous['updated_at'] = now-timedelta(days=8)
    assert not svc.suppress_triage(previous, fingerprint, now)


def todo_module():
    # Load the production module with only its DB import omitted, so lean host
    # validation does not require asyncpg/structlog or touch a live database.
    path = Path('app/services/chat_todo_service.py')
    tree = ast.parse(path.read_text())
    class LeanImports(ast.NodeTransformer):
        def visit_ImportFrom(self, node):
            if node.module in ('app.core.db_pool', 'app.services.session_mission'):
                return None
            return node
    tree = LeanImports().visit(tree)
    module = types.ModuleType('isolated_todo')
    module.__dict__.update(enabled=lambda name, session_id=None: __import__('os').getenv(name, '0') == '1', scoped_todos=svc.scoped_todos, is_mission_flag_on=svc.is_mission_flag_on)
    exec(compile(tree, str(path), 'exec'), module.__dict__)
    return module


def test_attachment_lines_never_become_todos(monkeypatch):
    monkeypatch.setenv('MEMORY_RESPONSIBILITY_LEDGER', '1')
    todo = todo_module()
    for message in ('[첨부이미지: 화면.png]', '[첨부파일: 요구사항.pdf]'):
        assert todo.extract_todo_titles(message, intent='execute', use_tools=True) == []
    titles = todo.extract_todo_titles('[첨부이미지: 화면.png]\n코드를 수정하고 결과를 확인하세요', intent='execute', use_tools=True)
    assert titles and all('첨부이미지' not in title for title in titles)


@pytest.mark.asyncio
async def test_stale_cleanup_expires_before_promotion(monkeypatch):
    monkeypatch.setenv('MEMORY_RESPONSIBILITY_LEDGER', '1')
    todo = todo_module()
    old = dict(id=uuid.uuid4(), session_id=uuid.uuid4(), status='pending', metadata={},
               created_at=datetime.now(timezone.utc)-timedelta(days=20))
    class Conn:
        def __init__(self):
            self.expired = False
        async def fetch(self, sql, *args):
            if "SET status = 'skipped'" in sql:
                # 만료 조건은 생성·갱신 시각이 모두 7일보다 오래된 행이다(2026-12-17 개정).
                assert "t.created_at < NOW()-interval '7 days'" in sql
                assert "t.updated_at < NOW()-interval '7 days'" in sql
                self.expired = True
                old['status'] = 'skipped'
                return [old]
            assert self.expired
            return []
    todo.update_todo_item = AsyncMock()
    result = await todo.cleanup_stale_in_progress_todos(session_id=str(old['session_id']), conn=Conn())
    assert result[0]['status'] == 'skipped'
    todo.update_todo_item.assert_not_awaited()


def test_todo_prompt_off_unchanged_on_bounded(monkeypatch):
    todo = todo_module()
    rows = [dict(id=i, title=f'업무{i}', status='pending', created_at=datetime.now(timezone.utc)) for i in range(10)]
    monkeypatch.setenv('MEMORY_RESPONSIBILITY_LEDGER', '0')
    original = todo.build_todo_prompt_block(rows)
    assert '8. [pending]' in original and '외 ' not in original
    monkeypatch.setenv('MEMORY_RESPONSIBILITY_LEDGER', '1')
    bounded = todo.build_todo_prompt_block(rows)
    assert '5. [pending]' in bounded and '6. [pending]' not in bounded and '외 5건' in bounded
    monkeypatch.setenv('MEMORY_RESPONSIBILITY_LEDGER', '0')
    assert todo.build_todo_prompt_block(rows) == original


@pytest.mark.asyncio
async def test_duplicate_open_title_reuses_existing(monkeypatch):
    monkeypatch.setenv('MEMORY_RESPONSIBILITY_LEDGER', '1')
    todo = todo_module()
    sid = uuid.uuid4()
    existing = dict(id=uuid.uuid4(), session_id=sid, title='코드 수정', status='pending', metadata={})
    class Conn:
        transaction = staticmethod(transaction)
        async def fetchrow(self, sql, *args):
            if 'FOR UPDATE' in sql:
                return {'id': sid}
            assert sql.startswith('SELECT * FROM chat_todo_items')
            assert args[1] == '코드 수정'
            return existing
    rows = await todo.create_todo_items(session_id=str(sid), titles=[' 코드  수정 ', '[첨부파일: a.pdf]'], conn=Conn())
    assert len(rows) == 1 and rows[0]['id'] == existing['id']


def test_compaction_only_operates_on_messages():
    tree = ast.parse(Path('app/services/context_builder.py').read_text())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == 'check_and_compact']
    assert calls and all([a.id for a in n.args if isinstance(a, ast.Name)] == ['session_id', 'messages'] for n in calls)
    migration = Path('migrations/20261130_session_missions.sql').read_text()
    assert 'BEFORE UPDATE OR DELETE ON session_missions' in migration


@pytest.mark.asyncio
async def test_context_renders_goal_materials_and_session_todos(monkeypatch):
    monkeypatch.setenv('MISSION_CHARTER', '1')
    monkeypatch.setenv('MEMORY_RESPONSIBILITY_LEDGER', '1')
    session = str(uuid.uuid4())
    class Conn:
        transaction = staticmethod(transaction)
        async def fetchrow(self, sql, *args):
            assert 'session_missions' in sql and args == (session,)
            return {'mission_text': '담당 업무 유지', 'scope': '담당 목표', 'non_goals': '범위 밖 작업', 'done_criteria': '검증 완료'}
        async def fetch(self, sql, *args):
            assert args == (session,)
            if 'FROM milestones m JOIN chat_sessions' in sql:
                return [dict(title='담당 마일스톤', status='review', completion_criteria='검증 근거 확인', decision='승인 대기')]
            if 'FROM work_items' in sql:
                return [dict(title='담당 업무', acceptance_criteria=['회귀 테스트 통과'])]
            if 'FROM project_document_heads' in sql:
                assert 'approved_revision_id' in sql and 'project_document_grants' in sql
                assert 'project_document_goal_links' in sql
                return [dict(title='목표 연결 정본', content='승인된 내용')]
            assert 'chat_todo_items WHERE session_id=' in sql
            return [dict(session_id=session, status='pending', title='최근 업무', created_at=datetime.now(timezone.utc))]
    block, provenance = await svc.build_responsibility_context(Conn(), session)
    assert len(block) <= 1500
    for expected in ('담당 업무 유지', '승인 대기', '결정 대기', '목표 연결 정본', '검증 근거 확인', '회귀 테스트 통과', '최근 업무'):
        assert expected in block
    assert len(provenance) == 4


def test_triage_message_includes_previous_decision():
    tree = ast.parse(Path('app/services/goal_dispatch.py').read_text())
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_build_triage_message')
    module = ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), function], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {'_TRIAGE_BLOCKED': ('blocked', 'failed')}
    exec(compile(module, '<triage-message>', 'exec'), namespace)
    row = dict(milestone_status='review', session_id='session', goal_title='목표', milestone_title='마일스톤', goal_id='g', milestone_id='m')
    original = namespace['_build_triage_message'](row, [], to_lead=False)
    assert '## 직전 판단' not in original
    row['previous_decision'] = '담당 지정 후 진행'
    rendered = namespace['_build_triage_message'](row, [], to_lead=False)
    assert '## 직전 판단\n담당 지정 후 진행' in rendered


@pytest.mark.asyncio
async def test_dispatcher_does_not_send_unchanged_recent_decision(monkeypatch):
    from unittest.mock import Mock
    monkeypatch.setenv('MEMORY_RESPONSIBILITY_LEDGER', '1')
    tree = ast.parse(Path('app/services/goal_dispatch.py').read_text())
    function = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'triage_unowned_milestones')
    class InjectDependencies(ast.NodeTransformer):
        def visit_ImportFrom(self, node):
            return None
    function = InjectDependencies().visit(function)
    module = ast.Module(body=[function], type_ignores=[])
    ast.fix_missing_locations(module)
    state = dict(tenant_id='tenant', project='P', milestone_status='blocked', session_id='s')
    links = [dict(task_id='job', status='failed')]
    previous = dict(body='보류 판단', updated_at=datetime.now(timezone.utc),
                    metadata={'triage_fingerprint': svc.triage_fingerprint(state, links, '보류 판단')})
    class Conn:
        async def execute(self, *args):
            pass
        async def fetch(self, sql, *args):
            if sql == 'candidates':
                return [dict(goal_id='g', milestone_id='m', session_id='s', goal_lead_session_id='lead',
                             milestone_status='blocked', project='P')]
            assert sql == 'items'
            return [dict(type='task', title='미배정 업무', status='pending')]
        async def fetchrow(self, sql, *args):
            assert 'project_handover_entries' in sql
            return previous
    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield Conn()
    spawn = Mock()
    namespace = dict(_ENABLED=True, _LEAD_TRIAGE_ENABLED=True, _LEAD_TRIAGE_COOLDOWN_HOURS=24,
                     _CANDIDATE_LIMIT=10, _OWNER_REQUEST_PER_CYCLE=5, _TRIAGE_BLOCKED=('blocked', 'failed'),
                     _TRIAGE_CANDIDATE_SQL='candidates', _TRIAGE_ITEMS_SQL='items',
                     get_pool=lambda: Pool(), goal_paused=AsyncMock(return_value=(False, '')),
                     owner_paused=AsyncMock(return_value=(False, '')), cost_gate=AsyncMock(return_value=(True, '')),
                     load_gate=AsyncMock(return_value=(True, '')), enabled=svc.enabled, is_mission_flag_on=svc.is_mission_flag_on,
                     milestone_state=AsyncMock(return_value=(state, links)), triage_fingerprint=svc.triage_fingerprint,
                     suppress_triage=svc.suppress_triage, _spawn_triage=spawn)
    exec(compile(module, '<triage-dispatcher>', 'exec'), namespace)
    result = await namespace['triage_unowned_milestones']()
    assert result['sent'] == 0 and result['skipped'] == 1
    spawn.assert_not_called()


@pytest.fixture(autouse=True)
def isolated_mission_flags(monkeypatch):
    """All mission tests resolve flags without importing the live DB pool."""
    import os

    async def resolve(key, session_id):
        return bool(session_id) and os.getenv(key.upper(), '0') == '1'

    monkeypatch.setattr(svc, 'is_mission_flag_on', resolve)


def flag_module():
    tree = ast.parse(Path('app/core/feature_flags.py').read_text())
    class Imports(ast.NodeTransformer):
        def visit_ImportFrom(self, node):
            return None if node.module == 'app.core.db_pool' else node
        def visit_Import(self, node):
            return None if any(a.name == 'asyncpg' for a in node.names) else node
    module = types.ModuleType('isolated_flags')
    exec(compile(Imports().visit(tree), '<flags>', 'exec'), module.__dict__)
    return module


@pytest.mark.asyncio
async def test_db_session_scope_and_cache(monkeypatch):
    flags = flag_module()
    monkeypatch.delenv('MISSION_CHARTER', raising=False)
    row = {'enabled': True, 'scope': 'session:8bf0405a'}
    class Conn:
        fetchrow = AsyncMock(side_effect=lambda *args: row.copy())
    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield Conn()
    flags.get_pool = lambda: Pool()
    assert await flags.is_mission_flag_on('mission_charter', '8bf0405a-0000')
    assert not await flags.is_mission_flag_on('mission_charter', '7a1b186e-0000')
    assert Conn.fetchrow.await_count == 1
    assert not await flags.is_mission_flag_on('mission_charter', None)
    for data, expected in [({'enabled': True, 'scope': 'global'}, True),
                           ({'enabled': False, 'scope': 'global'}, False),
                           ({'enabled': True, 'scope': 'session:8bf,7a1'}, True)]:
        row.update(data)
        flags.invalidate_flag_cache('mission_charter')
        assert await flags.is_mission_flag_on('mission_charter', '7a1b186e') is expected
    monkeypatch.setenv('MISSION_CHARTER', '1')
    assert await flags.is_mission_flag_on('mission_charter', 'any-session')
    assert not await flags.is_mission_flag_on('mission_charter', None)


@pytest.mark.asyncio
async def test_missing_flag_row_and_lookup_failure(monkeypatch):
    flags = flag_module()
    monkeypatch.delenv('MISSION_CHARTER', raising=False)
    class Conn:
        fetchrow = AsyncMock(return_value=None)
    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield Conn()
    flags.get_pool = lambda: Pool()
    assert not await flags.is_mission_flag_on('mission_charter', '8bf0405a')
    flags.invalidate_flag_cache()
    Conn.fetchrow.side_effect = RuntimeError('mock unavailable table')
    assert not await flags.is_mission_flag_on('mission_charter', '8bf0405a')


@pytest.mark.asyncio
async def test_missing_mission_table_omits_only_charter(monkeypatch):
    monkeypatch.setenv('MISSION_CHARTER', '1')
    monkeypatch.setenv('MEMORY_RESPONSIBILITY_LEDGER', '1')
    class UndefinedTableError(Exception):
        pass
    class Conn:
        transaction = staticmethod(transaction)
        async def fetchrow(self, *args):
            raise UndefinedTableError('mock missing session_missions')
        async def fetch(self, sql, *args):
            if 'chat_todo_items' in sql:
                return [dict(session_id='8bf0405a', status='pending', title='검증 결과 확인',
                             created_at=datetime.now(timezone.utc))]
            return []
    block, provenance = await svc.build_responsibility_context(Conn(), '8bf0405a')
    assert '<mission_charter>' not in block
    assert '검증 결과 확인' in block
    assert 'mission_charter' not in provenance
