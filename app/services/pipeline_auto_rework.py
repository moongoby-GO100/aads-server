"""AI 리뷰 반려(REQUEST_CHANGES) 뒤 자동 재작업 제출 (AADS-RUNNER-AUTO-REWORK).

왜 필요한가.
러너는 리뷰가 REQUEST_CHANGES 를 내면 작업을 status='error', phase='review_failed'
로 끝내고, notify 경로는 종료 상태라며 채팅 반응까지 막는다. 제출 시 받은
``max_cycles``(기본 3)는 리뷰 반려에 쓰이지 않았다 — 2026-09-29 AADS 리뷰
19건 중 14건이 반려됐고 ``code_reviews.review_cycle`` 은 전부 1이었다.
그래서 반려가 날 때마다 누군가 R2, R3 … 을 손으로 다시 써야 했고,
그 사이 목표 자동진행은 멈춰 있었다.

여기서는 반려 1건에 재작업 1건을 만든다. 원 지시는 그대로 두고 리뷰 지적과
보존된 산출물 위치를 덧붙인다. 상한은 ``max_cycles - 1`` 라운드(최대 3)이고,
상한을 넘으면 더 제출하지 않고 사람 판단으로 넘긴다.

끄는 법: 환경변수 ``PIPELINE_AUTO_REWORK=0`` 또는 지시서에 ``NO_AUTO_REWORK`` 행.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import uuid
from decimal import Decimal
from typing import Any, NamedTuple

import structlog

logger = structlog.get_logger(__name__)

AUTO_REWORK_ROUND_RE = re.compile(r"^AUTO_REWORK_ROUND:\s*(\d+)\s*/\s*(\d+)\s*$", re.M)
_UNRESOLVED_RE = re.compile(r"해결되지 않|여전히|미해결|그대로 남|still unresolved", re.I)
_REWORK_PARENT_RE = re.compile(r"^AUTO_REWORK_OF:\s*(\S+)\s*$", re.M)
_OPT_OUT_RE = re.compile(r"^\s*NO_AUTO_REWORK\s*$", re.M)
_SECTION_MARK = "## 자동 재작업 — AI 리뷰 반려 지적 교정"
_HEADER_KEYS = ("ALLOW_DUP_JOB", "AUTO_REWORK_OF:", "AUTO_REWORK_ROUND:")
_MAX_ROUNDS_CAP = 3
_MAX_ISSUES = 8
_MAX_ISSUE_CHARS = 600
AUTO_REWORK_FAILURE_PHASES = frozenset({
    "review_failed", "push_stale_base", "deploy_isolated_push_state",
    "deploy_isolated_stale_approval",
})

REWORK_CANDIDATE_SQL_EXPR = (
    "CASE "
    "WHEN status != 'error' THEN 0 "
    "WHEN phase = 'review_failed' THEN (CASE WHEN COALESCE(error_detail, '') LIKE 'review_failed: verdict=REQUEST_CHANGES%' THEN 1 ELSE 0 END) "
    "WHEN phase = 'error' AND COALESCE(error_detail, '') = 'self_verify_failed' THEN 1 "
    "WHEN phase = 'push_stale_base' THEN 1 "
    "WHEN phase = 'deploy_isolated_stale_approval' THEN 1 "
    "WHEN phase = 'error' AND COALESCE(error_detail, '') = 'deploy_isolated_stale_approval' THEN 1 "
    "WHEN (phase = 'deploy_isolated_push_state' OR (phase = 'error' AND COALESCE(error_detail, '') LIKE 'deploy_isolated_push_state%')) "
    "THEN (CASE WHEN COALESCE(error_detail, '') LIKE '%stale_base%' AND COALESCE(error_detail, '') NOT LIKE '%fetch_fail%' THEN 1 ELSE 0 END) "
    "ELSE 0 END"
)


def auto_rework_enabled() -> bool:
    return os.getenv("PIPELINE_AUTO_REWORK", "1").strip().lower() not in {"0", "false", "off", "no"}


def auto_rework_require_progress() -> bool:
    return os.getenv("AUTO_REWORK_REQUIRE_PROGRESS", "1").strip().lower() not in {"0", "false", "off", "no"}


def is_self_verify_failure(status: str, phase: str, error_detail: str) -> bool:
    """Return True only for exact pre-review self_verify_failed terminal rows."""
    return status == "error" and phase == "error" and (error_detail or "") == "self_verify_failed"


def is_auto_rework_candidate(status: str, phase: str, error_detail: str) -> bool:
    """Shared candidate predicate for both notify hooks and background scans.

    Must remain 1:1 equivalent to ``REWORK_CANDIDATE_SQL_EXPR``.
    """
    if status != "error":
        return False
    if phase not in AUTO_REWORK_FAILURE_PHASES and phase != "error":
        return False
    if phase == "review_failed":
        return (error_detail or "").startswith("review_failed: verdict=REQUEST_CHANGES")
    if is_self_verify_failure(status, phase, error_detail):
        return True
    if phase == "push_stale_base":
        return True
    # The older runner stored gate reasons in phase or error_detail.  The
    # stale_approval value only occurs in legacy rows; current preflight
    # classifies stale_base before reaching this point.
    if phase == "deploy_isolated_stale_approval" or phase == "error" and error_detail == "deploy_isolated_stale_approval":
        return True
    if phase == "deploy_isolated_push_state" or phase == "error" and error_detail.startswith("deploy_isolated_push_state"):
        # Old generic rows contain no state and cannot distinguish a network
        # failure from stale_base.  Only an explicit stale_base is recoverable.
        return "stale_base" in error_detail and "fetch_fail" not in error_detail
    return False


def is_request_changes_failure(status: str, phase: str, error_detail: str) -> bool:
    """Backward-compatible alias for ``is_auto_rework_candidate``."""
    return is_auto_rework_candidate(status, phase, error_detail)


_VERIFY_OPT_IN_ANY_DECL_RE = re.compile(r"(?i)^[ \t]*AUTO_VERIFY_REWORK(?:[ \t]*:|[ \t]|$)")
_VERIFY_OPT_IN_CANONICAL_RE = re.compile(r"^AUTO_VERIFY_REWORK:[ \t]+true[ \t]*$")
# DESCRIPTION과 미등록 키는 본문으로 취급한다. 임의의 대문자 키로 헤더를 연장하지 않는다.
_VERIFY_INSTRUCTION_FIELDS = frozenset({
    "TASK_ID", "TITLE", "PROJECT", "PRIORITY", "SIZE", "MODEL", "WORKER_MODEL",
    "TARGET", "START_BASE", "TARGET_FILES", "ALLOWED_FILES", "READ_ONLY_FILES",
    "REFERENCE_FILES", "FORBIDDEN_FILES", "WORKER_SCOPE_EXEMPT",
    "GOAL_ID", "MILESTONE_ID", "DEPENDS_ON", "PARALLEL_GROUP", "APPROVAL", "APPROVAL_CARD_ID",
    "REWORK_OF", "RESUBMIT_OF", "RETRY_OF", "RETRY_OF_LINK", "RESUBMIT_CAP_OVERRIDE",
    "NO_AUTO_DEPLOY", "STOP_AT_AWAITING_APPROVAL", "PUSH_ONLY", "DEPLOY_POLICY",
    "DEPLOY_POLICY_REASON", "DEPLOY_ONLY", "VERIFY_ONLY", "BUILD_REQUIRED", "RUNNER_BUILD_VERIFY",
})
_VERIFY_INSTRUCTION_FLAGS = frozenset({
    "ALLOW_DUP_JOB", "NO_AUTO_REWORK", "NO_REUSE_FAILED_WORKTREE",
    "NO_AUTO_DEPLOY", "STOP_AT_AWAITING_APPROVAL", "PUSH_ONLY",
})
_VERIFY_OPT_IN_STRIP_RE = re.compile(r"(?im)^[ \t]*AUTO_VERIFY_REWORK[ \t]*(?::.*)?$")
_RESUBMIT_CAP_OVERRIDE_STRIP_RE = re.compile(r"(?im)^[ \t]*RESUBMIT_CAP_OVERRIDE[ \t]*(?::.*)?$")
_VERIFY_UNSAFE_RE = re.compile(
    r"(?i)security|authentication|authorization|credential|secret|token|password|"
    r"보안|인증|권한|비밀번호|검증.{0,12}(완화|생략|우회)|"
    r"(?:disable|skip|weaken|bypass).{0,20}(?:test|assert|verif|security)"
)
_VERIFY_SECRET_RE = re.compile(
    r"(?:sk-ant-[A-Za-z0-9_-]{8,}|AKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY|Bearer\s+[A-Za-z0-9._-]{16,})"
)
_VERIFY_HEADER_RE = re.compile(
    r"^related tests: (pytest -q .+?) rc=1(?:\s+interpreter=\S+)(?:\s|$)"
)
_VERIFY_RUNNER_REINVOKE_NOTICE = (
    "수정 재호출 생략: 워커 실행은 run_job 내부의 모델/토큰/재시도 장부에 결합되어 독립 재호출 함수가 없음."
)
_VERIFY_RUNNER_UNAVAILABLE_NOTICE = "테스트 미실행 — 실행할 수 없는 자가검증 명령이 있습니다."
_VERIFY_NON_ASSERTION_ERR_RE = re.compile(
    r"(?m)^(?:ERROR\s+|={3,}\s+ERRORS\s+={3,}|ERROR collecting |INTERNALERROR>|"
    r"E\s+(?!AssertionError(?::|\s|$))"
    r"(?:[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)|Failed|SystemExit|KeyboardInterrupt|BaseException)\b)"
)
_VERIFY_SUMMARY_STAT_KIND = (
    r"(?:failed|passed|skipped|xfailed|xpassed|errors?|warnings?|deselected|"
    r"subtests?\s+(?:passed|failed|skipped))"
)
_VERIFY_SUMMARY_LINE_RE = re.compile(
    rf"^(?P<left>=+[ \t]+)?(?P<stats>\d+\s+{_VERIFY_SUMMARY_STAT_KIND}"
    rf"(?:,\s+\d+\s+{_VERIFY_SUMMARY_STAT_KIND})*)"
    r"\s+in\s+\d+(?:\.\d+)?s(?:\s+\(\d+:\d{2}:\d{2}\))?(?P<right>[ \t]+=+)?$"
)
_VERIFY_SUMMARY_TOKEN_RE = re.compile(rf"^(?P<count>\d+)\s+(?P<kind>{_VERIFY_SUMMARY_STAT_KIND})$")
_VERIFY_SUMMARY_LIKE_RE = re.compile(
    rf"(?:\b\d+\s+{_VERIFY_SUMMARY_STAT_KIND}\b).*\bin\s+\d+(?:\.\d+)?s\b"
)
_VERIFY_FAILED_LINE_RE = re.compile(
    r"^([A-Za-z0-9_./-]+\.py)::([^\n]+?)[ \t]+-[ \t]+(\S.*)$"
)
_VERIFY_LOCATION_LINE_RE = re.compile(r"(?m)^[ \t]*([^\s:]+\.py):(\d+):[ \t]*(.*)$")
_VERIFY_ERROR_LINE_RE = re.compile(r"(?m)^[ \t]*E(?=[ \t]|$)[ \t]*(.*)$")
_VERIFY_ASSERTION_DETAIL_RE = re.compile(r"^(?:assert[ \t]+\S.*|AssertionError:[ \t]*\S.*)$")
_VERIFY_TRUNCATED_RE = re.compile(r"(?i)\.{3}|…|\btruncated\b|\buse -v+ to show\b")
_VERIFY_SAFE_REL_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]+\.py$")
_VERIFY_SAFE_TEST_NAME_RE = re.compile(r"^[A-Za-z0-9_:\[\]-]+$")


def _strip_non_inheritable_directives(text: str) -> str:
    """Remove opt-in and cap-override directive lines so children never inherit them."""
    kept = [
        line for line in (text or "").split("\n")
        if not _VERIFY_OPT_IN_STRIP_RE.match(line)
        and not _RESUBMIT_CAP_OVERRIDE_STRIP_RE.match(line)
    ]
    return "\n".join(kept)


def _sanitize_test_name(test_name: str) -> str:
    """Mask parametrized bracket payloads so test values cannot leak into rework instructions."""
    return re.sub(r"\[[^\]]*\]", "[masked]", test_name)


def _has_single_verify_opt_in(instruction: str) -> bool:
    """Accept one canonical declaration in the uninterrupted initial runner headers."""
    opted_in = False
    for line in (instruction or "").splitlines():
        if _VERIFY_OPT_IN_ANY_DECL_RE.match(line):
            if opted_in or not _VERIFY_OPT_IN_CANONICAL_RE.fullmatch(line):
                return False
            opted_in = True
            continue
        if line.rstrip(" \t") in _VERIFY_INSTRUCTION_FLAGS:
            continue
        key, _, value = line.partition(":")
        if key not in _VERIFY_INSTRUCTION_FIELDS or not value.strip():
            break
    return opted_in


def _normalize_verify_source_path(raw_path: str) -> str | None:
    """Normalize a relative source path or a ``/app/`` container path without traversal."""
    if not raw_path or "\\" in raw_path:
        return None
    if raw_path.startswith("/"):
        if not raw_path.startswith("/app/"):
            return None
        rel = raw_path[5:]
    else:
        rel = raw_path
    if not rel or rel.startswith("/"):
        return None
    segments = rel.split("/")
    if any(seg in {"", ".", ".."} for seg in segments):
        return None
    if not _VERIFY_SAFE_REL_PATH_RE.match(rel):
        return None
    return rel


def _parse_verify_summary_line(line: str) -> dict[str, int] | None:
    """Parse one complete pytest summary line and return normalized stat counts."""
    m = _VERIFY_SUMMARY_LINE_RE.match(line)
    if not m:
        return None
    if bool(m.group("left")) != bool(m.group("right")):
        return None
    counts: dict[str, int] = {}
    for raw_part in m.group("stats").split(","):
        tm = _VERIFY_SUMMARY_TOKEN_RE.match(raw_part.strip())
        if not tm:
            return None
        kind = re.sub(r"\s+", " ", tm.group("kind"))
        if kind == "errors":
            kind = "error"
        elif kind == "warnings":
            kind = "warning"
        elif kind.startswith("subtest "):
            kind = "subtests " + kind[len("subtest "):]
        if kind in counts:
            return None
        counts[kind] = int(tm.group("count"))
    if counts.get("failed") != 1:
        return None
    if counts.get("error", 0) != 0 or counts.get("subtests failed", 0) != 0:
        return None
    return counts


def _matching_verify_assertion(pytest_text: str, location: re.Match[str], reason: str) -> bool:
    """Compare the single E assertion with its location and FAILED summary in memory."""
    errors = list(_VERIFY_ERROR_LINE_RE.finditer(pytest_text))
    if not errors or errors[-1].start() >= location.start():
        return False
    primary = errors[0].group(1).rstrip()
    if not _VERIFY_ASSERTION_DETAIL_RE.fullmatch(primary) or _VERIFY_TRUNCATED_RE.search(pytest_text):
        return False
    if primary.startswith("assert") and primary.endswith(("=", "<", ">")):
        return False
    # pytest can append explanations such as "+  where 2 = run()" to an assertion.
    for extra in errors[1:]:
        if not primary.startswith("assert") or not re.fullmatch(
            r"\+[ \t]+(?:where|and)[ \t]+\S.*", extra.group(1)
        ):
            return False
    # Only the location and summary may abbreviate the primary failure to its type.
    return all(detail.rstrip() in (primary, "AssertionError") for detail in (location.group(3), reason))


def verify_failure_evidence(instruction: str, feedback: Any) -> str | None:
    """Accept only a trusted related-tests pytest assertion tied to explicit TARGET_FILES.

    No raw traceback values are copied into the rework instruction: only validated
    relative paths, sanitized test name, and line number survive.
    """
    if not _has_single_verify_opt_in(instruction or ""):
        return None
    if _VERIFY_UNSAFE_RE.search(instruction or "") or _VERIFY_SECRET_RE.search(instruction or ""):
        return None
    if not isinstance(feedback, str):
        return None
    if _VERIFY_UNSAFE_RE.search(feedback) or _VERIFY_SECRET_RE.search(feedback):
        return None
    blocks = re.split(r"(?m)^\[Runner self-verify\] ", feedback)
    if len(blocks) < 2:
        return None
    prefix = blocks[0].strip()
    if prefix and prefix != _VERIFY_RUNNER_UNAVAILABLE_NOTICE:
        return None
    related_indices: list[tuple[int, str, str]] = []
    for idx, block in enumerate(blocks[1:]):
        first_line = block.split("\n", 1)[0]
        if first_line.startswith("related tests:"):
            m = _VERIFY_HEADER_RE.match(first_line)
            if not m:
                return None
            related_indices.append((idx, m.group(1), block))
    if len(related_indices) != 1:
        return None
    rel_idx, cmd_str, block = related_indices[0]
    if rel_idx != len(blocks[1:]) - 1:
        return None
    for prior_block in blocks[1:-1]:
        prior_head = prior_block.split("\n", 1)[0]
        if re.search(r"\brc=1(?:\s|$)", prior_head) or re.search(r"(?m)^(?:FAILED|ERROR)\s+", prior_block):
            return None

    body_lines = block.splitlines()[1:]
    while body_lines and not body_lines[-1].strip():
        body_lines.pop()
    if not body_lines:
        return None
    if body_lines[-1].strip() == _VERIFY_RUNNER_REINVOKE_NOTICE:
        body_lines.pop()
        while body_lines and not body_lines[-1].strip():
            body_lines.pop()
    if not body_lines:
        return None
    if any("수정 재호출 생략:" in line for line in body_lines):
        return None

    summary_line = body_lines[-1].strip()
    if _parse_verify_summary_line(summary_line) is None:
        return None
    if any(
        _VERIFY_SUMMARY_LINE_RE.match(line.strip()) or _VERIFY_SUMMARY_LIKE_RE.search(line)
        for line in body_lines[:-1]
    ):
        return None

    pytest_text = "\n".join(body_lines)
    if _VERIFY_NON_ASSERTION_ERR_RE.search(pytest_text):
        return None
    failed_lines = list(re.finditer(r"(?m)^[ \t]*FAILED(?=[ \t]|$)[ \t]*(.*)$", pytest_text))
    if len(failed_lines) != 1:
        return None
    fm = _VERIFY_FAILED_LINE_RE.fullmatch(failed_lines[0].group(1))
    if not fm:
        return None
    test_path, raw_test_name = fm.group(1), fm.group(2)
    if test_path.startswith("/") or any(seg in {"", ".", ".."} for seg in test_path.split("/")):
        return None
    safe_test_name = _sanitize_test_name(raw_test_name.strip())
    if not _VERIFY_SAFE_TEST_NAME_RE.match(safe_test_name):
        return None
    try:
        cmd_tokens = shlex.split(cmd_str)
    except ValueError:
        return None
    if len(cmd_tokens) < 3 or cmd_tokens[:2] != ["pytest", "-q"]:
        return None
    if test_path not in cmd_tokens[2:]:
        return None

    locations = list(_VERIFY_LOCATION_LINE_RE.finditer(pytest_text))
    if len(locations) != 1 or locations[0].start() >= failed_lines[0].start():
        return None
    location = locations[0]
    if not _matching_verify_assertion(pytest_text, location, fm.group(3)):
        return None
    raw_path, line_no = location.group(1, 2)
    if int(line_no) < 1:
        return None
    path = _normalize_verify_source_path(raw_path)
    if not path:
        return None

    from app.api.pipeline_runner import _parse_scope_token, _parse_write_scope

    scope = _parse_write_scope(instruction)
    if not scope.explicit or scope.error:
        return None
    if path not in scope.write and _parse_scope_token(path) not in scope.write:
        return None
    return f"관련 pytest assertion 실패: {test_path}::{safe_test_name}; 대상 {path}:{line_no} (출력 값 마스킹)"


_GATE_STAGE = "pre_llm_preservation_gate"
_LINE_RATIO_MARKERS = ("50%를 초과하고 순삭제", "추가 없이 삭제 라인")


def _raw_issues(feedback: Any) -> list[str]:
    if isinstance(feedback, (bytes, bytearray)):
        feedback = feedback.decode("utf-8", "replace")
    if isinstance(feedback, str):
        try:
            feedback = json.loads(feedback)
        except ValueError:
            return []
    if not isinstance(feedback, dict) or not isinstance(feedback.get("issues"), list):
        return []
    return [str(x) for x in feedback["issues"] if str(x).strip()]


def is_deterministic_line_gate_rejection(review: Any) -> bool:
    """재작업으로 바뀔 수 없는 줄 수 비율 사전 게이트 반려인가.

    사전 게이트는 diff 줄 수만 보므로 사유를 적어도 결과가 같다. 이슈가 전부 줄 수
    사유일 때만 True — 심볼·범위 사유가 섞이면 재작업으로 고칠 수 있으니 False.
    판정 근거가 없으면(행 없음, NULL) False 라 기존 동작을 유지한다.
    """
    if not review:
        return False
    if review["failure_stage"] != _GATE_STAGE or review["needs_retry"] is not False:
        return False
    issues = _raw_issues(review["feedback"])
    return bool(issues) and all(any(m in i for m in _LINE_RATIO_MARKERS) for i in issues)


def max_rounds(max_cycles: Any) -> int:
    try:
        cycles = int(max_cycles or 3)
    except (TypeError, ValueError):
        cycles = 3
    return max(0, min(cycles - 1, _MAX_ROUNDS_CAP))


def current_round(instruction: str) -> int:
    m = AUTO_REWORK_ROUND_RE.search(instruction or "")
    return int(m.group(1)) if m else 0


def strip_rework_scaffold(instruction: str) -> str:
    """이전 라운드가 붙인 머리 행과 재작업 절을 걷어내 원 지시만 남긴다.

    남겨 두면 라운드마다 지적 목록이 겹겹이 쌓여 지시가 흐려진다.
    """
    text = instruction or ""
    idx = text.find(_SECTION_MARK)
    if idx >= 0:
        text = text[:idx]
    lines = _strip_non_inheritable_directives(text).split("\n")
    while lines and lines[0].strip().startswith(_HEADER_KEYS):
        lines.pop(0)
    return "\n".join(lines).rstrip() + "\n"


def extract_issues(feedback: Any) -> list[str]:
    """code_reviews.feedback(jsonb 또는 문자열)에서 지적 목록을 꺼낸다."""
    if isinstance(feedback, (bytes, bytearray)):
        feedback = feedback.decode("utf-8", "replace")
    data = feedback
    if isinstance(feedback, str):
        try:
            data = json.loads(feedback)
        except ValueError:
            data = {"summary": feedback}
    issues: list[str] = []
    if isinstance(data, dict):
        raw = data.get("issues") or []
        if isinstance(raw, list):
            issues = [str(x).strip() for x in raw if str(x).strip()]
        if not issues and data.get("summary"):
            issues = [str(data["summary"]).strip()]
    return [i[:_MAX_ISSUE_CHARS] for i in issues[:_MAX_ISSUES]]


def build_rework_instruction(
    *,
    original: str,
    parent_job_id: str,
    round_no: int,
    rounds_max: int,
    issues: list[str],
    commit_hash: str = "",
    score: Any = None,
    failure_phase: str = "review_failed",
    runner_host: str = "",
) -> str:
    base = strip_rework_scaffold(original)
    header = (
        "ALLOW_DUP_JOB\n"
        f"AUTO_REWORK_OF: {parent_job_id}\n"
        f"AUTO_REWORK_ROUND: {round_no}/{rounds_max}\n"
    )
    start = f"`/tmp/aads-wt-{parent_job_id}`"
    if commit_hash:
        start += f" (커밋 `{commit_hash[:12]}`)"
    host_txt = f"러너 서버 `{runner_host}`" if runner_host else "러너 서버 미기록"
    start += f", {host_txt}, `refs/runner-artifacts/{parent_job_id}`"
    issue_lines = "\n".join(f"{i}. {text}" for i, text in enumerate(issues, 1))
    if not issue_lines:
        issue_lines = "1. (종료 사유와 최신 origin/main 기준을 확인하라)"
    score_txt = f" score={score}" if score is not None else ""
    reason = (
        "AI 리뷰 반려" if failure_phase == "review_failed" else
        "러너 관련 시험 assertion 실패" if failure_phase == "self_verify_failed" else
        f"배포 게이트 {failure_phase}"
    )
    section = (
        f"\n{_SECTION_MARK} (라운드 {round_no}/{rounds_max})\n"
        f"직전 작업 {parent_job_id} 이 {reason}로 중단돼 자동으로 다시 제출됐다{score_txt}.\n"
        f"- 출발점: 반려된 산출물 {start}. 처음부터 다시 쓰지 말고, 그 변경을 origin/main 기준 "
        "깨끗한 worktree 로 가져와 이어서 고쳐라. "
        "출발 커밋이 없으면 구현하지 말고 rework_base_unavailable 로 종료하라 "
        "(처음부터 재구현은 사람이 다시 제출할 때만 한다).\n"
        "- 아래 지적을 **전부** 고치고, 각 지적을 어떻게 처리했는지 RESULT 에 번호별로 적어라. "
        "지적이 틀렸다고 판단하면 고치지 말고 근거(코드 위치·테스트)를 적어라.\n"
        "- 원 지시의 범위·금지사항·검증 명령은 그대로다. 지적과 무관한 변경은 하지 마라.\n\n"
        f"리뷰 지적:\n{issue_lines}\n"
    )
    if failure_phase == "self_verify_failed":
        section += "- 검증을 약화하거나 생략하지 말고 원래 관련 시험과 원 지시의 검증을 다시 실행하라.\n"
    return header + base + section


def _hash(project: str, instruction: str) -> str:
    # app.api.pipeline_runner._compute_instruction_hash 와 같은 식이어야 중복 차단이 맞물린다.
    return hashlib.sha256(f"{project}:{instruction}".encode()).hexdigest()[:16]


GOAL_SOURCE_PARENT_ACTIVE_LINK = "parent_active_link"
GOAL_SOURCE_PARENT_COLUMN = "parent_column"

_ACTIVE_LINK_SQL = """
    SELECT l.goal_id, l.milestone_id
    FROM goal_task_links l
    WHERE l.task_type = 'pipeline_job' AND l.task_id = $1
      AND l.tenant_id = $2::uuid
      AND l.goal_id IS NOT NULL
      AND l.link_state = 'active' AND l.superseded_by IS NULL
    ORDER BY l.updated_at DESC NULLS LAST, l.created_at DESC NULLS LAST
    LIMIT 1
"""


class ParentGoalBinding(NamedTuple):
    goal_id: Any
    milestone_id: Any
    source: str


async def resolve_parent_goal_binding(conn, parent: Any) -> ParentGoalBinding:
    """재작업이 상속할 (goal_id, milestone_id) 를 정한다.

    부모의 활성 goal_task_links 가 먼저다. 링크를 재연결해도 pipeline_jobs.goal_id/
    milestone_id 컬럼은 갱신되지 않아서, 컬럼만 복사하면 옛 목표에 다시 묶인다.
    활성 링크가 없거나 조회가 실패하면 컬럼값을 쓴다.

    이 함수는 호출자의 트랜잭션 안에서 불린다. 조회가 PostgreSQL 오류로 실패하면
    그 트랜잭션이 aborted 가 되어 뒤따르는 INSERT 까지 실패하므로, 조회만 SAVEPOINT
    (중첩 ``conn.transaction()``) 로 감싸 실패를 이 안에 가둔다.
    """
    column_binding = ParentGoalBinding(
        parent["goal_id"], parent["milestone_id"], GOAL_SOURCE_PARENT_COLUMN,
    )
    tenant_id = parent["tenant_id"]
    if not tenant_id:
        return column_binding
    try:
        async with conn.transaction():
            link = await conn.fetchrow(_ACTIVE_LINK_SQL, parent["job_id"], tenant_id)
    except Exception as exc:  # noqa: BLE001 — 조회 실패가 재작업 제출을 막으면 안 된다
        logger.warning(
            "pipeline_auto_rework.parent_link_lookup_failed",
            job_id=parent["job_id"], error=str(exc)[:200],
        )
        return column_binding
    if not link:
        return column_binding
    return ParentGoalBinding(link["goal_id"], link["milestone_id"], GOAL_SOURCE_PARENT_ACTIVE_LINK)


async def maybe_submit_auto_rework(conn, job_id: str) -> dict | None:
    """알림(notify)과 스캔(scan) 경로가 공통으로 쓰는 단일 자동 재작업 진입점.

    후보 선별은 ``is_auto_rework_candidate`` / ``REWORK_CANDIDATE_SQL_EXPR`` 로 하고,
    실제 제출은 이 함수 하나를 호출한다. 같은 부모로 notify·scan 이 동시에 불려도
    ``pg_advisory_xact_lock`` + ``AUTO_REWORK_OF`` 존재 검사로 부모당 최대 1건만 만든다.
    """
    if not auto_rework_enabled():
        return None
    row = await conn.fetchrow(
        """
        SELECT job_id, project, instruction, chat_session_id, status, phase, error_detail,
               max_cycles, model, size, worker_model, model_override_reason, parallel_group,
               tenant_id::text AS tenant_id, commit_hash, runner_host, review_score, review_feedback,
               goal_id, milestone_id, depends_on
        FROM pipeline_jobs WHERE job_id = $1
        """,
        job_id,
    )
    if not row:
        return None
    if not is_auto_rework_candidate(row["status"] or "", row["phase"] or "", row["error_detail"] or ""):
        return None
    instruction = row["instruction"] or ""
    if _OPT_OUT_RE.search(instruction):
        return {"skipped": "opt_out", "parent": job_id}
    verify_failure = is_self_verify_failure(row["status"] or "", row["phase"] or "", row["error_detail"] or "")
    verify_evidence = None
    if verify_failure:
        if current_round(instruction) > 0:
            return {"skipped": "verify_once", "parent": job_id}
        verify_evidence = verify_failure_evidence(instruction, row["review_feedback"])
        if not verify_evidence:
            return {"skipped": "verify_evidence_missing", "parent": job_id}
    if row["phase"] == "review_failed":
        gate_review = await conn.fetchrow(
            "SELECT failure_stage, needs_retry, feedback FROM code_reviews "
            "WHERE job_id = $1 ORDER BY created_at DESC LIMIT 1",
            job_id,
        )
        if is_deterministic_line_gate_rejection(gate_review):
            logger.info("pipeline_auto_rework.deterministic_gate", job_id=job_id)
            return {"skipped": "deterministic_gate", "parent": job_id, "category": "PRESERVATION_HARD_GATE"}
    rounds_max = max_rounds(row["max_cycles"])
    next_round = current_round(instruction) + 1
    if next_round > rounds_max:
        logger.info("pipeline_auto_rework.cap_reached", job_id=job_id, rounds_max=rounds_max)
        return {"skipped": "cap_reached", "parent": job_id, "rounds_max": rounds_max}

    async with conn.transaction():
        from app.services import runner_repeat_guard

        if runner_repeat_guard.repeat_guard_enabled():
            from app.services.runner_title_dedup import acquire_title_locks

            await acquire_title_locks(
                conn, project=row["project"], tenant_id=row["tenant_id"], instructions=[instruction],
            )
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1)::bigint)", f"pipeline_auto_rework:{job_id}"
        )
        existing = await conn.fetchval(
            "SELECT job_id FROM pipeline_jobs WHERE instruction LIKE $1 LIMIT 1",
            f"%AUTO_REWORK_OF: {job_id}\n%",
        )
        if existing:
            return {"skipped": "already_submitted", "parent": job_id, "job_id": existing}
        if outcome := await runner_repeat_guard.check_submission(
            conn, tenant_id=row["tenant_id"], project=row["project"], instruction=instruction,
            session_id=row["chat_session_id"], automatic_rework=True,
        ):
            return {"skipped": runner_repeat_guard.REUSED if outcome.get("reused") else outcome["status"],
                    "parent": job_id, **outcome}
        # 리뷰 누락 허용은 self_verify_failed(리뷰 전 사전 검증 실패) 분기에만 한정한다.
        feedback = None if verify_failure else await conn.fetchval(
            "SELECT feedback FROM code_reviews WHERE job_id = $1 ORDER BY created_at DESC LIMIT 1",
            job_id,
        )
        if current_round(instruction) >= 1 and auto_rework_require_progress():
            progress_feedback = feedback or row["review_feedback"] or ""
            if isinstance(progress_feedback, (bytes, bytearray)):
                progress_feedback = progress_feedback.decode("utf-8", "replace")
            if isinstance(progress_feedback, str):
                try:
                    progress_feedback = json.loads(progress_feedback)
                except ValueError:
                    pass
            if not isinstance(progress_feedback, str):
                progress_feedback = json.dumps(progress_feedback, ensure_ascii=False)
            reason = "unresolved_feedback" if _UNRESOLVED_RE.search(progress_feedback) else None
            ancestor = _REWORK_PARENT_RE.search(instruction)
            if reason is None and ancestor and row["review_score"] is not None:
                previous_score = await conn.fetchval(
                    "SELECT review_score FROM pipeline_jobs WHERE job_id = $1", ancestor.group(1),
                )
                if previous_score is not None and (
                    Decimal(str(row["review_score"])) - Decimal(str(previous_score)) < Decimal("0.02")
                ):
                    reason = "score_improvement_below_0.02"
            if reason:
                await conn.execute(
                    "UPDATE pipeline_jobs SET review_feedback = COALESCE(review_feedback, '') || $2 "
                    "WHERE job_id = $1",
                    job_id,
                    f"\n[Auto Rework] 진전 없음({reason}) — 2라운드 생략, CEO 검토 필요",
                )
                logger.info("pipeline_auto_rework.no_progress", job_id=job_id, reason=reason)
                return {"skipped": "no_progress", "parent": job_id, "reason": reason}
        from app.services.goal_failure_retry import ADJUDICATION_GUIDANCE, resubmit_depth, resubmit_max_depth

        depth = await resubmit_depth(conn, row["tenant_id"], instruction, job_id=job_id)
        if depth >= resubmit_max_depth():
            recorded = await conn.fetchval(
                "SELECT COALESCE(logs, '[]'::jsonb) @> '[{\"event\":\"resubmit_cap_exceeded\"}]'::jsonb FROM pipeline_jobs WHERE job_id = $1",
                job_id,
            )
            if not recorded:
                await conn.execute(
                    "UPDATE pipeline_jobs SET logs = COALESCE(logs, '[]'::jsonb) || jsonb_build_array(jsonb_build_object('ts', NOW()::text, 'event', 'resubmit_cap_exceeded', 'depth', $2::int)) WHERE job_id = $1",
                    job_id, depth,
                )
                if row["chat_session_id"]:
                    await conn.execute(
                        "INSERT INTO chat_messages (session_id,role,content,intent,cost,tokens_in,tokens_out,attachments,sources,tools_called) VALUES($1::uuid,'assistant',$2,'runner_notification',0,0,0,'[]'::jsonb,'[]'::jsonb,'[]'::jsonb)",
                        row["chat_session_id"], f"{job_id}: {ADJUDICATION_GUIDANCE}",
                    )
                    await conn.execute("UPDATE chat_sessions SET message_count=message_count+1, updated_at=NOW() WHERE id=$1::uuid", row["chat_session_id"])
            return {"skipped": "resubmit_cap_exceeded", "parent": job_id, "depth": depth}
        issues = extract_issues(feedback)
        if verify_failure:
            issues = [verify_evidence]
        elif row["phase"] != "review_failed":
            issues = [f"배포 게이트 원인: {(row['error_detail'] or row['phase'])[:_MAX_ISSUE_CHARS]}"]
        new_instruction = build_rework_instruction(
            original=instruction,
            parent_job_id=job_id,
            round_no=next_round,
            rounds_max=rounds_max,
            issues=issues,
            commit_hash=row["commit_hash"] or "",
            score=row["review_score"],
            failure_phase="self_verify_failed" if verify_failure else row["phase"],
            runner_host=(row["runner_host"] if "runner_host" in row.keys() else "") or "",
        )
        binding = await resolve_parent_goal_binding(conn, row)
        parent_depends_on = row["depends_on"] if "depends_on" in row.keys() else None
        new_job_id = f"runner-{uuid.uuid4().hex[:8]}"
        await conn.execute(
            """
            INSERT INTO pipeline_jobs
              (job_id, project, instruction, instruction_hash, chat_session_id,
               status, phase, max_cycles, model, size, worker_model, model_override_reason,
               parallel_group, depends_on, review_feedback, logs, goal_id, milestone_id,
               created_at, updated_at, tenant_id)
            VALUES ($1, $2, $3, $4, $5, 'queued', 'queued', $6, $7, $8, $9, $10, $11, $12, $13,
                    jsonb_build_array(jsonb_build_object('ts', NOW()::text,
                        'event', 'auto_rework_submitted', 'parent', $14::text,
                        'goal_source', $18::text)),
                    $15, $16, NOW(), NOW(), $17::uuid)
            """,
            new_job_id, row["project"], new_instruction, _hash(row["project"], new_instruction),
            row["chat_session_id"], row["max_cycles"],
            row["model"] if row["worker_model"] else None, row["size"],
            row["worker_model"], row["model_override_reason"], row["parallel_group"],
            parent_depends_on,
            f"[Auto Rework] {job_id} 반려 지적 {len(issues)}건 교정 라운드 {next_round}/{rounds_max}",
            job_id, binding.goal_id, binding.milestone_id, row["tenant_id"], binding.source,
        )
        await conn.execute("SELECT pg_notify('pipeline_new_job', $1)", new_job_id)
        if row["chat_session_id"]:
            await conn.execute(
                """INSERT INTO chat_messages (session_id,role,content,intent,cost,tokens_in,tokens_out,attachments,sources,tools_called)
                VALUES($1::uuid,'assistant',$2,'runner_notification',0,0,0,'[]'::jsonb,'[]'::jsonb,'[]'::jsonb)""",
                row["chat_session_id"],
                f"🔁 [자동 재작업] `{job_id}` 리뷰 반려 지적 {len(issues)}건을 고치는 작업 `{new_job_id}` 를 "
                f"자동 제출했습니다 (라운드 {next_round}/{rounds_max}). 상한에 닿으면 자동 제출을 멈추고 판단을 요청합니다.",
            )
            await conn.execute(
                "UPDATE chat_sessions SET message_count=message_count+1, updated_at=NOW() WHERE id=$1::uuid",
                row["chat_session_id"],
            )
    logger.info("pipeline_auto_rework.submitted", parent=job_id, job_id=new_job_id, round=next_round)
    return {
        "job_id": new_job_id,
        "parent": job_id,
        "round": next_round,
        "rounds_max": rounds_max,
        "project": row["project"],
        "instruction": new_instruction,
        "goal_id": binding.goal_id,
        "milestone_id": binding.milestone_id,
        "goal_source": binding.source,
    }
