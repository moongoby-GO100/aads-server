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


@pytest.fixture
def related_repo(tmp_path):
    """앱 파일 하나가 바뀌어 러너가 관련 시험을 스스로 고르는 작업 폴더."""
    repo = tmp_path / "repo"
    files = {"app/foo.py": "VALUE = 1\n", "tests/unit/test_foo.py": "from app.foo import VALUE\n"}
    files.update({f"tests/unit/test_cmd_{i}.py": "" for i in range(5)})
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.test"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "base"],
                 ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        subprocess.run([*git, *args], check=True, capture_output=True)
    (repo / "app/foo.py").write_text("VALUE = 2\n")
    calls = tmp_path / "calls"
    python = tmp_path / "python"
    python.write_text('#!/bin/bash\necho "$*" >> "$CALLS"\n')
    python.chmod(0o755)

    def notice(commands, related="10", instruction=None):
        calls.write_text("")
        text = instruction or "## 검증 명령\n" + "".join(
            f"- `pytest -q tests/unit/test_cmd_{i}.py`\n" for i in range(commands))
        result = shell('pre_review_self_verify job session "$DIR" "$INST"; self_verify_completion_notice; '
                       'echo; echo "RAN:$SELF_VERIFY_RAN"; echo "$SELF_VERIFY_PREFIX"',
                       DIR=str(repo), INST=text, RUNNER_HEAVY_DIR=str(tmp_path / "lane"), CALLS=str(calls),
                       PIPELINE_SELF_VERIFY_PYTHON=str(python), PIPELINE_SELF_VERIFY_RELATED_MAX=related)
        assert result.returncode == 0, result.stderr
        first, ran, *prefix = result.stdout.splitlines()
        return first, ran, "\n".join(prefix), calls.read_text().splitlines()

    return notice


@pytest.mark.parametrize(("instruction", "reason"), [
    ("[검증]\npytest -q tests/unit/test_cmd_0.py", "지시서에 검증 절 없음"),
    ("## 검증 명령\n직접 확인한다", "검증 절에 실행할 수 있는 명령 없음"),
])
def test_related_tests_alone_are_not_reported_as_pass(related_repo, instruction, reason):
    text, ran, _, calls = related_repo(0, instruction=instruction)
    assert calls == ["-m pytest -q tests/unit/test_foo.py"]
    assert ran == "RAN:1"  # VERIFY_ONLY 판정이 쓰는 합계의 뜻은 그대로다.
    assert text == f"⚠️ 지시서 시험 미실행 — {reason}. 러너가 고른 관련 시험 1묶음만 통과했습니다."


def test_commands_and_related_tests_are_counted_separately(related_repo):
    text, ran, _, calls = related_repo(2)
    assert len(calls) == 3 and ran == "RAN:3"
    assert text == "✅ 러너 자체 검증 통과 (명령 2건, 관련 시험 1묶음)"


@pytest.mark.parametrize(("commands", "related", "expected", "omitted"), [
    (3, "0", "✅ 러너 자체 검증 통과 (명령 3건)", 0),
    (4, "0", "⚠️ 러너 자체 검증 일부만 실행 (통과 3건, 한도 3건을 넘은 명령 1건은 실행 안 함)", 1),
    (5, "10", "⚠️ 러너 자체 검증 일부만 실행 (통과 3건, 관련 시험 1묶음, 한도 3건을 넘은 명령 2건은 실행 안 함)", 2),
])
def test_commands_over_limit_are_reported(related_repo, commands, related, expected, omitted):
    text, _, prefix, calls = related_repo(commands, related)
    assert text == expected
    assert sum("test_cmd_" in call for call in calls) == 3
    assert ("명령 한도 3건 초과" in prefix) is bool(omitted)
    if omitted:
        assert f"{omitted}건 실행하지 않음" in prefix


def test_unavailable_command_with_related_pass_is_not_reported_as_pass(related_repo, tmp_path):
    script = tmp_path / "repo/scripts/run_unit_tests.sh"
    script.parent.mkdir()
    script.write_text("#!/bin/bash\nexit 2\n")
    text, *_ = related_repo(
        0, instruction="## 검증 명령\n- `bash scripts/run_unit_tests.sh tests/unit/test_cmd_0.py`")
    assert text == "⚠️ 지시서 시험 미실행 — 실행 환경 사유. 러너가 고른 관련 시험 1묶음만 통과했습니다."


def test_job_start_clears_previous_values():
    start = SOURCE.index('run_job() {')
    end = SOURCE.index('    # 작업 시작마다 산출물 폴더', start)
    start_body = SOURCE[start:end] + '\n}\n'
    result = shell(start_body + '''
SELF_VERIFY_PREFIX=old SELF_VERIFY_NOTICE=old SELF_VERIFY_RAN=4 SELF_VERIFY_BAD=1 SELF_VERIFY_UNSAFE=2 SELF_VERIFY_SKIP_REASON=old
SELF_VERIFY_CMD_RAN=3 SELF_VERIFY_RELATED_RAN=1 SELF_VERIFY_OMITTED=2
run_job id project instruction session 1
printf '%s|%s|%s|%s|%s|%s' "$SELF_VERIFY_PREFIX" "$SELF_VERIFY_NOTICE" "$SELF_VERIFY_RAN" "$SELF_VERIFY_BAD" "$SELF_VERIFY_UNSAFE" "$SELF_VERIFY_SKIP_REASON"
printf "|%s|%s|%s" "$SELF_VERIFY_CMD_RAN" "$SELF_VERIFY_RELATED_RAN" "$SELF_VERIFY_OMITTED"
''')
    assert result.returncode == 0, result.stderr
    assert result.stdout == '||0|0|0|실행 환경 사유|0|0|0'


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
