"""Behavioral coverage for message and interrupt-state synchronization."""
import ast
import importlib.util
import logging
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("sync_lifecycle", ROOT / "app/services/chat_interrupt_lifecycle.py")
ilc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ilc)
SID, A, B = (uuid.uuid4() for _ in range(3))


class Conn:
    def __init__(self):
        self.messages = {}
        self.states = {}
        self.guard = False

    def transaction(self):
        return self

    def acquire(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, sql, *args):
        count = 0
        if 'ilc:promote_completed' in sql:
            # Verify all three SQL scope conditions are present (normalized whitespace)
            normalized_sql = re.sub(r'\s+', ' ', sql)
            has_null_check = '$2::uuid IS NULL' in normalized_sql
            has_execution_scope = 's.applied_execution_id = $2::uuid' in normalized_sql
            has_no_state_check = 'NOT EXISTS (SELECT 1 FROM chat_interrupt_states s WHERE s.message_id = m.id)' in normalized_sql
            has_full_scope = has_null_check and has_execution_scope and has_no_state_check

            for mid, m in self.messages.items():
                state = self.states.get(mid)
                # Only apply scope restriction if all three SQL conditions are present
                if has_full_scope:
                    # With proper scope: execution_id=None means session-wide, else scoped to execution
                    if args[1] is None:
                        # Promote all in this session
                        eligible = True
                    elif state is None:
                        # Legacy message without state row - promote
                        eligible = True
                    else:
                        # Must have state row, correct session, correct state, and correct execution
                        eligible = (state['session_id'] == args[0] and
                                  state['state'] in ('APPLIED', 'WORKING') and
                                  state.get('applied_execution_id') in (None, args[1]))
                else:
                    # Scope conditions missing - session-wide promotion (regression if SQL changed)
                    eligible = True

                if m['session_id'] == args[0] and m['role'] == 'user' and m['intent'] == 'interrupt_applied' and eligible:
                    m['intent'] = 'interrupt_completed'
                    count += 1
        elif 'ilc:done' in sql:
            for state in self.states.values():
                if state['session_id'] == args[0] and state['state'] in ('APPLIED', 'WORKING') and state.get('applied_execution_id') in (None, args[1]):
                    state['state'] = 'DONE'
                    count += 1
        elif 'ilc:cancel' in sql:
            for mid in args[1]:
                state = self.states.get(mid)
                if state and state['session_id'] == args[0] and state['state'] in ('RECEIVED', 'QUEUED'):
                    state['state'] = 'CANCELLED'
                    count += 1
        elif 'ilc:apply\n' in sql:
            state = self.states[args[0]]
            state.update(state='APPLIED', applied_execution_id=args[1])
            count = 1
        return f'UPDATE {count}'

    async def fetchrow(self, sql, *args):
        if 'ilc:apply_lock' in sql:
            state = self.states.get(args[0])
            return state if state and state['session_id'] == args[1] and state['state'] in ('RECEIVED', 'QUEUED') else None
        if 'ilc:get' in sql:
            return self.states.get(args[0])
        if 'FROM chat_turn_executions' in sql:
            return dict(session_id=SID, status='running', completed_at=None, owner_instance='owner', owner_epoch=1, assistant_message_id=A, actual_model='model', requested_model='model')
        if "role = 'assistant'" in sql:
            return dict(id=A, intent=None, model_used='model', content='answer')
        return dict(id=A, session_id=SID, role='user', created_at=0, execution_id=None)

    async def fetch(self, sql, *args):
        if "SET intent = 'interrupt_cancelled'" in sql:
            rows = []
            for mid, message in self.messages.items():
                if message['intent'] == 'queued_interrupt':
                    message['intent'] = 'interrupt_cancelled'
                    rows.append({'id': mid})
            return rows
        return []

    async def fetchval(self, *args):
        return None


def add(conn, execution, state='APPLIED', intent='interrupt_applied'):
    mid = uuid.uuid4()
    conn.messages[mid] = dict(session_id=SID, role='user', intent=intent)
    if state:
        conn.states[mid] = dict(message_id=mid, session_id=SID, state=state, applied_execution_id=execution, summary='test', wait_reason='none')
    return mid


def extract(name, namespace, nested=False):
    tree = ast.parse((ROOT / 'app/services/chat_service.py').read_text())
    nodes = ast.walk(tree) if nested else tree.body
    node = next(n for n in nodes if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
    module = ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[]))
    exec(compile(module, 'chat_service.py', 'exec'), namespace)
    return namespace[name]


@pytest.mark.asyncio
async def test_execution_scope_and_legacy():
    conn = Conn()
    a, b, legacy = add(conn, A), add(conn, B), add(conn, None, state=None)
    assert await ilc.promote_applied_messages_completed(conn, SID, str(B)) == 2
    await ilc.mark_done(conn, SID, str(B))
    assert (conn.messages[a]['intent'], conn.states[a]['state']) == ('interrupt_applied', 'APPLIED')
    assert (conn.messages[b]['intent'], conn.states[b]['state']) == ('interrupt_completed', 'DONE')
    assert conn.messages[legacy]['intent'] == 'interrupt_completed'


@pytest.mark.asyncio
@pytest.mark.parametrize('has_answer', [True, False])
async def test_completion_guard_promotes(has_answer):
    conn = Conn()
    mid = add(conn, B)

    async def complete(db, sid, execution, state, epoch, produced):
        assert state['execution_id'] == str(execution) and epoch == 1 and produced == 'answer'
        if has_answer:
            await ilc.promote_applied_messages_completed(db, sid, str(execution), include_legacy=False, message_ids=[mid])
            await ilc.mark_done(db, sid, str(execution), include_legacy=False, message_ids=[mid])
        else:
            db.states[mid]['state'] = 'QUEUED'

    namespace = dict(uuid=uuid, re=re, state=dict(execution_id=str(B), owner_epoch=1, content='answer', saw_done_event=True),
                     session_id=str(SID), get_pool=lambda: conn, _EXECUTION_OWNER_INSTANCE='owner',
                     _strip_streaming_progress_markers=lambda x: x, _interrupt_lifecycle=ilc,
                     _archive_interrupted_siblings_for_completed_execution=AsyncMock(), logger=logging.getLogger(__name__),
                     _diagnostic_token=str, _complete_applied_interrupts=complete)
    await extract('_ensure_execution_completed_in_db', namespace, nested=True)()
    if has_answer:
        assert (conn.messages[mid]['intent'], conn.states[mid]['state']) == ('interrupt_completed', 'DONE')
    else:
        assert (conn.messages[mid]['intent'], conn.states[mid]['state']) == ('interrupt_applied', 'QUEUED')


@pytest.mark.asyncio
async def test_retract_cancels_state(monkeypatch):
    conn = Conn()
    ids = [add(conn, None, 'QUEUED', 'queued_interrupt') for _ in range(2)]
    # The relay import is part of the function; provide a harmless test module.
    import sys
    monkeypatch.setitem(sys.modules, 'app.services.model_selector', SimpleNamespace(_relay_clear_aads_session_for_oauth_fallback=AsyncMock()))
    namespace = dict(uuid=uuid, Any=object, Optional=Optional, json=__import__('json'), get_pool=lambda: conn,
                     _require_tenant_uuid=lambda *_: SID, _interrupt_lifecycle=ilc, logger=logging.getLogger(__name__))
    result = await extract('retract_user_message', namespace)(str(A), str(SID))
    assert result['cancelled_interrupts'] == 2
    assert all(conn.states[mid]['state'] == 'CANCELLED' for mid in ids)


@pytest.mark.asyncio
async def test_recovered_ids_applied_to_execution():
    conn = Conn()
    mid = add(conn, None, 'QUEUED', 'recovered_interrupt')
    await ilc.mark_applied(conn, SID, [mid], execution_id=str(B))
    assert (conn.states[mid]['state'], conn.states[mid]['applied_execution_id']) == ('APPLIED', B)
