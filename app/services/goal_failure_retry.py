"""Bounded approval candidates and explicit failed-link rework lineage."""
from __future__ import annotations

import json
import logging
import os
import re
import uuid
from copy import deepcopy
from datetime import UTC, datetime, timedelta

from app.services.goal_binding import (
    DONE_JOB_STATUSES,
    normalize_job_state_for_project,
    release_gate_withheld,
)
from app.services.goal_retry_exhaust_triage import record_exhaustion_request
from app.services.release_evidence import is_certified_deploy_row

logger = logging.getLogger(__name__)
# 계보당 "실제 실행" 상한. 제안(후보) 개수는 이 한도를 쓰지 않는다. 환경변수로 2 를 넘길 수 없다.
_MAX_RETRY = min(2, max(0, int(os.getenv("GOAL_FAILED_LINK_RETRY_MAX", "2"))))
# 계보 표식 없는 세션 제출도 포함하는 마일스톤 실패 작업 상한(최근 24시간).
_MILESTONE_FAILURE_MAX = max(1, int(os.getenv("GOAL_FAILED_LINK_MILESTONE_MAX", "4")))
_SESSION_DIRECT_MARKER = "세션 직접 수행"
_RETRY_MARKER = re.compile(r"^RETRY_OF_LINK: (\S+)$", re.MULTILINE)
# 장부 함수(charge_goal_retry_execution)와 같은 줄 단위 규칙이다. 본문 중간의 언급은 잡지 않는다.
_RETRY_LINK_LINE = re.compile(r"^RETRY_OF_LINK: (\S+)[ \t\r]*$", re.MULTILINE)
_MILESTONE_LINE = re.compile(r"^MILESTONE_ID: ([0-9a-fA-F-]{36})[ \t\r]*$", re.MULTILINE)
_EXHAUSTION_NOTE = re.compile(r"재작업 후보 \d+회 소진|재작업 실제 실행 \d+/\d+ 소진")
_TERMINAL_JOB_STATUSES = {"done", "error", "failed", "rejected", "rejected_done", "cancelled"}
_LINEAGE_MAX_HOPS = 5
# 운영 지시서의 승계 헤더. 줄 시작에서만 인식해 본문 중간의 언급은 잡지 않는다.
_HEADER_MARKER = re.compile(r"^[ \t]*(AUTO_REWORK_OF|REWORK_OF|SUPERSEDES)[ \t]*:[ \t]*(.*)$", re.MULTILINE)
_HEADER_PAREN = re.compile(r"\([^()]*\)")
_RUNNER_JOB_ID = re.compile(r"(?<![\w-])runner-[0-9a-f]{8}(?![\w-])")


def _evidence(value) -> dict:
    return deepcopy(json.loads(value) if isinstance(value, str) else value or {})


def _aware(value: datetime) -> datetime:
    """DB timestamp columns may be timestamp or timestamptz."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _live_candidate_sql() -> str:
    return """(
        (candidate->>'card_kind' = 'auto_queue' AND EXISTS (
          SELECT 1 FROM chat_deferred_reactions q
          JOIN chat_sessions s ON s.id = q.session_id
          WHERE q.id::text = candidate->>'card_id'
            AND s.tenant_id = g.tenant_id
            AND q.status IN ('pending', 'claimed', 'completed')
        )) OR (COALESCE(candidate->>'card_kind', 'approval') = 'approval' AND EXISTS (
          SELECT 1 FROM agent_permission_requests card
          WHERE card.id::text = candidate->>'card_id'
            AND card.tenant_id = g.tenant_id
            AND card.decision IN ('pending', 'approved')
            AND (card.expires_at IS NULL OR card.expires_at > NOW())
        ))
    )"""


async def _refresh_candidates(conn, candidates: list, tenant_id: str, now: datetime) -> bool:
    """Retire stale reservations and cards that cannot be used for a retry."""
    changed = False
    for item in candidates:
        if item.get("failed"):
            continue
        card_id = item.get("card_id")
        if card_id:
            if item.get("card_kind") == "auto_queue":
                queue = await conn.fetchrow(
                    "SELECT q.status FROM chat_deferred_reactions q "
                    "JOIN chat_sessions s ON s.id = q.session_id "
                    "WHERE q.id = $1::uuid AND s.tenant_id = $2::uuid",
                    card_id, tenant_id,
                )
                if queue and queue["status"] in {"pending", "claimed", "completed"}:
                    continue
                item["terminal_reason"] = str(queue["status"]) if queue else "queue_missing"
            else:
                card = await conn.fetchrow(
                    "SELECT decision, expires_at FROM agent_permission_requests "
                    "WHERE id = $1::uuid AND tenant_id = $2::uuid",
                    card_id, tenant_id,
                )
                if card and card["decision"] in {"pending", "approved"} and (
                    card["expires_at"] is None or _aware(card["expires_at"]) > now
                ):
                    continue
                item["terminal_reason"] = (
                    str(card["decision"]) if card and card["decision"] not in {"pending", "approved"}
                    else "card_expired" if card else "card_missing"
                )
        else:
            try:
                reserved_at = datetime.fromisoformat(item["at"])
            except (KeyError, TypeError, ValueError):
                reserved_at = None
            if reserved_at and now - _aware(reserved_at) < timedelta(minutes=10):
                continue
        item["failed"] = True
        item["failed_at"] = item.get("at") if not card_id else now.isoformat()
        if card_id:
            item["terminal_at"] = now.isoformat()
        changed = True
    return changed


def parse_retry_link(instruction: str | None) -> str | None:
    """줄 단위 RETRY_OF_LINK 표식. 본문 중간의 언급은 재작업으로 보지 않는다."""
    match = _RETRY_LINK_LINE.search(instruction or "")
    return match.group(1) if match else None



RESUBMIT_PARENT_PATTERN = r"^[ \t]*(?:RESUBMIT_OF|AUTO_REWORK_OF|REWORK_OF|RETRY_OF_LINK):[ \t]*(runner-[0-9a-f]{8})"
_RESUBMIT_PARENT = re.compile(RESUBMIT_PARENT_PATTERN + r"\b", re.M | re.I)
_OVERRIDE = re.compile(r"^[ \t]*RESUBMIT_CAP_OVERRIDE:[ \t]*(.*)$", re.M | re.I)
ADJUDICATION_GUIDANCE = "재제출 상한에 도달했습니다. 자동 재작업을 중단하고 사람의 판정이 필요합니다."


def resubmit_max_depth() -> int:
    return 2


def resubmit_parent(instruction: str) -> str:
    match = _RESUBMIT_PARENT.search(instruction or "")
    return match.group(1) if match else ""


async def resubmit_depth(conn, tenant_id: str, instruction: str, *, job_id: str = "") -> int:
    """Follow tenant-scoped parent links; broken or cyclic chains fail closed."""
    depth, seen = 0, {job_id} if job_id else set()
    while True:
        parent = resubmit_parent(instruction)
        if not parent:
            return depth
        if parent in seen:
            return resubmit_max_depth() + 1
        seen.add(parent)
        depth += 1
        row = await conn.fetchrow(
            "SELECT instruction FROM pipeline_jobs WHERE job_id = $1 AND tenant_id = $2::uuid",
            parent, tenant_id,
        )
        if not row:
            from app.services.runner_title_dedup import repeat_guard_enabled

            if repeat_guard_enabled():
                row = await conn.fetchrow(
                    "SELECT row_data->>'instruction' AS instruction FROM pipeline_jobs_archive "
                    "WHERE job_id = $1 AND row_data->>'tenant_id' = $2::uuid::text",
                    parent, tenant_id,
                )
        if not row:
            return max(depth, resubmit_max_depth() + 1)
        instruction = row["instruction"] or ""
        if depth > 100:
            return depth


async def check_resubmit_cap(conn, tenant_id: str, instruction: str) -> tuple[int, str]:
    from fastapi import HTTPException
    override = _OVERRIDE.search(instruction or "")
    reason = override.group(1).strip() if override else ""
    if override and len(reason) < 10:
        raise HTTPException(status_code=409, detail={"code": "invalid_resubmit_cap_override", "message": "상한 예외 사유를 10자 이상 입력하세요."})
    depth = await resubmit_depth(conn, tenant_id, instruction)
    if depth > resubmit_max_depth() and not reason:
        raise HTTPException(status_code=409, detail={"code": "resubmit_cap_exceeded", "message": ADJUDICATION_GUIDANCE, "resubmit_depth": depth})
    return depth, reason


async def record_resubmit_override(conn, job_id: str, reason: str) -> None:
    if reason:
        await conn.execute(
            "UPDATE pipeline_jobs SET logs = COALESCE(logs, '[]'::jsonb) || jsonb_build_array(jsonb_build_object('ts', NOW()::text, 'event', 'resubmit_cap_override', 'reason', $2::text)) WHERE job_id = $1",
            job_id, reason,
        )

async def lineage_root(conn, tenant_id: str, failed_task_id: str) -> str:
    """재작업 사슬의 뿌리 job id. 재작업이 다시 실패해도 같은 계보이므로 새 예산이 생기지 않는다.

    장부 함수 charge_goal_retry_execution 의 계보 해석과 같아야 한다(최대 5단계, 같은 tenant 안에서만).
    """
    root = failed_task_id
    for _ in range(_LINEAGE_MAX_HOPS):
        row = await conn.fetchrow(
            "SELECT instruction FROM pipeline_jobs WHERE job_id = $1 AND tenant_id = $2::uuid",
            root, tenant_id,
        )
        parent = parse_retry_link(row["instruction"]) if row else None
        if not parent or parent == root:
            break
        root = parent
    return root


async def count_lineage_executions(conn, tenant_id: str, milestone_id: str, lineage: str) -> int:
    """장부에 기록된 실제 실행 수. 장부가 없으면(마이그레이션 전) 0 으로 본다 — 제안 경로일 뿐이고
    실제 실행은 러너의 차감 단계가 fail closed 로 막는다."""
    try:
        async with conn.transaction():
            return int(await conn.fetchval(
                "SELECT count(*) FROM goal_retry_executions "
                "WHERE tenant_id = $1::uuid AND milestone_id = $2::uuid AND lineage = $3",
                tenant_id, milestone_id, lineage,
            ) or 0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("goal_retry_ledger_unavailable milestone=%s error=%s",
                       milestone_id, str(exc)[:160])
        return 0


async def find_valid_successor(conn, tenant_id: str, milestone_id: str, failed_task_id: str) -> dict | None:
    """같은 테넌트에서 마일스톤 연결 여부와 관계없이 failed_task_id 를 RETRY_OF_LINK·AUTO_REWORK_OF·REWORK_OF·SUPERSEDES 로 가리키는 활성·완료 후속 job.

    승계 표식 판정은 완료 시 승계 처리(parse_supersede_markers)와 같은 파서를 쓴다.

    활성이 완료보다 먼저다(이미 돌고 있는 것을 또 제출하지 않는다). 실패한 후속은 유효하지 않다.
    """
    rows = await conn.fetch(
        """SELECT p.job_id, p.status, p.phase, p.project, p.instruction
           FROM pipeline_jobs p
           WHERE p.tenant_id = $2::uuid AND p.job_id <> $3
             AND ($1::uuid IS NOT NULL)
             AND position($3 in p.instruction) > 0
           ORDER BY p.created_at DESC""",
        milestone_id, tenant_id, failed_task_id,
    )
    completed = None
    for row in rows:
        instruction = row["instruction"]
        if parse_retry_link(instruction) != failed_task_id and all(
            marked != failed_task_id for marked, _ in parse_supersede_markers(instruction)
        ):
            continue
        status = str(row["status"] or "").lower()
        state = normalize_job_state_for_project(row["status"], row["phase"], row["project"])
        if state == "completed":
            completed = completed or {"job_id": row["job_id"], "kind": "completed"}
        elif status not in _TERMINAL_JOB_STATUSES or release_gate_withheld(
            row["status"], row["phase"], row["project"],
        ):
            # 릴리스 인증 전 done 은 아직 승계가 끝난 게 아니라 진행 중이다 — 같은 일을 또 제출하지 않는다.
            return {"job_id": row["job_id"], "kind": "active"}
    return completed


_CASCADE_EXEMPT_STATUSES = {"rejected", "rejected_done", "cancelled"}
_CASCADE_EXEMPT_PHASES = {"blocked_dependency", "rejected_done"}
_DEPLOY_FALSE_POSITIVE_MARKERS = ("deploy_gate_blocked", "deploy_deferred_intraday")


def _row_value(row, key: str):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def _has_push_succeeded(logs) -> bool:
    """러너가 push 성공 시 logs 에 남기는 push_succeeded 이벤트(= 러너 로그의 GIT_PUSH_OK)."""
    if isinstance(logs, str):
        try:
            logs = json.loads(logs)
        except ValueError:
            return False
    return isinstance(logs, list) and any(
        isinstance(item, dict) and item.get("event") == "push_succeeded" for item in logs
    )


async def cascade_exemption_reason(
    conn, *, goal_id: str, task_id: str, status: str | None = None, phase: str | None = None,
    tenant_id: str | None = None,
) -> str | None:
    """실패 링크가 목표를 blocked 로 만들면 안 되는 사유. 없으면 None (= 진짜 실패, 기존대로 차단).

    * superseded_by_rework  — 같은 goal 에 이 job 을 REWORK_OF·RETRY_OF_LINK 등으로 가리키는 후속 job 이 있다.
    * rejected_or_blocked_dependency — 세션이 반려했거나 선행 반려로 blocked_dependency 취소됐다.
    * deploy_false_positive — 배포 게이트 오탐으로 error 가 됐지만 커밋은 이미 push 됐다.

    조회가 실패하면 면제하지 않는다(fail closed): 실패를 놓치는 쪽이 오탐 차단보다 위험하다.
    """
    state = str(status or "").lower()
    phase_l = str(phase or "").lower()
    if state in _CASCADE_EXEMPT_STATUSES and phase_l in _CASCADE_EXEMPT_PHASES:
        return "rejected_or_blocked_dependency"
    try:
        rows = await conn.fetch(
            """SELECT pj.job_id, pj.instruction
               FROM goal_task_links gl
               JOIN pipeline_jobs pj ON pj.job_id = gl.task_id
               WHERE gl.goal_id = $1::uuid AND gl.task_type = 'pipeline_job'
                 AND pj.job_id <> $2 AND position($2 in pj.instruction) > 0
                 AND ($3::uuid IS NULL OR gl.tenant_id = $3::uuid)
               ORDER BY pj.created_at DESC LIMIT 20""",
            goal_id, task_id, tenant_id,
        )
        for row in rows:
            instruction = _row_value(row, "instruction")
            if parse_retry_link(instruction) == task_id or any(
                marked == task_id for marked, _ in parse_supersede_markers(instruction)
            ):
                return "superseded_by_rework"
        job = await conn.fetchrow(
            "SELECT error_detail, logs FROM pipeline_jobs WHERE job_id = $1", task_id,
        )
        detail = f"{_row_value(job, 'error_detail') or ''} {phase_l}"
        if any(m in detail for m in _DEPLOY_FALSE_POSITIVE_MARKERS) and _has_push_succeeded(
            _row_value(job, "logs"),
        ):
            return "deploy_false_positive"
    except Exception as exc:  # noqa: BLE001
        logger.warning("goal_cascade_exemption_lookup_failed task=%s: %s", task_id, str(exc)[:160])
    return None


def summarize_retry_accounting(evidence: dict | None, executions: dict[str, int] | None = None,
                               *, cap: int = _MAX_RETRY) -> dict:
    """제안·후보·실제 실행을 따로 센다. 소진 판정은 실제 실행 수 하나뿐이다.

    unique_candidates 는 고유 queue/card id 수다(같은 id 가 후보로 두 번 기록돼도 1).
    executions 는 {lineage: 장부 행 수}. 계보별로 독립이며, 화면의 M/cap 은 가장 많이 쓴 계보 기준이다.
    """
    items = _evidence(evidence).get("retry_candidates", [])
    ids = [str(i["card_id"]) for i in items if i.get("card_id")]
    live_ids = {str(i["card_id"]) for i in items if i.get("card_id") and not i.get("failed")}
    used_by_lineage = {k: int(v) for k, v in (executions or {}).items()}
    used = max(used_by_lineage.values(), default=0)
    remaining = max(0, cap - used)
    if used >= cap:
        action = "사람 확인 필요 — 실제 실행 한도 소진"
    elif live_ids:
        action = "후보 승인 또는 러너 실행 대기"
    elif not ids:
        action = "재작업 후보 제안 대기"
    else:
        action = "새 후보 제안 가능"
    return {
        "unique_candidates": len(set(ids)), "live_candidates": len(live_ids),
        "proposal_attempts": len(items), "executions": used, "cap": cap,
        "remaining": remaining, "exhausted": used >= cap, "next_action": action,
        "lineages": {k: {"used": v, "remaining": max(0, cap - v)} for k, v in used_by_lineage.items()},
    }


def format_retry_accounting(summary: dict) -> str:
    """사용자 문구. 실행이 0이면 "실행 없음" 을 반드시 적는다."""
    used, cap = summary["executions"], summary["cap"]
    executed = f"{used}/{cap}" if used else f"실행 없음 0/{cap}"
    return (f"고유 후보 {summary['unique_candidates']} · 실제 실행 {executed} · "
            f"남은 한도 {summary['remaining']} · 다음 행동 {summary['next_action']}")


def classify_pre_start_failure(*, charged: bool, started: bool, error_text: str | None) -> str:
    """실패 job 을 "재작업 실패" 와 "시작 전 거절" 로 가른다. 한도는 charged 만 쓴다."""
    if charged:
        return "execution_failed"
    if "범위" in (error_text or "") or "scope" in (error_text or "").lower():
        return "submit_rejected"
    return "not_started" if not started else "observed_start_uncharged"


def is_exhaustion_note(note: str | None) -> bool:
    return bool(note and _EXHAUSTION_NOTE.search(note))


def split_dispatch_note(milestone_status: str | None, note: str | None) -> tuple[str | None, str | None]:
    """(현재 차단 문구, 이력 문구). 완료된 마일스톤의 소진 문구는 이력으로만 남는다."""
    if str(milestone_status or "") == "completed" and is_exhaustion_note(note):
        return None, note
    return note, None


async def attach_retry_accounting(conn, tenant_id: str, milestones: list[dict]) -> list[dict]:
    """읽기 모델: 마일스톤 dict 에 retry_accounting 을 붙이고 완료된 마일스톤의 소진 문구를 이력으로 분리한다.

    DB 를 바꾸지 않는다(이미 완료된 과거 행도 런타임에서만 중립화한다). 장부가 없으면 실행 0 으로 본다.
    """
    ids = [m["id"] for m in milestones if m.get("id")]
    ledger: dict[str, dict[str, int]] = {}
    if ids:
        try:
            async with conn.transaction():
                rows = await conn.fetch(
                    "SELECT milestone_id::text AS milestone_id, lineage, count(*) AS used "
                    "FROM goal_retry_executions WHERE tenant_id = $1::uuid "
                    "AND milestone_id = ANY($2::uuid[]) GROUP BY milestone_id, lineage",
                    tenant_id, ids,
                )
            for r in rows:
                ledger.setdefault(r["milestone_id"], {})[r["lineage"]] = int(r["used"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("goal_retry_ledger_read_failed error=%s", str(exc)[:160])
    for m in milestones:
        current, history = split_dispatch_note(m.get("status"), m.get("dispatch_note"))
        if history is not None:
            m["dispatch_note"] = current
            m["dispatch_note_history"] = history
        evidence = _evidence(m.get("evidence"))
        used = ledger.get(m.get("id"), {})
        if evidence.get("retry_candidates") or used:
            summary = summarize_retry_accounting(evidence, used)
            if m.get("status") == "completed":
                summary["next_action"] = "완료됨 — 조치 없음"
                summary["exhausted"] = False
            summary["text"] = format_retry_accounting(summary)
            m["retry_accounting"] = summary
    return milestones


async def archive_exhaustion_note(conn, milestone_id: str) -> bool:
    """완료된 마일스톤의 소진 문구를 evidence.retry_history 로 옮기고 현재 blocker 칸을 비운다.

    문구는 지우지 않고 이력에 보존한다. 완료 상태·후보·실패 증거는 건드리지 않는다.
    """
    row = await conn.fetchrow(
        "SELECT tenant_id::text AS tenant_id, dispatch_note, evidence FROM milestones "
        "WHERE id = $1::uuid AND status = 'completed' FOR UPDATE",
        milestone_id,
    )
    if not row or not is_exhaustion_note(row["dispatch_note"]):
        return False
    evidence = _evidence(row["evidence"])
    evidence.setdefault("retry_history", []).append({
        "note": row["dispatch_note"], "archived_at": datetime.now(UTC).isoformat(),
        "reason": "milestone_completed",
    })
    await conn.execute(
        "UPDATE milestones SET dispatch_note = NULL, evidence = $2::jsonb, updated_at = NOW() "
        "WHERE id = $1::uuid AND tenant_id = $3::uuid AND status = 'completed'",
        milestone_id, json.dumps(evidence), row["tenant_id"],
    )
    return True


async def _retry_event(conn, tenant_id: str, job_id: str, outcome: str, metadata: dict) -> None:
    """Use the existing runner event ledger; audit failures cannot abort the caller transaction."""
    try:
        async with conn.transaction():
            await conn.execute(
                "INSERT INTO pipeline_runner_events(job_id,tenant_id,project,event_type,metadata) "
                "SELECT job_id,tenant_id,project,'failed_link_retry', $3::jsonb "
                "FROM pipeline_jobs WHERE job_id=$1 AND tenant_id=$2::uuid",
                job_id, tenant_id, json.dumps({"outcome": outcome, **metadata}),
            )
    except Exception as exc:  # audit is best effort, with savepoint rollback
        logger.warning("failed_link_retry_audit_failed job=%s error=%s", job_id, str(exc)[:160])


async def ensure_retry_candidate(
    conn, *, milestone_id: str, goal_id: str, failed_task_id: str, reason: str,
) -> dict:
    """Reserve in a top-level transaction before calling the external proposer."""
    if not goal_id:
        return {"created": False, "why": "missing_goal_id"}
    if getattr(conn, "is_in_transaction", lambda: False)():
        logger.warning("goal_retry_candidate_deferred milestone=%s reason=outer_transaction", milestone_id)
        return {"created": False, "why": "outer_transaction"}
    reservation_id = str(uuid.uuid4())
    reserved = False
    tenant_id = None
    try:
        async with conn.transaction():
            row = await conn.fetchrow(
                """SELECT m.title, m.evidence, m.owner_session_id::text AS milestone_owner,
                          g.owner_session_id::text AS goal_owner, m.owner_role_key,
                          m.status AS milestone_status, m.dispatch_note,
                          g.tenant_id::text AS tenant_id
                   FROM milestones m JOIN goals g ON g.id = m.goal_id
                   WHERE m.id = $1::uuid AND g.id = $2::uuid
                     AND m.tenant_id = g.tenant_id FOR UPDATE OF m""",
                milestone_id, goal_id,
            )
            if not row:
                return {"created": False, "why": "milestone_not_found"}
            tenant_id = row["tenant_id"]
            # 계보 검사/후보 예약과 같은 행 잠금 안에서 검사한다. 승계된 실패도
            # 최근 실패 총량에 포함해 계보/승계 표식 변경으로 예산이 되살아나지 않게 한다.
            note = row.get("dispatch_note") or ""
            stop_reason = None
            failures = None
            if _SESSION_DIRECT_MARKER in note:
                stop_reason = "session_direct_execution"
                review_note = "자동 재작업 중단 — 세션 직접 수행 지정, 사람 확인 필요"
            else:
                failures = int(await conn.fetchval(
                    """SELECT count(DISTINCT l.task_id)
                       FROM goal_task_links l
                       JOIN pipeline_jobs p ON p.job_id = l.task_id AND p.tenant_id = l.tenant_id
                       WHERE l.milestone_id = $1::uuid AND l.tenant_id = $2::uuid
                         AND l.task_type = 'pipeline_job' AND l.status = 'failed'
                         AND COALESCE(p.completed_at, p.updated_at, p.created_at)
                             >= NOW() - INTERVAL '24 hours'""",
                    milestone_id, tenant_id,
                ) or 0)
                if failures >= _MILESTONE_FAILURE_MAX:
                    stop_reason = "milestone_failure_limit"
                    review_note = (f"자동 재작업 중단 — 최근 24시간 실패 작업 "
                                   f"{failures}/{_MILESTONE_FAILURE_MAX}건, 사람 확인 필요")
            if stop_reason:
                if stop_reason == "milestone_failure_limit":
                    lineage = await lineage_root(conn, tenant_id, failed_task_id)
                    used = await count_lineage_executions(conn, tenant_id, milestone_id, lineage)
                    lineage_exhausted = used >= _MAX_RETRY
                    exhaustion_reasons = ["milestone_failure_limit"]
                    triage = None
                    if lineage_exhausted:
                        # 실패 총량은 유지하되 오래된 보고·이미 승계된 링크로 새 판단을 요청하지 않는다.
                        if row.get("milestone_status") not in ("completed", "cancelled"):
                            linked = await conn.fetchval(
                                """SELECT 1 FROM goal_task_links l
                                   JOIN pipeline_jobs p ON p.job_id = l.task_id AND p.tenant_id = l.tenant_id
                                   WHERE l.milestone_id = $1::uuid AND l.tenant_id = $2::uuid
                                     AND l.goal_id = $3::uuid AND l.task_id = $4
                                     AND l.task_type = 'pipeline_job' AND l.status = 'failed'
                                     AND COALESCE(l.link_state, 'active') = 'active'
                                     AND l.superseded_by IS NULL
                                   LIMIT 1 FOR SHARE OF l""",
                                milestone_id, tenant_id, goal_id, failed_task_id,
                            )
                            successor = await find_valid_successor(
                                conn, tenant_id, milestone_id, failed_task_id,
                            ) if linked else None
                            if not linked or successor:
                                return {
                                    "created": False, "why": stop_reason, "failures": failures,
                                    "triage_skipped": "successor_exists" if successor else "inactive_failure_link",
                                    "successor": successor["job_id"] if successor else None,
                                }
                        exhaustion_reasons.append("retry_exhausted")
                        review_note = (
                            f"자동 재작업 중단 — 최근 24시간 실패 작업 "
                            f"{failures}/{_MILESTONE_FAILURE_MAX}건 · "
                            f"재작업 실제 실행 {used}/{_MAX_RETRY} 소진, 사람 확인 필요"
                        )
                        triage = await record_exhaustion_request(
                            conn, tenant_id=tenant_id, goal_id=goal_id,
                            milestone_id=milestone_id, lineage=lineage,
                            milestone_status=row.get("milestone_status"),
                            executions=used,
                        )
                    if review_note not in note and row.get("milestone_status") not in ("completed", "cancelled"):
                        await conn.execute(
                            "UPDATE milestones SET dispatch_note = $2, updated_at = NOW() "
                            "WHERE id = $1::uuid AND tenant_id = $3::uuid",
                            milestone_id, f"{note}\n{review_note}".strip(), tenant_id,
                        )
                    if lineage_exhausted:
                        await _retry_event(
                            conn, tenant_id, failed_task_id, "skipped",
                            {
                                "reason": "milestone_failure_limit",
                                "failures": failures,
                                "lineage": lineage,
                                "executions": used,
                                "exhaustion_reasons": exhaustion_reasons,
                            },
                        )
                    result = {
                        "created": False,
                        "why": stop_reason,
                        "failures": failures,
                        "milestone_failure_limit": _MILESTONE_FAILURE_MAX,
                        "milestone_failure_exhausted": True,
                        "lineage": lineage,
                        "executions": used,
                        "lineage_retry_limit": _MAX_RETRY,
                        "lineage_retry_exhausted": lineage_exhausted,
                        "exhaustion_reasons": exhaustion_reasons,
                    }
                    if triage is not None:
                        result["triage_request"] = triage
                    return result
                if review_note not in note:
                    await conn.execute(
                        "UPDATE milestones SET dispatch_note = $2, updated_at = NOW() "
                        "WHERE id = $1::uuid AND tenant_id = $3::uuid",
                        milestone_id, f"{note}\n{review_note}".strip(), tenant_id,
                    )
                return {"created": False, "why": stop_reason, "failures": failures}
            evidence = _evidence(row["evidence"])
            candidates = evidence.get("retry_candidates", [])
            now = datetime.now(UTC)
            if await _refresh_candidates(conn, candidates, tenant_id, now):
                await conn.execute(
                    "UPDATE milestones SET evidence = $2::jsonb, updated_at = NOW() "
                    "WHERE id = $1::uuid AND tenant_id = $3::uuid",
                    milestone_id, json.dumps(evidence), tenant_id,
                )
            # 이미 돌고 있거나 끝난 승계가 있으면 새 후보를 만들지 않는다. 실패 링크가 아직
            # 승계 처리 전이어도 같은 일을 또 제출하면 실행 한도만 낭비한다.
            successor = await find_valid_successor(conn, tenant_id, milestone_id, failed_task_id)
            if successor:
                await _retry_event(conn, tenant_id, failed_task_id, "skipped", {"reason": "successor_exists", **successor})
                return {"created": False, "why": f"successor_{successor['kind']}",
                        "successor": successor["job_id"]}
            matching = [item for item in candidates
                        if str(item.get("failed_task_id")) == failed_task_id]
            if any(item.get("card_id") and not item.get("failed") for item in matching):
                await _retry_event(conn, tenant_id, failed_task_id, "skipped",
                                   {"reason": "already_proposed"})
                return {"created": False, "why": "already_proposed",
                        "candidate_alive": True}
            if any(not item.get("failed") for item in matching):
                await _retry_event(conn, tenant_id, failed_task_id, "skipped",
                                   {"reason": "already_proposed"})
                return {"created": False, "why": "already_proposed",
                        "candidate_alive": False}
            lineage = await lineage_root(conn, tenant_id, failed_task_id)
            used = await count_lineage_executions(conn, tenant_id, milestone_id, lineage)
            if used >= _MAX_RETRY:
                if row.get("milestone_status") not in ("completed", "cancelled"):
                    await conn.execute(
                        "UPDATE milestones SET dispatch_note = $2, updated_at = NOW() "
                        "WHERE id = $1::uuid AND tenant_id = $3::uuid "
                        "AND dispatch_note IS DISTINCT FROM $2",
                        milestone_id,
                        f"재작업 실제 실행 {used}/{_MAX_RETRY} 소진 — 사람이 확인해야 한다",
                        tenant_id,
                    )
                triage = await record_exhaustion_request(
                    conn, tenant_id=tenant_id, goal_id=goal_id, milestone_id=milestone_id,
                    lineage=lineage, milestone_status=row.get("milestone_status"), executions=used)
                await _retry_event(conn, tenant_id, failed_task_id, "skipped",
                                   {"reason": "retry_exhausted", "executions": used})
                return {
                    "created": False,
                    "why": "retry_exhausted",
                    "executions": used,
                    "lineage": lineage,
                    "triage_request": triage,
                    "failures": failures,
                    "milestone_failure_limit": _MILESTONE_FAILURE_MAX,
                    "milestone_failure_exhausted": False,
                    "lineage_retry_limit": _MAX_RETRY,
                    "lineage_retry_exhausted": True,
                    "exhaustion_reasons": ["retry_exhausted"],
                }
            failed = [item for item in matching if item.get("failed")]
            last_failed = max((datetime.fromisoformat(item["failed_at"])
                               for item in failed if item.get("failed_at")),
                              default=None)
            if len(failed) >= 3 or (last_failed and now - _aware(last_failed) < timedelta(minutes=10)):
                await _retry_event(conn, tenant_id, failed_task_id, "skipped",
                                   {"reason": "propose_backoff"})
                return {"created": False, "why": "propose_backoff"}
            session_id = row["milestone_owner"] or row["goal_owner"]
            if not session_id and row["owner_role_key"]:
                session_id = await conn.fetchval(
                    "SELECT id::text FROM chat_sessions WHERE role_key = $1 "
                    "AND tenant_id = $2::uuid ORDER BY created_at DESC LIMIT 1",
                    row["owner_role_key"], tenant_id,
                )
            if not session_id:
                return {"created": False, "why": "no_owner_session"}
            session_id = await conn.fetchval(
                "SELECT id::text FROM chat_sessions WHERE id = $1::uuid AND tenant_id = $2::uuid",
                str(session_id), tenant_id,
            )
            if not session_id:
                return {"created": False, "why": "no_owner_session"}
            original = await conn.fetchrow(
                "SELECT instruction FROM pipeline_jobs WHERE job_id = $1 AND tenant_id = $2::uuid",
                failed_task_id, tenant_id,
            )
            original_instruction = original["instruction"] if original else ""
            if not original_instruction or not original_instruction.strip():
                await _retry_event(conn, tenant_id, failed_task_id, "skipped",
                                   {"reason": "missing_original_instruction"})
                return {"created": False, "why": "missing_original_instruction"}
            candidates.append({
                "reservation_id": reservation_id, "at": datetime.now(UTC).isoformat(),
                "failed_task_id": failed_task_id, "retry_of_link": failed_task_id,
                "reason": reason, "card_id": None, "lineage": lineage,
            })
            evidence["retry_candidates"] = candidates
            await conn.execute(
                "UPDATE milestones SET evidence = $2::jsonb, updated_at = NOW() "
                "WHERE id = $1::uuid AND tenant_id = $3::uuid",
                milestone_id, json.dumps(evidence), tenant_id,
            )
            reserved = True

        from app.services.next_step_proposals import propose
        original_title = re.search(r"^TITLE:[ \t]*(.+)$", original_instruction, re.MULTILINE)
        step = {
            "title": f"[재작업 {failed_task_id}] {original_title.group(1) if original_title else '실패 작업 원범위 재시도'} — {reason}"[:200],
            "tool": "pipeline_runner_submit", "risk": "medium", "rollback": "커밋 revert",
            "detail": (
                f"실패한 job id: {failed_task_id}\n사유: {reason}\n"
                f"GOAL_ID: {goal_id}\nMILESTONE_ID: {milestone_id}\n"
                f"RETRY_OF_LINK: {failed_task_id}\n"
                "REMEDIATION_PURPOSE: failed_link_retry\n"
                "아래 원 지시서의 TASK_ID·허용 파일·검증 명령과 범위를 그대로 유지하세요.\n\n"
                + original_instruction
            ),
        }
        proposal = await propose(
            session_id=str(session_id), steps=[step],
            context="실패 링크 재작업 후보", tenant_id=tenant_id, preserve_detail=True,
        )
        cards = proposal.get("cards") or []
        auto = [item for item in proposal.get("auto") or [] if item.get("queued")]
        card_id = cards[0]["id"] if cards else auto[0].get("queue_id") if auto else None
        card_kind = "approval" if cards else "auto_queue" if auto else None
        await _retry_event(conn, tenant_id, failed_task_id, "created" if card_id else "skipped",
                           {"reason": reason if card_id else "proposal_not_queued",
                            "reservation_id": reservation_id, "card_id": card_id})
        queue_reused = bool(not cards and auto and auto[0].get("queue_reused"))
    except Exception as exc:  # noqa: BLE001 — blocked transition must continue
        logger.warning("goal_retry_candidate_failed milestone=%s error=%s",
                       milestone_id, str(exc)[:200])
        if not reserved:
            return {"created": False, "why": "proposal_failed"}
        card_id = None
        card_kind = None
        queue_reused = False

    try:
        async with conn.transaction():
            locked = await conn.fetchrow(
                "SELECT evidence FROM milestones WHERE id = $1::uuid "
                "AND tenant_id = $2::uuid FOR UPDATE",
                milestone_id, tenant_id,
            )
            if not locked:
                return {"created": False, "why": "milestone_not_found"}
            evidence = _evidence(locked["evidence"])
            for item in evidence.get("retry_candidates", []):
                if item.get("reservation_id") == reservation_id:
                    item["card_id"] = card_id
                    if card_id:
                        item["card_kind"] = card_kind
                        item["queue_reused"] = queue_reused
                        if any(other is not item and other.get("card_id") == card_id
                               for other in evidence.get("retry_candidates", [])):
                            item["duplicate_card"] = True
                    if not card_id:
                        item["failed"] = True
                        item["failed_at"] = datetime.now(UTC).isoformat()
                    break
            else:
                return {"created": False, "why": "reservation_missing"}
            await conn.execute(
                "UPDATE milestones SET evidence = $2::jsonb, updated_at = NOW() "
                "WHERE id = $1::uuid AND tenant_id = $3::uuid",
                milestone_id, json.dumps(evidence), tenant_id,
            )
            if card_id:
                from app.services.goal_manager import (
                    _FAILED_TASK_STATUSES,
                    _audited_goal_status_update,
                    active_link_predicate,
                    link_optional_columns,
                    superseded_link_predicate,
                )
                columns = await link_optional_columns(conn)
                unblocked = await _audited_goal_status_update(
                    conn, goal_id, "active",
                    f"""UPDATE goals g SET status = 'active', updated_at = NOW()
                       WHERE g.id = $1::uuid AND g.tenant_id = $2::uuid
                         AND g.status = 'blocked'
                         AND NOT EXISTS (
                           SELECT 1 FROM milestones m
                           WHERE m.goal_id = g.id AND m.tenant_id = g.tenant_id
                             AND m.status = 'blocked'
                             AND NOT EXISTS (
                               SELECT 1 FROM jsonb_array_elements(
                                 COALESCE(m.evidence->'retry_candidates', '[]'::jsonb)
                               ) AS candidate
                               WHERE candidate->>'card_id' IS NOT NULL
                                 AND COALESCE(candidate->>'failed', 'false') <> 'true'
                                 AND {_live_candidate_sql()}
                             )
                         )
                         AND NOT EXISTS (
                           SELECT 1 FROM goal_task_links l
                           JOIN milestones m ON m.id = l.milestone_id
                             AND m.goal_id = g.id AND m.tenant_id = g.tenant_id
                           WHERE l.goal_id = g.id AND l.tenant_id = g.tenant_id
                             AND l.task_type = 'pipeline_job'
                             AND l.status = ANY($3::text[])
                             {active_link_predicate(columns, 'l')}
                             {superseded_link_predicate(columns, 'l')}
                             AND NOT EXISTS (
                               SELECT 1 FROM jsonb_array_elements(
                                 COALESCE(m.evidence->'retry_candidates', '[]'::jsonb)
                               ) AS candidate
                               WHERE candidate->>'failed_task_id' = l.task_id
                                 AND candidate->>'card_id' IS NOT NULL
                                 AND COALESCE(candidate->>'failed', 'false') <> 'true'
                                 AND {_live_candidate_sql()}
                             )
                         )""",
                    goal_id, tenant_id, list(_FAILED_TASK_STATUSES),
                    source="failure_retry_unblock", actor="system:goal_failure_retry",
                )
                if unblocked == "UPDATE 1":
                    logger.info("goal_retry_goal_unblocked goal=%s milestone=%s",
                                goal_id, milestone_id)
        return {"created": bool(card_id), **(
            {"card_id": card_id} if card_id else {"why": "proposal_failed"}
        )}
    except Exception as exc:  # noqa: BLE001
        logger.warning("goal_retry_candidate_finalize_failed milestone=%s error=%s",
                       milestone_id, str(exc)[:200])
        try:
            async with conn.transaction():
                locked = await conn.fetchrow(
                    "SELECT evidence FROM milestones WHERE id = $1::uuid "
                    "AND tenant_id = $2::uuid FOR UPDATE",
                    milestone_id, tenant_id,
                )
                if locked:
                    evidence = _evidence(locked["evidence"])
                    for item in evidence.get("retry_candidates", []):
                        if item.get("reservation_id") == reservation_id and not item.get("card_id"):
                            item["failed"] = True
                            item["failed_at"] = datetime.now(UTC).isoformat()
                            await conn.execute(
                                "UPDATE milestones SET evidence = $2::jsonb, updated_at = NOW() "
                                "WHERE id = $1::uuid AND tenant_id = $3::uuid",
                                milestone_id, json.dumps(evidence), tenant_id,
                            )
                            break
        except Exception:  # stale reservation is recovered on next visit
            logger.exception("goal_retry_candidate_cleanup_failed milestone=%s", milestone_id)
        return {"created": False, "why": "proposal_failed"}


async def _has_release_evidence_column(conn) -> bool:
    """goal_task_links.release_deploy_run_id 존재 여부 (migration 170 이전 스키마 대비).

    캐시하지 않는다: 프로세스 기동 뒤 migration 이 적용돼도 재시작 없이 증거 경로가 켜져야 한다.
    goal_manager.link_optional_columns 에 넣으면 그쪽 preserve_certified 분기가 바뀌므로 따로 본다.
    """
    try:
        rows = await conn.fetch(
            "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
            "AND table_name = 'goal_task_links' AND column_name = 'release_deploy_run_id'"
        )
    except Exception as exc:  # noqa: BLE001 — 확인 실패 시 증거 컬럼 없는 스키마로 간주
        logger.debug("goal_release_column_probe_failed: %s", str(exc)[:200])
        return False
    return bool(rows)


def _completion_accept_reason(replacement) -> str | None:
    """후속 job 을 완료로 인정하는 근거(job_phase | release_evidence). 인정하지 않으면 None.

    release_evidence 는 링크가 완료 계열이고, 링크에 기록된 배포 run 이 인증(success/completed,
    이미지 digest 일치)을 통과했을 때만 인정한다. run id 가 남아 있어도 실패·롤백 run 이면 거절.
    """
    if normalize_job_state_for_project(
        replacement["status"], replacement["phase"], replacement["project"],
    ) == "completed":
        return "job_phase"
    link_status = str(replacement.get("link_status") or "").strip().lower()
    if link_status not in DONE_JOB_STATUSES or replacement.get("release_deploy_run_id") is None:
        return None
    deploy = {
        "status": replacement.get("deploy_status"),
        "phase": replacement.get("deploy_phase"),
        "image_digest": replacement.get("image_digest"),
        "standby_digest": replacement.get("standby_digest"),
    }
    return "release_evidence" if is_certified_deploy_row(deploy) else None


def parse_supersede_markers(instruction: str) -> list[tuple[str, str]]:
    """지시서 헤더에서 (실패 job id, marker 종류) 목록을 뽑는다.

    RETRY_OF_LINK 가 가리키는 id 는 카드 검증 경로가 우선하므로 헤더에서 중복 제외한다.
    SUPERSEDES 는 복수, AUTO_REWORK_OF 와 REWORK_OF 는 첫 토큰만. 괄호 주석 안의 id 는 버린다.
    """
    text = instruction or ""
    found: list[tuple[str, str]] = []
    retry = _RETRY_MARKER.search(text)
    if retry:
        found.append((retry.group(1), "retry_of_link"))
    for key, value in _HEADER_MARKER.findall(text):
        while True:
            stripped = _HEADER_PAREN.sub(" ", value)
            if stripped == value:
                break
            value = stripped
        ids = _RUNNER_JOB_ID.findall(value)
        if key in {"AUTO_REWORK_OF", "REWORK_OF"}:
            ids = ids[:1]
        marker = key.lower()
        for job_id in ids:
            if all(job_id != seen for seen, _ in found):
                found.append((job_id, marker))
    return found


async def mark_explicit_retry_supersession(conn, milestone_id: str) -> int:
    """Supersede a recorded failed link when its marked replacement succeeds."""
    from app.services.goal_manager import active_link_predicate, link_optional_columns

    columns = await link_optional_columns(conn)
    if "superseded_by" not in columns:
        return 0
    row = await conn.fetchrow(
        """SELECT m.evidence, m.goal_id, m.tenant_id::text AS tenant_id
           FROM milestones m JOIN goals g ON g.id = m.goal_id
             AND g.tenant_id = m.tenant_id WHERE m.id = $1::uuid""",
        milestone_id,
    )
    if not row:
        return 0
    evidence_select = evidence_join = ""
    if await _has_release_evidence_column(conn):
        evidence_select = (", l.release_deploy_run_id, d.status AS deploy_status, "
                           "d.phase AS deploy_phase, d.image_digest, d.standby_digest")
        evidence_join = "LEFT JOIN deploy_runs d ON d.id = l.release_deploy_run_id"
    replacements = await conn.fetch(
        f"""SELECT l.task_id, l.goal_id, l.milestone_id, l.status AS link_status,
                   p.tenant_id::text AS tenant_id, p.created_at,
                   p.instruction, p.status, p.phase, p.project{evidence_select}
            FROM goal_task_links l JOIN pipeline_jobs p ON p.job_id = l.task_id
            {evidence_join}
            WHERE l.milestone_id = $1::uuid AND l.task_type = 'pipeline_job'
              {active_link_predicate(columns, 'l')}""",
        milestone_id,
    )
    count = 0
    for replacement in replacements:
        markers = parse_supersede_markers(replacement["instruction"])
        if not markers:
            continue
        accept_reason = _completion_accept_reason(replacement)
        if accept_reason is None:
            # 진행 중인 후속은 완료 판정마다 다시 오므로 debug 로만 남긴다.
            # 링크는 완료인데 배포 run 이 인증되지 않은 경우만 이상 징후라 info 로 올린다.
            uncertified = (replacement.get("release_deploy_run_id") is not None
                           and str(replacement.get("link_status") or "").strip().lower()
                           in DONE_JOB_STATUSES)
            for failed_id, marker in markers:
                (logger.info if uncertified else logger.debug)(
                    "goal_retry_supersede_rejected milestone=%s failed=%s replacement=%s "
                    "reason=%s marker=%s", milestone_id, failed_id, replacement["task_id"],
                    "release_deploy_not_certified" if uncertified else "replacement_not_completed",
                    marker)
            continue
        for failed_id, marker in markers:
            if await _supersede_one(conn, milestone_id, row, columns, replacement,
                                    failed_id, marker, accept_reason):
                count += 1
        direct = {failed_id for failed_id, _ in markers}
        for ancestor_id, marker in await _rework_ancestors(conn, row["tenant_id"], markers):
            if ancestor_id in direct or ancestor_id == replacement["task_id"]:
                continue
            if await _supersede_one(conn, milestone_id, row, columns, replacement,
                                    ancestor_id, marker, accept_reason):
                count += 1
    return count


async def _rework_ancestors(conn, tenant_id: str, markers: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """재작업 사슬을 거슬러 올라가며 선행 실패 job 을 모은다 (marker 는 ``chain_<종류>``).

    재작업 1라운드가 다시 실패해 2라운드가 완료되면, 2라운드 지시는 1라운드만 가리킨다.
    1라운드 링크만 승계되고 원래 실패 job 링크는 failed 로 남아 마일스톤이 영구히 blocked 가 된다.
    같은 tenant 안에서 최대 _LINEAGE_MAX_HOPS 단계까지만 올라가고 순환은 끊는다.
    """
    seen = {failed_id for failed_id, _ in markers}
    frontier = [failed_id for failed_id, _ in markers]
    found: list[tuple[str, str]] = []
    for _ in range(_LINEAGE_MAX_HOPS):
        next_frontier: list[str] = []
        for job_id in frontier:
            row = await conn.fetchrow(
                "SELECT instruction FROM pipeline_jobs WHERE job_id = $1 AND tenant_id = $2::uuid",
                job_id, tenant_id,
            )
            if not row:
                continue
            for parent_id, marker in parse_supersede_markers(row["instruction"]):
                if parent_id in seen:
                    continue
                seen.add(parent_id)
                next_frontier.append(parent_id)
                found.append((parent_id, f"chain_{marker}"))
        if not next_frontier:
            break
        frontier = next_frontier
    return found


def _reject(milestone_id: str, failed_id: str, replacement_id, reason: str, marker: str) -> bool:
    logger.warning("goal_retry_supersede_rejected milestone=%s failed=%s replacement=%s reason=%s marker=%s",
                   milestone_id, failed_id, replacement_id, reason, marker)
    return False


async def _supersede_one(conn, milestone_id: str, row, columns: set, replacement,
                         failed_id: str, marker: str, accept_reason: str = "job_phase") -> bool:
    """완료된 후속 job 하나가 marker 로 가리킨 실패 링크 하나를 승계한다.

    retry_of_link 는 살아 있는 retry_candidate 카드와 카드 이후 생성을 요구한다.
    auto_rework_of/supersedes 헤더 경로는 카드를 요구하지 않는 대신 후속 job 이
    실패 job 보다 나중에 생성됐는지 확인한다. 범위·tenant·자기 자신 검증은 공통.
    """
    from app.services.goal_manager import active_link_predicate

    header = marker != "retry_of_link"
    reason = None
    if (str(replacement["goal_id"]) != str(row["goal_id"])
            or str(replacement["milestone_id"]) != milestone_id):
        reason = "link_scope_mismatch"
    elif str(replacement["tenant_id"]) != row["tenant_id"]:
        reason = "tenant_mismatch"
    elif failed_id == replacement["task_id"]:
        reason = "self_replacement"
    elif header:
        failed_job = await conn.fetchrow(
            "SELECT p.created_at FROM pipeline_jobs p "
            "WHERE p.job_id = $1 AND p.tenant_id = $2::uuid",
            failed_id, row["tenant_id"],
        )
        try:
            failed_at = failed_job["created_at"] if failed_job else None
            created_at = replacement["created_at"]
            if failed_at is None:
                reason = "failed_job_missing"
            else:
                if isinstance(failed_at, str):
                    failed_at = datetime.fromisoformat(failed_at)
                if isinstance(created_at, str):
                    created_at = datetime.fromisoformat(created_at)
                if _aware(created_at) <= _aware(failed_at):
                    reason = "created_before_failed"
        except (KeyError, TypeError, ValueError, AttributeError):
            reason = "invalid_job_time"
    if reason:
        return _reject(milestone_id, failed_id, replacement["task_id"], reason, marker)
    async with conn.transaction():
        locked = await conn.fetchrow(
            "SELECT evidence FROM milestones WHERE id = $1::uuid "
            "AND tenant_id = $2::uuid FOR UPDATE",
            milestone_id, row["tenant_id"],
        )
        evidence = _evidence(locked["evidence"]) if locked else {}
        if await _refresh_candidates(
            conn, evidence.get("retry_candidates", []), row["tenant_id"], datetime.now(UTC),
        ):
            await conn.execute(
                "UPDATE milestones SET evidence = $2::jsonb, updated_at = NOW() "
                "WHERE id = $1::uuid AND tenant_id = $3::uuid",
                milestone_id, json.dumps(evidence), row["tenant_id"],
            )
        candidates = [item for item in evidence.get("retry_candidates", [])
                      if str(item.get("failed_task_id")) == failed_id
                      and item.get("card_id") and not item.get("failed")]
        candidate = max(candidates, key=lambda item: item.get("at") or "") if candidates else None
        if not header:
            if candidate is None:
                reason = "candidate_missing"
            else:
                try:
                    proposed_at = datetime.fromisoformat(candidate["at"])
                    created_at = replacement["created_at"]
                    if isinstance(created_at, str):
                        created_at = datetime.fromisoformat(created_at)
                    if _aware(created_at) <= _aware(proposed_at):
                        reason = "created_before_candidate"
                except (KeyError, TypeError, ValueError):
                    reason = "invalid_candidate_time"
        if reason:
            return _reject(milestone_id, failed_id, replacement["task_id"], reason, marker)
        superseded_at = ", superseded_at = NOW()" if "superseded_at" in columns else ""
        result = await conn.execute(
            f"""UPDATE goal_task_links l SET superseded_by = $4{superseded_at}
                WHERE l.milestone_id = $1::uuid AND l.goal_id = $2::uuid
                  AND l.tenant_id = $3::uuid AND l.task_type = 'pipeline_job'
                  AND l.task_id = $5 AND l.status = 'failed'
                  AND l.superseded_by IS NULL
                  {active_link_predicate(columns, 'l')}""",
            milestone_id, row["goal_id"], row["tenant_id"],
            replacement["task_id"], failed_id,
        )
        if result != "UPDATE 1":
            return False
        if candidate is not None:
            candidate["superseded_by_task_id"] = replacement["task_id"]
            candidate["superseded_accept_reason"] = accept_reason
            await conn.execute(
                "UPDATE milestones SET evidence = $2::jsonb, updated_at = NOW() "
                "WHERE id = $1::uuid AND tenant_id = $3::uuid",
                milestone_id, json.dumps(evidence), row["tenant_id"],
            )
        else:
            logger.info("goal_header_supersede_without_candidate milestone=%s failed=%s replacement=%s",
                        milestone_id, failed_id, replacement["task_id"])
        logger.info("goal_retry_link_superseded milestone=%s failed=%s replacement=%s marker=%s "
                    "accept_reason=%s", milestone_id, failed_id, replacement["task_id"], marker,
                    accept_reason)
    return True
