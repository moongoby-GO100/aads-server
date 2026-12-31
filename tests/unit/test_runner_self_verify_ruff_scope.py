"""대상 없는 ruff 검증 명령은 저장소 전체가 아니라 이번 작업에서 바뀐 .py 만 검사한다."""
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / 'scripts/pipeline-runner.sh').read_text()
NAMES = ('is_verify_only_instruction', 'verify_only_count_detail', 'verify_only_no_changes_outcome',
         'verify_only_decide_no_changes', 'self_verify_extract', 'self_verify_classify',
         'self_verify_project_python', 'self_verify_rewrite_argv', 'self_verify_run_pytest',
         'self_verify_expand_argv', 'self_verify_pytest_targets', 'resolve_job_base_sha',
         'self_verify_related_tests', 'pre_review_self_verify', 'self_verify_completion_notice')
FUNCTIONS = '\n'.join(re.search(rf'^{name}\(\) \{{\n.*?^\}}', SOURCE, re.M | re.S).group() for name in NAMES)
STUBS = '''
record_runner_event() { echo "EVENT:$2:${9-}" >> "$EVENTS"; }
sql_escape() { printf "'%s'" "$1"; }
db_update() { :; }
_fail_job() { echo "FAIL:$3:$4" >> "$EVENTS"; }
'''
BARE = 'ruff check --select F821,F811'


class Repo:
    def __init__(self, tmp_path):
        self.dir = tmp_path / 'repo'
        self.dir.mkdir()
        self.events = tmp_path / 'events'
        self.calls = tmp_path / 'calls'
        self.lane = tmp_path / 'lane'
        self.bin = tmp_path / 'bin'
        self.bin.mkdir()
        ruff = self.bin / 'ruff'
        # 받은 인자를 그대로 남긴다. --select 값이 빠지면 실제 ruff 처럼 rc=2 로 끝난다.
        ruff.write_text('#!/bin/bash\nprintf "%s\\0" "$@" >> "$CALLS"\nprintf "\\n" >> "$CALLS"\n'
                        '[[ "${@: -1}" == --select ]] && exit 2\nexit "${RUFF_RC:-0}"\n')
        ruff.chmod(0o755)
        self.git('init', '-q', '-b', 'main')
        for name in ('old.py', 'gone.py', 'before.py', 'app/keep.py'):
            self.write(name, f'NAME = "{name}"\n' * 5)
        self.base = self.commit()

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.dir), '-c', 'user.name=t', '-c', 'user.email=t@example.test',
                               *args], check=True, capture_output=True, text=True).stdout.strip()

    def write(self, name, text='X = 1\n'):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self):
        self.git('add', '-A')
        self.git('commit', '-qm', 'c', '--allow-empty')
        return self.git('rev-parse', 'HEAD')

    def shell(self, body, instruction, base=None, **env):
        self.events.write_text('')
        self.calls.write_text('')
        result = subprocess.run(
            ['bash', '-euc', FUNCTIONS + '\n' + STUBS + '\n' + body], text=True, capture_output=True,
            env={**os.environ, 'PIPELINE_SELF_VERIFY_RELATED_MAX': '0', 'PATH': f'{self.bin}:{os.environ["PATH"]}',
                 'EVENTS': str(self.events), 'CALLS': str(self.calls), 'RUNNER_HEAVY_DIR': str(self.lane),
                 'DIR': str(self.dir), 'INST': instruction, 'BASE': self.base if base is None else base, **env})
        assert result.returncode == 0, result.stderr
        return result.stdout

    def verify(self, *lines, base=None, **env):
        return self.shell('rc=0; pre_review_self_verify job session "$DIR" "$INST" "$BASE" || rc=$?; '
                          'self_verify_completion_notice; echo; echo "RC:$rc BAD:$SELF_VERIFY_BAD"; '
                          'echo "$SELF_VERIFY_PREFIX"', '## 검증 명령\n' + '\n'.join(lines) + '\n', base, **env)

    def ruff_calls(self):
        return [line.split('\0')[:-1] for line in self.calls.read_text().split('\n') if line]


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


@pytest.mark.parametrize('line', [
    f'- {BARE} (바꾼 파일)', f'- {BARE} 변경한 파일', f'- `{BARE}`', BARE,
])
def test_missing_target_checks_only_changed_python_files(repo, line):
    repo.write('app/new.py')
    repo.write('app/keep.py', 'Y = 2\n')
    repo.write('docs/note.md')
    repo.write('web/page.ts')
    repo.git('rm', '-q', 'gone.py')
    repo.git('mv', 'before.py', 'app/after.py')
    repo.commit()
    repo.write('untracked.py')
    out = repo.verify(line)
    files = ['app/after.py', 'app/keep.py', 'app/new.py']
    assert repo.ruff_calls() == [['check', '--select', 'F821,F811', '--', *files]]
    assert out.splitlines()[:3] == [
        '✅ 러너 자체 검증 통과 (명령 1건)',
        f'ruff 범위: `{BARE}` 에 대상이 없어 바뀐 .py 3개만 검사 — ' + ', '.join(files),
        'RC:0 BAD:0',
    ]
    assert 'EVENT:self_verify_ruff_scoped:{"files":3}' in repo.events.read_text()


@pytest.mark.parametrize('options', [
    ['--select=F821,F811'], ['--no-cache', '--select', 'F821'], ['--output-format', 'concise', '--ignore', 'E501'],
    ['--config', 'ruff.toml'], ['-o', 'out.txt'], ['--select', 'F821', '--'],
])
def test_option_values_are_not_targets_and_names_stay_whole(repo, options):
    for name in ('app/a b.py', 'app/한글.py', '-dash.py'):
        repo.write(name)
    repo.commit()
    repo.verify('`' + ' '.join(['ruff', 'check', *options]) + '`')
    head = options if options[-1] == '--' else [*options, '--']
    assert repo.ruff_calls() == [['check', *head, '-dash.py', 'app/a b.py', 'app/한글.py']]


@pytest.mark.parametrize('target', [['.'], ['app'], ['app/keep.py', 'old.py'], ['--', '.']])
def test_explicit_targets_are_unchanged(repo, target):
    repo.write('app/new.py')
    repo.commit()
    out = repo.verify('`' + ' '.join([BARE, *target]) + '`')
    assert repo.ruff_calls() == [['check', '--select', 'F821,F811', *target]]
    assert 'ruff 범위' not in out


def test_missing_option_value_still_fails(repo):
    repo.write('app/new.py')
    repo.commit()
    out = repo.verify('- ruff check --select (바꾼 파일)')
    assert repo.ruff_calls() == [['check', '--select']]
    assert 'RC:1' in out and 'FAIL:self_verify_failed:ruff check --select rc=2' in repo.events.read_text()


def test_failure_names_original_command_and_files(repo):
    repo.write('app/new.py')
    repo.commit()
    out = repo.verify(f'`{BARE}`', RUFF_RC='1')
    assert 'RC:1' in out
    assert f'FAIL:self_verify_failed:{BARE} [바뀐 .py 1개만: app/new.py] rc=1' in repo.events.read_text()


@pytest.mark.parametrize(('change', 'base', 'reason'), [
    ('docs', None, '이번 작업에서 바뀐 .py 파일 없음'),
    ('delete', None, '이번 작업에서 바뀐 .py 파일 없음'),
    ('py', '', '시작 기준 커밋을 알 수 없음'),
    ('py', '0' * 40, '바뀐 파일 목록을 읽지 못함'),
])
def test_unknown_scope_is_not_run_and_not_a_pass(repo, change, base, reason):
    if change == 'delete':
        repo.git('rm', '-q', 'gone.py')
    else:
        repo.write('app/new.py' if change == 'py' else 'docs/note.md')
    repo.commit()
    out = repo.verify(f'`{BARE}`', base=base)
    assert repo.ruff_calls() == []
    assert out.splitlines()[:3] == [
        f'⚠️ 러너 자체 검증 미실행 — ruff 대상 없음({reason}). AI 검수 통과는 시험 통과가 아닙니다.',
        f'ruff 실행 안 함: `{BARE}` — {reason}',
        'RC:0 BAD:1',
    ]
    assert 'EVENT:self_verify_skipped_no_target' in repo.events.read_text()
    assert 'self_verify_pass' not in repo.events.read_text()


def test_skipped_ruff_keeps_other_results_partial(repo):
    repo.write('docs/note.md')
    repo.commit()
    out = repo.verify(f'`{BARE}`', '`ruff check app`')
    assert repo.ruff_calls() == [['check', 'app']]
    assert out.startswith('⚠️ 러너 자체 검증 일부만 실행 (통과 1건)\nruff 실행 안 함: ')


def test_long_file_list_is_shortened_only_in_the_notice(repo):
    for i in range(8):
        repo.write(f'app/f{i}.py')
    repo.commit()
    out = repo.verify(f'`{BARE}`')
    assert len(repo.ruff_calls()[0]) == 4 + 8
    assert '바뀐 .py 8개만 검사 — app/f0.py, app/f1.py, app/f2.py, app/f3.py, app/f4.py 외 3개' in out


def test_verify_only_without_changes_is_not_done(repo):
    out = repo.shell('verify_only_decide_no_changes "$INST" "$DIR"', f'VERIFY_ONLY: true\n\n## 검증 명령\n`{BARE}`\n')
    assert repo.ruff_calls() == []
    assert out.startswith('cancelled|no_changes|no_changes: verify_only_unverified|')


def test_runner_copies_match():
    assert (ROOT / 'scripts/pipeline-runner.sh.local').read_text() == SOURCE
