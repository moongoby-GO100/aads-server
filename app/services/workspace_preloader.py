"""
F6: Workspace Preloading — 매 턴 현재 프로젝트의 최근 facts + 활성 이슈 + 마지막 세션 요약 자동 주입.
Layer 2.5로 주입, ~1000 tokens.

오케스트레이터 워크스페이스(CEO 통합지시 등)는 자기 프로젝트 facts만이 아니라
핵심 프로젝트(AADS/KIS/GO100/SF/NTV2/NAS) 전체의 최신 변경을 프로젝트별로 고르게 주입한다.
일반 프로젝트 워크스페이스는 기존처럼 해당 프로젝트만 격리 주입한다(세션 간 맥락 섞임 방지).
"""
from __future__ import annotations

import os
import uuid
from typing import Optional

import structlog

from app.core.memory_recall import FactContext

logger = structlog.get_logger(__name__)

_PRELOAD_ENABLED = os.getenv("WORKSPACE_PRELOAD_ENABLED", "true").lower() == "true"
_PRELOAD_TOKEN_BUDGET = int(os.getenv("WORKSPACE_PRELOAD_TOKENS", "1000"))
# 오케스트레이터 워크스페이스는 전 프로젝트를 담아야 하므로 예산을 별도로 둔다.
_PRELOAD_TOKEN_BUDGET_ORCHESTRATOR = int(os.getenv("WORKSPACE_PRELOAD_TOKENS_ORCHESTRATOR", "1800"))

# 전 프로젝트 통합 관리 워크스페이스 키 (쉼표 구분, 기본 CEO)
_ORCHESTRATOR_WORKSPACES = {
    k.strip().upper()
    for k in os.getenv("WORKSPACE_ORCHESTRATOR_KEYS", "CEO").split(",")
    if k.strip()
}
# 오케스트레이터가 항상 인지해야 하는 핵심 프로젝트
_CORE_PROJECTS = [
    p.strip().upper()
    for p in os.getenv("WORKSPACE_ORCHESTRATOR_PROJECTS", "AADS,KIS,GO100,SF,NTV2,NAS").split(",")
    if p.strip()
]
# 오케스트레이터 모드에서 프로젝트당 최대 주입 건수 (특정 프로젝트 편중 방지)
_PER_PROJECT_STRATEGIC = 2
_PER_PROJECT_FACTS = 2

# Match both raw headers and the flattened headers in legacy promoted subjects.
_RUNNER_HEADER_SUBJECT_PATTERN = (
    r"^[[:space:]]*([^:]*변경 (감지|승격):[[:space:]]*)?"
    r"([A-Z_]+[[:space:]]*:|[A-Z_]+$|"
    r"(NO_AUTO_REWORK|ALLOW_DUP_JOB|PUSH_ONLY|DEPLOY_POLICY[A-Z_]*|START_BASE|"
    r"NO_REUSE_[A-Z_]*|TARGET|TASK_ID|GOAL_[A-Z_]*|MILESTONE[A-Z_]*|"
    r"REWORK_OF|RETRY_OF[A-Z_]*|APPROVAL|PRIORITY|SIZE)([[:space:]:]|$))"
)

# Phase 1-3: CEO 세션 프로젝트별 최근 7일 핵심 변경 요약 (프로젝트당 500자, 전체 3000자 이내)
_DIGEST_CATEGORIES = [
    "feature_change",
    "architecture_decision",
    "error_resolution",
    "ceo_instruction",
]
_DIGEST_LOOKBACK_DAYS = 7
_DIGEST_TOP_N = 5
_DIGEST_CHAR_BUDGET_PER_PROJECT = 500
_DIGEST_CHAR_BUDGET_TOTAL = 3000


def is_orchestrator_workspace(project: Optional[str]) -> bool:
    return bool(project) and project.strip().upper() in _ORCHESTRATOR_WORKSPACES


def _scope_projects(project: str) -> list[str]:
    """주입 대상 프로젝트 목록. 오케스트레이터면 자기 자신 + 핵심 프로젝트 전체."""
    key = project.strip().upper()
    if key in _ORCHESTRATOR_WORKSPACES:
        seen: list[str] = [key]
        for p in _CORE_PROJECTS:
            if p not in seen:
                seen.append(p)
        return seen
    return [key]


def _fmt_line(r, orchestrator: bool, label: str) -> str:
    ts = r["created_at"].strftime("%m/%d") if r["created_at"] else ""
    proj = f"[{r['project']}]" if orchestrator and r["project"] else ""
    return f"  - [{ts}]{proj}[{label}] {r['subject']}"


async def build_workspace_preload(
    project: Optional[str] = None,
    session_id: Optional[str] = None,
) -> str:
    """현재 프로젝트의 최근 facts + 마지막 세션 요약을 Layer 2.5로 주입.

    Returns:
        XML-wrapped preload context string.
    """
    if not _PRELOAD_ENABLED or not project:
        return ""

    try:
        import asyncio
        from app.services.ceo_pattern_tracker import get_predicted_interests

        orchestrator = is_orchestrator_workspace(project)
        scope = _scope_projects(project)
        budget = _PRELOAD_TOKEN_BUDGET_ORCHESTRATOR if orchestrator else _PRELOAD_TOKEN_BUDGET

        digest_coro = (
            _get_project_change_digest() if orchestrator else _empty_str()
        )
        (
            strategic_changes, recent_facts, last_summary, predicted_interests,
            error_warnings, project_digest, project_decisions,
        ) = await asyncio.gather(
            _get_strategic_project_changes(scope, orchestrator),
            _get_recent_facts(scope, orchestrator),
            _get_last_session_summary(scope, session_id),
            get_predicted_interests(),
            _get_error_pattern_warnings(scope, orchestrator),  # P2: 에러 패턴 자동 경고
            digest_coro,  # Phase 1-3: 프로젝트별 최근 7일 핵심 변경 요약 (CEO 전용)
            _get_project_decisions(scope, session_id),
            return_exceptions=True,
        )

        parts = []
        from app.core.token_utils import estimate_tokens
        total = 0

        # P2: 에러 패턴 경고 (최우선 주입)
        if isinstance(error_warnings, str) and error_warnings:
            t = estimate_tokens(error_warnings)
            if total + t <= budget:
                parts.append(error_warnings)
                total += t

        # 진행 중인 정책 결정을 일반 변경보다 먼저 배정한다.
        if isinstance(project_decisions, str) and project_decisions:
            t = estimate_tokens(project_decisions)
            if total + t <= budget:
                parts.append(project_decisions)
                total += t

        # 중요 아키텍처/기능/API/데이터 모델 변경 (세션 자동 인지 핵심)
        if isinstance(strategic_changes, str) and strategic_changes:
            t = estimate_tokens(strategic_changes)
            if total + t <= budget:
                parts.append(strategic_changes)
                total += t

        # Phase 1-3: 프로젝트별 최근 7일 핵심 변경 요약 (CEO 전용, 기존 항목과 별도 예산)
        if isinstance(project_digest, str) and project_digest:
            t = estimate_tokens(project_digest)
            if total + t <= budget:
                parts.append(project_digest)
                total += t

        # 최근 사실 (최대 10건)
        if isinstance(recent_facts, str) and recent_facts:
            t = estimate_tokens(recent_facts)
            if total + t <= budget:
                parts.append(recent_facts)
                total += t

        # 마지막 세션 요약
        if isinstance(last_summary, str) and last_summary:
            t = estimate_tokens(last_summary)
            if total + t <= budget:
                parts.append(last_summary)
                total += t

        # A3: CEO 패턴 기반 예상 관심사항
        if isinstance(predicted_interests, str) and predicted_interests:
            interest_block = f"예상 관심사항:\n{predicted_interests}"
            t = estimate_tokens(interest_block)
            if total + t <= budget:
                parts.append(interest_block)
                total += t

        if not parts:
            return ""

        content = "\n".join(parts)
        header = (
            f"## 프로젝트 컨텍스트 ({project} · 통합 감시: {','.join(scope[1:])})"
            if orchestrator and len(scope) > 1
            else f"## 프로젝트 컨텍스트 ({project})"
        )
        block = (
            f"<workspace_preload>\n"
            f"{header}\n"
            f"{content}\n"
            f"</workspace_preload>"
        )

        logger.info(
            "workspace_preload_injected",
            project=project, tokens=total, orchestrator=orchestrator, scope=scope,
        )
        return FactContext(block, (fid for part in parts for fid in getattr(part, "fact_ids", ())))

    except Exception as e:
        logger.debug("workspace_preload_error", error=str(e))
        return ""


async def _get_strategic_project_changes(scope: list[str], orchestrator: bool) -> str:
    """세션이 반드시 알아야 하는 프로젝트 중요 변경을 우선 주입.

    오케스트레이터 모드: 프로젝트별 최신 _PER_PROJECT_STRATEGIC건씩 고르게 주입.
    """
    try:
        from app.core.db_pool import get_pool
        pool = get_pool()

        categories = [
            "architecture_decision",
            "feature_change",
            "api_contract",
            "data_model_change",
        ]
        # Deduplicate before project ranking/LIMIT so one job cannot fill the slots.
        # detail is legacy free text as well as JSON; extracting the job ID avoids
        # casting malformed historical text to jsonb.
        eligible_sql = """
            WITH eligible AS (
                SELECT id, project, category, subject, detail, created_at,
                       updated_at, referenced_count, confidence,
                       ROW_NUMBER() OVER (
                           PARTITION BY project, COALESCE(
                               NULLIF(substring(detail::text FROM
                                   '"job_id"[[:space:]]*:[[:space:]]*"([^"]+)"'), ''),
                               id::text)
                           ORDER BY confidence DESC, updated_at DESC, created_at DESC, id
                       ) AS job_rn
                FROM memory_facts
                WHERE project = ANY($1::text[])
                  AND category = ANY($2::text[])
                  AND superseded_by IS NULL
                  AND confidence >= 0.7
                  AND subject !~ $3
            )
        """
        async with pool.acquire() as conn:
            if orchestrator:
                rows = await conn.fetch(
                    eligible_sql +
                    """
                    SELECT id, project, category, subject, detail, created_at, referenced_count, confidence
                    FROM (
                        SELECT id, project, category, subject, detail, created_at, referenced_count, confidence,
                               ROW_NUMBER() OVER (
                                   PARTITION BY project
                                   ORDER BY updated_at DESC, created_at DESC, confidence DESC
                               ) AS rn
                        FROM eligible
                        WHERE job_rn = 1
                    ) ranked
                    WHERE rn <= $4
                    ORDER BY created_at DESC
                    LIMIT 12
                    """,
                    scope, categories, _RUNNER_HEADER_SUBJECT_PATTERN, _PER_PROJECT_STRATEGIC,
                )
            else:
                rows = await conn.fetch(
                    eligible_sql +
                    """
                    SELECT id, project, category, subject, detail, created_at, referenced_count, confidence
                    FROM eligible
                    WHERE job_rn = 1
                    ORDER BY confidence DESC, updated_at DESC, created_at DESC
                    LIMIT 6
                    """,
                    scope, categories, _RUNNER_HEADER_SUBJECT_PATTERN,
                )
            if not rows:
                return ""

            labels = {
                "architecture_decision": "구조",
                "feature_change": "기능",
                "api_contract": "API",
                "data_model_change": "DB",
            }
            lines = [_fmt_line(r, orchestrator, labels.get(r["category"], r["category"])) for r in rows]
            title = "## 최근 중요 변경 자동 인지 (전 프로젝트):" if orchestrator else "## 최근 중요 변경 자동 인지:"
            return FactContext(title + "\n" + "\n".join(lines), [r["id"] for r in rows])
    except Exception as e:
        logger.debug("workspace_preload_strategic_changes_error", error=str(e))
        return ""


async def _get_project_decisions(scope: list[str], session_id: Optional[str]) -> str:
    """Recent active decisions, isolated by the current session's tenant."""
    try:
        from app.core.db_pool import get_pool

        # There is no trusted tenant when the preload has no bound session.
        # Do not fall back to reading every tenant's ledger.
        if not session_id:
            return ""
        session_uuid = uuid.UUID(str(session_id))
        async with get_pool().acquire() as conn:
            flag = await conn.fetchrow(
                "SELECT enabled, scope FROM feature_flags WHERE flag_key='project_decision_inject'"
            )
            if flag is not None and not flag["enabled"]:
                return ""
            tenant_id = await conn.fetchval(
                "SELECT tenant_id FROM chat_sessions WHERE id = $1", session_uuid,
            )
            if tenant_id is None:
                return ""
            rows = await conn.fetch(
                """
                SELECT entry_key, title, summary, body, priority, updated_at
                FROM project_handover_entries
                WHERE tenant_id = $1::uuid
                  AND project_key = ANY($2::text[])
                  AND status = 'active'
                  AND updated_at >= NOW() - interval '14 days'
                  AND ((entry_type = 'decision' AND priority IN ('P0', 'P1'))
                       OR metadata->>'policy_broadcast' = 'true')
                ORDER BY (COALESCE(metadata->>'policy_broadcast', 'false') = 'true') DESC,
                         priority, updated_at DESC
                LIMIT 5
                """,
                tenant_id, scope,
            )
        if not rows:
            return ""
        lines = ["## 진행 중인 프로젝트 결정:"]
        for row in rows[:5]:
            date = row["updated_at"].strftime("%m/%d")
            summary = row["summary"] or (row["body"] or "")[:160]
            title = " ".join(row["title"].split())
            summary = " ".join(summary.split())
            lines.append(
                f"- [{date}][{row['priority']}] {title} — {summary} ({row['entry_key']})"
            )
        return "\n".join(lines)[:1200]
    except Exception as exc:
        logger.debug("workspace_preload_decisions_error", error=str(exc))
        return ""


async def _empty_str() -> str:
    return ""


async def _get_project_change_digest() -> str:
    """Phase 1-3: CEO 통합지시 세션용 — 6개 핵심 프로젝트별 최근 7일 핵심 변경 상위 5건.

    프로젝트당 500자, 전체 3000자 이내로 압축해 CEO가 전 프로젝트 최신 동향을
    한눈에 파악하도록 한다. 기존 _get_strategic_project_changes/_get_recent_facts와
    달리 category=ceo_instruction/error_resolution까지 포함한 별도 요약이다.
    """
    try:
        from app.core.db_pool import get_pool
        pool = get_pool()

        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT id, project, category, subject, created_at
                FROM (
                    SELECT id, project, category, subject, created_at,
                           ROW_NUMBER() OVER (
                               PARTITION BY project
                               ORDER BY created_at DESC
                           ) AS rn
                    FROM memory_facts
                    WHERE project = ANY($1::text[])
                      AND category = ANY($2::text[])
                      AND superseded_by IS NULL
                      AND created_at >= NOW() - INTERVAL '{_DIGEST_LOOKBACK_DAYS} days'
                ) ranked
                WHERE rn <= $3
                ORDER BY project, created_at DESC
                """,
                _CORE_PROJECTS, _DIGEST_CATEGORIES, _DIGEST_TOP_N,
            )
            if not rows:
                return ""

            labels = {
                "feature_change": "기능",
                "architecture_decision": "구조",
                "error_resolution": "에러해결",
                "ceo_instruction": "지시",
            }

            by_project: dict[str, list] = {}
            for r in rows:
                by_project.setdefault(r["project"], []).append(r)

            project_blocks = []
            fact_ends = []
            content_len = 0
            for proj in _CORE_PROJECTS:
                proj_rows = by_project.get(proj)
                if not proj_rows:
                    continue
                lines = [f"[{proj}]"]
                project_len = len(lines[0])
                project_fact_ends = []
                for r in proj_rows:
                    ts = r["created_at"].strftime("%m/%d") if r["created_at"] else ""
                    label = labels.get(r["category"], r["category"])
                    line = f"  - [{ts}][{label}] {r['subject']}"
                    lines.append(line)
                    project_len += 1 + len(line)
                    project_fact_ends.append((r["id"], project_len))
                block = "\n".join(lines)
                project_cutoff = len(block)
                if len(block) > _DIGEST_CHAR_BUDGET_PER_PROJECT:
                    block = block[:_DIGEST_CHAR_BUDGET_PER_PROJECT - 1] + "…"
                    project_cutoff = len(block) - 1
                fact_ends.extend((fid, content_len + end) for fid, end in project_fact_ends
                                 if end <= project_cutoff)
                project_blocks.append(block)
                content_len += len(block) + 1

            if not project_blocks:
                return ""

            content = "\n".join(project_blocks)
            cutoff = len(content)
            if len(content) > _DIGEST_CHAR_BUDGET_TOTAL:
                content = content[:_DIGEST_CHAR_BUDGET_TOTAL - 1] + "…"
                cutoff = len(content) - 1

            return FactContext("## 최근 7일 프로젝트별 핵심 변경 요약:\n" + content,
                               (fid for fid, end in fact_ends if end <= cutoff))
    except Exception as e:
        logger.debug("workspace_preload_project_digest_error", error=str(e))
        return ""


async def _get_error_pattern_warnings(scope: list[str], orchestrator: bool) -> str:
    """P2: 프로젝트의 최근 error_pattern 상위 3건(오케스트레이터는 프로젝트당 1건, 최대 6건)을 경고로 주입."""
    try:
        from app.core.db_pool import get_pool
        pool = get_pool()

        async with pool.acquire() as conn:
            if orchestrator:
                rows = await conn.fetch(
                    """
                    SELECT id, project, subject, detail, referenced_count, confidence
                    FROM (
                        SELECT id, project, subject, detail, referenced_count, confidence,
                               ROW_NUMBER() OVER (
                                   PARTITION BY project
                                   ORDER BY referenced_count DESC, updated_at DESC
                               ) AS rn
                        FROM memory_facts
                        WHERE project = ANY($1::text[])
                          AND category = 'error_pattern'
                          AND superseded_by IS NULL
                          AND confidence > 0.5
                    ) ranked
                    WHERE rn <= 1
                    ORDER BY referenced_count DESC
                    LIMIT 6
                    """,
                    scope,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT id, project, subject, detail, referenced_count, confidence
                    FROM memory_facts
                    WHERE project = ANY($1::text[])
                      AND category = 'error_pattern'
                      AND superseded_by IS NULL
                      AND confidence > 0.5
                    ORDER BY referenced_count DESC, updated_at DESC
                    LIMIT 3
                    """,
                    scope,
                )
            if not rows:
                return ""

            lines = []
            for r in rows:
                ref = r["referenced_count"] or 0
                proj = f"[{r['project']}] " if orchestrator and r["project"] else ""
                lines.append(f"  ⚠️ {proj}[{ref}회 발생] {r['subject']}")
            return FactContext("## 반복 에러 패턴 경고 (유사 작업 시 주의):\n" + "\n".join(lines), [r["id"] for r in rows])
    except Exception as e:
        logger.debug("workspace_preload_error_pattern_error", error=str(e))
        return ""


async def _get_recent_facts(scope: list[str], orchestrator: bool) -> str:
    """프로젝트의 최근 memory_facts 10건. P4: discovery confidence<0.5 제외.

    오케스트레이터 모드: 프로젝트별 상위 _PER_PROJECT_FACTS건씩 고르게 주입(최대 12건).
    """
    try:
        from app.core.db_pool import get_pool
        pool = get_pool()

        score_sql = """(
                    confidence * 0.4
                    + LEAST(1.0, referenced_count::float / 20.0) * 0.4
                    + (1.0 / (1.0 + EXTRACT(EPOCH FROM (NOW() - created_at)) / 86400.0)) * 0.2
                )"""
        async with pool.acquire() as conn:
            if orchestrator:
                rows = await conn.fetch(
                    f"""
                    SELECT id, project, category, subject, detail, created_at, referenced_count, confidence
                    FROM (
                        SELECT id, project, category, subject, detail, created_at, referenced_count, confidence,
                               ROW_NUMBER() OVER (PARTITION BY project ORDER BY {score_sql} DESC) AS rn
                        FROM memory_facts
                        WHERE project = ANY($1::text[])
                          AND superseded_by IS NULL
                          AND confidence > 0.4
                          AND NOT (category = 'discovery' AND confidence < 0.5)
                    ) ranked
                    WHERE rn <= $2
                    ORDER BY created_at DESC
                    LIMIT 12
                    """,
                    scope, _PER_PROJECT_FACTS,
                )
            else:
                rows = await conn.fetch(
                    f"""
                    SELECT id, project, category, subject, detail, created_at, referenced_count, confidence
                    FROM memory_facts
                    WHERE project = ANY($1::text[])
                      AND superseded_by IS NULL
                      AND confidence > 0.4
                      AND NOT (category = 'discovery' AND confidence < 0.5)
                    ORDER BY {score_sql} DESC
                    LIMIT 10
                    """,
                    scope,
                )
            if not rows:
                return ""

            lines = []
            for r in rows:
                ref = r["referenced_count"] if "referenced_count" in r.keys() else 0
                line = _fmt_line(r, orchestrator, r["category"])
                if ref and ref > 5:
                    line += f" (참조:{ref}회)"
                lines.append(line)
            title = "최근 사실 (전 프로젝트):" if orchestrator else "최근 사실:"
            return FactContext(title + "\n" + "\n".join(lines), [r["id"] for r in rows])
    except Exception as e:
        logger.debug("workspace_preload_facts_error", error=str(e))
        return ""


async def _get_last_session_summary(scope: list[str], current_session_id: Optional[str]) -> str:
    """프로젝트의 마지막 세션 요약 (오케스트레이터는 범위 내 어느 프로젝트든 최신 1건)."""
    try:
        from app.core.db_pool import get_pool
        pool = get_pool()

        async with pool.acquire() as conn:
            scope_tenant_id = None
            scope_user_id = None
            current_uuid = None
            if current_session_id:
                try:
                    current_uuid = uuid.UUID(str(current_session_id))
                except (TypeError, ValueError):
                    current_uuid = None
                if current_uuid is not None:
                    scope_row = await conn.fetchrow(
                        "SELECT tenant_id, user_id FROM chat_sessions WHERE id = $1",
                        current_uuid,
                    )
                    if scope_row:
                        scope_tenant_id = str(scope_row["tenant_id"]) if scope_row["tenant_id"] else None
                        scope_user_id = str(scope_row["user_id"]) if scope_row["user_id"] else None

            if scope_tenant_id or scope_user_id or current_uuid is not None:
                row = await conn.fetchrow(
                    """
                    SELECT sn.summary, sn.key_decisions, sn.created_at
                    FROM session_notes sn
                    JOIN chat_sessions cs ON sn.session_id = cs.id
                    WHERE sn.projects_discussed::text[] && $1::text[]
                      AND ($2::uuid IS NULL OR cs.tenant_id = $2::uuid)
                      AND ($3::text IS NULL OR cs.user_id = $3::text)
                      AND ($4::uuid IS NULL OR cs.id <> $4::uuid)
                    ORDER BY sn.created_at DESC
                    LIMIT 1
                    """,
                    scope,
                    scope_tenant_id,
                    scope_user_id,
                    current_uuid,
                )
            else:
                row = await conn.fetchrow(
                    """
                    SELECT summary, key_decisions, created_at
                    FROM session_notes
                    WHERE projects_discussed::text[] && $1::text[]
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    scope,
                )
            if not row:
                return ""

            ts = row["created_at"].strftime("%m/%d %H:%M") if row["created_at"] else ""
            summary = row["summary"] or ""
            decisions = list(row.get("key_decisions") or [])
            text = f"마지막 세션 요약 ({ts}): {summary[:200]}"
            if decisions:
                text += f"\n  결정사항: {', '.join(decisions[:3])}"
            return text
    except Exception as e:
        logger.debug("workspace_preload_summary_error", error=str(e))
        return ""
