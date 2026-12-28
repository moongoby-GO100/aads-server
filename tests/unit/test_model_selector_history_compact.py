"""대화 압축의 실행 가능한 함수만 로드하여 인증/SDK 의존성을 격리한다."""
import ast
from pathlib import Path
import re
from typing import Any, Dict, List

import pytest


def load_formatter():
    tree = ast.parse(Path('app/services/model_selector.py').read_text())
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                and n.name == '_format_messages_as_text')
    namespace = dict(List=List, Dict=Dict, Any=Any, _re_mod=re,
                     _CLI_RESUME_CONTINUITY_WINDOW=20, _CLI_NO_RESUME_HISTORY_WINDOW=80)
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<history>', 'exec'), namespace)
    return namespace[node.name]


FORMAT = load_formatter()
TABLE = '| 순위 | 작업 | 상태 |\n| --- | --- | --- |\n| P1 | 후속 실행 | 🟢자동 |'
CORE = TABLE + '\njob_id: runner-1234abcd\n커밋 `abcdef0`\n→ 계속 실행\n| 결과 | 승인 |'


def render(content, role='assistant', resume=False):
    return FORMAT([{'role': role, 'content': content},
                   {'role': 'user', 'content': '계속'}], has_resume=resume)


@pytest.mark.parametrize('size', [3000, 4500, 6000])
@pytest.mark.parametrize('resume', [False, True])
def test_middle_actions_survive(size, resume):
    result = render('가' * (size // 2) + '\n' + CORE + '\n' + '나' * (size // 2), resume=resume)
    for line in CORE.splitlines():
        assert line in result


@pytest.mark.parametrize('role,head,tail', [('assistant', 800, 200), ('user', 1300, 300)])
def test_plain_long_content_unchanged(role, head, tail):
    content = 'a' * 2200 + 'b' * 2200
    label = '응답' if role == 'assistant' else '지시'
    expected = content[:head] + f'\n...[{label} 축소]...' + content[-tail:]
    assert render(content, role) == f"[{'AI' if role == 'assistant' else 'CEO'}]\n{expected}\n\n[CEO]\n계속"


def test_cap_and_newest_table_and_job_priority():
    middle = '\n'.join(f'→ 오래된 결정 {i} ' + 'x' * 70 for i in range(60))
    content = 'a' * 900 + '\n' + middle + '\n' + TABLE + '\nrunner-deadbeef\n' + 'z' * 400
    result = render(content).split('\n\n[CEO]')[0][5:]
    assert len(result) <= 1000 + 1200
    assert TABLE in result
    assert 'runner-deadbeef' in result
    assert '→ 오래된 결정 59 ' in result


def test_single_user_verbatim():
    content = 'a' * 3000 + CORE + 'b' * 3000
    assert FORMAT([{'role': 'user', 'content': content}]) == content


def test_short_and_system_unchanged():
    content = 'x' * 1000
    assert render(content).startswith('[AI]\n' + content)
    assert FORMAT([{'role': 'system', 'content': CORE}]) == ''


def test_header_crossing_head_boundary():
    content = 'x' * 780 + '\n' + TABLE + '\n' + 'z' * 2500
    result = render(content)
    assert '| P1 | 후속 실행 | 🟢자동 |' in result


def test_false_positive_identifiers_and_oversize_lines():
    content = 'a' * 900 + '\nrunner-1234abcde\n`abcdef`\n' + '→ ' + 'x' * 1500 + '\n' + 'b' * 400
    assert '보존 항목' not in render(content)


def test_latest_table_precedes_older_tables_under_cap():
    tables = '\n설명\n'.join(
        TABLE + f'\n| P2 | 작업 {i} ' + 'x' * 200 + ' | 🟡 |'
        for i in range(10)
    )
    result = render('a' * 900 + '\n' + tables + '\nrunner-deadbeef\n' + 'z' * 400)
    assert '| P2 | 작업 9 ' in result
    assert '| P2 | 작업 0 ' not in result
    assert 'runner-deadbeef' in result
    assert len(result.split('\n\n[CEO]')[0][5:]) <= 2200


def test_oversize_table_keeps_latest_rows_within_cap():
    table = TABLE + '\n' + '\n'.join(f'| P1 | 항목 {i} ' + 'x' * 80 + ' | 🟢 |' for i in range(50))
    result = render('a' * 900 + '\n' + table + '\n' + 'z' * 400)
    assert '| 순위 |' in result
    assert '| P1 | 항목 49 ' in result
    assert len(result.split('\n\n[CEO]')[0][5:]) <= 2200


def load_image_formatter():
    from typing import Union
    tree = ast.parse(Path('app/services/model_selector.py').read_text())
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                and n.name == '_format_messages_for_llm')
    namespace = dict(List=List, Dict=Dict, Any=Any, Union=Union,
                     _format_messages_as_text=FORMAT,
                     _CLI_RESUME_CONTINUITY_WINDOW=20)
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<image-history>', 'exec'), namespace)
    return namespace[node.name]


def approval_message(count):
    return ('[시스템] 대표님이 다음 단계 제안 묶음을 결정했습니다.\n'
            '승인되어 실행할 항목:\n' + '\n'.join(
                f'{i}. [다음단계 항목 {i}]\n' + str(i) * 2000
                for i in range(1, count + 1)))


@pytest.mark.parametrize('count', [2, 5])
@pytest.mark.parametrize('resume', [False, True])
@pytest.mark.parametrize('trailing_assistant', [False, True])
def test_latest_approval_is_verbatim(count, resume, trailing_assistant):
    content = approval_message(count)
    messages = [{'role': 'user', 'content': '이전'},
                {'role': 'assistant', 'content': '이전 답변'},
                {'role': 'user', 'content': content}]
    if trailing_assistant:
        messages.append({'role': 'assistant', 'content': '후속 답변'})
    assert content in FORMAT(messages, has_resume=resume)


@pytest.mark.parametrize('resume', [False, True])
def test_latest_oversize_preserves_headings_and_cap(monkeypatch, resume):
    monkeypatch.setenv('AADS_CLI_LATEST_USER_MAX_CHARS', '4000')
    content = approval_message(5)
    result = FORMAT([{'role': 'assistant', 'content': '이전 답변'},
                     {'role': 'user', 'content': content}], has_resume=resume)
    latest = result.split('\n\n[CEO]\n', 1)[1]
    assert len(latest) <= 4000
    assert '축소' in latest
    assert latest.startswith(content[:100])
    assert latest.endswith(content[-100:])
    for line in content.splitlines():
        if line.startswith(('[시스템] 대표님이', '승인되어 실행할 항목:')) or re.match(r'^\d+\. \[다음단계', line):
            assert line in latest


@pytest.mark.parametrize('resume', [False, True])
def test_large_single_user_prompt_is_unlimited(monkeypatch, resume):
    monkeypatch.setenv('AADS_CLI_LATEST_USER_MAX_CHARS', '4000')
    content = 'diff 시작\n' + '변경 내용\n' * 40000 + 'diff 끝'
    assert len(content) >= 200000
    assert FORMAT([{'role': 'user', 'content': content}], has_resume=resume) == content


@pytest.mark.parametrize('value', ['invalid', '0', '-1'])
def test_invalid_latest_cap_uses_default(monkeypatch, value):
    monkeypatch.setenv('AADS_CLI_LATEST_USER_MAX_CHARS', value)
    content = approval_message(5)
    result = FORMAT([{'role': 'user', 'content': '이전'},
                     {'role': 'user', 'content': content}])
    assert content in result


@pytest.mark.parametrize('resume', [False, True])
@pytest.mark.parametrize('with_assistant', [False, True])
def test_image_history_compacts_old_user_and_preserves_latest(resume, with_assistant):
    old = 'a' * 2200 + 'b' * 2200
    latest = approval_message(2)
    image = {'type': 'image', 'source': {'type': 'base64', 'data': 'image'}}
    messages = [{'role': 'user', 'content': old}]
    if with_assistant:
        messages.append({'role': 'assistant', 'content': '응답'})
    messages.append({'role': 'user', 'content': [{'type': 'text', 'text': latest}, image]})
    blocks = load_image_formatter()(messages, has_resume=resume)
    assert old not in blocks[0]['text']
    assert '...[지시 축소]...' in blocks[0]['text']
    assert blocks[-2]['text'] == latest
    assert blocks[-1] == image
