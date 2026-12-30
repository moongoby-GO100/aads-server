"""마일스톤 완료 판정 — 담당이 근거와 함께 신고하고 주도가 확인한다.

## 왜 이게 없으면 아무것도 안 도는가

`check_milestone_completion` 은 `goal_task_links` 의 상태로 판정한다.
그런데 담당 세션으로 굴러가는 마일스톤은 **묶인 작업이 0건**이다
(#310 의 링크는 `milestone_id NULL`, `task_type chat_session`).
`no_linked_tasks` 가 돌아오고 마일스톤은 영원히 `in_progress` 에 남는다.

담당은 답을 했으니 재알림도 안 간다. **조용한 영구 정지다.**

## 흐름

    담당  report_done(milestone, evidence)  → status 'review'
    주도  confirm(milestone, ok, reason)    → 'completed' | 'in_progress' | 'failed'

## 세 가지 규칙

**근거 없는 완료는 받지 않는다.** 나중에 "그때 진짜 됐던 건가" 에 답이
없다. 그리고 근거를 적게 하면 담당이 스스로 한 번 더 본다. 완료 기준에
숫자가 있으면 `numbers` 를 필수로 받는다.

**주도는 객관 증거가 있으면 자기 단계를 승인할 수 있다.** 기본 활성화된
`MILESTONE_LEAD_SELF_APPROVE` 가 켜져 있고 완료 작업·커밋·AI 검수 증거가
충분해야 한다. 부족하면 대체 확인자, 없으면 대표님께 요청한다. 음성 판정은 대표님 몫이다.

**주도가 확인을 안 하면 또 멈춘다.** 지시와 같은 재알림을 건다
(30분 / 3회 / 그 뒤 대표님).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import structlog

logger = structlog.get_logger(__name__)

_notification_tasks: set[asyncio.Task] = set()

_REVIEW_RETRY_MIN = int(os.getenv("MILESTONE_REVIEW_RETRY_MIN", "30"))
_REVIEW_MAX_ASK = int(os.getenv("MILESTONE_REVIEW_MAX_ASK", "3"))

# PostgreSQL ARE: 표식 줄 안의 완전한 작업 ID만 해소 근거로 인정한다.
_RETRY_MARKER_PATTERN = r"(?n)^(RETRY_OF|RETRY_OF_LINK|REWORK_OF|SUPERSEDES)[ \t]*:[^\n]*\m{job_id}\M"

# 완료 기준에 숫자가 들어 있으면 신고에도 숫자를 요구한다.
_HAS_NUMBER = re.compile(r"\d")


def lead_self_approval_enabled() -> bool:
    return os.getenv("MILESTONE_LEAD_SELF_APPROVE", "1") != "0"


async def lead_self_approval_evidence(conn: Any, milestone_id: str) -> dict:
    """연결된 러너 작업을 합쳐 읽고 자기 승인에 필요한 객관 증거를 검사한다."""
    evidence = await conn.fetchval(
        "SELECT evidence FROM milestones WHERE id = $1::uuid", milestone_id,
    )
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except ValueError:
            evidence = None
    ids = set(re.findall(r"\brunner-[0-9a-f]{8}\b", json.dumps(evidence)))
    links = await conn.fetch(
        "SELECT task_id FROM goal_task_links WHERE milestone_id = $1::uuid "
        "AND task_type = 'pipeline_job'", milestone_id,
    )
    ids.update(str(row["task_id"]) for row in links)
    jobs = await conn.fetch(
        "SELECT job_id, status, commit_hash, review_verdict, error_detail "
        "FROM pipeline_jobs WHERE job_id = ANY($1::text[])", sorted(ids),
    ) if ids else []
    reasons = []
    if not evidence:
        reasons.append("milestones.evidence 비어 있음")
    if not jobs:
        reasons.append("연결된 pipeline_job 없음")
    missing = ids - {row["job_id"] for row in jobs}
    if missing:
        reasons.append("연결 작업 조회 불가: " + ",".join(sorted(missing)))
    if not any(row["status"] == "done" and str(row["commit_hash"] or "").strip()
               and row["review_verdict"] == "APPROVE" for row in jobs):
        reasons.append("done + commit_hash + AI 검수 APPROVE 작업 없음")
    busy = [row["job_id"] for row in jobs if row["status"] in
            ("queued", "claimed", "running", "awaiting_approval", "approved", "deploying", "review_hold")]
    errors = [row["job_id"] for row in jobs if row["status"] == "error"
              or str(row["error_detail"] or "").strip()]
    # 검증된 ID만 정규식에 넣는다. 잘못된 ID는 미해결 상태로 남긴다.
    retry_ids = [job_id for job_id in errors
                 if re.fullmatch(r"runner-[0-9a-f]{8}", job_id)]
    for job_id in errors:
        if job_id not in retry_ids:
            logger.info("milestone_retry_invalid_job_id", job_id=job_id, milestone_id=milestone_id)
    resolved = await conn.fetch(
        "SELECT original.job_id FROM pipeline_jobs original "
        "WHERE original.job_id = ANY($1::text[]) AND EXISTS ("
        "WITH candidates AS MATERIALIZED ("
        "SELECT successor.instruction FROM pipeline_jobs successor "
        "WHERE successor.status = 'done' AND successor.review_verdict = 'APPROVE' "
        "AND successor.created_at > original.created_at) "
        "SELECT 1 FROM candidates WHERE instruction ~ "
        "replace($2::text, '{job_id}', original.job_id))", retry_ids,
        _RETRY_MARKER_PATTERN,
    ) if retry_ids else []
    resolved_errors = sorted(row["job_id"] for row in resolved)
    errors = [job_id for job_id in errors if job_id not in resolved_errors]
    if busy:
        reasons.append("활성 작업: " + ",".join(busy))
    if errors:
        reasons.append("미해결 error: " + ",".join(errors))
    return {"ok": not reasons, "jobs": sorted(row["job_id"] for row in jobs),
            "reason": "; ".join(reasons), "resolved_errors": resolved_errors}


async def _execute_reject_aware(conn, template: str, reject_clause: str, *args) -> None:
    """`{reject}` 자리에 review_rejected_at 대입을 넣어 실행한다. 열이 없으면(마이그레이션
    미적용) 그 절을 빼고 다시 실행한다 — 이 UPDATE 들은 트랜잭션 밖이라 재시도해도 안전하다."""
    import asyncpg

    try:
        await conn.execute(template.replace("{reject}", reject_clause), *args)
    except asyncpg.UndefinedColumnError as exc:
        if "review_rejected_at" not in str(exc):
            raise
        logger.warning("milestones.review_rejected_at 열 없음 — 게이트 없이 기존 동작으로 폴백")
        await conn.execute(template.replace("{reject}", ""), *args)


async def report_done(
    milestone_id: str, evidence: Dict[str, Any], reporter_session_id: str = ""
) -> Dict[str, Any]:
    """담당이 완료를 신고한다. **완료가 아니라 확인 대기(`review`)가 된다.**"""
    from app.core.db_pool import get_pool

    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT m.status, m.title, m.completion_criteria, m.goal_id::text AS goal_id "
            "FROM milestones m WHERE m.id = $1::uuid",
            milestone_id,
        )
        if not row:
            return {"error": "milestone_not_found"}
        # 착수 표시가 없어도 신고는 받는다. 2026-09-17 실측으로 GO100 활성
        # 마일스톤 55건 중 42건이 `pending` 이었고, 담당 세션은 일을 끝내도
        # `cannot_report_from_pending` 으로 신고 자체가 막혔다 — 담당들이
        # "마일스톤 검증이 불가하다" 고 올린 것이 이 게이트다.
        # `pending` → `review` 로 바로 올리고 착수 시각만 채운다. 막는 것은
        # **이미 끝난 것** 뿐이다. 끝난 것을 되돌리는 것은 판정의 일이다.
        if row["status"] in ("completed", "archived", "failed"):
            return {
                "error": f"cannot_report_from_{row['status']}",
                "message": "이미 판정이 끝난 마일스톤이다. 되돌릴 일이면 "
                           "주도나 대표님이 상태를 되돌려야 한다.",
            }

        summary = str((evidence or {}).get("summary") or "").strip()
        if len(summary) < 20:
            return {
                "error": "evidence_required",
                "message": "무엇을 했고 결과가 무엇인지 20자 이상 적어라. "
                           "근거 없는 완료는 나중에 설명할 수 없다.",
            }

        criteria = row["completion_criteria"] or ""
        numbers = (evidence or {}).get("numbers")
        if _HAS_NUMBER.search(criteria) and not numbers:
            return {
                "error": "numbers_required",
                "message": f"완료 기준에 숫자가 있다 — \"{criteria[:80]}\". "
                           "`numbers` 에 before/after 를 넣어라.",
            }

        await _execute_reject_aware(
            conn,
            "UPDATE milestones SET status = 'review', reported_at = NOW(), "
            "started_at = COALESCE(started_at, NOW()), "
            "reported_by = NULLIF($2,'')::uuid, evidence = $3::jsonb, "
            "review_asked_at = NULL, review_ask_count = 0, "
            "dispatch_blocked_at = NULL, dispatch_note = NULL, dispatch_unblock_count = 0, "
            "{reject}updated_at = NOW() "
            "WHERE id = $1::uuid",
            "review_rejected_at = NULL, ",
            milestone_id, reporter_session_id, json.dumps(evidence, ensure_ascii=False),
        )
    logger.info("milestone_reported", milestone=milestone_id[:8], title=row["title"][:30])
    from app.services.session_mission import record_milestone_decision
    await record_milestone_decision(milestone_id, f"확인 대기: {evidence}", reporter_session_id or None)
    return {"status": "review", "milestone": row["title"], "goal_id": row["goal_id"]}


async def confirm(
    milestone_id: str, ok: bool, reason: str = "", negative: bool = False,
    confirmer: str = "lead", tenant_id: Optional[str] = None,
    confirming_session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """주도(또는 대표님)가 판정한다.

    `negative=True` 는 **제대로 했는데 결과가 음성**인 경우다. 반려와 다르다 —
    반려는 다시 하라는 것이고, 음성은 다음을 다시 짜라는 것이다.
    """
    from app.core.db_pool import get_pool

    pool = get_pool()
    async with pool.acquire() as conn:
        # 발송 기록도 같이 읽는다 — 반려 경로가 이것을 지우므로,
        # 지우기 전 값을 로그에 남기려면 여기서 받아 둬야 한다.
        row = await conn.fetchrow(
            "SELECT status, title, goal_id::text AS goal_id, "
            "dispatched_at, dispatch_count, evidence FROM milestones "
            "WHERE id = $1::uuid AND ($2::uuid IS NULL OR tenant_id = $2::uuid)",
            milestone_id, tenant_id,
        )
        if not row:
            return {"error": "milestone_not_found"}
        if row["status"] != "review":
            # 사유만 던지면 주도 세션은 "검증이 불가하다" 로 끝낸다.
            # 무엇을 해야 확인 대기가 되는지 같이 준다.
            return {
                "error": "not_in_review",
                "status": row["status"],
                "message": "아직 담당이 완료를 신고하지 않았다(현재 "
                           f"{row['status']}). 판정은 신고 뒤에만 한다 — "
                           "담당이 `report_milestone_done(milestone_id, "
                           "summary, numbers, refs)` 로 근거를 올리게 하라. "
                           "담당이 응답하지 않으면 `ask_session` 으로 물어라.",
            }

        if ok:
            new = "failed" if negative else "completed"
            await conn.execute(
                "UPDATE milestones SET status = $2, "
                "completed_at = CASE WHEN $2 = 'completed' THEN NOW() ELSE NULL END, "
                "review_note = NULLIF($3,''), updated_at = NOW() "
                "WHERE id = $1::uuid AND ($4::uuid IS NULL OR tenant_id = $4::uuid)",
                milestone_id, new, reason, tenant_id,
            )
        else:
            new = "in_progress"
            # 반려하면 발송 기록을 지운다 — 그래야 다시 지시가 나간다.
            # 안 지우면 "답은 왔다" 로 판정돼 조용히 멈춘다.
            await _execute_reject_aware(
                conn,
                "UPDATE milestones SET status = 'in_progress', reported_at = NULL, "
                "evidence = NULL, review_note = NULLIF($2,''), "
                "dispatched_at = NULL, dispatch_count = 0, "
                "review_asked_at = NULL, review_ask_count = 0, {reject}updated_at = NOW() "
                "WHERE id = $1::uuid AND ($3::uuid IS NULL OR tenant_id = $3::uuid)",
                "review_rejected_at = NOW(), ",
                milestone_id, reason, tenant_id,
            )
            # 기록을 지운 자취를 남긴다. 반려는 정상 기능이지만, 지운 것이
            # 로그에 없으면 다음 사이클의 재발송이 "중복" 인지 "반려에 따른
            # 재지시" 인지 구분되지 않는다.
            from app.services.goal_dispatch import note_record_reset

            note_record_reset(
                milestone_id,
                reason=f"검증 반려(confirmer={confirmer}) — {reason}".strip(" —"),
                where="app/services/milestone_review.py:confirm",
                prev_dispatched_at=row["dispatched_at"],
                prev_dispatch_count=row["dispatch_count"],
            )
    if new == "completed" or not ok:
        try:
            from app.services.goal_work_item_sync import sync_milestone

            async with pool.acquire() as conn, conn.transaction():
                if ok:
                    # sync_milestone과 같은 순서로 잠그고 변경 대상 카드만 기록한다.
                    await conn.fetchval(
                        "SELECT id FROM milestones WHERE id=$1::uuid FOR UPDATE", milestone_id,
                    )
                    cards = await conn.fetch(
                        "SELECT id FROM work_items WHERE milestone_id=$1::uuid "
                        "AND status = 'in_review' ORDER BY id FOR UPDATE", milestone_id,
                    )
                await sync_milestone(conn, milestone_id, "completed" if ok else "rejected")
                if ok:
                    await _record_confirmation_evidence(
                        conn, milestone_id, cards, row["evidence"], confirmer,
                    )
        except Exception as exc:
            logger.warning("work_item_sync_failed", error=str(exc)[:200])
    unclosed_cards = []
    try:
        async with pool.acquire() as conn:
            remaining = await conn.fetch(
                "SELECT id, title, status FROM work_items WHERE milestone_id=$1::uuid "
                "AND goal_id=$2::uuid AND type IN ('task','story') AND status <> 'completed' "
                "AND ($3::uuid IS NULL OR tenant_id=$3::uuid) ORDER BY id",
                milestone_id, row["goal_id"], tenant_id,
            )
            unclosed_cards = [{"id": str(c["id"]), "title": c.get("title", ""), "status": c["status"]}
                              for c in remaining]
    except Exception as exc:
        logger.warning("unclosed_cards_lookup_failed", milestone=milestone_id, error=str(exc)[:160])
    if unclosed_cards:
        logger.warning("milestone_unclosed_cards", milestone=milestone_id, cards=unclosed_cards)
    logger.info(
        "milestone_confirmed", milestone=milestone_id[:8],
        result=new, by=confirmer,
    )
    # ``confirm`` is also called directly from the CEO panel.  Previously that
    # path only changed the milestone row, leaving the parent goal at its old
    # progress/status (for example 17/17 milestones completed while the goal
    # still showed ``blocked / 94%``).  Recompute from the milestone source of
    # truth after the review transaction has committed.
    from app.services.goal_manager import goal_state_machine

    await goal_state_machine._update_goal_progress(row["goal_id"])
    from app.services.session_mission import record_milestone_decision
    await record_milestone_decision(milestone_id, f"{new}: {reason}")
    if unclosed_cards:
        task = asyncio.create_task(_notify_unclosed_cards(
            pool, row["goal_id"], milestone_id, unclosed_cards, confirming_session_id,
        ))
        _notification_tasks.add(task)
        task.add_done_callback(_notification_tasks.discard)
    return {"status": new, "milestone": row["title"], "goal_id": row["goal_id"],
            "unclosed_cards": unclosed_cards}


async def _notify_unclosed_cards(pool, goal_id, milestone_id, cards, confirming_session_id):
    """판정 기록 후 주도 알림을 보내며 알림 실패는 판정에 전파하지 않는다."""
    try:
        async with pool.acquire() as conn:
            lead = await _lead_session(conn, goal_id)
        if not lead or str(lead) == str(confirming_session_id):
            return
        from app.services import chat_service as cs
        from app.services.orchestration_limits import goal_paused

        paused, _ = await goal_paused(str(goal_id))
        if paused:
            return
        text = f"마일스톤 판정 후 미종결 업무 카드: {cards}"
        if not await cs.handoff_internal_turn_if_standby(lead, text, source="milestone_review"):
            async for _ in cs.send_message_stream(
                session_id=lead, content=text, intent_override="system_trigger", response_mode="quality",
            ):
                pass
    except Exception as exc:
        logger.warning("unclosed_cards_notify_failed", milestone=milestone_id, error=str(exc)[:160])


async def _record_confirmation_evidence(
    conn: Any, milestone_id: str, cards: list, evidence: Any, confirmer: str,
) -> None:
    """카드 동기화 트랜잭션 안에서 승인 근거를 보존한다."""
    if isinstance(evidence, str):
        evidence = json.loads(evidence)
    evidence = evidence or {}
    jobs = sorted(set(re.findall(r"\brunner-[0-9a-f]{8}\b", json.dumps(evidence))))
    payload = json.dumps({
        "milestone_id": milestone_id, "confirmer": confirmer,
        "approved_at": datetime.now(timezone.utc).isoformat(),
        "summary": evidence.get("summary", ""),
    }, ensure_ascii=False)
    for card in cards:
        for uri in jobs or [None]:
            # verified=true: 확인자가 마일스톤 근거를 검토하고 명시적으로 승인했다.
            # confirmer는 lead/CEO 문자열도 허용되므로 UUID verified_by 대신 payload에 보존한다.
            await conn.execute(
                """
                INSERT INTO work_item_evidence (
                    tenant_id, project, goal_id, work_item_id, evidence_type, uri,
                    payload, verified, work_item_version, criterion_key, content_hash,
                    verification_state, verified_at, retention_class
                )
                SELECT w.tenant_id, w.project, w.goal_id, w.id, $3, $4::text,
                       $5::jsonb, true, w.version, 'milestone:' || $2::text,
                       'sha256:' || encode(sha256(convert_to($5::text, 'UTF8')), 'hex'),
                       'verified', NOW(), 'audit'
                FROM work_items w
                WHERE w.id=$1::uuid AND w.milestone_id=$2::uuid AND w.status='completed'
                  AND NOT EXISTS (
                      SELECT 1 FROM work_item_evidence e
                      WHERE e.work_item_id=w.id AND e.payload->>'milestone_id'=$2::text
                        AND e.uri IS NOT DISTINCT FROM $4::text
                  )
                """,
                str(card["id"]), milestone_id, "job" if uri else "rollup", uri, payload,
            )


async def _lead_session(conn: Any, goal_id: str) -> Optional[str]:
    """주도 세션. **`goals.owner_session_id` 가 정본이다.**

    예전에는 `goal_task_links` 에서 `role_key LIKE '%Lead'` 인 세션만 찾았다.
    주도가 `Lead` 로 끝나지 않는 목표(#119 는 CTO 가 주도다)에서는 항상
    빈손으로 돌아왔고, 그러면 `to_ceo` 가 참이 되어 **모든 확인 요청이
    주도를 건너뛰고 대표님께 올라갔다** [실측 2026-09-17: 활성 목표 11건 중
    주도가 `%Lead` 인 것은 1건].
    """
    lead = await conn.fetchval(
        "SELECT g.owner_session_id::text FROM goals g "
        "WHERE g.id = $1::uuid AND g.owner_session_id IS NOT NULL",
        goal_id,
    )
    if lead:
        return lead
    return await conn.fetchval(
        "SELECT s.id::text FROM goal_task_links l "
        "JOIN chat_sessions s ON s.id = l.task_id::uuid "
        "WHERE l.goal_id = $1::uuid AND l.task_type = 'chat_session' "
        "  AND s.role_key LIKE '%Lead' "
        "ORDER BY l.created_at LIMIT 1",
        goal_id,
    )


async def _alt_reviewer(
    conn: Any, goal_id: str, owner_session: Optional[str], owner_role: str,
    *, lead_session: Optional[str] = None,
) -> Optional[str]:
    """같은 목표 참여자 중 같은 테넌트·프로젝트의 독립 확인자를 선택한다."""
    rows = await conn.fetch(
        """
        SELECT s.id::text AS session_id, COALESCE(s.role_key, '') AS role_key
        FROM goals g
        JOIN chat_sessions s ON s.tenant_id = g.tenant_id
        JOIN chat_workspaces w ON w.id = s.workspace_id AND w.tenant_id = g.tenant_id
        WHERE g.id = $1::uuid AND upper(w.project_key) = upper(g.project)
          AND s.id IS DISTINCT FROM $2::uuid
          AND s.id IS DISTINCT FROM g.owner_session_id
          AND ($3::text = '' OR COALESCE(s.role_key, '') <> $3)
          AND (
            EXISTS (SELECT 1 FROM goal_task_links l WHERE l.goal_id = g.id
                    AND l.task_type = 'chat_session' AND l.task_id = s.id::text)
            OR EXISTS (SELECT 1 FROM milestones m WHERE m.goal_id = g.id
                       AND m.owner_session_id = s.id)
          )
        ORDER BY CASE WHEN upper(s.role_key) ~ '(PM|QA)' THEN 0 ELSE 1 END,
                 s.updated_at DESC NULLS LAST, s.id
        """,
        goal_id, owner_session, owner_role or '',
    )
    if not rows:
        return None
    # Reuse the resolved lead when available. The lookup remains necessary for
    # legacy goals whose lead comes from a goal_task_links %Lead participant.
    lead = lead_session or await _lead_session(conn, goal_id)
    return next((r["session_id"] for r in rows if r["session_id"] != lead), None)


def _ask_text(row: Any, to_ceo: bool) -> str:
    ev = row["evidence"] or {}
    if isinstance(ev, str):
        try:
            ev = json.loads(ev)
        except Exception:
            ev = {}
    who = "대표님" if to_ceo else "주도"
    head = "[완료 확인 요청 — 대표님]" if to_ceo else "[완료 확인 요청 — 주도]"
    parts = [
        f"{head} {row['goal_title']}",
        "",
        f"## {row['title']}",
        f"담당: {row['owner'] or '미지정'}",
        "",
        "## 담당이 낸 근거",
        str(ev.get("summary") or "(없음)"),
    ]
    if ev.get("numbers"):
        parts.append(f"\n수치: {json.dumps(ev['numbers'], ensure_ascii=False)}")
    if ev.get("refs"):
        parts.append(f"근거: {', '.join(str(r) for r in ev['refs'])}")
    if row["completion_criteria"]:
        parts.append(f"\n## 완료 기준\n{row['completion_criteria']}")
    if to_ceo:
        parts.append(
            "\n주도 자신이 맡은 마일스톤이라 자기 확인이 불가능해 "
            "대표님께 올렸습니다."
        )
    parts.append(
        f"\n## {who}가 판정할 것\n"
        "`confirm_milestone(milestone_id, ok=true)` — 완료\n"
        "`confirm_milestone(milestone_id, ok=true, negative=true, reason=...)` "
        "— 제대로 했으나 **결과가 음성**\n"
        "`confirm_milestone(milestone_id, ok=false, reason=...)` — 반려(다시 하라)\n\n"
        "근거가 기준을 만족하는지 보고 판정하라. 만족하지 않으면 무엇이 "
        "부족한지 적어서 반려하라."
    )
    return "\n".join(parts)


async def ask_pending_reviews(project: Optional[str] = None) -> Dict[str, int]:
    """`review` 인데 아직 확인 요청을 안 보냈거나 답이 없는 건을 처리한다."""
    from app.core.db_pool import get_pool

    pool = get_pool()
    asked = escalated = 0

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT m.id::text AS milestone_id, m.title, m.completion_criteria,
                   m.evidence, m.review_ask_count, m.review_asked_at,
                   COALESCE(m.owner_role_key, '') AS owner,
                   m.owner_session_id::text AS owner_session,
                   g.id::text AS goal_id, g.title AS goal_title, g.project
            FROM milestones m
            JOIN goals g ON g.id = m.goal_id
            WHERE m.status = 'review'
              AND ($1::text IS NULL OR g.project = $1)
              AND (m.review_asked_at IS NULL
                   OR m.review_asked_at < NOW() - ($2 || ' minutes')::interval)
            ORDER BY m.review_asked_at NULLS FIRST
            LIMIT 5
            """,
            project, str(_REVIEW_RETRY_MIN),
        )

        for row in rows:
            from app.services.orchestration_limits import goal_paused

            paused, why = await goal_paused(row["goal_id"])
            if paused:
                logger.info("milestone_review_goal_paused", goal=row["goal_id"],
                            milestone=row["milestone_id"], why=why)
                continue
            lead = await _lead_session(conn, row["goal_id"])
            lead_role = ""
            if lead:
                lead_role = await conn.fetchval(
                    "SELECT COALESCE(role_key, '') FROM chat_sessions "
                    "WHERE id = $1::uuid",
                    lead,
                ) or ""
            # 주도 자신의 마일스톤이면 객관 증거에 따라 자기 승인 경로를 고른다.
            # 역할명이 'Lead' 로 끝나는지 보는 것으로는 못 잡았다. #119 는
            # 주도가 CTO 이고 CTO 가 맡은 마일스톤이 3건이다 — 예전 판정은
            # 그걸 자기확인이 아니라고 보고 주도에게 자기 것을 보냈다.
            self_confirm = bool(
                (lead and row["owner_session"] and lead == row["owner_session"])
                or (lead_role and row["owner"] and lead_role == row["owner"])
            )
            self_evidence = {"ok": False, "jobs": []}
            if self_confirm and lead and lead_self_approval_enabled():
                self_evidence = await lead_self_approval_evidence(conn, row["milestone_id"])
            self_allowed = self_evidence["ok"]
            alternate = None
            if self_confirm and not self_allowed and int(row["review_ask_count"] or 0) < _REVIEW_MAX_ASK:
                alternate = await _alt_reviewer(
                    conn, row["goal_id"], row["owner_session"], row["owner"],
                    lead_session=lead,
                )
            to_ceo = (
                int(row["review_ask_count"] or 0) >= _REVIEW_MAX_ASK
                or (self_confirm and not self_allowed and not alternate)
                or not lead
            )

            if to_ceo:
                try:
                    from app.services.ohvis_alert import WARNING, notify

                    suffix = f" ({row['milestone_id'][:8]})"
                    prefix = f"✅ [{row['project']}] 완료 확인 요청 · "
                    title = prefix + row['title']
                    if len(title) + len(suffix) > 200:
                        title = title[:199 - len(suffix)] + "…"
                    await notify(
                        title + suffix,
                        f"{row['goal_title']}\n{row['title']}\n"
                        f"담당 {row['owner'] or '미지정'} — 대표님 확인이 필요합니다",
                        severity=WARNING,
                        category="goal",
                        dedupe_minutes=30,
                    )
                except Exception as exc:
                    logger.warning("review_escalate_failed", error=str(exc)[:160])
                escalated += 1

            reviewer = alternate or (lead if not self_confirm or self_allowed else None)
            if reviewer:
                try:
                    from app.services import chat_service as cs

                    _ask = _ask_text(row, to_ceo=False)
                    if self_allowed:
                        _ask += "\n주도 자기 승인 가능(증거: " + ",".join(self_evidence["jobs"]) + ")"
                    if alternate:
                        _ask = _ask.replace("[완료 확인 요청 — 주도]", "[완료 확인 요청 — 대체 확인자]", 1)
                        _ask += ("\n주도가 직접 맡은 단계라 주도 대신 확인을 요청합니다"
                                 f"\nMILESTONE_ID: {row['milestone_id']}")
                    # 사이클이 컷오버를 넘기면 이 프로세스는 스탠바이다 — active 로 넘긴다.
                    if not await cs.handoff_internal_turn_if_standby(
                        reviewer, _ask, source="milestone_review",
                    ):
                        async for _c in cs.send_message_stream(
                            session_id=reviewer, content=_ask,
                            intent_override="system_trigger", response_mode="quality",
                        ):
                            pass
                    asked += 1
                except Exception as exc:
                    logger.warning(
                        "review_ask_failed", milestone=row["milestone_id"][:8],
                        error=str(exc)[:160],
                    )

            await conn.execute(
                "UPDATE milestones SET review_asked_at = NOW(), "
                "review_ask_count = review_ask_count + 1, updated_at = NOW() "
                "WHERE id = $1::uuid",
                row["milestone_id"],
            )

    if asked or escalated:
        logger.info("milestone_review_cycle", asked=asked, escalated=escalated)
    return {"asked": asked, "escalated": escalated}
