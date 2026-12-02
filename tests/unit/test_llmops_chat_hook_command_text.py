from app.services.llmops_chat_hook import pair_tool_calls
from app.services.llmops_store import normalize_tool_call


def _record(command):
    rows = pair_tool_calls([{'type': 'tool_use', 'tool_name': 'run_remote_command',
                             'tool_use_id': '1', 'tool_input': {'command': command}}])
    return normalize_tool_call(rows[0])['input_summary']


def test_command_is_recorded():
    assert _record('ls -la /tmp') == 'ls -la /tmp'


def test_command_is_limited_to_2000_characters():
    assert len(_record('x' * 2100)) == 2000


def test_command_secrets_are_masked():
    result = _record('echo sk-ant-abcdefghijk password=hunter123 token=secret123')
    assert 'sk-ant-abcdefghijk' not in result
    assert 'hunter123' not in result
    assert 'secret123' not in result


def test_other_tools_are_unchanged():
    row = pair_tool_calls([{'tool_name': 'other', 'tool_input': {'command': 'hello'}}])[0]
    assert 'input_summary' not in row
