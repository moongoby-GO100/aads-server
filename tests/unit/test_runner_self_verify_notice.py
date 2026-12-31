"""완료 알림이 실제 러너 자체 검증 결과를 반영하는지 확인한다."""
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / 'scripts/pipeline-runner.sh').read_text()
NAMES = ('self_verify_extract', 'self_verify_classify', 'self_verify_project_python',
         'self_verify_rewrite_argv', 'self_verify_run_pytest', 'self_verify_expand_argv',
         'self_verify_pytest_targets', 'resolve_job_base_sha', 'self_verify_related_tests',
         'pre_review_self_verify', 'self_verify_completion_notice')
FUNCTIONS = '\n'.join(re.search(rf'^{name}\(\) \{{\n.*?^\}}', SOURCE, re.M | re.S).group()
                      for name in NAMES)
STUBS = '''
record_runner_event() { :; }
sql_escape() { printf "'%s'" "$1"; }
db_update() { :; }
_fail_job() { :; }
'''


def shell(body, **env):
    return subprocess.run(['bash', '-euc', FUNCTIONS + '\n' + STUBS + '\n' + body],
                          text=True, capture_output=True,
                          env={**os.environ, 'PIPELINE_SELF_VERIFY_RELATED_MAX': '0', **env})


@pytest.mark.parametrize(('instruction', 'switch', 'reason'), [
    ('설명', '1', '지시서에 검증 절 없음'),
    ('## 검증\n설명', '1', '검증 절에 실행할 수 있는 명령 없음'),
    ('NO_SELF_VERIFY', '1', '자체 검증 꺼짐'),
    ('## 검증\n설명', 'off', '자체 검증 꺼짐'),
])
def test_skipped_reasons(tmp_path, instruction, switch, reason):
    result = shell('pre_review_self_verify job session "$DIR" "$INST"; self_verify_completion_notice',
                   DIR=str(tmp_path), INST=instruction, PIPELINE_SELF_VERIFY=switch)
    assert result.returncode == 0, result.stderr
    assert result.stdout == f'⚠️ 러너 자체 검증 미실행 — {reason}. AI 검수 통과는 시험 통과가 아닙니다.'


@pytest.mark.parametrize(('mixed', 'expected'), [
    (False, '✅ 러너 자체 검증 통과 (명령 1건)'),
    (True, '⚠️ 러너 자체 검증 일부만 실행 (통과 1건)'),
])
def test_executed_commands(tmp_path, mixed, expected):
    (tmp_path / 'target').touch()
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    pytest_bin = bin_dir / 'pytest'
    pytest_bin.write_text('#!/bin/bash\nexit 0\n')
    pytest_bin.chmod(0o755)
    inst = '## 검증\npytest target\n' + ('pytest\n' if mixed else '')
    result = shell('pre_review_self_verify job session "$DIR" "$INST"; self_verify_completion_notice',
                   DIR=str(tmp_path), INST=inst, RUNNER_HEAVY_DIR=str(tmp_path / 'lane'),
                   PATH=f'{bin_dir}:{os.environ["PATH"]}')
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


def test_environment_unavailable(tmp_path):
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    (scripts / 'run_unit_tests.sh').write_text('#!/bin/bash\nexit 2\n')
    result = shell('pre_review_self_verify job session "$DIR" "$INST"; self_verify_completion_notice',
                   DIR=str(tmp_path), INST='## 검증\nbash scripts/run_unit_tests.sh tests/unit/example.py',
                   RUNNER_HEAVY_DIR=str(tmp_path / 'lane'))
    assert result.returncode == 0, result.stderr
    assert result.stdout == '⚠️ 러너 자체 검증 미실행 — 실행 환경 사유. AI 검수 통과는 시험 통과가 아닙니다.'


def test_job_start_clears_previous_values():
    start = SOURCE.index('run_job() {')
    end = SOURCE.index('    # 작업 시작마다 산출물 폴더', start)
    start_body = SOURCE[start:end] + '\n}\n'
    result = shell(start_body + '''
SELF_VERIFY_PREFIX=old SELF_VERIFY_NOTICE=old SELF_VERIFY_RAN=4 SELF_VERIFY_BAD=1 SELF_VERIFY_UNSAFE=2 SELF_VERIFY_SKIP_REASON=old
run_job id project instruction session 1
printf '%s|%s|%s|%s|%s|%s' "$SELF_VERIFY_PREFIX" "$SELF_VERIFY_NOTICE" "$SELF_VERIFY_RAN" "$SELF_VERIFY_BAD" "$SELF_VERIFY_UNSAFE" "$SELF_VERIFY_SKIP_REASON"
''')
    assert result.returncode == 0, result.stderr
    assert result.stdout == '||0|0|0|실행 환경 사유'


def test_completion_notification_contains_review_and_verification():
    start = SOURCE.index('    local review_badge=""')
    end = SOURCE.index('\n    log "  AWAITING_APPROVAL', start)
    section = SOURCE[start:end]
    result = shell('''
notify() {
    local review_verdict=APPROVE review_needs_retry=false review_flag_category='' review_score=0.846
    local session_id=s instruction=task approval_diff_stat=stat approval_deleted_symbols=none diff_summary=diff job_id=j
    SELF_VERIFY_RAN=0 SELF_VERIFY_BAD=1 SELF_VERIFY_SKIP_REASON='지시서에 검증 절 없음'
    post_to_chat() { printf '%s' "$2"; }
''' + section + '\n}\nnotify')
    assert result.returncode == 0, result.stderr
    assert '✅ AI 리뷰 통과 (score=0.846)\n⚠️ 러너 자체 검증 미실행 — 지시서에 검증 절 없음.' in result.stdout


def test_scripts_identical():
    assert (ROOT / 'scripts/pipeline-runner.sh').read_bytes() == (ROOT / 'scripts/pipeline-runner.sh.local').read_bytes()
