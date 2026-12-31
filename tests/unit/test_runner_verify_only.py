"""VERIFY_ONLY 읽기 전용 검증 작업: no_changes 를 done/verify_only_passed 로 종결하고 목표를 막지 않는다."""
from __future__ import annotations

import asyncio
import pathlib
import subprocess

import pytest

from app.services import goal_manager
from tests.unit.test_goal_failure_retry import FakePool
from tests.unit.test_goal_progress_unify_and_rework_cascade import CascadeConn

RUNNER = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "pipeline-runner.sh"


def _extract(name: str) -> str:
    lines = RUNNER.read_text(encoding="utf-8").splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith(f"{name}() {{"))
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "}")
    return "\n".join(lines[start:end + 1])


def _bash(script: str) -> tuple[int, str]:
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    return r.returncode, r.stdout


def _is_vo(instruction: str) -> bool:
    code = _extract("is_verify_only_instruction")
    r = subprocess.run(
        ["bash", "-c", f'{code}\nis_verify_only_instruction "$1"', "x", instruction],
        capture_output=True, text=True, timeout=30,
    )
    return r.returncode == 0


@pytest.mark.parametrize("text", [
    "TASK_ID: A\nVERIFY_ONLY:true\nTITLE: t\n",
    "TASK_ID: A\nverify_only: TRUE\n",
    "TASK_ID: A\n  VERIFY_ONLY: true  \n",
])
def test_is_verify_only_accepts_header_lines(text):
    assert _is_vo(text)


@pytest.mark.parametrize("text", [
    "TASK_ID: A\nVERIFY_ONLY:false\n",
    "TASK_ID: A\n본문에서 VERIFY_ONLY:true 를 언급한다\n",
    "TASK_ID: A\n```\nVERIFY_ONLY:true\n```\n",
    "TASK_ID: A\nTITLE: x\n",
])
def test_is_verify_only_rejects_non_header(text):
    assert not _is_vo(text)


FUNCS = [
    "is_verify_only_instruction", "is_read_only_instruction",
    "verify_only_count_detail", "verify_only_count_commands", "verify_only_no_changes_outcome",
    "verify_only_decide_no_changes", "self_verify_extract", "self_verify_project_python",
    "self_verify_rewrite_argv", "self_verify_expand_argv", "self_verify_classify", "pre_review_self_verify",
]

STUBS = r"""
set -o pipefail
record_runner_event() { echo "$*" >>"$EVENTS"; return 0; }
db_update() { return 0; }
sql_escape() { printf "'%s'" "$1"; }
_fail_job() { echo "FAIL_JOB $*" >>"$EVENTS"; return 0; }
log() { :; }
"""


def _harness(tmp_path, body: str) -> str:
    code = "\n".join(_extract(n) for n in FUNCS)
    return f"""export EVENTS={tmp_path}/events RUNNER_HEAVY_DIR={tmp_path}/lane PIPELINE_SELF_VERIFY_LOCK_WAIT_SEC=5
{STUBS}
{code}
{body}"""


@pytest.fixture
def worktree(tmp_path):
    """실제 git worktree 디렉터리: scripts/run_unit_tests.sh 는 대상 이름에 fail 이 있으면 false, 아니면 true 로 동작."""
    wt = tmp_path / "wt"
    (wt / "scripts").mkdir(parents=True)
    (wt / "tests" / "unit").mkdir(parents=True)
    (wt / "scripts" / "run_unit_tests.sh").write_text(
        '#!/bin/bash\nfor a in "$@"; do case "$a" in *fail*) exit 1;; esac; done\nexit 0\n')
    (wt / "scripts" / "run_unit_tests.sh").chmod(0o755)
    for n in ("ok_a", "ok_b", "ok_c", "ok_d", "fail_x"):
        (wt / "tests" / "unit" / f"{n}.py").write_text("")
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    return wt


def _decide(tmp_path, wt, inst: str) -> str:
    r = subprocess.run(
        ["bash", "-c", _harness(tmp_path, 'verify_only_decide_no_changes "$1" "$2" job1 sess1'), "x", inst, str(wt)],
        capture_output=True, text=True, timeout=120,
    )
    assert r.returncode == 0, r.stderr
    return r.stdout


def _inst(*cmds: str, header: str = "TASK_ID: A\nMODE: READ_ONLY\nVERIFY_ONLY:true\n") -> str:
    return header + "\n## 검증 명령\n" + "".join(f"- {c}\n" for c in cmds) + "\n## 수동 검증\n- git diff --check\n"


RUN = "bash scripts/run_unit_tests.sh tests/unit/"


def _detail(inst: str) -> list[int]:
    r = subprocess.run(["bash", "-c", _extract("verify_only_count_detail") + '\nprintf "%s\\n" "$1" | verify_only_count_detail',
                        "x", inst], capture_output=True, text=True, timeout=30)
    return [int(v) for v in r.stdout.split()]


def test_count_every_item_without_dedup_or_allowlist():
    # 같은 명령 4줄 → N=4, duplicate=3 (허용 명령이라 disallowed=0)
    assert _detail(_inst(*[f"{RUN}ok_a.py"] * 4)) == [4, 0, 3]
    # 허용 목록 밖(make test) 도 N 에 들어간다
    assert _detail(_inst(f"{RUN}ok_a.py", "make test")) == [2, 1, 0]
    # 맨 앞이 scripts/ 인 줄, ./scripts/ 줄, bash scripts/ 줄 모두 센다
    assert _detail(_inst("scripts/run_unit_tests.sh tests/unit/ok_a.py", "./scripts/run_unit_tests.sh tests/unit/ok_b.py",
                         f"{RUN}ok_c.py"))[0] == 3
    # 한 줄 백틱 둘 → 2건, 백틱 없으면 줄 전체 1건
    assert _detail(_inst(f"`{RUN}ok_a.py` 그리고 `{RUN}ok_b.py`"))[0] == 2
    assert _detail(_inst("bash -n scripts/pipeline-runner.sh", "python3 -m py_compile app/a.py"))[0] == 2


def test_count_ignores_lines_outside_verify_section():
    inst = ("TASK_ID: A\nREWORK_OF: runner-1\n\n## 배경\n- make test\n\n## 검증 명령\n- " + RUN + "ok_a.py\n"
            "REWORK_OF: runner-2\n\n## 수동 검증\n- git diff --check\n")
    assert _detail(inst) == [1, 0, 0]
    assert _detail("TASK_ID: A\n## 배경\nx\n") == [0, 0, 0]
    assert _detail("TASK_ID: A\n검증 명령:\n- " + RUN + "ok_a.py\n본문 문장\n- make test\n")[0] == 1


def test_count_commands_wrapper_prints_n_only():
    r = subprocess.run(["bash", "-c", _extract("verify_only_count_detail") + "\n" + _extract("verify_only_count_commands")
                        + '\nprintf "%s\\n" "$1" | verify_only_count_commands', "x", _inst(f"{RUN}ok_a.py", "make test")],
                       capture_output=True, text=True, timeout=30)
    assert r.stdout.strip() == "2"


def test_decide_no_section_is_unverified(tmp_path, worktree):
    out = _decide(tmp_path, worktree, "TASK_ID: A\nMODE: READ_ONLY\nVERIFY_ONLY:true\n\n## 배경\nx\n")
    assert out.startswith("cancelled|no_changes|no_changes: verify_only_unverified|")
    assert "no_commands" in out


def test_decide_one_failing_command_is_unverified(tmp_path, worktree):
    out = _decide(tmp_path, worktree, _inst(f"{RUN}ok_a.py", f"{RUN}fail_x.py"))
    assert out.startswith("cancelled|no_changes|no_changes: verify_only_unverified|")
    assert "self_verify_rc=1" in out


def test_decide_all_allowed_commands_pass_is_done(tmp_path, worktree):
    out = _decide(tmp_path, worktree, _inst(f"{RUN}ok_a.py", f"{RUN}ok_b.py", f"{RUN}ok_c.py"))
    assert out == "done|verify_only_passed|||3|3"


def test_decide_cap_exceeded_is_unverified(tmp_path, worktree):
    out = _decide(tmp_path, worktree, _inst(*[f"{RUN}ok_{c}.py" for c in "abcd"]))
    assert out.startswith("cancelled|no_changes|no_changes: verify_only_unverified|")
    assert "cap_exceeded" in out and "not_executed=1" in out


def test_decide_duplicate_lines_count_twice_and_fail_closed(tmp_path, worktree):
    out = _decide(tmp_path, worktree, _inst(f"{RUN}ok_a.py", f"{RUN}ok_a.py"))
    assert out.startswith("cancelled|no_changes|no_changes: verify_only_unverified|")
    assert "executed_pass=1/2" in out and "duplicate=1" in out and "not_executed=1" in out
    assert out.endswith("|2|1")


def test_decide_disallowed_command_is_unverified(tmp_path, worktree):
    out = _decide(tmp_path, worktree, _inst(f"{RUN}ok_a.py", "make test"))
    assert out.startswith("cancelled|no_changes|no_changes: verify_only_unverified|")
    assert "disallowed=1" in out and "not_executed=1" in out


def test_decide_leading_scripts_line_is_counted(tmp_path, worktree):
    out = _decide(tmp_path, worktree, _inst("scripts/run_unit_tests.sh tests/unit/ok_a.py", f"{RUN}ok_b.py"))
    assert out == "done|verify_only_passed|||2|2"


def test_decide_regular_job_is_empty(tmp_path, worktree):
    # VERIFY_ONLY 가 아니면 판정 출력이 비어 기존 cancelled/no_changes 경로를 그대로 탄다.
    assert _decide(tmp_path, worktree, _inst(f"{RUN}ok_a.py", header="TASK_ID: A\n")) == ""


def _early_read_only_done(inst: str) -> bool:
    cond = '! is_verify_only_instruction "$1" && is_read_only_instruction "$1" && [[ -n "x" ]]'
    r = subprocess.run(["bash", "-c", _extract("is_verify_only_instruction") + "\n" + _extract("is_read_only_instruction")
                        + f'\nif {cond}; then echo done; else echo skip; fi', "x", inst],
                       capture_output=True, text=True, timeout=30)
    return r.stdout.strip() == "done"


def test_read_only_alone_keeps_existing_done_and_verify_only_takes_precedence():
    assert _early_read_only_done("TASK_ID: A\nMODE: READ_ONLY\n\n## 검증\n- x\n")
    assert not _early_read_only_done("TASK_ID: A\nMODE: READ_ONLY\nVERIFY_ONLY:true\n\n## 검증\n- x\n")


def _final_no_change_reason(*, vo, detail="", reason="", git_blocked=False) -> str:
    """run_job 이 error_detail 에 넣을 사유를 정하는 구간을 떼어 내 그대로 실행한다."""
    src = RUNNER.read_text(encoding="utf-8")
    anchor = src.index('local no_change_reason="no_changes"')
    start = src.index('            if [[ "$_vo" == 1 ]]; then\n', anchor)
    block = src[start:src.index("            db_update ", start)]
    git_error = "fatal: Unable to create '/r/.git/index.lock': Read-only file system"
    script = "\n".join([
        "set -euo pipefail", _extract("verify_only_error_detail"), _extract("runner_no_changes_reason"),
        "decide() {", 'local no_change_reason="no_changes: 첫 줄" current_model="codex:gpt" _vo="$1" _vo_detail="$2" _vo_reason="$3"',
        'local output_file="$TMP/out" err_file="$TMP/err"', block, 'printf "%s" "$no_change_reason"', "}",
        'TMP=$(mktemp -d); trap \'rm -rf "$TMP"\' EXIT',
        'printf "%s" "$4" > "$TMP/err"; printf "index.lock 읽기 전용" > "$TMP/out"', 'decide "$1" "$2" "$3"',
    ])
    r = subprocess.run(["bash", "-c", script, "x", str(vo), detail, reason, git_error if git_blocked else ""],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_runner_branch_wiring():
    src = RUNNER.read_text(encoding="utf-8")
    assert '! is_verify_only_instruction "$instruction" && is_read_only_instruction "$instruction"' in src
    assert 'verify_only_decide_no_changes "$instruction" "$worktree_dir"' in src
    assert "verify_only_passed" in src and "읽기 전용 검증 통과" in src
    assert "[Runner Guard] VERIFY_ONLY — 검증 명령 rc=0, 변경 없음으로 정상 종결" in src
    # 미커밋 변경 분기는 VERIFY_ONLY 판정보다 앞에 있어야 한다.
    assert src.index("uncommitted_worktree_changes'") < src.index("local _vo=0")
    # 일반 작업의 no_changes 사유에는 VERIFY_ONLY 판정이 섞이지 않는다.
    assert _final_no_change_reason(vo=0, detail="VO", reason="VO") == "no_changes: 첫 줄"


@pytest.fixture
def machine(monkeypatch):
    conn = CascadeConn()
    m = goal_manager.GoalStateMachine()
    calls = {"retry": 0, "check": 0}

    async def pool():
        return FakePool(conn)

    async def columns(_c):
        return set()

    async def no_op(*_a, **_k):
        return None

    async def retry(*_a, **_k):
        calls["retry"] += 1
        return {}

    async def check(_id):
        calls["check"] += 1
        return {"completed": False}

    monkeypatch.setattr(m, "_pool", pool)
    monkeypatch.setattr(m, "_mark_superseded_failures", no_op)
    monkeypatch.setattr(m, "_trace", no_op)
    monkeypatch.setattr(m, "check_milestone_completion", check)
    monkeypatch.setattr(goal_manager, "link_optional_columns", columns)
    monkeypatch.setattr(goal_manager, "ensure_retry_candidate", retry)
    return m, calls


def test_verify_only_passed_goes_to_completion_check(machine):
    m, calls = machine
    asyncio.run(m.update_task_status_with_phase("pipeline_job", "runner-aaaaaaaa", "done", "verify_only_passed", project="AADS"))
    assert calls == {"retry": 0, "check": 1}


def test_regular_cancelled_no_changes_keeps_failure_path(machine):
    m, calls = machine
    asyncio.run(m.update_task_status_with_phase("pipeline_job", "runner-aaaaaaaa", "cancelled", "no_changes", project="AADS"))
    assert calls["retry"] == 1 and calls["check"] == 0


# ───────── R4 ─────────
def _fenced(fence: str, *inner: str, lang: str = "bash", after: str = "") -> str:
    head = "TASK_ID: A\nMODE: READ_ONLY\nVERIFY_ONLY:true\n"
    return head + f"\n## 검증 명령\n{fence}{lang}\n" + "".join(f"{c}\n" for c in inner) + f"{fence}\n{after}\n## 수동 검증\n- git diff --check\n"


def test_r4_backtick_fence_not_counted():
    assert _detail(_fenced("```", f"{RUN}ok_a.py")) == [1, 0, 0]


def test_r4_tilde_fence_not_counted():
    assert _detail(_fenced("~~~", f"{RUN}ok_a.py", lang="")) == [1, 0, 0]


def test_r4_fence_comment_skipped_and_list_after_fence_counted():
    inst = _fenced("```", "# 주석", f"{RUN}ok_a.py", after=f"- {RUN}ok_b.py")
    assert _detail(inst) == [2, 0, 0]


def test_r4_fenced_commands_pass_is_done(tmp_path, worktree):
    # self_verify_extract 는 펜스 안 비목록 줄도 후보로 실행한다(펜스 안 # 줄만 절을 끝냄 → 그 경우 fail-closed).
    out = _decide(tmp_path, worktree, _fenced("```", f"{RUN}ok_a.py", f"{RUN}ok_b.py"))
    assert out == "done|verify_only_passed|||2|2"


def _err_detail(*args: str) -> str:
    r = subprocess.run(["bash", "-c", _extract("verify_only_error_detail") + '\nverify_only_error_detail "$@"', "x", *args],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_r4_error_detail_with_reason():
    assert _err_detail("no_changes: verify_only_unverified", "not_executed=1") == "no_changes: verify_only_unverified (not_executed=1)"


def test_r4_error_detail_without_reason():
    assert _err_detail("no_changes: verify_only_unverified", "") == "no_changes: verify_only_unverified"


def test_r4_error_detail_truncated_to_500():
    assert len(_err_detail("no_changes: verify_only_unverified", "x" * 800)) == 500


@pytest.mark.parametrize(("kwargs", "expected"), [
    ({"vo": 1, "reason": "not_executed=1"}, "no_changes: verify_only_unverified (not_executed=1)"),
    ({"vo": 1, "detail": "no_changes: other", "reason": "rc=1"}, "no_changes: other (rc=1)"),
    # 검증 판정 사유가 있으면 git 오류가 있어도 그 사유를 지킨다.
    ({"vo": 1, "reason": "not_executed=1", "git_blocked": True}, "no_changes: verify_only_unverified (not_executed=1)"),
    ({"vo": 1, "git_blocked": True}, "no_changes: verify_only_unverified (git_index_readonly)"),
    ({"vo": 0, "git_blocked": True}, "no_changes: 첫 줄 (git_index_readonly)"),
])
def test_r4_runner_uses_error_detail_function(kwargs, expected):
    assert _final_no_change_reason(**kwargs) == expected


def _r5_fenced(*lines: str) -> str:
    return "TASK_ID: A\nMODE: READ_ONLY\nVERIFY_ONLY:true\n\n## 검증 명령\n```\n" + "".join(f"{x}\n" for x in lines) + "```\n\n## 수동 검증\n- git diff --check\n"


def test_r5_fence_meta_line_is_counted_as_disallowed():
    # R5-1: 펜스 안 메타 줄 형태(KEY: 값)도 1건으로 세고, 명령이 아니므로 disallowed
    assert _detail(_r5_fenced(f"{RUN}ok_a.py", "REWORK_OF: runner-x")) == [2, 1, 0]


def test_r5_meta_line_outside_fence_still_excluded():
    inst = "TASK_ID: A\nMODE: READ_ONLY\nVERIFY_ONLY:true\n\n## 검증 명령\n- " + RUN + "ok_a.py\nREWORK_OF: runner-x\n\n## 수동 검증\n- git diff --check\n"
    assert _detail(inst) == [1, 0, 0]


def test_r5_fence_meta_line_decide_is_unverified(tmp_path, worktree):
    out = _decide(tmp_path, worktree, _r5_fenced(f"{RUN}ok_a.py", "REWORK_OF: runner-x"))
    assert out.startswith("cancelled|no_changes|no_changes: verify_only_unverified|")
