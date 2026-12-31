"""OHVIS web push notification service.

The service is intentionally best-effort: notification failures must never block
chat response persistence.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from time import monotonic
from typing import Any, Optional

import asyncpg

from app.core.db_pool import get_pool
from app.services import web_push_keys

logger = logging.getLogger(__name__)

PUSH_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS app_push_subscriptions (
    id UUID PRIMARY KEY,
    tenant_id UUID NULL,
    user_id TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    subscription JSONB NOT NULL,
    user_agent TEXT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    last_success_at TIMESTAMPTZ NULL,
    last_error TEXT NULL,
    last_error_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE NULLS NOT DISTINCT (tenant_id, user_id, endpoint)
);
CREATE INDEX IF NOT EXISTS idx_app_push_subscriptions_user_enabled
    ON app_push_subscriptions(tenant_id, user_id, enabled);
"""

_schema_ready = False
_schema_lock: Optional[asyncio.Lock] = None
_key_column_cache: tuple[bool, float] | None = None


class PushKeyMismatch(Exception):
    """The browser supplied a well-formed key that this server cannot sign with."""


def _get_schema_lock() -> asyncio.Lock:
    global _schema_lock
    if _schema_lock is None:
        _schema_lock = asyncio.Lock()
    return _schema_lock


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def vapid_public_key() -> str:
    return web_push_keys.environment_keys().public_key


def vapid_private_key() -> str:
    return web_push_keys.environment_keys().private_key


def vapid_claims() -> dict[str, str]:
    subject = _env("OHVIS_WEB_PUSH_SUBJECT") or _env("AADS_WEB_PUSH_SUBJECT") or "mailto:admin@newtalk.kr"
    return {"sub": subject}


def is_web_push_configured() -> bool:
    pair = web_push_keys.environment_keys()
    return bool(pair.key_id and pair.private_key)


def _clean_notification_part(value: Any, fallback: str = "", max_len: int = 80) -> str:
    text = " ".join(str(value or "").split()).strip()
    safe = text or fallback
    return safe[: max(1, max_len)]


def _project_from_workspace_name(workspace_name: str) -> str:
    text = _clean_notification_part(workspace_name, "", 80)
    if text.startswith("[") and "]" in text:
        return _clean_notification_part(text.split("]", 1)[0].lstrip("["), "AADS", 24).upper()
    upper = text.upper()
    for candidate in ("GO100", "NTV2", "AADS", "KIS", "SF", "NAS", "CEO"):
        if candidate in upper:
            return candidate
    return "AADS"


async def ensure_push_schema(conn: Optional[asyncpg.Connection] = None) -> None:
    global _schema_ready
    if _schema_ready:
        return
    async with _get_schema_lock():
        if _schema_ready:
            return
        if conn is not None:
            await conn.execute(PUSH_TABLE_DDL)
        else:
            async with get_pool().acquire() as schema_conn:
                await schema_conn.execute(PUSH_TABLE_DDL)
        _schema_ready = True


async def _has_key_column(conn: asyncpg.Connection) -> bool:
    global _key_column_cache
    now = monotonic()
    if _key_column_cache is not None:
        present, expires = _key_column_cache
        if present or now < expires:
            return present
    present = await conn.fetchval("""
        SELECT EXISTS (
            SELECT 1 FROM information_schema.columns
             WHERE table_schema = current_schema()
               AND table_name = 'app_push_subscriptions'
               AND column_name = 'vapid_key_id'
        )
    """)
    _key_column_cache = (present, now + 60)
    return present


def _user_id(current_user: dict[str, Any]) -> str:
    user_id = str(current_user.get("user_id") or "").strip()
    if not user_id:
        raise ValueError("push_user_id_required")
    return user_id


def _tenant_id(current_user: dict[str, Any]) -> Optional[uuid.UUID]:
    raw = current_user.get("tenant_id")
    return uuid.UUID(str(raw)) if raw else None


async def upsert_subscription(
    *,
    current_user: dict[str, Any],
    subscription: dict[str, Any],
    user_agent: str = "",
    application_server_key: str | None = None,
    replaced_endpoint: str | None = None,
) -> dict[str, Any]:
    endpoint = str(subscription.get("endpoint") or "").strip()
    keys = subscription.get("keys") if isinstance(subscription.get("keys"), dict) else {}
    if not endpoint or not keys.get("p256dh") or not keys.get("auth"):
        raise ValueError("invalid_push_subscription")

    key_id = None
    if application_server_key is not None:
        key_id = web_push_keys.key_id_for_public_key(application_server_key)
        if await web_push_keys.signer_by_id(key_id) is None:
            raise PushKeyMismatch()

    await ensure_push_schema()
    uid = _user_id(current_user)
    tid = _tenant_id(current_user)
    sub_json = json.dumps(subscription, ensure_ascii=False)
    replaced = False
    async with get_pool().acquire() as conn:
        async def save_and_maybe_disable() -> dict[str, Any]:
            nonlocal replaced
            # Omitting the column preserves a previously recorded key on conflict.
            args = [uuid.uuid4(), tid, uid, endpoint, sub_json, user_agent[:500]]
            key_column = key_value = key_update = ""
            if key_id is not None and await _has_key_column(conn):
                key_column = ", vapid_key_id"
                key_value = ", $7"
                key_update = "vapid_key_id = EXCLUDED.vapid_key_id,"
                args.append(key_id)
            row = await conn.fetchrow(
                f"""
                INSERT INTO app_push_subscriptions (
                    id, tenant_id, user_id, endpoint, subscription, user_agent, enabled, updated_at{key_column}
                )
                VALUES ($1, $2, $3, $4, $5::jsonb, $6, TRUE, NOW(){key_value})
                ON CONFLICT (tenant_id, user_id, endpoint) DO UPDATE
                   SET subscription = EXCLUDED.subscription,
                       {key_update}
                       user_agent = EXCLUDED.user_agent,
                       enabled = TRUE,
                       last_error = NULL,
                       last_error_at = NULL,
                       updated_at = NOW()
                RETURNING id::text, enabled, updated_at
                """,
                *args,
            )
            if replaced_endpoint and replaced_endpoint != endpoint:
                result = await conn.execute(
                    """
                    UPDATE app_push_subscriptions
                       SET enabled = FALSE, updated_at = NOW()
                     WHERE tenant_id IS NOT DISTINCT FROM $1
                       AND user_id = $2
                       AND endpoint = $3
                       AND enabled IS DISTINCT FROM FALSE
                    """,
                    tid,
                    uid,
                    replaced_endpoint,
                )
                replaced = result.endswith("1")
            return {"id": row["id"], "enabled": row["enabled"], "updated_at": row["updated_at"].isoformat()}

        if replaced_endpoint and replaced_endpoint != endpoint:
            async with conn.transaction():
                # Serialize endpoint swaps per user so the next statements see the
                # prior swap's commit and cannot deadlock on opposite row order.
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                    f"app_push_subscriptions:{tid}:{uid}",
                )
                saved = await save_and_maybe_disable()
        else:
            saved = await save_and_maybe_disable()
    saved["replaced"] = replaced
    return saved


async def disable_subscription(*, current_user: dict[str, Any], endpoint: str) -> bool:
    await ensure_push_schema()
    uid = _user_id(current_user)
    tid = _tenant_id(current_user)
    async with get_pool().acquire() as conn:
        result = await conn.execute(
            """
            UPDATE app_push_subscriptions
               SET enabled = FALSE, updated_at = NOW()
             WHERE tenant_id IS NOT DISTINCT FROM $1
               AND user_id = $2
               AND endpoint = $3
            """,
            tid,
            uid,
            endpoint,
        )
    return result.endswith("1")


async def _mark_subscription_result(
    conn: asyncpg.Connection,
    subscription_id: uuid.UUID,
    *,
    success: bool,
    error: str = "",
    disable: bool = False,
    previous_key_id: str | None = None,
    signed_key_id: str | None = None,
) -> None:
    if success:
        args = [subscription_id]
        key_update = key_guard = ""
        if signed_key_id is not None and signed_key_id != previous_key_id:
            # A concurrent registration takes precedence over delivery feedback.
            key_update = "vapid_key_id = $2,"
            args.append(signed_key_id)
            if previous_key_id is None:
                key_guard = "AND vapid_key_id IS NULL"
            else:
                key_guard = "AND vapid_key_id = $3"
                args.append(previous_key_id)
        await conn.execute(
            f"""
            UPDATE app_push_subscriptions
               SET {key_update} last_success_at = NOW(), last_error = NULL,
                   last_error_at = NULL, updated_at = NOW()
             WHERE id = $1 {key_guard}
            """,
            *args,
        )
        return
    await conn.execute(
        """
        UPDATE app_push_subscriptions
           SET last_error = $2,
               last_error_at = NOW(),
               enabled = CASE WHEN $3 THEN FALSE ELSE enabled END,
               updated_at = NOW()
         WHERE id = $1
        """,
        subscription_id,
        error,
        disable,
    )


async def _deliver(
    pywebpush: Any,
    subscription: Any,
    payload_text: str,
    signers: dict[str, web_push_keys.Signer],
    first_id: str,
) -> tuple[str | None, str, bool]:
    """Return the successful signer ID, safe error label and retirement flag."""
    if first_id not in signers:
        return None, "push_key_unavailable", False
    try:
        if isinstance(subscription, str):
            subscription = json.loads(subscription)
        candidates = [first_id, *(key for key in signers if key != first_id)]
        for key_id in candidates:
            try:
                await asyncio.to_thread(
                    pywebpush.webpush,
                    subscription_info=subscription,
                    data=payload_text,
                    vapid_private_key=signers[key_id].private_key(),
                    vapid_claims=vapid_claims(),
                    timeout=10,
                )
                return key_id, "", False
            except pywebpush.WebPushException as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status in (401, 403):
                    continue
                code = status if isinstance(status, int) and 100 <= status <= 599 else "unknown"
                return None, f"webpush:{code}", status in (404, 410)
    except Exception as exc:
        return None, type(exc).__name__, False
    return None, "push_key_mismatch", False


async def send_web_push_to_user(
    *,
    tenant_id: Optional[str],
    user_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    signers = {s.key_id: s for s in await web_push_keys.list_signers()}
    current = next((s for s in signers.values() if s.status == "current"), None)
    if current is None:
        return {"sent": 0, "failed": 0, "skipped": "vapid_not_configured"}

    await ensure_push_schema()
    tid = uuid.UUID(str(tenant_id)) if tenant_id else None
    async with get_pool().acquire() as conn:
        has_key_column = await _has_key_column(conn)
        rows = await conn.fetch(
            f"""
            SELECT id, subscription {", vapid_key_id" if has_key_column else ""}
              FROM app_push_subscriptions
             WHERE tenant_id IS NOT DISTINCT FROM $1
               AND user_id = $2
               AND enabled = TRUE
             ORDER BY updated_at DESC
             LIMIT 20
            """,
            tid,
            str(user_id),
        )

    if not rows:
        return {"sent": 0, "failed": 0, "skipped": "no_enabled_subscriptions"}

    try:
        import pywebpush
    except Exception as import_error:
        logger.warning("web_push_dependency_missing: %s", type(import_error).__name__)
        return {"sent": 0, "failed": 0, "skipped": "pywebpush_not_installed"}

    payload_text = json.dumps(payload, ensure_ascii=False)
    sent = 0
    failed = 0
    if not has_key_column:
        signers = {current.key_id: current}
    for row in rows:
        previous_id = row["vapid_key_id"] if has_key_column else None
        signed_id, error, disable = await _deliver(
            pywebpush, row["subscription"], payload_text, signers, previous_id or current.key_id
        )
        success = signed_id is not None
        if success:
            sent += 1
        else:
            failed += 1
        async with get_pool().acquire() as conn:
            await _mark_subscription_result(
                conn,
                row["id"],
                success=success,
                error=error,
                disable=disable,
                previous_key_id=previous_id,
                signed_key_id=signed_id if has_key_column else None,
            )
    return {"sent": sent, "failed": failed}


async def notify_chat_response_complete(
    *,
    session_id: str,
    assistant_message_id: str,
    fallback_user_id: Optional[str] = None,
    body: str = "응답이 완료되었습니다.",
) -> dict[str, Any]:
    try:
        await ensure_push_schema()
        sid = uuid.UUID(str(session_id))
        async with get_pool().acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT s.id::text, s.tenant_id::text, s.user_id, s.title,
                       w.name AS workspace_name,
                       COALESCE(w.project_key, '') AS workspace_project_key
                  FROM chat_sessions s
             LEFT JOIN chat_workspaces w ON w.id = s.workspace_id
                 WHERE s.id = $1
                """,
                sid,
            )
        if not row:
            return {"sent": 0, "failed": 0, "skipped": "session_not_found"}
        uid = str(row["user_id"] or fallback_user_id or "").strip()
        if not uid:
            return {"sent": 0, "failed": 0, "skipped": "session_user_missing"}
        session_title = _clean_notification_part(row["title"], "새 대화", 80)
        workspace_name = _clean_notification_part(row["workspace_name"], "", 80)
        project = _clean_notification_part(
            row["workspace_project_key"],
            _project_from_workspace_name(workspace_name),
            24,
        ).upper()
        notification_title = f"{project} · {session_title}"
        payload = {
            "title": notification_title[:120],
            "body": body[:240],
            "project": project,
            "workspace_name": workspace_name,
            "session_title": session_title,
            "url": f"/chat#{sid}",
            "tag": f"chat-complete-{session_id}",
            "actions": [{"action": "open-chat", "title": "확인"}],
            "data": {
                "session_id": session_id,
                "message_id": assistant_message_id,
                "event": "chat_response_complete",
                "project": project,
                "workspace_name": workspace_name,
                "session_title": session_title,
                "url": f"/chat#{sid}",
            },
        }
        return await send_web_push_to_user(
            tenant_id=row["tenant_id"],
            user_id=uid,
            payload=payload,
        )
    except Exception as exc:
        logger.warning(
            "chat_response_push_notify_failed session=%s error=%s", session_id[:8], type(exc).__name__
        )
        return {"sent": 0, "failed": 1, "error": type(exc).__name__}


async def notify_pipeline_job_complete(
    *,
    session_id: Optional[str],
    job_id: str,
    project: str,
    status: str,
) -> dict[str, Any]:
    """Best-effort web push when a pipeline_runner job reaches done/error (Phase 7)."""
    try:
        if not session_id:
            return {"sent": 0, "failed": 0, "skipped": "no_session_id"}
        await ensure_push_schema()
        sid = uuid.UUID(str(session_id))
        async with get_pool().acquire() as conn:
            row = await conn.fetchrow(
                "SELECT tenant_id::text, user_id FROM chat_sessions WHERE id = $1",
                sid,
            )
        if not row or not row["user_id"]:
            return {"sent": 0, "failed": 0, "skipped": "session_user_missing"}
        payload = {
            "title": "러너 완료",
            "body": f"{project} {job_id} — {status}"[:240],
            "url": f"/chat#{sid}",
            "tag": f"pipeline-job-{job_id}",
            "actions": [{"action": "open-chat", "title": "확인"}],
            "data": {"job_id": job_id, "project": project, "status": status},
        }
        return await send_web_push_to_user(
            tenant_id=row["tenant_id"],
            user_id=str(row["user_id"]),
            payload=payload,
        )
    except Exception as exc:
        logger.warning(
            "pipeline_job_push_notify_failed job=%s error=%s", str(job_id)[:40], type(exc).__name__
        )
        return {"sent": 0, "failed": 1, "error": type(exc).__name__}


async def notify_managed_browser_task(
    *,
    tenant_id: Optional[str],
    user_id: str,
    task_id: str,
    session_id: Optional[str],
    status: str,
    current_step: str = "",
) -> dict[str, Any]:
    """Send a best-effort push for managed browser task status changes."""
    uid = str(user_id or "").strip()
    if not uid:
        return {"sent": 0, "failed": 0, "skipped": "task_user_missing"}
    url = f"/browser-tasks?task_id={task_id}"
    if session_id:
        url += f"&session_id={session_id}"
    title_by_status = {
        "approval_required": "오비스 브라우저 승인 필요",
        "auth_required": "오비스 브라우저 인증 필요",
        "completed": "오비스 브라우저 작업 완료",
        "failed": "오비스 브라우저 작업 실패",
    }
    payload = {
        "title": title_by_status.get(status, "오비스 브라우저"),
        "body": (current_step or status or "상태가 변경되었습니다.")[:240],
        "url": url,
        "tag": f"browser-task-{task_id}-{status}",
        "actions": [{"action": "open-browser-task", "title": "확인"}],
        "data": {
            "event": "managed_browser_task",
            "task_id": task_id,
            "session_id": session_id,
            "status": status,
            "url": url,
        },
    }
    try:
        return await send_web_push_to_user(tenant_id=tenant_id, user_id=uid, payload=payload)
    except Exception as exc:
        logger.warning(
            "browser_task_push_notify_failed task=%s error=%s", task_id[:8], type(exc).__name__
        )
        return {"sent": 0, "failed": 1, "error": type(exc).__name__}
