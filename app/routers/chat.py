"""
AADS-170: CEO Chat-First 시스템 — 채팅 라우터
/api/v1/chat/ 하위 엔드포인트.
기존 /api/v1/chat (app/api/chat.py) 와 충돌 없음 — prefix 다름.
"""
from __future__ import annotations

import json
import re
import time
import asyncio
import structlog
from datetime import datetime, timedelta as _dt_timedelta, timezone as _dt_timezone
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID
import uuid

from fastapi import (
    APIRouter,
    Depends,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse, Response
from pydantic import BaseModel, Field, ValidationError, field_validator

from app.core.interrupt_queue import is_streaming, push_interrupt, set_streaming
from app.auth import TenantRole, require_tenant_role
from app.models.chat import (
    ApproveDiffOut,
    ApproveDiffRequest,
    ArtifactExportRequest,
    ArtifactOut,
    ArtifactUpdate,
    BranchCreateRequest,
    ClientEnv,
    coerce_client_env,
    ChatTodoBulkActionOut,
    ChatTodoBulkActionRequest,
    ChatTodoCreateRequest,
    ChatChangesV2Out,
    ChatCommandOut,
    ChatCommandRecoveryOut,
    ChatCommandRequest,
    ChatGenerationOut,
    ChatProjectionRepairOut,
    ChatProjectionRepairRequest,
    ChatProtocolCapabilitiesOut,
    ChatSessionViewV2Out,
    ChatStreamSnapshotOut,
    DriveFileOut,
    ExecutionOut,
    ChatTodoItemOut,
    ChatTodoListItemOut,
    ChatTodoUpdateRequest,
    MessageOut,
    MessageUpdateRequest,
    ResearchOut,
    SessionCreate,
    SessionEffortOut,
    SessionEffortUpdate,
    SessionAttentionAckOut,
    SessionAttentionSummaryOut,
    SessionOut,
    StreamingStatusOut,
    SessionUpdate,
    TemplateCreate,
    TemplateOut,
    WorkspaceCreate,
    WorkspaceOut,
    WorkspaceUpdate,
)
from app.services import chat_service as svc
from app.services import chat_interrupt_lifecycle as _ilc
from app.services.approval_delegation import DelegationMutationIn
from app.services.client_env import client_env_json, normalize_client_env
from app.services.session_auto_approve_bulk import BulkAutoApprovePoliciesIn

router = APIRouter()
logger = structlog.get_logger(__name__)
_CHAT_MESSAGES_HAS_EDITED_AT: Optional[bool] = None
TenantContext = dict[str, Any]
require_tenant_viewer = require_tenant_role(TenantRole.VIEWER)
require_tenant_member = require_tenant_role(TenantRole.MEMBER)
require_tenant_admin = require_tenant_role(TenantRole.ADMIN)


def _chat_contract_version(request: Optional[Request], requested: Optional[str | int] = None) -> int:
    """Negotiate chat protocol without changing the unversioned v1 default."""
    from app.services.chat_protocol import ChatProtocolError, negotiate_contract_version

    header_value = None
    if request is not None:
        header_value = (
            request.headers.get("X-Chat-Contract-Version")
            or request.headers.get("X-AADS-Chat-Contract-Version")
        )
    try:
        return negotiate_contract_version(requested, header_value)
    except ChatProtocolError as exc:
        raise HTTPException(
            status_code=406,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


def _chat_resume_cursor(
    *,
    contract_version: int,
    last_applied_event_id: Optional[str],
    last_event_id: Optional[str],
    request: Optional[Request],
) -> str:
    """Resolve the client-applied cursor and reject ambiguous v2 reconnects."""
    from app.services.chat_protocol import ChatProtocolError, resolve_resume_cursor

    header_last_event_id = request.headers.get("Last-Event-ID") if request else None
    try:
        return resolve_resume_cursor(
            contract_version=contract_version,
            last_applied_event_id=last_applied_event_id,
            legacy_last_event_id=last_event_id,
            header_last_event_id=header_last_event_id,
        )
    except ChatProtocolError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


def _chat_stream_headers(contract_version: int, **headers: str) -> dict[str, str]:
    if contract_version == 2:
        headers.update({
            "X-Chat-Contract-Version": "2",
            "X-Chat-Event-Schema-Version": "2",
            "X-Chat-Resume-Cursor": "last_applied_event_id",
        })
    return headers


def _tenant_id(context: TenantContext) -> str:
    return str(context["tenant"]["id"])


def _user_id(context: TenantContext) -> str:
    return str(context["user"]["user_id"])


def _NOT_FOUND(name: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"{name} not found")


_CODEX_RECONNECT_NOTICE_RE = re.compile(
    r"^\s*⚠️\s*_GPT-[^_\n]+\(Codex CLI\)\s+연결이\s+일시\s+중단되어\s+"
    r"\d+초\s+후\s+동일\s+모델로\s+다시\s+이어갑니다\s+\(\d+/\d+\)\._\s*",
    re.MULTILINE,
)


def _strip_codex_reconnect_notice(content: str) -> str:
    """Codex transport notices are UI/system noise, not user intent."""
    return _CODEX_RECONNECT_NOTICE_RE.sub("", content or "").strip()


async def _chat_messages_has_edited_at(conn) -> bool:
    global _CHAT_MESSAGES_HAS_EDITED_AT
    if _CHAT_MESSAGES_HAS_EDITED_AT is None:
        _CHAT_MESSAGES_HAS_EDITED_AT = bool(await conn.fetchval(
            """
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'chat_messages'
              AND column_name = 'edited_at'
            LIMIT 1
            """
        ))
    return _CHAT_MESSAGES_HAS_EDITED_AT


def _encode_revision(count: Optional[int], changed_at) -> str:
    count_value = int(count or 0)
    if not changed_at:
        return f"{count_value}:0"
    return f"{count_value}:{int(changed_at.timestamp() * 1_000_000)}"


async def _get_streaming_status_revisions(session_id: UUID, conn) -> dict:
    has_edited_at = await _chat_messages_has_edited_at(conn)
    message_changed_expr = (
        "GREATEST(m.created_at, COALESCE(m.edited_at, m.created_at))"
        if has_edited_at else
        "m.created_at"
    )
    visible_message_filter = (
        "AND COALESCE(m.is_hidden, FALSE) = FALSE "
        "AND m.intent IS DISTINCT FROM '_deleted_duplicate' "
        f"{svc._AUTO_MESSAGE_EXCLUDE_FILTER}"
    )
    runner_progress_predicate = svc._runner_progress_intent_list_sql("m")
    row = await conn.fetchrow(
        f"""
        SELECT
            msg.message_count,
            msg.message_changed_at,
            ph.placeholder_count,
            ph.placeholder_changed_at,
            art.artifact_count,
            art.artifact_changed_at,
            last_msg.last_message_id
        FROM (
            SELECT
                COUNT(*)::bigint AS message_count,
                MAX({message_changed_expr}) AS message_changed_at
            FROM chat_messages m
            WHERE m.session_id = $1
              AND m.intent IS DISTINCT FROM 'streaming_placeholder'
              -- 러너 진행도 세어야 화면이 갱신을 알아챈다. 이것을 빼 두면
              -- 조회 필터만 열어 봐야 클라이언트가 다시 가져올 이유가 없어,
              -- 진행 중에는 여전히 조용하다(2026-09-17).
              AND ({runner_progress_predicate} OR (TRUE {visible_message_filter}))
        ) AS msg
        CROSS JOIN (
            SELECT
                COUNT(*)::bigint AS placeholder_count,
                MAX({message_changed_expr}) AS placeholder_changed_at
            FROM chat_messages m
            WHERE m.session_id = $1
              AND m.intent = 'streaming_placeholder'
        ) AS ph
        CROSS JOIN (
            SELECT
                COUNT(*)::bigint AS artifact_count,
                MAX(a.updated_at) AS artifact_changed_at
            FROM chat_artifacts a
            WHERE a.session_id = $1
        ) AS art
        LEFT JOIN LATERAL (
            SELECT m.id::text AS last_message_id
            FROM chat_messages m
            WHERE m.session_id = $1
              AND m.intent IS DISTINCT FROM 'streaming_placeholder'
              {visible_message_filter}
            ORDER BY m.created_at DESC
            LIMIT 1
        ) AS last_msg ON TRUE
        """,
        session_id,
    )
    return {
        "last_message_id": row["last_message_id"] if row else None,
        "message_revision": _encode_revision(
            row["message_count"] if row else 0,
            row["message_changed_at"] if row else None,
        ),
        "placeholder_revision": _encode_revision(
            row["placeholder_count"] if row else 0,
            row["placeholder_changed_at"] if row else None,
        ),
        "artifact_revision": _encode_revision(
            row["artifact_count"] if row else 0,
            row["artifact_changed_at"] if row else None,
        ),
    }


async def _finalize_streaming_status(session_id: UUID, result: Optional[dict], conn=None) -> dict:
    payload = dict(result or {"is_streaming": False})
    # Clients read the protocol advertisement from the status they already poll;
    # gates are environment-only reads, so this adds no I/O to the hot path.
    from app.services.chat_protocol import advertised_chat_capabilities

    payload.setdefault("capabilities", advertised_chat_capabilities())
    if not payload.get("stream_status"):
        if payload.get("just_completed"):
            status_name = "completed" if payload.get("final_message_ready") else "finalizing"
        elif payload.get("is_streaming"):
            status_name = "tool_running" if int(payload.get("tool_count") or 0) > 0 else "generating"
        else:
            status_name = "completed"
        payload.update(svc.stream_status_payload(status_name))
    try:
        if conn is None:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as finalize_conn:
                payload.update(await _get_streaming_status_revisions(session_id, finalize_conn))
        else:
            payload.update(await _get_streaming_status_revisions(session_id, conn))
    except Exception as e:
        logger.debug("streaming-status revision 조회 실패", error=str(e), session_id=str(session_id))
        payload.setdefault("last_message_id", None)
        payload.setdefault("message_revision", None)
        payload.setdefault("placeholder_revision", None)
        payload.setdefault("artifact_revision", None)
    try:
        if conn is None:
            from app.core.db_pool import get_pool
            async with get_pool().acquire() as intr_conn:
                payload["interrupts"] = await _ilc.fetch_snapshot(intr_conn, session_id)
        else:
            payload["interrupts"] = await _ilc.fetch_snapshot(conn, session_id)
    except Exception as e:
        logger.debug("streaming-status interrupts 조회 실패", error=str(e), session_id=str(session_id))
        payload.setdefault("interrupts", [])
    return payload


async def _ensure_running_placeholder_anchor(
    conn,
    session_id: UUID,
    execution_id: str,
    *,
    partial_content: str = "",
    tools_called: Any = None,
    last_event_id: Optional[str] = None,
) -> Optional[dict]:
    """Repair the visible assistant bubble for a live execution."""
    execution_uuid = UUID(execution_id)
    existing = await conn.fetchrow(
        """
        SELECT id, content, tools_called, intent
        FROM chat_messages
        WHERE execution_id = $1
          AND role = 'assistant'
        ORDER BY created_at DESC
        LIMIT 1
        """,
        execution_uuid,
    )
    clean_partial = svc._strip_streaming_progress_markers(partial_content or "").strip()
    if existing:
        existing_intent = str(existing["intent"] or "")
        existing_content = str(existing["content"] or "").strip()
        if existing_intent != "streaming_placeholder":
            resumable_intents = {
                "interrupted_partial",
                "interruption_notice",
                "continued",
                "_archived_partial",
            }
            if existing_intent not in resumable_intents:
                return {
                    "id": existing["id"],
                    "content": existing["content"],
                    "tools_called": existing["tools_called"],
                    "is_new": False,
                }
            display_content = (
                clean_partial + "\n\n⏳ _생성 중... (표시 버블 복구됨)_"
                if clean_partial
                else "⏳ _AI가 응답을 생성 중입니다... (표시 버블 복구됨)_"
            )
            repaired = await conn.fetchrow(
                """
                UPDATE chat_messages
                SET content = $2,
                    intent = 'streaming_placeholder',
                    model_used = 'streaming',
                    tools_called = $3::jsonb,
                    is_hidden = FALSE,
                    edited_at = NOW()
                WHERE id = $1
                  AND role = 'assistant'
                  AND intent IN (
                    'interrupted_partial',
                    'interruption_notice',
                    'continued',
                    '_archived_partial'
                  )
                RETURNING id, content, tools_called, FALSE AS is_new
                """,
                existing["id"],
                display_content,
                json.dumps(svc.normalize_tool_events(tools_called)),
            )
            return repaired or {
                "id": existing["id"],
                "content": existing["content"],
                "tools_called": existing["tools_called"],
                "is_new": False,
            }
        if clean_partial and len(clean_partial) > len(existing_content):
            updated = await conn.fetchrow(
                """
                UPDATE chat_messages
                SET content = $2,
                    tools_called = $3::jsonb,
                    edited_at = NOW()
                WHERE id = $1
                  AND intent = 'streaming_placeholder'
                RETURNING id, content, tools_called, FALSE AS is_new
                """,
                existing["id"],
                clean_partial,
                json.dumps(svc.normalize_tool_events(tools_called)),
            )
            return updated or existing
        return {
            "id": existing["id"],
            "content": existing["content"],
            "tools_called": existing["tools_called"],
            "is_new": False,
        }

    if clean_partial:
        display_content = clean_partial + "\n\n⏳ _생성 중... (표시 버블 복구됨)_"
    else:
        display_content = "⏳ _AI가 응답을 생성 중입니다... (표시 버블 복구됨)_"
    tools_json = json.dumps(svc.normalize_tool_events(tools_called))
    restored = await conn.fetchrow(
        """
        INSERT INTO chat_messages (
            session_id, execution_id, role, content,
            intent, model_used, tools_called,
            created_at, edited_at
        )
        SELECT $1, $2, 'assistant', $3,
               'streaming_placeholder', 'streaming', $4::jsonb,
               NOW(), NOW()
        WHERE EXISTS (
            SELECT 1
            FROM chat_turn_executions
            WHERE id = $2
              AND status IN ('running', 'retrying')
              AND completed_at IS NULL
        )
        ON CONFLICT (session_id)
          WHERE intent = 'streaming_placeholder'
        DO UPDATE
        SET execution_id = EXCLUDED.execution_id,
            role = 'assistant',
            content = CASE
                WHEN LENGTH(COALESCE(EXCLUDED.content, '')) > LENGTH(COALESCE(chat_messages.content, ''))
                THEN EXCLUDED.content
                ELSE chat_messages.content
            END,
            model_used = 'streaming',
            tools_called = EXCLUDED.tools_called,
            is_hidden = FALSE,
            edited_at = NOW()
        WHERE chat_messages.role = 'assistant'
        RETURNING id, content, tools_called, (xmax = 0) AS is_new
        """,
        session_id,
        execution_uuid,
        display_content,
        tools_json,
    )
    if not restored:
        restored = await conn.fetchrow(
            """
            SELECT id, content, tools_called, FALSE AS is_new
            FROM chat_messages
            WHERE execution_id = $1
              AND role = 'assistant'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            execution_uuid,
        )
        if not restored:
            return None
    await conn.execute(
        """
        WITH upd_exec AS (
            UPDATE chat_turn_executions te
            SET assistant_message_id = CASE
                    WHEN te.assistant_message_id IS NULL
                      OR NOT EXISTS (
                          SELECT 1
                          FROM chat_messages m
                          WHERE m.id = te.assistant_message_id
                      )
                    THEN $2
                    ELSE te.assistant_message_id
                END,
                last_event_id = COALESCE($3, te.last_event_id),
                updated_at = NOW()
            WHERE te.id = $1
              AND te.status IN ('running', 'retrying')
              AND te.completed_at IS NULL
            RETURNING te.id
        )
        UPDATE chat_sessions
        SET current_execution_id = $1,
            message_count = CASE WHEN $4 THEN message_count + 1 ELSE message_count END,
            updated_at = NOW()
        WHERE id = $5
          AND EXISTS (SELECT 1 FROM upd_exec)
        """,
        execution_uuid,
        restored["id"],
        last_event_id,
        bool(restored["is_new"]),
        session_id,
    )
    logger.warning(
        "streaming_status_repaired_missing_placeholder session=%s execution=%s placeholder=%s is_new=%s",
        str(session_id)[:8],
        execution_id[:8],
        str(restored["id"])[:8],
        bool(restored["is_new"]),
    )
    return restored


def _extract_tool_progress(tools_called: Any) -> tuple[int, str]:
    """Return tool progress from persisted tool events."""
    try:
        tool_uses = [
            t for t in svc.normalize_tool_events(tools_called)
            if t.get("type") == "tool_use"
        ]
        last_tool = tool_uses[-1].get("tool_name", "") if tool_uses else ""
        return len(tool_uses), last_tool
    except Exception:
        return 0, ""


def _has_live_streaming_runtime(session_id: UUID | str, cached_status: Optional[dict] = None) -> bool:
    """Check whether a session still has an in-process producer on this server."""
    sid = str(session_id)
    _task = getattr(svc, "_active_bg_tasks", {}).get(sid)
    if _task is not None and not _task.done():
        return True
    # Stale in-memory status/interrupt flags can outlive the producer task.
    # Only a live task proves runtime liveness; DB freshness keeps grace periods.
    return False


async def _schedule_recovery_auto_resume(
    conn,
    session_id: UUID,
    execution_id: UUID,
    assistant_message_id: Optional[UUID],
    partial_content: str,
    *,
    preserve_retry_count: bool = False,  # 정보용: 예산 청구는 모델 호출 시점에서만 한다
    retry_limit: int = 0,
) -> bool:
    """Turn a recovered stale chat execution back into a retrying stream.

    Recovery endpoints previously surfaced partial content and terminalized the
    execution. For chat UX, a recoverable stale stream should keep answering
    automatically when we still have the original user message and retry budget.
    """
    if retry_limit <= 0:
        retry_limit = svc._EXECUTION_RESUME_MAX_ATTEMPTS
    if not svc._is_local_active_api_slot():
        return False
    existing_task = svc._active_bg_tasks.get(str(session_id))
    if existing_task and not existing_task.done():
        return False
    try:
        if await svc._execution_has_newer_user_message(conn, str(session_id), str(execution_id)):
            return False
        row = await conn.fetchrow(
            """
            SELECT te.retry_count,
                   te.requested_model,
                   COALESCE(um.content, '') AS last_user_msg,
                   w.name AS workspace_name
            FROM chat_turn_executions te
            JOIN chat_sessions s ON s.id = te.session_id
            JOIN chat_workspaces w ON w.id = s.workspace_id
            LEFT JOIN chat_messages um ON um.id = te.user_message_id
            WHERE te.id = $1
              AND te.session_id = $2
            """,
            execution_id,
            session_id,
        )
        if not row:
            return False
        if (row["retry_count"] or 0) >= retry_limit:
            logger.warning(
                "recovery_auto_resume_skip_hard_cap session=%s execution=%s retry_count=%s",
                str(session_id)[:8],
                str(execution_id)[:8],
                row["retry_count"],
            )
            return False
        if not (row["last_user_msg"] or "").strip():
            logger.warning(
                "recovery_auto_resume_skip_no_user session=%s execution=%s",
                str(session_id)[:8],
                str(execution_id)[:8],
            )
            return False

        owner_epoch = await svc._claim_execution_lease(
            conn, execution_id, status="retrying", error_message="recovery_auto_retry_scheduled",
        )
        if owner_epoch is None:
            return False
        await svc._archive_competing_stream_placeholder(conn, session_id, execution_id)
        clean_partial = svc._strip_streaming_progress_markers(partial_content or "")
        clean_partial = re.sub(
            r"\n\n_\(응답이 중단되어 여기까지 보존되었습니다\.\)_\s*$",
            "",
            clean_partial,
            flags=re.DOTALL,
        ).strip()
        placeholder_id = assistant_message_id
        if placeholder_id:
            await conn.execute(
                """
                UPDATE chat_messages
                SET content = $2,
                    intent = 'streaming_placeholder',
                    model_used = 'streaming',
                    edited_at = NOW()
                WHERE id = $1
                """,
                placeholder_id,
                (
                    clean_partial
                    + "\n\n⏳ _생성 중... (자동 이어쓰기 재시도 중)_"
                    if clean_partial
                    else "⏳ _AI가 응답을 다시 생성 중입니다..._"
                ),
            )
        else:
            placeholder_id = await conn.fetchval(
                """
                INSERT INTO chat_messages (
                    session_id, execution_id, role, content,
                    intent, model_used, tools_called
                )
                VALUES ($1, $2, 'assistant', $3, 'streaming_placeholder', 'streaming', '[]'::jsonb)
                RETURNING id
                """,
                session_id,
                execution_id,
                (
                    clean_partial
                    + "\n\n⏳ _생성 중... (자동 이어쓰기 재시도 중)_"
                    if clean_partial
                    else "⏳ _AI가 응답을 다시 생성 중입니다..._"
                ),
            )

        # 재개 예산(retry_count)은 '실제 모델 호출' 하나만 청구한다.
        # 예전에는 여기서도 +1 하고 _claim_resume_model_attempt 에서 또 +1 해서
        # 재개 1회가 예산 2칸을 먹었다. 상한이 5이므로 실질 재개 가능 횟수는
        # 2.5회였고, 배포 컷오버처럼 연속으로 끊기면 45초 만에 한도가 소진돼
        # "완료 전 중단"으로 영구 종료됐다(2026-09-12 8bf0405a 실측).
        # 청구는 _claim_resume_model_attempt 한 곳에서만 한다. 여기서는
        # status='interrupted' CAS 와 retry_count < limit 가드로만 막는다.
        claimed = await conn.fetchval(
            """
            UPDATE chat_turn_executions
            SET status = 'retrying',
                assistant_message_id = $2,
                completed_at = NULL,
                error_message = 'recovery_auto_retry_scheduled',
                updated_at = NOW()
            WHERE id = $1
              AND session_id = $3
              AND status = 'retrying'
              AND retry_count < $4
              AND owner_instance = $5
              AND owner_epoch = $6
            RETURNING id
            """,
            execution_id,
            placeholder_id,
            session_id,
            retry_limit,
            svc._EXECUTION_OWNER_INSTANCE,
            owner_epoch,
        )
        if not claimed:
            return False

        await conn.execute(
            """
            UPDATE chat_sessions
            SET current_execution_id = $2,
                updated_at = NOW()
            WHERE id = $1
            """,
            session_id,
            execution_id,
        )

        task = asyncio.create_task(
            svc._resume_single_stream(
                str(session_id),
                placeholder_id,
                clean_partial,
                row["last_user_msg"] or "",
                row["workspace_name"] or "CEO",
                execution_id=str(execution_id),
                requested_model=row["requested_model"],
                owner_epoch=owner_epoch,
                recovery_reason="recovery_auto_retry_scheduled",
            )
        )
        svc._active_bg_tasks[str(session_id)] = task

        def _on_recovery_resume_done(_task, _sid=str(session_id), _eid=str(execution_id)):
            if _task.cancelled():
                logger.warning(
                    "recovery_auto_resume_cancelled session=%s execution=%s",
                    _sid[:8],
                    _eid[:8],
                )
                return
            exc = _task.exception()
            if exc:
                logger.error(
                    "recovery_auto_resume_error session=%s execution=%s error=%s",
                    _sid[:8],
                    _eid[:8],
                    exc,
                )

        task.add_done_callback(_on_recovery_resume_done)
        logger.info(
            "recovery_auto_resume_scheduled session=%s execution=%s partial_len=%s hard_stale=%s",
            str(session_id)[:8],
            str(execution_id)[:8],
            len(clean_partial),
            preserve_retry_count,
        )
        return True
    except Exception as exc:
        logger.warning(
            "recovery_auto_resume_schedule_failed session=%s execution=%s error=%s",
            str(session_id)[:8],
            str(execution_id)[:8],
            exc,
        )
        return False


async def _settle_stale_execution_for_recovery(
    conn,
    session_id: UUID,
    execution_row: Any,
    *,
    has_live_runtime: bool = False,
) -> Optional[dict]:
    """Terminalize dead running executions so recovery APIs stop hiding final content."""
    if not execution_row or execution_row["status"] not in ("running", "retrying"):
        return None
    # A remote producer is invisible to this process's task map. A live lease
    # takes precedence over elapsed time (including the started-at hard cutoff).
    if has_live_runtime or execution_row.get("lease_valid"):
        return None

    _partial = execution_row["partial_content"] or ""
    _tc, _lt = _extract_tool_progress(execution_row["tools_called"])
    _clean_partial = svc._strip_streaming_progress_markers(_partial)
    _first_response_grace = int(getattr(svc, "_FIRST_RESPONSE_TIMEOUT_SEC", 120)) + 30
    _recovery_grace = 120 if _tc > 0 else 60
    _no_db_progress = (
        not svc._has_meaningful_partial_content(_clean_partial)
        and not execution_row["last_event_id"]
        and _tc == 0
    )
    _stale_empty_execution = (
        _no_db_progress
        and int(execution_row["updated_age_seconds"] or 0) >= _first_response_grace
    )
    _stale_empty_no_runtime = (
        _no_db_progress
        and not has_live_runtime
        and int(execution_row["updated_age_seconds"] or 0) >= 90
    )
    _stale_progressed_execution = (
        not has_live_runtime
        and int(execution_row["updated_age_seconds"] or 0) >= _recovery_grace
        and (
            svc._has_meaningful_partial_content(_clean_partial)
            or bool(execution_row["last_event_id"])
            or _tc > 0
        )
    )
    _started_age = int(execution_row.get("started_age_seconds") or 0)
    _updated_age = int(execution_row.get("updated_age_seconds") or 0)
    _has_tool_activity = _tc > 0 or bool(execution_row.get("last_event_id"))
    _hard_cutoff_sec = 900 if _has_tool_activity else 300
    _hard_stale_by_started_at = (
        not has_live_runtime
        and _started_age >= _hard_cutoff_sec
    )
    if execution_row["updated_recently"] and not (
        _stale_empty_execution or _stale_progressed_execution or _stale_empty_no_runtime
        or _hard_stale_by_started_at
    ):
        return None

    _execution_uuid = UUID(execution_row["execution_id"])
    _assistant_id = None
    if _clean_partial and svc._has_meaningful_partial_content(_clean_partial):
        _final_partial = (
            _clean_partial
            if "응답이 중단" in _clean_partial
            else _clean_partial + "\n\n_(응답이 중단되어 여기까지 보존되었습니다.)_"
        )
        _assistant_id = await conn.fetchval(
            """
            UPDATE chat_messages
            SET content = $2,
                intent = 'interrupted_partial',
                model_used = 'interrupted',
                edited_at = NOW()
            WHERE execution_id = $1
              AND intent = 'streaming_placeholder'
            RETURNING id
            """,
            _execution_uuid,
            _final_partial,
        )
    else:
        _deleted_placeholder_id = await conn.fetchval(
            """
            DELETE FROM chat_messages
            WHERE execution_id = $1
              AND intent = 'streaming_placeholder'
            RETURNING id
            """,
            _execution_uuid,
        )
        if _deleted_placeholder_id:
            await conn.execute(
                "UPDATE chat_sessions SET message_count = GREATEST(message_count - 1, 0), updated_at = NOW() WHERE id = $1",
                session_id,
            )

    await conn.execute(
        """
        UPDATE chat_turn_executions
        SET status = 'interrupted',
            assistant_message_id = CASE
                WHEN $2::uuid IS NULL THEN assistant_message_id
                ELSE $2::uuid
            END,
            completed_at = COALESCE(completed_at, NOW()),
            updated_at = NOW(),
            error_message = COALESCE(error_message, 'stale running execution settled by recovery endpoint')
        WHERE id = $1
          AND status IN ('running', 'retrying')
        """,
        _execution_uuid,
        _assistant_id,
    )
    await conn.execute(
        """
        UPDATE chat_sessions
        SET current_execution_id = NULL,
            updated_at = NOW()
        WHERE id = $1
          AND current_execution_id = $2
        """,
        session_id,
        _execution_uuid,
    )
    _auto_retry_scheduled = await _schedule_recovery_auto_resume(
        conn,
        session_id,
        _execution_uuid,
        _assistant_id,
        _clean_partial,
        preserve_retry_count=bool(_hard_stale_by_started_at),
        retry_limit=svc._EXECUTION_RESUME_MAX_ATTEMPTS,
    )
    return {
        "is_streaming": bool(_auto_retry_scheduled),
        "just_completed": False,
        "auto_retry_scheduled": bool(_auto_retry_scheduled),
        **svc.stream_status_payload(
            "recovering" if _auto_retry_scheduled else "needs_continuation",
            auto_resume_seconds=5 if _auto_retry_scheduled else None,
        ),
        "content_length": len(_clean_partial),
        "tool_count": _tc,
        "last_tool": _lt,
        "execution_id": execution_row["execution_id"],
        "last_event_id": execution_row["last_event_id"],
        "final_message_id": None,
        "final_message_ready": False,
    }


async def _settle_or_surface_orphan_placeholder(
    conn,
    session_id: UUID,
    placeholder_row: Any,
) -> Optional[dict]:
    """Make a DB-only placeholder visible when no producer can finish it."""
    if not placeholder_row:
        return None

    try:
        execution_id = placeholder_row["execution_id"]
    except Exception:
        execution_id = None
    if execution_id:
        completed_exec = await conn.fetchrow(
            """
            SELECT id::text AS execution_id,
                   last_event_id,
                   COALESCE(actual_model, requested_model) AS final_model
            FROM chat_turn_executions
            WHERE id = $1
              AND status = 'completed'
              AND completed_at IS NOT NULL
            """,
            UUID(str(execution_id)),
        )
        if completed_exec:
            updated = await conn.fetchrow(
                """
                UPDATE chat_messages
                SET intent = NULL,
                    model_used = COALESCE($2, NULLIF(model_used, 'streaming'), model_used),
                    content = regexp_replace(
                        regexp_replace(
                            content,
                            E'\\n\\n_\\((?:응답이 중단되어 여기까지 보존되었습니다|이전 응답은 중단 처리되었습니다\\. 최신 지시를 우선 처리합니다|이전 지시 응답은 여기까지 보존되고, 최신 지시를 이어서 처리합니다)\\.\\)_\\s*$',
                            ''
                        ),
                        E'\\n*⏳ _(?:생성 중|AI가 응답을 생성 중).*?_\\s*$',
                        ''
                    ),
                    edited_at = NOW()
                WHERE id = $1
                RETURNING id::text, content, tools_called, model_used, intent,
                          execution_id::text AS execution_id,
                          created_at::text AS created_at_text
                """,
                placeholder_row["id"],
                completed_exec["final_model"],
            )
            _tc, _lt = _extract_tool_progress(updated["tools_called"] if updated else placeholder_row["tools_called"])
            logger.warning(
                "streaming_status_repaired_completed_placeholder session=%s execution=%s placeholder=%s",
                str(session_id)[:8],
                str(execution_id)[:8],
                str(placeholder_row["id"])[:8],
            )
            return {
                "found": True,
                "message": {
                    "id": updated["id"] if updated else str(placeholder_row["id"]),
                    "session_id": str(session_id),
                    "role": "assistant",
                    "content": (updated["content"] if updated else placeholder_row["content"]) or "",
                    "model_used": (updated["model_used"] if updated else completed_exec["final_model"]) or "assistant",
                    "created_at": updated["created_at_text"] if updated else None,
                    "intent": updated["intent"] if updated else None,
                    "execution_id": completed_exec["execution_id"],
                },
                "status": {
                    "is_streaming": False,
                    "just_completed": True,
                    "content_length": len((updated["content"] if updated else placeholder_row["content"]) or ""),
                    "tool_count": _tc,
                    "last_tool": _lt,
                    "execution_id": completed_exec["execution_id"],
                    "last_event_id": completed_exec["last_event_id"],
                },
            }

    _partial = placeholder_row["content"] or ""
    _clean_partial = svc._strip_streaming_progress_markers(_partial)
    if svc._has_meaningful_partial_content(_clean_partial):
        _final_partial = (
            _clean_partial
            if "응답이 중단" in _clean_partial
            else _clean_partial + "\n\n_(응답이 중단되어 여기까지 보존되었습니다.)_"
        )
        updated = await conn.fetchrow(
            """
            UPDATE chat_messages
            SET content = $2,
                intent = 'interrupted_partial',
                model_used = 'interrupted',
                edited_at = NOW()
            WHERE id = $1
              AND intent = 'streaming_placeholder'
            RETURNING id::text, content, model_used, intent, execution_id::text AS execution_id,
                      created_at::text AS created_at_text
            """,
            placeholder_row["id"],
            _final_partial,
        )
        if not updated:
            return None
        return {
            "found": True,
            "message": {
                "id": updated["id"],
                "session_id": str(session_id),
                "role": "assistant",
                "content": updated["content"],
                "model_used": updated["model_used"],
                "created_at": updated["created_at_text"],
                "intent": updated["intent"],
                "execution_id": updated["execution_id"],
            },
            "status": {
                "is_streaming": False,
                "just_completed": False,
                "content_length": len(_clean_partial),
                "tool_count": _extract_tool_progress(placeholder_row["tools_called"])[0],
                "last_tool": _extract_tool_progress(placeholder_row["tools_called"])[1],
                "partial_content": updated["content"],
                "execution_id": updated["execution_id"],
                "last_event_id": None,
            },
        }

    deleted = await conn.fetchval(
        """
        DELETE FROM chat_messages
        WHERE id = $1
          AND intent = 'streaming_placeholder'
        RETURNING id
        """,
        placeholder_row["id"],
    )
    if deleted:
        await conn.execute(
            "UPDATE chat_sessions SET message_count = GREATEST(message_count - 1, 0), updated_at = NOW() WHERE id = $1",
            session_id,
        )
    return {
        "found": False,
        "status": {
            "is_streaming": False,
            "just_completed": False,
            "content_length": 0,
            "tool_count": 0,
            "last_tool": "",
            "execution_id": None,
            "last_event_id": None,
        },
    }


# ════════════════════════════════════════════════════════════════════════════════
# Workspace
# ════════════════════════════════════════════════════════════════════════════════

@router.get("/chat/workspaces", response_model=List[WorkspaceOut], tags=["chat-workspace"])
async def get_workspaces(context: TenantContext = Depends(require_tenant_viewer)):
    """전체 워크스페이스 목록."""
    return await svc.list_workspaces(tenant_id=_tenant_id(context))


@router.get("/chat/workspaces/{workspace_id}/roles", tags=["chat-workspace"])
async def get_workspace_roles(
    workspace_id: UUID,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """워크스페이스/프로젝트 기준 DB 역할 목록."""
    roles = await svc.list_workspace_roles(str(workspace_id), tenant_id=_tenant_id(context))
    if not roles:
        raise _NOT_FOUND("workspace")
    return {"roles": roles, "total": len(roles)}


@router.post("/chat/workspaces", response_model=WorkspaceOut, status_code=201, tags=["chat-workspace"])
async def create_workspace(
    req: WorkspaceCreate,
    context: TenantContext = Depends(require_tenant_admin),
):
    """워크스페이스 생성."""
    return await svc.create_workspace(req.model_dump(), tenant_id=_tenant_id(context))


@router.put("/chat/workspaces/{workspace_id}", response_model=WorkspaceOut, tags=["chat-workspace"])
async def update_workspace(
    workspace_id: UUID,
    req: WorkspaceUpdate,
    context: TenantContext = Depends(require_tenant_admin),
):
    """워크스페이스 수정."""
    result = await svc.update_workspace(str(workspace_id), req.model_dump(exclude_none=True), tenant_id=_tenant_id(context))
    if not result:
        raise _NOT_FOUND("workspace")
    return result


@router.delete("/chat/workspaces/{workspace_id}", status_code=204, tags=["chat-workspace"])
async def delete_workspace(
    workspace_id: UUID,
    context: TenantContext = Depends(require_tenant_admin),
):
    """워크스페이스 삭제."""
    ok = await svc.delete_workspace(str(workspace_id), tenant_id=_tenant_id(context))
    if not ok:
        raise _NOT_FOUND("workspace")


# ════════════════════════════════════════════════════════════════════════════════
# Session
# ════════════════════════════════════════════════════════════════════════════════

@router.get("/chat/sessions", response_model=List[SessionOut], tags=["chat-session"])
async def get_sessions(
    workspace_id: UUID = Query(...),
    tag: Optional[str] = Query(None),
    context: TenantContext = Depends(require_tenant_viewer),
):
    """워크스페이스 내 세션 목록. tag 파라미터로 필터 가능."""
    return await svc.list_sessions(str(workspace_id), tag=tag, tenant_id=_tenant_id(context))


@router.get(
    "/chat/session-attention",
    response_model=SessionAttentionSummaryOut,
    tags=["chat-session"],
)
async def get_session_attention(
    context: TenantContext = Depends(require_tenant_viewer),
):
    """현재 작업 중이거나 완료 후 아직 확인하지 않은 세션을 모아 반환한다."""
    return await svc.list_session_attention(
        tenant_id=_tenant_id(context),
        user_id=_user_id(context),
    )


@router.post(
    "/chat/session-attention/{session_id}/acknowledge",
    response_model=SessionAttentionAckOut,
    tags=["chat-session"],
)
async def acknowledge_session_attention(
    session_id: UUID,
    context: TenantContext = Depends(require_tenant_member),
):
    """해당 세션의 현재 최신 완료 실행까지 확인 처리한다."""
    result = await svc.acknowledge_session_attention(
        str(session_id),
        tenant_id=_tenant_id(context),
        user_id=_user_id(context),
    )
    if not result:
        raise _NOT_FOUND("session")
    return result


@router.get("/chat/sessions/{session_id}", response_model=SessionOut, tags=["chat-session"])
async def get_session(
    session_id: UUID,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """단일 세션 조회 (해시 기반 세션 복원용)."""
    result = await svc.get_session_detail(str(session_id), tenant_id=_tenant_id(context))
    if not result:
        raise _NOT_FOUND("session")
    return result


class SessionAutoApprovePolicyIn(BaseModel):
    enabled: bool = True
    hours: Optional[Literal[1, 8, 24]] = 1
    max_count: Optional[Literal[20, 50, 100]] = 20
    expected_policy_id: Optional[UUID] = None
    excluded_categories: List[Literal[
        "production_deploy", "db_write", "live_trading", "cost_over_5", "external_send", "read_only",
        "runner_push_only", "doc_draft", "goal_work_registration", "goal_state_verified",
    ]] = Field(default_factory=list)
    allowed_opt_in: List[Literal[
        "production_deploy", "db_write", "live_trading", "cost_over_5", "external_send",
        "runner_push_only", "doc_draft", "goal_work_registration", "goal_state_verified", "manager_decide",
    ]] = Field(default_factory=list)
    allow_all: bool = False
    allow_any: bool = False
    allowed_always_manual: List[Literal[
        "critical_risk", "live_trading_order", "destructive_delete", "credentials", "approval_gate_change",
    ]] = Field(default_factory=list)


async def _auto_approve_session(session_id, context):
    if not await svc.get_session_detail(str(session_id), tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")


@router.get("/chat/sessions/{session_id}/auto-approve-policy", tags=["chat-session"])
async def get_session_auto_approve_policy(
    session_id: UUID, context: TenantContext = Depends(require_tenant_viewer),
):
    from app.core.db_pool import get_pool
    from app.services.session_auto_approve_policy import read_policy

    await _auto_approve_session(session_id, context)
    async with get_pool().acquire() as conn:
        return await read_policy(conn, _tenant_id(context), session_id)


@router.get("/chat/sessions/{session_id}/auto-approvals", tags=["chat-session"])
async def get_session_auto_approvals(
    session_id: UUID,
    scope: Literal["session", "all"] = "session",
    limit: int = Query(50, ge=1, le=100),
    before_decided_at: Optional[datetime] = None,
    before_id: Optional[UUID] = None,
    context: TenantContext = Depends(require_tenant_viewer),
):
    from app.core.db_pool import get_pool
    from app.services.session_auto_approval_history import list_auto_approval_history

    if before_decided_at is not None and (before_id is None or before_decided_at.utcoffset() is None):
        raise HTTPException(status_code=422, detail="Cursor requires an ID and timezone-aware timestamp")
    await _auto_approve_session(session_id, context)
    async with get_pool().acquire() as conn:
        return await list_auto_approval_history(
            conn, _tenant_id(context), session_id, scope=scope, limit=limit,
            before_decided_at=before_decided_at, before_id=before_id,
        )


@router.put("/chat/sessions/{session_id}/auto-approve-policy", tags=["chat-session"])
async def put_session_auto_approve_policy(
    session_id: UUID, req: SessionAutoApprovePolicyIn,
    context: TenantContext = Depends(require_tenant_admin),
):
    from app.core.db_pool import get_pool
    from app.services.session_auto_approve_policy import apply_policy_to_pending, put_policy, require_human_owner

    require_human_owner(context["user"])
    await _auto_approve_session(session_id, context)
    payload = req.model_dump(exclude={"expected_policy_id"})
    if "expected_policy_id" in req.model_fields_set:
        payload["expected_policy_id"] = req.expected_policy_id
    async with get_pool().acquire() as conn:
        tenant_id = _tenant_id(context)
        grant = await put_policy(
            conn, tenant_id, session_id, _user_id(context), **payload,
        )
        return await apply_policy_to_pending(conn, tenant_id, session_id, grant) if req.enabled else grant


@router.post("/chat/sessions/{session_id}/auto-approve-policy/renew", tags=["chat-session"])
async def renew_session_auto_approve_policy(
    session_id: UUID, context: TenantContext = Depends(require_tenant_admin),
):
    from app.core.db_pool import get_pool
    from app.services.session_auto_approve_policy import (
        _lock_session_policy_key, _renew_payload, apply_policy_to_pending, put_policy,
        read_policy, require_human_owner,
    )

    require_human_owner(context["user"])
    await _auto_approve_session(session_id, context)
    tenant_id = _tenant_id(context)
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            await _lock_session_policy_key(conn, tenant_id, session_id)
            await read_policy(conn, tenant_id, session_id)
            row = await conn.fetchrow(
                "SELECT * FROM session_auto_approve_policies WHERE tenant_id=$1::uuid AND session_id=$2::uuid FOR UPDATE",
                tenant_id, session_id,
            )
            if not row:
                raise HTTPException(status_code=404, detail="Policy not found")
            if row["enabled"]:
                return {"result": "already_enabled", "policy": await read_policy(conn, tenant_id, session_id)}
            req = SessionAutoApprovePolicyIn(**_renew_payload(row))
            grant = await put_policy(
                conn, tenant_id, session_id, _user_id(context), **req.model_dump(exclude={"expected_policy_id"}),
            )
        grant = await apply_policy_to_pending(conn, tenant_id, session_id, grant)
        return {"result": "renewed", "policy": grant}


@router.delete("/chat/sessions/{session_id}/auto-approve-policy", tags=["chat-session"])
async def delete_session_auto_approve_policy(
    session_id: UUID, context: TenantContext = Depends(require_tenant_member),
):
    from app.core.db_pool import get_pool
    from app.services.session_auto_approve_policy import delete_policy

    await _auto_approve_session(session_id, context)
    async with get_pool().acquire() as conn:
        return await delete_policy(conn, _tenant_id(context), session_id, user=context["user"])


@router.get("/chat/auto-approve-policies", tags=["chat-session"])
async def list_chat_auto_approve_policies(
    scope: Literal["work", "term", "test"] = "work",
    limit: int = Query(100, ge=1, le=500),
    after: Optional[UUID] = None,
    context: TenantContext = Depends(require_tenant_admin),
):
    from app.core.db_pool import get_pool
    from app.services.session_auto_approve_bulk import list_auto_approve_policies
    from app.services.session_auto_approve_policy import require_human_owner

    require_human_owner(context["user"])
    async with get_pool().acquire() as conn:
        return await list_auto_approve_policies(
            conn,
            _tenant_id(context),
            scope=scope,
            limit=limit,
            after=after,
        )


@router.post("/chat/auto-approve-policies/bulk", tags=["chat-session"])
async def bulk_update_chat_auto_approve_policies(
    req: BulkAutoApprovePoliciesIn,
    context: TenantContext = Depends(require_tenant_admin),
):
    from app.core.db_pool import get_pool
    from app.services.session_auto_approve_bulk import bulk_update_auto_approve_policies
    from app.services.session_auto_approve_policy import require_human_owner

    require_human_owner(context["user"])
    async with get_pool().acquire() as conn:
        return await bulk_update_auto_approve_policies(
            conn,
            _tenant_id(context),
            _user_id(context),
            req,
        )


@router.get("/chat/auto-approve-delegations", tags=["chat-session"])
async def get_chat_auto_approve_delegations(
    context: TenantContext = Depends(require_tenant_admin),
):
    from app.core.db_pool import get_pool
    from app.services.approval_delegation import list_delegations
    from app.services.session_auto_approve_policy import require_human_owner

    require_human_owner(context["user"])
    async with get_pool().acquire() as conn:
        return await list_delegations(conn, _tenant_id(context), _user_id(context))


@router.post("/chat/auto-approve-delegations", tags=["chat-session"])
async def post_chat_auto_approve_delegations(
    req: DelegationMutationIn,
    context: TenantContext = Depends(require_tenant_admin),
):
    from app.core.db_pool import get_pool
    from app.services.approval_delegation import mutate_delegations
    from app.services.session_auto_approve_policy import require_human_owner

    require_human_owner(context["user"])
    async with get_pool().acquire() as conn:
        return await mutate_delegations(conn, _tenant_id(context), _user_id(context), req)


class SessionWorkPatrolIn(BaseModel):
    enabled: bool


class SessionWorkPatrolOut(BaseModel):
    enabled: bool
    global_enabled: bool
    updated_by: str | None
    updated_at: datetime | None
    last_patrol_at: datetime | None


# The stream stores internal inputs as system_trigger, including deferred turns.
# Match their patrol marker and key, since other internal turns use the same intent.
_LAST_WORK_PATROL_AT = r"""(
    SELECT MAX(created_at) FROM chat_messages
     WHERE tenant_id = $1 AND session_id = $2
       AND (intent = 'stuck_work_patrol' OR (
           role = 'user' AND intent = 'system_trigger'
           AND content ~ '(^|\n)\[멈춘 일\] '
           AND content ~ '\n순찰 키 [0-9a-f]{64}(\n|$)'
       ))
) AS last_patrol_at"""


@router.get("/chat/sessions/{session_id}/work-patrol", response_model=SessionWorkPatrolOut, tags=["chat-session"])
async def get_session_work_patrol(
    session_id: UUID, context: TenantContext = Depends(require_tenant_viewer),
):
    from app.core.db_pool import get_pool
    from app.core.feature_flags import get_flag

    await _auto_approve_session(session_id, context)
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            f"""
            SELECT COALESCE(p.enabled, TRUE) AS enabled, p.updated_by, p.updated_at,
                   {_LAST_WORK_PATROL_AT}
              FROM chat_sessions s
              LEFT JOIN session_work_patrol_settings p ON p.tenant_id = s.tenant_id AND p.session_id = s.id
             WHERE s.tenant_id = $1 AND s.id = $2
            """,
            UUID(_tenant_id(context)), session_id,
        )
    if row is None:
        raise _NOT_FOUND("session")
    return SessionWorkPatrolOut(**row, global_enabled=await get_flag("stuck_work_patrol", default=False))


@router.put("/chat/sessions/{session_id}/work-patrol", response_model=SessionWorkPatrolOut, tags=["chat-session"])
async def put_session_work_patrol(
    session_id: UUID, req: SessionWorkPatrolIn, context: TenantContext = Depends(require_tenant_member),
):
    from app.core.db_pool import get_pool
    from app.core.feature_flags import get_flag

    await _auto_approve_session(session_id, context)
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            f"""
            WITH settings AS (
                INSERT INTO session_work_patrol_settings (tenant_id, session_id, enabled, updated_by)
                SELECT tenant_id, id, $3, $4 FROM chat_sessions
                 WHERE tenant_id = $1 AND id = $2
                ON CONFLICT (tenant_id, session_id) DO UPDATE
                    SET enabled = EXCLUDED.enabled, updated_by = EXCLUDED.updated_by, updated_at = now()
                RETURNING enabled, updated_by, updated_at
            )
            SELECT settings.*, {_LAST_WORK_PATROL_AT} FROM settings
            """,
            UUID(_tenant_id(context)), session_id, req.enabled, _user_id(context),
        )
    if row is None:
        raise _NOT_FOUND("session")
    return SessionWorkPatrolOut(**row, global_enabled=await get_flag("stuck_work_patrol", default=False))


@router.get("/chat/sessions/{session_id}/execution", response_model=ExecutionOut, tags=["chat-session"])
async def get_session_execution(
    session_id: UUID,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """현재 세션의 최신 실행 조회."""
    result = await svc.get_current_execution(str(session_id), tenant_id=_tenant_id(context))
    if not result:
        raise _NOT_FOUND("execution")
    return result


@router.get("/chat/executions/{execution_id}", response_model=ExecutionOut, tags=["chat-session"])
async def get_execution(
    execution_id: UUID,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """단일 실행 조회."""
    result = await svc.get_execution(str(execution_id), tenant_id=_tenant_id(context))
    if not result:
        raise _NOT_FOUND("execution")
    return result


@router.post("/chat/sessions", response_model=SessionOut, status_code=201, tags=["chat-session"])
async def create_session(
    req: SessionCreate,
    context: TenantContext = Depends(require_tenant_member),
):
    """세션 생성."""
    try:
        return await svc.create_session(
            req.model_dump(),
            tenant_id=_tenant_id(context),
            user_id=_user_id(context),
        )
    except ValueError as e:
        if str(e) == "workspace_not_found_for_tenant":
            raise _NOT_FOUND("workspace")
        raise


@router.put("/chat/sessions/{session_id}", response_model=SessionOut, tags=["chat-session"])
async def update_session(
    session_id: UUID,
    req: SessionUpdate,
    context: TenantContext = Depends(require_tenant_member),
):
    """세션 수정 (title, pinned)."""
    try:
        result = await svc.update_session(str(session_id), req.model_dump(exclude_none=True), tenant_id=_tenant_id(context))
    except ValueError as exc:
        if str(exc) == "session_version_conflict":
            raise HTTPException(status_code=409, detail="session_version_conflict") from exc
        raise
    if not result:
        raise _NOT_FOUND("session")
    result["model_selection_guard"] = req.expected_updated_at is not None
    return result


@router.get("/chat/sessions/{session_id}/effort", response_model=SessionEffortOut, tags=["chat-session"])
async def get_session_effort(
    session_id: UUID,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """세션 추론 강도 설정 + 가장 최근 실행의 requested/effective 기록."""
    result = await svc.get_session_effort(str(session_id), tenant_id=_tenant_id(context))
    if not result:
        raise _NOT_FOUND("session")
    return result


@router.put("/chat/sessions/{session_id}/effort", response_model=SessionEffortOut, tags=["chat-session"])
async def update_session_effort(
    session_id: UUID,
    req: SessionEffortUpdate,
    context: TenantContext = Depends(require_tenant_member),
):
    """이 세션의 추론 강도만 바꾼다. 진행 중 실행이 있으면 status=pending_next_request 로 다음 요청부터 적용."""
    try:
        result = await svc.update_session_effort(
            str(session_id), req.mode, req.level, tenant_id=_tenant_id(context),
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if not result:
        raise _NOT_FOUND("session")
    return result


@router.delete("/chat/sessions/{session_id}", status_code=204, tags=["chat-session"])
async def delete_session(
    session_id: UUID,
    context: TenantContext = Depends(require_tenant_admin),
):
    """세션 삭제."""
    ok = await svc.delete_session(str(session_id), tenant_id=_tenant_id(context))
    if not ok:
        raise _NOT_FOUND("session")


# ════════════════════════════════════════════════════════════════════════════════
# Message
# ════════════════════════════════════════════════════════════════════════════════

class PaginatedMessagesOut(BaseModel):
    """Cursor 기반 페이지네이션 응답."""
    messages: List[MessageOut]
    next_cursor: Optional[str] = None
    has_more: bool = False


def _message_row_count(payload: Any) -> int:
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict) and isinstance(payload.get("messages"), list):
        return len(payload["messages"])
    return 0


def _payload_size_bytes(payload: Any) -> int:
    body = json.dumps(
        jsonable_encoder(payload),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return len(body.encode("utf-8"))


def _set_message_response_headers(response: Response, started_at: float, payload: Any) -> None:
    payload_bytes = _payload_size_bytes(payload)
    response.headers["X-Response-Time"] = f"{(time.perf_counter() - started_at) * 1000:.2f}ms"
    response.headers["X-Payload-Bytes"] = str(payload_bytes)
    response.headers["X-Row-Count"] = str(_message_row_count(payload))


async def _get_messages_payload(
    session_id: UUID,
    *,
    limit: int,
    cursor: Optional[str],
    offset: Optional[int],
    sort: str,
    include_streaming: bool,
    fields: str,
    tenant_id: str,
    user_id: Optional[str] = None,
    contract_version: int = 1,
    direction: str = "before",
) -> Any:
    if contract_version == 2:
        from app.services.chat_read_model import list_messages_v2

        if offset is not None or sort != "asc":
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "chat_v2_keyset_required",
                    "message": "chat contract v2 uses cursor+direction and ascending response order",
                },
            )
        return await list_messages_v2(
            session_id=session_id,
            tenant_id=UUID(tenant_id),
            user_id=str(user_id),
            limit=limit,
            cursor=cursor,
            direction=direction,
            include_streaming=include_streaming,
            projection=fields,
        )
    # WP04 INV08: all HTTP GET list paths are projections.  The service keeps
    # its historical opt-in repair switch for explicit worker callers only.
    read_only = True
    # 레거시 offset 모드: offset이 명시적으로 전달되거나, sort=desc(배열 기대)인 경우
    # 프론트엔드 6곳에서 sort=desc + ChatMessage[] 배열을 기대하므로 반드시 배열 반환
    if offset is not None or (sort == "desc" and cursor is None):
        return await svc.list_messages(
            str(session_id),
            limit=limit,
            offset=offset or 0,
            sort=sort,
            include_streaming=include_streaming,
            fields=fields,
            read_only=read_only,
            tenant_id=tenant_id,
        )
    # cursor 모드: PaginatedMessagesOut 반환 (항상 ASC)
    return await svc.list_messages_cursor(
        str(session_id),
        limit=limit,
        cursor=cursor,
        include_streaming=include_streaming,
        fields=fields,
        read_only=read_only,
        tenant_id=tenant_id,
    )


@router.get("/chat/messages", tags=["chat-message"])
async def get_messages(
    request: Request,
    response: Response,
    session_id: UUID = Query(...),
    limit: int = Query(50, le=1000),
    cursor: Optional[str] = Query(None, description="created_at ISO 문자열 (이전 메시지 로딩 시)"),
    offset: Optional[int] = Query(None, ge=0),
    sort: str = Query("asc", pattern="^(asc|desc)$"),
    include_streaming: bool = Query(False, description="진행 중 streaming_placeholder 포함 여부"),
    fields: str = Query("full", pattern="^(full|minimal|render)$"),
    direction: str = Query("before", pattern="^(before|after)$"),
    contract_version: Optional[str] = Query(None),
    context: TenantContext = Depends(require_tenant_viewer),
):
    """메시지 목록 — cursor 기반 페이지네이션 (offset 레거시 호환 유지)."""
    started_at = time.perf_counter()
    negotiated = _chat_contract_version(request, contract_version)
    try:
        payload = await _get_messages_payload(
            session_id,
            limit=limit,
            cursor=cursor,
            offset=offset,
            sort=sort,
            include_streaming=include_streaming,
            fields=fields,
            tenant_id=_tenant_id(context),
            user_id=_user_id(context),
            contract_version=negotiated,
            direction=direction,
        )
    except Exception as exc:
        from app.services.chat_read_model import ChatReadModelError

        if isinstance(exc, ChatReadModelError):
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        raise
    _set_message_response_headers(response, started_at, payload)
    return payload


@router.get("/chat/interruption-report", tags=["chat-message"])
async def get_interruption_report(
    session_id: Optional[UUID] = Query(None),
    hours: int = Query(24, ge=1, le=720),
    limit: int = Query(30, ge=1, le=100),
    context: TenantContext = Depends(require_tenant_viewer),
):
    """채팅 응답 끊김 원인 분석 리포트."""
    return await svc.get_interruption_report(
        session_id=str(session_id) if session_id else None,
        hours=hours,
        limit=limit,
        tenant_id=_tenant_id(context),
    )


@router.get("/chat/{workspace_id}/sessions/{session_id}/messages", tags=["chat-message"])
async def get_workspace_session_messages(
    workspace_id: UUID,
    session_id: UUID,
    request: Request,
    response: Response,
    limit: int = Query(50, le=1000),
    cursor: Optional[str] = Query(None, description="created_at ISO 문자열 (이전 메시지 로딩 시)"),
    offset: Optional[int] = Query(None, ge=0),
    sort: str = Query("asc", pattern="^(asc|desc)$"),
    include_streaming: bool = Query(False, description="진행 중 streaming_placeholder 포함 여부"),
    fields: str = Query("full", pattern="^(full|minimal|render)$"),
    direction: str = Query("before", pattern="^(before|after)$"),
    contract_version: Optional[str] = Query(None),
    context: TenantContext = Depends(require_tenant_viewer),
):
    """워크스페이스 경로 메시지 목록 — 기존 /chat/messages와 동일한 응답 계약."""
    del workspace_id
    started_at = time.perf_counter()
    negotiated = _chat_contract_version(request, contract_version)
    try:
        payload = await _get_messages_payload(
            session_id,
            limit=limit,
            cursor=cursor,
            offset=offset,
            sort=sort,
            include_streaming=include_streaming,
            fields=fields,
            tenant_id=_tenant_id(context),
            user_id=_user_id(context),
            contract_version=negotiated,
            direction=direction,
        )
    except Exception as exc:
        from app.services.chat_read_model import ChatReadModelError

        if isinstance(exc, ChatReadModelError):
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        raise
    _set_message_response_headers(response, started_at, payload)
    return payload


_IDEMPOTENCY_KEY_MAX_LENGTH = 64  # app.models.chat.MessageSendRequest.idempotency_key / chat_messages.idempotency_key varchar(64)


def _invalid_message_payload(errors: list[dict[str, Any]], status_code: int = 422) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": "invalid_message_payload", "accepted": False, "errors": errors},
    )


def _sanitize_validation_errors(exc: ValidationError) -> list[dict[str, Any]]:
    """field/type/수치 ctx 만 남긴다. input(사용자 원문)·msg 는 응답에 넣지 않는다."""
    sanitized: list[dict[str, Any]] = []
    for err in exc.errors(include_input=False, include_url=False):
        item: dict[str, Any] = {
            "field": ".".join(str(part) for part in err.get("loc", ())) or "body",
            "type": str(err.get("type", "value_error")),
        }
        for key, value in (err.get("ctx") or {}).items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                item[key] = value
        sanitized.append(item)
    return sanitized


def _parse_message_send_body(body: Any):
    from app.models.chat import MessageSendRequest

    if not isinstance(body, dict):
        raise _invalid_message_payload([{"field": "body", "type": "dict_type"}])
    try:
        return MessageSendRequest(**body)
    except ValidationError as exc:
        raise _invalid_message_payload(_sanitize_validation_errors(exc)) from exc
    except TypeError as exc:
        # 비문자열 키 등 **body 전개 자체가 실패하는 경우
        raise _invalid_message_payload([{"field": "body", "type": "dict_type"}]) from exc


@router.post("/chat/messages/send", tags=["chat-message"])
async def send_message(
    request: Request,
    contract_version: Optional[str] = Query(None),
    context: TenantContext = Depends(require_tenant_member),
):
    """
    메시지 전송 — SSE 스트리밍 응답.
    Content-Type: text/event-stream
    JSON({session_id, content, model_override, attachments}) 또는
    multipart/form-data(session_id, content, model, files[]) 모두 지원.
    """
    import base64 as _b64

    negotiated_contract = _chat_contract_version(request, contract_version)
    content_type = request.headers.get("content-type", "")

    _MAX_UPLOAD_SIZE = 50 * 1024 * 1024  # 50MB

    reply_to_id = None  # multipart에서도 초기화
    client_env = None

    if "multipart/form-data" in content_type:
        form = await request.form()
        session_id_str = str(form.get("session_id", ""))
        content = _strip_codex_reconnect_notice(str(form.get("content", "")))
        model_override = form.get("model") or form.get("model_override") or None
        response_mode = str(form.get("response_mode") or "quality")
        reply_to_id = str(form.get("reply_to_id")) if form.get("reply_to_id") else None
        idempotency_key = str(form.get("idempotency_key")) if form.get("idempotency_key") else None
        client_env = normalize_client_env(form.get("client_env")) if form.get("client_env") else None
        if idempotency_key is not None and len(idempotency_key) > _IDEMPOTENCY_KEY_MAX_LENGTH:
            raise _invalid_message_payload([{
                "field": "idempotency_key",
                "type": "string_too_long",
                "max_length": _IDEMPOTENCY_KEY_MAX_LENGTH,
            }])
        attachments = []
        for f in form.getlist("files"):
            if hasattr(f, "read"):
                data = await f.read()
                if len(data) > _MAX_UPLOAD_SIZE:
                    raise HTTPException(status_code=413, detail=f"파일 크기 초과: {len(data)} bytes > {_MAX_UPLOAD_SIZE} bytes (50MB 제한)")
                mime = f.content_type or "application/octet-stream"
                fname = f.filename or "unknown"
                if mime.startswith("image/"):
                    attachments.append({
                        "type": "image",
                        "base64": _b64.b64encode(data).decode(),
                        "media_type": mime,
                        "name": fname,
                    })
                elif mime.startswith("video/"):
                    attachments.append({
                        "type": "video",
                        "base64": _b64.b64encode(data).decode(),
                        "media_type": mime,
                        "name": fname,
                    })
                elif mime == "application/pdf":
                    attachments.append({
                        "type": "pdf",
                        "base64": _b64.b64encode(data).decode(),
                        "name": fname,
                        "media_type": mime,
                    })
                elif fname.lower().endswith((".xlsx", ".xls")) or mime in (
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "application/vnd.ms-excel",
                ):
                    try:
                        import io as _io
                        import csv as _csv
                        from openpyxl import load_workbook
                        wb = load_workbook(_io.BytesIO(data), read_only=True, data_only=True)
                        parts = []
                        for sheet_name in wb.sheetnames:
                            ws = wb[sheet_name]
                            buf = _io.StringIO()
                            writer = _csv.writer(buf)
                            for row in ws.iter_rows(values_only=True):
                                writer.writerow([("" if c is None else str(c)) for c in row])
                            parts.append(f"## Sheet: {sheet_name}\n{buf.getvalue()}")
                        wb.close()
                        csv_text = "\n".join(parts)
                        attachments.append({"type": "text", "name": fname, "content": csv_text})
                    except Exception as e:
                        logger.warning("엑셀 파싱 실패", filename=fname, error=str(e))
                        attachments.append({"type": "file", "name": fname})
                else:
                    try:
                        text_content = data.decode("utf-8", errors="replace")
                        attachments.append({"type": "text", "name": fname, "content": text_content})
                    except Exception as e:
                        logger.debug("첨부파일 텍스트 디코딩 실패", filename=fname, error=str(e))
                        attachments.append({"type": "file", "name": fname})
    else:
        try:
            body = await request.json()
        except ValueError as exc:
            raise _invalid_message_payload(
                [{"field": "body", "type": "json_invalid"}], status_code=400,
            ) from exc
        req = _parse_message_send_body(body)
        session_id_str = str(req.session_id)
        content = _strip_codex_reconnect_notice(req.content)
        model_override = req.model_override
        response_mode = req.response_mode
        attachments = req.attachments
        reply_to_id = str(req.reply_to_id) if req.reply_to_id else None
        idempotency_key = req.idempotency_key if hasattr(req, 'idempotency_key') else None
        client_env = req.client_env.model_dump() if req.client_env else None

    if not session_id_str or not await svc.get_session(session_id_str, tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")

    tenant_id = _tenant_id(context)
    from app.services.tenant_usage_limits import TenantUsageLimitExceeded, check_tenant_usage_limit
    from app.services.tool_executor import current_tenant_id

    current_tenant_id.set(tenant_id)
    try:
        await check_tenant_usage_limit(
            tenant_id,
            operation="chat:send_message",
            projected_calls=1,
        )
    except TenantUsageLimitExceeded as e:
        raise HTTPException(status_code=429, detail=e.decision.message) from e

    if is_streaming(session_id_str):
        has_active_db_execution = True
        try:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as conn:
                has_active_db_execution = bool(await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1
                          FROM chat_sessions s
                          JOIN chat_turn_executions te
                            ON te.id = s.current_execution_id
                         WHERE s.id = $1
                           AND s.tenant_id = $2::uuid
                           AND te.status IN ('running', 'retrying')
                    )
                    """,
                    uuid.UUID(session_id_str),
                    tenant_id,
                ))
        except Exception as stale_check_err:
            logger.warning(
                "send_message_streaming_guard_check_failed",
                session_id=session_id_str,
                error=str(stale_check_err)[:160],
            )

        if not has_active_db_execution:
            set_streaming(session_id_str, False)
            logger.warning(
                "stale_streaming_memory_cleared_before_send",
                session_id=session_id_str,
                reason="no_active_db_execution",
            )
        else:
            # 추가 지시 버튼(/interrupt)과 같은 접수 경로를 쓴다. 예전에는 여기서
            # push_interrupt 만 해서 원문이 DB 에 남지 않았고, 새로고침하면 지시
            # 버블이 사라졌다(2026-10-29 세션 65f926cb 08:35, 72시간 7건).
            queued = await _queue_send_as_interrupt(
                session_id_str,
                content=content,
                attachments=attachments,
                idempotency_key=idempotency_key,
                client_env=client_env,
                context=context,
            )
            if queued is not None:
                logger.info(
                    "send_message_interrupt_queued",
                    session_id=session_id_str,
                    attachment_count=len(attachments or []),
                    message_id=queued.get("message_id"),
                    duplicate=bool(queued.get("duplicate")),
                )
                return queued
            # interrupt_session 이 낡은 실행으로 판정해 접수하지 않았다 — 일반 전송으로 진행한다.

    # ★ ContextVar를 HTTP 핸들러에서 조기 설정
    # with_background_completion 내부의 producer Task가 올바른 session_id를 상속받도록
    from app.services.tool_executor import current_chat_session_id
    current_chat_session_id.set(session_id_str)
    html_context_state = await svc.get_html_edit_context_state(session_id_str, content)

    # with_background_completion이 독립 heartbeat task(_heartbeat_pump)를 운영하므로
    # with_heartbeat 이중 래핑 불필요 — 도구 30s+ 블로킹 시에도 heartbeat 보장
    raw_stream = svc.send_message_stream(
        session_id=session_id_str,
        content=content,
        attachments=attachments,
        model_override=model_override,
        response_mode=response_mode,
        reply_to_id=reply_to_id,
        idempotency_key=idempotency_key,
        tenant_id=tenant_id,
        user_id=_user_id(context),
        client_env=client_env,
    )
    # 클라이언트 연결 종료 시 백그라운드에서 LLM 생성 완료 → DB 저장 보장
    bg_stream = svc.with_background_completion(raw_stream, session_id=session_id_str)
    response_stream = bg_stream
    if negotiated_contract == 2:
        from app.services.chat_protocol import adapt_sse_stream

        response_stream = adapt_sse_stream(bg_stream, session_id=session_id_str)
    return StreamingResponse(
        response_stream,
        media_type="text/event-stream",
        headers=_chat_stream_headers(
            negotiated_contract,
            **{
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
                "Transfer-Encoding": "chunked",
                "X-Stream-Session": session_id_str,
                "X-HTML-Context-Used": "true" if html_context_state.get("html_context_used") else "false",
            },
        ),
    )


class DiscussionRequest(BaseModel):
    content: str = Field(..., min_length=1, description="토론할 질문")
    context: Optional[str] = Field(None, description="추가 배경 컨텍스트")
    perspectives: List[dict[str, Any]] = Field(default_factory=list, description="선택 관점 설정")


class DiscussionResponse(BaseModel):
    question: str
    message: str
    synthesis: str
    perspectives: List[dict[str, Any]] = Field(default_factory=list)
    cost_usd: float
    duration_ms: int
    debate_id: str


@router.post("/chat/sessions/{session_id}/discussion", response_model=DiscussionResponse, tags=["chat-session"])
async def run_discussion(
    session_id: UUID,
    req: DiscussionRequest,
    context: TenantContext = Depends(require_tenant_member),
):
    """세션 기준 다관점 토론 실행."""
    if not await svc.get_session(str(session_id), tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")
    return await svc.run_discussion(
        str(session_id),
        req.content,
        context=req.context or "",
        perspectives=req.perspectives or None,
    )


# ── Multi-LLM Discussion Orchestrator endpoints ──

class MultiDiscussionStartRequest(BaseModel):
    topic: str = Field(..., min_length=1, description="토론 주제")
    mode: str = Field("manual", description="manual 또는 auto")
    preset: str = Field("standard", description="프리셋: standard, deep, light")
    custom_participants: Optional[List[dict]] = Field(None, description="커스텀 참가자 목록")
    budget_usd: float = Field(10.0, ge=0.1, le=100.0, description="예산 한도 (USD)")
    synthesizer_model: Optional[str] = Field(None, description="종합 모델")


class MultiDiscussionContinueRequest(BaseModel):
    message: str = Field(..., min_length=1, description="CEO 메시지 (다음/계속/그만 또는 지시)")


class DiscussionDirectiveRequest(BaseModel):
    directive: str = Field(..., min_length=1, description="CEO 실시간 지시")


@router.post("/chat/sessions/{session_id}/discussion/start", tags=["discussion"])
async def start_multi_discussion(
    session_id: UUID,
    req: MultiDiscussionStartRequest,
    context: TenantContext = Depends(require_tenant_member),
):
    """멀티-LLM 토론 시작 — SSE 스트리밍."""
    if not await svc.get_session(str(session_id), tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")
    from app.services.discussion_orchestrator import orchestrator, DiscussionMode
    mode = DiscussionMode.AUTO if req.mode == "auto" else DiscussionMode.MANUAL
    gen = orchestrator.start_discussion(
        session_id=str(session_id),
        topic=req.topic,
        mode=mode,
        preset=req.preset,
        custom_participants=req.custom_participants,
        budget_usd=req.budget_usd,
        synthesizer_model=req.synthesizer_model,
    )
    return StreamingResponse(
        gen,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.post("/chat/sessions/{session_id}/discussion/continue", tags=["discussion"])
async def continue_multi_discussion(
    session_id: UUID,
    req: MultiDiscussionContinueRequest,
    context: TenantContext = Depends(require_tenant_member),
):
    """CEO 개입/계속/종료 — SSE 스트리밍."""
    if not await svc.get_session(str(session_id), tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")
    from app.services.discussion_orchestrator import orchestrator
    gen = orchestrator.continue_discussion(str(session_id), req.message)
    return StreamingResponse(
        gen,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/chat/sessions/{session_id}/discussion/status", tags=["discussion"])
async def get_multi_discussion_status(
    session_id: UUID,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """활성 토론 상태 조회."""
    if not await svc.get_session(str(session_id), tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")
    from app.services.discussion_orchestrator import orchestrator
    state = orchestrator.get_active_discussion(str(session_id))
    if state is None:
        return {"active": False, "message": "활성 토론이 없습니다."}
    status = orchestrator.get_discussion_status(state.discussion_id)
    return {"active": True, **status}


@router.post("/chat/sessions/{session_id}/discussion/stop", tags=["discussion"])
async def stop_multi_discussion(
    session_id: UUID,
    context: TenantContext = Depends(require_tenant_member),
):
    """토론 강제 취소."""
    if not await svc.get_session(str(session_id), tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")
    from app.services.discussion_orchestrator import orchestrator
    state = orchestrator.get_active_discussion(str(session_id))
    if state is None:
        raise HTTPException(status_code=404, detail="활성 토론이 없습니다.")
    orchestrator.cancel_discussion(state.discussion_id)
    return {"cancelled": True, "discussion_id": state.discussion_id}


@router.post("/chat/sessions/{session_id}/discussion/directive", tags=["discussion"])
async def inject_discussion_directive(
    session_id: UUID,
    req: DiscussionDirectiveRequest,
    context: TenantContext = Depends(require_tenant_member),
):
    """자동 모드 중 CEO 지시 주입."""
    if not await svc.get_session(str(session_id), tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")
    from app.services.discussion_orchestrator import orchestrator
    state = orchestrator.get_active_discussion(str(session_id))
    if state is None:
        raise HTTPException(status_code=404, detail="활성 토론이 없습니다.")
    ok = orchestrator.inject_ceo_directive(state.discussion_id, req.directive)
    return {"injected": ok, "directive": req.directive}


@router.get("/chat/discussion/presets", tags=["discussion"])
async def list_discussion_presets():
    """사용 가능한 토론 프리셋 목록."""
    from app.services.discussion_presets import DISCUSSION_PRESETS
    return {"presets": DISCUSSION_PRESETS}


@router.get(
    "/chat/capabilities",
    response_model=ChatProtocolCapabilitiesOut,
    tags=["chat-session"],
)
async def get_chat_capabilities(
    context: TenantContext = Depends(require_tenant_viewer),
):
    """Advertise additive chat protocol support without changing v1 defaults."""
    del context
    from app.services.chat_protocol import chat_protocol_capabilities

    return chat_protocol_capabilities()


@router.get(
    "/chat/sessions/{session_id}/stream-snapshot",
    response_model=ChatStreamSnapshotOut,
    tags=["chat-session"],
)
async def get_stream_snapshot(
    session_id: UUID,
    request: Request,
    contract_version: Optional[str] = Query("2"),
    execution_id: Optional[UUID] = Query(None),
    last_applied_event_id: Optional[str] = Query(None),
    context: TenantContext = Depends(require_tenant_viewer),
):
    """Return a read-only v2 snapshot with independent coverage/watermark cursors."""
    negotiated = _chat_contract_version(request, contract_version)
    if negotiated != 2:
        raise HTTPException(
            status_code=406,
            detail={
                "code": "snapshot_requires_chat_contract_v2",
                "message": "stream-snapshot is available with chat contract version 2",
            },
        )
    applied_cursor = _chat_resume_cursor(
        contract_version=negotiated,
        last_applied_event_id=last_applied_event_id,
        last_event_id=None,
        request=None,
    )
    from app.services.chat_protocol import get_stream_snapshot as load_stream_snapshot

    snapshot = await load_stream_snapshot(
        session_id=session_id,
        tenant_id=UUID(_tenant_id(context)),
        execution_id=execution_id,
        last_applied_event_id=applied_cursor,
    )
    if snapshot is None:
        raise _NOT_FOUND("execution" if execution_id else "session")
    return snapshot


@router.get(
    "/chat/sessions/{session_id}/view",
    response_model=ChatSessionViewV2Out,
    tags=["chat-session"],
)
async def get_session_view_v2(
    session_id: UUID,
    request: Request,
    contract_version: Optional[str] = Query("2"),
    limit: int = Query(40, ge=1, le=200),
    fields: str = Query("render", pattern="^(full|minimal|render)$"),
    include_streaming: bool = Query(True),
    context: TenantContext = Depends(require_tenant_viewer),
):
    """Return the additive WP04 read model at one read-only DB snapshot."""
    if _chat_contract_version(request, contract_version) != 2:
        raise HTTPException(
            status_code=406,
            detail={
                "code": "chat_view_requires_contract_v2",
                "message": "session view is available with chat contract version 2",
            },
        )
    from app.services.chat_read_model import (
        ChatReadModelError,
        get_session_view_v2 as load_session_view_v2,
    )

    try:
        return await load_session_view_v2(
            session_id=session_id,
            tenant_id=UUID(_tenant_id(context)),
            user_id=_user_id(context),
            limit=limit,
            projection=fields,
            include_streaming=include_streaming,
        )
    except ChatReadModelError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.get(
    "/chat/sessions/{session_id}/changes",
    response_model=ChatChangesV2Out,
    tags=["chat-session"],
)
async def get_session_changes_v2(
    session_id: UUID,
    request: Request,
    after_revision: str = Query(..., pattern=r"^\d+$"),
    contract_version: Optional[str] = Query("2"),
    limit: int = Query(100, ge=1, le=500),
    context: TenantContext = Depends(require_tenant_viewer),
):
    """Return bounded changed IDs/tombstones from the transactional outbox."""
    if _chat_contract_version(request, contract_version) != 2:
        raise HTTPException(
            status_code=406,
            detail={
                "code": "chat_changes_requires_contract_v2",
                "message": "session changes are available with chat contract version 2",
            },
        )
    from app.services.chat_read_model import ChatReadModelError, get_changes_v2

    try:
        return await get_changes_v2(
            session_id=session_id,
            tenant_id=UUID(_tenant_id(context)),
            user_id=_user_id(context),
            after_revision=after_revision,
            limit=limit,
        )
    except ChatReadModelError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.post(
    "/chat/sessions/{session_id}/repair-projection",
    response_model=ChatProjectionRepairOut,
    tags=["chat-session"],
)
async def repair_session_projection(
    session_id: UUID,
    body: ChatProjectionRepairRequest,
    context: TenantContext = Depends(require_tenant_admin),
):
    """Explicit admin repair command; never called as a consequence of GET."""
    from app.services.chat_repair import ChatRepairError, repair_completed_execution_projection

    try:
        return await repair_completed_execution_projection(
            session_id=session_id,
            execution_id=body.execution_id,
            tenant_id=UUID(_tenant_id(context)),
            reason=body.reason,
        )
    except ChatRepairError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


# ════════════════════════════════════════════════════════════════════════════════
# WP05 durable command lifecycle / stable generation identity
# ════════════════════════════════════════════════════════════════════════════════


def _chat_command_http_error(exc: Any) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code,
        detail={"code": exc.code, "message": str(exc)},
    )


# ``send`` and ``retry`` answer with an SSE stream, so their durable identity is
# the execution generation this work package introduces, not a JSON command
# result.  Accepting them here would hand the client a command that nothing can
# ever settle, so they fail closed until a later work package wires the
# streaming handlers to settle their own command row.
_DURABLE_COMMAND_HANDLERS = frozenset({"interrupt", "stop", "resume"})


@router.post(
    "/chat/sessions/{session_id}/commands",
    response_model=ChatCommandOut,
    tags=["chat-session"],
)
async def submit_chat_command(
    session_id: UUID,
    body: ChatCommandRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    context: TenantContext = Depends(require_tenant_member),
):
    """Run one chat command exactly once, with a durable record of its outcome.

    The command row commits before the side effect runs.  A client that retries
    the same Idempotency-Key gets the stored result instead of a second
    execution — and a key reused with a different body is rejected rather than
    answered with the first request's result.
    """
    from app.services.chat_commands import (
        ChatCommandError,
        begin_command,
        complete_command,
        fail_command,
        mark_command_running,
    )

    tenant_id_str = _tenant_id(context)
    tenant_id = UUID(tenant_id_str)
    if not await svc.get_session(str(session_id), tenant_id=tenant_id_str):
        raise _NOT_FOUND("session")

    try:
        record, replayed = await begin_command(
            tenant_id=tenant_id,
            session_id=session_id,
            command_type=body.command_type,
            idempotency_key=idempotency_key,
            payload=body.payload,
        )
    except ChatCommandError as exc:
        raise _chat_command_http_error(exc) from exc

    if replayed:
        # Either the authoritative stored result, or an honest in-flight state.
        # Both are returned without re-running the side effect.
        return record.to_payload(replayed=True)

    if body.command_type not in _DURABLE_COMMAND_HANDLERS:
        await fail_command(
            command_id=record.command_id,
            tenant_id=tenant_id,
            code="chat_command_type_not_wired",
            message=(
                f"{body.command_type} streams its result over SSE and is not "
                "settleable as a durable command yet"
            ),
        )
        raise HTTPException(
            status_code=400,
            detail={
                "code": "chat_command_type_not_wired",
                "message": (
                    f"use the existing streaming route for {body.command_type}; "
                    "durable commands currently cover "
                    f"{sorted(_DURABLE_COMMAND_HANDLERS)}"
                ),
            },
        )

    try:
        await mark_command_running(command_id=record.command_id, tenant_id=tenant_id)
        if body.command_type == "interrupt":
            result = await interrupt_session(
                session_id=session_id,
                req=InterruptRequest(**body.payload),
                context=context,
            )
        elif body.command_type == "stop":
            result = await stop_session_streaming(session_id=session_id, context=context)
        else:
            result = await resume_interrupted(
                session_id=session_id,
                payload=ResumeInterruptedRequest(**body.payload),
                context=context,
            )
    except ValidationError as exc:
        await fail_command(
            command_id=record.command_id,
            tenant_id=tenant_id,
            code="invalid_chat_command_payload",
            message=str(exc),
        )
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_chat_command_payload",
                "message": f"payload is not valid for command {body.command_type}",
            },
        ) from exc
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        await fail_command(
            command_id=record.command_id,
            tenant_id=tenant_id,
            code=str(detail.get("code") or f"chat_command_http_{exc.status_code}"),
            message=str(detail.get("message") or exc.detail),
        )
        raise
    except Exception as exc:
        await fail_command(
            command_id=record.command_id,
            tenant_id=tenant_id,
            code="chat_command_handler_failed",
            message=str(exc),
        )
        raise

    payload = result if isinstance(result, dict) else {"value": result}

    # 지시↔응답 연결 기록. 핸들러가 어느 실행/세대를 대상으로 삼았는지
    # 알려주면 그대로 커맨드 행에 찍는다. 2026-09-15 실측에서 24시간
    # 인터럽트 46건이 전부 NULL 이었고, 그래서 "이 지시가 어느 답변에
    # 반영됐나"에 DB 로 답할 방법이 없었다.
    def _stamp_uuid(value: Any) -> Optional[UUID]:
        if not value:
            return None
        try:
            return UUID(str(value))
        except (TypeError, ValueError):
            # 조용히 None 으로 되돌리면 이번 수정의 목적(NULL 원인 추적)이
            # 사라진다. 같은 증상을 처음부터 다시 디버깅하게 된다.
            logger.warning(
                "chat_command_stamp_bad_uuid value=%s", str(value)[:64]
            )
            return None

    stamp_execution_id = _stamp_uuid(payload.get("execution_id"))
    stamp_generation_id = _stamp_uuid(payload.get("generation_id"))

    # A handler that refused to do the work must not settle as ``succeeded``.
    # Clients branch on ``status`` first, so a refused resume was indistinguishable
    # from a real one and the user just watched a dead turn: on 2026-09-14, 293
    # resume commands settled ``succeeded`` while every one of them had been
    # refused for an exhausted retry budget.  Refusals that mean "another
    # generation already owns this turn" stay successful — that one is benign
    # and the live stream still delivers the answer.
    blocking_refusals = {
        "chat_resume_retry_budget_exhausted",
        "chat_resume_nothing_to_resume",
    }
    refusal_code = str(payload.get("code") or "")
    if payload.get("resumed") is False and refusal_code in blocking_refusals:
        settled = await fail_command(
            command_id=record.command_id,
            tenant_id=tenant_id,
            code=refusal_code,
            message=str(payload.get("message") or "resume was refused"),
            result=payload,
            execution_id=stamp_execution_id,
            generation_id=stamp_generation_id,
        )
        return settled.to_payload(replayed=False)

    settled = await complete_command(
        command_id=record.command_id,
        tenant_id=tenant_id,
        result=payload,
        execution_id=stamp_execution_id,
        generation_id=stamp_generation_id,
    )
    return settled.to_payload(replayed=False)


@router.get(
    "/chat/sessions/{session_id}/commands/{command_id}",
    response_model=ChatCommandOut,
    tags=["chat-session"],
)
async def get_chat_command(
    session_id: UUID,
    command_id: UUID,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """Read a command's durable state after a reconnect, restart, or slot switch.

    Read-only by construction: recovering an orphaned command is the explicit
    sweep below, never a side effect of this GET.
    """
    from app.services.chat_commands import ChatCommandError, get_command

    try:
        record = await get_command(
            command_id=command_id,
            tenant_id=UUID(_tenant_id(context)),
            session_id=session_id,
        )
    except ChatCommandError as exc:
        raise _chat_command_http_error(exc) from exc
    return record.to_payload()


@router.get(
    "/chat/executions/{execution_id}/generation",
    response_model=ChatGenerationOut,
    tags=["chat-session"],
)
async def get_execution_generation(
    execution_id: UUID,
    owner_epoch: Optional[str] = Query(None, pattern=r"^\d+$"),
    context: TenantContext = Depends(require_tenant_viewer),
):
    """Resolve the stable generation for an execution.

    Without ``owner_epoch`` this returns the newest generation.  With one it
    fails closed (409) when a newer epoch has already superseded it, which is
    how a stale writer learns it lost the fence.
    """
    from app.services.chat_commands import ChatCommandError, resolve_generation

    try:
        record = await resolve_generation(
            execution_id=execution_id,
            tenant_id=UUID(_tenant_id(context)),
            owner_epoch=owner_epoch,
        )
    except ChatCommandError as exc:
        raise _chat_command_http_error(exc) from exc
    return record.to_payload()


@router.post(
    "/chat/commands/recover",
    response_model=ChatCommandRecoveryOut,
    tags=["chat-session"],
)
async def recover_chat_commands(
    limit: int = Query(50, ge=1, le=500),
    grace_seconds: int = Query(900, ge=60, le=86400),
    context: TenantContext = Depends(require_tenant_admin),
):
    """Explicit sweep that settles commands whose owning process disappeared."""
    del context
    from app.services.chat_commands import recover_orphaned_commands

    return await recover_orphaned_commands(limit=limit, grace_seconds=grace_seconds)


@router.get("/chat/sessions/{session_id}/streaming-status", response_model=StreamingStatusOut, tags=["chat-session"])
async def get_streaming_status(
    session_id: UUID,
    acked_completion_token: Optional[str] = None,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """Read the legacy status projection without triggering durable repair.

    The projection still inspects a ``streaming_placeholder`` but leaves stale
    execution settlement to the explicit fenced worker.
    """
    tenant_id = _tenant_id(context)
    if not await svc.get_session(str(session_id), tenant_id=tenant_id):
        raise _NOT_FOUND("session")
    cached_status = svc.get_streaming_status(
        str(session_id), acked_completion_token=acked_completion_token
    )
    from app.services.chat_read_model import (
        ChatReadModelError,
        get_streaming_status_projection,
    )

    try:
        projected = await get_streaming_status_projection(
            session_id=session_id,
            tenant_id=UUID(tenant_id),
            cached_status=cached_status,
            has_live_runtime=_has_live_streaming_runtime(session_id, cached_status),
            acked_completion_token=acked_completion_token,
        )
    except ChatReadModelError as exc:
        if exc.status_code == 404:
            raise _NOT_FOUND("session") from exc
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    return await _finalize_streaming_status(session_id, projected)


async def _get_streaming_status_legacy_repairing(
    session_id: UUID,
    acked_completion_token: Optional[str] = None,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """세션의 AI 응답 생성 상태 조회 (세션 이동 후 돌아왔을 때 '생성 중' 표시용).

    메모리에 상태가 없을 때 DB에서 streaming_placeholder 존재 여부도 확인
    (서버 재시작으로 메모리 유실된 경우 대비).
    서버 재시작 후 recovered 메시지가 있으면 just_completed+recovered=True 반환
    (클라이언트가 메시지를 다시 로드하도록 트리거).
    응답에는 revision 필드가 포함되며, 클라이언트는 이전 값과 같으면 /messages 재조회를 생략할 수 있다.

    acked_completion_token: 이전 응답에서 받은 completion_token 값. 전달하면 이후 just_completed=False 반환(one-shot ack).
    """
    if not await svc.get_session(str(session_id), tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")

    def _looks_terminal_interrupt(content: str) -> bool:
        content = str(content or "")
        return (
            "최신 지시를 우선 처리" in content
            or "중단 처리되었습니다" in content
            or "응답 생성이 중단" in content
        )

    status = svc.get_streaming_status(str(session_id), acked_completion_token=acked_completion_token)
    memory_terminal_status = None
    if status:
        if status.get("is_streaming"):
            if not _looks_terminal_interrupt(status.get("partial_content", "")):
                return await _finalize_streaming_status(session_id, status)
            memory_terminal_status = {
                **status,
                "is_streaming": False,
                "just_completed": False,
            }
        elif status.get("just_completed"):
            memory_terminal_status = status
    _has_live_runtime = _has_live_streaming_runtime(session_id, status)
    # 메모리에 없으면 DB에서 placeholder 확인 (5분 이내만 유효)
    try:
        from app.core.db_pool import get_pool
        pool = get_pool()
        async with pool.acquire() as conn:
            execution_row = await conn.fetchrow(
                """
                SELECT te.id::text AS execution_id,
                       te.status,
                       te.last_event_id,
                       te.updated_at,
                       EXTRACT(EPOCH FROM (NOW() - te.updated_at))::int AS updated_age_seconds,
                       EXTRACT(EPOCH FROM (NOW() - te.started_at))::int AS started_age_seconds,
                       (te.updated_at > NOW() - interval '5 minutes') AS updated_recently,
                       te.completed_at,
                       (te.owner_instance IS NOT NULL AND te.lease_expires_at > NOW()) AS lease_valid,
                       am.id::text AS final_message_id,
                       am.intent AS final_message_intent,
                       COALESCE(am.is_hidden, FALSE) AS final_message_hidden,
                       am.model_used AS assistant_model_used,
                       COALESCE(um.content, '') AS user_content,
                       pj.job_id AS pipeline_job_id,
                       pj.status AS pipeline_job_status,
                       pm.id::text AS placeholder_id,
                       CASE
                           WHEN te.status IN ('running', 'retrying') THEN COALESCE(pm.content, am.content)
                           ELSE COALESCE(am.content, pm.content)
                       END AS partial_content,
                       CASE
                           WHEN te.status IN ('running', 'retrying') THEN COALESCE(pm.tools_called, am.tools_called)
                           ELSE COALESCE(am.tools_called, pm.tools_called)
                       END AS tools_called
                FROM chat_sessions s
                LEFT JOIN chat_turn_executions te
                  ON te.id = COALESCE(
                      s.current_execution_id,
                      (
                          SELECT te_latest.id
                          FROM chat_turn_executions te_latest
                          WHERE te_latest.session_id = s.id
                            AND (
                                te_latest.status IN ('running', 'retrying')
                                OR (
                                    te_latest.status = 'completed'
                                    AND te_latest.completed_at IS NOT NULL
                                    AND te_latest.updated_at > NOW() - interval '5 minutes'
                                    AND NOT EXISTS (
                                        SELECT 1
                                        FROM chat_messages newer_user
                                        WHERE newer_user.session_id = te_latest.session_id
                                          AND newer_user.role = 'user'
                                          AND newer_user.id IS DISTINCT FROM te_latest.user_message_id
                                          AND newer_user.created_at > te_latest.completed_at
                                    )
                                )
                            )
                          ORDER BY
                              CASE
                                  WHEN te_latest.status IN ('running', 'retrying') THEN 0
                                  ELSE 1
                              END,
                              te_latest.updated_at DESC
                          LIMIT 1
                      )
                  )
                LEFT JOIN chat_messages am
                  ON am.id = te.assistant_message_id
                LEFT JOIN chat_messages um
                  ON um.id = te.user_message_id
                LEFT JOIN LATERAL (
                    SELECT job_id, status
                    FROM pipeline_jobs
                    WHERE COALESCE(um.content, '') LIKE '%' || job_id || '%'
                    ORDER BY updated_at DESC
                    LIMIT 1
                ) pj ON TRUE
                LEFT JOIN LATERAL (
                    SELECT id, content, tools_called
                    FROM chat_messages
                    WHERE execution_id = te.id
                      AND intent = 'streaming_placeholder'
                    ORDER BY created_at DESC
                    LIMIT 1
                ) pm ON TRUE
                WHERE s.id = $1
                """,
                session_id,
            )

            def _extract_tool_progress(tools_called) -> tuple[int, str]:
                """tools_called JSON에서 tool_count/last_tool 산출 (BUG #3).
                asyncpg는 jsonb를 str로 반환할 수 있어 list/str 양쪽 처리."""
                try:
                    tool_uses = [
                        t for t in svc.normalize_tool_events(tools_called)
                        if t.get("type") == "tool_use"
                    ]
                    last_tool = tool_uses[-1].get("tool_name", "") if tool_uses else ""
                    return len(tool_uses), last_tool
                except Exception:
                    return 0, ""

            if execution_row and execution_row["execution_id"]:
                _is_terminal_pipeline_review = (
                    execution_row["status"] in ("running", "retrying")
                    and str(execution_row["user_content"] or "").startswith("[시스템] Pipeline Runner 작업 AI 검수 요청")
                    and bool(execution_row["pipeline_job_status"])
                    and str(execution_row["pipeline_job_status"]) not in {
                        "queued",
                        "claimed",
                        "running",
                        "awaiting_approval",
                        "approved",
                        "deploying",
                        "restarting",
                    }
                )
                if _is_terminal_pipeline_review:
                    _execution_uuid = UUID(execution_row["execution_id"])
                    _job_id = str(execution_row["pipeline_job_id"] or "")
                    _job_status = str(execution_row["pipeline_job_status"] or "done")
                    _notice = f"Pipeline Runner 검수 작업은 이미 종료되었습니다. job={_job_id} status={_job_status}"
                    await conn.execute(
                        """
                        UPDATE chat_turn_executions
                        SET status = 'interrupted',
                            completed_at = COALESCE(completed_at, NOW()),
                            updated_at = NOW(),
                            error_message = COALESCE(error_message, 'terminal pipeline review settled by streaming-status')
                        WHERE id = $1
                          AND status IN ('running', 'retrying')
                        """,
                        _execution_uuid,
                    )
                    await conn.execute(
                        """
                        UPDATE chat_messages
                        SET content = $2,
                            intent = 'interrupted_partial',
                            model_used = 'interrupted',
                            edited_at = NOW()
                        WHERE execution_id = $1
                          AND intent = 'streaming_placeholder'
                        """,
                        _execution_uuid,
                        _notice,
                    )
                    await conn.execute(
                        """
                        UPDATE chat_sessions
                        SET current_execution_id = NULL,
                            updated_at = NOW()
                        WHERE id = $1
                          AND current_execution_id = $2
                        """,
                        session_id,
                        _execution_uuid,
                    )
                    return await _finalize_streaming_status(session_id, {
                        "is_streaming": False,
                        "just_completed": False,
                        **svc.stream_status_payload("completed"),
                        "content_length": len(_notice),
                        "token_count": 0,
                        "tool_count": 0,
                        "last_tool": "",
                        "execution_id": execution_row["execution_id"],
                        "last_event_id": execution_row["last_event_id"],
                        "final_message_id": execution_row["final_message_id"],
                        "final_message_ready": False,
                    }, conn)
                if (
                    execution_row["status"] in ("running", "retrying")
                    and execution_row["assistant_model_used"] in ("interrupted", "stopped")
                ):
                    # A saved interrupted partial is a message projection, not
                    # proof that its producer has stopped. In-place relay retry
                    # can still own this execution, including on the other slot.
                    # Status polling must never revoke that owner's lease or
                    # mutate its placeholder. Expired orphan recovery belongs
                    # to the lease-fenced recovery worker, not this GET request.
                    _producer_live = _has_live_runtime or bool(execution_row.get("lease_valid"))
                    _partial = execution_row["partial_content"] or ""
                    _tc, _lt = _extract_tool_progress(execution_row["tools_called"])
                    return await _finalize_streaming_status(session_id, {
                        "is_streaming": _producer_live,
                        "just_completed": False,
                        **svc.stream_status_payload(
                            "recovering" if _producer_live else "needs_continuation"
                        ),
                        "content_length": len(_partial),
                        "partial_content": _partial,
                        "token_count": 0,
                        "tool_count": _tc,
                        "last_tool": _lt,
                        "execution_id": execution_row["execution_id"],
                        "last_event_id": execution_row["last_event_id"],
                        "final_message_id": execution_row["final_message_id"],
                        "final_message_ready": False,
                    }, conn)
                if execution_row["status"] in ("running", "retrying"):
                    _settled = await _settle_stale_execution_for_recovery(
                        conn,
                        session_id,
                        execution_row,
                        has_live_runtime=_has_live_runtime,
                    )
                    if _settled:
                        return await _finalize_streaming_status(session_id, _settled, conn)
                    _partial = execution_row["partial_content"] or ""
                    if not _partial:
                        try:
                            from app.services import redis_stream as _redis_stream
                            _redis_partial, _redis_done = await _redis_stream.reconstruct_from_stream(
                                execution_row["execution_id"]
                            )
                            _redis_clean = svc._strip_streaming_progress_markers(_redis_partial or "")
                            if _redis_clean and svc._has_meaningful_partial_content(_redis_clean):
                                _restored_content = (
                                    _redis_clean
                                    + "\n\n⏳ _생성 중... (재연결 복구 중)_"
                                )
                                _restored_id = await conn.fetchval(
                                    """
                                    INSERT INTO chat_messages (
                                        session_id, execution_id, role, content,
                                        intent, model_used, tools_called,
                                        created_at, edited_at
                                    )
                                    VALUES (
                                        $1, $2, 'assistant', $3,
                                        'streaming_placeholder', 'streaming', '[]'::jsonb,
                                        NOW(), NOW()
                                    )
                                    ON CONFLICT (execution_id)
                                      WHERE intent = 'streaming_placeholder'
                                        AND execution_id IS NOT NULL
                                    DO UPDATE
                                      SET content = EXCLUDED.content,
                                          edited_at = NOW()
                                    RETURNING id
                                    """,
                                    session_id,
                                    UUID(execution_row["execution_id"]),
                                    _restored_content,
                                )
                                await conn.execute(
                                    """
                                    UPDATE chat_turn_executions
                                    SET assistant_message_id = COALESCE(assistant_message_id, $2),
                                        updated_at = NOW()
                                    WHERE id = $1
                                      AND status IN ('running', 'retrying')
                                    """,
                                    UUID(execution_row["execution_id"]),
                                    _restored_id,
                                )
                                await conn.execute(
                                    """
                                    UPDATE chat_sessions
                                    SET updated_at = NOW()
                                    WHERE id = $1
                                    """,
                                    session_id,
                                )
                                _partial = _restored_content
                                logger.warning(
                                    "streaming_status_restored_placeholder_from_redis session=%s execution=%s len=%s done=%s",
                                    str(session_id)[:8],
                                    execution_row["execution_id"][:8],
                                    len(_redis_clean),
                                    _redis_done,
                                )
                        except Exception as _restore_err:
                            logger.warning(
                                "streaming_status_redis_restore_failed session=%s execution=%s error=%s",
                                str(session_id)[:8],
                                execution_row["execution_id"][:8],
                                str(_restore_err)[:160],
                            )
                    _restored_anchor = None
                    if not execution_row["placeholder_id"]:
                        _restored_anchor = await _ensure_running_placeholder_anchor(
                            conn,
                            session_id,
                            execution_row["execution_id"],
                            partial_content=_partial,
                            tools_called=execution_row["tools_called"],
                            last_event_id=execution_row["last_event_id"],
                        )
                        if _restored_anchor:
                            _partial = _restored_anchor["content"] or _partial
                            execution_row = dict(execution_row)
                            execution_row["tools_called"] = _restored_anchor["tools_called"]
                            execution_row["placeholder_id"] = str(_restored_anchor["id"])
                    _placeholder_id = execution_row["placeholder_id"] or (
                        str(_restored_anchor["id"]) if _restored_anchor else None
                    )
                    _tc, _lt = _extract_tool_progress(execution_row["tools_called"])
                    _status_name = (
                        "recovering"
                        if execution_row["status"] == "retrying"
                        else ("tool_running" if _tc > 0 else "generating")
                    )
                    return await _finalize_streaming_status(session_id, {
                        "is_streaming": True,
                        "just_completed": False,
                        **svc.stream_status_payload(_status_name),
                        "content_length": len(_partial),
                        "tool_count": _tc,
                        "last_tool": _lt,
                        "partial_content": _partial,
                        "execution_id": execution_row["execution_id"],
                        "last_event_id": execution_row["last_event_id"],
                        "placeholder_message_id": _placeholder_id,
                        "placeholder_ready": bool(_placeholder_id or str(_partial or "").strip()),
                        "final_message_id": execution_row["final_message_id"],
                        "final_message_ready": False,
                    }, conn)
                await conn.execute(
                    """
                    UPDATE chat_sessions
                    SET current_execution_id = NULL,
                        updated_at = NOW()
                    WHERE id = $1
                      AND current_execution_id = $2
                    """,
                    session_id,
                    UUID(execution_row["execution_id"]),
                )
                _finished_recently = (
                    execution_row["status"] == "completed"
                    and execution_row["updated_recently"]
                )
                if _finished_recently:
                    _tc, _lt = _extract_tool_progress(execution_row["tools_called"])
                    _completion_token = str(execution_row["execution_id"])
                    _final_message_ready = bool(
                        execution_row["final_message_id"]
                        and execution_row["final_message_intent"] != "streaming_placeholder"
                        and not execution_row["final_message_hidden"]
                        and (execution_row["partial_content"] or "").strip()
                        and not svc._looks_like_incomplete_progress_tail(
                            execution_row["partial_content"] or ""
                        )
                    )
                    _emit_just_completed = False
                    if _final_message_ready:
                        _emit_just_completed = svc.should_emit_completion_signal(
                            str(session_id),
                            _completion_token,
                            acked_completion_token,
                        )
                    return await _finalize_streaming_status(session_id, {
                        "is_streaming": False,
                        "just_completed": _emit_just_completed,
                        "completion_token": _completion_token if _emit_just_completed else None,
                        **svc.stream_status_payload(
                            "completed" if _final_message_ready else "finalizing",
                            auto_resume_seconds=None if _final_message_ready else 5,
                        ),
                        "content_length": len(execution_row["partial_content"] or ""),
                        "token_count": 0,
                        "tool_count": _tc,
                        "last_tool": _lt,
                        "execution_id": execution_row["execution_id"],
                        "last_event_id": execution_row["last_event_id"],
                        "final_message_id": execution_row["final_message_id"],
                        "final_message_ready": _final_message_ready,
                    }, conn)

            # A different API slot can still retain the prior turn's completed
            # in-memory snapshot while the new user message has already landed
            # in PostgreSQL.  Do not surface that stale snapshot during the
            # short user-message -> execution-row creation gap.
            if memory_terminal_status and memory_terminal_status.get("execution_id"):
                _memory_execution_id = UUID(str(memory_terminal_status["execution_id"]))
                _newer_user_exists = await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM chat_messages newer_user
                        JOIN chat_turn_executions old_execution
                          ON old_execution.id = $2
                        WHERE newer_user.session_id = $1
                          AND newer_user.role = 'user'
                          AND newer_user.id IS DISTINCT FROM old_execution.user_message_id
                          AND newer_user.created_at > COALESCE(
                              old_execution.completed_at,
                              old_execution.updated_at,
                              old_execution.started_at
                          )
                    )
                    """,
                    session_id,
                    _memory_execution_id,
                )
                if _newer_user_exists:
                    logger.info(
                        "streaming_status_ignored_previous_completion session=%s execution=%s",
                        str(session_id)[:8],
                        str(_memory_execution_id)[:8],
                    )
                    memory_terminal_status = None
                    status = None

            row = await conn.fetchrow(
                """
                SELECT id, content, tools_called, execution_id::text AS execution_id
                FROM chat_messages
                WHERE session_id = $1
                  AND intent = 'streaming_placeholder'
                  AND created_at > NOW() - interval '5 minutes'
                ORDER BY created_at DESC LIMIT 1
                """,
                session_id,
            )
            if row:
                if not _has_live_runtime:
                    _settled_placeholder = await _settle_or_surface_orphan_placeholder(
                        conn,
                        session_id,
                        row,
                    )
                    if _settled_placeholder and _settled_placeholder.get("status"):
                        return await _finalize_streaming_status(
                            session_id,
                            _settled_placeholder["status"],
                            conn,
                        )
                _tc, _lt = _extract_tool_progress(row["tools_called"])
                return await _finalize_streaming_status(session_id, {
                    "is_streaming": True,
                    "just_completed": False,
                    **svc.stream_status_payload("generating"),
                    "content_length": len(row["content"] or ""),
                    "tool_count": _tc,
                    "last_tool": _lt,
                    "partial_content": row["content"] or "",
                    "execution_id": None,
                    "last_event_id": None,
                }, conn)
            # 5분 초과 stale placeholder 자동 정리
            await conn.execute(
                """
                UPDATE chat_messages
                SET intent = 'interrupted_partial',
                    model_used = 'interrupted',
                    edited_at = NOW()
                WHERE session_id = $1
                  AND intent = 'streaming_placeholder'
                  AND COALESCE(edited_at, created_at) <= NOW() - interval '5 minutes'
                  AND NOT EXISTS (
                      SELECT 1
                      FROM chat_turn_executions te
                      WHERE te.id = chat_messages.execution_id
                        AND te.status IN ('running', 'retrying')
                        AND te.completed_at IS NULL
                        AND te.updated_at > NOW() - interval '5 minutes'
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM chat_turn_executions te_done
                      WHERE te_done.id = chat_messages.execution_id
                        AND te_done.status = 'completed'
                        AND te_done.completed_at IS NOT NULL
                  )
                """,
                session_id,
            )
            # 서버 재시작 후 recovered 메시지 감지: 5분 이내 model_used='recovered' 메시지 존재 시
            # just_completed=True, recovered=True 반환 → 클라이언트가 메시지 리로드 수행
            recovered_row = await conn.fetchrow(
                f"""
                SELECT id
                FROM chat_messages
                WHERE session_id = $1
                  AND model_used IN ('recovered', 'recovered_from_redis')
                  AND created_at > NOW() - interval '5 minutes'
                  AND COALESCE(is_hidden, FALSE) = FALSE
                  AND intent IS DISTINCT FROM '_deleted_duplicate'
                  {svc._AUTO_MESSAGE_EXCLUDE_FILTER}
                ORDER BY created_at DESC
                LIMIT 1
                """,
                session_id,
            )
            if recovered_row:
                _completion_token = f"recovered:{recovered_row['id']}"
                _emit_just_completed = svc.should_emit_completion_signal(
                    str(session_id),
                    _completion_token,
                    acked_completion_token,
                )
                logger.info(
                    "streaming_status_recovered_detected session=%s",
                    str(session_id)[:8],
                )
                return await _finalize_streaming_status(session_id, {
                    "is_streaming": False,
                    "just_completed": _emit_just_completed,
                    "completion_token": _completion_token if _emit_just_completed else None,
                    "recovered": True,
                    **svc.stream_status_payload("completed"),
                    "content_length": 0,
                    "token_count": 0,
                    "tool_count": 0,
                    "last_tool": "",
                    "execution_id": None,
                    "last_event_id": None,
                    "final_message_id": str(recovered_row["id"]),
                    "final_message_ready": True,
                }, conn)
            interrupted_row = await conn.fetchrow(
                """
                SELECT te.id::text AS execution_id,
                       te.requested_model,
                       te.retry_count,
                       COALESCE(te.error_message, '') AS error_message,
                       am.id AS assistant_message_id,
                       COALESCE(am.content, '') AS partial_content,
                       COALESCE(um.content, '') AS last_user_msg
                FROM chat_turn_executions te
                JOIN chat_sessions s
                  ON s.id = te.session_id
                LEFT JOIN chat_messages am
                  ON am.id = te.assistant_message_id
                LEFT JOIN chat_messages um
                  ON um.id = te.user_message_id
                WHERE te.session_id = $1
                  AND te.status = 'interrupted'
                  AND te.updated_at > NOW() - INTERVAL '30 minutes'
                  AND te.retry_count < $2
                  AND COALESCE(um.content, '') <> ''
                  AND (
                    COALESCE(te.error_message, '') LIKE '%missing_done_event%'
                    OR COALESCE(te.error_message, '') LIKE '%completion_without_visible_final_message%'
                    OR COALESCE(te.error_message, '') LIKE '%background_producer_incomplete_exit%'
                    OR COALESCE(te.error_message, '') LIKE 'interrupted_auto_retry_scheduled:%'
                    OR COALESCE(te.error_message, '') = 'recovery_auto_retry_scheduled'
                    OR te.interrupt_category IN ('producer_incomplete', 'final_save_missing', 'completion_guard', 'completion_contract', 'watchdog_timeout', 'process_interrupt')
                    OR te.interruption_diagnostics->>'category' IN ('producer_incomplete', 'final_save_missing', 'completion_guard', 'completion_contract', 'watchdog_timeout', 'process_interrupt')
                  )
                  AND NOT EXISTS (
                    SELECT 1
                    FROM chat_turn_executions newer_te
                    JOIN chat_messages newer_am
                      ON newer_am.id = newer_te.assistant_message_id
                    WHERE newer_te.session_id = te.session_id
                      AND newer_te.started_at > te.started_at
                      AND newer_te.status = 'completed'
                      AND COALESCE(newer_am.is_hidden, FALSE) = FALSE
                  )
                ORDER BY te.updated_at DESC
                LIMIT 1
                """,
                session_id,
                svc._EXECUTION_RESUME_MAX_ATTEMPTS,
            )
            if interrupted_row:
                _clean_partial = svc._strip_streaming_progress_markers(interrupted_row["partial_content"] or "")
                _auto_retry_scheduled = await _schedule_recovery_auto_resume(
                    conn,
                    session_id,
                    UUID(interrupted_row["execution_id"]),
                    interrupted_row["assistant_message_id"],
                    _clean_partial,
                )
                return await _finalize_streaming_status(session_id, {
                    "is_streaming": bool(_auto_retry_scheduled),
                    "just_completed": False,
                    "auto_retry_scheduled": bool(_auto_retry_scheduled),
                    **svc.stream_status_payload(
                        "recovering" if _auto_retry_scheduled else "needs_continuation",
                        auto_resume_seconds=5 if _auto_retry_scheduled else None,
                    ),
                    "content_length": len(_clean_partial),
                    "token_count": 0,
                    "tool_count": 0,
                    "last_tool": "",
                    "partial_content": _clean_partial,
                    "execution_id": interrupted_row["execution_id"],
                    "last_event_id": None,
                    "placeholder_message_id": str(interrupted_row["assistant_message_id"]) if interrupted_row["assistant_message_id"] else None,
                    "placeholder_ready": bool(interrupted_row["assistant_message_id"] or _clean_partial),
                    "final_message_id": None,
                    "final_message_ready": False,
                }, conn)
            return await _finalize_streaming_status(
                session_id,
                memory_terminal_status or status or {"is_streaming": False},
                conn,
            )
    except Exception as e:
        logger.debug("streaming-status DB 조회 실패", error=str(e), session_id=str(session_id))
    return await _finalize_streaming_status(
        session_id,
        memory_terminal_status or status or {"is_streaming": False},
    )


@router.get("/chat/executions/{execution_id}/events", tags=["chat-session"])
async def execution_events(
    execution_id: UUID,
    last_event_id: Optional[str] = None,
    last_applied_event_id: Optional[str] = None,
    contract_version: Optional[str] = None,
    request: Request = None,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """execution 단위 SSE attach/replay."""
    execution = await svc.get_execution(str(execution_id), tenant_id=_tenant_id(context))
    if not execution:
        raise _NOT_FOUND("execution")
    negotiated = _chat_contract_version(request, contract_version)
    _last_id = _chat_resume_cursor(
        contract_version=negotiated,
        last_applied_event_id=last_applied_event_id,
        last_event_id=last_event_id,
        request=request,
    )

    from app.services.stream_worker import deliver_sse
    return StreamingResponse(
        deliver_sse(
            str(execution_id),
            last_event_id=_last_id,
            contract_version=negotiated,
            session_id=str(execution.get("session_id") or "") or None,
            execution_id=str(execution_id),
        ),
        media_type="text/event-stream",
        headers=_chat_stream_headers(
            negotiated,
            **{
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        ),
    )


@router.get("/chat/sessions/{session_id}/stream-resume", tags=["chat-session"])
async def stream_resume(
    session_id: UUID,
    offset: int = 0,
    message_id: Optional[str] = None,
    last_event_id: Optional[str] = None,
    last_applied_event_id: Optional[str] = None,
    contract_version: Optional[str] = None,
    execution_id: Optional[UUID] = None,
    request: Request = None,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """SSE 재연결: Last-Event-ID 또는 offset 기반으로 끊긴 지점부터 이어서 스트리밍.

    Phase4 워커분리: Redis Stream XREAD blocking으로 실시간 토큰 전달.
    Last-Event-ID가 있으면 Redis Stream에서 해당 지점 이후부터 XREAD.
    없으면 기존 offset 기반 fallback.
    """
    import asyncio
    import json

    sid = str(session_id)
    negotiated = _chat_contract_version(request, contract_version)
    active_execution = str(execution_id) if execution_id else None
    if execution_id:
        execution_meta = await svc.get_execution(
            str(execution_id),
            tenant_id=_tenant_id(context),
        )
        if (
            not execution_meta
            or str(execution_meta.get("session_id")) != sid
        ):
            raise _NOT_FOUND("execution")
    if not active_execution:
        try:
            current_execution = await svc.get_current_execution(sid, tenant_id=_tenant_id(context))
            if current_execution and current_execution.get("status") in ("running", "retrying"):
                active_execution = str(current_execution["id"])
        except Exception:
            active_execution = None
    if not active_execution:
        try:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as conn:
                _recent = await conn.fetchval(
                    """
                    SELECT te.id
                      FROM chat_turn_executions te
                      JOIN chat_sessions s ON s.id = te.session_id
                     WHERE te.session_id = $1
                       AND s.tenant_id = $2
                       AND te.created_at > now() - interval '30 minutes'
                     ORDER BY te.created_at DESC
                     LIMIT 1
                    """,
                    session_id,
                    UUID(_tenant_id(context)),
                )
                if _recent:
                    active_execution = str(_recent)
        except Exception:
            pass
    stream_id = active_execution or sid

    # Last-Event-ID 우선: 쿼리 파라미터 → HTTP 헤더
    _last_id = _chat_resume_cursor(
        contract_version=negotiated,
        last_applied_event_id=last_applied_event_id,
        last_event_id=last_event_id,
        request=request,
    )

    # Phase4: Last-Event-ID가 있으면 Redis Stream XREAD 기반 전송.
    # V2는 offset fallback을 사용하지 않고 snapshot/applied cursor 계약을 따른다.
    if negotiated == 2 or (_last_id and _last_id != "0"):
        from app.services.stream_worker import deliver_sse
        return StreamingResponse(
            deliver_sse(
                stream_id,
                last_event_id=_last_id,
                contract_version=negotiated,
                session_id=sid,
                execution_id=active_execution,
            ),
            media_type="text/event-stream",
            headers=_chat_stream_headers(
                negotiated,
                **{
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                    "Connection": "keep-alive",
                },
            ),
        )

    # Fallback: offset 기반 (레거시 호환 + Redis Stream 없는 경우)
    async def _generate():
        prev_len = offset
        while True:
            state = svc._streaming_state.get(sid)
            if not state:
                # Phase4: Redis Stream XREAD로 실시간 복구 시도 (dual-key: execution_id → session_id)
                _keys_to_try = [stream_id] if stream_id == sid else [stream_id, sid]
                for _try_key in _keys_to_try:
                    try:
                        from app.services.stream_worker import deliver_sse
                        _got_data = False
                        async for event in deliver_sse(_try_key, last_event_id="0"):
                            _got_data = True
                            yield event
                        if _got_data:
                            return
                    except Exception:
                        pass
                # Redis 실패 시 DB fallback
                from app.core.db_pool import get_pool
                try:
                    pool = get_pool()
                    async with pool.acquire() as conn:
                        ph_row = await conn.fetchrow(
                            "SELECT content FROM chat_messages WHERE session_id = $1 AND intent = 'streaming_placeholder' AND created_at > NOW() - interval '5 minutes' ORDER BY created_at DESC LIMIT 1",
                            session_id,
                        )
                        if ph_row:
                            yield f"data: {json.dumps({'type': 'resume_generating'})}\n\n"
                            return

                        if active_execution:
                            row = await conn.fetchrow(
                                """
                                SELECT id, content
                                FROM chat_messages
                                WHERE execution_id = $1
                                  AND role = 'assistant'
                                  AND intent IS DISTINCT FROM 'streaming_placeholder'
                                ORDER BY created_at DESC LIMIT 1
                                """,
                                UUID(active_execution),
                            )
                        elif message_id:
                            row = await conn.fetchrow(
                                """
                                SELECT id, content
                                FROM chat_messages
                                WHERE session_id = $1
                                  AND id = $2
                                  AND role = 'assistant'
                                  AND intent IS DISTINCT FROM 'streaming_placeholder'
                                LIMIT 1
                                """,
                                session_id,
                                UUID(message_id),
                            )
                        else:
                            row = None
                        if row and row["content"]:
                            if message_id and str(row["id"]) != message_id:
                                yield f"data: {json.dumps({'type': 'resume_generating'})}\n\n"
                                return
                            remaining = row["content"][prev_len:]
                            if remaining:
                                yield f"data: {json.dumps({'type': 'delta', 'content': remaining})}\n\n"
                        else:
                            yield f"data: {json.dumps({'type': 'resume_unavailable', 'reason': 'no_execution_scoped_response'})}\n\n"
                            return
                except Exception:
                    yield f"data: {json.dumps({'type': 'resume_unavailable', 'reason': 'db_fallback_error'})}\n\n"
                    return
                yield f"data: {json.dumps({'type': 'resume_done'})}\n\n"
                return

            content = state.get("content", "")
            is_done = state.get("completed", False)

            if len(content) > prev_len:
                delta = content[prev_len:]
                prev_len = len(content)
                yield f"data: {json.dumps({'type': 'delta', 'content': delta})}\n\n"

            if is_done:
                yield f"data: {json.dumps({'type': 'resume_done'})}\n\n"
                return

            yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
            await asyncio.sleep(0.5)

    response_stream = _generate()
    if negotiated == 2:
        from app.services.chat_protocol import adapt_sse_stream

        response_stream = adapt_sse_stream(
            response_stream,
            session_id=sid,
            execution_id=active_execution,
        )
    return StreamingResponse(
        response_stream,
        media_type="text/event-stream",
        headers=_chat_stream_headers(
            negotiated,
            **{
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        ),
    )


@router.get("/chat/sessions/{session_id}/last-response", tags=["chat-session"])
async def get_last_response(
    session_id: UUID,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """Read the legacy recovery projection without updating execution/message rows.

    ``_settle_stale_execution_for_recovery`` remains available to command and
    worker paths; a GET only reports that a fenced repair is required.
    """
    tenant_id = _tenant_id(context)
    if not await svc.get_session(str(session_id), tenant_id=tenant_id):
        raise _NOT_FOUND("session")
    from app.services.chat_read_model import ChatReadModelError, get_last_response_projection

    try:
        return await get_last_response_projection(
            session_id=session_id,
            tenant_id=UUID(tenant_id),
            has_live_runtime=_has_live_streaming_runtime(session_id),
        )
    except ChatReadModelError as exc:
        if exc.status_code == 404:
            raise _NOT_FOUND("session") from exc
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


async def _get_last_response_legacy_repairing(
    session_id: UUID,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """SSE 끊김 시 마지막 AI 응답 복구용.

    클라이언트가 네트워크 끊김 후 서버에서 완성된 응답이 있는지 확인.
    """
    if not await svc.get_session(str(session_id), tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")
    from app.core.db_pool import get_pool
    _has_live_runtime = _has_live_streaming_runtime(session_id)
    pool = get_pool()
    async with pool.acquire() as conn:
        current_execution = await conn.fetchrow(
            """
            SELECT te.id::text AS execution_id,
                   te.status,
                   te.assistant_message_id,
                   te.last_event_id,
                   te.updated_at,
                   EXTRACT(EPOCH FROM (NOW() - te.updated_at))::int AS updated_age_seconds,
                   EXTRACT(EPOCH FROM (NOW() - te.started_at))::int AS started_age_seconds,
                   (te.updated_at > NOW() - interval '5 minutes') AS updated_recently,
                   (te.owner_instance IS NOT NULL AND te.lease_expires_at > NOW()) AS lease_valid,
                   pm.id::text AS placeholder_id,
                   CASE
                       WHEN te.status IN ('running', 'retrying') THEN COALESCE(pm.content, am.content)
                       ELSE COALESCE(am.content, pm.content)
                   END AS partial_content,
                   CASE
                       WHEN te.status IN ('running', 'retrying') THEN COALESCE(pm.tools_called, am.tools_called)
                       ELSE COALESCE(am.tools_called, pm.tools_called)
                   END AS tools_called
            FROM chat_sessions s
            LEFT JOIN chat_turn_executions te
              ON te.id = COALESCE(
                  s.current_execution_id,
                  (
                      SELECT te_latest.id
                      FROM chat_turn_executions te_latest
                      WHERE te_latest.session_id = s.id
                        AND te_latest.status IN ('running', 'retrying')
                      ORDER BY te_latest.updated_at DESC
                      LIMIT 1
                  )
              )
            LEFT JOIN chat_messages am
              ON am.id = te.assistant_message_id
            LEFT JOIN LATERAL (
                SELECT id, content, tools_called
                FROM chat_messages
                WHERE execution_id = te.id
                  AND intent = 'streaming_placeholder'
                ORDER BY created_at DESC
                LIMIT 1
            ) pm ON TRUE
            WHERE s.id = $1
            """,
            session_id,
        )
        if current_execution and current_execution["status"] in ("running", "retrying"):
            _settled = await _settle_stale_execution_for_recovery(
                conn,
                session_id,
                current_execution,
                has_live_runtime=_has_live_runtime,
            )
            if _settled:
                if _settled.get("auto_retry_scheduled"):
                    return {
                        "found": False,
                        "generating": True,
                        "recovering": True,
                        "execution_id": _settled.get("execution_id"),
                        "last_event_id": _settled.get("last_event_id"),
                    }
                current_execution = None
            else:
                if not current_execution["placeholder_id"]:
                    await _ensure_running_placeholder_anchor(
                        conn,
                        session_id,
                        current_execution["execution_id"],
                        partial_content=current_execution["partial_content"] or "",
                        tools_called=current_execution["tools_called"],
                        last_event_id=current_execution["last_event_id"],
                    )
                return {"found": False, "generating": True}

        if current_execution and current_execution["status"] == "completed":
            await conn.execute(
                """
                UPDATE chat_sessions
                SET current_execution_id = NULL,
                    updated_at = NOW()
                WHERE id = $1
                  AND current_execution_id = $2
                """,
                session_id,
                UUID(current_execution["execution_id"]),
            )

        if current_execution and current_execution["status"] in ("running", "retrying"):
            return {"found": False, "generating": True}

        # streaming_placeholder가 존재하면 보통 생성 중이다. 단, live runtime이
        # 없으면 DB에 저장된 내용을 화면에서 숨기지 말고 보존 응답으로 승격한다.
        placeholder_row = await conn.fetchrow(
            """
            SELECT id, content, tools_called, execution_id::text AS execution_id
            FROM chat_messages
            WHERE session_id = $1
              AND intent = 'streaming_placeholder'
              AND created_at > NOW() - interval '5 minutes'
            ORDER BY created_at DESC LIMIT 1
            """,
            session_id,
        )
        if placeholder_row and _has_live_runtime:
            return {"found": False, "generating": True}
        if placeholder_row:
            _settled_placeholder = await _settle_or_surface_orphan_placeholder(
                conn,
                session_id,
                placeholder_row,
            )
            if _settled_placeholder and _settled_placeholder.get("found"):
                return {
                    "found": True,
                    "generating": False,
                    "message": _settled_placeholder["message"],
                }

        latest_user = await conn.fetchrow(
            """
            SELECT id, created_at
            FROM chat_messages
            WHERE session_id = $1
              AND role = 'user'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            session_id,
        )
        row = await conn.fetchrow(
            """
            SELECT m.id::text, m.content, m.model_used, m.created_at, m.created_at::text AS created_at_text,
                   m.intent, m.execution_id::text AS execution_id
            FROM chat_messages m
            LEFT JOIN chat_turn_executions te
              ON te.id = m.execution_id
            WHERE m.session_id = $1
              AND m.role = 'assistant'
              AND m.intent IS DISTINCT FROM 'streaming_placeholder'
              AND COALESCE(m.intent, '') NOT IN ('auto_reaction', 'system_trigger')
              AND (
                $2::uuid IS NULL
                OR te.user_message_id = $2::uuid
                OR m.created_at > $3::timestamptz
              )
            ORDER BY m.created_at DESC LIMIT 1
            """,
            session_id,
            latest_user["id"] if latest_user else None,
            latest_user["created_at"] if latest_user else None,
        )
    if not row:
        return {"found": False}
    if latest_user and row["created_at"] < latest_user["created_at"]:
        return {"found": False, "generating": False}
    return {
        "found": True,
        "message": {
            "id": row["id"],
            "session_id": str(session_id),
            "role": "assistant",
            "content": row["content"],
            "model_used": row["model_used"],
            "created_at": row["created_at_text"],
            "intent": row["intent"],
            "execution_id": row["execution_id"],
        },
    }


@router.get("/chat/sessions/{session_id}/documents", tags=["chat-session"])
async def session_documents(
    session_id: UUID,
    limit: int = Query(80, ge=1, le=300),
    context: TenantContext = Depends(require_tenant_member),
):
    """이 대화가 만든 **문서 파일** 목록.

    2026-09-14 대표님 지적: "아티팩트에 보고서탭이 있는데 용도가 다른듯해
    보고서로 저장된 파일명 리스트가 안나오더라".

    맞다. 아티팩트 탭은 `chat_artifacts` — **대화 안에서 만들어진 것**
    (차트·코드 블록·이미지)을 모은다. 담당이 `write_remote_file` 로 파일에
    쓴 보고서는 거기 안 들어간다. 두 경로가 이어져 있지 않다.

    그런데 기록은 남아 있다. `chat_messages.tools_called` 에 도구 이름과
    파일 경로가 함께 들어간다(오늘 아침에 고쳤다 — 그 전에는 도구 이름만
    저장돼 경로를 알 수 없었다).

    **새 저장소를 만들지 않는다.** 이미 있는 것을 모은다.

    2026-09-15 보강. 위 한 경로만으로는 목록이 **비어 있었다**. 두 가지가
    겹쳤다.

    1. `tool_input` 이 비어 저장되는 턴이 있다. 실측(최근 3일)
       intent=execute 는 tool_use 2,505건 중 2,505건(100%)이 `{}` 였고,
       status_check 는 3,133건 중 4건(0.1%)이었다. 도구를 써도 경로가
       남지 않는다.
    2. 문서를 만드는 경로가 그 두 도구만이 아니다. run_remote_command 의
       heredoc/tee, Pipeline Runner, 서브에이전트가 만든다.

    그래서 도구 입력·**도구 결과 본문**·워크스페이스 원장·러너 산출물 넷을
    합친다. 수집 로직은 `app/services/session_documents.py` 에 있다.
    """
    from app.services.session_documents import collect_session_documents

    return await collect_session_documents(session_id, limit=limit)


@router.get("/chat/timing", tags=["chat-session"])
async def chat_timing(
    hours: int = Query(24, ge=1, le=168),
    session_id: str = Query(""),
    context: TenantContext = Depends(require_tenant_member),
):
    """채팅 턴의 구간별 소요. **중앙값과 90분위**로 준다.

    평균은 긴 꼬리에 끌려가 실제 체감과 멀어진다 — 한 턴이 10분 걸리면
    평균이 통째로 흔들린다.
    """
    from app.services.turn_timing import recent_summary

    return await recent_summary(hours=hours, session_id=session_id)


@router.post("/chat/sessions/{session_id}/stop", tags=["chat-session"])
async def stop_session_streaming(
    session_id: UUID,
    context: TenantContext = Depends(require_tenant_member),
):
    """세션의 진행 중인 AI 응답 생성을 강제 중단.

    현재까지 생성된 내용과 도구 호출 수를 반환.
    프론트엔드 '중단' 버튼에서 호출하여 백엔드 프로세스까지 완전히 중단.
    """
    if not await svc.get_session(str(session_id), tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")
    result = await svc.stop_session_streaming(str(session_id))
    return result


# ════════════════════════════════════════════════════════════════════════════════
# Interrupt (스트리밍 중 CEO 추가 지시)
# ════════════════════════════════════════════════════════════════════════════════

class InterruptRequest(BaseModel):
    content: str = Field(..., description="스트리밍 중 CEO가 추가로 보내는 지시")
    attachments: list[dict] = Field(default_factory=list, description="첨부파일 (이미지/PDF 등)")
    idempotency_key: Optional[str] = Field(
        default=None, max_length=128,
        description="같은 키로 재전송하면 새 지시를 만들지 않고 기존 접수를 돌려준다",
    )
    client_env: Optional[ClientEnv] = None

    @field_validator("client_env", mode="before")
    @classmethod
    def _coerce_client_env(cls, v: Any) -> Optional[ClientEnv]:
        return coerce_client_env(v)


async def _queue_send_as_interrupt(
    session_id: str,
    *,
    content: str,
    attachments: Any,
    idempotency_key: Optional[str],
    client_env: Optional[dict],
    context: TenantContext,
) -> Optional[dict[str, Any]]:
    """실행 중에 /chat/messages/send 로 온 지시를 추가 지시로 durable 접수한다.

    접수되면 interrupt_session 의 응답(message_id·state 포함)에 기존 필드
    status=interrupt_queued 를 더해 돌려주고, 접수되지 않으면(낡은 실행) None.
    """
    key = (idempotency_key or "").strip() or None
    if key and len(key) > 128:
        key = None
    req = InterruptRequest(
        content=content or "",
        attachments=attachments if isinstance(attachments, list) else [],
        idempotency_key=key,
        client_env=client_env,
    )
    result = await interrupt_session(UUID(session_id), req, context)
    if not result.get("queued"):
        return None
    return {**result, "status": "interrupt_queued", "session_id": session_id}


@router.post("/chat/sessions/{session_id}/interrupt", tags=["chat-session"])
async def interrupt_session(
    session_id: UUID,
    req: InterruptRequest,
    context: TenantContext = Depends(require_tenant_member),
):
    """스트리밍(AI 응답 생성) 중 CEO 추가 지시를 큐에 삽입.

    is_streaming() 상태일 때만 interrupt_queue에 push.
    아닐 때는 일반 메시지 전송 안내 반환.
    도구 루프 완료 시점에 model_selector.py가 has_interrupt() 체크 후 반영.
    AADS-FIX: 인터럽트 메시지를 DB에도 즉시 저장 (유실 방지)
    """
    sid = str(session_id)
    if not await svc.get_session(sid, tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")
    interrupt_client_env = req.client_env.model_dump() if req.client_env else None

    if is_streaming(sid):
        accepts_interrupt = False
        stale_reason = ""
        wait_reason = "none"
        try:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT te.id::text AS execution_id,
                           te.status,
                           te.error_message,
                           te.last_event_id,
                           EXTRACT(EPOCH FROM (NOW() - te.updated_at))::int AS updated_age_seconds,
                           EXTRACT(EPOCH FROM (NOW() - te.started_at))::int AS started_age_seconds,
                           COALESCE(pm.content, am.content, '') AS partial_content,
                           COALESCE(pm.tools_called, am.tools_called) AS tools_called
                    FROM chat_sessions s
                    LEFT JOIN chat_turn_executions te
                      ON te.id = COALESCE(
                          s.current_execution_id,
                          (
                              SELECT te_latest.id
                              FROM chat_turn_executions te_latest
                              WHERE te_latest.session_id = s.id
                                AND te_latest.status IN ('running', 'retrying')
                              ORDER BY te_latest.updated_at DESC
                              LIMIT 1
                          )
                      )
                    LEFT JOIN chat_messages am
                      ON am.id = te.assistant_message_id
                    LEFT JOIN LATERAL (
                        SELECT content, tools_called
                        FROM chat_messages
                        WHERE execution_id = te.id
                          AND intent = 'streaming_placeholder'
                        ORDER BY created_at DESC
                        LIMIT 1
                    ) pm ON TRUE
                    WHERE s.id = $1
                    """,
                    session_id,
                )
            if row and row["status"] in ("running", "retrying"):
                _clean_partial = svc._strip_streaming_progress_markers(row["partial_content"] or "")
                _tool_count, _last_tool = _extract_tool_progress(row["tools_called"])
                _has_progress = (
                    svc._has_meaningful_partial_content(_clean_partial)
                    or bool(row["last_event_id"])
                    or _tool_count > 0
                )
                _updated_age = int(row["updated_age_seconds"] or 0)
                _started_age = int(row["started_age_seconds"] or 0)
                _empty_stale = not _has_progress and _updated_age >= 150
                _hard_stale = _started_age >= 900 and _updated_age >= 120
                # 이 실행보다 나중에 만들어진 실행이 있으면, 아직 running 이어도
                # 세션의 현재 턴이 아니다. 하트비트가 계속 돌면 위의 두 조건은
                # 모두 빠져나가므로 나이로는 잡히지 않는다.
                #
                # 2026-09-13 세션 539a6086 실측: 08:51 실행이 running 인 동안
                # 09:00·09:23·09:25 실행이 시작되고 끝났고, 그 낡은 실행이
                # 13시간 반 동안 is_streaming 을 붙잡았다. 그 사이 CEO 가 보낸
                # 지시가 전부 "추가 지시"로 들어갔다 — 13시간 전에 버려진 턴에
                # 새 지시가 붙은 것이다. 화면이 "응답이 중단되었습니다, 다시
                # 보내주세요"라고 안내한 직후에도 그랬다.
                async with pool.acquire() as _sup_conn:
                    _superseded = await _sup_conn.fetchval(
                        """
                        SELECT EXISTS (
                            SELECT 1 FROM chat_turn_executions newer
                            WHERE newer.session_id = $1
                              AND newer.id <> $2::uuid
                              AND newer.created_at > (
                                  SELECT created_at FROM chat_turn_executions WHERE id = $2::uuid
                              )
                        )
                        """,
                        session_id,
                        row["execution_id"],
                    )
                accepts_interrupt = not (_empty_stale or _hard_stale or _superseded)
                wait_reason = _ilc.classify_wait_reason(
                    status=row["status"],
                    tool_events=svc.normalize_tool_events(row["tools_called"]),
                    has_output=svc._has_meaningful_partial_content(_clean_partial) or _tool_count > 0,
                    error_message=row.get("error_message"),
                )
                if not accepts_interrupt:
                    stale_reason = (
                        f"stale execution age={_started_age}s updated_age={_updated_age}s "
                        f"tools={_tool_count} last_tool={_last_tool} superseded={bool(_superseded)}"
                    )
            else:
                stale_reason = "no running DB execution"
        except Exception as e:
            stale_reason = f"DB execution check failed: {e}"
            accepts_interrupt = False

        if not accepts_interrupt:
            set_streaming(sid, False)
            logger.warning(
                "interrupt_rejected_stale_runtime session_id=%s reason=%s",
                sid,
                stale_reason,
            )
            return {
                "queued": False,
                "message": "현재 실행 중인 AI 응답이 DB 기준으로 없거나 오래되어 일반 메시지로 다시 전송해야 합니다.",
                "reason": stale_reason,
            }

        # DB에 즉시 저장 (유실 방지) — 스트리밍 중일 때만 저장.
        # The process-local queue is only a wake-up optimization: a durable DB
        # receipt must commit before the caller can observe queued=true.
        try:
            from app.core.db_pool import get_pool
            import json as _json
            pool = get_pool()
            async with pool.acquire() as conn:
                # 같은 idempotency_key 는 문구와 시간창에 상관없이 한 건이다.
                _idem_key = (req.idempotency_key or "").strip() or None
                duplicate_of = (
                    await _ilc.find_by_idempotency_key(conn, session_id, _idem_key)
                    if _idem_key else None
                )
                # 같은 문구를 연달아 보내면 화면은 한 건으로 접어 보여주는데
                # (page.tsx duplicatePending) POST 는 그대로 나가 행이 두 개
                # 생겼다. 2026-09-16 08:28:10·08:29:59 실측 — 동일 문구 2행,
                # 버블 1개. 실제로는 지시가 두 번 병합돼 들어간다.
                # 접두를 떼고 비교한다. 같은 지시라도 접두가 '[추가 지시]' 일 때와
                # '[추가 지시 · 12:26 KST]' 일 때가 있어(에이전트 경유) 문자열을
                # 통째로 맞추면 중복이 안 걸린다.
                #
                # 창은 30초가 아니라 2분이다. 2026-09-16 실측 중복쌍이
                # 12:24:54 / 12:26:26 으로 **92초** 벌어져 있어 30초로는 못 잡았다.
                # 진행 중 답변을 기다리다 다시 보내는 간격이 그 정도다.
                duplicate_of = duplicate_of or await conn.fetchval(
                    """
                    SELECT id
                      FROM chat_messages
                     WHERE session_id = $1
                       AND role = 'user'
                       AND regexp_replace(content, '^\\[[^\\]]*\\]\\s*', '') = $2
                       AND COALESCE(intent, '') IN ('', 'queued_interrupt')
                       AND created_at > NOW() - INTERVAL '120 seconds'
                     ORDER BY created_at DESC
                     LIMIT 1
                    """,
                    session_id,
                    (req.content or "").strip(),
                )
                target_execution_id = str(row["execution_id"]) if row and row["execution_id"] else None
                target_generation_id = None
                if duplicate_of:
                    interrupt_message_id = duplicate_of
                    receipt = await _ilc.get_receipt(conn, duplicate_of)
                    logger.info(
                        "interrupt_duplicate_suppressed",
                        session_id=sid,
                        message_id=str(duplicate_of),
                        content=req.content[:100],
                    )
                else:
                    if target_execution_id:
                        try:
                            target_generation_id = await conn.fetchval(
                                """
                                SELECT generation_id::text
                                  FROM chat_execution_generations
                                 WHERE execution_id = $1::uuid
                                   AND ended_at IS NULL
                                 ORDER BY attempt DESC
                                 LIMIT 1
                                """,
                                target_execution_id,
                            )
                        except Exception as _gen_err:
                            # 세대 조회는 표시용이다. 실패해도 접수는 확정할 수 있다.
                            logger.warning("interrupt_generation_lookup_failed session_id=%s error=%s",
                                           sid, str(_gen_err)[:160])
                    async with conn.transaction():
                        if _idem_key:
                            # 조회→INSERT 사이의 경쟁을 막는다. 락을 얻은 뒤 다시 보면, 먼저
                            # 커밋한 같은 키의 접수가 있을 때 새 행 없이 그것을 돌려준다.
                            await _ilc.lock_idempotency(conn, session_id, _idem_key)
                            duplicate_of = await _ilc.find_by_idempotency_key(conn, session_id, _idem_key)
                        if duplicate_of:
                            interrupt_message_id = duplicate_of
                            receipt = await _ilc.get_receipt(conn, duplicate_of)
                        else:
                            interrupt_message_id = await conn.fetchval(
                                """INSERT INTO chat_messages
                                   (session_id, role, content, intent, attachments, client_env)
                                   VALUES ($1, 'user', $2, 'queued_interrupt', $3::jsonb, $4::jsonb)
                                   RETURNING id""",
                                session_id,
                                f"[추가 지시] {req.content}",
                                _json.dumps(req.attachments or []),
                                client_env_json(interrupt_client_env),
                            )
                            updated = await conn.execute(
                                "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = NOW() WHERE id = $1",
                                session_id,
                            )
                            if updated != "UPDATE 1":
                                raise RuntimeError("interrupt receipt session update did not match")
                            receipt = await _ilc.record_receipt(
                                conn,
                                message_id=interrupt_message_id,
                                session_id=session_id,
                                content=req.content,
                                wait_reason=wait_reason,
                                execution_id=target_execution_id,
                                generation_id=target_generation_id,
                                owner_instance=svc._EXECUTION_OWNER_INSTANCE,
                                idempotency_key=_idem_key,
                            )
                    if duplicate_of:
                        logger.info("interrupt_duplicate_suppressed", session_id=sid,
                                    message_id=str(duplicate_of), content=req.content[:100])
                    else:
                        logger.info("interrupt_saved_to_db", session_id=sid, intent="queued_interrupt", content=req.content[:100])
        except Exception as e:
            logger.error("interrupt_db_save_failed", session_id=sid, error=str(e))
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "interrupt_receipt_failed",
                    "message": "추가 지시를 저장하지 못해 접수하지 않았습니다. 입력 내용을 확인한 뒤 다시 시도해 주세요.",
                    "queued": False,
                },
            ) from e

        if not duplicate_of:
            push_interrupt(
                sid,
                req.content,
                req.attachments if req.attachments else None,
                message_id=str(interrupt_message_id) if interrupt_message_id else None,
                client_env=interrupt_client_env,
            )
            logger.info("interrupt_queued", session_id=sid, content=req.content[:100],
                         attachments=len(req.attachments))

        # 접수 응답에 대상 실행/세대를 실어 보낸다. 내구성 커맨드 래퍼가 이
        # 값을 chat_commands 에 찍고(지시↔응답 연결), 프론트는 이 값으로
        # 지시 버블을 어느 응답 버블에 붙일지 판단한다.
        return {
            "queued": True,
            "duplicate": bool(duplicate_of),
            "message": (
                "같은 추가 지시가 방금 접수되어 있어 한 건으로 처리했습니다."
                if duplicate_of
                else "추가 지시가 현재 스트림 종료 전 또는 다음 도구 완료 시점에 반영됩니다."
            ),
            "message_id": str(interrupt_message_id) if interrupt_message_id else None,
            "command_id": str(interrupt_message_id) if interrupt_message_id else None,
            "state": (receipt or {}).get("state") or ("QUEUED" if target_execution_id else "RECEIVED"),
            "wait_reason": (receipt or {}).get("wait_reason") or wait_reason,
            "summary": (receipt or {}).get("summary") or _ilc.build_summary(req.content),
            "received_at": (receipt or {}).get("received_at"),
            "idempotency_key": _idem_key,
            "execution_id": target_execution_id,
            "generation_id": target_generation_id,
        }
    else:
        return {"queued": False, "message": "현재 AI가 응답 생성 중이 아닙니다. 일반 메시지로 전송하세요."}


@router.get("/chat/sessions/{session_id}/interrupt/status", tags=["chat-session"])
async def get_interrupt_status(
    session_id: UUID,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """세션의 추가 지시 상태 스냅샷 (DB 기준 — 새로고침·재연결·다른 슬롯에서 동일)."""
    if not await svc.get_session(str(session_id), tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")
    from app.core.db_pool import get_pool

    async with get_pool().acquire() as conn:
        items = await _ilc.fetch_snapshot(conn, session_id)
    return {"session_id": str(session_id), "interrupts": items}


class CancelInterruptRequest(BaseModel):
    message_ids: Optional[List[str]] = Field(default=None, max_length=50)


@router.post("/chat/sessions/{session_id}/interrupt/cancel", tags=["chat-session"])
async def cancel_queued_interrupts(
    session_id: UUID,
    payload: Optional[CancelInterruptRequest] = None,
    context: TenantContext = Depends(require_tenant_member),
):
    """아직 반영되지 않은 추가 지시를 무른다.

    화면의 "✕ 취소" 는 2026-09-16 까지 로컬 카운터만 지웠다. 서버 행과
    프로세스 큐는 그대로 남아, 취소했다고 생각한 지시가 그대로 답변에
    들어갔다. 취소는 화면에서 지우는 일이 아니라 접수를 무르는 일이다.

    이미 소비된 지시(interrupt_applied 이후)는 되돌리지 않는다 — 모델이
    이미 읽었다. 몇 건이 그랬는지 숫자로 돌려주고 화면이 그대로 말한다.
    """
    if not await svc.get_session(str(session_id), tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")

    sid = str(session_id)
    target_ids: list[UUID] = []
    if payload and payload.message_ids:
        for raw in payload.message_ids:
            try:
                target_ids.append(UUID(str(raw)))
            except (TypeError, ValueError):
                continue

    from app.core.db_pool import get_pool

    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            UPDATE chat_messages m
               SET intent = 'interrupt_cancelled',
                   edited_at = NOW()
             WHERE m.session_id = $1
               AND m.role = 'user'
               -- 접두로 고르지 않는다. 2026-09-17 실측: `content LIKE
               -- '[추가 지시%'` 가 대기 16건 중 11건을 놓쳤고 그중 7건이
               -- 대표님 지시(`[CEO 승인 …]`, `[CEO 지시 …]`)였다. 취소도
               -- 회수와 같은 기준이어야 화면 버튼이 실제로 듣는다.
               AND m.intent IN ('queued_interrupt', 'interrupt_needs_confirm')
               AND ($2::uuid[] IS NULL OR m.id = ANY($2::uuid[]))
               AND NOT EXISTS (
                   SELECT 1
                     FROM chat_turn_executions te
                    WHERE te.user_message_id = m.id
               )
         RETURNING m.id, m.content
            """,
            session_id,
            target_ids or None,
        )
        already_applied = await conn.fetchval(
            """
            SELECT COUNT(*)
              FROM chat_messages m
             WHERE m.session_id = $1
               AND m.role = 'user'
               AND COALESCE(m.intent, '') IN ('interrupt_applied', 'interrupt_completed', 'recovered_interrupt')
               AND ($2::uuid[] IS NULL OR m.id = ANY($2::uuid[]))
               AND m.created_at > NOW() - INTERVAL '30 minutes'
            """,
            session_id,
            target_ids or None,
        )

    if rows:
        try:
            async with pool.acquire() as state_conn:
                await _ilc.mark_cancelled(state_conn, session_id, [r["id"] for r in rows])
        except Exception as state_exc:
            # 취소는 이미 원문 행에 반영됐다. 상태 표시만 못 맞춘 것이다.
            logger.warning("interrupt_cancel_state_failed", session_id=sid, error=str(state_exc)[:160])

    contents = [str(r["content"] or "") for r in rows]
    from app.core.interrupt_queue import cancel_interrupts

    dropped = cancel_interrupts(sid, contents if target_ids else None)

    logger.info(
        "interrupt_cancelled",
        session_id=sid,
        cancelled=len(rows),
        queue_dropped=dropped,
        already_applied=int(already_applied or 0),
    )
    return {
        "cancelled": len(rows),
        "queue_dropped": dropped,
        "already_applied": int(already_applied or 0),
        "message_ids": [str(r["id"]) for r in rows],
    }


# 회수 대기 중인 지시의 intent 집합. 한 곳에 둔다 — 조회·반영·집계가 서로
# 다른 목록을 보면 "3건 있다" 고 띄워놓고 열면 비어 있는 일이 생긴다.
_INTERRUPT_PENDING_INTENTS = ("queued_interrupt", "interrupt_needs_confirm")

_KST = _dt_timezone(_dt_timedelta(hours=9))


def _to_kst_iso(value) -> Optional[str]:
    """DB 시각을 KST ISO 문자열로. 화면 시각은 항상 한국시간이다.

    이 서버의 로컬 타임존은 Europe/Berlin 이라 그대로 내려보내면 화면이
    8~9시간 어긋난다. TIMESTAMPTZ 인데도 offset 이 없는 값이 섞여 들어와
    한 번 어긋난 적이 있어, naive 는 UTC 로 보고 변환한다.
    """
    if value is None:
        return None
    if getattr(value, "tzinfo", None) is None:
        value = value.replace(tzinfo=_dt_timezone.utc)
    return value.astimezone(_KST).isoformat()


@router.get("/chat/sessions/{session_id}/interrupt/pending", tags=["chat-session"])
async def list_pending_interrupts(
    session_id: UUID,
    context: TenantContext = Depends(require_tenant_member),
):
    """아직 어느 답변에도 들어가지 않은 추가 지시를 돌려준다.

    2026-09-17 실측으로 16건이 최고 23시간 대기 중이었고, 그중 11건은 회수
    쿼리의 접두 조건에 걸리지 않아 영영 회수될 수 없었다. 화면이 이 목록을
    보고 건별로 [지금 반영] / [취소] 를 고르게 한다.
    """
    if not await svc.get_session(str(session_id), tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")

    from app.core.db_pool import get_pool

    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT m.id::text AS id,
                   m.content,
                   m.intent,
                   m.created_at,
                   EXTRACT(EPOCH FROM (NOW() - m.created_at))::bigint AS age_seconds
              FROM chat_messages m
             WHERE m.session_id = $1
               AND m.role = 'user'
               AND m.intent = ANY($2::text[])
               AND NOT EXISTS (
                   SELECT 1 FROM chat_turn_executions te WHERE te.user_message_id = m.id
               )
             ORDER BY m.created_at ASC
            """,
            session_id,
            list(_INTERRUPT_PENDING_INTENTS),
        )

    return {
        "session_id": str(session_id),
        "pending": [
            {
                "id": r["id"],
                "content": r["content"],
                "intent": r["intent"],
                # 시각은 항상 KST 로 내려보낸다. 서버 로컬이 Europe/Berlin 이라
                # 그대로 두면 화면이 8~9시간 어긋난다.
                "created_at_kst": _to_kst_iso(r["created_at"]),
                "age_seconds": int(r["age_seconds"] or 0),
                # 30분 안이면 다음 턴이 자동으로 먹는다. 그 밖은 확인이 필요하다.
                "needs_confirm": r["intent"] == "interrupt_needs_confirm",
            }
            for r in rows
        ],
        "total": len(rows),
    }


@router.post("/chat/sessions/{session_id}/interrupt/apply", tags=["chat-session"])
async def apply_pending_interrupts(
    session_id: UUID,
    payload: Optional[CancelInterruptRequest] = None,
    context: TenantContext = Depends(require_tenant_member),
):
    """대기 중인 지시를 "다음 응답에 반영" 으로 올린다.

    `interrupt_confirmed` 로 올려두면 `_fetch_persisted_interrupts` 가 나이와
    무관하게 집어간다. 30분 창은 **자동** 회수에만 거는 것이고, 대표님이
    화면에서 보고 직접 고른 것을 시간으로 다시 막을 이유가 없다.

    여기서 턴을 직접 시작하지는 않는다. 하루 지난 "배포해" 를 서버가 스스로
    실행하는 것과, 사람이 고른 것을 다음 대화에 얹는 것은 다른 일이다.
    """
    if not await svc.get_session(str(session_id), tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")

    target_ids: list[UUID] = []
    if payload and payload.message_ids:
        for raw in payload.message_ids:
            try:
                target_ids.append(UUID(str(raw)))
            except (TypeError, ValueError):
                continue

    from app.core.db_pool import get_pool

    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            """
            UPDATE chat_messages m
               SET intent = 'interrupt_confirmed',
                   edited_at = NOW()
             WHERE m.session_id = $1
               AND m.role = 'user'
               AND m.intent = ANY($2::text[])
               AND ($3::uuid[] IS NULL OR m.id = ANY($3::uuid[]))
               AND NOT EXISTS (
                   SELECT 1 FROM chat_turn_executions te WHERE te.user_message_id = m.id
               )
         RETURNING m.id::text AS id, m.content
            """,
            session_id,
            list(_INTERRUPT_PENDING_INTENTS),
            target_ids or None,
        )

    logger.info(
        "interrupt_confirmed_by_user",
        session_id=str(session_id)[:8],
        confirmed=len(rows),
    )
    return {
        "confirmed": len(rows),
        "message_ids": [r["id"] for r in rows],
        "note": "다음 응답에 반영됩니다.",
    }


class ResumeInterruptedRequest(BaseModel):
    model_override: Optional[str] = Field(default=None, max_length=100)
    reset_retry_count: bool = False


@router.post("/chat/sessions/{session_id}/resume", tags=["chat-session"])
async def resume_interrupted(
    session_id: UUID,
    payload: Optional[ResumeInterruptedRequest] = None,
    context: TenantContext = Depends(require_tenant_member),
):
    """서버 재시작으로 중단된 응답을 수동으로 이어서 생성 요청.

    streaming_placeholder가 남아있는 세션에서만 동작.
    이미 이어서 생성 중이면 중복 실행 방지.
    """
    if not await svc.get_session(str(session_id), tenant_id=_tenant_id(context)):
        raise _NOT_FOUND("session")
    from app.services.chat_service import (
        _EXECUTION_OWNER_INSTANCE,
        _archive_competing_stream_placeholder,
        _claim_execution_lease,
        _resume_single_stream,
        get_streaming_status,
    )
    import re

    sid = str(session_id)

    if not svc._is_local_active_api_slot():
        return {"resumed": False, "code": "chat_resume_inactive_slot", "retry_after_seconds": 5}

    # 이미 스트리밍 중이면 거부
    status = get_streaming_status(sid)
    existing_task = svc._active_bg_tasks.get(sid)
    if (status and status.get("is_streaming")) or (existing_task and not existing_task.done()):
        return {
            "resumed": False,
            "code": "chat_resume_already_streaming",
            "message": "이미 응답 생성 중입니다.",
        }

    # placeholder 확인
    from app.core.db_pool import get_pool
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT te.id::text AS execution_id,
                   te.status AS execution_status,
                   te.requested_model,
                   te.resume_model_override,
                   COALESCE(ph.id, te.assistant_message_id) AS placeholder_id,
                   COALESCE(ph.content, am.content, '') AS partial_content,
                   COALESCE(um.content, (
                       SELECT content FROM chat_messages
                       WHERE session_id = s.id AND role = 'user'
                       ORDER BY created_at DESC LIMIT 1
                   )) AS last_user_msg,
                   w.name AS workspace_name
            FROM chat_sessions s
            JOIN chat_workspaces w
              ON w.id = s.workspace_id
            LEFT JOIN chat_turn_executions te
              ON te.id = COALESCE(
                  s.current_execution_id,
                  (
                      SELECT te_latest.id
                      FROM chat_turn_executions te_latest
                      WHERE te_latest.session_id = s.id
                        AND te_latest.status IN ('running', 'retrying')
                      ORDER BY te_latest.updated_at DESC
                      LIMIT 1
                  )
              )
            LEFT JOIN chat_messages am
              ON am.id = te.assistant_message_id
            LEFT JOIN chat_messages um
              ON um.id = te.user_message_id
            LEFT JOIN LATERAL (
                SELECT id, content
                FROM chat_messages
                WHERE execution_id = te.id
                  AND intent = 'streaming_placeholder'
                ORDER BY created_at DESC LIMIT 1
            ) ph ON TRUE
            WHERE s.id = $1
              AND te.status IN ('running', 'retrying')
            LIMIT 1
            """,
            session_id,
        )
        if not row:
            row = await conn.fetchrow("""
                SELECT NULL::text AS execution_id, NULL::text AS execution_status,
                       NULL::text AS requested_model, NULL::text AS resume_model_override,
                       m.id AS placeholder_id, m.content AS partial_content,
                       (SELECT content FROM chat_messages
                        WHERE session_id = m.session_id AND role = 'user'
                        ORDER BY created_at DESC LIMIT 1) AS last_user_msg,
                       (SELECT name FROM chat_workspaces w
                        JOIN chat_sessions s ON s.workspace_id = w.id
                        WHERE s.id = m.session_id) AS workspace_name
                FROM chat_messages m
                WHERE m.session_id = $1 AND m.intent = 'streaming_placeholder'
                  AND m.execution_id IS NULL
                  AND NOT COALESCE(m.is_hidden, FALSE)
                  AND m.deleted_at IS NULL
                ORDER BY m.created_at DESC LIMIT 1
            """, session_id)
        if not row:
            row = await conn.fetchrow("""
                SELECT te.id::text AS execution_id,
                       te.status AS execution_status,
                       te.requested_model,
                       te.resume_model_override,
                       am.id AS placeholder_id,
                       am.content AS partial_content,
                       COALESCE(um.content, (
                           SELECT content FROM chat_messages
                           WHERE session_id = te.session_id AND role = 'user'
                           ORDER BY created_at DESC LIMIT 1
                       )) AS last_user_msg,
                       w.name AS workspace_name
                FROM chat_turn_executions te
                JOIN chat_sessions s ON s.id = te.session_id
                JOIN chat_workspaces w ON w.id = s.workspace_id
                JOIN chat_messages am ON am.id = te.assistant_message_id
                LEFT JOIN chat_messages um ON um.id = te.user_message_id
                WHERE te.session_id = $1
                  AND te.status = 'interrupted'
                  AND am.role = 'assistant'
                  AND am.intent IN (
                    'interrupted_partial',
                    'interruption_notice',
                    'regenerated',
                    'continued'
                  )
                  AND NOT COALESCE(am.is_hidden, FALSE)
                  AND am.deleted_at IS NULL
                  AND COALESCE(te.error_message, '') NOT LIKE '%superseded%'
                  AND COALESCE(te.error_message, '') NOT LIKE '%newer_user%'
                  AND length(trim(coalesce(am.content, ''))) > 0
                ORDER BY GREATEST(te.updated_at, COALESCE(am.edited_at, am.created_at)) DESC
                LIMIT 1
            """, session_id)
        session_current_model = await conn.fetchval(
            "SELECT current_model FROM chat_sessions WHERE id = $1",
            session_id,
        )

    if not row:
        return {
            "resumed": False,
            "code": "chat_resume_nothing_to_resume",
            "message": "중단된 응답이 없습니다.",
        }

    requested_override = (payload.model_override or "").strip() if payload else ""
    if not requested_override and not row["resume_model_override"]:
        _sess_model = str(session_current_model or "").strip()
        if _sess_model and _sess_model not in ("mixture", "auto"):
            requested_override = _sess_model
    reset_retry_count = bool(payload and payload.reset_retry_count)

    # Manual resume claims the lease but does not consume retry budget until
    # _resume_single_stream actually starts a model call.
    owner_epoch = None
    if row["execution_id"]:
        async with pool.acquire() as conn2:
            if await svc._execution_has_newer_user_message(conn2, sid, row["execution_id"]):
                return {
                    "resumed": False,
                    "code": "chat_resume_superseded",
                    "message": "더 최신 요청이 있어 이전 응답은 재개하지 않습니다.",
                }
            _cap_row = await conn2.fetchrow(
                """SELECT retry_count, error_message,
                          status = 'interrupted' AND completed_at > NOW() - INTERVAL '5 seconds'
                            AS resume_cooldown
                   FROM chat_turn_executions WHERE id = $1""",
                uuid.UUID(row["execution_id"]),
            )
            _rc = (_cap_row["retry_count"] if _cap_row else 0) or 0
            _err = (_cap_row["error_message"] if _cap_row else "") or ""
            if any(token in _err for token in ("superseded", "newer_user", "new_execution")):
                return {"resumed": False, "code": "chat_resume_superseded"}
            if _cap_row and _cap_row["resume_cooldown"]:
                return {"resumed": False, "code": "chat_resume_cooldown", "retry_after_seconds": 5}
            if _rc >= svc._EXECUTION_RESUME_MAX_ATTEMPTS and not reset_retry_count:
                return {
                    "resumed": False,
                    "code": "chat_resume_retry_budget_exhausted",
                    "message": f"재시도 한도 초과 (retry_count={_rc}). 재시도 초기화 후 다시 시도하세요.",
                    "can_reset_retry_count": True,
                }
            owner_epoch = await _claim_execution_lease(
                conn2,
                uuid.UUID(row["execution_id"]),
                status="retrying",
                error_message="manual_resume_claimed",
                # 사람이 버튼을 눌러 되살리는 자리다. epoch 상한은 자동 재개가
                # 무한히 도는 것을 막으려는 것이지, 수동 복구까지 막을 이유는 없다.
                allow_any_epoch=True,
            )
            if owner_epoch is None:
                return {
                    "resumed": False,
                    "code": "chat_resume_owned_elsewhere",
                    "message": "다른 서버에서 이미 응답 생성 중입니다.",
                }
            await _archive_competing_stream_placeholder(conn2, session_id, row["execution_id"])
            await conn2.execute(
                """
                UPDATE chat_turn_executions
                SET retry_count = CASE WHEN $4::boolean THEN 0 ELSE retry_count END,
                    status = 'retrying',
                    resume_model_override = CASE
                        WHEN $3::text = '' THEN resume_model_override
                        ELSE $3::text
                    END,
                    completed_at = NULL,
                    error_message = NULL,
                    updated_at = NOW()
                WHERE id = $1
                  AND status IN ('running', 'retrying', 'interrupted')
                  AND owner_instance = $2
                  AND owner_epoch = $5
                """,
                uuid.UUID(row["execution_id"]),
                _EXECUTION_OWNER_INSTANCE,
                requested_override,
                reset_retry_count,
                owner_epoch,
            )
            await conn2.execute(
                """
                UPDATE chat_sessions
                SET current_execution_id = $2,
                    updated_at = NOW()
                WHERE id = $1
                """,
                session_id,
                uuid.UUID(row["execution_id"]),
            )
            if row["placeholder_id"]:
                await conn2.execute(
                    """
                    UPDATE chat_messages
                    SET intent = 'streaming_placeholder',
                        model_used = 'streaming',
                        edited_at = NOW()
                    WHERE id = $1
                      AND role = 'assistant'
                      AND (
                        intent IN (
                          'interrupted_partial',
                          'interruption_notice',
                          'continued',
                          '_archived_partial'
                        )
                        OR model_used = 'interrupted'
                      )
                    """,
                    row["placeholder_id"],
                )

    partial = row["partial_content"] or ""
    clean_partial = re.sub(r'\n\n⏳ _.*?_$', '', partial, flags=re.DOTALL).strip()

    import asyncio
    task = asyncio.create_task(
        _resume_single_stream(
            sid, row["placeholder_id"], clean_partial,
            row["last_user_msg"] or "", row["workspace_name"] or "CEO",
            execution_id=row["execution_id"],
            requested_model=row["requested_model"],
            resume_model_override=requested_override or row["resume_model_override"],
            owner_epoch=owner_epoch,
        )
    )
    svc._active_bg_tasks[sid] = task
    return {
        "resumed": True,
        "message": "이어서 생성을 시작합니다. 잠시 후 채팅창을 확인하세요.",
        "requested_model": row["requested_model"],
        "resume_model_override": requested_override or row["resume_model_override"],
        # 재개도 어느 실행을 되살렸는지 남긴다 — 커맨드 행이 이 값을 받는다.
        "execution_id": str(row["execution_id"]) if row["execution_id"] else None,
    }


@router.post("/chat/messages/{message_id}/regenerate", tags=["chat-message"])
async def regenerate_message(
    message_id: UUID,
    request: Request,
    mode: str = "regenerate",
    contract_version: Optional[str] = Query(None),
    response_mode: Optional[str] = Query(None),
    context: TenantContext = Depends(require_tenant_member),
):
    """AI 응답 재생성 또는 이어서 생성. mode=continue: 중단 지점부터 이어서 생성.

    response_mode 를 명시하면 그 모드로, 생략하면 원 턴이 계획만(plan)이었을 때 plan 을 이어받고
    그 외에는 기존대로 quality 로 실행한다.
    """
    negotiated_contract = _chat_contract_version(request, contract_version)
    from app.core.db_pool import get_pool
    pool = get_pool()
    tenant_id = _tenant_id(context)

    async with pool.acquire() as conn:
        ai_msg = await conn.fetchrow(
            """
            SELECT m.id, m.session_id, m.role, m.created_at, m.content
            FROM chat_messages m
            WHERE m.id = $1
              AND m.tenant_id = $2::uuid
            """,
            message_id,
            tenant_id,
        )
        if not ai_msg:
            raise HTTPException(status_code=404, detail="message not found")
        if ai_msg["role"] != "assistant":
            raise HTTPException(status_code=400, detail="regenerate는 AI 응답에만 사용 가능")

        user_msg = await conn.fetchrow(
            """SELECT id, content, attachments, model_used FROM chat_messages
               WHERE session_id = $1
                 AND created_at < $2
                 AND tenant_id = $3::uuid
                 AND role = 'user'
               ORDER BY created_at DESC LIMIT 1""",
            ai_msg["session_id"], ai_msg["created_at"], tenant_id,
        )
        if not user_msg:
            raise HTTPException(status_code=404, detail="이전 사용자 메시지를 찾을 수 없습니다")

        session_current_model = await conn.fetchval(
            "SELECT current_model FROM chat_sessions WHERE id = $1",
            ai_msg["session_id"],
        )

        effective_response_mode = "quality"
        if response_mode and response_mode.strip():
            effective_response_mode = svc._normalize_response_mode(response_mode)
        else:
            try:
                origin_mode = await conn.fetchval(
                    """SELECT response_mode FROM chat_turn_executions
                       WHERE session_id = $1 AND user_message_id = $2
                       ORDER BY created_at DESC LIMIT 1""",
                    ai_msg["session_id"], user_msg["id"],
                )
            except Exception as origin_mode_err:
                from app.services import plan_mode_guard
                if plan_mode_guard.is_missing_mode_column_error(origin_mode_err):
                    origin_mode = None
                else:
                    # 원 턴이 계획만이었는지 확인하지 못하면 실행 허용으로 진행하지 않는다.
                    logger.warning("regenerate_origin_mode_lookup_failed", message_id=str(message_id), error=str(origin_mode_err)[:120])
                    origin_mode = "plan"
            if origin_mode == "plan":
                effective_response_mode = "plan"

        if mode == "continue":
            await conn.execute(
                "UPDATE chat_messages SET intent = 'continued' WHERE id = $1 AND tenant_id = $2::uuid",
                message_id,
                tenant_id,
            )
        else:
            await conn.execute(
                "UPDATE chat_messages SET intent = 'regenerated' WHERE id = $1 AND tenant_id = $2::uuid",
                message_id,
                tenant_id,
            )

    session_id_str = str(ai_msg["session_id"])
    content = svc._strip_internal_continuation_context(user_msg["content"])
    import json as _json
    attachments = _json.loads(user_msg["attachments"]) if user_msg["attachments"] else []

    if mode == "continue":
        content = "이어서 진행해"

    from app.services.tool_executor import current_chat_session_id
    current_chat_session_id.set(session_id_str)

    effective_model_override = None
    for _cand_model in (session_current_model, user_msg.get("model_used")):
        _cand_str = str(_cand_model or "").strip()
        if _cand_str and _cand_str not in ("mixture", "auto"):
            effective_model_override = _cand_str
            break

    raw_stream = svc.send_message_stream(
        session_id=session_id_str,
        content=content,
        attachments=attachments,
        model_override=effective_model_override,
        response_mode=effective_response_mode,
        reply_to_id=str(ai_msg["id"]),
    )
    bg_stream = svc.with_background_completion(raw_stream, session_id=session_id_str)
    response_stream = bg_stream
    if negotiated_contract == 2:
        from app.services.chat_protocol import adapt_sse_stream

        response_stream = adapt_sse_stream(bg_stream, session_id=session_id_str)
    return StreamingResponse(
        response_stream,
        media_type="text/event-stream",
        headers=_chat_stream_headers(
            negotiated_contract,
            **{
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
                "Transfer-Encoding": "chunked",
                "X-Stream-Session": session_id_str,
            },
        ),
    )


@router.put("/chat/messages/{message_id}/bookmark", response_model=MessageOut, tags=["chat-message"])
async def toggle_bookmark(
    message_id: UUID,
    context: TenantContext = Depends(require_tenant_member),
):
    """북마크 토글."""
    result = await svc.toggle_bookmark(str(message_id), tenant_id=_tenant_id(context))
    if not result:
        raise _NOT_FOUND("message")
    return result


@router.put("/chat/messages/{message_id}", response_model=MessageOut, tags=["chat-message"])
async def update_message(
    message_id: UUID,
    req: MessageUpdateRequest,
    context: TenantContext = Depends(require_tenant_member),
):
    """사용자 메시지 내용 수정 (방식A: 수정 후 재전송용)."""
    result = await svc.update_message(str(message_id), req.content, tenant_id=_tenant_id(context))
    if not result:
        raise _NOT_FOUND("message")
    return result


@router.post("/chat/messages/{message_id}/retract", tags=["chat-message"])
async def retract_message(
    message_id: UUID,
    context: TenantContext = Depends(require_tenant_member),
):
    """잘못 보낸 지시를 회수한다.

    삭제(`DELETE /chat/messages/{id}`)와 다르다. 삭제는 행만 지우고 진행 중인
    실행은 그대로 둔다 — 지운 뒤에도 그 턴이 계속 돌며 도구를 더 실행하고 새
    응답 버블을 만든다. 회수는 넷을 함께 한다.

    | 단계 | 내용 |
    |---|---|
    | ① | 그 지시로 시작된 실행을 `cancelled` 로 중단 |
    | ② | 지시와 답변을 **소프트 삭제**(`deleted_at`) — 되돌릴 수 있게 |
    | ③ | 딸린 대기 추가지시를 함께 무름 |
    | ④ | CLI 릴레이 세션 연결을 끊어 모델의 기억에서도 제거 |

    **이미 실행된 도구는 되돌리지 않는다.** 무엇이 실행됐는지
    `tools_already_run` 으로 돌려주고 화면이 그대로 알린다.
    """
    result = await svc.retract_user_message(str(message_id), tenant_id=_tenant_id(context))
    if not result.get("retracted"):
        raise _NOT_FOUND("message")
    return result


@router.delete("/chat/messages/{message_id}", tags=["chat-message"])
async def delete_message(
    message_id: UUID,
    context: TenantContext = Depends(require_tenant_member),
):
    """메시지 삭제 + 해당 AI 응답도 함께 삭제 (방식A: 수정재전송 시 기존 응답 제거)."""
    deleted = await svc.delete_message_and_response(str(message_id), tenant_id=_tenant_id(context))
    if not deleted:
        raise _NOT_FOUND("message")
    return {"status": "deleted", "deleted_count": deleted}


@router.get("/chat/messages/search", tags=["chat-message"])
async def search_messages(
    q: str = Query(..., min_length=1),
    workspace_id: Optional[UUID] = Query(None),
    limit: int = Query(20, le=100),
    context: TenantContext = Depends(require_tenant_viewer),
):
    """FTS 전문 검색."""
    results = await svc.search_messages(
        query=q,
        workspace_id=str(workspace_id) if workspace_id else None,
        limit=limit,
        tenant_id=_tenant_id(context),
    )
    return {"messages": results, "total": len(results)}


@router.get("/chat/messages/{message_id}", tags=["chat-message"])
async def get_message_detail(
    message_id: UUID,
    request: Request,
    response: Response,
    fields: str = Query("full", pattern="^(full|minimal)$"),
    contract_version: Optional[str] = Query(None),
    context: TenantContext = Depends(require_tenant_viewer),
):
    """단일 메시지 상세. fields=minimal 목록에서 도구박스/전체 본문을 lazy hydrate한다."""
    started_at = time.perf_counter()
    negotiated = _chat_contract_version(request, contract_version)
    if negotiated == 2:
        from app.services.chat_read_model import ChatReadModelError, get_message_v2

        try:
            result = await get_message_v2(
                message_id=message_id,
                tenant_id=UUID(_tenant_id(context)),
                user_id=_user_id(context),
                projection=fields,
            )
        except ChatReadModelError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
    else:
        result = await svc.get_message(
            str(message_id), fields=fields, tenant_id=_tenant_id(context)
        )
    if not result:
        raise _NOT_FOUND("message")
    if negotiated == 2:
        etag = (
            f'W/"chat-message:{message_id}:{result["content_version"]}:'
            f'{fields}:v2"'
        )
        cache_headers = {
            "ETag": etag,
            "Cache-Control": "private, no-cache",
            "Vary": (
                "Authorization, X-Chat-Contract-Version, "
                "X-AADS-Chat-Contract-Version"
            ),
            "X-Chat-Contract-Version": "2",
        }
        supplied_etags = {
            value.strip() for value in request.headers.get("if-none-match", "").split(",")
        }
        if etag in supplied_etags or "*" in supplied_etags:
            return Response(status_code=304, headers=cache_headers)
        response.headers.update(cache_headers)
    _set_message_response_headers(response, started_at, result)
    return result


# ─── P2-2: 대화 분기 (Branch) API ─────────────────────────────────────────────

@router.post("/chat/messages/{message_id}/branch", tags=["chat-message"])
async def create_branch(
    message_id: UUID,
    req: BranchCreateRequest,
    context: TenantContext = Depends(require_tenant_member),
):
    """특정 메시지 시점에서 새로운 분기 생성 — SSE 스트리밍 응답."""
    import uuid as _uuid
    from app.core.db_pool import get_pool

    pool = get_pool()
    tenant_id = _tenant_id(context)
    client_env = req.client_env.model_dump() if req.client_env else None
    async with pool.acquire() as conn:
        # 1) 분기 기준 메시지 조회
        origin_msg = await conn.fetchrow(
            """
            SELECT id, session_id, role, created_at
            FROM chat_messages
            WHERE id = $1
              AND tenant_id = $2::uuid
            """,
            message_id,
            tenant_id,
        )
        if not origin_msg:
            raise HTTPException(status_code=404, detail="메시지를 찾을 수 없습니다")

        session_id_str = str(origin_msg["session_id"])
        branch_id = _uuid.uuid4()

        # 2) 분기점 이전 메시지(자신 포함)만으로 히스토리 구성하여 user 메시지 저장
        branch_msg_id = await conn.fetchval(
            """INSERT INTO chat_messages
                (tenant_id, session_id, role, content, model_used, attachments, branch_id, branch_point_id)
            VALUES ($1::uuid, $2, 'user', $3, $4, $5::jsonb, $6, $7)
            RETURNING id""",
            tenant_id,
            origin_msg["session_id"],
            req.content,
            req.model_override,
            __import__("json").dumps(req.attachments or []),
            branch_id,
            message_id,
        )
        if client_env is not None:
            await conn.execute(
                "UPDATE chat_messages SET client_env = $3::jsonb WHERE id = $1 AND tenant_id = $2::uuid",
                branch_msg_id,
                tenant_id,
                client_env_json(client_env),
            )
        await conn.execute(
            "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = NOW() WHERE id = $1 AND tenant_id = $2::uuid",
            origin_msg["session_id"],
            tenant_id,
        )

    # 3) send_message_stream 호출 — branch_point 이전 히스토리만 사용
    from app.services.tool_executor import current_chat_session_id
    current_chat_session_id.set(session_id_str)

    raw_stream = svc.send_message_stream(
        session_id=session_id_str,
        content=req.content,
        attachments=req.attachments,
        model_override=req.model_override,
        response_mode=req.response_mode,
        branch_id=str(branch_id),
        branch_point_msg_id=str(message_id),
        client_env=client_env,
    )
    bg_stream = svc.with_background_completion(raw_stream, session_id=session_id_str)
    return StreamingResponse(
        bg_stream,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/chat/sessions/{session_id}/branches", tags=["chat-message"])
async def list_branches(
    session_id: UUID,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """세션 내 분기 목록 조회."""
    from app.core.db_pool import get_pool
    pool = get_pool()
    tenant_id = _tenant_id(context)
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT DISTINCT branch_id, branch_point_id,
                      MIN(created_at) AS branched_at,
                      (SELECT content FROM chat_messages m2
                       WHERE m2.branch_id = cm.branch_id
                         AND m2.role = 'user'
                         AND m2.tenant_id = $2::uuid
                       ORDER BY m2.created_at ASC LIMIT 1) AS first_message
               FROM chat_messages cm
               WHERE session_id = $1
                 AND tenant_id = $2::uuid
                 AND branch_id IS NOT NULL
               GROUP BY branch_id, branch_point_id
               ORDER BY MIN(created_at) DESC""",
            session_id,
            tenant_id,
        )
        return [
            {
                "branch_id": str(r["branch_id"]),
                "branch_point_id": str(r["branch_point_id"]),
                "branched_at": r["branched_at"].isoformat() if r["branched_at"] else None,
                "first_message": r["first_message"],
            }
            for r in rows
        ]


# ─── AADS-188D: Diff 승인 API ────────────────────────────────────────────────

_diff_approval_store: dict = {}  # (session_id, tool_use_id) -> action
_DIFF_STORE_MAX = 1000  # 메모리 누수 방지: 최대 항목 수


def _evict_diff_store():
    """1000개 초과 시 오래된 항목 절반 삭제 (삽입 순서 기반, Python 3.7+ dict 보장)."""
    if len(_diff_approval_store) > _DIFF_STORE_MAX:
        keys = list(_diff_approval_store.keys())
        for k in keys[: len(keys) // 2]:
            del _diff_approval_store[k]


@router.post("/chat/approve-diff", response_model=ApproveDiffOut, tags=["chat-message"])
async def approve_diff(req: ApproveDiffRequest):
    """
    코드 수정 diff 승인/거부. Monaco DiffEditor UI에서 Accept/Reject 시 호출.
    저장된 결정은 Agent SDK resume 시 참조 가능.
    """
    action = (req.action or "").strip().lower()
    if action not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="action must be 'approve' or 'reject'")
    key = (str(req.session_id), req.tool_use_id)
    _diff_approval_store[key] = action
    _evict_diff_store()
    logger.info("approve_diff", session_id=str(req.session_id), tool_use_id=req.tool_use_id, action=action)
    return ApproveDiffOut(success=True, action=action, message=f"Diff {action} recorded.")


def get_diff_decision(session_id: str, tool_use_id: str) -> Optional[str]:
    """Agent SDK 등에서 승인 여부 조회 (AADS-188D)."""
    return _diff_approval_store.get((session_id, tool_use_id))


# ════════════════════════════════════════════════════════════════════════════════
# Artifact
# ════════════════════════════════════════════════════════════════════════════════

@router.get("/chat/artifacts", response_model=List[ArtifactOut], response_model_by_alias=False, tags=["chat-artifact"])
async def get_artifacts(
    session_id: Optional[UUID] = Query(None),
    workspace_id: Optional[UUID] = Query(None),
    limit: int = Query(60, ge=1, le=100),
    offset: int = Query(0, ge=0),
    context: TenantContext = Depends(require_tenant_viewer),
):
    """세션 또는 워크스페이스 내 아티팩트 목록."""
    return await svc.list_artifacts(
        session_id=str(session_id) if session_id else None,
        workspace_id=str(workspace_id) if workspace_id else None,
        limit=limit,
        offset=offset,
        tenant_id=_tenant_id(context),
    )


@router.get("/chat/artifacts/{artifact_id}", response_model=ArtifactOut, response_model_by_alias=False, tags=["chat-artifact"])
async def get_artifact(
    artifact_id: UUID,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """아티팩트 상세."""
    result = await svc.get_artifact(str(artifact_id), tenant_id=_tenant_id(context))
    if not result:
        raise _NOT_FOUND("artifact")
    return result


@router.put("/chat/artifacts/{artifact_id}", response_model=ArtifactOut, response_model_by_alias=False, tags=["chat-artifact"])
async def update_artifact(
    artifact_id: UUID,
    req: ArtifactUpdate,
    context: TenantContext = Depends(require_tenant_member),
):
    """아티팩트 수정."""
    current = await svc.get_artifact(str(artifact_id), tenant_id=_tenant_id(context))
    if not current:
        raise _NOT_FOUND("artifact")
    metadata = current.get("metadata") or {}
    if metadata.get("subtype") == "directive_draft" and metadata.get("draft_id"):
        from app.services.directive_draft_service import (
            DraftConflictError,
            DraftNotFoundError,
            update_draft_from_artifact,
        )

        try:
            return await update_draft_from_artifact(
                tenant_id=_tenant_id(context),
                user_id=_user_id(context),
                artifact=current,
                title=req.title,
                content=req.content,
            )
        except DraftNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except DraftConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    result = await svc.update_artifact(str(artifact_id), req.model_dump(exclude_none=True), tenant_id=_tenant_id(context))
    if not result:
        raise _NOT_FOUND("artifact")
    return result


@router.delete("/chat/artifacts/{artifact_id}", tags=["chat-artifact"])
async def delete_artifact(
    artifact_id: UUID,
    context: TenantContext = Depends(require_tenant_member),
):
    """아티팩트 삭제."""
    deleted = await svc.delete_artifact(str(artifact_id), tenant_id=_tenant_id(context))
    if not deleted:
        raise _NOT_FOUND("artifact")
    return {"status": "deleted", "id": str(artifact_id)}


@router.post("/chat/artifacts/{artifact_id}/export", tags=["chat-artifact"])
async def export_artifact(
    artifact_id: UUID,
    req: ArtifactExportRequest,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """아티팩트 내보내기 (pdf/md/html)."""
    result = await svc.export_artifact(str(artifact_id), req.format, tenant_id=_tenant_id(context))
    if not result:
        raise _NOT_FOUND("artifact")
    return Response(
        content=result["content"],
        media_type=result["mime"],
        headers={"Content-Disposition": f'attachment; filename="{result["filename"]}"'},
    )


# ════════════════════════════════════════════════════════════════════════════════
# Drive
# ════════════════════════════════════════════════════════════════════════════════

@router.get("/chat/drive", response_model=List[DriveFileOut], tags=["chat-drive"])
async def list_drive(
    workspace_id: UUID = Query(...),
    context: TenantContext = Depends(require_tenant_viewer),
):
    """파일 목록."""
    return await svc.list_drive_files(str(workspace_id), tenant_id=_tenant_id(context))


@router.post("/chat/drive/upload", response_model=DriveFileOut, status_code=201, tags=["chat-drive"])
async def upload_file(
    workspace_id: UUID = Query(...),
    file: UploadFile = File(...),
    context: TenantContext = Depends(require_tenant_member),
):
    """파일 업로드 (multipart)."""
    _MAX_UPLOAD_SIZE = 50 * 1024 * 1024  # 50MB
    file_bytes = await file.read()
    if len(file_bytes) > _MAX_UPLOAD_SIZE:
        raise HTTPException(status_code=413, detail=f"파일 크기 초과: {len(file_bytes)} bytes > {_MAX_UPLOAD_SIZE} bytes (50MB 제한)")
    ext = file.filename.rsplit(".", 1)[-1].lower() if "." in (file.filename or "") else ""
    try:
        result = await svc.save_drive_file(
            workspace_id=str(workspace_id),
            filename=file.filename or "unknown",
            file_bytes=file_bytes,
            file_type=ext or None,
            tenant_id=_tenant_id(context),
        )
    except ValueError:
        raise _NOT_FOUND("workspace")
    return result


@router.delete("/chat/drive/{file_id}", status_code=204, tags=["chat-drive"])
async def delete_drive_file(
    file_id: UUID,
    context: TenantContext = Depends(require_tenant_admin),
):
    """파일 삭제."""
    ok = await svc.delete_drive_file(str(file_id), tenant_id=_tenant_id(context))
    if not ok:
        raise _NOT_FOUND("file")


@router.get("/chat/drive/{file_id}/download", tags=["chat-drive"])
async def download_file(
    file_id: UUID,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """파일 다운로드."""
    from pathlib import Path
    meta = await svc.get_drive_file(str(file_id), tenant_id=_tenant_id(context))
    if not meta:
        raise _NOT_FOUND("file")
    path = Path(meta["file_path"])
    if not path.exists():
        raise HTTPException(status_code=410, detail="file deleted from disk")
    content = path.read_bytes()
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{meta["filename"]}"'},
    )


# ════════════════════════════════════════════════════════════════════════════════
# Chat Files (파일 첨부 시스템 Phase 1)
# ════════════════════════════════════════════════════════════════════════════════

@router.post("/chat/files/upload", tags=["chat-files"])
async def upload_chat_file(
    file: UploadFile = File(...),
    session_id: str = Query(...),
    uploaded_by: str = Query("user"),
):
    """파일 업로드 → 디스크 저장 + DB 등록 (이미지는 WebP 압축 + 썸네일 생성)."""
    _MAX_UPLOAD_SIZE = 50 * 1024 * 1024  # 50MB
    data = await file.read()
    if len(data) > _MAX_UPLOAD_SIZE:
        raise HTTPException(status_code=413, detail=f"파일 크기 초과: {len(data)} bytes > 50MB")
    result = await svc.save_chat_file(session_id, file, data, uploaded_by)
    return result


@router.get("/chat/files/{file_id}", tags=["chat-files"])
async def get_chat_file(file_id: str):
    """파일 다운로드 (원본 또는 압축본)."""
    from fastapi.responses import FileResponse
    from pathlib import Path
    file_info = await svc.get_chat_file(file_id)
    if not file_info:
        raise _NOT_FOUND("file")
    path = Path(file_info["storage_path"])
    if not path.exists():
        raise HTTPException(status_code=410, detail="file deleted from disk")
    return FileResponse(
        path,
        media_type=file_info["mime_type"],
        filename=file_info["original_name"],
    )


@router.get("/chat/files/{file_id}/thumbnail", tags=["chat-files"])
async def get_chat_file_thumbnail(file_id: str):
    """썸네일 반환 (이미지만)."""
    from fastapi.responses import FileResponse
    from pathlib import Path
    file_info = await svc.get_chat_file(file_id)
    if not file_info or not file_info.get("thumbnail_path"):
        raise _NOT_FOUND("thumbnail")
    thumb = Path(file_info["thumbnail_path"])
    if not thumb.exists():
        raise HTTPException(status_code=410, detail="thumbnail deleted from disk")
    return FileResponse(thumb, media_type="image/webp")


# ════════════════════════════════════════════════════════════════════════════════
# Research Archive
# ════════════════════════════════════════════════════════════════════════════════

@router.get("/chat/research", response_model=Optional[ResearchOut], tags=["chat-research"])
async def get_research_cache(topic: str = Query(...)):
    """7일 캐시 조회."""
    return await svc.get_research_cache(topic)


@router.get("/chat/research/history", response_model=List[ResearchOut], tags=["chat-research"])
async def get_research_history(limit: int = Query(50, le=200)):
    """전체 조사 이력."""
    return await svc.list_research_history(limit=limit)


# ════════════════════════════════════════════════════════════════════════════════
# AADS-190: Frontend Error Reporting
# ════════════════════════════════════════════════════════════════════════════════

class ErrorReportRequest(BaseModel):
    error_type: str = Field(..., description="SSE_DISCONNECT|API_ERROR|STREAM_TIMEOUT|SESSION_SWITCH|UNHANDLED")
    message: str = Field(..., max_length=2000)
    session_id: Optional[str] = None
    url: Optional[str] = None
    stack: Optional[str] = Field(None, max_length=5000)
    context: Optional[dict] = None

class ErrorReportOut(BaseModel):
    ok: bool = True
    error_id: str
    # 알려진 오류면 원인·예방을 함께 돌려준다. 프론트가 사용자에게 바로 보여줄
    # 수 있고, 없으면 빈 목록이라 기존 호출부는 영향을 받지 않는다.
    known_errors: list[dict] = []


# ════════════════════════════════════════════════════════════════════════════════
# Memory Context Viewer (메모리 & 맥락 뷰어)
# ════════════════════════════════════════════════════════════════════════════════

@router.get("/chat/sessions/{session_id}/memory-context", tags=["chat-memory"])
async def get_memory_context(
    session_id: UUID,
    context: TenantContext = Depends(require_tenant_viewer),
):
    """세션의 주입 메모리 + 맥락 상태 + 이전 세션 요약 조회."""
    result = await svc.get_memory_context_info(
        str(session_id),
        tenant_id=_tenant_id(context),
        user_id=_user_id(context),
    )
    if not result or "error" in result:
        raise _NOT_FOUND("session or memory context")
    return result


@router.post("/chat/sessions/{session_id}/todos", response_model=ChatTodoItemOut, status_code=201, tags=["chat-todo"])
async def create_session_todo(session_id: UUID, req: ChatTodoCreateRequest):
    """CEO가 직접 TODO 항목을 수동 생성."""
    from app.services.chat_todo_service import create_todo_items
    try:
        rows = await create_todo_items(
            session_id=str(session_id),
            titles=[req.title],
            source="ceo_manual",
            metadata=req.metadata,
        )
        if not rows:
            raise HTTPException(status_code=500, detail="failed to create todo item")
        if req.status and req.status != "pending":
            from app.services.chat_todo_service import update_todo_item
            updated = await update_todo_item(
                todo_id=str(rows[0]["id"]),
                status=req.status,
                source="ceo_manual",
            )
            if updated:
                return updated
        return rows[0]
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("chat_todo_create_failed", session_id=str(session_id), error=str(exc))
        raise HTTPException(status_code=500, detail="failed to create session todo") from exc


@router.get("/chat/sessions/{session_id}/todos", tags=["chat-todo"])
async def get_session_todos(
    session_id: UUID,
    include_completed: bool = Query(False),
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0, description="TODO 목록의 페이지 시작 위치"),
    cleanup_stale: bool = Query(False, description="오래된 in_progress todo를 pending으로 정리 (쓰기)"),
    stale_minutes: int = Query(120, ge=5, le=1440),
    include_metadata: bool = Query(False, description="내부 metadata 포함 (기본 제외 — 응답의 약 80%)"),
):
    """세션별 내부 TODO 하네스 상태를 조회한다.

    2026-09-14 — 조회 전용으로 되돌렸다. `cleanup_stale` 기본값이 `True` 라서
    이 GET 이 호출될 때마다 DML 이 돌았다. 하루 24,092회.

    WP04 가 `streaming-status`·`last-response`·`messages` 에서 repair DML 을
    걷어내고 "GET 은 read-only" 를 원칙으로 세웠는데 여기만 빠져 있었다.
    정리는 명시적으로 `?cleanup_stale=true` 를 준 호출자만 수행한다.

    응답에서 `metadata` 를 뺀다 — 상세는 `ChatTodoListItemOut` 참고.
    """
    from app.services.chat_todo_service import cleanup_stale_in_progress_todos, list_todo_items

    try:
        if cleanup_stale:
            await cleanup_stale_in_progress_todos(
                session_id=str(session_id),
                stale_after_minutes=stale_minutes,
            )
        items = await list_todo_items(
            session_id=str(session_id),
            include_completed=include_completed,
            max_items=limit,
            offset=offset,
        )
        if include_metadata:
            return [ChatTodoItemOut.model_validate(i).model_dump(mode="json") for i in items]
        return [ChatTodoListItemOut.model_validate(i).model_dump(mode="json") for i in items]
    except Exception as exc:
        logger.warning("chat_todo_list_failed", session_id=str(session_id), error=str(exc))
        raise HTTPException(status_code=500, detail="failed to load session todos") from exc


@router.patch("/chat/sessions/{session_id}/todos/{todo_id}", response_model=ChatTodoItemOut, tags=["chat-todo"])
async def update_session_todo(session_id: UUID, todo_id: UUID, req: ChatTodoUpdateRequest):
    """세션별 TODO 상태/제목을 사용자 액션으로 갱신한다."""
    from app.services.chat_todo_service import update_session_todo_item

    if req.status is None and req.title is None and not req.metadata:
        raise HTTPException(status_code=400, detail="no todo update requested")
    try:
        row = await update_session_todo_item(
            session_id=str(session_id),
            todo_id=str(todo_id),
            status=req.status,
            title=req.title,
            metadata=req.metadata,
            source="chat_ui",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("chat_todo_update_failed", session_id=str(session_id), todo_id=str(todo_id), error=str(exc))
        raise HTTPException(status_code=500, detail="failed to update session todo") from exc
    if not row:
        raise _NOT_FOUND("todo")
    return row


@router.delete("/chat/sessions/{session_id}/todos/{todo_id}", response_model=ChatTodoItemOut, tags=["chat-todo"])
async def delete_session_todo(session_id: UUID, todo_id: UUID):
    """세션별 TODO 한 건을 목록에서 제거한다."""
    from app.services.chat_todo_service import delete_session_todo_item

    try:
        row = await delete_session_todo_item(session_id=str(session_id), todo_id=str(todo_id))
    except Exception as exc:
        logger.warning("chat_todo_delete_failed", session_id=str(session_id), todo_id=str(todo_id), error=str(exc))
        raise HTTPException(status_code=500, detail="failed to delete session todo") from exc
    if not row:
        raise _NOT_FOUND("todo")
    return row


@router.post("/chat/sessions/{session_id}/todos/clear", response_model=ChatTodoBulkActionOut, tags=["chat-todo"])
async def clear_session_todos(session_id: UUID, req: ChatTodoBulkActionRequest):
    """세션별 TODO를 상태 기준으로 일괄 제거한다. 기본은 completed/failed/skipped."""
    from app.services.chat_todo_service import clear_session_todos as clear_items

    try:
        affected = await clear_items(session_id=str(session_id), statuses=req.statuses)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("chat_todo_clear_failed", session_id=str(session_id), error=str(exc))
        raise HTTPException(status_code=500, detail="failed to clear session todos") from exc
    return ChatTodoBulkActionOut(
        affected=affected,
        statuses=req.statuses or ["completed", "failed", "skipped"],
    )


@router.post("/chat/sessions/{session_id}/todos/retry-failed", response_model=ChatTodoBulkActionOut, tags=["chat-todo"])
async def retry_failed_session_todos(session_id: UUID):
    """실패 TODO를 pending으로 되돌려 다음 턴에서 다시 진행할 수 있게 한다."""
    from app.services.chat_todo_service import retry_failed_session_todos as retry_items

    try:
        affected = await retry_items(session_id=str(session_id))
    except Exception as exc:
        logger.warning("chat_todo_retry_failed", session_id=str(session_id), error=str(exc))
        raise HTTPException(status_code=500, detail="failed to retry failed todos") from exc
    return ChatTodoBulkActionOut(affected=affected, statuses=["failed"])


@router.post("/chat/errors/report", response_model=ErrorReportOut, tags=["chat-errors"])
async def report_frontend_error(req: ErrorReportRequest, request: Request):
    """프론트엔드 에러를 백엔드에 기록 — AI가 다음 턴에서 인지 가능."""
    import uuid
    from datetime import datetime

    error_id = str(uuid.uuid4())[:12]

    # 로그에 구조화된 에러 기록
    logger.warning(
        "frontend_error_report",
        error_id=error_id,
        error_type=req.error_type,
        message=req.message[:500],
        session_id=req.session_id,
        url=req.url,
        client_ip=request.client.host if request.client else None,
    )

    # ai_observations에 저장 → 메모리 주입으로 AI가 인지
    try:
        from app.core.memory_recall import save_observation
        await save_observation(
            category="recurring_issue",
            key=f"frontend_{req.error_type.lower()}",
            content=f"[{datetime.now().strftime('%m/%d %H:%M')}] {req.message[:300]}",
            source="error_reporter",
            confidence=0.4,
        )
    except Exception as e:
        logger.debug(f"error_report_save_failed: {e}")

    # 오류 사전 조회 — 알려진 오류면 원인·예방을 그 자리에서 알려준다.
    # 2026-09-14, 같은 실패를 세 세션이 서로 다르게 오진했다. 증상에서 원인으로
    # 가는 길이 없으면 사람이 매번 처음부터 추적한다.
    known: list[dict] = []
    try:
        from app.services.error_book import bump_recurrence, match_error

        probe = f"{req.error_type} {req.message} {req.url or ''}"
        known = await match_error(probe)
        if not known:
            # 사전에 없는 오류도 증상은 남긴다. 원인은 비워 둔다 —
            # 모르는 채 "알려진 원인" 으로 넣으면 사전이 오염된다.
            from app.services.error_book import record_candidate

            await record_candidate(probe, source=f"chat:{req.error_type}")
        for hit in known:
            logger.warning(
                "frontend_error_known",
                error_id=error_id,
                error_key=hit["error_key"],
                root_cause=str(hit.get("root_cause", ""))[:200],
            )
            await bump_recurrence(hit["error_key"])
    except Exception as e:
        logger.debug(f"error_book_lookup_failed: {e}")

    return ErrorReportOut(ok=True, error_id=error_id, known_errors=known)


# ═══ OAuth 토큰 순서 관리 ═══════════════════════════════════════════════════

@router.get("/settings/auth-keys")
async def get_auth_key_order():
    """현재 인증 키 순서 조회."""
    from app.core.auth_provider import get_oauth_key_records_async

    records = await get_oauth_key_records_async(include_rate_limited=True)
    keys = [
        {
            "label": record.get("label", ""),
            "prefix": record.get("prefix", ""),
            "key_name": record.get("key_name", ""),
            "priority": record.get("priority", 0),
            "slot": record.get("slot", ""),
            "rate_limited_until": record.get("rate_limited_until").isoformat() if record.get("rate_limited_until") else None,
        }
        for record in records
    ]
    return {"keys": keys}


# ════════════════════════════════════════════════════════════════════════════════
# Session Export (대화 내보내기)
# ════════════════════════════════════════════════════════════════════════════════

@router.get("/chat/sessions/{session_id}/export", tags=["chat-session"])
async def export_session(session_id: UUID, format: str = Query("markdown", regex="^(markdown|txt)$")):
    """세션 대화 내보내기 (markdown 또는 txt)."""
    import re
    from datetime import timezone, timedelta
    from app.core.db_pool import get_pool

    KST = timezone(timedelta(hours=9))
    pool = get_pool()

    async with pool.acquire() as conn:
        # 세션 정보 조회
        session = await conn.fetchrow(
            "SELECT id, title, created_at FROM chat_sessions WHERE id = $1", session_id,
        )
        if not session:
            raise _NOT_FOUND("session")

        # 메시지 조회 (streaming_placeholder, regenerated 제외)
        rows = await conn.fetch(
            """SELECT role, content, model_used, created_at
               FROM chat_messages
               WHERE session_id = $1
                 AND intent IS DISTINCT FROM 'streaming_placeholder'
                 AND intent IS DISTINCT FROM 'regenerated'
               ORDER BY created_at ASC""",
            session_id,
        )

    title = session["title"] or "제목 없음"
    from datetime import datetime
    now_kst = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    total = len(rows)

    lines = [
        f"# 대화 내보내기 — {title}",
        f"> 내보내기 일시: {now_kst}",
        f"> 총 메시지: {total}건",
        "",
        "---",
        "",
    ]

    for row in rows:
        ts = row["created_at"]
        if ts.tzinfo is None:
            from datetime import timezone as _tz
            ts = ts.replace(tzinfo=_tz.utc)
        ts_kst = ts.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")

        content = row["content"] or ""
        # thinking_summary 제거 (내부 추론 과정)
        content = re.sub(r'<thinking_summary>.*?</thinking_summary>', '', content, flags=re.DOTALL).strip()
        content = re.sub(r'</?thinking[^>]*>', '', content).strip()

        if row["role"] == "user":
            lines.append(f"## 👤 CEO ({ts_kst})")
        elif row["role"] == "assistant":
            model_tag = f" [모델: {row['model_used']}]" if row["model_used"] else ""
            lines.append(f"## 🤖 AI ({ts_kst}){model_tag}")
        else:
            lines.append(f"## 📌 System ({ts_kst})")

        lines.append(content)
        lines.append("")
        lines.append("---")
        lines.append("")

    md_content = "\n".join(lines)

    # 파일명 생성 (특수문자 제거)
    safe_title = re.sub(r'[^\w가-힣\s-]', '', title).strip().replace(' ', '_')[:50]
    date_str = datetime.now(KST).strftime("%Y%m%d")
    filename = f"session_{safe_title}_{date_str}.md"

    mime = "text/markdown" if format == "markdown" else "text/plain"
    return Response(
        content=md_content.encode("utf-8"),
        media_type=mime,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": f"{mime}; charset=utf-8",
        },
    )


# ════════════════════════════════════════════════════════════════════════════════
# Prompt Templates (P2-10)
# ════════════════════════════════════════════════════════════════════════════════

@router.get("/chat/templates", response_model=List[TemplateOut], tags=["chat-template"])
async def list_templates(category: Optional[str] = Query(None)):
    """템플릿 목록 (usage_count DESC 정렬)."""
    return await svc.list_templates(category)


@router.post("/chat/templates", response_model=TemplateOut, status_code=201, tags=["chat-template"])
async def create_template(req: TemplateCreate):
    """새 템플릿 생성."""
    return await svc.create_template(req.model_dump())


@router.delete("/chat/templates/{template_id}", status_code=204, tags=["chat-template"])
async def delete_template(template_id: UUID):
    """템플릿 삭제."""
    ok = await svc.delete_template(str(template_id))
    if not ok:
        raise _NOT_FOUND("template")


@router.post("/chat/templates/{template_id}/use", response_model=TemplateOut, tags=["chat-template"])
async def use_template(template_id: UUID):
    """템플릿 사용 → usage_count 증가."""
    result = await svc.use_template(str(template_id))
    if not result:
        raise _NOT_FOUND("template")
    return result


class KeyOrderRequest(BaseModel):
    primary: str = Field(..., description="우선 사용할 키 label/key_name/slot")


class SlotEnableRequest(BaseModel):
    slot: str = Field(..., description="최후 수단 슬롯 번호")
    enabled: bool = Field(..., description="켤지 끌지")


@router.post("/settings/auth-keys/slot-enabled")
async def set_slot_enabled(req: SlotEnableRequest):
    """최후 수단 슬롯을 켜고 끈다.

    대표님이 켠 동안에만 폴백 후보가 된다. 기본은 꺼짐이다 — AADS 소유가
    아닌 계정이라, 아무도 켜지 않았는데 쓰이는 일이 있으면 안 된다.
    """
    from app.services.slot_gate import set_enabled

    result = await set_enabled(str(req.slot).strip(), bool(req.enabled))
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message", "적용 실패"))
    return result


class SlotTokenRequest(BaseModel):
    token: str = Field(..., min_length=20, description="새 OAuth 액세스 토큰")


@router.post("/settings/auth-keys/slot-token/{slot}")
async def replace_slot_token(slot: str, req: SlotTokenRequest):
    """그 슬롯의 토큰을 새 값으로 바꾼다.

    2026-09-15 대표님 지시 — "상단바에 토큰도 1줄로 해결되게".

    슬롯 3(진아)에는 리프레시 토큰이 없어 자동 갱신이 불가능하다. 죽으면
    사람이 새 값을 넣는 수밖에 없는데, 그때마다 서버에 들어가 `.env` 를
    고치고 있었다. 화면에서 바로 끝나게 한다.

    **토큰은 본문으로만 받는다.** 쿼리스트링에 실으면 접근 로그에 남는다.
    바꾸기 전에 실제로 살아 있는 값인지 확인한다 — 죽은 값으로 덮으면
    그 슬롯이 조용히 멈춘다.
    """
    from app.core.auth_provider import LAST_RESORT_SLOTS
    from app.core.db_pool import get_pool

    slot = str(slot).strip()
    if slot not in LAST_RESORT_SLOTS:
        raise HTTPException(
            status_code=400,
            detail="슬롯 %s 는 자동 갱신 대상입니다. 여기서 바꾸지 않습니다." % slot,
        )

    token = req.token.strip()
    import httpx

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            probe = await client.get(
                "https://api.anthropic.com/v1/models?limit=1",
                headers={
                    "Authorization": "Bearer " + token,
                    "anthropic-version": "2023-06-01",
                    "anthropic-beta": "oauth-2025-04-20",
                },
            )
    except Exception as exc:
        raise HTTPException(status_code=502, detail="확인 호출 실패: %s" % str(exc)[:120]) from exc
    if probe.status_code != 200:
        raise HTTPException(
            status_code=400,
            detail="이 토큰으로는 인증되지 않습니다 (HTTP %s). 바꾸지 않았습니다." % probe.status_code,
        )

    from app.core.llm_key_provider import store_api_key

    key_name = "ANTHROPIC_AUTH_TOKEN_%s" % slot
    # 라벨과 우선순위를 먼저 읽어 그대로 다시 넣는다. `store_api_key` 가
    # 둘 다 덮어쓰기 때문에, 안 읽고 부르면 슬롯 순서가 조용히 바뀐다.
    row = await get_pool().fetchrow(
        "SELECT COALESCE(label,'') AS label, COALESCE(priority, 9) AS priority "
        "FROM llm_api_keys WHERE key_name = $1",
        key_name,
    )
    await store_api_key(
        key_name, token, "anthropic",
        label=(row["label"] if row else ""),
        priority=int(row["priority"]) if row else 9,
    )
    try:
        from app.services.slot_token_health import check_slot

        await check_slot(slot)
    except Exception:
        pass

    return {"ok": True, "slot": slot}


class SlotProjectsRequest(BaseModel):
    projects: list[str] = Field(default_factory=list, description="이 슬롯을 먼저 쓸 프로젝트들")


@router.get("/settings/auth-keys/slot-projects")
async def get_slot_projects():
    """슬롯별 프로젝트 배정 전체.

    배정이 없는 슬롯은 목록에 없고, 그 뜻은 **모든 프로젝트가 쓴다** 이다.
    """
    from app.services.slot_projects import slot_project_map

    mapping = await slot_project_map(force=True)
    return {"slots": {slot: sorted(keys) for slot, keys in mapping.items()}}


@router.post("/settings/auth-keys/slot-projects/{slot}")
async def set_slot_projects(slot: str, req: SlotProjectsRequest):
    """이 슬롯을 먼저 쓸 프로젝트들을 정한다.

    2026-09-15 대표님 지시 — "슬롯에 복수의 프로젝트를 지정하고 지정된
    프로젝트는 해당 슬롯을 우선 사용… 미설정시 전체 프로젝트에서 사용가능".

    빈 목록을 보내면 배정이 풀려 다시 모든 프로젝트가 쓴다.
    """
    from app.services.slot_projects import set_projects

    result = await set_projects(str(slot).strip(), req.projects)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "적용 실패"))
    return result


@router.post("/settings/auth-keys/slot-probe/{slot}")
async def probe_slot_usage(slot: str):
    """그 계정에 최소 호출 한 번을 보내 한도 헤더를 받아온다.

    Anthropic 은 잔량 조회 API 가 없어 응답 헤더가 유일한 출처다. 남의 계정을
    건드리는 호출이라 자동으로 돌리지 않는다 — 누른 사람이 있을 때만 잰다.
    """
    from app.core.auth_provider import LAST_RESORT_SLOTS
    from app.services.slot_gate import probe_usage

    # 슬롯 번호는 알려진 최후 수단 슬롯만 받는다. 임의 문자열을 하위로
    # 흘려보내지 않는다 — 여기는 남의 계정에 실제 호출을 내보내는 경로다.
    slot_id = str(slot).strip()
    if slot_id not in LAST_RESORT_SLOTS:
        raise HTTPException(status_code=400, detail="알 수 없는 슬롯입니다")

    result = await probe_usage(slot_id)
    if not result.get("ok"):
        raise HTTPException(status_code=502, detail=result.get("error", "probe_failed"))
    return result


@router.post("/settings/auth-keys")
async def set_auth_key_order(req: KeyOrderRequest):
    """인증 키 순서 변경."""
    from app.core.auth_provider import (
        LAST_RESORT_SLOTS,
        get_oauth_key_records_async,
        set_token_order_async,
    )

    # 최후 수단 슬롯(AADS 소유가 아닌 계정)은 1순위가 될 수 없다. 화면에서
    # 버튼을 막아 두었지만, 화면만 막으면 API 로는 뚫린다 — 한 번 1순위가
    # 되면 모든 대화가 남의 한도를 쓴다.
    _pre = await get_oauth_key_records_async(include_rate_limited=True)
    for _record in _pre:
        if _record.get("key_name") == req.primary and str(_record.get("slot", "")) in LAST_RESORT_SLOTS:
            raise HTTPException(
                status_code=409,
                detail="최후 수단 계정은 1순위로 지정할 수 없습니다 (슬롯 %s)" % _record.get("slot"),
            )

    ok = await set_token_order_async(req.primary)
    if not ok:
        raise HTTPException(status_code=400, detail=f"Unknown key: {req.primary}")
    records = await get_oauth_key_records_async(include_rate_limited=True)
    keys = [
        {
            "label": record.get("label", ""),
            "prefix": record.get("prefix", ""),
            "key_name": record.get("key_name", ""),
            "priority": record.get("priority", 0),
            "slot": record.get("slot", ""),
            "rate_limited_until": record.get("rate_limited_until").isoformat() if record.get("rate_limited_until") else None,
        }
        for record in records
    ]
    return {"ok": True, "keys": keys}


# Legacy bridge endpoints were previously mounted from app.api.chat.  Keep the
# public paths here with the rest of the /chat namespace so there is one owner.
class LegacyChatRequest(BaseModel):
    message: str
    sender: str = "ceo"
    context: Optional[Dict[str, Any]] = None


class LegacyChatResponse(BaseModel):
    intent: str
    action: str
    message: str
    data: Optional[Dict[str, Any]] = None
    api_call: Optional[Dict[str, Any]] = None
    timestamp: str


_LEGACY_CHAT_INTENT_RULES = [
    {
        "intent": "create_project",
        "keywords": ["만들어", "개발해", "생성해", "구축해", "build", "create", "make", "develop"],
        "action": "POST /api/v1/projects",
        "description": "새 프로젝트 생성",
    },
    {
        "intent": "check_status",
        "keywords": ["상태", "현황", "진행", "어떻게", "status", "health", "확인", "보고"],
        "action": "GET /api/v1/health + GET /api/v1/context/system/status",
        "description": "시스템 상태 확인",
    },
    {
        "intent": "check_project",
        "keywords": ["프로젝트", "project", "결과", "완료", "진척"],
        "action": "GET /api/v1/projects/{id}",
        "description": "프로젝트 상태 확인",
    },
    {
        "intent": "check_cost",
        "keywords": ["비용", "cost", "얼마", "과금", "요금", "pricing"],
        "action": "GET /api/v1/context/system/costs",
        "description": "비용 조회",
    },
    {
        "intent": "check_memory",
        "keywords": ["메모리", "memory", "경험", "experience", "기억", "저장"],
        "action": "GET /api/v1/context/experiences",
        "description": "메모리/경험 조회",
    },
    {
        "intent": "check_agents",
        "keywords": ["에이전트", "agent", "파이프라인", "pipeline"],
        "action": "GET /api/v1/context/system/agents",
        "description": "에이전트 설정 조회",
    },
    {
        "intent": "handover",
        "keywords": ["handover", "핸드오버", "전체현황", "요약", "summary"],
        "action": "GET /api/v1/context/handover",
        "description": "HANDOVER 전체 요약",
    },
    {
        "intent": "list_projects",
        "keywords": ["프로젝트 목록", "리스트", "list", "전체 프로젝트"],
        "action": "GET /api/v1/projects",
        "description": "프로젝트 목록 조회",
    },
]


def _classify_legacy_chat_intent(message: str) -> Dict[str, Any]:
    msg_lower = message.lower()
    scores = []
    for rule in _LEGACY_CHAT_INTENT_RULES:
        score = sum(1 for keyword in rule["keywords"] if keyword in msg_lower)
        if score:
            scores.append((score, rule))
    if scores:
        scores.sort(key=lambda item: item[0], reverse=True)
        return scores[0][1]
    return {"intent": "unknown", "action": "none", "description": "의도를 파악할 수 없습니다"}


def _extract_legacy_project_spec(message: str) -> Dict[str, Any]:
    """자연어에서 프로젝트 스펙 추출 (기본)."""
    spec = {"description": message, "extracted_keywords": [], "suggested_tech": []}
    tech_map = {
        "react": "React", "next": "Next.js", "vue": "Vue.js",
        "python": "Python", "fastapi": "FastAPI", "django": "Django",
        "node": "Node.js", "express": "Express",
        "docker": "Docker", "postgres": "PostgreSQL",
        "typescript": "TypeScript", "tailwind": "Tailwind CSS",
    }
    msg_lower = message.lower()
    for key, value in tech_map.items():
        if key in msg_lower:
            spec["suggested_tech"].append(value)
    return spec


@router.post("/chat", response_model=LegacyChatResponse)
async def legacy_chat(req: LegacyChatRequest):
    """Legacy bridge natural-language intent router (no LLM call)."""
    logger.info("legacy_chat_received", sender=req.sender, message=req.message[:100])
    intent_result = _classify_legacy_chat_intent(req.message)
    intent = intent_result["intent"]
    response_data = {
        "intent": intent,
        "action": intent_result["action"],
        "timestamp": datetime.now().isoformat(),
        "data": None,
        "api_call": None,
        "message": "",
    }

    if intent == "create_project":
        spec = _extract_legacy_project_spec(req.message)
        response_data.update({
            "message": f"프로젝트 생성 요청을 감지했습니다. 스펙: {spec['description'][:200]}",
            "api_call": {
                "method": "POST",
                "url": "/api/v1/projects",
                "body": {"description": req.message, "tech_stack": spec["suggested_tech"], "auto_run": False},
            },
            "data": spec,
        })
    elif intent == "check_status":
        response_data.update({"message": "시스템 상태를 확인합니다.", "api_call": {"method": "GET", "url": "/api/v1/health"}})
    elif intent == "check_cost":
        response_data.update({"message": "비용 현황을 조회합니다.", "api_call": {"method": "GET", "url": "/api/v1/context/system/costs"}})
    elif intent == "check_memory":
        response_data.update({"message": "경험 메모리를 조회합니다.", "api_call": {"method": "GET", "url": "/api/v1/context/experiences"}})
    elif intent == "handover":
        response_data.update({"message": "전체 시스템 현황(HANDOVER)을 생성합니다.", "api_call": {"method": "GET", "url": "/api/v1/context/handover"}})
    elif intent == "check_agents":
        response_data.update({"message": "에이전트 설정을 조회합니다.", "api_call": {"method": "GET", "url": "/api/v1/context/system/agents"}})
    elif intent == "list_projects":
        response_data.update({"message": "프로젝트 목록을 조회합니다.", "api_call": {"method": "GET", "url": "/api/v1/projects"}})
    elif intent == "check_project":
        response_data.update({"message": "프로젝트 상태를 확인합니다. 프로젝트 ID를 지정해주세요.", "api_call": {"method": "GET", "url": "/api/v1/projects"}})
    else:
        response_data["message"] = "요청을 이해했습니다. 구체적인 명령을 주시면 처리하겠습니다. 가능한 명령: 프로젝트 생성, 상태 확인, 비용 조회, 메모리 조회, 핸드오버, 에이전트 설정, 프로젝트 목록"

    return LegacyChatResponse(**response_data)


@router.get("/chat/cost-summary")
async def get_chat_cost_summary():
    """LiteLLM /spend/logs API 기반 일별/월별 비용 요약."""
    import os
    from datetime import date
    import httpx

    litellm_base = os.environ.get("LITELLM_BASE_URL", "http://aads-litellm:4000/v1").replace("/v1", "")
    master_key = os.environ.get("LITELLM_MASTER_KEY", "")
    daily_spend = monthly_spend = 0.0
    model_breakdown: dict = {}
    litellm_reachable = False
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            today = await client.get(f"{litellm_base}/spend/logs", headers={"Authorization": f"Bearer {master_key}"}, params={"start_date": str(date.today())})
            if today.status_code == 200:
                litellm_reachable = True
                daily_spend = float(today.json().get("total_cost", 0.0))
            month = await client.get(f"{litellm_base}/spend/logs", headers={"Authorization": f"Bearer {master_key}"}, params={"start_date": date.today().replace(day=1).isoformat()})
            if month.status_code == 200:
                monthly_spend = float(month.json().get("total_cost", 0.0))
                model_breakdown = month.json().get("model_breakdown", {})
    except Exception as exc:
        logger.warning("litellm_cost_summary_failed", error=str(exc))

    daily_budget = float(os.environ.get("LITELLM_DAILY_BUDGET_USD", "5.0"))
    monthly_budget_warn = float(os.environ.get("LITELLM_MONTHLY_BUDGET_WARN_USD", "150.0"))
    return {
        "litellm_reachable": litellm_reachable,
        "today": {"cost_usd": round(daily_spend, 4), "budget_usd": daily_budget, "used_pct": round(daily_spend / daily_budget * 100, 1) if daily_budget > 0 else 0, "opus_blocked": daily_spend >= daily_budget},
        "this_month": {"cost_usd": round(monthly_spend, 4), "budget_warn_usd": monthly_budget_warn, "used_pct": round(monthly_spend / monthly_budget_warn * 100, 1) if monthly_budget_warn > 0 else 0, "over_warn": monthly_spend >= monthly_budget_warn},
        "model_breakdown": model_breakdown,
        "timestamp": datetime.now().isoformat(),
    }


@router.get("/chat/intent-model-map")
async def get_intent_model_map():
    """인텐트→모델 매핑 테이블 반환 (LiteLLM 라우팅 확인용)."""
    import os
    from app.services.model_router import INTENT_MODEL_MAP

    return {"status": "ok", "intent_model_map": INTENT_MODEL_MAP, "litellm_base_url": os.environ.get("LITELLM_BASE_URL", "http://aads-litellm:4000/v1")}


@router.get("/chat/intents")
async def list_intents():
    """사용 가능한 의도(intent) 목록 반환 - 브릿지 설정용."""
    return {"status": "ok", "intents": [{"intent": rule["intent"], "keywords": rule["keywords"], "description": rule["description"]} for rule in _LEGACY_CHAT_INTENT_RULES]}
