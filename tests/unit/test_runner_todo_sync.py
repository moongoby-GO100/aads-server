"""Runner TODO lifecycle tests using an in-memory connection."""
import ast
import asyncio
from functools import wraps
import copy
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from app.services import runner_todo_sync as sync

NOW = datetime.now(timezone.utc)
DECIDED = NOW - timedelta(minutes=2)
SID = str(uuid4())
SID2 = str(uuid4())
TENANT = str(uuid4())
OTHER_TENANT = str(uuid4())
SHA = 'a' * 40
PUSH_ONLY = 'PUSH_ONLY: true'


def job(status='queued', **kwargs):
    return {'job_id': 'runner-1234abcd', 'chat_session_id': SID, 'instruction': 'TITLE: 테스트 업무',
            'status': status, 'phase': status, 'created_at': NOW-timedelta(hours=1),
            'updated_at': NOW, 'tenant_id': TENANT, 'project': 'AADS', **kwargs}


class Connection:
    def __init__(self, jobs):
        self.jobs = jobs
        self.todos = []
        self.writes = 0
        self.locked = False
        self.sqls = []
        self.goals = {}
        self.goal_queries = 0
        self.link_queries = 0
        self.link_args = []
        self.link_sqls = []
        self.approval_cards = {}
        self.archived_jobs = []
        self.deploys = []
        self.runner_events = []

    @asynccontextmanager
    async def transaction(self):
        yield self

    @asynccontextmanager
    async def acquire(self):
        yield self

    async def execute(self, sql, *args):
        if 'pg_advisory_xact_lock' in sql:
            self.locked = True
            return
        self.sqls.append(sql)
        self.writes += 1
        assert self.locked
        if sql.startswith('INSERT'):
            sid, title, status, source, meta = args
            self.todos.append(dict(id=uuid4(), session_id=sid, title=title, status=status,
                                   source=source, metadata=json.loads(meta), updated_at=NOW,
                                   created_at=NOW))
        elif sql.startswith('UPDATE'):
            tid, title, status, meta = args
            row = next(r for r in self.todos if r['id'] == tid)
            row.update(title=title, status=status, metadata=json.loads(meta), updated_at=NOW)
        else:
            raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        if 'to_regclass' in sql:
            return True
        if 'FROM pipeline_runner_events' in sql:
            assert "event_type = 'approval_inherited_same_patch_id'" in sql
            job_id, approved, final = args
            return any(event['job_id'] == job_id and event['approved_sha'] == approved
                       and event['to'] == final and event['patch_id'] for event in self.runner_events)
        assert 'pg_try_advisory_xact_lock' in sql
        self.locked = True
        return True

    async def fetchrow(self, sql, *args):
        if sql == 'SELECT * FROM chat_todo_items WHERE id = $1':
            return next((copy.deepcopy(todo) for todo in self.todos if todo['id'] == args[0]), None)
        if sql in ('SELECT * FROM chat_todo_items WHERE id = $1 AND session_id = $2',
                   'SELECT * FROM chat_todo_items WHERE id = $1 AND session_id = $2 FOR UPDATE'):
            todo_id, sid = args
            return next((copy.deepcopy(todo) for todo in self.todos
                         if todo['id'] == todo_id and todo['session_id'] == sid), None)
        if sql.lstrip().startswith('UPDATE chat_todo_items'):
            todo_id, title, status, metadata, completed_at = args
            todo = next(todo for todo in self.todos if todo['id'] == todo_id)
            todo.update(title=title, status=status, metadata=json.loads(metadata), completed_at=completed_at)
            return copy.deepcopy(todo)
        if 'FROM agent_permission_requests a' in sql:
            assert 'a.tenant_id=s.tenant_id' in sql
            permission = self.approval_cards.get((args[0], args[1]))
            return copy.deepcopy(permission) if permission and permission['tenant_id'] == TENANT else None
        sid = args[0]
        key, value = args[1:] if len(args) == 3 else ('card_id', args[1])
        matches = [t for t in self.todos if str(t['session_id']) == str(sid)
                   and t['metadata'].get(key) == value]
        return copy.deepcopy(min(matches, key=lambda t: t['created_at'])) if matches else None

    async def fetch(self, sql, *args):
        if 'FROM session_auto_approve_policies p' in sql:
            return []
        if 'FROM pipeline_jobs j JOIN chat_sessions s ON s.tenant_id = j.tenant_id' in sql:
            sid, ids, prefixes, decided_at = args
            assert str(sid) == SID
            assert 'j.created_at > $4' in sql
            return [copy.deepcopy(job) for job in self.jobs if job['tenant_id'] == TENANT
                    and job['created_at'] > decided_at and (
                        job['job_id'] in ids or any((job.get('commit_hash') or '').lower().startswith(prefix[:-1])
                                                    for prefix in prefixes))]
        if "t.source IN ('policy_broadcast','expired_approval')" in sql:
            return []
        if 'FROM deploy_runs' in sql:
            sid, start, end, job_id, sha, tenant, runner_bound, project = args
            assert 'j.tenant_id <> $6::uuid' in sql and tenant == TENANT
            assert 'DISTINCT ON (d.component)' in sql and "d.target_env='production'" in sql
            runs = {}
            for row in sorted(self.deploys, key=lambda row: (row['created_at'], row['id'])):
                component = row.get('component', 'api')
                if ((row['session'] == sid or (runner_bound and row['session'] is None))
                        and (start < row['created_at'] < end or (runner_bound and start == row['created_at']))
                        and row.get('project', 'AADS') == project
                        and (not job_id or row['runner_job_id'] == job_id)
                        and (not sha or row['release_sha'] == sha)):
                    runs[component] = {'component': 'api', 'deploy_type': 'api_bluegreen', **row}
            return list(runs.values())
        if 'FROM pipeline_jobs_archive' in sql:
            if "row_data->>'instruction' ~" in sql:
                sid, tenant, start, end, project = args
                assert "row_data->>'chat_session_id'=$1" in sql and "row_data->>'tenant_id'=$2" in sql
                assert 'project=$5' in sql
                return [copy.deepcopy(j) for j in self.archived_jobs
                        if str(j['chat_session_id']) == sid and j['tenant_id'] == tenant
                        and (project is None or j['project'] == project)
                        and start <= j['created_at'] < end and sync.LINK.search(j['instruction'])]
            ids, sid, tenant = args
            assert "row_data->>'tenant_id'=$3" in sql
            return [copy.deepcopy(j) for j in self.archived_jobs
                    if j['job_id'] in ids and str(j['chat_session_id']) == sid and j['tenant_id'] == tenant]
        if 'job_id=ANY($2::text[])' in sql:
            sid, ids, tenant = args
            assert 'tenant_id=$3::uuid' in sql
            return [copy.deepcopy(j) for j in self.jobs
                    if j['job_id'] in ids and str(j['chat_session_id']) == sid and j['tenant_id'] == tenant]
        if 'FROM goals' in sql:
            self.goal_queries += 1
            return [{'id': g, 'priority': p} for g, p in self.goals.items() if g in args[0]]
        if 'FROM chat_todo_items' in sql and 'metadata->>$1 = ANY' in sql:
            key, values = args
            return sorted((copy.deepcopy(t) for t in self.todos if t['metadata'].get(key) in values),
                          key=lambda t: t['created_at'])
        if 'FROM chat_todo_items' in sql:
            closure, = args
            return [copy.deepcopy(t) for t in self.todos if t['source'] == 'approved_card'
                    and (t['status'] in ('pending', 'in_progress') or (
                        t['metadata'].get('updated_from') != 'todo_write' and (
                            t['status'] == 'completed' and re.fullmatch(closure, t['metadata'].get('reason', ''))
                            or t['status'] == 'skipped' and t['metadata'].get('reason', '').startswith(('이미 제출됨: ', '작업 종료 · ', '배포 취소 · '))
                            or t['status'] == 'failed' and t['metadata'].get('reason', '').startswith('실행 실패 · '))))]
        assert 'FROM pipeline_jobs' in sql
        if 'status=ANY' in sql:
            statuses, cutoff = args
            assert 's.tenant_id=j.tenant_id' in sql
            return [copy.deepcopy(j) for j in self.jobs if j['chat_session_id'] is not None
                    and j['tenant_id'] == TENANT and (j['status'] in statuses or j['updated_at'] >= cutoff)]
        if 'WITH links AS' in sql:
            self.link_queries += 1
            self.link_args.append(args[0])
            self.link_sqls.append((sql, args))
            sessions, parents, task_ids = args
            rows, completed = [], {}
            for j in sorted(self.jobs, key=lambda j: (j['created_at'], j['job_id'])):
                if str(j['chat_session_id']) not in sessions or j['tenant_id'] != TENANT:
                    continue
                fields = {k: j[k] for k in ('job_id', 'chat_session_id', 'status', 'phase', 'created_at')}
                for parent in sync.LINK.findall(j['instruction']):
                    if parent in parents:
                        rows.append(dict(fields, parent_job_id=parent, base_task_id=None))
                task_id = sync._base_task_id(j['instruction'])
                if task_id in task_ids and sync._job_state(j) in ('done', 'push_only_by_directive'):
                    completed[str(j['chat_session_id']), task_id] = dict(
                        fields, parent_job_id=None, base_task_id=task_id)
            return sorted(rows + list(completed.values()), key=lambda j: (j['created_at'], j['job_id']))
        sid, tenant, start, end, *project = args
        assert 'tenant_id=$2::uuid' in sql
        if project:
            assert 'project=$5' in sql
        return sorted((copy.deepcopy(j) for j in self.jobs if str(j['chat_session_id']) == sid
                       and j['tenant_id'] == tenant and start <= j['created_at'] < end
                       and (not project or project[0] is None or j['project'] == project[0])
                       and ('instruction ~' not in sql or sync.LINK.search(j['instruction']))),
                      key=lambda j: (j['created_at'], j['job_id']))


def run_async(func):
    @wraps(func)
    def run(*args, **kwargs):
        return asyncio.run(func(*args, **kwargs))
    return run


@pytest.fixture
def db(monkeypatch):
    db = Connection([job()])
    monkeypatch.setattr(sync, 'get_pool', lambda: db)
    monkeypatch.setenv('RUNNER_TODO_SYNC_ENABLED', '1')
    return db


@run_async
async def test_idempotent_queued(db):
    await sync.sync_runner_todos()
    await sync.sync_runner_todos()
    assert len(db.todos) == 1
    assert db.todos[0]['status'] == 'pending'
    assert db.todos[0]['title'] == '[대기] 테스트 업무 (runner-1234abcd)'
    assert db.writes == 1


@run_async
async def test_transitions(db):
    for status, label, todo_status in [('running', '작업 중', 'in_progress'),
                                      ('awaiting_approval', '승인 대기', 'in_progress'),
                                      ('done', '완료', 'completed')]:
        db.jobs[0].update(status=status, phase=status)
        await sync.sync_runner_todos()
        assert db.todos[0]['status'] == todo_status
        assert db.todos[0]['title'].startswith(f'[{label}]')
    audit = db.todos[0]['metadata']['audit']
    assert len(audit) == 1
    assert audit[0]['source'] == 'runner_todo_sync'


@run_async
async def test_review_failure_and_retry(db):
    db.jobs[0].update(status='review_failed', phase='review_failed')
    await sync.sync_runner_todos()
    assert db.todos[0]['status'] == 'pending'
    successor = job()
    successor.update(job_id='runner-abcdef12', instruction='RETRY_OF_LINK: runner-1234abcd')
    db.jobs.append(successor)
    await sync.sync_runner_todos()
    assert db.todos[0]['status'] == 'skipped'
    assert db.todos[0]['metadata']['reason'] == '재작업 runner-abcdef12 로 이어짐'


@pytest.mark.parametrize('status', ['rejected_done', 'cancelled', 'push_only_by_directive'])
@run_async
async def test_terminal(db, status):
    db.jobs[0].update(status=status, phase=status)
    await sync.sync_runner_todos()
    assert db.todos[0]['status'] == ('completed' if status == 'push_only_by_directive' else 'skipped')


@run_async
async def test_lookback_and_null_session(db):
    db.jobs[0].update(chat_session_id=None)
    old = job('done')
    old['updated_at'] = NOW-timedelta(hours=49)
    db.jobs.append(old)
    await sync.sync_runner_todos()
    assert not db.todos


@run_async
async def test_heartbeat(db):
    db.jobs[0].update(status='running', phase='claude_code_work')
    await sync.sync_runner_todos()
    db.todos[0]['updated_at'] = NOW-timedelta(minutes=31)
    await sync.sync_runner_todos()
    assert db.writes == 2
    assert db.todos[0]['updated_at'] == NOW
    assert 'audit' not in db.todos[0]['metadata']
    await sync.sync_runner_todos()
    assert db.writes == 2


@run_async
async def test_failed_after_day(db):
    db.jobs[0].update(status='error', phase='error', updated_at=NOW-timedelta(hours=25))
    await sync.sync_runner_todos()
    assert db.todos[0]['status'] == 'failed'


@run_async
async def test_error_preserves_manual_completed_without_status_audit(db):
    db.jobs[0].update(status='error', phase='error')
    await sync.sync_runner_todos()
    todo = db.todos[0]
    todo['status'] = 'completed'
    todo['metadata'] = sync._append_audit(
        {**todo['metadata'], 'updated_from': 'todo_write'},
        action='status_change', source='todo_write', detail={'from': 'pending', 'to': 'completed'})
    before = copy.deepcopy(todo)
    writes = db.writes

    await sync.sync_runner_todos()

    assert todo == before
    assert db.writes == writes
    assert not any(a['source'] == 'runner_todo_sync' and a['action'] == 'status_change'
                   for a in todo['metadata']['audit'])


@pytest.mark.parametrize('terminal', ['skipped', 'failed'])
@run_async
async def test_error_preserves_manual_skipped_or_failed_without_status_audit(db, terminal):
    db.jobs[0].update(status='error', phase='error')
    await sync.sync_runner_todos()
    todo = db.todos[0]
    todo['status'] = terminal
    todo['metadata']['updated_from'] = 'todo_write'
    before = copy.deepcopy(todo)
    writes = db.writes

    await sync.sync_runner_todos()

    assert todo == before
    assert db.writes == writes
    assert not any(a['source'] == 'runner_todo_sync' and a['action'] == 'status_change'
                   for a in todo['metadata'].get('audit', []))


@pytest.mark.parametrize('terminal', ['completed', 'skipped', 'failed'])
@run_async
async def test_system_terminal_still_follows_runner_state(db, terminal):
    db.jobs[0].update(status='error', phase='error')
    await sync.sync_runner_todos()
    todo = db.todos[0]
    todo['status'] = terminal
    assert 'updated_from' not in todo['metadata']

    await sync.sync_runner_todos()

    assert todo['status'] == 'pending'
    audit = todo['metadata']['audit'][-1]
    assert (audit['action'], audit['source'], audit['from'], audit['to']) == (
        'status_change', 'runner_todo_sync', terminal, 'pending')
    db.jobs[0].update(status='done', phase='done')
    await sync.sync_runner_todos()
    assert todo['status'] == 'completed'


@pytest.mark.parametrize('active', sync.ACTIVE)
@pytest.mark.parametrize('terminal', ['completed', 'skipped', 'failed'])
@run_async
async def test_active_job_resynchronizes_manual_terminal(db, active, terminal):
    db.jobs[0].update(status='error', phase='error')
    await sync.sync_runner_todos()
    todo = db.todos[0]
    todo['status'] = terminal
    todo['metadata']['updated_from'] = 'todo_write'
    db.jobs[0].update(status=active, phase=active)

    await sync.sync_runner_todos()

    expected = 'pending' if active == 'queued' else 'in_progress'
    assert todo['status'] == expected
    audit = todo['metadata']['audit'][-1]
    assert (audit['action'], audit['source'], audit['from'], audit['to']) == (
        'status_change', 'runner_todo_sync', terminal, expected)


def card():
    return dict(id=str(uuid4()), decision='approved', active=True,
                action_summary='TITLE: 재작업 승인\nrunner-1234abcd', decided_at=DECIDED)


async def ensure_card(db, _session_id, rows):
    for row in rows:
        db.approval_cards.setdefault((row['id'], SID), {
            'approval_scope': {}, 'tenant_id': TENANT, 'unique_prefix': True,
            'replacement': None, 'replacement_at': None, 'expires_at': NOW + timedelta(hours=1),
            'created_at': DECIDED - timedelta(hours=2), **row,
        })
    await sync.ensure_approved_card_todos(db, SID, rows)


@pytest.mark.parametrize('successor,expired', [(False, False), (True, False), (False, True)])
@pytest.mark.parametrize('initial_status', ['in_progress', 'completed'])
@run_async
async def test_revalidates_saved_runner_quoted_in_reproduction(db, successor, expired, initial_status):
    row = {**card(), 'id': '39a746d5-1234-4321-8234-123456789abc', 'action_summary': 'TITLE: 자동 승인 작업'}
    db.jobs = []
    await ensure_card(db, SID, [row])
    todo = db.todos[0]
    todo.update(status=initial_status, title='[실행·검증 대기] 자동 승인 작업')
    todo['metadata'].update(approval_runner_id='runner-4bf1fe54', reason='실행 근거 · 작업 runner-4bf1fe54')
    db.jobs.append(job(job_id='runner-4bf1fe54', created_at=DECIDED + timedelta(seconds=1),
                       instruction='재현(12/06 운영 DB): 카드 3건(bada86dc·2b9cdab0·39a746d5)이 남음.'))
    if successor:
        db.jobs.append(job(job_id='runner-abcdef12', created_at=DECIDED + timedelta(seconds=2),
                           instruction='APPROVAL_CARD: 39a746d5'))
    if expired:
        db.approval_cards[row['id'], SID]['expires_at'] = NOW - timedelta(seconds=1)

    await sync.sync_runner_todos()
    await sync.sync_runner_todos()

    if successor:
        assert todo['metadata']['approval_runner_id'] == 'runner-abcdef12'
        assert todo['status'] == 'in_progress'
    else:
        assert 'approval_runner_id' not in todo['metadata']
        assert todo['status'] == ('skipped' if expired else 'pending')
        assert todo['metadata']['reason'] == ('승인 카드 만료' if expired else '')
    audit = [entry for entry in todo['metadata']['audit'] if entry['action'] == 'anchor_revalidate']
    assert len(audit) == 1
    assert audit[0]['source'] == 'anchor_revalidate'
    assert audit[0]['runner_id'] == 'runner-4bf1fe54'
    if not successor and not expired:
        db.jobs.append(job(job_id='runner-abcdef12', created_at=DECIDED + timedelta(seconds=2),
                           instruction='APPROVAL_CARD: 39a746d5'))
        await sync.sync_runner_todos()
        assert todo['metadata']['approval_runner_id'] == 'runner-abcdef12'


@run_async
async def test_keeps_valid_saved_runner_with_historical_title_reference(db):
    row = {**card(), 'id': '18e6235c-1234-4321-8234-123456789abc', 'action_summary': 'TITLE: 자동 승인 작업'}
    db.jobs = []
    await ensure_card(db, SID, [row])
    todo = db.todos[0]
    todo.update(status='in_progress', title='[실행·검증 대기] 자동 승인 작업')
    todo['metadata'].update(approval_runner_id='runner-4bf1fe54',
                            reason='검증 대기 · 작업 runner-4bf1fe54 · queued/queued')
    db.jobs.append(job(job_id='runner-4bf1fe54', created_at=DECIDED + timedelta(seconds=1),
                       instruction='TITLE: 카드 18e6235c 후속 검증'))
    before = copy.deepcopy(todo)

    await sync.sync_runner_todos()

    assert todo == before


@pytest.mark.parametrize('initial_status,reason,kind,value', [
    ('pending', 'runner-abc123ef', 'runner_id', 'runner-abc123ef'),
    ('in_progress', '제출됨: runner-abc123ef', 'runner_id', 'runner-abc123ef'),
    ('skipped', 'runner-abc123ef', 'runner_id', 'runner-abc123ef'),
    ('in_progress', 'AAAAAAA', 'commit_sha', 'aaaaaaa'),
])
@run_async
async def test_manual_runner_completion_survives_next_sync(db, monkeypatch, initial_status, reason, kind, value):
    from unittest.mock import AsyncMock

    from app.services import chat_todo_service as todo_svc
    from app.services.tool_executor import ToolExecutor, current_chat_session_id

    row = card()
    db.jobs = []
    await ensure_card(db, SID, [row])
    todo = db.todos[0]
    todo['status'] = initial_status
    if initial_status == 'skipped':
        db.approval_cards[row['id'], SID]['expires_at'] = NOW - timedelta(seconds=1)
        todo['metadata']['reason'] = '승인 카드 만료'
    db.jobs = [job('done', job_id='runner-abc123ef', chat_session_id=SID2, commit_hash=SHA,
                   created_at=DECIDED + timedelta(seconds=1)),
               job('running', created_at=DECIDED + timedelta(seconds=1))]
    monkeypatch.setattr(todo_svc, 'get_pool', lambda: db)
    monkeypatch.setattr(todo_svc, 'list_todo_items', AsyncMock(side_effect=[[copy.deepcopy(todo)], []]))
    token = current_chat_session_id.set(SID)
    try:
        result = await ToolExecutor()._todo_write({'action': 'complete', 'todo_id': str(todo['id']), 'reason': reason})
    finally:
        current_chat_session_id.reset(token)

    assert result['item']['status'] == 'completed'
    assert todo['metadata']['manual_override'] is True
    evidence = {'kind': kind, 'value': value, 'job_id': 'runner-abc123ef'}
    assert todo['metadata']['completion_evidence'] == evidence
    assert todo['metadata']['audit'][-1]['completion_evidence'] == evidence
    before = copy.deepcopy(todo)

    await sync.sync_runner_todos()

    assert todo == before


@pytest.mark.parametrize('case', ['completed', 'expired', 'failed', 'unexpired', 'missing', 'new_tool'])
@run_async
async def test_legacy_card_cleanup_and_new_card_isolation(db, case):
    row = card()
    row['action_summary'] += '\n' + PUSH_ONLY
    await ensure_card(db, SID, [row])
    todo = db.todos[0]
    permission = db.approval_cards[row['id'], SID]
    permission['expires_at'] = NOW - timedelta(minutes=1)
    db.jobs = []
    if case == 'completed':
        # Archived jobs are no longer in the normal lookback query.
        archived = job('done', commit_hash=SHA, phase='push_only_by_directive',
                       instruction=PUSH_ONLY, created_at=DECIDED+timedelta(seconds=1),
                       completed_at=DECIDED+timedelta(seconds=2))
        db.archived_jobs = [archived]
    elif case == 'failed':
        first = job('error', created_at=DECIDED+timedelta(seconds=1))
        last = job('rejected_done')
        last.update(job_id='runner-abcdef12', created_at=DECIDED + timedelta(seconds=1))
        db.jobs = [first, last]
        permission['action_summary'] += '\n' + last['job_id']
    elif case == 'unexpired':
        permission['expires_at'] = NOW + timedelta(hours=1)
    elif case == 'missing':
        db.jobs = [job('done', completed_at=NOW-timedelta(hours=1))]
        permission['action_summary'] += '\nrunner-abcdef12'
    elif case == 'new_tool':
        permission['approval_scope'] = {'policy_tool_raw': 'db_safe_write'}
    db.approval_cards[row['id'], SID] = permission

    await sync.sync_runner_todos()

    reason = todo['metadata']['reason']
    if case == 'completed':
        assert todo['status'] == 'completed' and 'runner-1234abcd' in reason and SHA in reason
    elif case == 'failed':
        assert todo['status'] == 'failed' and 'runner-1234abcd' in reason and 'error' in reason
    elif case in ('expired', 'missing', 'new_tool'):
        assert todo['status'] == 'skipped' and reason == '승인 카드 만료'
    else:
        assert todo['status'] == 'pending' and reason == ''
    if case != 'unexpired':
        assert todo['metadata']['audit'][-1]['source'] == 'runner_todo_sync'


@run_async
async def test_card_submitted_after_decision(db):
    db.jobs = []
    rows = [card()]
    await ensure_card(db, SID, rows)
    assert db.todos[0]['status'] == 'pending'
    successor = job()
    successor.update(job_id='runner-abcdef12', instruction='RETRY_OF_LINK: runner-1234abcd',
                     created_at=DECIDED+timedelta(seconds=1))
    db.jobs.append(successor)
    await sync.sync_runner_todos()
    assert db.todos[0]['status'] == 'in_progress'
    assert db.todos[0]['metadata']['reason'] == '검증 대기 · 작업 runner-abcdef12 · queued/queued'
    await ensure_card(db, SID, rows)
    assert rows[0]['already_submitted_job_id'] == 'runner-abcdef12'
    assert db.todos[0]['status'] == 'in_progress'


@pytest.mark.parametrize(('old_status', 'archived'), [('pending', False), ('completed', False), ('completed', True)])
@pytest.mark.parametrize('boundary', [None, 'expires_at', 'replacement_at'])
@run_async
async def test_card_18e6235c_follows_review_failure_and_retry(db, old_status, archived, boundary):
    row = card()
    row.update(id='18e6235c-1234-4321-8234-123456789abc',
               action_summary=f'TITLE: 자동 승인 작업\n{PUSH_ONLY}')
    db.jobs = []
    await ensure_card(db, SID, [row])
    todo = db.todos[0]
    if old_status == 'completed':
        todo.update(status='completed', completed_at=DECIDED + timedelta(seconds=10))
        todo['metadata']['reason'] = '제출됨: runner-e2f7cf89'
    attempt = job('review_failed', job_id='runner-e2f7cf89',
                  instruction=f'승인 카드 18e6235c\n{PUSH_ONLY}', created_at=DECIDED + timedelta(seconds=5))
    if archived:
        attempt['instruction'] = f'TITLE: 카드 18e6235c 후속 검증\n{PUSH_ONLY}'
        db.archived_jobs.append(attempt)
    else:
        db.jobs.append(attempt)

    await sync.sync_runner_todos()
    assert todo['status'] == 'failed'
    assert 'runner-e2f7cf89' in todo['metadata']['reason'] and 'review_failed' in todo['metadata']['reason']
    assert todo['metadata']['audit'][-1]['from'] == old_status

    permission = db.approval_cards[row['id'], SID]
    if boundary:
        permission[boundary] = DECIDED + timedelta(seconds=20)
    if boundary == 'replacement_at':
        permission['replacement'] = str(uuid4())
    retry = job('running', job_id='runner-aaaa1234', instruction=f'RETRY_OF_LINK: runner-e2f7cf89\n{PUSH_ONLY}',
                created_at=DECIDED + timedelta(seconds=30))
    db.jobs.append(retry)
    await sync.sync_runner_todos()
    assert todo['status'] == 'in_progress'
    if not boundary:
        await ensure_card(db, SID, [row])
        assert row['already_submitted_job_id'] == retry['job_id']
    retry.update(status='done', phase='push_only_by_directive', commit_hash=SHA)
    await sync.sync_runner_todos()
    assert todo['status'] == 'completed'
    assert todo['metadata']['reason'] == f"실행 확인 · 작업 {retry['job_id']} · 커밋 {SHA} · 푸시 검증"
    writes = db.writes
    await sync.sync_runner_todos()
    assert db.writes == writes


@pytest.mark.parametrize(('receipt_tool', 'approval_sha', 'expected'), [
    ('pipeline_runner_submit', None, 'completed'),
    ('pipeline_runner_approve', SHA, 'completed'),
    ('pipeline_runner_approve', 'b' * 40, 'in_progress'),
])
@run_async
async def test_direct_runner_receipt_follows_exact_job(db, receipt_tool, approval_sha, expected):
    row = card()
    receipt = {'job_id': 'runner-abcdef12', 'commit': approval_sha}
    inputs = ({'project': 'AADS', 'instruction': PUSH_ONLY} if receipt_tool == 'pipeline_runner_submit'
              else {'job_id': receipt['job_id'], 'action': 'approve'})
    scope = {'policy_tool_raw': receipt_tool, 'exec_tool': receipt_tool, 'exec_input': inputs,
             'approval_receipt': receipt,
             'approval_execution': {'direct_allowed': True, 'status': 'done'}}
    row['approval_scope'] = scope
    db.jobs = []
    await ensure_card(db, SID, [row])
    await sync.finish_direct_approval_todo(db, SID, row, receipt=receipt)
    todo = db.todos[0]
    assert todo['status'] == 'in_progress'
    attempt = job('approved', job_id=receipt['job_id'], phase='awaiting_approval', instruction=PUSH_ONLY,
                  commit_hash=SHA, tenant_id=OTHER_TENANT)
    db.jobs.append(attempt)
    await sync.sync_runner_todos()
    assert 'approved' not in todo['metadata']['reason']
    assert len(db.todos) == 1
    attempt['tenant_id'] = TENANT
    await sync.sync_runner_todos()
    assert todo['status'] == 'in_progress' and 'approved' in todo['metadata']['reason']
    attempt.update(status='error', phase='review_failed')
    await sync.sync_runner_todos()
    assert todo['status'] == 'failed'
    attempt.update(status='queued', phase='queued')
    await sync.sync_runner_todos()
    assert todo['status'] == 'in_progress'
    attempt.update(status='done', phase='push_only_by_directive')
    await sync.sync_runner_todos()
    assert todo['status'] == expected


@pytest.mark.parametrize(('override', 'expected'), [
    ({}, 'completed'),
    ({'job_id': 'runner-ffffffff'}, 'in_progress'),
    ({'approved_sha': 'c' * 40}, 'in_progress'),
    ({'to': 'c' * 40}, 'in_progress'),
    ({'patch_id': ''}, 'in_progress'),
])
@run_async
async def test_direct_approval_survives_rebase_only_with_patch_proof(db, override, expected):
    row = card()
    receipt = {'job_id': 'runner-abcdef12', 'commit': 'b' * 40}
    row['approval_scope'] = {
        'policy_tool_raw': 'pipeline_runner_approve', 'exec_tool': 'pipeline_runner_approve',
        'exec_input': {'job_id': receipt['job_id'], 'action': 'approve'}, 'approval_receipt': receipt,
        'approval_execution': {'direct_allowed': True, 'status': 'done'}}
    db.jobs = [job('done', job_id=receipt['job_id'], phase='push_only_by_directive', instruction=PUSH_ONLY,
                   commit_hash=SHA)]
    await ensure_card(db, SID, [row])
    await sync.sync_runner_todos()
    todo = db.todos[0]
    assert todo['status'] == 'in_progress' and '승인 커밋 불일치' in todo['metadata']['reason']
    db.runner_events = [{'job_id': receipt['job_id'], 'approved_sha': 'b' * 40, 'to': SHA,
                         'patch_id': 'd' * 40, **override}]
    await sync.sync_runner_todos()
    assert todo['status'] == expected


@pytest.mark.parametrize('tool', ['pipeline_runner_submit', 'pipeline_runner_approve'])
@pytest.mark.parametrize(('directive', 'verified_phase'), [
    (PUSH_ONLY, 'push_only_by_directive'), ('VERIFY_ONLY: true', 'verify_only_passed'),
])
@pytest.mark.parametrize('archived', [False, True])
@run_async
async def test_direct_receipt_rejects_links_across_projects(db, tool, directive, verified_phase, archived):
    approved = f'TITLE: 승인된 작업\n{directive}'
    root = job('review_failed', job_id='runner-1234abcd', instruction=approved,
               created_at=DECIDED + timedelta(seconds=1), commit_hash=SHA)
    receipt = {'job_id': root['job_id'], 'commit': SHA}
    inputs = ({'project': 'AADS', 'instruction': approved} if tool == 'pipeline_runner_submit'
              else {'job_id': root['job_id'], 'action': 'approve'})
    row = card()
    row['approval_scope'] = {
        'policy_tool_raw': tool, 'exec_tool': tool, 'exec_input': inputs, 'approval_receipt': receipt,
        'approval_execution': {'direct_allowed': True, 'status': 'done'},
    }
    foreign = job('done', project='GO100', job_id='runner-aaaa1234', phase=verified_phase, commit_hash=SHA,
                  created_at=DECIDED + timedelta(seconds=2), instruction=f"REWORK_OF: {root['job_id']}\n{directive}")
    bridged = {**foreign, 'project': 'AADS', 'job_id': 'runner-aaaa1235',
               'created_at': DECIDED + timedelta(seconds=3),
               'instruction': f"REWORK_OF: {foreign['job_id']}\n{directive}"}
    local = {**bridged, 'job_id': 'runner-aaaa1236', 'created_at': DECIDED + timedelta(seconds=4),
             'instruction': foreign['instruction']}
    db.jobs = [root]
    await ensure_card(db, SID, [row])
    await sync.finish_direct_approval_todo(db, SID, row, receipt=receipt)
    todo = db.todos[0]
    link_rows = db.archived_jobs if archived else db.jobs

    for wrong in (foreign, bridged):
        link_rows.append(wrong)
        await sync.sync_runner_todos()
        assert todo['status'] == 'failed' and root['job_id'] in todo['metadata']['reason']

    link_rows.append(local)
    await sync.sync_runner_todos()
    assert todo['status'] == 'completed' and local['job_id'] in todo['metadata']['reason']


@run_async
async def test_direct_submit_receipt_keeps_cancelled_job_when_exact_submission_succeeds(db):
    root = job('cancelled', job_id='runner-1234abcd', instruction=PUSH_ONLY,
               created_at=DECIDED + timedelta(seconds=1))
    receipt = {'job_id': root['job_id']}
    row = card()
    row['approval_scope'] = {
        'policy_tool_raw': 'pipeline_runner_submit', 'exec_tool': 'pipeline_runner_submit',
        'exec_input': {'project': 'AADS', 'instruction': PUSH_ONLY}, 'approval_receipt': receipt,
        'approval_execution': {'direct_allowed': True, 'status': 'done'},
    }
    db.jobs = [root, job('done', job_id='runner-aaaa1234', instruction=PUSH_ONLY,
                         created_at=DECIDED + timedelta(seconds=2), phase='push_only_by_directive', commit_hash=SHA)]
    await ensure_card(db, SID, [row])
    await sync.finish_direct_approval_todo(db, SID, row, receipt=receipt)
    await sync.sync_runner_todos()
    todo = db.todos[0]
    assert todo['status'] == 'skipped' and root['job_id'] in todo['metadata']['reason']


@pytest.mark.parametrize('tool', ['pipeline_runner_submit', 'pipeline_runner_approve'])
@pytest.mark.parametrize('duplicate_phase', ['cancelled', 'rejected_done'])
@pytest.mark.parametrize('verified_phase', ['push_only_by_directive', 'verify_only_passed'])
@run_async
async def test_direct_receipt_follows_linked_rework_across_expiry_and_cycle(db, tool, duplicate_phase, verified_phase):
    approved = f'{PUSH_ONLY}\nREWORK_OF: runner-aaaa1234'
    if verified_phase == 'verify_only_passed':
        approved += '\nVERIFY_ONLY: true'
    root = job('review_failed', job_id='runner-e2f7cf89', instruction=approved,
               created_at=DECIDED + timedelta(seconds=1), commit_hash=SHA)
    receipt = {'job_id': root['job_id'], 'commit': SHA}
    inputs = ({'project': 'AADS', 'instruction': approved} if tool == 'pipeline_runner_submit'
              else {'job_id': root['job_id'], 'action': 'approve'})
    row = card()
    row.update(expires_at=DECIDED + timedelta(seconds=5), approval_scope={
        'policy_tool_raw': tool, 'exec_tool': tool, 'exec_input': inputs, 'approval_receipt': receipt,
        'approval_execution': {'direct_allowed': True, 'status': 'done'},
    })
    db.jobs = [root]
    await ensure_card(db, SID, [row])
    await sync.finish_direct_approval_todo(db, SID, row, receipt=receipt)
    todo = db.todos[0]
    await sync.sync_runner_todos()
    assert todo['status'] == 'failed' and root['job_id'] in todo['metadata']['reason']

    retry = job('done', job_id='runner-aaaa1234', phase=verified_phase, commit_hash='b' * 40,
                created_at=DECIDED + timedelta(seconds=10), instruction=(
                    f"AUTO_REWORK_OF: {root['job_id']}\nREWORK_OF: {root['job_id']}\n{PUSH_ONLY}"
                ))
    duplicate = job('done', job_id='runner-aaaa1235', phase=duplicate_phase,
                    created_at=DECIDED + timedelta(seconds=11), instruction=f"RETRY_OF_LINK: {retry['job_id']}")
    db.archived_jobs.append(db.jobs.pop())
    db.jobs.extend([retry, duplicate])
    await sync.sync_runner_todos()
    assert todo['status'] == 'completed'
    assert retry['job_id'] in todo['metadata']['reason'] and retry['commit_hash'] in todo['metadata']['reason']


@run_async
async def test_reused_direct_job_requires_approved_instruction_fingerprint(db):
    from app.api.pipeline_runner import _compute_instruction_hash
    from app.services.document_refs import with_rdoc_block

    row = card()
    approved = f'TITLE: 반복 작업\n{PUSH_ONLY}\nTASK_ID: APPROVED-001'
    receipt = {'job_id': 'runner-abcdef12', 'submission_status': 'reused'}
    row['approval_scope'] = {'policy_tool_raw': 'pipeline_runner_submit', 'exec_tool': 'pipeline_runner_submit',
                             'exec_input': {'project': 'AADS', 'instruction': approved}, 'approval_receipt': receipt,
                             'approval_execution': {'direct_allowed': True, 'status': 'done'}}
    different = approved.replace('APPROVED-001', 'OTHER-002')
    attempt = job('done', job_id=receipt['job_id'], phase='push_only_by_directive', commit_hash=SHA,
                  instruction=with_rdoc_block(different, receipt['job_id']),
                  instruction_hash=_compute_instruction_hash('AADS', different))
    db.jobs = [attempt]
    await ensure_card(db, SID, [row])
    todo = db.todos[0]
    todo['status'] = 'completed'
    todo['metadata']['reason'] = f"실행 근거 · 작업 {receipt['job_id']}"
    await sync.sync_runner_todos()
    assert todo['status'] == 'in_progress' and '승인 지문 불일치' in todo['metadata']['reason']
    attempt.update(instruction=with_rdoc_block(approved, receipt['job_id']),
                   instruction_hash=_compute_instruction_hash('AADS', approved))
    await sync.sync_runner_todos()
    assert todo['status'] == 'completed'


@pytest.mark.parametrize(('override', 'expected'), [
    ({'status': 'queued', 'phase': 'queued'}, 'in_progress'),
    ({'status': 'success_partial'}, 'in_progress'),
    ({'status': 'failed', 'phase': 'rolled_back'}, 'failed'),
    ({'release_sha': 'b' * 40}, 'in_progress'),
    ({'session': uuid4()}, 'in_progress'),
    ({'runner_job_id': 'runner-ffffffff'}, 'in_progress'),
    ({}, 'completed'),
])
@run_async
async def test_deployment_card_requires_bound_certification(db, override, expected):
    row = card()
    row['approval_scope'] = {'policy_tool_raw': 'pipeline_runner_submit'}
    db.jobs = []
    await ensure_card(db, SID, [row])
    attempt = job('done', job_id='runner-abcdef12', phase='push_only_by_directive', commit_hash=SHA,
                  instruction=f'REWORK_OF: runner-1234abcd\n{PUSH_ONLY}', created_at=DECIDED + timedelta(seconds=5))
    db.jobs.append(attempt)
    await sync.sync_runner_todos()
    assert db.todos[0]['status'] == 'in_progress'
    attempt['phase'] = 'done'
    db.deploys.append({'id': 17, 'session': None, 'status': 'success', 'phase': 'completed',
                       'created_at': DECIDED + timedelta(seconds=10), 'runner_job_id': attempt['job_id'],
                       'release_sha': SHA, 'image_digest': 'digest', 'standby_digest': 'digest', **override})
    await sync.sync_runner_todos()
    assert db.todos[0]['status'] == expected
    if expected == 'completed':
        # A certified row for the same job also exists while the runner is still finalizing.
        db.todos[0]['status'] = 'in_progress'
        attempt['phase'] = 'deploy_queued'
        await sync.sync_runner_todos()
        assert db.todos[0]['status'] == 'in_progress'


@pytest.mark.parametrize('mismatch', ['session', 'tenant', 'permission', 'prefix_collision', 'wrong_link', 'manual'])
@run_async
async def test_ambiguous_old_completion_is_preserved(db, mismatch):
    row = card()
    row.update(id='18e6235c-1234-4321-8234-123456789abc', action_summary='TITLE: 자동 승인 작업')
    db.jobs = []
    await ensure_card(db, SID, [row])
    todo = db.todos[0]
    todo['status'] = 'completed'
    todo['metadata']['reason'] = '제출됨: runner-e2f7cf89'
    attempt = job('review_failed', job_id='runner-e2f7cf89',
                  instruction='승인 카드 18e6235c', created_at=DECIDED + timedelta(seconds=5))
    permission = db.approval_cards[row['id'], SID]
    if mismatch == 'session':
        attempt['chat_session_id'] = SID2
    elif mismatch == 'tenant':
        attempt['tenant_id'] = OTHER_TENANT
    elif mismatch == 'permission':
        permission['tenant_id'] = OTHER_TENANT
    elif mismatch == 'prefix_collision':
        permission['unique_prefix'] = False
    elif mismatch == 'wrong_link':
        attempt['instruction'] = '승인 카드 fedcba98'
    else:
        todo['metadata']['updated_from'] = 'todo_write'
    db.jobs.append(attempt)
    before = copy.deepcopy(todo)
    await sync.sync_runner_todos()
    assert todo == before


@pytest.mark.parametrize('tool,expected', [
    ('pipeline_runner_submit', 'in_progress'),
    ('pipeline_runner_approve', 'in_progress'),
    ('canonical_document_register', 'skipped'),
    ('db_safe_write', 'skipped'),
])
@run_async
async def test_replaced_card_uses_tool_specific_completion_path(db, tool, expected):
    row = card()
    row['approval_scope'] = {'policy_tool_raw': tool}
    db.jobs = []
    await ensure_card(db, SID, [row])
    db.approval_cards[row['id'], SID].update(replacement='new-card', replacement_at=NOW,
                                            expires_at=NOW - timedelta(minutes=1))
    successor = job()
    successor.update(job_id='runner-abcdef12', instruction='RETRY_OF_LINK: runner-1234abcd',
                     created_at=DECIDED + timedelta(seconds=1))
    db.jobs.append(successor)

    await sync.sync_runner_todos()

    assert db.todos[0]['status'] == expected
    assert db.todos[0]['metadata']['reason'] == (
        '검증 대기 · 작업 runner-abcdef12 · queued/queued' if expected == 'in_progress' else '새 카드로 대체됨: new-card'
    )


@pytest.mark.parametrize('instruction,phase,session,offset,expected', [
    ('승인 카드 84da7417', 'done', SID, 1, 'in_progress'),
    ('승인 카드 (84DA7417)', 'done', SID, 1, 'in_progress'),
    ('APPROVAL_CARD_ID: 84da7417-1234-4321-8234-123456789abc', 'done', SID, 1, 'in_progress'),
    ('다른 작업 84da7417', 'done', SID, 1, 'pending'),
    ('승인 카드 언급 없음', 'done', SID, 1, 'pending'),
    ('승인 카드 84da7417f', 'done', SID, 1, 'pending'),
    ('승인 카드 84da7417', 'rejected_done', SID, 1, 'skipped'),
    ('승인 카드 84da7417', 'cancelled', SID, 1, 'skipped'),
    ('승인 카드 84da7417', 'done', SID2, 1, 'pending'),
    ('승인 카드 84da7417', 'done', SID, 0, 'pending'),
])
@run_async
async def test_card_without_runner_ids_matches_prefix_after_decision(db, instruction, phase, session, offset, expected):
    row = card()
    row.update(id='84da7417-1234-4321-8234-123456789abc', action_summary='TITLE: 신규 승인')
    db.jobs = []
    await ensure_card(db, SID, [row])
    assert db.todos[0]['metadata']['runner_ids'] == []
    successor = job('done')
    successor.update(job_id='runner-2733ed87', chat_session_id=session, phase=phase,
                     instruction=instruction, created_at=DECIDED+timedelta(seconds=offset))
    db.jobs.append(successor)

    await sync.sync_runner_todos()

    assert db.todos[0]['status'] == expected
    if expected == 'in_progress':
        assert db.todos[0]['metadata']['reason'] == '검증 대기 · 작업 runner-2733ed87 · done/done'
        await ensure_card(db, SID, [row])
        assert row['already_submitted_job_id'] == 'runner-2733ed87'


@pytest.mark.parametrize('prefix,instruction', [
    ('ac820d6f', 'APPROVAL: 대표님 승인 카드 ac820d6f (2026-12-04 KST), GO100 relay 651112ec'),
    ('a9451611', '## 배경 (대표님 승인 카드 a9451611)'),
    ('784ccdf6', '배경: 대표님이 운영 동기화 배포(카드 784ccdf6)를 승인했다.'),
    ('eb0106ef', 'DEPLOY_POLICY: push_only (대표님 승인 카드 eb0106ef, 2026-12-04 16:4x KST: 러너 제출·push 까지)'),
    ('d5d76baf', 'DEPLOY_POLICY: push_only (사유: 플래그 기본 0. CEO 승인 카드 cb03d95f·d5d76baf, 12-05 09:37 KST)'),
    ('8e2dc156', 'APPROVAL: CEO 카드 8e2dc156 (2026-12-05 02:37 KST 승인)'),
    ('4e518739', 'DEPLOY_POLICY: push_only (CEO 승인 카드 4e518739 범위: 러너 제출·push 까지)'),
    ('41a10ed0', '## 배경 (CEO 승인 2026-12-04, 카드 41a10ed0)'),
    ('02a8b3ad', 'APPROVAL: 대표 승인 카드 02a8b3ad (12/05 08:33 KST)'),
    ('ddc23f2e', 'DEPLOY_POLICY_REASON: 대표님 승인 카드 ddc23f2e(2026-12-04 13:0x KST, 범위는 러너 구현과 push까지)'),
    ('9ccd6369', 'DEPLOY_POLICY_REASON: 대표님 승인 카드 9ccd6369 범위가 push까지. 릴리스 폴더(7914280e8)'),
    ('3219f4ba', 'DEPLOY_POLICY_REASON: 대표님 승인 범위는 "러너 1회 제출"(카드 3219f4ba, 2026-12-04 KST)'),
    ('84da7417', 'APPROVAL_CARD: bada86dc·2b9cdab0·84da7417'),
    ('84da7417', '재현:\n- 인용\nAPPROVAL_CARD_ID: 84da7417'),
    ('84da7417', '원인:\n- 승인 카드 84da7417\n\n승인 카드 84da7417'),
    ('84da7417', '승인 카드 84da7417, relay aaaaaaaa 및 commit bbbbbbbb'),
    ('84da7417', '승인 카드 bada86dc·2b9cdab0·39a746d5 및 카드 84da7417'),
])
@run_async
async def test_card_reference_accepts_operational_directives(db, prefix, instruction):
    permission = {'id': prefix + '-1234-4321-8234-123456789abc', 'unique_prefix': True,
                  'decided_at': DECIDED, 'tenant_id': TENANT}
    db.jobs = [job(instruction=instruction, created_at=DECIDED + timedelta(seconds=1))]
    result = await sync._card_successor(db, SID, permission, set(), NOW)
    assert result[None]['job_id'] == 'runner-1234abcd'


@pytest.mark.parametrize('historical', [False, True])
@pytest.mark.parametrize('prefix,instruction', [
    (prefix, '재현(12/05 10:00 KST): pipeline_runner_submit 카드 3건(bada86dc·2b9cdab0·39a746d5)이 pending 으로 남음. 3건은 session_policy 로 자동승인됨.')
    for prefix in ('bada86dc', '2b9cdab0', '39a746d5')
] + [
    ('39a746d5', '재현(12/06 운영 DB):\n- 승인 카드 39a746d5([P0/S] 진단)의 TODO 가 잘못 연결됐다.'),
    ('84da7417', 'DEPLOY_POLICY_REASON: bada86dc·2b9cdab0·84da7417'),
    ('84da7417', '승인 카드 bada86dc, 2b9cdab0 / 84da7417'),
    ('84da7417', '* 증상: 승인 카드 84da7417'),
    ('84da7417', '원인:\n- 승인 카드 84da7417'),
])
@run_async
async def test_card_reference_rejects_quoted_evidence(db, prefix, instruction, historical):
    permission = {'id': prefix + '-1234-4321-8234-123456789abc', 'unique_prefix': True,
                  'decided_at': DECIDED, 'tenant_id': TENANT}
    db.jobs = [job(job_id='runner-4bf1fe54', instruction=instruction,
                   created_at=DECIDED + timedelta(seconds=1))]
    result = await sync._card_successor(db, SID, permission, set(), NOW,
                                        historical_job='runner-4bf1fe54' if historical else None)
    assert result == {}


@pytest.mark.parametrize('unique_prefix,instruction,expected', [
    (True, 'TITLE: 카드 18e6235c 후속 검증', True),
    (False, 'TITLE: 카드 18e6235c 후속 검증', False),
    (False, 'TITLE: 카드 18e6235c-1234-4321-8234-123456789abc 후속 검증', True),
    (True, 'TITLE: 카드 x18e6235c 후속 검증', False),
])
@run_async
async def test_historical_card_reference_keeps_token_boundaries(db, unique_prefix, instruction, expected):
    permission = {'id': '18e6235c-1234-4321-8234-123456789abc', 'unique_prefix': unique_prefix,
                  'decided_at': DECIDED, 'tenant_id': TENANT}
    db.jobs = [job(instruction=instruction, created_at=DECIDED + timedelta(seconds=1))]
    result = await sync._card_successor(db, SID, permission, set(), NOW, historical_job='runner-1234abcd')
    assert bool(result) is expected


@run_async
async def test_card_with_runner_id_keeps_existing_reference_rules(db):
    permission = {'id': '84da7417-1234-4321-8234-123456789abc', 'unique_prefix': True,
                  'decided_at': DECIDED, 'tenant_id': TENANT}
    db.jobs = [job(job_id='runner-4bf1fe54', instruction='재현: 승인 카드 84da7417',
                   created_at=DECIDED + timedelta(seconds=1))]
    result = await sync._card_successor(db, SID, permission, {'runner-1234abcd'}, NOW)
    assert result['runner-1234abcd']['job_id'] == 'runner-4bf1fe54'


@run_async
async def test_existing_submission_and_prompt(db):
    successor = job()
    successor.update(job_id='runner-abcdef12', instruction='REWORK_OF: runner-1234abcd',
                     created_at=DECIDED+timedelta(seconds=1))
    db.jobs.append(successor)
    rows = [card()]
    await ensure_card(db, SID, rows)
    assert db.todos[0]['status'] == 'in_progress'
    assert '중복 제출 금지' in db.todos[0]['metadata']['reason']
    # Load the pure formatter without importing unrelated API dependencies.
    tree = ast.parse(Path('app/api/project_docs.py').read_text())
    func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_next_step_decision_prompt')
    namespace = {'re': __import__('re')}
    exec(compile(ast.Module(body=[func], type_ignores=[]), '<prompt>', 'exec'), namespace)
    assert '(이미 제출됨: runner-abcdef12)' in namespace[func.name](rows)


@run_async
async def test_card_age_and_manual_completion(db):
    db.jobs = []
    row = card()
    row['decided_at'] = NOW-timedelta(hours=3)
    row['created_at'] = row['decided_at'] - timedelta(minutes=1)
    await ensure_card(db, SID, [row])
    await sync.sync_runner_todos()
    assert db.todos[0]['title'].startswith('[승인됨·미제출 2h+]')
    db.todos[0]['status'] = 'completed'
    await sync.sync_runner_todos()
    assert db.todos[0]['status'] == 'completed'


@run_async
async def test_disabled(db, monkeypatch):
    monkeypatch.setenv('RUNNER_TODO_SYNC_ENABLED', 'false')
    await sync.sync_runner_todos()
    await ensure_card(db, SID, [card()])
    assert db.writes == 0
    assert not db.locked


@pytest.mark.parametrize('link', ['RETRY_OF_LINK', 'REWORK_OF', 'AUTO_REWORK_OF'])
@run_async
async def test_retry_links_and_session_isolation(db, link):
    db.jobs[0].update(status='error', phase='review_failed')
    successor = job()
    successor.update(job_id='runner-abcdef12', instruction=f'{link}: runner-1234abcd',
                     chat_session_id=str(uuid4()))
    db.jobs.append(successor)
    await sync.sync_runner_todos()
    assert db.todos[0]['status'] == 'pending'
    successor['chat_session_id'] = SID
    await sync.sync_runner_todos()
    assert db.todos[0]['status'] == 'skipped'


@pytest.mark.parametrize('flag', ['0', 'false', 'FALSE'])
@run_async
async def test_disable_values(db, monkeypatch, flag):
    monkeypatch.setenv('RUNNER_TODO_SYNC_ENABLED', flag)
    assert await sync.sync_runner_todos() == {'enabled': False}
    assert db.writes == 0


@pytest.mark.parametrize('existing', [True, False])
@pytest.mark.parametrize('link', ['RETRY_OF_LINK', 'REWORK_OF', 'AUTO_REWORK_OF'])
@run_async
async def test_card_requires_successor_link(db, existing, link):
    created_at = DECIDED+timedelta(seconds=-1 if existing else 1)
    db.jobs[0].update(instruction=f'{link}: runner-1234abcd', created_at=created_at)
    unrelated = job()
    unrelated.update(job_id='runner-abcdef12', instruction='본문 참고 runner-1234abcd', created_at=created_at)
    db.jobs.append(unrelated)
    row = card()
    await ensure_card(db, SID, [row])
    permission = db.approval_cards[row['id'], SID]
    assert await sync._card_successor(db, SID, permission, {'runner-1234abcd'}, NOW) == {}
    unrelated['instruction'] = f'{link}: runner-1234abcd'
    result = await sync._card_successor(db, SID, permission, {'runner-1234abcd'}, NOW)
    assert result == ({} if existing else {'runner-1234abcd': unrelated})


@pytest.mark.parametrize('phase', ['rejected_done', 'cancelled'])
@pytest.mark.parametrize('existing', [True, False])
@run_async
async def test_card_terminal_phase_overrides_done(db, phase, existing):
    successor = job('done')
    successor.update(job_id='runner-abcdef12', phase=phase, instruction='REWORK_OF: runner-1234abcd',
                     created_at=DECIDED+timedelta(seconds=-1 if existing else 1))
    db.jobs = [successor]
    assert sync.state_of(successor, [], NOW)[:2] == ('skipped', '반려' if phase == 'rejected_done' else '취소')
    rows = [card()]
    await ensure_card(db, SID, rows)
    assert 'already_submitted_job_id' not in rows[0]
    await sync.sync_runner_todos()
    todo = next(t for t in db.todos if t['source'] == 'approved_card')
    assert todo['status'] == ('pending' if existing else 'skipped')


@run_async
async def test_approval_skips_busy_lock(db, monkeypatch):
    async def busy(*args):
        return False
    monkeypatch.setattr(db, 'fetchval', busy)
    await ensure_card(db, SID, [card()])
    assert not db.todos
    assert db.writes == 0


@pytest.mark.parametrize('terminal', ['completed', 'skipped', 'failed'])
@pytest.mark.parametrize('submitted', [True, False])
@run_async
async def test_card_terminal_change_after_scan_is_preserved(db, monkeypatch, terminal, submitted):
    db.jobs = []
    await ensure_card(db, SID, [card()])
    if submitted:
        successor = job()
        successor.update(job_id='runner-abcdef12', instruction='REWORK_OF: runner-1234abcd',
                         created_at=DECIDED+timedelta(seconds=1), chat_session_id=SID)
        db.jobs = [successor]
        await sync.sync_runner_todos()
        # Restore the card to the scanned active state before injecting the race.
        db.todos[0]['status'] = 'pending'
    original = db.fetchrow
    async def concurrent_completion(sql, *args):
        if 'FOR UPDATE' in sql:
            db.todos[0]['status'] = terminal
            db.todos[0]['title'] = '사용자 결정'
        return await original(sql, *args)
    monkeypatch.setattr(db, 'fetchrow', concurrent_completion)
    if not submitted:
        # No write is needed in this case, so inject the user edit after the
        # batch snapshot rather than waiting for a row lock that is skipped.
        original_fetch = db.fetch
        async def concurrent_after_snapshot(sql, *args):
            result = await original_fetch(sql, *args)
            if 'metadata->>$1 = ANY' in sql and args[0] == 'card_id':
                db.todos[0]['status'] = terminal
                db.todos[0]['title'] = '사용자 결정'
            return result
        monkeypatch.setattr(db, 'fetch', concurrent_after_snapshot)
    before = db.writes
    await sync.sync_runner_todos()
    assert db.todos[0]['status'] == terminal
    assert db.todos[0]['title'] == '사용자 결정'
    assert db.writes == before


@run_async
async def test_insert_sql_has_varchar_cast_for_case_condition(db):
    await sync.sync_runner_todos()
    insert_sqls = [sql for sql in db.sqls if sql.startswith('INSERT')]
    assert len(insert_sqls) > 0
    for sql in insert_sqls:
        assert "$3::varchar IN ('completed','skipped','failed')" in sql, \
            f"INSERT SQL missing $3::varchar cast: {sql}"


@run_async
async def test_update_sql_has_varchar_cast_for_case_condition(db):
    db.jobs[0].update(status='done', phase='done')
    await sync.sync_runner_todos()
    db.jobs[0].update(status='running', phase='running', updated_at=NOW-timedelta(minutes=31))
    await sync.sync_runner_todos()
    update_sqls = [sql for sql in db.sqls if sql.startswith('UPDATE')]
    assert len(update_sqls) > 0
    for sql in update_sqls:
        assert "$3::varchar IN ('completed','skipped','failed')" in sql, \
            f"UPDATE SQL missing $3::varchar cast: {sql}"


@run_async
async def test_priority_from_title_tag(db):
    db.jobs[0]['instruction'] = 'TITLE: [P0/XS] 핫픽스'
    await sync.sync_runner_todos()
    assert db.todos[0]['metadata']['priority'] == 'P0'
    assert db.goal_queries == 0


@run_async
async def test_priority_inherited_from_goal(db):
    goal_id = str(uuid4())
    db.goals = {goal_id: 'P1'}
    db.jobs[0]['instruction'] = f'TITLE: 태그 없는 업무\nGOAL_ID: {goal_id}\n본문'
    await sync.sync_runner_todos()
    assert db.todos[0]['metadata']['priority'] == 'P1'
    assert db.goal_queries == 1


@run_async
async def test_priority_takes_more_urgent_of_title_and_goal(db):
    goal_id = str(uuid4())
    db.goals = {goal_id: 'p1'}
    db.jobs[0]['instruction'] = f'TITLE: [P2] 낮은 제목\nGOAL_ID: {goal_id}'
    await sync.sync_runner_todos()
    assert db.todos[0]['metadata']['priority'] == 'P1'


@run_async
async def test_goal_lookup_is_one_query_and_only_with_goal_id(db):
    # GOAL_ID 가 없는 기존 job 데이터 — goals 조회가 일어나지 않고 priority 키도 생기지 않는다.
    await sync.sync_runner_todos()
    assert db.goal_queries == 0
    assert 'priority' not in db.todos[0]['metadata']
    # 서로 다른 목표를 가진 job 여럿이어도 조회는 1회.
    ids = [str(uuid4()) for _ in range(3)]
    db.goals = {ids[0]: 'P0', ids[1]: 'P3'}
    db.jobs = []
    for n, goal_id in enumerate(ids):
        extra = job()
        extra.update(job_id=f'runner-0000000{n}', instruction=f'TITLE: 업무 {n}\nGOAL_ID: {goal_id}')
        db.jobs.append(extra)
    await sync.sync_runner_todos()
    assert db.goal_queries == 1
    by_job = {t['metadata']['runner_job_id']: t['metadata'].get('priority') for t in db.todos
              if t['source'] == 'runner_job' and t['metadata']['runner_job_id'].startswith('runner-0000000')}
    assert by_job == {'runner-00000000': 'P0', 'runner-00000001': 'P3', 'runner-00000002': None}


@run_async
async def test_invalid_goal_priority_or_malformed_goal_id_is_ignored(db):
    goal_id = str(uuid4())
    db.goals = {goal_id: 'P9'}
    db.jobs[0]['instruction'] = f'TITLE: 업무\nGOAL_ID: {goal_id}'
    bad = job()
    bad.update(job_id='runner-badbad01', instruction='TITLE: 깨진 id\nGOAL_ID: ' + '-' * 36)
    db.jobs.append(bad)
    await sync.sync_runner_todos()
    assert all('priority' not in t['metadata'] for t in db.todos)


@run_async
async def test_priority_does_not_cause_repeated_updates(db):
    db.jobs[0]['instruction'] = 'TITLE: [P1/S] 업무'
    await sync.sync_runner_todos()
    await sync.sync_runner_todos()
    assert db.writes == 1


@run_async
async def test_approved_card_gets_priority_from_text(db):
    db.jobs = []
    row = card()
    row['action_summary'] = 'TITLE: [P1/M] 재작업 승인\nrunner-1234abcd'
    await ensure_card(db, SID, [row])
    assert db.todos[0]['metadata']['priority'] == 'P1'
    await sync.sync_runner_todos()
    assert db.todos[0]['metadata']['priority'] == 'P1'
    plain = card()
    plain['id'] = str(uuid4())
    await ensure_card(db, SID, [plain])
    assert 'priority' not in db.todos[1]['metadata']


# ── 후속 job 조회는 사이클당 최대 1회 (실패 job 수만큼 N+1 조회하던 것을 일괄 조회로) ──

def failed_job(job_id, session=SID, status='review_failed'):
    item = job(status)
    item.update(job_id=job_id, chat_session_id=session, instruction=f'TITLE: 실패 {job_id}')
    return item


def successor_job(job_id, parent, session=SID, link='RETRY_OF_LINK', **kwargs):
    item = job()
    item.update(job_id=job_id, chat_session_id=session, instruction=f'{link}: {parent}', **kwargs)
    return item


def runner_todos(db):
    return {t['metadata']['runner_job_id']: t for t in db.todos if t['source'] == 'runner_job'}


@run_async
async def test_no_failed_jobs_means_no_link_query(db):
    jobs = []
    for n, status in enumerate(['queued', 'running', 'awaiting_approval', 'done']):
        item = job(status)
        # 실패 job 이 아니면 본문에 링크가 있어도 후속 조회 대상이 아니다.
        item.update(job_id=f'runner-1000000{n}', instruction='TITLE: 업무\nRETRY_OF_LINK: runner-f0000001')
        jobs.append(item)
    db.jobs = jobs
    await sync.sync_runner_todos()
    assert db.link_queries == 0
    assert len(db.todos) == 4


@run_async
async def test_many_failed_jobs_across_sessions_use_one_link_query(db):
    f1, f2, f3 = (failed_job(f'runner-f000000{n}') for n in (1, 2, 3))
    f4, f5 = (failed_job(f'runner-f000000{n}', SID2, 'error') for n in (4, 5))
    db.jobs = [
        f1, f2, f3, f4, f5,
        successor_job('runner-a0000001', f1['job_id']),
        successor_job('runner-a0000002', f4['job_id'], SID2, 'REWORK_OF'),
        # 다른 세션의 같은 링크는 후속으로 인정하지 않는다 (색인 키에 세션이 들어 있다).
        successor_job('runner-a0000003', f5['job_id'], SID, 'AUTO_REWORK_OF'),
    ]
    await sync.sync_runner_todos()
    assert db.link_queries == 1
    assert db.link_args == [sorted([SID, SID2])]
    todos = runner_todos(db)
    for parent, successor in [(f1, 'runner-a0000001'), (f4, 'runner-a0000002')]:
        assert todos[parent['job_id']]['status'] == 'skipped'
        assert todos[parent['job_id']]['metadata']['reason'] == f'재작업 {successor} 로 이어짐'
    for pending in (f2, f3, f5):
        assert todos[pending['job_id']]['status'] == 'pending'
        assert todos[pending['job_id']]['metadata']['reason'] == ''
    # 사이클마다 정확히 1회 — job 수에 비례하지 않는다.
    await sync.sync_runner_todos()
    assert db.link_queries == 2


@run_async
async def test_link_query_projects_only_extracted_values_and_filters_failed_ids(db):
    parent = failed_job('runner-f0000001')
    parent['instruction'] += '\nTASK_ID: AADS-TODO-12-R1'
    other = failed_job('runner-f0000002', SID2, 'error')
    other['instruction'] += '\nTASK_ID: AADS-TODO-34-R2'
    db.jobs = [parent, other, successor_job('runner-a0000001', parent['job_id'])]
    await sync.sync_runner_todos()

    sql, (sessions, parents, task_ids) = db.link_sqls[0]
    assert sessions == sorted([SID, SID2])
    assert parents == ['runner-f0000001', 'runner-f0000002']
    assert task_ids == ['AADS-TODO-12', 'AADS-TODO-34']
    projection = sql.split('SELECT job_id, chat_session_id, parent_job_id, status, phase, created_at,', 1)[1]
    assert 'instruction' not in projection
    assert 'parent_job_id = ANY($2::text[])' in sql
    assert 'base_task_id = ANY($3::text[])' in sql
    assert 'DISTINCT ON (chat_session_id, base_task_id)' in sql


@run_async
async def test_latest_completed_task_and_duplicate_links(db):
    parent = failed_job('runner-f0000001')
    parent['instruction'] += '\nTASK_ID: AADS-TODO-12-R1'
    older = job('done')
    older.update(job_id='runner-a0000001', instruction='TASK_ID: AADS-TODO-12-R2',
                 created_at=parent['created_at'] + timedelta(seconds=1))
    newest = job('done')
    newest.update(job_id='runner-a0000002', instruction='TASK_ID: AADS-TODO-12-R3',
                  created_at=older['created_at'])
    db.jobs = [parent, newest, older]
    index, completed = await sync._link_index(db, [parent])
    assert not index
    assert completed[SID, 'AADS-TODO-12']['job_id'] == newest['job_id']
    linked = successor_job('runner-a0000003', parent['job_id'])
    linked['instruction'] += '\nREWORK_OF: ' + parent['job_id']
    db.jobs.append(linked)
    index, _ = await sync._link_index(db, [parent])
    assert [row['job_id'] for row in index[SID, parent['job_id']]] == [linked['job_id']]


@run_async
async def test_first_successor_by_created_at_is_used_in_reason(db):
    parent = failed_job('runner-f0000001')
    early = successor_job('runner-a0000009', parent['job_id'], created_at=NOW-timedelta(minutes=50))
    late = successor_job('runner-a0000001', parent['job_id'], link='REWORK_OF', created_at=NOW-timedelta(minutes=30))
    tied = successor_job('runner-a0000005', parent['job_id'], created_at=NOW-timedelta(minutes=30))
    db.jobs = [late, tied, parent, early]
    await sync.sync_runner_todos()
    # job_id 순서(a…1 < a…9)가 아니라 created_at 순서가 우선한다.
    assert runner_todos(db)[parent['job_id']]['metadata']['reason'] == '재작업 runner-a0000009 로 이어짐'
    db.jobs = [late, tied, parent]
    await sync.sync_runner_todos()
    # created_at 이 같으면 job_id 순.
    assert runner_todos(db)[parent['job_id']]['metadata']['reason'] == '재작업 runner-a0000001 로 이어짐'
    assert db.link_queries == 2


@run_async
async def test_successor_outside_lookback_is_recognized_without_todo(db):
    parent = failed_job('runner-f0000001')
    old = successor_job('runner-a0000001', parent['job_id'], status='done', phase='done',
                        updated_at=NOW-timedelta(hours=72))
    db.jobs = [parent, old]
    await sync.sync_runner_todos()
    assert db.link_queries == 1
    assert set(runner_todos(db)) == {parent['job_id']}  # 후속 job 의 TODO 는 만들지 않는다
    todo = runner_todos(db)[parent['job_id']]
    assert todo['status'] == 'skipped'
    assert todo['metadata']['reason'] == '재작업 runner-a0000001 로 이어짐'


@pytest.mark.parametrize('instruction, expected', [
    ('RETRY_OF_LINK: runner-f0000001', 'skipped'),
    ('TITLE: 후속\n  AUTO_REWORK_OF : runner-f0000001\n본문', 'skipped'),
    ('TITLE: 후속\n참고: RETRY_OF_LINK: runner-f0000001 를 볼 것', 'pending'),
    ('TITLE: 후속 REWORK_OF: runner-f0000001', 'pending'),
])
@run_async
async def test_link_must_start_a_line(db, instruction, expected):
    parent = failed_job('runner-f0000001')
    successor = successor_job('runner-a0000001', parent['job_id'])
    successor['instruction'] = instruction
    db.jobs = [parent, successor]
    await sync.sync_runner_todos()
    assert db.link_queries == 1
    assert runner_todos(db)[parent['job_id']]['status'] == expected


@pytest.mark.parametrize('status,phase,session,offset,task_id,expected', [
    ('done', 'done', SID, 1, 'AADS-TODO-12-R2', 'completed'),
    ('running', 'push_only_by_directive', SID, 1, 'AADS-TODO-12-R2', 'completed'),
    ('review_failed', 'review_failed', SID, 1, 'AADS-TODO-12-R2', 'pending'),
    ('done', 'rejected_done', SID, 1, 'AADS-TODO-12-R2', 'pending'),
    ('done', 'done', SID2, 1, 'AADS-TODO-12-R2', 'pending'),
    ('done', 'done', SID, 0, 'AADS-TODO-12-R2', 'pending'),
    ('done', 'done', SID, 1, 'AADS-TODO-12-R2-OTHER', 'pending'),
])
@run_async
async def test_failed_job_falls_back_to_completed_task_id(db, status, phase, session, offset, task_id, expected):
    parent = failed_job('runner-7ed18a26', status='error')
    parent['instruction'] += '\nTASK_ID: AADS-TODO-12-R1'
    successor = job(status)
    successor.update(job_id='runner-dd73a129', chat_session_id=session, phase=phase,
                     instruction=f'TASK_ID: {task_id}',
                     created_at=parent['created_at'] + timedelta(seconds=offset))
    db.jobs = [parent, successor]

    await sync.sync_runner_todos()

    assert db.link_queries == 1
    todo = runner_todos(db)[parent['job_id']]
    assert todo['status'] == expected
    assert todo['metadata']['reason'] == ('후속 완료: runner-dd73a129' if expected == 'completed' else '')


@run_async
async def test_expiring_sources_boundaries_and_audit(monkeypatch):
    from app.services import chat_service
    monkeypatch.setattr(chat_service, '_workspace_project_key_from_context', lambda name, settings: name)
    monkeypatch.setattr(sync, 'POLICY_BROADCAST_EXPIRY_HOURS', 72)
    monkeypatch.setattr(sync, 'EXPIRED_APPROVAL_EXPIRY_HOURS', 24)
    def todo(source, age, status='pending'):
        return dict(id=uuid4(), source=source, status=status, created_at=NOW-timedelta(hours=age),
                    metadata={'original': True})
    policy_old, policy_new, resolved, superseded, other = [
        todo('policy_broadcast', 72), todo('policy_broadcast', 71.999),
        todo('policy_broadcast', 1), todo('policy_broadcast', 1, 'in_progress'), todo('runner_job', 100)]
    resolved['metadata']['handover_entry_id'] = str(uuid4())
    superseded['metadata']['entry_key'] = 'policy-key'
    approval_old, approval_new, missing, pending, decided = [todo('expired_approval', 1) for _ in range(5)]
    rows = [policy_old, policy_new, resolved, superseded, approval_old, approval_new, missing, pending, decided]
    approval_id = str(uuid4())
    class ExpiryConnection:
        def __init__(self):
            self.updates = {}
        async def fetch(self, sql, *args):
            if 'SELECT t.*' in sql:
                assert "t.source IN ('policy_broadcast','expired_approval')" in sql
                assert 'FOR UPDATE OF t' in sql
                return rows
            if 'project_handover_entries' in sql:
                return [dict(todo_id=row['id'], status=state, project_key='AADS', name='AADS', settings={})
                        for row, state in ((resolved, 'resolved'), (superseded, 'superseded'))
                        if row['id'] in args[0]]
            assert 'agent_permission_requests' in sql
            return [dict(todo_id=row['id'], approval_id=approval_id, decision=state,
                         decided_at=when, expires_at=expires)
                    for row, state, when, expires in (
                        (approval_old, 'expired', NOW-timedelta(hours=24), None),
                        (approval_new, 'expired', NOW-timedelta(hours=23, minutes=59), None),
                        (pending, 'pending', None, NOW+timedelta(hours=1)),
                        (decided, 'approved', NOW-timedelta(hours=24), None))]
        async def execute(self, sql, row_id, metadata):
            assert "status='skipped'" in sql
            self.updates[row_id] = json.loads(metadata)
    conn = ExpiryConnection()
    assert await sync._expire_stale_todos(conn, NOW) == 5
    assert set(conn.updates) == {r['id'] for r in (policy_old, resolved, superseded, approval_old, decided)}
    assert other['id'] not in conn.updates
    assert conn.updates[policy_old['id']]['reason'] == '정책 영향 확인 기한(72h) 경과 — 세션 미확인, 필요하면 handover 재확인'
    assert 'resolved' in conn.updates[resolved['id']]['reason']
    assert 'superseded' in conn.updates[superseded['id']]['reason']
    for row, state in ((approval_old, 'expired'), (decided, 'approved')):
        reason = conn.updates[row['id']]['reason']
        assert approval_id in reason and state in reason
    for metadata in conn.updates.values():
        assert metadata['original'] is True
        assert metadata['audit'][-1]['source'] == 'runner_todo_sync'
        assert metadata['audit'][-1]['to'] == 'skipped'


@run_async
async def test_expiry_timeout_rolls_back_savepoint_and_continues(db, monkeypatch, caplog):
    transactions = []

    @asynccontextmanager
    async def transaction():
        transactions.append('begin')
        try:
            yield db
        except Exception:
            transactions.append('rollback')
            raise
        else:
            transactions.append('commit')

    async def timeout(conn, now):
        raise TimeoutError('expiry timed out')

    monkeypatch.setattr(db, 'transaction', transaction)
    monkeypatch.setattr(sync, '_expire_stale_todos', timeout)
    db.jobs = [job()]
    result = await sync.sync_runner_todos()
    assert transactions == ['begin', 'commit', 'begin', 'begin', 'rollback', 'commit']
    assert result['jobs'] == 1 and len(runner_todos(db)) == 1
    assert 'expiry timed out' in caplog.text


@run_async
async def test_auto_approve_sweep_failure_does_not_stop_sync(db, monkeypatch, caplog):
    from app.services import session_auto_approve_policy

    async def fail(conn):
        raise TimeoutError('policy sweep timed out')

    monkeypatch.setattr(session_auto_approve_policy, 'sweep_spent_policies', fail)
    result = await sync.sync_runner_todos()
    assert result['jobs'] == 1 and len(runner_todos(db)) == 1
    assert 'policy sweep timed out' in caplog.text


@run_async
async def test_auto_approve_sweep_timeout_does_not_stop_sync(db, monkeypatch, caplog):
    from app.services import session_auto_approve_policy

    wait_for = asyncio.wait_for

    async def slow(conn):
        await asyncio.sleep(10)

    async def short_wait(coro, timeout):
        assert timeout == 3
        return await wait_for(coro, timeout=0.01)

    monkeypatch.setattr(session_auto_approve_policy, 'sweep_spent_policies', slow)
    monkeypatch.setattr(sync.asyncio, 'wait_for', short_wait)
    result = await sync.sync_runner_todos()
    assert result['jobs'] == 1 and len(runner_todos(db)) == 1
    assert 'auto_approve_expiry_sweep_failed' in caplog.text


@run_async
async def test_expiry_handover_identifiers_and_project_isolation(monkeypatch):
    from app.services import chat_service
    monkeypatch.setattr(chat_service, '_workspace_project_key_from_context', lambda name, settings: name)
    entry_id = uuid4()
    def todo(metadata):
        return dict(id=uuid4(), source='policy_broadcast', status='pending',
                    created_at=NOW, metadata=metadata)
    by_id = todo({'handover_entry_id': str(entry_id)})
    by_key = todo({'entry_key': 'shared'})
    wrong_project = todo({'handover_entry_key': 'other-project'})
    invalid = todo({'handover_entry_id': 'not-a-uuid', 'entry_key': 'shared'})
    rows = [by_id, by_key, wrong_project, invalid]

    class ExpiryConnection:
        def __init__(self):
            self.updates = {}
            self.queries = []
        async def fetch(self, sql, *args):
            if 'SELECT t.*' in sql:
                return rows
            if 'project_handover_entries' in sql:
                self.queries.append((sql, args))
                assert 'h.id::text' not in sql and 'h.tenant_id=s.tenant_id' in sql
                if 'h.id=refs.entry_ref' in sql:
                    assert args == ([by_id['id']], [entry_id])
                    return [dict(todo_id=by_id['id'], status='resolved', project_key='AADS',
                                 name='AADS', settings={})]
                assert 'h.entry_key=refs.entry_ref' in sql
                assert args == ([by_key['id'], wrong_project['id']], ['shared', 'other-project'])
                return [dict(todo_id=by_key['id'], status='superseded', project_key='AADS',
                             name='AADS', settings={}),
                        dict(todo_id=wrong_project['id'], status='resolved', project_key='OTHER',
                             name='AADS', settings={})]
            assert 'agent_permission_requests' in sql
            return []
        async def execute(self, sql, row_id, metadata):
            self.updates[row_id] = json.loads(metadata)

    conn = ExpiryConnection()
    assert await sync._expire_stale_todos(conn, NOW) == 2
    assert set(conn.updates) == {by_id['id'], by_key['id']}
    assert 'resolved' in conn.updates[by_id['id']]['reason']
    assert 'superseded' in conn.updates[by_key['id']]['reason']
    assert len(conn.queries) == 2


@pytest.mark.parametrize('terminal', ['review_failed', 'cancelled', 'rejected_done'])
@run_async
async def test_legacy_card_ignores_preapproval_reference_and_rechecks_retry(db, terminal):
    row = card()
    row['action_summary'] += '\n' + PUSH_ONLY
    db.jobs = [job(terminal)]
    await ensure_card(db, SID, [row])
    todo = db.todos[0]
    await sync.sync_runner_todos()
    assert todo['status'] == 'pending'

    duplicate = job('done', job_id='runner-abcdef12', phase='cancelled',
                    created_at=DECIDED+timedelta(seconds=1), instruction='REWORK_OF: runner-1234abcd')
    db.jobs.append(duplicate)
    await sync.sync_runner_todos()
    assert todo['status'] == 'skipped'

    retry = job('done', job_id='runner-abcdef13', phase='push_only_by_directive', commit_hash=SHA,
                created_at=DECIDED+timedelta(seconds=2), instruction=f'REWORK_OF: runner-abcdef12\n{PUSH_ONLY}')
    db.jobs.append(retry)
    await sync.sync_runner_todos()
    assert todo['status'] == 'completed'
    assert 'runner-abcdef13' in todo['metadata']['reason']


@pytest.mark.parametrize('duplicate_phase', ['cancelled', 'rejected_done'])
@run_async
async def test_explicit_approval_follows_verified_retry_despite_later_duplicate(db, duplicate_phase):
    row = card()
    row['action_summary'] += '\n' + PUSH_ONLY
    row['approval_scope'] = {'policy_tool_raw': 'pipeline_runner_approve'}
    db.jobs = [job('review_failed', completed_at=DECIDED+timedelta(seconds=1))]
    await ensure_card(db, SID, [row])
    todo = db.todos[0]
    await sync.sync_runner_todos()
    assert todo['status'] == 'failed'

    retry = job('done', job_id='runner-abcdef12', phase='push_only_by_directive', commit_hash=SHA,
                created_at=DECIDED+timedelta(seconds=2), instruction=f'REWORK_OF: runner-1234abcd\n{PUSH_ONLY}')
    duplicate = job('done', job_id='runner-abcdef13', phase=duplicate_phase,
                    created_at=DECIDED+timedelta(seconds=3), instruction='RETRY_OF_LINK: runner-abcdef12')
    db.jobs.extend([retry, duplicate])
    await ensure_card(db, SID, [row])
    assert row['already_submitted_job_id'] == retry['job_id']
    await sync.sync_runner_todos()
    assert todo['status'] == 'completed'
    assert retry['job_id'] in todo['metadata']['reason']


@run_async
async def test_multi_target_card_requires_evidence_for_every_target(db):
    row = card()
    row['action_summary'] += '\nrunner-abcdef12\n' + PUSH_ONLY
    db.jobs = []
    await ensure_card(db, SID, [row])
    todo = db.todos[0]
    first = job('done', job_id='runner-abcdef13', phase='push_only_by_directive', commit_hash=SHA,
                created_at=DECIDED+timedelta(seconds=1), instruction=f"APPROVAL_CARD_ID: {row['id']}\n{PUSH_ONLY}")
    db.jobs.append(first)
    await sync.sync_runner_todos()
    assert todo['status'] == 'pending'

    first['instruction'] += '\nREWORK_OF: runner-1234abcd'
    await sync.sync_runner_todos()
    assert todo['status'] == 'pending'

    second = job('review_failed', job_id='runner-abcdef14', created_at=DECIDED+timedelta(seconds=2),
                 instruction=f'REWORK_OF: runner-abcdef12\n{PUSH_ONLY}')
    db.jobs.append(second)
    await sync.sync_runner_todos()
    assert todo['status'] == 'failed' and second['job_id'] in todo['metadata']['reason']
    second.update(status='done', phase='push_only_by_directive', commit_hash=SHA)
    await sync.sync_runner_todos()
    assert todo['status'] == 'completed'
    assert all(attempt['job_id'] in todo['metadata']['reason'] for attempt in (first, second))


@pytest.mark.parametrize(('project', 'component', 'deploy_type', 'certified_phase'), [
    ('AADS', 'dashboard', 'dashboard_bluegreen', 'completed'),
    ('KIS', 'backend', 'backend_graceful_reload', 'release_certified'),
    ('GO100', 'frontend', 'dashboard_bluegreen', 'release_certified'),
    ('SF', 'worker', 'worker_restart', 'release_certified'),
    ('NTV2', 'app', 'php_optimize_reload', 'release_certified'),
    ('NAS', 'backup', 'nas_backup_verify', 'release_certified'),
])
@run_async
async def test_component_certification_and_uncertain_historical_completion(
    db, project, component, deploy_type, certified_phase,
):
    row = card()
    db.jobs = []
    await ensure_card(db, SID, [row])
    todo = db.todos[0]
    attempt = job('done', project=project, commit_hash=SHA, created_at=DECIDED+timedelta(seconds=1))
    db.jobs.append(attempt)

    todo['status'] = 'completed'
    todo['metadata']['reason'] = f"실행 근거 · 작업 {attempt['job_id']}"
    before = copy.deepcopy(todo)
    await sync.sync_runner_todos()
    assert todo == before

    todo.update(status='pending', metadata={**todo['metadata'], 'reason': ''})
    run = dict(id=42, session=None, project=project, component=component, deploy_type=deploy_type,
               created_at=DECIDED+timedelta(seconds=2), runner_job_id=attempt['job_id'],
               release_sha=SHA, status='success_partial', phase=certified_phase,
               image_digest='digest', standby_digest='digest')
    db.deploys.append(run)
    await sync.sync_runner_todos()
    assert todo['status'] == 'in_progress'
    run.update(status='failed', phase='rolled_back')
    await sync.sync_runner_todos()
    assert todo['status'] == 'failed'
    run.update(status='success', phase=certified_phase)
    await sync.sync_runner_todos()
    assert todo['status'] == 'completed' and '릴리스 인증' in todo['metadata']['reason']


@run_async
async def test_component_success_does_not_hide_partial_sibling_deploy(db):
    row = card()
    attempt = job('done', commit_hash=SHA, created_at=DECIDED+timedelta(seconds=1))
    db.jobs = [attempt]
    await ensure_card(db, SID, [row])
    todo = db.todos[0]
    api = dict(id=42, session=None, component='api', deploy_type='api_bluegreen',
               created_at=DECIDED+timedelta(seconds=2), runner_job_id=attempt['job_id'],
               release_sha=SHA, status='success_partial', phase='completed',
               image_digest='digest', standby_digest='digest')
    dashboard = {**api, 'id': 43, 'component': 'dashboard', 'deploy_type': 'dashboard_bluegreen',
                 'created_at': DECIDED+timedelta(seconds=3), 'status': 'success'}
    db.deploys = [api, dashboard]
    await sync.sync_runner_todos()
    assert todo['status'] == 'in_progress' and '배포 42' in todo['metadata']['reason']

    api['status'] = 'success'
    await sync.sync_runner_todos()
    assert todo['status'] == 'completed'
    assert all(f"배포 {row['id']}" in todo['metadata']['reason'] for row in db.deploys)


@run_async
async def test_push_runner_certified_deploy_provenance_cases():
    task = '437604ebb61c27efe3e260fbe976ea5b158c0025'
    release = '198c1dcafc8f97003e7f46c4937361b4b3ab6dbf'
    short = '198c1dcafc8f'
    base = dict(id=6389, project='AADS', target_env='production', created_at=NOW-timedelta(minutes=30),
                release_sha=short, status='success', phase='completed', image_digest='digest', standby_digest='digest')

    class EvidenceConnection:
        def __init__(self, deploy, provenance):
            self.deploy, self.provenance = deploy, provenance

        @asynccontextmanager
        async def transaction(self):
            yield self

        async def fetch(self, sql, sha, project, start, end):
            assert 'p.deploy_run_id = d.id AND p.project = d.project AND p.task_sha = $1' in sql
            assert "d.release_sha ~ '^[0-9a-fA-F]+$'" in sql
            assert "p.release_sha LIKE d.release_sha || '%'" in sql
            d, p = self.deploy, self.provenance
            if not (d['project'] == project and d['target_env'] == 'production' and start < d['created_at'] < end):
                return []
            matched = (p and p['deploy_run_id'] == d['id'] and p['task_sha'] == sha and
                       (p['release_sha'] == d['release_sha'] or
                        (len(d['release_sha']) >= 12 and re.fullmatch('[0-9a-fA-F]+', d['release_sha'])
                         and p['release_sha'].startswith(d['release_sha']))))
            if not matched and d['release_sha'] != sha:
                return []
            return [{**d, 'deploy_release_sha': d['release_sha'],
                     'task_sha': p['task_sha'] if matched else None,
                     'release_sha': p['release_sha'] if matched else None,
                     'relationship': p['relationship'] if matched else None}]

    ancestor = dict(deploy_run_id=6389, task_sha=task, release_sha=release, relationship='ancestor')
    exact = dict(deploy_run_id=6389, task_sha=release, release_sha=release, relationship='exact')
    cases = [
        (base, ancestor, task, True),
        (base, exact, release, True),
        (base, None, release, False),
        (base, {**ancestor, 'release_sha': 'b' * 40}, task, False),
        ({**base, 'status': 'failed'}, ancestor, task, False),
        ({**base, 'standby_digest': 'different'}, ancestor, task, False),
        ({**base, 'created_at': NOW-timedelta(hours=2)}, ancestor, task, False),
        ({**base, 'release_sha': release}, None, release, True),
        ({**base, 'release_sha': '198c1dcafc%_'}, ancestor, task, False),
    ]
    for deploy, provenance, commit, completed in cases:
        attempt = job('done', phase='push_only_by_directive', commit_hash=commit, instruction=PUSH_ONLY)
        result = await sync._job_outcome(EvidenceConnection(deploy, provenance), SID, TENANT, attempt, NOW, push_only=False)
        assert (result[0] == 'completed') == completed
        if completed:
            assert '배포 6389' in result[1]
    result = await sync._job_outcome(EvidenceConnection(base, None), SID, TENANT,
                                     job('done', phase='push_only_by_directive', commit_hash=task,
                                         instruction=PUSH_ONLY), NOW, push_only=True)
    assert result[0] == 'completed' and '푸시 검증' in result[1]

@run_async
async def test_periodic_unchanged_jobs_do_not_lock_each_row(db, monkeypatch):
    db.jobs = [job(job_id=f'runner-{i:08x}') for i in range(4)]
    await sync.sync_runner_todos()
    reads, batches = [], []
    original_fetch = db.fetch
    async def tracked_fetch(sql, *args):
        if 'metadata->>$1 = ANY' in sql:
            batches.append(args[0])
        return await original_fetch(sql, *args)
    monkeypatch.setattr(db, 'fetch', tracked_fetch)
    original = db.fetchrow
    async def tracked(sql, *args):
        if 'FOR UPDATE' in sql and 'chat_todo_items' in sql:
            reads.append(args)
        return await original(sql, *args)
    monkeypatch.setattr(db, 'fetchrow', tracked)
    writes = db.writes
    await sync.sync_runner_todos()
    assert reads == []
    assert batches == ['runner_job_id']
    assert db.writes == writes


@run_async
async def test_periodic_busy_lock_skips_and_resets(db, monkeypatch, caplog):
    monkeypatch.setattr(sync, '_lock_busy_count', 0)
    original = db.fetchval
    async def busy(sql, *args):
        if 'pg_try_advisory' in sql:
            return False
        return await original(sql, *args)
    monkeypatch.setattr(db, 'fetchval', busy)
    for _ in range(5):
        assert await sync.sync_runner_todos() == {'enabled': True, 'skipped': 'lock_busy'}
    records = [r for r in caplog.records if 'runner_todo_sync_lock_busy' in r.message]
    assert len(records) == 5
    assert [r.levelname for r in records] == ['WARNING'] * 4 + ['ERROR']
    monkeypatch.setattr(db, 'fetchval', original)
    await sync.sync_runner_todos()
    monkeypatch.setattr(db, 'fetchval', busy)
    await sync.sync_runner_todos()
    assert caplog.records[-1].levelname == 'WARNING'

@run_async
async def test_prefetch_only_changed_job_rechecks_and_audits(db, monkeypatch):
    db.jobs = [job(job_id=f'runner-{i:08x}') for i in range(3)]
    await sync.sync_runner_todos()
    db.jobs[1].update(status='running', phase='running')
    reads = []
    original = db.fetchrow
    async def tracked(sql, *args):
        if 'FOR UPDATE' in sql and 'chat_todo_items' in sql:
            reads.append(args[2])
        return await original(sql, *args)
    monkeypatch.setattr(db, 'fetchrow', tracked)
    writes = db.writes
    await sync.sync_runner_todos()
    assert reads == [db.jobs[1]['job_id']]
    assert db.writes == writes + 1
    assert db.todos[1]['metadata']['audit'][-1]['from'] == 'pending'
    assert db.todos[1]['metadata']['audit'][-1]['to'] == 'in_progress'


@run_async
async def test_prefetch_rechecks_concurrent_manual_terminal(db, monkeypatch):
    await sync.sync_runner_todos()
    db.jobs[0].update(status='done', phase='done')
    original = db.fetchrow
    async def changed(sql, *args):
        if 'FOR UPDATE' in sql and 'chat_todo_items' in sql:
            db.todos[0]['status'] = 'skipped'
            db.todos[0]['metadata']['updated_from'] = 'todo_write'
        return await original(sql, *args)
    monkeypatch.setattr(db, 'fetchrow', changed)
    writes = db.writes
    await sync.sync_runner_todos()
    assert db.todos[0]['status'] == 'skipped'
    assert db.writes == writes


@run_async
async def test_prefetch_pairs_and_earliest_row(db):
    await sync.sync_runner_todos()
    original = db.todos[0]
    duplicate = copy.deepcopy(original)
    duplicate.update(id=uuid4(), created_at=NOW + timedelta(seconds=1), title='later')
    other = copy.deepcopy(original)
    other.update(id=uuid4(), session_id=SID2, created_at=NOW - timedelta(seconds=1), title='other')
    db.todos.extend([duplicate, other])
    writes = db.writes
    await sync.sync_runner_todos()
    assert db.writes == writes
    assert duplicate['title'] == 'later'
    assert other['title'] == 'other'


@run_async
async def test_prefetch_heartbeat_after_thirty_minutes(db):
    await sync.sync_runner_todos()
    db.todos[0]['updated_at'] = NOW - timedelta(minutes=31)
    writes = db.writes
    await sync.sync_runner_todos()
    assert db.writes == writes + 1


@run_async
async def test_periodic_lock_timeout_propagates(db, monkeypatch):
    original = db.fetchval
    async def timeout(sql, *args):
        if 'pg_try_advisory' in sql:
            raise TimeoutError('lock query')
        return await original(sql, *args)
    monkeypatch.setattr(db, 'fetchval', timeout)
    with pytest.raises(TimeoutError, match='lock query'):
        await sync.sync_runner_todos()

@run_async
async def test_unchanged_cards_are_batched_without_row_locks(db, monkeypatch):
    db.jobs = []
    await ensure_card(db, SID, [card()])
    batches, reads = [], []
    original_fetch, original_fetchrow = db.fetch, db.fetchrow
    async def tracked_fetch(sql, *args):
        if 'metadata->>$1 = ANY' in sql:
            batches.append(args[0])
        return await original_fetch(sql, *args)
    async def tracked_row(sql, *args):
        if 'FOR UPDATE' in sql and 'chat_todo_items' in sql:
            reads.append(args)
        return await original_fetchrow(sql, *args)
    monkeypatch.setattr(db, 'fetch', tracked_fetch)
    monkeypatch.setattr(db, 'fetchrow', tracked_row)
    writes = db.writes
    await sync.sync_runner_todos()
    assert batches == ['card_id']
    assert not reads
    assert db.writes == writes
