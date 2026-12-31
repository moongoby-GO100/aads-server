"""접수된 추가 지시와 세션 간 질문을 보낸 쪽의 TODO에 반영한다."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.core.secret_redact import redact_text
from app.core.db_pool import get_pool
from app.services.chat_todo_service import _PRIORITY_TAG
from app.services.runner_todo_sync import _save
from app.services.session_relay import _looks_like_relay
from app.services.todo_nudge import _row_sessions

logger = logging.getLogger(__name__)

_LOCK_SQL = "SELECT pg_try_advisory_xact_lock(hashtext('instruction_todo_sync'))"
_FLAG_SQL = """
SELECT flag_key, enabled, scope FROM feature_flags
 WHERE flag_key IN ('instruction_todos', 'relay_followup_todos')
"""

# 새 항목은 접수 시각으로 제한한다. 기존 항목은 열린 것만 기간에 관계없이 가져온다.
# metadata 값은 자유 문자열이므로 UUID로 캐스팅하지 않는다.
_INSTRUCTIONS = """
SELECT c.message_id AS id, c.session_id, c.state, c.followup_status,
       m.intent, m.content, c.todo_title, c.todo_status
  FROM (
        SELECT i.message_id, i.session_id, i.state, i.followup_status, i.idempotency_key,
               NULL AS todo_title, NULL AS todo_status
          FROM chat_interrupt_states i
         WHERE i.received_at >= $1
           AND NOT EXISTS (
               SELECT 1 FROM chat_todo_items t
                WHERE t.session_id = i.session_id AND t.source = 'ceo_instruction'
                  AND t.metadata->>'instruction_message_id' = i.message_id::text
           )
        UNION ALL
        SELECT i.message_id, i.session_id, i.state, i.followup_status, i.idempotency_key,
               t.title AS todo_title, t.status AS todo_status
          FROM chat_todo_items t
          JOIN chat_interrupt_states i ON i.session_id = t.session_id
               AND t.metadata->>'instruction_message_id' = i.message_id::text
         WHERE t.source = 'ceo_instruction' AND t.status IN ('pending', 'in_progress')
       ) c
  JOIN chat_messages m ON m.id = c.message_id AND m.session_id = c.session_id
  JOIN chat_sessions s ON s.id = c.session_id AND s.tenant_id = m.tenant_id
 WHERE m.role = 'user' AND m.deleted_at IS NULL
   AND COALESCE(m.intent, '') NOT IN ('system_trigger', 'auto_reaction', 'interruption_notice')
   AND ($2::text[] IS NULL OR c.session_id::text = ANY($2::text[]))
   AND COALESCE(c.idempotency_key, '') NOT LIKE 'relay:%'
   AND COALESCE(m.idempotency_key, '') NOT LIKE 'relay:%'
"""

_RELAYS = """
SELECT r.id, r.origin_session_id AS session_id, r.question, r.status, r.error,
       (r.pending_reply IS NOT NULL OR r.answer_message_id IS NOT NULL) AS has_answer,
       COALESCE(NULLIF(target.title, ''), target.role_key, target.id::text) AS target_name,
       t.title AS todo_title, t.status AS todo_status
  FROM session_relay r
  JOIN chat_sessions origin ON origin.id = r.origin_session_id
  JOIN chat_sessions target ON target.id = r.target_session_id AND target.tenant_id = origin.tenant_id
  LEFT JOIN chat_todo_items t ON t.session_id = r.origin_session_id AND t.source = 'relay_followup'
       AND t.metadata->>'relay_id' = r.id::text
 WHERE r.hop > 0 AND origin.role_key IS DISTINCT FROM 'SystemNotifier'
   AND ($2::text[] IS NULL OR r.origin_session_id::text = ANY($2::text[]))
   AND (t.status IN ('pending', 'in_progress') OR (t.id IS NULL AND r.created_at >= $1))
"""


def _title(label, text):
    line = " ".join(text.split())
    # 순찰은 제목 안의 우선순위 표기도 읽는다.
    title = _PRIORITY_TAG.sub(lambda tag: f"({tag[0][1:-1]})", f"[{label}] {line}")
    try:
        title = redact_text(title)
    except Exception:  # noqa: BLE001 - 가림 실패 시 원문 대신 고정 제목만 저장한다.
        return "[비밀값 가림 실패]"
    return title[:80]


def _instruction(row):
    text = re.sub(r"^\s*\[추가 지시[^\]]*\]\s*", "", row["content"]).strip()
    if (text.startswith(("[시스템]", "[시스템 알림", "[알림]", "[알림:", "[세션 자동보고]"))
            or _looks_like_relay(text) or re.search(r"\(relay_id=[^()\s]+\)$", text)):
        return None
    if row["intent"] == "interrupt_cancelled" or row["state"] == "CANCELLED":
        if row["todo_status"] is None:
            return None
        return row["todo_title"], "추가 지시 취소"
    if row["followup_status"] == "FAILED" or row["state"] in ("EXPIRED", "FAILED"):
        label = "미반영·확인 필요"
    elif row["state"] == "DONE":
        label = "답변함·완료 확인 필요"
    else:
        label = "대기"
    return _title(label, text), None


def _relay(row):
    error = row["error"] or ""
    reason = None
    if error.startswith("cancelled_by_origin"):
        label = reason = "발신 세션에서 지시 취소"
    elif error == "reply_expired_undelivered":
        label = "답 완성·미도착, 기록 확인 필요"
    elif row["status"] == "failed":
        label = "전달 실패·재지시 판단"
    elif row["status"] == "answered" or row["has_answer"]:
        label = "회신 도착·확인 필요"
    else:
        label = "회신 대기"
    target = " ".join(row["target_name"].split())[:28]
    return _title(label, f"{target} · {row['question']}"), reason


async def _sync_source(conn, sql, params, *, source, key, describe, now, counts):
    try:
        async with conn.transaction():
            rows = await conn.fetch(sql, *params)
    except Exception:  # noqa: BLE001 - 한 원본의 조회 오류는 다른 원본의 동기화에 영향을 주지 않는다.
        counts["errors"] += 1
        logger.warning("instruction_todo_query_failed source=%s", source)
        return

    try:
        async with conn.transaction():
            record = await conn.fetchrow(
                "SELECT value FROM system_memory WHERE category='instruction_todo_sync' AND key=$1", source)
            fingerprints = json.loads(record["value"]) if record and isinstance(record["value"], str) else (
                record["value"] if record else {})
            if not isinstance(fingerprints, dict):
                raise ValueError("invalid fingerprint record")
    except Exception:  # noqa: BLE001 - 기록을 읽지 못하면 해당 원본을 건너뛴다.
        counts["errors"] += 1
        logger.warning("instruction_todo_history_failed source=%s", source)
        return

    for row in rows:
        value = str(row["id"])
        try:
            display = describe(row)
            if display is None:
                continue
            title, reason = display
            fingerprint = hashlib.sha256(value.encode()).hexdigest()[:32]
            async with conn.transaction():
                if row["todo_status"] is None:
                    if reason or fingerprint in fingerprints:
                        continue
                    metadata = {"kind": source, key: value, "auto_title": title}
                    await _save(
                        conn, session_id=row["session_id"], source=source, key=key, value=value,
                        title=title, status="pending", metadata=metadata, now=now,
                        preserve_terminal=True,
                    )
                    retention = max((now - params[0]).total_seconds() * 2, 86400)
                    retained = {k: v for k, v in fingerprints.items()
                                if isinstance(v, (int, float)) and v >= now.timestamp() - retention}
                    retained[fingerprint] = now.timestamp()
                    await conn.execute(
                        "INSERT INTO system_memory(category,key,value) VALUES('instruction_todo_sync',$1,$2::jsonb) "
                        "ON CONFLICT(category,key) DO UPDATE SET value=excluded.value,updated_at=NOW()",
                        source, json.dumps(retained),
                    )
                else:
                    current = await conn.fetchrow(
                        "SELECT * FROM chat_todo_items WHERE session_id=$1 AND source=$2 "
                        "AND metadata->>$3=$4 ORDER BY created_at LIMIT 1 FOR UPDATE",
                        row["session_id"], source, key, value,
                    )
                    if not current or current["status"] not in ("pending", "in_progress"):
                        continue
                    metadata = current["metadata"]
                    if isinstance(metadata, str):
                        metadata = json.loads(metadata)
                    metadata = dict(metadata or {})
                    manual = metadata.get("auto_title") != current["title"]
                    if manual:
                        title = current["title"]
                    else:
                        metadata["auto_title"] = title
                    status = "skipped" if reason else current["status"]
                    if reason:
                        metadata["reason"] = reason
                    if title == current["title"] and status == current["status"]:
                        continue
                    await _save(
                        conn, session_id=row["session_id"], source=source, key=key, value=value,
                        title=title, status=status, metadata=metadata, now=now, preserve_terminal=True,
                    )
            if row["todo_status"] is None:
                fingerprints = retained
            counts["saved"] += 1
        except Exception:  # noqa: BLE001 - 행별 저장점으로 복구하고 본문이 섞일 수 있는 예외는 기록하지 않는다.
            counts["errors"] += 1
            logger.warning("instruction_todo_row_failed id=%s", value[:8])


async def _scope_sessions(conn, scope, *, source, counts):
    sessions = _row_sessions((scope or "").strip())
    if sessions is None:
        return None
    resolved = set()
    for session in sorted(sessions):
        if len(session) < 8 or not re.fullmatch(r"[0-9a-fA-F-]+", session):
            logger.warning("instruction_todo_scope_discarded source=%s session=%s", source, session[:8])
            continue
        try:
            full_id = str(UUID(session)) if len(session) == 36 else None
        except ValueError:
            full_id = None
        if full_id:
            resolved.add(full_id)
            continue
        try:
            async with conn.transaction():
                matches = await conn.fetch(
                    "SELECT id::text AS id FROM chat_sessions WHERE lower(id::text) LIKE $1 || '%' LIMIT 2",
                    session.lower(),
                )
        except Exception:  # noqa: BLE001 - 실패한 원본만 이번 주기에서 제외한다.
            counts["errors"] += 1
            logger.warning("instruction_todo_scope_lookup_failed source=%s", source)
            return set()
        if len(matches) == 1:
            resolved.add(str(matches[0]["id"]))
        else:
            logger.warning("instruction_todo_scope_discarded source=%s session=%s", source, session[:8])
    return resolved


async def _run_cycle(conn, flags, now, cutoff):
    counts = {"saved": 0, "errors": 0}
    for flag, sql, source, key, describe in (
        ("instruction_todos", _INSTRUCTIONS, "ceo_instruction", "instruction_message_id", _instruction),
        ("relay_followup_todos", _RELAYS, "relay_followup", "relay_id", _relay),
    ):
        row = flags.get(flag)
        if not row or not row["enabled"]:
            continue
        sessions = await _scope_sessions(conn, row["scope"], source=source, counts=counts)
        if sessions is None or sessions:
            allowed = None if sessions is None else sorted(sessions)
            await _sync_source(conn, sql, (cutoff, allowed), source=source, key=key,
                               describe=describe, now=now, counts=counts)
    return counts


async def sync_instruction_todos() -> dict:
    """활성 슬롯의 분당 작업. 한 번의 잠금으로 두 종류의 TODO를 직렬화한다."""
    try:
        now = datetime.now(UTC)
        cutoff = now - timedelta(hours=float(os.getenv("AADS_INSTRUCTION_TODO_LOOKBACK_HOURS", "2")))
        async with get_pool().acquire() as conn:
            try:
                flags = {r["flag_key"]: r for r in await conn.fetch(_FLAG_SQL)}
            except Exception:  # noqa: BLE001 - 조회가 실패하면 기본값을 적용하지 않는다.
                logger.warning("instruction_todo_flag_lookup_failed")
                return {"skipped": "flag_lookup_failed"}

            async with conn.transaction():
                if not await conn.fetchval(_LOCK_SQL):
                    return {"skipped": "lock_busy"}
                await conn.execute("SET LOCAL statement_timeout = '3s'")
                counts = await _run_cycle(conn, flags, now, cutoff)
    except Exception:  # noqa: BLE001 - 풀 획득·잠금·커밋 실패도 다음 주기에 재시도한다.
        logger.warning("instruction_todo_cycle_failed")
        return {"skipped": "cycle_failed"}
    logger.info("instruction_todo_cycle saved=%s errors=%s", counts["saved"], counts["errors"])
    return counts
