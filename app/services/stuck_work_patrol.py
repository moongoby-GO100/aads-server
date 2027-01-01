"""멈춘 업무의 근거를 조회하고 담당 세션에 내부 턴을 요청한다."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import traceback
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import UUID
from zoneinfo import ZoneInfo

import structlog
from asyncpg import QueryCanceledError

from app.core.db_pool import get_pool
from app.core.feature_flags import get_flag
from app.services import (
    ohvis_alert,
    patrol_guard,
    runner_todo_sync,
    session_auto_approve_policy,
    todo_nudge,
)
from app.services.chat_todo_service import _normalize_metadata, todo_priority
from app.services.goal_failure_retry import parse_supersede_markers
from app.services.runner_todo_sync import title_of

logger = structlog.get_logger(__name__)

_FLAG = patrol_guard.FLAG
_QUERY_SECONDS = 5
_TODO_LOCK_SECONDS = 0.25
_CYCLE_SECONDS = 30
_OUTCOME_SECONDS = 10
_MAX_PER_CYCLE = 20
_RETRY_AFTER = timedelta(hours=24)
_NUDGE_COOLDOWN = timedelta(hours=1)
_MAX_BUNDLE_ITEMS = 6
_MESSAGE_BYTES = 8192
_POLICY_BYTES = 1200
_KST = ZoneInfo("Asia/Seoul")
_send_tasks: dict[str, asyncio.Task] = {}


@dataclass
class _CycleStats:
    stage_ms: dict[str, int] = field(default_factory=dict)
    skipped: set[str] = field(default_factory=set)
    deadline: float | None = None
    history_retried: bool = False

    @asynccontextmanager
    async def stage(self, name, *, timeout=None):
        started = monotonic()
        try:
            async with asyncio.timeout(timeout):
                yield
        except (Exception, asyncio.CancelledError):
            self.skipped.add(name)
            raise
        finally:
            elapsed = round((monotonic() - started) * 1000)
            self.stage_ms[name] = self.stage_ms.get(name, 0) + elapsed

    @asynccontextmanager
    async def query(self, conn, name, *, timeout=None):
        # 취소된 SQL은 savepoint로 되돌리고 외부 거래의 순찰 잠금은 유지한다.
        async with self.stage(name), conn.transaction(), asyncio.timeout(timeout or _QUERY_SECONDS):
            yield


@dataclass(frozen=True)
class _Notice:
    session_id: str
    tenant_id: UUID
    message: str
    evidence: list[tuple[str, str]]
    idempotency_key: str
    projects: set[str]


# requested_by 는 next_step 의 세션 키다. 다른 종류의 카드는 메시지나 브라우저
# 업무에도 출처가 남는다. 같은 테넌트에서 확인된 세션만 실행 근거에 사용한다.
_APPROVALS = r"""
WITH cards AS MATERIALIZED (
    SELECT a.id, a.tenant_id, a.approval_scope, a.action_summary, a.decided_at,
           a.created_at, a.expires_at, a.action_type, a.decision, a.updated_at, a.work_key,
           COALESCE(s.id, m.session_id, bs.id) AS origin_session,
           left(a.id::text, 8) AS short_id
      FROM agent_permission_requests a
      LEFT JOIN chat_sessions s ON s.tenant_id = a.tenant_id AND s.id = CASE
           WHEN a.requested_by ~* '^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$'
           THEN a.requested_by::uuid END
      LEFT JOIN chat_messages m ON m.id = a.source_message_id AND m.tenant_id = a.tenant_id
      LEFT JOIN browser_tasks b ON b.id = a.task_id AND b.tenant_id = a.tenant_id
      LEFT JOIN chat_sessions bs ON bs.id = b.session_id AND bs.tenant_id = a.tenant_id
     WHERE a.expires_at > $1::timestamptz AND a.created_at <= $1::timestamptz
       AND (a.decision = 'pending' OR (a.decision = 'approved' AND a.decided_at <= $1::timestamptz
            AND (a.action_type = 'next_step' OR a.expires_at <= $1::timestamptz + interval '2 hours')))
), newer AS MATERIALIZED (
    SELECT n.id, n.created_at, n.tenant_id, n.action_type, n.work_key,
           n.approval_scope->'target'->>'kind' AS kind,
           n.approval_scope->'target'->>'id' AS target_id
      FROM agent_permission_requests n
     WHERE n.created_at > (SELECT min(created_at) FROM cards) AND n.created_at <= $1::timestamptz
), replacement AS (
    -- 두 조건이 같은 재발급을 찾아도 카드당 최신 한 건만 남긴다.
    SELECT DISTINCT ON (card_id) card_id, id FROM (
        SELECT a.id AS card_id, n.id, n.created_at
          FROM cards a JOIN newer n ON n.tenant_id = a.tenant_id AND n.action_type = a.action_type
           AND n.created_at > a.created_at AND n.work_key = NULLIF(a.work_key, '')
        UNION ALL
        SELECT a.id AS card_id, n.id, n.created_at
          FROM cards a JOIN newer n ON n.tenant_id = a.tenant_id AND n.action_type = a.action_type
           AND n.created_at > a.created_at AND n.kind = a.approval_scope->'target'->>'kind'
           AND n.kind IN ('proposal_key', 'document', 'runner_retry')
           AND n.target_id = NULLIF(a.approval_scope->'target'->>'id', '')
    ) matches ORDER BY card_id, created_at DESC, id DESC
), eligible AS MATERIALIZED (
    SELECT a.* FROM cards a LEFT JOIN replacement ON replacement.card_id = a.id
     WHERE a.decision = 'approved' AND replacement.id IS NULL AND a.origin_session IS NOT NULL
), recent_jobs AS MATERIALIZED (
    -- 가장 이른 결정 시각은 안전한 하한일 뿐이며 카드별 시각 조건은 아래에서 다시 적용한다.
    SELECT tenant_id, chat_session_id, created_at, started_at, job_id, instruction
      FROM pipeline_jobs
     WHERE GREATEST(created_at, started_at) > (SELECT min(decided_at) FROM eligible)
), recent_deploys AS MATERIALIZED (
    SELECT d.created_at, d.phase_started_at, d.runner_job_id, d.release_title,
           d.release_summary, d.request_payload, d.chat_session_id,
           j.tenant_id AS job_tenant, j.chat_session_id AS job_session
      FROM deploy_runs d
      LEFT JOIN pipeline_jobs j ON j.job_id = d.runner_job_id AND j.project = d.project
     WHERE GREATEST(d.created_at, d.phase_started_at) > (SELECT min(decided_at) FROM eligible)
), executed AS (
    SELECT a.id FROM eligible a CROSS JOIN recent_jobs j
     WHERE j.tenant_id = a.tenant_id AND j.chat_session_id = a.origin_session::text
       AND GREATEST(j.created_at, j.started_at) > a.decided_at
       AND concat_ws(' ', j.job_id, j.instruction) ~* ('\m' || a.short_id || '\M')
    UNION
    SELECT a.id FROM eligible a CROSS JOIN directive_drafts d
     WHERE d.tenant_id = a.tenant_id AND d.session_id = a.origin_session
       AND d.status IN ('draft', 'approved', 'sent') AND d.updated_at > a.decided_at
       AND concat_ws(' ', d.title, d.content) ~* ('\m' || a.short_id || '\M')
    UNION
    SELECT a.id FROM eligible a CROSS JOIN project_document_revisions r
     WHERE r.tenant_id = a.tenant_id AND r.source_session_id = a.origin_session
       AND r.created_at > a.decided_at
       AND concat_ws(' ', r.source_task_id, r.source_path, r.change_summary, r.content)
           ~* ('\m' || a.short_id || '\M')
    UNION
    SELECT a.id FROM eligible a CROSS JOIN recent_deploys d
     WHERE COALESCE(d.chat_session_id::text, d.job_session) = a.origin_session::text
       AND (d.job_tenant IS NULL OR d.job_tenant = a.tenant_id)
       AND GREATEST(d.created_at, d.phase_started_at) > a.decided_at
       AND concat_ws(' ', d.runner_job_id, d.release_title, d.release_summary, d.request_payload)
           ~* ('\m' || a.short_id || '\M')
)
SELECT a.id::text AS item_id, a.tenant_id, a.origin_session::text AS session_id,
       a.approval_scope->>'project' AS project, a.action_summary AS title,
       COALESCE(a.decided_at, a.created_at) AS stalled_at, a.expires_at, a.action_type,
       a.decision AS evidence_status, a.updated_at AS evidence_updated_at,
       replacement.id::text AS replacement_id, executed.id IS NOT NULL AS executed
  FROM cards a LEFT JOIN replacement ON replacement.card_id = a.id
  LEFT JOIN executed ON executed.id = a.id
"""

_DOCUMENTS = """
SELECT 'document' AS kind, r.id::text AS item_id, h.tenant_id,
       COALESCE(r.source_session_id, g.owner_session_id)::text AS session_id,
       h.project_key AS project, h.document_key AS title,
       COALESCE(state.created_at, r.created_at) AS stalled_at, g.priority,
       review.id AS review_id, review.verdict, r.doc_tier, COALESCE(state.action, 'draft') AS state,
       GREATEST(r.created_at, state.created_at, review.created_at) AS evidence_updated_at
  FROM project_document_heads h
  JOIN project_document_revisions r ON r.id = h.latest_revision_id
       AND r.head_id = h.id AND r.tenant_id = h.tenant_id AND r.project_key = h.project_key
  LEFT JOIN goals g ON g.id = r.goal_id AND g.tenant_id = h.tenant_id AND g.project = h.project_key
  LEFT JOIN LATERAL (
       SELECT e.action, e.created_at FROM project_document_events e
        WHERE e.head_id = h.id AND e.revision_id = r.id AND e.tenant_id = h.tenant_id
          AND e.project_key = h.project_key AND e.action IN ('review', 'approved', 'archived')
        ORDER BY e.id DESC LIMIT 1
  ) state ON true
  LEFT JOIN LATERAL (
       SELECT v.id, v.verdict, v.created_at FROM project_document_reviews v
        WHERE v.head_id = h.id AND v.revision_id = r.id AND v.tenant_id = h.tenant_id
          AND v.project_key = h.project_key AND (v.role = 'cross' OR v.cross_company)
        ORDER BY v.id DESC LIMIT 1
  ) review ON true
 WHERE h.approved_revision_id IS DISTINCT FROM r.id
   AND (g.id IS NULL OR g.paused_at IS NULL)
   AND r.created_at < $1::timestamptz - interval '30 minutes'
   AND r.created_at >= $1::timestamptz - interval '7 days'
"""

_RUNNER_JOBS = r"""
SELECT 'runner_job' AS kind, j.job_id AS item_id, j.tenant_id,
       COALESCE(NULLIF(j.chat_session_id, ''), m.owner_session_id::text, g.owner_session_id::text)
           AS session_id,
       j.project, j.instruction, j.completed_at AS stalled_at, g.priority,
       j.status AS evidence_status, GREATEST(j.updated_at, j.completed_at) AS evidence_updated_at,
       COALESCE((
           SELECT json_agg(json_build_object('job_id', followup.job_id,
                          'status', followup.status, 'instruction', followup.instruction)
                          ORDER BY followup.created_at DESC, followup.job_id DESC)
             FROM pipeline_jobs followup
            WHERE followup.tenant_id = j.tenant_id AND followup.job_id <> j.job_id
              AND followup.created_at > j.created_at
              AND position(j.job_id IN followup.instruction) > 0
       ), '[]'::json) AS followups
  FROM pipeline_jobs j
  LEFT JOIN milestones m ON m.id = j.milestone_id AND m.tenant_id = j.tenant_id
  LEFT JOIN goals g ON g.id = COALESCE(m.goal_id, j.goal_id)
       AND g.tenant_id = j.tenant_id AND g.project = j.project
 WHERE j.status = 'error' AND j.completed_at BETWEEN $1::timestamptz - interval '6 hours' AND $1::timestamptz
   AND (g.id IS NULL OR g.paused_at IS NULL)
 ORDER BY j.completed_at, j.job_id
 LIMIT 500
"""

_MILESTONES = r"""
WITH activity AS (
    SELECT 'milestone' AS kind, m.id::text AS item_id, m.tenant_id,
           g.owner_session_id::text AS session_id, g.project, g.priority,
           g.title AS goal_title, m.title, m.status || '/' || g.status AS evidence_status,
           GREATEST(m.updated_at, h.updated_at,
               (SELECT max(w.updated_at) FROM work_items w
                 WHERE w.milestone_id = m.id AND w.goal_id = g.id
                   AND w.tenant_id = m.tenant_id AND w.project = g.project),
               (SELECT max(j.updated_at) FROM goal_task_links l
                 JOIN pipeline_jobs j ON j.job_id = l.task_id AND j.tenant_id = l.tenant_id
                  AND j.project = g.project
                 WHERE l.milestone_id = m.id AND l.tenant_id = m.tenant_id
                   AND l.task_type = 'pipeline_job' AND l.link_state = 'active')
           ) AS stalled_at
      FROM milestones m
      JOIN goals g ON g.id = m.goal_id AND g.tenant_id = m.tenant_id AND g.project = m.project
      LEFT JOIN project_handover_entries h ON h.tenant_id = m.tenant_id AND h.project_key = g.project
           AND h.entry_key = 'ms:' || m.id::text || ':state'
     WHERE g.status IN ('active', 'blocked') AND m.status IN ('in_progress', 'blocked')
       AND g.paused_at IS NULL
)
SELECT * FROM activity
 WHERE stalled_at < $1::timestamptz - interval '24 hours'
 ORDER BY CASE WHEN upper(btrim(priority)) IN ('P0', 'P1', 'P2', 'P3')
               THEN upper(btrim(priority))
               ELSE substring(title FROM '\[(P[0-3])(?:/(?:XS|S|M|L|XL))?\]') END NULLS LAST,
          stalled_at, item_id
 LIMIT 500
"""

_TODOS = rf"""
SELECT 'todo' AS kind, t.id::text AS item_id, s.tenant_id, s.id::text AS session_id,
       w.project_key AS project, t.title, t.metadata, t.updated_at AS stalled_at,
       t.metadata->>'nudge_last_at' AS nudge_last_at, t.status AS evidence_status
  FROM chat_todo_items t
  JOIN chat_sessions s ON s.id = t.session_id
  JOIN chat_workspaces w ON w.id = s.workspace_id AND w.tenant_id = s.tenant_id
 WHERE t.status IN ('pending', 'in_progress')
   AND t.updated_at <= $1::timestamptz - interval '120 minutes'
   AND (t.metadata->>'priority' IN ('P0', 'P1') OR t.title ~ '\[P[01](/(XS|S|M|L|XL))?\]')
   {todo_nudge.TODO_GOAL_PAUSE_FILTER}
 ORDER BY CASE WHEN upper(btrim(t.metadata->>'priority')) IN ('P0', 'P1', 'P2', 'P3')
               THEN upper(btrim(t.metadata->>'priority'))
               ELSE substring(t.title FROM '\[(P[0-3])(?:/(?:XS|S|M|L|XL))?\]') END,
          t.updated_at, t.id
 LIMIT 500
"""

_APPROVED_CARD_TODO = """
SELECT DISTINCT ON (t.session_id, t.metadata->>'card_id')
       t.id, t.session_id, t.status, t.metadata
  FROM chat_todo_items t
  JOIN unnest($1::uuid[], $2::text[]) AS cards(session_id, card_id)
    ON t.session_id = cards.session_id AND t.metadata->>'card_id' = cards.card_id
 WHERE t.source = 'approved_card'
 ORDER BY t.session_id, t.metadata->>'card_id', t.id DESC
"""

_DEPLOYS = """
SELECT 'deploy' AS kind, d.id::text AS item_id,
       COALESCE(s.tenant_id, j.tenant_id, public.aads_internal_tenant_id()) AS tenant_id,
       COALESCE(d.chat_session_id::text, NULLIF(j.chat_session_id, ''),
                m.owner_session_id::text, g.owner_session_id::text) AS session_id,
       d.project, d.phase AS title, COALESCE(d.phase_started_at, d.updated_at) AS stalled_at,
       g.priority, COALESCE(d.release_title, j.instruction) AS release_title, d.status,
       GREATEST(d.phase_started_at, d.updated_at) AS evidence_updated_at
  FROM deploy_runs d
  LEFT JOIN chat_sessions s ON s.id = d.chat_session_id
  LEFT JOIN pipeline_jobs j ON j.job_id = d.runner_job_id AND j.project = d.project
       AND (s.tenant_id IS NULL OR s.tenant_id = j.tenant_id)
  LEFT JOIN milestones m ON m.id = j.milestone_id AND m.tenant_id = j.tenant_id
  LEFT JOIN goals g ON g.id = COALESCE(m.goal_id, j.goal_id)
       AND g.tenant_id = j.tenant_id AND g.project = d.project
 WHERE (g.id IS NULL OR g.paused_at IS NULL)
   AND ((d.status = 'blocked'
         AND GREATEST(d.phase_started_at, d.updated_at)
             BETWEEN $1::timestamptz - interval '24 hours' AND $1::timestamptz
         AND NOT EXISTS (
             SELECT 1 FROM deploy_runs followup
              WHERE followup.project = d.project AND followup.id <> d.id
                AND followup.created_at > d.created_at AND followup.created_at <= $1::timestamptz
         ))
        OR (d.status = 'running' AND d.phase_started_at < $1::timestamptz))
"""

_SCANS = {
    "approvals": _APPROVALS,
    "documents": _DOCUMENTS,
    "runner_jobs": _RUNNER_JOBS,
    "deploys": _DEPLOYS,
    "milestones": _MILESTONES,
    "todos": _TODOS,
}

_PRIORITY_ORDER = ("P0", "P1", "P2", "P3", None)
_ORDER = {
    "expiring_approval": 0, "approval": 0, "document": 1,
    "deploy": 2, "runner_job": 3, "milestone": 4, "todo": 5,
}

_MESSAGES = {
    "expiring_approval": ("만료 임박 승인 카드", "먼저 실제 상태(배포 원장·커밋·러너·파일·서버)를 조회해 이미 끝났는지 확인하세요. 끝났으면 다시 실행하지 말고 확인한 근거만 보고하세요. 확인할 수 없으면 실행하지 말고 사유를 보고하세요. 끝나지 않은 것이 확인된 경우에만 승인 범위 안에서 진행하세요."),
    "approval": ("승인 뒤 실행 근거가 없는 카드", "먼저 실제 상태(배포 원장·커밋·러너·파일·서버)를 조회해 이미 끝났는지 확인하세요. 끝났으면 다시 실행하지 말고 확인한 근거만 보고하세요. 확인할 수 없으면 실행하지 말고 사유를 보고하세요. 끝나지 않은 것이 확인된 경우에만 승인 범위 안에서 진행하세요."),
    "document": ("검토·승인 대기 정본 문서", "최신 판본의 교차검토 결과와 남은 승인 단계를 확인하세요."),
    "deploy": ("멈춘 배포 단계", "배포 단계의 차단 사유와 최근 상태 기록을 확인하세요."),
    "runner_job": ("후속 작업이 없는 러너 오류", "실패 로그를 확인하고 재작업 필요 여부를 판단하세요."),
    "milestone": ("멈춘 마일스톤", "직전 판단(ms:{milestone_id}:state)과 막힌 이유, 다음 조치를 보고하세요."),
    "todo": ("진행이 멈춘 TODO", "현재 진행 상황과 막힌 이유를 확인하세요."),
}

_REPORT_INSTRUCTIONS = (
    "근거와 다음에 필요한 조치만 보고하세요. 승인 카드, 배포, 러너 작업은 생성하거나 실행하지 마세요."
)
_ACT_INSTRUCTIONS = (
    "이 세션의 자동승인 범위(허용: {labels}) 안의 다음 조치는 실제로 진행하세요. "
    "담당 프로젝트에서 순찰 허용 목록과 자동승인 범주에 모두 해당하는 도구만 쓰세요. "
    "범위 밖(실매매·삭제·자격증명·운영 배포·DB 쓰기 중 허용되지 않은 것)은 필요한 조치만 보고하세요. "
    "이번 순찰에서 실행하는 조치는 1건까지입니다. 결과(job_id·커밋·문서 key)를 보고하세요."
)

_LOCK = "SELECT pg_try_advisory_xact_lock(hashtext($1))"
_INTERNAL_TENANT = "SELECT public.aads_internal_tenant_id()"
_DAILY_REPORT = """
SELECT id, message FROM alert_history WHERE category = $1 AND title = $2 ORDER BY id DESC LIMIT 1
"""
_UPDATE_DAILY_REPORT = "UPDATE alert_history SET message = $2 WHERE id = $1"
_EVIDENCE_MARKER = r"(?:^|\n)순찰 키 ([0-9a-f]{64})\n근거 지문 ([0-9a-f]{64})(?=\n|$)"

# 순찰 키는 세션과 무관하다. 재배정되거나 이전 세션이 사라져도 같은 테넌트의
# 발송 기록을 찾도록 세션 조건 대신 순찰 메시지만 먼저 추려 정규식을 적용한다.
_HISTORY = f"""
WITH messages AS MATERIALIZED (
    SELECT m.tenant_id, m.created_at, m.content
      FROM chat_messages m
     WHERE m.tenant_id = ANY($3::uuid[])
       AND m.created_at >= $2::timestamptz - interval '2 days'
       AND m.role = 'user' AND m.intent IN ('system_trigger', 'auto_reaction')
       AND m.content LIKE '%[멈춘 일] %' AND m.content LIKE '%순찰 키 %'
), deferred_candidates AS MATERIALIZED (
    -- 시간·상태 후보를 먼저 확정해 오래된 행의 TOAST 본문 평가를 피한다.
    SELECT q.session_id, q.status, q.created_at, q.completed_at, q.system_message
      FROM chat_deferred_reactions q
     WHERE (COALESCE(q.completed_at, q.created_at) >= $2::timestamptz - interval '2 days'
            OR q.status IN ('pending', 'claimed'))
), deferred AS (
    SELECT s.tenant_id, q.created_at, q.system_message,
           CASE WHEN q.status IN ('pending', 'claimed') THEN $2::timestamptz
                ELSE COALESCE(q.completed_at, q.created_at) END AS wake_at
      FROM deferred_candidates q
      JOIN chat_sessions s ON s.id = q.session_id
     WHERE s.tenant_id = ANY($3::uuid[])
       AND q.system_message LIKE '[멈춘 일] %' AND q.system_message LIKE '%순찰 키 %'
), notices AS (
    SELECT m.tenant_id, k.key[1] AS item_key, k.key[2] AS fingerprint,
           m.created_at, m.created_at AS wake_at
      FROM messages m
     CROSS JOIN LATERAL regexp_matches(m.content, '{_EVIDENCE_MARKER}', 'g') AS k(key)
     WHERE k.key[1] = ANY($1::text[])
    UNION ALL
    SELECT q.tenant_id, k.key[1], k.key[2], q.created_at, q.wake_at
      FROM deferred q
     CROSS JOIN LATERAL regexp_matches(q.system_message, '{_EVIDENCE_MARKER}', 'g') AS k(key)
     WHERE k.key[1] = ANY($1::text[])
)
SELECT DISTINCT ON (tenant_id, item_key) tenant_id, item_key, fingerprint, created_at, wake_at
  FROM notices
 ORDER BY tenant_id, item_key, created_at DESC, wake_at DESC
"""

_OUTCOME = r"""
WITH notices AS (
    SELECT m.id, m.created_at FROM chat_messages m
     WHERE m.tenant_id = $1::uuid AND m.session_id = $3::uuid
       AND m.created_at >= $6::timestamptz - interval '2 days'
       AND m.role = 'user' AND m.intent IN ('system_trigger', 'auto_reaction')
       AND position($2::text IN m.content) > 0 AND m.content LIKE '%[멈춘 일] %'
), jobs AS (
    SELECT j.status, j.review_verdict, j.job_id
      FROM pipeline_jobs j
     WHERE j.tenant_id = $1::uuid AND j.project = $4::text
       AND j.chat_session_id = ($3::uuid)::text
       AND j.instruction ~* ('(^|[^[:alnum:]_])' || $5::text || '([^[:alnum:]_]|$)')
       AND j.created_at >= (SELECT min(created_at) FROM notices)
     ORDER BY j.created_at DESC, j.job_id DESC LIMIT 1
), turns AS MATERIALIZED (
    SELECT e.user_message_id, e.assistant_message_id, e.status, n.created_at
      FROM chat_turn_executions e JOIN notices n ON n.id = e.user_message_id
     WHERE e.session_id = $3::uuid
), approval_candidates AS MATERIALIZED (
    -- 세션의 메시지와 테넌트로 후보를 확정한 뒤 본문 정규식을 평가한다.
    SELECT a.decision, a.action_summary, a.approval_scope, a.created_at, a.id
      FROM agent_permission_requests a
      JOIN turns t ON a.source_message_id IN (t.user_message_id, t.assistant_message_id)
     WHERE a.tenant_id = $1::uuid
), approval AS (
    SELECT a.decision FROM approval_candidates a
     WHERE concat_ws(' ', a.action_summary, a.approval_scope::text)
           ~* ('(^|[^[:alnum:]_])' || $5::text || '([^[:alnum:]_]|$)')
     ORDER BY a.created_at DESC, a.id DESC LIMIT 1
), turn_state AS (
    SELECT t.status FROM turns t
     ORDER BY t.created_at DESC LIMIT 1
)
SELECT (SELECT row_to_json(jobs) FROM jobs) AS job,
       (SELECT row_to_json(approval) FROM approval) AS approval,
       (SELECT status FROM turn_state) AS turn_status
"""


def _outcome(record):
    if not record:
        return None, None
    def unpack(value):
        return json.loads(value) if isinstance(value, str) else value
    job, approval = unpack(record['job']), unpack(record['approval'])
    if job:
        status = (job['status'] or '').lower()
        verdict = (job['review_verdict'] or '').upper()
        evidence = (job['job_id'], status, verdict)
        if status in ('error', 'failed', 'rejected', 'rejected_done', 'cancelled', 'canceled') or verdict == 'REQUEST_CHANGES':
            return 'failed', evidence
        if status == 'done' and verdict == 'APPROVE':
            return 'verified', evidence
        if status in ('queued', 'claimed', 'running', 'deploying', 'rolling_back'):
            return 'running', evidence
    if record['turn_status'] in ('running', 'retrying'):
        return 'running', None
    if job:
        return (status if status in ('awaiting_approval', 'approved') else 'unknown'), evidence
    if approval and approval['decision'] in ('pending', 'approved'):
        return ('awaiting_approval' if approval['decision'] == 'pending' else 'approved'), None
    return None, None

# 우회 라우팅까지 끝낸 실제 수신 세션으로 주기당 상한을 적용한다.
_RECIPIENTS = """
SELECT n.position, COALESCE(direct.id, owner.id)::text AS session_id
  FROM jsonb_to_recordset($1::jsonb) AS n(
       tenant_id uuid, session_id text, project text, position int)
  LEFT JOIN chat_sessions direct ON direct.tenant_id = n.tenant_id AND direct.id = CASE
       WHEN n.session_id ~* '^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$'
       THEN n.session_id::uuid END
  LEFT JOIN LATERAL (
       SELECT s.id FROM tenant_memberships tm
       JOIN chat_sessions s ON s.tenant_id = tm.tenant_id AND s.user_id = tm.user_id
       JOIN chat_workspaces w ON w.id = s.workspace_id AND w.tenant_id = s.tenant_id
        WHERE direct.id IS NULL AND tm.tenant_id = n.tenant_id AND tm.role = 'owner'
          AND tm.status = 'active' AND tm.deleted_at IS NULL
        ORDER BY COALESCE(w.project_key = n.project, false) DESC, s.updated_at DESC, s.id
        LIMIT 1
  ) owner ON true
 WHERE COALESCE(direct.id, owner.id) IS NOT NULL
"""

_RECENT_NUDGES = """
SELECT DISTINCT session_id::text AS session_id FROM chat_todo_items
 WHERE (metadata->>'nudge_last_at')::timestamptz >= $1
"""

# 후보 판정에 실패할 때는 활성 P0/P1 또는 최근 재알림이 있는 세션만 보류한다.
_NUDGE_RISK = """
SELECT DISTINCT session_id::text AS session_id FROM chat_todo_items
 WHERE (status IN ('pending', 'in_progress') AND metadata->>'priority' IN ('P0', 'P1'))
    OR (metadata->>'nudge_last_at')::timestamptz >= $1
"""

_DISABLED_RECIPIENTS = """
SELECT p.tenant_id, p.session_id::text AS session_id
  FROM unnest($1::uuid[], $2::uuid[]) AS r(tenant_id, session_id)
  JOIN session_work_patrol_settings p USING (tenant_id, session_id)
 WHERE NOT p.enabled
"""


def _priority(row):
    return todo_priority(
        row.get("release_title") or row["title"], row.get("metadata", {"priority": row.get("priority")}),
    )


def _sort_key(row):
    return _PRIORITY_ORDER.index(_priority(row)), _ORDER[row["kind"]], row["stalled_at"], row["item_id"]


def _message(row, now):
    label, action = _MESSAGES[row["kind"]]
    minutes = int((now - row["stalled_at"]).total_seconds() // 60)
    title = " ".join((row["title"] or "").split())[:120]
    location = " ".join((row["project"] or "").split())[:120]
    location = location or ("담당 세션" if row["session_id"] else "출처 세션 미지정")
    evidence = row["item_id"]
    if row.get("failed_followup_id"):
        evidence += f", 마지막 후속 {row['failed_followup_id']}"
    if row.get("patrol_failure"):
        job_id, status, verdict = row["patrol_failure"]
        evidence += f", 순찰 후속 {job_id} ({status}, 검토 {verdict or '없음'})"
    if row["kind"] == "milestone":
        goal_title = " ".join(row["goal_title"].split())[:120]
        title = f"{goal_title} / {title}"
        action = action.format(milestone_id=evidence)
    if row.get("review_id"):
        evidence += f", 검토 {row['review_id']} ({row['verdict']})"
    expiry = ""
    if row["kind"] == "expiring_approval":
        remaining = int((row["expires_at"] - now).total_seconds() // 60)
        expiry = f", 만료까지 {remaining}분"
    return (f"[멈춘 일] {location} · {label} · {title} · {minutes}분 경과{expiry}\n"
            f"근거 {evidence}\n{action}")


def _message_keys(row):
    # 승인 분류가 바뀌어도 같은 항목으로 취급한다.
    kind = "approval" if row["kind"] == "expiring_approval" else row["kind"]
    item = f"{_FLAG}:{row['tenant_id']}:{kind}:{row['item_id']}"
    state = row.get("evidence_status") or row.get("status")
    if kind == "document":
        state = (row["state"], row["verdict"], row["review_id"], row["doc_tier"])
    elif kind == "deploy":
        state = (state, row["title"])
    updated_at = row.get("evidence_updated_at") or row["stalled_at"]
    evidence = json.dumps((row["item_id"], state, updated_at.astimezone(UTC).isoformat()))
    return hashlib.sha256(item.encode()).hexdigest(), hashlib.sha256(evidence.encode()).hexdigest()


def _available_key(keys, previous, now):
    item_key, fingerprint = keys
    if previous and previous["fingerprint"] == fingerprint and previous["wake_at"] > now - _RETRY_AFTER:
        return None
    # 전송 키는 재시도 가능한 새 깨우기마다 달라야 한다. 순찰 이력은 항목 키로 조회한다.
    bucket = int(now.timestamp() // _RETRY_AFTER.total_seconds())
    last = previous["created_at"].isoformat() if previous else ""
    return hashlib.sha256(f"{item_key}:{fingerprint}:{last}:{bucket}".encode()).hexdigest()


def _history_marker(item_key, fingerprint):
    return f"순찰 키 {item_key}\n근거 지문 {fingerprint}"


def _bundle_header(shown, deferred):
    return f"{patrol_guard.NOTICE_PREFIX}{shown}건\n이번 {shown}건, 다음 순찰 {deferred}건"


def _bundle_message(items, now):
    total = len(items)
    budget = _MESSAGE_BYTES - _POLICY_BYTES - len(_bundle_header(total, total).encode())
    lines = []
    for row, keys, _ in items[:_MAX_BUNDLE_ITEMS]:
        message = _message(row, now)
        size = len(message.encode()) + len(_history_marker(*keys).encode()) + 3
        if size > budget:
            break
        budget -= size
        lines.append(message)
    shown = len(lines)
    return "\n\n".join([_bundle_header(shown, total - shown), *lines]), shown


def _human_decision(row):
    if row["kind"] == "document" and row["verdict"] == "pass" and row["doc_tier"] in ("D2", "D3"):
        return "교차검토 통과 · 대표님 승인 대기"
    if row.get("replacement_id"):
        return f"새 카드 {row['replacement_id']}로 대체됨"
    if row["kind"] in ("approval", "expiring_approval") and row.get("evidence_status") == "pending":
        return "승인 카드 결정 대기"
    return None


def _approval_kind(row, now):
    if row["executed"] or row["expires_at"] <= now:
        return None
    if row.get("replacement_id") or row.get("evidence_status") == "pending":
        return "approval"
    if now < row["expires_at"] <= now + timedelta(hours=2):
        return "expiring_approval"
    if row["action_type"] == "next_step" and row["stalled_at"] <= now - timedelta(minutes=30):
        return "approval"
    return None


def _runner_followups(row):
    followups = row["followups"]
    if isinstance(followups, str):
        followups = json.loads(followups)
    failed_id = None
    for followup in followups:
        if not any(job_id == row["item_id"] for job_id, _ in
                   parse_supersede_markers(followup["instruction"])):
            continue
        if str(followup["status"] or "").lower() not in {
            "error", "failed", "rejected", "rejected_done", "cancelled", "canceled",
        }:
            return True, None
        failed_id = failed_id or followup["job_id"]
    return False, failed_id


def _matches(row, now):
    match row["kind"]:
        case "document":
            if row["state"] not in ("draft", "review") or row["stalled_at"] >= now - timedelta(minutes=30):
                return False
            return (
                row["verdict"] in ("attempt_failed", "blocked")
                or row["state"] == "review"
                or (row["verdict"] == "pass" and row["doc_tier"] in ("D2", "D3"))
            )
        case "runner_job":
            return not row["has_followup"]
        case "todo":
            last_nudge = None
            if row["nudge_last_at"]:
                try:
                    last_nudge = datetime.fromisoformat(row["nudge_last_at"]).astimezone(UTC)
                except ValueError:
                    logger.warning("stuck_work_patrol_invalid_nudge_timestamp", todo_id=row["item_id"])
            return (
                _priority(row) in ("P0", "P1")
                and (last_nudge is None or last_nudge <= now - _NUDGE_COOLDOWN)
            )
        case "deploy":
            return row["status"] == "blocked" or row["stalled_at"] < now - timedelta(minutes=60)
        case _:
            return True


async def _scan(conn, now, todo_settings, *, stats=None):
    stats = stats or _CycleStats()
    enabled, sessions = todo_settings or (True, None)
    nudge_active = enabled and sessions != set()
    try:
        async with stats.query(conn, "todo_lock", timeout=_TODO_LOCK_SECONDS):
            todo_locked = await conn.fetchval(_LOCK, "todo_nudge")
    except Exception as exc:  # noqa: BLE001 - 잠금 실패는 TODO에만 적용한다.
        logger.warning("stuck_work_patrol_todo_lock_failed", error_type=type(exc).__name__)
        todo_locked = False

    nudge_sessions = set()
    if nudge_active:
        # 잠금 경합 중에도 재알림 후보와 이미 커밋된 발송 세션은 제외한다.
        cutoff = now - timedelta(seconds=todo_nudge._SEND_TIMEOUT)
        try:
            async with stats.query(conn, "nudge_sessions"):
                other = await todo_nudge.fetch_candidates(conn, now=now, sessions=sessions)
                nudge_sessions = {str(row["session_id"]) for row in todo_nudge.choose_targets(
                    other, limit=todo_nudge._MAX_PER_CYCLE,
                )}
                # 이미 커밋한 주기의 전송 태스크가 세마포어를 기다리는 경우도 제외한다.
                recent = await conn.fetch(_RECENT_NUDGES, cutoff)
        except Exception:
            logger.exception("stuck_work_patrol_todo_nudge_lookup_failed")
            todo_locked = False
            try:
                async with stats.query(conn, "nudge_risk"):
                    recent = await conn.fetch(_NUDGE_RISK, cutoff)
            except Exception:
                logger.exception("stuck_work_patrol_nudge_risk_failed")
                if sessions is None:
                    stats.skipped.update(_SCANS)
                    return [], set()
                recent = []
                nudge_sessions.update(sessions)
        nudge_sessions.update(row["session_id"] for row in recent
                              if sessions is None or row["session_id"] in sessions)

    scan_todos = todo_locked and todo_settings is not None
    if not scan_todos:
        stats.skipped.add("todos")
    candidates = []
    approval_card_ids = set()
    for name, query in _SCANS.items():
        if name == "todos" and not scan_todos:
            continue
        try:
            async with conn.transaction():
                async with stats.stage(name, timeout=_QUERY_SECONDS):
                    rows = await conn.fetch(query, now)
                approval_todos = {}
                approval_batch_failed = False
                approval_budget_held = 0
                if name == "approvals":
                    approval_deadline = asyncio.get_running_loop().time() + _OUTCOME_SECONDS
                    targets = [row for row in rows if _approval_kind(row, now) is not None
                               and row.get("evidence_status") == "approved" and not row.get("executed")
                               and not row.get("replacement_id") and row.get("session_id")]
                    if targets:
                        try:
                            async with stats.query(conn, "approval_outcomes"):
                                todos = await conn.fetch(
                                    _APPROVED_CARD_TODO,
                                    [UUID(str(row["session_id"])) for row in targets],
                                    [row["item_id"] for row in targets],
                                )
                            approval_todos = {
                                (UUID(str(todo["session_id"])), _normalize_metadata(todo["metadata"]).get("card_id")): todo
                                for todo in todos
                            }
                        except Exception as exc:  # noqa: BLE001 - 확인 실패 시 모든 대상 카드를 보류한다.
                            approval_batch_failed = True
                            stats.skipped.add("approval_outcomes")
                            logger.warning("stuck_work_patrol_approval_outcome_lookup_failed",
                                           error=str(exc) or type(exc).__name__)
                for record in rows:
                    row = dict(record)
                    if name == "approvals":
                        if row.get("item_id"):
                            approval_card_ids.add(row["item_id"])
                        row["kind"] = _approval_kind(row, now)
                        if row["kind"] is None:
                            continue
                        if (row.get("evidence_status") == "approved" and not row.get("executed")
                                and not row.get("replacement_id") and row.get("session_id")):
                            card_id = row["item_id"]
                            if approval_batch_failed:
                                continue
                            todo = approval_todos.get((UUID(str(row["session_id"])), card_id))
                            if todo and str(todo["status"]).lower() in {"completed", "skipped", "failed"}:
                                continue
                            if todo:
                                now_tick = asyncio.get_running_loop().time()
                                cycle_remaining = (float("inf") if stats.deadline is None
                                                   else stats.deadline - now_tick)
                                if (approval_deadline - now_tick < _QUERY_SECONDS
                                        or cycle_remaining < 2 * _QUERY_SECONDS + _OUTCOME_SECONDS):
                                    stats.skipped.add("approval_outcomes")
                                    approval_budget_held += 1
                                    continue
                                try:
                                    async with stats.query(conn, "approval_outcomes"):
                                        metadata = copy.deepcopy(_normalize_metadata(todo["metadata"]))
                                        outcome = await runner_todo_sync._handoff_outcome(
                                            conn, todo, metadata, now,
                                        )
                                    if outcome and outcome[0] in {
                                        "completed", "skipped", "in_progress", "failed",
                                    }:
                                        continue
                                except Exception as exc:  # noqa: BLE001 - 해당 카드만 보류한다.
                                    stats.skipped.add("approval_outcomes")
                                    logger.warning("stuck_work_patrol_approval_outcome_lookup_failed",
                                                   card_id=card_id, error=str(exc) or type(exc).__name__)
                                    continue
                    if row["session_id"] in nudge_sessions and not _human_decision(row):
                        continue
                    if name == "runner_jobs":
                        row["title"] = title_of(row["instruction"], limit=120)
                        if "followups" in row:
                            row["has_followup"], row["failed_followup_id"] = _runner_followups(row)
                    if _matches(row, now):
                        candidates.append(row)
                if approval_budget_held:
                    logger.warning("stuck_work_patrol_approval_outcome_budget_exhausted",
                                   count=approval_budget_held)
        except Exception as exc:
            stats.skipped.add(name)
            logger.exception("stuck_work_patrol_scan_failed", scan=name, error_type=type(exc).__name__,
                             error_message=str(exc), traceback=traceback.format_exc())
    if approval_card_ids:
        candidates = [row for row in candidates if not (
            row["kind"] == "todo"
            and _normalize_metadata(row.get("metadata")).get("card_id") in approval_card_ids
        )]
    return sorted(candidates, key=_sort_key), nudge_sessions


def _cycle_limit():
    try:
        return max(0, int(os.getenv("STUCK_WORK_PATROL_MAX_PER_CYCLE", str(_MAX_PER_CYCLE))))
    except ValueError:
        logger.warning("stuck_work_patrol_invalid_cycle_limit")
        return _MAX_PER_CYCLE


async def _prepare(conn, rows, now, *, limit, nudge_sessions, stats=None):
    if not rows or not limit:
        return [], 0
    stats = stats or _CycleStats()
    sources = [{
        "tenant_id": str(row["tenant_id"]) if row["tenant_id"] is not None else None,
        "session_id": row["session_id"], "project": row["project"], "position": position,
    } for position, row in enumerate(rows)]
    try:
        async with stats.query(conn, "recipients"):
            recipients = {row["position"]: row["session_id"] for row in await conn.fetch(
                _RECIPIENTS, json.dumps(sources),
            )}
    except Exception as exc:  # noqa: BLE001 - 수신자가 확정된 항목만 발송한다.
        logger.warning("stuck_work_patrol_recipients_lookup_failed", error_type=type(exc).__name__)
        return [], 0
    excluded = nudge_sessions | _send_tasks.keys()
    eligible = [(row, sid) for position, row in enumerate(rows)
                if (sid := recipients.get(position)) is not None and sid not in excluded]
    if not eligible:
        return [], 0

    recipient_keys = {(row["tenant_id"], UUID(sid)) for row, sid in eligible}
    tenant_ids, session_ids = zip(*recipient_keys)
    try:
        async with stats.query(conn, "settings"):
            settings = await conn.fetch(_DISABLED_RECIPIENTS, tenant_ids, session_ids)
    except Exception as exc:
        # 설정을 확인할 수 없으면 꺼둔 세션을 깨우지 않도록 주기 전체를 건너뛴다.
        logger.warning("stuck_work_patrol_settings_lookup_failed", error=str(exc))
        return [], 0
    disabled = {(setting["tenant_id"], setting["session_id"]) for setting in settings}
    skipped_disabled = set()
    enabled = []
    for row, sid in eligible:
        if (row["tenant_id"], sid) in disabled:
            skipped_disabled.add(sid)
        else:
            enabled.append((row, sid))
    if not enabled:
        return [], len(skipped_disabled)

    keys = [_message_keys(row) for row, _ in enabled]
    for attempt in range(2):
        try:
            async with stats.query(conn, "history"):
                records = await conn.fetch(
                    _HISTORY, [item_key for item_key, _ in keys], now,
                    list({row["tenant_id"] for row, _ in enabled}),
                )
                history = {(record["tenant_id"], record["item_key"]): record for record in records}
            stats.skipped.discard("history")
            break
        except Exception as exc:  # noqa: BLE001 - 이력 확인 실패 시 모든 발송을 보류한다.
            remaining = (float("inf") if stats.deadline is None
                         else stats.deadline - asyncio.get_running_loop().time())
            if (attempt == 0 and isinstance(exc, (TimeoutError, QueryCanceledError))
                    and remaining > _QUERY_SECONDS + _OUTCOME_SECONDS):
                stats.history_retried = True
                continue
            logger.warning("stuck_work_patrol_history_lookup_failed", error_type=type(exc).__name__,
                           error=str(exc) or type(exc).__name__, elapsed_ms=stats.stage_ms["history"])
            return [], len(skipped_disabled)

    bundles = {}
    selected = set()
    deadline = asyncio.get_running_loop().time() + _OUTCOME_SECONDS
    for (row, session_id), item_keys in zip(enabled, keys):
        history_key = (row["tenant_id"], item_keys[0])
        if history_key in selected:
            continue
        previous = history.get(history_key)
        # UUID만 결과 연계한다. 러너 job_id와 숫자형 ID의 부분 일치는 오탐할 수 있다.
        try:
            safe_id = row["kind"] != "runner_job" and str(UUID(row["item_id"])) == row["item_id"].lower()
        except (ValueError, TypeError, AttributeError):
            safe_id = False
        if previous and safe_id:
            if deadline - asyncio.get_running_loop().time() < _QUERY_SECONDS:
                stats.skipped.add("outcomes")
                continue
            try:
                async with stats.query(conn, "outcomes"):
                    result = await conn.fetch(_OUTCOME, row["tenant_id"], item_keys[0], UUID(session_id),
                                              row["project"], row["item_id"], now)
                state, evidence = _outcome(result[0] if result else None)
            except Exception as exc:
                stats.skipped.add("outcomes")
                logger.warning("stuck_work_patrol_outcome_lookup_failed", item_key=item_keys[0],
                               error=str(exc) or type(exc).__name__)
                continue
            if state in ("running", "verified"):
                continue
            if state == "failed":
                fingerprint = hashlib.sha256(json.dumps(evidence).encode()).hexdigest()
                item_keys = (item_keys[0], fingerprint)
                if previous["fingerprint"] == fingerprint:
                    continue
                row = {**row, "patrol_failure": evidence}
        key = _available_key(item_keys, previous, now)
        if key is None:
            continue
        if session_id not in bundles:
            if len(bundles) >= limit:
                continue
            bundles[session_id] = []
        bundles[session_id].append((row, item_keys, key))
        selected.add(history_key)

    notices = []
    for sid, items in bundles.items():
        message, shown = _bundle_message(items, now)
        if shown:
            first_row, _, first_key = items[0]
            projects = {row["project"] for row, _, _ in items[:shown] if row.get("project")}
            notices.append(_Notice(sid, first_row["tenant_id"], message,
                                   [keys for _, keys, _ in items[:shown]], first_key, projects))
    return notices, len(skipped_disabled)


async def _report_human_decisions(conn, items, now):
    internal_tenant = await conn.fetchval(_INTERNAL_TENANT)
    if internal_tenant is None:
        return
    entries = {}
    for row, reason in items:
        if row["tenant_id"] != internal_tenant:
            continue
        title = " ".join((row["title"] or "").split())[:120]
        project = " ".join((row["project"] or "").split())[:120] or "프로젝트 미지정"
        evidence = row["item_id"]
        entries[evidence] = f"- {project} · {title} · {reason} (근거 {evidence})"
    if not entries:
        return

    day = now.astimezone(_KST).date()
    report_title = f"멈춘 일 순찰 · 사람 결정 항목 ({day})"
    current = await conn.fetchrow(_DAILY_REPORT, _FLAG, report_title)
    if current:
        # 순찰 잠금 아래 같은 날의 알림 한 건에 새 근거를 추가한다.
        previous = {line.rpartition(" (근거 ")[2][:-1]: line for line in current["message"].splitlines()[1:]}
        entries = previous | entries
    body = "\n".join([f"총 {len(entries)}건", *entries.values()])
    if current is None:
        await ohvis_alert.notify(report_title, body, category=_FLAG, dedupe_minutes=1440)
    elif body != current["message"]:
        await conn.execute(_UPDATE_DAILY_REPORT, current["id"], body)


async def _send(notice, *, allowed_categories):
    instructions = _REPORT_INSTRUCTIONS
    if allowed_categories is not None:
        labels = ", ".join(session_auto_approve_policy.SELECTABLE_CATEGORIES[category][0]
                           for category in allowed_categories)
        instructions = _ACT_INSTRUCTIONS.format(labels=labels or "없음")
    # 스탠바이 핸드오프와 진행 중인 지시 보호 경로는 큐에 원문만 보존한다.
    header, body = notice.message.split("\n\n", 1)
    scope = patrol_guard.scope_line(notice.projects, act=bool(allowed_categories))
    content = f"{header}\n{scope}\n\n{body}\n{instructions}\n" + "\n".join(
        _history_marker(*keys) for keys in notice.evidence
    )
    session_id = notice.session_id

    async def consume():
        async with todo_nudge._send_semaphore():
            from app.services import chat_service as cs

            if await cs.handoff_internal_turn_if_standby(session_id, content, source=_FLAG):
                return
            async for _chunk in cs.send_message_stream(
                session_id=session_id, content=content, intent_override="system_trigger",
                response_mode="quality", idempotency_key=notice.idempotency_key,
            ):
                pass

    try:
        await asyncio.wait_for(consume(), todo_nudge._SEND_TIMEOUT)
    except Exception as exc:
        logger.warning("stuck_work_patrol_send_failed", session=session_id, error=str(exc))


async def run_stuck_work_patrol_cycle() -> int:
    stats = _CycleStats(deadline=asyncio.get_running_loop().time() + _CYCLE_SECONDS)
    try:
        active_policies = {}
        async with asyncio.timeout(_CYCLE_SECONDS):
            async with stats.stage("flag", timeout=_QUERY_SECONDS):
                if not await get_flag(_FLAG, default=False):
                    return 0
            try:
                async with stats.stage("todo_settings", timeout=_QUERY_SECONDS):
                    todo_settings = await todo_nudge.resolve_settings()
            except Exception as exc:  # noqa: BLE001 - 재알림 설정을 모르면 전체 범위를 보호한다.
                logger.warning("stuck_work_patrol_todo_settings_failed", error_type=type(exc).__name__)
                # 설정을 모르면 전체 재알림 범위로 간주하고 TODO만 보류한다.
                todo_settings = None

            async with get_pool().acquire() as conn, conn.transaction():
                async with stats.stage("patrol_lock"):
                    await conn.execute("SET LOCAL statement_timeout = '5s'")
                    if not await conn.fetchval(_LOCK, _FLAG):
                        return 0
                now = datetime.now(UTC)
                rows, nudge_sessions = await _scan(conn, now, todo_settings, stats=stats)
                actionable, human_decisions = [], []
                for row in rows:
                    if reason := _human_decision(row):
                        human_decisions.append((row, reason))
                    else:
                        actionable.append(row)
                notices, skipped_disabled = await _prepare(
                    conn, actionable, now, limit=_cycle_limit(), nudge_sessions=nudge_sessions, stats=stats,
                )
                if notices:
                    recipients = [(notice.tenant_id, UUID(notice.session_id)) for notice in notices]
                    try:
                        # 정책 조회 실패가 순찰 트랜잭션을 중단하지 않도록 한다.
                        async with stats.query(conn, "policies"):
                            active_policies = await session_auto_approve_policy.read_active_policies(conn, recipients)
                    except Exception as exc:
                        active_policies = {}
                        logger.warning("stuck_work_patrol_policy_lookup_failed", error=str(exc) or type(exc).__name__)
                if human_decisions and "history" in stats.skipped:
                    stats.skipped.add("human_report")
                elif human_decisions:
                    try:
                        async with stats.query(conn, "human_report"):
                            await _report_human_decisions(conn, human_decisions, now)
                    except Exception as exc:  # noqa: BLE001 - reporting cannot block actionable notices
                        logger.warning("stuck_work_patrol_human_report_failed", error=str(exc) or type(exc).__name__)
        act_mode = 0
        for notice in notices:
            session_id = notice.session_id
            allowed_categories = active_policies.get((notice.tenant_id, UUID(session_id)))
            if allowed_categories is not None:
                act_mode += 1
            task = asyncio.create_task(_send(notice, allowed_categories=allowed_categories))
            _send_tasks[session_id] = task
            task.add_done_callback(lambda _, sid=session_id: _send_tasks.pop(sid, None))
        sent = len(notices)
        logger.info("stuck_work_patrol_cycle", detected=len(rows), scheduled=sent, skipped_disabled=skipped_disabled,
                    act_mode=act_mode, report_mode=sent - act_mode,
                    bundled_items=sum(len(notice.evidence) for notice in notices),
                    stage_ms=stats.stage_ms, skipped_stages=sorted(stats.skipped),
                    history_retried=stats.history_retried)
        return sent
    except Exception as exc:
        logger.exception("stuck_work_patrol_cycle_failed", error_type=type(exc).__name__,
                         error_message=str(exc), traceback=traceback.format_exc(),
                         stage_ms=stats.stage_ms, skipped_stages=sorted(stats.skipped),
                         history_retried=stats.history_retried)
        return 0
