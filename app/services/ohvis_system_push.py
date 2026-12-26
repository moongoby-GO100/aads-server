"""대표님 시스템 알림(웹 푸시): 승인 필요·자동 복구 실패 즉시 알림과 하루 2회 종합.

발송은 `push_notifications.send_web_push_to_user` 를 그대로 쓴다. 중복 방지 원장은
`alert_history` 이며(category=CATEGORY, message=사건 열쇠), 선점 시점부터 확인 상태로
두어 알림함의 안 읽음 수를 늘리지 않는다. 발송 성공 뒤에만 acknowledged_at을 채운다.
"""
from __future__ import annotations

import copy
import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app.core.db_pool import get_pool
from app.core.feature_flags import get_flag
from app.services import runner_todo_sync, stuck_work_patrol
from app.services.chat_todo_service import _normalize_metadata
from app.services.push_notifications import send_web_push_to_user

logger = logging.getLogger(__name__)

FLAG = "ohvis_system_push"
CATEGORY = "ohvis_system_push"
_OHVIS_TAG = "ohvis_console"
_KST = ZoneInfo("Asia/Seoul")
_LOOKBACK = timedelta(hours=24)
_PENDING_WINDOW = timedelta(days=30)  # 알림함의 승인 대기 창과 같다.
_MAX_BATCHES = 10
_JOB_LIMIT = 2000
_TODO_LIMIT = 200
_KIND_APPROVAL = "approval"
_KIND_RECOVERY = "recovery"

_LOCK = "SELECT pg_try_advisory_xact_lock(hashtext($1))"
_INTERNAL_TENANT = "SELECT public.aads_internal_tenant_id()"
_RECIPIENTS = """
SELECT s.user_id, s.id::text AS session_id
  FROM chat_sessions s
  JOIN tenant_memberships m ON m.tenant_id = s.tenant_id AND m.user_id = s.user_id
  JOIN saas_users u ON u.id = s.user_id
 WHERE s.tenant_id = $1 AND $2 = ANY(s.tags)
   AND m.role = 'owner' AND m.status = 'active' AND m.deleted_at IS NULL
   AND u.role = 'ceo'
 ORDER BY s.updated_at DESC NULLS LAST, s.id
"""
_HELD = "(acknowledged_at IS NOT NULL OR created_at >= now() - interval '10 minutes')"
_SEEN = f"""
SELECT 1 FROM alert_history WHERE category = $1 AND message = $2 AND {_HELD} LIMIT 1
"""
_EXPIRED = "acknowledged_at IS NULL AND created_at < now() - interval '10 minutes'"
_STALE_DIGESTS = f"""
SELECT message, title FROM alert_history
 WHERE category = $1 AND message LIKE 'digest:%' AND {_EXPIRED}
 ORDER BY created_at
"""
_RECLAIM = f"""
DELETE FROM alert_history WHERE category = $1 AND message = ANY($2::text[]) AND {_EXPIRED}
"""
_CLAIM = """
INSERT INTO alert_history (severity, category, title, message, project, acknowledged, acknowledged_at)
VALUES ('info', $1, $2, $3, 'AADS', TRUE, NULL)
RETURNING id
"""
_SENT = """
UPDATE alert_history SET acknowledged_at = now()
 WHERE category = $1 AND id = ANY($2::int[]) AND acknowledged_at IS NULL
"""
_RELEASE = """
DELETE FROM alert_history WHERE category = $1 AND id = ANY($2::int[]) AND acknowledged_at IS NULL
"""


def _unsent(key):
    # 이미 보냈거나 선점 중인 사건을 먼저 빼야 오래된 행이 LIMIT을 채우지 않는다.
    return f"""
   AND NOT EXISTS (SELECT 1 FROM alert_history
                    WHERE category = '{CATEGORY}' AND message = {key} AND {_HELD})
"""


_CARD_ORIGIN = r"""
  FROM agent_permission_requests a
  LEFT JOIN chat_sessions rs ON rs.tenant_id = a.tenant_id AND rs.id = CASE
       WHEN a.requested_by ~* '^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$'
       THEN a.requested_by::uuid END
  LEFT JOIN chat_messages m ON m.id = a.source_message_id AND m.tenant_id = a.tenant_id
  LEFT JOIN browser_tasks b ON b.id = a.task_id AND b.tenant_id = a.tenant_id
  LEFT JOIN chat_sessions s ON s.tenant_id = a.tenant_id
       AND s.id = COALESCE(rs.id, m.session_id, b.session_id)
"""
_CARD_COLUMNS = """
SELECT a.id::text AS id, a.tenant_id::text AS tenant_id,
       s.id::text AS session_id, s.title AS session_title
"""
_PENDING_ORIGIN = _CARD_ORIGIN + """
 WHERE a.tenant_id = $1::uuid AND a.tier = 'approve' AND a.decision = 'pending'
   AND (a.expires_at > $2::timestamptz OR a.gate_source = 'goal_workflow')
   AND a.created_at > $3::timestamptz
"""
_PENDING_CARDS = _CARD_COLUMNS + _PENDING_ORIGIN + _unsent("'approval:' || a.id::text") + """
 ORDER BY a.created_at LIMIT 200
"""
_PENDING_CARD_COUNTS = """
SELECT count(*) AS pending, array_agg(DISTINCT s.id::text) AS session_ids
""" + _PENDING_ORIGIN
_FAILED_CARDS = _CARD_COLUMNS + _CARD_ORIGIN + """
 WHERE a.tenant_id = $1::uuid AND a.updated_at > $2::timestamptz
   AND a.approval_scope->'approval_execution'->>'status' = 'failed'
""" + _unsent("'card_execution:' || a.id::text") + """
 ORDER BY a.updated_at LIMIT 100
"""
# healer 테이블은 테넌트 열이 없는 내부 운영 자료다. 시각 열은 tz 없는 timestamp 다.
_QUEUE_ORIGIN = """
  FROM approval_queue
 WHERE status = 'pending' AND requested_at > LOCALTIMESTAMP - $1::interval
"""
_HEALER_QUEUE = "SELECT id, title" + _QUEUE_ORIGIN + _unsent("'healer:' || approval_queue.id::text") + """
 ORDER BY requested_at LIMIT 100
"""
_HEALER_QUEUE_COUNT = "SELECT count(*) AS pending" + _QUEUE_ORIGIN
_HEALER_GAVE_UP = """
SELECT id FROM error_log
 WHERE resolution_type = 'manual_required'
   AND resolution = 'Auto-recovery failed after 5 attempts'
   AND last_seen > LOCALTIMESTAMP - interval '24 hours'
""" + _unsent("'error_recovery:' || error_log.id::text") + """
 ORDER BY last_seen LIMIT 100
"""
_RETRY_EXHAUSTED = """
SELECT r.tenant_id::text AS tenant_id, r.id::text AS id,
       s.id::text AS session_id, s.title AS session_title
  FROM goal_retry_exhaust_requests r
  LEFT JOIN goals g ON g.id = r.goal_id AND g.tenant_id = r.tenant_id
  LEFT JOIN chat_sessions s ON s.id = g.owner_session_id AND s.tenant_id = r.tenant_id
 WHERE r.tenant_id = $1::uuid AND r.kind = 'ceo' AND r.created_at > $2::timestamptz
""" + _unsent("'retry_exhausted:' || r.id::text") + """
 ORDER BY r.created_at LIMIT 100
"""

# 한 행을 더 읽어 정확히 상한인 경우와 실제로 잘린 경우를 구분한다.
_WINDOW_JOBS = f"""
SELECT job_id, tenant_id::text AS tenant_id, status, review_verdict, chat_session_id
  FROM pipeline_jobs
 WHERE tenant_id = $1::uuid
   AND COALESCE(completed_at, updated_at) > $2::timestamptz
   AND COALESCE(completed_at, updated_at) <= $3::timestamptz
 LIMIT {_JOB_LIMIT + 1}
"""
_WINDOW_CARD_TODOS = f"""
SELECT t.id, t.session_id, t.status, t.metadata, s.tenant_id::text AS tenant_id
  FROM chat_todo_items t
  JOIN chat_sessions s ON s.id = t.session_id
 WHERE s.tenant_id = $1::uuid AND t.source = 'approved_card' AND t.status IN ('completed', 'failed')
   AND t.completed_at > $2::timestamptz AND t.completed_at <= $3::timestamptz
 ORDER BY t.completed_at LIMIT {_TODO_LIMIT + 1}
"""


@dataclass(frozen=True)
class _Event:
    kind: str
    key: str
    session_id: str | None = None
    session_title: str | None = None


async def _rows(conn, source, query, *args):
    """출처 하나의 실패가 다른 출처를 막지 않도록 savepoint 에서 읽는다. 실패하면 None."""
    try:
        async with conn.transaction():
            return [dict(row) for row in await conn.fetch(query, *args)]
    except Exception as exc:  # noqa: BLE001
        logger.warning("ohvis_system_push_source_failed source=%s error=%s", source, str(exc)[:200])
        return None


def _own(rows, tenant):
    return [row for row in rows or [] if str(row["tenant_id"]) == tenant]


async def _collect_events(conn, tenant, now):
    since = now - _LOOKBACK
    events = []

    for row in _own(await _rows(conn, "cards", _PENDING_CARDS, tenant, now, since), tenant):
        events.append(_Event(_KIND_APPROVAL, f"approval:{row['id']}",
                             row["session_id"], row["session_title"]))

    for row in await _rows(conn, "healer_queue", _HEALER_QUEUE, _LOOKBACK) or []:
        kind = _KIND_RECOVERY if "복구 실패" in row["title"] else _KIND_APPROVAL
        events.append(_Event(kind, f"healer:{row['id']}"))

    for row in await _rows(conn, "healer_gave_up", _HEALER_GAVE_UP) or []:
        events.append(_Event(_KIND_RECOVERY, f"error_recovery:{row['id']}"))

    for row in _own(await _rows(conn, "retry_exhausted", _RETRY_EXHAUSTED, tenant, since), tenant):
        events.append(_Event(_KIND_RECOVERY, f"retry_exhausted:{row['id']}",
                             row["session_id"], row["session_title"]))

    for row in _own(await _rows(conn, "failed_cards", _FAILED_CARDS, tenant, since), tenant):
        events.append(_Event(_KIND_RECOVERY, f"card_execution:{row['id']}",
                             row["session_id"], row["session_title"]))

    return list({event.key: event for event in events}.values())


def _session_name(event):
    if not event.session_id:
        return "오비스"
    return " ".join((event.session_title or "").split())[:60] or f"세션 {event.session_id[:8]}"


def _payload(kind, title, body, session_id, seed):
    url = f"/chat#{session_id}" if session_id else "/chat"
    return {
        "title": title,
        "body": body,
        "url": url,
        "tag": f"aads-ohvis-{kind}-{hashlib.sha256(seed.encode()).hexdigest()[:12]}",
        "actions": [{"action": "open-chat", "title": "확인"}],
        "data": {"url": url, "session_id": session_id, "kind": kind},
    }


async def _claim(conn, body, keys):
    # 새 ID로 선점해 이전 발송자의 늦은 완료/해제가 새 선점에 영향을 주지 않게 한다.
    await conn.execute(_RECLAIM, CATEGORY, keys)
    return [await conn.fetchval(_CLAIM, CATEGORY, body, key) for key in keys]


async def _deliver(tenant, user_id, payload, claim_ids):
    """한 대도 받지 못했으면 선점을 풀고, 성공한 배치만 완료 처리한다."""
    try:
        result = await send_web_push_to_user(tenant_id=tenant, user_id=user_id, payload=payload)
        sent = int(result.get("sent") or 0) > 0
    except Exception as exc:  # noqa: BLE001
        logger.warning("ohvis_system_push_send_failed error=%s", str(exc)[:200])
        sent = False
    try:
        async with get_pool().acquire() as conn:
            await conn.execute(_SENT if sent else _RELEASE, CATEGORY, claim_ids)
    except Exception:  # 다음 배치는 계속 발송하고 남은 선점은 만료 후 회수한다.
        logger.exception("ohvis_system_push_ledger_failed")
    return int(sent)


async def _scope(conn):
    """잠금·내부 테넌트·대표님 사용자. 하나라도 없으면 None."""
    await conn.execute("SET LOCAL statement_timeout = '5s'")
    if not await conn.fetchval(_LOCK, FLAG):
        return None
    tenant = await conn.fetchval(_INTERNAL_TENANT)
    rows = await conn.fetch(_RECIPIENTS, tenant, _OHVIS_TAG) if tenant is not None else []
    recipients = {}
    for row in rows:
        recipients.setdefault(row["user_id"], row["session_id"])
    if len(recipients) != 1:
        logger.warning("ohvis_system_push_recipient_count count=%d", len(recipients))
        return None
    user_id, session_id = next(iter(recipients.items()))
    return str(tenant), user_id, session_id


async def run_ohvis_push_cycle(now: datetime | None = None) -> int:
    """승인 필요·자동 복구 실패를 세션별 1건으로 보낸다. 발송한 알림 수를 돌려준다."""
    try:
        if not await get_flag(FLAG, default=False):
            return 0
        now = now or datetime.now(UTC)
        batches = []
        async with get_pool().acquire() as conn, conn.transaction():
            scope = await _scope(conn)
            if scope is None:
                return 0
            tenant, user_id, ohvis = scope
            events = await _collect_events(conn, tenant, now)
            groups: dict[tuple[str, str | None], list[_Event]] = {}
            for event in events:
                groups.setdefault((event.kind, event.session_id), []).append(event)
            for (kind, session_id), group in list(groups.items())[:_MAX_BATCHES]:
                name, count = _session_name(group[0]), len(group)
                if kind == _KIND_APPROVAL:
                    title, body = "AADS 승인 필요", f"{name}: 승인 {count}건이 필요합니다"
                else:
                    title, body = "AADS 자동 복구 실패", f"{name}: 자동 복구 실패 {count}건이 발생했습니다"
                claims = await _claim(conn, body, [event.key for event in group])
                batches.append((_payload(kind, title, body, session_id or ohvis, group[0].key), claims))
            # 종합은 다음 cron까지 기다리지 않고 선점했던 회차의 본문 그대로 재시도한다.
            for row in await conn.fetch(_STALE_DIGESTS, CATEGORY):
                key, body = row["message"], row["title"]
                claims = await _claim(conn, body, [key])
                batches.append((_payload("digest", "오비스 종합 보고", body, ohvis, key), claims))
        delivered = 0
        for payload, claims in batches:
            delivered += await _deliver(tenant, user_id, payload, claims)
        return delivered
    except Exception:  # 알림 실패가 스케줄러를 흔들지 않는다
        logger.exception("ohvis_system_push_cycle_failed")
        return 0


def _digest_window(now):
    """가장 최근 09:00/18:00 KST 와 그 직전 시각."""
    local = now.astimezone(_KST)
    day = local.replace(minute=0, second=0, microsecond=0)
    if local.hour >= 18:
        return day.replace(hour=9), day.replace(hour=18)
    if local.hour >= 9:
        return day.replace(hour=18) - timedelta(days=1), day.replace(hour=9)
    return day.replace(hour=9) - timedelta(days=1), day.replace(hour=18) - timedelta(days=1)


async def _digest_counts(conn, tenant, start, end, now):
    partial = False
    sessions, completed, failed, card_jobs = set(), 0, 0, set()

    todos = await _rows(conn, "card_todos", _WINDOW_CARD_TODOS, tenant, start, end)
    partial |= todos is None
    truncated = len(todos or []) > _TODO_LIMIT
    for todo in _own(todos, tenant)[:_TODO_LIMIT]:
        metadata = copy.deepcopy(_normalize_metadata(todo["metadata"]))
        outcome = None
        if metadata.get("card_id"):
            try:
                async with conn.transaction():
                    outcome = await runner_todo_sync._handoff_outcome(conn, todo, metadata, now)
            except Exception as exc:  # noqa: BLE001
                partial = True
                logger.warning("ohvis_system_push_card_outcome_failed error=%s", str(exc)[:200])
        if todo["status"] == "completed" and outcome and outcome[0] == "completed":
            completed += 1
        elif todo["status"] == "failed":
            failed += 1
        else:
            continue
        sessions.add(str(todo["session_id"]))
        card_jobs.update(runner_todo_sync.RUNNER_ID.findall(
            f"{outcome[1] if outcome else ''} {metadata.get('approval_runner_id')} {metadata.get('reason')}"))

    jobs = await _rows(conn, "jobs", _WINDOW_JOBS, tenant, start, end)
    partial |= jobs is None
    truncated |= len(jobs or []) > _JOB_LIMIT
    for job in _own(jobs, tenant)[:_JOB_LIMIT]:
        if job["job_id"] in card_jobs:
            continue
        state = stuck_work_patrol._outcome({"job": job, "approval": None, "turn_status": None})[0]
        if state == "verified":
            completed += 1
        elif state == "failed":
            failed += 1
        else:
            continue
        if job["chat_session_id"]:
            sessions.add(job["chat_session_id"])

    cards = await _rows(conn, "cards", _PENDING_CARD_COUNTS, tenant, now, now - _PENDING_WINDOW)
    queue = await _rows(conn, "healer_queue", _HEALER_QUEUE_COUNT, _LOOKBACK)
    partial |= not cards or not queue
    if cards:
        sessions.update(sid for sid in cards[0]["session_ids"] or [] if sid)
    pending = (cards[0]["pending"] if cards else 0) + (queue[0]["pending"] if queue else 0)
    return {"sessions": len(sessions), "completed": completed, "failed": failed,
            "pending": pending, "partial": partial, "truncated": truncated}


async def run_ohvis_push_digest(now: datetime | None = None) -> int:
    """09:00·18:00 KST 종합 1건. 완료는 실행 증거가 확인된 일만 센다."""
    try:
        if not await get_flag(FLAG, default=False):
            return 0
        now = now or datetime.now(UTC)
        start, end = _digest_window(now)
        key = f"digest:{end:%Y-%m-%d:%H}"
        async with get_pool().acquire() as conn, conn.transaction():
            scope = await _scope(conn)
            if scope is None:
                return 0
            tenant, user_id, ohvis = scope
            if await conn.fetchval(_SEEN, CATEGORY, key):
                return 0
            counts = await _digest_counts(conn, tenant, start, end, now)
            body = (f"세션 {counts['sessions']}개 · 완료 {counts['completed']}건 · "
                    f"실패 {counts['failed']}건 · 승인 대기 {counts['pending']}건")
            if counts["truncated"]:
                body += " (일부 집계)"
            elif counts["partial"]:
                body += " (일부 집계 실패)"
            claims = await _claim(conn, body, [key])
        return await _deliver(tenant, user_id, _payload("digest", "오비스 종합 보고", body, ohvis, key), claims)
    except Exception:
        logger.exception("ohvis_system_push_digest_failed")
        return 0
