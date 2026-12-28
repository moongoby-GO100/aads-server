"""AADS-RUNNER-DIFF-BODY-WITHHOLD-20261227

지시서 머리말에 `DIFF_BODY:withhold` 가 있는 작업은 diff 본문(삭제 줄의 실제 값)을
채팅·DB·패치 파일에 남기지 않는다. 아래 값은 모두 시험용 가짜다.
"""
import asyncio
import hashlib
import os
import re
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.services.project_change_promoter import extract_changed_files
from app.services.runner_approval_precheck import evaluate_approval_gates

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = (ROOT / "scripts/pipeline-runner.sh").read_text(encoding="utf-8")
SWEEPER = (ROOT / "scripts/review-hold-sweeper.sh").read_text(encoding="utf-8")

FAKE = "zz-fake-removed-value-0000"
MARKED = "TARGET: x\nDIFF_BODY:withhold\n\n본문"
UNMARKED = "TARGET: x\n\n본문에서 `DIFF_BODY:withhold` 표시를 설명한다"
JOB = "runner-abcdef12"
RID = "11111111-1111-4111-8111-111111111111"


def _function(name: str) -> str:
    start = SCRIPT.index(f"\n{name}() {{") + 1
    return SCRIPT[start:SCRIPT.index("\n}\n", start) + 3]


HELPERS = "".join(
    _function(name)
    for name in (
        "sql_escape",
        "instruction_withholds_diff_body",
        "read_job_instruction_strict",
        "job_withholds_diff_body",
        "withhold_diff_body",
        "sanitize_withheld_review_requests",
        "job_diff_changed_files",
    )
)

STUBS = r"""
set -eo pipefail
export DEPLOY_DIRECTIVE_LOOKUP_RETRY_SLEEP=0
log() { echo "LOG $*" >&2; }
db_update() { printf '%s\n' "$1" >> "$DB_LOG"; }
db_exec() {
    case "$1" in
        *"COALESCE(instruction"*) [[ "${INSTRUCTION_FAIL:-0}" == "1" ]] && return 1; printf '%s\n' "$INSTRUCTION" ;;
        *"count(*) FROM code_review_requests"*) echo "${PENDING:-0}" ;;
        *review_request_id*) echo "$RID" ;;
        *) : ;;
    esac
}
"""


def _bash(tmp_path: Path, body: str, *, env: dict | None = None) -> subprocess.CompletedProcess:
    script = tmp_path / "case.sh"
    script.write_text(STUBS + HELPERS + body, encoding="utf-8")
    full_env = {**os.environ, "DB_LOG": str(tmp_path / "db.log"), "RID": RID, "INSTRUCTION": "", **(env or {})}
    result = subprocess.run(
        ["bash", str(script)], env=full_env, capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stderr
    return result


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        capture_output=True, text=True, check=True,
    ).stdout


def _repo(tmp_path: Path, *, commit_change: bool) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "conf.py").write_text(
        f"def load(token='{FAKE}'):\n    a = 1\n    b = 2\n    c = 3\n    d = 4\n    value = '{FAKE}'\n    return value\n"
    )
    (repo / "gone.txt").write_text(f"{FAKE}\n{FAKE}\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (repo / "conf.py").write_text(
        f"def load(token='{FAKE}'):\n    a = 1\n    b = 2\n    c = 3\n    d = 4\n    value = env('X')\n    return value\n"
    )
    (repo / "gone.txt").unlink()
    if commit_change:
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "remove value")
    return repo


def _full_diff(repo: Path) -> str:
    return _git(repo, "diff", "HEAD").rstrip("\n")


def _summarize(tmp_path: Path, diff: str) -> str:
    return _bash(tmp_path, 'withhold_diff_body "$DIFF"\n', env={"DIFF": diff}).stdout


@pytest.mark.parametrize(
    "instruction,expected",
    [
        ("DIFF_BODY:withhold", True),
        ("RUNNER_RULE_2: 안내\nTITLE: t\nDIFF_BODY:  WITHHOLD  \r\n본문", True),
        ("diff_body:Withhold\n", True),
        (UNMARKED, False),
        ("  DIFF_BODY:withhold", False),
        ("DIFF_BODY:withhold 로 표시한다", False),
        ("DIFF_BODY:keep", False),
        ("\n" * 30 + "DIFF_BODY:withhold", False),
        ("", False),
    ],
)
def test_header_detection(tmp_path, instruction, expected):
    out = _bash(
        tmp_path,
        'if instruction_withholds_diff_body "$TEXT"; then echo yes; else echo no; fi\n',
        env={"TEXT": instruction},
    ).stdout.strip()
    assert out == ("yes" if expected else "no")


def test_summary_keeps_headers_and_counts_but_no_body(tmp_path):
    diff = _full_diff(_repo(tmp_path, commit_change=False))
    assert FAKE in diff
    summary = _summarize(tmp_path, diff)

    assert FAKE not in summary
    assert "@@" not in summary
    assert "def load" not in summary
    assert "diff --git a/conf.py b/conf.py\n# [withheld] conf.py | +1 -1\n" in summary
    assert "diff --git a/gone.txt b/gone.txt\n# [withheld] gone.txt | +0 -2\n" in summary
    raw = diff.encode()
    assert summary.endswith(f"# [withheld] sha256={hashlib.sha256(raw).hexdigest()} bytes={len(raw)}\n")


def test_summary_preserves_changed_files_and_passes_approval_gate(tmp_path):
    diff = (
        "diff --git a/app/a.py b/app/a.py\n--- a/app/a.py\n+++ b/app/a.py\n@@ -1 +1 @@ def f():\n"
        f"-k = '{FAKE}'\n+k = None\n"
        "# [stat-only] app/dead.py | -12 (pure deletion, body omitted)\n"
        "# [TRUNCATED] 상한 100바이트 — 생략된 파일: app/b.py, app/c.py(일부만 포함) (외 3개 생략)"
    )
    summary = _summarize(tmp_path, diff)
    assert FAKE not in summary
    assert "# [withheld] app/dead.py | +0 -12" in summary

    files = _bash(
        tmp_path,
        'job_diff_changed_files "$FULL"; echo; job_diff_changed_files "$SUMMARY"; echo\n',
        env={"FULL": diff, "SUMMARY": summary},
    ).stdout.splitlines()
    assert files[0] == files[1] == "app/a.py,app/dead.py,app/b.py,app/c.py"

    git_only = _full_diff(_repo(tmp_path, commit_change=False))
    git_summary = _summarize(tmp_path, git_only)
    assert extract_changed_files(git_summary) == extract_changed_files(git_only)
    checks = evaluate_approval_gates(
        deploy_only=False, git_diff=git_summary, commit_hash="a" * 40,
        changed_files=extract_changed_files(git_summary), review=None,
    )
    assert {c["key"]: c["status"] for c in checks}["git_diff"] == "pass"


def _statement(start_marker: str, end_marker: str) -> str:
    start = SCRIPT.index(start_marker)
    return SCRIPT[start:SCRIPT.index(end_marker, start) + len(end_marker)]


def _main_path(tmp_path: Path, instruction: str) -> tuple[str, str, str]:
    repo = _repo(tmp_path, commit_change=False)
    diff = _full_diff(repo) + f"\n-def removed_helper_{'x'}():"
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")
    prepare = _statement("    # DIFF_BODY:withhold — 저장", '"$diff_body_withheld"\n')
    end = "updated_at=NOW() WHERE job_id='${job_id}';\""
    hold = _statement("        db_update \"UPDATE pipeline_jobs SET status='${review_hold_status}'", end)
    approval = _statement("    db_update \"UPDATE pipeline_jobs SET phase='awaiting_approval',", end)
    chat = _statement('    local diff_summary="', "action='approve')\"\n")
    body = f"""
post_to_chat() {{ printf '%s\\n' "$2" >> "$CHAT_LOG"; }}
_persist_full_diff_if_truncated() {{ :; }}
run_case() {{
    local job_id={JOB} session_id=s instruction="$INSTRUCTION" git_diff="$DIFF" output=ok
    local worktree_dir="$REPO" pre_exec_sha="" _current_head="" approval_commit_sha=HEAD
    local review_hold_status=review_hold review_hold_phase=review_hold review_error_detail=x
    local review_needs_retry=false _ai_reviewer_note=n review_verdict=APPROVE review_score=0.9 review_flag_category=""
{prepare}{hold}
{approval}
{chat}}}
run_case
"""
    chat_log = tmp_path / "chat.log"
    _bash(tmp_path, body, env={"INSTRUCTION": instruction, "DIFF": diff, "REPO": str(repo), "CHAT_LOG": str(chat_log)})
    return diff, (tmp_path / "db.log").read_text(), chat_log.read_text()


def test_marked_job_stores_and_posts_no_body(tmp_path):
    _diff, db, chat = _main_path(tmp_path, MARKED)

    assert FAKE not in db
    assert FAKE not in chat
    assert "removed_helper_x" not in chat
    assert db.count("# [withheld] sha256=") == 2
    assert "diff --git a/conf.py b/conf.py" in chat
    assert "비공개(DIFF_BODY:withhold)" in chat


def test_unmarked_job_stores_and_posts_original_diff(tmp_path):
    diff, db, chat = _main_path(tmp_path, UNMARKED)

    assert db.count(f"git_diff=$esc${diff}$esc$") == 2
    assert f"```diff\n{diff[:3000]}\n```" in chat
    assert "def removed_helper_x():" in chat
    assert "# [withheld]" not in db + chat


def test_ai_review_input_stays_original_in_main_path():
    block = SCRIPT[SCRIPT.index('local review_verdict="APPROVE"'):SCRIPT.index("    local diff_summary=")]
    assert 'local review_diff="$git_diff"' in block
    assert 'review_diff="$stored_git_diff"' not in block
    assert block.count('sanitize_withheld_review_requests "$job_id" "$stored_git_diff"') == 3


@pytest.mark.parametrize("withhold", ["true", "false"])
def test_truncated_full_diff_patch(tmp_path, withhold):
    repo = _repo(tmp_path, commit_change=True)
    out_dir = tmp_path / "runner-diff"
    fn = _function("_persist_full_diff_if_truncated").replace(
        "/root/aads/aads-server/logs/runner-diff", str(out_dir)
    )
    base, head = _git(repo, "rev-parse", "HEAD~1").strip(), _git(repo, "rev-parse", "HEAD").strip()
    _bash(tmp_path, fn + f'_persist_full_diff_if_truncated {JOB} "{repo}" {base} {head} short {withhold}\n')

    patch = (out_dir / f"{JOB}.patch").read_text()
    if withhold == "true":
        assert FAKE not in patch and "# [withheld] sha256=" in patch
    else:
        assert patch == _git(repo, "diff", base, head)


def _preserve(tmp_path: Path, repo: Path, env: dict) -> tuple[str, str]:
    out_dir = tmp_path / "artifacts"
    fn = _function("_preserve_worktree_patch").replace("/root/aads/runner-artifacts", str(out_dir))
    result = _bash(
        tmp_path,
        "runner_artifact_pin() { :; }\n" + fn + f'_preserve_worktree_patch {JOB} "{repo}"\n',
        env=env,
    )
    return (out_dir / f"{JOB}.patch").read_text(), result.stderr


@pytest.mark.parametrize("committed", [False, True])
def test_preserved_patch_has_no_body_when_marked(tmp_path, committed):
    patch, _ = _preserve(tmp_path, _repo(tmp_path, commit_change=committed), {"INSTRUCTION": MARKED})
    assert FAKE not in patch
    assert "diff --git a/conf.py b/conf.py" in patch
    assert "# [withheld] sha256=" in patch


def test_preserved_patch_has_no_body_when_instruction_unreadable(tmp_path):
    patch, log = _preserve(tmp_path, _repo(tmp_path, commit_change=False), {"INSTRUCTION_FAIL": "1"})
    assert FAKE not in patch
    assert "# [withheld] sha256=" in patch
    assert "WITHHELD_INSTRUCTION_UNREADABLE" in log


def test_preserved_patch_unchanged_when_unmarked(tmp_path):
    repo = _repo(tmp_path, commit_change=False)
    patch, _ = _preserve(tmp_path, repo, {"INSTRUCTION": UNMARKED})
    assert patch == _git(repo, "diff", "HEAD")


JQ = r"""
jq() {
    local prev="" a filter="" null=0 input=""
    for a in "$@"; do
        [[ "$a" == "-n" ]] && null=1
        [[ "$prev" == "diff" ]] && command cat "$a" > "$REQ_LOG"
        [[ "$a" == .* ]] && filter="$a"
        prev="$a"
    done
    if (( null )); then echo '{}'; return 0; fi
    input=$(command cat)
    filter="${filter#.}"; filter="${filter%% *}"
    printf '%s' "$input" | grep -o "\"${filter}\":\"\?[^,}\"]*" | head -1 | sed 's/^[^:]*://; s/^"//' || true
}
"""


@pytest.mark.parametrize(
    "instruction,withheld", [(MARKED, True), (UNMARKED, False), ("", True)]
)
def test_rebased_review_stores_summary_but_reviews_original(tmp_path, instruction, withheld):
    repo = _repo(tmp_path, commit_change=True)
    sha = _git(repo, "rev-parse", "HEAD").strip()
    original = _git(repo, "diff", "HEAD~1..HEAD").rstrip("\n")
    body = JQ + r"""
get_job_instruction() { printf '%s' "$INSTRUCTION"; }
json_array_from_lines() { echo '[]'; }
looks_like_git_diff() { return 0; }
cat() { if [[ "$1" == /proc/sys/kernel/random/uuid ]]; then echo "$RID"; else command cat "$@"; fi; }
curl() { printf '{"status":"completed","verdict":"APPROVE","score":0.9}\n200\n'; }
get_job_status() { echo awaiting_approval; }
record_runner_event() { :; }
runner_handover_record() { :; }
post_to_chat() { printf '%s\n' "$2" >> "$CHAT_LOG"; }
_notify_ai() { :; }
promote_next_queued() { :; }
_fail_job() { return 1; }
""" + _function("review_category_is_hold") + _function("review_rebased_aads_sha") + (
        f'review_rebased_aads_sha {JOB} s "{repo}" {sha}\n'
    )
    req, chat = tmp_path / "req.log", tmp_path / "chat.log"
    _bash(tmp_path, body, env={"INSTRUCTION": instruction, "REQ_LOG": str(req), "CHAT_LOG": str(chat)})

    db = (tmp_path / "db.log").read_text()
    posted = chat.read_text() if chat.exists() else ""
    assert req.read_text() == original
    if withheld:
        assert FAKE not in db + posted
        assert "UPDATE code_review_requests SET diff=" in db
    else:
        assert f"git_diff=$esc${original}$esc$" in db
        assert "code_review_requests" not in db


def test_review_request_cleanup_sql(tmp_path):
    diff = _full_diff(_repo(tmp_path, commit_change=False))
    result = _bash(
        tmp_path,
        f'sanitize_withheld_review_requests {JOB} "$(withhold_diff_body "$DIFF")"\n',
        env={"DIFF": diff, "PENDING": "1"},
    )
    sql = (tmp_path / "db.log").read_text()

    assert FAKE not in sql
    assert f"job_id='{JOB}' AND status IN ('completed','failed')" in sql
    assert "payload_sha256" not in sql
    assert "WITHHELD_REVIEW_ROWS_PENDING" in result.stderr


def test_sweeper_excludes_and_logs_withheld_jobs(tmp_path):
    select_sql = SWEEPER.split('select_sql="', 1)[1].split('"\n\ntotal=', 1)[0]
    assert r"COALESCE(git_diff,'') !~ '(?n)^# \[withheld\] sha256='" in select_sql

    start = SWEEPER.index("withheld_rows=$(db_query")
    end = 'done <<< "$withheld_rows"\n'
    snippet = SWEEPER[start:SWEEPER.index(end, start) + len(end)]
    result = _bash(tmp_path, f"SWEEP_BATCH=5\ndb_query() {{ echo {JOB}; }}\n" + snippet)
    assert f"WITHHELD_REREVIEW_SKIP {JOB}" in result.stderr
    assert not (tmp_path / "db.log").exists()


def test_retry_review_refuses_withheld_diff(monkeypatch):
    from app.api import pipeline_runner as api
    from app.core import db_pool
    from app.services import code_reviewer

    row = {
        "status": "review_hold",
        "git_diff": "diff --git a/x b/x\n# [withheld] x | +1 -1\n# [withheld] sha256=" + "a" * 64 + " bytes=10\n",
    }

    class Conn:
        async def fetchrow(self, *_args):
            return row

        async def execute(self, *_args):
            raise AssertionError("withheld 작업은 갱신하지 않는다")

    class Acquire:
        async def __aenter__(self):
            return Conn()

        async def __aexit__(self, *_exc):
            return False

    class Pool:
        def acquire(self):
            return Acquire()

    async def never(**_kwargs):
        raise AssertionError("withheld 작업은 재검수하지 않는다")

    monkeypatch.setattr(db_pool, "get_pool", lambda: Pool())
    monkeypatch.setattr(code_reviewer, "review_code_diff", never)

    with pytest.raises(HTTPException) as caught:
        asyncio.run(api.retry_review(JOB, {"tenant": {"id": "t"}}))
    assert caught.value.status_code == 409
    assert "DIFF_BODY:withhold" in caught.value.detail
    # diff 본문 줄에 나온 표지 문자열은 걸리지 않는다.
    assert not re.search(api._WITHHELD_DIFF_RE, "+# [withheld] sha256=" + "a" * 64)


def test_local_runner_copy_is_identical():
    assert (ROOT / "scripts/pipeline-runner.sh.local").read_bytes() == (ROOT / "scripts/pipeline-runner.sh").read_bytes()
