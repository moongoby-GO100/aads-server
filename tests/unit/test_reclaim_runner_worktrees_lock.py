"""작업폴더 회수 단일 실행 잠금(AADS-RECLAIM-SINGLE-INSTANCE-LOCK-R4).

실제 git worktree 와 실제 flock 으로 검증한다. 운영 경로(/run/lock, /var/lib/aads-runner)는 쓰지 않는다 —
잠금 파일·표식 디렉터리·아카이브는 모두 tmp_path 아래다.
보조 프로세스(잠금 보유자·시간 초과로 죽을 실행)는 timeout 을 걸고 finally 에서 회수한다(R-BG).
"""
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/reclaim_runner_worktrees.sh'
HOLD_SEC = 60

def _git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if k not in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE')}
    return subprocess.run(['git', *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / 'repo'
    r.mkdir()
    _git(r, 'init', '-q')
    _git(r, 'config', 'user.name', 'Test')
    _git(r, 'config', 'user.email', 'test@example.com')
    (r / 'README').write_text('test\n')
    _git(r, 'add', 'README')
    _git(r, 'commit', '-qm', 'initial')
    _git(r, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
    return r


@pytest.fixture
def made(repo):
    """job_id, 경로 쌍을 만든다. 즉시 회수 모드는 /tmp/aads-wt-<job> 고정이라 /tmp 에 만들고 끝나면 지운다."""
    created = []

    def _make(base: Path | None = None):
        job = f'runner-{uuid.uuid4().hex[:8]}'
        path = (base or Path('/tmp')) / f'aads-wt-{job}'
        _git(repo, 'worktree', 'add', '--detach', str(path), 'HEAD')
        old = time.time() - 200 * 3600
        for p in [*path.rglob('*'), path]:
            os.utime(p, (old, old), follow_symlinks=False)
        created.append(path)
        return job, path

    yield _make
    for p in created:
        shutil.rmtree(p, ignore_errors=True)
    _git(repo, 'worktree', 'prune')


def _stubs(tmp_path: Path, job: str | None = None, psql_body: str | None = None) -> Path:
    b = tmp_path / 'bin'
    b.mkdir(exist_ok=True)
    (b / 'lsof').write_text('#!/bin/sh\nexit 1\n')
    (b / 'docker').write_text('#!/bin/sh\nexit 1\n')
    if psql_body is None:
        psql_body = f"echo '{job}|done|done|{int(time.time()) - 200 * 3600}|'" if job else 'exit 1'
    (b / 'psql').write_text('#!/bin/sh\n' + psql_body + '\n')
    for n in ('lsof', 'docker', 'psql'):
        (b / n).chmod(0o755)
    return b


def _env(repo, tmp_path, *, lock, job=None, glob=None, psql_body=None, **extra):
    bin_dir = _stubs(tmp_path, job, psql_body)
    base = {k: v for k, v in os.environ.items() if not k.startswith(('GIT_', 'PG', 'RUNNER_WT_'))}
    return base | {
        'PATH': f'{bin_dir}:{os.environ["PATH"]}',
        'RUNNER_WT_REPO': str(repo),
        'RUNNER_WT_ENV_FILE': str(tmp_path / 'runner.env'),
        'RUNNER_WT_ARCHIVE_DIR': str(tmp_path / 'archive'),
        'RUNNER_WT_RETRY_DIR': str(tmp_path / 'retry'),
        'RUNNER_WT_LOCK_FILE': str(lock),
        'RECLAIM_V2_ENABLE_FILE': str(bin_dir / 'psql'),
        'RUNNER_WT_GLOB': glob or str(tmp_path / 'aads-wt-runner-*'),
        'RUNNER_WT_MAX_KEEP': '0',
        'RUNNER_WT_RETENTION_HOURS': '24',
        'RECLAIM_STATE_DIR': str(tmp_path / 'state'),
        'RUNNER_TEMP_PG_REAP': '0',
        'PG_CONTAINER': '',
        'DRY_RUN': '0',
    } | extra


def _immediate_env(job: str, **extra):
    return {
        'RUNNER_WT_ONLY_JOB': job,
        'RUNNER_WT_ONLY_STATUS': 'error',
        'RUNNER_WT_ONLY_PHASE': '',
        'RUNNER_WT_ONLY_IS_REWORK': '0',
        'RUNNER_WT_ONLY_COMPLETED_AT': str(int(time.time()) - 90000),
    } | extra


def _run(env, *args, timeout=40):
    return subprocess.run(['/bin/bash', str(SCRIPT), *args], env=env, text=True, capture_output=True, timeout=timeout)


class Holder:
    """다른 프로세스로 잠금을 쥔다. 자체 timeout 이 있고 __exit__ 에서 프로세스 그룹째 회수한다."""

    def __init__(self, lock: Path):
        code = ('import fcntl,sys,time\n'
                'f=open(sys.argv[1],"a")\n'
                'fcntl.flock(f,fcntl.LOCK_EX)\n'
                'print("locked",flush=True)\n'
                'time.sleep(%d)\n' % HOLD_SEC)
        self.proc = subprocess.Popen(
            ['timeout', '-k', '1', str(HOLD_SEC), sys.executable, '-c', code, str(lock)],
            stdout=subprocess.PIPE, text=True, start_new_session=True)

    def __enter__(self):
        assert self.proc.stdout.readline().strip() == 'locked'
        return self

    def __exit__(self, *exc):
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.proc.wait(timeout=10)
        self.proc.stdout.close()


def test_baseline_without_lock_removes_clean_done_folder(repo, tmp_path, made):
    """(c) 잠금 없음 → 기존 동작. 같은 설정이 (a) 의 음성대조이기도 하다."""
    job, path = made(tmp_path)
    result = _run(_env(repo, tmp_path, lock=tmp_path / 'reclaim.lock', job=job))
    assert result.returncode == 0, result.stderr
    assert 'skipped_locked' not in result.stdout
    assert 'reclaimed=1' in result.stdout, result.stdout + result.stderr
    assert not path.exists()


def test_periodic_skips_when_lock_held(repo, tmp_path, made):
    """(a) 다른 프로세스가 잠금 보유 + 주기 모드 → skipped_locked, rc=0, 폴더 유지."""
    job, path = made(tmp_path)
    lock = tmp_path / 'reclaim.lock'
    with Holder(lock):
        started = time.monotonic()
        result = _run(_env(repo, tmp_path, lock=lock, job=job))
        elapsed = time.monotonic() - started
    assert result.returncode == 0, result.stderr
    assert f'[reclaim-wt] skipped_locked lock={lock}' in result.stdout
    assert 'reclaimed=' not in result.stdout
    assert path.exists()
    assert elapsed < 5, '주기 모드는 기다리지 않는다(flock -n)'


def test_immediate_preserves_when_lock_held_after_wait(repo, tmp_path, made):
    """(b) 같은 상황 즉시 모드, 대기 1초 → preserved reason=locked, 폴더 유지, 1초+여유 안에 종료."""
    job, path = made()
    lock = tmp_path / 'reclaim.lock'
    with Holder(lock):
        started = time.monotonic()
        result = _run(_env(repo, tmp_path, lock=lock, RUNNER_WT_LOCK_WAIT_SEC='1', **_immediate_env(job)))
        elapsed = time.monotonic() - started
    assert result.returncode == 0, result.stderr
    assert 'result=preserved reason=locked' in result.stdout, result.stdout
    assert 'reclaimed=0' in result.stdout
    assert path.exists()
    assert 1 <= elapsed < 4, elapsed


def test_immediate_removes_when_lock_free(repo, tmp_path, made):
    """(c) 즉시 모드 — 잠금이 비어 있으면 기존대로 지운다."""
    job, path = made()
    result = _run(_env(repo, tmp_path, lock=tmp_path / 'reclaim.lock', **_immediate_env(job)))
    assert result.returncode == 0, result.stderr
    assert 'result=removed' in result.stdout, result.stdout + result.stderr
    assert not path.exists()


def test_immediate_done_locked_leaves_retry_marker(repo, tmp_path, made):
    """즉시 done 이 잠금 때문에 보존되면 주기 회수가 다시 판정하도록 표식을 남긴다."""
    job, path = made()
    lock = tmp_path / 'reclaim.lock'
    with Holder(lock):
        result = _run(_env(repo, tmp_path, lock=lock, RUNNER_WT_LOCK_WAIT_SEC='0',
                           **_immediate_env(job, RUNNER_WT_ONLY_STATUS='done', RUNNER_WT_ONLY_PHASE='done')))
    assert 'result=preserved reason=locked' in result.stdout, result.stdout + result.stderr
    assert 'retry_marker=written attempts=1' in result.stdout
    assert (tmp_path / 'retry' / job).is_file()
    assert path.exists()


@pytest.mark.parametrize('mode', ['periodic', 'immediate'])
def test_missing_lock_directory_deletes_nothing(repo, tmp_path, made, mode):
    """(d) 잠금 디렉터리 없음 → /tmp 로 대체하지 않고 아무것도 지우지 않는다."""
    job, path = made(tmp_path if mode == 'periodic' else None)
    lock = tmp_path / 'no-such-dir' / 'reclaim.lock'
    extra = _immediate_env(job) if mode == 'immediate' else {}
    result = _run(_env(repo, tmp_path, lock=lock, job=job, **extra))
    assert path.exists()
    assert not lock.parent.exists() and not Path('/tmp/reclaim.lock').is_symlink()
    if mode == 'periodic':
        assert result.returncode == 1
        assert 'reason=lock_failed' in result.stderr
        assert 'reclaimed=' not in result.stdout
    else:
        assert result.returncode == 0, result.stderr
        assert 'result=preserved reason=lock_failed' in result.stdout


def test_lock_released_when_holder_killed_by_timeout(repo, tmp_path):
    """(e) 잠금을 쥔 실행이 timeout 으로 죽으면 다음 실행이 잠금을 얻는다. 느린 자식(psql)도 잠금을 붙들지 않는다."""
    lock = tmp_path / 'reclaim.lock'
    started = tmp_path / 'child-started'
    fds = tmp_path / 'child-fds'
    slow = (f'for f in /proc/$$/fd/*; do readlink "$f"; done > "{fds}" 2>/dev/null\n'
            f'touch "{started}"\nexec sleep 30')
    env = _env(repo, tmp_path, lock=lock, psql_body=slow, RUNNER_WT_GLOB=str(tmp_path / 'none-*'))
    proc = subprocess.Popen(['timeout', '-k', '1', '4', 'bash', str(SCRIPT)], env=env, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.exists(), '첫 실행이 잠금을 쥔 채 느린 단계에 들어가지 못했다'
        # 첫 실행이 살아 있는 동안에는 두 번째 실행이 건너뛴다.
        second = _run(env | {'RUNNER_WT_GLOB': str(tmp_path / 'none-*')})
        assert 'skipped_locked' in second.stdout
        proc.communicate(timeout=15)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=10)
    assert proc.returncode in (124, 137, -9), proc.returncode
    third = _run(_env(repo, tmp_path, lock=lock, RUNNER_WT_GLOB=str(tmp_path / 'none-*')))
    assert third.returncode == 0, third.stderr
    assert 'skipped_locked' not in third.stdout
    assert 'reclaimed=0' in third.stdout
    # 자식에게 잠금 fd 가 넘어가지 않았다(데몬화한 자식이 잠금을 쥐고 남는 사고 방지).
    assert str(lock) not in fds.read_text().splitlines()


@pytest.mark.parametrize('mode', ['periodic', 'immediate'])
def test_missing_flock_command_deletes_nothing(repo, tmp_path, made, mode):
    """(f) PATH 에 flock 없음 → 아무것도 지우지 않고 lock_unavailable 로 구분한다."""
    job, path = made(tmp_path if mode == 'periodic' else None)
    empty = tmp_path / 'empty-path'
    empty.mkdir()
    extra = _immediate_env(job) if mode == 'immediate' else {}
    env = _env(repo, tmp_path, lock=tmp_path / 'reclaim.lock', job=job, **extra) | {'PATH': str(empty)}
    result = _run(env)
    assert path.exists()
    assert not (tmp_path / 'reclaim.lock').exists()
    if mode == 'periodic':
        assert result.returncode == 1
        assert 'reason=lock_unavailable' in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert 'result=preserved reason=lock_unavailable' in result.stdout


def test_invalid_lock_wait_is_rejected(repo, tmp_path):
    result = _run(_env(repo, tmp_path, lock=tmp_path / 'reclaim.lock', RUNNER_WT_LOCK_WAIT_SEC='abc'))
    assert result.returncode == 2
    assert 'invalid RUNNER_WT_LOCK_WAIT_SEC' in result.stderr
