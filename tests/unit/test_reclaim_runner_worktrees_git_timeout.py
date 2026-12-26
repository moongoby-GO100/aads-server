"""RUNNER_WT_GIT_TIMEOUT 이 아카이브 git 호출(bundle·diff·ls-files)과 worktree remove 에도 전달되는지 고정한다.

모의 timeout 이 호출마다 "<제한초> <git 서브명령>" 을 기록한 뒤 실제 timeout 으로 넘긴다.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

# RECLAIM_SCRIPT_UNDER_TEST: 음성대조(원 후보 스크립트에서 새 예산 회귀가 실패하는지)용 경로 재정의.
SCRIPT = Path(os.environ.get("RECLAIM_SCRIPT_UNDER_TEST") or Path(__file__).resolve().parents[2] / "scripts/reclaim_runner_worktrees.sh")
_REAL_TIMEOUT = shutil.which("timeout")
# 경계 시험용 고정 시계: 스크립트의 `date +%s` 를 이 값으로 고정한다(실제 시각 흐름에 의존하지 않는다).
FIXED_NOW = 1_800_000_000
_REAL_DATE = shutil.which("date")


from tests.unit.test_reclaim_runner_worktrees import _git


@pytest.fixture
def dirty_unmerged(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "README").write_text("test\n")
    _git(repo, "add", "README")
    _git(repo, "commit", "-qm", "initial")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    job_id = f"runner-{uuid.uuid4().hex[:8]}"
    path = Path(f"/tmp/aads-wt-{job_id}")
    _git(repo, "worktree", "add", "--detach", str(path), "HEAD")
    (path / "unmerged.txt").write_text("x\n")
    _git(path, "add", "unmerged.txt")
    _git(path, "commit", "-qm", "unmerged")  # origin/main 에 없는 커밋 → bundle 필요
    (path / "README").write_text("dirty\n")  # 추적 파일 변경 → diff 필요
    (path / "untracked.txt").write_text("u\n")  # 미추적 → ls-files 필요
    old = os.stat(path).st_mtime - 25 * 3600
    for p in [path, *path.rglob("*")]:
        if ".git" not in p.parts[3:] and p.name != ".git":
            os.utime(p, (old, old), follow_symlinks=False)
    try:
        yield repo, path, job_id, tmp_path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _run(fixture, **extra_env):
    repo, path, job_id, tmp_path = fixture
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("python3", "git", "sed", "tail", "find", "du", "awk", "mktemp", "rm", "cat", "grep", "mv", "rmdir", "mkdir", "cp", "ls", "tr", "wc", "head", "sort", "flock"):
        found = shutil.which(name)
        if found and not (bin_dir / name).exists():
            (bin_dir / name).symlink_to(found)
    date_stub = bin_dir / "date"
    if not date_stub.exists():
        date_stub.write_text(
            "#!/bin/bash\n"
            f'[[ "$*" == "+%s" ]] && {{ echo {FIXED_NOW}; exit 0; }}\n'
            f'exec "{_REAL_DATE}" "$@"\n'
        )
        date_stub.chmod(0o755)
    log = tmp_path / "timeout.log"
    log.write_text("")
    stub = bin_dir / "timeout"
    stub.write_text(
        "#!/bin/bash\n"
        'while [[ "$1" == -k ]]; do shift 2; done\n'
        'lim="$1"; shift\n'
        'args=("$@"); sub=""\n'
        'for a in "${args[@]}"; do\n'
        '  case "$a" in git|-C|--git-dir=*|-*) ;; /*) ;; *) sub="$a"; break ;; esac\n'
        "done\n"
        f'[[ " ${{args[*]}} " == *" git "* ]] && echo "$lim $sub" >> "{log}"\n'
        f'exec "{_REAL_TIMEOUT}" "$lim" "$@"\n'
    )
    stub.chmod(0o755)
    for name in ("lsof", "docker"):
        s = bin_dir / name
        s.write_text("#!/bin/sh\nexit 1\n")
        s.chmod(0o755)
    psql = bin_dir / "psql"
    psql.write_text(f"#!/bin/sh\necho '{job_id}|error'\n")
    psql.chmod(0o755)
    env = os.environ | {
        "PATH": str(bin_dir),
        "RUNNER_WT_REPO": str(repo),
        "RUNNER_WT_RETENTION_HOURS": "24",
        "DRY_RUN": "0",
        "COMPOSE_DIR": str(tmp_path / "nocompose"),
        "RUNNER_WT_ENV_FILE": str(tmp_path / "runner.env"),
        "RUNNER_WT_ARCHIVE_DIR": str(tmp_path / "archive"),
        "RUNNER_WT_ONLY_JOB": job_id,
        "RUNNER_WT_LOCK_FILE": str(tmp_path / "reclaim.lock"),
        "RUNNER_WT_RETRY_DIR": str(tmp_path / "retry"),
        "RUNNER_WT_ONLY_STATUS": "error",
        "RUNNER_WT_ONLY_COMPLETED_AT": str(FIXED_NOW - 90000),
        "RUNNER_WT_ONLY_PHASE": "",
        "RUNNER_WT_ONLY_ERROR_DETAIL": "",
        "RUNNER_WT_ONLY_IS_REWORK": "0",
        "RUNNER_WT_TOTAL_BUDGET": "0",
    }
    for k in ("RUNNER_WT_GIT_TIMEOUT", "RUNNER_WT_ARCHIVE_GIT_TIMEOUT"):
        env.pop(k, None)
    env.update(extra_env)
    result = subprocess.run(["/bin/bash", str(SCRIPT)], env=env, text=True, capture_output=True, timeout=60, check=False)
    calls = [line.split(" ", 1) for line in log.read_text().splitlines()]
    return result, calls


def _limits(calls, sub):
    return {lim for lim, s in calls if s == sub}


def test_operator_timeout_applies_to_archive_and_remove(dirty_unmerged):
    result, calls = _run(dirty_unmerged, RUNNER_WT_GIT_TIMEOUT="10")
    assert result.returncode == 0, result.stderr
    for sub in ("bundle", "diff", "ls-files", "read-tree", "add", "worktree"):
        assert _limits(calls, sub) == {"10"}, (sub, calls, result.stderr)
    assert set(lim for lim, _ in calls) == {"10"}, calls
    assert not dirty_unmerged[1].exists()


def test_archive_default_is_90_and_other_calls_60(dirty_unmerged):
    result, calls = _run(dirty_unmerged)
    assert result.returncode == 0, result.stderr
    for sub in ("bundle", "diff", "ls-files", "read-tree", "add"):
        assert _limits(calls, sub) == {"90"}, (sub, calls)
    for sub in ("status", "rev-parse", "worktree"):
        assert _limits(calls, sub) == {"60"}, (sub, calls)


def test_archive_var_only_changes_archive_calls(dirty_unmerged):
    result, calls = _run(dirty_unmerged, RUNNER_WT_ARCHIVE_GIT_TIMEOUT="33")
    assert result.returncode == 0, result.stderr
    for sub in ("bundle", "diff", "ls-files", "read-tree", "add"):
        assert _limits(calls, sub) == {"33"}, (sub, calls)
    assert _limits(calls, "worktree") == {"60"}


def test_operator_timeout_wins_over_archive_var(dirty_unmerged):
    result, calls = _run(dirty_unmerged, RUNNER_WT_GIT_TIMEOUT="10", RUNNER_WT_ARCHIVE_GIT_TIMEOUT="33")
    assert result.returncode == 0, result.stderr
    assert set(lim for lim, _ in calls) == {"10"}, calls


def test_no_hardcoded_90_timeout_remains():
    text = SCRIPT.read_text()
    assert "RUNNER_WT_GIT_TIMEOUT=90" not in text
    assert "timeout 90" not in text


def wrapper_run(tmp_path, rc, **settings):
    """Exercise the real wrapper in isolation, with deterministic command failures."""
    source = SCRIPT.read_text()
    wrapper = source[source.index('budget_expired=0 _cap_secs=0'):source.index('_budget_exhausted() {')]
    wrapper += source[source.index('_wt_rc=0 _wt_reason='):source.index('# Archive local work, then remove')]
    log = tmp_path / 'calls'
    fake = tmp_path / 'git'
    fake.write_text(f'#!/bin/sh\necho called >> "{log}"\necho "${{FAIL_MESSAGE:-git failed}}" >&2\n${{FAIL_DELAY:+sleep "$FAIL_DELAY"}}\nexit {rc}\n')
    fake.chmod(0o755)
    env = os.environ | {'PATH': str(tmp_path) + ':' + os.environ['PATH']} | settings
    body = wrapper + '\n_wt_git answer status; result=$?; _wt_git_fail_desc; echo; exit "$result"\n'
    result = subprocess.run(['/bin/bash', '-c', body], env=env, capture_output=True, text=True, timeout=10)
    return result, log.read_text().splitlines() if log.exists() else []


@pytest.mark.parametrize('rc,count,reason', [(124, 2, 'timeout'), (128, 1, 'git_error')])
def test_retry_only_timeout(tmp_path, rc, count, reason):
    result, calls = wrapper_run(tmp_path, rc)
    assert len(calls) == count
    assert f'rc={rc} reason={reason}' in result.stdout
    assert 'git failed' in result.stdout


def test_budget_prevents_even_first_call(tmp_path):
    result, calls = wrapper_run(tmp_path, 124, RUNNER_WT_TOTAL_BUDGET='1')
    assert not calls
    assert 'reason=budget' in result.stdout


def test_budget_prevents_retry(tmp_path):
    result, calls = wrapper_run(tmp_path, 124, RUNNER_WT_GIT_TIMEOUT='1',
                                RUNNER_WT_TOTAL_BUDGET='6', FAIL_DELAY='3')
    assert len(calls) == 1
    assert 'reason=budget' in result.stdout


def test_secret_diagnostic_masked(tmp_path):
    result, _ = wrapper_run(tmp_path, 128, FAIL_MESSAGE='password=do-not-log')
    assert 'do-not-log' not in result.stdout
    assert '[redacted credential diagnostic]' in result.stdout


def test_immediate_done_cannot_bypass_hour(dirty_unmerged):
    result, _ = _run(dirty_unmerged, RUNNER_WT_ONLY_STATUS='done')
    assert 'result=preserved_unverified_done' in result.stdout
    assert dirty_unmerged[1].exists()


def test_budget_preserves_registered_worktree(dirty_unmerged):
    result, calls = _run(dirty_unmerged, RUNNER_WT_TOTAL_BUDGET='1')
    assert not calls
    assert dirty_unmerged[1].exists()
    assert 'rc=124 reason=budget' in result.stderr


# ── 즉시 회수 모드의 실패 작업 최소 24h 보존 (실제 Git fixture, 고정 시계 FIXED_NOW) ─────────────
@pytest.mark.parametrize("age", [3599, 3601, 86399])
@pytest.mark.parametrize("status", ["error", "cancelled", "failed"])
def test_immediate_mode_preserves_failed_before_24h(dirty_unmerged, status, age):
    _, path, job_id, tmp_path = dirty_unmerged
    result, _ = _run(
        dirty_unmerged,
        RUNNER_WT_ONLY_STATUS=status,
        RUNNER_WT_ONLY_COMPLETED_AT=str(FIXED_NOW - age),
    )
    assert result.returncode == 0, result.stderr
    assert "result=preserved_retention" in result.stdout, result.stdout
    assert "reclaimed=0" in result.stdout and "archived=0" in result.stdout
    assert path.is_dir()
    assert not (tmp_path / "archive").exists()  # 아무것도 아카이브·삭제하지 않는다


@pytest.mark.parametrize("age", [86400, 86401])
def test_immediate_mode_removes_at_and_after_24h_boundary(dirty_unmerged, age):
    """정확히 86400초(경계 포함)부터 회수 — 고정 시계라 실행 준비 시간에 흔들리지 않는다."""
    _, path, _, _ = dirty_unmerged
    result, _ = _run(dirty_unmerged, RUNNER_WT_ONLY_COMPLETED_AT=str(FIXED_NOW - age))
    assert "result=removed" in result.stdout, result.stdout
    assert not path.exists()


@pytest.mark.parametrize("completed", [None, "", "abc", "0", "future"])
def test_immediate_mode_unknown_completion_preserves(dirty_unmerged, completed):
    _, path, _, tmp_path = dirty_unmerged
    extra = {}
    if completed == "future":
        extra["RUNNER_WT_ONLY_COMPLETED_AT"] = str(FIXED_NOW + 5 * 86400)
    elif completed is None:
        extra["RUNNER_WT_ONLY_COMPLETED_AT"] = ""
    else:
        extra["RUNNER_WT_ONLY_COMPLETED_AT"] = completed
    result, _ = _run(dirty_unmerged, **extra)
    assert "result=preserved_retention" in result.stdout, result.stdout
    assert path.is_dir() and not (tmp_path / "archive").exists()


def test_immediate_mode_after_24h_archives_then_removes(dirty_unmerged):
    """24h(86400초) 이후에는 기존 안전 아카이브(번들·패치·미추적 목록) 뒤 삭제가 그대로 동작한다."""
    _, path, job_id, tmp_path = dirty_unmerged
    result, _ = _run(dirty_unmerged, RUNNER_WT_ONLY_COMPLETED_AT=str(FIXED_NOW - 86401))
    assert result.returncode == 0, result.stderr
    assert "result=removed" in result.stdout, result.stdout
    assert not path.exists()
    archive = tmp_path / "archive"
    for suffix in ("bundle", "dirty.patch", "untracked.list", "dirty-full.patch"):
        assert (archive / f"{job_id}.{suffix}").is_file(), suffix
    assert "dirty" in (archive / f"{job_id}.dirty-full.patch").read_text()


def test_immediate_mode_marker_still_preserves_after_24h(dirty_unmerged):
    _, path, _, tmp_path = dirty_unmerged
    (path / ".preserve").touch()
    result, _ = _run(dirty_unmerged, RUNNER_WT_ONLY_COMPLETED_AT=str(FIXED_NOW - 86401))
    assert "result=preserved_marker" in result.stdout, result.stdout
    assert path.is_dir()


# ── 단일 실행 시간 예산(RUNNER_WT_TOTAL_BUDGET): Git 외 검사(프로세스·find·du·fuser 반복)에도 적용 ──────
# 운영 270초를 실제로 기다리지 않는다. ① 기본값(unset) 경계는 스크립트 사본의 _path_busy 진입에서 SECONDS 를
# 269 로 주입하는 빠른 시계 시험, ② 실제 느린 명령 + 작은 명시 예산은 실시간 시험으로 고정한다.
# 주입 시험의 근거는 '시계 주입'이며 운영 273초 실측이 아니다.


def _make_old_worktrees(tmp_path, names):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "README").write_text("test\n")
    _git(repo, "add", "README")
    _git(repo, "commit", "-qm", "initial")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    prefix = uuid.uuid4().hex[:8]
    paths = {}
    for name in names:
        job_id = f"runner-{prefix}-{name}"
        path = Path(f"/tmp/aads-wt-{job_id}")
        _git(repo, "worktree", "add", "--detach", str(path), "HEAD")
        for i in range(6):  # fuser 반복 대상 파일을 늘린다
            (path / f"f{i}.txt").write_text("x\n")
        old = time.time() - 30 * 3600
        for p in [path, *path.rglob("*")]:
            os.utime(p, (old, old), follow_symlinks=False)
        paths[name] = (job_id, path)
    return repo, prefix, paths


@pytest.fixture
def budget_env(tmp_path):
    made = {}

    def build(names=("a", "b", "c")):
        repo, prefix, paths = _make_old_worktrees(tmp_path, names)
        made.update(paths)
        return repo, prefix, paths

    yield build
    for _, path in made.values():
        shutil.rmtree(path, ignore_errors=True)


def _bin(tmp_path, repo, paths, *, stubs=None, probe="lsof", ignore_term=False):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("python3", "git", "sed", "tail", "date", "find", "du", "awk", "mktemp", "rm", "cat",
                 "grep", "mv", "rmdir", "mkdir", "sleep", "cp", "ls", "tr", "wc", "head", "sort", "flock"):
        found = shutil.which(name)
        target = bin_dir / name
        if found and not target.exists():
            target.symlink_to(found)
    # timeout 은 실제 것을 그대로 쓴다(자식 종료를 실제로 확인해야 한다).
    (bin_dir / "timeout").symlink_to(_REAL_TIMEOUT) if not (bin_dir / "timeout").exists() else None
    rows = "\n".join(f"{job}|error|done|{int(time.time()) - 90000}|" for job, _ in paths.values())
    for name, body in {"docker": "exit 1", "psql": f"cat <<'ROWS'\n{rows}\nROWS"}.items():
        (bin_dir / name).write_text("#!/bin/sh\n" + body + "\n")
        (bin_dir / name).chmod(0o755)
    pidfile = tmp_path / "slow.pids"
    pidfile.write_text("")
    slow = f'echo $$ >> "{pidfile}"; exec sleep 30'
    if ignore_term:
        # TERM 을 무시하고 TERM 을 무시하는 손자(sleep)까지 만든다 — KILL 로만 끝난다. 모든 pid 를 기록한다.
        slow = f'trap "" TERM; echo $$ >> "{pidfile}"; sleep 25 & echo $! >> "{pidfile}"; wait; exit 0'
    fast = "exit 1"
    # 모든 후보 경로에서 느리게 만든다(어느 후보에서든 예산이 소진되면 진행 중·남은 후보가 모두 보존돼야 한다).
    def gate(slow_when):
        return f'case "$*" in *{slow_when}*) {slow} ;; esac\n'
    for name in ("lsof", "fuser"):
        (bin_dir / name).unlink(missing_ok=True)
    if probe == "lsof":
        (bin_dir / "lsof").write_text("#!/bin/bash\n" + (gate("/tmp/aads-wt-runner-") if stubs == "lsof" else "") + fast + "\n")
        (bin_dir / "lsof").chmod(0o755)
    else:
        (bin_dir / "fuser").write_text("#!/bin/bash\n" + (gate("/tmp/aads-wt-runner-") if stubs == "fuser" else "") + fast + "\n")
        (bin_dir / "fuser").chmod(0o755)
    if stubs == "find":
        (bin_dir / "find").unlink()
        (bin_dir / "find").write_text(f'#!/bin/bash\ncase "$*" in *-print0*/tmp/aads-wt-runner-*|*/tmp/aads-wt-runner-*-print0*) {slow} ;; esac\nexec "{shutil.which("find")}" "$@"\n')
        (bin_dir / "find").chmod(0o755)
    if stubs == "git":
        real_git = shutil.which("git")
        (bin_dir / "git").unlink()
        (bin_dir / "git").write_text(f'#!/bin/bash\ncase "$*" in *" status "*) {slow} ;; esac\nexec "{real_git}" "$@"\n')
        (bin_dir / "git").chmod(0o755)
    if stubs == "psql":
        (bin_dir / "psql").write_text(f'#!/bin/bash\n{slow}\n')
        (bin_dir / "psql").chmod(0o755)
    if stubs == "du":
        (bin_dir / "du").unlink()
        (bin_dir / "du").write_text(f'#!/bin/bash\n{slow}\n')
        (bin_dir / "du").chmod(0o755)
    return bin_dir, pidfile


def _glob_run(tmp_path, repo, prefix, bin_dir, *, script=None, **extra_env):
    env = os.environ | {
        "PATH": str(bin_dir),
        "RUNNER_WT_REPO": str(repo),
        "RUNNER_WT_GLOB": f"/tmp/aads-wt-runner-{prefix}-*",
        "RECLAIM_V2_ENABLE_FILE": str(bin_dir / "psql"),
        "RUNNER_WT_LOCK_FILE": str(tmp_path / "reclaim.lock"),
        "RUNNER_WT_RETRY_DIR": str(tmp_path / "retry"),
        "RUNNER_WT_RETENTION_HOURS": "24",
        "RUNNER_TEMP_PG_REAP": "0",
        "DRY_RUN": "0",
        "COMPOSE_DIR": str(tmp_path / "nocompose"),
        "RUNNER_WT_ENV_FILE": str(tmp_path / "runner.env"),
        "RUNNER_WT_ARCHIVE_DIR": str(tmp_path / "archive"),
        "RUNNER_WT_MAX_KEEP": "0",
    }
    for k in ("RUNNER_WT_TOTAL_BUDGET", "RUNNER_WT_GIT_TIMEOUT", "RUNNER_WT_ARCHIVE_GIT_TIMEOUT"):
        env.pop(k, None)
    env.update(extra_env)
    return _guarded(["/bin/bash", str(script or SCRIPT)], env)


HARD_CAP = 40  # 시험 자체의 외부 강제종료 상한(초). 후보가 예산을 어겨도 시험 프로세스가 남지 않는다.


def _guarded(cmd, env, hard_cap=HARD_CAP):
    """새 세션에서 실행하고 hard_cap 초를 넘기면 그룹째 KILL 한다. 끝나면(finally) 남은 그룹도 정리한다."""
    import signal
    started = time.monotonic()
    proc = subprocess.Popen(cmd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        try:
            out, err = proc.communicate(timeout=hard_cap)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            out, err = proc.communicate()
            err += f"\n[test-hard-cap] killed after {hard_cap}s"
            proc.returncode = 999
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    result = subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    return result, time.monotonic() - started


def _injected_script(tmp_path, at="_path_busy() {\n", seconds=269):
    """구현 로직은 그대로 두고 지정 함수 진입에서 SECONDS 만 주입한 스크립트 사본 + 종료 시 SECONDS 출력 trap."""
    text = SCRIPT.read_text()
    assert text.count(at) == 1
    text = text.replace(at, at + f"    SECONDS={seconds}\n", 1)
    text = text.replace("set -euo pipefail\n", "set -euo pipefail\ntrap 'echo \"exit_SECONDS=$SECONDS\" >&2' EXIT\n", 1)
    out = tmp_path / "reclaim_injected.sh"
    out.write_text(text)
    return out


def _alive(pidfile):
    return [pid for pid in pidfile.read_text().split() if Path(f"/proc/{pid}").exists()]


@pytest.mark.parametrize("dry", ["0", "1"])
@pytest.mark.parametrize("probe", ["lsof", "fuser"])
def test_default_budget_boundary_stops_nongit_probe_with_injected_clock(tmp_path, budget_env, probe, dry):
    """RUNNER_WT_TOTAL_BUDGET 미설정(기본 270) + _path_busy 진입 SECONDS=269: 느린 프로세스 검사가 예산을 넘기지 않는다."""
    repo, prefix, paths = budget_env()
    bin_dir, pidfile = _bin(tmp_path, repo, paths, stubs=probe, probe=probe)
    # 모든 후보 경로에서 느리게: 게이트 문자열을 '-' 로 바꾼 대신 b 만 느리므로 b 만 남기고 a/c 는 제외한다.
    for name in ("a", "c"):
        shutil.rmtree(paths[name][1], ignore_errors=True)
        subprocess.run(["git", "-C", str(repo), "worktree", "prune"], check=True)
    result, elapsed = _glob_run(tmp_path, repo, prefix, bin_dir, script=_injected_script(tmp_path), DRY_RUN=dry)
    assert result.returncode == 0, result.stderr
    assert paths["b"][1].is_dir(), result.stdout
    assert "removed=" not in result.stdout and "DRY_RUN candidate" not in result.stdout, result.stdout
    assert "time budget exhausted" in result.stdout, result.stdout
    exit_seconds = int(result.stderr.split("exit_SECONDS=")[1].split()[0])
    assert exit_seconds <= 272, (exit_seconds, result.stderr)  # 원 후보는 fuser 파일 순회로 273 이상
    assert elapsed < 20, elapsed
    assert not _alive(pidfile)


@pytest.mark.parametrize("slow", ["lsof", "fuser", "find", "du"])
def test_small_explicit_budget_real_slow_command_preserves_and_stops(tmp_path, budget_env, slow):
    """조회 최소 5초와 종료 유예 1초를 확보한 뒤 느린 명령이 실제로 실행되는지 확인한다."""
    repo, prefix, paths = budget_env()
    bin_dir, pidfile = _bin(tmp_path, repo, paths, stubs=slow, probe="fuser" if slow in ("fuser", "find") else "lsof")
    # 느린 검사 직전의 잔여 시간을 고정해 CI의 Git 준비 시간과 분리한다.
    entry = "_du_measure() {\n" if slow == "du" else "_path_busy() {\n"
    script = _injected_script(tmp_path, at=entry, seconds=3)
    result, elapsed = _glob_run(tmp_path, repo, prefix, bin_dir, script=script,
                                RUNNER_WT_TOTAL_BUDGET="9", RUNNER_WT_GIT_TIMEOUT="1")
    assert result.returncode == 0, result.stderr
    assert elapsed < 9 + 6, (elapsed, result.stdout, result.stderr)
    for name in ("a", "b", "c"):
        assert paths[name][1].is_dir(), (name, result.stdout, result.stderr)
    assert "removed=" not in result.stdout, result.stdout
    assert "time budget exhausted" in result.stdout, result.stdout
    assert pidfile.read_text().split(), f"{slow} probe was never called"
    assert not _alive(pidfile), "느린 자식이 종료되지 않았다"


def test_budget_expiry_during_archive_never_removes_unverified_worktree(tmp_path, budget_env):
    """아카이브 도중 예산이 만료되면 worktree 를 지우지 않고 부분 산출물도 archive_dir 에 남기지 않는다."""
    repo, prefix, paths = budget_env(("a",))
    bin_dir, _ = _bin(tmp_path, repo, paths)
    job_id, path = paths["a"]
    (path / "dirty.txt").write_text("dirty\n")  # 미추적 → 아카이브 필요
    (path / "README").write_text("changed\n")
    old = time.time() - 30 * 3600
    os.utime(path, (old, old))
    for name in ("dirty.txt", "README"):  # 방금 쓴 파일이 '최근 변경'으로 보이지 않게 다시 오래된 시각으로
        os.utime(path / name, (old, old))
    real_git = shutil.which("git")
    (bin_dir / "git").unlink()
    (bin_dir / "git").write_text(
        f'#!/bin/bash\ncase "$*" in *bundle*|*"diff "*|*ls-files*|*read-tree*|*" add "*) sleep 1.5 ;; esac\nexec "{real_git}" "$@"\n')
    (bin_dir / "git").chmod(0o755)
    result, elapsed = _glob_run(tmp_path, repo, prefix, bin_dir, RUNNER_WT_TOTAL_BUDGET="17", RUNNER_WT_GIT_TIMEOUT="2")
    assert result.returncode == 0, result.stderr
    assert path.is_dir() and (path / "dirty.txt").read_text() == "dirty\n", result.stdout
    archive = tmp_path / "archive"
    assert not archive.exists() or not [p for p in archive.iterdir()], list(archive.iterdir())
    assert "reason=budget" in result.stderr or "time budget" in result.stderr, (result.stdout, result.stderr)
    assert elapsed < 17 + 6, elapsed


def test_budget_zero_means_unlimited_even_with_injected_clock(tmp_path, budget_env):
    """RUNNER_WT_TOTAL_BUDGET=0 은 기존 무제한 의미를 유지한다 — SECONDS 주입에도 예산 보존이 일어나지 않는다."""
    repo, prefix, paths = budget_env(("a",))
    bin_dir, _ = _bin(tmp_path, repo, paths)
    result, _ = _glob_run(tmp_path, repo, prefix, bin_dir, script=_injected_script(tmp_path), RUNNER_WT_TOTAL_BUDGET="0")
    assert result.returncode == 0, result.stderr
    assert not paths["a"][1].exists(), (result.stdout, result.stderr)
    assert "time budget exhausted" not in result.stdout


# ── TERM 을 무시하는 프로세스 + 손자: timeout -k 로 전체 예산 안에 KILL 되고 후보는 보존된다 ─────────────
# 원 후보(ab1b45f8)는 `timeout N` 에 -k 가 없어 TERM 을 무시하는 명령이 sleep 이 끝날 때까지 예산을 넘겨 붙잡았다.
# 아래는 실제 Git fixture 에 TERM 무시 probe 를 꽂고, 작은 명시 예산에서 전체 종료시간·rc·보존·자식 생존을 잰다.
# 운영 기본 270초를 실제로 기다린 실측이 아니다(기본값 경계는 아래 시계 주입 시험이 따로 본다).

def _wait_dead(pidfile, secs=2.0):
    end = time.monotonic() + secs
    while time.monotonic() < end and _alive(pidfile):
        time.sleep(0.1)
    return _alive(pidfile)


@pytest.fixture
def pid_cleanup():
    pidfiles = []
    yield pidfiles
    for pf in pidfiles:  # 시험이 실패해도 TERM 무시 프로세스를 남기지 않는다.
        for pid in pf.read_text().split():
            try:
                os.kill(int(pid), 9)
            except (ProcessLookupError, ValueError):
                pass


@pytest.mark.parametrize("slow", ["lsof", "fuser", "find", "du", "git", "psql"])
def test_term_ignoring_probe_is_killed_within_total_budget(tmp_path, budget_env, pid_cleanup, slow):
    repo, prefix, paths = budget_env()
    bin_dir, pidfile = _bin(tmp_path, repo, paths, stubs=slow, probe="fuser" if slow in ("fuser", "find") else "lsof", ignore_term=True)
    pid_cleanup.append(pidfile)
    script = None
    if slow in ("lsof", "fuser", "find", "du"):
        entry = "_du_measure() {\n" if slow == "du" else "_path_busy() {\n"
        script = _injected_script(tmp_path, at=entry, seconds=3)
    result, elapsed = _glob_run(tmp_path, repo, prefix, bin_dir, script=script,
                                RUNNER_WT_TOTAL_BUDGET="9", RUNNER_WT_GIT_TIMEOUT="1")
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    assert elapsed < 9 + 2.5, (slow, elapsed, result.stdout, result.stderr)
    for name in ("a", "b", "c"):
        assert paths[name][1].is_dir(), (name, result.stdout, result.stderr)
    assert "removed=" not in result.stdout and "reclaimed=0" in result.stdout, result.stdout
    assert pidfile.read_text().split(), "probe 가 실제로 실행되지 않았다 — 시험이 무의미"
    assert not _wait_dead(pidfile), (slow, "자식/손자가 남았다")


def test_term_ignoring_git_reports_timeout_reason_not_git_error(tmp_path, budget_env, pid_cleanup):
    """KILL 로 끝난 git(rc 137)은 재시도 없이 reason=killed 로 보존 경로를 탄다(git_error 로 오분류하지 않는다)."""
    repo, prefix, paths = budget_env(("a",))
    bin_dir, pidfile = _bin(tmp_path, repo, paths, stubs="git", ignore_term=True)
    pid_cleanup.append(pidfile)
    result, elapsed = _glob_run(tmp_path, repo, prefix, bin_dir, RUNNER_WT_TOTAL_BUDGET="6", RUNNER_WT_GIT_TIMEOUT="1")
    assert result.returncode == 0, result.stderr
    assert paths["a"][1].is_dir()
    # 12-01 수정: 137 은 timeout 재시도 대상이 아니다 → reason=killed (보존 단언은 유지, 사유 단언만 새 동작).
    assert ("reason=killed" in result.stderr or "reason=timeout" in result.stderr
            or "reason=budget" in result.stderr), result.stderr
    assert "reason=git_error" not in result.stderr, result.stderr
    assert elapsed < 6 + 2.5, elapsed
    assert not _wait_dead(pidfile)


def _count_status_calls(tmp_path, budget_env, rc):
    """git status 호출을 세고 rc 로 종료하는 stub 으로 한 번 돌려 (호출 수, 결과, 경로)를 돌려준다."""
    repo, prefix, paths = budget_env(("a",))
    bin_dir, _ = _bin(tmp_path, repo, paths)
    real_git = shutil.which("git")
    calls = tmp_path / "status_calls.log"
    (bin_dir / "git").unlink()
    (bin_dir / "git").write_text(
        f'#!/bin/bash\ncase "$*" in *" status "*) echo x >> "{calls}"; exit {rc} ;; esac\nexec "{real_git}" "$@"\n')
    (bin_dir / "git").chmod(0o755)
    result, _ = _glob_run(tmp_path, repo, prefix, bin_dir, RUNNER_WT_TOTAL_BUDGET="30", RUNNER_WT_GIT_TIMEOUT="5")
    n = len(calls.read_text().split()) if calls.exists() else 0
    return n, result, paths["a"][1]


@pytest.mark.parametrize("rc", [137, 143])
def test_git_killed_rc_137_143_is_not_retried_and_preserves(tmp_path, budget_env, rc):
    """지적 ①: 137(KILL)·143(TERM 신호)은 재시도 0회(호출 정확히 1회) + reason=killed + 후보 보존."""
    n, result, path = _count_status_calls(tmp_path, budget_env, rc)
    assert result.returncode == 0, result.stderr
    assert n == 1, (n, result.stderr)
    assert path.is_dir(), (result.stdout, result.stderr)
    assert f"rc={rc} reason=killed" in result.stderr, result.stderr
    assert "removed=" not in result.stdout, result.stdout


def test_git_timeout_rc_124_is_retried_once_and_preserves(tmp_path, budget_env):
    """rc 124 는 기존처럼 제한 재시도(2회)하고 후보를 보존한다."""
    n, result, path = _count_status_calls(tmp_path, budget_env, 124)
    assert result.returncode == 0, result.stderr
    assert n == 2, (n, result.stderr)
    assert path.is_dir(), (result.stdout, result.stderr)
    assert "reason=timeout" in result.stderr, result.stderr


def test_scratch_sweep_kills_term_ignoring_nested_find_within_budget(tmp_path, budget_env, pid_cleanup):
    """scratch 청소의 python 중첩 subprocess(find)도 TERM 을 무시하면 그룹째 KILL 되고 전체 예산 안에 끝난다."""
    repo, prefix, paths = budget_env(("a",))
    bin_dir, pidfile = _bin(tmp_path, repo, paths)
    pid_cleanup.append(pidfile)
    root = (tmp_path / "scratch").resolve()
    root.mkdir()
    victim = root / "go100-review-victim"
    victim.mkdir()
    (victim / "x").write_text("x\n")
    old = time.time() - 100 * 3600
    os.utime(victim / "x", (old, old))
    os.utime(victim, (old, old))
    real_find = shutil.which("find")
    (bin_dir / "find").unlink()
    (bin_dir / "find").write_text(
        f'#!/bin/bash\ncase "$*" in *go100-review-victim*) trap "" TERM; echo $$ >> "{pidfile}"; sleep 25 & echo $! >> "{pidfile}"; wait; exit 0 ;; esac\n'
        f'exec "{real_find}" "$@"\n')
    (bin_dir / "find").chmod(0o755)
    result, elapsed = _glob_run(tmp_path, repo, prefix, bin_dir, RUNNER_WT_TOTAL_BUDGET="8", RUNNER_WT_GIT_TIMEOUT="2",
                                RUNNER_SCRATCH_RECLAIM="1", RUNNER_SCRATCH_ROOT=str(root))
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert victim.is_dir() and (victim / "x").exists(), "만료/검사 실패 후 scratch 를 삭제했다"
    assert pidfile.read_text().split(), "nested find 가 실행되지 않았다"
    assert elapsed < 8 + 2.5, (elapsed, result.stdout, result.stderr)
    assert not _wait_dead(pidfile)


def _budget_cap_fn():
    """_budget_cap 사본. SECONDS(실시간으로 흐르는 쉘 시계)를 고정 변수 FIXED_S 로 바꿔 경계 시험을 결정적으로 만든다."""
    text = SCRIPT.read_text()
    start = text.index("budget_expired=0 _cap_secs=0")
    end = text.index("_budget_exhausted() {")
    return text[start:end].replace("SECONDS", "FIXED_S")


@pytest.mark.parametrize("seconds", list(range(0, 272)))
def test_budget_cap_never_yields_zero_and_includes_kill_grace(seconds):
    """기본 270(unset) + SECONDS 주입: TERM 시한 + KILL 유예가 항상 잔여 예산 안이고, timeout 0(무제한)은 나오지 않는다."""
    body = _budget_cap_fn() + f'\nFIXED_S={seconds}\nunset RUNNER_WT_TOTAL_BUDGET\nif _budget_cap 240; then echo "ok $_cap_secs $_kill_grace"; else echo "expired $_cap_secs"; fi\n'
    out = subprocess.run(["/bin/bash", "-c", body], capture_output=True, text=True, timeout=10).stdout.split()
    left = 270 - seconds
    if out[0] == "ok":
        cap, grace = int(out[1]), int(out[2])
        assert cap >= 1 and grace >= 1
        assert cap + grace <= left, (seconds, out)
        assert cap == min(240, left - grace)
    else:
        assert left - 1 < 1 and out[1] == "0", (seconds, out)


def test_budget_cap_zero_total_stays_unlimited_but_nonzero_cap():
    body = _budget_cap_fn() + '\nFIXED_S=9999\nRUNNER_WT_TOTAL_BUDGET=0\n_budget_cap 15 && echo "ok $_cap_secs"\n'
    assert subprocess.run(["/bin/bash", "-c", body], capture_output=True, text=True, timeout=10).stdout.split() == ["ok", "15"]


# ── 개별 검사(du) 실패는 정상값으로 숨기지 않고 후보를 보존한다 (R: reclaim.probe_failure_allows_removal) ──────────
# 총예산은 충분히 남긴다(270초). 만료가 아니라 "검사 하나의 실패" 만 주입한다.
import hashlib


def _tree_digest(root):
    """tracked/dirty/untracked 내용과 상대경로를 모두 포함한 해시(.git 링크 파일 포함)."""
    h = hashlib.sha256()
    for p in sorted(root.rglob("*"), key=lambda x: str(x)):
        if p.is_symlink() or p.is_dir():
            continue
        h.update(str(p.relative_to(root)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


# 모드: 종료코드와 stdout 을 지정한다. partial 은 출력 후 실패, malformed/empty 는 rc 0 이지만 형식이 틀리다.
_DU_FAIL_MODES = {
    "rc1": ("", 1),
    "rc124": ("", 124),
    "rc137": ("", 137),
    "partial_then_fail": ("12\\tpartial\\n", 1),
    "malformed": ("abc\\t/x\\n", 0),
    "empty": ("", 0),
}


def _install_probe_stubs(tmp_path, kind, mode):
    """kind: size(du -sm) | archive(du -sk). git 호출도 기록해 worktree remove 호출 여부를 본다."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    real_du, real_git = shutil.which("du"), shutil.which("git")
    flag = {"size": "-sm", "archive": "-sk"}[kind]
    out, rc = _DU_FAIL_MODES.get(mode, ("", 0))
    if mode == "ok":
        body = f'exec "{real_du}" "$@"\n'
    else:
        body = f"printf '{out}'\nexit {rc}\n"
    du = bin_dir / "du"
    du.write_text(f'#!/bin/bash\n[[ "$1" == {flag} ]] || exec "{real_du}" "$@"\n{body}')
    du.chmod(0o755)
    glog = tmp_path / "git_calls.log"
    git = bin_dir / "git"
    git.write_text(f'#!/bin/bash\necho "$*" >> "{glog}"\nexec "{real_git}" "$@"\n')
    git.chmod(0o755)
    return glog


def _registered(repo, path):
    out = subprocess.run([shutil.which("git"), "-C", str(repo), "worktree", "list", "--porcelain"],
                         capture_output=True, text=True, check=True).stdout
    return f"worktree {path}" in out.splitlines()


@pytest.mark.parametrize("mode", list(_DU_FAIL_MODES))
@pytest.mark.parametrize("kind", ["size", "archive"])
def test_du_probe_failure_preserves_candidate(dirty_unmerged, kind, mode):
    repo, path, job_id, tmp_path = dirty_unmerged
    glog = _install_probe_stubs(tmp_path, kind, mode)
    before = _tree_digest(path)
    result, _ = _run(dirty_unmerged, RUNNER_WT_TOTAL_BUDGET="270")
    assert result.returncode == 0, result.stderr
    assert path.is_dir() and _registered(repo, path), result.stderr
    assert _tree_digest(path) == before
    assert (path / "untracked.txt").read_text() == "u\n"
    assert (path / "README").read_text() == "dirty\n"
    assert "worktree remove" not in glog.read_text(), glog.read_text()
    assert "removed=" not in result.stdout
    # 실패 로그에 probe 종류가 남고(예산 만료 사유가 아니다), 부분 아카이브는 남지 않는다.
    expected = "kind=size_du" if kind == "size" else "kind=archive_du"
    assert expected in result.stderr, result.stderr
    assert "time budget exhausted" not in result.stderr
    archive = tmp_path / "archive"
    assert not archive.exists() or not any(archive.iterdir()), list(archive.rglob("*"))


@pytest.mark.parametrize("kind", ["size", "archive"])
def test_du_probe_ok_control_still_reclaims(dirty_unmerged, kind):
    repo, path, job_id, tmp_path = dirty_unmerged
    glog = _install_probe_stubs(tmp_path, kind, "ok")
    result, _ = _run(dirty_unmerged, RUNNER_WT_TOTAL_BUDGET="270")
    assert result.returncode == 0, result.stderr
    assert not path.exists() and not _registered(repo, path), result.stderr
    assert "worktree remove" in glog.read_text()
    assert any((tmp_path / "archive").iterdir())


# ── rc=0 이지만 레코드가 틀린 du 출력은 삭제 근거가 아니다 (reclaim.du_missing_path_accepted) ──────────
# 변형은 실제 du 출력($real)을 가공해 만든다. 종료코드는 모두 0 이다 — 실패 rc 가 아니라 "성공처럼 보이는 오출력" 이 대상이다.
_DU_RECORD_MODES = {
    # 지시서의 정확한 두 반례: size 는 stdout='0', archive 는 stdout='0 \n0 '.
    "counterexample_missing_path": {"size": "printf '0'", "archive": "printf '0 \\n0 '"},
    "whitespace_only_path": {"size": "printf '0\\t \\n'", "archive": "printf '0\\t \\n0\\t \\n'"},
    "other_path": {"size": "printf '%s\\n' \"$real\" | sed 's#\\t.*#\\t/other#'", "archive": "printf '%s\\n' \"$real\" | sed 's#\\t.*#\\t/other#'"},
    "duplicate_path": {"size": "l1=\"$(printf '%s\\n' \"$real\" | head -1)\"; printf '%s\\n%s\\n' \"$l1\" \"$l1\"",
                       "archive": "l1=\"$(printf '%s\\n' \"$real\" | head -1)\"; printf '%s\\n%s\\n' \"$l1\" \"$l1\""},
    "missing_record": {"size": "printf ''", "archive": "printf '%s\\n' \"$real\" | head -1"},
    "extra_row": {"size": "printf '%s\\n5\\t/extra\\n' \"$real\"", "archive": "printf '%s\\n5\\t/extra\\n' \"$real\""},
    "garbage_suffix": {"size": "printf '%sX\\n' \"$real\"", "archive": "printf '%sX\\n' \"$real\""},
    "blank_row": {"size": "printf '%s\\n\\n' \"$real\"", "archive": "printf '%s\\n\\n' \"$real\""},
    "oversize_integer": {"size": "printf '%s\\n' \"$real\" | sed 's#^[0-9]*#99999999999999999999#'",
                         "archive": "printf '%s\\n' \"$real\" | sed 's#^[0-9]*#99999999999999999999#'"},
    "space_separator": {"size": "printf '%s\\n' \"$real\" | sed 's#\\t# #'", "archive": "printf '%s\\n' \"$real\" | sed 's#\\t# #'"},
    # rc=0 인데 NUL 이 든 출력 — Bash 문자열로 바꾸면 NUL 이 조용히 사라져 정상 레코드로 보인다. 바이트 검증은 이를 거부해야 한다.
    "nul_before_record": {"size": "printf '\\0%s\\n' \"$real\"", "archive": "printf '\\0%s\\n' \"$real\""},
    "nul_inside_record": {"size": "printf '%s' \"${real:0:1}\"; printf '\\0'; printf '%s\\n' \"${real:1}\"",
                          "archive": "printf '%s' \"${real:0:1}\"; printf '\\0'; printf '%s\\n' \"${real:1}\""},
    "nul_after_record": {"size": "printf '%s\\n\\0' \"$real\"", "archive": "printf '%s\\n\\0' \"$real\""},
    "nul_before_lf": {"size": "printf '%s\\0\\n' \"$real\"", "archive": "printf '%s\\0\\n' \"$real\""},
}


def _install_record_stub(tmp_path, kind, snippet):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    real_du, real_git = shutil.which("du"), shutil.which("git")
    flag = {"size": "-sm", "archive": "-sk"}[kind]
    du = bin_dir / "du"
    du.write_text(f'#!/bin/bash\n[[ "$1" == {flag} ]] || exec "{real_du}" "$@"\n'
                  f'real="$("{real_du}" "$@")"\n{snippet}\nexit 0\n')
    du.chmod(0o755)
    glog = tmp_path / "git_calls.log"
    git = bin_dir / "git"
    git.write_text(f'#!/bin/bash\necho "$*" >> "{glog}"\nexec "{real_git}" "$@"\n')
    git.chmod(0o755)
    return glog


@pytest.mark.parametrize("mode", list(_DU_RECORD_MODES))
@pytest.mark.parametrize("kind", ["size", "archive"])
def test_du_rc0_bad_records_preserve_candidate(dirty_unmerged, kind, mode):
    repo, path, job_id, tmp_path = dirty_unmerged
    glog = _install_record_stub(tmp_path, kind, _DU_RECORD_MODES[mode][kind])
    before = _tree_digest(path)
    result, _ = _run(dirty_unmerged, RUNNER_WT_TOTAL_BUDGET="270")
    assert result.returncode == 0, result.stderr
    assert path.is_dir() and _registered(repo, path), result.stderr
    assert _tree_digest(path) == before
    assert (path / "untracked.txt").read_text() == "u\n"
    assert (path / "README").read_text() == "dirty\n"
    assert "worktree remove" not in glog.read_text(), glog.read_text()
    assert "removed=" not in result.stdout
    expected = "kind=size_du" if kind == "size" else "kind=archive_du"
    assert expected in result.stderr and "rc=0 reason=malformed_or_empty_output" in result.stderr, result.stderr
    archive = tmp_path / "archive"
    assert not archive.exists() or not any(archive.iterdir()), list(archive.rglob("*"))


def test_du_exact_record_with_space_in_archive_path_still_reclaims(dirty_unmerged):
    """대조: 공백이 든 경로도 정확한 레코드면 토큰화 오류 없이 통과한다(정상 경로 성공 대조)."""
    repo, path, job_id, tmp_path = dirty_unmerged
    glog = _install_probe_stubs(tmp_path, "archive", "ok")
    result, _ = _run(dirty_unmerged, RUNNER_WT_TOTAL_BUDGET="270", RUNNER_WT_ARCHIVE_DIR=str(tmp_path / "arch ive"))
    assert result.returncode == 0, result.stderr
    assert not path.exists() and not _registered(repo, path), result.stderr
    assert "worktree remove" in glog.read_text()
    assert any((tmp_path / "arch ive").iterdir())


def _du_validator_src():
    import re
    m = re.search(r"^_du_validator_py='\n(.*?)\n'$", SCRIPT.read_text(), re.S | re.M)
    return m.group(1) if m else None


def _validate_bytes(tmp_path, raw: bytes, *paths):
    src = _du_validator_src()
    assert src, "_du_validator_py 가 스크립트에 없다"
    f = tmp_path / "du.out"
    f.write_bytes(raw)
    return subprocess.run(["python3", "-I", "-c", src, str(f), *paths], capture_output=True, timeout=10)


@pytest.mark.parametrize("raw,paths,total", [
    (b"5\t/a b/c\n", ["/a b/c"], 5),
    (b"5\t/a b/c\n7\t/d e\n", ["/a b/c", "/d e"], 12),
    (b"0\t/p\n", ["/p"], 0),
    (b"0", ["/p"], None),
    (b"0 \n0 ", ["/p", "/q"], None),
    (b"5\t/p", ["/p"], None),
    (b"5\t/p\n\n", ["/p"], None),
    (b"5\t/p\n5\t/p\n", ["/p"], None),
    (b"5\t/p\n5\t/p\n", ["/p", "/q"], None),
    (b"5\t/p\n", ["/p", "/q"], None),
    (b"5\t/p x\n", ["/p"], None),
    (b"5\t/pX\n", ["/p"], None),
    (b"5 /p\n", ["/p"], None),
    (b"99999999999999999999\t/p\n", ["/p"], None),
    (b"\x005\t/p\n", ["/p"], None),
    (b"5\t/p\x00\n", ["/p"], None),
    (b"5\t/p\n\x00", ["/p"], None),
    (b"5\x00\t/p\n", ["/p"], None),
    (b"5\t/p\n", [], None),
])
def test_du_validator_exact_byte_contract(tmp_path, raw, paths, total):
    r = _validate_bytes(tmp_path, raw, *paths)
    if total is None:
        assert r.returncode != 0 and r.stdout == b"", (r.returncode, r.stdout)
    else:
        assert r.returncode == 0 and r.stdout == f"{total}\n".encode(), (r.returncode, r.stdout, r.stderr)


def test_du_validator_unreadable_file_fails(tmp_path):
    src = _du_validator_src()
    r = subprocess.run(["python3", "-I", "-c", src, str(tmp_path / "missing"), "/p"], capture_output=True, timeout=10)
    assert r.returncode == 4 and r.stdout == b""


# ── 검증(읽기) 단계 자체의 실패는 성공으로 숨기지 않는다 ───────────────────────────────────────
# du 는 정상 레코드를 낸다. 검증기(python3 -I -c)만 지정한 방식으로 실패시킨다. 다른 python3 호출(-)은 실제 것으로 통과.
_READ_FAIL_MODES = {
    "read_fails_before_any_output": "exit 127",
    "read_fails_after_valid_output": "printf '5\\n'; exit 7",
    "read_fails_after_valid_output_rc0_garbage": "printf 'abc\\n'; exit 0",
    "read_killed_137": "printf '5\\n'; exit 137",
}


@pytest.mark.parametrize("mode", list(_READ_FAIL_MODES))
@pytest.mark.parametrize("kind", ["size", "archive"])
def test_du_read_stage_failure_preserves_candidate(dirty_unmerged, kind, mode):
    repo, path, job_id, tmp_path = dirty_unmerged
    glog = _install_probe_stubs(tmp_path, kind, "ok")  # du 는 실제 값(정상 레코드)
    real_py = shutil.which("python3")
    py = tmp_path / "bin" / "python3"
    py.unlink(missing_ok=True)
    # size 는 검증기 1번째 호출, archive 는 2번째 호출(size 단계는 실제 검증기로 통과시킨다)에서 실패시킨다.
    nth = 1 if kind == "size" else 2
    cnt = tmp_path / "validator_calls"
    py.write_text(f'#!/bin/bash\n[[ "$1" == -I ]] || exec "{real_py}" "$@"\n'
                  f'echo x >> "{cnt}"; n=$(wc -l < "{cnt}")\n'
                  f'(( n == {nth} )) || exec "{real_py}" "$@"\n{_READ_FAIL_MODES[mode]}\n')
    py.chmod(0o755)
    before = _tree_digest(path)
    result, _ = _run(dirty_unmerged, RUNNER_WT_TOTAL_BUDGET="270")
    assert result.returncode == 0, result.stderr
    assert path.is_dir() and _registered(repo, path), result.stderr
    assert _tree_digest(path) == before
    assert (path / "untracked.txt").read_text() == "u\n"
    assert "worktree remove" not in glog.read_text(), glog.read_text()
    assert "removed=" not in result.stdout
    expected = "kind=size_du" if kind == "size" else "kind=archive_du"
    assert expected in result.stderr and "reason=malformed_or_empty_output" in result.stderr, result.stderr
    archive = tmp_path / "archive"
    assert not archive.exists() or not any(archive.iterdir()), list(archive.rglob("*"))
