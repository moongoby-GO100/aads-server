"""자율 순찰 턴의 도구 권한. 모델이 보낸 인자로 실행 출처나 lease를 정하지 않는다."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, contextmanager, nullcontext
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import structlog

from app.core import db_pool
from app.core.feature_flags import get_flag
from app.services import session_auto_approve_policy as policy

logger = structlog.get_logger(__name__)

FLAG = "stuck_work_patrol"
NOTICE_PREFIX = "[멈춘 일] 총 "
_INTENTS = frozenset({"system_trigger", "auto_reaction", "auto_resume"})
_EVIDENCE = re.compile(r"^순찰 키 [0-9a-f]{64}$", re.MULTILINE)
_SCOPE_PREFIX = "순찰 범위 v1 "
_PROJECT = re.compile(r"[A-Z0-9][A-Z0-9_.-]{0,63}")

# 셸, 브라우저, 범용 제안·위임 도구는 인자에 따라 다른 실행을 일으킬 수 있다.
# 레지스트리나 계획 모드에 도구가 추가되어도 순찰 권한은 여기서만 부여한다.
SQL_TOOLS = frozenset({"query_database", "query_db"})
READ_ONLY_TOOLS = SQL_TOOLS | frozenset({
    "health_check", "check_task_status", "task_history", "read_task_logs",
    "pipeline_runner_status", "my_milestones", "canonical_document_lookup",
    "handover_search", "handover_export",
    "plan_read_source", "plan_database_schema", "plan_database_status",
})
RECORD_TOOLS = frozenset({"todo_write", "handover_write"})
_CHANGE_CATEGORIES = {
    "pipeline_runner_submit": "runner_push_only", "pipeline_runner_approve": "runner_push_only",
    "canonical_document_register": "doc_draft",
    "work_item_create": policy.GOAL_WORK_CATEGORY, "work_item_bind_job": policy.GOAL_WORK_CATEGORY,
    "confirm_milestone": policy.GOAL_STATE_CATEGORY, "work_item_review": policy.GOAL_STATE_CATEGORY,
}
CHANGE_TOOLS = frozenset(_CHANGE_CATEGORIES)
_ALLOWED = READ_ONLY_TOOLS | RECORD_TOOLS | CHANGE_TOOLS
_RECORD_LIMIT = 5


@dataclass(frozen=True)
class PatrolNotice:
    projects: frozenset[str]
    act: bool


@dataclass(frozen=True)
class PatrolTurn:
    notice: PatrolNotice
    session_id: str
    message_digest: bytes


@dataclass(frozen=True)
class RequestLifetime:
    """API 내부에서만 설정한다. 모델 인자나 다른 요청과 공유하지 않는다."""
    active: Callable[[], bool]
    confirm: Callable[[], Awaitable[bool]]
    release_on_dispatch: Callable[[AsyncExitStack], None]


_request: ContextVar[RequestLifetime | None] = ContextVar("patrol_request", default=None)


@contextmanager
def bind_request(lifetime: RequestLifetime):
    token = _request.set(lifetime)
    try:
        yield
    finally:
        _request.reset(token)


def scope_line(projects: set[str], act: bool) -> str:
    """본문의 업무 제목보다 앞에 서버가 정한 범위를 한 줄로 기록한다."""
    valid = sorted(p for p in projects if isinstance(p, str) and _PROJECT.fullmatch(p))
    payload = {"projects": valid, "mode": "act" if act else "report"}
    return _SCOPE_PREFIX + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def parse_notice(content: str | None) -> PatrolNotice | None:
    text = content or ""
    if not text.startswith(NOTICE_PREFIX):
        return None
    # 이전 순찰 알림과 손상된 범위도 순찰로 취급하고 변경 권한은 부여하지 않는다.
    lines = text.splitlines()
    if len(lines) >= 3 and lines[2].startswith(_SCOPE_PREFIX):
        try:
            payload = json.loads(lines[2][len(_SCOPE_PREFIX):])
            projects = payload["projects"]
            if (_EVIDENCE.search(text) and isinstance(projects, list)
                    and all(_PROJECT.fullmatch(p) for p in projects)):
                return PatrolNotice(frozenset(projects), payload["mode"] == "act")
        except (ValueError, TypeError, KeyError):
            pass
    elif not _EVIDENCE.search(text):
        return None
    return PatrolNotice(frozenset(), False)


# 일반 턴의 명시적 None과 별도 프로세스에서 아직 출처를 모르는 상태를 구분한다.
_LOOKUP = object()
_current: ContextVar[Any] = ContextVar("patrol_turn", default=_LOOKUP)


def bind_turn(content: str | None, intent: str | None, session_id: str) -> Token:
    notice = parse_notice(content) if intent in _INTENTS else None
    return _current.set(PatrolTurn(notice, str(session_id), hashlib.sha256((content or "").encode()).digest()) if notice else None)


def bind_resume() -> Token:
    return _current.set(_LOOKUP)


def reset_turn(token: Token) -> None:
    try:
        _current.reset(token)
    except (ValueError, RuntimeError):
        _current.set(_LOOKUP)


def active() -> bool:
    return isinstance(_current.get(), PatrolTurn)


@contextmanager
def bind_resolved(turn: PatrolTurn):
    """중계에서 확인한 출처를 같은 도구의 위임 호출까지 유지한다."""
    token = _current.set(turn)
    try:
        yield
    finally:
        reset_turn(token)


def blocked(tool: str, reason: str) -> str:
    logger.warning("patrol_tool_blocked", tool=tool, reason=reason)
    return json.dumps({
        "error": "patrol_blocked", "blocked": True, "tool": tool, "reason_code": reason,
        "message": "순찰 권한으로 실행할 수 없습니다. 확인한 근거와 필요한 조치를 보고하세요.",
    }, ensure_ascii=False)


_TURN = """
SELECT e.session_id::text AS session_id, m.content, m.intent
  FROM chat_turn_executions e
  JOIN chat_sessions s ON s.id = e.session_id
  LEFT JOIN chat_messages m ON m.id = e.user_message_id AND m.session_id = e.session_id
       AND m.tenant_id = s.tenant_id AND m.role = 'user'
 WHERE e.id = $1::uuid
"""
_SESSION_TURN = _TURN.replace("e.id = $1::uuid", "s.id = $1::uuid AND e.id = s.current_execution_id")


async def _load_turn(chat_session_id: str) -> PatrolTurn | None:
    """릴레이는 실행 ID, SDK 브리지는 서버가 전달한 세션 ID로 출처만 확인한다."""
    from app.services import tool_executor

    chat = sys.modules.get("app.services.chat_service")
    execution_id = (chat._current_execution_id.get() if chat else None) or (
        tool_executor.current_relay_execution_id.get() or os.getenv("AADS_EXECUTION_ID")
    )
    session_id = (os.getenv("AADS_SESSION_ID") or os.getenv("AADS_MCP_CHAT_SESSION_ID")
                  or tool_executor.current_chat_session_id.get() or chat_session_id)
    if not execution_id and not session_id:
        return None
    async with db_pool.get_pool().acquire() as conn:
        row = await conn.fetchrow(_TURN if execution_id else _SESSION_TURN, execution_id or session_id)
    if not row and execution_id:
        raise LookupError("execution not found")
    if not row or row["intent"] not in _INTENTS:
        return None
    notice = parse_notice(row["content"])
    # Relay identifiers establish origin, but must identify the same patrol.
    if notice and session_id and str(row["session_id"]) != str(session_id):
        raise LookupError("patrol session mismatch")
    return PatrolTurn(notice, row["session_id"], hashlib.sha256(row["content"].encode()).digest()) if notice else None


async def preflight(tool: str, *, chat_session_id: str = "") -> PatrolTurn | str | None:
    """캐시, 중복 검사, 인자 자동 보정 전에 출처와 도구 이름을 확인한다."""
    turn = _current.get()
    if turn is _LOOKUP:
        try:
            turn = await _load_turn(chat_session_id)
        except Exception as exc:  # noqa: BLE001 — 출처 확인에 실패한 중계는 실행 금지
            logger.warning("patrol_origin_failed", error=type(exc).__name__)
            return blocked(tool, "patrol_guard_error")
    if turn is not None and tool not in _ALLOWED:
        if tool in {"query_project_database", "query_acct_database"}:
            return blocked(tool, "patrol_sql_not_readonly")
        return blocked(tool, "patrol_tool_not_allowed")
    return turn


_SESSION_SCOPE = """
SELECT s.tenant_id, w.project_key, COALESCE(NOT p.enabled, false) AS disabled
  FROM chat_sessions s
  JOIN chat_workspaces w ON w.id = s.workspace_id AND w.tenant_id = s.tenant_id
  LEFT JOIN session_work_patrol_settings p ON p.tenant_id = s.tenant_id AND p.session_id = s.id
 WHERE s.id = $1::uuid
"""

# 담당이 명시된 하위 대상은 상위 목표의 담당자로 대체하지 않는다.
_TARGETS = {
    "goal_id": """
        SELECT tenant_id, project, owner_session_id::text AS session_id
          FROM goals WHERE id = $1::uuid AND paused_at IS NULL
    """,
    "milestone_id": """
        SELECT m.tenant_id, m.project, COALESCE(m.owner_session_id, g.owner_session_id)::text AS session_id
          FROM milestones m JOIN goals g ON g.id = m.goal_id AND g.tenant_id = m.tenant_id
               AND g.project = m.project AND g.paused_at IS NULL
         WHERE m.id = $1::uuid
    """,
    "item_id": """
        SELECT w.tenant_id, w.project,
               CASE WHEN w.assignment_id IS NOT NULL THEN a.session_id
                    ELSE COALESCE(m.owner_session_id, g.owner_session_id) END::text AS session_id
          FROM work_items w
          JOIN goals g ON g.id = w.goal_id AND g.tenant_id = w.tenant_id AND g.project = w.project
               AND g.paused_at IS NULL
          JOIN milestones m ON m.id = w.milestone_id AND m.goal_id = g.id
               AND m.tenant_id = w.tenant_id AND m.project = w.project
          LEFT JOIN project_role_assignments a ON a.id = w.assignment_id
               AND a.tenant_id = w.tenant_id AND a.project = w.project AND a.active
         WHERE w.id = $1::uuid
    """,
    "assignment_id": """
        SELECT tenant_id, project, session_id::text AS session_id
          FROM project_role_assignments WHERE id = $1::uuid AND active
    """,
    "job_id": """
        SELECT j.tenant_id, j.project, j.chat_session_id AS session_id
          FROM pipeline_jobs j WHERE j.job_id = $1
    """,
    "todo_id": """
        SELECT s.tenant_id, w.project_key AS project, s.id::text AS session_id
          FROM chat_todo_items t JOIN chat_sessions s ON s.id = t.session_id
          JOIN chat_workspaces w ON w.id = s.workspace_id AND w.tenant_id = s.tenant_id
         WHERE t.id = $1::uuid
    """,
}
_TARGETS["work_item_id"] = _TARGETS["parent_id"] = _TARGETS["item_id"]
_TARGETS["source_task_id"] = _TARGETS["job_id"]
_TARGETS["depends_on"] = _TARGETS["job_id"]
_DOCUMENT_TARGET = """
SELECT h.tenant_id, h.project_key AS project, r.source_session_id::text AS session_id, h.generation
  FROM project_document_heads h
  LEFT JOIN project_document_revisions r ON r.id = h.latest_revision_id AND r.head_id = h.id
       AND r.tenant_id = h.tenant_id AND r.project_key = h.project_key
 WHERE h.tenant_id = $1::uuid AND h.project_key = $2 AND h.document_key = $3
"""
_REQUIRED_IDS = {
    "pipeline_runner_approve": {"job_id"},
    "work_item_create": {"goal_id", "milestone_id"},
    "work_item_bind_job": {"job_id", "work_item_id"},
    "confirm_milestone": {"milestone_id"},
    "work_item_review": {"item_id"},
}


def _owns(row: Any, tenant: UUID, project: str, session_id: str) -> bool:
    return bool(row and str(row["tenant_id"]) == str(tenant) and row["project"] == project
                and row["session_id"] == session_id)


async def _owned_runner_links(conn, args: dict, tenant: UUID, project: str, session_id: str) -> bool:
    """러너가 지시서에서 자동으로 연결하는 목표·업무·선행 작업도 검증한다."""
    from app.services.goal_binding import resolve_declared_ids
    from app.services.goal_failure_retry import parse_supersede_markers
    from app.services.goal_work_item_sync import parse_work_item_ids

    instruction = args.get("instruction")
    if not isinstance(instruction, str) or not instruction.strip():
        return False
    ids = resolve_declared_ids(instruction, goal_id=args.get("goal_id"), milestone_id=args.get("milestone_id"))
    if ids.conflict:
        return False
    links = [("goal_id", ids.goal_id), ("milestone_id", ids.milestone_id)]
    links.extend(("item_id", item) for item in parse_work_item_ids(instruction))
    links.extend(("job_id", job) for job, _ in parse_supersede_markers(instruction))
    for key, target_id in links:
        if target_id and not _owns(await conn.fetchrow(_TARGETS[key], target_id), tenant, project, session_id):
            return False
    return True


async def _owned_targets(conn, tool: str, args: dict, tenant: UUID, project: str, session_id: str) -> bool:
    """실제 핸들러가 받는 ID를 모두 확인한다. 프로젝트 인자는 소유권의 근거가 아니다."""
    for key, sql in _TARGETS.items():
        value = args.get(key)
        if not isinstance(value, str) or not value:
            if key in _REQUIRED_IDS.get(tool, ()) or value is not None:
                return False
            continue
        if key not in {"job_id", "source_task_id", "depends_on"}:
            try:
                value = str(UUID(value))
            except ValueError:
                return False
        if not _owns(await conn.fetchrow(sql, value), tenant, project, session_id):
            return False
    if tool == "pipeline_runner_submit":
        return await _owned_runner_links(conn, args, tenant, project, session_id)
    if tool == "canonical_document_register":
        key = args.get("document_key")
        if not isinstance(key, str) or not key:
            return False
        head = await conn.fetchrow(_DOCUMENT_TARGET, tenant, project, key)
        if head and not _owns(head, tenant, project, session_id):
            return False
        # 검사 이후 다른 세션이 같은 키에 새 판본을 등록하면 기존 세대 검사가 거부한다.
        generation = head["generation"] if head else 0
        if args.get("expected_generation") not in (None, generation):
            return False
        args["expected_generation"] = generation
    return True


async def _category(conn, tenant: UUID, tool: str, args: dict) -> str | None:
    """자동승인 카드와 같은 분류 규칙을 사용하고 도구별로 허용할 범주를 고정한다."""
    from app.services import next_step_proposals as proposals
    from app.services.approval_card_execution import push_only_instruction

    inputs = {k: v for k, v in args.items() if k not in {"session_id", "tenant_id"}}
    if tool not in policy.OPT_IN_TOOLS:
        inputs.pop("project", None)
    step = {"tool": tool, "tool_input": inputs, "detail": inputs.get("instruction", "")}
    _, reason = proposals.approval_class(step)
    scope = proposals._card_policy_metadata({**step, "reason": reason})
    if tool == "pipeline_runner_approve":
        if not await proposals._runner_approval_is_push_only(conn, str(tenant), inputs["job_id"]):
            return None
        scope["runner_approval"] = {"job_id": inputs["job_id"], "push_only": True}
    if tool == "pipeline_runner_submit" and not push_only_instruction(inputs.get("instruction", "")):
        return None
    category = _CHANGE_CATEGORIES[tool]
    card = {"tier": "approve", "risk_level": "high" if category == policy.GOAL_STATE_CATEGORY else "medium",
            "action_type": "next_step", "gate_source": "next_step", "approval_scope": scope}
    return category if policy._card_categories(card) == (category,) else None


# PostgreSQL이 동일 행의 동시 UPDATE를 직렬화하고 WHERE 조건을 다시 평가한다.
_LEASE = """
 WHERE id = $1::uuid AND session_id = $2::uuid AND owner_instance = $3::text
   AND owner_epoch = $4::bigint AND status IN ('running', 'retrying')
   AND lease_expires_at > clock_timestamp()
"""
_CLAIM = """
UPDATE chat_turn_executions
   SET interruption_diagnostics = COALESCE(interruption_diagnostics, '{}'::jsonb)
           || jsonb_build_object('patrol_mutation', $5::text)
""" + _LEASE + """
   AND NOT COALESCE(interruption_diagnostics ? 'patrol_mutation', false)
RETURNING id
"""
_BOOKKEEPING_CLAIM = """
UPDATE chat_turn_executions
   SET interruption_diagnostics = COALESCE(interruption_diagnostics, '{}'::jsonb)
           || jsonb_build_object('patrol_bookkeeping',
                  COALESCE((interruption_diagnostics->>'patrol_bookkeeping')::int, 0) + 1)
""" + _LEASE + """
   AND COALESCE((interruption_diagnostics->>'patrol_bookkeeping')::int, 0) < $5::int
RETURNING id
"""
_LIVE_OWNER = "SELECT 1 FROM chat_turn_executions" + _LEASE


_REMAINING_LEASE = (
    "SELECT EXTRACT(EPOCH FROM lease_expires_at - clock_timestamp())::float8"
    " FROM chat_turn_executions" + _LEASE + " FOR SHARE NOWAIT"
)


async def _confirm_write(request: RequestLifetime, session_id: str) -> bool:
    """Fence the relay confirmation against takeover without claiming another slot."""
    from app.services import chat_service

    lease = (chat_service._current_execution_id.get(), session_id,
             chat_service._EXECUTION_OWNER_INSTANCE, chat_service._current_execution_owner_epoch.get())
    # Check after releasing the policy connection, before borrowing another.
    if not request.active() or not await request.confirm() or not request.active():
        return False
    async with AsyncExitStack() as resources:
        conn = await resources.enter_async_context(db_pool.get_pool().acquire())
        # Takeover must not race the last confirmation. Fail on lock contention
        # and limit the time a relay can hold up heartbeat or ownership changes.
        async with asyncio.timeout(1.0):
            await resources.enter_async_context(conn.transaction())
            checked = time.monotonic()
            remaining = await conn.fetchval(_REMAINING_LEASE, *lease)
            if remaining is None or remaining <= 0 or not request.active():
                return False
            if not await request.confirm() or not request.active() or time.monotonic() >= checked + remaining:
                return False
            # No suspending release between confirmation and handler entry.
            # On any earlier failure the stack unwinds here, before returning.
            request.release_on_dispatch(resources.pop_all())
            return True


async def _claim(conn, session_id: str, tool: str) -> str | None:
    from app.services import chat_service

    execution_id = chat_service._current_execution_id.get()
    instance = chat_service._EXECUTION_OWNER_INSTANCE
    epoch = chat_service._current_execution_owner_epoch.get()
    if not execution_id or not instance or type(epoch) is not int or epoch < 1:
        return "patrol_owner_lost"
    request = _request.get()
    if request and not request.active():
        return "patrol_owner_lost"
    lease = (execution_id, session_id, instance, epoch)
    record = tool in RECORD_TOOLS
    sql = _BOOKKEEPING_CLAIM if record else _CLAIM
    if await conn.fetchval(sql, *lease, _RECORD_LIMIT if record else tool) is not None:
        # 대기 중 요청이 끝났거나 실행 소유자가 바뀌면 슬롯을 재사용하지 않는다.
        if request and (not request.active() or not await conn.fetchval(_LIVE_OWNER, *lease)):
            return "patrol_owner_lost"
        return None
    if not await conn.fetchval(_LIVE_OWNER, *lease):
        return "patrol_owner_lost"
    return "patrol_bookkeeping_limit" if record else "patrol_change_limit"


# Match stuck_work_patrol._message_keys against the execution's own server message.
# Never infer authority from a historic job elsewhere in the same workspace.
_SCOPE_WORK = """
SELECT tenant_id, project, session_id FROM (
    SELECT j.tenant_id, j.project, j.chat_session_id AS session_id,
           'runner_job:' || j.job_id AS ref
      FROM pipeline_jobs j
     WHERE j.tenant_id = $1::uuid AND j.project = 'AADS' AND j.chat_session_id = $2::text
       AND j.status = 'error'
    UNION ALL
    SELECT r.tenant_id, r.project_key, r.source_session_id::text, 'document:' || r.id::text
      FROM project_document_revisions r JOIN project_document_heads h
        ON h.id = r.head_id AND h.latest_revision_id = r.id
       AND h.tenant_id = r.tenant_id AND h.project_key = r.project_key
     WHERE r.tenant_id = $1::uuid AND r.project_key = 'AADS' AND r.source_session_id::text = $2::text
       AND h.approved_revision_id IS DISTINCT FROM r.id
) work
WHERE encode(sha256(convert_to('stuck_work_patrol:' || tenant_id::text || ':' || ref, 'UTF8')), 'hex')
      = ANY($3::text[])
LIMIT 1
"""
_HANDOVER_TARGET = """
SELECT tenant_id, project_key AS project, source_session_id::text AS session_id, revision
  FROM project_handover_entries
 WHERE tenant_id = $1::uuid AND project_key = 'AADS' AND entry_key = $2
"""


async def _scope_work_owned(conn, turn: PatrolTurn, tenant: UUID) -> bool:
    from app.services import chat_service

    execution = chat_service._current_execution_id.get()
    row = await conn.fetchrow(_TURN, execution) if execution else None
    if (not row or row["intent"] != "system_trigger" or row["session_id"] != turn.session_id
            or parse_notice(row["content"]) != turn.notice
            or hashlib.sha256(row["content"].encode()).digest() != turn.message_digest):
        return False
    # Only the trailing server-generated evidence pairs count, never text in a title.
    lines = row["content"].splitlines()
    keys = []
    while len(lines) >= 2 and re.fullmatch(r"근거 지문 [0-9a-f]{64}", lines[-1]) and _EVIDENCE.fullmatch(lines[-2]):
        keys.append(lines[-2][-64:])
        del lines[-2:]
    if not keys:
        return False
    work = await conn.fetchrow(_SCOPE_WORK, tenant, turn.session_id, keys)
    return _owns(work, tenant, "AADS", turn.session_id)


async def _handover_owned(conn, args: dict, tenant: UUID, session_id: str) -> bool:
    from app.services.handover_store import make_entry_key

    key = str(args.get("entry_key") or "") or make_entry_key(
        str(args.get("title") or ""), source_path=str(args.get("source_path") or "") or None,
    )
    key = key.strip()[:200]
    if not key:
        return False
    head = await conn.fetchrow(_HANDOVER_TARGET, tenant, key)
    if head and not _owns(head, tenant, "AADS", session_id):
        return False
    revision = head["revision"] if head else 0
    if args.get("expected_revision") not in (None, revision):
        return False
    args.update(entry_key=key, expected_revision=revision)
    return True


async def _decide(conn, turn: PatrolTurn, tool: str, args: dict) -> str | None:
    from app.services import tool_executor

    session_id = turn.session_id
    session = await conn.fetchrow(_SESSION_SCOPE, session_id)
    if not session or session["disabled"]:
        return "patrol_session_off"
    tenant, project = session["tenant_id"], session["project_key"]
    if not tenant or not project:
        return "patrol_target_not_owned"
    if any(value and str(value) != session_id for value in (
        args.get("session_id"), tool_executor.current_chat_session_id.get(), os.getenv("AADS_SESSION_ID"),
    )):
        return "patrol_target_not_owned"
    if any(value and str(value) != str(tenant) for value in (
        args.get("tenant_id"), tool_executor.current_tenant_id.get(),
    )):
        return "patrol_target_not_owned"
    args.update(session_id=session_id, tenant_id=str(tenant))
    if tool in READ_ONLY_TOOLS:
        return None

    cross_scope = project == "CEO" and (
        (tool in {"canonical_document_register", "pipeline_runner_submit", "handover_write"}
         and args.get("project") == "AADS")
        or (tool == "pipeline_runner_approve" and args.get("project") in (None, "AADS")
            and turn.notice.projects == {"AADS"})
    )
    if cross_scope:
        if not turn.notice.act:
            return "patrol_report_only"
        if "AADS" not in turn.notice.projects or not await _scope_work_owned(conn, turn, tenant):
            return "patrol_target_not_owned"
        project = "AADS"

    if tool == "handover_write":
        metadata = args.get("metadata") or {}
        if not isinstance(metadata, dict) or {"policy_broadcast", "policy_targets"} & metadata.keys():
            return "patrol_policy_broadcast"
        from app.services.handover_store import normalize_project_key

        if args.get("project") != project or normalize_project_key(project) != project:
            return "patrol_target_not_owned"
    elif tool in CHANGE_TOOLS:
        if not turn.notice.act:
            return "patrol_report_only"
        if project not in turn.notice.projects:
            return "patrol_target_not_owned"
        if tool in policy.OPT_IN_TOOLS and not args.get("project"):
            return "patrol_target_not_owned"
    elif tool != "todo_write":
        return "patrol_tool_not_allowed"
    if not await _owned_targets(conn, tool, args, tenant, project, session_id):
        return "patrol_target_not_owned"
    if "project" in args and args["project"] != project:
        return "patrol_target_not_owned"
    if cross_scope and tool == "handover_write" and not await _handover_owned(conn, args, tenant, session_id):
        return "patrol_target_not_owned"
    if tool in CHANGE_TOOLS or cross_scope:
        key = (tenant, UUID(session_id))
        allowed = (await policy.read_active_policies(conn, [key])).get(key)
        if not allowed:
            return "patrol_policy_inactive"
        if tool in CHANGE_TOOLS and await _category(conn, tenant, tool, args) not in allowed:
            return "patrol_category_not_allowed"
    # Without an explicit transaction, the pending UPDATE can auto-commit
    # after caller cancellation if a row unlock beats asyncpg's cancel packet.
    async with conn.transaction() if _request.get() is not None else nullcontext():
        return await _claim(conn, session_id, tool)


async def authorize(turn: PatrolTurn, tool: str, args: dict) -> str | None:
    """핸들러 바로 앞에서 현재 세션·정책·대상과 실행 소유권을 확인한다."""
    try:
        if not await get_flag(FLAG, default=False):
            return blocked(tool, "patrol_flag_off")
        async with db_pool.get_pool().acquire() as conn:
            reason = await _decide(conn, turn, tool, args)
        # Return the policy connection before the bounded write confirmation.
        request = _request.get()
        if not reason and request and tool not in READ_ONLY_TOOLS and not await _confirm_write(request, turn.session_id):
            reason = "patrol_owner_lost"
    except Exception as exc:  # noqa: BLE001 — DB·정책 확인 실패는 모두 실행 금지
        logger.warning("patrol_guard_failed", tool=tool, error=type(exc).__name__)
        reason = "patrol_guard_error"
    return blocked(tool, reason) if reason else None
