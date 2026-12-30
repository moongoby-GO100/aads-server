"""위임 러너의 승인 선택과 push 전용 종결을 실제 셸 함수로 검증한다."""
import os
import re
import sqlite3
import subprocess
from pathlib import Path

import pytest

SCRIPT = (Path(__file__).resolve().parents[2] / "scripts/pipeline-runner.sh").read_text()
SHA = "a" * 40
SWITCH = Path(__file__)


def function(name):
    start = SCRIPT.index(f"{name}() {{")
    return SCRIPT[start:SCRIPT.index("\n}\n", start) + 3]


def run_shell(body, **env):
    return subprocess.run(
        ["bash", "-c", "set -eu -o pipefail\n" + body],
        env={**os.environ, **env}, capture_output=True, text=True, check=False,
    )


def claim_sql(switch=SWITCH):
    # 기존 시험 파일을 읽기 전용으로 사용한다. 스위치 파일을 만들거나 mtime을 바꾸지 않는다.
    settings = "\n".join(line for line in SCRIPT.splitlines() if line.startswith((
        "DEPLOY_ONLY_HEADER_SQL=", "PUSH_ONLY_VALUE_END_SQL=", "PUSH_ONLY_HEADER_SQL=",
        "RUNNER_DELEGATE_PUSH_ONLY_ENABLE_FILE=",
        "runner_is_deploy_delegate()",
    )))
    start = SCRIPT.index("        # 2) approved 작업 원자적 클레임")
    loop = SCRIPT[start:SCRIPT.index('        if [[ -n "$approved" ]]', start)]
    result = run_shell(
        settings + "\n" + function("claim_approved_job").replace("claim_approved_job()", "emit_claim()") + r'''
        project_filter="AND project IN ('GO100','KIS')"
        runner_deploy_handoff_sweep() { echo sweep >&2; }
        sql_escape() { printf "'%s'" "$1"; }
        db_exec() { printf '%s' "$1"; }
        claim_approved_job() { echo claim; emit_claim "$@"; }
        run_cycle() {
        ''' + loop + '\nprintf "%s" "$approved"; }\nrun_cycle',
        RUNNER_DEPLOY_DELEGATE_HOST="delegate", RUNNER_HOST_NAME="local",
        RUNNER_DELEGATE_PUSH_ONLY_ENABLE_FILE=str(switch),
    )
    assert result.returncode == 0
    assert result.stderr == "sweep\n"
    assert result.stdout.startswith("claim\n") == switch.is_file()
    return result.stdout.removeprefix("claim\n")


def test_disabled_only_sweeps():
    assert claim_sql(SWITCH / "missing") == ""


def python_regex(pattern):
    pattern = pattern.replace("[[:blank:]]", r"[ \t]").replace("[[:space:]]", r"\s")
    return pattern.replace(r"\y", r"\b").replace("(?n)", "(?m)")


def sqlite_claim(sql):
    # PostgreSQL의 시간·배열·정규식 문법만 변환하고 실제 선택 조건과 UPDATE를 실행한다.
    assert "FOR UPDATE SKIP LOCKED" in sql
    sql = sql.replace("FOR UPDATE SKIP LOCKED", "").replace("NOW()", "9999999999")
    sql = sql.replace("EXTRACT(EPOCH FROM p.approved_at)", "p.approved_at")
    sql = sql.replace("array_to_string((string_to_array(p.instruction, chr(10)))[1:20], chr(10))",
                      "header(p.instruction)")

    def regex(match):
        value, op, pattern = match.groups()
        pattern = python_regex(pattern)
        prefix = "NOT " if op == "!~*" else ""
        flags = "(?i)" if op == "!~*" else ""
        return f"{prefix}regexp('{flags}{pattern}', {value})"

    value = r"header\(p.instruction\)|regexp_replace\(p.instruction, '[^']+', '', 'g'\)|p.instruction"
    return re.sub(rf"({value}) (!~\*|~) '([^']+)'", regex, sql)


@pytest.mark.parametrize("header", ["PUSH_ONLY:true", "  DEPLOY_POLICY : push_only\r"])
def test_claim_only_new_local_push_only_approvals(header):
    sql = sqlite_claim(claim_sql())
    enabled_at = SWITCH.stat().st_mtime
    rows = [
        ("before", header, enabled_at - 1, "GO100", "local", "approved"),
        ("equal", header, enabled_at, "GO100", "local", "approved"),
        ("unknown", header, None, "GO100", "local", "approved"),
        ("kis", header, enabled_at + 1, "KIS", "local", "approved"),
        ("other_host", header, enabled_at + 1, "GO100", "peer", "approved"),
        ("other_project", header, enabled_at + 1, "AADS", "local", "approved"),
        ("waiting", header, enabled_at + 1, "GO100", "local", "queued"),
        ("eligible", "x\n" * 19 + header, enabled_at + 1, "GO100", "local", "approved"),
    ]
    for index, instruction in enumerate([
        "DEPLOY_ONLY:true", "DEPLOY_POLICY:bluegreen", "PUSH_ONLY:false",
        "description PUSH_ONLY:true", "x\n" * 20 + header, "PUSH_ONLY:trueish",
        *(header + "\n" + conflict for conflict in (
            "DEPLOY_ONLY: true", "DEPLOY_POLICY:release", "BUILD_REQUIRED:true",
            "DEPLOY:true", "RESTART:yes", "GO100_RELEASE_SCOPE:full", "PUSH_ONLY:false",
            "GO100_RELEASE_TRADING_UNITS: all", "GO100_RELEASE_TRADING_UNITS: NONE",
            "GO100_RELEASE_TRADING_UNITS: none\nGO100_RELEASE_TRADING_UNITS: card119",
            "GO100_RELEASE_TRADING_UNITS: none\nGO100_RELEASE_SCOPE: full",
        )),
    ]):
        rows.append((f"excluded{index}", instruction, enabled_at + 1, "GO100", "local", "approved"))
    assert claim_rows(sql, rows) == [("eligible", "GO100", "s")]


@pytest.mark.parametrize(("instruction", "claimed"), [
    ("DEPLOY_POLICY: push_only (사유: 코드만 반영)\nPUSH_ONLY: true", True),
    ("DEPLOY_POLICY: push_only (사유: 코드만 반영)  \r\n본문", True),
    ("PUSH_ONLY: true\t(주석) \r\n본문", True),
    ("PUSH_ONLY: true\nDEPLOY_POLICY: deploy (사유: 배포)", False),
    ("DEPLOY_POLICY: push_only\nPUSH_ONLY: false (사유: 배포)", False),
    ("PUSH_ONLY: true (미완성\nDEPLOY_POLICY: deploy (배포)", False),
    ("DEPLOY_POLICY: push_only (주석) extra", False),
    ("PUSH_ONLY: true\nGO100_RELEASE_TRADING_UNITS: none", True),
    ("GO100_RELEASE_TRADING_UNITS: none \r\nPUSH_ONLY: true", True),
    ("GO100_RELEASE_TRADING_UNITS: none", False),
])
def test_commented_directives(instruction, claimed):
    row = ("job", instruction, SWITCH.stat().st_mtime + 1, "GO100", "local", "approved")
    assert bool(claim_rows(sqlite_claim(claim_sql()), [row])) is claimed


def claim_rows(sql, rows):
    with sqlite3.connect(":memory:") as db:
        db.create_function("header", 1, lambda text: "\n".join(text.split("\n")[:20]))
        db.create_function("regexp", 2, lambda pattern, text: bool(re.search(pattern, text)))
        db.create_function("regexp_replace", 4, lambda text, pattern, new, _: re.sub(python_regex(pattern), new, text))
        db.execute("CREATE TABLE pipeline_jobs (job_id, instruction, approved_at, project, "
                   "runner_host, status, phase, chat_session_id, updated_at)")
        db.executemany("INSERT INTO pipeline_jobs VALUES (?,?,?,?,?,?,'awaiting_approval','s',?)",
                       [(*row, 9999999998) for row in rows])
        claimed = db.execute(sql).fetchall()
        assert db.execute(sql).fetchall() == []
        return claimed


DEPLOY_STUBS = r'''
log() { echo "$*"; }
get_job_instruction() { echo "$INSTRUCTION"; }
resolve_project_workdir() { echo "$REPO"; }
is_aads_dashboard_instruction() { return 1; }
go100_validate_release_instruction() { :; }
acquire_deploy_lock_with_requeue() { :; }
_release_deploy_lock() { echo RELEASE; }
post_to_chat() { :; }
record_runner_event() { :; }
runner_handover_record() { :; }
promote_next_queued() { :; }
_notify_ai() { :; }
sql_escape() { printf "'%s'" "$1"; }
record_git_diagnostics() { echo diagnostic; }
_fail_job() {
    echo "FAIL $3 $4"
    db_update "UPDATE pipeline_jobs SET status='error', phase='error' WHERE job_id='$1';"
}
db_update() { db_exec "$1"; }
db_exec() {
    if [[ "$1" == SELECT* ]]; then echo "$SHA"; return; fi
    echo "$1" >&2
    python3 -c '
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    sql = sys.argv[2].replace("NOW()", "1").replace(" E\x27", " \x27")
    sql = sql.replace("string_agg", "group_concat")
    for row in db.execute(sql):
        print(row[0])
' "$DB" "$1"
}
git() {
    case "$3:$4" in
        ls-remote:origin)
            [[ "$MODE" != unavailable ]] || return 1
            printf '%040d refs/heads/main\n' 1 ;;
        cat-file:-e) return 0 ;;
        merge-base:--is-ancestor)
            if [[ "$5" == "$SHA" ]]; then [[ "$MODE" == already ]]; else [[ "$MODE" != stale ]]; fi ;;
        rev-parse:--show-toplevel) echo "$2" ;;
        rev-parse:--is-inside-work-tree) echo true ;;
        rev-parse:--git-common-dir|rev-parse:--path-format=absolute) echo "$REPO/.git" ;;
        rev-parse:HEAD) [[ "$MODE" != wrong_head ]] && echo "$SHA" ;;
        push:origin)
            echo "$AADS_RUNNER_JOB_ID $*" >> "$PUSH_LOG"
            if [[ "$MODE" == cancelled ]]; then
                db_update "UPDATE pipeline_jobs SET status='cancelled', phase='cancelled' WHERE job_id='job';"
            fi
            [[ "$MODE" == success ]] ;;
        *) echo "UNEXPECTED git $*" >&2; return 99 ;;
    esac
}
attempt_stale_base_rebase() { echo REBASE >&2; return 1; }
'''


def deploy(tmp_path, mode, project="GO100", instruction="PUSH_ONLY:true"):
    db_path = tmp_path / "jobs.db"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE pipeline_jobs (job_id, status, phase, depends_on, commit_hash, "
                   "review_feedback, deployed_at, completed_at, updated_at, error_detail)")
        db.executemany("INSERT INTO pipeline_jobs VALUES (?,?,NULL,?,?,NULL,NULL,NULL,NULL,NULL)", [
            ("job", "deploying", None, SHA), ("z", "queued", "job", None),
            ("a", "queued", "job", None), ("b", "running", "job", None),
            ("c", "queued", "other", None),
        ])
    functions = "\n".join(function(name) for name in (
        "instruction_forbids_deploy", "verify_isolated_job_worktree", "classify_push_state",
        "runner_push_release", "deploy_job",
    ))
    result = run_shell(
        DEPLOY_STUBS + functions + '\ndeploy_job job "$PROJECT" session true',
        DB=str(db_path), REPO=str(tmp_path), PUSH_LOG=str(tmp_path / "push"),
        SHA=SHA, MODE=mode, PROJECT=project, INSTRUCTION=instruction,
    )
    assert "UNEXPECTED" not in result.stderr and "REBASE" not in result.stderr
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT depends_on FROM pipeline_jobs WHERE job_id='a'").fetchone() == ("job",)
        row = db.execute("SELECT status,phase,commit_hash FROM pipeline_jobs WHERE job_id='job'").fetchone()
    return result, row


@pytest.mark.parametrize(("mode", "project"), [("already", "GO100"), ("already", "AADS"), ("success", "GO100")])
def test_push_or_skip_then_log_dependents_once(tmp_path, mode, project):
    result, row = deploy(tmp_path, mode, project, "DEPLOY_POLICY: push_only (사유: 코드 반영)")
    assert result.returncode == 0, result.stderr
    assert row == ("done", "push_only_by_directive", SHA)
    assert result.stdout.count("DELEGATE_PUSH_ONLY_UNBLOCKS job=job dependents=a,z") == 1
    if mode == "already":
        assert "already_in_main" in result.stdout
        assert not (tmp_path / "push").exists()
    else:
        assert (tmp_path / "push").read_text().splitlines() == [
            f"job -C /tmp/aads-wt-job push origin {SHA}:refs/heads/main"
        ]


@pytest.mark.parametrize("mode", ["denied", "stale", "unavailable", "wrong_head"])
def test_failure_keeps_approved_sha_and_never_rebases(tmp_path, mode):
    result, row = deploy(tmp_path, mode)
    assert result.returncode == 1
    assert "RELEASE" in result.stdout
    assert ("deploy_worktree_not_isolated" if mode == "wrong_head" else "push_fail") in result.stdout + result.stderr
    assert row == ("error", "push_fail" if mode == "denied" else "error", SHA)
    assert "DELEGATE_PUSH_ONLY_UNBLOCKS" not in result.stdout
    assert (tmp_path / "push").exists() == (mode == "denied")


def test_denied_push_preserves_concurrent_cancellation(tmp_path):
    result, row = deploy(tmp_path, "cancelled")
    assert result.returncode == 1
    assert row == ("cancelled", "cancelled", SHA)
    assert "RELEASE" in result.stdout
    assert "DELEGATE_PUSH_ONLY_UNBLOCKS" not in result.stdout


@pytest.mark.parametrize(("project", "instruction"), [("KIS", "PUSH_ONLY:true"), ("GO100", "DEPLOY_ONLY:true")])
def test_deploy_rejects_invalid_directive_before_push(tmp_path, project, instruction):
    result, row = deploy(tmp_path, "success", project, instruction)
    assert result.returncode == 1
    assert row == ("error", "error", SHA)
    assert not (tmp_path / "push").exists()
