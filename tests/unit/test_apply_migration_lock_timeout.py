"""apply_migration.sh 기본 lock_timeout 검사."""
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts' / 'apply_migration.sh'
# 백슬래시 이스케이프 혼동을 피하려고 chr(92) 로 만든다: sed -e '$a\' "$file"
SED_LINE = " ".join(["sed", "-e", "'$a" + chr(92) + "'", '"$file"'])
ACCEPT = ['5s', '250ms', '1min', '30s']
REJECT = ['0', '0s', '00s', '0ms', '0min', '', 'abc', '5', '5 s', '5s; DROP TABLE x', '-1s']


def _lines():
    return SCRIPT.read_text().split('\n')


def _index(lines, pred):
    found = [i for i, line in enumerate(lines) if pred(line.strip())]
    assert len(found) == 1, found
    return found[0]


def _is_set_local(s):
    return s.startswith('printf') and 'SET LOCAL lock_timeout' in s


def _is_body(s):
    return s == SED_LINE


def check_order(script_text):
    begin = set_local = body = None
    for i, raw in enumerate(script_text.split('\n')):
        s = raw.strip()
        if s.startswith('#'):
            continue
        if begin is None and s.startswith('printf') and 'BEGIN;' in s:
            begin = i
        if set_local is None and _is_set_local(s):
            set_local = i
        if body is None and _is_body(s):
            body = i
    problems = [name for name, idx in (('BEGIN', begin), ('SET LOCAL', set_local), ('본문', body)) if idx is None]
    if not problems and not (begin < set_local < body):
        problems.append('순서')
    return problems


def _variant_deleted(lines):
    i = _index(lines, _is_set_local)
    return lines[:i] + lines[i + 1:]


def _variant_moved_after_body(lines):
    i = _index(lines, _is_set_local)
    rest = lines[:i] + lines[i + 1:]
    j = _index(rest, _is_body)
    return rest[:j + 1] + [lines[i]] + rest[j + 1:]


def _variant_commented(lines):
    i = _index(lines, _is_set_local)
    return lines[:i] + ['# ' + lines[i]] + lines[i + 1:]


def _function_source():
    lines = _lines()
    start = _index(lines, lambda s: s == 'validate_lock_timeout() {')
    end = start + lines[start:].index('}')
    return '\n'.join(lines[start:end + 1])


def _run_validate(value):
    src = _function_source() + '\nvalidate_lock_timeout "$1"\n'
    return subprocess.run(['bash', '-c', src, 'validate', value], capture_output=True, text=True, timeout=10)


def _dry_run(tmp_path, value):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    marker = tmp_path / 'docker_called'
    fake = bin_dir / 'docker'
    fake.write_text(f'#!/bin/bash\ntouch "{marker}"\nexit 0\n')
    fake.chmod(0o755)
    sql = tmp_path / 'empty.sql'
    sql.write_text('')
    env = {k: v for k, v in os.environ.items() if k != 'AADS_MIGRATION_LOCK_TIMEOUT'}
    env['PATH'] = str(bin_dir) + os.pathsep + env.get('PATH', '')
    env.update({} if value is None else {'AADS_MIGRATION_LOCK_TIMEOUT': value})
    result = subprocess.run(['bash', str(SCRIPT), '--dry-run', str(sql)], env=env,
                            capture_output=True, text=True, timeout=30)
    return result, marker


def test_script_syntax():
    result = subprocess.run(['bash', '-n', str(SCRIPT)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_check_order_original_script_ok():
    assert check_order(SCRIPT.read_text()) == []


@pytest.mark.parametrize('mutate', [_variant_deleted, _variant_moved_after_body, _variant_commented],
                         ids=['deleted', 'moved_after_body', 'commented'])
def test_check_order_detects_variant(mutate):
    assert check_order('\n'.join(mutate(_lines()))) != []


def test_deleted_variant_not_fooled_by_comment():
    lines = _lines()
    mutated = _variant_deleted(lines)
    assert len(mutated) == len(lines) - 1
    assert any(s.strip().startswith('#') and 'SET LOCAL lock_timeout' in s for s in mutated)
    assert check_order('\n'.join(mutated)) == ['SET LOCAL']


@pytest.mark.parametrize('value', ACCEPT)
def test_validate_accepts(value):
    assert _run_validate(value).returncode == 0


@pytest.mark.parametrize('value', REJECT)
def test_validate_rejects(value):
    result = _run_validate(value)
    assert result.returncode != 0
    assert 'AADS_MIGRATION_LOCK_TIMEOUT' in result.stderr


@pytest.mark.parametrize('value', ['', '0s'])
def test_script_rejects_before_docker(tmp_path, value):
    result, marker = _dry_run(tmp_path, value)
    assert result.returncode != 0
    assert 'AADS_MIGRATION_LOCK_TIMEOUT' in result.stderr
    assert not marker.exists()


def test_script_unset_uses_default_and_reaches_docker(tmp_path):
    _, marker = _dry_run(tmp_path, None)
    assert marker.exists()


def test_default_expansion_has_no_colon():
    text = SCRIPT.read_text()
    assert 'AADS_MIGRATION_LOCK_TIMEOUT="${AADS_MIGRATION_LOCK_TIMEOUT-5s}"' in text
    assert '${AADS_MIGRATION_LOCK_TIMEOUT:-' not in text


def test_validate_called_once_before_first_docker():
    code = [(i, line.strip()) for i, line in enumerate(_lines()) if not line.strip().startswith('#')]
    calls = [i for i, s in code if 'validate_lock_timeout' in s and s != 'validate_lock_timeout() {']
    dockers = [i for i, s in code if 'docker' in s]
    assert len(calls) == 1
    assert dockers != []
    assert calls[0] < dockers[0]
