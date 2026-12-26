"""즉시 회수 busy 근거 기록 + 표식 파일 재시도 + phase 미전달 실조회 (AADS-RUNNER-WT-RECLAIM-PATHBUSY-RETRY-20261202).

실제 스크립트를 임시 저장소·/tmp/aads-wt-runner-* 폴더로 실행한다. 표식 디렉터리는 항상 tmp_path 다
(RUNNER_WT_RETRY_DIR) — 실제 /var/lib 경로는 쓰지 않는다. 프로세스를 띄우는 시험은 sleep 자식을 쓰고
finally 에서 반드시 회수한다.
"""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/reclaim_runner_worktrees.sh"
_spec = importlib.util.spec_from_file_location("_wt_base", Path(__file__).with_name("test_reclaim_runner_worktrees.py"))
_base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_base)
_git = _base._git


class Box:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.name", "Test")
        _git(self.repo, "config", "user.email", "test@example.com")
        (self.repo / "README").write_text("test\n")
        _git(self.repo, "add", "README")
        _git(self.repo, "commit", "-qm", "initial")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.job = f"runner-{uuid.uuid4().hex[:8]}-retry"
        self.path = tmp_path / f"aads-wt-{self.job}"
        self.script = tmp_path / "reclaim.sh"
        self.script.write_text(SCRIPT.read_text().replace("/tmp/aads-wt-", str(tmp_path) + "/aads-wt-"))
        _git(self.repo, "worktree", "add", "--detach", str(self.path), "HEAD")
        self.retry = tmp_path / "retry"
        self.marker = self.retry / self.job
        self.procs: list[subprocess.Popen] = []
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name in ("python3", "git", "sed", "tail", "date", "find", "timeout", "du", "awk", "mktemp", "rm",
                     "cat", "grep", "mv", "rmdir", "mkdir", "stat", "flock"):
            (bin_dir / name).symlink_to(shutil.which(name))
        for name in ("lsof", "docker", "psql"):  # lsof: 점유 없음 / docker·psql: DB 조회 실패
            (bin_dir / name).write_text("#!/bin/sh\nexit 1\n")
            (bin_dir / name).chmod(0o755)
        self.bin = bin_dir
        self.env = os.environ | {
            "PATH": str(bin_dir), "RUNNER_WT_REPO": str(self.repo), "RUNNER_WT_RETRY_DIR": str(self.retry),
            "RUNNER_WT_LOCK_FILE": str(tmp_path / "reclaim.lock"),
            "RECLAIM_V2_ENABLE_FILE": str(bin_dir / "psql"),
            # 경로 전체가 환경변수에 들어가면 _path_busy 가 environ 일치로 보고 busy 로 본다 — 접두 glob 만 쓴다.
            "RUNNER_WT_GLOB": str(tmp_path / f"aads-wt-{self.job[:-3]}*"), "RUNNER_WT_ENV_FILE": str(tmp_path / "absent"),
            "RUNNER_WT_ARCHIVE_DIR": str(tmp_path / "archive"), "RUNNER_TEMP_PG_REAP": "0",
            "RUNNER_WT_MAX_KEEP": "0", "DRY_RUN": "0",
        }
        for key in ("RUNNER_WT_ONLY_JOB", "RUNNER_WT_ONLY_STATUS", "RUNNER_WT_ONLY_PHASE",
                    "RUNNER_WT_ONLY_IS_REWORK", "RUNNER_WT_STATUS_FILE", "RUNNER_WT_RETRY_MAX"):
            self.env.pop(key, None)

    def immediate(self, phase: str | None = "push_only_by_directive", **extra):
        env = self.env | {"RUNNER_WT_ONLY_JOB": self.job, "RUNNER_WT_ONLY_STATUS": "done"} | extra
        if phase is not None:
            env["RUNNER_WT_ONLY_PHASE"] = phase
            env.setdefault("RUNNER_WT_ONLY_IS_REWORK", "0")
        return self._run(env)

    def periodic(self, **extra):
        return self._run(self.env | extra)

    def _run(self, env):
        r = subprocess.run(["/bin/bash", str(self.script)], env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return r

    def spawn(self, **kw) -> subprocess.Popen:
        p = subprocess.Popen(["sleep", "120"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, **kw)
        self.procs.append(p)
        time.sleep(0.3)
        return p

    def release(self):
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(5)
        self.procs.clear()

    def write_marker(self, attempts=1, state="pending", status="done", phase="push_only_by_directive"):
        self.retry.mkdir(exist_ok=True)
        self.marker.write_text(
            f"job_id={self.job}\nstatus={status}\nphase={phase}\nis_rework=0\n"
            f"first_epoch={int(time.time()) - 600}\nattempts={attempts}\nstate={state}\n")

    def fields(self) -> dict:
        return dict(line.split("=", 1) for line in self.marker.read_text().splitlines())

    def close(self):
        self.release()
        shutil.rmtree(self.path, ignore_errors=True)
        meta = self.repo / ".git" / "worktrees" / self.path.name
        shutil.rmtree(meta, ignore_errors=True)


@pytest.fixture
def box(tmp_path):
    b = Box(tmp_path)
    try:
        yield b
    finally:
        b.close()


def _result(r) -> str:
    return re.search(r"result=(\S+)", r.stdout).group(1)


def test_a_clean_pushed_job_is_removed(box):
    r = box.immediate()
    assert _result(r) == "removed" and not box.path.exists(), r.stdout + r.stderr
    assert not box.marker.exists()


def test_b_unmerged_commit_is_preserved(box):
    parent = _git_out(box.path, "rev-parse", "HEAD")
    tree = _git_out(box.path, "rev-parse", "HEAD^{tree}")
    sha = subprocess.check_output(
        ["git", "-C", str(box.path), "-c", "user.name=T", "-c", "user.email=t@example.com",
         "commit-tree", tree, "-p", parent], input="unmerged\n", text=True).strip()
    _git(box.path, "update-ref", "HEAD", sha)
    r = box.immediate()
    assert _result(r) == "preserved" and box.path.is_dir()
    assert "unmerged=1" in r.stdout
    assert not box.marker.exists()  # busy 가 아니므로 재시도 표식 없음


def test_c_tracked_change_is_preserved(box):
    (box.path / "README").write_text("changed\n")
    r = box.immediate()
    assert _result(r) == "preserved" and box.path.is_dir()
    assert "dirty=1" in r.stdout


def test_d_push_stale_base_phase_is_preserved(box):
    r = box.immediate(phase="push_stale_base")
    assert _result(r) == "preserved_unverified_done" and "reason=caller_phase_not_terminal" in r.stdout
    assert box.path.is_dir()


def test_e_cwd_holder_preserved_with_marker_then_periodic_removes(box):
    child = box.spawn(cwd=str(box.path))
    r = box.immediate()
    assert _result(r) == "preserved" and box.path.is_dir()
    assert re.search(rf"busy_by={child.pid}/sleep/cwd\b", r.stdout), r.stdout
    assert "skipped_active=1" in r.stdout
    f = box.fields()
    assert f["job_id"] == box.job and f["status"] == "done" and f["phase"] == "push_only_by_directive"
    assert f["is_rework"] == "0" and f["attempts"] == "1" and f["state"] == "pending"
    assert f["first_epoch"].isdigit()
    assert not list(box.retry.glob(".*.tmp.*"))  # 원자적 쓰기 — 임시 파일 잔재 없음
    # 아직 점유 중이면 주기 모드도 보존하고 횟수만 올린다.
    _current(box)
    r2 = box.periodic()
    assert "result=preserved" in r2.stdout and f"busy_by={child.pid}/sleep/cwd" in r2.stdout
    assert box.path.is_dir() and box.fields()["attempts"] == "2"
    box.release()
    r3 = box.periodic()
    assert f"retry job={box.job}" in r3.stdout and "result=removed" in r3.stdout
    assert not box.path.exists() and not box.marker.exists()


def test_f_environ_only_holder_is_preserved_with_environ_evidence(box):
    child = box.spawn(cwd="/", env={"PATH": "/usr/bin:/bin", "HOLD_WT": str(box.path)})
    r = box.immediate()
    assert _result(r) == "preserved" and box.path.is_dir()
    assert f"busy_by={child.pid}/sleep/environ" in r.stdout, r.stdout
    assert box.marker.is_file()


def test_busy_evidence_is_capped_at_five(box):
    for _ in range(7):
        box.spawn(cwd=str(box.path))
    r = box.immediate()
    shown = re.search(r"busy_by=(\S+)", r.stdout).group(1).split(",")
    assert len(shown) == 5 and all(item.endswith("/sleep/cwd") for item in shown)


def test_g_unset_phase_without_marker_or_status_is_unknown_and_preserved(box):
    r = box.immediate(phase=None)
    assert _result(r) == "preserved_unverified_done" and "phase=__unknown__" in r.stdout
    assert "reason=caller_phase_not_terminal" in r.stdout and box.path.is_dir()


def test_g2_status_file_not_done_overrides_caller_done(box, tmp_path):
    sf = tmp_path / "statuses"
    sf.write_text(f"{box.job}|error|push_only_by_directive|{int(time.time()) - 100}\n")
    r = box.immediate(phase=None, RUNNER_WT_STATUS_FILE=str(sf))
    assert _result(r) == "preserved_unverified_done" and "reason=file_status_not_done" in r.stdout
    assert box.path.is_dir()


def test_g3_unset_phase_uses_marker_phase(box):
    box.write_marker(phase="push_only_by_directive")
    r = box.immediate(phase=None)
    assert "phase_source=marker" in r.stdout and "phase=push_only_by_directive" in r.stdout
    assert _result(r) == "removed" and not box.marker.exists()


def test_g4_unset_phase_with_ambiguous_marker_is_unknown(box):
    box.write_marker(status="error")  # 호출자 status(done)와 어긋남 → 모호
    r = box.immediate(phase=None)
    assert "phase=__unknown__" in r.stdout and box.path.is_dir() and _result(r) == "preserved_unverified_done"


@pytest.mark.parametrize("row,expect", [
    ("done|push_only_by_directive|{old}|", ("removed", "phase_source=db")),
    ("done|push_only_by_directive|{new}|", ("preserved_unverified_done", "reason=db_completion_unknown_or_recent")),
    ("done|push_only_by_directive||", ("preserved_unverified_done", "reason=db_completion_unknown_or_recent")),
    ("done|push_only_by_directive|{old}|protected", ("preserved_unverified_done", "reason=caller_is_rework")),
    ("done||{old}|", ("preserved_unverified_done", "phase=__unknown__")),
    ("error|push_only_by_directive|{old}|", ("preserved_unverified_done", "reason=lookup_status_not_done")),
])
def test_g5_unset_phase_db_lookup(box, row, expect):
    now = int(time.time())
    body = f"{box.job}|" + row.format(old=now - 7200, new=now - 60)
    (box.bin / "psql").write_text(f"#!/bin/sh\ncat <<'ROWS'\n{body}\nROWS\n")
    r = box.immediate(phase=None)
    assert _result(r) == expect[0] and expect[1] in r.stdout, r.stdout
    assert box.path.exists() is (expect[0] != "removed")


@pytest.mark.parametrize("attempts", [3, 4])
def test_h_exhausted_marker_is_not_retried(box, attempts):
    box.write_marker(attempts=attempts)
    r = box.periodic(RUNNER_WT_RETRY_MAX="3")
    assert "result=exhausted" in r.stdout and box.path.is_dir()  # 깨끗·비점유인데도 지우지 않는다
    f = box.fields()
    assert f["state"] == "exhausted" and f["attempts"] == str(attempts)
    r2 = box.periodic(RUNNER_WT_RETRY_MAX="3")
    assert "retry job=" not in r2.stdout and box.path.is_dir() and box.fields() == f


@pytest.mark.parametrize("body", [
    "garbage\n", "", "job_id=x\n",
    "job_id={job}\nstatus=done\nphase=done\nis_rework=0\nfirst_epoch=1\nattempts=abc\nstate=pending\n",
    "job_id={job}\nstatus=done\nphase=done\nis_rework=0\nfirst_epoch=1\nattempts=1\n",
    "job_id=runner-other\nstatus=done\nphase=done\nis_rework=0\nfirst_epoch=1\nattempts=1\nstate=pending\n",
])
def test_i_corrupt_marker_is_preserved(box, body):
    box.retry.mkdir()
    box.marker.write_text(body.replace("{job}", box.job))
    before = box.marker.read_text()
    r = box.periodic()
    assert "result=preserved_corrupt_marker" in r.stdout
    assert box.path.is_dir() and box.marker.read_text() == before


def test_marker_for_vanished_folder_is_dropped(box):
    box.write_marker()
    shutil.rmtree(box.path)
    shutil.rmtree(box.repo / ".git" / "worktrees" / box.path.name)
    r = box.periodic()
    assert "result=absent" in r.stdout and not box.marker.exists()


def test_periodic_retry_still_checks_dirty_state(box):
    box.write_marker()
    (box.path / "README").write_text("changed\n")
    _current(box)
    r = box.periodic()
    assert "result=preserved" in r.stdout and box.path.is_dir() and box.fields()["attempts"] == "2"


def _git_out(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _current(box, status="done", phase="push_only_by_directive", detail=""):
    row = f"{box.job}|{status}|{phase}|{int(time.time()) - 100000}|{detail}"
    (box.bin / "psql").write_text("#!/bin/sh\ncat <<'ROWS'\n" + row + "\nROWS\n")


@pytest.mark.parametrize("status,phase,detail", [
    ("done", "push_stale_base", ""),
    ("done", "push_only_by_directive", "protected"),
    ("approved", "push_only_by_directive", ""),
    ("running", "push_only_by_directive", ""),
    ("done", "review_hold_pending", ""),
    ("done", "error", "protected"),
])
def test_j_k_l_current_state_change_stops_retry(box, status, phase, detail):
    box.write_marker()
    _current(box, status, phase, detail)
    r = box.periodic()
    assert box.path.is_dir() and box.fields()["state"] == "state_changed", r.stdout
    assert box.fields()["attempts"] == "1"
    assert "result=state_changed" in r.stdout
    assert "retry job=" not in box.periodic().stdout


def test_m_current_lookup_failure_stops_retry(box):
    box.write_marker()
    r = box.periodic()
    assert box.path.is_dir() and box.fields()["state"] == "lookup_failed", r.stdout
    assert box.fields()["attempts"] == "1"


def test_n_retry_variables_do_not_leak_to_periodic_done(box):
    other = box.tmp / (box.path.name + "-other")
    _git(box.repo, "worktree", "add", "--detach", str(other), "HEAD")
    parent = _git_out(other, "rev-parse", "HEAD")
    tree = _git_out(other, "rev-parse", "HEAD^{tree}")
    sha = subprocess.check_output(["git", "-C", str(other), "-c", "user.name=T",
        "-c", "user.email=t@example.com", "commit-tree", tree, "-p", parent],
        input="unmerged\n", text=True).strip()
    _git(other, "update-ref", "HEAD", sha)
    (other / "README").write_text("dirty")
    box.write_marker(status="error", phase="error")
    old = int(time.time()) - 100000
    rows = f"{box.job}|error|error|{old}|\n{box.job}-other|done|done|{old}|"
    (box.bin / "psql").write_text("#!/bin/sh\ncat <<'ROWS'\n" + rows + "\nROWS\n")
    r = box.periodic()
    assert other.is_dir() and (other / "README").read_text() == "dirty"
    assert "archived=0" in r.stdout and not (box.tmp / "archive").exists()


@pytest.mark.parametrize("source", ["db", "file"])
@pytest.mark.parametrize("cap", ["0", "1"])
def test_o_corrupt_marker_excluded_from_all_periodic_passes(box, source, cap):
    box.retry.mkdir()
    box.marker.write_text("broken\n")
    old = int(time.time()) - 100000
    sf = box.tmp / "statuses"
    sf.write_text(f"{box.job}|done|done|{old}\n")
    if source == "db":
        _current(box, phase="done")
    # Add enough terminal candidates to activate the count pass too.
    for i in range(3):
        other = box.tmp / (box.path.name + f"-cap{i}")
        _git(box.repo, "worktree", "add", "--detach", str(other), "HEAD")
        with sf.open("a") as f:
            f.write(f"{box.job}-cap{i}|error|error|{old}\n")
    r = box.periodic(RUNNER_WT_STATUS_FILE=str(sf), RUNNER_WT_MAX_KEEP=cap)
    assert box.path.is_dir() and box.marker.read_text() == "broken\n"
    assert "preserved_corrupt_marker" in r.stdout
    assert "preserved_corrupt_marker" in box.periodic(RUNNER_WT_STATUS_FILE=str(sf)).stdout


@pytest.mark.parametrize("phase,removed", [("", False), ("push_stale_base", False),
    ("done", True), ("push_only_by_directive", True)])
def test_p_q_r_unset_file_phase_veto_and_terminal_regression(box, phase, removed):
    sf = box.tmp / "statuses"
    sf.write_text(f"{box.job}|done|{phase}|{int(time.time()) - 7200}\n")
    r = box.immediate(phase=None, RUNNER_WT_STATUS_FILE=str(sf))
    assert box.path.exists() is not removed, r.stdout
    if not phase:
        assert "phase=__unknown__" in r.stdout
    if removed:
        assert "reason=verified_done_file" in r.stdout


def test_s_bash_syntax():
    r = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True, timeout=10)
    assert r.returncode == 0, r.stderr


def test_current_state_rechecked_after_size_probe_before_delete(box):
    box.write_marker()
    _current(box)
    changed = box.tmp / "changed-query"
    changed.write_text(f"#!/bin/sh\nprintf '{box.job}|running|ai_review|1|0\\n'\n")
    real_du = shutil.which("du")
    (box.bin / "du").unlink()
    (box.bin / "du").write_text(
        f'#!/bin/sh\ncat "{changed}" > "{box.bin / "psql"}"\nexec {real_du} "$@"\n')
    (box.bin / "du").chmod(0o755)
    r = box.periodic()
    assert box.path.is_dir() and box.fields()["state"] == "state_changed", r.stdout


def test_retry_current_file_fallback_is_read(box):
    box.write_marker()
    sf = box.tmp / "statuses"
    sf.write_text(f"{box.job}|done|push_only_by_directive|{int(time.time()) - 7200}\n")
    r = box.periodic(RUNNER_WT_STATUS_FILE=str(sf))
    assert not box.path.exists() and not box.marker.exists(), r.stdout


def test_busy_retry_reaches_exhausted_without_extra_attempt(box):
    box.write_marker(attempts=2)
    _current(box)
    box.spawn(cwd=str(box.path))
    r = box.periodic()
    assert box.path.is_dir() and box.fields()["state"] == "exhausted", r.stdout
    assert box.fields()["attempts"] == "3"


@pytest.mark.parametrize("source", ["file", "db"])
def test_unset_ambiguous_lookup_preserves(box, source):
    rows = (f"{box.job}|done|done|{int(time.time()) - 7200}\n") * 2
    extra = {}
    if source == "file":
        sf = box.tmp / "statuses"
        sf.write_text(rows)
        extra["RUNNER_WT_STATUS_FILE"] = str(sf)
    else:
        (box.bin / "psql").write_text("#!/bin/sh\ncat <<'ROWS'\n" + rows + "ROWS\n")
    r = box.immediate(phase=None, **extra)
    assert box.path.is_dir() and "phase=__unknown__" in r.stdout, r.stdout


def test_t_previous_state_changed_returns_to_done_policy(box):
    box.write_marker(state="state_changed")
    _current(box, phase="done")
    r = box.periodic()
    assert not box.path.exists() and not box.marker.exists(), r.stdout
    assert "retry job=" not in r.stdout


@pytest.mark.parametrize("old_enough", [True, False])
@pytest.mark.parametrize("source", ["db", "file"])
def test_u_previous_lookup_failure_returns_to_retention(box, old_enough, source):
    box.write_marker(state="lookup_failed")
    _base._age(box.path)
    stamp = int(time.time()) - (100000 if old_enough else 60)
    sf = box.tmp / "statuses"
    sf.write_text(f"{box.job}|error|error|{stamp}\n")
    extra = {"RUNNER_WT_STATUS_FILE": str(sf)}
    if source == "db":
        (box.bin / "psql").write_text(
            f"#!/bin/sh\nprintf '{box.job}|error|error|{stamp}|\\n'\n")
        extra = {}
    r = box.periodic(**extra)
    assert box.path.exists() is not old_enough, r.stdout
    assert box.marker.exists() is not old_enough
    assert "retry job=" not in r.stdout
    if not old_enough:
        assert "preserved (completed within retention or unknown)" in r.stdout


@pytest.mark.parametrize("status", ["error", "cancelled", "failed"])
def test_v_non_done_busy_has_evidence_without_marker(box, status):
    child = box.spawn(cwd=str(box.path))
    r = box.immediate(phase="error", RUNNER_WT_ONLY_STATUS=status,
                      RUNNER_WT_ONLY_COMPLETED_AT=str(int(time.time()) - 100000))
    assert _result(r) == "preserved" and box.path.exists(), r.stdout
    assert f"busy_by={child.pid}/sleep/cwd" in r.stdout
    assert not box.marker.exists()
    box.release()
    _base._age(box.path)
    _current(box, status=status, phase="error")
    r = box.periodic()
    assert not box.path.exists() and not box.marker.exists(), r.stdout


@pytest.mark.parametrize("state", ["state_changed", "lookup_failed", "exhausted"])
def test_w_released_marker_participates_in_count_cap(box, state):
    box.write_marker(state=state)
    sf = box.tmp / "statuses"
    old = int(time.time()) - 100000
    sf.write_text(f"{box.job}|error|error|{old}\n")
    # Recent filesystem content invokes MAX_KEEP; completion is beyond retention.
    _base._age(box.path, hours=2)
    for i in range(2):
        other = box.tmp / (box.path.name + f"-cap{i}")
        _git(box.repo, "worktree", "add", "--detach", str(other), "HEAD")
        with sf.open("a") as f:
            f.write(f"{box.job}-cap{i}|error|error|{old}\n")
    r = box.periodic(RUNNER_WT_STATUS_FILE=str(sf), RUNNER_WT_MAX_KEEP="1")
    assert not box.path.exists() and not box.marker.exists(), r.stdout
    assert "reclaimed_over_cap=2" in r.stdout


def test_x_corrupt_marker_logs_folder_age_each_run(box):
    box.retry.mkdir()
    box.marker.write_text("broken\n")
    _base._age(box.path, hours=49)
    _current(box, phase="done")
    for _ in range(2):
        r = box.periodic()
        assert re.search(r"preserved_corrupt_marker folder_age_hours=49\b", r.stdout), r.stdout
        assert box.path.exists() and box.marker.read_text() == "broken\n"
