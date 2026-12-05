"""Runner TODO lifecycle tests using an in-memory connection."""
import ast
import asyncio
from functools import wraps
import copy
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from app.services import runner_todo_sync as sync

NOW = datetime.now(timezone.utc)
SID = str(uuid4())
SID2 = str(uuid4())


def job(status='queued', **kwargs):
    return dict(job_id='runner-1234abcd', chat_session_id=SID, instruction='TITLE: 테스트 업무',
                status=status, phase=status, created_at=NOW-timedelta(hours=1),
                updated_at=NOW, **kwargs)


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
        assert 'pg_try_advisory_xact_lock' in sql
        self.locked = True
        return True

    async def fetchrow(self, sql, *args):
        if 'FROM agent_permission_requests a' in sql:
            return copy.deepcopy(self.approval_cards.get((args[0], args[1])))
        sid = args[0]
        key, value = args[1:] if len(args) == 3 else ('card_id', args[1])
        return next((copy.deepcopy(t) for t in self.todos if str(t['session_id']) == str(sid)
                     and t['metadata'].get(key) == value), None)

    async def fetch(self, sql, *args):
        if "t.source IN ('policy_broadcast','expired_approval')" in sql:
            return []
        if 'FROM pipeline_jobs_archive' in sql:
            ids, sid = args
            return [copy.deepcopy(j) for j in self.archived_jobs
                    if j['job_id'] in ids and str(j['chat_session_id']) == sid]
        if 'job_id=ANY($2::text[])' in sql:
            sid, ids = args
            return [copy.deepcopy(j) for j in self.jobs
                    if j['job_id'] in ids and str(j['chat_session_id']) == sid]
        if 'FROM goals' in sql:
            self.goal_queries += 1
            return [{'id': g, 'priority': p} for g, p in self.goals.items() if g in args[0]]
        if 'FROM chat_todo_items' in sql:
            return [copy.deepcopy(t) for t in self.todos if t['source'] == 'approved_card'
                    and t['status'] in ('pending', 'in_progress')]
        assert 'FROM pipeline_jobs' in sql
        if 'status=ANY' in sql:
            statuses, cutoff = args
            return [copy.deepcopy(j) for j in self.jobs if j['chat_session_id'] is not None
                    and (j['status'] in statuses or j['updated_at'] >= cutoff)]
        if 'WITH links AS' in sql:
            self.link_queries += 1
            self.link_args.append(args[0])
            self.link_sqls.append((sql, args))
            sessions, parents, task_ids = args
            rows, completed = [], {}
            for j in sorted(self.jobs, key=lambda j: (j['created_at'], j['job_id'])):
                if str(j['chat_session_id']) not in sessions:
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
        sid, cutoff = args
        return [copy.deepcopy(j) for j in self.jobs if str(j['chat_session_id']) == sid
                and (j['created_at'] <= cutoff if 'created_at <=' in sql else j['created_at'] > cutoff)]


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
                action_summary='TITLE: 재작업 승인\nrunner-1234abcd', decided_at=NOW)


@pytest.mark.parametrize('case', ['completed', 'expired', 'failed', 'unexpired', 'missing', 'new_tool'])
@run_async
async def test_legacy_card_cleanup_and_new_card_isolation(db, case):
    row = card()
    await sync.ensure_approved_card_todos(db, SID, [row])
    todo = db.todos[0]
    permission = {**row, 'approval_scope': {}, 'replacement': None, 'replacement_at': None,
                  'expires_at': NOW - timedelta(minutes=1)}
    db.jobs = []
    if case == 'completed':
        # Archived jobs are no longer in the normal lookback query.
        archived = job('done')
        archived['commit_hash'] = 'abc123'
        db.archived_jobs = [archived]
    elif case == 'failed':
        first = job('error')
        last = job('rejected_done')
        last.update(job_id='runner-abcdef12', created_at=NOW + timedelta(seconds=1))
        db.jobs = [first, last]
        todo['metadata']['runner_ids'].append(last['job_id'])
    elif case == 'unexpired':
        permission['expires_at'] = NOW + timedelta(hours=1)
    elif case == 'missing':
        db.jobs = [job('done')]
        todo['metadata']['runner_ids'].append('runner-abcdef12')
    elif case == 'new_tool':
        permission['approval_scope'] = {'policy_tool_raw': 'db_safe_write'}
    db.approval_cards[row['id'], SID] = permission

    await sync.sync_runner_todos()

    reason = todo['metadata']['reason']
    if case == 'completed':
        assert todo['status'] == 'completed' and 'runner-1234abcd' in reason and 'abc123' in reason
    elif case == 'failed':
        assert todo['status'] == 'skipped' and 'runner-abcdef12' in reason and 'rejected_done' in reason
    elif case in ('expired', 'missing'):
        assert todo['status'] == 'skipped' and reason == '카드 만료·실행 근거 없음 — 필요하면 재상정'
    elif case == 'new_tool':
        assert todo['status'] == 'skipped' and reason == '승인 카드 만료'
    else:
        assert todo['status'] == 'pending' and reason == ''
    if case != 'unexpired':
        assert todo['metadata']['audit'][-1]['source'] == 'runner_todo_sync'


@run_async
async def test_card_submitted_after_decision(db):
    db.jobs = []
    rows = [card()]
    await sync.ensure_approved_card_todos(db, SID, rows)
    assert db.todos[0]['status'] == 'pending'
    successor = job()
    successor.update(job_id='runner-abcdef12', instruction='RETRY_OF_LINK: runner-1234abcd',
                     created_at=NOW+timedelta(seconds=1))
    db.jobs.append(successor)
    await sync.sync_runner_todos()
    assert db.todos[0]['status'] == 'completed'
    assert db.todos[0]['metadata']['reason'] == '제출됨: runner-abcdef12'
    await sync.ensure_approved_card_todos(db, SID, rows)
    assert db.todos[0]['status'] == 'completed'


@pytest.mark.parametrize('tool,expected', [
    ('pipeline_runner_submit', 'completed'),
    ('pipeline_runner_approve', 'completed'),
    ('canonical_document_register', 'completed'),
    ('db_safe_write', 'skipped'),
])
@run_async
async def test_replaced_card_uses_tool_specific_completion_path(db, tool, expected):
    row = card()
    row['approval_scope'] = {'policy_tool_raw': tool}
    db.jobs = []
    await sync.ensure_approved_card_todos(db, SID, [row])
    db.approval_cards[row['id'], SID] = {
        **row, 'replacement': 'new-card', 'replacement_at': NOW,
        'expires_at': NOW - timedelta(minutes=1),
    }
    successor = job()
    successor.update(job_id='runner-abcdef12', instruction='RETRY_OF_LINK: runner-1234abcd',
                     created_at=NOW + timedelta(seconds=1))
    db.jobs.append(successor)

    await sync.sync_runner_todos()

    assert db.todos[0]['status'] == expected
    assert db.todos[0]['metadata']['reason'] == (
        '제출됨: runner-abcdef12' if expected == 'completed' else '새 카드로 대체됨: new-card'
    )


@pytest.mark.parametrize('instruction,phase,session,offset,expected', [
    ('승인 카드 84da7417', 'done', SID, 1, 'completed'),
    ('승인 카드 (84DA7417)', 'done', SID, 1, 'completed'),
    ('승인 카드 언급 없음', 'done', SID, 1, 'pending'),
    ('승인 카드 84da7417f', 'done', SID, 1, 'pending'),
    ('승인 카드 84da7417', 'rejected_done', SID, 1, 'pending'),
    ('승인 카드 84da7417', 'cancelled', SID, 1, 'pending'),
    ('승인 카드 84da7417', 'done', SID2, 1, 'pending'),
    ('승인 카드 84da7417', 'done', SID, 0, 'pending'),
])
@run_async
async def test_card_without_runner_ids_matches_prefix_after_decision(db, instruction, phase, session, offset, expected):
    row = card()
    row.update(id='84da7417-1234-4321-8234-123456789abc', action_summary='TITLE: 신규 승인')
    db.jobs = []
    await sync.ensure_approved_card_todos(db, SID, [row])
    assert db.todos[0]['metadata']['runner_ids'] == []
    successor = job('done')
    successor.update(job_id='runner-2733ed87', chat_session_id=session, phase=phase,
                     instruction=instruction, created_at=NOW+timedelta(seconds=offset))
    db.jobs.append(successor)

    await sync.sync_runner_todos()

    assert db.todos[0]['status'] == expected
    if expected == 'completed':
        assert db.todos[0]['metadata']['reason'] == '제출됨: runner-2733ed87'
        await sync.ensure_approved_card_todos(db, SID, [row])
        assert row['already_submitted_job_id'] == 'runner-2733ed87'


@run_async
async def test_existing_submission_and_prompt(db):
    successor = job()
    successor.update(job_id='runner-abcdef12', instruction='REWORK_OF: runner-1234abcd')
    db.jobs.append(successor)
    rows = [card()]
    await sync.ensure_approved_card_todos(db, SID, rows)
    assert db.todos[0]['status'] == 'skipped'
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
    await sync.ensure_approved_card_todos(db, SID, [row])
    await sync.sync_runner_todos()
    assert db.todos[0]['title'].startswith('[승인됨·미제출 2h+]')
    db.todos[0]['status'] = 'completed'
    await sync.sync_runner_todos()
    assert db.todos[0]['status'] == 'completed'


@run_async
async def test_disabled(db, monkeypatch):
    monkeypatch.setenv('RUNNER_TODO_SYNC_ENABLED', 'false')
    await sync.sync_runner_todos()
    await sync.ensure_approved_card_todos(db, SID, [card()])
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
    created_at = NOW-timedelta(seconds=1) if existing else NOW+timedelta(seconds=1)
    db.jobs[0].update(instruction=f'{link}: runner-1234abcd', created_at=created_at)
    unrelated = job()
    unrelated.update(job_id='runner-abcdef12', instruction='본문 참고 runner-1234abcd', created_at=created_at)
    db.jobs.append(unrelated)
    assert await sync._card_successor(db, SID, {'runner-1234abcd'}, NOW, existing=existing) is None
    unrelated['instruction'] = f'{link}: runner-1234abcd'
    assert await sync._card_successor(db, SID, {'runner-1234abcd'}, NOW, existing=existing) == 'runner-abcdef12'


@pytest.mark.parametrize('phase', ['rejected_done', 'cancelled'])
@pytest.mark.parametrize('existing', [True, False])
@run_async
async def test_card_terminal_phase_overrides_done(db, phase, existing):
    successor = job('done')
    successor.update(job_id='runner-abcdef12', phase=phase, instruction='REWORK_OF: runner-1234abcd',
                     created_at=NOW-timedelta(seconds=1) if existing else NOW+timedelta(seconds=1))
    db.jobs = [successor]
    assert sync.state_of(successor, [], NOW)[:2] == ('skipped', '반려' if phase == 'rejected_done' else '취소')
    rows = [card()]
    await sync.ensure_approved_card_todos(db, SID, rows)
    assert 'already_submitted_job_id' not in rows[0]
    await sync.sync_runner_todos()
    todo = next(t for t in db.todos if t['source'] == 'approved_card')
    assert todo['status'] == 'pending'


@run_async
async def test_approval_skips_busy_lock(db, monkeypatch):
    async def busy(*args):
        return False
    monkeypatch.setattr(db, 'fetchval', busy)
    await sync.ensure_approved_card_todos(db, SID, [card()])
    assert not db.todos
    assert db.writes == 0


@pytest.mark.parametrize('terminal', ['completed', 'skipped', 'failed'])
@pytest.mark.parametrize('submitted', [True, False])
@run_async
async def test_card_terminal_change_after_scan_is_preserved(db, monkeypatch, terminal, submitted):
    db.jobs = []
    await sync.ensure_approved_card_todos(db, SID, [card()])
    if submitted:
        successor = job()
        successor.update(job_id='runner-abcdef12', instruction='REWORK_OF: runner-1234abcd',
                         created_at=NOW+timedelta(seconds=1), chat_session_id=SID)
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
    await sync.ensure_approved_card_todos(db, SID, [row])
    assert db.todos[0]['metadata']['priority'] == 'P1'
    await sync.sync_runner_todos()
    assert db.todos[0]['metadata']['priority'] == 'P1'
    plain = card()
    plain['id'] = str(uuid4())
    await sync.ensure_approved_card_todos(db, SID, [plain])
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
                        for row, state in ((resolved, 'resolved'), (superseded, 'superseded'))]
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
