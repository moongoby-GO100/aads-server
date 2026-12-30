"""Persist only decisions delivered to this session's pending gate reaction."""
from __future__ import annotations

import json

_CARD_FIELDS = """
    action_type, action_summary, decision, decided_by, source_message_id,
    approval_scope->>'scope' AS scope,
    approval_scope->>'resume_queue_id' AS resume_queue_id,
    CASE WHEN isfinite(expires_at)
         THEN to_char(expires_at AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD HH24:MI:SS') || ' KST'
         ELSE '무기한' END AS expiry
"""


def _resume_prompt(cards) -> str:
    lines = [
        "[시스템] 보호 게이트 결정이 기록됐습니다. 이 안내문은 실행 권한이 아닙니다.",
        "각 승인 항목은 먼저 대화와 실제 상태에서 이미 실행됐는지 확인하세요.",
        "이미 실행됐다면 다시 실행하지 말고 결과만 보고하세요.",
        "만료 시각이 지났다면 실행하지 말고 재승인을 요청하세요.",
        "상황이 바뀌어 필요 없어졌다면 실행하지 말고 이유를 보고하세요.",
        "승인 범위를 벗어나는 변경은 하지 마세요.",
    ]
    for decision, label, instruction in (
        ("approved", "승인", "위 조건을 확인한 뒤 남은 작업을 이어서 수행하고 결과를 보고하세요."),
        ("rejected", "거절", "실행하지 말고 가능한 대안과 남은 영향만 간단히 보고하세요."),
    ):
        group = [card for card in cards if card["decision"] == decision]
        if not group:
            continue
        lines.extend(["", f"## {label}", instruction])
        for card in group:
            actor = "관리 세션이 대리" if str(card["decided_by"]).startswith("manager:") else "대표님이"
            lines.append(
                f"- {actor} {label}했습니다 — 도구 `{card['action_type']}`, "
                f"범위 {card['scope'] or '미부여'}, 만료 시각 {card['expiry']}\n"
                f"  요청 내용: {card['action_summary']}"
            )
    return "\n".join(lines)


async def enqueue_gate_approval_resume(
    pool, session_id: str, request_id: str, *, owner_prompt: str | None = None,
) -> dict:
    from app.services.chat_service import _safe_reaction_message

    batch_key = f"gate_approval:resume:{session_id}"
    async with pool.acquire() as conn, conn.transaction():
        # Match enqueue_next_step_reaction's two-key lock across both API slots.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))",
            session_id, batch_key,
        )
        card = await conn.fetchrow(
            f"""SELECT {_CARD_FIELDS} FROM agent_permission_requests
                WHERE requested_by = $1 AND id = $2::uuid FOR UPDATE""",
            session_id, request_id,
        )
        if not card or card["decision"] not in ("approved", "rejected"):
            raise ValueError("approval_decision_missing")
        if card["resume_queue_id"]:
            status = await conn.fetchval(
                """SELECT status FROM chat_deferred_reactions
                   WHERE session_id = $1::uuid AND id = $2::uuid""",
                session_id, card["resume_queue_id"],
            )
            if status is None:
                raise ValueError("approval_resume_queue_missing")
            return {"status": status, "queue_id": card["resume_queue_id"], "created": False}

        if card["decision"] == "rejected" and card["source_message_id"] is not None:
            pending = await conn.fetchval(
                """SELECT EXISTS (
                       SELECT 1 FROM agent_permission_requests
                       WHERE requested_by = $1 AND source_message_id = $2::uuid
                         AND decision = 'pending' AND expires_at > now()
                   )""",
                session_id, card["source_message_id"],
            )
            if pending:
                return {"status": "waiting_for_decisions"}

        queued = None
        if owner_prompt is None:
            queue_id = await conn.fetchval(
                """SELECT id::text FROM chat_deferred_reactions
                   WHERE session_id = $1::uuid AND dedupe_key = $2 AND status = 'pending'
                   ORDER BY created_at DESC LIMIT 1""",
                session_id, batch_key,
            )
            if queue_id:
                # Membership alone selects prior cards. Never scan unused grants for replay.
                members = await conn.fetch(
                    f"""SELECT {_CARD_FIELDS} FROM agent_permission_requests
                        WHERE requested_by = $1 AND approval_scope->>'resume_queue_id' = $2
                        ORDER BY decided_at, id""",
                    session_id, queue_id,
                )
                queued = await conn.fetchrow(
                    """UPDATE chat_deferred_reactions SET system_message = $3, updated_at = now()
                       WHERE session_id = $1::uuid AND id = $2::uuid AND status = 'pending'
                       RETURNING id::text AS id, status""",
                    session_id, queue_id,
                    _safe_reaction_message(session_id, _resume_prompt([*members, card])),
                )

        created = queued is None
        if created:
            # A claim between SELECT and UPDATE leaves the old message intact.
            prompt = owner_prompt if owner_prompt is not None else _resume_prompt([card])
            key = batch_key if owner_prompt is None else f"{batch_key}:owner:{request_id}"
            queued = await conn.fetchrow(
                """INSERT INTO chat_deferred_reactions (session_id, system_message, dedupe_key)
                   VALUES ($1::uuid, $2, $3) RETURNING id::text AS id, status""",
                session_id, _safe_reaction_message(session_id, prompt), key,
            )
        await conn.execute(
            """UPDATE agent_permission_requests
               SET approval_scope = approval_scope || $3::jsonb, updated_at = now()
               WHERE requested_by = $1 AND id = $2::uuid""",
            session_id, request_id, json.dumps({"resume_queue_id": queued["id"]}),
        )
        return {"status": queued["status"], "queue_id": queued["id"], "created": created}
