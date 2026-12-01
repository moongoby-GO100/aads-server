"""DB-gated one-hour reclaim with real Git metadata; no production paths."""
import os

import pytest

from tests.unit.test_reclaim_runner_worktrees_status_file import sandbox as _sandbox, run as _run

# 이 파일의 모든 시계(DB 완료 시각 stamp, 스크립트 date 스텁, 파일 mtime, 수량 상한 행)는 이 단일 epoch 에서 파생된다.
# time.time() 을 두 번 읽으면 초가 넘어가며 3599/3600 경계가 뒤집힐 수 있다.
FIXED_NOW = 1_800_000_000


def run(sandbox, recent=False, **updates):
    return _run(sandbox, recent=recent, now=FIXED_NOW, **updates)


@pytest.fixture
def sandbox(tmp_path):
    return _sandbox.__wrapped__(tmp_path)


def configure(sandbox, *, age=3600, status='done', phase='done', stamp=None):
    if stamp is None:
        stamp = str(FIXED_NOW - age)
    psql = sandbox[3] / 'psql'
    psql.write_text(f"#!/bin/sh\nprintf '%s\\n' 'runner-done|{status}|{phase}|{stamp}|'\n")
    # Freeze script's clock so the 3599/3600 boundary cannot flake.
    date = sandbox[3] / 'date'
    date.unlink()
    date.write_text(f'#!/bin/sh\necho {FIXED_NOW}\n')
    date.chmod(0o755)


@pytest.mark.parametrize('age,candidate', [(3599, False), (3600, True), (7200, True)])
def test_completion_boundary(sandbox, age, candidate):
    configure(sandbox, age=age)
    result = run(sandbox, recent=True)
    assert (f'DRY_RUN candidate={sandbox[0][0]}' in result.stdout) == candidate, result.stderr


@pytest.mark.parametrize('status,phase,stamp', [
    ('done', '', 'old'), ('done', 'review_failed', 'old'),
    ('done', 'push_stale_base', 'old'), ('done', 'ai_review', 'old'),
    ('done', 'done', ''), ('done', 'done', 'invalid'),
    ('done', 'done', '99999999999'),
    *[(s, s, 'old') for s in ('running', 'queued', 'awaiting_approval', 'ai_review', 'deploying')],
])
def test_incomplete_metadata_preserves(sandbox, status, phase, stamp):
    configure(sandbox, status=status, phase=phase,
              stamp=str(FIXED_NOW - 7200) if stamp == 'old' else stamp)
    result = run(sandbox, recent=True, RUNNER_WT_MAX_KEEP='1')
    assert f'DRY_RUN candidate={sandbox[0][0]}' not in result.stdout


@pytest.mark.parametrize('kind', ['tracked', 'untracked', 'ignored', 'marker', 'unmerged'])
def test_local_work_preserved(sandbox, kind):
    configure(sandbox)
    path = sandbox[0][0]
    if kind == 'marker':
        (path / '.preserve').touch()
    elif kind == 'unmerged':
        # A genuine dangling commit which origin/main does not contain.
        from tests.unit.test_reclaim_runner_worktrees_status_file import git
        repo = path.parent / 'repo'
        tree = git(repo, 'mktree', data='')
        sha = git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
                  'commit-tree', tree, data='unmerged\n')
        (repo / '.git/worktrees/done/HEAD').write_text(sha + '\n')
    else:
        if kind == 'tracked':
            from tests.unit.test_reclaim_runner_worktrees_status_file import git
            repo = path.parent / 'repo'
            blob = git(repo, 'hash-object', '-w', '--stdin', data='original')
            tree = git(repo, 'mktree', data=f'100644 blob {blob}\tartifact\n')
            sha = git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
                      'commit-tree', tree, data='tracked fixture\n')
            (repo / '.git/worktrees/done/HEAD').write_text(sha + '\n')
            git(repo, 'update-ref', 'refs/remotes/origin/main', sha)
            git(path, 'read-tree', sha)
        if kind == 'ignored':
            (path.parent / 'repo/.git/info/exclude').write_text('artifact\n')
        (path / 'artifact').write_text('retain me')
    result = run(sandbox, recent=True)
    assert f'DRY_RUN candidate={path}' not in result.stdout


def test_cache_only_candidate(sandbox):
    configure(sandbox)
    path = sandbox[0][0]
    (path.parent / 'repo/.git/info/exclude').write_text('.pytest_cache/\n')
    (path / '.pytest_cache').mkdir()
    (path / '.pytest_cache/cache').write_text('regenerable')
    result = run(sandbox, recent=True)
    assert f'DRY_RUN candidate={path}' in result.stdout, result.stderr


def test_process_probe_error_preserves(sandbox):
    configure(sandbox)
    (sandbox[3] / 'lsof').write_text('#!/bin/sh\nexit 2\n')
    assert 'DRY_RUN candidate=' not in run(sandbox).stdout


@pytest.mark.parametrize('mode', ['cwd', 'fd', 'cmdline', 'environ'])
def test_live_process_preserved(sandbox, mode):
    import subprocess
    import sys
    configure(sandbox)
    path = sandbox[0][0]
    env = os.environ.copy()
    if mode == 'environ':
        env['TEST_WORKTREE_REFERENCE'] = str(path)
    code = 'import sys; print("ready", flush=True); sys.stdin.readline()'
    if mode == 'fd':
        (path / 'open').touch()
        code = f'f=open({str(path / "open")!r}); ' + code
    child = subprocess.Popen([sys.executable, '-c', code, *([str(path)] if mode == 'cmdline' else [])],
                             cwd=path if mode == 'cwd' else None, env=env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == 'ready'
        assert 'DRY_RUN candidate=' not in run(sandbox, recent=True).stdout
    finally:
        child.communicate('\n', timeout=10)


@pytest.mark.parametrize('probe', ['--git-common-dir', '--show-toplevel', 'worktree list'])
def test_validate_diagnostics(sandbox, probe):
    configure(sandbox)
    stub = sandbox[3] / 'git'
    original = stub.read_text()
    stub.write_text('#!/bin/sh\ncase " $* " in *"' + probe + '"*) echo "validation failed" >&2; exit 128 ;; esac\n' + original)
    result = run(sandbox)
    assert 'rc=128 reason=git_error err=validation failed' in result.stderr
    assert 'DRY_RUN candidate=' not in result.stdout


def test_proc_inspection_failure_is_busy(tmp_path):
    import subprocess
    import sys
    from tests.unit.test_reclaim_runner_worktrees_status_file import SCRIPT
    source = SCRIPT.read_text().split("<<'PROC' || return 0\n", 1)[1].split('\nPROC\n', 1)[0]
    source = source.replace("os.read(3, 65536).rstrip(b'\\n')", "b'/tmp/test-candidate'")
    source = source.replace("Path('/proc')", f'Path({str(tmp_path / "absent-proc")!r})')
    assert subprocess.run([sys.executable, '-c', source], check=False).returncode == 1


def test_count_cap_cannot_bypass_hour(sandbox):
    configure(sandbox, age=3599)
    rows = ''.join(f'runner-{name}|done|done|{FIXED_NOW - 3599}|\n'
                   for name in ('done', 'error', 'running'))
    (sandbox[3] / 'psql').write_text("#!/bin/sh\ncat <<'ROWS'\n" + rows + 'ROWS\n')
    result = run(sandbox, recent=True, RUNNER_WT_MAX_KEEP='1')
    assert 'DRY_RUN candidate=' not in result.stdout
    assert 'reclaimed_over_cap=0' in result.stdout


def test_rework_detail_preserves_and_query_does_not_emit_raw_detail(sandbox):
    configure(sandbox)
    (sandbox[3] / 'psql').write_text(
        "#!/bin/sh\nprintf '%s\\n' 'runner-done|done|done|1|protected'\n")
    assert 'DRY_RUN candidate=' not in run(sandbox).stdout
    from tests.unit.test_reclaim_runner_worktrees_status_file import SCRIPT
    source = SCRIPT.read_text()
    assert "CASE WHEN COALESCE(error_detail, '') = '' THEN '' ELSE 'protected' END" in source
    assert "CASE WHEN COALESCE(a.row_data->>'error_detail', '') = '' THEN '' ELSE 'protected' END" in source


@pytest.mark.parametrize('status,phase', [
    ('error', 'error'), ('error', 'review_failed'),
    ('review_failed', 'review_failed'), ('cancelled', 'cancelled'),
])
@pytest.mark.parametrize('age', [3601, 12 * 3600, 24 * 3600 - 1])
def test_failed_jobs_never_use_clean_done_hour(sandbox, status, phase, age):
    """A trusted old completion cannot shorten failed-artifact retention."""
    configure(sandbox, age=age, status=status, phase=phase)
    # Match filesystem age to completion age; isolate the historical count cap.
    from tests.unit.test_reclaim_runner_worktrees_status_file import SCRIPT
    import subprocess
    path = sandbox[0][0]
    stamp = FIXED_NOW - age
    os.utime(path / '.git', (stamp, stamp))
    os.utime(path, (stamp, stamp))
    result = subprocess.run(['/bin/bash', str(SCRIPT)],
                            env=sandbox[2] | {'RUNNER_WT_MAX_KEEP': '0'},
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert f'DRY_RUN candidate={path}' not in result.stdout
    assert path.is_dir()
    assert 'reclaimed=0' in result.stdout


# ── 실패 작업 24h 보존: 수량 상한·시간 기준이 완료 시각 보존을 우회하지 못한다 ─────────────────
# 2026-11-30 실측: status=error/phase=error/completed_at=now-7200, 파일 mtime 600초, RUNNER_WT_MAX_KEEP=1 에서
# 3개 중 2개가 over_cap=1 후보로 나왔다(수량 상한이 완료 후 24h 보존을 건너뜀). 아래는 그 회귀 고정이다.

def failed_rows(sandbox, ages, *, status='error', phase='error', detail='', stamps=None):
    """3개 worktree(done/error/running 이름) 모두를 실패 계열 행으로 만든다. 시계를 고정해 경계 flake 를 막는다."""
    now = FIXED_NOW
    date = sandbox[3] / 'date'
    date.unlink()
    date.write_text(f'#!/bin/sh\necho {now}\n')
    date.chmod(0o755)
    names = ('done', 'error', 'running')
    stamps = stamps or [str(now - a) for a in ages]
    rows = ''.join(f'runner-{n}|{status}|{phase}|{s}|{detail}\n' for n, s in zip(names, stamps))
    (sandbox[3] / 'psql').write_text("#!/bin/sh\ncat <<'ROWS'\n" + rows + 'ROWS\n')


@pytest.mark.parametrize('status,phase', [
    ('error', 'error'), ('error', 'review_failed'), ('cancelled', 'cancelled'), ('failed', 'failed'),
])
@pytest.mark.parametrize('age', [3599, 3601, 86399])
def test_cap_cannot_bypass_failed_retention(sandbox, status, phase, age):
    failed_rows(sandbox, [age] * 3, status=status, phase=phase)
    result = run(sandbox, recent=True, RUNNER_WT_MAX_KEEP='1')
    assert 'DRY_RUN candidate=' not in result.stdout, result.stdout
    assert 'over_cap=1' not in result.stdout
    assert 'reclaimed_over_cap=0' in result.stdout and 'reclaimed=0' in result.stdout


@pytest.mark.parametrize('status', ['error', 'cancelled', 'failed'])
def test_cap_still_works_after_24h(sandbox, status):
    """24h(86400초) 경과 후에는 기존 수량 상한이 그대로 동작한다: 최신 1개 유지, 나머지 2개 후보."""
    failed_rows(sandbox, [86401] * 3, status=status, phase=status)
    result = run(sandbox, recent=True, RUNNER_WT_MAX_KEEP='1')
    assert result.stdout.count('DRY_RUN candidate=') == 2, result.stdout
    assert result.stdout.count('over_cap=1') == 2
    # run() 은 paths[0] 을 가장 최신, paths[2] 를 가장 오래되게 만든다 → 최신 1개만 유지.
    assert f'DRY_RUN candidate={sandbox[0][1]}' in result.stdout
    assert f'DRY_RUN candidate={sandbox[0][2]}' in result.stdout
    assert f'DRY_RUN candidate={sandbox[0][0]}' not in result.stdout


def test_cap_counts_only_jobs_past_retention(sandbox):
    """상한 계산은 보존 기간 안의 작업을 세지도, 지우지도 않는다: 오래된 1개만 후보이므로 상한(1)을 안 넘는다."""
    failed_rows(sandbox, [86401, 3601, 3601])
    result = run(sandbox, recent=True, RUNNER_WT_MAX_KEEP='1')
    assert 'DRY_RUN candidate=' not in result.stdout, result.stdout


@pytest.mark.parametrize('kind', ['empty', 'invalid', 'future', 'zero'])
def test_cap_unknown_completion_preserves(sandbox, kind):
    stamp = {'empty': '', 'invalid': 'abc', 'future': str(FIXED_NOW + 86400 * 5), 'zero': '0'}[kind]
    failed_rows(sandbox, [], stamps=[stamp] * 3)
    result = run(sandbox, recent=True, RUNNER_WT_MAX_KEEP='1')
    assert 'DRY_RUN candidate=' not in result.stdout


def test_cap_file_status_source_preserves(sandbox):
    """상태 파일 출처에는 완료 시각이 없으므로 수량 상한 대상이 되지 못한다(시간 불명 → 보존)."""
    sandbox[1].write_text('runner-done|error\nrunner-error|error\nrunner-running|error\n')
    result = run(sandbox, recent=True, RUNNER_WT_MAX_KEEP='1')
    assert 'status_source=file' in result.stdout
    assert 'DRY_RUN candidate=' not in result.stdout


@pytest.mark.parametrize('condition', ['marker', 'busy'])
def test_cap_other_preservations_still_hold_after_24h(sandbox, condition):
    """24h 가 지나도 기존 보존 조건(.preserve, 사용 중)은 각각 단독으로 그 폴더를 보존한다."""
    failed_rows(sandbox, [86401] * 3)
    oldest = sandbox[0][2]  # run() 이 mtime 을 가장 오래되게 만든 쪽
    if condition == 'marker':
        (oldest / '.preserve').touch()
    elif condition == 'busy':
        (sandbox[3] / 'lsof').write_text('#!/bin/sh\nexit 0\n')
    result = run(sandbox, recent=True, RUNNER_WT_MAX_KEEP='1')
    assert f'DRY_RUN candidate={oldest}' not in result.stdout
    assert oldest.is_dir()


def test_age_path_requires_db_completion_age(sandbox):
    """파일 mtime 이 30h 라도 DB 완료 시각이 24h 이내면(완료 후 파일 무변경) 지우지 않는다."""
    failed_rows(sandbox, [3601] * 3)
    result = run(sandbox, recent=False, RUNNER_WT_MAX_KEEP='0')
    assert 'DRY_RUN candidate=' not in result.stdout
    failed_rows(sandbox, [86401] * 3)
    result = run(sandbox, recent=False, RUNNER_WT_MAX_KEEP='0')
    assert result.stdout.count('DRY_RUN candidate=') == 3, result.stdout


@pytest.mark.parametrize('age,candidate', [(3599, False), (3601, False), (86399, False), (86400, True), (86401, True)])
def test_age_path_boundary_with_old_files(sandbox, age, candidate):
    failed_rows(sandbox, [age] * 3)
    result = run(sandbox, recent=False, RUNNER_WT_MAX_KEEP='0')
    assert (f'DRY_RUN candidate={sandbox[0][1]}' in result.stdout) == candidate, result.stdout


@pytest.mark.parametrize('stamp_kind', ['empty', 'future'])
def test_age_path_unknown_completion_preserves_in_db(sandbox, stamp_kind):
    stamp = '' if stamp_kind == 'empty' else str(FIXED_NOW + 86400)
    failed_rows(sandbox, [], stamps=[stamp] * 3)
    result = run(sandbox, recent=False, RUNNER_WT_MAX_KEEP='0')
    assert 'DRY_RUN candidate=' not in result.stdout


# ── 초 경계 변경을 의도적으로 주입: 같은 DB 행(stamp 고정)에서 스크립트 시계만 ±1초 움직인다 ─────────
# 실제 시계가 아니라 date 스텁 값이 판정을 바꾼다는 것을 결정적으로 보인다(실행 시각 flake 없음).
@pytest.mark.parametrize('retention,clock_shift,candidate', [
    (3600, 0, True), (3600, -1, False), (3600, +1, True),     # 3600 경계: 정확히 3600초부터 회수
    (3601, -1, True), (3599, 0, False), (3599, +1, True),     # 유효 나이 = age + shift: 3600 이상만 후보
])
def test_injected_clock_second_boundary_done(sandbox, retention, clock_shift, candidate):
    configure(sandbox, age=retention)  # stamp = FIXED_NOW - retention
    date = sandbox[3] / 'date'
    date.write_text(f'#!/bin/sh\necho {FIXED_NOW + clock_shift}\n')
    result = run(sandbox, recent=True)
    assert (f'DRY_RUN candidate={sandbox[0][0]}' in result.stdout) == candidate, result.stdout


@pytest.mark.parametrize('age,clock_shift,candidate', [
    (86400, 0, True), (86400, -1, False), (86399, +1, True), (86399, 0, False), (86401, -1, True),
])
def test_injected_clock_second_boundary_failed_24h(sandbox, age, clock_shift, candidate):
    """실패 계열의 24h(86400) 보존은 운영값 그대로 — 완화하지 않는다. 시계 ±1초로만 경계가 뒤집힌다."""
    failed_rows(sandbox, [age] * 3)
    (sandbox[3] / 'date').write_text(f'#!/bin/sh\necho {FIXED_NOW + clock_shift}\n')
    result = run(sandbox, recent=False, RUNNER_WT_MAX_KEEP='0')
    assert (f'DRY_RUN candidate={sandbox[0][1]}' in result.stdout) == candidate, result.stdout
