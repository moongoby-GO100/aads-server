"""미응답 지시 재처리 및 중단 턴 이어가기의 상태 전이 시험.

운영 함수 전체를 AST 로 격리해 실행한다. 외부 LLM·DB 서비스 없이 상태 있는
연결 대역이 SQL 쓰기 결과와 행 수를 반영한다. PostgreSQL 통합 게이트는 별도다.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import logging
import re
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / 'app/services/chat_service.py'
spec = importlib.util.spec_from_file_location('followup_lifecycle', ROOT / 'app/services/chat_interrupt_lifecycle.py')
ilc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ilc)
SID = uuid.uuid4()


def load(ns, *names):
    tree = ast.parse(SOURCE.read_text())
    nodes = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
    assert len(nodes) == len(names)
    future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[])), str(SOURCE), 'exec'), ns)


class DB:
    def __init__(self):
        self.now = datetime.now(timezone.utc)
        self.introduced_at = self.now - timedelta(hours=4)
        self.instructions = {}
        self.executions = {}
        self.queue = {}
        self.notices = []
        self.ignore_insert = False
        self.active = True
        self.lock = True
        self.placeholder = None
        self.store_counts = []

    def acquire(self):
        return self

    transaction = acquire

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    def add(self, *, sid=SID, state='APPLIED', age=1, applied=True, status='completed'):
        mid, eid = uuid.uuid4(), uuid.uuid4()
        self.executions[eid] = dict(id=eid, session_id=sid, status=status,
                                   completed_at=self.now - timedelta(hours=age), content='부분 본문',
                                   tools_called=[], diag={})
        self.instructions[mid] = dict(message_id=mid, session_id=sid, state=state,
                                     applied_execution_id=eid if applied else None, content=f'대표님 원문 {mid}',
                                     intent='interrupt_applied' if applied else 'queued_interrupt',
                                     followup_attempts=0, followup_status=None, followup_queue_id=None,
                                     followup_execution_id=None, received_at=self.now, summary='요약', wait_reason='none')
        return mid

    async def fetchval(self, sql, *args):
        if 'pg_try_advisory' in sql:
            return self.lock
        if 'FROM feature_flags' in sql:
            return self.introduced_at
        if 'followup:reserve' in sql:
            row = self.instructions[args[0]]
            if row['followup_status'] != args[1]:
                return None
            row.update(followup_status='SCHEDULED', followup_attempts=row['followup_attempts'] + 1,
                       followup_scheduled_at=self.now, state='QUEUED')
            return args[0]
        if 'followup:enqueue' in sql:
            if self.ignore_insert:
                return None
            qid = uuid.uuid4()
            self.queue[qid] = dict(id=qid, session_id=args[0], system_message=args[1], status='pending', dedupe_key=args[2])
            return qid
        return None

    async def fetch(self, sql, *args):
        if 'followup:stranded' in sql:
            return [row.copy() for row in self.instructions.values()
                    if row['state'] in ('QUEUED', 'APPLIED', 'WORKING') and row['followup_status'] == 'SCHEDULED'
                    and row['followup_scheduled_at'] <= self.now - timedelta(minutes=15)
                    and (row['followup_execution_id'] is None or row['followup_queue_id'] not in self.queue)]
        if 'followup:candidates' in sql:
            rows = []
            for row in self.instructions.values():
                execution = self.executions.get(row['applied_execution_id'])
                if execution and execution['status'] in ('completed', 'interrupted'):
                    rows.append(dict(row, completed_at=execution['completed_at']))
                elif row['applied_execution_id'] is None:
                    # A broad database double deliberately includes unapplied rows.
                    rows.append(dict(row, completed_at=self.now))
            return rows
        if 'followup:fail' in sql:
            rows = []
            for mid in args[0]:
                row = self.instructions[mid]
                if (row['state'] in ('APPLIED', 'WORKING') and row['followup_status'] != 'FAILED'
                        or row['state'] == 'QUEUED' and row['followup_status'] == 'SCHEDULED'):
                    row['followup_status'] = 'FAILED'
                    rows.append(row.copy())
            return rows
        if 'followup:admit' in sql:
            return [row.copy() for mid, row in self.instructions.items() if mid in args[1]
                    and row['session_id'] == args[0] and row['followup_status'] == 'SCHEDULED'
                    and row['state'] in ('QUEUED', 'APPLIED', 'WORKING')]
        if 'followup:bind' in sql:
            rows = []
            for mid in args[1]:
                row = self.instructions[mid]
                if row['session_id'] == args[0] and row['followup_status'] == 'SCHEDULED' and row['followup_attempts'] == 1:
                    row.update(followup_status='BOUND', applied_execution_id=args[2], followup_execution_id=args[2], state='APPLIED')
                    rows.append(row.copy())
            return rows
        if 'ilc:snapshot' in sql:
            rows = [row for row in self.instructions.values() if row['session_id'] == args[0]]
            if re.search(r"AND COALESCE\([^\n]*<> 'FAILED'\s*\n", sql):
                # 구 SQL: FAILED 를 무조건 제외한다.
                rows = [row for row in rows if row['followup_status'] != 'FAILED']
            # 24시간 보존 창: 종결(DONE/CANCELLED/EXPIRED 또는 FAILED) 행은 창 안에서만 보인다.
            window = self.now - timedelta(hours=24)
            rows = [row for row in rows
                    if (row['state'] not in ('DONE', 'CANCELLED', 'EXPIRED') and row['followup_status'] != 'FAILED')
                    or row['received_at'] > window]
            return sorted(rows, key=lambda row: row['received_at'], reverse=True)[:args[1]]
        if 'ilc:legacy' in sql:
            return []
        if 'continuation:source' in sql:
            return [dict(id=eid, content=row['content'], tools_called=row['tools_called'])
                    for eid, row in self.executions.items()
                    if row['session_id'] == args[0] and row['status'] == 'interrupted'
                    and (args[1] is None or eid == args[1]) and 'turn_continuation' not in row['diag']]
        if 'te.status IS NULL OR te.status NOT IN' in sql and self.placeholder:
            return [self.placeholder.copy()]
        return []

    async def fetchrow(self, sql, *args):
        if 'continuation:load' in sql:
            rows = [row for eid, row in self.executions.items() if row['session_id'] == args[0]
                    and eid != args[1] and row['status'] == 'interrupted' and 'turn_continuation' in row['diag']
                    and row['diag'].get('continuation_consumed_by') in (None, str(args[1]))]
            return dict(id=rows[-1]['id'], continuation=rows[-1]['diag']['turn_continuation']) if rows else None
        if 'INSERT INTO chat_turn_executions' in sql:
            eid = uuid.uuid4()
            self.executions[eid] = dict(id=eid, session_id=args[0], status='running', completed_at=None,
                                       content='', tools_called=[], diag={})
            return dict(id=eid, owner_epoch=1)
        if 'ilc:apply_lock' in sql:
            row = self.instructions[args[0]]
            return row if row['state'] in ('RECEIVED', 'QUEUED') else None
        if 'ilc:get' in sql:
            return self.instructions.get(args[0])
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        if 'followup_queue_id = $2' in sql:
            self.instructions[args[0]]['followup_queue_id'] = args[1]
        elif 'followup:message' in sql:
            for mid in args[1]:
                self.instructions[mid].update(intent='interrupt_applied', execution_id=args[2])
        elif 'INSERT INTO chat_messages' in sql:
            self.notices.append(args[1])
        elif 'UPDATE chat_deferred_reactions' in sql:
            for qid in args[0]:
                if qid in self.queue:
                    self.queue[qid]['status'] = 'failed' if "status = 'failed'" in sql else 'completed'
        elif 'continuation:consume' in sql:
            self.executions[args[0]]['diag']['continuation_consumed_by'] = args[1]
        elif 'continuation:store' in sql:
            row = self.executions[args[0]]
            count = int(row['status'] == 'interrupted' and 'turn_continuation' not in row['diag'])
            if count:
                row['diag'].update(json.loads(args[1]))
            self.store_counts.append(count)
            return f'UPDATE {count}'
        elif "SET status = 'interrupted'" in sql or "status = 'interrupted'," in sql:
            if 'WHERE session_id = $1' in sql:
                for row in self.executions.values():
                    if row['session_id'] == args[0] and row['status'] in ('running', 'retrying'):
                        row['status'] = 'interrupted'
            else:
                self.executions[args[0]]['status'] = 'interrupted'
        elif 'ilc:apply\n' in sql:
            self.instructions[args[0]].update(state='APPLIED', applied_execution_id=args[1])
        elif 'ilc:done' in sql:
            for row in self.instructions.values():
                if (row['state'] in ('APPLIED', 'WORKING') and row['applied_execution_id'] == args[1]
                        and row['followup_status'] != 'FAILED'):
                    row['state'] = 'DONE'
        return 'UPDATE 1'


@pytest.fixture
def harness():
    db = DB()
    ns = dict(json=json, re=re, uuid=uuid, datetime=datetime, timezone=timezone, timedelta=timedelta,
              logger=logging.getLogger(__name__), get_pool=lambda: db, _CEO_FOLLOWUP_FLAG='ceo_instruction_followup',
              _is_local_active_api_slot=lambda: db.active, _streaming_state={},
              _strip_streaming_progress_markers=lambda value: value,
              _mask_tool_input_for_storage=lambda name, value: value,
              _AutoReactionDeferred=type('Deferred', (RuntimeError,), {}),
              _live_session_ids_with_db=AsyncMock(return_value=set()), _STALE_EMPTY_ASSISTANT_SWEEP_SQL='sweep',
              _format_stale_placeholder_content=lambda value: value, _bg_time=time, _HARD_AGE_MAX_SECONDS=14400, _HARD_AGE_IDLE_GRACE_SECONDS=120, _HARD_AGE_ABSOLUTE_MAX_SECONDS=21600,
              _EXECUTION_OWNER_INSTANCE='test-owner', _EXECUTION_LEASE_SECONDS=45,
              _execution_owner_epochs={}, _interim_save_streaming=AsyncMock(),
              _build_interruption_diagnostics=lambda **kw: {}, _diag_tool_count_merge_sql=lambda _: '')
    load(ns, '_followup_candidate_in_window', '_fail_instruction_followups', '_process_instruction_followups_once',
         '_schedule_instruction_followup', '_instruction_followup_ids',
         '_bind_instruction_followup', '_create_instruction_followup_execution', 'normalize_tool_events',
         '_canonical_document_result_metadata', '_turn_continuation_payload', '_store_turn_continuation', '_load_turn_continuation',
         'cleanup_stale_streaming_placeholders', '_get_or_create_turn_execution')
    return db, SimpleNamespace(**ns), ns


async def bind(db, svc, mid):
    old = db.instructions[mid]['applied_execution_id']
    eid = uuid.uuid4()
    db.executions[eid] = dict(db.executions[old], id=eid, status='running', diag={})
    await svc._bind_instruction_followup(db, SID, str(eid), db.queue[db.instructions[mid]['followup_queue_id']]['system_message'])
    return eid


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['completed', 'interrupted'])
async def test_d1_followup_reserved_exactly_once(harness, status):
    db, svc, _ = harness
    mid = db.add(status=status)
    assert await svc._process_instruction_followups_once() == 1
    assert await svc._process_instruction_followups_once() == 0
    assert len(db.queue) == 1 and db.instructions[mid]['followup_attempts'] == 1
    assert '앞 턴에서 답하지 못한 지시' in next(iter(db.queue.values()))['system_message']
    assert db.instructions[mid]['content'] in next(iter(db.queue.values()))['system_message']


@pytest.mark.asyncio
@pytest.mark.parametrize("end_status", ["completed", "interrupted"])
async def test_d2_second_unanswered_fails_without_third_turn(harness, end_status):
    db, svc, _ = harness
    mid = db.add()
    await svc._process_instruction_followups_once()
    eid = await bind(db, svc, mid)
    assert await svc._process_instruction_followups_once() == 0  # bound but still running
    db.executions[eid].update(status=end_status, completed_at=db.now)
    assert await svc._process_instruction_followups_once() == 0
    assert db.instructions[mid]['followup_status'] == 'FAILED'
    assert db.notices == [f'답하지 못한 지시 1건\n{mid}']
    await svc._process_instruction_followups_once()
    assert len(db.queue) == len(db.notices) == 1
    assert db.instructions[mid]['followup_attempts'] == 1


@pytest.mark.asyncio
async def test_d3_done_is_never_scheduled(harness):
    db, svc, _ = harness
    db.add(state='DONE')
    assert await svc._process_instruction_followups_once() == 0
    assert not db.queue


@pytest.mark.asyncio
async def test_f1_time_floor_excludes_old_and_pre_introduction(harness):
    db, svc, _ = harness
    db.add(age=7)
    db.add(age=5)
    assert await svc._process_instruction_followups_once() == 0
    assert not db.queue


@pytest.mark.asyncio
async def test_f2_session_and_global_cycle_caps(harness):
    db, svc, _ = harness
    # One session has five candidates; the full cycle has thirty.
    for _ in range(5):
        db.add()
    for _ in range(25):
        db.add(sid=uuid.uuid4())
    assert await svc._process_instruction_followups_once() == 20
    counts = Counter(row['session_id'] for row in db.queue.values())
    assert counts[SID] == 3 and max(counts.values()) == 3 and len(db.queue) == 20


@pytest.mark.asyncio
async def test_f3_ignored_enqueue_fails_and_notifies(harness):
    db, svc, _ = harness
    mid = db.add()
    db.ignore_insert = True
    await svc._process_instruction_followups_once()
    assert db.instructions[mid]['followup_status'] == 'FAILED'
    assert db.notices == [f'답하지 못한 지시 1건\n{mid}']


@pytest.mark.asyncio
@pytest.mark.parametrize('missing_queue', [False, True])
async def test_f3_scheduled_unbound_after_15_minutes_fails(harness, missing_queue):
    db, svc, _ = harness
    mid = db.add()
    await svc._process_instruction_followups_once()
    row = db.instructions[mid]
    row['followup_scheduled_at'] = db.now - timedelta(minutes=16)
    if missing_queue:
        db.queue.clear()
    await svc._process_instruction_followups_once()
    assert row['followup_status'] == 'FAILED'
    assert db.notices == [f'답하지 못한 지시 1건\n{mid}']


@pytest.mark.asyncio
async def test_f4_unapplied_only_uses_existing_recovery(harness):
    db, svc, _ = harness
    mid = db.add(applied=False, state='QUEUED')
    assert await svc._process_instruction_followups_once() == 0
    assert not db.queue and db.instructions[mid]['state'] == 'QUEUED'
    eid = uuid.uuid4()
    await ilc.mark_applied(db, SID, [mid], execution_id=str(eid))
    await ilc.mark_applied(db, SID, [mid], execution_id=str(uuid.uuid4()))
    assert db.instructions[mid]['applied_execution_id'] == eid
    assert db.instructions[mid]['state'] == 'APPLIED'
    assert not db.queue


@pytest.mark.asyncio
async def test_f5_failed_is_terminal_and_does_not_consume_snapshot_limit(harness):
    db, svc, _ = harness
    live = db.add()
    failed = [db.add() for _ in range(5)]
    await svc._fail_instruction_followups(db, failed)
    assert (await ilc.get_item(db, failed[0]))['state'] == 'FAILED'
    assert 'FAILED' in ilc.TERMINAL_STATES
    snapshot = await ilc.fetch_snapshot(db, SID, limit=1)
    assert [row['id'] for row in snapshot] == [str(live)]
    await ilc.mark_done(db, SID, str(db.instructions[failed[0]]['applied_execution_id']))
    assert (await ilc.get_item(db, failed[0]))['state'] == 'FAILED'


@pytest.mark.asyncio
async def test_f7_recent_failed_instruction_is_visible_in_snapshot(harness):
    db, svc, _ = harness
    failed = db.add()
    await svc._fail_instruction_followups(db, [failed])
    snapshot = await ilc.fetch_snapshot(db, SID)
    assert [(row['id'], row['state']) for row in snapshot] == [(str(failed), 'FAILED')]


@pytest.mark.asyncio
async def test_f7_failed_instruction_older_than_24h_leaves_snapshot(harness):
    db, svc, _ = harness
    failed = db.add()
    live = db.add()
    await svc._fail_instruction_followups(db, [failed])
    db.instructions[failed]['received_at'] = db.now - timedelta(hours=25)
    snapshot = await ilc.fetch_snapshot(db, SID)
    assert [row['id'] for row in snapshot] == [str(live)]
    assert (await ilc.get_item(db, failed))['state'] == 'FAILED'


@pytest.mark.asyncio
async def test_e_superseded_tools_and_partial_in_next_system_input(harness):
    db, svc, _ = harness
    mid = db.add(status='interrupted')
    eid = db.instructions[mid]['applied_execution_id']
    tools = []
    for i in range(22):
        tools.extend([dict(type='tool_use', tool_use_id=str(i), tool_name=f'query_{i}', tool_input={'table': 'chat_messages'}),
                      dict(type='tool_result', tool_use_id=str(i), tool_name=f'query_{i}', content='결' * 600)])
    db.executions[eid]['tools_called'] = tools
    assert await svc._store_turn_continuation(db, SID, eid) == 1
    assert await svc._store_turn_continuation(db, SID, eid) == 0
    assert db.store_counts == [1]
    payload = db.executions[eid]['diag']['turn_continuation']
    assert len(payload['tools']) == 20
    assert all(len(tool['result']) == 500 for tool in payload['tools'])
    prompt = await svc._load_turn_continuation(db, SID, str(uuid.uuid4()))
    assert '[이전 턴에서 이미 확인한 것]' in prompt
    assert 'query_21' in prompt and 'chat_messages' in prompt and '부분 본문' in prompt
    assert '결' * 500 in prompt and '결' * 501 not in prompt
    assert await svc._load_turn_continuation(db, SID, str(uuid.uuid4())) == ''


@pytest.mark.asyncio
async def test_f6_orphan_placeholder_stores_one_row_before_next_input(harness):
    db, svc, _ = harness
    mid = db.add(status='running')
    eid = db.instructions[mid]['applied_execution_id']
    db.placeholder = dict(id=uuid.uuid4(), session_id=str(SID), execution_id=str(eid), content='고아 부분 본문')
    result = await svc.cleanup_stale_streaming_placeholders(timeout_sec=600)
    assert result['promoted'] == 1
    assert db.executions[eid]['status'] == 'interrupted'
    assert db.store_counts == [1]  # actual UPDATE count, never UPDATE 0
    prompt = await svc._load_turn_continuation(db, SID, str(uuid.uuid4()))
    assert '[이전 턴에서 이미 확인한 것]' in prompt and '고아 부분 본문' in prompt


@pytest.mark.asyncio
async def test_standby_and_lock_loser_do_not_schedule(harness):
    db, svc, _ = harness
    db.add()
    db.active = False
    assert await svc._process_instruction_followups_once() == 0
    db.active, db.lock = True, False
    assert await svc._process_instruction_followups_once() == 0
    assert not db.queue


@pytest.mark.asyncio
async def test_consumed_delivery_cannot_create_another_execution(harness):
    db, svc, ns = harness
    mid = db.add()
    await svc._process_instruction_followups_once()
    content = db.queue[db.instructions[mid]['followup_queue_id']]['system_message']
    await bind(db, svc, mid)
    ns['_get_or_create_turn_execution'] = AsyncMock()
    with pytest.raises(ns['_AutoReactionDeferred']):
        await svc._create_instruction_followup_execution(db, SID, content)
    ns['_get_or_create_turn_execution'].assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduled_within_15_minutes_keeps_waiting(harness):
    db, svc, _ = harness
    mid = db.add()
    await svc._process_instruction_followups_once()
    db.instructions[mid]['followup_scheduled_at'] = db.now - timedelta(minutes=14)
    assert await svc._process_instruction_followups_once() == 0
    assert db.instructions[mid]['followup_status'] == 'SCHEDULED' and not db.notices


@pytest.mark.asyncio
async def test_missing_introduction_flag_is_disabled(harness):
    db, svc, _ = harness
    db.add()
    db.introduced_at = None
    assert await svc._process_instruction_followups_once() == 0
    assert not db.queue


@pytest.mark.asyncio
async def test_e2_actual_supersede_path_preserves_memory_work(harness):
    db, svc, ns = harness
    mid = db.add(status='running')
    old = db.instructions[mid]['applied_execution_id']
    ns['_streaming_state'][str(SID)] = dict(
        execution_id=str(old), content='메모리에 남은 부분 본문', tool_count=1,
        tools_called=[dict(type='tool_use', tool_name='query_database', tool_use_id='a', tool_input={'sql': 'SELECT 1'}),
                      dict(type='tool_result', tool_name='query_database', tool_use_id='a', content='확인 결과')])
    new = await svc._get_or_create_turn_execution(db, SID, user_message_id=None, requested_model=None)
    assert db.executions[old]['status'] == 'interrupted'
    assert db.store_counts == [1]
    prompt = await svc._load_turn_continuation(db, SID, new)
    assert '[이전 턴에서 이미 확인한 것]' in prompt
    assert 'query_database' in prompt and 'SELECT 1' in prompt and '확인 결과' in prompt
    assert '메모리에 남은 부분 본문' in prompt


@pytest.mark.asyncio
async def test_recovered_instruction_followup_uses_existing_protected_intent(harness):
    db, svc, _ = harness
    mid = db.add()
    db.instructions[mid]['intent'] = 'recovered_interrupt'
    await svc._process_instruction_followups_once()
    eid = await bind(db, svc, mid)
    assert db.instructions[mid]['intent'] == 'interrupt_applied'
    assert db.instructions[mid]['execution_id'] == eid
