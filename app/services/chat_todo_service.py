from __future__ import annotations

import json
import logging
import os
import re
import uuid
from contextlib import nullcontext
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from app.core.db_pool import get_pool

logger = logging.getLogger(__name__)

TODO_STATUS_PENDING = "pending"
TODO_STATUS_IN_PROGRESS = "in_progress"
TODO_STATUS_COMPLETED = "completed"
TODO_STATUS_FAILED = "failed"
TODO_STATUS_SKIPPED = "skipped"

TODO_ACTIVE_STATUSES = (TODO_STATUS_PENDING, TODO_STATUS_IN_PROGRESS)
TODO_TERMINAL_STATUSES = (
    TODO_STATUS_COMPLETED,
    TODO_STATUS_FAILED,
    TODO_STATUS_SKIPPED,
)
TODO_VALID_STATUSES = set(TODO_ACTIVE_STATUSES) | set(TODO_TERMINAL_STATUSES)
DEFAULT_STALE_IN_PROGRESS_MINUTES = 120
_MAX_STALE_PROMOTIONS = 3
# The gate evaluates and completes items in the same async task. Keep its
# evidence task-local because the gate's existing interface passes only IDs.
_completion_evidence: ContextVar[dict[str, str | list[str]]] = ContextVar(
    "todo_completion_evidence", default={}
)
_todo_update_session: ContextVar[uuid.UUID | None] = ContextVar("todo_update_session", default=None)

_ACTION_HINTS = (
    "확인", "점검", "검증", "분석", "조사", "수정", "추가", "삭제", "생성", "작성",
    "적용", "반영", "정리", "보고", "통합", "연동", "기록", "실행", "비교", "저장",
)
_MULTI_STEP_MARKERS = (
    "1.", "2.", "3.", "4.", "5.", "그리고", "다음", "먼저", "이어서", "각각", "순서대로", "완료 조건",
)
_FOLLOWUP_MARKERS = ("계속", "이어서", "남은", "진행해", "후속", "마저", "계속해")
_FAILURE_MARKERS = ("실패", "오류", "에러", "못했습니다", "불가", "중단", "재시도")
_NOT_DONE_MARKERS = ("미실행", "미완료", "아직", "대기", "보류", "예정", "🟢자동", "🟡승인", "⏸보류")
_GENERIC_STOPWORDS = {
    "및", "후", "전", "관련", "기존", "추가", "수정", "점검", "확인", "정리", "보고",
    "the", "and", "for", "with", "from", "into", "this", "that",
}
_PM_NOISE_PREFIXES = (
    "권장조치로",
    "권장 조치로",
    "다음단계로",
    "다음 단계로",
    "이어서",
    "계속",
    "즉시",
    "바로",
)
_PM_REQUEST_SUFFIXES = (
    "해줘",
    "해주세요",
    "해",
    "진행해",
    "진행해줘",
    "진행하고",
    "처리해",
    "조치해",
    "조치해줘",
    "보고해",
    "보고해줘",
    "알려줘",
)
_PM_ACTION_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("배포", ("배포", "반영")),
    ("검증", ("검증", "테스트")),
    ("개선", ("개선",)),
    ("수정", ("수정", "조치", "고쳐", "해결")),
    ("추가", ("추가", "구현", "붙여", "만들")),
    ("확인", ("확인", "점검", "봐", "살펴")),
    ("정리", ("정리", "작성", "문서", "체크리스트")),
    ("보고", ("보고", "알려")),
)
_HEADING_PREFIXES = (
    "목표",
    "완료 조건",
    "검증",
    "변경 사항",
    "변경사항",
    "필수 규칙",
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip()).lower()


def _normalize_metadata(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _normalize_todo_row(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["metadata"] = _normalize_metadata(item.get("metadata"))
    return item


_PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
_PRIORITY_TAG = re.compile(r"\[(P[0-3])(?:/(?:XS|S|M|L|XL))?\]")


def todo_priority(title: str | None, metadata: Any = None) -> str | None:
    """metadata.priority 가 유효하면 그것, 아니면 제목의 [P0]·[P1/XS] 태그."""
    meta = _normalize_metadata(metadata)
    value = str(meta.get("priority") or "").strip().upper()
    if value in _PRIORITY_RANK:
        return value
    match = _PRIORITY_TAG.search(title or "")
    return match.group(1) if match else None


def more_urgent(*values: str | None) -> str | None:
    ranked = [v for v in values if v in _PRIORITY_RANK]
    return min(ranked, key=_PRIORITY_RANK.__getitem__) if ranked else None


def priority_rank(item: dict[str, Any]) -> int:
    value = todo_priority(item.get("title"), item.get("metadata"))
    return _PRIORITY_RANK[value] if value else len(_PRIORITY_RANK)


def _append_audit(
    metadata: Optional[dict[str, Any]],
    *,
    action: str,
    source: str,
    detail: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    payload = _normalize_metadata(metadata)
    audit = payload.get("audit")
    audit = audit[-19:] if isinstance(audit, list) else []
    entry = {
        "action": action,
        "source": source,
        "at": _utcnow().isoformat(),
    }
    if detail:
        entry.update(detail)
    audit.append(entry)
    payload["audit"] = audit
    return payload


def _looks_like_question(message: str) -> bool:
    text = (message or "").strip()
    return text.endswith("?") or text.endswith("요?") or text.endswith("인가") or text.endswith("인가요")


def should_create_todos(message: str, *, intent: str, use_tools: bool) -> bool:
    text = (message or "").strip()
    if len(text) < 6:
        return False
    if intent in {"greeting", "casual"} and not use_tools:
        return False
    if any(marker in text for marker in ("안녕", "고마워", "감사", "수고", "반가워")) and not use_tools:
        return False
    if _looks_like_question(text):
        return False
    if sum(1 for marker in _MULTI_STEP_MARKERS if marker in text) >= 2:
        return True
    if re.search(r"(^|\s)[0-9]+\.\s", text):
        return True
    if use_tools and len(text) >= 8:
        return True
    return any(hint in text for hint in _ACTION_HINTS) and any(marker in text for marker in ("그리고", "다음", "먼저", "\n", ";"))


def should_resume_session_todos(message: str) -> bool:
    text = (message or "").strip()
    return bool(text) and any(marker in text for marker in _FOLLOWUP_MARKERS)


def _insert_task_breaks(message: str) -> str:
    text = (message or "").replace("\r\n", "\n")
    text = re.sub(r"(?<!^)\s(?=[0-9]+\.\s)", "\n", text)
    text = re.sub(r"(?<!^)\s(?=[-*\u2022]\s)", "\n", text)
    return text


def _clean_candidate(raw: str) -> str:
    candidate = (raw or "").strip()
    candidate = re.sub(r"^[0-9]+\.\s*", "", candidate)
    candidate = re.sub(r"^[-*\u2022]\s*", "", candidate)
    candidate = candidate.strip(" .:-")
    if ":" in candidate:
        prefix, suffix = candidate.split(":", 1)
        if prefix.strip() in _HEADING_PREFIXES and suffix.strip():
            candidate = suffix.strip()
    if candidate in _HEADING_PREFIXES:
        return ""
    return re.sub(r"\s+", " ", candidate).strip()


def _strip_pm_request_noise(text: str) -> str:
    value = re.sub(r"\s+", " ", (text or "").strip())
    for prefix in _PM_NOISE_PREFIXES:
        value = re.sub(rf"^{re.escape(prefix)}\s*", "", value)
    value = value.replace("PM식 작성", "PM식 TODO 작성 기준")
    value = value.replace("PM식작성", "PM식 TODO 작성 기준")
    value = value.strip(" .:-")
    for suffix in _PM_REQUEST_SUFFIXES:
        value = re.sub(rf"\s*{re.escape(suffix)}$", "", value)
    value = re.sub(r"(?:할\s*수\s*있게|될\s*수\s*있게)\s*", "", value)
    value = re.sub(r"\s+", " ", value).strip(" .:-")
    return value


def _detect_pm_actions(text: str) -> list[str]:
    actions: list[str] = []
    for action, patterns in _PM_ACTION_PATTERNS:
        if any(pattern in text for pattern in patterns) and action not in actions:
            actions.append(action)
    return actions


def _remove_action_phrases(text: str, actions: list[str]) -> str:
    value = text
    replacements = {
        "배포": r"(?:배포|반영)(?:되게|되도록|해|해줘|하고|하기|할\s*수\s*있게)?",
        "검증": r"(?:검증|테스트)(?:해|해줘|하고|하기)?",
        "개선": r"(?:개선)(?:해|해줘|하고|하기)?",
        "수정": r"(?:수정|개선|조치|고쳐|해결)(?:해|해줘|하고|하기)?",
        "추가": r"(?:추가|구현|붙여|만들)(?:어|해|해줘|하고|하기)?",
        "확인": r"(?:확인|점검|봐|살펴)(?:해|해줘|하고|하기)?",
        "정리": r"(?:정리|작성)(?:해|해줘|하고|하기)?",
        "보고": r"(?:보고|알려)(?:해|해줘|하고|하기)?",
    }
    for action in actions:
        pattern = replacements.get(action)
        if pattern:
            value = re.sub(pattern, " ", value)
    value = re.sub(r"\s*(?:및|하고|해서|하여|하고서)\s*", " ", value)
    value = re.sub(r"(?<!\w)진행(?:해|해줘|하고|하기)?(?!\w)", " ", value)
    value = re.sub(r"(?:으로|로)$", "", value.strip())
    value = re.sub(r"\s+", " ", value).strip(" .:-")
    value = value.replace("PM식 TODO 기준", "PM식 TODO 작성 기준")
    return value


def _build_pm_action_phrase(actions: list[str]) -> str:
    if not actions:
        return "처리"
    if "확인" in actions and "수정" in actions:
        phrase = "원인 확인 및 조치"
    elif "개선" in actions and "검증" in actions:
        phrase = "개선 및 검증"
    elif "개선" in actions:
        phrase = "개선"
    elif "수정" in actions and "검증" in actions:
        phrase = "수정 및 검증"
    elif "추가" in actions and "검증" in actions:
        phrase = "추가 및 검증"
    elif "확인" in actions and "보고" in actions:
        phrase = "확인 및 결과 보고"
    elif "정리" in actions and "보고" in actions:
        phrase = "정리 및 보고"
    else:
        primary = next((item for item in actions if item != "보고"), actions[0])
        phrase = primary
    if "보고" in actions and "보고" not in phrase:
        phrase = f"{phrase} 및 결과 보고"
    return phrase


def _format_pm_todo_title(candidate: str) -> str:
    raw = _clean_candidate(candidate)
    actions = _detect_pm_actions(raw)
    cleaned = _strip_pm_request_noise(raw)
    if not cleaned:
        return ""
    target = _remove_action_phrases(cleaned, actions)
    action_phrase = _build_pm_action_phrase(actions)
    if not target:
        target = cleaned
    title = f"{target} {action_phrase}".strip()
    title = re.sub(r"\s+", " ", title).strip(" .:-")
    return title[:160]


def _split_clause_candidates(message: str) -> list[str]:
    text = _insert_task_breaks(message)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    candidates: list[str] = []
    for line in lines:
        cleaned = _clean_candidate(line)
        if not cleaned or len(cleaned) < 4:
            continue
        candidates.append(cleaned)
    if candidates:
        return candidates

    fragments = re.split(r"(?:\n+|[;])", text)
    for fragment in fragments:
        fragment = fragment.strip()
        if not fragment:
            continue
        if " 그리고 " in fragment:
            candidates.extend(part.strip() for part in fragment.split(" 그리고 ") if part.strip())
        else:
            candidates.append(fragment)
    return [_clean_candidate(item) for item in candidates if _clean_candidate(item)]


def _derive_match_terms(title: str) -> list[str]:
    terms: list[str] = []
    for token in re.findall(r"[A-Za-z0-9가-힣_/-]+", title or ""):
        normalized = token.lower().strip()
        if len(normalized) < 2 or normalized in _GENERIC_STOPWORDS:
            continue
        if normalized not in terms:
            terms.append(normalized)
    return terms[:6]


def extract_todo_titles(message: str, *, intent: str, use_tools: bool, max_items: int = 8, session_id: str | None = None) -> list[str]:
    from app.services.session_mission import enabled
    if enabled('MEMORY_RESPONSIBILITY_LEDGER', session_id):
        message = "\n".join(line for line in (message or "").splitlines()
                            if not line.lstrip().startswith(("[첨부이미지:", "[첨부파일:")))
        if not message.strip():
            return []
    raw_candidates = _split_clause_candidates(message)
    titles: list[str] = []
    seen: set[str] = set()
    for candidate in raw_candidates:
        cleaned = _clean_candidate(candidate)
        if not cleaned or len(cleaned) < 4:
            continue
        title = _format_pm_todo_title(cleaned)
        if not title:
            continue
        key = _normalize_text(title)
        if key in seen:
            continue
        if key.startswith("목표 ") or key.startswith("완료 조건 "):
            continue
        seen.add(key)
        titles.append(title)
        if len(titles) >= max_items:
            return titles

    if titles:
        return titles

    if not use_tools:
        return []

    fallback = re.split(r"[.!?\n]", (message or "").strip(), maxsplit=1)[0].strip()
    fallback = _clean_candidate(fallback)
    if not fallback:
        fallback = "요청 확인 및 결과 보고"
    return [fallback[:160]]


def build_todo_prompt_block(todo_items: Iterable[dict[str, Any]], *, session_id: str | None = None) -> str:
    items = list(todo_items)
    if not items:
        return ""
    from app.services.session_mission import enabled, scoped_todos

    extra = 0
    if enabled('MEMORY_RESPONSIBILITY_LEDGER', session_id):
        items, extra = scoped_todos(items, by_priority=bool(session_id))
    else:
        # 장부 범위가 꺼져 있으면 같은 우선순위의 기존 순서를 유지한다.
        items.sort(key=priority_rank)
    lines = [
        "",
        "[세션 TODO 운영 규칙]",
        "- 이 요청은 복수 작업 또는 실행형 요청으로 분류되었다.",
        "- 아래 TODO 순서를 기준으로 진행하고, 처리하지 않은 항목은 완료로 단정하지 마라.",
        "- 작업 시작/완료/실패/추가 항목 발생 시 가능하면 todo_write 도구로 TODO 상태를 명시적으로 갱신하라.",
        "- todo_write가 실패한 경우에만 최종 응답의 수행 내역으로 보조 판정한다.",
        "- 최종 응답 전 TODO 누락 여부를 다시 점검하라.",
        "- 우선순위(P0→P1→P2→P3, 표시 없음은 마지막) 순서로 진행하라.",
    ]
    for index, item in enumerate(items[:8], start=1):
        title = item.get("title", "")
        priority = todo_priority(title, item.get("metadata"))
        # 제목에 이미 [P1] 같은 태그가 있으면 중복 표시하지 않는다.
        tag = f" [{priority}]" if priority and not _PRIORITY_TAG.search(title or "") else ""
        lines.append(
            f"{index}. [{item.get('status', 'pending')}]{tag} {title} "
            f"(todo_id={item.get('id', '')})"
        )
    if extra:
        if isinstance(extra, int):
            lines.append(f"외 {extra}건")
        else:
            from app.services.session_mission import format_todo_overflow
            lines.append(format_todo_overflow(extra))
    return "\n".join(lines)


def _response_matches_terms(response_text: str, title: str, match_terms: list[str]) -> bool:
    if not response_text:
        return False
    normalized_title = _normalize_text(title)
    if normalized_title and normalized_title in response_text:
        return True
    if not match_terms:
        return False
    hits = sum(1 for term in match_terms if term in response_text)
    if len(match_terms) == 1:
        return hits >= 1
    return hits >= min(2, len(match_terms))


def response_indicates_failure(response_text: str) -> bool:
    normalized = _normalize_text(response_text)
    return bool(normalized) and any(marker in normalized for marker in _FAILURE_MARKERS)


def is_evidence_required_todo(item: dict[str, Any]) -> str:
    """Classify response ownership separately from evidence requirements."""
    if item.get("source") in ("runner_job", "approved_card", "ceo_instruction", "relay_followup"):
        return "response_excluded"
    title = str(item.get("title") or "")
    if re.search(r"구현|배포|반영|릴리스|push|푸시|커밋|적용|제출|수정|재시작|runner-[0-9a-f]{8}", title):
        return "evidence_required"
    return "ordinary"


_EVIDENCE_NEGATION_MARKERS = (
    "미완료", "완료되지", "완료하지", "완료 안", "미통과", "통과하지", "통과 못",
    "통과되지", "실패", "오류", "에러", "반려", "보류", "대기", "예정",
    "진행 중", "진행중", "취소", "error", "fail", "not done", "undone", "pending",
)


def response_has_completion_evidence(response_text: str) -> bool:
    """Require same-line completion evidence; false negatives safely leave TODOs open."""
    for line in (response_text or "").splitlines():
        normalized_line = line.lower()
        if any(marker in normalized_line for marker in _EVIDENCE_NEGATION_MARKERS):
            continue
        if (re.search(r"커밋|\b(?:commit|sha)\b", line)
                and re.search(r"(?<![0-9A-Za-z])[0-9a-f]{7,40}(?![0-9A-Za-z])", line)):
            token = re.search(r"(?<![0-9A-Za-z])[0-9a-f]{7,40}(?![0-9A-Za-z])", line).group(0)
            if not re.fullmatch(r"20\d{2}(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])", token):
                return True
        if (re.search(r"\brunner-[0-9a-f]{8}\b", line)
                and re.search(r"\b(?:done|push)\b|완료|통과", line)):
            return True
        if (re.search(r"(?:배포|\bdeploy\b)\s*(?:#[0-9]+|run=[0-9]+)\b", line)
                and re.search(r"\b(?:success|completed)\b|성공", line)):
            return True
    return False


def evaluate_todo_completion(
    todo_items: Iterable[dict[str, Any]],
    *,
    response_text: str,
    tools_called: Optional[Iterable[dict[str, Any]]] = None,
) -> dict[str, Any]:
    items = list(todo_items)
    normalized_response = _normalize_text(response_text)
    tool_names = {
        str(item.get("tool_name") or "").strip()
        for item in (tools_called or [])
        if isinstance(item, dict) and item.get("type") == "tool_use"
    }
    generic_success = bool(normalized_response) and not response_indicates_failure(normalized_response)
    completed_ids: list[str] = []
    missing_items: list[dict[str, Any]] = []
    completion_evidence: dict[str, str | list[str]] = {}

    for item in items:
        evidence_policy = is_evidence_required_todo(item)
        if evidence_policy == "response_excluded":
            continue
        metadata = _normalize_metadata(item.get("metadata"))
        match_terms = metadata.get("match_terms")
        if not isinstance(match_terms, list):
            match_terms = _derive_match_terms(str(item.get("title") or ""))
        matched = _response_matches_terms(normalized_response, str(item.get("title") or ""), match_terms)
        if evidence_policy == "evidence_required":
            matched = matched and response_has_completion_evidence(response_text)
        if evidence_policy == "ordinary" and not matched and metadata.get("is_generic") and generic_success:
            matched = True
        matched_by_tool = evidence_policy == "ordinary" and not matched and metadata.get("requires_tool") and tool_names and generic_success
        if matched_by_tool:
            matched = True
        title = _normalize_text(str(item.get("title") or ""))
        terms = [_normalize_text(str(term)) for term in match_terms if str(term).strip()]
        need = 1 if len(terms) == 1 else max(2, (len(terms) + 1) // 2)
        relevant_lines = [
            line for line in (_normalize_text(line) for line in response_text.splitlines())
            if (title and title in line) or sum(1 for term in terms if term in line) >= need
        ]
        has_ready_line = False
        for line in relevant_lines:
            for own_term in sorted([title, *terms], key=len, reverse=True):
                if own_term:
                    line = line.replace(own_term, " ")
            if not any(marker in line for marker in _NOT_DONE_MARKERS):
                has_ready_line = True
                break
        if evidence_policy == "evidence_required":
            matched = matched and has_ready_line
        elif relevant_lines and not has_ready_line:
            matched = False
        if matched:
            todo_id = str(item.get("id"))
            completed_ids.append(todo_id)
            if matched_by_tool:
                completion_evidence[todo_id] = sorted(tool_names)
            else:
                lines = [line.strip() for line in response_text.splitlines() if line.strip()]
                if evidence_policy == "evidence_required":
                    line = next((line for line in lines if response_has_completion_evidence(line)), response_text)
                    anchor = re.search(r"커밋|\b(?:commit|sha|runner-|deploy)\b|배포", line)
                    start = max(0, anchor.start() - 50) if anchor else 0
                else:
                    terms = [str(item.get("title") or ""), *(str(term) for term in match_terms)]
                    line = next((line for line in lines if any(term and _normalize_text(term) in _normalize_text(line) for term in terms)), response_text)
                    term = next((term for term in terms if term and term.lower() in line.lower()), "")
                    start = max(0, line.lower().find(term.lower()) - 50) if term else 0
                completion_evidence[todo_id] = line[start:start + 200]
        else:
            missing_items.append(dict(item))

    _completion_evidence.set(completion_evidence)
    return {
        "completed_ids": completed_ids,
        "missing_items": missing_items,
        "missing_titles": [str(item.get("title") or "") for item in missing_items],
        "all_completed": not missing_items,
        "has_failure_signal": response_indicates_failure(normalized_response),
    }


def build_missing_todo_note(missing_titles: Iterable[str]) -> str:
    titles = [title.strip() for title in missing_titles if title and title.strip()]
    if not titles:
        return ""
    lines = ["", "[세션 TODO 점검]", "미완료 항목:"]
    for title in titles[:8]:
        lines.append(f"- {title}")
    return "\n".join(lines)


async def ensure_chat_todo_schema(conn: Any | None = None) -> None:
    async def _ensure(active_conn: Any) -> None:
        await active_conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_todo_items (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                session_id UUID NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
                message_id UUID NULL REFERENCES chat_messages(id) ON DELETE SET NULL,
                execution_id UUID NULL REFERENCES chat_turn_executions(id) ON DELETE SET NULL,
                title TEXT NOT NULL,
                status VARCHAR(32) NOT NULL DEFAULT 'pending',
                sort_order INTEGER NOT NULL DEFAULT 0,
                source VARCHAR(50) NOT NULL DEFAULT 'user_turn',
                metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                completed_at TIMESTAMPTZ NULL
            )
            """
        )
        await active_conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_chat_todo_items_session_status_sort
            ON chat_todo_items(session_id, status, sort_order, updated_at DESC)
            """
        )
        await active_conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_chat_todo_items_execution
            ON chat_todo_items(execution_id, sort_order)
            WHERE execution_id IS NOT NULL
            """
        )
        await active_conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_chat_todo_items_message
            ON chat_todo_items(message_id, sort_order)
            WHERE message_id IS NOT NULL
            """
        )
        await active_conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_todo_items_turn_order
            ON chat_todo_items(session_id, execution_id, source, sort_order)
            WHERE execution_id IS NOT NULL
            """
        )
        await active_conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_todo_items_message_order
            ON chat_todo_items(session_id, message_id, source, sort_order)
            WHERE message_id IS NOT NULL
            """
        )

    if conn is not None:
        await _ensure(conn)
        return

    pool = get_pool()
    async with pool.acquire() as active_conn:
        await _ensure(active_conn)


async def create_todo_items(
    *,
    session_id: str,
    titles: Iterable[str],
    message_id: Optional[str] = None,
    execution_id: Optional[str] = None,
    source: str = "user_turn",
    metadata: Optional[dict[str, Any]] = None,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    sid = uuid.UUID(str(session_id))
    mid = uuid.UUID(str(message_id)) if message_id else None
    eid = uuid.UUID(str(execution_id)) if execution_id else None
    prepared_titles = [title.strip() for title in titles if title and title.strip()]
    if not prepared_titles:
        return []

    async def _create(active_conn: Any) -> list[dict[str, Any]]:
        from app.services.session_mission import is_mission_flag_on
        if not await is_mission_flag_on('memory_responsibility_ledger', session_id):
            return await _insert(active_conn)
        async with active_conn.transaction():
            await active_conn.fetchrow('SELECT id FROM chat_sessions WHERE id=$1 FOR UPDATE', sid)
            return await _insert(active_conn)

    async def _insert(active_conn: Any) -> list[dict[str, Any]]:
        from app.services.session_mission import is_mission_flag_on
        guarded = await is_mission_flag_on('memory_responsibility_ledger', session_id)
        if eid and not guarded:
            await active_conn.execute(
                "DELETE FROM chat_todo_items WHERE session_id = $1 AND execution_id = $2 AND source = $3",
                sid,
                eid,
                source,
            )
        elif mid and not guarded:
            await active_conn.execute(
                "DELETE FROM chat_todo_items WHERE session_id = $1 AND message_id = $2 AND source = $3",
                sid,
                mid,
                source,
            )

        rows: list[dict[str, Any]] = []
        for sort_order, title in enumerate(prepared_titles):
            if guarded:
                if title.lstrip().startswith(("[첨부이미지:", "[첨부파일:")):
                    continue
                existing = await active_conn.fetchrow(
                    "SELECT * FROM chat_todo_items WHERE session_id=$1 AND status IN ('pending','in_progress') "
                    "AND lower(regexp_replace(btrim(title), '\\s+', ' ', 'g'))=$2 LIMIT 1",
                    sid, _normalize_text(title))
                # Policy broadcasts deduplicate by entry_key/revision under a
                # session lock in handover_store, so equal titles may be new policy.
                if existing and source != "policy_broadcast":
                    rows.append(_normalize_todo_row(existing))
                    continue
            item_metadata = _normalize_metadata(metadata)
            item_metadata.setdefault("match_terms", _derive_match_terms(title))
            item_metadata.setdefault("requires_tool", bool(item_metadata.get("requires_tool")))
            item_metadata.setdefault("is_generic", len(prepared_titles) == 1 and bool(item_metadata.get("requires_tool")))
            priority = todo_priority(title, item_metadata)
            if priority and "priority" not in item_metadata:
                item_metadata["priority"] = priority
            item_metadata = _append_audit(
                item_metadata,
                action="create",
                source=source,
                detail={"title": title},
            )
            row = await active_conn.fetchrow(
                """
                INSERT INTO chat_todo_items (
                    session_id, message_id, execution_id, title, status, sort_order, source, metadata
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)
                RETURNING *
                """,
                sid,
                mid,
                eid,
                title,
                TODO_STATUS_IN_PROGRESS if sort_order == 0 else TODO_STATUS_PENDING,
                sort_order,
                source,
                json.dumps(item_metadata, ensure_ascii=False),
            )
            rows.append(_normalize_todo_row(row))
        logger.info(
            "chat_todo_created session=%s execution=%s count=%s source=%s",
            str(session_id)[:8],
            str(execution_id or "")[:8],
            len(rows),
            source,
        )
        return rows

    if conn is not None:
        return await _create(conn)

    pool = get_pool()
    async with pool.acquire() as active_conn:
        return await _create(active_conn)


async def list_todo_items(
    *,
    session_id: str,
    execution_id: Optional[str] = None,
    message_id: Optional[str] = None,
    statuses: Optional[Iterable[str]] = None,
    include_completed: bool = True,
    max_items: Optional[int] = 200,
    offset: int = 0,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    sid = uuid.UUID(str(session_id))
    params: list[Any] = [sid]
    conditions = ["session_id = $1"]
    index = 2
    if execution_id:
        params.append(uuid.UUID(str(execution_id)))
        conditions.append(f"execution_id = ${index}")
        index += 1
    if message_id:
        params.append(uuid.UUID(str(message_id)))
        conditions.append(f"message_id = ${index}")
        index += 1
    if statuses:
        params.append(list(statuses))
        conditions.append(f"status = ANY(${index}::text[])")
        index += 1
    elif not include_completed:
        params.append(list(TODO_ACTIVE_STATUSES))
        conditions.append(f"status = ANY(${index}::text[])")
        index += 1

    query = f"""
        SELECT *
        FROM chat_todo_items
        WHERE {' AND '.join(conditions)}
        ORDER BY
            CASE WHEN status IN ('pending', 'in_progress') THEN 0 ELSE 1 END,
            CASE WHEN status IN ('pending', 'in_progress') THEN sort_order END ASC,
            CASE WHEN status IN ('pending', 'in_progress') THEN created_at END ASC,
            CASE WHEN status NOT IN ('pending', 'in_progress')
                 THEN COALESCE(completed_at, updated_at, created_at) END DESC,
            id ASC
    """
    if max_items is not None:
        safe_max_items = max(1, min(int(max_items), 500))
        params.append(safe_max_items)
        query = f"{query}\nLIMIT ${index}"
        index += 1
        if offset > 0:
            params.append(int(offset))
            query = f"{query} OFFSET ${index}"

    async def _list(active_conn: Any) -> list[dict[str, Any]]:
        rows = await active_conn.fetch(query, *params)
        return [_normalize_todo_row(row) for row in rows]

    if conn is not None:
        return await _list(conn)

    pool = get_pool()
    async with pool.acquire() as active_conn:
        return await _list(active_conn)


async def _age_pending_todos(pool: Any) -> int:
    from app.core.feature_flags import get_flag

    default = os.getenv('TODO_AGING_ENABLED', '1').strip().lower() in ('1', 'true', 'yes', 'on')
    if not await get_flag('todo_aging', default=default):
        return 0

    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """
                SELECT id, title, metadata FROM chat_todo_items
                WHERE source = 'assistant_tool' AND status = 'pending'
                  AND updated_at < NOW() - interval '24 hours'
                  AND upper(regexp_replace(COALESCE(metadata->>'priority', ''),
                      '^[[:space:]]+|[[:space:]]+$', '', 'g')) <> ALL($1::text[])
                  AND title !~ $2
                ORDER BY updated_at, id
                LIMIT 500 FOR UPDATE SKIP LOCKED
                """,
                list(_PRIORITY_RANK), _PRIORITY_TAG.pattern,
            )
            updates = []
            for row in rows:
                # 기존 제목 태그와 metadata 우선순위 판정으로 쓰기 대상을 다시 확인한다.
                if todo_priority(row['title'], row['metadata']) is not None:
                    continue
                metadata = _normalize_metadata(row['metadata'])
                metadata['reason'] = '24시간 진행 없음 — 자동 정리(aging)'
                metadata = _append_audit(
                    metadata, action='status_change', source='todo_aging',
                    detail={'from': TODO_STATUS_PENDING, 'to': TODO_STATUS_SKIPPED,
                            'reason': metadata['reason']},
                )
                updates.append((row['id'], json.dumps(metadata, ensure_ascii=False)))
            if updates:
                await conn.executemany(
                    "UPDATE chat_todo_items SET status='skipped', completed_at=NOW(), "
                    "updated_at=NOW(), metadata=$2::jsonb WHERE id=$1", updates,
                )
    return len(updates)


TODO_EXPIRY_REASON = "7일간 갱신 없음 — 자동 정리"
TODO_EXPIRY_RESET_REASON = "기한 경과 자동 정리"

# 7일 만료 SQL 의 단일 정본. 세션 단위·전체 단위 함수가 같은 문장을 쓴다.
# - created_at 과 updated_at 이 모두 7일보다 오래된 행만 닫는다(생성만 오래되고 최근에
#   갱신된 외부 대기 TODO 는 유지). 조건이 UPDATE 와 같은 문장 안에 있어, 조회와 갱신 사이에
#   사용자가 갱신한 행은 READ COMMITTED 재평가로 제외된다.
# - source='runner_job' 이고 연결된 pipeline_jobs 가 아직 종결되지 않았으면 닫지 않는다.
# - reason 은 새 사유로 쓰고, 기존 reason 은 reason_before_expiry 에 보존한다.
# - audit 은 _append_audit 와 같은 형식(최근 20건 상한)으로 항목을 더한다.
_EXPIRE_STALE_TODOS_SQL = """
UPDATE chat_todo_items AS t
SET status = 'skipped', completed_at = NOW(), updated_at = NOW(),
    metadata = COALESCE(t.metadata, '{}'::jsonb)
        || jsonb_build_object('stale_reset_reason', $4::text, 'reason', $3::text)
        || CASE WHEN COALESCE(t.metadata->>'reason', '') <> ''
                THEN jsonb_build_object('reason_before_expiry', t.metadata->>'reason')
                ELSE '{}'::jsonb END
        || jsonb_build_object('audit',
            COALESCE((
                SELECT jsonb_agg(x.e ORDER BY x.n) FROM (
                    SELECT a.e, a.n FROM jsonb_array_elements(
                        CASE WHEN jsonb_typeof(t.metadata->'audit') = 'array'
                             THEN t.metadata->'audit' ELSE '[]'::jsonb END
                    ) WITH ORDINALITY AS a(e, n)
                    ORDER BY a.n DESC LIMIT 19
                ) x
            ), '[]'::jsonb)
            || jsonb_build_array(jsonb_build_object(
                'action', 'status_change', 'source', 'todo_expiry', 'at', $5::text,
                'from', t.status, 'to', 'skipped', 'reason', $3::text)))
WHERE t.session_id = ANY($1::uuid[])
  AND t.status IN ('pending', 'in_progress')
  AND t.created_at < NOW()-interval '7 days'
  AND t.updated_at < NOW()-interval '7 days'
  AND NOT (t.source = 'runner_job' AND EXISTS (
      SELECT 1 FROM pipeline_jobs j
      WHERE j.job_id = t.metadata->>'runner_job_id' AND j.status = ANY($2::text[])))
RETURNING t.*
"""


async def _expire_stale_todos(conn: Any, session_ids: list[Any]) -> list[Any]:
    """플래그가 켜진 세션의 7일 방치 TODO 를 닫고 변경된 행을 돌려준다."""
    if not session_ids:
        return []
    # 러너 비종결 상태 목록은 기존 상수를 그대로 쓴다(approved 포함 여부는 그쪽 정의).
    from app.services.runner_job_submit import ACTIVE_STATUSES
    active = list(ACTIVE_STATUSES)
    if "approved" not in active:
        active.append("approved")
    return list(await conn.fetch(
        _EXPIRE_STALE_TODOS_SQL, list(session_ids), active,
        TODO_EXPIRY_REASON, TODO_EXPIRY_RESET_REASON, _utcnow().isoformat(),
    ))


async def cleanup_stale_in_progress_todos_all_sessions(
    *,
    stale_after_minutes: int = DEFAULT_STALE_IN_PROGRESS_MINUTES,
    max_rows: int = 2000,
) -> int:
    """모든 세션의 오래된 in_progress todo 를 한 번에 되돌린다.

    2026-09-14 — 원래 이 정리는 `GET /chat/sessions/{id}/todos` 안에서
    `cleanup_stale=True` 기본값으로 돌았다. 조회가 하루 24,092회이므로
    쓰기도 그만큼 돌았고, 정리가 필요한 세션이 아니라 **열어본 세션만**
    정리됐다. 아무도 안 보는 세션의 in_progress 는 영원히 남는다.

    조회에서 떼어내 능동 슬롯 워커로 옮긴다. 조회 횟수와 무관하게 돌고,
    보지 않는 세션도 정리된다.

    반환값은 상태를 바꾼 행 수다.
    """
    stale_after_minutes = max(5, int(stale_after_minutes or DEFAULT_STALE_IN_PROGRESS_MINUTES))
    # execute() 가 'UPDATE <n>' 상태 문자열을 준다. fetchval 은 RETURNING 없는
    # UPDATE 에서 None 을 돌려주므로 건수를 셀 수 없다.
    from app.services.session_mission import is_mission_flag_on
    pool = get_pool()
    aged = await _age_pending_todos(pool)
    sessions = await pool.fetch(
        "SELECT DISTINCT session_id FROM chat_todo_items WHERE status IN ('pending','in_progress')")
    guarded_sessions = [row['session_id'] for row in sessions
                        if await is_mission_flag_on('memory_responsibility_ledger', str(row['session_id']))]
    expired = len(await _expire_stale_todos(pool, guarded_sessions))
    reset = await pool.execute(
        """
        WITH stale AS (
            SELECT id FROM chat_todo_items
            WHERE status = $1
              AND updated_at < NOW() - make_interval(mins => $3::int)
            ORDER BY updated_at ASC
            LIMIT $4
            FOR UPDATE SKIP LOCKED
        )
        UPDATE chat_todo_items t
        SET status = $2,
            metadata = jsonb_set(
                jsonb_set(
                    COALESCE(t.metadata, '{}'::jsonb),
                    '{stale_reset_at}', to_jsonb(NOW()::text), true
                ),
                '{stale_reset_reason}', to_jsonb('in_progress_timeout'::text), true
            ),
            updated_at = NOW(),
            completed_at = NULL
        FROM stale
        WHERE t.id = stale.id
        """,
        TODO_STATUS_IN_PROGRESS,
        TODO_STATUS_PENDING,
        stale_after_minutes,
        max(1, int(max_rows)),
    )
    count = 0
    if isinstance(reset, str) and reset.startswith("UPDATE "):
        count = int(reset.split()[-1])
    if count:
        logger.info(
            "chat_todo_stale_reset_all count=%s minutes=%s", count, stale_after_minutes
        )
    return count + expired + aged


async def _promote_after_stale_cleanup(conn: Any, rows, stale_after_minutes: int) -> list[dict[str, Any]]:
    changed = []
    for row in rows:
        raw_metadata = row['metadata']
        metadata = _normalize_metadata(raw_metadata)
        if metadata.get('stale_promote_blocked') is True:
            continue
        count = metadata.get('stale_promote_count', 0)
        if not isinstance(count, int) or count < 0:
            count = 0
        blocked = count >= _MAX_STALE_PROMOTIONS
        status = TODO_STATUS_PENDING if blocked else TODO_STATUS_IN_PROGRESS
        if blocked:
            metadata['stale_promote_blocked'] = True
        else:
            metadata.update(stale_promote_count=count + 1, stale_cleanup_promoted=True,
                            stale_after_minutes=stale_after_minutes)
        metadata = _append_audit(metadata, action='update', source='stale_cleanup', detail={'status': status})
        updated = await conn.fetchrow(
            """
            UPDATE chat_todo_items
            SET status = $2, metadata = $3::jsonb, completed_at = NULL,
                updated_at = CASE WHEN $2::varchar = 'in_progress' THEN NOW() ELSE updated_at END
            WHERE id = $1 AND status = 'pending' AND updated_at = $4
              AND metadata IS NOT DISTINCT FROM $5::jsonb
            RETURNING *
            """,
            row['id'], status, json.dumps(metadata, ensure_ascii=False), row['updated_at'],
            raw_metadata if isinstance(raw_metadata, str) else json.dumps(raw_metadata, ensure_ascii=False),
        )
        if updated:
            changed.append(_normalize_todo_row(updated))
        if not updated or not blocked:
            break
    return changed


async def cleanup_stale_in_progress_todos(
    *,
    session_id: str,
    stale_after_minutes: int = DEFAULT_STALE_IN_PROGRESS_MINUTES,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    """Reset old in_progress rows so stale work does not block the next turn."""
    sid = uuid.UUID(str(session_id))
    stale_after_minutes = max(5, int(stale_after_minutes or DEFAULT_STALE_IN_PROGRESS_MINUTES))

    async def _cleanup(active_conn: Any) -> list[dict[str, Any]]:
        from app.services.session_mission import is_mission_flag_on
        expired = []
        if await is_mission_flag_on('memory_responsibility_ledger', session_id):
            expired = await _expire_stale_todos(active_conn, [sid])
        rows = await active_conn.fetch(
            """
            UPDATE chat_todo_items
            SET status = $3,
                metadata = jsonb_set(
                    jsonb_set(
                        COALESCE(metadata, '{}'::jsonb),
                        '{stale_reset_at}',
                        to_jsonb(NOW()::text),
                        true
                    ),
                    '{stale_reset_reason}',
                    to_jsonb('in_progress_timeout'::text),
                    true
                ),
                updated_at = NOW(),
                completed_at = NULL
            WHERE session_id = $1
              AND status = $2
              AND updated_at < NOW() - make_interval(mins => $4::int)
            RETURNING *
            """,
            sid,
            TODO_STATUS_IN_PROGRESS,
            TODO_STATUS_PENDING,
            stale_after_minutes,
        )
        reset_rows = [_normalize_todo_row(row) for row in rows]
        if reset_rows:
            logger.info(
                "chat_todo_stale_reset session=%s count=%s minutes=%s",
                str(session_id)[:8],
                len(reset_rows),
                stale_after_minutes,
            )
        reset_ids = {str(row.get("id")) for row in reset_rows if row.get("id")}
        active_rows = await active_conn.fetch(
            """
            SELECT *
            FROM chat_todo_items
            WHERE session_id = $1
              AND status = ANY($2::text[])
            ORDER BY sort_order ASC, created_at ASC
            """,
            sid,
            list(TODO_ACTIVE_STATUSES),
        )
        has_in_progress = any(row["status"] == TODO_STATUS_IN_PROGRESS for row in active_rows)
        promotable_rows = [row for row in active_rows if str(row["id"]) not in reset_ids]
        if not has_in_progress:
            reset_rows.extend(await _promote_after_stale_cleanup(active_conn, promotable_rows, stale_after_minutes))
        return [_normalize_todo_row(row) for row in expired] + reset_rows

    if conn is not None:
        return await _cleanup(conn)

    pool = get_pool()
    async with pool.acquire() as active_conn:
        return await _cleanup(active_conn)


class SystemManagedTodoStatus(ValueError):
    def __init__(self) -> None:
        super().__init__(
            "승인 카드 TODO 상태는 실행 결과에 따라 관리됩니다. 대기·진행 중이거나 승인 카드 만료로 "
            "건너뛴 항목을 완료하려면 승인 이후 같은 테넌트에서 생성되어 완료된 runner ID 또는 커밋 SHA를 "
            "reason에 넣으세요."
        )


async def _approved_card_completion_evidence(
    conn: Any, session_id: uuid.UUID, reason: str, decided_at: Any,
) -> dict[str, str] | None:
    from app.services.runner_todo_sync import (
        CARD_CANCELLATIONS, CARD_FAILURES, COMPLETED_JOB_STATES, RUNNER_ID, _job_state,
    )

    try:
        approval_time = datetime.fromisoformat(decided_at)
    except (TypeError, ValueError):
        return None
    if approval_time.tzinfo is None:
        return None

    runner_ids = RUNNER_ID.findall(reason)
    shas = re.findall(r"(?<![\w-])[0-9a-f]{7,40}(?![\w-])", reason.lower())
    if not (runner_ids or shas):
        return None
    rows = await conn.fetch(
        """
        SELECT j.job_id, j.status, j.phase, j.commit_hash
        FROM pipeline_jobs j JOIN chat_sessions s ON s.tenant_id = j.tenant_id
        WHERE s.id = $1 AND j.created_at > $4
          AND (j.job_id = ANY($2::text[]) OR lower(j.commit_hash) LIKE ANY($3::text[]))
        ORDER BY j.created_at DESC, j.job_id
        """,
        session_id, runner_ids, [sha + "%" for sha in shas], approval_time,
    )
    rejected_states = CARD_FAILURES | CARD_CANCELLATIONS
    completed = [row for row in rows if _job_state(row) in COMPLETED_JOB_STATES
                 and row["status"] not in rejected_states and row["phase"] not in rejected_states]
    for row in completed:
        if row["job_id"] in runner_ids:
            return {"kind": "runner_id", "value": row["job_id"], "job_id": row["job_id"]}
    for row in completed:
        commit_hash = (row["commit_hash"] or "").lower()
        if sha := next((sha for sha in shas if commit_hash.startswith(sha)), None):
            return {"kind": "commit_sha", "value": sha, "job_id": row["job_id"]}
    return None


async def update_todo_item(
    *,
    todo_id: str,
    status: Optional[str] = None,
    title: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    source: str = "system",
    conn: Any | None = None,
) -> Optional[dict[str, Any]]:
    if status and status not in TODO_VALID_STATUSES:
        raise ValueError(f"invalid todo status: {status}")
    todo_uuid = uuid.UUID(str(todo_id))
    sid = _todo_update_session.get() if source == "assistant_tool" else None

    async def _update(active_conn: Any) -> Optional[dict[str, Any]]:
        if sid is not None:
            current = await active_conn.fetchrow(
                "SELECT * FROM chat_todo_items WHERE id = $1 AND session_id = $2 FOR UPDATE",
                todo_uuid,
                sid,
            )
        else:
            current = await active_conn.fetchrow(
                "SELECT * FROM chat_todo_items WHERE id = $1",
                todo_uuid,
            )
        if not current:
            return None
        current_dict = dict(current)
        merged_metadata = _normalize_metadata(current_dict.get("metadata"))
        incoming_metadata = _normalize_metadata(metadata)
        evidence = None
        if (source == 'assistant_tool' and current_dict.get('source') == 'approved_card'
                and (status in TODO_TERMINAL_STATUSES or current_dict['status'] in TODO_TERMINAL_STATUSES)):
            if sid is None:
                return _normalize_todo_row(current)
            if status == TODO_STATUS_COMPLETED and (
                current_dict["status"] in TODO_ACTIVE_STATUSES
                or (current_dict["status"] == TODO_STATUS_SKIPPED
                    and merged_metadata.get("reason") == "승인 카드 만료")
            ):
                evidence = await _approved_card_completion_evidence(
                    active_conn, sid, str(incoming_metadata.get("reason") or ""), merged_metadata.get("decided_at"),
                )
            if evidence is None:
                raise SystemManagedTodoStatus()
            incoming_metadata.update(manual_override=True, completion_evidence=evidence, updated_from="todo_write")
        if incoming_metadata.get("auto_judged") and str(merged_metadata.get("reason") or "").strip():
            incoming_metadata.pop("reason", None)
        merged_metadata.update(incoming_metadata)
        audit_detail = {"status": status or current_dict.get("status", "")}
        if evidence:
            audit_detail["completion_evidence"] = evidence
        merged_metadata = _append_audit(
            merged_metadata,
            action="update",
            source=source,
            detail=audit_detail,
        )
        next_status = status or current_dict["status"]
        completed_at = current_dict.get("completed_at")
        if next_status in TODO_TERMINAL_STATUSES:
            completed_at = _utcnow() if evidence else completed_at or _utcnow()
        elif next_status in TODO_ACTIVE_STATUSES:
            completed_at = None
        row = await active_conn.fetchrow(
            """
            UPDATE chat_todo_items
            SET title = $2,
                status = $3,
                metadata = $4::jsonb,
                updated_at = NOW(),
                completed_at = $5
            WHERE id = $1
            RETURNING *
            """,
            todo_uuid,
            title or current_dict["title"],
            next_status,
            json.dumps(merged_metadata, ensure_ascii=False),
            completed_at,
        )
        return _normalize_todo_row(row) if row else None

    if conn is not None:
        return await _update(conn)

    pool = get_pool()
    async with pool.acquire() as active_conn:
        return await _update(active_conn)


async def update_session_todo_item(
    *,
    session_id: str,
    todo_id: str,
    status: Optional[str] = None,
    title: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    source: str = "user_action",
    conn: Any | None = None,
) -> Optional[dict[str, Any]]:
    sid = uuid.UUID(str(session_id))
    todo_uuid = uuid.UUID(str(todo_id))

    async def _update(active_conn: Any) -> Optional[dict[str, Any]]:
        current = await active_conn.fetchrow(
            "SELECT * FROM chat_todo_items WHERE id = $1 AND session_id = $2",
            todo_uuid,
            sid,
        )
        if not current:
            return None
        # Keep the existing updater interface while binding the locked tool update to this session.
        token = _todo_update_session.set(sid)
        try:
            transaction = active_conn.transaction() if source == "assistant_tool" else nullcontext()
            async with transaction:
                return await update_todo_item(
                    todo_id=str(todo_uuid),
                    status=status,
                    title=title,
                    metadata=metadata,
                    source=source,
                    conn=active_conn,
                )
        finally:
            _todo_update_session.reset(token)

    if conn is not None:
        return await _update(conn)

    pool = get_pool()
    async with pool.acquire() as active_conn:
        return await _update(active_conn)


async def delete_session_todo_item(
    *,
    session_id: str,
    todo_id: str,
    conn: Any | None = None,
) -> Optional[dict[str, Any]]:
    sid = uuid.UUID(str(session_id))
    todo_uuid = uuid.UUID(str(todo_id))

    async def _delete(active_conn: Any) -> Optional[dict[str, Any]]:
        row = await active_conn.fetchrow(
            """
            DELETE FROM chat_todo_items
            WHERE id = $1 AND session_id = $2
            RETURNING *
            """,
            todo_uuid,
            sid,
        )
        return _normalize_todo_row(row) if row else None

    if conn is not None:
        return await _delete(conn)

    pool = get_pool()
    async with pool.acquire() as active_conn:
        return await _delete(active_conn)


def _validate_statuses(statuses: Iterable[str] | None, *, default_terminal: bool = False) -> list[str]:
    normalized = [str(status).strip() for status in (statuses or []) if str(status).strip()]
    if not normalized and default_terminal:
        normalized = list(TODO_TERMINAL_STATUSES)
    invalid = [status for status in normalized if status not in TODO_VALID_STATUSES]
    if invalid:
        raise ValueError(f"invalid todo status: {', '.join(invalid)}")
    return normalized


async def clear_session_todos(
    *,
    session_id: str,
    statuses: Iterable[str] | None = None,
    conn: Any | None = None,
) -> int:
    sid = uuid.UUID(str(session_id))
    target_statuses = _validate_statuses(statuses, default_terminal=True)

    async def _clear(active_conn: Any) -> int:
        rows = await active_conn.fetch(
            """
            DELETE FROM chat_todo_items
            WHERE session_id = $1
              AND status = ANY($2::text[])
            RETURNING id
            """,
            sid,
            target_statuses,
        )
        return len(rows)

    if conn is not None:
        return await _clear(conn)

    pool = get_pool()
    async with pool.acquire() as active_conn:
        return await _clear(active_conn)


async def retry_failed_session_todos(
    *,
    session_id: str,
    conn: Any | None = None,
) -> int:
    sid = uuid.UUID(str(session_id))

    async def _retry(active_conn: Any) -> int:
        rows = await active_conn.fetch(
            """
            UPDATE chat_todo_items
            SET status = $3,
                metadata = jsonb_set(
                    jsonb_set(
                        COALESCE(metadata, '{}'::jsonb),
                        '{retried_at}',
                        to_jsonb(NOW()::text),
                        true
                    ),
                    '{retried_from}',
                    to_jsonb($2::text),
                    true
                ),
                updated_at = NOW(),
                completed_at = NULL
            WHERE session_id = $1
              AND status = $2
            RETURNING *
            """,
            sid,
            TODO_STATUS_FAILED,
            TODO_STATUS_PENDING,
        )
        reset_count = len(rows)
        if not reset_count:
            return 0
        active_rows = await active_conn.fetch(
            """
            SELECT *
            FROM chat_todo_items
            WHERE session_id = $1
              AND status = ANY($2::text[])
            ORDER BY sort_order ASC, created_at ASC
            """,
            sid,
            list(TODO_ACTIVE_STATUSES),
        )
        has_in_progress = any(row["status"] == TODO_STATUS_IN_PROGRESS for row in active_rows)
        if not has_in_progress and active_rows:
            await update_todo_item(
                todo_id=str(active_rows[0]["id"]),
                status=TODO_STATUS_IN_PROGRESS,
                metadata={"retry_promoted": True},
                source="user_retry",
                conn=active_conn,
            )
        return reset_count

    if conn is not None:
        return await _retry(conn)

    pool = get_pool()
    async with pool.acquire() as active_conn:
        return await _retry(active_conn)


async def mark_complete(
    todo_id: str,
    *,
    metadata: Optional[dict[str, Any]] = None,
    source: str = "completion_gate",
    conn: Any | None = None,
) -> Optional[dict[str, Any]]:
    merged = _normalize_metadata(metadata)
    evidence = _completion_evidence.get().get(str(todo_id))
    if merged.get("completion_gate") == "matched_response" and evidence:
        summary = ", ".join(evidence) if isinstance(evidence, list) else evidence
        merged.update({
            "auto_judged": True,
            "completion_evidence": evidence,
            "reason": f"자동 판정: {summary}",
        })
    return await update_todo_item(
        todo_id=todo_id,
        status=TODO_STATUS_COMPLETED,
        metadata=merged,
        source=source,
        conn=conn,
    )


async def mark_failed(
    todo_id: str,
    *,
    reason: str = "",
    metadata: Optional[dict[str, Any]] = None,
    source: str = "completion_gate",
    conn: Any | None = None,
) -> Optional[dict[str, Any]]:
    merged = _normalize_metadata(metadata)
    if reason:
        merged["failure_reason"] = reason
    return await update_todo_item(
        todo_id=todo_id,
        status=TODO_STATUS_FAILED,
        metadata=merged,
        source=source,
        conn=conn,
    )
