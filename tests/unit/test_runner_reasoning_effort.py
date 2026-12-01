"""러너 추론강도 제출·호환 저장·실행 인자 검증."""
import ast
import asyncio
import json
from pathlib import Path
import subprocess
import uuid
from unittest.mock import AsyncMock

import pytest
import importlib.util
import sys

_spec = importlib.util.spec_from_file_location("runner_test_session_effort", Path(__file__).resolve().parents[2] / "app/services/session_effort.py")
session_effort = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = session_effort
_spec.loader.exec_module(session_effort)

ROOT = Path(__file__).resolve().parents[2]
API = ROOT / 'app/api/pipeline_runner.py'
SHELL = (ROOT / 'scripts/pipeline-runner.sh').read_text()


class HTTPException(Exception):
    def __init__(self, status_code, detail):
        self.status_code = status_code
        self.detail = detail


def api_functions():
    names = {'_validate_reasoning_effort', '_resolve_runner_effort', '_store_runner_effort', '_runner_effort_view'}
    nodes = [n for n in ast.parse(API.read_text()).body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    class IsolatePackageImport(ast.NodeTransformer):
        def visit_ImportFrom(self, node):
            if node.module == 'app.services.session_effort':
                return None
            return node
    nodes = [IsolatePackageImport().visit(n) for n in nodes]
    env = dict(HTTPException=HTTPException, uuid=uuid, json=json, _record_get=lambda r, k: r.get(k), decide_auto_effort=session_effort.decide_auto_effort)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(API), 'exec'), env)
    return env


@pytest.mark.parametrize('explicit,row,expected', [
    ('max', {'mode': 'manual', 'manual': 'low'}, ('max', 'explicit')),
    (None, {'mode': 'manual', 'manual': 'high'}, ('high', 'session')),
    (None, {'mode': 'auto', 'manual': None}, ('high', 'session')),
    (None, None, (None, 'default')),
])
def test_submission_priority(explicit, row, expected):
    conn = AsyncMock()
    conn.fetchrow.return_value = row
    result = asyncio.run(api_functions()['_resolve_runner_effort'](conn, explicit, str(uuid.uuid4()), '코드 수정', str(uuid.uuid4())))
    assert result == expected
    if explicit:
        conn.fetchrow.assert_not_awaited()


@pytest.mark.parametrize('invalid', ['', 'ultra', 'HIGH', 3])
def test_invalid_effort_is_400(invalid):
    with pytest.raises(HTTPException) as exc:
        api_functions()['_validate_reasoning_effort'](invalid)
    assert exc.value.status_code == 400


@pytest.mark.parametrize('has_columns', [False, True])
def test_schema_compatibility_and_durable_request(has_columns):
    env = api_functions()
    env['_pipeline_column_exists'] = AsyncMock(return_value=has_columns)
    conn = AsyncMock()
    value = asyncio.run(env['_store_runner_effort'](conn, 'runner-test', 'xhigh', str(uuid.uuid4()), 'fix', str(uuid.uuid4())))
    assert value == ('xhigh', 'explicit')
    calls = conn.execute.await_args_list
    envelope = next(c for c in calls if 'SET logs=' in c.args[0])
    assert json.loads(envelope.args[2]) == [{'event': 'effort_requested', 'value': 'xhigh', 'source': 'explicit'}]
    if not has_columns:
        assert len(calls) == 1  # No missing-column SQL is ever attempted.
    else:
        assert any('reasoning_effort_requested=$2' in c.args[0] for c in calls)


def shell_functions():
    return SHELL[SHELL.index('runner_effort_payload() {'):SHELL.index('\nrun_job() {')]


def prepare(requested, model, provider, previous=''):
    # Execute production shell mapping and argument creation with only DB IO stubbed.
    harness = shell_functions() + '''
sql_escape() { printf "'%s'" "$1"; }
_psql_cmd() { printf '%s' "$REQUESTED"; }
db_update() { :; }
log() { :; }
runner_prepare_effort runner-test "$MODEL" "$PROVIDER" "$PREVIOUS"
printf '%s\\n' "${runner_effort_args[@]}"
runner_effort_payload "$REQUESTED" "$MODEL" "$PROVIDER" "$PREVIOUS"
'''
    import os
    result = subprocess.run(['bash', '-c', harness], env={**os.environ, 'REQUESTED': requested or '', 'MODEL': model, 'PROVIDER': provider, 'PREVIOUS': previous}, text=True, capture_output=True, check=True)
    lines = result.stdout.splitlines()
    return [s for s in lines[:-1] if s], json.loads(lines[-1])


@pytest.mark.parametrize('requested,model,provider,args,sent', [
    ('xhigh', 'claude-opus-4-6', 'claude_cli', ['--effort', 'high'], 'high'),
    ('max', 'claude-opus-4-7', 'claude_cli', ['--effort', 'max'], 'max'),
    ('max', 'codex:gpt-6-astra', 'codex_cli', ['-c', 'model_reasoning_effort="xhigh"'], 'xhigh'),
    ('high', 'litellm:gemini-2.5-flash', 'litellm', [], None),
    ('max', 'litellm:gpt-6-sol', 'litellm', ['--reasoning-effort', 'none'], 'none'),
    (None, 'claude-opus-4-7', 'claude_cli', [], None),
    (None, 'codex:gpt-6-astra', 'codex_cli', [], None),
    (None, 'litellm:gpt-6-sol', 'litellm', [], None),
])
def test_actual_argument_arrays(requested, model, provider, args, sent):
    actual, payload = prepare(requested, model, provider)
    assert actual == args
    assert payload['sent'] == sent
    if requested is None:
        assert payload['value'] == '모델 기본값'


def test_fallback_remaps_same_request():
    _, first = prepare('max', 'claude-opus-4-7', 'claude_cli')
    args, second = prepare('max', 'codex:gpt-6-astra', 'codex_cli', first['model'])
    assert first['sent'] == 'max'
    assert second['sent'] == 'xhigh'
    assert second['fallback_from'] == first['model']
    assert args == ['-c', 'model_reasoning_effort="xhigh"']


@pytest.mark.parametrize('provider,path,model', [
    ('claude_cli', 'claude_cli', 'claude-opus-4-6'),
    ('claude_cli', 'claude_cli', 'claude-opus-4-7'),
    ('claude_cli', 'claude_cli', 'claude-opus-4-5'),
    ('claude_cli', 'claude_cli', 'claude-sonnet-unknown'),
    ('codex_cli', 'codex_cli', 'gpt-6-astra'),
    ('litellm', 'openai_chat', 'gpt-6-sol'),
    ('litellm', 'openai_chat', 'gemini-2.5-flash'),
])
def test_remote_mapping_matches_session_policy(provider, path, model):
    for level in session_effort.LEVEL_LADDER:
        decision = session_effort.EffortDecision(mode='manual', requested_effort=level, reason='test')
        expected = session_effort.resolve_for_provider(decision, path=path, model=model, has_tools=provider == 'litellm')
        _, actual = prepare(level, model, provider)
        assert actual['sent'] == expected.value


def test_dispatch_consumes_argument_arrays_and_one_event():
    assert 'codex_args+=("${runner_effort_args[@]}")' in SHELL
    assert 'claude_args+=("${runner_effort_args[@]}")' in SHELL
    assert SHELL.count('--model "$llm_model_name" "${runner_effort_args[@]}"') == 2
    assert "IS DISTINCT FROM 'effort_applied'" in shell_functions()
    assert '"${codex_args[@]}" "$safe_instruction"' in SHELL
    assert (ROOT / 'scripts/pipeline-runner.sh.local').read_bytes() == (ROOT / 'scripts/pipeline-runner.sh').read_bytes()


def test_status_includes_legacy_envelope():
    actual = {'model': 'codex:gpt-6-astra', 'sent': 'high'}
    view = api_functions()['_runner_effort_view']({'logs': json.dumps([
        {'event': 'effort_requested', 'value': 'high', 'source': 'session'},
        {'event': 'effort_applied', 'applied': actual}])})
    assert view == dict(reasoning_effort_requested='high', reasoning_effort_source='session', reasoning_effort_applied=actual)


def test_tool_payload_and_api_retry_paths():
    tools = (ROOT / 'app/services/tool_executor.py').read_text()
    assert '"reasoning_effort": inp.get("reasoning_effort")' in tools
    assert '"reasoning_effort": item.get("reasoning_effort")' in tools
    api = API.read_text()
    assert '_store_runner_effort(conn, failed["job_id"], req.reasoning_effort' in api
    assert '_store_runner_effort(conn, failed["job_id"], item.reasoning_effort' in api


@pytest.mark.parametrize('model,effort,expected', [
    ('gpt-6-sol', 'none', {'reasoning_effort': 'none'}),
    ('gpt-6-sol', None, {}),
    ('gemini-2.5-flash', 'high', {}),
])
def test_litellm_client_receives_only_supported_effort(model, effort, expected):
    from types import SimpleNamespace
    path = ROOT / 'scripts/litellm_runner.py'
    node = next(n for n in ast.parse(path.read_text()).body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'run_agent')
    captured = {}

    class ClientCreated(Exception):
        pass

    def client(**kwargs):
        captured.update(kwargs)
        raise ClientCreated

    env = dict(logger=SimpleNamespace(info=lambda *a: None), ChatOpenAI=client, _DEFAULT_BASE_URL='http://proxy', _MASTER_KEY='test')
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), 'exec'), env)
    with pytest.raises(ClientCreated):
        asyncio.run(env['run_agent'](model, 'fix', '/tmp', effort))
    assert {k: v for k, v in captured.items() if k == 'reasoning_effort'} == expected
    assert captured['base_url'] == 'http://proxy/v1'


def test_same_model_retry_is_not_fallback():
    _, payload = prepare('high', 'codex:gpt-6-astra', 'codex_cli', 'codex:gpt-6-astra')
    assert payload['fallback_from'] is None


def test_unsupported_model_has_distinct_value():
    _, payload = prepare('high', 'litellm:gemini-2.5-flash', 'litellm')
    assert payload['value'] == '미지원(모델 기본값)'
    assert payload['sent'] is None


def test_remote_script_unsupported_drops_argument_and_records_note(tmp_path):
    script = tmp_path / 'old_runner.py'
    script.write_text('# legacy runner\n')
    harness = shell_functions() + r"""
sql_escape() { printf "'%s'" "$1"; }
_psql_cmd() { printf high; }
db_update() { printf '%s' "$1" > "$RECORD"; }
log() { :; }
runner_prepare_effort runner-test litellm:gpt-6-sol litellm '' "$SCRIPT"
printf '%s' "${#runner_effort_args[@]}"
"""
    import os
    record = tmp_path / 'record'
    result = subprocess.run(['bash', '-c', harness], env={**os.environ, 'SCRIPT': str(script), 'RECORD': str(record)}, capture_output=True, text=True, check=True)
    assert result.stdout == '0'
    assert 'runner script unsupported' in record.read_text()
    assert '"sent": null' in record.read_text()


def test_lookup_failure_continues_with_default_and_empty_args(tmp_path):
    harness = shell_functions() + r"""
sql_escape() { printf "'%s'" "$1"; }
_psql_cmd() { return 1; }
db_update() { printf '%s' "$1" > "$RECORD"; return 1; }
log() { :; }
runner_effort_args=(stale)
runner_prepare_effort runner-test codex:gpt-6-astra codex_cli ''
printf '%s:%s' "$?" "${#runner_effort_args[@]}"
"""
    import os
    record = tmp_path / 'record'
    result = subprocess.run(['bash', '-c', harness], env={**os.environ, 'RECORD': str(record)}, capture_output=True, text=True, check=True)
    assert result.stdout == '0:0'
    assert 'effort lookup failed' in record.read_text()
    assert '"sent": null' in record.read_text()


@pytest.mark.parametrize('docker_exit,expected_args,unsupported', [
    (1, '0:', True),    # grep 미발견 — 이미지가 옛 litellm_runner.py
    (0, '2:--reasoning-effort none', False),  # 지원
    (125, '0:', True),  # docker 오류 — fail-closed
])
def test_container_path_checks_image_script_with_fake_docker(tmp_path, docker_exit, expected_args, unsupported):
    import os
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    calls = tmp_path / 'docker_calls'
    fake = bindir / 'docker'
    fake.write_text(f'#!/bin/bash\necho "$@" >> "{calls}"\nexit {docker_exit}\n')
    fake.chmod(0o755)
    harness = shell_functions() + r"""
sql_escape() { printf "'%s'" "$1"; }
_psql_cmd() { printf max; }
db_update() { printf '%s' "$1" > "$RECORD"; }
log() { :; }
runner_prepare_effort runner-test litellm:gpt-6-sol litellm '' container:aads-server
printf '%s:%s' "${#runner_effort_args[@]}" "${runner_effort_args[*]}"
"""
    record = tmp_path / 'record'
    env = {**os.environ, 'PATH': f'{bindir}:{os.environ["PATH"]}', 'RECORD': str(record)}
    result = subprocess.run(['bash', '-c', harness], env=env, capture_output=True, text=True, check=True)
    assert result.stdout == expected_args
    assert 'exec aads-server grep -q -- --reasoning-effort /app/scripts/litellm_runner.py' in calls.read_text()
    assert ('runner script unsupported' in record.read_text()) is unsupported
