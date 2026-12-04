"""Reuse runner submissions and stop consecutive failures for the same work."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta
from itertools import islice
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import structlog

from app.services.llm_cost_basis import RUNNER_CALL_SOURCES
from app.services.runner_title_dedup import (
    TASK_ID_PATTERN,
    extract_title,
    normalize_title,
    repeat_guard_enabled,
    task_id,
)

logger = structlog.get_logger(__name__)

REUSED = "repeat_guard_reused"
BLOCKED = "repeat_guard_blocked"
AUTO_HANDLED = "repeat_guard_auto_handled"
EXECUTION_HEADER = "x-aads-runner-source-execution"
BLOCK_MESSAGE = "같은 원인 2회 — 코드 차단 또는 원인 수정 필요"
KST = ZoneInfo("Asia/Seoul")
REUSE_STATUSES = ("queued", "claimed", "running", "awaiting_approval")
TERMINAL_STATUSES = ("done", "error", "failed", "rejected", "rejected_done", "cancelled", "build_fail", "deploy_failed", "review_failed")

_REWORK = re.compile(r"^[ \t]*REWORK_OF:[ \t]*(runner-[0-9a-z_-]+)[ \t\r]*$", re.M | re.I)
_FAILURE_CLASS = re.compile(r"^[a-z][a-z0-9_]*(?=[:(\s]|$)")
_REVIEW_CATEGORY = re.compile(r"\bcategory=([\w-]+)")
# _fail_job stores the failing command before " rc=N" in result_output.
SELF_VERIFY_COMMAND_PATTERN = r"^([^\n]+) rc=[0-9]+ (?:expect=[^ ]+ )?—"
_CEO_WORKSPACE = """lower(btrim(s.role_key)) = 'ceo' AND upper(btrim(w.project_key)) = 'CEO'
    AND '[CEO] 통합지시' IN (btrim(w.name), btrim(w.display_name))"""
_BEFORE_MODEL = {
    "blocked_dependency", "dedup_blocked", "cancelled_by_status", "cancelled_by_operator",
    "claim_lost_before_worktree", "start_aborted_terminal", "token_missing",
    "auth_unavailable", "rework_base_unavailable", "invalid_job_id", "git_workdir_missing",
    "worktree_path_busy", "git_fetch_failed", "origin_main_missing", "worktree_create_failed",
    "worktree_not_clean", "empty_instruction", "invalid_instruction_hex", "artifact_dir_unavailable",
    "invalid_project", "invalid_aads_target", "acct_repo_not_configured", "mockup_approval_required",
    "worktree_disk_low", "worktree_required", "workdir_missing",
}

_tier_record_tasks: set[asyncio.Task] = set()


def rework_parent(instruction: str) -> str:
    match = _REWORK.search(instruction or "")
    return match.group(1).lower() if match else ""


def has_repeat_identity(instruction: str) -> bool:
    return bool(task_id(instruction) or extract_title(instruction))


def source_execution_id() -> str:
    if not repeat_guard_enabled():
        return ""
    from app.services.chat_service import _current_execution_id

    return str(_current_execution_id.get() or "")


def submission_headers(headers: dict, instructions: list[str]) -> dict:
    if repeat_guard_enabled() and any(rework_parent(instruction) for instruction in instructions):
        if execution_id := source_execution_id():
            return {**headers, EXECUTION_HEADER: execution_id}
    return headers


async def _manual_rework(conn, tenant_id: str, session_id: str, parent: str, context: dict) -> bool:
    if not session_id or not parent:
        return False
    user = context.get("user") or {}
    user_id = str(user.get("user_id") or "")
    if user.get("user_role") == "ceo" and user_id and not user_id.startswith("system:"):
        return bool(await conn.fetchval(
            f"""SELECT EXISTS (
                SELECT 1 FROM chat_sessions s JOIN chat_workspaces w ON w.id = s.workspace_id
                 AND w.tenant_id = s.tenant_id
                WHERE s.id = $1::uuid AND s.tenant_id = $2::uuid
                  AND s.user_id::text = $3 AND {_CEO_WORKSPACE}
            )""",
            session_id, tenant_id, user_id,
        ))
    try:
        execution_id = UUID(str(context.get("source_execution_id") or ""))
    except ValueError:
        return False
    content = await conn.fetchval(
        f"""SELECT m.content
              FROM chat_sessions s JOIN chat_workspaces w ON w.id = s.workspace_id AND w.tenant_id = s.tenant_id
              JOIN chat_turn_executions e ON e.id = s.current_execution_id AND e.session_id = s.id
              JOIN chat_messages m ON m.id = e.user_message_id AND m.session_id = s.id AND m.tenant_id = s.tenant_id
             WHERE s.id = $1::uuid AND s.tenant_id = $2::uuid AND e.id = $3::uuid
               AND e.status IN ('running', 'retrying') AND {_CEO_WORKSPACE}
               AND m.role = 'user' AND m.deleted_at IS NULL AND NOT COALESCE(m.is_hidden, false)
               AND COALESCE(m.intent, '') NOT IN ('system_trigger', 'recovered_interrupt', 'interrupt_expired')
               AND m.content NOT LIKE '[시스템]%'""",
        session_id, tenant_id, execution_id,
    )
    return rework_parent(content or "") == parent


def _failure_class(value: str | None) -> str:
    match = _FAILURE_CLASS.match((value or "").strip().lower())
    return match.group() if match else ""


def _before_model(row: dict) -> bool:
    for value in (row["status"], row["phase"], row["error_detail"]):
        category = _failure_class(value)
        if category in _BEFORE_MODEL or category.startswith("retry_execution_"):
            return True
    return False


def _failure_signature(row: dict) -> tuple[str, str] | None:
    if row["status"] in {"done", "cancelled", "rejected_done"}:
        return None
    detail = row["error_detail"] or ""
    category = _failure_class(detail)
    if category == "self_verify_failed":
        command_key = row["self_verify_command_key"]
        return (category, command_key) if command_key else None
    if not category:
        return None
    review_category = _REVIEW_CATEGORY.search(detail) if category == "review_failed" else None
    return category, review_category.group(1).casefold() if review_category else ""


def repeated_failure(rows) -> list[str]:
    attempts = list(islice((row for row in rows if not _before_model(row)), 2))
    if len(attempts) == 2:
        first, second = map(_failure_signature, attempts)
        if first and first == second:
            return [row["job_id"] for row in attempts]
    return []


def _same_family(rows, identifier: str, title: str, lineage_parent: str):
    related = {lineage_parent} if lineage_parent else set()
    links = defaultdict(set)
    for row in rows:
        job_id = row["job_id"]
        row_identifier = task_id(row["instruction"] or "")
        if (identifier and row_identifier == identifier) or (
            title and not row_identifier and normalize_title(extract_title(row["instruction"])) == title
        ):
            related.add(job_id)
        if parent := row["parent_id"]:
            links[job_id].add(parent)
            links[parent].add(job_id)
    pending = list(related)
    while pending:
        neighbours = links[pending.pop()] - related
        related.update(neighbours)
        pending.extend(neighbours)
    return (row for row in rows if row["job_id"] in related)


# Filter TASK_ID in SQL. Titles use the same Python Unicode normalizer as the existing title guard.
_MATCH_WORK = r"""
    ($3 <> '' AND lower(btrim(substring(instruction from $5), E' \t\r')) = $3)
    OR ($3 = '' AND $4 <> '' AND instruction ~ 'TITLE:'
        AND COALESCE(btrim(substring(instruction from $5), E' \t\r'), '') = '')
"""

_ACTIVE_SQL = f"""
    SELECT job_id, status, instruction
      FROM pipeline_jobs
     WHERE project = $1 AND tenant_id = $2::uuid AND status = ANY($6::text[])
       AND ({_MATCH_WORK})
     ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'claimed' THEN 1
                          WHEN 'awaiting_approval' THEN 2 ELSE 3 END, created_at, job_id
"""

_HISTORY_SQL = f"""
    WITH RECURSIVE attempts AS (
        SELECT jobs.*, lower(substring(instruction from $9)) AS parent_id
        FROM (
        SELECT job_id, status, phase, error_detail, instruction,
               COALESCE(completed_at, updated_at) AS finished_at,
               CASE WHEN error_detail = 'self_verify_failed'
                    THEN md5(substring(result_output from $7)) END AS self_verify_command_key
          FROM pipeline_jobs
         WHERE project = $1 AND tenant_id = $2::uuid AND status = ANY($6::text[])
        UNION ALL
        SELECT job_id, status, row_data->>'phase', row_data->>'error_detail', row_data->>'instruction',
               COALESCE((row_data->>'completed_at')::timestamptz, updated_at),
               row_data->>'self_verify_command_key'
          FROM pipeline_jobs_archive
         WHERE project = $1 AND row_data->>'tenant_id' = $2::uuid::text AND status = ANY($6::text[])
        ) jobs
    ), family(job_id, parent_id) AS (
        SELECT job_id, parent_id FROM attempts WHERE ({_MATCH_WORK}) OR job_id = $8
        UNION
        SELECT a.job_id, a.parent_id FROM attempts a JOIN family f
          ON a.parent_id = f.job_id OR a.job_id = f.parent_id
    )
    SELECT a.* FROM attempts a JOIN family f ON f.job_id = a.job_id
     ORDER BY a.finished_at DESC NULLS LAST, a.job_id DESC
"""


async def _event(conn, job_id: str, tenant_id: str, project: str, kind: str, metadata: dict) -> None:
    await conn.execute(
        """INSERT INTO pipeline_runner_events (job_id, tenant_id, project, event_type, metadata, observed_at)
           VALUES ($1, $2::uuid, $3, $4, $5::jsonb, clock_timestamp())""",
        job_id, tenant_id, project, kind, json.dumps(metadata, ensure_ascii=False),
    )


async def check_submission(
    conn: Any, *, tenant_id: str, project: str, instruction: str, session_id: str,
    context: dict | None = None, automatic_rework: bool = False,
) -> dict | None:
    """Return a reuse or block outcome while the caller holds the submission lock."""
    if not repeat_guard_enabled():
        return None
    identifier = task_id(instruction)
    title = normalize_title(extract_title(instruction)) if not identifier else ""
    from app.services.goal_failure_retry import RESUBMIT_PARENT_PATTERN, resubmit_parent

    lineage_parent = resubmit_parent(instruction).lower()
    if not identifier and not title and not lineage_parent:
        return None

    def matches(row) -> bool:
        return bool(identifier) or normalize_title(extract_title(row["instruction"])) == title

    args = (project, tenant_id, identifier, title, "(?m)" + TASK_ID_PATTERN)
    parent = rework_parent(instruction)
    if (identifier or title) and (not parent or automatic_rework):
        rows = await conn.fetch(_ACTIVE_SQL, *args, REUSE_STATUSES)
        existing = next((row for row in rows if matches(row)), None)
        if existing:
            job_id = existing["job_id"]
            reason = "same_task_id" if identifier else "same_normalized_title"
            await _event(conn, job_id, tenant_id, project, REUSED, {"session_id": session_id, "reason": reason})
            return {
                "job_id": job_id, "status": existing["status"], "reused": True, "reason": reason,
                "message": f"진행 중인 기존 러너 작업을 사용합니다 ({job_id}, {reason}).",
            }
    if parent and not automatic_rework and await _manual_rework(conn, tenant_id, session_id, parent, context or {}):
        return None

    # NFKC title comparison requires Python. SQL seeds title-only candidates, then their
    # linked attempts are filtered to the matching family here.
    rows = await conn.fetch(
        _HISTORY_SQL, *args, TERMINAL_STATUSES, SELF_VERIFY_COMMAND_PATTERN, lineage_parent,
        "(?mi)" + RESUBMIT_PARENT_PATTERN + r"\y",
    )
    evidence = repeated_failure(_same_family(rows, identifier, title, lineage_parent))
    if not evidence:
        return None
    message = f"{BLOCK_MESSAGE} ({', '.join(evidence)})"
    await _event(conn, evidence[0], tenant_id, project, BLOCKED, {
        "session_id": session_id, "evidence_job_ids": evidence,
    })
    if session_id:
        digest = hashlib.sha256(":".join([session_id, *evidence]).encode()).hexdigest()
        await conn.execute(
            """WITH posted AS (
                   INSERT INTO chat_messages (session_id, tenant_id, role, content, intent, idempotency_key)
                   SELECT id, tenant_id, 'assistant', $3, 'runner_notification', $4 FROM chat_sessions
                    WHERE id = $1::uuid AND tenant_id = $2::uuid
                   ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING
                   RETURNING session_id
               )
               UPDATE chat_sessions SET message_count = message_count + 1, updated_at = NOW()
                WHERE id IN (SELECT session_id FROM posted)""",
            session_id, tenant_id, message, f"runner-repeat:{digest[:48]}",
        )
    return {
        "status": BLOCKED, "blocked": True,
        "reason": "same_failure_twice", "evidence_job_ids": evidence, "message": message,
    }


async def record_automatic_tier(tool_name: str, tool_input: dict, tier: str, *, schedule_id: str = "") -> None:
    if not repeat_guard_enabled():
        return

    session_id = str(tool_input.get("session_id") or "")
    tenant_id = str(tool_input.get("tenant_id") or "")
    try:
        if not session_id:
            from app.services.tool_executor import current_chat_session_id

            session_id = str(current_chat_session_id.get() or "")
        if not session_id and not tenant_id:
            return
        from app.core.db_pool import get_pool

        async with get_pool().acquire(timeout=1) as conn:
            if not tenant_id and session_id:
                tenant_id = await conn.fetchval(
                    "SELECT tenant_id::text FROM chat_sessions WHERE id::text = $1", session_id,
                )
            if not tenant_id:
                return
            await _event(
                conn, f"approval:{schedule_id or session_id or tenant_id}", tenant_id,
                str(tool_input.get("project") or "AADS"), AUTO_HANDLED,
                {"tool": tool_name, "tier": tier, "session_id": session_id},
            )
    except Exception as exc:
        logger.warning("repeat_guard_tier_event_failed", error_type=type(exc).__name__)


def schedule_automatic_tier(tool_name: str, tool_input: dict, tier: str) -> None:
    if not repeat_guard_enabled():
        return

    async def record() -> None:
        try:
            await record_automatic_tier(tool_name, tool_input, tier)
        except Exception as exc:
            logger.warning("repeat_guard_tier_event_failed", error_type=type(exc).__name__)

    task = asyncio.create_task(record())
    _tier_record_tasks.add(task)
    task.add_done_callback(_tier_record_tasks.discard)


def report_window(now: datetime) -> tuple[datetime, datetime]:
    end = now.astimezone(KST).replace(hour=9, minute=0, second=0, microsecond=0)
    if now < end:
        end -= timedelta(days=1)
    return end - timedelta(days=1), end


async def collect_report(conn, tenant_id: str, start: datetime, end: datetime) -> dict:
    counts = await conn.fetchrow(
        """SELECT COUNT(*) FILTER (WHERE event_type = $4) AS auto_handled,
                  COUNT(*) FILTER (WHERE event_type = $5) AS reused,
                  COUNT(*) FILTER (WHERE event_type = $6) AS blocked
             FROM pipeline_runner_events
            WHERE observed_at >= $1 AND observed_at < $2 AND tenant_id = $3::uuid
              AND event_type IN ($4, $5, $6)""",
        start, end, tenant_id, AUTO_HANDLED, REUSED, BLOCKED,
    )
    costs = await conn.fetchrow(
        """SELECT COALESCE(SUM(cost_usd), 0) AS cost_usd,
                  COUNT(*) FILTER (WHERE cost_usd IS NULL) AS unmeasured
             FROM oauth_usage_log
            WHERE created_at >= $1 AND created_at < $2 AND tenant_id = $3::uuid
              AND (NULLIF(btrim(job_id), '') IS NOT NULL OR call_source = ANY($4::text[]))""",
        start, end, tenant_id, sorted(RUNNER_CALL_SOURCES),
    )
    return {**dict(counts), **dict(costs)}


async def send_daily_report(now: datetime | None = None) -> None:
    if not repeat_guard_enabled():
        return
    from app.core.db_pool import get_pool
    from app.services.session_reporter import post_session_report

    start, end = report_window(now or datetime.now(KST))
    async with get_pool().acquire() as conn:
        ceo = await conn.fetchrow(
            f"""SELECT s.id::text AS session_id, s.tenant_id::text AS tenant_id
                  FROM chat_sessions s JOIN chat_workspaces w ON w.id = s.workspace_id AND w.tenant_id = s.tenant_id
                  JOIN tenants t ON t.id = s.tenant_id
                 WHERE t.slug = 'internal' AND t.deleted_at IS NULL AND {_CEO_WORKSPACE}
                 ORDER BY s.updated_at DESC, s.id LIMIT 1"""
        )
        if not ceo:
            logger.warning("repeat_guard_daily_report_no_ceo_session")
            return
        counts = await collect_report(conn, ceo["tenant_id"], start, end)
        body = (
            f"{start:%Y-%m-%d %H:%M} ~ {end:%Y-%m-%d %H:%M} KST\n"
            f"- 자동 처리(TIER_PASS/NOTIFY) {counts['auto_handled']}건\n"
            f"- 중복 제출 재사용 {counts['reused']}건\n"
            f"- 반복 실패 차단 {counts['blocked']}건\n"
            f"- 러너 기록 비용 합계 ${counts['cost_usd']:,.6f}"
        )
        if counts["unmeasured"]:
            body += f" (비용 미측정 호출 {counts['unmeasured']}건)"
        await post_session_report(
            session_id=ceo["session_id"], title="일일 자동 처리 보고", body=body,
            source="runner_repeat_guard", idempotency_key=f"runner-repeat-report:{end:%Y-%m-%d}",
            conn=conn,
        )
