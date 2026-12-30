"""AADS-RUNNER-AUTO-REWORK — 리뷰 반려 뒤 자동 재작업 제출."""
from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager

import pytest

from app.services import pipeline_auto_rework as ar


ORIGINAL = (
    "TASK_ID: AADS-X-20260929\nTITLE: t\nPRIORITY: P1-HIGH\nSIZE: S\n"
    "TARGET: /root/aads/aads-server\nGOAL_ID: 1997c471-ba2e-4f0d-a1e3-9df0dd6d1240\n\n본문\n"
)


def test_only_ai_request_changes_triggers():
    assert ar.is_request_changes_failure("error", "review_failed", "review_failed: verdict=REQUEST_CHANGES score=0.68")
    # 사람(원 세션) 판정 반려, 인프라 보류, 다른 실패는 재작업하지 않는다
    assert not ar.is_request_changes_failure("error", "review_failed", "review_failed: source=origin_session_adjudicator")
    assert not ar.is_request_changes_failure("review_hold", "review_hold", "review_infra_failed: verdict=FLAG")
    assert not ar.is_request_changes_failure("error", "error", "invalid_aads_target")
    assert not ar.is_request_changes_failure("error", "review_failed", "review_failed: verdict=FLAG score=0.1")


def test_max_rounds_follows_max_cycles_with_cap():
    assert ar.max_rounds(3) == 2
    assert ar.max_rounds(None) == 2
    assert ar.max_rounds(1) == 0
    assert ar.max_rounds(10) == 3
    assert ar.max_rounds("x") == 2


def test_extract_issues_from_json_and_fallback():
    fb = json.dumps({"issues": ["a", " ", "b"], "summary": "s"})
    assert ar.extract_issues(fb) == ["a", "b"]
    assert ar.extract_issues({"issues": [], "summary": "요약"}) == ["요약"]
    assert ar.extract_issues("평문 피드백") == ["평문 피드백"]
    assert ar.extract_issues(None) == []
    assert len(ar.extract_issues({"issues": ["x" * 2000] * 20})) == 8


def test_build_keeps_original_and_target_single_row():
    out = ar.build_rework_instruction(
        original=ORIGINAL, parent_job_id="runner-aaaaaaaa", round_no=1, rounds_max=2,
        issues=["지적1", "지적2"], commit_hash="0123456789abcdef", score=0.68,
    )
    assert out.startswith("ALLOW_DUP_JOB\nAUTO_REWORK_OF: runner-aaaaaaaa\nAUTO_REWORK_ROUND: 1/2\n")
    assert ORIGINAL.rstrip() in out
    assert "1. 지적1\n2. 지적2" in out
    assert "/tmp/aads-wt-runner-aaaaaaaa" in out and "0123456789ab" in out
    # 러너 TARGET 검증은 TARGET 행이 2개 이상이면 fail-closed — 1개로 유지돼야 한다
    assert sum(1 for line in out.split("\n") if line.strip().startswith("TARGET")) == 1
    assert ar.current_round(out) == 1


def test_second_round_does_not_stack_previous_section():
    r1 = ar.build_rework_instruction(
        original="ALLOW_DUP_JOB SUPERSEDES: runner-bbbbbbbb\n" + ORIGINAL,
        parent_job_id="runner-aaaaaaaa", round_no=1, rounds_max=2, issues=["옛 지적"],
    )
    r2 = ar.build_rework_instruction(
        original=r1, parent_job_id="runner-cccccccc", round_no=2, rounds_max=2, issues=["새 지적"],
    )
    assert "옛 지적" not in r2
    assert r2.count("AUTO_REWORK_OF:") == 1 and "AUTO_REWORK_OF: runner-cccccccc" in r2
    assert r2.count(ar._SECTION_MARK) == 1
    assert ar.current_round(r2) == 2
    assert r2.split("\n")[3].startswith("TASK_ID:")


class FakeConn:
    def __init__(self, row, existing=None, feedback=None, gate_review=None, previous_score=None):
        self.row = row
        self.previous_score = previous_score
        self.gate_review = gate_review
        self.existing = existing
        self.feedback = feedback
        self.executed: list[tuple] = []

    async def fetchrow(self, sql, *args):
        if "FROM code_reviews" in sql:
            return self.gate_review
        if "FROM goal_task_links" in sql:
            return None
        if args and args[0] != self.row["job_id"]:
            return {"instruction": ORIGINAL}
        return self.row

    async def fetchval(self, sql, *args):
        if "AUTO_REWORK_OF" in (args[0] if args else "") or "instruction LIKE" in sql:
            return self.existing
        if "SELECT review_score" in sql:
            return self.previous_score
        if "code_reviews" in sql:
            return self.feedback
        return None

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        return "OK"

    @asynccontextmanager
    async def _tx(self):
        yield

    def transaction(self):
        return self._tx()


def _row(**kw):
    base = dict(
        job_id="runner-aaaaaaaa", project="AADS", instruction=ORIGINAL,
        chat_session_id="1fa84036-b12d-4497-97f5-076a32645a20", status="error",
        phase="review_failed", error_detail="review_failed: verdict=REQUEST_CHANGES score=0.68",
        max_cycles=3, model="m", size="S", worker_model=None, model_override_reason=None,
        parallel_group=None, tenant_id="00000000-0000-0000-0000-000000000001",
        commit_hash="abc", review_score=0.68, review_feedback=None, goal_id=None, milestone_id=None,
    )
    base.update(kw)
    return base


def _inserts(conn):
    return [a for s, a in conn.executed if "INSERT INTO pipeline_jobs" in s]


def test_submits_one_rework_with_issues(monkeypatch):
    monkeypatch.delenv("PIPELINE_AUTO_REWORK", raising=False)
    conn = FakeConn(_row(), feedback=json.dumps({"issues": ["결함A"]}))
    res = asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    assert res and res["round"] == 1 and res["rounds_max"] == 2
    ins = _inserts(conn)
    assert len(ins) == 1
    new_instruction = ins[0][2]
    assert "결함A" in new_instruction and "AUTO_REWORK_OF: runner-aaaaaaaa" in new_instruction
    assert any("pg_notify" in s for s, _ in conn.executed)
    assert any("INSERT INTO chat_messages" in s for s, _ in conn.executed)


def test_duplicate_notify_does_not_submit_twice():
    conn = FakeConn(_row(), existing="runner-dddddddd")
    res = asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    assert res["skipped"] == "already_submitted"
    assert _inserts(conn) == []


def test_cap_reached_stops():
    r2 = ar.build_rework_instruction(
        original=ORIGINAL, parent_job_id="runner-bbbbbbbb", round_no=2, rounds_max=2, issues=["x"],
    )
    conn = FakeConn(_row(instruction=r2))
    res = asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    assert res["skipped"] == "cap_reached"
    assert _inserts(conn) == []


@pytest.mark.parametrize("row_kw,env", [
    ({"instruction": ORIGINAL + "NO_AUTO_REWORK\n"}, None),
    ({"error_detail": "review_failed: source=origin_session_adjudicator"}, None),
    ({}, "0"),
])
def test_opt_out_paths(monkeypatch, row_kw, env):
    if env is not None:
        monkeypatch.setenv("PIPELINE_AUTO_REWORK", env)
    else:
        monkeypatch.delenv("PIPELINE_AUTO_REWORK", raising=False)
    conn = FakeConn(_row(**row_kw))
    asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    assert _inserts(conn) == []


def test_notify_hook_is_wired_before_terminal_suppression():
    src = open("app/api/pipeline_runner.py", encoding="utf-8").read()
    hook = src.index("maybe_submit_auto_rework(conn, job_id)")
    suppress = src.index('logger.info("pipeline_runner.notify_terminal_suppressed"')
    assert hook < suppress


RATIO_ISSUE = (
    "삭제 라인(157)이 추가 라인(57)의 50%를 초과하고 순삭제가 100줄입니다. "
    "기존 구현 조사표와 삭제 사유가 필요합니다."
)


def _gate_review(issues, stage="pre_llm_preservation_gate", needs_retry=False):
    return {
        "failure_stage": stage,
        "needs_retry": needs_retry,
        "feedback": json.dumps({"issues": issues}),
    }


def test_ratio_only_precheck_rejection_skips_rework():
    conn = FakeConn(_row(), gate_review=_gate_review([RATIO_ISSUE]))
    res = asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    assert res == {
        "skipped": "deterministic_gate", "parent": "runner-aaaaaaaa",
        "category": "PRESERVATION_HARD_GATE",
    }
    assert _inserts(conn) == []
    assert conn.executed == []


def test_ratio_plus_symbol_reason_still_reworks():
    issues = [RATIO_ISSUE, "삭제된 public 함수/클래스/API 라우터가 감지되었습니다: foo"]
    conn = FakeConn(
        _row(), feedback=json.dumps({"issues": issues}), gate_review=_gate_review(issues),
    )
    res = asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    assert res and res["round"] == 1
    assert len(_inserts(conn)) == 1


def test_no_code_reviews_row_keeps_existing_behavior():
    conn = FakeConn(_row(), feedback=json.dumps({"issues": ["결함A"]}), gate_review=None)
    res = asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    assert res and res["round"] == 1
    assert len(_inserts(conn)) == 1


@pytest.mark.parametrize("review", [
    _gate_review([RATIO_ISSUE], stage="review_analysis"),
    _gate_review([RATIO_ISSUE], needs_retry=True),
    {"failure_stage": None, "needs_retry": None, "feedback": None},
    _gate_review([]),
])
def test_gate_check_requires_full_evidence(review):
    assert not ar.is_deterministic_line_gate_rejection(review)


@pytest.mark.parametrize("round_no,feedback,score,previous_score,enabled,skipped", [
    (0, "여전히 결함", 0.68, None, "1", False),
    (1, "해결되지 않았다", 0.68, None, "1", True),
    (1, "결함 교정 필요", 0.67, 0.66, "1", True),
    (1, "결함 교정 필요", 0.68, 0.60, "1", False),
    (1, "미해결", 0.68, None, "0", False),
    (1, "STILL UNRESOLVED", 0.68, None, "1", True),
    (1, "결함 교정 필요", 0.68, 0.66, "1", False),
    (1, "결함 교정 필요", None, 0.66, "1", False),
])
def test_progress_gate(monkeypatch, round_no, feedback, score, previous_score, enabled, skipped):
    monkeypatch.setenv("AUTO_REWORK_REQUIRE_PROGRESS", enabled)
    instruction = ORIGINAL
    if round_no:
        instruction = ar.build_rework_instruction(
            original=ORIGINAL, parent_job_id="runner-bbbbbbbb", round_no=1,
            rounds_max=2, issues=["옛 지적"],
        )
    conn = FakeConn(
        _row(instruction=instruction, review_score=score),
        feedback=json.dumps({"issues": [feedback]}), previous_score=previous_score,
    )
    result = asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    updates = [(sql, args) for sql, args in conn.executed if "UPDATE pipeline_jobs" in sql]
    if skipped:
        assert result["skipped"] == "no_progress"
        assert result["parent"] == "runner-aaaaaaaa" and result["reason"]
        assert _inserts(conn) == []
        assert len(updates) == 1
        sql, args = updates[0]
        assert "status" not in sql and "phase" not in sql
        assert args[0] == "runner-aaaaaaaa"
        assert "2라운드 생략, CEO 검토 필요" in args[1]
    else:
        assert result["round"] == round_no + 1
        assert len(_inserts(conn)) == 1
        assert updates == []


def test_progress_uses_job_feedback_when_latest_review_missing():
    instruction = ar.build_rework_instruction(
        original=ORIGINAL, parent_job_id="runner-bbbbbbbb", round_no=1,
        rounds_max=2, issues=["옛 지적"],
    )
    conn = FakeConn(_row(instruction=instruction, review_feedback="그대로 남아 있음"))
    result = asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    assert result["skipped"] == "no_progress"
    assert _inserts(conn) == []


@pytest.mark.parametrize("value", ["0", "false", "off", "no", " FALSE "])
def test_progress_env_false_values(monkeypatch, value):
    monkeypatch.setenv("AUTO_REWORK_REQUIRE_PROGRESS", value)
    assert not ar.auto_rework_require_progress()


@pytest.fixture
def isolated_test_jwt_secret(monkeypatch):
    if not os.environ.get("JWT_SECRET_KEY"):
        monkeypatch.setenv("JWT_SECRET_KEY", "test-only-jwt-secret-key")


VERIFY_INSTRUCTION = (
    "AUTO_VERIFY_REWORK: true\nTARGET_FILES: app/example.py\n"
    "TASK_ID: EXAMPLE\n\n구현을 교정한다.\n"
)
INCOMPLETE_VERIFY_FEEDBACK = (
    "[Runner self-verify] related tests: pytest -q tests/unit/test_example.py rc=1 interpreter=python\n"
    "E   AssertionError: confidential-value\n"
    "app/example.py:42: AssertionError\n"
    "FAILED tests/unit/test_example.py::test_example - AssertionError\n"
    "수정 재호출 생략: 워커 실행은 run_job 내부의 모델/토큰/재시도 장부에 결합되어 독립 재호출 함수가 없음.\n"
)
VERIFY_FEEDBACK = (
    "[Runner self-verify] related tests: pytest -q tests/unit/test_example.py rc=1 interpreter=python\n"
    "E   AssertionError: confidential-value\n"
    "app/example.py:42: AssertionError\n"
    "FAILED tests/unit/test_example.py::test_example - AssertionError\n"
    "1 failed in 0.05s\n"
    "수정 재호출 생략: 워커 실행은 run_job 내부의 모델/토큰/재시도 장부에 결합되어 독립 재호출 함수가 없음.\n"
)


@pytest.mark.parametrize("primary,location,reason,expected", [
    ("assert 2 == 1", "assert 9 == 10", "assert 8 == 0", 0),
    ("assert 2 == 1", "assert 9 == 10", "assert 2 == 1", 0),
    ("assert 2 == 1", "assert 2 == 1", "assert 8 == 0", 0),
    ("assert 2 == 1", "AssertionError", "assert 8 == 0", 0),
    ("assert 2 == 1", "assert 9 == 10", "AssertionError", 0),
    ("assert 2 == 1\nE   assert 2 == 1", "AssertionError", "assert 2 == 1", 0),
    ("assert 2 == 1\nE   assert 9 == 10", "AssertionError", "assert 2 == 1", 0),
    ("assert 2 == 1\nE   AssertionError", "AssertionError", "assert 2 == 1", 0),
    ("assert 2 == 1\nE   ValueError: bad", "AssertionError", "assert 2 == 1", 0),
    ("assert 2 == 1", "AssertionError: other", "assert 2 == 1", 0),
    ("AssertionError: first", "AssertionError", "AssertionError: second", 0),
    ("AssertionError", "assert 2 == 1", "assert 2 == 1", 0),
    ("AssertionError", "AssertionError", "AssertionError", 0),
    ("assert", "AssertionError", "AssertionError", 0),
    ("AssertionError:", "AssertionError", "AssertionError", 0),
    ("assert 2 == 1", "", "assert 2 == 1", 0),
    ("assert 2 == 1", "AssertionError", "", 0),
    ("assert 2 ==", "AssertionError", "assert 2 ==", 0),
    ("assert 2 == 1", "AssertionError", "assert 2 == ...", 0),
    ("assert 2 == ...", "AssertionError", "assert 2 == ...", 0),
    ("assert 2 == 1\nE   ...Full output truncated", "AssertionError", "assert 2 == 1", 0),
    ("assert 2 == 1", "AssertionError", "assert 2 == 1\nE   assert 2 == 1", 0),
    ("assert 2 == 1", "assert 2 == 1", "assert 2 == 1", 1),
    ("assert 2 == 1\nE        +  where 2 = run()", "AssertionError", "assert 2 == 1", 1),
    ("AssertionError: private-value", "AssertionError", "AssertionError: private-value", 1),
])
def test_verify_rework_requires_matching_assertion(isolated_test_jwt_secret, primary, location, reason, expected):
    feedback = (
        "[Runner self-verify] related tests: pytest -q tests/unit/test_example.py rc=1 interpreter=python\n"
        f"E   {primary}\n"
        f"app/example.py:42: {location}\n"
        f"FAILED tests/unit/test_example.py::test_example - {reason}\n"
        "1 failed in 0.05s\n"
    )
    conn = FakeConn(_row(instruction=VERIFY_INSTRUCTION, phase="error", error_detail="self_verify_failed",
                         review_feedback=feedback))
    result = asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    inserts = _inserts(conn)
    assert len(inserts) == expected
    if expected:
        assert "app/example.py:42" in inserts[0][2]
        assert "private-value" not in inserts[0][2]
        assert "2 == 1" not in inserts[0][2]
    else:
        assert result["skipped"] == "verify_evidence_missing"


def test_build_strips_resubmit_cap_override_and_verify_opt_in_preserving_prohibitions():
    from app.services import goal_failure_retry as gfr

    original = (
        "  auto_verify_rework: TRUE\n"
        "\tRESUBMIT_CAP_OVERRIDE: 긴급 예외 사유를 충분히 기재합니다\n"
        "STOP_AT_AWAITING_APPROVAL: true\n"
        "PUSH_ONLY: true\n"
        "NO_AUTO_DEPLOY: true\n"
        "TARGET_FILES: app/example.py\n"
        "TASK_ID: EXAMPLE\n\n"
        "본문\n"
        "  resubmit_cap_override: 본문 내 소문자 예외 지시\n"
        "\tAuTo_VeRiFy_ReWoRk: true\n"
    )
    out = ar.build_rework_instruction(
        original=original,
        parent_job_id="runner-aaaaaaaa",
        round_no=1,
        rounds_max=2,
        issues=["지적1"],
    )
    assert "RESUBMIT_CAP_OVERRIDE" not in out.upper()
    assert gfr._OVERRIDE.search(out) is None
    assert "AUTO_VERIFY_REWORK" not in out.upper()
    assert "STOP_AT_AWAITING_APPROVAL: true" in out
    assert "PUSH_ONLY: true" in out
    assert "NO_AUTO_DEPLOY: true" in out


@pytest.mark.parametrize("summary_line", [
    "1 failed in 0.05s",
    "1 failed in 65.00s (0:01:05)",
    "1 failed, 3 passed, 2 warnings in 65.00s (0:01:05)",
    "=== 1 failed, 1 skipped, 1 warning in 0.42s ===",
])
def test_verify_failure_accepts_actual_runner_pytest_assert_tail(isolated_test_jwt_secret, summary_line):
    fb = (
        "[Runner self-verify] related tests: pytest -q tests/unit/test_example.py rc=1 "
        "interpreter=/root/aads/aads-server/.venv/bin/python (프로젝트 venv)\n"
        "    def test_example():\n"
        ">       assert run() == 1\n"
        "E       assert 2 == 1\n"
        "E        +  where 2 = run()\n\n"
        "app/example.py:42: AssertionError\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/unit/test_example.py::test_example - assert 2 == 1\n"
        f"{summary_line}\n"
        "수정 재호출 생략: 워커 실행은 run_job 내부의 모델/토큰/재시도 장부에 결합되어 독립 재호출 함수가 없음.\n"
    )
    evidence = ar.verify_failure_evidence(VERIFY_INSTRUCTION, fb)
    assert evidence == "관련 pytest assertion 실패: tests/unit/test_example.py::test_example; 대상 app/example.py:42 (출력 값 마스킹)"


def test_verify_failure_accepts_prior_unavailable_notice_before_related_tests(isolated_test_jwt_secret):
    fb = (
        "테스트 미실행 — 실행할 수 없는 자가검증 명령이 있습니다.\n"
        "[Runner self-verify] bash scripts/run_unit_tests.sh rc=2 interpreter=bash scripts/run_unit_tests.sh\n"
        "[run_unit_tests] docker 데몬 접근 불가\n"
        + VERIFY_FEEDBACK
    )
    evidence = ar.verify_failure_evidence(VERIFY_INSTRUCTION, fb)
    assert evidence == "관련 pytest assertion 실패: tests/unit/test_example.py::test_example; 대상 app/example.py:42 (출력 값 마스킹)"


@pytest.mark.parametrize("location_line,e_line,failed_reason", [
    ("/app/app/example.py:42: AssertionError: confidential-val", "E   AssertionError: confidential-val", "AssertionError: confidential-val"),
    ("/app/app/example.py:42: assert 2 == 1", "E   assert 2 == 1", "assert 2 == 1"),
])
def test_verify_failure_accepts_tb_line_inside_app_root(isolated_test_jwt_secret, location_line, e_line, failed_reason):
    fb = (
        "[Runner self-verify] related tests: pytest -q tests/unit/test_example.py rc=1 "
        "interpreter=bash scripts/run_unit_tests.sh\n"
        "F                                                                        [100%]\n"
        "=================================== FAILURES ===================================\n"
        f"{e_line}\n"
        f"{location_line}\n"
        "=========================== short test summary info ============================\n"
        f"FAILED tests/unit/test_example.py::test_example - {failed_reason}\n"
        "1 failed in 0.01s\n"
        "수정 재호출 생략: 워커 실행은 run_job 내부의 모델/토큰/재시도 장부에 결합되어 독립 재호출 함수가 없음.\n"
    )
    evidence = ar.verify_failure_evidence(VERIFY_INSTRUCTION, fb)
    assert evidence == "관련 pytest assertion 실패: tests/unit/test_example.py::test_example; 대상 app/example.py:42 (출력 값 마스킹)"
    assert "confidential-val" not in evidence


@pytest.mark.parametrize("location_line", [
    "/app/tests/unit/test_example.py:12: assert 2 == 1",
    "/tmp/work/app/example.py:42: AssertionError: secret",
    "/root/aads/aads-server/app/example.py:42: AssertionError: secret",
    "/app/../etc/example.py:42: AssertionError: secret",
    "/app//app/example.py:42: AssertionError: secret",
    "/app2/app/example.py:42: AssertionError: secret",
])
def test_verify_failure_rejects_tb_line_outside_app_or_target_files(isolated_test_jwt_secret, location_line):
    fb = (
        "[Runner self-verify] related tests: pytest -q tests/unit/test_example.py rc=1 "
        "interpreter=bash scripts/run_unit_tests.sh\n"
        "E   AssertionError\n"
        f"{location_line}\n"
        "FAILED tests/unit/test_example.py::test_example - AssertionError\n"
        "1 failed in 0.01s\n"
    )
    assert ar.verify_failure_evidence(VERIFY_INSTRUCTION, fb) is None


@pytest.mark.parametrize("instruction,feedback", [
    # 재현 1: 완료 요약 없음 (불완전한 원본 fixture)
    (VERIFY_INSTRUCTION, INCOMPLETE_VERIFY_FEEDBACK),
    # 재현 2: 시간 접미사 포함 1 failed, 1 error
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("1 failed in 0.05s", "1 failed, 1 error in 65.00s (0:01:05)")),
    # 재현 3: 시간 접미사 포함 2 failed
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("1 failed in 0.05s", "2 failed in 65.00s (0:01:05)")),
    # 재현 4: 정상 선언 옆에 값 없는 선언
    ("AUTO_VERIFY_REWORK: true\nAUTO_VERIFY_REWORK:\nTARGET_FILES: app/example.py\nTASK_ID: EXAMPLE\n\n본문\n", VERIFY_FEEDBACK),
    # 재현 5: 정상 선언 옆에 false # disabled 선언
    ("AUTO_VERIFY_REWORK: true\nAUTO_VERIFY_REWORK: false # disabled\nTARGET_FILES: app/example.py\nTASK_ID: EXAMPLE\n\n본문\n", VERIFY_FEEDBACK),
])
def test_verify_failure_reproduces_five_rejected_cases(isolated_test_jwt_secret, instruction, feedback):
    assert ar.verify_failure_evidence(instruction, feedback) is None
    conn = FakeConn(_row(instruction=instruction, phase="error", error_detail="self_verify_failed",
                         review_feedback=feedback))
    asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    assert not _inserts(conn)


@pytest.mark.parametrize("prefix", [
    "DESCRIPTION: sample\n",
    "## test\n",
    "설명\n",
    "TASK_ID: EXAMPLE\nDESCRIPTION: 지시서 예시\nTARGET: /root/aads/aads-server\n",
    "TARGET: /root/aads/aads-server\nTITLE: 교정\nDESCRIPTION: 지시서 예시\n",
    "TASK_ID: EXAMPLE\n\n",
    "TASK_ID: EXAMPLE\n  \t\nTITLE: 예시\n",
    "## 지시서 예시\n",
    "```text\n",
    "~~~\n",
    "> 지시서 예시\n",
    "- 지시서 예시\n",
    "본문 시작\nTASK_ID: EXAMPLE\nTITLE: 예시\n",
    "UNKNOWN_FIELD: value\nTASK_ID: EXAMPLE\n",
    "TITLE: \n",
    "  TASK_ID: EXAMPLE\n",
    "AuTo_VeRiFy_ReWoRk: true\n",
    "AUTO_VERIFY_REWORK: true\nTITLE: 예시\n",
    "AUTO_VERIFY_REWORK: true\n  auto_verify_rework: false\n",
])
def test_verify_rework_rejects_consent_outside_initial_headers(isolated_test_jwt_secret, prefix):
    conn = FakeConn(_row(instruction=prefix + VERIFY_INSTRUCTION, phase="error",
                         error_detail="self_verify_failed", review_feedback=VERIFY_FEEDBACK))
    result = asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    assert result["skipped"] == "verify_evidence_missing"
    assert not _inserts(conn)


def test_verify_rework_accepts_consent_among_runner_headers(isolated_test_jwt_secret):
    instruction = (
        "TARGET: /root/aads/aads-server\nSTART_BASE: origin/main\n"
        "NO_AUTO_DEPLOY: true\nSTOP_AT_AWAITING_APPROVAL: true\nPUSH_ONLY: true\n"
        "DEPLOY_POLICY: push_only\nALLOW_DUP_JOB\nNO_REUSE_FAILED_WORKTREE\n"
        "RESUBMIT_CAP_OVERRIDE: 긴급 예외 사유를 충분히 기재합니다\n"
        "PROJECT: AADS\nPRIORITY: P0\nSIZE: M\nMODEL: 기본 설정\nTITLE: 교정\n"
        + VERIFY_INSTRUCTION
    )
    conn = FakeConn(_row(instruction=instruction, phase="error", error_detail="self_verify_failed",
                         review_feedback=VERIFY_FEEDBACK))
    result = asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    assert result["round"] == 1
    inserted = _inserts(conn)
    assert len(inserted) == 1
    child = inserted[0][2]
    assert "AUTO_VERIFY_REWORK" not in child
    assert "RESUBMIT_CAP_OVERRIDE" not in child
    assert "NO_AUTO_DEPLOY: true" in child
    assert "STOP_AT_AWAITING_APPROVAL: true" in child
    assert "PUSH_ONLY: true" in child
    assert "DEPLOY_POLICY: push_only" in child


def test_verify_failure_submits_masked_evidence_without_review_or_opt_in_inheritance(isolated_test_jwt_secret):
    queried_reviews: list[str] = []

    class TrackingConn(FakeConn):
        async def fetchval(self, sql, *args):
            if "code_reviews" in sql:
                queried_reviews.append(sql)
            return await super().fetchval(sql, *args)

    conn = TrackingConn(_row(
        instruction=VERIFY_INSTRUCTION, phase="error", error_detail="self_verify_failed",
        review_feedback=VERIFY_FEEDBACK, depends_on="runner-parent",
        goal_id="9cb633db-0000-4000-8000-000000000001",
        milestone_id="e9d35a3f-0000-4000-8000-000000000001",
    ))
    result = asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    assert result["round"] == 1
    assert queried_reviews == []
    inserted = _inserts(conn)
    assert len(inserted) == 1
    new_instruction = inserted[0][2]
    assert "app/example.py:42" in new_instruction
    assert "confidential-value" not in new_instruction
    assert "AUTO_VERIFY_REWORK" not in new_instruction
    assert "검증을 약화하거나 생략하지 말고" in new_instruction
    assert inserted[0][4] == conn.row["chat_session_id"]
    assert inserted[0][11] == "runner-parent"
    assert inserted[0][-4] == "9cb633db-0000-4000-8000-000000000001"
    assert inserted[0][-3] == "e9d35a3f-0000-4000-8000-000000000001"
    assert inserted[0][-2] == conn.row["tenant_id"]


def test_verify_failure_masks_parametrized_test_id(isolated_test_jwt_secret):
    fb = VERIFY_FEEDBACK.replace(
        "tests/unit/test_example.py::test_example - AssertionError",
        "tests/unit/test_example.py::test_example[confidential-param] - AssertionError",
    )
    evidence = ar.verify_failure_evidence(VERIFY_INSTRUCTION, fb)
    assert evidence is not None
    assert "test_example[masked]" in evidence
    assert "confidential-param" not in evidence


@pytest.mark.parametrize("instruction,feedback", [
    # 헤더 선언 거부 케이스 (누락/대소문자/들여쓰기/중복/빈값/추가 토큰/모호한 값/본문 오인)
    (VERIFY_INSTRUCTION.replace("AUTO_VERIFY_REWORK: true\n", ""), VERIFY_FEEDBACK),
    (VERIFY_INSTRUCTION.replace("true", "false"), VERIFY_FEEDBACK),
    (VERIFY_INSTRUCTION.replace("AUTO_VERIFY_REWORK: true", "auto_verify_rework: true"), VERIFY_FEEDBACK),
    (VERIFY_INSTRUCTION.replace("AUTO_VERIFY_REWORK: true", "AUTO_VERIFY_REWORK: TRUE"), VERIFY_FEEDBACK),
    (VERIFY_INSTRUCTION.replace("AUTO_VERIFY_REWORK: true", "AUTO_VERIFY_REWORK: True"), VERIFY_FEEDBACK),
    ("  " + VERIFY_INSTRUCTION, VERIFY_FEEDBACK),
    ("\t" + VERIFY_INSTRUCTION, VERIFY_FEEDBACK),
    ("AUTO_VERIFY_REWORK: true\nAUTO_VERIFY_REWORK: true\n" + VERIFY_INSTRUCTION.split("\n", 1)[1], VERIFY_FEEDBACK),
    ("AUTO_VERIFY_REWORK: true\nAUTO_VERIFY_REWORK: false\n" + VERIFY_INSTRUCTION.split("\n", 1)[1], VERIFY_FEEDBACK),
    ("AUTO_VERIFY_REWORK:\n" + VERIFY_INSTRUCTION.split("\n", 1)[1], VERIFY_FEEDBACK),
    ("AUTO_VERIFY_REWORK: true # comment\n" + VERIFY_INSTRUCTION.split("\n", 1)[1], VERIFY_FEEDBACK),
    ("AUTO_VERIFY_REWORK: yes\n" + VERIFY_INSTRUCTION.split("\n", 1)[1], VERIFY_FEEDBACK),
    ("AUTO_VERIFY_REWORK: 1\n" + VERIFY_INSTRUCTION.split("\n", 1)[1], VERIFY_FEEDBACK),
    ("TARGET_FILES: app/example.py\nTASK_ID: EXAMPLE\n\nAUTO_VERIFY_REWORK: true\n", VERIFY_FEEDBACK),
    (VERIFY_INSTRUCTION + "NO_AUTO_REWORK\n", VERIFY_FEEDBACK),
    (VERIFY_INSTRUCTION.replace("TARGET_FILES: app/example.py\n", ""), VERIFY_FEEDBACK),
    # 요약 잘림·누락·다중·혼합·모순·다른 블록·임의 주입 거부
    (VERIFY_INSTRUCTION, INCOMPLETE_VERIFY_FEEDBACK),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("1 failed in 0.05s", "1 failed in 0.0")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("1 failed in 0.05s", "=== 1 failed in 0.05s")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("1 failed in 0.05s", "1 passed in 0.05s")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("1 failed in 0.05s", "1 failed, 1 failed in 0.05s")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("1 failed in 0.05s", "1 failed, 1 subtest failed in 0.05s")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("1 failed in 0.05s", "1 passed in 0.01s\n1 failed in 0.05s")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("1 failed in 0.05s", "1 failed in 0.05s\n1 failed in 0.05s")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK + "injected trailing line\n"),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK + "[Runner self-verify] pytest -q tests/unit/test_other.py rc=0 interpreter=python\n1 passed in 0.01s\n"),
    (VERIFY_INSTRUCTION, "[Runner self-verify] pytest -q tests/unit/test_other.py rc=1 interpreter=python\nFAILED tests/unit/test_other.py::test_other - AssertionError\n" + VERIFY_FEEDBACK),
    (VERIFY_INSTRUCTION, "injected prefix\n" + VERIFY_FEEDBACK),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("related tests:", "")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("rc=1", "rc=2")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace(" interpreter=python", "")),
    (VERIFY_INSTRUCTION, "noise " + VERIFY_FEEDBACK),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("AssertionError", "ImportError")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("E   AssertionError: confidential-value", "E   Failed: nope")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace(" - AssertionError", " - ValueError: bad")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace(" - AssertionError", "")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("1 failed in 0.05s\n", "E   RuntimeError: boom\n1 failed in 0.05s\n")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("1 failed in 0.05s\n", "ERROR tests/unit/test_example.py::test_fixture\n1 failed in 0.05s\n")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("1 failed in 0.05s", "2 failed in 0.12s")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("1 failed in 0.05s", "1 failed, 1 error in 0.12s")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("E   AssertionError: confidential-value\n", "")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("app/example.py:42", "app/other.py:42")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("FAILED tests/unit/test_example.py::", "FAILED tests/unit/test_other.py::")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("1 failed in 0.05s\n", "FAILED tests/unit/test_example.py::test_other - AssertionError\n1 failed in 0.05s\n")),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK.replace("app/example.py:42", "../app/example.py:42")),
    (VERIFY_INSTRUCTION + "보안 검증 우회\n", VERIFY_FEEDBACK),
    (VERIFY_INSTRUCTION + "disable test assertions\n", VERIFY_FEEDBACK),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK + "credential error\n"),
    (VERIFY_INSTRUCTION, VERIFY_FEEDBACK + "sk-ant-oat01-abcdefghij123456\n"),
])
def test_verify_failure_rejects_untrusted_or_ambiguous_evidence(isolated_test_jwt_secret, instruction, feedback):
    conn = FakeConn(_row(instruction=instruction, phase="error", error_detail="self_verify_failed",
                         review_feedback=feedback))
    asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    assert not _inserts(conn)


def test_verify_rework_is_once_and_respects_cap_and_duplicate(isolated_test_jwt_secret):
    previous = ar.build_rework_instruction(original=VERIFY_INSTRUCTION, parent_job_id="runner-bbbbbbbb",
                                            round_no=1, rounds_max=2, issues=["issue"])
    assert "AUTO_VERIFY_REWORK" not in previous
    for instruction, cycles, existing, expected_skip in [
        (previous, 3, None, "verify_once"),
        (VERIFY_INSTRUCTION, 1, None, "cap_reached"),
        (VERIFY_INSTRUCTION, 3, "runner-cccccccc", "already_submitted"),
    ]:
        conn = FakeConn(_row(instruction=instruction, max_cycles=cycles, phase="error",
                             error_detail="self_verify_failed", review_feedback=VERIFY_FEEDBACK), existing=existing)
        result = asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
        assert result["skipped"] == expected_skip
        assert not _inserts(conn)


def test_verify_rework_respects_same_failure_repeat_guard(isolated_test_jwt_secret, monkeypatch):
    from app.services import runner_repeat_guard

    async def fake_check(*args, **kwargs):
        return {"status": runner_repeat_guard.BLOCKED, "evidence_job_ids": ["runner-aaaaaaaa", "runner-00000000"]}

    monkeypatch.setattr(runner_repeat_guard, "check_submission", fake_check)
    conn = FakeConn(_row(instruction=VERIFY_INSTRUCTION, phase="error", error_detail="self_verify_failed",
                         review_feedback=VERIFY_FEEDBACK))
    result = asyncio.run(ar.maybe_submit_auto_rework(conn, "runner-aaaaaaaa"))
    assert result["skipped"] == runner_repeat_guard.BLOCKED
    assert not _inserts(conn)


def test_concurrent_notify_and_scan_submit_only_one_rework(isolated_test_jwt_secret):
    shared_lock = asyncio.Lock()
    inserted_ids: list[str] = []

    class ConcurrentConn(FakeConn):
        def __init__(self, row):
            super().__init__(row)
            self._tx_depth = 0

        @asynccontextmanager
        async def _tx(self):
            self._tx_depth += 1
            try:
                if self._tx_depth == 1:
                    async with shared_lock:
                        yield
                else:
                    yield
            finally:
                self._tx_depth -= 1

        async def fetchval(self, sql, *args):
            if "instruction LIKE" in sql:
                await asyncio.sleep(0)
                return inserted_ids[0] if inserted_ids else None
            return await super().fetchval(sql, *args)

        async def execute(self, sql, *args):
            if "INSERT INTO pipeline_jobs" in sql:
                inserted_ids.append(args[0])
            return await super().execute(sql, *args)

    row = _row(instruction=VERIFY_INSTRUCTION, phase="error", error_detail="self_verify_failed",
               review_feedback=VERIFY_FEEDBACK)
    conn1, conn2 = ConcurrentConn(row), ConcurrentConn(row)

    async def run_both():
        return await asyncio.gather(
            ar.maybe_submit_auto_rework(conn1, "runner-aaaaaaaa"),
            ar.maybe_submit_auto_rework(conn2, "runner-aaaaaaaa"),
        )

    r1, r2 = asyncio.run(run_both())
    submitted = [r for r in (r1, r2) if r and not r.get("skipped")]
    skipped = [r for r in (r1, r2) if r and r.get("skipped") == "already_submitted"]
    assert len(submitted) == 1
    assert len(skipped) == 1
    assert len(_inserts(conn1)) + len(_inserts(conn2)) == 1
    assert skipped[0]["job_id"] == submitted[0]["job_id"]


def test_verify_candidate_sql_matches_shared_predicate():
    import sqlite3
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE jobs (status TEXT, phase TEXT, error_detail TEXT)")
    for status, phase, detail in [
        ("error", "error", "self_verify_failed"),
        ("done", "error", "self_verify_failed"),
        ("error", "review_failed", "self_verify_failed"),
        ("error", "error", "self_verify_failed: extra"),
    ]:
        db.execute("DELETE FROM jobs")
        db.execute("INSERT INTO jobs VALUES (?, ?, ?)", (status, phase, detail))
        candidate = db.execute(f"SELECT {ar.REWORK_CANDIDATE_SQL_EXPR} FROM jobs").fetchone()[0]
        assert bool(candidate) == ar.is_auto_rework_candidate(status, phase, detail)
        assert bool(candidate) == ar.is_request_changes_failure(status, phase, detail)
