"""Codex guidance and no-change diagnosis for a read-only Git index."""
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = (ROOT / 'scripts/pipeline-runner.sh').read_text()


def function(name):
    start = SCRIPT.index(f'{name}() {{')
    return SCRIPT[start:SCRIPT.index('\n}\n', start) + 2]


def call(name, *args):
    result = subprocess.run(['bash', '-c', function(name) + '\n' + name + ' "$@"', '_', *args], text=True, capture_output=True, check=True)
    return result.stdout


@pytest.mark.parametrize('model', ['codex:gpt-5', 'codex:gpt-6'])
def test_notice(model):
    notice = call('runner_codex_git_notice', model)
    for text in ('git diff --binary <sha>^ <sha> | git apply', '최상위', 'git status --short', '중단하지 않는다', '-- <경로>', 'git show <sha>:<경로>', '직접 재작성을 금지', '커밋 객체',
                 '변경 파일이 0개면 성공이 아니라 실패', 'git apply --reverse --check', 'git diff --name-only <sha>^ <sha>'):
        assert text in notice


@pytest.mark.parametrize('model', ['claude-sonnet', 'antigravity:gemini', 'litellm:gemini'])
def test_other_models_have_no_notice(model):
    assert call('runner_codex_git_notice', model) == ''


def test_instruction_insertion():
    assert 'codex_git_notice=$(runner_codex_git_notice "$current_model")' in SCRIPT
    start = SCRIPT.index('        safe_instruction="[필수 규칙')
    end = SCRIPT.index('2. 다음 명령은 절대 실행하지 마세요:', start)
    section = SCRIPT[start:end]
    assert '${codex_git_notice:+${codex_git_notice}\n}' in section
    prefix = section.split('safe_instruction="', 1)[1]
    for model in ('claude-sonnet', 'antigravity:gemini', 'litellm:gemini'):
        actual = subprocess.run(['bash', '-c', 'codex_git_notice="$1"; printf "%s" "' + prefix + '"', '_', call('runner_codex_git_notice', model)], capture_output=True, text=True, check=True).stdout
        assert actual == prefix.split('${codex_git_notice:', 1)[0]


def git(repo, *args, input=None, env=None, check=True):
    return subprocess.run(['git', *args], cwd=repo, input=input, text=True, capture_output=True, env=env, check=check)


def test_patch_works_with_locked_index_including_new_file(tmp_path):
    git(tmp_path, 'init', '-q')
    env = {**os.environ, 'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com', 'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com'}
    old = git(tmp_path, 'hash-object', '-w', '--stdin', input='before\n').stdout.strip()
    changed = git(tmp_path, 'hash-object', '-w', '--stdin', input='after\n').stdout.strip()
    added = git(tmp_path, 'hash-object', '-w', '--stdin', input='new file\n').stdout.strip()
    base_tree = git(tmp_path, 'mktree', input=f'100644 blob {old}\ttracked.txt\n').stdout.strip()
    target_tree = git(tmp_path, 'mktree', input=f'100644 blob {added}\tnew.txt\n100644 blob {changed}\ttracked.txt\n').stdout.strip()
    base = git(tmp_path, 'commit-tree', base_tree, '-m', 'base', env=env).stdout.strip()
    target = git(tmp_path, 'commit-tree', target_tree, '-p', base, '-m', 'target', env=env).stdout.strip()
    git(tmp_path, 'update-ref', 'HEAD', base)
    git(tmp_path, 'read-tree', '-m', '-u', base)
    (tmp_path / '.git/index.lock').touch()
    blocked = git(tmp_path, 'cherry-pick', '--no-commit', target, check=False)
    assert blocked.returncode != 0 and 'index.lock' in blocked.stderr
    patch = git(tmp_path, 'diff', '--binary', target + '^', target).stdout
    # 하위 폴더에서는 rc=0 인데 적용되지 않는다. 안내문의 두 확인(변경 0개, 비교)이 이를 잡아야 한다.
    subdir = tmp_path / 'docs'
    subdir.mkdir()
    assert git(subdir, 'apply', input=patch).returncode == 0
    assert git(tmp_path, 'status', '--short', '-uall').stdout == ''
    assert git(tmp_path, 'apply', '--reverse', '--check', input=patch, check=False).returncode != 0
    git(tmp_path, 'apply', input=patch)
    assert git(tmp_path, 'apply', '--reverse', '--check', input=patch).returncode == 0
    changed_files = {line[3:] for line in git(tmp_path, 'status', '--short', '-uall').stdout.splitlines()}
    assert changed_files == set(git(tmp_path, 'diff', '--name-only', target + '^', target).stdout.split())
    assert (tmp_path / 'new.txt').read_text() == 'new file\n'
    assert (tmp_path / 'tracked.txt').read_text() == 'after\n'
    alt_env = {**os.environ, 'GIT_INDEX_FILE': str(tmp_path / 'alternate-index')}
    git(tmp_path, 'read-tree', base, env=alt_env)
    git(tmp_path, 'update-index', '--add', 'tracked.txt', 'new.txt', env=alt_env)
    assert git(tmp_path, 'diff', '--cached', '--binary', base, env=alt_env).stdout == patch


GIT_ERROR = "fatal: Unable to create '/repo/.git/worktrees/w/index.lock': Read-only file system\n"


@pytest.mark.parametrize(('model', 'output', 'error', 'existing', 'expected'), [
    ('codex:gpt', 'index.lock 생성 실패로 중단', 'exec\n' + GIT_ERROR, '', 'git_index_readonly'),
    ('codex:gpt', '.git 이 읽기 전용이라 중단', GIT_ERROR, '', 'git_index_readonly'),
    # 보고문에 단어만 있고 실제 git 오류가 없으면 붙이지 않는다.
    ('codex:gpt', 'index.lock: Read-only file system', '', '', ''),
    ('codex:gpt', 'index.lock 읽기 전용', '.git은 읽기 전용입니다. index.lock 오류로 실패합니다.\n', '', ''),
    # 소스나 시험 파일을 읽은 출력(줄 머리가 다름)은 근거가 아니다.
    ('codex:gpt', 'index.lock 읽기 전용', '+GIT_ERROR = ' + GIT_ERROR, '', ''),
    # 오류를 겪었어도 최종 보고의 이유가 다르면 정상적인 변경 없음이다.
    ('codex:gpt', '이미 main 에 반영되어 변경할 것이 없습니다', GIT_ERROR, '', ''),
    ('claude-sonnet', 'index.lock 읽기 전용', GIT_ERROR, '', ''),
    ('codex:gpt', 'index.lock 읽기 전용', GIT_ERROR, 'existing_reason', 'existing_reason'),
])
def test_no_changes_reason(tmp_path, model, output, error, existing, expected):
    output_file, err_file = tmp_path / 'output', tmp_path / 'err'
    output_file.write_text(output)
    err_file.write_text(error)
    assert call('runner_no_changes_reason', model, str(output_file), str(err_file), existing) == expected


def test_no_changes_reason_without_error_log(tmp_path):
    output_file = tmp_path / 'output'
    output_file.write_text('index.lock 읽기 전용')
    assert call('runner_no_changes_reason', 'codex:gpt', str(output_file), str(tmp_path / 'missing'), '') == ''


def test_reason_connected_only_to_cancelled_no_changes():
    start = SCRIPT.index('local no_change_reason="no_changes"')
    end = SCRIPT.index('record_runner_event "$job_id" "job_terminal" "cancelled" "no_changes"', start)
    section = SCRIPT[start:end]
    assert 'runner_no_changes_reason "$current_model" "$output_file" "$err_file" "$_vo_reason"' in section
    assert 'runner_no_changes_reason "$current_model" "$output_file" "$err_file" ""' in section
    assert 'verify_only_error_detail' in section


def test_runner_copies_match():
    assert (ROOT / 'scripts/pipeline-runner.sh').read_bytes() == (ROOT / 'scripts/pipeline-runner.sh.local').read_bytes()
