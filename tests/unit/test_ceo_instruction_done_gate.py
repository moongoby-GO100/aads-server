"""Public-answer completion gate for both turn finalization paths."""
import ast
import importlib.util
import logging
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / 'app/services/chat_service.py'
tree = ast.parse(SOURCE.read_text())
spec = importlib.util.spec_from_file_location('done_gate_lifecycle', ROOT / 'app/services/chat_interrupt_lifecycle.py')
ilc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ilc)


def load_gate(name='_has_public_final_answer', **variables):
    node = next(n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    ns = {'Any': object, 'uuid': uuid, 'logger': logging.getLogger(__name__)}
    ns.update(variables)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(SOURCE), 'exec'), ns)
    return ns[name]


class DB:
    def __init__(self, answers, sid, eid, error=False):
        self.answers, self.sid, self.eid, self.error = answers, sid, eid, error
        self.mid = uuid.uuid4()
        self.states = [{'execution': eid, 'state': 'APPLIED', 'intent': 'interrupt_applied'},
                       {'execution': None, 'state': 'WORKING', 'intent': 'interrupt_applied'},
                       {'execution': uuid.uuid4(), 'state': 'WORKING', 'intent': 'interrupt_applied'}]
        self.legacy = 'interrupt_applied'

    def transaction(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def fetchval(self, sql, sid, eid):
        assert "is_hidden = false" in sql and 'deleted_at IS NULL' in sql
        assert "role = 'assistant'" in sql and 'translate(content' in sql
        if self.error:
            raise RuntimeError('query failed')
        return any(a['sid'] == sid and a['eid'] == eid and a.get('role', 'assistant') == 'assistant'
                   and not a.get('hidden', False) and not a.get('deleted', False)
                   and bool(a['content'].strip()) for a in self.answers)

    async def fetch(self, sql, sid, eid):
        assert 'followup:completion' in sql and 'a.id = te.assistant_message_id' in sql
        if self.error:
            raise RuntimeError('query failed')
        public = await load_gate()(self, sid, eid)
        return [dict(message_id=self.mid, applied_at='boundary', public_reply=None,
                     answer=self.answers[0]['content'] if public else None, followup_attempts=0)]

    async def execute(self, sql, sid, eid, include_legacy, message_ids):
        assert not include_legacy and 'applied_execution_id = $2::uuid' in sql
        assert message_ids == [self.mid]
        for state in self.states:
            if state['execution'] == eid:
                if 'ilc:promote_completed' in sql:
                    state['intent'] = 'interrupt_completed'
                elif 'ilc:done' in sql:
                    state['state'] = 'DONE'
        return 'UPDATE 1'


def completion_blocks():
    blocks = [n for n in ast.walk(tree) if isinstance(n, ast.Try)
              and any(isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Await)
                      and isinstance(stmt.value.value, ast.Call)
                      and isinstance(stmt.value.value.func, ast.Name)
                      and stmt.value.value.func.id == '_complete_applied_interrupts' for stmt in n.body)]
    assert len(blocks) == 2
    return blocks


async def run_block(block, db, sid, eid):
    fn = ast.AsyncFunctionDef(name='run', args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]),
                              body=[block], decorator_list=[])
    async def requeue(*_args):
        db.states[0]['state'] = 'QUEUED'

    state = dict(execution_id=str(eid), owner_epoch=1, interrupt_reply_boundaries={str(db.mid): ('boundary', '', None)})
    gate = load_gate('_complete_applied_interrupts', _interrupt_lifecycle=ilc,
                     _clean_assistant_final_content=str.strip, _has_interrupt_reply_body=lambda *args: bool(args[0]),
                     _schedule_instruction_followup=requeue)
    ns = {'conn': db, 'sid': sid, '_execution_uuid': eid, 'execution_uuid': eid,
          'exec_row': {'session_id': sid}, '_complete_applied_interrupts': gate, 'state': state,
          '_streaming_state': {str(sid): state}, 'exec_epoch': 1, '_exec_epoch': 1,
          'produced_content': db.answers[0]['content'], 'stream_clean_content': db.answers[0]['content'],
          'logger': logging.getLogger(__name__)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])), str(SOURCE), 'exec'), ns)
    await ns['run']()


@pytest.mark.asyncio
@pytest.mark.parametrize('block', completion_blocks(), ids=['background', 'save'])
@pytest.mark.parametrize('case,expected', [
    ('hidden', False), ('short', True), ('ending', True), ('other_execution', False),
    ('error', False), ('deleted', False), ('whitespace', False),
])
async def test_completion_gate(block, case, expected):
    sid, eid = uuid.uuid4(), uuid.uuid4()
    answer = {'sid': sid, 'eid': eid, 'content': '알겠습니다.'}
    if case == 'hidden':
        answer.update(hidden=True, intent='system_trigger')
    elif case == 'ending':
        answer['content'] = '이후 이 기준으로 안내하겠습니다.'
    elif case == 'other_execution':
        answer['eid'] = uuid.uuid4()
    elif case == 'deleted':
        answer['deleted'] = True
    elif case == 'whitespace':
        answer['content'] = ' \t\n\r\f\v'
    db = DB([answer], sid, eid, error=case == 'error')
    await run_block(block, db, sid, eid)
    assert db.states[0]['state'] == ('DONE' if expected else 'APPLIED' if case == 'error' else 'QUEUED')
    assert db.states[0]['intent'] == ('interrupt_completed' if expected else 'interrupt_applied')
    assert db.states[1]['state'] == 'WORKING' and db.states[1]['intent'] == 'interrupt_applied'
    assert db.states[2]['state'] == 'WORKING' and db.states[2]['intent'] == 'interrupt_applied'
    assert db.legacy == 'interrupt_applied'
