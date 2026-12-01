import os
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def _runner_script() -> str:
    return (ROOT / "scripts" / "pipeline-runner.sh").read_text(encoding="utf-8")


def test_pipeline_runner_forces_clean_origin_main_worktree():
    script = _runner_script()

    assert "prepare_clean_job_worktree()" in script
    assert "worktree add --detach \"$worktree_dir\" origin/main" in script
    assert "WORKTREE_CLEAN: $worktree_dir base=origin/main" in script
    assert "fallback to main workdir" not in script
    assert "git stash push" not in script


def test_pipeline_runner_blocks_deploy_when_main_not_clean_latest():
    script = _runner_script()

    assert "deploy_git_preflight()" in script
    assert "git_dirty_count \"$main_workdir\"" in script
    assert "git_ahead_behind_counts \"$main_workdir\" \"origin/main\"" in script
    assert "dirty=0 behind=0 ahead=0" in script
    assert "deploy_preflight_git_state" in script


def test_pipeline_runner_commits_and_gates_sha_before_approval():
    script = _runner_script()

    commit_gate = script.index("commit_job_worktree_for_approval")
    approval_transition = script.index("SET phase='awaiting_approval'")
    assert commit_gate < approval_transition
    assert "approval_commit_sha_invalid" in script
    assert "approval_commit_sha_mismatch" in script
    assert "commit_hash=$(sql_escape \"$commit_sha\")" in script


def test_pipeline_runner_pushes_only_from_verified_isolated_worktree():
    script = _runner_script()

    assert "verify_isolated_job_worktree()" in script
    assert "ensure_approved_job_worktree()" in script
    assert 'git -C "$main_workdir" worktree add --detach "$worktree_dir" "$expected_sha"' in script
    assert "WORKTREE_RESTORED_FOR_DEPLOY" in script
    assert "deploy_worktree_not_isolated" in script
    assert "deploy_commit_sha_mismatch" in script
    assert script.index("ensure_approved_job_worktree") < script.index("deploy_commit_sha_mismatch")
    assert 'git -C "$worktree_dir" push origin "${current_sha}:refs/heads/main"' in script
    assert 'cd "$main_workdir"\n                echo "$diff_content" | git apply' not in script
    assert 'git -C /root/aads/aads-dashboard push' not in script
    assert 'git -C /root/webapp push' not in script
    assert "\n            git push " not in script


def test_pipeline_runner_does_not_deploy_dashboard_by_recent_commit_age():
    script = _runner_script()

    assert "DASHBOARD_LAST_COMMIT" not in script
    assert "DIFF_SECONDS" not in script
    assert "[ \"$DASHBOARD_CHANGED\" = true ]" in script
    assert "no dashboard-targeted changes" in script


def test_pipeline_runner_deploys_dashboard_from_approved_commit_sha():
    script = _runner_script()

    # f6a3f491(runner-ecd33d29): 승인 SHA 를 릴리스 실행기(dashboard_deploy_release)로 넘긴다.
    assert 'dashboard_deploy_release "$current_sha"' in script
    assert 'AADS_RELEASE_SHA="$release_sha" "$launcher"' in script
    # 실행기가 없을 때만 공용 체크아웃 deploy.sh 로 내려가며, 그때도 승인 SHA 를 넘긴다.
    assert 'AADS_RELEASE_SHA="$release_sha" bash /root/aads/aads-dashboard/deploy.sh' in script


def test_pipeline_runner_records_masked_push_diagnostics():
    script = _runner_script()

    assert "mask_git_diagnostics()" in script
    assert "record_git_diagnostics()" in script
    for field in ("exit_code", "branch", "head_sha", "origin_url", "status", "stdout", "stderr"):
        assert f"{field}=" in script
    # 2026-09-16: push 사전판별(classify_push_state) 도입으로 진단 문자열에
    # 판별 상태(state/recheck)가 함께 실린다. 진단 본문 길이는 1800→1700 으로 줄었다.
    assert "push_fail(state=${push_state}/recheck=${push_recheck:-none}): ${push_diag:0:1700}" in script


def test_local_pipeline_runner_template_stays_synced_with_primary_runner():
    primary = (ROOT / "scripts" / "pipeline-runner.sh").read_text(encoding="utf-8")
    local_template = (ROOT / "scripts" / "pipeline-runner.sh.local").read_text(encoding="utf-8")

    assert local_template == primary


def test_aads_api_release_uses_the_approved_isolated_bluegreen_path_only():
    script = _runner_script()
    aads_case = script.split("        AADS)", 1)[1].split("        KIS)", 1)[0]

    assert 'AADS_DEPLOY_SOURCE_DIR="$worktree_dir"' in aads_case
    assert 'AADS_DEPLOY_STATE_DIR="$main_workdir"' in aads_case
    assert 'AADS_DEPLOY_FOREGROUND=1' in aads_case
    assert 'bash "$worktree_dir/deploy.sh" bluegreen' in aads_case
    assert "/root/aads/aads-server/scripts/reload-api.sh" not in aads_case
    assert "bash /root/aads/aads-server/deploy.sh bluegreen" not in aads_case
    assert "diff-tree --no-commit-id --name-only -r \"$current_sha\"" in aads_case


def test_aads_rollback_uses_the_same_isolated_release_path():
    script = _runner_script()

    assert script.count('bash "$worktree_dir/deploy.sh" bluegreen') >= 2
    assert script.count("AADS_DEPLOY_FOREGROUND=1") >= 2
    assert "ROLLBACK_DEPLOY: isolated bluegreen 성공" in script


def test_aads_target_routing_accepts_only_one_canonical_target_row():
    script = _runner_script()

    assert "aads_instruction_target()" in script
    assert "^[[:space:]]*TARGET[[:space:]]*:" in script
    assert "/root/aads/aads-server) target=\"backend\"" in script
    assert "/root/aads/aads-dashboard) target=\"dashboard\"" in script
    assert '"$invalid" == "true" || "$target_rows" -gt 1' in script
    assert "aads-server-other" in script
    assert "aads-server([^A-Za-z0-9_-]" not in script


def test_aads_target_routing_is_fail_closed_for_execution_deploy_and_rollback():
    script = _runner_script()

    assert "fail_invalid_aads_target()" in script
    # Every entry point that resolves a repo from the instruction rejects the
    # identical malformed/ambiguous TARGET decision before choosing one.
    # Asserting the guard per entry point instead of counting call sites: a new
    # entry point that *does* guard itself used to fail this test for being new.
    entry_points = (
        "pre_validate() {",
        "run_job() {",
        "deploy_job() {",
        "reject_job() {",
        "recover_review_hold_job() {",
    )
    for fn in entry_points:
        start = script.index(fn)
        body = script[start:script.index("\n}\n", start)]
        assert "resolve_project_workdir" in body, f"{fn} 이 repo 를 고르지 않는다"
        assert 'fail_invalid_aads_target "$job_id" "$session_id"' in body, (
            f"{fn} 에 TARGET fail-closed 가드가 없다"
        )


# --- 위임 호스트 배포 인계 재대기: 전 프로젝트 확장 ---

def _fn(name: str) -> str:
    script = _runner_script()
    start = script.index(name + "() {")
    return script[start:script.index("\n}\n", start) + 3]


_HANDOFF_HARNESS = r"""
log() { echo "$*"; }
_fail_job() { echo "FAIL $*"; }
record_runner_event() { echo "EVENT $*"; }
runner_artifact_ssh_alias() { echo peer; }
hostname() { echo local; }
db_exec() {
    if [[ "$*" == SELECT* ]]; then echo "$JOB_HOST"; else echo "$ATTEMPT"; fi
}
ssh() { return 1; }
timeout() { shift; "$@"; }
git() { case "$3" in show-ref) return 1 ;; fetch) return 1 ;; *) echo "GIT $3" >> "$CALL_LOG"; return 99 ;; esac; }
RUNNER_HOST_NAME=local
RUNNER_HOSTNAME=local
DEPLOY_HANDOFF_WAIT_PHASE=deploy_handoff_wait
"""


def _run_restore(tmp_path, *, host="peer", attempt=1, wt_exists=False):
    wt = Path("/tmp/aads-wt-runner-policytest")
    if wt_exists:
        wt = tmp_path / "exists"
        wt.mkdir()
    script = tmp_path / "h.sh"
    script.write_text(
        _HANDOFF_HARNESS + _fn("deploy_restore_missing_handoff") + "\n"
        + f"deploy_restore_missing_handoff runner-policytest sess /repo {wt} " + "0" * 39 + "1\n"
    )
    return subprocess.run(
        ["bash", str(script)], capture_output=True, text=True,
        env={**os.environ, "JOB_HOST": host, "ATTEMPT": str(attempt),
             "CALL_LOG": str(tmp_path / "calls"), "RUNNER_DEPLOY_HANDOFF_WAIT_MAX": "3"},
    )


def test_handoff_missing_requeues_without_failing_job(tmp_path):
    r = _run_restore(tmp_path, attempt=1)
    assert r.returncode == 1
    assert "DEPLOY_HANDOFF_REQUEUE" in r.stdout
    assert "FAIL " not in r.stdout


def test_handoff_missing_over_limit_fails_once(tmp_path):
    r = _run_restore(tmp_path, attempt=4)
    assert r.stdout.count("FAIL ") == 1
    assert "handoff_missing attempts=4/3" in r.stdout


def test_handoff_same_host_is_noop(tmp_path):
    r = _run_restore(tmp_path, host="local")
    assert r.returncode == 0
    assert "FAIL " not in r.stdout and "REQUEUE" not in r.stdout
    assert not (tmp_path / "calls").exists()


def test_handoff_existing_worktree_is_noop(tmp_path):
    r = _run_restore(tmp_path, wt_exists=True)
    assert r.returncode == 0
    assert r.stdout == ""
    assert not (tmp_path / "calls").exists()


def test_claim_handoff_wait_is_not_limited_to_aads():
    claim = _fn("claim_approved_job")
    assert "project='AADS'" not in claim
    assert "phase='deploy_handoff_wait'" in claim


def test_deploy_job_restores_handoff_before_aads_block():
    deploy = _fn("deploy_job")
    restore = deploy.index("if ! deploy_restore_missing_handoff")
    aads = deploy.index('if [[ "$project" == "AADS" ]]; then', restore)
    assert restore < aads
    assert deploy.count("deploy_restore_missing_handoff") == 1
