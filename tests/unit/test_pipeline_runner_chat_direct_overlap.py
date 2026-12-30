from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api import pipeline_runner as runner

SESSION = "11111111-1111-1111-1111-111111111111"
OTHER = "33333333-3333-3333-3333-333333333333"
TENANT = "22222222-2222-2222-2222-222222222222"
CONTEXT = {"tenant": {"id": TENANT}}
INSTRUCTION = "TARGET_FILES: app/x.py\n서버 파일을 수정하세요."


def row(path="app/x.py", repo="aads-server", session=OTHER, age=0):
    return dict(session_id=session, repo=repo, file_path=path, owner="owner", task_id="task",
                last_modified_at=datetime.now(timezone.utc) - timedelta(hours=age))


class Ledger:
    def __init__(self, rows):
        self.rows = rows
        self.queries = []

    async def fetch(self, query, *args):
        self.queries.append(query)
        return [r for r in self.rows if r["last_modified_at"] > datetime.now(timezone.utc) - timedelta(hours=24)]


@pytest.mark.asyncio
async def test_ledger_scope_filter_and_recency():
    conn = Ledger([row(), row(session=SESSION), row(age=25), row('/tmp/a.py'),
                   row('app/x.py', 'aads-dashboard'), row('config/x.py', 'aads-dashboard')])
    found = await runner._find_chat_direct_overlaps(conn, project='AADS', target_files={'server:app/x.py'}, session_id=SESSION)
    assert len(found) == 1 and found[0]['overlap'] == ['server:app/x.py']
    assert 'last_modified_at >' in conn.queries[0] and 'updated_at' not in conn.queries[0]
    assert runner._ledger_scope_path('aads-dashboard', 'config/x.py') == 'dashboard:config/x.py'
    assert runner._ledger_scope_path('aads-server', '/app/app/x.py') == 'server:app/x.py'
    assert await runner._find_chat_direct_overlaps(conn, project='AADS', target_files=set()) == []
    assert len(conn.queries) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('ledger_path,target', [('app/', 'server:app/x.py'), ('app/x.py', 'server:app/')])
async def test_directory_overlap_both_directions(ledger_path, target):
    found = await runner._find_chat_direct_overlaps(Ledger([row(ledger_path)]), project='AADS', target_files={target})
    assert found[0]['overlap'] == ['server:app/x.py']


@pytest.fixture
def queue(monkeypatch):
    from app.core import db_pool
    from app.services import goal_autolink, goal_failure_retry, goal_submit_gate, spec_ref

    @asynccontextmanager
    async def connection():
        yield conn

    conn = SimpleNamespace(transaction=connection, fetchval=AsyncMock(return_value=TENANT),
                           fetchrow=AsyncMock(return_value=None), execute=AsyncMock(),
                           fetch=AsyncMock(return_value=[row()]))
    monkeypatch.setattr(db_pool, 'get_pool', lambda: SimpleNamespace(acquire=connection))
    monkeypatch.setattr(goal_submit_gate, 'evaluate_submit_goal_pair', AsyncMock(return_value=SimpleNamespace(
        allowed=True, goal_id=None, milestone_id=None, warning=None, bind_source=None)))
    monkeypatch.setattr(goal_autolink, 'enforce_submission_binding', AsyncMock())
    monkeypatch.setattr(goal_autolink, 'autolink_job', AsyncMock(return_value=SimpleNamespace(
        linked=False, work_item_binding=None, as_dict=lambda: {'linked': False})))
    monkeypatch.setattr(goal_failure_retry, 'check_resubmit_cap', AsyncMock(return_value=(False, None)))
    monkeypatch.setattr(goal_failure_retry, 'record_resubmit_override', AsyncMock())
    monkeypatch.setattr(spec_ref, 'bind_runner_specs', AsyncMock(return_value=None))
    monkeypatch.setattr(spec_ref, 'check_spec_warning', AsyncMock(return_value=None))
    monkeypatch.setattr(runner.runner_repeat_guard, 'repeat_guard_enabled', lambda: False)
    monkeypatch.setattr(runner, '_enforce_owner_resolved_gate', lambda *args: None)
    for name, result in {'_run_mockup_gate': {'allowed': True}, '_run_batch_mockup_gate': None,
                         'acquire_title_locks': None, 'find_cross_session_title_conflict': None,
                         '_find_active_file_conflict': None, '_find_active_duplicate': None,
                         '_cleanup_dead_local_runner_processes': None, '_store_runner_effort': None,
                         'check_project_lock': False, '_get_model_for_size': 'test-model',
                         '_resolve_milestone_order': None, '_relink_superseded_orphans': []}.items():
        monkeypatch.setattr(runner, name, AsyncMock(return_value=result))
    return conn


@pytest.mark.asyncio
@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('active', [False, True])
async def test_submission_warns_without_fake_dependency(queue, batch, active):
    if active:
        runner._find_active_file_conflict.return_value = dict(job_id='runner-real', overlap=['server:app/x.py'], basis='test')
    if batch:
        req = runner.BatchSubmitRequest(project='AADS', session_id=SESSION, jobs=[{'key': 'one', 'instruction': INSTRUCTION}])
        result = (await runner.submit_batch(req, CONTEXT))['jobs'][0]
        assert result['auto_dependency'] is active
    else:
        req = runner.JobSubmitRequest(project='AADS', session_id=SESSION, instruction=INSTRUCTION)
        result = (await runner.submit_runner_job(req, CONTEXT)).model_dump()
    assert result['chat_direct_overlaps'][0]['session_id'] == OTHER
    insert = next(c.args for c in queue.execute.await_args_list if 'INSERT INTO pipeline_jobs' in c.args[0])
    assert insert[12] == ('runner-real' if active else None)
    assert '채팅 세션이 직접 고치는 중인 파일과 겹침' in insert[13]
    assert bool(insert[15]) is active
    assert "CASE WHEN $15::text = ''" in insert[0]
    if active:
        assert '충돌 판단 근거' in insert[13]


@pytest.mark.asyncio
@pytest.mark.parametrize('batch', [False, True])
async def test_ledger_failure_does_not_block_submission(queue, batch):
    queue.fetch.side_effect = RuntimeError('ledger unavailable')
    if batch:
        req = runner.BatchSubmitRequest(project='AADS', session_id=SESSION, jobs=[{'key': 'one', 'instruction': INSTRUCTION}])
        result = (await runner.submit_batch(req, CONTEXT))['jobs'][0]
    else:
        req = runner.JobSubmitRequest(project='AADS', session_id=SESSION, instruction=INSTRUCTION)
        result = (await runner.submit_runner_job(req, CONTEXT)).model_dump()
    assert 'chat_direct_overlaps' not in result
    assert result['job_id'].startswith('runner-')


def test_warning_limit():
    warning = runner._chat_direct_warning([dict(overlap=['server:app/x.py'], session_id=OTHER)] * 7)
    assert warning.count('채팅 세션이 직접') == 5
    assert '추가 2건' in warning


@pytest.mark.asyncio
async def test_explicit_dependency_still_reports_overlap(queue):
    async def fetchrow(query, *args):
        if 'SELECT job_id, status, instruction FROM pipeline_jobs' in query:
            return {'job_id': 'runner-parent', 'status': 'running', 'instruction': 'parent'}
        return None
    queue.fetchrow.side_effect = fetchrow
    req = runner.JobSubmitRequest(project='AADS', session_id=SESSION, instruction=INSTRUCTION,
                                  depends_on='runner-parent')
    result = (await runner.submit_runner_job(req, CONTEXT)).model_dump()
    insert = next(c.args for c in queue.execute.await_args_list if 'INSERT INTO pipeline_jobs' in c.args[0])
    assert insert[12] == 'runner-parent' and insert[15] == ''
    assert result['chat_direct_overlaps'] and '채팅 세션이 직접' in insert[13]


@pytest.mark.asyncio
async def test_nested_transaction_rolls_back_lookup_failure():
    events = []
    class Conn:
        @asynccontextmanager
        async def transaction(self):
            events.append('begin')
            try:
                yield
            except RuntimeError:
                events.append('rollback')
                raise
        async def fetch(self, *args):
            raise RuntimeError('sql error')
    result = await runner._safe_chat_direct_overlaps(
        Conn(), project='AADS', target_files={'server:app/x.py'}, session_id=SESSION)
    assert result == [] and events == ['begin', 'rollback']
