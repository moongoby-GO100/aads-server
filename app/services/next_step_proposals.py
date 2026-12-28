"""다음 단계 제안을 승인 카드로 올린다.

2026-09-15 CEO 지시 — "대안 다음진행사항을 승인게이트에 올려 내가 승인한
권한 범위면 자동으로 다음단계를 실행될수 있게".

그 전까지 보고서 끝의 "→ 다음 단계 1·2·3" 은 그냥 글자였다. 어디에도
올라가지 않아서 회장님이 매번 "진행해" 를 치셔야 다음이 돌았다. 실측:
2026-09-15 하루에만 "다음단계 진행해" 계열 지시가 반복됐다.

제안을 카드로 올리면 체크 한 번으로 이어진다.

## 막힌 것을 푸는 카드와 다르다

`live_trading_guard` 카드는 **"하려다 막혔다"** 이고, 이 카드는
**"이걸 할까요"** 다. 그래서 `gate_source` 를 나눈다. 화면에서 섞이면
회장님이 둘을 같은 것으로 보고 습관적으로 누르게 되고, 그때 진짜
막아야 할 하나가 같이 통과한다.

## 이미 승인받은 범위는 묻지 않는다

제안에 `tool` 이 적혀 있고 그 도구를 덮는 미션·골 승인이 살아 있으면
운영·승인 게이트 변경을 제외하고 `auto` 로 돌려준다. 같은 것을 두 번 묻지 않는 것이
"끊김없이" 의 핵심이다.

**여기서 승인 여부를 판정하지 않는다.** 실제 실행 시점의 판정은
`live_trading_guard.is_approved()` 가 한다(횟수도 거기서 센다). 이 함수는
"물어볼 필요가 있나" 만 미리 본다 — 읽기 전용이다.

## auto 는 영속 큐에 등록돼야 실행된다 (2026-09-22 교정)

`cards` 와 `auto` 는 수명이 전혀 다르다. 이걸 모르면 "자동 항목이 왜
자동으로 안 되냐" 는 질문을 반드시 받는다.

    cards → agent_permission_requests 에 행이 남는다
          → 대표님이 누르면 project_docs 승인 API 가
            "[시스템] 대표님이 다음 단계를 승인했습니다" 프롬프트를
            세션에 재주입한다 → 에이전트가 다시 불려 실행한다.

    auto  → chat_deferred_reactions 에 항목별로 등록한다.
            큐 ID·상태가 없으면 자동 실행 예정으로 보고하면 안 된다.

승인 카드와 자동 항목 모두 영속 재주입 경로를 쓴다. 대화 본문에
`🟢자동`이라고 적는 것만으로는 이 경로에 등록되지 않는다.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

import structlog

from app.services import live_trading_guard
from app.services.session_auto_approve_policy import (
    GOAL_STATE_CATEGORY, GOAL_STATE_TOOLS, GOAL_WORK_CATEGORY, GOAL_WORK_TOOLS, OPT_IN_TOOLS,
    REACTION_MARKER, READ_ACTIONS,
)

logger = structlog.get_logger()

GATE_SOURCE = "next_step"
ACTION_TYPE = "next_step"

# 한 번에 올릴 수 있는 제안 수. 열 개를 올리면 읽지 않고 누른다.
MAX_STEPS = 5

_RISK_LEVELS = ("low", "medium", "high", "critical")


# ── 항상 카드 판정 (2026-11-24) ─────────────────────────────────────────
# 기존 next_step grant·목표 정책이 덮고 있어도 아래에 해당하면 auto 로 보내지 않는다.
# 목표 보관·취소·완료 판정이 카드 0장으로 실행 큐에 들어간 사고의 재발 방지.
ALWAYS_CARD_RISK_LEVELS = ("critical",)
# 비교 전에 NFKC·소문자 정규화 후 공백·구두점을 제거한다.
# re-start, rm -rf, 전각 문자 및 한글 활용형도 보수적으로 카드로 보낸다.
# 정규식은 중첩 반복 없이 단순 구성만 쓴다(R-BG).
ALWAYS_CARD_KEYWORDS = {
    "goal_state_change": (
        "취소", "보관", "아카이브", "완료 판정", "완료판정", "완료 처리", "완료처리",
        "통합", "흡수", "삭제", "cancel", "archive", "abandon", "merge milestone",
        "새 목표 생성", "신규 목표 등록", "목표 새로 만들기", "p0 변경",
    ),
    "deploy_restart": (
        "배포", "재기동", "재시작", "restart", "deploy", "systemd", "systemctl",
        "docker", "supervisorctl", "rollout",
    ),
    "live_trading": (
        "실매매", "주문", "계좌", "live trading", "live_trading", "order", "account",
    ),
    "backup": ("백업", "backup"),
    "state_change": ("상태 변경", "상태 전환", "change status", "set status", "update status"),
    "process_stop": ("rm -rf", "프로세스 종료"),
    "db_write": (
        "truncate", "drop", "delete", "db_safe_write", "insert into",
    ),
}
# 키워드로 못 잡는 형태 — (분류, 정규식). 목표·마일스톤 뒤에 '완료/종료' 가 붙는 표현,
# DROP/DELETE 구문, UPDATE ... SET.
ALWAYS_CARD_PATTERNS = (
    ("goal_state_change",
     r"(?:목표|마일스톤|goal|milestone)[^\n]{0,60}?(?:완료|종료|complete|close|finish|done)"),
    ("goal_state_change", r"(?:완료|종료)\s*(?:로|으로)?\s*(?:판정|판단|확정|전환|변경)"),
    ("goal_state_change", r"p0\s*로\s*(?:상향|변경|올림)"),
    ("goal_state_change", r"(?:우선순위\s*를?|priority)\s*p0\s*로\s*(?:상향|변경|올림)"),
    ("db_write", r"\b(?:drop|delete|truncate)\b"),
    ("db_write", r"\bupdate\b[\s\S]+?\bset\b"),
    ("process_stop", r"\bkill\b|\bpkill\b"),
)
ALWAYS_CARD_TOOLS = ("db_safe_write", "db_write", "execute_sql_write")
# 도구 이름이 이 조각을 포함하고 목표·마일스톤 계열이면 상태 변경 도구다
# (예: goal_complete, goal_archive, milestone_cancel).
ALWAYS_CARD_TOOL_FRAGMENTS = (
    "complete", "archive", "cancel", "delete", "merge", "close", "abandon", "absorb",
    "update", "finish", "done", "setstatus", "changestatus",
)
ALWAYS_CARD_TOOL_SCOPES = ("goal", "milestone")

_ALWAYS_CARD_PATTERNS_COMPILED = tuple(
    (cat, re.compile(pat)) for cat, pat in ALWAYS_CARD_PATTERNS
)

# ``drop``/``delete``/``truncate`` are destructive verbs. Use the same ASCII
# word boundary in both the destructive classifier and the broader DB-write
# keyword classifier; underscores deliberately count as boundaries.
_DB_WRITE_ASCII_MARKERS = (
    re.compile(r"(?<![a-z0-9])(?:drop|delete|truncate)(?![a-z0-9])"),
)


def _normalize_text(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text or "").lower() if c.isalnum())


def has_goal_change_blocker(value: Any) -> bool:
    """Check goal-state keywords and patterns on decoded text, including nested inputs."""
    if isinstance(value, dict):
        return any(has_goal_change_blocker(key) or has_goal_change_blocker(item) for key, item in value.items())
    if isinstance(value, list):
        return any(has_goal_change_blocker(item) for item in value)
    if not isinstance(value, str):
        return False
    raw = unicodedata.normalize("NFKC", value).lower()
    compact = _normalize_text(raw)
    return (any(_normalize_text(word) in compact for word in ALWAYS_CARD_KEYWORDS["goal_state_change"])
            or any(rx.search(raw) for category, rx in _ALWAYS_CARD_PATTERNS_COMPILED
                   if category == "goal_state_change"))


def always_card_reason_text(text: str, tool: str = "", risk: str = "low") -> Optional[str]:
    """텍스트(+도구·위험도)가 항상 카드 대상이면 이유를, 아니면 None."""
    risk = unicodedata.normalize("NFKC", str(risk or "low")).strip().lower()
    if risk in ALWAYS_CARD_RISK_LEVELS:
        return f"risk={risk}"
    if risk not in _RISK_LEVELS:
        return f"invalid_risk={risk}"
    tool_n = _normalize_text(tool)
    if tool_n in tuple(_normalize_text(t) for t in ALWAYS_CARD_TOOLS):
        return f"tool={tool_n}"
    if tool_n and any(sc in tool_n for sc in ALWAYS_CARD_TOOL_SCOPES):
        for frag in ALWAYS_CARD_TOOL_FRAGMENTS:
            if frag in tool_n:
                return f"goal_state_change:tool={tool_n}"
    raw_body = unicodedata.normalize("NFKC", text or "").lower()
    body = _normalize_text(raw_body)
    for category, words in ALWAYS_CARD_KEYWORDS.items():
        for w in words:
            if _normalize_text(w) in body:
                return f"{category}:{w}"
    for category, rx in _ALWAYS_CARD_PATTERNS_COMPILED:
        m = rx.search(raw_body)
        if m:
            return f"{category}:{m.group(0)[:40]}"
    return None


def always_card_reason(step: Dict[str, Any]) -> Optional[str]:
    """이 제안이 기존 승인과 무관하게 카드로 가야 하면 이유를, 아니면 None.

    기존 호출자의 텍스트 판정 호환 함수다. 제안·재주입은 approval_class 를 쓴다.
    """
    text = "\n".join(str(step.get(k) or "") for k in ("title", "detail"))
    return always_card_reason_text(
        text, str(step.get("tool") or ""), str(step.get("risk") or "low"),
    )


def is_operational_change(title: str, detail: str = "", tool: str = "") -> bool:
    """제안 텍스트만으로 운영 변경 여부를 보수적으로 판별한다(순수 함수).

    원격 명령의 자연어 설명은 읽기 전용 실행을 보장하지 못하므로 카드로 보낸다.
    계약 변경: 주문 언급 조회도 항상 카드. 항상 카드 판정이 주문·계좌를 추가 차단한다.
    """
    text = "\n".join((title, detail, tool)).lower()
    markers = (
        "재기동", "재시작", "restart", "systemctl", "systemd", "journald", "drop-in", "daemon-reload",
        "삭제", "delete", "worktree remove",
        "배포", "deploy", "릴리스 교체", "실매매", "card310", "card119", "live_engine",
    )
    if re.search(r"\b(?:rm|truncate|drop)\b", text):
        return True
    if any(marker in text for marker in markers):
        return True
    if "주문" in text and tool.strip().lower() != "query_database":
        return True
    return tool.strip().lower() in {
        "run_remote_command", "write_remote_file", "patch_remote_file",
        "db_safe_write", "deploy_safe",
    }


# Tool-less proposals use the same destructive-marker check for their displayed
# class and the manual-policy metadata persisted with the card.
_DESTRUCTIVE_MARKERS = (
    re.compile(r"(?<![a-z0-9])(?:delete(?:s|d)?|deleting)(?![a-z0-9])"),
    re.compile(r"(?<![a-z0-9])(?:remove(?:s|d)?|removing)(?![a-z0-9])"),
    re.compile(r"(?<![a-z0-9])drop(?:s|ped|ping)?(?![a-z0-9])"),
    re.compile(r"(?<![a-z0-9])(?:truncate(?:s|d)?|truncating)(?![a-z0-9])"),
    re.compile(r"(?<![a-z0-9])detach(?:es|ed|ing)?(?![a-z0-9])"),
    re.compile(r"(?<![a-z0-9])rm\s"),
)
_FORCE_PUSH_MARKERS = (
    re.compile(r"(?<![a-z0-9])force[\s-]*push(?:es|ed|ing)?(?![a-z0-9])"),
    re.compile(r"(?<![a-z0-9])--force(?![a-z0-9])"),
    re.compile(r"(?<![a-z0-9])push\s+(-f|--force)(?![a-z0-9])"),
)
_DB_TARGET_MARKER = re.compile(
    r"테이블|(?<![가-힣])행(?![가-힣])|레코드|파티션|"
    r"(?<![a-z0-9])(?:row|table|db)(?![a-z0-9])"
)
_REMOVAL_NOISE_MARKERS = ("오탐", "중복", "경고", "소음", "노이즈", "오류 표시")


def _destructive_marker_reason(text: str) -> Optional[str]:
    """Return the manual reason for destructive English/Korean text markers."""
    raw = unicodedata.normalize("NFKC", text or "").lower()
    if any(rx.search(raw) for rx in _FORCE_PUSH_MARKERS) or re.search(r"강제\s*푸시", raw):
        return "force_push"
    if any(rx.search(raw) for rx in _DESTRUCTIVE_MARKERS):
        return "destructive_delete"

    # A Korean "제거" can describe cleaning up a warning/noise in prose. Keep
    # that exception local to its sentence, except when that sentence names DB data.
    for sentence in re.split(r"[\n.;!?—()]", raw):
        if "제거" not in sentence:
            continue
        if any(marker in sentence for marker in _REMOVAL_NOISE_MARKERS) and not _DB_TARGET_MARKER.search(sentence):
            continue
        return "destructive_delete"
    if "삭제" in raw or "지우" in raw:
        return "destructive_delete"
    return None


def _base_approval_class(step: Dict[str, Any]) -> tuple[str, str]:
    """Classify the full proposal before display truncation or policy lookup."""
    raw = unicodedata.normalize("NFKC", "\n".join(
        str(step.get(k) or "") for k in ("title", "detail"))).lower()
    tool = str(step.get("tool") or "").strip().lower()
    risk = str(step.get("risk") or "low").strip().lower()
    structured_opt_in = tool in OPT_IN_TOOLS and "tool_input" in step
    if risk == "critical":
        return "ceo", "risk=critical"
    paths = re.findall(r"(?<![a-z0-9])/[^\s`'\";,()]+", raw)
    cleanup = (not structured_opt_in and "git worktree remove" in raw and bool(paths)
               and all(re.fullmatch(r"/tmp/aads-wt-runner-[0-9a-f]{8}", p) for p in paths)
               and not re.search(r"/(?:root|home|var|opt|etc|srv)/", raw))
    if tool in ("write_remote_file", "patch_remote_file", "pc_execute", "device_command") or (
            tool == "run_remote_command" and not cleanup):
        return "ceo", f"tool={tool}"
    body = _normalize_text(raw)
    for word in ALWAYS_CARD_KEYWORDS["live_trading"]:
        if _normalize_text(word) in body:
            return "ceo", f"live_trading:{word}"
    if live_trading_guard._GUARDED_PATH.search(raw) or live_trading_guard._CRITICAL.search(raw):
        return "ceo", "live_trading:guarded_path"
    if live_trading_guard.is_approval_protected_path(raw) or any(m in raw for m in (
        "승인 게이트", "승인게이트", "approval gate", "approval_gate",
        "live_trading_guard", "next_step_proposals")):
        return "ceo", "approval_gate"
    goal_words = tuple(w for w in ALWAYS_CARD_KEYWORDS["goal_state_change"] if w != "삭제")
    if (any(_normalize_text(w) in body for w in goal_words)
            or ("삭제" in raw and any(w in raw for w in ALWAYS_CARD_TOOL_SCOPES + ("목표", "마일스톤")))
            or (any(sc in _normalize_text(tool) for sc in ALWAYS_CARD_TOOL_SCOPES)
                and any(f in _normalize_text(tool) for f in ALWAYS_CARD_TOOL_FRAGMENTS))
            or any(rx.search(raw) for cat, rx in _ALWAYS_CARD_PATTERNS_COMPILED
                   if cat == "goal_state_change")):
        return "ceo", "goal_state_change"
    markers = ("금지", "없음", "범위 밖", "하지 않", "안 함", "건너뜀", "별도 승인",
               "별도 bluegreen", "다음 bluegreen", "push_only", "push까지")
    # A shared prohibition covers coordinated actions: 배포·재시작 금지.
    sentences = re.split(r"[\n.;—()]", raw)
    clauses = [c for sentence in sentences
               if not any(m in sentence for m in markers)
               for c in sentence.split("·")]
    active = "\n".join(clauses)
    if cleanup:
        return "auto", "auto_class"
    destructive_reason = _destructive_marker_reason(active)
    if destructive_reason:
        return "ceo", destructive_reason
    compact = _normalize_text(active)
    if (any(_normalize_text(w) in compact for w in ALWAYS_CARD_KEYWORDS["process_stop"])
            or any(rx.search(active) for cat, rx in _ALWAYS_CARD_PATTERNS_COMPILED if cat == "process_stop")):
        return "ceo", "process_stop"
    if any(w in raw for w in ("자격증명", "비밀번호", "vault", "credential")):
        return "ceo", "credentials"
    if tool in ALWAYS_CARD_TOOLS:
        inp = step.get("tool_input")
        sql = inp.get("sql") if isinstance(inp, dict) else None
        if isinstance(sql, str) and sql.strip():
            from app.services.db_write_sql_guard import SqlGuardError, validate_single_write

            try:
                if validate_single_write(sql).keyword == "delete":
                    return "ceo", "destructive_delete"
            except SqlGuardError:
                return "ceo", "invalid_db_write"
        return "ceo", f"tool={tool}"
    db_write_keywords = tuple(
        word for word in ALWAYS_CARD_KEYWORDS["db_write"]
        if word not in ("drop", "delete", "truncate")
    )
    if (any(_normalize_text(w) in compact for w in db_write_keywords)
            or any(rx.search(active) for rx in _DB_WRITE_ASCII_MARKERS)
            or any(rx.search(active) for cat, rx in _ALWAYS_CARD_PATTERNS_COMPILED if cat == "db_write")):
        return "ceo", "db_write"
    if re.search(r"마이그레이션\s*적용|alter\s+table", active):
        return "ceo", "destructive_or_db_write"
    if any(float(m) > 5 for m in re.findall(r"\$\s*(\d+(?:\.\d+)?)", raw)) or any(
            w in raw for w in ("결제", "환불", "과금", "payment", "refund")):
        return "ceo", "cost_payment"
    if tool == "pipeline_runner_approve":
        inp = step.get("tool_input")
        if isinstance(inp, dict) and inp.get("action", "approve") != "approve":
            return "ceo", "runner_non_approval"
    if tool == "deploy_safe" or any(_normalize_text(w) in compact for w in (
            *ALWAYS_CARD_KEYWORDS["deploy_restart"], "bluegreen", "릴리스")):
        return "release", "deploy_restart"
    if tool == "pipeline_runner_approve":
        return "ceo", "tool=pipeline_runner_approve"
    if tool in GOAL_STATE_TOOLS and (tool != "work_item_review" or (
            isinstance(step.get("tool_input"), dict) and step["tool_input"].get("decision") == "accept")):
        return "ceo", "goal_state_change"
    if tool in GOAL_WORK_TOOLS:
        return "approve", "goal_state_change:work_item_registration"
    if structured_opt_in:
        return "approve", f"tool={tool}"
    return "auto", "auto_class"


# 승인 정책 f2e126a9 ② — 결정·승인을 요청하는 제목. 승인이 필요 없다는 표현은 제외한다.
_DECISION_REQUEST_TITLE = re.compile(
    r"(?:대표님|ceo)(?:의|께)?\s*(?:결정|승인)(?!\s*(?:이|은)?\s*(?:불필요|필요\s*없|없이))"
)
_DECISION_TITLE_ENDING = re.compile(r"(?:확정|결정)[\s.。!)\]]*$")
_STEP_TITLE_PREFIX = re.compile(r"^\[다음단계\s*\d+\]\s*")


# ①·② 는 사유를 하나로 쓴다. 카드는 위험도를 high 로 올리고 제목을 200자로 자르므로, 사유가 둘이면
# 승인 뒤 재주입 검사에서 다른 쪽 사유가 나와 승인된 항목이 다시 카드로 돌아간다(runner-3bfb2575·989f7f4b).
_AUTO_BLOCK_REASON = "high_risk_or_decision"


def _auto_block_reason(step: Dict[str, Any]) -> Optional[str]:
    """auto 로 분류된 제안을 승인 카드로 돌려야 하면 이유를, 아니면 None(정책 f2e126a9 ①·②)."""
    risk = str(step.get("risk") or "low").strip().lower()
    tool = str(step.get("tool") or "").strip().lower()
    # 재주입 검사는 본문 전체를 title 로 넘긴다. 본문 문구에 걸리지 않게 첫 줄만 본다.
    first_line = str(step.get("title") or "").strip().split("\n", 1)[0]
    title = _STEP_TITLE_PREFIX.sub("", unicodedata.normalize("NFKC", first_line).lower())
    if _DECISION_REQUEST_TITLE.search(title) or _DECISION_TITLE_ENDING.search(title):
        return _AUTO_BLOCK_REASON
    # 알 수 없는 위험도는 _normalize 와 같이 high 로 본다.
    if risk not in ("low", "medium") and tool not in READ_ACTIONS:
        return _AUTO_BLOCK_REASON
    return None


def approval_class(step: Dict[str, Any]) -> tuple[str, str]:
    """기존 범주는 그대로 두고, auto 인 항목만 고위험·결정 안건 검사를 더한다."""
    category, reason = _base_approval_class(step)
    if category == "auto":
        block_reason = _auto_block_reason(step)
        if block_reason:
            return "ceo", block_reason
    return category, reason


def _requires_explicit_card(step: Dict[str, str]) -> bool:
    return approval_class(step)[0] != "auto"


def _approval_min_enabled() -> bool:
    return os.getenv("APPROVAL_MIN_NEXTSTEP_AUTO", "").strip().lower() in {"1", "true", "yes", "on"}


def approval_min_class(step: Dict[str, Any]) -> tuple[str, str, str | None]:
    """Promote eligible runner submissions and label existing read-only auto steps."""
    category, reason = approval_class(step)
    tool = str(step.get("tool") or "").strip().lower()
    if category == "auto" and tool in READ_ACTIONS:
        return category, reason, "read_only"
    if (category, reason) != ("approve", "tool=pipeline_runner_submit"):
        return category, reason, None

    inp = step.get("tool_input")
    policy = _runner_policy_metadata(inp)
    project = policy["project"]
    if not (policy["push_only"] is True and policy["deploy_policy"] == "push_only"
            and policy["mentions_migration"] is False and isinstance(project, str) and project.strip()):
        return category, reason, None
    try:
        cost = Decimal(str(step.get("estimated_cost_usd", 0)))
    except (InvalidOperation, ValueError):
        return category, reason, None
    if not (cost.is_finite() and 0 <= cost <= 5):
        return category, reason, None
    # Apply the existing text rules to the full executable instruction too.
    instruction_class, _ = approval_class({
        "detail": inp["instruction"], "tool": tool, "tool_input": inp,
    })
    if instruction_class != "approve":
        return category, reason, None
    return "auto", "approval_min:runner_push_only", "runner_push_only"


def _work_key(session_id: str, title: str) -> str:
    """제목이 같으면 같은 키. 프로세스가 바뀌어도 같아야 한다.

    파이썬 내장 `hash()` 를 쓰면 프로세스마다 달라진다 — 그래서 승인이
    재사용되지 않던 버그가 있었다(2026-09-15, c65319ee 에서 수정).
    같은 실수를 반복하지 않는다.
    """
    digest = hashlib.sha1(title.encode("utf-8", "replace")).hexdigest()[:7]
    return f"{(session_id or '')[:8]}:{ACTION_TYPE}:{digest}"


async def _session_project(conn, session_id: str) -> str:
    """이 세션이 속한 프로젝트 키(대문자). 모르면 빈 문자열."""
    if not session_id:
        return ""
    try:
        val = await conn.fetchval(
            "SELECT UPPER(COALESCE(w.project_key, '')) "
            "  FROM chat_sessions s "
            "  LEFT JOIN chat_workspaces w ON w.id = s.workspace_id "
            " WHERE s.id = $1::uuid",
            session_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("next_step_project_lookup_failed error=%s", str(exc)[:160])
        return ""
    return str(val or "")


async def _covered_by_existing_grant(
    conn, session_id: str, tool: str, project: str = "",
) -> Optional[str]:
    """이미 받아 둔 승인이 이 제안을 덮고 있으면 그 승인 id 를 준다.

    2026-09-17 대표님 지적 — "승인 팝업이 목표 진행시에도 계속 뜬다".

    원인은 여기였다. 범위가 `mission`·`goal` 두 개일 때 쓴 조회가 그대로
    남아 있었는데, 그 사이 `session`·`project` 두 범위가 붙었다
    (`live_trading_guard.is_approved` 참고). 그래서 대표님이 "이 프로젝트
    전체 100회" 를 눌러 두셔도 다음 단계 카드는 계속 올라왔다 — 실측으로
    24시간에 next_step 카드 197장.

    **범위 목록은 `live_trading_guard.is_approved` 와 같이 움직여야 한다.**
    한쪽만 늘리면 그 범위는 실행 게이트만 통과하고 제안 카드는 계속 묻는다.
    """
    try:
        row = await conn.fetchrow(
            """
            SELECT r.id::text AS id
            FROM agent_permission_requests r
            WHERE r.decision = 'approved'
              AND r.expires_at > now()
              -- 그 도구를 덮는 승인이거나, 다음 단계 자체를 덮는 승인이거나.
              -- 대표님이 제안 카드에 "이 프로젝트 전체" 를 누르시면 그 승인의
              -- action_type 은 도구 이름이 아니라 'next_step' 이다. 그것만
              -- 보던 옛 조회는 그 승인을 영영 찾지 못했다(2026-09-17).
              AND r.action_type = ANY($2::text[])
              AND COALESCE((r.approval_scope->>'used')::int, 0)
                  < COALESCE(r.max_executions, 1)
              AND (
                    -- 골 승인은 목표를 따라가므로 세션을 묶지 않는다.
                    r.approval_scope->>'scope' = 'goal'
                    -- 미션·세션 승인은 그 대화 안에서만 유효하다.
                 OR (r.approval_scope->>'scope' IN ('mission', 'session')
                     AND r.requested_by = $1)
                    -- 프로젝트 승인은 세션을 넘는다. 프로젝트를 모르는
                    -- 호출($3 = '')은 여기에 걸리지 않는다.
                 OR ($3 <> '' AND r.approval_scope->>'scope' = 'project'
                     AND (
                          UPPER(COALESCE(r.approval_scope->>'project', '')) = $3
                          -- 옛 카드는 project 를 비워 두고 저장됐다. 그때는
                          -- 승인을 올린 세션의 프로젝트로 판정한다.
                       OR (COALESCE(r.approval_scope->>'project', '') = ''
                           AND r.requested_by ~ '^[0-9a-fA-F-]{36}$'
                           AND EXISTS (
                               SELECT 1 FROM chat_sessions s2
                               LEFT JOIN chat_workspaces w2
                                      ON w2.id = s2.workspace_id
                                WHERE s2.id = r.requested_by::uuid
                                  AND UPPER(COALESCE(w2.project_key, '')) = $3))))
              )
            -- 넓은 것부터 쓴다.
            ORDER BY CASE COALESCE(r.approval_scope->>'scope', 'single')
                         WHEN 'goal' THEN 0 WHEN 'project' THEN 1
                         WHEN 'session' THEN 2 ELSE 3 END,
                     r.decided_at DESC
            LIMIT 1
            """,
            session_id,
            [t for t in ((tool or "").strip(), ACTION_TYPE) if t],
            (project or "").upper(),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("next_step_coverage_check_failed error=%s", str(exc)[:160])
        return None
    return row["id"] if row else None


async def _goal_policy_covers(
    conn, session_id: str, risk: str, project: Optional[str],
    step: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    """목표에 걸어 둔 승인 설정이 이 제안을 덮는가. 덮으면 목표 id.

    2026-09-17 대표님 지적 — "목표 승인설정이 되면 자동승인 범위안에서는
    자동으로 진행되어야 하는거 아닌가".

    맞다. 그런데 그 설정(`goals.approval_policy`)은 실행 게이트
    (`live_trading_guard.goal_policy_allows`)만 보고 있었고, 제안 카드는
    보지 않았다. 그래서 목표를 진행하는 내내 "이걸 할까요" 가 계속 떴다.

    두 가지는 그대로 지킨다.

    1. **횟수 상한을 본다.** 설정에 남은 횟수가 없으면 다시 묻는다.
    2. **여기서 세지 않는다.** 이 함수는 "물어볼 필요가 있나" 만 보는
       읽기 전용이다. 실제 소비는 도구가 실행될 때 실행 게이트가 센다.
       여기서 같이 세면 한 번의 일에 두 번 깎인다.

    실행 게이트와 같은 프로젝트 기준을 적용한다(2026-10-16 CEO 세션에서 발견).
    프로젝트를 모르면 목표 설정으로 통과시키지 않고 카드로 묻는다.
    """
    if step is not None and _requires_explicit_card(step):
        return None
    if not session_id or not (project or "").strip():
        return None
    field = "auto_approve_critical" if risk == "critical" else "auto_approve_high"
    try:
        row = await conn.fetchrow(
            """
            SELECT g.id::text AS id, g.title
            FROM goal_task_links l
            JOIN goals g ON g.id = l.goal_id
            WHERE l.task_type = 'chat_session' AND l.task_id = $1
              AND COALESCE(l.link_state, 'active') = 'active'
              AND g.status IN ('draft', 'active', 'blocked')
              AND COALESCE((g.approval_policy->>$2)::boolean, false)
              AND COALESCE((g.approval_policy->>'used')::int, 0)
                  < COALESCE((g.approval_policy->>'max_executions')::int, 0)
              AND $3 <> ''
              AND UPPER(COALESCE(g.project, '')) = UPPER($3)
            ORDER BY g.updated_at DESC
            LIMIT 1
            """,
            session_id, field, (project or "").strip(),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("next_step_goal_policy_failed error=%s", str(exc)[:160])
        return None
    return row["id"] if row else None


async def _current_bubble_id(conn, session_id: str) -> Optional[str]:
    """이 제안이 붙을 응답 버블(assistant 메시지)을 찾는다.

    호출 시점은 턴이 아직 흐르는 중이라 그 턴의 `streaming_placeholder` 가
    살아 있다. 그것이 지금 회장님 화면에서 자라고 있는 버블이다.

    없으면(이미 확정됐거나 placeholder 를 안 쓰는 경로) 가장 최근 assistant
    메시지로 떨어진다. 그것도 없으면 None 을 주고, 화면은 기존처럼 팝업으로만
    띄운다 — **붙일 자리를 모르면 안 붙이는 편이 낫다.** 아무 데나 붙이면
    회장님이 다른 답변의 제안을 승인하시게 된다.

    세 층을 프롬프트/도구 인자로 넘겨받지 않고 여기서 직접 찾는 이유는,
    넘겨받으려면 chat_service → model_selector → tool_executor 를 관통해야
    하고 그 경로 어디서든 빠지면 조용히 None 이 되기 때문이다.
    """
    try:
        row = await conn.fetchval(
            """
            SELECT id::text FROM chat_messages
            WHERE session_id = $1::uuid
              AND role = 'assistant'
              -- 화면에 버블로 그려지는 것에만 붙인다. 2026-09-18 실측으로
              -- 48시간 11장이 **아무 화면에도 없었다** — 7장은 숨김 메시지
              -- (`is_hidden`: 러너 진행·중단 조각)에, 4장은 이미 지워진
              -- 메시지에 붙어 있었다. 붙을 자리가 화면에 없으면 인라인으로
              -- 안 보이고, 화면은 source_message_id 가 있다는 이유로
              -- 팝업에서도 빼 버린다. 그래서 카드가 통째로 사라진다.
              -- 2026-09-18 재수정. 07:19 에 넣은 `is_hidden IS NOT TRUE` 가
              -- **지금 흐르는 placeholder 를 같이 잘랐다.** 스트리밍 중인
              -- placeholder 는 항상 is_hidden=true 이므로 아래 ORDER BY 의
              -- streaming_placeholder 우선 절이 죽은 코드가 됐고, 카드는
              -- 직전 확정 버블에 붙었다 — 07:24:46 실측으로 14시간 전
              -- (2026-09-17 17:43) 답변에 2장이 붙어 화면에서 사라졌다.
              -- 살아 있는 placeholder 는 예외로 받고, 확정되지 못하고 죽은
              -- placeholder(30분 초과)만 거른다.
              AND (is_hidden IS NOT TRUE
                   OR (COALESCE(intent, '') = 'streaming_placeholder'
                       AND created_at > now() - interval '30 minutes'))
              AND deleted_at IS NULL
              -- 러너 진행 메시지는 대화에서 한 줄로 접히므로 카드가 붙을
              -- 자리가 없다(대시보드 isRunnerChatMessage → runnerGroup).
              AND COALESCE(intent, '') NOT IN
                  ('pipeline_runner', 'runner_notification', 'ai_review_warning')
              AND COALESCE(content, '') NOT LIKE '%[Pipeline Runner]%'
              -- 흐르는 중인 버블이 없으면(또는 그것이 숨김이면) **이번 턴의
              -- 답변에만** 붙인다. 위 조건으로 숨김 placeholder 를 뺐으므로
              -- 이 절이 없으면 이전 턴의 확정 답변으로 떨어지고, 회장님은
              -- 다른 답변 아래에서 이번 제안을 승인하시게 된다(2026-09-17
              -- 에 카드 2장이 50분 전 버블에 붙은 것과 같은 사고).
              -- 모르면 붙이지 않는다 — 그 카드는 팝업으로 간다.
              AND (COALESCE(intent, '') = 'streaming_placeholder'
                   OR created_at > now() - interval '15 minutes')
            -- COALESCE 를 벗기지 마라. intent 가 NULL 이면 비교 결과가 NULL 이고,
            -- DESC 정렬에서 NULL 은 맨 앞에 온다(NULLS FIRST 가 기본). 그러면
            -- intent 없는 **옛 답변**이 지금 흐르는 placeholder 를 제치고 1등이
            -- 된다 — 2026-09-17 첫 실증에서 카드 2장이 50분 전 버블에 붙었다.
            ORDER BY COALESCE(intent = 'streaming_placeholder', false) DESC,
                     created_at DESC
            LIMIT 1
            """,
            session_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("next_step_bubble_lookup_failed error=%s", str(exc)[:160])
        return None
    return row or None


def _normalize(step: Any, index: int, *, preserve_detail: bool = False) -> Optional[Dict[str, Any]]:
    """제안 하나를 정리한다. 제목이 없으면 버린다."""
    if not isinstance(step, dict):
        return None
    title = str(step.get("title") or "").strip()
    if not title:
        return None
    risk = str(step.get("risk") or "low").lower()
    if risk not in _RISK_LEVELS:
        risk = "high"
    audit = {}
    if _approval_min_enabled():
        category, reason, label = approval_min_class(step)
        if label:
            audit["approval_min_category"] = label
    else:
        category, reason = approval_class(step)
    if category in ("ceo", "release") and risk != "critical":
        risk = "high"
    return {
        "title": title[:200],
        "document_id": str(step["document_id"]) if step.get("document_id") is not None else None,
        "source_text": title + "\n" + str(step.get("detail") or ""),
        "detail": (str(step.get("detail") or "") if preserve_detail
                   else str(step.get("detail") or "").strip()[:800]),
        "tool": str(step.get("tool") or "").strip()[:64],
        "rollback": str(step.get("rollback") or "").strip()[:300],
        "risk": risk,
        "original_risk": str(step.get("risk") or "low"),
        "original_tool": str(step.get("tool") or ""),
        "reason": reason,
        "approval_class": category,
        "index": str(index + 1),
        "explicit_card": "1" if category != "auto" else "0",
        "preserve_detail": "1" if preserve_detail else "0",
        **{key: step[key] for key in ("tool_input", "estimated_cost_usd") if key in step},
        **audit,
    }


def _summary_of(step: Dict[str, str], context: str) -> str:
    """카드에 보일 본문. 회장님이 이것만 읽고 판단하실 수 있어야 한다."""
    lines = [f"[다음단계 {step['index']}] {step['title']}"]
    if step["detail"]:
        lines.append(step["detail"])
    if step["tool"]:
        lines.append(f"· 실행 도구: {step['tool']}")
    fallback = ("되돌리는 법 미기재 — 실행 전 확인 필요"
                if (step.get("approval_class") in ("ceo", "release") or _requires_explicit_card(step)
                    or (_approval_min_enabled() and step.get("approval_min_category") == "runner_push_only"))
                else "되돌릴 필요 없음(읽기/조사)")
    lines.append(f"· 되돌리는 법: {step['rollback'] or fallback}")
    if context:
        lines.append(f"· 배경: {context[:200]}")
    summary = "\n".join(lines)
    return summary if step.get("preserve_detail") == "1" else summary[:1000]


def _runner_policy_metadata(inp: Any) -> Dict[str, Any]:
    inp = inp if isinstance(inp, dict) else {}
    instruction = inp.get("instruction")
    instruction = instruction if isinstance(instruction, str) else ""
    push_only, deploy_policy, deploy_policy_raw = False, None, None
    for line in instruction.splitlines():
        name, separator, value = line.strip().partition(":")
        if not separator:
            continue
        if name == "PUSH_ONLY" and value.strip() == "true":
            push_only = True
        if name == "DEPLOY_POLICY" and deploy_policy_raw is None:
            deploy_policy_raw = value.strip()
            deploy_policy = re.split(r"[\s(—]", deploy_policy_raw, maxsplit=1)[0].lower()
    return {
        "push_only": push_only,
        "deploy_policy": deploy_policy,
        "deploy_policy_raw": deploy_policy_raw,
        "mentions_migration": "migrations/" in instruction,
        "project": inp.get("project"),
    }


def _runner_instruction_fingerprint(instruction: str) -> str:
    # The runner's R-DOC storage suffix drops trailing newlines from the submitted text.
    return hashlib.sha256(instruction.rstrip("\n").encode()).hexdigest()


def _policy_class_reason(reason: str) -> str:
    # Preserve the legacy display reason for migrations. Force-push has its own reason.
    return "db_write" if reason == "destructive_or_db_write" else reason


def _card_policy_metadata(step: Dict[str, Any]) -> Dict[str, Any]:
    from app.services.approval_card_execution import _DIRECT_TOOLS
    from app.services.approval_evidence import db_write_fingerprint

    tool = str(step.get("original_tool", step["tool"])).strip().lower()
    reason = step.get("reason") or approval_class(step)[1]
    metadata: Dict[str, Any] = {
        "policy_tool_raw": tool,
        "policy_class_reason": _policy_class_reason(reason),
    }
    if reason == "approval_gate":
        metadata["policy_manual_kinds"] = ["approval_gate_change"]
    elif reason == "destructive_or_db_write":
        metadata["policy_manual_kinds"] = ["destructive_delete"]
    if not tool:
        text = unicodedata.normalize("NFKC", str(
            step.get("source_text") or f"{step.get('title', '')}\n{step.get('detail', '')}"
        )).lower()
        if _destructive_marker_reason(text):
            kinds = metadata.setdefault("policy_manual_kinds", [])
            if "destructive_delete" not in kinds:
                kinds.append("destructive_delete")
            if reason == "auto_class":
                metadata["policy_class_reason"] = "destructive_delete"
    inp = step.get("tool_input")
    if tool == "db_safe_write":
        if fingerprint := db_write_fingerprint(inp):
            metadata["db_write_fingerprint"] = fingerprint
    elif tool == "deploy_safe":
        if not isinstance(inp, dict) or (inp.get("mode", "bluegreen") == "bluegreen"
                                         and inp.get("dry_run", False) is False):
            target_text = step.get("source_text") or f"{step.get('title', '')}\n{step.get('detail', '')}"
            jobs = set(re.findall(r'\brunner-[0-9a-f]{8}\b', target_text))
            commits = set(re.findall(r'\b[0-9a-f]{40}\b', target_text.lower()))
            if len(jobs) <= 1 and len(commits) <= 1 and (jobs or commits):
                metadata["handoff_deploy_target"] = {
                    "job_id": next(iter(jobs), None), "commit": next(iter(commits), None),
                }
    elif tool in GOAL_WORK_TOOLS:
        if "tool_input" in step:
            metadata["tool_input"] = inp
        if has_goal_change_blocker(step.get("source_text")) or has_goal_change_blocker(step.get("rollback")):
            metadata["goal_work_source_blocked"] = True
    elif tool in GOAL_STATE_TOOLS and isinstance(inp, dict):
        if metadata["policy_class_reason"].startswith("goal_state_change"):
            from app.services.session_auto_approve_policy import _verified_action

            candidate = {**metadata, "tool_input": inp}
            if _verified_action(candidate):
                metadata["tool_input"] = {key: value for key, value in inp.items() if key != "reason"}
    elif tool and tool not in _DIRECT_TOOLS and isinstance(inp, dict):
        project, instruction = inp.get("project"), inp.get("instruction")
        if (isinstance(project, str) and project and isinstance(instruction, str)
                and re.search(rf'(?<!\w){re.escape(tool)}(?!\w)', instruction)):
            metadata["handoff_pipeline_target"] = {"project": project, "instruction": instruction}
    if tool == "pipeline_runner_submit":
        metadata["runner_policy"] = _runner_policy_metadata(inp)
        if isinstance(inp, dict):
            project, instruction = inp.get("project"), inp.get("instruction")
            if isinstance(project, str) and project and isinstance(instruction, str) and instruction.strip():
                metadata["handoff_pipeline_target"] = {
                    "project": project,
                    "instruction_fingerprint": _runner_instruction_fingerprint(instruction),
                }
    elif tool == "canonical_document_register":
        from app.services.tool_registry import _TOOLS

        # Registration always creates a draft. An undeclared argument may
        # express a request to review or approve it, so keep it manual.
        schema = _TOOLS[tool]["input_schema"]["properties"]
        extra_fields = inp.keys() - schema.keys() if isinstance(inp, dict) else set()
        metadata["doc_policy"] = {
            "draft": isinstance(inp, dict) and not extra_fields,
            "approval_requested": any(
                part in str(field).lower() for field in extra_fields
                for part in ("approval", "approve", "review")
            ),
        }
    if tool in OPT_IN_TOOLS + GOAL_WORK_TOOLS + GOAL_STATE_TOOLS and step.get("estimated_cost_usd") is not None:
        metadata["estimated_cost_usd"] = str(step["estimated_cost_usd"])
    return metadata


async def _runner_approval_is_push_only(conn, tenant_id: str, job_id: Any) -> bool:
    if not isinstance(job_id, str) or not re.fullmatch(r"runner-[0-9a-zA-Z_-]+", job_id):
        return False
    from app.services.e2e_verify import instruction_is_push_only

    try:
        instruction = await conn.fetchval(
            "SELECT instruction FROM pipeline_jobs WHERE job_id=$1 AND tenant_id=$2::uuid",
            job_id, tenant_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("next_step_runner_policy_lookup_failed", job_id=job_id, error=str(exc)[:160])
        return False
    if not isinstance(instruction, str):
        return False
    declared = _runner_policy_metadata({"instruction": instruction})
    # Match the runner's deploy gate and require an explicit push-only declaration.
    return ((declared["push_only"] or declared["deploy_policy"] == "push_only")
            and instruction_is_push_only(instruction))


async def _create_or_reuse_card(
    conn, tid: str, session_id: str, step: Dict[str, Any], context: str,
    bubble_id: str, project: str, reason: str = "", *, apply_session_policy: bool = True,
) -> Dict[str, str]:
    """승인 카드를 만들거나, 같은 제안의 대기 카드를 재사용한다."""
    from app.services.approval_card_execution import direct_payload
    from app.services.approval_card_withdraw import extract_target
    from app.services.session_auto_approve_policy import _approval_scope, policy_tool_for_step, try_apply_policy

    step = dict(step)
    for field in ("title", "detail", "tool", "rollback", "index", "risk"):
        step[field] = str(step.get(field) or "")
    work_key = step.get("work_key") or _work_key(session_id, step["title"])
    target = extract_target(step["title"], step.get("source_text", step["detail"]), step.get("tool_input"),
                            proposal_key=work_key if step["title"] else None,
                            document_id=step.get("document_id"),
                            gate_source=GATE_SOURCE)
    # 같은 제안을 두 번 올리면 카드가 쌓인다. 대기 중인 같은 제안이 있으면 그것을 쓴다.
    existing = await conn.fetchval(
        "SELECT id::text FROM agent_permission_requests "
        "WHERE work_key = $1 AND decision = 'pending' "
        "  AND expires_at > now() AND tenant_id=$2::uuid "
        "ORDER BY created_at DESC LIMIT 1",
        work_key, tid,
    )
    if existing:
        card = {"id": existing, "title": step["title"], "reused": "1"}
        if reason:
            card["reason"] = reason
        return card
    metadata = _card_policy_metadata(step)
    if (metadata["policy_tool_raw"] == "pipeline_runner_approve"
            and metadata["policy_class_reason"] in {"deploy_restart", "tool=pipeline_runner_approve"}):
        inp = step.get("tool_input")
        job_id = inp.get("job_id") if isinstance(inp, dict) else None
        if await _runner_approval_is_push_only(conn, tid, job_id):
            metadata["runner_approval"] = {"job_id": job_id, "push_only": True}
    execution_payload = direct_payload(step, metadata)
    metadata.update(execution_payload)
    new_id = await conn.fetchval(
        """
        INSERT INTO agent_permission_requests
            (tenant_id, work_key, origin, action_type, action_summary,
             risk_level, decision, requested_by, approval_scope,
             max_executions, expires_at, created_at, gate_source, tier,
             source_message_id)
        VALUES ($1::uuid, $2, 'chat_session', $3, $4,
                $5, 'pending', $6,
                -- 프로젝트를 같이 남긴다. 승인 화면이 "이 프로젝트
                -- 전체" 를 눌러도 여기가 비어 있으면 다음 카드가
                -- 그 승인을 찾지 못한다(2026-09-17).
                $9::jsonb || jsonb_build_object('scope', 'single_call',
                                               'project', $10::text, 'policy_tool', $11::text,
                                               'target', $12::jsonb),
                1, now() + interval '24 hours', now(), $7, 'approve',
                NULLIF($8, '')::uuid)
        RETURNING id::text
        """,
        tid, work_key, ACTION_TYPE, _summary_of(step, context),
        step["risk"], session_id, GATE_SOURCE, bubble_id or "",
        json.dumps(metadata), project, policy_tool_for_step(step), json.dumps(target),
    )
    if not new_id:
        raise RuntimeError("card insert returned no id")
    card = {"id": str(new_id), "title": step["title"]}
    if apply_session_policy:
        approved = await try_apply_policy(conn, str(new_id), tid, session_id)
        if approved:
            card["decision"] = "approved"
            card["decided_by"] = approved["decided_by"]
            scope = _approval_scope(approved) or {}
            review = scope.get("policy_review") or {}
            if (scope.get("approval_execution") or {}).get("direct_allowed"):
                card["direct_execution"] = "1"
            if review.get("allowances"):
                card["policy_allowances"] = ",".join(review["allowances"])
            if review.get("category") == GOAL_WORK_CATEGORY:
                card["policy_category"] = GOAL_WORK_CATEGORY
            if review.get("category") == GOAL_STATE_CATEGORY:
                card["policy_category"] = GOAL_STATE_CATEGORY
                card["execution_status"] = review["execution"]["status"]
    if reason:
        card["reason"] = reason
    return card


_NO_REACTION_INPUT = object()


def _next_step_reaction_prompt(summary, tool, risk, *, card_id=None, approved_input=_NO_REACTION_INPUT,
                               classified_input=_NO_REACTION_INPUT, goal_work=False, policy_allowances="",
                               auto_classified=False):
    # 승인 기록이 없는 항목을 승인받은 것으로 보고하지 않게 한다(정책 f2e126a9 ③).
    opening = (
        "[시스템] 자동 분류된 다음 단계입니다. 대표님 승인이 아님(자동 분류) — "
        "대표님이 승인했다고 보고하지 마세요. 지금 수행하세요."
        if auto_classified and not card_id
        else "[시스템] 사전 승인 범위에 포함된 다음 단계입니다. 지금 수행하세요."
    )
    prompt = (
        f"{opening}\n\n"
        f"{summary}\n\n"
        "이 항목을 실제로 실행하고 결과를 보고하세요. 적힌 범위만 하고, "
        "이미 끝낸 항목은 다시 하지 마세요.\n"
        "**같은 항목을 propose_next_steps 로 다시 올리지 마세요** — 중복 실행이 됩니다."
    )
    if card_id:
        marker = REACTION_MARKER + card_id
        if policy_allowances:
            marker += " " + policy_allowances
        prompt = marker + "\n" + prompt
    if approved_input is not _NO_REACTION_INPUT:
        prompt += ("\n\n승인된 도구와 입력을 그대로 사용하세요.\n"
                   + json.dumps({"tool": tool.strip().lower(), "tool_input": approved_input}))
    if classified_input is not _NO_REACTION_INPUT:
        prompt += ("\n\n분류된 도구와 입력을 그대로 사용하세요.\n"
                   + json.dumps({"tool": "pipeline_runner_submit", "tool_input": classified_input}))
    if goal_work:
        prompt += ("\n\n승인된 업무 등록 또는 러너 작업 연결 도구만 사용하세요. "
                   "도구 결과의 업무 카드 ID 또는 확인한 goal_task_links 행을 실행 근거로 남기세요. "
                   "등록 또는 연결 근거가 없으면 완료로 표시하지 마세요.")
    return prompt + "\n" + NEXT_STEP_METADATA_PREFIX + json.dumps({
        "risk": risk, "tool": tool,
    }, ensure_ascii=False) + "\n"


async def enqueue_retroactive_approval(conn, card, tenant_id, session_id):
    """Persist the existing next-step reaction with the locked card decision."""
    from app.services.session_auto_approve_policy import _approval_scope

    if card["gate_source"] != GATE_SOURCE or card["action_type"] != ACTION_TYPE:
        return
    scope = _approval_scope(card)
    if (scope.get("approval_execution") or {}).get("direct_allowed"):
        return  # Already registered for the active slot's direct execution recovery.
    from app.services.chat_service import _safe_reaction_message

    card_id = str(card["id"])
    tool_input = scope.get("exec_input", scope.get("tool_input"))
    prompt = _next_step_reaction_prompt(
        card["action_summary"], scope.get("policy_tool_raw") or scope.get("policy_tool") or "",
        card["risk_level"], card_id=card_id,
        approved_input=tool_input if isinstance(tool_input, dict) else _NO_REACTION_INPUT,
        goal_work=scope["policy_review"]["category"] == GOAL_WORK_CATEGORY,
        policy_allowances=",".join(scope["policy_review"].get("allowances", ())),
    )
    queue_id = await conn.fetchval(
        """INSERT INTO chat_deferred_reactions (session_id, system_message, dedupe_key)
           SELECT id, $3, $4 FROM chat_sessions WHERE tenant_id=$1::uuid AND id=$2::uuid
           RETURNING id""", tenant_id, session_id, _safe_reaction_message(str(session_id), prompt),
        f"next_step:auto:policy:{card_id}",
    )
    if not queue_id:
        raise RuntimeError("policy approval reaction session missing")


async def return_to_card(
    session_id: str, message: str, reason: str, tenant_id: str = "",
) -> Optional[Dict[str, str]]:
    """큐에 들어 있던(또는 들어가려던) 자동 항목을 실행하지 않고 승인 카드로 돌린다.

    message 는 auto 실행 프롬프트 전문이다. 카드 id 를 돌려주고, 만들지 못하면 None
    (호출자는 그 경우에도 항목을 실행하지 않는다).
    """
    from app.core.db_pool import get_pool

    msg = message or ""
    start = msg.find("[다음단계")
    body = msg[start:] if start >= 0 else msg
    end = body.find("\n\n이 항목을 실제로")
    if end >= 0:
        body = body[:end]
    first, _, rest = body.partition("\n")
    title = first.split("]", 1)[-1].strip() or "다음 단계(재주입 차단)"
    step = {
        "index": "1", "title": title[:200], "detail": rest.strip(),
        "tool": "", "rollback": "",
        "risk": "medium",
    }
    try:
        async with get_pool().acquire() as conn:
            tid = tenant_id or str(await conn.fetchval(
                "SELECT tenant_id::text FROM chat_sessions WHERE id = $1::uuid",
                session_id,
            ) or "")
            if not tid:
                return None
            bubble_id = await _current_bubble_id(conn, session_id)
            project = await _session_project(conn, session_id)
            return await _create_or_reuse_card(
                conn, tid, session_id, step, "", bubble_id, project, reason, apply_session_policy=False,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "next_step_return_to_card_failed session=%s error=%s",
            (session_id or "")[:8], str(exc)[:160],
        )
        return None


async def _duplicate_job(conn, step: Dict[str, str]):
    """Read-only deduplication; unavailable lookup must not suppress proposals."""
    text = step.get("source_text", step["title"] + "\n" + step["detail"])
    task = re.search(r"TASK_ID:\s*(\S+)", text)
    retry = re.search(r"RETRY_OF_LINK:\s*(runner-[0-9a-f]{8})", text)
    milestone = re.search(r"MILESTONE_ID:\s*([0-9a-f-]{36})", text)
    try:
        if task:
            row = await conn.fetchrow(
                r"""
                SELECT job_id, status FROM pipeline_jobs
                WHERE created_at > now() - interval '14 days'
                  AND status IN ('done','queued','claimed','running','awaiting_approval')
                  AND btrim(substring(instruction from '(?m)^\s*TASK_ID:[ \t]*([^\r\n]+)')) = $1
                ORDER BY created_at DESC LIMIT 1
                """, task.group(1),
            )
            if row:
                return row
        if retry and milestone:
            return await conn.fetchrow(
                r"""
                SELECT j.job_id, j.status FROM goal_task_links l
                JOIN pipeline_jobs j ON l.task_type = 'pipeline_job' AND l.task_id = j.job_id
                JOIN pipeline_jobs retry ON retry.job_id = $1
                WHERE l.milestone_id = $2::uuid AND j.status = 'done'
                  AND j.job_id <> retry.job_id
                  AND j.created_at > retry.created_at
                  AND strpos(j.instruction, retry.job_id) > 0
                ORDER BY j.created_at DESC LIMIT 1
                """, retry.group(1), milestone.group(1),
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("next_step_duplicate_lookup_failed", error=str(exc)[:160])
    return None


async def propose(
    session_id: str,
    steps: List[Any],
    context: str = "",
    tenant_id: str = "",
    *,
    require_card: bool = False,
    preserve_detail: bool = False,
) -> Dict[str, Any]:
    """제안을 카드로 올린다. require_card=True 면 기존 grant·목표 정책을 보지 않고 반드시 카드로 올린다.

    돌려주는 것:
        proposed  올린 제안 수
        cards     승인이 필요한 것 (id, title)
        auto      자동 분류 또는 같은 SHA 릴리스 승인을 받은 것
        duplicates  이미 완료됐거나 진행 중인 동일 작업 (title, job_id, status)
        skipped   제목이 없어 버린 것
    """
    from app.core.db_pool import get_pool

    if not session_id:
        return {"error": "세션을 알 수 없어 제안을 올리지 못했습니다"}

    normalized = [
        s for s in (_normalize(raw, i, preserve_detail=preserve_detail) for i, raw in enumerate(steps or []))
        if s is not None
    ]
    skipped = len(steps or []) - len(normalized)
    if not normalized:
        return {"error": "올릴 제안이 없습니다 (title 이 비어 있음)", "skipped": skipped}
    if len(normalized) > MAX_STEPS:
        normalized = normalized[:MAX_STEPS]
        skipped += 1

    pool = get_pool()
    cards: List[Dict[str, str]] = []
    auto: List[Dict[str, Any]] = []
    duplicates: List[Dict[str, str]] = []

    async with pool.acquire() as conn:
        tid = tenant_id or ""
        if not tid:
            try:
                tid = str(await conn.fetchval(
                    "SELECT tenant_id::text FROM chat_sessions WHERE id = $1::uuid",
                    session_id,
                ) or "")
            except Exception:  # noqa: BLE001
                tid = ""
        if not tid:
            return {"error": "tenant 를 찾지 못했습니다"}

        bubble_id = await _current_bubble_id(conn, session_id)
        project = await _session_project(conn, session_id)
        for step in normalized:
            duplicate = await _duplicate_job(conn, step)
            if duplicate:
                duplicates.append({"title": step["title"], **dict(duplicate)})
                continue
            category = step["approval_class"]
            reason = step["reason"]
            try:
                if category == "release":
                    text = step["source_text"]
                    sha = re.search(r"\b[0-9a-f]{9,40}\b", text)
                    if sha and re.search(r"bluegreen|origin/main|릴리스", text, re.I):
                        step["work_key"] = "release:" + sha.group(0)[:12]
                        approved = await conn.fetchval(
                            "SELECT id::text FROM agent_permission_requests WHERE work_key = $1 "
                            "AND decision = 'approved' AND expires_at > now() LIMIT 1",
                            step["work_key"],
                        )
                        if approved and not require_card:
                            auto.append({**step, "reason": "release_already_approved"})
                            continue
                if category == "auto" and not require_card:
                    count_sql = (
                        "SELECT count(*) FROM agent_permission_requests WHERE requested_by = $1 "
                        "AND tier = 'notify' AND created_at > now() - interval '24 hours'"
                    )
                    count_args = (session_id,)
                    scope_column, scope_value, scope_args = "", "", ()
                    if _approval_min_enabled():
                        label = step.get("approval_min_category")
                        # Promotions have their own cap so they cannot turn legacy auto steps into cards.
                        count_sql += (
                            " AND COALESCE(approval_scope->>'approval_min_category' = 'runner_push_only', false) = $2"
                        )
                        count_args += (label == "runner_push_only",)
                        if label:
                            scope_column, scope_value = ", approval_scope", ", $6::jsonb"
                            scope_args = (json.dumps({"approval_min_category": label}),)
                    count = await conn.fetchval(count_sql, *count_args)
                    if int(count or 0) < 30:
                        await conn.fetchval(
                            "INSERT INTO agent_permission_requests "
                            "(tenant_id, work_key, origin, action_type, action_summary, risk_level, "
                            f"decision, requested_by, expires_at, created_at, gate_source, tier{scope_column}) "
                            "VALUES ($1::uuid, $2, 'chat_session', 'next_step', $3, $4, "
                            f"'notified', $5, now() + interval '24 hours', now(), 'next_step', 'notify'{scope_value}) "
                            "RETURNING id::text",
                            tid, _work_key(session_id, step["title"]), _summary_of(step, context),
                            step["risk"], session_id, *scope_args,
                        )
                        auto.append({**step, "reason": reason})
                        continue
                    reason = "auto_daily_cap"
                if _approval_min_enabled() and step.get("approval_min_category") == "runner_push_only":
                    step.pop("approval_min_category")
                    reason = "tool=pipeline_runner_submit"
                    step.update(approval_class="approve", reason=reason, explicit_card="1")
                card = await _create_or_reuse_card(
                    conn, tid, session_id, step, context, bubble_id, project,
                    "require_card" if require_card else reason,
                )
                if card.get("decision") == "approved":
                    auto.append({**step, "reason": "session_policy", "approval_request_id": card["id"],
                                 "policy_allowances": card.get("policy_allowances", ""),
                                 **({"policy_category": card["policy_category"]} if card.get("policy_category") else {}),
                                 **({"execution_status": card["execution_status"]} if card.get("execution_status")
                                    else {"execution_status": "pending"} if card.get("direct_execution") else {})})
                else:
                    cards.append(card)
            except Exception as exc:  # noqa: BLE001
                logger.warning("next_step_proposal_failed", title=step["title"][:40], error=str(exc)[:160])

    # 다음 단계는 실제 영속 큐에 등록된 경우에만 자동 실행 예정이라 부른다.
    # DB 잠금·15분 중복막이는 슬롯 전환 후에도 유지된다.
    auto_fired = 0
    auto_enqueue_failed = 0
    if auto:
        for item in auto:
            tool_input = item.pop("tool_input", None)
            policy_allowances = item.pop("policy_allowances", "")
            if item.get("policy_category") == GOAL_STATE_CATEGORY:
                continue  # The approval transaction recorded the final execution outcome.
            if item.get("execution_status") == "pending":
                continue  # The policy transaction registered it for direct execution by the active slot.
            card_id = item.get("approval_request_id")
            goal_work = item.get("policy_category") == GOAL_WORK_CATEGORY
            use_approved_input = card_id and (item["approval_class"] == "approve" or (
                item["approval_class"] in {"ceo", "release"} and isinstance(tool_input, dict)
            ))
            classified = _approval_min_enabled() and item.get("approval_min_category") == "runner_push_only"
            prompt = _next_step_reaction_prompt(
                _summary_of(item, context), item["original_tool"], item["original_risk"], card_id=card_id,
                approved_input=tool_input if use_approved_input else _NO_REACTION_INPUT,
                classified_input=tool_input if classified else _NO_REACTION_INPUT,
                goal_work=goal_work,
                policy_allowances=policy_allowances,
                # 같은 SHA 릴리스 승인은 승인 기록이 있으므로 자동 분류가 아니다.
                auto_classified=not card_id and item["reason"] != "release_already_approved",
            )
            try:
                from app.services.chat_service import enqueue_next_step_reaction
                queued = await enqueue_next_step_reaction(
                    session_id, prompt,
                    dedupe_key=(f"next_step:auto:policy:{card_id}" if goal_work
                                else f"next_step:auto:{_work_key(session_id, item['title'])}"),
                    reuse_seconds=900,
                )
                item["queue_id"] = queued["queue_id"]
                item["queue_status"] = queued["queue_status"]
                item["queued"] = True
                item["queue_reused"] = not queued["created"]
                if queued["created"]:
                    auto_fired += 1
            except Exception as exc:  # noqa: BLE001
                item["queued"] = False
                item["queue_status"] = "enqueue_failed"
                auto_enqueue_failed += 1
                logger.warning(
                    "next_step_auto_trigger_failed session=%s error=%s",
                    session_id[:8], str(exc)[:160],
                )

    logger.info(
        "next_step_proposed session=%s cards=%s auto=%s auto_fired=%s auto_failed=%s skipped=%s",
        session_id[:8], len(cards), len(auto), auto_fired, auto_enqueue_failed, skipped,
    )
    return {
        "proposed": len(cards) + len(auto),
        "cards": cards,
        "duplicates": duplicates,
        "auto": auto,
        "skipped": skipped,
        "auto_fired": auto_fired,
        "auto_enqueue_failed": auto_enqueue_failed,
        "note": (
            "duplicates 는 기존 작업 중복이며 auto_class 는 notify 알림 행을 남긴다. "
            "직접 실행 대상 카드는 승인 후 서버에서 처리한다. 그 외에는 승인 프롬프트가 세션에 재주입된다. "
            "execution_status=pending 은 승인 기록이 저장됐으며 서버 실행 대기 중이라는 뜻이다. "
            "목표 상태 검증의 execution_status=done 또는 failed 는 서버 실행 결과다. "
            "auto 는 queue_id 가 있는 항목만 실행 예약이 완료됐다. "
            "queue_status 는 실행 결과가 아니라 전달 큐 상태다. "
            "queued=false 항목을 '🟢자동'이라고 보고하지 마라. "
            "auto_fired 는 이번 호출에서 새로 큐에 넣은 건수다. "
            "이미 끝낸 항목은 재주입 시 완료됨으로만 답하고 재실행하지 마라."
        ),
    }


NEXT_STEP_METADATA_PREFIX = "[next_step_metadata] "


def reinjected_message_reason(message: str) -> Optional[str]:
    """Restore original risk/tool; legacy or malformed queue items require a card."""
    try:
        line = next(line for line in message.splitlines()
                    if line.startswith(NEXT_STEP_METADATA_PREFIX))
        metadata = json.loads(line[len(NEXT_STEP_METADATA_PREFIX):])
        if not isinstance(metadata.get("risk"), str) or not isinstance(metadata.get("tool"), str):
            return "missing_risk_tool_metadata"
        if metadata["risk"].strip().lower() not in (*_RISK_LEVELS, "critical"):
            return "invalid_risk_metadata"
    except (StopIteration, ValueError, TypeError, AttributeError):
        return "missing_risk_tool_metadata"
    start = message.find("[다음단계")
    body = message[start:] if start >= 0 else message
    body = body.split("\n\n이 항목을 실제로", 1)[0]
    category, reason = approval_class({"title": body, "tool": metadata["tool"], "risk": metadata["risk"]})
    return _policy_class_reason(reason) if category != "auto" else None
