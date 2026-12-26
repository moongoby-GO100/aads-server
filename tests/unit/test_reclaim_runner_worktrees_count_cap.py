"""Count cap (RUNNER_WT_MAX_KEEP) for scripts/reclaim_runner_worktrees.sh.

The 24h age floor never reclaims anything when worktrees rotate faster than
24h, so a second pass keeps only the newest N reclaimable worktrees.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

# RECLAIM_SCRIPT_UNDER_TEST: 음성대조(고정 부모 SHA 스크립트에서 새 회귀가 실패하는지)용 경로 재정의.
SCRIPT = Path(os.environ.get("RECLAIM_SCRIPT_UNDER_TEST") or Path(__file__).resolve().parents[2] / "scripts/reclaim_runner_worktrees.sh")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


# 시험 전체가 쓰는 단일 고정 epoch — 스크립트 date 스텁, 파일 mtime, DB 완료 시각이 모두 이 값에서 파생된다.
FIXED_NOW = 1_800_000_000


def _make_worktrees(tmp_path: Path, count: int):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "README").write_text("test\n")
    _git(repo, "add", "README")
    _git(repo, "commit", "-qm", "initial")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    tag = uuid.uuid4().hex[:6]
    # index 0 is the newest; mtime decreases by one minute per index.
    ids = [f"runner-{tag}{i:02d}" for i in range(count)]
    paths = [Path(f"/tmp/aads-wt-{job_id}") for job_id in ids]
    base = FIXED_NOW - 600
    for i, path in enumerate(paths):
        _git(repo, "worktree", "add", "--detach", str(path), "HEAD")
        stamp = base - i * 60
        os.utime(path, (stamp, stamp))
        os.utime(path / ".git", (stamp, stamp))
    return repo, ids, paths


@pytest.fixture
def make(tmp_path):
    created: list[Path] = []

    def _factory(count: int):
        repo, ids, paths = _make_worktrees(tmp_path, count)
        created.extend(paths)
        return repo, ids, paths

    yield _factory
    for path in created:
        shutil.rmtree(path, ignore_errors=True)


def _run(tmp_path, repo, ids, statuses, *, completed_age=90000, max_keep=None, probe="lsof", expect_rc=0, env_file=None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("python3", "git", "sed", "tail", "find", "timeout", "du", "awk", "mktemp", "rm", "cat", "grep", "mv", "rmdir", "mkdir", "flock"):
        if not (bin_dir / name).exists():
            (bin_dir / name).symlink_to(shutil.which(name))
    (bin_dir / "date").write_text(f'#!/bin/bash\n[[ "$*" == "+%s" ]] && {{ echo {FIXED_NOW}; exit 0; }}\nexec {shutil.which("date")} "$@"\n')
    (bin_dir / "date").chmod(0o755)
    (bin_dir / "docker").write_text("#!/bin/sh\nexit 1\n")
    (bin_dir / "docker").chmod(0o755)
    if probe == "fuser":
        (bin_dir / "fuser").write_text('#!/bin/sh\ncase "$1" in */open.txt) exit 0 ;; *) exit 1 ;; esac\n')
        (bin_dir / "fuser").chmod(0o755)
    else:
        (bin_dir / "lsof").write_text("#!/bin/sh\nexit 1\n")
        (bin_dir / "lsof").chmod(0o755)
    # 수량 상한 대상은 실패 계열이고, 완료 후 24h(보존 하한)가 지난 것만 후보가 된다(done 은 상한 대상이 아니다).
    rows = "\n".join(f"{ids[i]}|{status}|error|{FIXED_NOW - completed_age}|" for i, status in statuses.items())
    (bin_dir / "psql").write_text("#!/bin/sh\ncat <<'ROWS'\n" + rows + "\nROWS\n")
    (bin_dir / "psql").chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "RUNNER_WT_MAX_KEEP"} | {
        "PATH": str(bin_dir),
        "RUNNER_WT_REPO": str(repo),
        "RUNNER_WT_GLOB": f"/tmp/aads-wt-{ids[0][:-2]}*",
        "RUNNER_WT_LOCK_FILE": str(tmp_path / "reclaim.lock"),
        "RUNNER_WT_RETRY_DIR": str(tmp_path / "retry"),
        "RUNNER_TEMP_PG_REAP": "0",
        "RECLAIM_V2_ENABLE_FILE": str(bin_dir / "psql"),
        "RUNNER_WT_RETENTION_HOURS": "24",
        "RUNNER_WT_ENV_FILE": str(env_file or tmp_path / "runner.env"),
        "RUNNER_WT_ARCHIVE_DIR": str(tmp_path / "archive"),
        "DRY_RUN": "0",
    }
    if max_keep is not None:
        env["RUNNER_WT_MAX_KEEP"] = str(max_keep)
    result = subprocess.run(["/bin/bash", str(SCRIPT)], env=env, text=True, capture_output=True, timeout=60, check=False)
    assert result.returncode == expect_rc, result.stderr
    return result


def _over_cap(result) -> int:
    match = re.search(r"reclaimed_over_cap=(\d+)", result.stdout)
    assert match, result.stdout
    return int(match.group(1))


def test_twenty_candidates_keep_newest_twelve(tmp_path, make):
    repo, ids, paths = make(20)
    result = _run(tmp_path, repo, ids, {i: "error" for i in range(20)}, max_keep=12)
    assert _over_cap(result) == 8
    assert [p.exists() for p in paths[:12]] == [True] * 12
    assert [p.exists() for p in paths[12:]] == [False] * 8
    assert "reclaimed=8 " in result.stdout


def test_default_is_twelve(tmp_path, make):
    repo, ids, paths = make(14)
    result = _run(tmp_path, repo, ids, {i: "error" for i in range(14)})
    assert _over_cap(result) == 2
    assert all(p.exists() for p in paths[:12])
    assert not any(p.exists() for p in paths[12:])


def test_rejected_is_preserved_and_not_counted(tmp_path, make):
    repo, ids, paths = make(20)
    statuses = {i: "error" for i in range(20)}
    statuses[18] = statuses[19] = "rejected"
    result = _run(tmp_path, repo, ids, statuses, max_keep=12)
    assert paths[18].is_dir() and paths[19].is_dir()
    # 18 reclaimable candidates -> newest 12 stay, oldest 6 go.
    assert _over_cap(result) == 6
    assert all(p.exists() for p in paths[:12])
    assert not any(p.exists() for p in paths[12:18])


def test_unknown_status_is_preserved(tmp_path, make):
    repo, ids, paths = make(14)
    statuses = {i: "error" for i in range(12)}
    result = _run(tmp_path, repo, ids, statuses, max_keep=12)
    assert _over_cap(result) == 0
    assert all(p.is_dir() for p in paths)


def test_active_process_worktree_is_preserved_and_not_counted(tmp_path, make):
    repo, ids, paths = make(15)
    for index in (13, 14):
        (paths[index] / "open.txt").write_text("busy\n")
    result = _run(tmp_path, repo, ids, {i: "error" for i in range(15)}, max_keep=12, probe="fuser")
    assert paths[13].is_dir() and paths[14].is_dir()
    # 13 non-busy candidates -> only the oldest one goes.
    assert _over_cap(result) == 1
    assert not paths[12].exists()
    assert all(p.exists() for p in paths[:12])


def test_max_keep_zero_disables_cap(tmp_path, make):
    repo, ids, paths = make(20)
    result = _run(tmp_path, repo, ids, {i: "error" for i in range(20)}, max_keep=0)
    assert _over_cap(result) == 0
    assert "reclaimed=0 " in result.stdout
    assert all(p.is_dir() for p in paths)


def test_env_file_zero_disables_cap(tmp_path, make):
    repo, ids, paths = make(14)
    env_file = tmp_path / "custom.env"
    env_file.write_text("RUNNER_WT_MAX_KEEP=0\n")
    result = _run(tmp_path, repo, ids, {i: "error" for i in range(14)}, env_file=env_file)
    assert _over_cap(result) == 0
    assert all(p.is_dir() for p in paths)


@pytest.mark.parametrize("value", ["abc", "-1", "1.5"])
def test_invalid_max_keep_exits_2(tmp_path, make, value):
    repo, ids, _ = make(1)
    result = _run(tmp_path, repo, ids, {}, max_keep=value, expect_rc=2)
    assert "invalid RUNNER_WT_MAX_KEEP" in result.stderr


# ── 수량상한 후보의 mtime 검사(m1: 디렉터리, m2: .git) 실패는 0 으로 치환하지 않고 후보에서 제외한다 ──────────────
# 0 은 "가장 오래됨" 이라 실패한 검사가 오히려 삭제 1순위가 되던 결함(reclaim.probe_failure_allows_removal)이다.
_FIND_FAIL_MODES = {
    "rc1": ("", 1),
    "rc124": ("", 124),
    "rc137": ("", 137),
    "partial_then_fail": ("1799", 1),
    "malformed": ("not-a-number", 0),
    "empty": ("", 0),
}


def _install_find_stub(tmp_path, target: Path, which: str, mode: str):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    real = shutil.which("find")
    probe_path = str(target) if which == "m1" else f"{target}/.git"
    out, rc = _FIND_FAIL_MODES[mode]
    stub = bin_dir / "find"
    stub.write_text(
        "#!/bin/bash\n"
        f'if [[ "$1" == "{probe_path}" && "$2" == -maxdepth && "$3" == 0 && "$4" == -printf ]]; then\n'
        f"  printf '{out}'; exit {rc}\n"
        "fi\n"
        f'exec "{real}" "$@"\n'
    )
    stub.chmod(0o755)


@pytest.mark.parametrize("mode", list(_FIND_FAIL_MODES))
@pytest.mark.parametrize("which", ["m1", "m2"])
def test_mtime_probe_failure_excludes_candidate_from_cap(tmp_path, make, which, mode):
    repo, ids, paths = make(14)
    victim = paths[3]  # 새 쪽 후보: 0 으로 치환되면 가장 오래된 것으로 정렬되어 삭제된다
    _install_find_stub(tmp_path, victim, which, mode)
    before = sorted(str(p.relative_to(victim)) for p in victim.rglob("*"))
    result = _run(tmp_path, repo, ids, {i: "error" for i in range(14)}, max_keep=12)
    assert victim.is_dir(), result.stderr
    assert sorted(str(p.relative_to(victim)) for p in victim.rglob("*")) == before
    wt_list = subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain"],
                             capture_output=True, text=True, check=True).stdout
    assert f"worktree {victim}" in wt_list.splitlines()
    assert "cap probe failed" in result.stderr and f"path={victim}" in result.stderr
    assert "kind=mtime_dir" in result.stderr if which == "m1" else "kind=mtime_git" in result.stderr
    # 나머지 13개 정상 후보의 정책은 유지: 가장 오래된 1개만 상한 초과로 회수된다.
    assert _over_cap(result) == 1
    assert not paths[13].exists()
    assert all(p.exists() for i, p in enumerate(paths) if i != 13)
