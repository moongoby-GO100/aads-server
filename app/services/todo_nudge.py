"""허용된 무활동 세션의 열린 P0·P1 TODO 를 제한적으로 재알림한다."""
from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta

import structlog

from app.core.db_pool import get_pool
from app.services.chat_todo_service import priority_rank, todo_priority
from app.services.goal_dispatch import (
    _MAX_DISPATCH,
    _MAX_PER_CYCLE,
    _RETRY_AFTER_MIN,
    _SEND_TIMEOUT,
    _send_semaphore,
)
from app.services.runner_todo_sync import ACTIVE

logger = structlog.get_logger(__name__)
_send_tasks: set[asyncio.Task] = set()


TODO_GOAL_PAUSE_FILTER = """AND NOT EXISTS (
               SELECT 1 FROM goals g
                WHERE ((t.metadata->>'goal_id' IS NOT NULL AND g.id::text = t.metadata->>'goal_id')
                    OR (t.source = 'runner_job' AND t.metadata->>'runner_job_id' IS NOT NULL
                        AND EXISTS (SELECT 1 FROM goal_task_links l
                                     WHERE l.goal_id = g.id AND l.task_type = 'pipeline_job'
                                       AND l.task_id = t.metadata->>'runner_job_id')))
                  AND g.paused_at IS NOT NULL
           )"""


def allowed_sessions() -> set[str] | None:
    """전체 허용은 None, 그 외에는 호출 시점의 세션 허용 목록."""
    if os.getenv("TODO_NUDGE_ALL_SESSIONS", "0") == "1":
        return None
    return {sid.strip() for sid in os.getenv("TODO_NUDGE_SESSIONS", "").split(",")
            if sid.strip()}


def _env_enabled() -> bool:
    return os.getenv("TODO_NUDGE_ENABLED", "0").lower() in ("1", "true", "yes")


async def _flag_row() -> dict | None:
    """feature_flags 의 todo_nudge 행. 없거나 조회에 실패하면 None."""
    try:
        async with get_pool().acquire() as conn:
            row = await conn.fetchrow(
                "SELECT enabled, scope FROM feature_flags WHERE flag_key='todo_nudge'"
            )
    except Exception as exc:  # noqa: BLE001 — 테이블 없음·풀 미초기화 모두 환경변수로 대체한다.
        logger.warning("todo_nudge_flag_lookup_failed", error=str(exc))
        return None
    return dict(row) if row is not None else None


def _row_sessions(scope: str) -> set[str] | None:
    """DB scope 를 세션 허용 집합으로 바꾼다. global 은 None(전체), 그 밖의 알 수 없는 값은 빈 집합."""
    if scope == "global":
        return None
    if scope.startswith("session:"):
        return {sid.strip() for sid in scope[len("session:"):].split(",") if sid.strip()}
    return set()


async def _resolve() -> tuple[bool, set[str] | None, str]:
    row = await _flag_row()
    if row is None:
        return _env_enabled(), allowed_sessions(), "env"
    scope = str(row.get("scope") or "").strip()
    return bool(row.get("enabled")), _row_sessions(scope), "db"


async def resolve_settings() -> tuple[bool, set[str] | None]:
    """(켜짐 여부, 허용 세션). DB 행이 있으면 DB 가 정하고, 없으면 환경변수를 쓴다."""
    enabled, sessions, _source = await _resolve()
    return enabled, sessions


async def fetch_candidates(conn, *, now, sessions) -> list[dict]:
    idle_min = int(os.getenv("TODO_NUDGE_IDLE_MIN", "120"))
    params = [
        _MAX_DISPATCH,
        now - timedelta(minutes=_RETRY_AFTER_MIN),
        list(ACTIVE),
        now - timedelta(minutes=idle_min),
    ]
    session_filter = ""
    if sessions is not None:
        session_filter = "AND t.session_id = ANY($5::uuid[])"
        params.append(sorted(sessions))
    rows = await conn.fetch(
        f"""
        SELECT t.id, t.session_id, t.title, t.status, t.source, t.metadata, t.created_at
          FROM chat_todo_items t
         WHERE t.status IN ('pending','in_progress')
           AND t.metadata->>'priority' IN ('P0','P1')
           AND t.metadata->>'nudge_exhausted_at' IS NULL
           AND COALESCE((t.metadata->>'nudge_count')::int, 0) < $1
           AND (t.metadata->>'nudge_last_at' IS NULL
                OR (t.metadata->>'nudge_last_at')::timestamptz < $2)
           AND NOT (t.source = 'runner_job' AND t.metadata->>'runner_status' = ANY($3::text[]))
           AND NOT EXISTS (SELECT 1 FROM chat_messages m
                           WHERE m.session_id = t.session_id AND m.created_at > $4)
           AND NOT EXISTS (SELECT 1 FROM chat_turn_executions e
                           WHERE e.session_id = t.session_id AND e.status IN ('running','retrying'))
           {TODO_GOAL_PAUSE_FILTER}
           {session_filter}
         ORDER BY t.created_at
         LIMIT 500
        """,
        *params,
    )
    return [dict(row) for row in rows]


def choose_targets(rows, *, limit) -> list[dict]:
    def urgency(row):
        return priority_rank(row), row["created_at"]

    targets = {}
    for row in rows:
        session = str(row["session_id"])
        if session not in targets or urgency(row) < urgency(targets[session]):
            targets[session] = row
    return sorted(targets.values(), key=urgency)[:limit]


def build_nudge_message(row, *, attempt, max_attempts, idle_min) -> str:
    priority = todo_priority(row["title"], row["metadata"])
    return (
        f"[업무 이어하기 — 재알림 {attempt}/{max_attempts}]\n"
        f"이 세션에 열린 {priority} 업무가 있는데 {idle_min}분 넘게 진행이 없습니다.\n"
        "\n"
        "## 가장 급한 업무\n"
        f"{row['title']} (todo_id={row['id']})\n"
        "\n"
        "## 할 일\n"
        "1. 지금 이 업무를 진행하거나, 막힌 이유를 보고하라.\n"
        "2. 이미 끝난 업무면 todo_write 로 completed 로 바꾸고 근거를 적어라.\n"
        "3. 더 이상 필요 없는 업무면 todo_write 로 skipped 로 바꾸고 이유를 적어라.\n"
        "4. 대표님 결정이 필요하면 무엇을 결정해야 하는지 한 줄로 적어라."
    )


async def mark_exhausted(conn, *, now) -> list[dict]:
    rows = await conn.fetch(
        """
        UPDATE chat_todo_items
           SET metadata = metadata || jsonb_build_object('nudge_exhausted_at', $2::text)
         WHERE status IN ('pending','in_progress')
           AND metadata->>'nudge_exhausted_at' IS NULL
           AND COALESCE((metadata->>'nudge_count')::int, 0) >= $1
           AND (metadata->>'nudge_last_at')::timestamptz < $3
        RETURNING id, session_id, title
        """,
        _MAX_DISPATCH, now.isoformat(), now - timedelta(minutes=_RETRY_AFTER_MIN),
    )
    for row in rows:
        logger.warning("todo_nudge_exhausted", session=str(row["session_id"]),
                       todo=str(row["id"]), title=row["title"])
    return [dict(row) for row in rows]


async def claim(conn, row, *, now) -> int:
    return await conn.fetchval(
        """
        UPDATE chat_todo_items
           SET metadata = metadata || jsonb_build_object(
               'nudge_count', COALESCE((metadata->>'nudge_count')::int, 0) + 1,
               'nudge_last_at', $2::text)
         WHERE id = $1
        RETURNING (metadata->>'nudge_count')::int
        """,
        row["id"], now.isoformat(),
    )


async def _send(session_id, message) -> None:
    async def consume():
        async with _send_semaphore():
            from app.services import chat_service as cs

            if await cs.handoff_internal_turn_if_standby(
                session_id, message, source="todo_nudge",
            ):
                return
            async for _chunk in cs.send_message_stream(
                session_id=session_id, content=message,
                intent_override="system_trigger", response_mode="quality",
            ):
                pass

    try:
        await asyncio.wait_for(consume(), _SEND_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 — 백그라운드 전송 실패는 로그만 남긴다.
        logger.warning("todo_nudge_send_failed", session=str(session_id), error=str(exc))


async def run_todo_nudge_cycle() -> dict:
    enabled, sessions, source = await _resolve()
    if not enabled:
        result = {"enabled": False, "source": source}
        logger.info("todo_nudge_cycle", **result)
        return result
    if sessions == set():
        result = {"enabled": True, "sent": 0, "reason": "no_sessions", "source": source}
        logger.info("todo_nudge_cycle", **result)
        return result

    now = datetime.now(UTC)
    idle_min = int(os.getenv("TODO_NUDGE_IDLE_MIN", "120"))
    messages = []
    async with get_pool().acquire() as conn, conn.transaction():
        locked = await conn.fetchval("SELECT pg_try_advisory_xact_lock(hashtext('todo_nudge'))")
        if not locked:
            result = {"enabled": True, "sent": 0, "reason": "locked", "source": source}
            logger.info("todo_nudge_cycle", **result)
            return result
        exhausted = await mark_exhausted(conn, now=now)
        rows = await fetch_candidates(conn, now=now, sessions=sessions)
        for row in choose_targets(rows, limit=_MAX_PER_CYCLE):
            attempt = await claim(conn, row, now=now)
            messages.append((str(row["session_id"]), build_nudge_message(
                row, attempt=attempt, max_attempts=_MAX_DISPATCH, idle_min=idle_min,
            )))

    # 커밋과 연결 반환 뒤에 예약한다. 전송 중에는 DB 잠금을 잡지 않는다.
    for session_id, message in messages:
        task = asyncio.create_task(_send(session_id, message))
        _send_tasks.add(task)
        task.add_done_callback(_send_tasks.discard)
    result = {"enabled": True, "sent": len(messages), "exhausted": len(exhausted),
              "source": source}
    logger.info("todo_nudge_cycle", **result)
    return result
