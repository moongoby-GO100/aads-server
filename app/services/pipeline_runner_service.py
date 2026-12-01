"""
Pipeline Runner Orchestrator — 채팅 → Claude Code 자율 작업 → 검수 → 재지시 → 승인 → 배포

채팅방 연동 플로우 (v2):
  Phase 1: claude_code_work  — Claude Code CLI로 작업 수행 → 완료 보고를 채팅방에 삽입
  Phase 2: ai_review         — 채팅 AI가 결과 검수 → 검수 결과를 채팅방에 삽입
  Phase 3: revision (0~N)    — 검수 실패 시 재지시 루프 → 매 사이클 채팅방 기록
  Phase 4: awaiting_approval — 세션 AI 자동 검수/승인 → 고위험만 CEO 에스컬레이션
  Phase 5: deploying         — 커밋/푸시 → ops 배포 큐 등록
  Phase 6: verifying         — 최종 검증 또는 배포 큐 상태 확인
  Phase 7: done              — 작업 완료 → 실제 배포는 ops 원장에서 추적
"""
import asyncio
import base64
import datetime as _dt
import json
import logging
import os
import re
import shlex
import time
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, NamedTuple, Optional

from app.core.project_config import PROJECT_MAP
from app.services.goal_binding import (
    is_terminal_job_state,
    parse_goal_binding,
    remediation_purpose,
)
from app.services.goal_link_policy import is_goal_project_allowed
from scripts.claude_model_contract import resolve_relay_model as resolve_model
from app.services.model_registry import resolve_executable_claude_model

logger = logging.getLogger(__name__)
from app.services import model_roles as _mr  # noqa: E402


# ─── 설정 ─────────────────────────────────────────────────────────────────────
_CLAUDE_TIMEOUT = 3600      # Claude Code 직접 대기 타임아웃 (60분, 폴링 모드 폴백용)
_CLAUDE_POLL_INTERVAL = 30  # 분리 실행 폴링 주기 (초)
_CLAUDE_MAX_WAIT = 7200     # 분리 실행 최대 대기 (2시간)

# P1-1: 작업 규모별 동적 타임아웃 (AADS-229)
_TIMEOUT_BY_SIZE = {
    "XS": 600,   # 10분
    "S": 1200,   # 20분
    "M": 3600,   # 60분
    "L": 5400,   # 90분
    "XL": 7200,  # 120분
}


def _get_timeout_for_job(job: "PipelineCJob") -> int:
    """작업 규모(size)에 따른 타임아웃(초) 반환."""
    size = getattr(job, "size", "M") or "M"
    return _TIMEOUT_BY_SIZE.get(size.upper(), _CLAUDE_MAX_WAIT)
_MAX_OUTPUT_CHARS = 6000    # 결과 최대 문자수
_MAX_DIFF_CHARS = 50000     # git diff 최대 문자수 (L3) — 사용자 알림·DB 저장용
# 보존·범위 게이트용 전체 diff 상한. 메모리 보호용이라 _MAX_DIFF_CHARS 보다 훨씬 크게 둔다.
# 이걸 넘으면 review_diff_truncated=True 로 명시한다(표시 없는 절단 금지).
_MAX_REVIEW_DIFF_CHARS = 2_000_000
_MAX_REVIEW_PARSE_RETRIES = 3  # AI 검수 인프라 실패(DELEGATED) 재시도 횟수 — 소진 후 세션 AI 직접 검수 전환

# AADS-234: LiteLLM Runner 폴백 모델 — size 기반, 무료 쿼터 우선
# CEO 지시: 전 사이즈 Sonnet 5 통일, 폴백 Codex GPT 5.6 Tela (2026-09-11)
_CLAUDE_MODEL_BY_SIZE = _mr.live_map("runner_claude_model_by_size")

# CEO 지시(2026-09-11): 유료 LiteLLM 폴백 비활성화, 무료 Groq만 유지
_LITELLM_FALLBACK_MODELS = {
    "XS": "groq-llama-70b",
    "S":  "groq-llama-70b",
    "M":  "groq-llama-70b",
    "L":  "groq-llama-70b",
    "XL": "groq-llama-70b",
}

# Codex CLI 가용 모델 (Codex catalog, 2026-04-28)
_CODEX_AVAILABLE_MODELS = _mr.live_set("runner_codex_available_models")
_TERMINAL_JOB_STATUSES = {
    "done",
    "error",
    "cancelled",
    "rejected_done",
    "review_hold",
}

# 검수·승인 알림을 더 이상 보내면 안 되는 종결 상태의 단일 정의.
# (_TERMINAL_JOB_STATUSES 는 finished_at 기록용이라 집합이 다르다.)
TERMINAL_JOB_STATUSES = frozenset({"done", "error", "rejected_done", "cancelled", "completed"})

def _is_codex_model_allowed(model: str) -> bool:
    """Allow DB-configured current Codex GPT model ids without silently downgrading."""
    value = (model or "").strip()
    return value in _CODEX_AVAILABLE_MODELS or value.startswith("gpt-")


async def _resolve_cli_model_allowed(model: str) -> str:
    """Resolve model against DB-authorized models; empty model uses DB default."""
    value = _normalize_claude_cli_model(model)
    return await resolve_executable_claude_model(value)


def _normalize_claude_cli_model(model: str) -> str:
    """Preserve the requested version; never send floating family aliases."""
    value = (model or "").strip()
    if not value:
        return ""
    return resolve_model(value)


_READ_ONLY_MARKER_RE = re.compile(r"^\s*MODE\s*:\s*READ[-_]?ONLY\s*$", re.IGNORECASE)
_READ_ONLY_TOKEN = r"READ[-_]?ONLY(?![A-Za-z0-9_])"
_READ_ONLY_LEAD_RE = re.compile(r"^[\s#>*\[(`-]*" + _READ_ONLY_TOKEN, re.IGNORECASE)
_READ_ONLY_SCOPE_RE = re.compile(r"READ[-_]?ONLY[-_]?FILES", re.IGNORECASE)
_READ_ONLY_HEADER_RE = re.compile(
    r"^[\s#>*`-]*(?:TITLE|SUBJECT|TYPE|TASK_TYPE|KIND|제목|유형|작업유형|모드)[\s*`]*[:：][\s*`#>\[(-]*" + _READ_ONLY_TOKEN,
    re.IGNORECASE,
)
_READ_ONLY_HEADER_LINES = 20


def _is_read_only_instruction(instruction: str) -> bool:
    """지시문 앞 20줄 헤더의 명시 표기로만 참. 본문 자연어 문구는 보지 않는다.

    `MODE: READ_ONLY|READ-ONLY` 줄, READ_ONLY 토큰으로 시작하는 첫 비어있지 않은 줄,
    TITLE:/제목: 등 머리표의 값이 토큰으로 시작하는 줄(값 중간 토큰은 무시).
    scripts/pipeline-runner.sh 의 is_read_only_instruction 과 같은 규칙이다 — 한쪽만 고치지 마라.
    """
    lines = (instruction or "").splitlines()[:_READ_ONLY_HEADER_LINES]
    if any(_READ_ONLY_MARKER_RE.match(line) for line in lines):
        return True
    first = next((line for line in lines if line.strip()), "")
    if _READ_ONLY_LEAD_RE.match(first) and not _READ_ONLY_SCOPE_RE.search(first):
        return True
    return any(
        _READ_ONLY_HEADER_RE.match(line) and not _READ_ONLY_SCOPE_RE.search(line)
        for line in lines
    )


def _is_read_only_done(instruction: str, git_diff: str, result_output: str, revisions: list | None = None) -> bool:
    """읽기전용 완료 조건: 마커 + 변경(untracked 포함) 0건 + 출력 있음."""
    return (
        not (git_diff or "").strip()
        and not re.search(r"(?m)^DOC_AUTO_(?:FIX|RESOLVE)_OF:", instruction)
        and _is_read_only_instruction(instruction)
        and bool((result_output or "").strip())
    )


def _doc_removed_lines(result: str) -> set[str]:
    """One parser for exact baseline-line declarations with a nonempty reason."""
    removed = set()
    for line in (result or "").splitlines():
        if line.startswith("DOC_REMOVED_LINE: "):
            original, separator, reason = line[len("DOC_REMOVED_LINE: "):].rpartition(" | ")
            if separator and original.strip() and reason.strip():
                removed.add(original.strip())
    return removed


def _doc_uncovered_lines(baseline: str, contents: list[str], result: str) -> list[str]:
    present = {line.strip() for content in contents for line in content.splitlines() if line.strip()}
    declared = _doc_removed_lines(result)
    return sorted({line.strip() for line in baseline.splitlines() if line.strip()} - present - declared)


# AADS-290: 프로젝트별 litellm_runner.py 경로 매핑
_LITELLM_RUNNER_PATH: Dict[str, str] = {
    "AADS":  "/app/scripts/litellm_runner.py",            # 컨테이너 내부
    "GO100": "/root/kis-autotrade-v4/litellm_runner.py",  # contabo14
    "KIS":   "/root/kis-autotrade-v4/litellm_runner.py",  # 211 서버
    "SF":    "/root/scripts/litellm_runner.py",           # 114 서버
    "NTV2":  "/root/scripts/litellm_runner.py",           # 114 서버
}

# M1: SSH/LLM 재시도 설정
_SSH_MAX_RETRIES = 3
_SSH_RETRY_BASE_DELAY = 2   # 초 (지수 백오프: 2, 4, 8)

# AADS-RUNNER-DEPLOY-LOCK-QUEUE-P0: deploy lock 즉시 재시도 백오프 + 재큐잉 상한.
# 3회 소진 시 terminal error 로 끝내면 이미 CEO 승인된 diff 가 push 되지 못하고
# 폐기된다(2026-09-17 실측, runner-1ceec46f/3961f858). 상한까지는 status=queued 로 재큐잉한다.
_DEPLOY_LOCK_BACKOFF_SEC = (10, 30, 60)
_DEPLOY_LOCK_MAX_REQUEUE = int(os.getenv("DEPLOY_LOCK_MAX_REQUEUE", "5"))
_DEPLOY_LOCK_MAX_WAIT_SEC = int(os.getenv("DEPLOY_LOCK_MAX_WAIT_SEC", "900"))  # 15분

# 프로젝트별 서비스 재시작 명령
_RESTART_CMD: Dict[str, str] = {
    "KIS":   "kill -HUP $(cat /run/gunicorn-kis-v41.pid)",       # gunicorn graceful reload (무중단)
    "GO100": "kill -HUP $(cat /run/gunicorn-go100.pid)",         # gunicorn graceful reload (무중단)
    "SF":    "cd /data/shortflow && docker compose restart worker",
    "NTV2":  "",  # PHP: 파일 수정 즉시 반영
    "AADS":  "bash /root/aads/aads-server/deploy.sh bluegreen",  # Blue-Green 무중단 배포
}

async def _update_linked_goal_state(job_id: str, status: str = "done") -> None:
    """기존 목표 상태 갱신 호출 계약을 유지하는 하위호환 래퍼."""
    await _update_linked_goal_state_with_phase(job_id, status)


async def _update_linked_goal_state_with_phase(
    job_id: str, status: str = "done", phase: Optional[str] = None,
) -> None:
    """Best-effort goal advancement after a linked pipeline job reaches a terminal state.

    모든 종료 전이(done / rejected_done / cancelled / error / terminated /
    review_failed / blocked_dependency …)는 이 함수 **하나로만** 목표 그래프에
    반영된다. 정규화는 goal_binding.normalize_job_state 가 단독으로 담당한다.
    """
    try:
        from app.services.goal_manager import goal_state_machine

        await goal_state_machine.update_task_status_with_phase(
            "pipeline_job", job_id, status, phase,
        )
    except Exception as exc:
        logger.warning("goal_completion_check_failed job=%s: %s", job_id, exc)


async def _sync_work_items_running(job_id: str) -> None:
    """목표 링크 상태를 바꾸지 않고 실행 중 업무만 최선 노력으로 갱신한다."""
    try:
        from app.core.db_pool import get_pool
        from app.services.goal_work_item_sync import sync_runner

        async with get_pool().acquire() as conn, conn.transaction():
            await sync_runner(conn, job_id, "running")
    except Exception as exc:
        logger.warning("work_item_running_sync_failed job=%s: %s", job_id, exc)


async def _reconcile_job_goal_links(job_id: str) -> None:
    """DB 에 직접 종료 상태를 쓴 경로에서, 저장된 실제 상태로 목표 링크를 재조정한다.

    복구 스윕 / watchdog 자동종료 / 폴링 재개 / 강제취소처럼 PipelineCJob._save_to_db
    를 거치지 않는 durable write 뒤에 호출한다. 상태를 다시 읽어오므로 호출이
    중복돼도 결과가 같다(멱등). 실패해도 러너 흐름을 막지 않는다.
    """
    try:
        from app.core.db_pool import get_pool

        pool = get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT status, phase FROM pipeline_jobs WHERE job_id = $1", job_id,
            )
        if not row:
            return
        if not is_terminal_job_state(row["status"], row["phase"]):
            return
        await _update_linked_goal_state_with_phase(job_id, row["status"], row["phase"])
    except Exception as exc:  # noqa: BLE001 — 재조정 실패는 비치명적
        logger.warning("goal_link_reconcile_failed job=%s: %s", job_id, exc)


async def _auto_link_job_to_goal(job_id: str, project: str) -> None:
    """기존 호출 계약을 유지하되, 근거 없는 암묵 연결은 생성하지 않는다."""
    await _link_job_to_goal_explicit(job_id, project)


class GoalLink(NamedTuple):
    """`_link_job_to_goal_explicit` 가 실제로 확정한 연결. milestone_id 는 해석·검증 후 값이다."""

    goal_id: str
    milestone_id: Optional[str]


async def _link_job_to_goal_explicit(
    job_id: str,
    project: str,
    instruction: Optional[str] = None,
    goal_id: Optional[str] = None,
    milestone_id: Optional[str] = None,
    bind_source: Optional[str] = None,
    bound_by: Optional[str] = None,
) -> Optional[GoalLink]:
    """작업을 **명시적으로 지정된** 목표에만 연결한다.

    이전 구현은 `project` 의 첫 active 목표를 골라 붙였다. 그래서 OHVIS trace
    수신기처럼 목표와 무관한 AADS 작업까지 "채팅 시스템 안정화" 목표에 묶여
    마일스톤 판정이 오염됐다. 이제는 다음 근거가 있을 때만 연결한다:

      1) 호출자가 넘긴 goal_id/milestone_id (제출 API 필드, pipeline_jobs 에 보존)
      2) 지시서 메타데이터 `GOAL_ID: <uuid>` / `MILESTONE_ID: <uuid>`

    근거가 없으면 **아무 목표에도 붙이지 않고** None 을 돌려준다. 연결했으면
    `GoalLink(goal_id, milestone_id)` 를 돌려준다 — milestone_id 는 요청 필드가 아니라
    지시서 메타까지 반영해 검증을 통과한 값이며, 호출부는 이 값을 그대로 저장해야 한다
    (요청 필드를 다시 넘기면 방금 쓴 milestone_id 를 NULL 로 덮는다). 지정된 목표는 작업과 같은
    프로젝트여야 하며, AADS 작업은 명시 연결에 한해 ACCT·FOOD 목표도 허용한다(goal_link_policy).
    그 외 조합은 거부한다. 목표는 draft/active 상태여야 한다.
    blocked 목표는 같은 goal·tenant·project 의 열린(pending/in_progress/blocked) 마일스톤이
    명시된 경우에만 연결한다(REMEDIATION_PURPOSE 유무 무관). 연결만 하고 상태는 바꾸지 않는다.

    `bind_source` 는 goal_task_links.bind_source 에 남길 출처 이름을 덮어쓴다. 세션 단일 후보
    자동 연결(goal_autolink)이 같은 검증을 거치면서 출처만 구분하려고 쓴다.
    `bound_by` 는 goal_task_links.bound_by 를 덮어쓴다(기본 ``pipeline_job:<job_id>``).
    """
    binding = parse_goal_binding(instruction, goal_id=goal_id, milestone_id=milestone_id)
    if bind_source:
        binding = binding._replace(source=bind_source)
    if not binding.is_explicit:
        logger.debug("goal_link_skipped_no_explicit_context job=%s project=%s", job_id, project)
        return None
    try:
        from app.services.goal_manager import goal_state_machine

        pool = await goal_state_machine._pool()
        async with pool.acquire() as conn, conn.transaction():
            goal = await conn.fetchrow(
                "SELECT id, tenant_id::text, project, status FROM goals WHERE id = $1::uuid",
                binding.goal_id,
            )
            if not goal:
                logger.warning("goal_link_rejected_not_found job=%s goal=%s", job_id, binding.goal_id)
                return None
            job_tenant = await conn.fetchval(
                "SELECT tenant_id::text FROM pipeline_jobs WHERE job_id=$1 AND project=$2 FOR UPDATE",
                job_id, project,
            )
            if not job_tenant or goal["tenant_id"] != job_tenant:
                logger.warning("goal_link_rejected_cross_tenant job=%s goal=%s", job_id, binding.goal_id)
                return None
            goal_project = goal["project"]
            if not is_goal_project_allowed(project, goal_project):
                logger.warning(
                    "goal_link_rejected_cross_project job=%s goal=%s goal_project=%s job_project=%s",
                    job_id, binding.goal_id, goal["project"], project,
                )
                return None
            host_project_link = goal_project != project
            goal_blocked = goal["status"] == "blocked"
            blocked_remediation = (
                goal_blocked and bool(binding.milestone_id)
                and bool(remediation_purpose(instruction or ""))
            )
            if goal["status"] not in ("draft", "active", "blocked"):
                logger.warning(
                    "goal_link_rejected_inactive job=%s goal=%s status=%s",
                    job_id, binding.goal_id, goal["status"],
                )
                return None
            resolved_milestone = binding.milestone_id
            if resolved_milestone:
                milestone_status = await conn.fetchval(
                    """SELECT status FROM milestones
                       WHERE id=$1::uuid AND goal_id=$2::uuid AND tenant_id=$3::uuid
                         AND project=$4""",
                    resolved_milestone, binding.goal_id, job_tenant, goal_project,
                )
                if not milestone_status:
                    logger.warning(
                        "goal_link_milestone_mismatch job=%s goal=%s milestone=%s",
                        job_id, binding.goal_id, resolved_milestone,
                    )
                    if goal_blocked:
                        return None
                    resolved_milestone = None
                elif goal_blocked and milestone_status not in (
                    "pending", "in_progress", "blocked"
                ):
                    logger.warning(
                        "%s job=%s milestone=%s status=%s",
                        "goal_link_rejected_closed_remediation_milestone" if blocked_remediation
                        else "goal_link_rejected_closed_milestone",
                        job_id, resolved_milestone, milestone_status,
                    )
                    return None
            elif goal_blocked:
                logger.warning(
                    "goal_link_rejected_milestone_required job=%s goal=%s",
                    job_id, binding.goal_id,
                )
                return None
            updated = await conn.execute(
                """UPDATE pipeline_jobs SET goal_id=$2::uuid,milestone_id=$3::uuid,updated_at=NOW()
                   WHERE job_id=$1 AND tenant_id=$4::uuid AND project=$5""",
                job_id, binding.goal_id, resolved_milestone, job_tenant, project,
            )
            if updated != "UPDATE 1":
                return None
            await conn.execute(
                """INSERT INTO goal_task_links
                   (id,tenant_id,goal_id,milestone_id,task_type,task_id,status,bind_source,
                    bound_by,link_state,last_job_status,updated_at)
                   VALUES(gen_random_uuid(),$1::uuid,$2::uuid,$3::uuid,'pipeline_job',$4,
                          'pending',$5,$6,'active','pending',NOW())
                   ON CONFLICT (goal_id,task_type,task_id) WHERE goal_id IS NOT NULL
                   DO UPDATE SET tenant_id=EXCLUDED.tenant_id,milestone_id=EXCLUDED.milestone_id,
                       bind_source=EXCLUDED.bind_source,bound_by=EXCLUDED.bound_by,
                       link_state='active',detach_reason=NULL,updated_at=NOW()""",
                job_tenant, binding.goal_id, resolved_milestone, job_id, binding.source,
                bound_by or f"pipeline_job:{job_id}",
            )
        if goal_blocked and not blocked_remediation:
            logger.info(
                "goal_linked_blocked_explicit_milestone: job=%s goal=%s milestone=%s source=%s project=%s",
                job_id, binding.goal_id, resolved_milestone, binding.source, project,
            )
        else:
            logger.info(
                "goal_linked_explicit: job=%s goal=%s milestone=%s source=%s project=%s",
                job_id, binding.goal_id, resolved_milestone, binding.source, project,
            )
        if host_project_link:
            logger.info(
                "goal_link_host_project job=%s job_project=%s goal_project=%s",
                job_id, project, goal_project,
            )
        return GoalLink(binding.goal_id, resolved_milestone)
    except Exception as exc:
        logger.warning("goal_link_failed job=%s: %s", job_id, exc)
        return None


# 활성 작업 저장 (메모리)
_active_jobs: Dict[str, "PipelineCJob"] = {}

# 프로젝트별 동시 실행 방지 락
_project_locks: Dict[str, asyncio.Lock] = {}

# AADS 재시작 디바운스 — 연속 배포 시 마지막 1회만 재시작
_aads_restart_scheduled: float = 0.0  # 예약된 재시작 시각 (time.time)
_AADS_RESTART_DEBOUNCE = 30  # 30초 내 추가 배포 있으면 재시작 연기


async def _debounced_aads_restart(job: "PipelineCJob"):
    """AADS 재시작을 30초 디바운스하여 연속 배포 시 한 번만 재시작."""
    global _aads_restart_scheduled
    now = time.time()
    _aads_restart_scheduled = now + _AADS_RESTART_DEBOUNCE
    job._log("aads_restart_debounce", f"재시작 {_AADS_RESTART_DEBOUNCE}초 후 예약 (연속 배포 병합)")
    await asyncio.sleep(_AADS_RESTART_DEBOUNCE)
    # 디바운스: 대기 후에도 내가 마지막 예약자인지 확인
    if abs(_aads_restart_scheduled - (now + _AADS_RESTART_DEBOUNCE)) > 1:
        job._log("aads_restart_skipped", "후속 배포가 재시작을 인계받음 — 스킵")
        return False
    job._log("aads_restart_exec", "디바운스 완료 — 재시작 실행")
    await job._ssh_command("bash /root/aads/aads-server/deploy.sh bluegreen")
    return True


async def _queue_aads_deploy_after_push(job: "PipelineCJob", release_sha: str) -> dict:
    """Register an AADS deploy in the ops DB and start the queue worker.

    Pipeline approval should not hold the chat stream for the full blue/green
    rollout. The deploy worker owns rollout/certification; this job only proves
    commit+push completed and returns the deploy_run_id for follow-up status.
    """
    from app.core.db_pool import get_pool
    from app.services.code_reviewer import _extract_changed_files
    from app.services.deploy_observability import enqueue_deploy_request

    changed_files = _extract_changed_files(job.git_diff or "")
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await enqueue_deploy_request(
            conn,
            project="AADS",
            release_sha=release_sha,
            runner_job_id=job.job_id,
            requested_by="pipeline_runner",
            request_source="pipeline_runner_approve",
            commit_status="committed",
            push_status="pushed",
            auto_start=True,
            chat_session_id=job.chat_session_id,
            metadata={
                "chat_session_id": job.chat_session_id,
                "runner_job_id": job.job_id,
                "phase": "deploy_queued",
                "changed_files": changed_files[:200],
            },
        )

    worker = await job._ssh_command(
        "bash /root/aads/aads-server/scripts/start_aads_deploy_queue_worker.sh bluegreen pipeline_runner_approve",
        timeout=20,
        retries=1,
    )
    return {
        "deploy_run_id": row.get("id"),
        "release_sha": row.get("release_sha"),
        "queue_position": row.get("queue_position"),
        "deduplicated": row.get("deduplicated", False),
        "chat_session_id": str(row.get("chat_session_id") or "") or None,
        "session_callback_status": row.get("session_notification_status"),
        "worker": worker.strip()[-500:],
    }

# H-11: job_id별 approve/reject 동시 호출 방지 락
_job_approve_locks: Dict[str, asyncio.Lock] = {}


def get_job(job_id: str) -> Optional["PipelineCJob"]:
    return _active_jobs.get(job_id)


def list_jobs(chat_session_id: str = None) -> list:
    jobs = list(_active_jobs.values())
    if chat_session_id:
        jobs = [j for j in jobs if j.chat_session_id == chat_session_id]
    return [j.to_dict() for j in jobs]


async def _get_db_model_config(size: str) -> list[str]:
    """DB 설정 → AI_REVIEW → runner_llm 라우팅 순서로 실행 후보 조회."""
    try:
        from app.core.db_pool import get_pool
        from app.services.model_registry import filter_executable_models

        def _routing_model(provider: str, model_id: str) -> str:
            provider_name = (provider or "").strip().lower()
            model_name = (model_id or "").strip()
            if not model_name:
                return ""
            if provider_name in {"codex", "openai"} and model_name.startswith("gpt-"):
                return f"codex:{model_name}"
            if provider_name in {"anthropic", "antigravity"}:
                return model_name
            if provider_name in {"gemini", "google", "deepseek", "kimi", "minimax", "qwen", "groq", "openrouter", "litellm"}:
                return f"litellm:{model_name}"
            if ":" in model_name:
                return model_name
            return f"{provider_name}:{model_name}" if provider_name else model_name

        pool = get_pool()
        requested_size = (size or "M").upper()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                WITH config_models AS (
                    SELECT 0 AS group_order, m.model, m.priority
                    FROM runner_model_config c,
                         jsonb_array_elements_text(c.models) WITH ORDINALITY AS m(model, priority)
                    WHERE c.size = $1
                    UNION ALL
                    SELECT 1 AS group_order, m.model, m.priority
                    FROM runner_model_config c,
                         jsonb_array_elements_text(c.models) WITH ORDINALITY AS m(model, priority)
                    WHERE c.size = 'AI_REVIEW'
                      AND $1 <> 'AI_REVIEW'
                )
                SELECT group_order, model, priority, NULL::text AS provider
                FROM config_models
                UNION ALL
                SELECT 2 AS group_order,
                       model_id AS model,
                       row_number() OVER (
                           PARTITION BY route_key
                           ORDER BY is_default DESC, display_order ASC, provider ASC, model_id ASC
                       ) AS priority,
                       provider
                FROM model_routing_preferences
                WHERE route_key = 'runner_llm'
                  AND is_enabled = TRUE
                ORDER BY group_order, priority
                """,
                requested_size,
            )
            # openai 행은 _routing_model 이 codex:<id> 로 바꿔 codex CLI 로 실행한다.
            # openai API 에만 있는 모델(2026-09-30 gpt-6.1-sol: ChatGPT 계정 codex 400)이
            # 체인에 들어가지 않도록 codex 쪽 llm_models 행이 실행가능할 때만 남긴다.
            codex_executable: set[str] | None = None
            if any((row["provider"] or "").strip().lower() == "openai" for row in rows):
                try:
                    codex_rows = await conn.fetch(
                        "SELECT model_id FROM llm_models WHERE provider = 'codex' AND is_executable = TRUE"
                    )
                    codex_executable = {str(r["model_id"]) for r in codex_rows}
                except Exception as exc:
                    # 조회 실패 시 판정 불가 — 안전 쪽(제외)으로 둔다.
                    logger.warning("pipeline_c_codex_executable_lookup_failed error=%s", str(exc)[:120])
                    codex_executable = set()
        models: list[str] = []
        seen: set[str] = set()
        for row in rows:
            raw_model = (
                _routing_model(row["provider"], row["model"])
                if row["provider"]
                else str(row["model"] or "").strip()
            )
            if not raw_model or raw_model in seen:
                continue
            if (
                (row["provider"] or "").strip().lower() == "openai"
                and raw_model.startswith("codex:")
                and raw_model[len("codex:"):] not in (codex_executable or set())
            ):
                logger.info(
                    "pipeline_c_model_chain_excluded model=%s provider=openai reason=codex_not_executable "
                    "(llm_models codex 행 없음 또는 is_executable=false — codex CLI 실호출 검증 전)",
                    raw_model,
                )
                continue
            seen.add(raw_model)
            models.append(raw_model)
        return await filter_executable_models(models)
    except Exception as e:
        logger.warning("pipeline_c_model_config_db_lookup_failed size=%s error=%s", size, str(e)[:120])
        return []



async def _resolve_runner_oauth_token() -> str:
    """한도에 걸리지 않은 OAuth 토큰을 고른다.

    러너는 `${ANTHROPIC_AUTH_TOKEN:-$API_KEY_1}` 로 환경변수를 그대로 썼다.
    그 값은 항상 slot1 이라, slot1 이 주간 한도를 소진한 2026-09-12 에는
    모든 러너 작업이 "You've hit your weekly limit" 로 끝나고 그 메시지가
    채팅에 반복 게시됐다. llm_api_keys.rate_limited_until 로 슬롯을 쉬게 해도
    이 경로는 그것을 보지 않았다.

    auth_provider 는 DB 의 rate_limited_until 을 반영해 쓸 수 있는 토큰만
    돌려준다. 실패하면 빈 문자열을 주고, 호출부는 기존 환경변수 방식으로
    물러난다 — 토큰을 못 고른다고 러너가 멈추면 안 된다.
    """
    try:
        from app.core.auth_provider import get_oauth_tokens_async

        tokens = await get_oauth_tokens_async()
        tokens = [t for t in tokens if t]
        if not tokens:
            return ""
        # 남은 수명이 충분한 토큰을 고른다.
        #
        # 토큰 수명은 8시간인데 단일 CLI 호출은 MAX_RUNTIME(2시간)까지 간다.
        # 만료가 임박한 토큰으로 긴 작업을 시작하면 도중에 401 로 죽는다
        # (실측: 최근 7일 러너 62건 중 5건이 8시간 초과, 최대 20시간).
        # 토큰 자체는 불투명해 만료를 읽을 수 없으므로, keeper 가 기록해 둔
        # llm_api_keys.oauth_expires_at 을 본다.
        chosen = await _pick_token_with_lifetime(tokens)
        return chosen or tokens[0]
    except Exception as exc:
        logger.warning("runner_oauth_token_resolve_failed: %s", str(exc)[:120])
    return ""


# 단일 CLI 호출이 쓸 수 있는 최소 잔여 수명. MAX_RUNTIME(7200s) 에 여유를 더한다.
_RUNNER_MIN_TOKEN_LIFETIME_SEC = int(os.getenv("AADS_RUNNER_MIN_TOKEN_LIFETIME_SEC", "9000"))


async def _pick_token_with_lifetime(tokens: list) -> str:
    """잔여 수명이 기준을 넘는 토큰을 고른다. 없으면 빈 문자열.

    keeper 가 만료를 아직 기록하지 않은 키는 판단 근거가 없으므로 후보에서
    제외하지 않는다 — 근거 없이 배제하면 쓸 수 있는 토큰까지 버리게 된다.
    """
    try:
        from app.core.credential_vault import decrypt_value
        from app.core.db_pool import get_pool

        async with get_pool().acquire() as conn:
            rows = await conn.fetch(
                "SELECT encrypted_value, oauth_expires_at, key_name FROM llm_api_keys "
                "WHERE provider='anthropic' AND is_active "
                "AND (rate_limited_until IS NULL OR rate_limited_until <= NOW()) "
                "ORDER BY priority"
            )
        best, best_left = "", -1.0
        for row in rows:
            try:
                value = decrypt_value(row["encrypted_value"])
            except Exception:
                continue
            if value not in tokens:
                continue
            exp = row["oauth_expires_at"]
            if exp is None:
                # 근거가 없으면 우선순위 순서를 존중해 그대로 받아들인다.
                return value
            left = (exp - _dt.datetime.now(exp.tzinfo)).total_seconds()
            if left >= _RUNNER_MIN_TOKEN_LIFETIME_SEC:
                return value
            if left > best_left:
                best, best_left = value, left
        if best:
            logger.warning(
                "runner_token_short_lifetime: 남은 수명 %.0f분 (기준 %.0f분) — "
                "긴 작업은 중간에 401 로 끊길 수 있다",
                best_left / 60, _RUNNER_MIN_TOKEN_LIFETIME_SEC / 60,
            )
            return best
    except Exception as exc:
        logger.info("runner_token_lifetime_check_skipped: %s", str(exc)[:120])
    return ""


class PipelineCJob:
    """단일 Pipeline Runner 작업."""

    def __init__(self, project: str, instruction: str,
                 chat_session_id: str, max_cycles: int = 3,
                 dsn: str = "", model: str = "",
                 worker_model: str = "", parallel_group: str = "",
                 depends_on: str = "", size: str = "M"):
        self.job_id = f"runner-{uuid.uuid4().hex[:8]}"
        self.project = project.upper()
        self.instruction = instruction
        # UUID 형식 검증 — 유효하지 않으면 빈 문자열로 처리 (채팅 보고 비활성)
        try:
            if chat_session_id:
                uuid.UUID(chat_session_id)
            self.chat_session_id = chat_session_id
        except (ValueError, AttributeError):
            logger.warning(f"pipeline_c: 유효하지 않은 chat_session_id='{chat_session_id}' → 채팅 보고 비활성")
            self.chat_session_id = ""
        self.claude_session_id = str(uuid.uuid4())
        self.max_cycles = min(max_cycles, 5)
        self.dsn = dsn
        # AI가 선택한 모델 (sonnet/opus/haiku, 빈 문자열이면 기본 sonnet)
        self.model = model if model in ("sonnet", "opus", "haiku") else ""
        # AADS-211: 직접 모델 지정 (worker_model)
        # Codex 모델 유효성 검증 — 미지원 모델은 gpt-5.6-terra로 폴백
        if worker_model and worker_model.startswith("codex:"):
            codex_name = worker_model.split(":", 1)[1]
            if not _is_codex_model_allowed(codex_name):
                logger.warning("Codex model '%s' is not a GPT model id, fallback to %s", codex_name, _mr.role_scalar("runner_codex_default_model"))
                worker_model = f"codex:{_mr.role_scalar('runner_codex_default_model')}"
        self.worker_model = worker_model
        # AADS-211: 병렬 실행 그룹
        self.parallel_group = parallel_group
        # AADS-211: 의존 작업 job_id
        self.depends_on = depends_on
        # P1-1: 작업 규모 (동적 타임아웃용)
        self.size = (size or "M").upper()
        self.actual_model = ""  # 실제 실행된 모델명 (litellm:kimi-k2.5, claude:sonnet 등)
        self.phase = "queued"
        self.cycle = 0
        self.status = "running"  # running | awaiting_approval | done | error
        self.logs: list = []
        self.result_output = ""
        self.git_diff = ""
        # 보존·범위 게이트용 전체 diff. git_diff(알림·DB 저장용, 절단됨)와 별개로 둔다.
        self.review_diff = ""
        self.review_diff_truncated = False
        self.review_diff_original_chars = 0
        self.review_feedback = ""
        # 완료 저장이 여러 번 호출되어도 converge 기록은 작업당 한 번만 남긴다.
        self._converge_checked = False
        self.created_at = datetime.now()
        self.error_msg = ""
        self.ohvis_task_id = None

        conf = PROJECT_MAP.get(self.project)
        if not conf:
            raise ValueError(f"Unknown project: {self.project}")
        self.server = conf["server"]
        self.workdir = conf["workdir"]
        self.ssh_port = conf.get("port", "22")

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "project": self.project,
            "instruction": self.instruction[:200],
            "chat_session_id": self.chat_session_id,
            "phase": self.phase,
            "cycle": self.cycle,
            "status": self.status,
            "logs": self.logs[-10:],  # 최근 10개
            "git_diff": self.git_diff[:2000] if self.git_diff else "",
            "review_feedback": self.review_feedback,
            "actual_model": self.actual_model or "",
            "created_at": self.created_at.isoformat(),
            "elapsed_sec": int((datetime.now() - self.created_at).total_seconds()),
        }

    def _log(self, phase: str, message: str):
        entry = {
            "phase": phase,
            "cycle": self.cycle,
            "message": message[:500],
            "timestamp": datetime.now().isoformat(),
        }
        self.logs.append(entry)
        self.phase = phase
        logger.info(f"pipeline_c | job={self.job_id} phase={phase} cycle={self.cycle} | {message[:200]}")
        # 실시간 로그 발행 (fire-and-forget)
        try:
            from app.services.task_logger import emit_task_log
            log_type = "phase_change" if phase in ("claude_code_work","ai_review","revision","awaiting_approval","deploying","verifying","done","error") else "info"
            asyncio.ensure_future(emit_task_log(self.job_id, log_type, message[:500], phase))
        except Exception:
            pass

    # ─── 채팅방 메시지 삽입 ──────────────────────────────────────────────────

    async def _post_to_chat(self, content: str, role: str = "assistant") -> None:
        """
        파이프라인 진행상황을 CEO 채팅방(chat_messages)에 직접 삽입.
        CEO가 채팅방에서 실시간으로 전 과정을 확인할 수 있도록 함.
        """
        await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
        if not self.chat_session_id:
            logger.warning(f"pipeline_c | job={self.job_id} | _post_to_chat 건너뜀: chat_session_id 없음 (content={content[:80]}...)")
            return
        try:
            if role != "assistant":
                logger.warning("pipeline_c_chat_post_skipped_non_assistant job=%s role=%s", self.job_id, role)
                return
            from app.services.session_reporter import post_session_report

            result = await post_session_report(
                session_id=self.chat_session_id,
                title=f"Pipeline Runner: {self.job_id}",
                body=content,
                status="running" if self.status in {"running", "queued"} else self.status,
                source="pipeline_runner",
                project=self.project,
                metadata={"job_id": self.job_id, "phase": self.phase, "cycle": self.cycle},
                model_used=_mr.role_scalar("runner_review_model"),
                intent="pipeline_c",
            )
            if result.posted:
                logger.debug(f"pipeline_c_chat_posted job={self.job_id} role={role} len={len(content)}")
            else:
                logger.warning(
                    "pipeline_c_chat_post_skipped job=%s reason=%s",
                    self.job_id,
                    result.skipped_reason,
                )
        except Exception as e:
            logger.warning(f"pipeline_c_chat_post_error job={self.job_id}: {e}")

    async def _notify_push_status(self, status: str) -> None:
        """done/error 전이 시 웹푸시 발송 (best-effort, 실패해도 흐름 차단 안 함)."""
        try:
            from app.services.push_notifications import notify_pipeline_job_complete
            await notify_pipeline_job_complete(
                session_id=self.chat_session_id,
                job_id=self.job_id,
                project=self.project,
                status=status,
            )
        except Exception as exc:
            logger.warning(f"pipeline_c_push_notify_error job={self.job_id}: {exc}")

    async def _require_screen_evidence(self) -> None:
        """Approval-time screen gate: requires a post-deploy E2E plan, never evidence (that comes after deploy)."""
        from app.core.db_pool import get_pool
        from app.services.e2e_verify import apply_screen_approval_gate

        async with get_pool().acquire() as gate_conn:
            gate_files = await gate_conn.fetchval(
                "SELECT actual_changed_files FROM pipeline_jobs WHERE job_id=$1",
                self.job_id,
            )
            if isinstance(gate_files, str):
                try:
                    gate_files = json.loads(gate_files)
                except json.JSONDecodeError:
                    gate_files = []
            await apply_screen_approval_gate(
                gate_conn,
                job_id=self.job_id,
                instruction=self.instruction,
                changed_files=list(gate_files or []),
                project=getattr(self, "project", "") or "",
            )

    async def _trigger_ai_reaction(self, message: str) -> None:
        """채팅 AI가 결과를 확인하고 자동으로 반응하도록 트리거."""
        if not self.chat_session_id:
            logger.warning(f"pipeline_c_trigger_skipped: job={self.job_id} no session_id")
            return
        # OHVIS 3-Tier: 트리거 전 ohvis_tasks 상태 갱신
        if self.ohvis_task_id:
            try:
                from app.services.ohvis_task_manager import update_task as _otm_update
                _step_status = "error" if "실패" in message or "오류" in message else "running"
                await _otm_update(self.ohvis_task_id, status=_step_status)
            except Exception:
                pass
        try:
            from app.services.chat_service import trigger_ai_reaction
            await trigger_ai_reaction(
                self.chat_session_id, message,
                ohvis_task_id=self.ohvis_task_id,
            )
            logger.info(f"pipeline_c_ai_trigger job={self.job_id} session={self.chat_session_id[:8]}...")
        except Exception as e:
            logger.warning(f"pipeline_c_ai_trigger_error job={self.job_id}: {e}")

    def _format_diff_summary(self, diff: str, max_lines: int = 30) -> str:
        """git diff를 보기 좋은 요약 형태로."""
        if not diff or not diff.strip():
            return "(변경사항 없음)"
        lines = diff.strip().split("\n")
        added = sum(1 for l in lines if l.startswith("+") and not l.startswith("+++"))
        removed = sum(1 for l in lines if l.startswith("-") and not l.startswith("---"))
        files = [l.split(" b/")[-1] for l in lines if l.startswith("diff --git")]
        summary = f"변경 파일 {len(files)}개 | +{added} / -{removed} lines"
        if files:
            summary += "\n파일: " + ", ".join(files[:10])
            if len(files) > 10:
                summary += f" 외 {len(files) - 10}개"
        # diff 본문 (축약)
        if len(lines) > max_lines:
            return summary + f"\n```diff\n" + "\n".join(lines[:max_lines]) + f"\n... ({len(lines) - max_lines}줄 생략)\n```"
        return summary + f"\n```diff\n{diff.strip()}\n```"

    # ─── 메인 실행 ──────────────────────────────────────────────────────────

    async def run(self):
        """Phase 1~3 자율 실행 → Phase 4 승인 대기에서 멈춤. 매 단계 채팅방 기록.
        AADS-211: parallel_group이 설정된 작업은 프로젝트 락 없이 동시 실행."""
        if self.parallel_group:
            # 병렬 그룹 작업 → 프로젝트 락 없이 바로 실행
            self._log("parallel_start", f"병렬 그룹 [{self.parallel_group}] — 동시 실행")
            await self._run_inner()
        else:
            lock = _project_locks.setdefault(self.project, asyncio.Lock())
            async with lock:
                await self._run_inner()

    async def _run_inner(self):
        """run()의 실제 본체 — 프로젝트 락 안에서 실행."""
        await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
        try:
            await self._save_to_db()
            # 작업 시작 이벤트
            try:
                from app.services.task_logger import emit_task_started
                await emit_task_started(self.job_id, self.project, self.instruction[:100], "pipeline_c", self.chat_session_id)
            except Exception:
                pass

            # Goal auto-link: 프로젝트 활성 목표의 진행중 마일스톤에 자동 연결
            try:
                await _link_job_to_goal_explicit(
                    self.job_id, self.project, instruction=self.instruction,
                )
            except Exception:
                pass

            # OHVIS 3-Tier: ohvis_tasks 자동 생성
            if self.chat_session_id:
                try:
                    from app.services.ohvis_task_manager import create_task as _otm_create
                    self.ohvis_task_id = await _otm_create(
                        session_id=self.chat_session_id,
                        title=f"[{self.project}] {self.instruction[:120]}",
                        task_type="runner",
                        runner_job_id=self.job_id,
                        steps=[
                            {"label": "코드 실행", "status": "running"},
                            {"label": "AI 검수", "status": "pending"},
                            {"label": "CEO 승인", "status": "pending"},
                            {"label": "배포", "status": "pending"},
                        ],
                    )
                except Exception as _otm_err:
                    logger.warning("ohvis_task_create_failed job=%s session=%s: %s",
                                   self.job_id, self.chat_session_id[:8] if self.chat_session_id else "-", _otm_err)

            # Phase 1: Claude Code로 작업 수행
            self._log("claude_code_work", f"Claude Code에 작업 지시 중: {self.instruction[:100]}")
            await self._post_to_chat(
                f"🔧 **[Pipeline Runner 시작]** `{self.job_id}`\n"
                f"프로젝트: **{self.project}**\n"
                f"지시: {self.instruction[:300]}\n\n"
                f"Claude Code에 작업을 전달합니다. 완료까지 최대 {_CLAUDE_TIMEOUT // 60}분 소요됩니다."
            )

            # AADS-1864: 검증 체크리스트 자동 삽입
            enriched_instruction = _append_verification_checklist(
                _run_analyze_gate(self.instruction, self.project), self.project,
            )
            # 보존 정책 컴파일 결과를 실행 전 증거로 기록 (비치명적)
            await self._trace_task_policy()

            # 검수용 diff 기준점: 작업자가 실행 중 커밋해도 git diff HEAD는
            # 마지막 미커밋 변경만 보여준다. 작업 시작 시점 SHA와 비교해야
            # 전체 변경이 리뷰에 보인다 (runner-3bd6be67 review_failed 원인).
            pre_exec_sha = (await self._ssh_command("git rev-parse HEAD")).strip()

            # CEO 명시 지정: worker_model="litellm" 또는 "litellm:모델명" → LiteLLM Runner 직접 실행
            _wm = self.worker_model or ""
            if _wm == "litellm" or _wm.startswith("litellm:"):
                # CEO 명시 지정: 해당 모델 직행
                _direct_model = _wm.split(":", 1)[1] if ":" in _wm else _LITELLM_FALLBACK_MODELS.get(self.size, "groq-llama-70b")
                self._log("litellm_direct", f"LiteLLM Runner 직접 실행 (CEO 명시 지정, model={_direct_model})")
                await self._post_to_chat(
                    f"🤖 **[LiteLLM Runner 시작]** `{self.job_id}`\n"
                    f"프로젝트: **{self.project}** | 모델: **{_direct_model}**\n"
                    f"지시: {self.instruction[:300]}"
                )
                work_result = await self._run_litellm_fallback(enriched_instruction, override_model=_direct_model)
            elif _wm.startswith("codex:"):
                _codex_model = _wm.split(":", 1)[1] or _mr.role_scalar("runner_codex_default_model")
                self._log("codex_direct", f"Codex CLI 직접 실행 (CEO 명시 지정, model={_codex_model})")
                await self._post_to_chat(
                    f"🤖 **[Codex Runner 시작]** `{self.job_id}`\n"
                    f"프로젝트: **{self.project}** | 모델: **{_codex_model}**\n"
                    f"지시: {self.instruction[:300]}"
                )
                work_result = await self._run_codex_cli(enriched_instruction, override_model=_codex_model)
            elif _wm.startswith("antigravity") or _wm.startswith(tuple(_mr.role_list("runner_antigravity_prefixes"))) or _wm in _mr.role_list("runner_antigravity_direct_models"):
                _agy_model = _wm.split(":", 1)[1] if ":" in _wm else _wm
                self._log("antigravity_direct", f"Antigravity CLI 직접 실행 (CEO 명시 지정, model={_agy_model})")
                await self._post_to_chat(
                    f"🤖 **[Antigravity Runner 시작]** `{self.job_id}`\n"
                    f"프로젝트: **{self.project}** | 모델: **{_agy_model}**\n"
                    f"지시: {self.instruction[:300]}"
                )
                work_result = await self._run_antigravity_cli(enriched_instruction, override_model=_agy_model)
            elif _wm == "claude":
                # Claude 명시 지정: Claude 직행 (크기별 모델 분기)
                _claude_model = _CLAUDE_MODEL_BY_SIZE.get(self.size, _mr.role_scalar("runner_default_claude_model"))
                work_result = await self._run_model_candidate(enriched_instruction, _claude_model)
            else:
                # 기본: DB runner_model_config 우선순위 순회 → DB 미구성/실패 시 기존 폴백 유지
                db_models = await _get_db_model_config(self.size)
                model_cycle = db_models or [
                    _CLAUDE_MODEL_BY_SIZE.get(self.size, _mr.role_scalar("runner_default_claude_model")),
                ]
                self._log("model_cycle", f"모델 우선순위: {', '.join(model_cycle)}")

                work_result = {"error": "실행 모델 후보 없음", "output": ""}
                for model_spec in model_cycle:
                    work_result = await self._run_model_candidate(enriched_instruction, model_spec)
                    if not work_result.get("error"):
                        break

            if work_result.get("error"):
                self._log("error", f"실행 오류: {work_result['error']}")
                self.status = "error"
                self.error_msg = work_result["error"]
                self.review_feedback = f"ERROR: Claude Code 실행 실패 — {work_result['error'][:300]}"
                await self._post_to_chat(
                    f"❌ **[Pipeline Runner 오류]** `{self.job_id}`\n"
                    f"Claude Code 실행 실패: {work_result['error'][:500]}"
                )
                await self._save_to_db()
                await self._notify_push_status("error")
                # 채팅 AI에게 에러 조치 트리거 — CEO가 채팅방에서 바로 확인+지시 가능
                await self._trigger_ai_reaction(
                    f"[시스템] Pipeline Runner 작업 `{self.job_id}` (프로젝트: {self.project})이 실패했습니다.\n"
                    f"오류: {work_result['error'][:300]}\n\n"
                    f"CEO에게 오류 원인과 해결 방안을 간단히 보고해주세요."
                )
                return

            self.result_output = work_result.get("output", "")
            self._log("claude_code_done", f"작업 완료. 출력 {len(self.result_output)}자")

            # 채팅방에 작업 완료 보고
            await self._post_to_chat(
                f"✅ **[Claude Code 작업 완료]** `{self.job_id}`\n\n"
                f"**출력 요약** (마지막 {min(len(self.result_output), 2000)}자):\n"
                f"```\n{self.result_output[-2000:]}\n```\n\n"
                f"AI 자동 검수를 시작합니다..."
            )

            # Phase 2~3: 검수 + 재지시 루프
            while self.cycle < self.max_cycles:
                self.cycle += 1

                # git diff 가져오기 (작업 시작 시점 대비 — 실행 중 커밋된 변경 포함)
                self.git_diff = await self._collect_change_diff(pre_exec_sha)
                await self._refresh_review_diff(pre_exec_sha)

                from app.api.canonical_documents import runner_revision_artifacts
                revisions = await runner_revision_artifacts(self.job_id, self.project) if "DOC_AUTO_RESOLVE_OF" in self.instruction else []
                if _is_read_only_done(self.instruction, self.git_diff, self.result_output, revisions):
                    # 변경 0건이라 배포·화면 검증 대상이 없다 — 화면 계획 게이트는 승인 경로에만 둔다.
                    self._log("read_only_done", "read-only 작업 완료 — 변경사항 0건이 정상 조건")
                    self.status = "done"
                    self.review_feedback = "PASS: read-only 작업 완료, 변경사항 없음"
                    await self._save_to_db()
                    await self._post_to_chat(
                        f"✅ **[Pipeline Runner read-only 완료]** `{self.job_id}`\n"
                        f"프로젝트: **{self.project}**\n"
                        f"변경사항 없이 실행 결과를 저장했습니다.\n\n"
                        f"```\n{self.result_output[-2000:]}\n```"
                    )
                    await self._notify_push_status("done")
                    return

                # AI 검수 (파서/인프라 실패 시 최대 _MAX_REVIEW_PARSE_RETRIES회 재시도 후 review_hold 폴백)
                self._log("ai_review", f"[{self.cycle}차] AI 검수 중...")
                review = await self._ai_review_with_retry()
                # 기존 구현 보존 자기감사 증거 기록 (비치명적, 판정에는 영향 없음)
                await self._trace_preservation_audit(review)

                if review["verdict"] == "DELEGATED":
                    # AI 리뷰 인프라 장애 → 세션 AI가 직접 코드를 검수하고 승인/거부 판단
                    self._log("awaiting_approval", f"[{self.cycle}차] LLM 검수 인프라 장애 — 세션 AI 직접 검수로 전환")
                    diff_summary = self._format_diff_summary(self.git_diff)
                    output_text = self.result_output[-2000:] if self.result_output else "(출력 없음)"
                    self.status = "awaiting_approval"
                    self.review_feedback = (
                        "DELEGATED→AI_REVIEW: 리뷰 인프라 장애로 세션 AI 직접 검수 전환 — "
                        f"{review.get('summary', '리뷰 실패')}"
                    )
                    await self._save_to_db()
                    await self._post_to_chat(
                        f"🔔 **[세션 AI 직접 검수]** `{self.job_id}`\n"
                        f"LLM 자동 검수 인프라 장애 → 세션 AI가 직접 코드를 검토합니다.\n"
                        f"상태: **awaiting_approval** / 정책: **AI 자율 판단**\n\n"
                        f"**출력:**\n```\n{output_text}\n```\n\n"
                        f"**변경사항:**\n{diff_summary}\n\n"
                        f"---\n"
                        f"승인하려면: \"승인해\" 또는 \"approve\"\n"
                        f"거부하려면: \"거부해\" 또는 \"reject\""
                    )
                    await self._trigger_ai_reaction(
                        f"[시스템] Pipeline Runner 작업 `{self.job_id}` (프로젝트: {self.project})의 "
                        f"AI 자동 검수 인프라가 일시 장애입니다. 세션 AI가 직접 검수해야 합니다.\n\n"
                        f"**검수 지시 (반드시 도구 호출로 완료):**\n"
                        f"1. 아래 변경사항(git diff)과 출력을 꼼꼼히 검토하세요.\n"
                        f"2. 필요 시 read_remote_file로 수정된 파일 전체를 확인하세요.\n"
                        f"3. 검수 완료 후 반드시 아래 중 하나를 실행하세요:\n"
                        f"   - 이상 없음: `pipeline_runner_approve(job_id='{self.job_id}', action='approve')` 호출\n"
                        f"   - 문제 있음: `pipeline_runner_approve(job_id='{self.job_id}', action='reject', feedback='구체적 사유')` 호출\n\n"
                        f"**검수 기준**: 코드 품질, 보안(API 키 하드코딩 금지), 기존 기능 훼손 없음.\n"
                        f"고위험 변경(인증/DB스키마/배포설정)은 CEO 에스컬레이션 필요 여부를 판단하세요.\n\n"
                        f"## 원래 지시\n{self.instruction}\n\n"
                        f"## Claude Code 출력\n```\n{output_text}\n```\n\n"
                        f"## 변경사항\n{diff_summary}"
                    )
                    return

                if review["verdict"] == "PASS":
                    self._log("review_pass", f"[{self.cycle}차] 검수 통과: {review['summary']}")
                    self.review_feedback = f"PASS: {review['summary']}"

                    # 채팅방에 검수 통과 보고
                    diff_summary = self._format_diff_summary(self.git_diff)
                    await self._post_to_chat(
                        f"✅ **[{self.cycle}차 검수 통과]** `{self.job_id}`\n"
                        f"판정: **PASS**\n"
                        f"요약: {review['summary']}\n\n"
                        f"**변경사항:**\n{diff_summary}"
                    )
                    break

                # 검수 실패 → 채팅방에 기록 후 재지시
                self.review_feedback = f"FAIL: {review['feedback']}"
                self._log("revision", f"[{self.cycle}차] 재지시: {review['feedback'][:200]}")

                await self._post_to_chat(
                    f"🔄 **[{self.cycle}차 검수 실패 → 재지시]** `{self.job_id}`\n"
                    f"판정: **FAIL**\n"
                    f"피드백: {review['feedback'][:500]}\n\n"
                    f"Claude Code에 수정을 재지시합니다... ({self.cycle}/{self.max_cycles})"
                )

                # QA FAIL 후 재지시: 이전 프로세스 완전 종료 확인 + 추가 대기
                await asyncio.sleep(5)

                revision_instruction = f"이전 작업에 대한 검수 피드백입니다. 수정해주세요:\n{review['feedback']}"
                work_result = await self._run_claude_code(
                    revision_instruction,
                    continue_session=True,
                )
                # 재작업 실패 시 Codex CLI 폴백 (LiteLLM 유료 비활성화, CEO 지시 2026-09-11)
                if work_result.get("error") and self.project == "AADS":
                    self._log("codex_fallback_attempt", f"재작업 실패 → Codex CLI 폴백: {work_result['error'][:100]}")
                    work_result = await self._run_codex_cli(revision_instruction, override_model=_mr.role_scalar("runner_codex_default_model"))

                if work_result.get("error"):
                    self._log("error", f"재작업 오류: {work_result['error']}")
                    self.status = "error"
                    self.error_msg = work_result["error"]
                    self.review_feedback = f"ERROR: 재작업 실패 (cycle={self.cycle}) — {work_result['error'][:300]}"
                    await self._post_to_chat(
                        f"❌ **[재작업 오류]** `{self.job_id}`\n"
                        f"Claude Code 재실행 실패: {work_result['error'][:500]}"
                    )
                    await self._save_to_db()
                    await self._notify_push_status("error")
                    await self._trigger_ai_reaction(
                        f"[시스템] Pipeline Runner 재작업 `{self.job_id}` (프로젝트: {self.project})이 실패했습니다.\n"
                        f"오류: {work_result['error'][:300]}\n\n"
                        f"CEO에게 오류 원인과 해결 방안을 간단히 보고해주세요."
                    )
                    return

                self.result_output = work_result.get("output", "")

                # 재작업 완료 보고
                await self._post_to_chat(
                    f"🔧 **[{self.cycle}차 재작업 완료]** `{self.job_id}`\n"
                    f"출력: {self.result_output[-500:]}\n\n"
                    f"재검수 진행 중..."
                )
            else:
                self._log("max_cycles", f"최대 재지시 횟수({self.max_cycles}) 도달")
                await self._post_to_chat(
                    f"⚠️ **[최대 재지시 횟수 도달]** `{self.job_id}`\n"
                    f"{self.max_cycles}회 재지시 완료. 현재 상태로 승인 요청합니다."
                )

            # Phase 4: 승인 대기 (작업 시작 시점 대비 — 실행 중 커밋된 변경 포함)
            self.git_diff = await self._collect_change_diff(pre_exec_sha)
            await self._refresh_review_diff(pre_exec_sha)
            self._log("awaiting_approval", "세션 AI 자동 검수 진행. 검토 후 승인/거부합니다.")
            self.status = "awaiting_approval"
            await self._save_to_db()

            # 채팅방에 승인 요청 메시지
            diff_summary = self._format_diff_summary(self.git_diff)
            await self._post_to_chat(
                f"🔔 **[AI 검수 요청]** `{self.job_id}`\n"
                f"프로젝트: **{self.project}**\n"
                f"검수: {self.review_feedback}\n\n"
                f"**최종 변경사항:**\n{diff_summary}\n\n"
                f"---\n"
                f"승인하려면: \"승인해\" 또는 \"approve\"\n"
                f"거부하려면: \"거부해\" 또는 \"reject\""
            )

            # ★ AI 자동 반응 트리거: AI가 코드 검수 후 직접 승인/거부 도구 호출
            await self._trigger_ai_reaction(
                f"[시스템] Pipeline Runner 작업 `{self.job_id}` (프로젝트: {self.project}) AI 검수 요청.\n\n"
                f"**검수 지시 (반드시 도구 호출로 완료):**\n"
                f"1. 위 변경사항(git diff)을 꼼꼼히 검토하세요.\n"
                f"2. 필요 시 read_remote_file로 수정된 파일 전체를 확인하세요.\n"
                f"3. 검수 완료 후 반드시 아래 중 하나를 실행하세요:\n"
                f"   - 이상 없음: `pipeline_runner_approve(job_id='{self.job_id}', action='approve')` 호출\n"
                f"   - 문제 있음: `pipeline_runner_approve(job_id='{self.job_id}', action='reject', feedback='구체적 사유')` 호출\n"
                f"   - 수정 재지시: reject 후 pipeline_runner_submit으로 수정 지시 제출\n\n"
                f"**검수 기준**: 코드 품질, 보안(API 키 하드코딩 금지), 기존 기능 훼손 없음, 테스트 통과.\n"
                f"도구 호출 없이 '검수 완료' 보고 금지. 반드시 승인 또는 거부 도구를 실행하세요."
            )

        except Exception as e:
            logger.exception(f"pipeline_c_error job={self.job_id}")
            self._log("error", str(e))
            self.status = "error"
            self.error_msg = str(e)
            self.review_feedback = f"ERROR: 예외 발생 — {str(e)[:300]}"
            await self._post_to_chat(
                f"❌ **[Pipeline Runner 예외]** `{self.job_id}`\n{str(e)[:500]}"
            )
            await self._save_to_db()
            await self._notify_push_status("error")

            # ★ AI 자동 반응 트리거: 에러 발생 시 AI가 원인 분석 및 대안 제시
            await self._trigger_ai_reaction(
                f"[시스템] Pipeline Runner 작업 `{self.job_id}` (프로젝트: {self.project})에서 "
                f"오류가 발생했습니다: {str(e)[:300]}. "
                f"오류 원인을 분석하고 해결 방안을 제시해주세요."
            )

    async def approve(self) -> dict:
        """CEO 승인 → Phase 5~7 배포 + 검증."""
        # H-11: per-job lock to prevent race between concurrent approve/reject calls
        lock = _job_approve_locks.setdefault(self.job_id, asyncio.Lock())
        if lock.locked():
            return {"error": "이미 처리 중입니다 (approve/reject 동시 호출 방지)"}
        async with lock:
            return await self._approve_inner()

    async def _approve_inner(self) -> dict:
        if self.status != "awaiting_approval":
            return {"error": f"승인 불가 상태: {self.status}"}

        try:
            await self._require_screen_evidence()
        except ValueError as exc:
            return {"error": str(exc), "status": "awaiting_approval"}

        self.status = "running"
        _release_deploy_lock = None
        try:
            # ★ Redis deploy lock — 프로젝트당 1건만 배포 허용
            # AADS blue/green is serialized by deploy_runs + deploy.sh flock.
            # Do not wait here; queue it in ops after push so chat can return.
            if self.project != "AADS":
                from app.services.deploy_lock import acquire_deploy_lock, release_deploy_lock
                _release_deploy_lock = release_deploy_lock
                _deploy_lock = acquire_deploy_lock(self.project, self.job_id, timeout=600)
                if not _deploy_lock["acquired"]:
                    _holder = _deploy_lock.get("holder", "unknown")
                    _dl_requeue = 0
                    _dl_waited_sec = 0
                    while not _deploy_lock["acquired"]:
                        for _dl_retry, _dl_backoff in enumerate(_DEPLOY_LOCK_BACKOFF_SEC):
                            self._log(
                                "deploy_lock_wait",
                                f"배포 잠금 대기 ({_dl_retry+1}/{len(_DEPLOY_LOCK_BACKOFF_SEC)}): holder={_holder}",
                            )
                            await asyncio.sleep(_dl_backoff)
                            _dl_waited_sec += _dl_backoff
                            _deploy_lock = acquire_deploy_lock(self.project, self.job_id, timeout=600)
                            if _deploy_lock["acquired"]:
                                break
                        if _deploy_lock["acquired"]:
                            break
                        _holder = _deploy_lock.get("holder", "unknown")
                        _dl_requeue += 1
                        if _dl_requeue > _DEPLOY_LOCK_MAX_REQUEUE or _dl_waited_sec >= _DEPLOY_LOCK_MAX_WAIT_SEC:
                            self._log(
                                "deploy_lock_fail",
                                f"배포 잠금 획득 실패 (재큐잉 {_dl_requeue - 1}/{_DEPLOY_LOCK_MAX_REQUEUE} 소진, "
                                f"누적대기 {_dl_waited_sec}s): holder={_holder}",
                            )
                            self.status = "error"
                            self.error_msg = f"deploy_lock_fail: {_holder}가 배포 중"
                            await self._save_to_db()
                            await self._post_to_chat(
                                f"⚠️ **[배포 잠금 실패]** `{self.job_id}` — {_holder}가 배포 중입니다 "
                                f"(재큐잉 {_DEPLOY_LOCK_MAX_REQUEUE}회/누적대기 {_dl_waited_sec}s 소진)."
                            )
                            await self._notify_push_status("error")
                            return {"error": self.error_msg}
                        # 승인/커밋 상태는 self 에 그대로 남아있다 — status 만 queued 로 되돌려
                        # CEO 화면에서 "폐기"가 아니라 "배포 대기"로 보이게 한다.
                        self.status = "queued"
                        self.review_feedback = (self.review_feedback or "") + (
                            f"\n[배포대기] deploy lock 점유로 재큐잉 {_dl_requeue}/{_DEPLOY_LOCK_MAX_REQUEUE} "
                            f"(holder={_holder})"
                        )
                        await self._save_to_db()
                    self.status = "running"

            # Phase 5: 푸시 (commit은 Runner가 작업 완료 시 이미 수행)
            # cross-process flock으로 Chat-Direct git 작업과 충돌 방지
            self._log("deploying", "git push 진행 중...")
            await self._save_to_db()
            await self._post_to_chat(
                f"🚀 **[배포 시작]** `{self.job_id}`\n"
                f"승인 완료. git push 후 ops 배포 큐에 등록합니다..."
            )

            from app.core.git_lock import git_project_lock
            try:
                async with git_project_lock(self.project, timeout=60):
                    push_result = await self._ssh_command("git push")
                self._log("push_done", f"push 완료: {push_result[:200]}")
                await self._save_to_db()
            except Exception as _push_err:
                logger.error(f"approve_push_failed: job={self.job_id} err={_push_err}")
                self.status = "error"
                await self._save_to_db()
                await self._post_to_chat(f"❌ **[배포 실패]** `{self.job_id}`\ngit push 실패: {_push_err}")
                await self._notify_push_status("error")
                if _release_deploy_lock:
                    _release_deploy_lock(self.project, self.job_id)
                return {"status": "error", "error": str(_push_err)}

            if self.project == "AADS":
                release_sha = (await self._ssh_command("git rev-parse --short=12 HEAD", timeout=10, retries=1)).strip()
                if not release_sha or release_sha.startswith("[ERROR"):
                    self.status = "error"
                    self.error_msg = f"release_sha 확인 실패: {release_sha}"
                    await self._save_to_db()
                    await self._post_to_chat(f"❌ **[배포 큐 등록 실패]** `{self.job_id}`\n{self.error_msg}")
                    await self._notify_push_status("error")
                    return {"status": "error", "error": self.error_msg}

                queue_result = await _queue_aads_deploy_after_push(self, release_sha)
                self.phase = "deploy_queued"
                self.status = "done"
                self.review_feedback = (
                    f"AADS deploy queued: deploy_run_id={queue_result.get('deploy_run_id')} "
                    f"release_sha={queue_result.get('release_sha')}"
                )
                await self._save_to_db()
                await self._post_to_chat(
                    f"✅ **[Pipeline Runner 완료 — 배포 큐 등록]** `{self.job_id}`\n"
                    f"커밋/푸시 완료 후 AADS blue-green 배포를 ops 큐에 등록했습니다.\n"
                    f"- deploy_run_id: `{queue_result.get('deploy_run_id')}`\n"
                    f"- release_sha: `{queue_result.get('release_sha')}`\n"
                    f"- queue_position: `{queue_result.get('queue_position')}`\n"
                    f"- deduplicated: `{queue_result.get('deduplicated')}`\n\n"
                    f"배포 완료 인증은 `/api/v1/ops/deploy/status`와 push 알림으로 이어서 확인합니다."
                )
                await self._notify_push_status("done")
                return {
                    "status": "done",
                    "phase": "deploy_queued",
                    "deploy_run_id": queue_result.get("deploy_run_id"),
                    "release_sha": queue_result.get("release_sha"),
                    "worker": queue_result.get("worker"),
                }

            # 서비스 재시작
            restart_cmd = _RESTART_CMD.get(self.project, "")

            # ★ AADS 자기수정 안전장치: 재시작 전에 모든 상태를 DB에 선저장
            if self.project == "AADS" and restart_cmd:
                self._log("aads_pre_restart", "AADS 자기수정 감지 — 재시작 전 상태 선저장")
                self.phase = "restarting"
                await self._save_to_db()
                # 완료 보고를 재시작 전에 채팅방에 미리 삽입
                await self._post_to_chat(
                    f"⚠️ **[AADS 자기수정 — 재시작]** `{self.job_id}`\n"
                    f"AADS 서비스를 재시작합니다. 잠시 연결이 끊길 수 있습니다.\n"
                    f"재시작 후 자동으로 검증을 진행합니다."
                )
                # 재시작 실행 — 디바운스로 연속 배포 시 한 번만 재시작
                await _debounced_aads_restart(self)
                # M4: 재시작 후 health polling (sleep 대신)
                for _poll in range(15):  # 최대 30초 (2초 × 15)
                    await asyncio.sleep(2)
                    _health = await self._ssh_command(
                        "curl -sf http://localhost:8080/health 2>/dev/null && echo OK || echo WAIT",
                        timeout=5, retries=1,
                    )
                    if _poll % 5 == 4:
                        await self._save_to_db()
                    if "OK" in _health:
                        break
                else:
                    logger.warning(f"pipeline_c job={self.job_id} AADS health poll timeout after 30s")

                # 복귀 확인: health check
                verify = await self._final_verify()
                self._log("done", f"최종 완료: {verify['summary']}")
                self.status = "done"
                await self._save_to_db()
                await self._post_to_chat(
                    f"✅ **[Pipeline Runner 완료 — AADS 자기수정]** `{self.job_id}`\n"
                    f"커밋: {verify.get('last_commit', 'N/A')}\n"
                    f"Health: {verify.get('health', 'N/A')[:200]}\n"
                    f"에러: {verify.get('errors', '없음')[:200] or '없음'}\n\n"
                    f"**결과: {verify['summary']}**"
                )
                await self._notify_push_status("done")
                # ★ AADS 프론트엔드(dashboard) 배포 후 QA 자동 실행
                await self._run_frontend_qa_if_needed()

                if _release_deploy_lock:
                    _release_deploy_lock(self.project, self.job_id)
                return {
                    "status": "done",
                    "summary": verify["summary"],
                    "health": verify.get("health", ""),
                    "errors": verify.get("errors", ""),
                }

            # 일반 프로젝트 재시작
            if restart_cmd:
                self._log("restarting", f"서비스 재시작: {restart_cmd}")
                await self._save_to_db()
                await self._ssh_command(restart_cmd)
                await asyncio.sleep(5)  # 재시작 대기

            # Phase 6: 최종 검증
            self._log("verifying", "최종 검증 중...")
            verify = await self._final_verify()

            # Phase 7: 완료
            self._log("done", f"최종 완료: {verify['summary']}")
            self.status = "done"
            await self._save_to_db()

            # Phase 7b: 중앙 배포 원장에 등록 (비-AADS)
            _deploy_run_id = None
            try:
                _last_commit_line = (verify.get("last_commit") or "").strip()
                _release_sha = _last_commit_line.split()[0] if _last_commit_line else ""
                if _release_sha and len(_release_sha) >= 7:
                    from app.core.db_pool import get_pool
                    from app.services.deploy_observability import register_external_deploy
                    _pool = get_pool()
                    async with _pool.acquire() as _conn:
                        _ext_row = await register_external_deploy(
                            _conn,
                            project=self.project,
                            release_sha=_release_sha,
                            runner_job_id=self.job_id,
                            status="success",
                            phase="completed",
                            metadata={
                                "chat_session_id": self.chat_session_id,
                                "verify_summary": verify.get("summary", ""),
                            },
                        )
                        _deploy_run_id = _ext_row.get("id")
                    self._log("deploy_ledger", f"중앙 원장 등록: deploy_run_id={_deploy_run_id}")
            except Exception as _ledger_err:
                logger.warning(f"pipeline_c_external_deploy_register job={self.job_id}: {_ledger_err}")

            # 채팅방에 최종 완료 보고
            await self._post_to_chat(
                f"✅ **[Pipeline Runner 완료]** `{self.job_id}`\n"
                f"프로젝트: **{self.project}**\n"
                f"커밋: {verify.get('last_commit', 'N/A')}\n"
                f"Health: {verify.get('health', 'N/A')[:200]}\n"
                f"에러: {verify.get('errors', '없음')[:200] or '없음'}\n\n"
                f"**결과: {verify['summary']}**"
            )
            await self._notify_push_status("done")

            # AADS-1864: 매니저 AI에 QA 자동 보고
            try:
                from app.api.qa import auto_report_on_completion
                await auto_report_on_completion(
                    job_id=self.job_id,
                    project=self.project,
                    summary=verify.get("summary", ""),
                    checklist_results={
                        "service_running": "OK" in verify.get("health", ""),
                        "error_log_zero": not verify.get("errors"),
                        "health_check": verify.get("summary", "").startswith("OK"),
                    },
                )
            except Exception as e:
                logger.warning(f"pipeline_c_qa_auto_report_error job={self.job_id}: {e}")

            # ★ AADS 프론트엔드(dashboard) 배포 후 QA 자동 실행
            await self._run_frontend_qa_if_needed()

            if _release_deploy_lock:
                _release_deploy_lock(self.project, self.job_id)
            return {
                "status": "done",
                "summary": verify["summary"],
                "health": verify.get("health", ""),
                "errors": verify.get("errors", ""),
            }

        except Exception as e:
            logger.exception(f"pipeline_c_approve_error job={self.job_id}")
            self._log("error", f"배포 중 오류: {e}")
            self.status = "error"
            self.error_msg = str(e)
            self.review_feedback = f"ERROR: 배포 중 예외 — {str(e)[:300]}"
            await self._post_to_chat(
                f"❌ **[배포 오류]** `{self.job_id}`\n{str(e)[:500]}"
            )
            await self._save_to_db()
            await self._notify_push_status("error")
            await self._trigger_ai_reaction(
                f"[시스템] Pipeline Runner 배포 작업 `{self.job_id}` (프로젝트: {self.project})에서 오류가 발생했습니다.\n"
                f"오류: {str(e)[:300]}\n\n"
                f"CEO에게 오류 원인과 해결 방안을 간단히 보고해주세요."
            )
            if _release_deploy_lock:
                _release_deploy_lock(self.project, self.job_id)
            return {"error": str(e)}

    async def _run_frontend_qa_if_needed(self):
        """AADS/GO100 프로젝트 프론트엔드 변경 시 BG 배포 자동 실행."""
        # GO100: frontend/ 변경 시 contabo14 BG 배포 트리거
        if self.project == "GO100":
            if "frontend/" not in (self.git_diff or ""):
                return
            try:
                self._log("go100_frontend_deploy", "GO100 frontend/ 변경 감지 — contabo14 BG 배포 트리거...")
                await self._post_to_chat(
                    f"🔨 **[GO100 프론트 배포 시작]** `{self.job_id}`\n"
                    f"frontend/ 변경 감지. Blue-Green 배포를 실행합니다..."
                )
                _result = await self._ssh_command(
                    "bash scripts/deploy_frontend_blue_green.sh --apply",
                    timeout=360,
                )
                _ok = any(kw in _result for kw in ["배포 성공", "완료", "active", "SUCCESS"])
                self._log("go100_frontend_deploy_done", f"GO100 프론트 배포: {_result[-300:]}")
                await self._post_to_chat(
                    f"{'✅' if _ok else '⚠️'} **[GO100 프론트 배포 {'완료' if _ok else '확인 필요'}]** `{self.job_id}`\n"
                    f"{_result[-200:]}"
                )
            except Exception as _e:
                logger.warning(f"pipeline_c_go100_frontend_deploy_error job={self.job_id}: {_e}")
            return

        if self.project != "AADS":
            return
        _has_dash_diff = "aads-dashboard/" in (self.git_diff or "")
        if not _has_dash_diff:
            try:
                _dash_ts = (await self._ssh_command(
                    "git -C /root/aads/aads-dashboard log -1 --format=%ct"
                )).strip()
                import time as _time_mod
                if abs(_time_mod.time() - int(_dash_ts)) > 3600:
                    return
                self._log("frontend_deploy", "git_diff에 dashboard 경로 없지만 최근 커밋 감지 — 배포 진행")
            except Exception:
                return

        try:
            self._log("frontend_deploy", "프론트엔드(dashboard) 변경 감지 — 대시보드 BG 배포 시작...")
            await self._post_to_chat(
                f"🔨 **[대시보드 배포 시작]** `{self.job_id}`\n"
                f"aads-dashboard 변경 감지. Blue-Green 배포를 실행합니다..."
            )
            _dash_deploy_ok = False
            try:
                _dash_result = await self._ssh_command(
                    "bash /root/aads/aads-dashboard/deploy.sh",
                    timeout=300,
                )
                _dash_deploy_ok = "배포 완료" in _dash_result or "배포 성공" in _dash_result or "blue-green" in _dash_result.lower()
                self._log("frontend_deploy_done", f"대시보드 배포 완료: {_dash_result[-300:]}")
                await self._post_to_chat(
                    f"{'✅' if _dash_deploy_ok else '⚠️'} **[대시보드 배포 {'완료' if _dash_deploy_ok else '결과 확인 필요'}]** `{self.job_id}`\n"
                    f"{_dash_result[-200:]}"
                )
            except Exception as _deploy_err:
                logger.warning(f"pipeline_c_frontend_deploy_error job={self.job_id}: {_deploy_err}")
                await self._post_to_chat(
                    f"⚠️ **[대시보드 배포 실패]** `{self.job_id}`\n"
                    f"오류: {str(_deploy_err)[:300]}\n"
                    f"기존 대시보드 유지. 수동: `bash /root/aads/aads-dashboard/deploy.sh`"
                )

            from app.services.ceo_notify import notify_ceo
            from app.services.qa_pipeline import run_full_qa

            self._log("frontend_qa", "대시보드 배포 후 QA 검증 시작...")
            await self._post_to_chat(
                f"🔍 **[프론트엔드 QA 시작]** `{self.job_id}`\n"
                f"대시보드 배포 후 시각적 QA 검사를 실행합니다..."
            )

            qa_result = await run_full_qa(
                project_id="AADS",
                deploy_url="https://aads.newtalk.kr/",
                pages=["/", "/chat", "/ops"],
                project_context="Pipeline Runner 자동 배포 후 프론트엔드 QA",
            )

            verdict = qa_result.get("verdict", "UNKNOWN")
            is_fail = "FAIL" in verdict

            await self._post_to_chat(
                f"{'❌' if is_fail else '✅'} **[프론트엔드 QA 결과]** `{self.job_id}`\n"
                f"판정: **{verdict}**\n"
                f"디자인 점수: {qa_result.get('design_score', 'N/A')}\n"
                f"테스트: {qa_result.get('test_status', 'N/A')} | "
                f"시각: {qa_result.get('visual_status', 'N/A')}"
            )

            if is_fail:
                await notify_ceo(
                    project_id="AADS",
                    qa_result=qa_result,
                    screenshots=qa_result.get("screenshots"),
                    scorecard=qa_result.get("scorecard"),
                )
                logger.warning(f"pipeline_c_frontend_qa_fail job={self.job_id}: {verdict}")

        except Exception as e:
            logger.warning(f"pipeline_c_frontend_qa_error job={self.job_id}: {e}")

    async def reject(self, reason: str = "") -> dict:
        """거부(세션 AI 또는 CEO) → 변경사항 되돌리기."""
        # H-11: per-job lock to prevent race between concurrent approve/reject calls
        lock = _job_approve_locks.setdefault(self.job_id, asyncio.Lock())
        if lock.locked():
            return {"error": "이미 처리 중입니다 (approve/reject 동시 호출 방지)"}
        async with lock:
            return await self._reject_inner(reason)

    async def _reject_inner(self, reason: str = "") -> dict:
        if self.status != "awaiting_approval":
            return {"error": f"거부 불가 상태: {self.status}"}

        self._log("rejected", f"거부: {reason}")
        # 공유 workdir은 수정하지 않고 이 job의 등록된 runner worktree만 제거한다.
        worktree_path = f"/tmp/aads-wt-{self.job_id}"
        quoted_path = shlex.quote(worktree_path)
        cleanup_cmd = (
            f"if [ ! -e {quoted_path} ]; then echo REJECT_NO_WORKTREE; "
            f"elif [ ! -d {quoted_path} ]; then echo REJECT_CLEANUP_ERROR; "
            f"else _wt_root=$(git -C {quoted_path} rev-parse --show-toplevel 2>/dev/null) "
            f"&& [ \"$_wt_root\" = {quoted_path} ] "
            f"&& git worktree list --porcelain | grep -Fx {shlex.quote('worktree ' + worktree_path)} >/dev/null "
            f"|| {{ echo REJECT_CLEANUP_ERROR; exit 0; }}; "
            f"if git worktree remove --force {quoted_path}; then "
            f"if [ ! -e {quoted_path} ]; then echo REJECT_WORKTREE_REMOVED; "
            f"else echo REJECT_CLEANUP_ERROR; fi; "
            f"elif [ -d {quoted_path} ] "
            f"&& [ \"$(git -C {quoted_path} rev-parse --show-toplevel 2>/dev/null)\" = {quoted_path} ]; then "
            f"rm -rf -- {quoted_path} "
            f"&& {{ if [ ! -e {quoted_path} ]; then echo REJECT_WORKTREE_REMOVED; "
            f"else echo REJECT_CLEANUP_ERROR; fi; }} || echo REJECT_CLEANUP_ERROR; "
            f"else echo REJECT_CLEANUP_ERROR; fi; fi"
        )
        cleanup_result = await self._ssh_command(cleanup_cmd)
        markers = set(cleanup_result.split())
        if "REJECT_NO_WORKTREE" in markers:
            self._log("rejected", "reject_no_worktree — main workdir mutation skipped")
            reject_message = "공유 작업트리는 건드리지 않았습니다."
        elif "REJECT_WORKTREE_REMOVED" in markers:
            reject_message = "변경사항이 원복되었습니다."
        else:
            # SSH/조회/삭제 실패는 성공으로 저장하지 않는다. 재시도할 수 있게 대기 상태를 보존한다.
            self._log("rejected", f"reject_worktree_cleanup_failed: {cleanup_result[:300]}")
            return {"error": "러너 워크트리 확인 또는 정리에 실패했습니다. 거부 상태를 변경하지 않았습니다."}
        self.status = "done"
        self.review_feedback = f"REJECTED: {reason}"
        await self._save_to_db()

        # 채팅방에 실제 정리 결과를 기록
        await self._post_to_chat(
            f"🚫 **[Pipeline Runner 거부]** `{self.job_id}`\n"
            f"사유: {reason or '(미지정)'}\n"
            f"{reject_message}"
        )

        return {"status": "rejected", "message": reject_message}

    # ─── Claude Code 프로세스 종료 헬퍼 ─────────────────────────────────────

    async def _kill_existing_claude_process(self, context: str = "pre-run"):
        """기존 Claude Code 프로세스 완전 종료 후 대기.
        동일 프로젝트 workdir에서 실행 중인 claude 프로세스를 찾아 강제 종료."""
        try:
            # 해당 workdir에서 실행 중인 claude 프로세스 PID 조회
            # [Fix-B] pgrep -f으로 실제 claude 바이너리 탐지 (nohup bash 래퍼 무관)
            # [Fix-E] workdir 기반 프로젝트 격리
            ps_cmd = "pgrep -af 'claude' 2>/dev/null || true"
            ps_out = await self._ssh_command(ps_cmd, timeout=10, retries=1)
            pids = []
            for _line in ps_out.strip().split("\n"):
                _parts = _line.strip().split(None, 1)
                if _parts and _parts[0].isdigit():
                    _cmd_part = _parts[1] if len(_parts) > 1 else ''
                    if self.workdir in _cmd_part or 'claude -p' in _cmd_part:
                        pids.append(_parts[0])

            if not pids:
                # 2차: job별 임시 PID 파일로 조회
                pid_file = f"/tmp/pipeline_c_{self.job_id}.pid"
                ps_out2 = await self._ssh_command(f"cat {pid_file} 2>/dev/null || true", timeout=10, retries=1)
                pids = [p.strip() for p in ps_out2.strip().split("\n") if p.strip().isdigit()]

            if pids:
                logger.warning(
                    f"pipeline_c_kill_existing job={self.job_id} context={context} "
                    f"killing {len(pids)} claude processes: {pids}"
                )
                kill_cmd = "kill -9 " + " ".join(pids) + " 2>/dev/null || true"
                await self._ssh_command(kill_cmd, timeout=10, retries=1)
                # 프로세스 완전 종료 대기
                await asyncio.sleep(3)
                logger.info(f"pipeline_c_kill_existing job={self.job_id} done, waited 3s")
            else:
                logger.debug(f"pipeline_c_kill_existing job={self.job_id} no existing claude processes found")
        except Exception as e:
            logger.warning(f"pipeline_c_kill_existing error job={self.job_id}: {e}")

    # ─── Claude Code CLI 실행 ───────────────────────────────────────────────

    async def _run_claude_code(self, instruction: str, continue_session: bool) -> dict:
        """
        SSH로 원격 서버의 Claude Code CLI 실행.

        동작 방식: nohup 분리 실행 + 폴링
        1. 원격 서버에서 nohup으로 Claude Code를 백그라운드 실행 (출력 → 임시 파일)
        2. 주기적으로 SSH로 프로세스 완료 여부 확인
        3. 완료되면 출력 파일을 읽어서 반환
        → SSH 연결 끊김, 30분 타임아웃 문제 없음 (최대 2시간 대기)
        """
        # 이전 Claude Code 프로세스 완전 종료 (Session ID 충돌 방지)
        await self._kill_existing_claude_process(
            context="revision" if continue_session else "initial"
        )

        escaped = shlex.quote(instruction)

        # 한도에 걸린 슬롯을 피해 토큰을 고른다. 못 고르면 기존 환경변수로 물러난다.
        _runner_token = await _resolve_runner_oauth_token()
        _runner_token_export = (
            f"export CLAUDE_CODE_OAUTH_TOKEN={shlex.quote(_runner_token)}; "
            if _runner_token
            else "export CLAUDE_CODE_OAUTH_TOKEN=${ANTHROPIC_AUTH_TOKEN:-$API_KEY_1}; "
        )
        # locale + API 키 주입 (locale 미설정 시 Claude CLI 경고→exit=137 방지)
        api_key_setup = (
            "export LANG=en_US.UTF-8; export LC_ALL=en_US.UTF-8; export LANGUAGE=en_US:en; "
            "export MANPATH=; "  # manpath locale 경고 억제
            "source ~/.claude/api_keys.env 2>/dev/null; "
            f"{_runner_token_export}"
            "unset ANTHROPIC_API_KEY 2>/dev/null; "
            "unset ANTHROPIC_BASE_URL 2>/dev/null; "  # LiteLLM proxy로 라우팅 방지 → 직접 Anthropic API 사용
        )

        # 고유 출력 파일 경로
        out_file = f"/tmp/pipeline_c_{self.job_id}.out"
        err_file = f"/tmp/pipeline_c_{self.job_id}.err"
        pid_file = f"/tmp/pipeline_c_{self.job_id}.pid"
        done_file = f"/tmp/pipeline_c_{self.job_id}.done"

        try:
            # Step 1: 분리 실행 시작 — 매 시도마다 새 session-id + 이전 프로세스 kill
            # SSH 타임아웃 시 nohup 프로세스가 원격에서 살아있을 수 있으므로
            # 재시도 전 반드시 이전 프로세스 kill + 새 UUID 발급
            pid_output = None
            for _detach_attempt in range(3):
                # 매 시도마다 새 session-id 발급 (재시도 시 충돌 방지)
                self.claude_session_id = str(uuid.uuid4())
                # [Fix-D] continue_session 무관하게 항상 새 세션으로 실행
                # '--session-id -c' 조합은 Claude CLI 오류 유발 → 플래그 제거
                # 재지시 시 이전 컨텍스트는 instruction 텍스트에 포함됨
                _cli_model = await _resolve_cli_model_allowed(self.model)
                _model_flag = f" --model {shlex.quote(_cli_model)}" if _cli_model else ""
                claude_cmd = (
                    f"claude -p --output-format text"
                    f"{_model_flag} "
                    f"{escaped}"
                )
                encoded_cmd = base64.b64encode(
                    f'{claude_cmd} > {out_file} 2> {err_file}; echo $? > {done_file}'.encode()
                ).decode()
                detach_cmd = (
                    f"{api_key_setup}"
                    f"cd {shlex.quote(self.workdir)} && "
                    f"nohup bash -c \"$(echo {encoded_cmd} | base64 -d)\" "
                    f"> /dev/null 2>&1 & echo $!"
                )
                # retries=1: nohup 명령은 재시도 금지 (내부에서 직접 재시도 관리)
                pid_output = await self._ssh_command(detach_cmd, timeout=15, retries=1)
                if pid_output.strip().isdigit():
                    break  # 성공
                # 실패 시: 이전 시도에서 살아있을 수 있는 프로세스 kill 후 재시도
                logger.warning(
                    f"pipeline_c detach_attempt={_detach_attempt+1}/3 failed: {pid_output[:100]}, "
                    f"killing existing + retrying with new session-id"
                )
                await self._kill_existing_claude_process(context=f"detach_retry_{_detach_attempt+1}")
                await asyncio.sleep(2)
            remote_pid = pid_output.strip()
            if not remote_pid.isdigit():
                # 분리 실행 실패 시 직접 실행으로 폴백
                logger.warning(f"pipeline_c detach failed: {pid_output[:200]}, falling back to direct exec")
                return await self._run_claude_code_direct(instruction, continue_session)

            self._log("claude_code_detached", f"원격 분리 실행 시작 (PID={remote_pid})")

            # 채팅방에 진행 상황 보고
            await self._post_to_chat(
                f"⏳ **[작업 실행 중]** `{self.job_id}`\n"
                f"Claude Code가 원격 서버에서 실행 중입니다 (PID={remote_pid}).\n"
                f"최대 {_get_timeout_for_job(self) // 60}분까지 대기하며, 30초마다 상태를 확인합니다."
            )

            # Step 2: 폴링으로 완료 대기 (P1-1: 동적 타임아웃)
            _job_timeout = _get_timeout_for_job(self)
            elapsed = 0
            last_report = 0
            while elapsed < _job_timeout:
                await asyncio.sleep(_CLAUDE_POLL_INTERVAL)
                elapsed += _CLAUDE_POLL_INTERVAL

                # .done 파일 존재 확인 = 작업 완료
                check = await self._ssh_command(f"cat {done_file} 2>/dev/null || echo RUNNING", timeout=10)
                check = check.strip()

                if check != "RUNNING":
                    # 완료! 출력 읽기
                    exit_code = int(check) if check.isdigit() else -1
                    output = await self._ssh_command(f"tail -c 50000 {out_file} 2>/dev/null", timeout=15)
                    err = await self._ssh_command(f"cat {err_file} 2>/dev/null", timeout=10)

                    # 임시 파일 정리
                    await self._ssh_command(
                        f"rm -f {out_file} {err_file} {pid_file} {done_file}", timeout=5
                    )

                    if exit_code != 0 and not output.strip():
                        return {"error": f"exit={exit_code}: {err[:500]}", "output": ""}

                    self._log("claude_code_complete", f"완료 (exit={exit_code}, {len(output)}자, {elapsed}초)")
                    return {
                        "output": output[-_MAX_OUTPUT_CHARS:],
                        "exit_code": exit_code,
                        "error": None,
                    }

                # 10분마다 진행 상황 보고
                if elapsed - last_report >= 600:
                    last_report = elapsed
                    minutes = elapsed // 60
                    # 프로세스가 아직 살아있는지 확인
                    alive = await self._ssh_command(f"kill -0 {remote_pid} 2>&1 && echo ALIVE || echo DEAD", timeout=5)
                    if "DEAD" in alive:
                        # 프로세스 죽었는데 .done 없음 → 비정상 종료
                        output = await self._ssh_command(f"tail -c 50000 {out_file} 2>/dev/null", timeout=15)
                        err = await self._ssh_command(f"cat {err_file} 2>/dev/null", timeout=10)
                        await self._ssh_command(f"rm -f {out_file} {err_file} {pid_file} {done_file}", timeout=5)
                        return {"error": f"프로세스 비정상 종료 (PID={remote_pid}): {err[:500]}", "output": output[-_MAX_OUTPUT_CHARS:]}

                    await self._post_to_chat(
                        f"⏳ **[작업 진행 중]** `{self.job_id}` — {minutes}분 경과\n"
                        f"Claude Code가 계속 실행 중입니다 (PID={remote_pid})."
                    )

            # 최대 대기 시간 초과
            await self._ssh_command(f"kill {remote_pid} 2>/dev/null; rm -f {out_file} {err_file} {pid_file} {done_file}", timeout=5)
            return {"error": f"Claude Code 최대 대기시간 초과 ({_job_timeout // 60}분, size={self.size})", "output": ""}

        except Exception as e:
            return {"error": str(e), "output": ""}

    async def _run_claude_code_direct(self, instruction: str, continue_session: bool) -> dict:
        """직접 실행 폴백 (분리 실행 불가 시)."""
        # 이전 Claude Code 프로세스 완전 종료 (Session ID 충돌 방지)
        await self._kill_existing_claude_process(context="direct-fallback")

        escaped = shlex.quote(instruction)

        # 항상 새 session-id 발급 ("Session ID already in use" 충돌 근본 방지)
        self.claude_session_id = str(uuid.uuid4())
        _cli_model = await _resolve_cli_model_allowed(self.model)
        _model_flag = f" --model {shlex.quote(_cli_model)}" if _cli_model else ""
        # [Fix D-2] continue_session 분기 제거 - 항상 새 세션
        claude_cmd = (
            f"claude -p --output-format text"
            f"{_model_flag} "
            f"--session-id {self.claude_session_id} "
            f"{escaped}"
        )

        # 한도에 걸린 슬롯을 피해 토큰을 고른다. 못 고르면 기존 환경변수로 물러난다.
        _runner_token = await _resolve_runner_oauth_token()
        _runner_token_export = (
            f"export CLAUDE_CODE_OAUTH_TOKEN={shlex.quote(_runner_token)}; "
            if _runner_token
            else "export CLAUDE_CODE_OAUTH_TOKEN=${ANTHROPIC_AUTH_TOKEN:-$API_KEY_1}; "
        )
        api_key_setup_direct = (
            "export LANG=en_US.UTF-8; export LC_ALL=en_US.UTF-8; export LANGUAGE=en_US:en; "
            "export MANPATH=; "
            "source ~/.claude/api_keys.env 2>/dev/null; "
            f"{_runner_token_export}"
            "unset ANTHROPIC_API_KEY 2>/dev/null; "
            "unset ANTHROPIC_BASE_URL 2>/dev/null; "  # LiteLLM proxy로 라우팅 방지
        )
        full_cmd = f"{api_key_setup_direct}cd {shlex.quote(self.workdir)} && {claude_cmd}"

        proc = None
        try:
            if self.server == "localhost":
                proc = await asyncio.create_subprocess_shell(
                    full_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            else:
                proc = await asyncio.create_subprocess_exec(
                    "ssh", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=no",
                    "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
                    "-p", self.ssh_port,
                    f"root@{self.server}", full_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )

            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=_CLAUDE_TIMEOUT
            )
            output = stdout.decode("utf-8", errors="replace")
            err = stderr.decode("utf-8", errors="replace")

            if proc.returncode != 0 and not output.strip():
                return {"error": f"exit={proc.returncode}: {err[:500]}", "output": ""}

            return {
                "output": output[-_MAX_OUTPUT_CHARS:],
                "exit_code": proc.returncode,
                "error": None,
            }

        except asyncio.TimeoutError:
            if proc and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            return {"error": f"Claude Code 타임아웃 ({_CLAUDE_TIMEOUT}초)", "output": ""}
        except Exception as e:
            return {"error": str(e), "output": ""}

    async def _run_codex_cli(self, instruction: str, override_model: str = "") -> dict:
        """Codex CLI 실행. ChatGPT Plus OAuth 기반."""
        await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
        codex_model = override_model or _mr.role_scalar("runner_codex_default_model")
        if not _is_codex_model_allowed(codex_model):
            codex_model = _mr.role_scalar("runner_codex_default_model")
            logger.warning("pipeline_c_codex_invalid_model job=%s model=%s -> %s", self.job_id, override_model, codex_model)

        self.actual_model = f"codex:{codex_model}"
        self._log("codex_runner", f"Codex CLI 시작 (project={self.project}, model={codex_model})")

        cmd_parts = [
            "codex",
            "exec",
            "--sandbox",
            "workspace-write",
            "--ephemeral",
            "-C",
            self.workdir,
        ]
        if codex_model != "default":
            cmd_parts.extend(["-m", codex_model])
        cmd_parts.append(instruction)

        proc = None
        try:
            # host.docker.internal은 "로컬"이 아니라 컨테이너 밖의 호스트다.
            # codex 바이너리(/usr/bin/codex)와 workdir(/root/aads/aads-server)은
            # 호스트에만 있어서 컨테이너 안에서 직접 exec 하면 [Errno 2]로 즉사한다.
            # 같은 이유로 _ssh_command/_run_claude_code_direct는 localhost만 로컬로 본다.
            if self.server == "localhost":
                proc = await asyncio.create_subprocess_exec(
                    *cmd_parts,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            else:
                remote_cmd = "cd {workdir} && {cmd}".format(
                    workdir=shlex.quote(self.workdir),
                    cmd=" ".join(shlex.quote(part) for part in cmd_parts),
                )
                proc = await asyncio.create_subprocess_exec(
                    "ssh", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=no",
                    "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
                    "-p", self.ssh_port,
                    f"root@{self.server}", remote_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )

            timeout = _get_timeout_for_job(self)
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            output = stdout.decode("utf-8", errors="replace")
            err = stderr.decode("utf-8", errors="replace")

            if proc.returncode != 0:
                return {"error": f"Codex exit={proc.returncode}: {(err or output)[:500]}", "output": output[-_MAX_OUTPUT_CHARS:]}

            if output.lstrip().startswith(("FAILED:", "ERROR:")):
                return {"error": output[:500], "output": output[-_MAX_OUTPUT_CHARS:]}

            self._log("codex_runner_done", f"Codex 완료 ({len(output)}자, model={codex_model})")
            return {"output": output[-_MAX_OUTPUT_CHARS:], "exit_code": proc.returncode, "error": None}
        except asyncio.TimeoutError:
            if proc and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            return {"error": f"Codex 타임아웃 ({_get_timeout_for_job(self) // 60}분)", "output": ""}
        except Exception as e:
            return {"error": f"Codex 오류: {e}", "output": ""}

    async def _run_antigravity_cli(self, instruction: str, override_model: str = "") -> dict:
        """Antigravity CLI (agy) 실행. Google Pro OAuth 기반."""
        await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
        raw_model = (override_model or "antigravity-pro").strip()
        if raw_model.startswith("antigravity:"):
            raw_model = raw_model.split(":", 1)[1].strip()
        if raw_model in ("antigravity-pro", ""):
            agy_model = _mr.role_scalar("antigravity_pro_cli_model")
        elif raw_model in ("antigravity", "antigravity-flash"):
            agy_model = _mr.role_scalar("antigravity_flash_cli_model")
        else:
            agy_model = raw_model

        self.actual_model = f"antigravity:{agy_model}"
        self._log("antigravity_runner", f"Antigravity CLI 시작 (project={self.project}, model={agy_model})")

        cmd_parts = [
            "/usr/bin/agy",
            "--print",
            "--trust",
            "--workspace",
            self.workdir,
            "--model",
            agy_model,
            instruction,
        ]

        proc = None
        try:
            if self.server == "localhost":
                proc = await asyncio.create_subprocess_exec(
                    *cmd_parts,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            else:
                remote_cmd = "cd {workdir} && {cmd}".format(
                    workdir=shlex.quote(self.workdir),
                    cmd=" ".join(shlex.quote(part) for part in cmd_parts),
                )
                proc = await asyncio.create_subprocess_exec(
                    "ssh", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=no",
                    "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
                    "-p", self.ssh_port,
                    f"root@{self.server}", remote_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )

            timeout = _get_timeout_for_job(self)
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            output = stdout.decode("utf-8", errors="replace")
            err = stderr.decode("utf-8", errors="replace")

            if proc.returncode != 0:
                return {"error": f"Antigravity exit={proc.returncode}: {(err or output)[:500]}", "output": output[-_MAX_OUTPUT_CHARS:]}

            if output.lstrip().startswith(("FAILED:", "ERROR:")):
                return {"error": output[:500], "output": output[-_MAX_OUTPUT_CHARS:]}

            self._log("antigravity_runner_done", f"Antigravity 완료 ({len(output)}자, model={agy_model})")
            return {"output": output[-_MAX_OUTPUT_CHARS:], "exit_code": proc.returncode, "error": None}
        except asyncio.TimeoutError:
            if proc and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            return {"error": f"Antigravity 타임아웃 ({_get_timeout_for_job(self) // 60}분)", "output": ""}
        except Exception as e:
            return {"error": f"Antigravity 오류: {e}", "output": ""}

    # ─── AADS-234: LiteLLM Runner 폴백 ─────────────────────────────────────

    async def _run_litellm_fallback(self, instruction: str, override_model: str = "") -> dict:
        """LiteLLM Runner 실행. AADS: 로컬 | GO100/KIS/SF/NTV2: SSH 원격 실행.
        override_model: CEO가 직접 지정한 모델명 (비어있으면 size 기반 자동 선택)."""
        model = override_model or _LITELLM_FALLBACK_MODELS.get(self.size, "minimax-m2.7")
        is_remote = self.server not in ("localhost", "host.docker.internal")

        self._log("litellm_fallback", f"LiteLLM Runner 시작 (project={self.project}, model={model}, remote={is_remote})")
        await self._post_to_chat(
            f"🔄 **[LiteLLM Runner]** `{self.job_id}`\n"
            f"프로젝트: **{self.project}** | 모델: **{model}**"
        )

        escaped_instruction = shlex.quote(instruction)
        escaped_workdir = shlex.quote(self.workdir)

        if is_remote:
            # GO100/KIS/SF/NTV2: SSH 원격 실행
            runner_path = _LITELLM_RUNNER_PATH.get(self.project)
            if not runner_path:
                return {"error": f"LiteLLM Runner 미지원 프로젝트: {self.project}", "output": ""}
            litellm_key = os.getenv("LITELLM_MASTER_KEY", "")
            cmd_on_remote = (
                f"LITELLM_MASTER_KEY={shlex.quote(litellm_key)} "
                f"/root/litellm-venv/bin/python3 {runner_path} "
                f"--model {model} "
                f"-i {escaped_instruction} "
                f"-w {escaped_workdir}"
            )
            try:
                output = await self._ssh_command(cmd_on_remote, timeout=_get_timeout_for_job(self))
                self.actual_model = model  # litellm: 접두사 없이 정식명 저장
                self._log("litellm_fallback_done", f"LiteLLM 완료 ({len(output)}자, model={model}, SSH)")
                return {"output": output[-_MAX_OUTPUT_CHARS:], "exit_code": 0, "error": None}
            except asyncio.TimeoutError:
                return {"error": f"LiteLLM SSH 타임아웃 ({_get_timeout_for_job(self) // 60}분)", "output": ""}
            except Exception as e:
                return {"error": f"LiteLLM SSH 오류: {e}", "output": ""}
        else:
            # AADS: 로컬 컨테이너 내부 실행
            cmd = (
                f"python3 /app/scripts/litellm_runner.py "
                f"--model {model} "
                f"-i {escaped_instruction} "
                f"-w {escaped_workdir}"
            )
            proc = None
            try:
                proc = await asyncio.create_subprocess_shell(
                    cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                timeout = _get_timeout_for_job(self)
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
                output = stdout.decode("utf-8", errors="replace")
                err = stderr.decode("utf-8", errors="replace")
                if proc.returncode != 0 and not output.strip():
                    return {"error": f"LiteLLM exit={proc.returncode}: {err[:500]}", "output": ""}
                self.actual_model = model  # litellm: 접두사 없이 정식명 저장
                self._log("litellm_fallback_done", f"LiteLLM 완료 ({len(output)}자, model={model})")
                return {"output": output[-_MAX_OUTPUT_CHARS:], "exit_code": proc.returncode, "error": None}
            except asyncio.TimeoutError:
                if proc and proc.returncode is None:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:
                        pass
                return {"error": f"LiteLLM 타임아웃 ({_get_timeout_for_job(self) // 60}분)", "output": ""}
            except Exception as e:
                return {"error": f"LiteLLM 오류: {e}", "output": ""}

    async def _run_model_candidate(self, instruction: str, model_spec: str) -> dict:
        """모델 스펙 접두사에 따라 실행기 선택."""
        await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
        spec = (model_spec or "").strip()
        if not spec:
            return {"error": "빈 모델 스펙", "output": ""}

        if spec == "litellm":
            spec = _CLAUDE_MODEL_BY_SIZE.get(self.size, _mr.role_scalar("runner_default_claude_model"))

        if spec == "claude":
            spec = _CLAUDE_MODEL_BY_SIZE.get(self.size, _mr.role_scalar("runner_default_claude_model"))

        if spec.startswith("codex:"):
            self._log("model_attempt", f"DB 모델 시도: {spec}")
            return await self._run_codex_cli(instruction, override_model=spec.split(":", 1)[1] or _mr.role_scalar("runner_codex_default_model"))

        if (
            spec.startswith("antigravity")
            or spec.startswith(tuple(_mr.role_list("runner_antigravity_prefixes")))
            or spec in _mr.role_list("runner_antigravity_direct_models")
        ):
            self._log("model_attempt", f"DB 모델 시도: {spec}")
            return await self._run_antigravity_cli(instruction, override_model=spec)

        if spec.startswith("litellm:"):
            self._log("model_attempt", f"DB 모델 시도: {spec}")
            return await self._run_litellm_fallback(instruction, override_model=spec.split(":", 1)[1] or _LITELLM_FALLBACK_MODELS.get(self.size, "groq-llama-70b"))

        self._log("model_attempt", f"DB 모델 시도: {spec}")
        try:
            self.model = await resolve_executable_claude_model(_normalize_claude_cli_model(spec))
        except ValueError as exc:
            return {"error": str(exc), "output": ""}
        # Text-output runner has no provider model receipt. Keep this distinct
        # from a verified actual model; exact launch model is in the audit log.
        self.actual_model = "unverified"
        self._log("model_contract", f"requested_model={spec} cli_model={self.model} verification=cli_argument_only")
        return await self._run_claude_code(instruction, continue_session=False)

    # ─── 기존 구현 보존 자기감사 trace ───────────────────────────────────────

    async def _trace_runner(
        self,
        run_type: str,
        *,
        input_summary: str = "",
        output_summary: str = "",
        metadata: Optional[dict] = None,
        error: Optional[str] = None,
        started_at: Optional[float] = None,
    ) -> None:
        """러너 자기감사 증거를 ohvis_harness_traces에 남긴다 (비치명적).

        trace 실패(테이블 없음/풀 미초기화/INSERT 실패)는 삼키며, 러너 진행에는
        어떤 영향도 주지 않는다.
        """
        try:
            from app.services.ohvis_harness_trace import record_trace

            try:
                latency_ms = max(0, int((time.monotonic() - started_at) * 1000)) if started_at is not None else None
            except Exception:  # noqa: BLE001 — 계측 실패는 러너 진행을 막지 않는다
                latency_ms = None

            await record_trace(
                graph_run_id=f"runner:{self.job_id}",
                run_type=run_type,
                project=self.project,
                session_id=self.chat_session_id or None,
                ohvis_task_id=getattr(self, "ohvis_task_id", None),
                input_summary=input_summary,
                output_summary=output_summary,
                metadata={
                    **(metadata or {}),
                    "component": "pipeline_runner",
                    "action": run_type,
                    "job_id": self.job_id,
                    "cycle": self.cycle,
                },
                error=error,
                latency_ms=latency_ms,
            )
        except Exception as exc:  # noqa: BLE001 — 추적은 비치명적
            logger.debug("runner_trace_skipped run_type=%s: %s", run_type, str(exc)[:200])

    async def _trace_task_policy(self) -> None:
        """작업 시작 시 컴파일된 기존 구현 보존 정책을 증거로 남긴다 (비치명적)."""
        try:
            started_at = time.monotonic()
        except Exception:  # noqa: BLE001
            started_at = None
        try:
            from app.services.task_policy_compiler import compile_task_policy

            policy = compile_task_policy(
                project=self.project,
                intent=self.instruction,
            )
            await self._trace_runner(
                "runner_policy",
                input_summary=policy.get("summary") or self.instruction[:200],
                output_summary=(
                    f"risk_tier={policy.get('risk_tier')} "
                    f"approval_required={policy.get('approval_required')} "
                    f"checks={len(policy.get('checklist', []))}"
                ),
                metadata={"policy": policy},
                started_at=started_at,
            )
        except Exception as exc:  # noqa: BLE001 — 정책 추적도 비치명적
            logger.debug("runner_policy_trace_skipped job=%s: %s", self.job_id, str(exc)[:200])

    async def _trace_preservation_audit(self, review: dict) -> None:
        """검수 직후 diff가 기존 구현을 지켰는지 자기감사하고 증거를 남긴다.

        판정 기준은 새로 만들지 않고 `code_reviewer`의 보존 하드 게이트 헬퍼를
        그대로 재사용한다 (해당 모듈은 수정하지 않는다).
        """
        try:
            started_at = time.monotonic()
        except Exception:  # noqa: BLE001
            started_at = None
        try:
            from app.services.code_reviewer import (
                _diff_line_counts,
                _extract_changed_files,
                _extract_instruction_paths,
            )

            audit_diff = self.review_diff or self.git_diff
            additions, deletions = _diff_line_counts(audit_diff)
            changed_files = _extract_changed_files(audit_diff)
            allowed_paths = _extract_instruction_paths(self.instruction)
            out_of_scope = [
                path for path in changed_files
                if not any(path == allowed or path.startswith(f"{allowed}/") for allowed in allowed_paths)
            ] if allowed_paths else []
            deletion_ratio = round(deletions / additions, 3) if additions else None
            heavy_deletion = (additions > 0 and deletions > additions * 0.5) or (additions == 0 and deletions > 0)

            await self._trace_runner(
                "runner_preservation_audit",
                input_summary=f"[{self.cycle}차] {self.instruction[:200]}",
                output_summary=(
                    f"verdict={review.get('verdict')} +{additions}/-{deletions} "
                    f"files={len(changed_files)} out_of_scope={len(out_of_scope)}"
                ),
                metadata={
                    "verdict": review.get("verdict"),
                    "review_summary": str(review.get("summary", ""))[:300],
                    "additions": additions,
                    "deletions": deletions,
                    "deletion_ratio": deletion_ratio,
                    "heavy_deletion": heavy_deletion,
                    "changed_files": changed_files[:40],
                    "allowed_paths": sorted(allowed_paths)[:40],
                    "out_of_scope_files": out_of_scope[:20],
                    "diff_truncated": self.review_diff_truncated,
                    "diff_original_chars": self.review_diff_original_chars or len(audit_diff),
                },
                started_at=started_at,
            )
        except Exception as exc:  # noqa: BLE001 — 자기감사 실패가 러너를 막지 않는다
            logger.debug("runner_preservation_trace_skipped job=%s: %s", self.job_id, str(exc)[:200])

    # ─── AI 검수 ────────────────────────────────────────────────────────────

    async def _ai_review(self) -> dict:
        """AADS AI가 Claude Code 작업 결과를 자동 검수."""
        from app.core.anthropic_client import call_background_llm

        diff_text = self.git_diff[:3000] if self.git_diff else "(변경사항 없음)"
        output_text = self.result_output[:2000] if self.result_output else "(출력 없음)"

        from app.api.canonical_documents import runner_revision_artifacts
        revisions = await runner_revision_artifacts(self.job_id, self.project) if "DOC_AUTO_RESOLVE_OF" in self.instruction else []
        if revisions:
            output_text += "\n등록된 문서 산출물(전체 본문 SHA-256 검증 완료):\n" + json.dumps(revisions, ensure_ascii=False)
            output_text += "\n문서 작업은 등록된 revision을 산출물로 인정하고 key/version/hash/본문을 지시와 대조하세요."

        review_prompt = f"""당신은 코드 리뷰어입니다. Claude Code 작업 결과를 검수하세요.

## 원래 지시
{self.instruction}

## Claude Code 출력 (마지막 부분)
{output_text}

## Git Diff
{diff_text}

## 검수 기준
1. 원래 지시 사항이 정확히 반영됐는가?
2. 명백한 버그가 새로 생기지 않았는가?
3. 코드 변경 또는 이 문서 작업에 등록된 revision 산출물이 없으면 FAIL (작업 미수행)
4. 변경이 지시 범위를 벗어나지 않았는가? 지시서에 명시된 파일 밖 변경은 FAIL
5. 기존 구현을 불필요하게 삭제/대체하지 않았는가? 함수/클래스/API 삭제나 삭제 라인 과다는 FAIL
6. RESULT에 기존 구현 조사표([유지|수정|신규|삭제])와 삭제 사유가 있는가? 누락 시 FAIL

반드시 아래 JSON 형식으로만 응답하세요:
{{"verdict": "PASS 또는 FAIL", "summary": "한줄 요약", "feedback": "수정이 필요한 구체적 내용 (PASS면 빈 문자열)"}}"""

        response_text = ""
        try:
            response_text = await call_background_llm(
                prompt=review_prompt,
                system="코드 리뷰어. JSON으로만 응답.",
                max_tokens=1024,
            )
            # JSON 추출 (5단계 폴백 파싱)
            text = response_text.strip()
            # 1단계: 코드펜스 제거
            if text.startswith("```"):
                text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
            # 2단계: 직접 파싱 시도
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                pass
            # 3단계: JSON 객체 패턴 추출
            import re
            m = re.search(r'\{[\s\S]*\}', text)
            if m:
                try:
                    return json.loads(m.group())
                except json.JSONDecodeError:
                    pass
            # 4단계: 줄 단위에서 JSON 찾기
            for line in text.split("\n"):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        return json.loads(line)
                    except json.JSONDecodeError:
                        continue
            # 5단계: 키워드 기반 verdict 추출
            verdict = "PASS" if any(k in text.upper() for k in ["PASS", "통과", "정상"]) else "FAIL"
            return {"verdict": verdict, "summary": "폴백 파싱으로 verdict 추출", "feedback": text[:500]}
        except (json.JSONDecodeError, Exception) as e:
            logger.error(f"ai_review_parse_failed: {e}, raw={response_text[:300] if response_text else 'N/A'}")
            return {
                "verdict": "DELEGATED",
                "summary": "LLM 검수 호출 실패 — 채팅 AI에게 검수 위임",
                "feedback": "",
                "parse_error": str(e),
            }

    async def _doc_baseline_line_gate(self) -> dict | None:
        """Fail closed before LLM review for marked document revisions."""
        if not re.search(r"(?m)^DOC_AUTO_(?:FIX|RESOLVE)_OF:", self.instruction):
            return None
        reason = "baseline_unavailable"
        try:
            markers = re.findall(
                r"(?m)^DOC_AUTO_(?:FIX|RESOLVE)_OF: (\S+) rev=(\S+)", self.instruction,
            )
            if len(markers) != 1:
                raise ValueError("ambiguous_marker")
            key, revision_id = markers[0]
            from app.core.db_pool import get_pool
            async with get_pool().acquire() as conn:
                baseline = await conn.fetchval(
                    "SELECT r.content FROM pipeline_jobs j "
                    "JOIN project_document_revisions r ON r.tenant_id=j.tenant_id "
                    "AND r.project_key=upper(j.project) "
                    "JOIN project_document_heads h ON h.id=r.head_id "
                    "AND h.tenant_id=r.tenant_id AND h.project_key=r.project_key "
                    "WHERE j.job_id=$1 AND upper(j.project)=$2 "
                    "AND r.id=$3::uuid AND h.document_key=$4",
                    self.job_id, self.project.upper(), revision_id, key,
                )
            if baseline is None:
                raise ValueError("baseline_not_found_or_tenant_mismatch")
            reason = "artifact_unavailable"
            paths = re.findall(r"(?m)^DOC_REVISION_FILE: ([^\n]+)$", self.result_output)
            if not paths:
                raise ValueError("missing_revision_file")
            # Read the job worktree, never a shared main checkout. JSON preserves full text.
            script = (
                "import json,pathlib; "
                f"root=pathlib.Path('/tmp/aads-wt-{self.job_id}').resolve(); "
                f"paths={paths!r}; "
                "files=[(root / p).resolve() for p in paths]; "
                "assert all(not pathlib.Path(p).is_absolute() and root in f.parents "
                "for p,f in zip(paths,files)); "
                "print(json.dumps([f.read_text(encoding='utf-8') for f in files]))"
            )
            raw = await self._ssh_command(
                "python3 -c " + shlex.quote(script), max_output_chars=_MAX_REVIEW_DIFF_CHARS,
            )
            contents = json.loads(raw)
            if not isinstance(contents, list) or len(contents) != len(paths) or not all(isinstance(c, str) for c in contents):
                raise ValueError("invalid_artifact_payload")
            missing = _doc_uncovered_lines(baseline, contents, self.result_output)
            if not missing:
                self._log("doc_baseline_line_coverage", "PASS: all baseline lines covered or declared")
                return None
            reason = "undeclared_missing_lines"
            detail = json.dumps(missing, ensure_ascii=False)
        except Exception as exc:
            detail = type(exc).__name__
        feedback = f"DOC_BASELINE_LINE_COVERAGE: {reason}: {detail}"
        self._log("doc_baseline_line_coverage", feedback)
        return {"verdict": "FAIL", "summary": feedback, "feedback": feedback}

    async def _ai_review_with_retry(self) -> dict:
        """AI 검수를 최대 _MAX_REVIEW_PARSE_RETRIES회 시도.

        LLM 호출/JSON 파싱이 계속 실패(DELEGATED)해도 첫 실패에 바로 review_hold로
        넘기지 않고, 지수 백오프로 재시도한 뒤에만 호출부가 review_hold를 판단하게 한다.
        """
        gate = await self._doc_baseline_line_gate()
        if gate:
            return gate
        review = {"verdict": "DELEGATED", "summary": "검수 미실행", "feedback": ""}
        for attempt in range(1, _MAX_REVIEW_PARSE_RETRIES + 1):
            review = await self._ai_review()
            if review["verdict"] != "DELEGATED":
                return review
            self._log(
                "review_retry",
                f"[{self.cycle}차] AI 검수 실패 ({attempt}/{_MAX_REVIEW_PARSE_RETRIES}) — {review.get('summary', '')}",
            )
            if attempt < _MAX_REVIEW_PARSE_RETRIES:
                await asyncio.sleep(3 * attempt)
        return review

    async def _flag_review_hold(self, review: dict) -> None:
        """review_hold 전이 시 review_flag_category/review_needs_retry/error_detail을 기록.

        migration 141 및 /pipeline/jobs/{job_id}/retry-review 엔드포인트가 이 컬럼들로
        보류 작업을 식별/재검수하므로, 메인 검수 루프에서도 반드시 채워야 review_hold가
        재검수 없이 영구 대기 상태로 남지 않는다.
        """
        try:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE pipeline_jobs
                    SET review_flag_category = 'REVIEW_PARSER_FAILURE',
                        review_needs_retry = TRUE,
                        error_detail = $2,
                        updated_at = NOW()
                    WHERE job_id = $1
                    """,
                    self.job_id,
                    f"review_failed: {_MAX_REVIEW_PARSE_RETRIES}회 재시도 소진 — {review.get('summary', 'REVIEW_PARSER_FAILURE')}"[:500],
                )
        except Exception as e:
            logger.warning(f"flag_review_hold_failed job={self.job_id}: {e}")

    # ─── 최종 검증 ──────────────────────────────────────────────────────────

    async def _final_verify(self) -> dict:
        """배포 후 최종 검증."""
        results = {}

        # health check
        health_cmd = "curl -sf http://localhost:8080/health 2>/dev/null || curl -sf http://localhost:8000/health 2>/dev/null || echo NO_HEALTH_ENDPOINT"
        results["health"] = await self._ssh_command(health_cmd)

        # 에러 로그
        results["errors"] = await self._ssh_command(
            "journalctl --since '3 min ago' --no-pager 2>/dev/null | grep -i error | tail -5"
        )

        # git log (최종 커밋 확인)
        results["last_commit"] = await self._ssh_command("git log --oneline -1")

        all_ok = (
            "error" not in results["health"].lower()
            and not results["errors"].strip()
        )
        results["summary"] = (
            f"{'정상' if all_ok else '확인 필요'} | "
            f"commit: {results['last_commit'].strip()} | "
            f"health: {'OK' if all_ok else results['health'][:100]}"
        )
        return results

    # ─── SSH 유틸 ───────────────────────────────────────────────────────────

    async def _collect_change_diff(self, pre_exec_sha: str = "") -> str:
        """작업 시작 시점 대비 tracked diff + untracked 새 파일 diff (인덱스는 건드리지 않는다)."""
        base = shlex.quote(pre_exec_sha or "HEAD")
        tracked = await self._ssh_command(f"git diff {base}")
        untracked = await self._ssh_command(
            "git ls-files --others --exclude-standard -z | head -z -n 200 "
            "| xargs -0 -r -n1 git diff --no-index -- /dev/null || true"
        )
        parts = [p for p in (tracked, untracked) if p and p.strip()]
        return "\n".join(parts)[:_MAX_DIFF_CHARS]

    async def _collect_full_review_diff(self, pre_exec_sha: str = "") -> tuple[str, bool]:
        """게이트 판정용 전체 diff. (diff, 상한 초과로 잘렸는지).

        _ssh_command 의 기본 출력 상한(_MAX_OUTPUT_CHARS)을 올리고, 상한 초과분은 원격에서
        head -c 로 자른 뒤 잘렸음을 반환한다.
        """
        base = shlex.quote(pre_exec_sha or "HEAD")
        cap = _MAX_REVIEW_DIFF_CHARS + 1
        tracked = await self._ssh_command(
            f"git diff {base} | head -c {cap}", timeout=60, max_output_chars=cap
        )
        untracked = await self._ssh_command(
            "git ls-files --others --exclude-standard -z | head -z -n 200 "
            f"| xargs -0 -r -n1 git diff --no-index -- /dev/null | head -c {cap} || true",
            timeout=60,
            max_output_chars=cap,
        )
        full = "\n".join(p for p in (tracked, untracked) if p and p.strip())
        # head -c 는 바이트 단위라 멀티바이트 문자가 섞이면 문자 수만으로는 상한 도달을 못 알아챈다.
        return full[:_MAX_REVIEW_DIFF_CHARS], len(full.encode("utf-8")) > _MAX_REVIEW_DIFF_CHARS

    async def _refresh_review_diff(self, pre_exec_sha: str = "") -> None:
        """git_diff 와 같은 시점의 전체 diff 를 review_diff 에 보존한다. 실패해도 러너를 막지 않는다."""
        try:
            full, truncated = await self._collect_full_review_diff(pre_exec_sha)
        except Exception as exc:  # noqa: BLE001
            logger.warning("review_diff_collect_failed job=%s: %s", self.job_id, str(exc)[:200])
            full, truncated = "", False
        if "diff --git" not in full:
            # 수집 실패는 잘린 git_diff 로 대체하되, 잘렸는지는 git_diff 길이로 정직하게 남긴다.
            self.review_diff = ""
            self.review_diff_truncated = len(self.git_diff or "") >= _MAX_DIFF_CHARS
            self.review_diff_original_chars = len(self.git_diff or "")
            return
        self.review_diff = full
        self.review_diff_truncated = truncated
        self.review_diff_original_chars = len(full)

    async def _ssh_command(
        self, command: str, timeout: int = 30, retries: int = 0, max_output_chars: int = _MAX_OUTPUT_CHARS
    ) -> str:
        """원격 서버 명령 실행 (내부용, 보안 화이트리스트 없음 — 오케스트레이터 전용).
        M1: SSH 실패 시 지수 백오프 재시도 (retries=0이면 _SSH_MAX_RETRIES 사용)."""
        max_retries = retries or _SSH_MAX_RETRIES
        full_cmd = f"cd {shlex.quote(self.workdir)} && {command}"

        for attempt in range(max_retries):
            proc = None
            try:
                if self.server == "localhost":
                    proc = await asyncio.create_subprocess_shell(
                        full_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                else:
                    proc = await asyncio.create_subprocess_exec(
                        "ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                        "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
                        "-p", self.ssh_port,
                        f"root@{self.server}", full_cmd,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
                out = stdout.decode("utf-8", errors="replace")
                if len(out) > max_output_chars:
                    out = out[-max_output_chars:]
                return out
            except asyncio.TimeoutError:
                if proc and proc.returncode is None:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:
                        pass
                if attempt < max_retries - 1:
                    delay = _SSH_RETRY_BASE_DELAY * (2 ** attempt)
                    logger.warning(f"ssh_retry job={self.job_id} attempt={attempt+1}/{max_retries} timeout={timeout}s delay={delay}s cmd={command[:80]}")
                    await asyncio.sleep(delay)
                    continue
                return f"[TIMEOUT {timeout}s after {max_retries} retries]"
            except Exception as e:
                if attempt < max_retries - 1:
                    delay = _SSH_RETRY_BASE_DELAY * (2 ** attempt)
                    logger.warning(f"ssh_retry job={self.job_id} attempt={attempt+1}/{max_retries} error={e} delay={delay}s")
                    await asyncio.sleep(delay)
                    continue
                return f"[ERROR after {max_retries} retries] {e}"
        return "[ERROR] max retries exhausted"

    # ─── DB 저장 ────────────────────────────────────────────────────────────

    async def _save_to_db(self):
        """현재 상태를 DB에 저장."""
        try:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as conn:
                await conn.execute("""
                    INSERT INTO pipeline_jobs
                        (job_id, chat_session_id, project, instruction, claude_session_id,
                         phase, cycle, max_cycles, status, logs, result_output, git_diff,
                         review_feedback, worker_model, parallel_group, depends_on,
                         actual_model, size, updated_at, completed_at)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,now(),$19)
                    ON CONFLICT (job_id) DO UPDATE SET
                        phase = EXCLUDED.phase,
                        cycle = EXCLUDED.cycle,
                        status = EXCLUDED.status,
                        logs = EXCLUDED.logs,
                        result_output = EXCLUDED.result_output,
                        git_diff = EXCLUDED.git_diff,
                        review_feedback = EXCLUDED.review_feedback,
                        actual_model = EXCLUDED.actual_model,
                        size = EXCLUDED.size,
                        updated_at = now(),
                        completed_at = CASE
                            WHEN EXCLUDED.completed_at IS NOT NULL THEN COALESCE(pipeline_jobs.completed_at, EXCLUDED.completed_at)
                            WHEN EXCLUDED.status NOT IN ('done','error','cancelled','rejected_done') THEN NULL
                            ELSE pipeline_jobs.completed_at
                        END
                """,
                    self.job_id, self.chat_session_id, self.project,
                    self.instruction, self.claude_session_id,
                    self.phase, self.cycle, self.max_cycles, self.status,
                    json.dumps(self.logs, ensure_ascii=False),
                    (self.result_output or "")[:10000],
                    (self.git_diff or "")[:10000],
                    self.review_feedback or "",
                    self.worker_model or None,
                    self.parallel_group or None,
                    self.depends_on or None,
                    self.actual_model or None,
                    getattr(self, "size", "M"),
                    datetime.now() if self.status in _TERMINAL_JOB_STATUSES else None,
                )
            # 작업 완료/실패 이벤트
            if self.status in ("done", "error"):
                try:
                    from app.services.task_logger import emit_task_completed
                    await emit_task_completed(self.job_id, self.status, self.review_feedback or self.error_msg or "")
                except Exception:
                    pass
            if self.status in ("running", "in_progress"):
                await _sync_work_items_running(self.job_id)
            if self.status in _TERMINAL_JOB_STATUSES:
                await _update_linked_goal_state_with_phase(
                    self.job_id, self.status, self.phase,
                )
            if (
                self.status == "done"
                and self.phase not in ("rejected", "cancelled")
                and not self._converge_checked
            ):
                self._converge_checked = True
                try:
                    converge_result = _run_converge_check(
                        self.instruction,
                        self.project,
                        self.git_diff,
                        self.result_output,
                    )
                    if converge_result:
                        logger.info(
                            "pipeline_c_converge_check job=%s result=%s",
                            self.job_id,
                            converge_result,
                        )
                    # AADS_CONVERGE_AUTO_RESUBMIT=1 도입 시 여기서 재제출한다.
                except Exception as converge_error:
                    # 수렴 검사는 완료 상태를 막지 않는 best-effort 훅이다.
                    logger.warning(
                        "pipeline_c_converge_check_error job=%s: %s",
                        self.job_id,
                        converge_error,
                    )
        except Exception as e:
            logger.error(f"pipeline_c_save_db_error job={self.job_id}: {e}")


# ─── 프로젝트 → 세션 자동 매핑 ─────────────────────────────────────────────────

async def _find_recent_session(project: str) -> str:
    """프로젝트의 워크스페이스에서 가장 최근 활성 세션 ID를 찾는다.
    워크스페이스 이름이 [KIS], [NTV2] 형태이므로 `[PROJECT]` 패턴으로 검색.
    MCP / 독립 프로세스 경로에서 pool 미초기화 시 asyncpg 직접 연결로 폴백."""

    async def _query(conn, proj: str) -> str:
        ws_pattern = f"\\[{proj.upper()}\\]%"
        row = await conn.fetchrow(
            """
            SELECT cs.id
            FROM chat_sessions cs
            JOIN chat_workspaces cw ON cs.workspace_id = cw.id
            WHERE cw.name LIKE $1
            ORDER BY cs.updated_at DESC
            LIMIT 1
            """,
            ws_pattern,
        )
        if row:
            return str(row["id"])
        # 폴백: CEO 통합지시 세션 (프로젝트별 워크스페이스 없을 때)
        row = await conn.fetchrow(
            """
            SELECT cs.id
            FROM chat_sessions cs
            JOIN chat_workspaces cw ON cs.workspace_id = cw.id
            WHERE cw.name LIKE '\\[CEO\\]%'
            ORDER BY cs.updated_at DESC
            LIMIT 1
            """,
        )
        return str(row["id"]) if row else ""

    try:
        from app.core.db_pool import get_pool
        try:
            pool = get_pool()
            async with pool.acquire() as conn:
                return await _query(conn, project)
        except RuntimeError:
            # pool 미초기화 (MCP / 독립 프로세스 경로) → 직접 연결
            import os as _os

            import asyncpg as _asyncpg
            db_url = _os.getenv("DATABASE_URL", "")
            if not db_url:
                logger.warning(f"_find_recent_session: pool 없음 + DATABASE_URL 미설정, project={project}")
                return ""
            logger.info(f"_find_recent_session: pool 미초기화, 직접 연결 시도 project={project}")
            _conn = await _asyncpg.connect(db_url)
            try:
                return await _query(_conn, project)
            finally:
                await _conn.close()
    except Exception as e:
        logger.warning(f"_find_recent_session error for {project}: {e}", exc_info=True)
        return ""


# ─── AADS-1864: 검증 체크리스트 ──────────────────────────────────────────────

_VERIFICATION_CHECKLIST_TEMPLATE = """

## STEP 0 기존 구현 조사 (코드 수정 전 필수)
- [ ] 대상 파일의 기존 함수/클래스/엔드포인트/스케줄러/DB 접점 목록을 먼저 확인
- [ ] 각 항목을 [유지 | 수정 | 신규 | 삭제(사유 필수)]로 분류
- [ ] 기존 구현을 새 구현으로 통째 대체하지 않고 필요한 개선분만 반영
- [ ] 삭제가 필요하면 삭제 대상, 호출처 영향, 롤백 방법을 RESULT에 명시
- [ ] 지시서에 명시되지 않은 파일을 변경해야 하면 변경 전 사유를 RESULT에 명시

## 검증 체크리스트 (완료 필수 조건)
- [ ] 구현 목표: (무엇을 구현했는지 1줄 요약)
- [ ] 검증 방법: (curl 명령 또는 URL 또는 UI 셀렉터)
- [ ] 완료 기준: (어떤 응답/결과가 나와야 완료인지)
- [ ] 실패 기준: (이런 결과면 실패로 간주)
- [ ] 서비스 재시작 확인: docker ps → container running
- [ ] 에러 로그 0건: docker logs --since 60s | grep -i error
- [ ] 브라우저 E2E/화면 검증: UI, 로그인, 문서/파일 열람, 차트, 대시보드, 프론트 라우트, 캡처가 필요한 작업은 필수. 아래 절차 수행:
  1. GET /e2e/credentials/e2e-login-url/{PROJECT} → url 획득
  2. browser_navigate(url) → 자동 로그인
  3. browser_navigate(검증 대상 페이지)
  4. browser_snapshot() 또는 browser_screenshot()으로 렌더링 확인
  5. 브라우저 실패 시 HTTP 상태코드/API 헬스체크/프로세스 확인으로 폴백 검증하고 "⚠️ 브라우저 E2E 미실행, API 검증으로 대체" 명시
  6. 화면 검증 필수 작업에서 캡처/스냅샷과 폴백 검증이 모두 없으면 완료 보고 금지

RESULT 파일에 위 체크리스트 항목별 실행 결과를 반드시 포함하세요.
"""


_SPEC_DIR_PATH_PATTERN = re.compile(
    r"docs/specs/(?P<project>[a-z0-9]+(?:-[a-z0-9]+)*)/"
    # 원자 그룹: 없으면 `roadmap.md` 가 `roadma` 로 백트랙되어 룩어헤드를 통과한다.
    r"(?P<slice>(?>[a-z0-9]+(?:-[a-z0-9]+)*))"
    r"(?!\.[A-Za-z0-9])"
)
_SPEC_SLICE_ID_PATTERN = re.compile(
    r"(?<![a-z0-9-])(?P<project>[a-z0-9]+-v\d+)-"
    r"(?P<slice>[a-z0-9]+(?:-[a-z0-9]+)*)(?![a-z0-9-])"
)
_SPEC_VERSION_PATTERN = re.compile(
    r"^<!--\s*spec-version:\s*(?P<version>[^\s>]+)\b[^>]*-->\s*$",
    re.MULTILINE,
)
_ANALYZE_GATE_HEADER = "## ANALYZE GATE 결과 (자동 교차검사, 읽기전용 — AADS-analyze-gate)"
_ANALYZE_GATE_STOP_MESSAGE = (
    "**이 작업은 구현에 착수하지 마라.** 코드/DB/배포를 변경하지 말고 위 목록을 RESULT에 "
    "그대로 옮겨 CEO 결정을 요청하는 보고만 작성하라."
)
_OWNER_RESOLVED_STATUS = "정본 확정(PRD 6절 소유 메뉴와 일치)"


def _find_referenced_spec_dirs(instruction: str) -> list[str]:
    """지시서의 정본 경로 또는 슬라이스 ID를 정규화된 spec 디렉토리로 찾는다."""
    referenced_dirs = {
        f"docs/specs/{match.group('project')}/{match.group('slice')}"
        for match in _SPEC_DIR_PATH_PATTERN.finditer(instruction)
    }
    referenced_dirs.update(
        f"docs/specs/{match.group('project')}/{match.group('slice')}"
        for match in _SPEC_SLICE_ID_PATTERN.finditer(instruction)
    )
    return sorted(referenced_dirs)


def _spec_version(document: str) -> str | None:
    """문서 최상단의 정본 버전을 읽는다. 본문 내 주석은 메타데이터가 아니다."""
    match = _SPEC_VERSION_PATTERN.match(document)
    return match.group("version") if match else None


def _unresolved_owner_slices(instruction: str, project: str) -> list[dict[str, str]]:
    """Return referenced roadmap slices that have not completed converge.

    A roadmap is the machine-enforced boundary for this gate.  Repositories
    without a ``roadmap.md`` keep the existing analyze-gate behaviour, while a
    referenced slice in a roadmap-driven spec set fails closed when the row is
    missing or its status is not ``owner_resolved``.
    """
    if os.getenv("AADS_OWNER_RESOLVED_GATE_ENABLED") == "0":
        return []

    del project  # The canonical spec copy is deployed with this service.
    repository_root = Path(__file__).resolve().parents[2]
    unresolved: list[dict[str, str]] = []
    for relative_dir in _find_referenced_spec_dirs(instruction):
        parts = Path(relative_dir).parts
        if len(parts) != 4:
            continue
        spec_project, slice_name = parts[2], parts[3]
        roadmap_path = repository_root / "docs/specs" / spec_project / "roadmap.md"
        if not roadmap_path.is_file():
            continue

        slice_id = f"{spec_project}-{slice_name}"
        status = ""
        try:
            for line in roadmap_path.read_text(encoding="utf-8").splitlines():
                if not line.lstrip().startswith("|"):
                    continue
                cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
                if len(cells) >= 5 and cells[0].strip("`") == slice_id:
                    status = cells[4]
                    break
        except (OSError, UnicodeError):
            status = "roadmap_read_error"

        if status != _OWNER_RESOLVED_STATUS:
            unresolved.append({
                "spec_dir": relative_dir,
                "slice_id": slice_id,
                "status": status or "roadmap_row_missing",
            })
    return unresolved


def _run_analyze_gate(instruction: str, project: str) -> str:
    """정본 spec/plan/tasks의 미해결 사항을 읽기 전용으로 지시서에 보강한다."""
    if os.getenv("AADS_ANALYZE_GATE_ENABLED") == "0":
        return instruction

    referenced_dirs = _find_referenced_spec_dirs(instruction)
    if not referenced_dirs:
        return instruction

    # project는 기존 러너 호출 계약을 유지한다. 정본은 이 서비스와 함께 배포된 저장소에서만 읽는다.
    del project
    repository_root = Path(__file__).resolve().parents[2]
    findings: list[str] = []
    for relative_dir in referenced_dirs:
        slice_dir = repository_root / relative_dir
        documents: dict[str, str] = {}
        for filename in ("spec.md", "plan.md", "tasks.md"):
            document_path = slice_dir / filename
            try:
                documents[filename] = document_path.read_text(encoding="utf-8")
            except FileNotFoundError:
                findings.append(f"{relative_dir}: {filename} 없음 — 정본화 없이 구현 착수 위험")
            except (OSError, UnicodeError):
                findings.append(f"{relative_dir}: {filename} 읽기 실패")

        spec = documents.get("spec.md", "")
        plan = documents.get("plan.md", "")
        tasks = documents.get("tasks.md", "")
        if "⚠️" in spec:
            findings.append(f"{relative_dir}: 미해결 충돌 표시 발견 — CEO/PM 결정 전 구현 금지")
        if plan and "충돌" in plan and "없음(단일 소유 확인됨)" not in plan:
            findings.append(f"{relative_dir}: 소유권 미확정 기재")
        if "- [ ] ⚠️ 소유권 충돌 해결" in tasks:
            findings.append(f"{relative_dir}: 미해결 선행 작업 존재")

        # 둘 이상 정본이 있을 때만 세 문서 간 버전을 비교한다. 누락 파일은 기존의
        # 정본화 위험 진단으로 처리하고, 헤더 누락만으로는 구현 금지를 만들지 않는다.
        if len(documents) >= 2:
            versions = {
                filename: _spec_version(document)
                for filename, document in documents.items()
            }
            for filename, version in versions.items():
                if version is None:
                    findings.append(f"{relative_dir}: {filename} 버전 메타데이터 없음")
            present_versions = {version for version in versions.values() if version is not None}
            if len(present_versions) > 1:
                findings.append(f"{relative_dir}: 버전 불일치 — CEO/PM 결정 전 구현 금지")

    if not findings:
        return instruction

    gate_result = "\n".join(f"- {finding}" for finding in findings)
    if any("구현 금지" in finding or "위험" in finding for finding in findings):
        gate_result = f"{gate_result}\n\n{_ANALYZE_GATE_STOP_MESSAGE}"
    return f"{instruction.rstrip()}\n\n{_ANALYZE_GATE_HEADER}\n{gate_result}\n"


_CONVERGE_COMPLETION_HEADER_PATTERN = re.compile(r"^##\s*완료\s*기준\s*$")
_CONVERGE_BULLET_PATTERN = re.compile(r"^\s*[-*+]\s+(?:\[[ xX]\]\s*)?(?P<item>.+?)\s*$")
_CONVERGE_ITERATION_PATTERN = re.compile(r"<!--\s*converge-iteration:\s*(\d+)\s*-->")


def _parse_completion_criteria(spec: str) -> list[str]:
    """실제 정본의 ``## 완료 기준`` 불릿만 결정적으로 읽는다."""
    in_completion_section = False
    criteria: list[str] = []
    for line in spec.splitlines():
        if _CONVERGE_COMPLETION_HEADER_PATTERN.match(line.strip()):
            in_completion_section = True
            continue
        if in_completion_section and re.match(r"^#{1,2}\s+", line):
            break
        if not in_completion_section:
            continue
        match = _CONVERGE_BULLET_PATTERN.match(line)
        if match:
            item = match.group("item").strip()
            if item:
                criteria.append(item)
    return criteria


def _criterion_keywords(criterion: str) -> set[str]:
    """완료기준과 산출물의 단순·재현 가능한 키워드 대조용 토큰을 만든다."""
    return {
        token.casefold()
        for token in re.findall(r"[A-Za-z0-9_/-]{2,}|[가-힣]{2,}", criterion)
    }


def _run_converge_check(
    instruction: str,
    project: str,
    git_diff: str,
    result_output: str,
) -> str | None:
    """구현 산출물과 spec 완료기준을 대조해 tasks.md에 append-only로 남긴다.

    이 함수는 파일 I/O 문제를 포함해 어떤 오류도 파이프라인 완료를 방해하지 않는다.
    """
    if os.getenv("AADS_CONVERGE_GATE_ENABLED") == "0":
        return None

    referenced_dirs = _find_referenced_spec_dirs(instruction)
    if not referenced_dirs:
        return None

    del project  # 기존 게이트 호출 계약을 유지하며 정본은 현재 저장소에서만 읽는다.
    repository_root = Path(__file__).resolve().parents[2]
    evidence = f"{git_diff}\n{result_output}".casefold()
    evidence_keywords = set(re.findall(r"[A-Za-z0-9_/-]{2,}|[가-힣]{2,}", evidence))
    today = _dt.date.today().isoformat()
    needs_retry = False
    checked_any_slice = False

    for relative_dir in referenced_dirs:
        slice_dir = repository_root / relative_dir
        spec_path = slice_dir / "spec.md"
        tasks_path = slice_dir / "tasks.md"
        try:
            spec = spec_path.read_text(encoding="utf-8")
            tasks = tasks_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue

        criteria = _parse_completion_criteria(spec)
        if not criteria:
            continue
        checked_any_slice = True

        iterations = _CONVERGE_ITERATION_PATTERN.findall(tasks)
        iteration = int(iterations[-1]) if iterations else 0
        missing = [
            criterion
            for criterion in criteria
            if not (_criterion_keywords(criterion) & evidence_keywords)
        ]

        try:
            with tasks_path.open("a", encoding="utf-8") as tasks_file:
                if tasks and not tasks.endswith("\n"):
                    tasks_file.write("\n")
                if missing and iteration >= 3:
                    tasks_file.write("## CONVERGE 상한 도달 (3회) — CEO 검토 필요, 자동 append 중단\n")
                    needs_retry = True
                    continue
                if missing:
                    next_iteration = iteration + 1
                    for criterion in missing:
                        tasks_file.write(
                            f"- [ ] ⚠️ CONVERGE: {criterion} (iteration {next_iteration}, {today})\n"
                        )
                    tasks_file.write(f"<!-- converge-iteration: {next_iteration} -->\n")
                    needs_retry = True
                else:
                    tasks_file.write(f"## STATUS: Converged ({today})\n")
        except (OSError, UnicodeError):
            continue

    if not checked_any_slice:
        return None
    return "needs_retry" if needs_retry else "Converged"


def _append_verification_checklist(instruction: str, project: str) -> str:
    """지시서 끝에 검증 체크리스트 자동 append (AADS-1864)."""
    if "STEP 0 기존 구현 조사" not in instruction and "검증 체크리스트" in instruction:
        return instruction.rstrip() + "\n" + _VERIFICATION_CHECKLIST_TEMPLATE.split("## 검증 체크리스트", 1)[0].rstrip() + "\n"
    if "검증 체크리스트" in instruction:
        return instruction  # 이미 포함된 경우 중복 방지
    return instruction.rstrip() + _VERIFICATION_CHECKLIST_TEMPLATE


# ─── 외부 API 함수 ────────────────────────────────────────────────────────────

async def start_pipeline(
    project: str,
    instruction: str,
    chat_session_id: str,
    max_cycles: int = 3,
    dsn: str = "",
    model: str = "",
    worker_model: str = "",
    parallel_group: str = "",
    depends_on: str = "",
) -> dict:
    """Pipeline Runner 시작 (asyncio.create_task로 백그라운드 실행).
    AADS-211: worker_model(직접 모델 지정), parallel_group(병렬 실행), depends_on(의존성)."""
    logger.info(f"[DIAG] start_pipeline: chat_session_id='{chat_session_id}' project={project}"
                f" worker_model={worker_model} parallel_group={parallel_group} depends_on={depends_on}")

    # chat_session_id가 비어있으면 다른 채팅창 오보고를 막기 위해 최근 세션으로 대체하지 않는다.
    if not chat_session_id:
        logger.warning(f"pipeline_c: session_id 없음 — 프로젝트 {project} 최근 세션 fallback 금지, 채팅 보고 비활성")

    job = PipelineCJob(
        project=project,
        instruction=instruction,
        chat_session_id=chat_session_id,
        max_cycles=max_cycles,
        dsn=dsn,
        model=model,
        worker_model=worker_model,
        parallel_group=parallel_group,
        depends_on=depends_on,
    )
    _active_jobs[job.job_id] = job

    # 이벤트 루프 내 create_task (별도 스레드 불필요)
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_run_job_async(job))
    except RuntimeError:
        # 이벤트 루프가 없는 경우 (테스트 등) — 스레드 폴백
        _run_job_in_thread(job)

    return {
        "job_id": job.job_id,
        "project": job.project,
        "status": "started",
        "message": f"Pipeline Runner 시작됨. 작업 완료 후 채팅방에 보고됩니다. job_id: {job.job_id}",
    }


async def _run_job_async(job: PipelineCJob):
    """asyncio.create_task용 래퍼 — DB 풀 공유 가능."""
    try:
        await job.run()
    except Exception as e:
        logger.error(f"pipeline_c_task_error job={job.job_id}: {e}")


def _run_job_in_thread(job: PipelineCJob):
    """폴백: 별도 스레드에서 이벤트 루프를 만들어 파이프라인 실행."""
    import threading
    def _worker():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(job.run())
        except Exception as e:
            logger.error(f"pipeline_c_thread_error job={job.job_id}: {e}")
        finally:
            loop.close()
    t = threading.Thread(target=_worker, name=f"pipeline-{job.job_id}", daemon=True)
    t.start()
    logger.info(f"pipeline_c_started job={job.job_id} thread={t.name}")


async def get_pipeline_status(job_id: str) -> dict:
    """파이프라인 상태 조회."""
    job = get_job(job_id)
    if job:
        return job.to_dict()

    # 메모리에 없으면 DB 조회
    try:
        from app.core.db_pool import get_pool
        pool = get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM pipeline_jobs WHERE job_id = $1", job_id
            )
            if row:
                row_data = dict(row)
                raw_logs = row_data.get("logs")
                if isinstance(raw_logs, str):
                    try:
                        raw_logs = json.loads(raw_logs)
                    except (TypeError, ValueError):
                        raw_logs = []
                return {
                    "job_id": row_data.get("job_id"),
                    "project": row_data.get("project"),
                    "instruction": (row_data.get("instruction") or "")[:200],
                    "phase": row_data.get("phase"),
                    "cycle": row_data.get("cycle"),
                    "status": row_data.get("status"),
                    "display_status": row_data.get("auth_recovery_state") or row_data.get("phase") or row_data.get("status"),
                    "logs": raw_logs if isinstance(raw_logs, list) else (raw_logs or []),
                    "git_diff": (row_data.get("git_diff") or "")[:2000],
                    "review_feedback": row_data.get("review_feedback") or "",
                    "auth_recovery_state": row_data.get("auth_recovery_state") or "",
                    "auth_recovery_metadata": row_data.get("auth_recovery_metadata") or {},
                    "created_at": row_data["created_at"].isoformat() if row_data.get("created_at") else None,
                }
    except Exception as e:
        logger.error(f"get_pipeline_status_db_error: {e}")

    return {"error": f"작업을 찾을 수 없음: {job_id}"}


async def list_pipelines(chat_session_id: str = None) -> list:
    """활성 Runner 작업 목록."""
    return list_jobs(chat_session_id)


async def approve_pipeline(job_id: str) -> dict:
    """파이프라인 승인 → 배포 실행."""
    job = get_job(job_id)
    if not job:
        return {"error": f"활성 작업을 찾을 수 없음: {job_id}"}
    return await job.approve()


async def reject_pipeline(job_id: str, reason: str = "") -> dict:
    """파이프라인 거부 → 변경사항 원복."""
    job = get_job(job_id)
    if not job:
        return {"error": f"활성 작업을 찾을 수 없음: {job_id}"}
    return await job.reject(reason)


async def cancel_pipeline(job_id: str) -> dict:
    """파이프라인 강제 취소: 원격 Claude 프로세스 kill + 상태 error 전환."""
    job = get_job(job_id)
    killed_pids = []

    # 메모리에 있으면 원격 프로세스 kill 시도
    if job:
        try:
            # claude_session_id로 프로세스 찾아 kill
            ps_out = await job._ssh_command(
                f"ps aux | grep 'session-id {job.claude_session_id}' | grep -v grep | awk '{{print $2}}'",
                timeout=10,
            )
            pids = [p.strip() for p in ps_out.strip().split("\n") if p.strip().isdigit()]
            if pids:
                await job._ssh_command(f"kill {' '.join(pids)}", timeout=10)
                killed_pids = pids
        except Exception as e:
            logger.warning(f"cancel_pipeline kill error job={job_id}: {e}")

        job.status = "error"
        job.phase = "cancelled"
        job.error_msg = "CEO/AI에 의해 강제 취소됨"
        job.review_feedback = "CANCELLED: CEO/AI에 의해 강제 취소됨"
        await job._save_to_db()
        if job_id in _active_jobs:
            del _active_jobs[job_id]

        return {
            "status": "cancelled",
            "job_id": job_id,
            "killed_pids": killed_pids,
            "message": f"작업 취소 완료. Kill된 프로세스: {killed_pids or '없음'}",
        }

    # 메모리에 없으면 DB에서 조회 후 상태만 업데이트
    try:
        from app.core.db_pool import get_pool
        pool = get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT project, status, phase FROM pipeline_jobs WHERE job_id = $1", job_id
            )
            if not row:
                return {"error": f"작업을 찾을 수 없음: {job_id}"}
            if row["status"] == "cancelled" or (row["status"] in ("done", "error") and row["phase"] == "cancelled"):
                return {"error": f"이미 취소된 작업: {job_id}"}

            await conn.execute(
                # 중단 사유는 error_detail 에 남긴다. review_feedback 은 AI 리뷰 피드백을
                # 담는 칸이라, 운영 중단 사유를 섞으면 둘 다 읽기 어려워지고 집계에서는
                # "사유 없음"으로 보인다(2026-09-13 실측: error 8건 전부 사유 없음으로 조회).
                "UPDATE pipeline_jobs SET status='error', phase='cancelled', "
                "error_detail=COALESCE(NULLIF(error_detail,''),'force_cancelled'), "
                "review_feedback=COALESCE(review_feedback,'')||' | 강제취소', updated_at=now() "
                "WHERE job_id=$1",
                job_id,
            )
            await _reconcile_job_goal_links(job_id)
            return {
                "status": "cancelled",
                "job_id": job_id,
                "killed_pids": [],
                "message": f"DB 상태 취소 처리 완료 (메모리에 없어 프로세스 kill 미수행, 필요 시 수동 kill)",
            }
    except Exception as e:
        return {"error": f"취소 실패: {e}"}


async def retry_pipeline(job_id: str) -> dict:
    """에러/취소된 파이프라인을 동일 지시로 재실행."""
    # 먼저 메모리에서 찾기
    job = get_job(job_id)
    if job:
        if job.status not in ("error", "done", "cancelled"):
            return {"error": f"재실행 불가 — 현재 상태: {job.status}/{job.phase}. 먼저 cancel 필요."}
        project = job.project
        instruction = job.instruction
        chat_session_id = job.chat_session_id
        max_cycles = job.max_cycles
        dsn = getattr(job, "dsn", "")
        # 기존 작업 메모리 정리
        if job_id in _active_jobs:
            del _active_jobs[job_id]
    else:
        # DB에서 조회
        try:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT project, instruction, chat_session_id, max_cycles, status, phase FROM pipeline_jobs WHERE job_id = $1",
                    job_id,
                )
                if not row:
                    return {"error": f"작업을 찾을 수 없음: {job_id}"}
                if row["status"] not in ("error", "done", "cancelled"):
                    return {"error": f"재실행 불가 — 현재 상태: {row['status']}/{row['phase']}. 먼저 cancel 필요."}
                project = row["project"]
                instruction = row["instruction"]
                chat_session_id = row["chat_session_id"] or ""
                max_cycles = row["max_cycles"] or 3
                dsn = ""
        except Exception as e:
            return {"error": f"DB 조회 실패: {e}"}

    # 새 파이프라인 시작 (동일 지시)
    result = await start_pipeline(
        project=project,
        instruction=instruction,
        chat_session_id=chat_session_id,
        max_cycles=max_cycles,
        dsn=dsn,
    )
    result["retry_from"] = job_id
    result["message"] = f"재실행 시작 (원본: {job_id}). 새 job_id: {result['job_id']}"
    return result


# ─── AADS 자기수정 복구: 재시작으로 중단된 작업 검출 + 완료 처리 ──────────────

# 고아 재큐잉(AADS-RUNNER-ORPHAN-REQUEUE): 배포로 끊긴 초기 phase 작업을 error 대신 queued 로 되돌린다.
#   AADS_ORPHAN_REQUEUE_ENABLED  기본 1 (0/false/off/no 면 예전처럼 곧장 error)
#   AADS_ORPHAN_REQUEUE_MAX      기본 2 (작업 하나당 재큐잉 상한, 소진 시 error)
_ORPHAN_REQUEUE_MARK = "[SERVER_RESTART_REQUEUE]"
_ORPHAN_REQUEUE_ELIGIBLE_SQL = (
    "status = 'running' AND phase = 'claude_code_work' "
    "AND commit_hash IS NULL AND runner_host IS NOT NULL"
)
_ORPHAN_REQUEUE_COUNT_SQL = (
    "((length(COALESCE(review_feedback, '')) "
    f"- length(replace(COALESCE(review_feedback, ''), '{_ORPHAN_REQUEUE_MARK}', ''))) "
    f"/ {len(_ORPHAN_REQUEUE_MARK)})"
)

# API startup owns only API-local executions. A missing/stale runner heartbeat
# is UNKNOWN liveness, not permission to replace an external worker's lease.
# The host runner/watchdog must reconcile its processes and artifacts first.
_API_STARTUP_OWNERSHIP_SQL = "runner_host IS NULL"


def _orphan_requeue_max() -> int:
    """재큐잉 상한. 0 이면 기능 꺼짐."""
    if os.getenv("AADS_ORPHAN_REQUEUE_ENABLED", "1").strip().lower() in ("0", "false", "off", "no"):
        return 0
    try:
        return max(0, int(os.getenv("AADS_ORPHAN_REQUEUE_MAX", "2")))
    except ValueError:
        return 2

async def recover_interrupted_jobs():
    """
    서버 시작 시 호출:
    1. restarting phase에서 중단된 AADS 파이프라인을 복구
    2. running/queued 상태로 남아있는 고아 pipeline_jobs를 error 처리
    3. in_progress 상태로 24시간 이상 남아있는 고아 directive_lifecycle을 failed 처리
    """
    logger.info("pipeline_c_recovery: starting recover_interrupted_jobs")
    try:
        from app.core.db_pool import get_pool
        pool = get_pool()
        async with pool.acquire() as conn:
            # ── Phase 0: 고아 pipeline_jobs 정리 (running/queued → error) + 채팅방 알림 ──
            # claude_code_detached는 원격 프로세스가 완료됐을 수 있으므로 Phase 0.5에서 별도 처리
            # 외부 runner는 API와 생사를 같이하지 않는다. heartbeat가 오래되거나
            # 없더라도 살아 있는 worker/미커밋 산출물이 있을 수 있으므로, 아래 세
            # 쿼리는 동일한 API-local ownership 조건을 적용한다. 외부 실행의 재큐잉은
            # 해당 host의 watchdog이 PID/attempt/산출물 보존을 검증한 뒤 책임진다.
            # 기존 requeue 쿼리/설정은 호환 목적으로 남기지만 외부 host에는 적용하지
            # 않는다. API-local 실행은 기존 error→Phase 0a 복구 경로를 유지한다.
            _requeue_max = _orphan_requeue_max()
            requeued_rows = []
            if _requeue_max > 0:
                requeued_rows = await conn.fetch(
                    f"""
                    UPDATE pipeline_jobs
                    SET status = 'queued', phase = 'queued',
                        started_at = NULL, completed_at = NULL, error_detail = NULL, runner_pid = NULL,
                        review_feedback = COALESCE(review_feedback, '')
                            || E'\\n{_ORPHAN_REQUEUE_MARK} 배포로 실행이 끊겨 자동 재큐잉 '
                            || ({_ORPHAN_REQUEUE_COUNT_SQL} + 1)::text || '/' || $1::int::text,
                        updated_at = now()
                    WHERE {_ORPHAN_REQUEUE_ELIGIBLE_SQL}
                      AND {_API_STARTUP_OWNERSHIP_SQL}
                      AND {_ORPHAN_REQUEUE_COUNT_SQL} < $1::int
                      AND NOT EXISTS (
                          SELECT 1 FROM pipeline_runner_hosts h
                          WHERE h.host = pipeline_jobs.runner_host
                            AND h.last_seen_at > now() - interval '15 minutes'
                      )
                    RETURNING job_id, chat_session_id, project, runner_host,
                              substring(instruction from 1 for 100) as instr,
                              {_ORPHAN_REQUEUE_COUNT_SQL} as requeue_no
                    """,
                    _requeue_max,
                )
                for qrow in requeued_rows:
                    try:
                        await conn.execute("SELECT pg_notify('pipeline_new_job', $1)", qrow["job_id"])
                        await conn.execute(
                            """
                            INSERT INTO pipeline_runner_events
                                (job_id, tenant_id, project, event_type, status, phase, metadata)
                            SELECT job_id, tenant_id, project, 'job_requeued', 'queued', 'queued', $2::jsonb
                            FROM pipeline_jobs WHERE job_id = $1
                            """,
                            qrow["job_id"],
                            json.dumps({
                                "error_detail": "server_restart_orphan_requeued",
                                "requeue_no": qrow["requeue_no"],
                                "requeue_max": _requeue_max,
                            }),
                        )
                    except Exception as ev_err:
                        logger.warning(f"pipeline_c_recovery: requeue notify/event failed for {qrow['job_id']}: {ev_err}")
                if requeued_rows:
                    logger.info(f"pipeline_c_recovery: orphan pipeline_jobs requeued: {len(requeued_rows)}")

            orphan_rows = await conn.fetch(
                f"""
                SELECT job_id, chat_session_id, project, substring(instruction from 1 for 100) as instr,
                       ($1::int > 0 AND {_ORPHAN_REQUEUE_ELIGIBLE_SQL}
                        AND {_ORPHAN_REQUEUE_COUNT_SQL} >= $1::int) as requeue_exhausted
                FROM pipeline_jobs
                WHERE status = 'running' AND phase NOT IN ('restarting', 'done', 'error', 'claude_code_detached')
                  AND {_API_STARTUP_OWNERSHIP_SQL}
                  -- 살아 있는 원격 러너의 작업은 건드리지 않는다.
                  -- 원격 러너(contabo14/rfree-0009/jinah244)는 이 서버와 생사를 같이하지
                  -- 않는다. 2026-09-14 aads-server 재배포 때 jinah244 에서 10분째 정상
                  -- 실행 중이던 ACCT 작업이 이 쓸이에 걸려 error 로 뒤집혔고, 러너는
                  -- 그 직후 POST_PROCESS_ABORTED_TERMINAL 로 산출물을 버렸다.
                  -- 러너가 진짜 죽은 경우는 각 러너가 재기동 때 스스로 requeue 한다.
                  AND NOT EXISTS (
                      SELECT 1 FROM pipeline_runner_hosts h
                      WHERE h.host = pipeline_jobs.runner_host
                        AND h.last_seen_at > now() - interval '15 minutes'
                  )
                """,
                _requeue_max,
            )
            orphan_count = await conn.execute(
                f"""
                UPDATE pipeline_jobs
                SET status = 'error', phase = 'error',
                    -- 24시간 실패 38건 중 최다 사유가 이것인데 error_detail 이 비어 있어
                    -- 집계에서 "사유 없음"으로 보였다. 배포마다 컨테이너가 교체되며
                    -- 진행 중인 작업이 끊기는 것이 원인이라, 사유가 남아야 추적된다.
                    -- 재큐잉 상한을 다 쓴 작업은 별도 사유로 구분한다(위 SELECT 와 같은 식).
                    error_detail = COALESCE(NULLIF(error_detail, ''),
                        CASE WHEN $1::int > 0 AND {_ORPHAN_REQUEUE_ELIGIBLE_SQL}
                                  AND {_ORPHAN_REQUEUE_COUNT_SQL} >= $1::int
                             THEN 'server_restart_orphan_requeue_exhausted'
                             ELSE 'server_restart_orphan' END),
                    review_feedback = COALESCE(review_feedback, '') || ' | 서버 재시작으로 중단됨',
                    updated_at = now()
                WHERE status = 'running' AND phase NOT IN ('restarting', 'done', 'error', 'claude_code_detached')
                  AND {_API_STARTUP_OWNERSHIP_SQL}
                  -- 위 SELECT 와 동일한 생존 러너 제외 조건. 둘이 어긋나면 알림만 가고
                  -- 상태는 안 바뀌거나 그 반대가 된다.
                  AND NOT EXISTS (
                      SELECT 1 FROM pipeline_runner_hosts h
                      WHERE h.host = pipeline_jobs.runner_host
                        AND h.last_seen_at > now() - interval '15 minutes'
                  )
                """,
                _requeue_max,
            )
            # 재큐잉된 작업 알림 — "실패"가 아니라 자동 복구 진행으로 보이게 한다(⚠️/중단 문구 금지).
            for qrow in requeued_rows:
                qsid = qrow.get("chat_session_id")
                if not qsid:
                    continue
                try:
                    await conn.execute(
                        """
                        INSERT INTO chat_messages
                            (session_id, role, content, intent, cost,
                             tokens_in, tokens_out, attachments, sources, tools_called)
                        VALUES ($1::uuid, 'assistant', $2, 'runner_notification', 0,
                                0, 0, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb)
                        """,
                        qsid,
                        f"🔄 **[Pipeline Runner]** 서버 배포로 실행이 끊겨 자동 재큐잉했습니다 "
                        f"({qrow['requeue_no']}/{_requeue_max}): `{qrow['job_id']}`\n"
                        f"작업: {qrow.get('instr', '')[:200]}",
                    )
                    await conn.execute(
                        "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = NOW() WHERE id = $1::uuid",
                        qsid,
                    )
                except Exception as post_err:
                    logger.warning(f"pipeline_c_recovery: requeue chat post failed for {qrow['job_id']}: {post_err}")

            if orphan_count and orphan_count != "UPDATE 0":
                logger.info(f"pipeline_c_recovery: orphan pipeline_jobs cleaned: {orphan_count}")
                # 고아 정리도 durable 종료 write 다 — 목표 링크를 같이 재조정한다.
                for orow in orphan_rows:
                    await _reconcile_job_goal_links(orow["job_id"])
                # 채팅방에 중단 알림 전송 (같은 세션에 최근 1시간 내 동일 중단 메시지 있으면 중복 방지)
                for orow in orphan_rows:
                    sid = orow.get("chat_session_id")
                    if not sid:
                        continue
                    try:
                        # 중복 체크: 같은 세션에 최근 1시간 내 Pipeline Runner 중단 메시지가 있는지
                        _instr_preview = orow.get('instr', '')[:60]
                        _dup_count = await conn.fetchval(
                            """SELECT count(*) FROM chat_messages
                               WHERE session_id = $1::uuid
                                 AND content LIKE '%Pipeline Runner 중단%'
                                 AND content LIKE $2
                                 AND created_at > NOW() - INTERVAL '1 hour'""",
                            sid, f"%{_instr_preview[:40]}%",
                        )
                        if _dup_count and _dup_count > 0:
                            logger.info(f"pipeline_c_recovery: skip duplicate interrupt msg for {orow['job_id']}")
                            continue

                        await conn.execute(
                            """
                            INSERT INTO chat_messages
                                (session_id, role, content, intent, cost,
                                 tokens_in, tokens_out, attachments, sources, tools_called)
                            VALUES ($1::uuid, 'assistant', $2, 'runner_notification', 0,
                                    0, 0, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb)
                            """,
                            sid,
                            f"⚠️ **[Pipeline Runner 중단]** `{orow['job_id']}`\n"
                            f"프로젝트: **{orow.get('project', '?')}**\n"
                            f"사유: {'서버 재시작으로 반복 중단됨 (자동 재큐잉 ' + str(_requeue_max) + '회 소진)' if orow.get('requeue_exhausted') else '서버 재시작으로 중단됨'}\n"
                            f"작업: {orow.get('instr', '')[:200]}\n\n"
                            f"재실행이 필요하면 다시 지시해주세요.",
                        )
                        await conn.execute(
                            "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = NOW() WHERE id = $1::uuid",
                            sid,
                        )
                    except Exception as post_err:
                        logger.warning(f"pipeline_c_recovery: chat post failed for {orow['job_id']}: {post_err}")

            # ── Phase 0.5: detached 작업 복구 — 원격 .done 파일 확인 후 결과 수거 ──
            detached_rows = await conn.fetch(
                """
                SELECT job_id, chat_session_id, project, substring(instruction from 1 for 200) as instr
                FROM pipeline_jobs
                WHERE status = 'running' AND phase = 'claude_code_detached'
                  AND runner_host IS NULL
                """
            )
            for drow in detached_rows:
                _djob_id = drow["job_id"]
                _dproject = drow.get("project", "?")
                _dsid = drow.get("chat_session_id", "")
                try:
                    _conf = PROJECT_MAP.get(_dproject.upper(), {})
                    _server = _conf.get("server", "")
                    _ssh_port = _conf.get("port", "22")
                    _done_file = f"/tmp/pipeline_c_{_djob_id}.done"
                    _out_file = f"/tmp/pipeline_c_{_djob_id}.out"

                    if _server:
                        # 원격 서버에서 .done 파일 확인
                        _check_cmd = f"ssh -o ConnectTimeout=10 -o StrictHostKeyChecking=no -p {_ssh_port} root@{_server} 'cat {_done_file} 2>/dev/null'"
                    else:
                        # 로컬 (AADS)
                        _check_cmd = f"cat {_done_file} 2>/dev/null"

                    _proc = await asyncio.create_subprocess_shell(
                        _check_cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    _stdout, _ = await asyncio.wait_for(_proc.communicate(), timeout=15)
                    _exit_code_str = _stdout.decode("utf-8", errors="replace").strip()

                    if _exit_code_str != "":
                        # .done 파일 존재 → 원격 완료! 결과 수거
                        if _server:
                            _read_cmd = f"ssh -o ConnectTimeout=10 -o StrictHostKeyChecking=no -p {_ssh_port} root@{_server} 'cat {_out_file} 2>/dev/null'"
                        else:
                            _read_cmd = f"cat {_out_file} 2>/dev/null"
                        _rproc = await asyncio.create_subprocess_shell(
                            _read_cmd,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        _rstdout, _ = await asyncio.wait_for(_rproc.communicate(), timeout=15)
                        _result_text = _rstdout.decode("utf-8", errors="replace").strip()[:_MAX_OUTPUT_CHARS]
                        _success = _exit_code_str == "0"
                        _status = "done" if _success else "error"

                        await conn.execute(
                            """
                            UPDATE pipeline_jobs
                            SET status = $2, phase = $2,
                                review_feedback = COALESCE(review_feedback, '') || $3,
                                updated_at = now()
                            WHERE job_id = $1
                            """,
                            _djob_id, _status,
                            f" | 서버재시작후 결과수거: exit={_exit_code_str} output={len(_result_text)}자",
                        )
                        await _reconcile_job_goal_links(_djob_id)

                        # 채팅방에 결과 보고
                        if _dsid:
                            _emoji = "✅" if _success else "⚠️"
                            _chat_msg = (
                                f"{_emoji} **[Pipeline Runner 결과 수거]** `{_djob_id}`\n"
                                f"프로젝트: **{_dproject}**\n"
                                f"서버 재시작 중 원격 작업이 완료되어 결과를 수거했습니다.\n\n"
                                f"**결과:**\n{_result_text[:1500]}"
                            )
                            try:
                                await conn.execute(
                                    """
                                    INSERT INTO chat_messages
                                        (session_id, role, content, intent, cost,
                                         tokens_in, tokens_out, attachments, sources, tools_called)
                                    VALUES ($1::uuid, 'assistant', $2, 'runner_notification', 0,
                                            0, 0, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb)
                                    """,
                                    _dsid, _chat_msg,
                                )
                                await conn.execute(
                                    "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = NOW() WHERE id = $1::uuid",
                                    _dsid,
                                )
                            except Exception as _chat_err:
                                logger.warning(f"pipeline_c_recovery_detached_chat_error: {_chat_err}")

                            # AI 자동 반응 트리거
                            try:
                                from app.services.chat_service import trigger_ai_reaction
                                await trigger_ai_reaction(
                                    _dsid,
                                    f"[시스템] Pipeline Runner 작업 `{_djob_id}` (프로젝트: {_dproject})이 완료되었습니다. "
                                    f"결과: {_result_text[:500]}\n\n위 결과를 확인하고 필요한 후속 조치가 있으면 보고해주세요."
                                )
                            except Exception as _trig_err:
                                logger.warning(f"pipeline_c_recovery_trigger_error: {_trig_err}")

                        logger.info(f"pipeline_c_recovery: detached job {_djob_id} completed (exit={_exit_code_str}, output={len(_result_text)}자)")
                    else:
                        # .done 파일 없음 → 아직 실행 중이거나 실패
                        # 생성 후 2시간 이상이면 error 처리
                        _age_row = await conn.fetchrow(
                            "SELECT EXTRACT(EPOCH FROM (NOW() - created_at)) as age_sec FROM pipeline_jobs WHERE job_id = $1",
                            _djob_id,
                        )
                        _age = _age_row["age_sec"] if _age_row else 0
                        if _age > _CLAUDE_MAX_WAIT:
                            await conn.execute(
                                """
                                UPDATE pipeline_jobs
                                SET status = 'error', phase = 'error',
                                    review_feedback = COALESCE(review_feedback, '') || ' | 서버 재시작 후 원격 작업 타임아웃',
                                    updated_at = now()
                                WHERE job_id = $1
                                """,
                                _djob_id,
                            )
                            await _reconcile_job_goal_links(_djob_id)
                            logger.warning(f"pipeline_c_recovery: detached job {_djob_id} timed out ({_age:.0f}s)")
                        else:
                            # 아직 실행 중일 수 있음 — 폴링 재개
                            logger.info(f"pipeline_c_recovery: detached job {_djob_id} still running ({_age:.0f}s), resuming polling")
                            # 폴링 재개를 위한 백그라운드 태스크 생성
                            asyncio.get_running_loop().create_task(
                                _resume_detached_polling(_djob_id, _dproject, _dsid, drow.get("instr", ""))
                            )

                except Exception as _derr:
                    logger.error(f"pipeline_c_recovery_detached_error: job={_djob_id} err={_derr}")
                    await conn.execute(
                        """
                        UPDATE pipeline_jobs
                        SET status = 'error', phase = 'error',
                            review_feedback = COALESCE(review_feedback, '') || $2,
                            updated_at = now()
                        WHERE job_id = $1
                        """,
                        _djob_id, f" | 복구 실패: {str(_derr)[:200]}",
                    )
                    await _reconcile_job_goal_links(_djob_id)

            # ── Phase 0b: 장기 방치 awaiting_approval → 채팅 AI 재트리거 (텔레그램 제거) ──
            stale_approval_rows = await conn.fetch(
                """
                SELECT job_id, project, chat_session_id, substring(instruction from 1 for 100) as instr
                FROM pipeline_jobs
                WHERE status = 'awaiting_approval'
                  AND updated_at < NOW() - INTERVAL '30 minutes'
                """
            )
            for srow in stale_approval_rows:
                _sjob = srow["job_id"]
                _sproj = srow.get("project", "?")
                _sinstr = srow.get("instr", "")
                _ssid = srow.get("chat_session_id") or ""
                try:
                    if _ssid:
                        from app.services.chat_service import trigger_ai_reaction
                        await trigger_ai_reaction(
                            _ssid,
                            f"[시스템] 승인 대기 30분 초과 — `{_sjob}` ({_sproj}) 재검수 요청.\n"
                            f"작업: {_sinstr[:80]}\n\n"
                            f"pipeline_runner_approve(job_id='{_sjob}', action='approve' 또는 'reject')로 즉시 처리하세요."
                        )
                    logger.info(f"pipeline_c_stale_approval_retrigger: {_sjob}")
                except Exception as _stale_err:
                    logger.warning(f"pipeline_c_stale_approval_retrigger_error: {_sjob}: {_stale_err}")

            # ── Phase 0a: 서버 재시작으로 중단된 작업 자동 재실행 ──
            # 최근 30분 내 중단 작업 → 원본 instruction 추출 → 최대 2회 재실행
            resume_rows = await conn.fetch(
                """
                SELECT job_id, chat_session_id, project, instruction, cycle, max_cycles, model_used
                FROM (
                    SELECT pj.*,
                           (SELECT model_used FROM chat_messages
                            WHERE session_id = pj.chat_session_id::uuid AND model_used IS NOT NULL
                            ORDER BY created_at DESC LIMIT 1) as model_used
                    FROM pipeline_jobs pj
                    WHERE pj.status = 'error'
                      AND pj.runner_host IS NULL
                      AND pj.review_feedback LIKE '%서버 재시작으로 중단%'
                      AND pj.review_feedback NOT LIKE '%자동 재실행됨%'
                      -- 재큐잉 상한을 다 쓴 작업을 새 job 으로 되살리면 상한이 무의미해진다.
                      AND pj.error_detail IS DISTINCT FROM 'server_restart_orphan_requeue_exhausted'
                      AND pj.created_at > NOW() - INTERVAL '30 minutes'
                      AND pj.cycle < pj.max_cycles
                ) sub
                ORDER BY created_at DESC LIMIT 3
                """
            )
            _auto_resumed = 0
            for rrow in resume_rows:
                _rjob_id = rrow["job_id"]
                _rproject = rrow.get("project", "")
                _rsid = rrow.get("chat_session_id", "")
                _rinstr = rrow.get("instruction", "")
                _rcycle = rrow.get("cycle", 0)
                _rmax = rrow.get("max_cycles", 3)

                if not _rinstr or not _rproject:
                    continue

                # 원본 instruction 추출 — [시스템: ...] 프리픽스 반복 제거
                import re as _re
                _original_instr = _re.sub(
                    r'\[시스템: 서버 재시작으로 이전 작업\([^)]+\)이 중단되었습니다\.[^\]]*\]\s*',
                    '', _rinstr
                ).strip()
                if not _original_instr:
                    continue

                # 같은 원본 instruction으로 이미 2회 이상 재실행됐는지 확인 (무한루프 방지)
                _retry_count = await conn.fetchval(
                    """SELECT count(*) FROM pipeline_jobs
                       WHERE project = $1
                         AND instruction LIKE '%' || left($2, 80) || '%'
                         AND review_feedback LIKE '%자동 재실행됨%'
                         AND created_at > NOW() - INTERVAL '2 hours'""",
                    _rproject, _original_instr[:80],
                )
                if _retry_count and _retry_count >= 2:
                    logger.info(f"pipeline_c_auto_resume_skip: {_rjob_id} already retried {_retry_count}x, skipping")
                    continue

                try:
                    # 이전 작업을 resumed 상태로 마킹
                    await conn.execute(
                        """UPDATE pipeline_jobs
                           SET review_feedback = COALESCE(review_feedback, '') || ' | 자동 재실행됨',
                               updated_at = NOW()
                           WHERE job_id = $1""",
                        _rjob_id,
                    )

                    # 원본 instruction으로 재실행 (체인 프리픽스 없이)
                    _resume_instruction = _original_instr
                    result = await start_pipeline(
                        project=_rproject,
                        instruction=_resume_instruction,
                        chat_session_id=_rsid,
                        max_cycles=max(1, _rmax - _rcycle),
                        model=rrow.get("model_used") or "",
                    )
                    _auto_resumed += 1

                    # 채팅방에 재실행 알림
                    if _rsid:
                        try:
                            await conn.execute(
                                """INSERT INTO chat_messages
                                    (session_id, role, content, intent, cost,
                                     tokens_in, tokens_out, attachments, sources, tools_called)
                                VALUES ($1::uuid, 'assistant', $2, 'runner_notification', 0,
                                        0, 0, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb)""",
                                _rsid,
                                f"🔄 **[Pipeline Runner 자동 재실행]** `{_rjob_id}` → `{result.get('job_id', '?')}`\n"
                                f"프로젝트: **{_rproject}**\n"
                                f"서버 재시작으로 중단된 작업을 자동으로 이어서 실행합니다.",
                            )
                            await conn.execute(
                                "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = NOW() WHERE id = $1::uuid",
                                _rsid,
                            )
                        except Exception:
                            pass

                    logger.info(f"pipeline_c_auto_resume: {_rjob_id} → {result.get('job_id', '?')} (project={_rproject})")
                except Exception as _rerr:
                    logger.warning(f"pipeline_c_auto_resume_failed: {_rjob_id} error={_rerr}")

            if _auto_resumed:
                logger.info(f"pipeline_c_recovery: auto-resumed {_auto_resumed} interrupted job(s)")

            # ── Phase 0b: 고아 directive_lifecycle 정리 (24시간 이상 in_progress → failed) ──
            stale_count = await conn.execute(
                """
                UPDATE directive_lifecycle
                SET status = 'failed',
                    error_detail = COALESCE(error_detail, '') || '서버 재시작으로 중단됨',
                    completed_at = NOW()
                WHERE status = 'in_progress'
                  AND created_at < NOW() - INTERVAL '24 hours'
                """
            )
            if stale_count and stale_count != "UPDATE 0":
                logger.info(f"pipeline_c_recovery: stale directives cleaned: {stale_count}")

            # ── Phase 1: restarting 작업 복구 ──
            rows = await conn.fetch(
                """
                SELECT job_id, chat_session_id, project, instruction, phase, status
                FROM pipeline_jobs
                WHERE status = 'running' AND phase IN ('restarting', 'deploying', 'push_done', 'verifying', 'rolling_back')
                  AND runner_host IS NULL
                ORDER BY updated_at DESC LIMIT 5
                """
            )
            if not rows:
                logger.info("pipeline_c_recovery: no restarting jobs found — done")
                return

            for row in rows:
                job_id = row["job_id"]
                logger.info(f"pipeline_c_recovery: recovering interrupted job {job_id}")

                # 검증 수행
                health_cmd = "curl -sf http://localhost:8100/api/v1/health 2>/dev/null || echo FAIL"
                proc = await asyncio.create_subprocess_shell(
                    health_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
                health = stdout.decode("utf-8", errors="replace").strip()

                last_commit_proc = await asyncio.create_subprocess_shell(
                    "cd /root/aads/aads-server && git log --oneline -1",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                lc_stdout, _ = await asyncio.wait_for(last_commit_proc.communicate(), timeout=10)
                last_commit = lc_stdout.decode("utf-8", errors="replace").strip()

                all_ok = "ok" in health.lower() or "status" in health.lower()
                summary = f"{'복구 정상' if all_ok else '복구 확인 필요'} | commit: {last_commit} | health: {health[:100]}"

                # DB 업데이트: done 처리
                await conn.execute(
                    """
                    UPDATE pipeline_jobs
                    SET status = 'done', phase = 'done',
                        review_feedback = review_feedback || $2,
                        updated_at = now()
                    WHERE job_id = $1
                    """,
                    job_id,
                    f" | 재시작 복구: {summary}",
                )
                await _reconcile_job_goal_links(job_id)

                # 채팅방에 복구 완료 메시지
                chat_sid = row["chat_session_id"]
                if chat_sid:
                    try:
                        async with conn.transaction():
                            await conn.execute(
                                """
                                INSERT INTO chat_messages
                                    (session_id, role, content, intent, cost,
                                     tokens_in, tokens_out, attachments, sources, tools_called)
                                VALUES ($1::uuid, 'assistant', $2, 'runner_notification', 0,
                                        0, 0, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb)
                                """,
                                chat_sid,
                                f"✅ **[Pipeline Runner 재시작 복구]** `{job_id}`\n"
                                f"AADS 재시작 후 자동 복구 완료.\n"
                                f"Health: {health[:200]}\n"
                                f"커밋: {last_commit}\n"
                                f"**결과: {summary}**",
                            )
                            await conn.execute(
                                "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = NOW() WHERE id = $1::uuid",
                                chat_sid,
                            )
                    except Exception as e2:
                        logger.warning(f"pipeline_c_recovery_chat_error: {e2}")

                logger.info(f"pipeline_c_recovery: job {job_id} recovered — {summary}")

    except Exception as e:
        logger.error(f"pipeline_c_recovery_error: {e}")


# ─── Detached 작업 폴링 재개 ──────────────────────────────────────────────────


async def _resume_detached_polling(job_id: str, project: str, chat_session_id: str, instruction: str):
    """서버 재시작 후 아직 실행 중인 detached 작업의 폴링을 재개."""
    _conf = PROJECT_MAP.get(project.upper(), {})
    _server = _conf.get("server", "")
    _ssh_port = _conf.get("port", "22")
    _done_file = f"/tmp/pipeline_c_{job_id}.done"
    _out_file = f"/tmp/pipeline_c_{job_id}.out"
    _poll_start = time.time()

    logger.info(f"pipeline_c_resume_polling: job={job_id} server={_server}")

    while time.time() - _poll_start < _CLAUDE_MAX_WAIT:
        await asyncio.sleep(_CLAUDE_POLL_INTERVAL)
        try:
            if _server:
                _cmd = f"ssh -o ConnectTimeout=10 -o StrictHostKeyChecking=no -p {_ssh_port} root@{_server} 'cat {_done_file} 2>/dev/null'"
            else:
                _cmd = f"cat {_done_file} 2>/dev/null"
            _proc = await asyncio.create_subprocess_shell(
                _cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            _stdout, _ = await asyncio.wait_for(_proc.communicate(), timeout=15)
            _exit_str = _stdout.decode("utf-8", errors="replace").strip()
            if _exit_str == "":
                continue  # 아직 실행 중

            # 완료! 결과 읽기
            if _server:
                _rcmd = f"ssh -o ConnectTimeout=10 -o StrictHostKeyChecking=no -p {_ssh_port} root@{_server} 'cat {_out_file} 2>/dev/null'"
            else:
                _rcmd = f"cat {_out_file} 2>/dev/null"
            _rproc = await asyncio.create_subprocess_shell(
                _rcmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            _rstdout, _ = await asyncio.wait_for(_rproc.communicate(), timeout=15)
            _result = _rstdout.decode("utf-8", errors="replace").strip()[:_MAX_OUTPUT_CHARS]
            _ok = _exit_str == "0"

            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as conn:
                _st = "done" if _ok else "error"
                await conn.execute(
                    "UPDATE pipeline_jobs SET status=$2, phase=$2, review_feedback=COALESCE(review_feedback,'')||$3, updated_at=now() WHERE job_id=$1",
                    job_id, _st, f" | 폴링재개후 완료: exit={_exit_str}",
                )
                await _reconcile_job_goal_links(job_id)
                if chat_session_id:
                    _emoji = "✅" if _ok else "⚠️"
                    await conn.execute(
                        """INSERT INTO chat_messages (session_id,role,content,intent,cost,tokens_in,tokens_out,attachments,sources,tools_called)
                        VALUES($1::uuid,'assistant',$2,'runner_notification',0,0,0,'[]'::jsonb,'[]'::jsonb,'[]'::jsonb)""",
                        chat_session_id,
                        f"{_emoji} **[Pipeline Runner 완료]** `{job_id}`\n프로젝트: **{project}**\n\n**결과:**\n{_result[:1500]}",
                    )
                    await conn.execute(
                        "UPDATE chat_sessions SET message_count=message_count+1, updated_at=NOW() WHERE id=$1::uuid",
                        chat_session_id,
                    )
                    try:
                        from app.services.chat_service import trigger_ai_reaction
                        await trigger_ai_reaction(
                            chat_session_id,
                            f"[시스템] Pipeline Runner 작업 `{job_id}` (프로젝트: {project})이 완료되었습니다. "
                            f"결과: {_result[:500]}\n\n위 결과를 확인하고 필요한 후속 조치가 있으면 보고해주세요."
                        )
                    except Exception:
                        pass

            logger.info(f"pipeline_c_resume_polling: job={job_id} completed (exit={_exit_str})")
            return

        except Exception as e:
            logger.warning(f"pipeline_c_resume_polling_error: job={job_id} err={e}")

    # 타임아웃
    try:
        from app.core.db_pool import get_pool
        pool = get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE pipeline_jobs SET status='error', phase='error', "
                "error_detail=COALESCE(NULLIF(error_detail,''),'poll_resume_timeout'), "
                "review_feedback=COALESCE(review_feedback,'')||' | 폴링재개후 타임아웃', updated_at=now() "
                "WHERE job_id=$1",
                job_id,
            )
        await _reconcile_job_goal_links(job_id)
    except Exception:
        pass
    logger.warning(f"pipeline_c_resume_polling: job={job_id} timed out")


# ─── Watchdog: 작업 감시 + 스톨 감지 + 채팅방 알림 ───────────────────────────

_STALL_THRESHOLD_SEC = 1800  # 30분 이상 같은 phase에 머무르면 스톨로 판단 (Claude Code 긴 작업 대응)
_watchdog_task: Optional[asyncio.Task] = None
_stall_chat_count: dict[str, int] = {}  # job_id -> number of stall chat messages sent
_STALL_CHAT_MAX = 3  # max stall messages per job to prevent spam


async def start_watchdog(interval: int = 120):
    """파이프라인 워치독 시작 (2분마다 활성 작업 점검)."""
    global _watchdog_task
    if _watchdog_task and not _watchdog_task.done():
        return  # 이미 실행 중
    _watchdog_task = asyncio.create_task(_watchdog_loop(interval))
    logger.info(f"pipeline_c_watchdog started (interval={interval}s)")


async def _watchdog_loop(interval: int):
    """활성 작업을 주기적으로 점검하여 스톨 감지 및 채팅방 알림."""
    while True:
        try:
            await asyncio.sleep(interval)
            await _check_stalled_jobs()
            await _collect_orphan_results()
            await _run_post_deploy_screen_verify()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"pipeline_c_watchdog_error: {e}")


async def _check_stalled_jobs():
    """스톨된 작업 감지 → 채팅방에 경고 메시지 삽입."""
    now = datetime.now()
    for job_id, job in list(_active_jobs.items()):
        if job.status in ("done", "error", "failed", "cancelled"):
            # 완료/에러 작업 즉시 정리 (스톨 알림 반복 방지)
            _active_jobs.pop(job_id, None)
            _stall_chat_count.pop(job_id, None)
            continue

        # awaiting_approval 24시간 초과 정리
        if job.status == "awaiting_approval":
            if (now - job.created_at).total_seconds() > 86400:
                _active_jobs.pop(job_id, None)
            continue

        # L2: 마지막 로그 시간 확인 (타임스탬프 파싱 강화)
        last_log_time = job.created_at
        if job.logs:
            try:
                last_ts = job.logs[-1].get("timestamp", "")
                if last_ts:
                    # isoformat 파싱 + Z suffix 대응 + 숫자만 체크
                    last_ts = last_ts.replace("Z", "+00:00")
                    last_log_time = datetime.fromisoformat(last_ts)
            except (ValueError, TypeError, AttributeError) as ts_err:
                logger.debug(f"watchdog_ts_parse_fail job={job_id}: {ts_err}, ts='{job.logs[-1].get('timestamp', '')}'")
                # 파싱 실패 시 updated_at가 있으면 사용
                pass

        elapsed = (now - last_log_time).total_seconds()
        if elapsed > _STALL_THRESHOLD_SEC:
            stall_minutes = int(elapsed // 60)
            logger.warning(
                f"pipeline_c_stall_detected job={job_id} phase={job.phase} "
                f"stalled_for={stall_minutes}min"
            )

            # 채팅방에 스톨 경고 (rate limit: max _STALL_CHAT_MAX per job)
            _stall_sent = _stall_chat_count.get(job_id, 0)
            if _stall_sent < _STALL_CHAT_MAX:
                await job._post_to_chat(
                    f"⚠️ **[Pipeline Runner 스톨 감지]** `{job.job_id}`\n"
                    f"Phase: {job.phase} | 마지막 활동: {stall_minutes}분 전\n"
                    f"프로젝트: {job.project}\n\n"
                    f"작업이 {stall_minutes}분간 진행되지 않고 있습니다.\n"
                    f"확인이 필요합니다. `pipeline_runner_status(job_id=\"{job.job_id}\")` 로 상태를 조회하세요."
                )
                _stall_chat_count[job_id] = _stall_sent + 1
            else:
                logger.debug(f"pipeline_c_stall_chat_suppressed job={job_id} (sent {_stall_sent}/{_STALL_CHAT_MAX})")

            # [Fix-F] stall 로그 기록 + 자동 kill (좀비 방지)
            if not job.logs or job.logs[-1].get("phase") != "stall_detected":
                job._log("stall_detected", f"{stall_minutes}분 스톨 감지")
                await job._save_to_db()

            # 30분 이상 stall이면 자동 강제 종료
            if elapsed > _STALL_THRESHOLD_SEC:
                try:
                    await job._kill_existing_claude_process(context="watchdog-auto-kill")
                    from app.core.db_pool import get_pool
                    _pool = get_pool()
                    async with _pool.acquire() as _conn:
                        await _conn.execute(
                            "UPDATE pipeline_jobs SET status='error', phase='error', "
                            "error_detail=COALESCE(NULLIF(error_detail,''),$3), "
                            "review_feedback=COALESCE(review_feedback,'')||$2, updated_at=now() "
                            "WHERE job_id=$1",
                            job.job_id, f" | watchdog 자동종료: {stall_minutes}분 스톨",
                            f"watchdog_stall_{stall_minutes}min"
                        )
                    await _reconcile_job_goal_links(job.job_id)
                    job.status = "error"
                    job.phase = "error"
                    _active_jobs.pop(job.job_id, None)
                    _stall_chat_count.pop(job.job_id, None)
                    logger.warning(f"pipeline_c_watchdog_auto_killed job={job.job_id} after {stall_minutes}min")
                except Exception as _ke:
                    logger.error(f"pipeline_c_watchdog_kill_err job={job.job_id}: {_ke}")


_screen_verify_inflight: set[str] = set()


async def _notify_post_deploy_screen_result(
    *, job_id: str, session_id: Any, project: str, state: str, reason: str, plan: Any, summary: Any
) -> None:
    """failed/unverifiable 만 채팅 경보. 자동 롤백은 하지 않고 롤백 승인 카드 안내만 한다."""
    if not session_id:
        logger.warning("post_deploy_screen_alert_no_session job=%s state=%s", job_id, state)
        return
    from app.services.session_reporter import post_session_report

    plan_url = (plan or {}).get("url") if isinstance(plan, dict) else None
    if state == "failed":
        headline = f"❌ **배포 후 화면 검증 실패** `{job_id}`"
        guide = (
            "배포된 화면이 검증 계획대로 동작하지 않습니다. 작업 상태는 done 으로 유지됩니다. "
            "롤백이 필요하면 롤백 승인 카드로 요청하세요. (자동 롤백은 하지 않습니다.)"
        )
    else:
        headline = f"⚠️ **배포 후 화면 검증 판단 불가** `{job_id}`"
        guide = (
            "1회 재시도 후에도 브라우저 검증을 끝내지 못했습니다(실패로 단정하지 않음). "
            "아래 R-E2E API 폴백 결과를 확인하고, 필요하면 e2e_verify 를 수동 실행하세요."
        )
    await post_session_report(
        session_id=session_id,
        title=f"배포 후 화면 검증 {state}: {job_id}",
        body=(
            f"{headline}\n프로젝트: {project} | 대상: {plan_url or '검증 계획 없음'}\n"
            f"사유: {reason}\n\n{guide}\n\n```json\n{json.dumps(summary or {}, ensure_ascii=False, default=str)[:1500]}\n```"
        ),
        status="error",
        source="pipeline_runner",
        project=project,
        metadata={"job_id": job_id, "event": f"screen_verify_{state}", "reason": reason},
        intent="pipeline_c",
        idempotency_key=f"screen_verify_{state}:{job_id}",
    )


async def _run_post_deploy_screen_verify() -> None:
    """워치독 주기마다: 배포 완료된 화면 작업에 e2e_verify 를 돌린다(동시 최대 2건, 백그라운드)."""
    try:
        from app.core.db_pool import get_pool
        from app.services.e2e_verify import run_post_deploy_cycle, verify_screen_job

        pool = get_pool()

        async def _verify(job: dict) -> None:
            await verify_screen_job(job, pool=pool, notify=_notify_post_deploy_screen_result)

        async with pool.acquire() as conn:
            await run_post_deploy_cycle(conn, inflight=_screen_verify_inflight, verify_job=_verify)
    except Exception as e:
        if "DB pool" not in str(e):
            logger.warning(f"post_deploy_screen_verify_error: {e}")


_ORPHAN_RESULT_COLLECTED_MARKER = "[watchdog_result_collected]"


async def _claim_orphan_result_collection(
    conn,
    *,
    job_id: str,
    status: str,
    result: str,
    exit_code: str,
):
    """Atomically claim a detached result so blue/green watchdogs report it once."""
    return await conn.fetchrow(
        """
        UPDATE pipeline_jobs
        SET status = $2,
            phase = $2,
            result_output = $3,
            review_feedback = COALESCE(review_feedback, '') || $4,
            updated_at = NOW()
        WHERE job_id = $1
          AND COALESCE(review_feedback, '') NOT LIKE '%' || $5 || '%'
        RETURNING chat_session_id
        """,
        job_id,
        status,
        result[:5000],
        f" | {_ORPHAN_RESULT_COLLECTED_MARKER}: exit={exit_code}",
        _ORPHAN_RESULT_COLLECTED_MARKER,
    )


async def _collect_orphan_results():
    """
    2분마다 실행: DB에서 error 상태인 최근 작업 중 원격 .done 파일이 존재하는 것을 수거.
    서버 재시작으로 폴링이 죽었지만 원격 Claude Code는 완료된 경우를 처리.
    """
    try:
        from app.core.db_pool import get_pool
        pool = get_pool()
        async with pool.acquire() as conn:
            # 최근 2시간 이내 error 처리된 작업 (서버 재시작으로 중단된 것만)
            rows = await conn.fetch(
                """
                SELECT job_id, chat_session_id, project, review_feedback
                FROM pipeline_jobs
                WHERE status = 'error'
                  AND review_feedback LIKE '%서버 재시작으로 중단%'
                  AND review_feedback NOT LIKE '%[watchdog_result_collected]%'
                  AND updated_at > NOW() - INTERVAL '2 hours'
                ORDER BY updated_at DESC LIMIT 5
                """
            )
            if not rows:
                return

            for row in rows:
                _jid = row["job_id"]
                _proj = row["project"]
                _conf = PROJECT_MAP.get(_proj.upper(), {})
                _server = _conf.get("server", "")
                _ssh_port = _conf.get("port", "22")
                _done_file = f"/tmp/pipeline_c_{_jid}.done"
                _out_file = f"/tmp/pipeline_c_{_jid}.out"

                try:
                    if _server and _server != "host.docker.internal":
                        _cmd = f"ssh -o ConnectTimeout=10 -o StrictHostKeyChecking=no -p {_ssh_port} root@{_server} 'cat {_done_file} 2>/dev/null'"
                    else:
                        _cmd = f"cat {_done_file} 2>/dev/null"
                    _proc = await asyncio.create_subprocess_shell(
                        _cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    )
                    _stdout, _ = await asyncio.wait_for(_proc.communicate(), timeout=15)
                    _exit_str = _stdout.decode("utf-8", errors="replace").strip()
                    if not _exit_str:
                        continue  # .done 파일 없음 = 아직 완료 안 됨

                    # .done 존재 → 결과 수거
                    if _server and _server != "host.docker.internal":
                        _rcmd = f"ssh -o ConnectTimeout=10 -o StrictHostKeyChecking=no -p {_ssh_port} root@{_server} 'tail -c 50000 {_out_file} 2>/dev/null'"
                    else:
                        _rcmd = f"tail -c 50000 {_out_file} 2>/dev/null"
                    _rproc = await asyncio.create_subprocess_shell(
                        _rcmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    )
                    _rstdout, _ = await asyncio.wait_for(_rproc.communicate(), timeout=15)
                    _result = _rstdout.decode("utf-8", errors="replace").strip()[:_MAX_OUTPUT_CHARS]
                    _ok = _exit_str.strip() == "0"
                    _st = "done" if _ok else "error"

                    _claimed_row = await _claim_orphan_result_collection(
                        conn,
                        job_id=_jid,
                        status=_st,
                        result=_result,
                        exit_code=_exit_str,
                    )
                    if not _claimed_row:
                        logger.info("watchdog_orphan_duplicate_skipped: job=%s", _jid)
                        continue
                    # 결과 수거를 claim 한 슬롯만 목표 링크를 재조정한다 (중복 반영 방지).
                    await _reconcile_job_goal_links(_jid)

                    _sid = _claimed_row.get("chat_session_id") or row.get("chat_session_id")
                    if _sid:
                        _emoji = "✅" if _ok else "⚠️"
                        await conn.execute(
                            """INSERT INTO chat_messages (session_id,role,content,intent,cost,tokens_in,tokens_out,attachments,sources,tools_called)
                            VALUES($1::uuid,'assistant',$2,'runner_notification',0,0,0,'[]'::jsonb,'[]'::jsonb,'[]'::jsonb)""",
                            _sid,
                            f"{_emoji} **[Pipeline Runner 결과 수거]** `{_jid}`\n프로젝트: **{_proj}** | exit={_exit_str}\n\n**결과:**\n{_result[:1500]}",
                        )
                        await conn.execute(
                            "UPDATE chat_sessions SET message_count=message_count+1, updated_at=NOW() WHERE id=$1::uuid",
                            _sid,
                        )
                        try:
                            from app.services.chat_service import trigger_ai_reaction
                            await trigger_ai_reaction(
                                _sid,
                                f"[시스템] Pipeline Runner 작업 `{_jid}` (프로젝트: {_proj})이 완료되었습니다. "
                                f"결과: {_result[:500]}\n\n위 결과를 확인하고 필요한 후속 조치가 있으면 보고해주세요."
                            )
                        except Exception:
                            pass

                    logger.info(f"watchdog_orphan_collected: job={_jid} exit={_exit_str} output={len(_result)}자")

                except asyncio.TimeoutError:
                    pass  # SSH 타임아웃 — 다음 주기에 재시도
                except Exception as _e:
                    logger.debug(f"watchdog_orphan_check_error: job={_jid} err={_e}")
    except Exception as e:
        if "DB pool" not in str(e):
            logger.debug(f"watchdog_orphan_collect_error: {e}")
