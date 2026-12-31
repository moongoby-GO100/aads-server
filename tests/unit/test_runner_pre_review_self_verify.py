"""러너 검수 전 게이트의 실제 셸 함수와 안전한 실행을 검증한다."""
import json
import os
import sys
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = (ROOT / 'scripts/pipeline-runner.sh').read_text()
NAMES = ('self_verify_extract', 'self_verify_classify', 'self_verify_project_python',
         'self_verify_rewrite_argv', 'self_verify_run_pytest', 'self_verify_expand_argv', 'self_verify_pytest_targets',
         'resolve_job_base_sha', 'self_verify_related_tests', 'pre_review_self_verify', 'pre_review_build_verify')


def function(source, name):
    return re.search(rf'^{name}\(\) \{{\n.*?^\}}', source, re.M | re.S).group()


FUNCTIONS = '\n'.join(function(SRC, name) for name in NAMES)
STUB = '''
record_runner_event() { echo "EVENT:$2:${9-}"; }
sql_escape() { printf "'%s'" "${1//\\'/\\'\\'}"; }
db_update() { echo "DB:$*"; }
_fail_job() { echo "FAIL:$3:$4"; }
'''


def with_section(instruction, raw=False):
    """새 계약: 사전 검증 명령은 '## 검증 명령' 절에서만 추출된다. 절 없는 기존 입력은 절로 감싼다."""
    if raw or re.search(r'^#{2,3}[ \t]*검증(?:[ \t]*명령)?(?:[ \t]*\(.*\))?[ \t]*$', instruction, re.M):
        return instruction
    return '## 검증 명령\n' + instruction


def run(body, instruction='', raw=False, **env):
    instruction = with_section(instruction, raw)
    return subprocess.run(['bash', '-euc', FUNCTIONS + '\n' + STUB + '\n' + body],
                          input=instruction, text=True, capture_output=True,
                          env={**os.environ, **env})


def test_extraction_order_limit_and_duplicates(tmp_path):
    (tmp_path / "a").touch()
    (tmp_path / "b").touch()
    result = run(f'self_verify_extract {tmp_path}', 'pytest a\n`pytest a`\n`ruff check .`\n'
                 'python3 -m pytest b\nnpm test\n')
    assert result.returncode == 0
    assert result.stdout.splitlines() == ['command\tpytest a', 'command\truff check .',
                                          'command\tpython3 -m pytest b',
                                          'omitted\t1']  # 한도 3건을 넘은 npm test


@pytest.mark.parametrize('command', ['pytest x; rm -rf /', 'pytest x && echo bad',
                                    'pytest x | cat', 'pytest > x', 'pytest $(id)',
                                    'python3 -c evil', 'npm run build'])
def test_unsafe_commands_not_selected(command):
    result = run('self_verify_extract .', f'`{command}`')
    assert result.stdout.startswith('skipped_unsafe\t')
    assert 'command\t' not in result.stdout


@pytest.mark.parametrize(('command', 'rc', 'expected'), [
    ('pytest x', 0, 'pass'), ('bash scripts/run_unit_tests.sh x', 2, 'unavailable'),
    ('scripts/run_unit_tests.sh x', 2, 'unavailable'), ('pytest x', 127, 'unavailable'),
    ('pytest x', 2, 'fail'), ('pytest x', 1, 'fail'), ('pytest x', 124, 'fail')])
def test_rc_table(command, rc, expected):
    result = run('self_verify_classify "$CMD" "$RC"', CMD=command, RC=str(rc))
    assert result.stdout == expected


def gate(tmp_path, instruction, raw=False, **env):
    instruction = with_section(instruction, raw)
    (tmp_path / 'target').touch(exist_ok=True)
    return run('pre_review_self_verify job session "$DIR" "$INST" "${BASE:-}"; '
               'printf "PREFIX:%s" "$SELF_VERIFY_PREFIX"',
               DIR=str(tmp_path), INST=instruction, RUNNER_HEAVY_DIR=str(tmp_path / 'lane'), **env)


def isolated_verify_path(tmp_path, module_rc=1):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    for name in ('bash', 'cat', 'flock', 'git', 'grep', 'mkdir', 'mktemp', 'rm', 'sed', 'tail', 'timeout', 'tr'):
        (bin_dir / name).symlink_to(shutil.which(name))
    python = bin_dir / 'python3'
    python.write_text(
        f'#!{sys.executable}\n'
        'import os, sys\n'
        'if sys.argv[1:3] == ["-m", "pytest"]:\n'
        '    with open("attempts", "ab") as calls:\n'
        '        calls.write(b"module\\0" + b"".join(os.fsencode(arg) + b"\\0" for arg in sys.argv[3:]))\n'
        f'    if {module_rc} == 1:\n'
        '        print(f"{sys.argv[0]}: No module named pytest", file=sys.stderr)\n'
        f'    sys.exit({module_rc})\n'
        'os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n'
    )
    python.chmod(0o755)
    return bin_dir


def test_no_commands(tmp_path):
    result = gate(tmp_path, '설명만 있음')
    assert result.returncode == 0
    assert 'self_verify_skipped_no_cmd' in result.stdout


@pytest.mark.parametrize('switch', ['0', 'false', 'off', 'no'])
def test_disabled(tmp_path, switch):
    result = gate(tmp_path, 'pytest broken', PIPELINE_SELF_VERIFY=switch)
    assert result.stdout == 'PREFIX:'


def test_instruction_opt_out(tmp_path):
    assert gate(tmp_path, 'NO_SELF_VERIFY\npytest broken').stdout == 'PREFIX:'


@pytest.mark.parametrize(('rc', 'event', 'success'), [(0, 'self_verify_pass', True),
                                                   (127, 'self_verify_unavailable', True),
                                                   (1, 'self_verify_failed', False)])
def test_execution_and_failure_gate(tmp_path, rc, event, success):
    bin_dir = isolated_verify_path(tmp_path)
    executable = bin_dir / 'pytest'
    executable.write_text(f'#!/bin/bash\npwd\necho test-output\nexit {rc}\n')
    executable.chmod(0o755)
    result = gate(tmp_path, 'pytest target', PATH=str(bin_dir))
    assert (result.returncode == 0) == success
    assert event in result.stdout
    if success:
        assert f'PREFIX:[Runner self-verify] pytest target rc={rc}' in result.stdout
    else:
        assert 'test-output' in result.stdout
        assert str(tmp_path) in result.stdout
        assert '[Runner self-verify]' in result.stdout


@pytest.mark.parametrize(('cli', 'module_rc', 'docker', 'wrapper_rc', 'calls', 'event', 'rc'), [
    ('ok', 0, True, 0, ['cli'], 'pass', 0),
    ('broken', 0, True, 0, ['module'], 'pass', 0),
    (None, 0, True, 0, ['module'], 'pass', 0),
    (None, 1, True, 0, ['module', 'wrapper'], 'pass', 0),
    (None, 1, True, 1, ['module', 'wrapper'], 'failed', 1),
    (None, 1, True, 2, ['module', 'wrapper'], 'unavailable', 2),
    (None, 1, False, 0, ['module'], 'unavailable', 127),
])
def test_pytest_executor_fallback(tmp_path, cli, module_rc, docker, wrapper_rc, calls, event, rc):
    bin_dir = isolated_verify_path(tmp_path, module_rc)
    if cli is not None:
        entry = bin_dir / 'pytest'
        entry.write_text(
            '#!/does-not-exist/runner-python\n' if cli == 'broken'
            else '#!/bin/bash\nprintf "%s\\0" cli "$@" >> attempts\n'
        )
        entry.chmod(0o755)
    if docker:
        daemon = bin_dir / 'docker'
        daemon.write_text('#!/bin/bash\nexit 0\n')
        daemon.chmod(0o755)
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    (scripts / 'run_unit_tests.sh').write_text(
        f'#!/bin/bash\nprintf "%s\\0" wrapper "$@" >> attempts\nexit {wrapper_rc}\n'
    )

    result = gate(tmp_path, 'pytest -k "one or two" "test file.py::test_one"', PATH=str(bin_dir))

    assert result.returncode == (1 if event == 'failed' else 0), result.stderr
    assert f'self_verify_{event}' in result.stdout
    assert f'rc={rc}' in result.stdout
    attempts = (tmp_path / 'attempts').read_bytes().decode().split('\0')[:-1]
    assert attempts == [part for call in calls for part in (call, '-k', 'one or two', 'test file.py::test_one')]
    if event == 'unavailable':
        assert "SET review_feedback='테스트 미실행" in result.stdout
        assert 'self_verify_pass' not in result.stdout
        assert 'self_verify_failed' not in result.stdout
    else:
        assert '테스트 미실행' not in result.stdout


def test_unsafe_is_not_executed(tmp_path):
    result = gate(tmp_path, '`pytest x; touch SENTINEL`')
    assert 'EVENT:skipped_unsafe' in result.stdout
    assert not (tmp_path / 'SENTINEL').exists()


def test_functions_synced_and_gate_precedes_review():
    import filecmp
    assert filecmp.cmp(ROOT / 'scripts/pipeline-runner.sh',
                       ROOT / 'scripts/pipeline-runner.sh.local', shallow=False)
    assert SRC.index('if ! pre_review_self_verify') < SRC.index("SET phase='ai_review'")


def test_real_timeout_blocks_review(tmp_path):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    executable = bin_dir / 'pytest'
    executable.write_text('#!/bin/bash\necho timeout-output\nsleep 3\n')
    executable.chmod(0o755)
    result = gate(tmp_path, 'pytest target', PATH=f'{bin_dir}:{os.environ["PATH"]}',
                  PIPELINE_SELF_VERIFY_TIMEOUT_SEC='1')
    assert result.returncode == 1
    assert 'self_verify_failed' in result.stdout
    assert 'rc=124' in result.stdout


def test_unit_script_unavailable_and_quoted_arguments(tmp_path):
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    (scripts / 'run_unit_tests.sh').write_text('#!/bin/bash\nprintf "arg=%s\\n" "$1"\nexit 2\n')
    (tmp_path / 'test with spaces').touch()
    result = gate(tmp_path, 'bash scripts/run_unit_tests.sh "test with spaces"')
    assert result.returncode == 0
    assert 'self_verify_unavailable' in result.stdout
    assert 'arg=test with spaces' in result.stdout


def test_failure_feedback_keeps_only_last_eighty_lines(tmp_path):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    executable = bin_dir / 'pytest'
    executable.write_text('#!/bin/bash\nfor i in {1..100}; do echo "output-$i-end"; done\nexit 1\n')
    executable.chmod(0o755)
    result = gate(tmp_path, 'pytest target', PATH=f'{bin_dir}:{os.environ["PATH"]}')
    assert result.returncode == 1
    assert 'output-20-end' not in result.stdout
    assert 'output-21-end' in result.stdout
    assert 'output-100-end' in result.stdout


def test_busy_lock_fails_open_and_reaches_review(tmp_path):
    (tmp_path / 'target').touch()
    import fcntl
    lane = tmp_path / 'lane'
    lane.mkdir()
    with (lane / 'slot-0').open('w') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        result = run('pre_review_self_verify job session "$DIR" "$INST"; '
                     'echo AI_REVIEW; printf "%s" "$SELF_VERIFY_PREFIX"',
                     DIR=str(tmp_path), INST='## 검증 명령\npytest target',
                     RUNNER_HEAVY_DIR=str(lane), PIPELINE_SELF_VERIFY_LOCK_WAIT_SEC='1',
                     PIPELINE_SELF_VERIFY_LOCK_BUDGET_SEC='1', PIPELINE_SELF_VERIFY_TIMEOUT_SEC='1')
    assert result.returncode == 0
    assert 'self_verify_lock_unavailable' in result.stdout
    assert 'self_verify_failed' not in result.stdout
    assert 'AI_REVIEW' in result.stdout
    assert 'NOT RUN: lock unavailable' in result.stdout


def test_lock_wait_is_outside_test_timeout(tmp_path):
    import fcntl
    import threading
    lane = tmp_path / 'lane'
    lane.mkdir()
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    executable = bin_dir / 'pytest'
    executable.write_text('#!/bin/bash\nsleep 0.4\n')
    executable.chmod(0o755)
    with (lane / 'slot-0').open('w') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        timer = threading.Timer(1.2, lambda: fcntl.flock(held, fcntl.LOCK_UN))
        timer.start()
        try:
            result = gate(tmp_path, 'pytest target',
                          PATH=f'{bin_dir}:{os.environ["PATH"]}',
                          PIPELINE_SELF_VERIFY_LOCK_WAIT_SEC='4',
                          PIPELINE_SELF_VERIFY_TIMEOUT_SEC='1')
        finally:
            timer.join()
    assert result.returncode == 0
    assert 'self_verify_pass' in result.stdout


def test_prose_noise_and_unsafe_aggregation(tmp_path):
    prose = '\n'.join(f'일반 설명 문장 {i}' for i in range(30))
    result = gate(tmp_path, prose)
    assert 'EVENT:skipped_unsafe' not in result.stdout
    result = gate(tmp_path, prose + '\n' + '\n'.join(
        f'`pytest x{i}; echo unsafe`' for i in range(5)))
    assert result.stdout.count('EVENT:skipped_unsafe') == 1
    assert '"count": 5' in result.stdout
    assert 'x2;' in result.stdout
    assert 'x3;' not in result.stdout


@pytest.mark.parametrize('status', ['skipped', 'disabled', 'unavailable'])
@pytest.mark.parametrize('diff_prefix', ['', 'diff truncated'])
def test_output_and_review_instruction_preserved(tmp_path, status, diff_prefix):
    (tmp_path / 'target').touch()
    # Execute the production gate and request construction, with transport/DB stubbed.
    start = SRC.index('            if ! pre_review_self_verify')
    end = SRC.index('            # 정확한 되돌리기(REVERT_OF)', start)
    section = SRC[start:end]
    bin_dir = isolated_verify_path(tmp_path)
    instruction = '## 검증\npytest target' if status == 'unavailable' else 'pytest target'
    # Only emulate the two production jq -n request constructors; no host jq needed.
    jq = bin_dir / 'jq'
    jq.write_text(f'#!{sys.executable}\n' + """
import json, sys
args = sys.argv[1:]
assert args.pop(0) == '-n'
values = {}
while args and args[0] == '--arg':
    _, key, value = args[:3]
    values[key] = value
    del args[:3]
body = dict(job_id=values['jid'], project=values['proj'], diff=values['diff'],
            instruction=values['inst'], files_changed=values['files'].split(','))
if 'rid' in values:
    body['request_id'] = values['rid']
print(json.dumps(body))
""")
    jq.chmod(0o755)
    result = run(r'''
review_fixture() {
output=$'원문 RESULT\n끝\n'
original="$output"
instruction="$INSTRUCTION"
job_id=job; session_id=session; worktree_dir="$DIR"; project=test; pre_exec_sha=""
parallel_group=''; git_diff=$'diff --git a/a b/a\n+addition'; review_diff_prefix="$DIFF_PREFIX"
get_job_status() { echo running; }
job_diff_changed_files() { echo a; }
# 검수 요청 직전의 소유권 재확인(a5349925): 방금 기록한 요청 ID 를 DB 가 그대로 돌려준다.
review_owner_epoch=1; review_owner_sql="AND runner_claim_epoch=1"
db_exec() { printf '%s' "$review_request_id"; }
log() { echo "LOG:$*" >&2; }
''' + section + r'''
[[ "$output" == "$original" ]]
printf 'BODY:%s\n' "$review_body"
}
review_fixture
''', DIR=str(tmp_path), RUNNER_HEAVY_DIR=str(tmp_path / 'lane'),
                 PATH=str(bin_dir), INSTRUCTION=instruction,
                 PIPELINE_SELF_VERIFY='0' if status == 'disabled' else '1', DIFF_PREFIX=diff_prefix)
    assert result.returncode == 0, result.stderr
    body = json.loads(result.stdout.split('BODY:', 1)[1])
    assert body['instruction'] == instruction
    expected = 'diff --git a/a b/a\n+addition'
    diff = body['diff']
    if diff_prefix:
        prefix, diff = diff.split('\n', 1)
        assert prefix == diff_prefix
    if status == 'disabled':
        assert diff.encode() == expected.encode()
    else:
        if status == 'unavailable':
            notice, diff = diff.split('\n', 1)
            assert notice.startswith('테스트 미실행')
        assert diff.startswith(expected)
        tail = diff[len(expected):]
        assert tail.startswith('\n\n[Runner self-verify]')
        assert not re.search(r'^[+-]', tail, re.M)
        assert all(line.startswith('[Runner self-verify]') for line in tail.splitlines() if line)
    assert '원문 RESULT' not in body['diff']
    assert 'output="${SELF_VERIFY_PREFIX}${output}"' not in SRC
    assert '--arg inst "$instruction"' in section


def test_failure_summary_includes_recall_skip_reason(tmp_path):
    (tmp_path / 'target').touch()
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    executable = bin_dir / 'pytest'
    executable.write_text('#!/bin/bash\nexit 1\n')
    executable.chmod(0o755)
    result = run('if pre_review_self_verify job session "$DIR" "$INST"; '
                 'then exit 9; fi; printf "SUMMARY:%s" "$SELF_VERIFY_PREFIX"',
                 DIR=str(tmp_path), INST='## 검증 명령\npytest target',
                 RUNNER_HEAVY_DIR=str(tmp_path / 'lane'),
                 PATH=f'{bin_dir}:{os.environ["PATH"]}')
    assert result.returncode == 0
    assert 'SUMMARY:[Runner self-verify]' in result.stdout
    assert '수정 재호출 생략' in result.stdout.split('SUMMARY:', 1)[1]


def test_flock_error_fails_open(tmp_path):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    executable = bin_dir / 'flock'
    executable.write_text('#!/bin/bash\nexit 42\n')
    executable.chmod(0o755)
    result = gate(tmp_path, 'pytest target', PATH=f'{bin_dir}:{os.environ["PATH"]}',
                  PIPELINE_SELF_VERIFY_LOCK_BUDGET_SEC='1')
    assert result.returncode == 0
    assert 'self_verify_lock_unavailable' in result.stdout
    assert 'self_verify_failed' not in result.stdout


def test_test_rc125_is_not_mistaken_for_lock_failure(tmp_path):
    (tmp_path / 'target').touch()
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    executable = bin_dir / 'pytest'
    executable.write_text('#!/bin/bash\nexit 125\n')
    executable.chmod(0o755)
    result = gate(tmp_path, 'pytest target', PATH=f'{bin_dir}:{os.environ["PATH"]}')
    assert result.returncode == 1
    assert 'self_verify_failed' in result.stdout
    assert 'self_verify_lock_unavailable' not in result.stdout


@pytest.mark.parametrize('bad_lane', [False, True])
def test_bad_directory_fails_open(tmp_path, bad_lane):
    (tmp_path / 'target').touch()
    lane = tmp_path / 'lane'
    if bad_lane:
        lane.write_text('not a directory')
    result = run('pre_review_self_verify job session "$DIR" "$INST"; echo AI_REVIEW',
                 DIR=str(tmp_path if bad_lane else tmp_path / 'missing'),
                 INST='## 검증 명령\npytest target',
                 RUNNER_HEAVY_DIR=str(lane))
    assert result.returncode == 0
    assert 'self_verify_skipped_bad_dir' in result.stdout
    assert 'self_verify_lock_unavailable' not in result.stdout
    assert 'self_verify_failed' not in result.stdout
    assert 'AI_REVIEW' in result.stdout


def _fake_venv(tmp_path, name='venv'):
    py = tmp_path / name / 'bin' / 'python'
    py.parent.mkdir(parents=True)
    py.write_text('#!/bin/sh\nexit 0\n')
    py.chmod(0o755)
    return py


def test_project_python_prefers_venv(tmp_path):
    py = _fake_venv(tmp_path)
    assert run(f'self_verify_project_python {tmp_path}').stdout == str(py)


def test_project_python_empty_without_venv(tmp_path):
    assert run(f'self_verify_project_python {tmp_path}').stdout == ''


def test_project_python_configured_interpreter_wins(tmp_path):
    _fake_venv(tmp_path)
    other = _fake_venv(tmp_path / 'o', 'x')
    out = run(f'self_verify_project_python {tmp_path}', PIPELINE_SELF_VERIFY_PYTHON=str(other))
    assert out.stdout == str(other)


def test_rewrite_argv_uses_venv_for_pytest_and_python(tmp_path):
    for argv, want in [('pytest tests/a.py', ['/v/python', '-m', 'pytest', 'tests/a.py']),
                       ('python3 -m pytest b', ['/v/python', '-m', 'pytest', 'b']),
                       ('bash scripts/run_unit_tests.sh x', ['bash', 'scripts/run_unit_tests.sh', 'x']),
                       ('ruff check .', ['ruff', 'check', '.'])]:
        out = run(f'self_verify_rewrite_argv /v/python {argv}').stdout
        assert out.split('\0')[:-1] == want


def test_rewrite_argv_unchanged_without_venv():
    out = run('self_verify_rewrite_argv "" pytest tests/a.py').stdout
    assert out.split('\0')[:-1] == ['pytest', 'tests/a.py']


def test_pre_review_self_verify_runs_with_venv_and_records_interpreter(tmp_path):
    py = tmp_path / 'venv' / 'bin' / 'python'
    py.parent.mkdir(parents=True)
    py.write_text('#!/bin/sh\necho "ARGS:$*"\nexit 0\n')
    py.chmod(0o755)
    (tmp_path / 'tests').mkdir()
    (tmp_path / 'tests/x.py').touch()
    heavy = tmp_path / 'lane'
    result = run(f'pre_review_self_verify j s {tmp_path} "$(cat)"; echo "SUMMARY:$SELF_VERIFY_PREFIX"',
                 '`pytest tests/x.py`\n', RUNNER_HEAVY_DIR=str(heavy))
    assert result.returncode == 0, result.stderr
    assert 'interpreter=%s' % py in result.stdout


def test_self_verify_expand_argv_unit(tmp_path):
    test_dir = tmp_path / 'tests' / 'a'
    test_dir.mkdir(parents=True)
    (test_dir / 'test_x1.py').write_text('# 1\n')
    (test_dir / 'test_x2.py').write_text('# 2\n')
    (tmp_path / 'a1.py').write_text('# a1\n')

    # 1. Matching glob expansion
    cmd1 = f'self_verify_expand_argv "{tmp_path}" "" pytest -q "tests/a/test_x*.py"'
    res1 = run(cmd1)
    assert res1.returncode == 0
    assert res1.stdout.split('\0')[:-1] == ['pytest', '-q', 'tests/a/test_x1.py', 'tests/a/test_x2.py']

    # 2. Option argument is not expanded
    cmd2 = f'self_verify_expand_argv "{tmp_path}" "" pytest -k "a*"'
    res2 = run(cmd2)
    assert res2.returncode == 0
    assert res2.stdout.split('\0')[:-1] == ['pytest', '-k', 'a*']

    # 3. Outside patterns not expanded
    cmd3 = f'self_verify_expand_argv "{tmp_path}" "" pytest -q "../test_*.py" "{tmp_path}/tests/a/*.py"'
    res3 = run(cmd3)
    assert res3.returncode == 0
    assert res3.stdout.split('\0')[:-1] == ['pytest', '-q', '../test_*.py', f'{tmp_path}/tests/a/*.py']

    # 4. Zero matches retains pattern
    cmd4 = f'self_verify_expand_argv "{tmp_path}" "" pytest -q "tests/a/test_missing_*.py"'
    res4 = run(cmd4)
    assert res4.returncode == 0
    assert res4.stdout.split('\0')[:-1] == ['pytest', '-q', 'tests/a/test_missing_*.py']


def test_glob_expansion_multiple_files_executes_rc0(tmp_path):
    test_dir = tmp_path / 'tests' / 'a'
    test_dir.mkdir(parents=True)
    (test_dir / 'test_x1.py').write_text('# test 1\n')
    (test_dir / 'test_x2.py').write_text('# test 2\n')
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    executable = bin_dir / 'pytest'
    executable.write_text('#!/bin/bash\nprintf "%s\\n" "$*" > executed_args\nexit 0\n')
    executable.chmod(0o755)

    result = gate(tmp_path, 'pytest -q tests/a/test_x*.py', PATH=f'{bin_dir}:{os.environ["PATH"]}')
    assert result.returncode == 0
    assert 'self_verify_pass' in result.stdout
    assert (tmp_path / 'executed_args').read_text().strip() == '-q tests/a/test_x1.py tests/a/test_x2.py'
    assert 'rc=0' in result.stdout
    assert 'glob 확장:' in result.stdout
    assert 'tests/a/test_x1.py tests/a/test_x2.py' in result.stdout
    assert 'EVENT:self_verify_glob_expanded:' in result.stdout


def test_glob_zero_matches_retains_pattern_and_reports_summary(tmp_path):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    executable = bin_dir / 'pytest'
    executable.write_text('#!/bin/bash\necho "ERROR: file or directory not found: $2" >&2\nexit 4\n')
    executable.chmod(0o755)

    # 1. Gate fails with rc=4 and reports fail fast with error feedback
    result = gate(tmp_path, '## 검증 명령\npytest -q tests/a/test_missing_*.py', PATH=f'{bin_dir}:{os.environ["PATH"]}')
    assert result.returncode == 1
    assert 'self_verify_failed' in result.stdout
    assert 'rc=4' in result.stdout
    assert 'glob 매치 0건: tests/a/test_missing_*.py' in result.stdout

    # 2. Verify SELF_VERIFY_PREFIX explicitly captures the zero match summary
    result_prefix = run('if pre_review_self_verify job session "$DIR" "$INST"; then exit 9; fi; '
                        'printf "PREFIX:%s" "$SELF_VERIFY_PREFIX"',
                        DIR=str(tmp_path), INST='## 검증 명령\npytest -q tests/a/test_missing_*.py',
                        RUNNER_HEAVY_DIR=str(tmp_path / 'lane'),
                        PATH=f'{bin_dir}:{os.environ["PATH"]}')
    assert result_prefix.returncode == 0
    assert 'rc=4' in result_prefix.stdout
    assert '[Runner self-verify] glob 매치 0건: tests/a/test_missing_*.py' in result_prefix.stdout


def test_glob_dotdot_and_absolute_patterns_not_expanded(tmp_path):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    executable = bin_dir / 'pytest'
    executable.write_text('#!/bin/bash\nprintf "%s\\n" "$*" > executed_args\nexit 0\n')
    executable.chmod(0o755)

    # .. pattern
    res1 = gate(tmp_path, '## 검증 명령\npytest -q ../test_*.py', PATH=f'{bin_dir}:{os.environ["PATH"]}')
    assert res1.returncode == 0
    assert (tmp_path / 'executed_args').read_text().strip() == '-q ../test_*.py'
    assert 'glob 확장' not in res1.stdout

    # absolute pattern
    abs_pattern = f'{tmp_path}/test_*.py'
    res2 = gate(tmp_path, f'## 검증 명령\npytest -q {abs_pattern}', PATH=f'{bin_dir}:{os.environ["PATH"]}')
    assert res2.returncode == 0
    assert (tmp_path / 'executed_args').read_text().strip() == f'-q {abs_pattern}'
    assert 'glob 확장' not in res2.stdout


def test_glob_option_argument_not_expanded(tmp_path):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    executable = bin_dir / 'pytest'
    executable.write_text('#!/bin/bash\nprintf "%s\\n" "$*" > executed_args\nexit 0\n')
    executable.chmod(0o755)
    # create matching files in tmp_path
    (tmp_path / 'a1.py').write_text('# a1\n')
    (tmp_path / 'a2.py').write_text('# a2\n')

    result = gate(tmp_path, "pytest -k 'a*' a1.py", PATH=f'{bin_dir}:{os.environ["PATH"]}')
    assert result.returncode == 0
    assert (tmp_path / 'executed_args').read_text().strip() == '-k a* a1.py'
    assert 'glob 확장' not in result.stdout
    assert 'glob 매치 0건' not in result.stdout


def test_prose_outside_section_is_ignored(tmp_path):
    result = run(f'self_verify_extract {tmp_path}', 'pytest PASS(출력 첨부), 개선 전후 1개월 처리 시간 실측표\n## 검증 명령\n', raw=True)
    assert result.stdout == ''
    result = run(f'self_verify_extract {tmp_path}', 'pytest PASS(출력 첨부), 개선 전후', raw=True)
    assert result.stdout == 'no_section\t\n'


@pytest.mark.parametrize('command', ['pytest', 'python3 -m pytest', 'python -m pytest -k expression'])
def test_no_target_skipped(tmp_path, command):
    result = run(f'self_verify_extract {tmp_path}', f'`{command}`')
    assert result.stdout.startswith('skipped_no_target\t')


@pytest.mark.parametrize('heading', ['검증 명령', '검증명령'])
def test_section_restricts_candidates(tmp_path, heading):
    (tmp_path / 'inside').touch()
    (tmp_path / 'outside').touch()
    instruction = f'`pytest outside`\n## {heading}\n`pytest inside`\n## 완료\npytest outside'
    assert run(f'self_verify_extract {tmp_path}', instruction).stdout.splitlines() == ['command\tpytest inside']


def test_missing_path_gate_proceeds_to_review(tmp_path):
    # 새 계약: 절 안 명령은 경로 존재 여부로 걸러내지 않는다(test_section_missing_file_fails 참조).
    result = gate(tmp_path, 'pytest missing', raw=True)
    assert result.returncode == 0
    assert 'EVENT:self_verify_skipped_no_section' in result.stdout
    assert 'self_verify_failed' not in result.stdout


def test_no_target_gate_proceeds_to_review(tmp_path):
    result = gate(tmp_path, '`pytest`')
    assert result.returncode == 0
    assert 'EVENT:self_verify_skipped_no_target' in result.stdout
    assert 'AI 검수 진행' in result.stdout


def test_node_id_and_python_module_and_legacy(tmp_path):
    (tmp_path / 'test_a.py').touch()
    for command in ('pytest test_a.py::test_one', 'python -m pytest test_a.py',
                    'python3 -m pytest -k name test_a.py'):
        result = run(f'self_verify_extract {tmp_path}', f'설명\n`{command}`')
        assert result.stdout.strip() == f'command\t{command}'


def test_section_missing_file_fails(tmp_path):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    executable = bin_dir / 'pytest'
    executable.write_text('#!/bin/bash\nexit 4\n')
    executable.chmod(0o755)
    result = gate(tmp_path, '## 검증 명령\npytest missing.py', PATH=f'{bin_dir}:{os.environ["PATH"]}')
    assert result.returncode == 1
    assert 'self_verify_failed' in result.stdout
    assert 'rc=4' in result.stdout
    assert 'skipped_missing_path' not in result.stdout


def test_tsc_uses_changed_project_directory(tmp_path):
    project = tmp_path / 'frontend'
    (project / 'src').mkdir(parents=True)
    (project / 'src/x.tsx').touch()
    (project / 'package.json').touch()
    (project / 'tsconfig.json').touch()
    compiler = project / 'node_modules/.bin/tsc'
    compiler.parent.mkdir(parents=True)
    compiler.write_text('#!/bin/sh\npwd > ran-in\n')
    compiler.chmod(0o755)
    result = run('actual_changed_files=frontend/src/x.tsx; '
                 'pre_review_self_verify job session "$DIR" "$INST"; printf "%s" "$SELF_VERIFY_PREFIX"',
                 DIR=str(tmp_path), INST='## 검증 명령\n`npx tsc --noEmit`',
                 RUNNER_HEAVY_DIR=str(tmp_path / 'lane'))
    assert result.returncode == 0, result.stderr
    assert (project / 'ran-in').read_text().strip() == str(project)
    assert 'cwd=frontend' in result.stdout
    assert 'self_verify_pass' in result.stdout


def test_tsc_without_compiler_is_unavailable(tmp_path):
    result = gate(tmp_path, '`npx tsc --noEmit`')
    assert result.returncode == 0
    assert 'self_verify_unavailable' in result.stdout
    assert 'self_verify_failed' not in result.stdout


@pytest.mark.parametrize('rc', [0, 1, 127])
def test_tsc_wrong_package_message_is_unavailable(rc):
    result = run('self_verify_classify "npx tsc --noEmit" "$RC" "$OUTPUT"',
                 RC=str(rc), OUTPUT='This is not the tsc command you are looking for')
    assert result.stdout == 'unavailable'


@pytest.mark.parametrize('command', [
    'scripts/run_unit_tests.sh', 'bash scripts/run_unit_tests.sh',
    'bash scripts/run_unit_tests.sh -q', 'pytest -q',
    'python3 -m pytest -k expression', 'python -m pytest',
])
@pytest.mark.parametrize('prefix', ['', '## 검증 명령\n'])
def test_bare_and_options_only_never_execute(tmp_path, command, prefix):
    result = run(f'self_verify_extract {tmp_path}', prefix + f'`{command}`')
    assert 'command\t' not in result.stdout
    assert 'skipped_no_target\t' in result.stdout


def test_isolated_mode_is_explicit_command_and_unavailable_blocks(tmp_path):
    command = 'bash scripts/run_unit_tests.sh --review-evidence-isolated'
    result = run(f'self_verify_extract {tmp_path}', command)
    assert result.stdout.strip() == 'command\t' + command
    assert run('self_verify_classify "$CMD" 2', CMD=command).stdout == 'fail'


def test_file_list_bare_wrapper_does_not_execute(tmp_path):
    result = run(f'self_verify_extract {tmp_path}',
                 '허용 변경 파일(실행 명령 아님):\n- `scripts/run_unit_tests.sh`\n')
    assert 'command\t' not in result.stdout


def test_isolated_wrapper_dispatch_before_lock_and_maps_unavailable(tmp_path):
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    (scripts / 'run_unit_tests.sh').write_text((ROOT / 'scripts/run_unit_tests.sh').read_text())
    (scripts / 'verify_review_evidence_isolated.sh').write_text(
        '#!/bin/bash\necho isolated-only\nexit 2\n')
    result = subprocess.run(['bash', str(scripts / 'run_unit_tests.sh'),
                             '--review-evidence-isolated'], capture_output=True, text=True)
    assert result.returncode == 1  # old host runner must fail closed too
    assert result.stdout.strip() == 'isolated-only'
    result = subprocess.run(['bash', str(scripts / 'run_unit_tests.sh'),
                             '--review-evidence-isolated', 'tests/unit'], capture_output=True, text=True)
    assert result.returncode == 2
    assert 'isolated-only' not in result.stdout


# --- '## 검증 명령' 절 전용 추출 계약 ---
def test_section_only_ignores_backticks_outside(tmp_path):
    (tmp_path / 'a').touch()
    inst = '`pytest outside`\n## 검증 명령\n`pytest a`\n'
    result = run(f'self_verify_extract {tmp_path}', inst)
    assert result.stdout.splitlines() == ['command\tpytest a']


def test_no_section_prints_only_no_section(tmp_path):
    result = run(f'self_verify_extract {tmp_path}', '`pytest a`\npytest b\n', raw=True)
    assert result.stdout == 'no_section\t\n'
    assert 'command\t' not in result.stdout


def test_rework_and_background_lines_ignored_inside_section(tmp_path):
    inst = ('## 검증 명령\nREWORK_OF: `pytest old`\nRESUBMIT_OF: `pytest old2`\n'
            'AUTO_REWORK_OF: `pytest x`\nRETRY_OF_LINK: `pytest y`\n배경 `pytest z`\n`pytest ok`\n')
    result = run(f'self_verify_extract {tmp_path}', inst)
    assert result.stdout.splitlines() == ['command\tpytest ok']


def test_section_ends_at_next_heading(tmp_path):
    inst = '### 검증 명령\n`pytest in`\n## 완료 기준\n`pytest after`\n## 검증 명령\n`pytest again`\n'
    result = run(f'self_verify_extract {tmp_path}', inst)
    assert result.stdout.splitlines() == ['command\tpytest in', 'command\tpytest again']


def test_pre_review_no_section_returns_zero_with_warning(tmp_path):
    result = gate(tmp_path, '`pytest target`', raw=True)
    assert result.returncode == 0
    assert 'self_verify_skipped_no_section' in result.stdout
    assert "PREFIX:[Runner self-verify] skipped: 지시서에 '## 검증 명령' 또는 '## 검증' 절 없음 — AI 검수 진행" in result.stdout


def test_section_keeps_unsafe_and_limit(tmp_path):
    for n in 'abcd':
        (tmp_path / n).touch()
    inst = '## 검증 명령\n`pytest a; rm -rf /`\n`pytest a`\n`pytest b`\n`pytest c`\n`pytest d`\n'
    result = run(f'self_verify_extract {tmp_path}', inst)
    lines = result.stdout.splitlines()
    assert lines[0].startswith('skipped_unsafe\t')
    assert [l for l in lines if l.startswith('command\t')] == ['command\tpytest a', 'command\tpytest b', 'command\tpytest c']


# --- 절 제목 확장: '## 검증', '### 검증', '## 검증 (설명)' ---
@pytest.mark.parametrize('heading', ['## 검증', '### 검증', '## 검증 (결과·종료코드를 RESULT 에 그대로 적는다)', '## 검증 명령'])
def test_heading_variants_recognized(tmp_path, heading):
    inst = f'{heading}\n- `bash scripts/run_unit_tests.sh tests/unit/x.py`\n'
    result = run(f'self_verify_extract {tmp_path}', inst, raw=True)
    assert result.stdout.splitlines() == ['command\tbash scripts/run_unit_tests.sh tests/unit/x.py']


@pytest.mark.parametrize('heading', ['## 검증 기준', '## 검증기준', '## 검증 결과'])
def test_other_words_after_verify_not_section(tmp_path, heading):
    inst = f'{heading}\n`pytest tests/unit/x.py`\n'
    result = run(f'self_verify_extract {tmp_path}', inst, raw=True)
    assert result.stdout == 'no_section\t\n'


def test_busy_lock_respects_total_budget_and_records_attempts(tmp_path):
    import fcntl
    import time
    (tmp_path / 'target').touch()
    lane = tmp_path / 'lane'
    lane.mkdir()
    with (lane / 'slot-0').open('w') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        t0 = time.monotonic()
        result = run('pre_review_self_verify job session "$DIR" "$INST"; printf "%s" "$SELF_VERIFY_PREFIX"',
                     DIR=str(tmp_path), INST='## 검증 명령\npytest target', RUNNER_HEAVY_DIR=str(lane),
                     PIPELINE_SELF_VERIFY_LOCK_WAIT_SEC='30', PIPELINE_SELF_VERIFY_LOCK_BUDGET_SEC='2')
        elapsed = time.monotonic() - t0
    assert result.returncode == 0
    assert elapsed < 6
    assert 'NOT RUN: lock unavailable after' in result.stdout
    assert '작업자 결함 아님' in result.stdout
    m = re.search(r'EVENT:self_verify_lock_unavailable:(\{.*\})', result.stdout)
    assert m and json.loads(m.group(1))['attempts'] >= 1


def test_lock_released_within_budget_runs_verification(tmp_path):
    import fcntl
    import threading
    lane = tmp_path / 'lane'
    lane.mkdir()
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    executable = bin_dir / 'pytest'
    executable.write_text('#!/bin/bash\nexit 0\n')
    executable.chmod(0o755)
    with (lane / 'slot-0').open('w') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        timer = threading.Timer(1.0, lambda: fcntl.flock(held, fcntl.LOCK_UN))
        timer.start()
        try:
            result = gate(tmp_path, 'pytest target', PATH=f'{bin_dir}:{os.environ["PATH"]}',
                          PIPELINE_SELF_VERIFY_LOCK_WAIT_SEC='1', PIPELINE_SELF_VERIFY_LOCK_BUDGET_SEC='10')
        finally:
            timer.join()
    assert 'self_verify_pass' in result.stdout
    assert 'lock_unavailable' not in result.stdout


@pytest.mark.parametrize('line', ['- bash scripts/run_unit_tests.sh t', '1. pytest t', '2) pytest t', '* pytest t'])
def test_list_style_commands_extracted(tmp_path, line):
    (tmp_path / 't').touch()
    result = run(f'self_verify_extract {tmp_path}', f'## 검증 명령\n{line}\n', raw=True)
    assert result.stdout.startswith('command\t')


def test_zero_lock_budget_attempts_once(tmp_path):
    import fcntl
    lane = tmp_path / 'lane'
    lane.mkdir()
    (tmp_path / 'target').touch()
    with (lane / 'slot-0').open('w') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        result = run('pre_review_self_verify job session "$DIR" "$INST"; printf "%s" "$SELF_VERIFY_PREFIX"',
                     DIR=str(tmp_path), INST='## 검증 명령\npytest target', RUNNER_HEAVY_DIR=str(lane),
                     PIPELINE_SELF_VERIFY_LOCK_WAIT_SEC='30', PIPELINE_SELF_VERIFY_LOCK_BUDGET_SEC='0')
    match = re.search(r'EVENT:self_verify_lock_unavailable:(\{.*\})', result.stdout)
    assert match and json.loads(match.group(1))['attempts'] == 1
    assert 'NOT RUN: lock unavailable after' in result.stdout


def test_list_style_unsafe_command_is_not_executed(tmp_path):
    result = run(f'self_verify_extract {tmp_path}',
                 '## 검증 명령\n- pytest target; touch unsafe\n', raw=True)
    assert not result.stdout.startswith('command\t')


@pytest.mark.parametrize('script_name', ['pipeline-runner.sh', 'pipeline-runner.sh.local'])
@pytest.mark.parametrize('padding', [2000, 20000])
def test_review_request_escaping_budget_preserves_result_tail(tmp_path, script_name, padding):
    import json

    secret = 'low' + '-value-' * 3
    raw = ('RESULT HEAD\nPASSWORD=' + secret + '\n' + '\x01' * padding
           + '\nPASSWORD=' + secret + '\nRESULT TAIL: verification complete')
    output = tmp_path / 'worker-output.txt'
    output.write_text(raw)
    result = subprocess.run(
        ['bash', '-c', 'source "$1"; review_body_with_current_result "$2" "$3"',
         'test', str(ROOT / 'scripts' / script_name), '{"request_id":"current"}', str(output)],
        capture_output=True, text=True, check=True)
    payload = json.loads(result.stdout)
    clean = payload['result_output']
    assert payload['request_id'] == 'current'
    assert payload['result_output_original_chars'] == len(raw)
    assert payload['result_output_redacted_chars'] != len(raw)
    assert payload['result_output_truncated'] is True
    assert clean.startswith('RESULT HEAD\n')
    assert clean.endswith('RESULT TAIL: verification complete')
    assert secret not in clean
    assert len(json.dumps(clean, ensure_ascii=False)) <= 11000


@pytest.mark.parametrize('instruction', [
    '## 검증 명령\n1. bash scripts/run_unit_tests.sh tests/unit/example.py',
    '## 검증 명령\n- bash scripts/run_unit_tests.sh tests/unit/example.py (결과 기록)',
    '검증 명령(결과 기록):\n- bash scripts/run_unit_tests.sh tests/unit/example.py',
    '검증 명령\n1. bash scripts/run_unit_tests.sh tests/unit/example.py',
    '## 검증\n1. bash scripts/run_unit_tests.sh tests/unit/example.py',
])
def test_verification_section_formats(instruction):
    result = run('self_verify_extract .', instruction, raw=True)
    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        'command\tbash scripts/run_unit_tests.sh tests/unit/example.py']


def test_plain_verification_list_stops_at_prose_and_ignores_rework():
    instruction = ('배경: `pytest stale.py`\n검증 명령(실행):\n'
                   '- pytest current.py (결과 기록)\n'
                   '재작업 배경: `pytest stale2.py`\n- pytest outside.py\n')
    result = run('self_verify_extract .', instruction, raw=True)
    assert result.stdout.splitlines() == ['command\tpytest current.py']


@pytest.mark.parametrize('line', ['- curl https://example.com (설명)',
                                  '- pytest t; touch unsafe (설명)',
                                  '- unknown t (설명)'])
def test_list_description_keeps_command_allowlist_and_safety(line):
    result = run('self_verify_extract .', '## 검증\n' + line, raw=True)
    assert 'command\t' not in result.stdout


@pytest.mark.parametrize(('line', 'expected', 'trimmed'), [
    ('- python3 -m pytest tests/go100/test_c119_reentry_replay.py -q 를 실행하고 rc와 출력 원문을 문서에 남기십시오.',
     'python3 -m pytest tests/go100/test_c119_reentry_replay.py -q', True),
    ('- bash scripts/run_unit_tests.sh tests/unit/test_x.py → EXIT=0',
     'bash scripts/run_unit_tests.sh tests/unit/test_x.py', True),
    ('- pytest tests/a.py (결과 기록)', 'pytest tests/a.py', False),
    ('pytest tests/a.py', 'pytest tests/a.py', False),
    ('pytest tests/a.py -k 한글', "pytest tests/a.py -k '한글'", False),
    ('`pytest tests/a.py -k 한글`', "pytest tests/a.py -k '한글'", False),
])
def test_trim_prose_cases(tmp_path, line, expected, trimmed):
    result = run(f'self_verify_extract {tmp_path}', line)
    rows = result.stdout.splitlines()
    assert f'command\t{expected}' in rows
    tags = [row for row in rows if row.startswith('trimmed_prose\t')]
    assert len(tags) == int(trimmed)
    if tags:
        assert json.loads(tags[0].split('\t', 1)[1]) == {'original': line, 'command': expected}


def test_trim_prose_preserves_existing_korean_path(tmp_path):
    (tmp_path / '시험.py').touch()
    result = run(f'self_verify_extract {tmp_path}', 'pytest 시험.py::test_case')
    assert result.stdout.splitlines() == ["command\tpytest '시험.py::test_case'"]


def test_trim_prose_records_event_without_unsafe(tmp_path):
    result = gate(tmp_path, '- pytest target 를 실행')
    assert 'EVENT:trimmed_prose:' in result.stdout
    assert 'self_verify_skipped_unsafe' not in result.stdout


def test_prose_only_list_emits_no_rows(tmp_path):
    result = run(f'self_verify_extract {tmp_path}', '- 설명')
    assert result.stdout.splitlines() == []


def test_prose_before_backticked_command_emits_only_command(tmp_path):
    result = run(f'self_verify_extract {tmp_path}', '설명\n`pytest tests/a.py`')
    rows = result.stdout.splitlines()
    assert rows == ['command\tpytest tests/a.py']
    assert sum(row.startswith('trimmed_prose\t') for row in rows) == 0


def test_node_preparation_unavailable_does_not_fail_job(tmp_path):
    (tmp_path / 'package.json').write_text('{}')
    (tmp_path / 'package-lock.json').write_text('{}')
    helper = tmp_path / 'helper.py'
    helper.write_text('import sys\nopen(sys.argv[5], "w").write("가짜 준비 실패")\n')
    path = fake_base_git(tmp_path, '{"name":"aads-dashboard"}')
    result = gate(tmp_path, 'npx vitest run', RUNNER_BUILD_VERIFY_PY=str(helper), PATH=path, BASE='base')
    assert result.returncode == 0
    assert 'self_verify_unavailable' in result.stdout
    assert 'node_modules 준비 불가: 가짜 준비 실패(러너 환경 사유 — 작업자 결함 아님)' in result.stdout
    assert 'self_verify_failed' not in result.stdout


def fake_base_git(tmp_path, content, fail=False):
    bin_dir = tmp_path / 'fake-bin'
    bin_dir.mkdir()
    git = bin_dir / 'git'
    git.write_text('#!' + sys.executable + '\nimport sys\n'
                   + ('sys.exit(1)\n' if fail else f'print({content!r})\n'))
    git.chmod(0o755)
    return f'{bin_dir}:{os.environ["PATH"]}'


@pytest.mark.parametrize(('base_content', 'fail', 'current_name', 'called'), [
    ('{"name":"aads-dashboard"}', False, 'go100-frontend', True),
    ('{"name":"go100-frontend"}', False, 'aads-dashboard', False),
    ('{}', False, 'aads-dashboard', False),
    ('{"name":"aads-dashboard"}', True, 'aads-dashboard', False),
])
@pytest.mark.parametrize('command', ['npx tsc --noEmit', 'npx vitest run'])
def test_node_preparation_only_for_base_dashboard(tmp_path, base_content, fail, current_name, called, command):
    (tmp_path / 'package.json').write_text(json.dumps({'name': current_name}))
    (tmp_path / 'package-lock.json').write_text('{}')
    helper = tmp_path / 'helper.py'
    marker = tmp_path / 'helper-called'
    helper.write_text('import pathlib, sys\npathlib.Path(sys.argv[5]).write_text("helper called")\n'
                      + f'pathlib.Path({str(marker)!r}).touch()\n')
    path = fake_base_git(tmp_path, base_content, fail)
    npx = tmp_path / 'fake-bin' / 'npx'
    npx.write_text('#!/bin/sh\nexit 1\n')
    npx.chmod(0o755)
    cache = tmp_path / 'cache'
    result = gate(tmp_path, command, RUNNER_BUILD_VERIFY_PY=str(helper), PATH=path,
                  BASE='base', PIPELINE_SELF_VERIFY_NODE_MODULES_CACHE=str(cache))
    assert result.returncode == (1 if not called and 'vitest' in command else 0), result.stderr
    assert marker.exists() == called
    assert not cache.exists()
    if called:
        assert 'node_modules 준비 불가: helper called' in result.stdout
    elif 'tsc' in command:
        assert 'self_verify_unavailable' in result.stdout
        assert 'self_verify_failed' not in result.stdout
    else:
        assert 'self_verify_failed' in result.stdout
        assert 'node_modules 준비 불가' not in result.stdout


def test_node_preparation_without_base_uses_existing_path(tmp_path):
    (tmp_path / 'package.json').write_text('{"name":"aads-dashboard"}')
    (tmp_path / 'package-lock.json').write_text('{}')
    helper = tmp_path / 'helper.py'
    marker = tmp_path / 'helper-called'
    helper.write_text(f'from pathlib import Path\nPath({str(marker)!r}).touch()\n')
    path = fake_base_git(tmp_path, '{}', fail=True)
    result = gate(tmp_path, 'npx tsc --noEmit', RUNNER_BUILD_VERIFY_PY=str(helper), PATH=path)
    assert result.returncode == 0
    assert 'self_verify_unavailable' in result.stdout
    assert not marker.exists()


def test_existing_node_modules_keeps_actual_import_failure(tmp_path):
    (tmp_path / 'package.json').write_text('{}')
    (tmp_path / 'package-lock.json').write_text('{}')
    (tmp_path / 'node_modules').mkdir()
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    npx = bin_dir / 'npx'
    npx.write_text('#!/bin/sh\necho ERR_MODULE_NOT_FOUND\nexit 1\n')
    npx.chmod(0o755)
    result = gate(tmp_path, 'npx vitest run', PATH=f'{bin_dir}:{os.environ["PATH"]}')
    assert 'self_verify_failed' in result.stdout
    assert (tmp_path / 'node_modules').is_dir()
