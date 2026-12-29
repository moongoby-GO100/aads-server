"""대표님 지시 보호: 실제 서비스 함수를 격리해 실행하는 동작 회귀시험."""
from __future__ import annotations

import ast
import asyncio
import json
import logging
import re
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.services import patrol_guard

SOURCE = Path(__file__).resolve().parents[2] / 'app/services/chat_service.py'
SID, OLD, NEW = (uuid.uuid4() for _ in range(3))
APPROVAL = '[시스템] 대표님이 다음 단계 제안 묶음을 결정했습니다.'
RUNNER = '[시스템] Pipeline Runner 작업 종결 결과 검토'


def load_functions(namespace, *names):
    """Compile whole production functions, without importing LLM SDKs or services."""
    tree = ast.parse(SOURCE.read_text())
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    assert len(nodes) == len(names)
    future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[])), str(SOURCE), 'exec'), namespace)


class ExecutionCreated(BaseException):
    """Stop at execution creation before model selection in isolated stream tests."""


class DB:
    def __init__(self, *, human=False, interrupt='APPLIED'):
        self.turn = dict(id=OLD, role='user', intent=None if human else 'system_trigger', content='대표님 요청' if human else '자동 작업')
        self.interrupts = [] if interrupt is None else [dict(id=uuid.uuid4(), state=interrupt)]
        self.status = 'running'
        self.current = OLD
        self.queue = []
        self.dedupe_key = None
        self.runner_task = None
        self.writes = []

    def acquire(self):
        return self

    transaction = acquire

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def fetchrow(self, sql, *args):
        if 'LEFT JOIN chat_messages um' in sql:
            return self.turn if self.status == 'running' else None
        if 'INSERT INTO chat_turn_executions' in sql:
            return dict(id=NEW, owner_epoch=1)
        raise AssertionError(sql)

    async def fetch(self, sql, *args):
        if 'chat_interrupt_states' in sql:
            return self.interrupts
        if 'FROM chat_messages' in sql or 'continuation:source' in sql:
            return []
        if 'WITH candidates AS' in sql:
            return [dict(id=str(uuid.uuid4()), session_id=str(SID), system_message=msg,
                         ohvis_task_id=self.runner_task if msg == RUNNER else None,
                         attempts=1, runner_job_id=None, dedupe_key=self.dedupe_key if msg == APPROVAL else None)
                    for msg in self.queue]
        raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        if 'FROM chat_deferred_reactions' in sql:
            return None
        if 'INSERT INTO chat_deferred_reactions' in sql:
            self.queue.append(args[1])
            # Make same-tick calls genuinely overlap at a persistence await.
            await asyncio.sleep(0)
            return str(uuid.uuid4())
        if 'FROM chat_turn_executions' in sql:
            return None
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        self.writes.append((sql, args))
        if "SET status = 'interrupted'" in sql:
            self.status = 'interrupted'
        if 'SET current_execution_id = $2' in sql:
            self.current = args[1]
        return 'UPDATE 1'


@pytest.fixture
def harness():
    db = DB()
    ns = dict(uuid=uuid, json=json, re=re, logger=logging.getLogger(__name__), get_pool=lambda: db,
              _patrol_guard=patrol_guard,
              _EXECUTION_OWNER_INSTANCE='test-owner', _EXECUTION_LEASE_SECONDS=60,
              _extract_runner_job_id=lambda _: None, _streaming_state={str(SID): dict(execution_id=str(OLD), content='원래 응답')},
              _heartbeat_asyncio=asyncio, _generation_contexts={}, _generation_tasks={}, _generation_heartbeat=AsyncMock(),
              _execution_owner_epochs={}, _strip_streaming_progress_markers=lambda x: x,
              _interim_save_streaming=AsyncMock(), _build_interruption_diagnostics=lambda **kw: {},
              _AutoReactionDeferred=type('Deferred', (RuntimeError,), {}),
              _diag_tool_count_merge_sql=lambda _: '', _mr=SimpleNamespace(ensure_loaded=AsyncMock()))
    load_functions(ns, '_track_generation_stream', '_looks_like_runner_notification', '_is_automatic_turn_input',
                   '_instruction_followup_ids',
                   '_defer_automatic_input_for_protected_turn', '_enqueue_deferred_reaction',
                   '_get_or_create_turn_execution', '_store_turn_continuation', 'send_message_stream', '_consume_internal_reaction_stream',
                   '_process_deferred_reactions_once')
    async def admitted():
        await ns['_get_or_create_turn_execution'](db, SID, user_message_id=uuid.uuid4(), requested_model=None)
        raise ExecutionCreated

    ns['_mr'].ensure_loaded.side_effect = admitted
    return db, ns


async def send(ns, message, intent='auto_reaction'):
    try:
        return [chunk async for chunk in ns['send_message_stream'](str(SID), message, intent_override=intent)]
    except ExecutionCreated:
        return []


@pytest.mark.asyncio
async def test_a_approval_preserves_applied_instruction(harness):
    db, ns = harness
    before = ns['_streaming_state'][str(SID)].copy()
    chunks = await send(ns, APPROVAL)
    assert db.current == OLD and db.status == 'running'
    assert db.queue == [APPROVAL]
    assert ns['_streaming_state'][str(SID)] == before
    assert json.loads(chunks[0][6:])['type'] == 'deferred'
    ns['_mr'].ensure_loaded.assert_not_awaited()
    assert db.writes == []


@pytest.mark.asyncio
async def test_a2_runner_review_preserves_applied_instruction(harness):
    db, ns = harness
    await send(ns, RUNNER, 'system_trigger')
    assert db.current == OLD and db.status == 'running'
    assert db.queue == [RUNNER]
    ns['_mr'].ensure_loaded.assert_not_awaited()


@pytest.mark.asyncio
async def test_b_simultaneous_inputs_both_persist(harness):
    db, ns = harness
    await asyncio.gather(send(ns, APPROVAL), send(ns, RUNNER))
    assert db.current == OLD and db.status == 'running'
    assert sorted(db.queue) == sorted([APPROVAL, RUNNER])
    assert ns['_streaming_state'][str(SID)]['content'] == '원래 응답'


@pytest.mark.asyncio
@pytest.mark.parametrize('message', [RUNNER, '접두사가 없는 자동 알림'])
async def test_c_unprotected_turn_can_be_superseded(harness, message):
    db, ns = harness
    db.interrupts = []
    await send(ns, message)
    assert db.current == NEW and db.status == 'interrupted'
    assert db.queue == []


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['APPLIED', 'WORKING', None])
async def test_unfinished_and_legacy_applied_instructions_protect(harness, state):
    db, ns = harness
    db.interrupts[0]['state'] = state
    await send(ns, '새 자동 입력', 'system_trigger')
    assert db.queue == ['새 자동 입력'] and db.current == OLD


@pytest.mark.asyncio
async def test_done_interrupt_does_not_protect_system_turn(harness):
    db, ns = harness
    db.interrupts[0]['state'] = 'DONE'
    assert not await ns['_defer_automatic_input_for_protected_turn'](str(SID), RUNNER, 'system_trigger')
    assert db.queue == []


@pytest.mark.asyncio
async def test_human_origin_protects_without_interrupt(harness):
    db, ns = harness
    db.turn.update(intent=None, content='계속 확인해')
    db.interrupts = []
    await send(ns, '접두사 없는 알림', 'system_trigger')
    assert db.queue == ['접두사 없는 알림']


@pytest.mark.asyncio
async def test_explicit_human_intent_wins_over_prefix(harness):
    db, ns = harness
    assert not await ns['_defer_automatic_input_for_protected_turn'](str(SID), RUNNER, 'execute')
    assert db.queue == []


@pytest.mark.asyncio
async def test_legacy_notification_prefix_fallback(harness):
    db, ns = harness
    await send(ns, APPROVAL, None)
    assert db.queue == [APPROVAL]


@pytest.mark.asyncio
async def test_internal_consumer_defers_before_wrapper_resets_state(harness):
    db, ns = harness
    ns['_resolve_auto_reaction_model_override'] = AsyncMock()
    with pytest.raises(ns['_AutoReactionDeferred']):
        await ns['_consume_internal_reaction_stream'](str(SID), RUNNER)
    ns['_resolve_auto_reaction_model_override'].assert_not_awaited()
    assert db.queue == [RUNNER]
    assert ns['_streaming_state'][str(SID)]['execution_id'] == str(OLD)


@pytest.mark.asyncio
async def test_already_queued_input_is_not_duplicated(harness):
    db, ns = harness
    assert await ns['_defer_automatic_input_for_protected_turn'](str(SID), RUNNER, 'auto_reaction', already_queued=True)
    assert db.queue == []


@pytest.mark.asyncio
@pytest.mark.parametrize('approval_key', [None, 'next_step:approval:batch-1'])
@pytest.mark.parametrize('runner_task', [None, 'ohvis-task-1'])
async def test_completed_turn_drains_two_notifications_in_one_turn(harness, approval_key, runner_task):
    db, ns = harness
    await asyncio.gather(send(ns, APPROVAL), send(ns, RUNNER))
    db.status = 'completed'
    db.dedupe_key = approval_key
    db.runner_task = runner_task
    delivered = []
    ns.update(_is_local_active_api_slot=lambda: True, _active_bg_tasks={}, _ai_reaction_active={},
              _find_stale_approval_job_status=AsyncMock(return_value=None))

    class Task:
        def add_done_callback(self, callback):
            self.callbacks.append(callback)

        def __init__(self):
            self.callbacks = []

        def cancelled(self):
            return False

        def exception(self):
            return None

        def result(self):
            return None

    task = Task()

    async def trigger(sid, content, *args, **kwargs):
        assert not await ns['_defer_automatic_input_for_protected_turn'](sid, content, 'auto_reaction')
        delivered.append(content)
        assert args == (None,)  # task identities are tracked individually in a batch
        assert kwargs['_ohvis_reactions'] == (
            [{'task_id': runner_task, 'system_message': RUNNER}] if runner_task else []
        )
        return task

    ns['trigger_ai_reaction'] = trigger
    assert await ns['_process_deferred_reactions_once']() == 1
    assert delivered == [APPROVAL + '\n\n' + RUNNER]
    assert len(task.callbacks) == 2  # each durable queue row keeps its own completion
    scheduled = []

    def schedule(coro):
        scheduled.append(asyncio.create_task(coro))

    ns.update(_heartbeat_asyncio=SimpleNamespace(create_task=schedule), _AUTO_REACTION_RETRY_MARKER='retry')
    for callback in task.callbacks:
        callback(task)
    await asyncio.gather(*scheduled)
    completed = [args[0] for sql, args in db.writes if "SET status = 'completed'" in sql]
    assert len(set(completed)) == 2


@pytest.mark.asyncio
async def test_instruction_arriving_during_model_lookup_returns_claim_to_pending(harness):
    db, ns = harness
    db.interrupts = []

    async def select_model(sid):
        db.turn.update(intent=None, content='대표님 새 지시')
        return 'selected-model'

    ns['_resolve_auto_reaction_model_override'] = select_model
    with pytest.raises(ns['_AutoReactionDeferred']):
        await ns['_consume_internal_reaction_stream'](str(SID), RUNNER, already_queued=True)
    assert db.queue == []  # existing durable claim remains authoritative
    assert db.status == 'running' and db.current == OLD
    assert ns['_streaming_state'][str(SID)]['content'] == '원래 응답'


@pytest.mark.asyncio
async def test_batched_ohvis_tasks_validate_their_own_instruction(harness, monkeypatch):
    db, ns = harness
    complete = AsyncMock()
    monkeypatch.setitem(sys.modules, 'app.services.tool_executor',
                        SimpleNamespace(current_chat_session_id=SimpleNamespace(set=lambda _: None)))
    monkeypatch.setitem(sys.modules, 'app.core.memory_recall',
                        SimpleNamespace(begin_fact_recall_turn=lambda: None))
    monkeypatch.setitem(sys.modules, 'app.services.ohvis_task_manager',
                        SimpleNamespace(complete_task=complete))
    completion = dict(status='completed', assistant_message_id=str(uuid.uuid4()),
                      execution_id=str(NEW), content='TASK-A done', current_user_included=True,
                      current_user_is_last=True, current_user_in_llm=True, current_user_is_last_llm=True)
    ns.update(_time=time, _ai_reaction_active={}, _ai_reaction_queue={}, _active_bg_tasks={},
              _deferred_consecutive_count={}, _is_local_active_api_slot=lambda: True,
              _defer_automatic_input_for_protected_turn=AsyncMock(return_value=False),
              _session_has_live_execution=AsyncMock(return_value=False),
              _consume_internal_reaction_stream=AsyncMock(return_value=str(NEW)),
              _load_auto_reaction_completion=AsyncMock(return_value=completion),
              _assess_auto_reaction_alignment=lambda instruction, response: dict(
                  aligned=any(part in response for part in instruction.split()), meaningful=True),
              _AUTO_REACTION_RETRY_MARKER='retry')
    load_functions(ns, 'trigger_ai_reaction')
    task = await ns['trigger_ai_reaction'](
        str(SID), 'TASK-A TASK-B', _already_safe=True, _from_deferred_queue=True,
        _ohvis_reactions=[dict(task_id='a', system_message='TASK-A'),
                          dict(task_id='b', system_message='TASK-B')],
    )
    await task
    assert [(call.args[0], call.kwargs['status']) for call in complete.await_args_list] == [
        ('a', 'done'), ('b', 'error'),
    ]
