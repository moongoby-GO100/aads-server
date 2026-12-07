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


def load_gate():
    node = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == '_has_public_final_answer')
    ns = {'Any': object, 'uuid': uuid, 'logger': logging.getLogger(__name__)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(SOURCE), 'exec'), ns)
    return ns['_has_public_final_answer']


class DB:
    def __init__(self, answers, sid, eid, error=False):
        self.answers, self.sid, self.eid, self.error = answers, sid, eid, error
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

    async def execute(self, sql, sid, eid, include_legacy):
        assert not include_legacy and 'applied_execution_id = $2::uuid' in sql
        for state in self.states:
            if state['execution'] == eid:
                if 'ilc:promote_completed' in sql:
                    state['intent'] = 'interrupt_completed'
                elif 'ilc:done' in sql:
                    state['state'] = 'DONE'
        return 'UPDATE 1'


def completion_blocks():
    blocks = [n for n in ast.walk(tree) if isinstance(n, ast.If) and isinstance(n.test, ast.Await)
              and isinstance(n.test.value, ast.Call) and isinstance(n.test.value.func, ast.Name)
              and n.test.value.func.id == '_has_public_final_answer']
    assert len(blocks) == 2
    return blocks


async def run_block(block, db, sid, eid):
    fn = ast.AsyncFunctionDef(name='run', args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]),
                              body=[block], decorator_list=[])
    ns = {'conn': db, 'sid': sid, '_execution_uuid': eid, 'execution_uuid': eid,
          'exec_row': {'session_id': sid}, '_has_public_final_answer': load_gate(),
          '_interrupt_lifecycle': ilc, 'logger': logging.getLogger(__name__)}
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
    assert db.states[0]['state'] == ('DONE' if expected else 'APPLIED')
    assert db.states[0]['intent'] == ('interrupt_completed' if expected else 'interrupt_applied')
    assert db.states[1]['state'] == 'WORKING' and db.states[1]['intent'] == 'interrupt_applied'
    assert db.states[2]['state'] == 'WORKING' and db.states[2]['intent'] == 'interrupt_applied'
    assert db.legacy == 'interrupt_applied'
