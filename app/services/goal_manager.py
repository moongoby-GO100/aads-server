"""Goal Control Loop — GoalStateMachine.

goals/milestones/goal_task_links 테이블을 조작하여
목표→마일스톤→작업→완료판정→다음단계 자동개시를 구현한다.
"""
from __future__ import annotations

from app.services.goal_status_provenance import set_goal_status_provenance

import json
import logging
import time
import uuid
from typing import Any, Optional

from app.services.goal_binding import (
    BIND_SOURCE_EXPLICIT_API,
    DONE_JOB_STATUSES,
    FAILED_JOB_STATUSES,
    LINK_STATE_ACTIVE,
    normalize_job_state as normalize_job_state,  # compatibility re-export
    normalize_job_state_for_project,
    release_gate_withheld,
)
from app.services.goal_failure_retry import (
    archive_exhaustion_note,
    cascade_exemption_reason,
    ensure_retry_candidate,
    mark_explicit_retry_supersession,
)
from app.services.goal_grant_suspension import sync_goal_grants
from app.services.goal_progress import goal_progress_ratio

logger = logging.getLogger(__name__)

# 정규화 어휘의 단일 출처는 goal_binding 이다. 아래 이름은 기존 호출부/테스트 호환 별칭.
_DONE_TASK_STATUSES = set(DONE_JOB_STATUSES)
_FAILED_TASK_STATUSES = set(FAILED_JOB_STATUSES)

# migration 166 이전 이미지(블루/그린 과도기)에서도 죽지 않도록 선택 컬럼을 1회만 확인한다.
_LINK_OPTIONAL_COLUMNS = (
    "work_item_ids", "work_items_synced_status",
    "bind_source", "bound_by", "link_state", "detach_reason",
    "superseded_by", "superseded_at", "last_job_status", "reconciled_at", "updated_at",
    "milestone_linked_at",
)
_link_columns_cache: Optional[set] = None

# goals.status 에 쓸 수 있는 값. 읽는 쪽(for-session 패널·goal_dispatch 후보 등)이 전부 처리하는 6개만 둔다.
# paused 를 빼는 이유: 2026-09-30 NTV2 목표가 status='paused'(paused_at NULL)로 직접 바뀌어 패널·착수가 통째로 멈췄다.
# 일시중지는 status 가 아니라 POST /api/v1/goals/{goal_id}/pause (paused_at) 경로다.
_ALLOWED_GOAL_STATUS = frozenset({"draft", "active", "blocked", "completed", "cancelled", "archived"})


_reject_col_warned = False


def is_verify_only_passed(status: Optional[str], phase: Optional[str]) -> bool:
    """러너가 VERIFY_ONLY 검증을 통과시켜 종결한 job(done/verify_only_passed)인지."""
    return (status or "").strip().lower() == "done" and (phase or "").strip().lower() == "verify_only_passed"


def _warn_reject_col_missing() -> None:
    global _reject_col_warned
    if not _reject_col_warned:
        _reject_col_warned = True
        logger.warning(
            "milestones.review_rejected_at 열 없음 — 반려 후 재신고 게이트 없이 기존 동작으로 폴백 "
            "(migrations/20261104_milestone_review_rejected_at.sql 미적용)"
        )


async def link_optional_columns(conn) -> set:
    """goal_task_links 에 실제로 존재하는 선택 컬럼 집합 (프로세스 수명 동안 캐시)."""
    global _link_columns_cache
    if _link_columns_cache is None:
        try:
            rows = await conn.fetch(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'goal_task_links'
                """
            )
            present = {r["column_name"] for r in rows}
            _link_columns_cache = {c for c in _LINK_OPTIONAL_COLUMNS if c in present}
        except Exception as exc:  # noqa: BLE001 — 확인 실패 시 레거시 스키마로 간주
            logger.debug("goal_link_column_probe_failed: %s", str(exc)[:200])
            return set()
    return _link_columns_cache


def active_link_predicate(columns: set, alias: str = "") -> str:
    """migration 166 적용 후에만 detached/orphan 링크를 제외하는 WHERE 절 조각."""
    prefix = f"{alias}." if alias else ""
    if "link_state" not in columns:
        return ""
    return f" AND COALESCE({prefix}link_state, '{LINK_STATE_ACTIVE}') = '{LINK_STATE_ACTIVE}'"


def superseded_link_predicate(columns: set, alias: str = "") -> str:
    """재시도로 승계된 실패 링크를 완료 판정에서 제외하는 WHERE 절 조각."""
    prefix = f"{alias}." if alias else ""
    if "superseded_by" not in columns:
        return ""
    return f" AND {prefix}superseded_by IS NULL"


def stale_block_recovery_status(
    *,
    milestone_status: str,
    goal_status: str,
    is_next_open: bool,
    has_failed_links: bool,
) -> Optional[str]:
    """Return the safe state for a milestone whose blocking evidence disappeared.

    A detached/orphaned link must no longer keep a milestone blocked.  Recovery
    never completes work: the next open milestone becomes ``in_progress`` and a
    later milestone becomes ``pending``.  Paused/terminal goals and milestones
    that still have an effective failed link are intentionally left unchanged.
    """
    if milestone_status != "blocked" or has_failed_links:
        return None
    if goal_status in {"paused", "completed", "cancelled"}:
        return None
    return "in_progress" if is_next_open else "pending"


def goal_advance_gate(
    *,
    milestone_count: int,
    parent_goal_id: Optional[str],
    parent_status: Optional[str],
) -> Optional[str]:
    """Return why a goal must not be advanced yet, or ``None`` to proceed.

    Two gates, both observed in production on 2026-09-09:

    ``no_milestones``
        "오비스 자율 오케스트레이션 완성" was auto-activated with zero milestones.
        Every sweep re-entered :meth:`advance_goal`, found nothing to do and still
        wrote a ``goal_advance`` trace — an endless trace loop with no progress.
        A goal with no milestones has nothing to advance, so it is skipped
        silently instead of being traced on every cycle.

    ``parent_incomplete``
        A follow-up goal must not start its own timeline while its parent goal is
        still open.  Skipping is *not* a state change: the goal keeps whatever
        status and progress it already earned.
    """
    if milestone_count <= 0:
        return "no_milestones"
    if parent_goal_id and parent_status not in (None, "completed", "cancelled"):
        return "parent_incomplete"
    return None


# 목표 진행이 기존 구현 보존 정책을 지키는지 스스로 감사하기 위한 기본 intent
_GOAL_POLICY_INTENT = "goal_control"


def _trace_started_at() -> Optional[float]:
    try:
        return time.monotonic()
    except Exception:  # noqa: BLE001 — 계측은 업무 흐름을 방해하지 않는다
        return None


def _invalid_status_message(goal_id: str, status: Any) -> str:
    allowed = ", ".join(sorted(_ALLOWED_GOAL_STATUS))
    message = f"허용되지 않는 goals.status 값: {status!r}. 허용 값: {allowed}."
    if status == "paused":
        message += (
            " 일시중지는 status 가 아니라 POST /api/v1/goals/"
            f"{goal_id}/pause (paused_at) 경로를 쓰라. 해제는 DELETE 같은 경로."
        )
    return message


def _audit_actor(actor: Optional[str]) -> Optional[str]:
    """채팅 세션 컨텍스트가 있으면 그것을, 없으면 호출자가 넘긴 값을 쓴다. 모르면 None."""
    try:
        from app.services.tool_executor import current_chat_session_id

        session_id = str(current_chat_session_id.get("") or "").strip()
    except Exception:  # noqa: BLE001 — 감사 주체 조회 실패가 상태 변경을 막으면 안 된다
        session_id = ""
    if session_id:
        return f"chat_session:{session_id}"
    return actor or None


async def _record_goal_status_audit(
    conn, goal_id: str, old_status: Optional[str], new_status: str, *,
    actor: Optional[str], tenant_id: Optional[str], source: str, note: Optional[str] = None,
) -> None:
    """goal_status_audit 1행. 실패해도(마이그레이션 미적용 서버 등) 상태 변경은 유지한다.

    savepoint 로 감싸서 INSERT 실패가 바깥 트랜잭션(UPDATE)을 abort 시키지 않게 한다.
    """
    try:
        async with conn.transaction():
            await conn.execute(
                "INSERT INTO goal_status_audit "
                "(goal_id, old_status, new_status, actor, source, tenant_id, note) "
                "VALUES ($1::uuid, $2, $3, $4, $5, $6::uuid, $7)",
                goal_id, old_status, new_status, _audit_actor(actor), source, tenant_id, note,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "goal_status_audit_failed goal_id=%s %s->%s: %s",
            goal_id, old_status, new_status, str(exc)[:200],
        )


def _rows_affected(result: Any) -> int:
    """asyncpg execute() 상태 문자열("UPDATE 1")에서 갱신 행수를 읽는다. 모르면 0."""
    try:
        return int(str(result or "").rsplit(" ", 1)[-1])
    except ValueError:
        return 0


async def _audited_goal_status_update(
    conn, goal_id: Any, new_status: str, sql: str, *args: Any,
    source: str, actor: str, note: Optional[str] = None,
) -> Any:
    """goals.status 를 쓰는 UPDATE 를 그대로 실행하고, 실제 전이가 있었을 때만 감사 1행을 남긴다.

    UPDATE 의 조건·결과는 호출부 SQL 그대로다. 같은 트랜잭션(바깥에 있으면 savepoint)에서
    행을 잠그고 old_status 를 읽으므로 기록된 직전 값이 실제 직전 값이 된다. 조건에 걸려
    0행이면, 또는 old == new 면 기록하지 않는다. 반환값은 conn.execute() 결과 그대로.
    """
    goal_id = str(goal_id)
    async with conn.transaction():
        await set_goal_status_provenance(conn, source, _audit_actor(actor))
        old = await conn.fetchrow(
            "SELECT status, tenant_id::text AS tenant_id FROM goals WHERE id = $1::uuid FOR UPDATE",
            goal_id,
        )
        result = await conn.execute(sql, *args)
        if old and _rows_affected(result) > 0 and old["status"] != new_status:
            await _record_goal_status_audit(
                conn, goal_id, old["status"], new_status,
                actor=actor, tenant_id=old["tenant_id"], source=source, note=note,
            )
            await sync_goal_grants(conn, goal_id, source=source)
    return result


class GoalStateMachine:

    async def _pool(self):
        from app.core.db_pool import get_pool
        return get_pool()

    async def _trace(
        self,
        run_type: str,
        *,
        input_summary: Any = "",
        output_summary: Any = "",
        project: Optional[str] = None,
        goal_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        error: Optional[str] = None,
        conn: Any = None,
        started_at: Optional[float] = None,
    ) -> None:
        """Goal Control Loop 진행 증거를 ohvis_harness_traces에 남긴다.

        추적 실패(테이블 없음/풀 미초기화 등)는 무시하며 목표 상태 전이 동작은
        절대 바뀌지 않는다. 호출부가 이미 커넥션을 점유 중이면 `conn`으로 넘겨
        중첩 acquire 없이 기록한다.
        """
        try:
            from app.services.ohvis_harness_trace import record_trace

            try:
                latency_ms = max(0, int((time.monotonic() - started_at) * 1000)) if started_at is not None else None
            except Exception:  # noqa: BLE001 — 계측 실패는 상태 전이를 막지 않는다
                latency_ms = None

            await record_trace(
                conn=conn,
                graph_run_id=f"goal:{goal_id}" if goal_id else f"goal:{run_type}",
                run_type=run_type,
                project=project,
                input_summary=input_summary,
                output_summary=output_summary,
                metadata={
                    **(metadata or {}),
                    "component": "goal_control_loop",
                    "action": run_type,
                    **({"goal_id": goal_id} if goal_id else {}),
                },
                error=error,
                latency_ms=latency_ms,
            )
        except Exception as exc:  # noqa: BLE001 — 추적은 비치명적
            logger.debug("goal_trace_skipped run_type=%s: %s", run_type, str(exc)[:200])

    async def _trace_policy(
        self,
        goal_id: str,
        project: str,
        title: str,
        *,
        stage: str = "create",
        conn: Any = None,
    ) -> None:
        """기존 구현 보존 정책 체크리스트를 증거로 남긴다 (비치명적).

        생성 시점뿐 아니라 **진행 중인 목표가 새 단계를 개시하는 시점**에도 남긴다.
        마이그레이션/시드로 만들어진 목표는 `create_goal`을 거치지 않으므로,
        개시 시점 기록이 없으면 진행 중 목표에는 자기감사 증거가 전혀 남지 않는다.
        """
        started_at = _trace_started_at()
        try:
            from app.services.task_policy_compiler import compile_task_policy

            policy = compile_task_policy(
                project=project,
                intent=_GOAL_POLICY_INTENT,
                goal_title=title,
            )
            await self._trace(
                "goal_policy",
                project=project,
                goal_id=goal_id,
                input_summary=policy.get("summary") or title,
                output_summary=(
                    f"stage={stage} "
                    f"risk_tier={policy.get('risk_tier')} "
                    f"approval_required={policy.get('approval_required')} "
                    f"checks={len(policy.get('checklist', []))}"
                ),
                metadata={"stage": stage, "policy": policy},
                conn=conn,
                started_at=started_at,
            )
        except Exception as exc:  # noqa: BLE001 — 정책 추적도 비치명적
            logger.debug("goal_policy_trace_skipped goal=%s: %s", goal_id, str(exc)[:200])

    async def create_goal(
        self,
        project: str,
        title: str,
        priority: str = "P2",
        success_criteria: Optional[str] = None,
        parent_goal_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        *,
        hierarchy_validated: bool = False,
    ) -> dict[str, Any]:
        # A boolean cannot attest to persisted hierarchy. All creation must use
        # goal_registration.register_goal, which validates and writes atomically.
        return {"error": "invalid_goal_hierarchy"}

    async def activate_goal(self, goal_id: str) -> dict[str, Any]:
        started_at = _trace_started_at()
        pool = await self._pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT project, title, status FROM goals WHERE id = $1::uuid", goal_id,
            )
            if not row:
                await self._trace(
                    "goal_activate",
                    goal_id=goal_id,
                    input_summary=f"activate goal {goal_id}",
                    output_summary="rejected",
                    error="goal_not_found",
                    started_at=started_at,
                    conn=conn,
                )
                return {"error": "goal_not_found"}
            if row["status"] not in ("draft", "paused"):
                rejection = f"cannot_activate_from_{row['status']}"
                await self._trace(
                    "goal_activate",
                    project=row["project"],
                    goal_id=goal_id,
                    input_summary=f"activate goal {goal_id}",
                    output_summary="rejected",
                    error=rejection,
                    started_at=started_at,
                    conn=conn,
                )
                return {"error": rejection}
            await _audited_goal_status_update(
                conn, goal_id, "active",
                "UPDATE goals SET status = 'active', updated_at = NOW() WHERE id = $1::uuid",
                goal_id,
                source="activate_goal", actor="system:goal_manager",
            )
            first_ms = await conn.fetchrow(
                """SELECT id FROM milestones
                   WHERE goal_id = $1::uuid AND status = 'pending'
                   ORDER BY sequence_order LIMIT 1""",
                goal_id,
            )
            if first_ms:
                await conn.execute(
                    "UPDATE milestones SET status = 'in_progress', started_at = NOW(), updated_at = NOW() WHERE id = $1",
                    first_ms["id"],
                )
        logger.info("goal_activated: %s", goal_id)
        await self._trace(
            "goal_activate",
            project=row["project"],
            goal_id=goal_id,
            input_summary=f"activate goal {goal_id}",
            output_summary="status=active"
            + (f" first_milestone={first_ms['id']}" if first_ms else " first_milestone=none"),
            started_at=started_at,
        )
        # 진행 개시 시점의 보존정책 자기감사 증거 (시드/마이그레이션 생성 목표 포함)
        await self._trace_policy(goal_id, row["project"], row["title"], stage="activate")
        return {"goal_id": goal_id, "status": "active"}

    async def add_milestone(
        self,
        goal_id: str,
        title: str,
        sequence: int,
        completion_criteria: Optional[str] = None,
        auto_advance: bool = True,
        owner_session_id: Optional[str] = None,
        owner_role_key: Optional[str] = None,
        tenant_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> dict[str, Any]:
        started_at = _trace_started_at()
        pool = await self._pool()
        if idempotency_key is not None:
            from app.services.milestone_idempotency import create_milestone
            result = await create_milestone(
                pool, tenant_id=tenant_id, goal_id=goal_id, key=idempotency_key,
                payload={"title": title, "sequence": sequence,
                         "completion_criteria": completion_criteria, "auto_advance": auto_advance,
                         "owner_session_id": owner_session_id, "owner_role_key": owner_role_key},
            )
            ms_id = result["milestone_id"]
        else:
            ms_id = str(uuid.uuid4())
            async with pool.acquire() as conn, conn.transaction():
                if tenant_id is not None:
                    from app.services.milestone_idempotency import require_goal
                    await require_goal(conn, goal_id, tenant_id)
                inserted = await conn.execute(
                    """
                    INSERT INTO milestones (id, goal_id, title, sequence_order, completion_criteria, auto_advance, status,
                                            owner_session_id, owner_role_key, tenant_id)
                    SELECT $1::uuid, $2::uuid, $3, $4, $5, $6, 'pending', $7::uuid, $8, tenant_id FROM goals WHERE id = $2::uuid
                    """,
                    ms_id, goal_id, title, sequence,
                    completion_criteria, auto_advance,
                    owner_session_id, owner_role_key,
                )
                if inserted == "INSERT 0 0":
                    from app.services.milestone_idempotency import MilestoneGoalNotFound
                    raise MilestoneGoalNotFound()
        from app.services.session_mission import is_mission_flag_on, ensure_mission
        if await is_mission_flag_on('mission_charter', owner_session_id) and owner_session_id:
            async with pool.acquire() as mission_conn:
                await ensure_mission(mission_conn, owner_session_id)
        await self._trace(
            "milestone_add",
            goal_id=goal_id,
            input_summary=f"#{sequence} {title}",
            output_summary=f"milestone_id={ms_id} status=pending",
            metadata={
                "milestone_id": ms_id,
                "sequence": sequence,
                "auto_advance": auto_advance,
                "has_completion_criteria": bool(completion_criteria),
                "owner_session_id": owner_session_id,
                "owner_role_key": owner_role_key,
            },
            started_at=started_at,
        )
        if idempotency_key is not None:
            return result
        return {
            "milestone_id": ms_id, "status": "pending",
            "owner_session_id": owner_session_id, "owner_role_key": owner_role_key,
        }

    async def link_task(
        self,
        goal_id: str,
        milestone_id: Optional[str],
        task_type: str,
        task_id: str,
    ) -> dict[str, Any]:
        """작업 연결 공개 계약을 유지하는 하위호환 래퍼."""
        return await self._link_task_with_context(
            goal_id=goal_id,
            milestone_id=milestone_id,
            task_type=task_type,
            task_id=task_id,
        )

    async def _link_task_with_context(
        self,
        goal_id: str,
        milestone_id: Optional[str],
        task_type: str,
        task_id: str,
        bind_source: Optional[str] = None,
        bound_by: Optional[str] = None,
    ) -> dict[str, Any]:
        """작업을 목표(및 마일스톤)에 연결한다.

        `bind_source`/`bound_by` 는 이 연결이 **왜** 생겼는지에 대한 출처 기록이다
        (migration 166 이후에만 저장). 기본값은 명시적 API 호출로 본다 — 이 메서드는
        호출자가 goal_id 를 명시했을 때만 도달하기 때문이다.
        """
        started_at = _trace_started_at()
        pool = await self._pool()
        link_id = str(uuid.uuid4())
        async with pool.acquire() as conn:
            if milestone_id is None:
                milestone_row = await conn.fetchrow(
                    """
                    SELECT id FROM milestones
                    WHERE goal_id = $1::uuid AND status IN ('in_progress', 'pending')
                    ORDER BY CASE status WHEN 'in_progress' THEN 0 ELSE 1 END,
                             sequence_order
                    LIMIT 1
                    """,
                    goal_id,
                )
                milestone_id = str(milestone_row["id"]) if milestone_row else None

            current_status = "pending"
            if task_type == "pipeline_job":
                job = await conn.fetchrow(
                    "SELECT status, phase, project FROM pipeline_jobs WHERE job_id = $1",
                    task_id,
                )
                if job:
                    current_status = self._normalize_task_status_with_phase(
                        job["status"], job["phase"], self._row_project(job),
                    )

            columns = await link_optional_columns(conn)
            await conn.execute(
                """
                INSERT INTO goal_task_links (id, goal_id, milestone_id, task_type, task_id)
                VALUES ($1::uuid, $2::uuid, $3::uuid, $4, $5)
                ON CONFLICT (goal_id, task_type, task_id) WHERE (goal_id IS NOT NULL)
                DO UPDATE SET milestone_id = COALESCE(EXCLUDED.milestone_id, goal_task_links.milestone_id)
                """,
                link_id, goal_id,
                milestone_id,
                task_type, task_id,
            )
            # 출처/생명주기 컬럼은 존재할 때만 갱신한다 (migration 166 미적용 이미지 호환).
            set_parts = ["status = $4"]
            extra_params: list[Any] = []
            if "bind_source" in columns:
                extra_params.append(bind_source or BIND_SOURCE_EXPLICIT_API)
                set_parts.append(f"bind_source = ${3 + len(extra_params) + 1}")
            if "bound_by" in columns:
                extra_params.append(bound_by)
                set_parts.append(f"bound_by = COALESCE(${3 + len(extra_params) + 1}, goal_task_links.bound_by)")
            if "link_state" in columns:
                # 명시적으로 다시 연결하면 이전 detach 결정을 되돌린다.
                set_parts.append(f"link_state = '{LINK_STATE_ACTIVE}'")
                set_parts.append("detach_reason = NULL")
            if "last_job_status" in columns:
                set_parts.append("last_job_status = $4")
            if "updated_at" in columns:
                set_parts.append("updated_at = NOW()")
            preserve_certified = ""
            if release_gate_withheld(
                job["status"] if task_type == "pipeline_job" and job else None,
                job["phase"] if task_type == "pipeline_job" and job else None,
                self._row_project(job) if task_type == "pipeline_job" and job else None,
            ):
                if "release_deploy_run_id" in columns:
                    preserve_certified = " AND release_deploy_run_id IS NULL"
                else:
                    preserve_certified = " AND status IS DISTINCT FROM 'completed'"
            await conn.execute(
                f"""
                UPDATE goal_task_links
                SET {', '.join(set_parts)}
                WHERE goal_id = $1::uuid AND task_type = $2 AND task_id = $3
                  {preserve_certified}
                """,
                goal_id, task_type, task_id, current_status, *extra_params,
            )
        if milestone_id:
            await self.check_milestone_completion(milestone_id)
        await self._trace(
            "goal_task_link",
            goal_id=goal_id,
            input_summary=f"{task_type}:{task_id}",
            output_summary=f"milestone_id={milestone_id} status={current_status}",
            metadata={
                "task_type": task_type,
                "task_id": task_id,
                "milestone_id": milestone_id,
                "link_id": link_id,
            },
            started_at=started_at,
        )
        return {"link_id": link_id, "milestone_id": milestone_id, "status": current_status}

    async def update_task_status(self, task_type: str, task_id: str, status: str) -> dict[str, Any]:
        """작업 상태 갱신 공개 계약을 유지하는 하위호환 래퍼."""
        return await self.update_task_status_with_phase(task_type, task_id, status)

    async def update_task_status_with_phase(
        self, task_type: str, task_id: str, status: str, phase: Optional[str] = None,
        project: Optional[str] = None, tenant_id: Optional[str] = None,
    ) -> dict[str, Any]:
        started_at = _trace_started_at()
        pool = await self._pool()
        async with pool.acquire() as conn:
            resolved_project = project
            if resolved_project is None and task_type == "pipeline_job":
                try:
                    resolved_project = await conn.fetchval(
                        "SELECT project FROM pipeline_jobs WHERE job_id = $1", task_id,
                    )
                except Exception as exc:  # noqa: BLE001 - 구 스키마/테스트 더블 호환
                    logger.warning(
                        "goal_task_project_lookup_failed task=%s: %s", task_id, str(exc)[:200],
                    )
            normalized = self._normalize_task_status_with_phase(
                status, phase, resolved_project,
            )
            columns = await link_optional_columns(conn)
            if task_type == "pipeline_job" and "work_item_ids" in columns:
                from app.services.goal_work_item_sync import sync_runner

                try:
                    async with conn.transaction():
                        await sync_runner(conn, task_id, status, phase, tenant_id)
                except Exception as exc:
                    logger.warning("work_item_sync_failed: %s", str(exc)[:200])
            status_sets = ["status = $3"]
            if "last_job_status" in columns:
                status_sets.append("last_job_status = $3")
            if "updated_at" in columns:
                status_sets.append("updated_at = NOW()")
            preserve_certified = ""
            if not is_verify_only_passed(status, phase) and release_gate_withheld(status, phase, resolved_project):
                if "release_deploy_run_id" in columns:
                    preserve_certified = " AND release_deploy_run_id IS NULL"
                else:
                    preserve_certified = " AND status IS DISTINCT FROM 'completed'"
            await conn.execute(
                f"""
                UPDATE goal_task_links SET {', '.join(status_sets)}
                WHERE task_type = $1 AND task_id = $2
                  AND ($4::uuid IS NULL OR EXISTS (
                      SELECT 1 FROM goals g
                      WHERE g.id = goal_task_links.goal_id AND g.tenant_id = $4::uuid
                  ))
                  {active_link_predicate(columns)}{preserve_certified}
                """,
                task_type, task_id, normalized, tenant_id,
            )
            links = await conn.fetch(
                f"""
                SELECT DISTINCT milestone_id, goal_id
                FROM goal_task_links
                WHERE task_type = $1 AND task_id = $2
                  AND ($3::uuid IS NULL OR EXISTS (
                      SELECT 1 FROM goals g
                      WHERE g.id = goal_task_links.goal_id AND g.tenant_id = $3::uuid
                  ))
                  {active_link_predicate(columns)}
                  {superseded_link_predicate(columns)}
                """,
                task_type, task_id, tenant_id,
            )
            results = []
            for link in links:
                if normalized == "failed" and link["milestone_id"]:
                    # 같은 지시를 다시 돌려 이미 성공했다면 이 실패는 마일스톤을 막지 않는다.
                    await self._mark_superseded_failures(conn, str(link["milestone_id"]))
                    if "superseded_by" in columns and await conn.fetchval(
                        """
                        SELECT superseded_by IS NOT NULL FROM goal_task_links
                        WHERE milestone_id = $1::uuid AND task_type = $2 AND task_id = $3
                          AND ($4::uuid IS NULL OR EXISTS (
                              SELECT 1 FROM goals g
                              WHERE g.id = goal_task_links.goal_id
                                AND g.tenant_id = $4::uuid
                          ))
                        """,
                        str(link["milestone_id"]), task_type, task_id, tenant_id,
                    ):
                        r = await self.check_milestone_completion(str(link["milestone_id"]))
                        results.append(r)
                        continue
                    await conn.execute(
                        """
                        UPDATE milestones
                        SET status = 'blocked', updated_at = NOW()
                        WHERE id = $1::uuid AND status IN ('pending', 'in_progress')
                          AND ($2::uuid IS NULL OR tenant_id = $2::uuid)
                        """,
                        str(link["milestone_id"]), tenant_id,
                    )
                    retry_candidate = await ensure_retry_candidate(
                        conn, milestone_id=str(link["milestone_id"]),
                        goal_id=str(link["goal_id"]) if link["goal_id"] else "",
                        failed_task_id=task_id, reason="linked_task_failed",
                    )
                    exempt = retry_candidate.get("why") if retry_candidate.get("why") in {
                        "goal_paused", "cancelled_before_start",
                    } else None
                    if link["goal_id"] and not exempt and not (
                        retry_candidate.get("created") or retry_candidate.get("candidate_alive")
                    ):
                        exempt = await cascade_exemption_reason(
                            conn, goal_id=str(link["goal_id"]), task_id=task_id,
                            status=status, phase=phase, tenant_id=tenant_id,
                        )
                        if exempt:
                            logger.info(
                                "goal_cascade_exempt goal=%s task=%s reason=%s",
                                link["goal_id"], task_id, exempt,
                            )
                    if link["goal_id"] and not exempt and not (
                        retry_candidate.get("created") or retry_candidate.get("candidate_alive")
                    ):
                        await _audited_goal_status_update(
                            conn, link["goal_id"], "blocked",
                            """
                            UPDATE goals
                            SET status = 'blocked', updated_at = NOW()
                            WHERE id = $1::uuid AND status IN ('draft', 'active')
                              AND ($2::uuid IS NULL OR tenant_id = $2::uuid)
                            """,
                            str(link["goal_id"]), tenant_id,
                            source="task_failure_cascade", actor="system:goal_manager",
                            note=f"원인 job_id={task_id} status={status} phase={phase}",
                        )
                    results.append({
                        "milestone_id": str(link["milestone_id"]),
                        "completed": False,
                        "status": "blocked",
                        "retry_candidate": retry_candidate,
                    })
                elif link["milestone_id"]:
                    r = await self.check_milestone_completion(str(link["milestone_id"]))
                    results.append(r)
                elif link["goal_id"]:
                    r = await self.advance_goal(str(link["goal_id"]))
                    results.append(r)
        await self._trace(
            "goal_task_status",
            goal_id=str(links[0]["goal_id"]) if links and links[0]["goal_id"] else None,
            input_summary=f"{task_type}:{task_id} status={status}",
            output_summary=f"normalized={normalized} links={len(results)}",
            metadata={"task_type": task_type, "task_id": task_id, "results": results},
            started_at=started_at,
        )
        return {"updated": len(results), "milestones_checked": results}

    async def check_milestone_completion(self, milestone_id: str) -> dict[str, Any]:
        pool = await self._pool()
        async with pool.acquire() as conn:
            columns = await link_optional_columns(conn)
            # 재시도로 대체된 과거 실패를 먼저 승계 처리한다 — 그래야 "이미 다시 돌려
            # 성공한" 실패가 마일스톤을 영구히 blocked 로 만들지 않는다.
            await self._mark_superseded_failures(conn, milestone_id)
            try:
                await mark_explicit_retry_supersession(conn, milestone_id)
            except Exception as exc:  # noqa: BLE001 — 기존 완료 판정을 중단하지 않는다
                logger.warning(
                    "goal_explicit_retry_supersession_failed milestone=%s error=%s",
                    milestone_id, str(exc)[:200],
                )
            links = await conn.fetch(
                f"""
                SELECT task_type, task_id, status, goal_id FROM goal_task_links
                WHERE milestone_id = $1::uuid
                  {active_link_predicate(columns)}
                  {superseded_link_predicate(columns)}
                """,
                milestone_id,
            )
            if not links:
                recovered_status = await self._recover_stale_milestone_block(
                    conn, milestone_id, has_failed_links=False,
                )
                return {
                    "milestone_id": milestone_id,
                    "completed": False,
                    "reason": "no_linked_tasks",
                    **(
                        {"status": recovered_status, "block_recovered": True}
                        if recovered_status
                        else {}
                    ),
                }

            all_done = all(
                link["status"] in _DONE_TASK_STATUSES for link in links
            )

            if not all_done:
                for link in links:
                    if link["status"] in _DONE_TASK_STATUSES:
                        continue
                    if link["status"] in _FAILED_TASK_STATUSES:
                        await conn.execute(
                            """
                            UPDATE milestones
                            SET status = 'blocked', updated_at = NOW()
                            WHERE id = $1::uuid AND status IN ('pending', 'in_progress')
                            """,
                            milestone_id,
                        )
                        retry_candidate = await ensure_retry_candidate(
                            conn, milestone_id=milestone_id,
                            goal_id=str(link["goal_id"] or ""),
                            failed_task_id=link["task_id"], reason="linked_task_failed",
                        )
                        return {
                            "milestone_id": milestone_id,
                            "completed": False,
                            "status": "blocked",
                            "reason": "linked_task_failed",
                            "retry_candidate": retry_candidate,
                        }
                    if link["task_type"] == "pipeline_job":
                        row = await conn.fetchrow(
                            "SELECT status, phase, project FROM pipeline_jobs WHERE job_id = $1",
                            link["task_id"],
                        )
                        normalized = (
                            self._normalize_task_status_with_phase(
                                row["status"], row["phase"], self._row_project(row),
                            )
                            if row else "pending"
                        )
                        if normalized == "completed":
                            await conn.execute(
                                "UPDATE goal_task_links SET status = 'completed' WHERE milestone_id = $1::uuid AND task_id = $2",
                                milestone_id, link["task_id"],
                            )
                        elif normalized == "failed":
                            await conn.execute(
                                "UPDATE goal_task_links SET status = 'failed' WHERE milestone_id = $1::uuid AND task_id = $2",
                                milestone_id, link["task_id"],
                            )
                            await conn.execute(
                                """
                                UPDATE milestones
                                SET status = 'blocked', updated_at = NOW()
                                WHERE id = $1::uuid AND status IN ('pending', 'in_progress')
                                """,
                                milestone_id,
                            )
                            retry_candidate = await ensure_retry_candidate(
                                conn, milestone_id=milestone_id,
                                goal_id=str(link["goal_id"] or ""),
                                failed_task_id=link["task_id"], reason="pipeline_job_failed",
                            )
                            return {
                                "milestone_id": milestone_id,
                                "completed": False,
                                "status": "blocked",
                                "reason": "pipeline_job_failed",
                                "retry_candidate": retry_candidate,
                            }
                        else:
                            all_done = False
                            break
                    else:
                        all_done = False
                        break
                else:
                    all_done = True

            if all_done:
                outcome = await self._complete_milestone_if_checklist_met(
                    conn, milestone_id,
                    linked_task_ids=[str(link["task_id"]) for link in links],
                )
                if outcome["result"] == "gated":
                    # 완료기준/수동 진행 게이트 — 'completed' 가 아니라 확인 대기. 완료는 confirm 경로로만.
                    logger.info(
                        "milestone_autocomplete_gated milestone=%s reason=%s",
                        milestone_id, outcome["reason"],
                    )
                    recovered_status = await self._recover_stale_milestone_block(
                        conn, milestone_id, has_failed_links=False,
                    )
                    return {
                        "milestone_id": milestone_id,
                        "completed": False,
                        "status": recovered_status or outcome["status"],
                        "reason": outcome["reason"],
                        **({"block_recovered": True} if recovered_status else {}),
                    }
                if outcome["result"] == "gated_after_reject":
                    recovered_status = await self._recover_stale_milestone_block(
                        conn, milestone_id, has_failed_links=False,
                    )
                    return {
                        "milestone_id": milestone_id,
                        "completed": False,
                        "status": recovered_status or outcome["status"],
                        "reason": "gated_after_reject",
                        **({"block_recovered": True} if recovered_status else {}),
                    }
                if outcome["result"] == "unmet":
                    gate = outcome["gate"]
                    logger.warning(
                        "goal_milestone_checklist_unmet milestone=%s unmet=%s",
                        milestone_id, [u["step"] for u in gate["unmet"]],
                    )
                    recovered_status = await self._recover_stale_milestone_block(
                        conn, milestone_id, has_failed_links=False,
                    )
                    return {
                        "milestone_id": milestone_id,
                        "completed": False,
                        "reason": "checklist_unmet",
                        "status": recovered_status or gate["status"],
                        **({"block_recovered": True} if recovered_status else {}),
                        "stale_completion": gate["status"] == "completed",
                        "checklist_unmet": gate["unmet"],
                    }
                if outcome["result"] in ("version_conflict", "missing"):
                    return {
                        "milestone_id": milestone_id,
                        "completed": False,
                        "reason": outcome["result"],
                    }
                if outcome["result"] == "already_completed":
                    return {
                        "milestone_id": milestone_id,
                        "completed": True,
                        "already_completed": True,
                    }
                # 실제로 이번 호출이 완료로 바꾼 경우에만 이후 단계(이력 이동·다음 마일스톤 진입)를 밟는다.
                try:
                    await archive_exhaustion_note(conn, milestone_id)
                except Exception as exc:  # noqa: BLE001 — 이력 이동 실패가 완료 판정을 막지 않는다
                    logger.warning("goal_retry_note_archive_failed milestone=%s error=%s",
                                   milestone_id, str(exc)[:200])
                ms = await conn.fetchrow(
                    "SELECT goal_id FROM milestones WHERE id = $1::uuid",
                    milestone_id,
                )
                if ms:
                    await self._advance_after_milestone(str(ms["goal_id"]), milestone_id)

            recovered_status = None
            if not all_done:
                recovered_status = await self._recover_stale_milestone_block(
                    conn,
                    milestone_id,
                    has_failed_links=any(
                        link["status"] in _FAILED_TASK_STATUSES for link in links
                    ),
                )

            return {
                "milestone_id": milestone_id,
                "completed": all_done,
                **(
                    {"status": recovered_status, "block_recovered": True}
                    if recovered_status
                    else {}
                ),
            }

    @staticmethod
    async def _complete_milestone_if_checklist_met(
        conn, milestone_id: str, linked_task_ids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """체크리스트 판정과 완료 쓰기를 마일스톤 행잠금 한 트랜잭션으로 묶는다.

        `update_checklist_item` 도 같은 행을 FOR UPDATE 로 잠그므로 판정과 쓰기 사이에
        항목이 되돌려질 수 없고, 잠금이 없는 환경이어도 version CAS 가 막는다.
        다음 단계 진입(`_advance_after_milestone`)은 새 conn 을 쓰므로 호출자가 커밋 뒤에 한다.
        result: completed(이번 호출이 완료로 바꿈) | already_completed | unmet | gated | gated_after_reject | version_conflict | missing

        gated: `auto_advance=false` 이거나 `completion_criteria` 가 비어 있지 않으면 연결 task 가 전부
        끝나도 자동 완료하지 않고 `review` 로 둔다(확인은 milestone_review.confirm 경로로만).
        pending/in_progress/blocked 일 때만 전환하고, 이미 review 등이면 쓰지 않는다(멱등).
        """
        from app.services.milestone_checklist import evaluate_checklist

        async with conn.transaction():
            row = await conn.fetchrow(
                """
                SELECT m.status, m.version, m.auto_advance, m.completion_criteria,
                       NULLIF(to_jsonb(m)->'completion_checklist', 'null'::jsonb) AS completion_checklist,
                       (to_jsonb(m) ? 'review_rejected_at') AS has_reject_col,
                       (to_jsonb(m)->>'review_rejected_at')::timestamptz AS review_rejected_at
                FROM milestones m WHERE m.id = $1::uuid FOR UPDATE
                """,
                milestone_id,
            )
            if not row:
                return {"result": "missing"}
            gate = {**evaluate_checklist(row["completion_checklist"]), "status": row["status"]}
            if gate["explicit"] and not gate["satisfied"]:
                return {"result": "unmet", "gate": gate}
            if row["status"] == "completed":
                return {"result": "already_completed"}
            criteria = str(row.get("completion_criteria") or "").strip()
            auto_advance = row.get("auto_advance")
            gate_reason = (
                "auto_advance_disabled" if auto_advance is False
                else "completion_criteria_gate" if criteria
                else None
            )
            status = row["status"]
            has_reject_col = row.get("has_reject_col")
            if has_reject_col is False:
                _warn_reject_col_missing()
            rejected_at = row.get("review_rejected_at") if has_reject_col else None
            if status in ("pending", "in_progress", "blocked") and rejected_at is not None:
                # 주도가 반려한 뒤에는 반려 이후 새로 연결된 작업이 있어야만 다시 올린다(자동 완료 포함).
                # 연결 task 가 그대로 전부 끝나 있다는 사실만으로는 반려가 풀리지 않는다.
                columns = await link_optional_columns(conn)
                linked_at = (
                    "COALESCE(milestone_linked_at, created_at)"
                    if "milestone_linked_at" in columns else "created_at"
                )
                has_new_link = await conn.fetchval(
                    f"""
                    SELECT EXISTS (
                        SELECT 1 FROM goal_task_links
                        WHERE milestone_id = $1::uuid AND {linked_at} > $2
                          {active_link_predicate(columns)}
                          {superseded_link_predicate(columns)}
                    )
                    """,
                    milestone_id, rejected_at,
                )
                if not has_new_link:
                    logger.info(
                        "milestone_review_gated_after_reject milestone=%s rejected_at=%s",
                        milestone_id, rejected_at,
                    )
                    return {"result": "gated_after_reject", "reason": "review_rejected",
                            "status": status}
            if gate_reason:
                if status in ("pending", "in_progress", "blocked"):
                    evidence = {
                        "summary": "연결 task 전부 완료 — 완료기준 확인 대기 (자동 완료 게이트)",
                        "source": "linked_tasks_all_done",
                        "linked_tasks_all_done": True,
                        "task_ids": list(linked_task_ids or []),
                    }
                    tag = await conn.execute(
                        f"""
                        UPDATE milestones SET status = 'review', reported_at = NOW(),
                               started_at = COALESCE(started_at, NOW()),
                               evidence = CASE WHEN jsonb_typeof(evidence) = 'object'
                                               THEN evidence ELSE '{{}}'::jsonb END || $3::jsonb,
                               review_asked_at = NULL, review_ask_count = 0,
                               {"review_rejected_at = NULL," if has_reject_col else ""}
                               updated_at = NOW(), version = version + 1
                        WHERE id = $1::uuid AND status IN ('pending', 'in_progress', 'blocked')
                          AND version = $2
                        """,
                        milestone_id, row["version"], json.dumps(evidence, ensure_ascii=False),
                    )
                    if tag != "UPDATE 1":
                        return {"result": "version_conflict"}
                    status = "review"
                return {"result": "gated", "reason": gate_reason, "status": status}
            tag = await conn.execute(
                """
                UPDATE milestones SET status = 'completed', completed_at = NOW(), updated_at = NOW(),
                       version = version + 1
                WHERE id = $1::uuid AND status != 'completed' AND version = $2
                """,
                milestone_id, row["version"],
            )
            if tag == "UPDATE 1":
                from app.services.goal_work_item_sync import sync_milestone

                try:
                    async with conn.transaction():
                        await sync_milestone(conn, milestone_id, "completed")
                except Exception as exc:
                    logger.warning("work_item_sync_failed: %s", str(exc)[:200])
        return {"result": "completed" if tag == "UPDATE 1" else "version_conflict"}

    async def _recover_stale_milestone_block(
        self,
        conn,
        milestone_id: str,
        *,
        has_failed_links: bool,
    ) -> Optional[str]:
        """Clear a stale blocked state without claiming that work completed."""
        row = await conn.fetchrow(
            """
            SELECT m.goal_id, m.status AS milestone_status, g.status AS goal_status,
                   NOT EXISTS (
                       SELECT 1 FROM milestones earlier
                       WHERE earlier.goal_id = m.goal_id
                         AND earlier.sequence_order < m.sequence_order
                         AND earlier.status NOT IN ('completed', 'cancelled', 'superseded', 'archived')
                   ) AS is_next_open
            FROM milestones m
            JOIN goals g ON g.id = m.goal_id
            WHERE m.id = $1::uuid
            """,
            milestone_id,
        )
        if not row:
            return None
        target_status = stale_block_recovery_status(
            milestone_status=row["milestone_status"],
            goal_status=row["goal_status"],
            is_next_open=bool(row["is_next_open"]),
            has_failed_links=has_failed_links,
        )
        if not target_status:
            return None

        await conn.execute(
            """
            UPDATE milestones
            SET status = $2,
                started_at = CASE WHEN $2 = 'in_progress' THEN COALESCE(started_at, NOW()) ELSE started_at END,
                updated_at = NOW()
            WHERE id = $1::uuid AND status = 'blocked'
            """,
            milestone_id,
            target_status,
        )
        await _audited_goal_status_update(
            conn, row["goal_id"], "active",
            """
            UPDATE goals g
            SET status = 'active', updated_at = NOW()
            WHERE g.id = $1::uuid
              AND g.status = 'blocked'
              AND NOT EXISTS (
                  SELECT 1 FROM milestones m
                  WHERE m.goal_id = g.id AND m.status = 'blocked'
              )
            """,
            row["goal_id"],
            source="milestone_unblock", actor="system:goal_manager",
        )
        logger.info(
            "goal_stale_block_recovered milestone=%s goal=%s status=%s",
            milestone_id,
            row["goal_id"],
            target_status,
        )
        return target_status

    async def advance_goal(self, goal_id: str) -> dict[str, Any]:
        """Advance one goal along the goal -> milestone -> task timeline."""
        started_at = _trace_started_at()
        pool = await self._pool()
        async with pool.acquire() as conn:
            goal = await conn.fetchrow(
                """
                SELECT g.id, g.project, g.title, g.status,
                       g.parent_goal_id::text AS parent_goal_id,
                       p.status               AS parent_status,
                       (SELECT COUNT(*) FROM milestones m WHERE m.goal_id = g.id) AS milestone_count
                FROM goals g
                LEFT JOIN goals p ON p.id = g.parent_goal_id
                WHERE g.id = $1::uuid
                """,
                goal_id,
            )
            if not goal:
                await self._trace(
                    "goal_advance",
                    goal_id=goal_id,
                    input_summary=f"advance goal {goal_id}",
                    conn=conn,
                    output_summary="skipped",
                    error="goal_not_found",
                    started_at=started_at,
                )
                return {"error": "goal_not_found"}
            if goal["status"] in ("completed", "blocked", "cancelled"):
                await self._trace(
                    "goal_advance",
                    project=goal["project"],
                    goal_id=goal_id,
                    input_summary=f"advance goal {goal_id}",
                    conn=conn,
                    output_summary=f"advanced=False status={goal['status']}",
                    started_at=started_at,
                )
                return {"goal_id": goal_id, "status": goal["status"], "advanced": False}

            # 진행 불가 사유가 확정적이면 상태를 바꾸지도, trace 를 남기지도 않는다.
            # (마일스톤 0개 목표가 매 사이클마다 goal_advance trace 를 찍던 루프 차단)
            blocked_reason = goal_advance_gate(
                milestone_count=int(goal["milestone_count"] or 0),
                parent_goal_id=goal["parent_goal_id"],
                parent_status=goal["parent_status"],
            )
            if blocked_reason:
                logger.debug(
                    "goal_advance_gated goal=%s reason=%s", goal_id, blocked_reason,
                )
                return {
                    "goal_id": goal_id,
                    "status": goal["status"],
                    "advanced": False,
                    "gated": blocked_reason,
                }

            # `review` 도 열린 것으로 본다. 담당이 신고했지만 아직 확인 전이면
            # 다음 마일스톤을 열면 안 된다 — 반려될 수 있다.
            current = await conn.fetchrow(
                """
                SELECT id FROM milestones
                WHERE goal_id = $1::uuid
                  AND status IN ('in_progress', 'review')
                ORDER BY sequence_order, COALESCE(variant, '')
                LIMIT 1
                """,
                goal_id,
            )
            if current:
                checked = await self.check_milestone_completion(str(current["id"]))
                await self._update_goal_progress(goal_id)
                await self._trace(
                    "goal_advance",
                    project=goal["project"],
                    goal_id=goal_id,
                    input_summary=f"advance goal {goal_id}",
                    conn=conn,
                    output_summary=(
                        f"advanced={bool(checked.get('completed'))} "
                        f"milestone={current['id']} state={checked.get('status') or 'in_progress'}"
                    ),
                    metadata={"current": checked},
                    started_at=started_at,
                )
                return {"goal_id": goal_id, "advanced": checked.get("completed", False), "current": checked}

            # A/B — 같은 `sequence_order` 의 변형을 **전부 함께** 착수한다.
            #
            # 2026-09-14 이전에는 `LIMIT 1` 이라 한 번에 하나만 열렸다.
            # 그러면 두 갈래를 나란히 돌릴 수가 없고, 하나만 끝내고 다음으로
            # 넘어가면 **비교할 대상이 없다.**
            #
            # 그 seq 는 모든 변형이 끝나야 완료다 — `_current_open` 이
            # 변형 전부를 보므로 하나라도 남아 있으면 다음으로 안 넘어간다.
            pending_rows = await conn.fetch(
                """
                SELECT id FROM milestones
                WHERE goal_id = $1::uuid AND status = 'pending'
                  AND sequence_order = (
                      SELECT MIN(sequence_order) FROM milestones
                      WHERE goal_id = $1::uuid AND status = 'pending'
                  )
                ORDER BY COALESCE(variant, '')
                """,
                goal_id,
            )
            pending = pending_rows[0] if pending_rows else None
            if pending:
                if goal["status"] == "draft":
                    await _audited_goal_status_update(
                        conn, goal_id, "active",
                        "UPDATE goals SET status = 'active', updated_at = NOW() WHERE id = $1::uuid",
                        goal_id,
                        source="milestone_advance_promote", actor="system:goal_manager",
                    )
                await conn.execute(
                    """
                    UPDATE milestones
                    SET status = 'in_progress', started_at = COALESCE(started_at, NOW()), updated_at = NOW()
                    WHERE id = ANY($1::uuid[])
                    """,
                    [str(r["id"]) for r in pending_rows],
                )
                await self._update_goal_progress(goal_id)
                await self._trace(
                    "goal_advance",
                    project=goal["project"],
                    goal_id=goal_id,
                    input_summary=f"advance goal {goal_id}",
                    conn=conn,
                    output_summary=f"advanced=True started_milestone={pending['id']}",
                    metadata={"started_milestone_id": str(pending["id"])},
                    started_at=started_at,
                )
                # 새 단계를 개시하는 진행 중 목표에도 보존정책 증거를 남긴다
                await self._trace_policy(
                    goal_id, goal["project"], goal["title"],
                    stage="advance", conn=conn,
                )
                return {
                    "goal_id": goal_id,
                    "advanced": True,
                    "started_milestone_id": str(pending["id"]),
                }

            await self._update_goal_progress(goal_id)
            status = await conn.fetchval("SELECT status FROM goals WHERE id = $1::uuid", goal_id)
            await self._trace(
                "goal_advance",
                project=goal["project"],
                goal_id=goal_id,
                input_summary=f"advance goal {goal_id}",
                output_summary=f"advanced={status == 'completed'} status={status} no_open_milestone",
                conn=conn,
                started_at=started_at,
            )
            return {"goal_id": goal_id, "status": status, "advanced": status == "completed"}

    async def advance_active_goals(
        self, project: Optional[str] = None, *, tenant_id: Optional[str] = None,
    ) -> dict[str, Any]:
        started_at = _trace_started_at()
        pool = await self._pool()
        async with pool.acquire() as conn:
            if project:
                rows = await conn.fetch(
                    "SELECT id, project FROM goals WHERE project = $1 "
                    "AND ($2::uuid IS NULL OR tenant_id = $2::uuid) "
                    "AND status IN ('draft', 'active') ORDER BY created_at",
                    project, tenant_id,
                )
            else:
                rows = await conn.fetch(
                    "SELECT id, project FROM goals WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid) "
                    "AND status IN ('draft', 'active') ORDER BY project, created_at",
                    tenant_id,
                )
        # 목표 하나의 실패(예: ck_goals_owner_required 위반)가 나머지 목표와
        # 이후 주기 단계를 막지 않도록 목표별로 격리한다.
        results: list[dict[str, Any]] = []
        for row in rows:
            goal_id = str(row["id"])
            try:
                results.append(await self.advance_goal(goal_id))
            except Exception as exc:
                error = str(exc)[:200]
                logger.warning(
                    "goal_advance_goal_failed goal_id=%s project=%s error=%s",
                    goal_id, row.get("project"), error,
                )
                results.append({"goal_id": goal_id, "advanced": False, "error": error})
        failed = sum(1 for item in results if item.get("error"))
        advanced = sum(1 for item in results if item.get("advanced"))
        # 게이트에 걸린 목표는 개별 trace 를 남기지 않는다. 대신 사이클당 한 줄인
        # 이 요약 trace 에 사유별 건수만 집계해 운영자가 원인을 볼 수 있게 한다.
        gated: dict[str, int] = {}
        for item in results:
            if item.get("gated"):
                gated[item["gated"]] = gated.get(item["gated"], 0) + 1
        await self._trace(
            "goals_advance_sweep",
            project=project,
            input_summary=f"advance_active_goals project={project or 'ALL'}",
            output_summary=(
                f"checked={len(results)} advanced={advanced} "
                f"gated={sum(gated.values())} failed={failed}"
            ),
            metadata={"checked": len(results), "advanced": advanced, "gated": gated, "failed": failed},
            started_at=started_at,
        )
        return {
            "checked": len(results), "advanced": advanced, "gated": gated,
            "failed": failed, "results": results,
        }

    async def _advance_after_milestone(self, goal_id: str, completed_milestone_id: str) -> None:
        pool = await self._pool()
        async with pool.acquire() as conn:
            completed_ms = await conn.fetchrow(
                "SELECT sequence_order FROM milestones WHERE id = $1::uuid",
                completed_milestone_id,
            )
            seq = completed_ms["sequence_order"] if completed_ms else -1

            next_ms = await conn.fetchrow(
                """SELECT id, auto_advance FROM milestones
                   WHERE goal_id = $1::uuid AND sequence_order > $2 AND status = 'pending'
                   ORDER BY sequence_order LIMIT 1""",
                goal_id, seq,
            )
            if next_ms and next_ms["auto_advance"]:
                advanced = await conn.fetchval(
                    """UPDATE milestones SET status = 'in_progress', started_at = NOW(),
                       updated_at = NOW() WHERE id = $1 AND status = 'pending'
                       RETURNING id""",
                    next_ms["id"],
                )
                if advanced:
                    logger.info("milestone_auto_advanced: %s → %s", completed_milestone_id, advanced)
                    # Draft persistence is secondary. Keep the existing transition committed
                    # even when a draft table, optional column, or session is unavailable.
                    try:
                        from app.services.directive_draft_service import save_milestone_draft

                        goal = await conn.fetchrow(
                            "SELECT id, tenant_id, project, priority, status FROM goals WHERE id=$1::uuid",
                            goal_id,
                        )
                        if goal and goal["status"] != "blocked":
                            milestone = await conn.fetchrow(
                                """SELECT id, title, description, completion_criteria
                                   FROM milestones WHERE id=$1::uuid""",
                                advanced,
                            )
                            if milestone:
                                async with conn.transaction():
                                    await save_milestone_draft(conn, goal=goal, milestone=milestone)
                    except Exception:
                        logger.exception("milestone_draft_save_failed: %s", advanced)

            await self._update_goal_progress(goal_id)

    @staticmethod
    async def _milestone_completion_stats(conn, goal_id: str) -> tuple[int, int]:
        stats = await conn.fetchrow(
            """
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE status = 'completed') AS completed
            FROM milestones
            WHERE goal_id = $1::uuid
              AND status NOT IN ('cancelled', 'superseded', 'archived')
            """,
            goal_id,
        )
        return (
            stats["total"] if stats else 0,
            stats["completed"] if stats else 0,
        )

    async def _update_goal_progress(self, goal_id: str) -> None:
        pool = await self._pool()
        async with pool.acquire() as conn:
            total, completed = await self._milestone_completion_stats(conn, goal_id)

            if total > 0 and total == completed:
                await _audited_goal_status_update(
                    conn, goal_id, "completed",
                    """UPDATE goals SET status = 'completed', progress = 1.0,
                       completed_at = NOW(), updated_at = NOW() WHERE id = $1::uuid AND status != 'completed'""",
                    goal_id,
                    source="all_milestones_complete", actor="system:goal_manager",
                )
                goal = await conn.fetchrow(
                    "SELECT project FROM goals WHERE id = $1::uuid", goal_id,
                )
                if goal:
                    next_goal = await conn.fetchrow(
                        """SELECT id FROM goals
                           WHERE project = $1 AND status = 'draft'
                           ORDER BY CASE priority WHEN 'P0' THEN 0 WHEN 'P1' THEN 1
                                                   WHEN 'P2' THEN 2 WHEN 'P3' THEN 3 ELSE 9 END,
                                    created_at ASC
                           LIMIT 1""",
                        goal["project"],
                    )
                    if next_goal:
                        await _audited_goal_status_update(
                            conn, next_goal["id"], "active",
                            "UPDATE goals SET status = 'active', updated_at = NOW() WHERE id = $1",
                            next_goal["id"],
                            source="auto_activate_next", actor="system:goal_manager",
                        )
                        logger.info("goal_auto_activated: %s (after %s completed)", next_goal["id"], goal_id)
            else:
                # 마일스톤이 완료에서 되돌아오면(반려·재개) 목표의 완료도 물러야
                # 한다. 물리지 않으면 status 는 'completed' 로 남는데,
                # `GET /goals/for-session/{sid}` 는 draft/active/blocked 만
                # 돌려주므로(app/routers/goals.py) 목표가 채팅 목표 패널에서
                # 통째로 사라진다. 2026-09-21 M11 반려 때 실제로 그렇게 됐다 —
                # goal 169e5328 이 completed_at 23:04:34 로 굳은 뒤 23:24:58 에
                # progress 만 0.94 로 내려가고 status 는 그대로였다.
                # 진행률 공식은 goal_progress_ratio 하나다(task 기반, task 가 없으면 마일스톤 비율).
                progress = await goal_progress_ratio(
                    conn, goal_id, milestones=(total, completed),
                )
                # 목표 UPDATE 와 grant 정합은 한 트랜잭션이다. 정합이 실패하면 progress/status 도 되돌아간다.
                async with conn.transaction():
                    await set_goal_status_provenance(conn, "goal_progress_reopen")
                    await conn.execute(
                        """UPDATE goals
                              SET progress = $2,
                                  status = CASE WHEN status = 'completed'
                                                THEN 'active' ELSE status END,
                                  completed_at = CASE WHEN status = 'completed'
                                                      THEN NULL ELSE completed_at END,
                                  updated_at = NOW()
                            WHERE id = $1::uuid""",
                        goal_id, progress,
                    )
                    # completed → active 되돌림이면 목표 비활성 때문에 멈춘 grant 를 되살린다(멱등).
                    await sync_goal_grants(conn, goal_id, source="goal_progress_reopen")

    async def check_goal_completion(self, goal_id: str) -> dict[str, Any]:
        pool = await self._pool()
        async with pool.acquire() as conn:
            total, completed = await self._milestone_completion_stats(conn, goal_id)
            return {"goal_id": goal_id, "completed": total > 0 and total == completed, "total": total, "completed_count": completed}

    async def get_goal_status(
        self, goal_id: str, *, include_history: bool = False,
    ) -> dict[str, Any]:
        pool = await self._pool()
        async with pool.acquire() as conn:
            goal = await conn.fetchrow(
                """
                SELECT id, project, title, priority, status, description,
                       success_criteria, progress, created_at, completed_at,
                       paused_at, paused_reason, updated_at, deadline, priority_order,
                       owner_role_key, owner_session_id, cost_limit_usd, cost_spent_usd, paused_by
                FROM goals WHERE id = $1::uuid
                """,
                goal_id,
            )
            if not goal:
                return {"error": "goal_not_found"}

            milestones = await conn.fetch(
                """
                SELECT m.id, m.title, m.sequence_order, m.status, m.auto_advance,
                       m.completion_criteria, m.started_at, m.completed_at,
                       m.description, m.owner_role_key, m.owner_session_id, m.due_date,
                       m.dispatch_note, m.updated_at,
                       NULLIF(to_jsonb(m)->'completion_checklist', 'null'::jsonb)
                           AS completion_checklist
                FROM milestones m
                WHERE goal_id = $1::uuid
                  AND ($2::boolean OR status NOT IN ('cancelled', 'superseded', 'archived'))
                ORDER BY sequence_order
                """,
                goal_id, include_history,
            )
            # 회수(detached)/격리(orphan)된 링크는 목표 상태 화면에서 제외한다.
            columns = await link_optional_columns(conn)
            tasks = await conn.fetch(
                f"""
                SELECT id, milestone_id, task_type, task_id, status
                FROM goal_task_links
                WHERE goal_id = $1::uuid
                  {active_link_predicate(columns)}
                """,
                goal_id,
            )
            task_map: dict[str, list] = {}
            for t in tasks:
                ms_key = str(t["milestone_id"]) if t["milestone_id"] else "unlinked"
                task_map.setdefault(ms_key, []).append({
                    "task_type": t["task_type"],
                    "task_id": t["task_id"],
                    "status": t["status"],
                })

            total = len(milestones)
            completed = sum(1 for m in milestones if m["status"] == "completed")

            from app.services.goal_activity import activity_for_goals

            live = (await activity_for_goals(conn, [goal_id]))[goal_id]

            return {
                "activity": live["activity"],
                "goal_id": str(goal["id"]),
                "project": goal["project"],
                "title": goal["title"],
                "priority": goal["priority"],
                "status": goal["status"],
                "goal_paused": goal.get("paused_at") is not None,
                "goal_paused_reason": goal.get("paused_reason") if goal.get("paused_at") else None,
                "description": goal["description"],
                **{key: goal.get(key).isoformat() if goal.get(key) is not None else None
                   for key in ("created_at", "updated_at", "completed_at", "deadline", "paused_at")},
                "paused_by": goal.get("paused_by"),
                "priority_order": goal.get("priority_order"),
                "owner_role_key": goal.get("owner_role_key"),
                "owner_session_id": str(goal["owner_session_id"]) if goal.get("owner_session_id") is not None else None,
                **{key: float(goal[key]) if goal.get(key) is not None else None
                   for key in ("cost_limit_usd", "cost_spent_usd")},
                "success_criteria": goal["success_criteria"] or goal["description"],
                "progress": float(goal["progress"]) if goal["progress"] else (completed / total if total > 0 else 0),
                "milestones_total": total,
                "milestones_completed": completed,
                "milestones": [
                    {
                        "id": str(m["id"]),
                        "title": m["title"],
                        "sequence": m["sequence_order"],
                        "status": m["status"],
                        "current_runner": live["runners"].get(str(m["id"])),
                        "auto_advance": m["auto_advance"],
                        "completion_criteria": m["completion_criteria"],
                        "description": m.get("description"),
                        "owner_role_key": m.get("owner_role_key"),
                        "owner_session_id": str(m["owner_session_id"]) if m.get("owner_session_id") is not None else None,
                        "due_date": m["due_date"].isoformat() if m.get("due_date") is not None else None,
                        "dispatch_note": m.get("dispatch_note"),
                        "updated_at": m["updated_at"].isoformat() if m.get("updated_at") is not None else None,
                        **({"completion_checklist": json.loads(m["completion_checklist"])
                            if isinstance(m["completion_checklist"], str)
                            else m["completion_checklist"]}
                           if m["completion_checklist"] is not None else {}),
                        "started_at": m["started_at"].isoformat() if m["started_at"] else None,
                        "completed_at": m["completed_at"].isoformat() if m["completed_at"] else None,
                        "tasks": task_map.get(str(m["id"]), []),
                    }
                    for m in milestones
                ],
            }

    async def list_goals(
        self, project: Optional[str] = None, *, tenant_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        pool = await self._pool()
        async with pool.acquire() as conn:
            if project:
                rows = await conn.fetch(
                    """SELECT id, project, title, priority, priority_order, status, progress, created_at, completed_at,
                              paused_at, paused_reason, approval_policy
                       FROM goals WHERE project = $1
                         AND ($2::uuid IS NULL OR tenant_id = $2::uuid) ORDER BY
                       CASE WHEN status IN ('draft','active','blocked') THEN 0 ELSE 1 END,
                       CASE upper(btrim(COALESCE(priority, ''))) WHEN 'P0-CRITICAL' THEN 0 WHEN 'P0' THEN 1 WHEN 'P1' THEN 2 WHEN 'P2' THEN 3 WHEN 'P3' THEN 4 ELSE 9 END,
                       priority_order ASC NULLS LAST,
                       CASE status WHEN 'active' THEN 0 WHEN 'draft' THEN 1 WHEN 'paused' THEN 2 WHEN 'blocked' THEN 3 WHEN 'completed' THEN 4 ELSE 9 END,
                       created_at DESC""",
                    project, tenant_id,
                )
            else:
                rows = await conn.fetch(
                    """SELECT id, project, title, priority, priority_order, status, progress, created_at, completed_at,
                              paused_at, paused_reason, approval_policy
                       FROM goals WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid) ORDER BY
                       CASE WHEN status IN ('draft','active','blocked') THEN 0 ELSE 1 END,
                       CASE upper(btrim(COALESCE(priority, ''))) WHEN 'P0-CRITICAL' THEN 0 WHEN 'P0' THEN 1 WHEN 'P1' THEN 2 WHEN 'P2' THEN 3 WHEN 'P3' THEN 4 ELSE 9 END,
                       priority_order ASC NULLS LAST,
                       CASE status WHEN 'active' THEN 0 WHEN 'draft' THEN 1 WHEN 'paused' THEN 2 WHEN 'blocked' THEN 3 WHEN 'completed' THEN 4 ELSE 9 END,
                       created_at DESC""",
                    tenant_id,
                )
            # 휴면·우선순위 순번·자동승인 표시(PRD goal-priority-dormancy-autoapproval-display-prd).
            # 저장 상태는 바꾸지 않는 파생값이다. 조회가 실패해도 목록은 내려간다.
            from app.services.goal_signals import signals_for_rows

            derived = await signals_for_rows(conn, [dict(r) for r in rows])
            # 🔄·⏳ 활동 판정과 스트립 정렬 키(M2b). 실패해도 목록은 내려간다.
            from app.services.goal_activity import activity_for_goals, strip_rank

            live = await activity_for_goals(conn, [str(r["id"]) for r in rows])
            # 정리 카드가 POST /goals/triage/apply 에 되돌려 보내는 후보 지문(테넌트 전체 기준). 실패해도 목록은 내려간다.
            candidates_version = None
            if tenant_id:
                try:
                    from app.services.goal_triage import current_candidates_version

                    candidates_version = await current_candidates_version(conn, tenant_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("goal_candidates_version_failed: %s", str(exc)[:200])
        return [
            {
                **derived.get(str(r["id"]), {}),
                "candidates_version": candidates_version,
                "activity": live[str(r["id"])]["activity"],
                "strip_rank": strip_rank(
                    live[str(r["id"])]["activity"], r["priority"],
                    bool(derived.get(str(r["id"]), {}).get("dormant")),
                ),
                "current_runner": live[str(r["id"])]["goal_runner"],
                "goal_id": str(r["id"]),
                "project": r["project"],
                "title": r["title"],
                "priority": r["priority"],
                "priority_order": r.get("priority_order"),
                "status": r["status"],
                "goal_paused": r.get("paused_at") is not None,
                "goal_paused_reason": r.get("paused_reason") if r.get("paused_at") else None,
                "progress": float(r["progress"]) if r["progress"] else 0,
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                "completed_at": r["completed_at"].isoformat() if r["completed_at"] else None,
            }
            for r in rows
        ]

    async def update_goal(
        self, goal_id: str, *, tenant_id: Optional[str] = None,
        actor: Optional[str] = None, **kwargs,
    ) -> dict[str, Any]:
        allowed = {"title", "priority", "description", "success_criteria", "status", "deadline"}
        updates = {k: v for k, v in kwargs.items() if k in allowed and v is not None}
        if not updates:
            return {"error": "no_valid_fields"}
        new_status = updates.get("status")
        if new_status is not None and new_status not in _ALLOWED_GOAL_STATUS:
            return {"error": "invalid_status", "message": _invalid_status_message(goal_id, new_status)}
        pool = await self._pool()
        set_parts = [f"{k} = ${i+2}" for i, k in enumerate(updates)]
        set_parts.append("updated_at = NOW()")
        tenant_param = len(updates) + 2
        sql = (
            f"UPDATE goals SET {', '.join(set_parts)} WHERE id = $1::uuid "
            f"AND (${tenant_param}::uuid IS NULL OR tenant_id = ${tenant_param}::uuid) "
            "RETURNING id::text, tenant_id::text"
        )
        async with pool.acquire() as conn:
            async with conn.transaction():
                await set_goal_status_provenance(conn, "update_goal", _audit_actor(actor))
                old_status = None
                if new_status is not None:
                    # 같은 트랜잭션에서 행을 잠그고 읽어야 감사기록의 old_status 가 실제 직전 값이 된다.
                    old_status = await conn.fetchval(
                        "SELECT status FROM goals WHERE id = $1::uuid "
                        "AND ($2::uuid IS NULL OR tenant_id = $2::uuid) FOR UPDATE",
                        goal_id, tenant_id,
                    )
                row = await conn.fetchrow(sql, goal_id, *updates.values(), tenant_id)
                if row and new_status is not None and old_status != new_status:
                    await _record_goal_status_audit(
                        conn, goal_id, old_status, new_status,
                        actor=actor, tenant_id=row["tenant_id"], source="update_goal",
                    )
                    await sync_goal_grants(conn, goal_id, source="update_goal")
        if not row:
            return {"error": "goal_not_found"}
        return {"goal_id": goal_id, "updated": list(updates.keys())}

    def _normalize_task_status(self, status: str) -> str:
        """기존 단일 인자 정규화 계약을 유지한다."""
        return self._normalize_task_status_with_phase(status)

    @staticmethod
    def _row_project(row: Any) -> Optional[str]:
        """asyncpg Record와 기존 테스트 dict에서 project를 안전하게 읽는다."""
        try:
            return row["project"]
        except (KeyError, IndexError, TypeError):
            return None

    def _normalize_task_status_with_phase(
        self, status: str, phase: Optional[str] = None, project: Optional[str] = None,
    ) -> str:
        """pipeline_jobs (status, phase) → 링크 상태.

        정규화 규칙은 goal_binding.normalize_job_state 하나만 쓴다. phase 를 함께
        받아 terminated/review_failed/blocked_dependency 같은 별칭도 failed 로 접는다.
        """
        # 읽기 전용 검증 작업(VERIFY_ONLY)은 diff 가 없어 릴리스 인증 phase 에 이르지 않는다.
        # 러너가 검증 명령 rc=0 을 확인하고 done/verify_only_passed 로 종결한 것만 성공으로 본다.
        if is_verify_only_passed(status, phase):
            return "completed"
        return normalize_job_state_for_project(status, phase, project)

    async def _mark_superseded_failures(self, conn, milestone_id: str) -> int:
        """재시도로 대체된 실패 링크에 승계 근거를 기록한다 (결정론적).

        승계 조건 — 같은 마일스톤 안에서
          * 실패 링크 L 의 pipeline_job 과 **동일한 instruction_hash** 를 가진
          * **더 나중에 만들어진** pipeline_job R 이
          * done/approved/deployed 로 끝났을 때
        만 L.superseded_by = R.job_id 로 기록한다. 같은 지시를 다시 돌려 성공한
        경우만 해당하므로, 대체된 적 없는 실패는 계속 마일스톤을 blocked 로 만든다.
        반환값은 이번 호출에서 새로 승계 표시된 링크 수.
        """
        columns = await link_optional_columns(conn)
        if "superseded_by" not in columns:
            return 0
        try:
            rows = await conn.fetch(
                f"""
                UPDATE goal_task_links l
                SET superseded_by = r.job_id,
                    superseded_at = NOW()
                FROM pipeline_jobs failed_job, pipeline_jobs r
                WHERE l.milestone_id = $1::uuid
                  AND l.task_type = 'pipeline_job'
                  AND l.status = 'failed'
                  AND l.superseded_by IS NULL
                  {active_link_predicate(columns, 'l')}
                  AND failed_job.job_id = l.task_id
                  AND failed_job.instruction_hash IS NOT NULL
                  AND r.instruction_hash = failed_job.instruction_hash
                  AND r.job_id <> failed_job.job_id
                  AND r.created_at > failed_job.created_at
                  AND r.status = ANY($2::text[])
                  AND EXISTS (
                      SELECT 1 FROM goal_task_links rl
                      WHERE rl.milestone_id = l.milestone_id
                        AND rl.task_type = 'pipeline_job'
                        AND rl.task_id = r.job_id
                        {active_link_predicate(columns, 'rl')}
                  )
                RETURNING l.task_id, r.job_id AS replacement
                """,
                milestone_id,
                sorted(DONE_JOB_STATUSES),
            )
        except Exception as exc:  # noqa: BLE001 — 승계 기록 실패가 판정을 막지 않는다
            logger.warning("goal_supersession_failed milestone=%s: %s", milestone_id, str(exc)[:200])
            return 0
        for row in rows:
            logger.info(
                "goal_link_superseded: milestone=%s failed=%s replaced_by=%s",
                milestone_id, row["task_id"], row["replacement"],
            )
        return len(rows)


goal_state_machine = GoalStateMachine()
