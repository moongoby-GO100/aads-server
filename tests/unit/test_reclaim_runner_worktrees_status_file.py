"""Status fallback with isolated registered Git metadata and read-only Git probes.

No add/commit/worktree commands are executed: fixtures use Git plumbing and
write linked-worktree registration directly. Git validates the actual registration.
"""
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/reclaim_runner_worktrees.sh'


def git(repo, *args, data=None):
    return subprocess.check_output(['git', '-C', str(repo), *args], input=data, text=True).strip()


@pytest.fixture
def sandbox(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    tree = git(repo, 'mktree', data='')
    sha = git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
              'commit-tree', tree, data='fixture\n')
    git(repo, 'update-ref', 'refs/heads/master', sha)
    git(repo, 'update-ref', 'refs/remotes/origin/main', sha)
    paths = []
    for name in ('done', 'error', 'running'):
        path = tmp_path / f'aads-wt-runner-{name}'
        path.mkdir()
        meta = repo / '.git/worktrees' / name
        meta.mkdir(parents=True)
        (meta / 'commondir').write_text('../..\n')
        (meta / 'HEAD').write_text(sha + '\n')
        (meta / 'gitdir').write_text(str(path / '.git') + '\n')
        (path / '.git').write_text(f'gitdir: {meta}\n')
        paths.append(path)
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    for name in ('python3', 'mktemp', 'rm', 'sed', 'tail', 'date', 'find', 'timeout', 'du', 'awk', 'stat', 'grep', 'flock'):
        (bin_dir / name).symlink_to(shutil.which(name))
    # Forward to real Git, including the registration listing.
    (bin_dir / 'git').write_text('#!/bin/sh\nexec ' + shutil.which('git') + ' "$@"\n')
    (bin_dir / 'cat').symlink_to(shutil.which('cat'))
    for name in ('docker', 'psql', 'lsof'):
        (bin_dir / name).write_text('#!/bin/sh\nexit 1\n')
    for p in bin_dir.iterdir():
        if not p.is_symlink():
            p.chmod(0o755)
    status = tmp_path / 'statuses'
    status.write_text('runner-done|done\nrunner-error|error\nrunner-running|running\n')
    env = os.environ | {
        'PATH': str(bin_dir), 'RUNNER_WT_REPO': str(repo),
        'RUNNER_WT_GLOB': str(tmp_path / 'aads-wt-runner-*'),
        'RUNNER_WT_STATUS_FILE': str(status), 'RUNNER_WT_MAX_KEEP': '0',
        'RUNNER_WT_ENV_FILE': str(tmp_path / 'absent'),
        'RUNNER_TEMP_PG_REAP': '0', 'DRY_RUN': '1',
        'RUNNER_WT_RETRY_DIR': str(tmp_path / 'retry'),
        'RUNNER_WT_LOCK_FILE': str(tmp_path / 'reclaim.lock'),
        'RECLAIM_V2_ENABLE_FILE': str(bin_dir / 'psql'),
    }
    return paths, status, env, bin_dir


def run(sandbox, recent=False, now=None, **updates):
    """now 를 주면 파일 mtime 을 그 고정 epoch 기준으로 만든다(스크립트 date 스텁과 같은 값을 넘겨야 한다)."""
    base = time.time() if now is None else now
    paths, _, env, _ = sandbox
    for i, path in enumerate(paths):
        stamp = base - (600 if recent else 30 * 3600) - i * 60
        os.utime(path / '.git', (stamp, stamp))
        os.utime(path, (stamp, stamp))
    result = subprocess.run(['/bin/bash', str(SCRIPT)], env=env | updates,
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert all(p.exists() for p in paths)
    return result


def test_fallback_terminal_candidates(sandbox):
    """상태 파일은 완료 시각이 없다 — 실패(error)는 mtime 이 30h 여도 후보가 될 수 없다."""
    result = run(sandbox)
    assert 'status_source=file' in result.stdout
    assert 'DRY_RUN candidate=' not in result.stdout
    assert 'reclaimed=0' in result.stdout
    assert 'preserved (completed within retention or unknown)' in result.stdout


@pytest.mark.parametrize('cap', ['0', '1'])
@pytest.mark.parametrize('recent', [False, True])
@pytest.mark.parametrize('status', ['error', 'cancelled', 'failed', 'rejected_done'])
def test_file_source_unknown_completion_always_preserved(sandbox, status, recent, cap):
    """회귀(reclaim.status_file_unknown_completion_bypass): 시간 불명은 파일 출처에서도 보존."""
    paths, statusfile, _, _ = sandbox
    statusfile.write_text(f'runner-done|done\nrunner-error|{status}\nrunner-running|running\n')
    result = run(sandbox, recent=recent, RUNNER_WT_MAX_KEEP=cap)
    assert 'status_source=file' in result.stdout
    assert 'DRY_RUN candidate=' not in result.stdout
    assert 'reclaimed=0' in result.stdout
    assert 'unknown_completion_failure_candidate' not in result.stdout + result.stderr


@pytest.mark.parametrize('kind', ['missing', 'empty', 'stale', 'invalid'])
def test_unusable_snapshot_preserves_all(sandbox, kind):
    _, status, _, _ = sandbox
    if kind == 'missing':
        status.unlink()
    elif kind == 'stale':
        stamp = time.time() - 121 * 60
        os.utime(status, (stamp, stamp))
    else:
        status.write_text('broken\nrunner-done|done|extra\n' if kind == 'invalid' else '')
    result = run(sandbox)
    assert 'DRY_RUN candidate=' not in result.stdout
    assert 'reclaimed=0' in result.stdout
    assert 'status_source=none' in result.stdout
    if kind == 'invalid':
        assert 'invalid rows=2' in result.stderr


def test_cap_uses_snapshot(sandbox):
    result = run(sandbox, recent=True, RUNNER_WT_MAX_KEEP='1')
    assert 'DRY_RUN candidate=' not in result.stdout
    assert 'over_cap=1' not in result.stdout
    assert f'DRY_RUN candidate={sandbox[0][2]}' not in result.stdout


def test_mixed_rows_and_database_priority(sandbox):
    sandbox[1].write_text('bad\nrunner-done|done\n')
    result = run(sandbox)
    assert 'invalid rows=1' in result.stderr
    assert f'DRY_RUN candidate={sandbox[0][0]}' not in result.stdout
    psql = sandbox[3] / 'psql'
    psql.write_text("#!/bin/sh\nprintf 'runner-done|running\\n'\n")
    result = run(sandbox)
    assert 'status_source=db' in result.stdout
    assert 'DRY_RUN candidate=' not in result.stdout


@pytest.mark.parametrize('failure', ['', 'query', 'scp', 'mv', 'invalid'])
def test_export_atomic_publish(tmp_path, failure):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    remote = tmp_path / 'remote.txt'
    remote.write_text('old\n')
    snapshot = tmp_path / 'uploaded'
    calls = tmp_path / 'calls'
    for name in ('mktemp', 'rm', 'awk', 'timeout'):
        (bin_dir / name).symlink_to(shutil.which(name))
    scripts = {
        'psql': 'exit 1' if failure == 'query' else (
            "printf 'invalid\\n'" if failure == 'invalid' else "printf 'runner-one|done\\n'"),
        'scp': 'exit 1' if failure == 'scp' else f'cp "$5" "{snapshot}"',
        'ssh': f'''echo "$*" >> "{calls}"
case "$*" in
  *mktemp*) echo /var/lib/aads-runner/.job_status.ABC123 ;;
  *"mv -f"*) {'exit 1' if failure == 'mv' else f'cp "{snapshot}" "{remote}"'} ;;
esac''',
    }
    # scp options: -q -o BatchMode=yes -o ConnectTimeout=5 SOURCE DEST
    scripts['scp'] = scripts['scp'].replace('"$5"', '"$6"')
    (bin_dir / 'cp').symlink_to(shutil.which('cp'))
    for name, body in scripts.items():
        p = bin_dir / name
        p.write_text('#!/bin/sh\n' + body + '\n')
        p.chmod(0o755)
    env = os.environ | {'PATH': str(bin_dir), 'PG_CONTAINER': '',
                        'RUNNER_STATUS_TARGETS': 'root@test-host'}
    result = subprocess.run(['/bin/bash', str(ROOT / 'scripts/export_runner_job_status.sh')],
                            env=env, capture_output=True, text=True, timeout=10)
    assert (result.returncode == 0) == (failure == ''), result.stderr
    assert remote.read_text() == ('runner-one|done\n' if not failure else 'old\n')
    if failure in ('query', 'invalid'):
        assert not calls.exists()


# ── completed_epoch 4열 (RUNNER_STATUS_EXPORT_COMPLETED=1 로 내보낸 파일) ─────────────
FIXED_NOW = 1_800_000_000


def _fixed_clock(sandbox):
    """스크립트의 date +%s 를 고정한다. 상태 파일 mtime 도 같은 시각으로 맞춘다."""
    _, status, _, bin_dir = sandbox
    (bin_dir / 'date').unlink()
    (bin_dir / 'date').write_text(
        '#!/bin/sh\n[ "$1" = "+%%s" ] && { echo %d; exit 0; }\nexec %s "$@"\n' % (FIXED_NOW, shutil.which('date')))
    (bin_dir / 'date').chmod(0o755)
    os.utime(status, (FIXED_NOW, FIXED_NOW))


def _run_fixed(sandbox, rows):
    sandbox[1].write_text(rows)
    _fixed_clock(sandbox)
    result = run(sandbox, now=FIXED_NOW)
    assert '[reclaim-wt]' in result.stdout
    return result


def _candidates(result, sandbox):
    return [p.name for p in sandbox[0] if f'DRY_RUN candidate={p}' in result.stdout]


def test_two_column_file_keeps_error(sandbox):
    result = _run_fixed(sandbox, 'runner-done|done\nrunner-error|error\nrunner-running|running\n')
    assert 'status_source=file' in result.stdout
    assert _candidates(result, sandbox) == []
    assert 'invalid rows' not in result.stderr


@pytest.mark.parametrize('age,expected', [(86399, []), (86400, ['aads-wt-runner-error']), (86401, ['aads-wt-runner-error'])])
def test_four_column_error_boundary(sandbox, age, expected):
    rows = f'runner-done|done|x|{FIXED_NOW - age}\nrunner-error|error|x|{FIXED_NOW - age}\nrunner-running|running|x|\n'
    result = _run_fixed(sandbox, rows)
    assert 'status_source=file' in result.stdout
    assert _candidates(result, sandbox) == expected
    assert 'invalid rows' not in result.stderr


@pytest.mark.parametrize('epoch', ['', '0', str(FIXED_NOW + 3600), str(FIXED_NOW + 1)])
def test_empty_zero_or_future_epoch_preserved(sandbox, epoch):
    result = _run_fixed(sandbox, f'runner-error|error|x|{epoch}\n')
    assert _candidates(result, sandbox) == []
    assert 'invalid rows' not in result.stderr


def test_mixed_two_and_four_columns(sandbox):
    old = FIXED_NOW - 3 * 86400
    result = _run_fixed(sandbox, f'runner-done|done\nrunner-error|error|x|{old}\nrunner-running|running|x|\n')
    assert 'invalid rows' not in result.stderr
    assert 'status_source=file' in result.stdout
    assert _candidates(result, sandbox) == ['aads-wt-runner-error']


@pytest.mark.parametrize('bad', ['runner-error|error|x|abc', 'runner-error|error|x|123456789012',
                                 'runner-error|error|x|1|2', 'runner-error|error|x|-5'])
def test_bad_epoch_counted_invalid_and_preserved(sandbox, bad):
    result = _run_fixed(sandbox, f'runner-running|running|x|\n{bad}\n')
    assert 'invalid rows=1' in result.stderr
    assert _candidates(result, sandbox) == []


def test_duplicate_id_does_not_keep_stale_epoch(sandbox):
    old = FIXED_NOW - 3 * 86400
    result = _run_fixed(sandbox, f'runner-error|error|x|{old}\nrunner-error|error\n')
    assert _candidates(result, sandbox) == []


@pytest.mark.parametrize('rows', [
    'runner-done|done\nrunner-error|error\nrunner-running|running\n',
    f'runner-done|done|x|{FIXED_NOW - 5 * 86400}\nrunner-error|error|x|\nrunner-running|running|x|\n',
])
def test_file_source_done_unchanged_by_epoch(sandbox, rows):
    """파일 출처 done 은 완료 시각이 3일 전이어도 2열과 같이 보존된다(전체 모드의 기존 done 정책 유지)."""
    result = _run_fixed(sandbox, rows)
    assert _candidates(result, sandbox) == []
    assert 'reclaimed=0' in result.stdout
    assert 'status_source=file' in result.stdout


def _immediate_file(sandbox, rows, *, stale=False, dirty=False, updates=None):
    """Exercise the actual script; redirect its sole immediate path into the fixture."""
    paths, status, env, bin_dir = sandbox
    status.write_text(rows)
    _fixed_clock(sandbox)
    if stale:
        os.utime(status, (FIXED_NOW - 121 * 60,) * 2)
    if dirty:
        (paths[0] / 'artifact').write_text('retain me')
    script = bin_dir.parent / 'immediate.sh'
    source = SCRIPT.read_text()
    assert 'path="/tmp/aads-wt-${only_job}"' in source
    script.write_text(source.replace('path="/tmp/aads-wt-${only_job}"',
                                    'path="' + str(paths[0]) + '"'))
    result = subprocess.run(['/bin/bash', str(script)],
                            env=env | {'RUNNER_WT_ONLY_JOB': 'runner-done',
                                       'RUNNER_WT_ONLY_STATUS': 'done'} | (updates or {}),
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert 'immediate job=runner-done' in result.stdout
    if (updates or {}).get('DRY_RUN', env['DRY_RUN']) == '1':
        assert paths[0].is_dir()  # DRY_RUN
    return result


def test_immediate_done_old_file_candidate(sandbox):
    result = _immediate_file(sandbox, f'runner-done|done|done|{FIXED_NOW - 61 * 60}\n')
    assert 'reason=verified_done_file' in result.stdout
    assert 'result=dry_run_candidate' in result.stdout
    assert f'DRY_RUN candidate={sandbox[0][0]}' in result.stdout


@pytest.mark.parametrize('kind', ['young', 'empty', 'future', 'error', 'stale', 'missing_row', 'two', 'missing_file'])
def test_immediate_done_unverified_preserved(sandbox, kind):
    stamp = str(FIXED_NOW - 61 * 60)
    if kind == 'young':
        stamp = str(FIXED_NOW - 59 * 60)
    elif kind == 'empty':
        stamp = ''
    elif kind == 'future':
        stamp = str(FIXED_NOW + 1)
    status = 'error' if kind == 'error' else 'done'
    row = f'runner-done|{status}|done|{stamp}\n'
    if kind == 'missing_row':
        row = 'runner-other|done|done|1\n'
    elif kind == 'two':
        row = 'runner-done|done\n'
    elif kind == 'missing_file':
        sandbox[2]['RUNNER_WT_STATUS_FILE'] = str(sandbox[1].parent / 'absent')
    result = _immediate_file(sandbox, row, stale=kind == 'stale')
    assert 'result=preserved_unverified_done reason=' in result.stdout
    assert 'DRY_RUN candidate=' not in result.stdout


@pytest.mark.parametrize('protection', ['dirty', 'marker', 'busy'])
def test_immediate_done_file_common_protections(sandbox, protection):
    if protection == 'marker':
        (sandbox[0][0] / '.preserve').touch()
    elif protection == 'busy':
        (sandbox[3] / 'lsof').write_text('#!/bin/sh\nexit 0\n')
    result = _immediate_file(sandbox, f'runner-done|done|done|{FIXED_NOW - 3660}\n',
                             dirty=protection == 'dirty')
    assert 'verified_done_file' in result.stdout
    assert 'DRY_RUN candidate=' not in result.stdout


def test_immediate_done_file_preserves_clean_unmerged_commit(sandbox):
    paths, _, env, _ = sandbox
    path = paths[0]
    parent = git(path, 'rev-parse', 'HEAD')
    tree = git(path, 'rev-parse', 'HEAD^{tree}')
    unmerged = git(path, '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
                   'commit-tree', tree, '-p', parent, data='unmerged fixture\n')
    git(path, 'update-ref', 'HEAD', unmerged)
    assert git(path, 'status', '--porcelain') == ''
    assert git(path, 'rev-list', '--count', 'origin/main..HEAD') == '1'
    env['DRY_RUN'] = '0'

    result = _immediate_file(
        sandbox, f'runner-done|done|done|{FIXED_NOW - 61 * 60}\n')

    assert path.is_dir()
    assert f'preserved (not clean) path={path} dirty=0 unmerged=1' in result.stdout
    assert 'immediate job=runner-done status=done result=preserved reason=verified_done_file' in result.stdout
    assert 'reclaimed=0' in result.stdout


@pytest.mark.parametrize('phase,rework,reason', [
    ('push_only_by_directive', '0', 'verified_done_caller_phase'),
    ('__unknown__', '0', 'caller_phase_not_terminal'),
    ('deploy_deferred_intraday', '0', 'caller_phase_not_terminal'),
    ('push_only_by_directive', '1', 'caller_is_rework'),
])
def test_immediate_caller_without_status_file(sandbox, phase, rework, reason):
    result = _immediate_file(sandbox, '', updates={
        'RUNNER_WT_ONLY_PHASE': phase, 'RUNNER_WT_ONLY_IS_REWORK': rework})
    assert f'reason={reason}' in result.stdout
    assert f'phase={phase}' in result.stdout
    expected = 'dry_run_candidate' if reason == 'verified_done_caller_phase' else 'preserved_unverified_done'
    assert f'result={expected}' in result.stdout


def test_immediate_caller_preserves_unmerged_commit(sandbox):
    path = sandbox[0][0]
    parent = git(path, 'rev-parse', 'HEAD')
    tree = git(path, 'rev-parse', 'HEAD^{tree}')
    sha = git(path, '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
              'commit-tree', tree, '-p', parent, data='unmerged caller fixture\n')
    git(path, 'update-ref', 'HEAD', sha)
    result = _immediate_file(sandbox, '', updates={
        'RUNNER_WT_ONLY_PHASE': 'push_only_by_directive', 'RUNNER_WT_ONLY_IS_REWORK': '0',
        'DRY_RUN': '0'})
    assert 'unmerged=1' in result.stdout
    assert 'reason=verified_done_caller_phase' in result.stdout
    assert 'result=preserved' in result.stdout
    assert 'reclaimed=0' in result.stdout


@pytest.mark.parametrize('phase', ['done', 'push_only_by_directive', 'deploy_skip_docs_only',
                                   'deploy_already_present', 'completed', 'no_changes'])
def test_immediate_terminal_caller_reclaims_registered_worktree(sandbox, phase):
    result = _immediate_file(sandbox, '', updates={
        'RUNNER_WT_ONLY_PHASE': phase, 'RUNNER_WT_ONLY_IS_REWORK': '0', 'DRY_RUN': '0'})
    assert not sandbox[0][0].exists()
    assert 'result=removed reason=verified_done_caller_phase reclaimed=1' in result.stdout


@pytest.mark.parametrize('protection', ['dirty', 'ignored', 'marker', 'busy'])
def test_immediate_caller_preserves_common_protections(sandbox, protection):
    path = sandbox[0][0]
    if protection == 'marker':
        (path / '.preserve').touch()
    elif protection == 'busy':
        (sandbox[3] / 'lsof').write_text('#!/bin/sh\nexit 0\n')
    elif protection == 'ignored':
        (path / '.gitignore').write_text('artifact\n')
        (path / 'artifact').write_text('retain ignored data')
    result = _immediate_file(sandbox, '', dirty=protection == 'dirty', updates={
        'RUNNER_WT_ONLY_PHASE': 'push_only_by_directive', 'RUNNER_WT_ONLY_IS_REWORK': '0',
        'DRY_RUN': '0'})
    assert path.is_dir()
    assert 'reclaimed=0' in result.stdout
    assert 'reason=verified_done_caller_phase' in result.stdout
