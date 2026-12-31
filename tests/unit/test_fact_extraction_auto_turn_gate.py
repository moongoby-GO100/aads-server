"""자동 턴의 대화 사실 추출 예약 판정 시험.

send_message_stream 전체(수천 줄)는 LLM·DB 없이 끝까지 돌릴 수 없으므로, 운영 소스의
AST 에서 추출 예약 분기(If 노드)만 그대로 떼어 실행한다. 판정 로직을 시험 안에 복제하지 않는다.
"""
from __future__ import annotations

import ast
import asyncio
import logging
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHAT = ROOT / 'app/services/chat_service.py'
MARKER = 'fact_extraction_skipped_auto_turn'
SID = '12345678-aaaa-bbbb-cccc-1234567890ab'


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding='utf-8'))


def _funcs(tree: ast.Module, *names):
    found = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    return [found[n] for n in names]


def _gate_node(tree: ast.Module) -> ast.If:
    (send,) = _funcs(tree, 'send_message_stream')
    src = CHAT.read_text(encoding='utf-8')
    hits = [n for n in ast.walk(send) if isinstance(n, ast.If)
            and 'fact_input_is_human' in ast.unparse(n.test)
            and MARKER in (ast.get_source_segment(src, n) or '')]
    # 가장 안쪽(가장 작은) If 하나만 — 바깥 If 가 같은 문자열을 포함하는 경우 배제
    hits.sort(key=lambda n: (n.end_lineno - n.lineno))
    assert hits, '추출 예약 판정 분기를 찾지 못했다'
    return hits[0]


@pytest.fixture()
def gate(monkeypatch):
    tree = _tree(CHAT)
    ns = dict(logger=logging.getLogger('gate-test'))
    helpers = _funcs(tree, '_looks_like_runner_notification', '_is_automatic_turn_input')
    future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *helpers], type_ignores=[])), str(CHAT), 'exec'), ns)

    launched = []

    async def extract_facts(*args, **kwargs):
        launched.append((args, kwargs))

    fake = ModuleType('app.services.fact_extractor')
    fake.extract_facts = extract_facts
    monkeypatch.setitem(sys.modules, 'app.services.fact_extractor', fake)

    fn = ast.AsyncFunctionDef(
        name='_gate',
        args=ast.arguments(posonlyargs=[], args=[ast.arg(a) for a in (
            'content', 'full_response', 'session_id', 'intent_override', 'fact_input_is_human',
            '_normalized_project', '_bg_asyncio')], kwonlyargs=[], kw_defaults=[], defaults=[]),
        body=[_gate_node(tree)], decorator_list=[], returns=None, type_params=[],
    )
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, fn], type_ignores=[])), str(CHAT), 'exec'), ns)

    async def run(content, intent=None, human=False):
        tasks = []

        def create_task(coro):
            task = asyncio.ensure_future(coro)
            tasks.append(task)
            return task

        bg = SimpleNamespace(create_task=create_task)
        await ns['_gate'](content, '응답', SID, intent, human, 'AADS', bg)
        if tasks:
            await asyncio.gather(*tasks)
        return len(launched)

    run.launched = launched
    return run


@pytest.mark.asyncio
@pytest.mark.parametrize('intent', ['system_trigger', 'auto_reaction'])
async def test_explicit_automatic_turn_is_not_scheduled(gate, intent, caplog):
    with caplog.at_level(logging.INFO, logger='gate-test'):
        assert await gate('[시스템] 작업 종결 검토', intent) == 0
    assert MARKER in caplog.text and intent in caplog.text


@pytest.mark.asyncio
async def test_legacy_session_auto_report_is_not_scheduled(gate):
    assert await gate('[세션 자동보고] 담당 세션 보고', None) == 0


@pytest.mark.asyncio
async def test_legacy_runner_notification_is_not_scheduled(gate):
    assert await gate('[시스템] Pipeline Runner 작업 종결 결과 검토', None) == 0


@pytest.mark.asyncio
async def test_human_input_is_scheduled_once(gate):
    assert await gate('앞으로 보고는 한글로 해주세요', None) == 1
    assert gate.launched[0][0][:3] == ('앞으로 보고는 한글로 해주세요', '응답', SID)
    assert gate.launched[0][1]['project'] == 'AADS'


@pytest.mark.asyncio
@pytest.mark.parametrize('intent', ['system_trigger', 'auto_reaction'])
async def test_human_flag_keeps_system_path_scheduled(gate, intent):
    assert await gate('[대표님 판정] M1 — **완료로 확정**', intent, human=True) == 1


@pytest.mark.asyncio
async def test_human_flag_does_not_change_ordinary_human_turn(gate):
    assert await gate('일반 대화', None, human=True) == 1


def test_signature_is_keyword_only_with_false_default():
    (send,) = _funcs(_tree(CHAT), 'send_message_stream')
    kwonly = {a.arg: d for a, d in zip(send.args.kwonlyargs, send.args.kw_defaults)}
    assert 'fact_input_is_human' in kwonly
    assert isinstance(kwonly['fact_input_is_human'], ast.Constant) and kwonly['fact_input_is_human'].value is False
    assert 'fact_input_is_human' not in [a.arg for a in send.args.args]


def test_extract_facts_is_launched_only_behind_the_gate():
    src = CHAT.read_text(encoding='utf-8')
    tree = ast.parse(src)
    (send,) = _funcs(tree, 'send_message_stream')
    gate_if = _gate_node(tree)
    inside = {id(n) for n in ast.walk(gate_if)}
    calls = [n for n in ast.walk(send) if isinstance(n, ast.Name) and n.id == 'extract_facts']
    assert calls and all(id(n) in inside for n in calls)
    # send_message_stream 안에서 새 모듈 함수를 부르지 않는다(load_functions 로 떼어 쓰는 기존 시험 보호).
    assert '_should_skip_fact_extraction' not in src


def _human_send_calls(path: Path):
    out = []
    for n in ast.walk(_tree(path)):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == 'send_message_stream':
            out.append({k.arg: k.value for k in n.keywords})
    return out


@pytest.mark.parametrize('path', [ROOT / 'app/routers/goals.py', ROOT / 'app/services/goal_intervene.py'])
def test_ceo_decision_and_intervention_senders_pass_human_flag(path):
    calls = _human_send_calls(path)
    assert len(calls) == 1
    kw = calls[0]
    assert isinstance(kw.get('fact_input_is_human'), ast.Constant) and kw['fact_input_is_human'].value is True
    # 의도·응답모드는 그대로
    assert kw['intent_override'].value == 'system_trigger'
    assert kw['response_mode'].value == 'quality'


def test_goals_router_flag_is_on_the_ceo_verdict_send():
    src = (ROOT / 'app/routers/goals.py').read_text(encoding='utf-8')
    idx = src.index('[대표님 판정]')
    assert 'fact_input_is_human=True' in src[idx:idx + 1500]


def test_no_other_goal_sender_claims_human_input():
    """자동 경로(goal_dispatch 등)는 True 를 넘기지 않는다."""
    for p in (ROOT / 'app/services').glob('*.py'):
        if p.name == 'goal_intervene.py':
            continue
        for kw in _human_send_calls(p):
            flag = kw.get('fact_input_is_human')
            assert not (isinstance(flag, ast.Constant) and flag.value is True), p.name


def test_deferred_replay_does_not_carry_human_flag():
    """남은 한계 고정: 지연 큐 재생(auto_reaction)은 스키마 변경 없이는 사람 표시를 못 싣는다."""
    (consume,) = _funcs(_tree(CHAT), '_consume_internal_reaction_stream')
    assert 'fact_input_is_human' not in ast.unparse(consume)
