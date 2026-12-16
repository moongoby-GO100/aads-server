"""Goals API — 목표 Control Loop 엔드포인트."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from app.auth import TenantRole, require_tenant_role
from app.core.goal_work_hierarchy_policy import goal_work_hierarchy_enabled
from app.services import goal_approval_policy_schema as policy_schema
from app.services.goal_grant_suspension import sync_goal_grants
from app.services.goal_owner_resolver import goal_owner_binding_policy as _resolver_owner_binding_policy
from app.services.approval_profiles import profile_for_project, profile_options

logger = logging.getLogger(__name__)
router = APIRouter()
require_tenant_viewer = require_tenant_role(TenantRole.VIEWER)
require_tenant_member = require_tenant_role(TenantRole.MEMBER)
require_tenant_admin = require_tenant_role(TenantRole.ADMIN)

_SESSION_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def resolve_session_ref(ref: str) -> str:
    """세션 링크나 세션 ID 에서 세션 id 를 꺼낸다.

    2026-09-17 대표님 지시 — "목표카드에 주도가 등록 안 되어 있으면 내가 직접
    세션링크를 등록할 수 있게 해줘".

    후보 목록은 **이미 붙어 있는 세션이 있어야** 워크스페이스를 알 수 있었다.
    그래서 담당이 하나도 없는 목표는 목록이 비고, 붙일 방법이 없었다.
    링크를 그대로 받으면 그 막다른 길이 사라진다.

    받는 형태 — 대표님이 주소창에서 복사하시는 것 전부:
      https://aads.newtalk.kr/chat#<세션ID>
      https://aads.newtalk.kr/chat?session=<세션ID>
      /chat/<세션ID>
      <세션ID>

    맨 뒤 UUID 를 쓴다. 링크에 워크스페이스 id 가 함께 붙는 형태에서도
    세션 id 가 뒤에 오기 때문이다.
    """
    text = (ref or "").strip()
    if not text:
        raise HTTPException(
            status_code=400, detail="세션 링크 또는 세션 ID를 넣어 주십시오"
        )
    found = _SESSION_UUID_RE.findall(text)
    if not found:
        raise HTTPException(
            status_code=400,
            detail=(
                "링크에서 세션 ID를 찾지 못했습니다. "
                "예: https://aads.newtalk.kr/chat#0a1b2c3d-.... "
                "담당 채팅창을 열고 주소창을 그대로 붙여넣어 주십시오."
            ),
        )
    return found[-1].lower()


class MilestoneCreateRequest(BaseModel):
    idempotency_key: Optional[str] = Field(None, min_length=1, max_length=200)

    @field_validator("idempotency_key")
    @classmethod
    def validate_idempotency_key(cls, value):
        if value is not None and not value.strip():
            raise ValueError("idempotency_key must not be blank")
        return value

    title: str
    sequence: int
    description: Optional[str] = None
    epics: Optional[list[dict[str, Any]]] = None
    completion_criteria: Optional[str] = None
    auto_advance: bool = True
    owner_session_id: Optional[UUID] = None
    owner_role_key: Optional[str] = Field(None, max_length=100)


class MilestoneOwnerRequest(BaseModel):
    owner_session_id: UUID
    owner_role_key: Optional[str] = Field(None, max_length=100)


class GoalCreateRequest(BaseModel):
    description: Optional[str] = None
    project: str
    title: str
    priority: str = "P2"
    success_criteria: Optional[str] = None
    parent_goal_id: Optional[str] = None
    milestones: Optional[list[MilestoneCreateRequest]] = None
    owner_session_id: Optional[str] = None  # 명시 담당 세션 (생략하면 owner_role_key/후보로 확정)
    owner_role_key: Optional[str] = Field(None, max_length=100)
    activate: bool = False


class LinkTaskRequest(BaseModel):
    milestone_id: Optional[str] = None
    task_type: str
    task_id: str


class GoalUpdateRequest(BaseModel):
    title: Optional[str] = None
    priority: Optional[str] = None
    description: Optional[str] = None
    success_criteria: Optional[str] = None
    status: Optional[str] = None
    deadline: Optional[str] = None


class GoalPauseRequest(BaseModel):
    reason: str


class TriageActionRequest(BaseModel):
    goal_id: UUID
    action: Literal["resume", "pause", "close", "merge", "unblock"]
    merge_into: Optional[UUID] = None
    reason: Optional[str] = Field(None, max_length=500)


class TriageApplyRequest(BaseModel):
    keep_p0: list[UUID] = Field(default_factory=list, max_length=3)
    actions: list[TriageActionRequest] = Field(default_factory=list, max_length=200)
    candidates_version: str = Field(min_length=1, max_length=128)


class GoalOrderRequest(BaseModel):
    priority_order: int = Field(ge=1, le=1_000_000)


class GoalReorderRequest(BaseModel):
    goal_ids: list[UUID] = Field(min_length=1, max_length=500)


class TaskStatusRequest(BaseModel):
    task_type: str
    task_id: str
    status: str
    # phase 는 선택 — terminated/review_failed/blocked_dependency 같은 별칭을
    # status 와 함께 넘기면 정규화가 실패 상태를 놓치지 않는다 (하위호환).
    phase: Optional[str] = None


@router.get("/goals")
async def list_goals(
    project: Optional[str] = Query(None),
    context: dict[str, Any] = Depends(require_tenant_viewer),
):
    from app.services.goal_manager import goal_state_machine
    return await goal_state_machine.list_goals(project, tenant_id=_tenant_id(context))


@router.post("/goals")
async def create_goal(
    req: GoalCreateRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    from app.core.db_pool import get_pool
    from app.services.goal_registration import register_goal, validation_errors
    from app.services.goal_work_hierarchy import ActorScope

    tenant_id = _tenant_id(context)
    _, user_id, internal_admin = _tenant_identity(context)
    if any(ms.owner_session_id or ms.owner_role_key for ms in req.milestones or []):
        raise HTTPException(status_code=422, detail="milestone_owner_requires_existing_goal")
    if any(ms.idempotency_key is not None for ms in req.milestones or []):
        raise HTTPException(status_code=422, detail="milestone_idempotency_requires_existing_goal")
    inp = {
        "goal": {
            "project": req.project, "title": req.title, "priority": req.priority,
            "description": req.description, "success_criteria": req.success_criteria,
            "parent_goal_id": req.parent_goal_id,
            "owner_role_key": req.owner_role_key,
        },
        "milestones": [
            {
                **{
                    k: v for k, v in ms.model_dump(exclude={"idempotency_key"}).items()
                    # None 담당 키는 넘기지 않는다: validation_errors 는 키 존재 시 UUID 를 요구한다.
                    if not (k in ("owner_session_id", "owner_role_key") and v is None)
                },
                "sequence_order": ms.sequence,
            }
            for ms in req.milestones or []
        ],
    }
    errors = validation_errors(inp)
    if errors:
        raise HTTPException(422, detail={"error": "invalid_goal_hierarchy", "errors": errors})
    # Tenant-member authorization above permits this legacy REST creation path.
    # Registration checks owner session ownership using this authenticated actor.
    actor = ActorScope(
        tenant_id=tenant_id, session_id=None, role_key="", project=req.project,
        workspace_kind="project", user_id=user_id, internal_admin=internal_admin,
    )
    async with get_pool().acquire() as conn:
        result = await register_goal(
            conn, inp, tenant_id=tenant_id, owner_session_id=req.owner_session_id,
            actor=actor, activate=req.activate,
        )
    if result.get("error") == "p0_cap_exceeded":
        raise HTTPException(409, detail=result)
    if "error" in result:
        raise HTTPException(422, detail=result)
    return {**result, "status": "active" if req.activate else "draft"}


class GoalDocRequest(BaseModel):
    kind: str = "reference"
    doc_path: str
    title: Optional[str] = None
    note: Optional[str] = None
    document_key: Optional[str] = Field(
        None,
        description="같은 문서의 버전들을 묶는 안정 키. 생략 시 version 폴더/경로로 생성",
    )
    version: Optional[str] = Field(
        None, description="semantic version(X.Y.Z). 생략 시 /vX.Y.Z/ 경로에서 추출"
    )
    change_summary: Optional[str] = None
    status: Literal["active", "archived"] = "active"
    set_latest: bool = True


_GOAL_DOC_VERSION_RE = re.compile(r"^v?([0-9]+)\.([0-9]+)\.([0-9]+)$", re.IGNORECASE)
_GOAL_DOC_PATH_VERSION_RE = re.compile(
    r"/v([0-9]+\.[0-9]+\.[0-9]+)/([^/]+)$", re.IGNORECASE
)
_GOAL_DOC_TITLE_VERSION_RE = re.compile(
    r"(?:^|\s)v([0-9]+\.[0-9]+\.[0-9]+)(?:\s|$)", re.IGNORECASE
)
_GOAL_DOC_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_GOAL_DOCUMENT_REPO_ROOT = Path(__file__).resolve().parents[2]


def _normalize_goal_document_path(doc_path: str) -> str:
    """Store absolute document paths relative to the repository root.

    Relative paths are kept as supplied for backwards compatibility.  An
    absolute path outside this checkout cannot identify a repository document,
    so reject it instead of storing a second, non-canonical spelling.
    """
    path = Path(doc_path)
    if not path.is_absolute():
        return doc_path
    try:
        return path.resolve(strict=False).relative_to(
            _GOAL_DOCUMENT_REPO_ROOT.resolve()
        ).as_posix()
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail="doc_path must be inside repository root"
        ) from exc


def _goal_document_identity(req: GoalDocRequest, path: str) -> tuple[str, str]:
    """문서의 안정 키와 정규화된 semver를 만든다.

    `/v1.2.3/PLAN.md`와 `/v1.3.0/PLAN.md`는 자동으로 같은 계보가 된다.
    version 폴더를 제외한 전체 경로의 해시를 사용해, 파일명만 같은 별도 문서가
    하나의 키로 합쳐지지 않게 한다. 새 경로를 같은 계보에 넣으려면
    document_key를 명시한다.
    """
    path_match = _GOAL_DOC_PATH_VERSION_RE.search(path)

    raw_version = (req.version or "").strip()
    if not raw_version and path_match:
        raw_version = path_match.group(1)
    if not raw_version and req.title:
        title_match = _GOAL_DOC_TITLE_VERSION_RE.search(req.title)
        if title_match:
            raw_version = title_match.group(1)
    if not raw_version:
        raw_version = "1.0.0"

    version_match = _GOAL_DOC_VERSION_RE.fullmatch(raw_version)
    if not version_match:
        raise HTTPException(status_code=400, detail="version must be semantic X.Y.Z")
    version = ".".join(version_match.groups())

    document_key = (req.document_key or "").strip()
    if not document_key:
        if path_match:
            versionless_path = (
                f"{path[:path_match.start()]}/v/{path_match.group(2).lower()}"
            )
            digest = hashlib.sha256(versionless_path.encode("utf-8")).hexdigest()[:12]
            document_key = f"{req.kind}:{digest}"
        else:
            digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:12]
            document_key = f"{req.kind}:{digest}"
    if not _GOAL_DOC_KEY_RE.fullmatch(document_key):
        raise HTTPException(
            status_code=400,
            detail="document_key must use letters, numbers, dot, underscore, colon or hyphen",
        )
    return document_key, version


class AddOwnerRequest(BaseModel):
    # 둘 중 하나면 된다. session_ref 는 대표님이 붙여넣으신 채팅창 주소다.
    session_id: Optional[str] = None
    session_ref: Optional[str] = Field(
        None, description="세션 링크(https://.../chat#<세션ID>) 또는 세션 ID"
    )
    role_key: Optional[str] = None
    as_lead: bool = False
    collaboration_role: Literal[
        "project_owner", "contributor", "reviewer", "portfolio_coordinator"
    ] = "project_owner"


def goal_owner_binding_policy(
    goal_project: str,
    session_project: str,
    collaboration_role: str,
    *,
    as_lead: bool,
) -> tuple[bool, str | None]:
    """Enforce local execution ownership with one explicit CEO coordinator exception."""
    return _resolver_owner_binding_policy(goal_project, session_project, collaboration_role, as_lead=as_lead)


class ConfirmRequest(BaseModel):
    ok: bool
    reason: Optional[str] = None
    negative: bool = False


class ChecklistItemUpdateRequest(BaseModel):
    status: Literal["pending", "in_progress", "blocked", "done", "completed"]
    evidence: Optional[str] = Field(None, max_length=4000)
    expected_version: int = Field(ge=0)
    request_id: str = Field(min_length=8, max_length=200)


class MilestoneCompletionCorrectionRequest(BaseModel):
    expected_version: int = Field(ge=0)
    request_id: str = Field(min_length=8, max_length=200)
    reason: str = Field(min_length=10, max_length=2000)


class InterveneRequest(BaseModel):
    message: Optional[str] = None
    roles: Optional[list[str]] = None
    reason: Optional[str] = None
    on: Optional[bool] = None


class WorkItemCreateRequest(BaseModel):
    type: Literal["epic", "story", "task"]
    milestone_id: UUID
    parent_id: Optional[UUID] = None
    title: str = Field(min_length=1, max_length=500)
    description: Optional[str] = None
    acceptance_criteria: list[Any] = Field(default_factory=list)
    priority: Literal["P0", "P1", "P2", "P3"] = "P2"
    assignment_id: Optional[UUID] = None
    idempotency_key: str = Field(min_length=1, max_length=200)


class ProjectAssignmentCreateRequest(BaseModel):
    role_key: str = Field(min_length=1, max_length=100)
    session_id: UUID


def _require_work_hierarchy() -> None:
    if not goal_work_hierarchy_enabled():
        raise HTTPException(
            status_code=404,
            detail={"code": "goal_work_hierarchy_disabled", "message": "goal work hierarchy is disabled"},
        )


def _tenant_identity(context: dict[str, Any]) -> tuple[str, str, bool]:
    tenant_id = str(context.get("tenant", {}).get("id") or "")
    user = context.get("user", {})
    return tenant_id, str(user.get("user_id") or ""), bool(user.get("is_internal_admin"))


def _tenant_id(context: dict[str, Any]) -> str:
    """Return the authenticated tenant id; the dependency fails closed upstream."""
    if not isinstance(context, dict):
        raise HTTPException(status_code=401, detail="tenant_context_required")
    tenant_id = str(context.get("tenant", {}).get("id") or "").strip()
    if not tenant_id:
        raise HTTPException(status_code=401, detail="tenant_context_required")
    return tenant_id


async def _require_tenant_goal(conn: Any, goal_id: str, tenant_id: str) -> None:
    if not await conn.fetchval(
        "SELECT 1 FROM goals WHERE id = $1::uuid AND tenant_id = $2::uuid",
        goal_id, tenant_id,
    ):
        raise HTTPException(status_code=404, detail="goal_not_found")


async def _validated_tenant_goal(
    goal_id: str, context: dict[str, Any], *, member: bool = False,
) -> str:
    """Fail closed before a legacy goal-manager method sees a global UUID."""
    del member  # documents intent at call sites; auth dependency enforces the role.
    from app.core.db_pool import get_pool

    tenant_id = _tenant_id(context)
    async with get_pool().acquire() as conn:
        await _require_tenant_goal(conn, goal_id, tenant_id)
    return tenant_id


def _is_ceo_principal(context: dict[str, Any]) -> bool:
    """우선순위를 바꿀 수 있는 주체인가 (PR-2: 대표님만).

    러너(`system:pipeline-runner`)·서비스 키(`system:service-api`)도 내부 관리자
    권한을 갖지만 사람이 아니다. 사람 관리자 로그인만 CEO 주체로 본다.
    """
    user = context.get("user", {}) if isinstance(context, dict) else {}
    user_id = str(user.get("user_id") or "")
    return (
        bool(user.get("is_internal_admin"))
        and str(user.get("user_role") or "").lower() != "system"
        and not user_id.startswith("system:")
    )


async def _enforce_priority_rules(
    goal_id: str, tenant_id: str, context: dict[str, Any], *,
    new_priority: Optional[str] = None, new_status: Optional[str] = None,
) -> None:
    """PR-1(active P0 테넌트 3개 상한)·PR-2(우선순위 변경은 CEO 만).

    지금 이미 active P0 인 목표를 그대로 두는 변경은 막지 않는다. 상한 초과
    상태를 정리하는 것은 첫 정리(DO-6)의 일이다. 우선순위 제안 기록 경로
    (`priority_proposal`)는 아직 없어 비CEO 변경은 403 만 돌려준다.
    """
    from app.core.db_pool import get_pool
    from app.services import goal_signals

    if new_priority is None and str(new_status or "").lower() != "active":
        return
    async with get_pool().acquire() as conn:
        current = await conn.fetchrow(
            "SELECT priority, status FROM goals WHERE id = $1::uuid AND tenant_id = $2::uuid",
            goal_id, tenant_id,
        )
        if not current:
            raise HTTPException(status_code=404, detail="goal_not_found")
        changing = (
            new_priority is not None
            and str(new_priority).strip().upper() != str(current["priority"] or "").strip().upper()
        )
        if changing and not _is_ceo_principal(context):
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "priority_change_ceo_only",
                    "message": "우선순위 변경은 대표님만 할 수 있습니다. 변경이 필요하면 대표님께 제안하세요.",
                },
            )
        target_priority = new_priority if new_priority is not None else current["priority"]
        target_status = new_status if new_status is not None else current["status"]
        if not (str(target_status or "").lower() == "active" and goal_signals.is_p0(target_priority)):
            return
        others = await goal_signals.active_p0_goals(conn, tenant_id, exclude_goal_id=goal_id)
    if goal_signals.p0_cap_violation(
        current_priority=current["priority"], current_status=current["status"],
        new_priority=target_priority, new_status=target_status, others=others,
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "error": "p0_cap_exceeded",
                "cap": goal_signals.P0_CAP,
                "message": "진행 중 P0 목표는 %d개까지입니다. 기존 P0 하나를 내리거나 멈춘 뒤 다시 지정하세요."
                % goal_signals.P0_CAP,
                "current_p0": [
                    {"goal_id": o["goal_id"], "title": o["title"],
                     "project": o["project"], "priority": o["priority"]}
                    for o in others
                ],
            },
        )


async def _require_tenant_goal_row(conn: Any, goal_id: str, tenant_id: str) -> Any:
    goal = await conn.fetchrow(
        "SELECT id, COALESCE(project,'') AS project "
        "FROM goals WHERE id = $1::uuid AND tenant_id = $2::uuid",
        goal_id, tenant_id,
    )
    if not goal:
        raise HTTPException(status_code=404, detail="goal_not_found")
    return goal


async def _validate_milestone_owner_session(
    conn: Any, goal_id: str, goal_project: str, session_id: str, tenant_id: str,
) -> None:
    """404 타 tenant/없는 세션 · 403 프로젝트 경계 위반 · 422 목표에 미연결."""
    sess = await conn.fetchrow(
        "SELECT s.id::text AS id, COALESCE(w.project_key,'') AS project_key "
        "FROM chat_sessions s "
        "LEFT JOIN chat_workspaces w ON w.id = s.workspace_id "
        "WHERE s.id = $1::uuid AND s.tenant_id = $2::uuid "
        "AND (w.id IS NULL OR w.tenant_id = $2::uuid)",
        session_id, tenant_id,
    )
    if not sess:
        raise HTTPException(status_code=404, detail="session_not_found")
    allowed, reason = goal_owner_binding_policy(
        goal_project, str(sess["project_key"] or ""), "project_owner", as_lead=False,
    )
    if not allowed:
        raise HTTPException(status_code=403, detail=reason)
    linked = await conn.fetchval(
        "SELECT 1 FROM goal_task_links l JOIN goals g ON g.id = l.goal_id "
        "WHERE l.goal_id = $1::uuid AND g.tenant_id = $3::uuid "
        "AND l.task_type = 'chat_session' AND l.task_id = $2 "
        "AND l.link_state = 'active' LIMIT 1",
        goal_id, session_id, tenant_id,
    )
    if not linked:
        raise HTTPException(status_code=422, detail="owner_not_linked")


@router.post("/goals/{goal_id}/work-items", status_code=201)
async def create_goal_work_item(
    goal_id: str,
    req: WorkItemCreateRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
    actor_session_id: Optional[str] = Header(None, alias="X-Chat-Session-ID"),
):
    """Create an M13 Epic/Story/Task without invoking M14 approval execution."""
    _require_work_hierarchy()
    from app.core.db_pool import get_pool
    from app.services.goal_work_hierarchy import create_work_item, resolve_actor_scope

    tenant_id, user_id, internal_admin = _tenant_identity(context)
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            actor = await resolve_actor_scope(
                conn, tenant_id=tenant_id, user_id=user_id,
                actor_session_id=actor_session_id, internal_admin=internal_admin,
            )
            item, created = await create_work_item(
                conn, tenant_id=tenant_id, actor=actor, goal_id=goal_id,
                payload=req.model_dump(mode="json"),
            )
    # M13 exposes the boundary decision only.  It must not claim AUTO before
    # M14 validates and atomically consumes a matching grant.
    decision = "PROJECT_APPROVAL" if req.type == "epic" else "NOTIFY"
    return {
        "work_item": item,
        "policy_decision": decision,
        "change_set_id": None,
        "approval_request_id": None,
        "idempotent_replay": not created,
    }


@router.get("/goals/{goal_id}/tree")
async def get_goal_work_tree(
    goal_id: str,
    include: str = Query(""),
    include_history: bool = Query(False),
    context: dict[str, Any] = Depends(require_tenant_viewer),
):
    _require_work_hierarchy()
    from app.core.db_pool import get_pool
    from app.services.goal_work_hierarchy import get_goal_tree

    allowed = {"evidence", "approvals", "dependencies"}
    includes = {part.strip() for part in include.split(",") if part.strip()}
    unknown = includes - allowed
    if unknown:
        raise HTTPException(status_code=422, detail={"code": "invalid_include", "fields": sorted(unknown)})
    tenant_id, _, _ = _tenant_identity(context)
    async with get_pool().acquire() as conn:
        return await get_goal_tree(
            conn,
            tenant_id=tenant_id,
            goal_id=goal_id,
            includes=sorted(includes),
            include_history=include_history,
        )


@router.get("/goals/{goal_id}/governance")
async def get_goal_work_governance(
    goal_id: str,
    context: dict[str, Any] = Depends(require_tenant_viewer),
):
    _require_work_hierarchy()
    from app.core.db_pool import get_pool
    from app.services.goal_work_hierarchy import get_governance

    tenant_id, _, _ = _tenant_identity(context)
    async with get_pool().acquire() as conn:
        result = await get_governance(conn, tenant_id=tenant_id, goal_id=goal_id)
    result["feature"] = {"enabled": True, "flag": "GOAL_WORK_HIERARCHY_ENABLED"}
    return result


@router.post("/goals/{goal_id}/assignments", status_code=201)
async def create_goal_project_assignment(
    goal_id: str,
    req: ProjectAssignmentCreateRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
    actor_session_id: Optional[str] = Header(None, alias="X-Chat-Session-ID"),
):
    _require_work_hierarchy()
    from app.core.db_pool import get_pool
    from app.services.goal_work_hierarchy import create_project_assignment, resolve_actor_scope

    tenant_id, user_id, internal_admin = _tenant_identity(context)
    async with get_pool().acquire() as conn:
        actor = await resolve_actor_scope(
            conn, tenant_id=tenant_id, user_id=user_id,
            actor_session_id=actor_session_id, internal_admin=internal_admin,
        )
        assignment = await create_project_assignment(
            conn, tenant_id=tenant_id, actor=actor, goal_id=goal_id,
            role_key=req.role_key, session_id=str(req.session_id),
        )
    return {"assignment": assignment, "project": assignment["project"]}


@router.get("/goals/{goal_id}/board")
async def goal_board(
    goal_id: str,
    context: dict[str, Any] = Depends(require_tenant_viewer),
    include_history: bool = Query(False),
):
    """담당별 현재 상태. 창 8개를 열지 않아도 되게.

    **활동 판정을 DB 로만 한다.** `is_streaming()` 은 프로세스 메모리라
    블루/그린에서 다른 슬롯이 물으면 못 읽는다. 마지막 메시지와 그 모양
    (진행중 표시인지)으로 판단하면 어느 슬롯에서든 같은 답이 나온다.
    """
    from app.core.db_pool import get_pool
    from app.core.server_timing import StepTimer

    timer = StepTimer()
    tenant_id = _tenant_id(context)
    pool = get_pool()
    async with pool.acquire() as conn:
        goal = await conn.fetchrow(
            "SELECT id::text, project, title, status, progress, paused_at, paused_reason, "
            "       priority_order, "
            "       COALESCE(owner_role_key, '') AS owner_role_key, "
            "       COALESCE(owner_session_id::text, '') AS owner_session_id "
            "FROM goals WHERE id = $1::uuid AND tenant_id = $2::uuid",
            goal_id, tenant_id,
        )
        timer.lap("goal")
        if not goal:
            raise HTTPException(status_code=404, detail="goal_not_found")

        rows = await conn.fetch(
            """
            WITH bound AS (
                SELECT s.id, COALESCE(s.role_key, '') AS role_key, s.title
                FROM goal_task_links l
                JOIN chat_sessions s ON s.id = l.task_id::uuid
                WHERE l.goal_id = $1::uuid AND l.task_type = 'chat_session'
                  AND s.tenant_id = $2::uuid
                  AND COALESCE(l.link_state, 'active') = 'active'
            ),
            last_msg AS (
                SELECT DISTINCT ON (m.session_id)
                       m.session_id, m.role, m.content, m.created_at,
                       COALESCE(jsonb_array_length(m.tools_called), 0) AS tool_calls
                FROM chat_messages m
                JOIN bound b ON b.id = m.session_id
                WHERE m.deleted_at IS NULL
                ORDER BY m.session_id, m.created_at DESC
            )
            SELECT b.id::text AS session_id, b.role_key, b.title,
                   lm.role AS last_role, lm.created_at AS last_at,
                   lm.tool_calls,
                   (lm.content LIKE '⏳%') AS working,
                   (lm.content LIKE '⚠️ _응답 생성이%') AS interrupted,
                   ms.title AS milestone, ms.dispatched_at, ms.dispatch_count,
                   ms.dispatch_note, ms.dispatch_blocked_at,
                   ms.id::text AS milestone_id, ms.variant,
                   ms.status AS milestone_status,
                   op.reason AS paused_reason,
                   (SELECT count(*) FROM milestone_notes n
                     WHERE n.milestone_id = ms.id AND n.answered_at IS NULL) AS open_notes
            FROM bound b
            LEFT JOIN last_msg lm ON lm.session_id = b.id
            LEFT JOIN owner_pause op
                   ON op.goal_id = $1::uuid AND op.session_id = b.id
            LEFT JOIN milestones ms
                   ON ms.goal_id = $1::uuid AND ms.status = 'in_progress'
                  AND (ms.owner_session_id = b.id
                       OR (ms.owner_session_id IS NULL AND ms.owner_role_key = b.role_key))
            ORDER BY (b.role_key LIKE '%Lead') DESC, b.role_key
            """,
            goal_id, tenant_id,
        )
    timer.lap("owners")

    # 주도 정본을 먼저 꺼낸다. 세션 지정이 우선, 없으면 역할키.
    _goal_lead_session = str(goal["owner_session_id"] or "")
    _goal_lead_role = str(goal["owner_role_key"] or "")

    owners = []
    for r in rows:
        if r["paused_reason"] is not None:
            state = "멈춤"
        elif r["milestone_status"] == "review":
            state = "확인 대기"
        elif r["dispatch_blocked_at"]:
            state = "막힘"
        elif r["interrupted"]:
            state = "응답 끊김"
        elif r["working"]:
            state = "작업 중"
        elif r["dispatched_at"] and r["last_role"] == "user":
            state = "응답 대기"
        elif r["milestone"]:
            state = "진행 중"
        else:
            state = "지시 없음"
        owners.append({
            "session_id": r["session_id"],
            "role_key": r["role_key"],
            "title": r["title"],
            "state": state,
            "milestone": r["milestone"],
            "last_at": r["last_at"].isoformat() if r["last_at"] else None,
            "tool_calls": r["tool_calls"] or 0,
            "dispatch_count": r["dispatch_count"] or 0,
            "note": r["dispatch_note"],
            "milestone_id": r["milestone_id"],
            "variant": r["variant"],
            "paused": r["paused_reason"] is not None,
            "paused_reason": r["paused_reason"],
            "open_notes": r["open_notes"] or 0,
            # 주도는 **목표에 적힌 것**이 정본이다.
            #
            # 예전에는 역할 키가 "Lead" 로 끝나는지만 봤다. 그래서 #119 의
            # 주도(`CTO` 역할키를 쓰는 "#119 상한가따라잡기 전략관리자")가
            # 담당으로만 보였고, 대표님이 바꾸실 수도 없었다 —
            # 2026-09-15 대표님 지적. 이름 규칙은 목표에 주도가 안 적혀 있을
            # 때만 쓰는 마지막 수단이다.
            "is_lead": (
                r["session_id"] == _goal_lead_session
                if _goal_lead_session
                else (r["role_key"] == _goal_lead_role
                      if _goal_lead_role
                      else (r["role_key"] or "").endswith("Lead"))
            ),
        })

    # 마일스톤 목록 — 우측 패널이 쓴다. 대표님이 채팅창을 떠나지 않고
    # 어디까지 왔는지 보셔야 한다.
    async with pool.acquire() as conn:
        ms = await conn.fetch(
            """
            SELECT id::text, title, status, sequence_order, variant,
                   completion_criteria, evidence, review_note,
                   dispatch_note, dispatch_blocked_at, dispatch_count, review_ask_count,
                   COALESCE(owner_role_key, '') AS owner_role_key,
                   (SELECT count(*) FROM milestone_notes n
                     WHERE n.milestone_id = milestones.id AND n.answered_at IS NULL) AS open_notes
            FROM milestones
            WHERE goal_id = $1::uuid AND tenant_id = $2::uuid
              AND ($3::boolean OR status NOT IN ('cancelled', 'superseded', 'archived'))
            ORDER BY sequence_order, COALESCE(variant, '')
            """,
            goal_id, tenant_id, include_history,
        )
    timer.lap("milestones")

    from app.services.direction_guard import is_halted
    from app.services.goal_failure_retry import attach_retry_accounting

    milestones = [dict(m) for m in ms]
    try:
        async with pool.acquire() as conn:
            await attach_retry_accounting(conn, tenant_id, milestones)
    except Exception as exc:  # noqa: BLE001 — 부가 정보 실패가 목록을 막지 않는다
        logger.warning("goal_retry_accounting_attach_failed goal=%s error=%s", goal_id, str(exc)[:160])

    timer.lap("retry")
    from app.services.goal_progress_state import empty_progress, progress_for_goals

    async with pool.acquire() as conn:
        progress = (await progress_for_goals(conn, [goal_id], tenant_id)).get(goal_id) or empty_progress()
    for m in milestones:
        m_progress = progress["milestones"].get(m["id"]) or {}
        m["progress_state"] = m_progress.get("progress_state")
        m["progress_reason"] = m_progress.get("progress_reason")
    timer.lap("progress")
    docs = await goal_documents(goal_id, context)
    timer.lap("documents")
    return {
        "goal": dict(goal),
        "progress_state": progress["progress_state"],
        "progress_reason": progress["progress_reason"],
        "progress_substitute": progress["progress_substitute"],
        "blocked_milestones": progress["blocked_milestones"],
        "goal_paused": goal.get("paused_at") is not None,
        "goal_paused_reason": goal.get("paused_reason") if goal.get("paused_at") else None,
        "halted": await is_halted(),
        "owners": owners,
        "milestones": milestones,
        "has_lead": any(o["is_lead"] for o in owners),
        "documents": docs["documents"],
        "document_history": docs["document_history"],
        "has_document_history": docs["has_history"],
        "has_design": docs["has_design"],
        "missing_design": docs["missing"],
    }


_GOAL_DOC_KIND_RANK = {
    "plan": 0, "prd": 1, "spec": 1, "design": 2, "architecture": 3,
    "contract": 4, "tasks": 4, "prototype": 5, "report": 6,
}


def _canonical_goal_document(row: Any) -> dict[str, Any]:
    """정본 판본 행을 goal_documents 행과 같은 모양으로 바꾼다."""
    return {
        "id": str(row["head_id"]),
        "kind": row["kind"],
        "doc_path": None,
        "title": row["title"] or row["head_title"],
        "note": None,
        "created_at": row["created_at"],
        "document_key": row["document_key"],
        "version": row["version"],
        "status": "approved" if row["approved_revision_id"] else "draft",
        "is_latest": True,
        "change_summary": None,
        "supersedes_id": None,
        "updated_at": row["updated_at"],
        "version_count": row["version_count"] or 1,
        "source": "canonical",
        "project_key": row["project_key"],
        "approved": row["approved_revision_id"] is not None,
    }


@router.get("/goals/{goal_id}/documents")
async def goal_documents(
    goal_id: str,
    context: dict[str, Any] = Depends(require_tenant_viewer),
    include_history: bool = False,
):
    """목표 문서의 최신본과 버전 이력.

    기본 documents에는 논리 문서별 최신본만 넣는다. include_history=true는
    이전 버전까지 documents에 싣고, document_history는 항상 전체 이력을
    제공해 목표 화면이 최신본과 과거 근거를 분리해 보여 줄 수 있게 한다.
    """
    from app.core.db_pool import get_pool

    pool = get_pool()
    async with pool.acquire() as conn:
        await _require_tenant_goal(conn, goal_id, _tenant_id(context))
        rows = await conn.fetch(
            "SELECT d.id, d.kind, d.doc_path, d.title, d.note, d.created_at, "
            "       d.document_key, d.version, d.status, d.is_latest, "
            "       d.change_summary, d.supersedes_id, d.updated_at, "
            "       (SELECT count(*) FROM goal_documents h "
            "         WHERE h.goal_id = d.goal_id "
            "           AND h.document_key = d.document_key)::integer AS version_count "
            "FROM goal_documents d JOIN goals g ON g.id = d.goal_id "
            "WHERE d.goal_id = $1::uuid AND g.tenant_id = $2::uuid "
            "ORDER BY CASE d.kind WHEN 'plan' THEN 0 WHEN 'prd' THEN 1 "
            "                     WHEN 'spec' THEN 1 WHEN 'design' THEN 2 "
            "                     WHEN 'architecture' THEN 3 WHEN 'contract' THEN 4 "
            "                     WHEN 'tasks' THEN 4 WHEN 'prototype' THEN 5 "
            "                     WHEN 'report' THEN 6 ELSE 7 END, "
            "         d.document_key, d.is_latest DESC, d.created_at DESC",
            goal_id, _tenant_id(context),
        )
        # 정본 저장소(project_document_goal_links)는 goal_documents 와 별개다.
        # l.project_key 는 목표 project 와 다를 수 있어 tenant·goal 로만 거른다.
        canonical_rows = await conn.fetch(
            "SELECT h.id AS head_id, h.kind, h.document_key, h.title AS head_title, "
            "       h.approved_revision_id, h.updated_at, l.project_key, "
            "       l.created_at, r.title, r.version, "
            "       (SELECT count(*) FROM project_document_revisions rr "
            "         WHERE rr.head_id = h.id)::integer AS version_count "
            "FROM project_document_goal_links l "
            "JOIN project_document_heads h ON h.id = l.head_id "
            "     AND h.tenant_id = l.tenant_id "
            "LEFT JOIN project_document_revisions r ON r.id = h.latest_revision_id "
            "WHERE l.tenant_id = $1::uuid AND l.goal_id = $2::uuid "
            "ORDER BY h.updated_at DESC LIMIT 200",
            _tenant_id(context), goal_id,
        )
    canonical = [_canonical_goal_document(r) for r in canonical_rows]
    canonical_keys = {d["document_key"] for d in canonical}
    legacy = []
    for r in rows:
        d = dict(r)
        d["source"] = "legacy"
        if d["is_latest"] and d["document_key"] in canonical_keys:
            d["is_latest"] = False
        legacy.append(d)
    history = sorted(
        canonical + legacy,
        key=lambda d: (_GOAL_DOC_KIND_RANK.get(d["kind"], 7), d["document_key"] or ""),
    )
    latest = [d for d in history if d["is_latest"]]
    docs = history if include_history else latest
    kinds = {d["kind"] for d in latest}
    # spec-kit 슬라이스는 요구사항을 spec.md 로 쓴다(docs/specs/README.md).
    # 그래서 kind='spec' 은 prd 슬롯을 채운 것으로 본다 — 그러지 않으면
    # spec/plan/tasks 세 산출물을 다 갖춘 목표가 "PRD 없음" 으로 보고된다.
    has_requirement = bool(kinds & {"prd", "spec"})
    return {
        "documents": docs,
        "document_history": history,
        "has_history": any(d["version_count"] > 1 for d in latest),
        # 기획서와 PRD(또는 spec) 가 둘 다 있어야 "설계가 있다" 고 본다.
        # 하나만 있으면 왜(기획서)나 무엇(PRD/spec) 중 한쪽이 비어 있다는 뜻이다.
        "has_design": "plan" in kinds and has_requirement,
        "missing": (
            ([] if "plan" in kinds else ["plan"])
            + ([] if has_requirement else ["prd"])
        ),
    }


@router.post("/goals/{goal_id}/documents")
async def add_goal_document(
    goal_id: str, req: GoalDocRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """문서를 목표에 잇고 논리 문서별 최신 버전을 원자적으로 교체한다."""
    from app.core.db_pool import get_pool

    raw_path = (req.doc_path or "").strip()
    if not raw_path:
        raise HTTPException(status_code=400, detail="doc_path required")
    path = _normalize_goal_document_path(raw_path)
    # spec/tasks 는 spec-kit 슬라이스의 정본 산출물 이름 그대로다
    # (docs/specs/README.md: spec.md·plan.md·tasks.md 세 벌이 한 버전을 공유).
    # 이 둘이 없던 동안 docs/specs 99건은 대장에 들어갈 kind 가 없어 0건이었다.
    allowed_kinds = {
        "plan", "prd", "spec", "tasks", "design", "architecture", "contract",
        "prototype", "report", "reference",
    }
    if req.kind not in allowed_kinds:
        raise HTTPException(
            status_code=400,
            detail=(
                "kind must be plan|prd|spec|tasks|design|architecture"
                "|contract|prototype|report|reference"
            ),
        )
    document_key, version = _goal_document_identity(req, path)

    pool = get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await _require_tenant_goal(conn, goal_id, _tenant_id(context))
        await conn.fetchval(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
            f"goal-document:{goal_id}:{document_key}",
        )
        previous_id = None
        if req.set_latest:
            previous_id = await conn.fetchval(
                "SELECT id FROM goal_documents "
                "WHERE goal_id = $1::uuid AND document_key = $2 "
                "  AND is_latest AND doc_path <> $3 "
                "FOR UPDATE",
                goal_id, document_key, path,
            )
            await conn.execute(
                "UPDATE goal_documents "
                "SET is_latest = false, status = 'superseded', updated_at = NOW() "
                "WHERE goal_id = $1::uuid AND document_key = $2 "
                "  AND is_latest AND doc_path <> $3",
                goal_id, document_key, path,
            )

        row = await conn.fetchrow(
            """
            INSERT INTO goal_documents
                (goal_id, kind, doc_path, title, note, created_by,
                 document_key, version, status, is_latest,
                 change_summary, supersedes_id, updated_at)
            SELECT g.id, $2, $3, $4, $5, 'ceo',
                   $7, $8, $9, $10, $11, $12, NOW()
              FROM goals g
             WHERE g.id = $1::uuid AND g.tenant_id = $6::uuid
            ON CONFLICT (goal_id, doc_path) DO UPDATE
               SET kind = EXCLUDED.kind,
                   title = EXCLUDED.title,
                   note = EXCLUDED.note,
                   document_key = EXCLUDED.document_key,
                   version = EXCLUDED.version,
                   status = EXCLUDED.status,
                   is_latest = EXCLUDED.is_latest,
                   change_summary = EXCLUDED.change_summary,
                   supersedes_id = COALESCE(EXCLUDED.supersedes_id,
                                            goal_documents.supersedes_id),
                   updated_at = NOW()
            RETURNING id, kind, doc_path, title, note, document_key, version,
                      status, is_latest, change_summary, supersedes_id, updated_at
            """,
            goal_id, req.kind, path, req.title, req.note, _tenant_id(context),
            document_key, version,
            "active" if req.set_latest else req.status,
            req.set_latest, req.change_summary, previous_id,
        )
        if row is None:
            raise HTTPException(status_code=404, detail="goal_not_found")
    result = dict(row)
    # 정본 게이트(그림자): 트랜잭션 밖에서 판정·기록만 하고 절대 막지 않는다.
    from app.services.canonical_gate import check_goal_document

    gate = await check_goal_document(
        goal_id=goal_id, tenant_id=_tenant_id(context), ref=str(result.get("id", "")),
        kind=req.kind, path=path, document_key=document_key,
    )
    if gate:
        result["canonical_gate"] = gate
    return result


@router.get("/goals/for-session/{session_id}")
async def goals_for_session(
    session_id: str, context: dict[str, Any] = Depends(require_tenant_viewer),
):
    """이 세션이 참여 중인 목표와 맡은 마일스톤.

    담당이 자기 창에서 "내가 무슨 목표에 묶여 있는지" 를 봐야 한다.
    지금은 그걸 알 길이 없어서, 지시를 받아도 무엇의 일부인지 모른다.
    """
    from app.core.db_pool import get_pool

    pool = get_pool()
    async with pool.acquire() as conn:
        if not await conn.fetchval(
            "SELECT 1 FROM chat_sessions WHERE id = $1::uuid AND tenant_id = $2::uuid",
            session_id, _tenant_id(context),
        ):
            raise HTTPException(status_code=404, detail="session_not_found")
        rows = await conn.fetch(
        """
        SELECT DISTINCT ON (g.id)
               g.id::text AS goal_id, g.title, g.status, g.project,
               g.priority, g.priority_order, g.paused_at, g.paused_reason, g.approval_policy,
               COALESCE(g.progress, 0) AS progress,
               -- 이 세션이 그 목표의 주도인가. 담당과 구분해 그려야 한다 —
               -- 주도는 목표 전체를 지고, 담당은 자기 몫만 진다
               -- (2026-09-15 대표님 지시).
               (g.owner_session_id = s.id) AS is_lead,
               s.role_key,
               ms.id::text AS milestone_id, ms.title AS milestone,
               ms.dispatch_note, ms.dispatch_blocked_at
        FROM goal_task_links l
        JOIN goals g ON g.id = l.goal_id
        JOIN chat_sessions s ON s.id = l.task_id::uuid
        LEFT JOIN milestones ms
               ON ms.goal_id = g.id AND ms.status = 'in_progress'
              AND (ms.owner_session_id = s.id
                   OR (ms.owner_session_id IS NULL AND ms.owner_role_key = s.role_key))
        WHERE l.task_type = 'chat_session'
          AND l.task_id = $1
          AND COALESCE(l.link_state, 'active') = 'active'
          AND g.status IN ('draft', 'active', 'blocked')
          AND g.tenant_id = $2::uuid AND s.tenant_id = $2::uuid
        ORDER BY g.id, ms.sequence_order NULLS LAST
        """,
            session_id, _tenant_id(context),
        )
        # 스트립 판정(M2b): 🔄·⏳ 활동, 휴면, 정렬 키, 마일스톤의 현재 러너, 세션 미연결 건수.
        from app.services.goal_activity import (
            activity_for_goals, dropdown_sort_key, strip_group, strip_order, strip_rank,
            unlinked_count,
        )
        from app.services.goal_signals import signals_for_rows

        goal_rows = [dict(r) for r in rows]
        derived = await signals_for_rows(conn, [{**r, "id": r["goal_id"]} for r in goal_rows])
        live = await activity_for_goals(conn, [r["goal_id"] for r in goal_rows])
        unlinked = await unlinked_count(conn, session_id, _tenant_id(context))
        from app.services.goal_progress_state import progress_for_goals

        progress = await progress_for_goals(
            conn, [r["goal_id"] for r in goal_rows], _tenant_id(context),
        )

    goals = []
    for row in goal_rows:
        gid = row["goal_id"]
        signal = derived.get(gid, {})
        activity = live[gid]["activity"]
        dormant = bool(signal.get("dormant"))
        runner = (
            live[gid]["runners"].get(row["milestone_id"]) if row.get("milestone_id") else None
        ) or live[gid]["goal_runner"]
        paused_at = row.pop("paused_at", None)
        paused_reason = row.pop("paused_reason", None)
        row.pop("approval_policy", None)
        group = strip_group(
            activity, row.get("priority"), dormant,
            paused=paused_at is not None, status=row.get("status"),
            dispatch_note=row.get("dispatch_note"),
        )
        goals.append({
            **row,
            "goal_paused": paused_at is not None,
            "goal_paused_reason": paused_reason if paused_at else None,
            "priority_rank": signal.get("priority_rank"),
            "dormant": dormant,
            "dormant_reason": signal.get("dormant_reason"),
            "activity": activity,
            "current_runner": runner,
            "strip_rank": strip_rank(activity, row.get("priority"), dormant),
            "strip_group": group,
            "strip_order": strip_order(group),
            "last_activity_at": signal.get("last_activity_at"),
            "progress_state": progress[gid]["progress_state"],
            "progress_reason": progress[gid]["progress_reason"],
            "progress_substitute": progress[gid]["progress_substitute"],
            "blocked_milestones": progress[gid]["blocked_milestones"],
        })

    from app.services.direction_guard import is_halted

    return {
        "halted": await is_halted(),
        "goals": sorted(goals, key=dropdown_sort_key),
        "unlinked_count": unlinked,
    }


@router.get("/goals/{goal_id}/candidates")
async def goal_owner_candidates(
    goal_id: str, context: dict[str, Any] = Depends(require_tenant_viewer),
):
    """붙일 수 있는 세션 — **같은 워크스페이스**의 아직 안 묶인 것만.

    프로젝트를 넘어 붙이면 맥락이 섞인다. `ask_session` 이 워크스페이스
    안으로 제한한 것과 같은 이유다.
    """
    from app.core.db_pool import get_pool

    tenant_id = _tenant_id(context)
    pool = get_pool()
    async with pool.acquire() as conn:
        await _require_tenant_goal(conn, goal_id, tenant_id)
    project_ws = [
        r["id"] for r in await pool.fetch(
            "SELECT w.id FROM chat_workspaces w JOIN goals g ON g.id = $1::uuid "
            " WHERE COALESCE(g.project,'') <> '' "
            "   AND upper(COALESCE(w.project_key,'')) = upper(g.project) "
            "   AND g.tenant_id = $2::uuid AND w.tenant_id = $2::uuid",
            goal_id, tenant_id,
        )
    ]

    rows = await pool.fetch(
        """
        SELECT s.id::text AS session_id, s.title,
               COALESCE(s.role_key, '') AS role_key,
               s.message_count,
               EXISTS (
                   SELECT 1 FROM prompt_assets a
                   WHERE a.enabled AND s.role_key IS NOT NULL
                     AND a.role_scope @> ARRAY[s.role_key]::text[]
               ) AS has_prompt
        FROM chat_sessions s
        WHERE s.tenant_id = $3::uuid AND s.workspace_id = ANY($2::uuid[])
          AND NOT EXISTS (
                SELECT 1 FROM goal_task_links l
                WHERE l.goal_id = $1::uuid AND l.task_type = 'chat_session'
                  AND l.task_id = s.id::text
                  AND COALESCE(l.link_state,'active') = 'active'
              )
        ORDER BY s.updated_at DESC
        LIMIT 40
        """,
        goal_id, project_ws, tenant_id,
    )
    return {
        "candidates": [dict(r) for r in rows],
        # 화면이 "왜 비었는지" 를 말할 수 있어야 한다. 빈 목록만 보여 주면
        # 대표님은 붙일 창이 없는 것인지 조회가 깨진 것인지 알 수 없다.
        "scope": "project" if project_ws else "none",
        "accepts_link": True,
    }


@router.post("/goals/{goal_id}/owners")
async def add_goal_owner(
    goal_id: str, req: AddOwnerRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """이미 있는 세션을 담당으로 붙인다. **세션을 만들지는 않는다.**

    채팅창이 늘어나는 것을 대표님이 모르시는 상태가 되면 안 된다.

    역할 프롬프트를 만들지도 않는다 — 그 담당이 무엇을 하는 사람인지는
    사람이 쓴다. 다만 없으면 **응답에 담아 알린다.** 프롬프트가 없으면
    그 담당은 자기가 누구인지 모르는 채로 시작한다.
    """
    from app.core.db_pool import get_pool

    sid = resolve_session_ref(req.session_ref or req.session_id or "")

    tenant_id = _tenant_id(context)
    pool = get_pool()
    async with pool.acquire() as conn:
        goal = await conn.fetchrow(
            "SELECT title, COALESCE(project,'') AS project "
            "FROM goals WHERE id = $1::uuid AND tenant_id = $2::uuid",
            goal_id, tenant_id,
        )
        if not goal:
            raise HTTPException(status_code=404, detail="goal_not_found")

        sess = await conn.fetchrow(
            "SELECT s.id::text, s.title, COALESCE(s.role_key,'') AS role_key, "
            "       COALESCE(w.project_key,'') AS project_key, "
            "       COALESCE(w.display_name, w.name, '') AS workspace "
            "FROM chat_sessions s "
            "LEFT JOIN chat_workspaces w ON w.id = s.workspace_id "
            "WHERE s.id = $1::uuid AND s.tenant_id = $2::uuid "
            "AND (w.id IS NULL OR w.tenant_id = $2::uuid)",
            sid, tenant_id,
        )
        if not sess:
            raise HTTPException(
                status_code=404,
                detail=f"그런 세션이 없습니다 ({sid}). 링크를 다시 확인해 주십시오.",
            )

        allowed, reason = goal_owner_binding_policy(
            str(goal["project"] or ""), str(sess["project_key"] or ""),
            req.collaboration_role, as_lead=req.as_lead,
        )
        if not allowed:
            raise HTTPException(status_code=403, detail=reason)

        role = (req.role_key or sess["role_key"] or "").strip()
        if role and role != sess["role_key"]:
            await conn.execute(
                "UPDATE chat_sessions SET role_key = $2, updated_at = NOW() "
                "WHERE id = $1::uuid AND tenant_id = $3::uuid",
                sid, role, tenant_id,
            )

        # 뗐다가 다시 붙이는 경우 DO NOTHING 이면 link_state 가 detached 로
        # 남아 화면에 담당이 나타나지 않는다. 다시 살려 준다.
        bind_source = (
            "ceo_portfolio_coordinator"
            if req.collaboration_role == "portfolio_coordinator"
            else "manual"
        )
        await conn.execute(
            "INSERT INTO goal_task_links (goal_id, task_type, task_id, status, "
            "       bind_source, bound_by, link_state) "
            "SELECT g.id, 'chat_session', s.id::text, 'active', "
            "       $4, 'ceo', 'active' FROM goals g, chat_sessions s "
            " WHERE g.id = $1::uuid AND s.id = $2::uuid "
            "   AND g.tenant_id = $3::uuid AND s.tenant_id = $3::uuid "
            "ON CONFLICT (goal_id, task_type, task_id) WHERE goal_id IS NOT NULL "
            "DO UPDATE SET link_state = 'active', detach_reason = NULL, "
            "              bind_source = $4, bound_by = 'ceo', updated_at = NOW() "
            # 이미 붙어 있는 줄은 건드리지 않는다. 같은 창을 두 번 붙이셔도
            # updated_at 만 흔들려 "방금 바뀐 것" 처럼 보이는 일이 없다.
            "         WHERE goal_task_links.link_state IS DISTINCT FROM 'active' "
            "            OR goal_task_links.detach_reason IS NOT NULL",
            goal_id, sid, tenant_id, bind_source,
        )

        if req.as_lead:
            await conn.execute(
                "UPDATE goals SET owner_role_key = NULLIF($2,''), "
                "owner_session_id = $3::uuid, updated_at = NOW() "
                "WHERE id = $1::uuid AND tenant_id = $4::uuid",
                goal_id, role, sid, tenant_id,
            )

        from app.services.session_mission import ensure_mission
        await ensure_mission(conn, sid)

        has_prompt = bool(role) and bool(await conn.fetchval(
            "SELECT 1 FROM prompt_assets WHERE enabled "
            "  AND role_scope @> ARRAY[$1]::text[] LIMIT 1",
            role,
        ))

    notes = []
    if not has_prompt:
        notes.append(
            f"'{role or '(역할 없음)'}' 역할 프롬프트가 없습니다. 이 담당은 "
            "자기가 무엇을 하는 사람인지 모르는 채로 시작합니다."
        )
    if req.collaboration_role == "portfolio_coordinator":
        notes.append(
            "CEO 통합지시 세션은 포트폴리오 조정자로만 연결되며 목표 주도·실행 "
            "담당이 될 수 없습니다."
        )

    return {
        "added": True, "session": sess["title"], "session_id": sid,
        "workspace": sess["workspace"], "role_key": role,
        "as_lead": req.as_lead, "has_prompt": has_prompt,
        "collaboration_role": req.collaboration_role,
        "warning": "\n".join(notes) or None,
    }


class GoalApprovalPolicyRequest(BaseModel):
    auto_approve_high: bool = Field(False, description="실매매 코드 수정을 이 목표 동안 미리 승인")
    auto_approve_critical: bool = Field(False, description="주문·자금·서비스 재기동까지 미리 승인")
    max_executions: int = Field(200, ge=0, le=5000, description="목표 전체 허용 횟수")


def _policy_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


async def _sync_goal_grant(pool: Any, goal_id: str) -> Optional[str]:
    """approval_policy 를 grant 로 옮긴다. 이관 마이그레이션 전이면 아무것도 하지 않는다.

    규칙은 마이그레이션의 SQL 함수 하나에만 둔다(R-RELEASE: 두 벌 금지) —
    migrations/20261015_goal_auto_approval_grants_from_policy.sql.
    """
    try:
        async with pool.acquire() as conn:
            installed = await conn.fetchval(
                "SELECT to_regprocedure("
                "'aads_migrate_goal_approval_policy(uuid,text,boolean)') IS NOT NULL"
            )
            if not installed:
                return None
            return await conn.fetchval(
                "SELECT aads_migrate_goal_approval_policy($1::uuid, 'policy_update', false)::text",
                goal_id,
            )
    except Exception as exc:  # noqa: BLE001 — 설정 저장은 이미 끝났다. 동기화 실패는 경고로 남긴다
        logger.warning("goal_grant_sync_failed goal=%s: %s", goal_id[:8], str(exc)[:200])
        return None


@router.get("/goals/approval-policy/lint")
async def lint_goal_approval_policies(
    include_empty: bool = Query(False, description="미설정({}) 목표도 포함"),
    include_closed: bool = Query(False, description="종료된 목표도 포함"),
    context: dict[str, Any] = Depends(require_tenant_viewer),
):
    """표준 형식이 아니거나 횟수를 소진한 승인 설정 목록 (읽기 전용, 변환하지 않음)."""
    from app.core.db_pool import get_pool

    rows = await get_pool().fetch(
        "SELECT id::text AS id, title, project, status, "
        "       COALESCE(approval_policy, '{}'::jsonb) AS p "
        "FROM goals WHERE tenant_id = $1::uuid "
        "  AND ($2 OR status IN ('draft', 'active', 'blocked')) "
        "ORDER BY updated_at DESC",
        _tenant_id(context), include_closed,
    )
    items = []
    for row in rows:
        policy = _policy_dict(row["p"])
        if not policy_schema.needs_attention(policy, include_empty=include_empty):
            continue
        summary = policy_schema.effective_summary(policy)
        items.append({
            "goal_id": row["id"], "title": row["title"], "project": row["project"],
            "status": row["status"],
            "classification": policy_schema.classify_policy(policy),
            "exhausted": bool(summary["max_executions"] > 0 and summary["exhausted"]),
            "effective_summary": summary,
            "ignored_keys": summary["ignored_keys"],
        })
    return {"count": len(items), "items": items}


@router.get("/goals/{goal_id}/approval-policy")
async def get_goal_approval_policy(
    goal_id: str, context: dict[str, Any] = Depends(require_tenant_viewer),
):
    """이 목표에 걸린 승인 설정."""
    from app.core.db_pool import get_pool

    row = await get_pool().fetchrow(
        "SELECT COALESCE(approval_policy, '{}'::jsonb) AS p, title, status, project "
        "FROM goals WHERE id = $1::uuid AND tenant_id = $2::uuid",
        goal_id, _tenant_id(context),
    )
    if not row:
        raise HTTPException(status_code=404, detail="goal_not_found")
    policy = _policy_dict(row["p"])
    summary = policy_schema.effective_summary(policy)
    profile = profile_for_project(row.get("project"))
    return {
        "goal_id": goal_id, "title": row["title"], "status": row["status"],
        "profile": profile,
        "options": profile_options(profile),
        "auto_approve_high": bool(policy.get("auto_approve_high")),
        "auto_approve_critical": bool(policy.get("auto_approve_critical")),
        "max_executions": int(policy.get("max_executions") or 0),
        "used": int(policy.get("used") or 0),
        "set_by": policy.get("set_by") or "",
        "set_at": policy.get("set_at") or "",
        "classification": policy_schema.classify_policy(policy),
        "effective_summary": summary,
        "ignored_keys": summary["ignored_keys"],
    }


@router.post("/goals/{goal_id}/approval-policy")
async def set_goal_approval_policy(
    goal_id: str, req: GoalApprovalPolicyRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """이 목표 동안 미리 승인해 둘 범위를 정한다.

    2026-09-15 대표님 지시 — "실매매 코드 수정도 골 달성시까지 승인",
    "내가 계속 쳐다 봐야하잖아".

    목표 하나를 끝내는 동안 같은 종류의 변경이 수십 번 나온다. 그때마다
    물으면 대표님이 화면을 떠날 수 없다.

    **주문·자금(critical)은 따로 켜야 한다.** 코드 수정을 미리 허락하는 것과
    주문을 미리 허락하는 것은 다른 얘기다. 그리고 횟수 상한이 없으면 설정이
    아니라 게이트 해제다 — 상한을 반드시 받는다.

    목표가 끝나면 설정도 같이 끝난다. 따로 회수하지 않아도 된다.
    """
    from app.core.db_pool import get_pool

    if (req.auto_approve_high or req.auto_approve_critical) and req.max_executions <= 0:
        raise HTTPException(status_code=400, detail="허용 횟수를 1 이상으로 정해 주십시오")

    # 켤 때 사용 횟수를 0 으로 되돌린다. 끌 때는 기록을 남겨 둔다.
    payload = {
        "auto_approve_high": bool(req.auto_approve_high),
        "auto_approve_critical": bool(req.auto_approve_critical),
        "max_executions": int(req.max_executions),
        "set_by": "CEO",
        "set_at": datetime.now(timezone.utc).isoformat(),
    }
    enabling = bool(req.auto_approve_high or req.auto_approve_critical)

    # 저장 직전 병합 결과를 검증한다. 레거시 키는 막지 않고 경고만 한다.
    pool = get_pool()
    current = await pool.fetchrow(
        "SELECT COALESCE(approval_policy, '{}'::jsonb) AS p "
        "FROM goals WHERE id = $1::uuid AND tenant_id = $2::uuid",
        goal_id, _tenant_id(context),
    )
    if not current:
        raise HTTPException(status_code=404, detail="goal_not_found")
    merged = {**_policy_dict(current["p"]), **payload}
    if enabling:
        merged["used"] = 0
    _, errors = policy_schema.validate_policy(merged)
    if errors:
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_approval_policy", "errors": errors},
        )
    ignored = policy_schema.ignored_keys(merged)

    row = await pool.fetchrow(
        "UPDATE goals "
        "   SET approval_policy = COALESCE(approval_policy, '{}'::jsonb) "
        "       || $2::jsonb "
        "       || jsonb_build_object('used', CASE WHEN $3 THEN 0 "
        "              ELSE COALESCE((approval_policy->>'used')::int, 0) END), "
        "       updated_at = NOW() "
        " WHERE id = $1::uuid AND tenant_id = $4::uuid "
        " RETURNING id::text AS id, title",
        goal_id, json.dumps(payload), enabling, _tenant_id(context),
    )
    if not row:
        raise HTTPException(status_code=404, detail="goal_not_found")

    # 이관 후에는 grant 가 정본이다(AA-1). 설정을 바꾸면 이전 grant 를 superseded 로
    # 돌리고 새 grant(만료 30일)를 낸다 — 사용량은 이전 grant 에 그대로 남는다.
    grant_id = await _sync_goal_grant(pool, goal_id)

    # 미리 승인해 둔 사실 자체가 기록으로 남아야 한다.
    try:
        from app.services import ohvis_alert

        on = req.auto_approve_high or req.auto_approve_critical
        await ohvis_alert.notify(
            "목표 승인 설정 %s — %s" % ("켬" if on else "끔", row["title"][:40]),
            "실매매 코드 %s · 주문·자금 %s · 허용 %d회"
            % ("자동" if req.auto_approve_high else "승인 필요",
               "자동" if req.auto_approve_critical else "승인 필요",
               req.max_executions),
            severity=ohvis_alert.WARNING if req.auto_approve_critical else ohvis_alert.INFO,
            category="approval_policy", project="AADS",
        )
    except Exception:
        pass

    result: dict[str, Any] = {"ok": True, "goal_id": row["id"], "title": row["title"], **payload}
    if isinstance(grant_id, str):
        result["grant_id"] = grant_id
    if ignored:
        result["warnings"] = {
            "ignored_keys": ignored,
            "message": "이 키들은 자동승인 가드가 읽지 않아 효과가 없습니다 (삭제·변환하지 않음)",
        }
    return result


class GoalLeadRequest(BaseModel):
    session_id: Optional[str] = Field(None, description="주도로 세울 세션")
    session_ref: Optional[str] = Field(None, description="세션 링크로 지정할 때")


@router.post("/goals/{goal_id}/lead")
async def set_goal_lead(
    goal_id: str, req: GoalLeadRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """이미 붙어 있는 담당을 주도로 바꾼다.

    2026-09-15 대표님 지적 — "#119 전략관리자가 주도인데 담당으로 들어가
    있어서 변경이 안된다".

    붙일 때(`as_lead`)만 주도를 정할 수 있었고, 나중에 바꿀 길이 없었다.
    그리고 화면은 역할 키가 "Lead" 로 끝나는지만 보고 주도를 판단해서,
    `CTO` 역할키를 쓰는 주도는 담당으로만 보였다. 둘 다 여기서 푼다.
    """
    from app.core.db_pool import get_pool

    sid = resolve_session_ref(req.session_ref or req.session_id or "")

    tenant_id = _tenant_id(context)
    pool = get_pool()
    async with pool.acquire() as conn:
        await _require_tenant_goal(conn, goal_id, tenant_id)
        sess = await conn.fetchrow(
            "SELECT id::text, title, COALESCE(role_key,'') AS role_key "
            "FROM chat_sessions WHERE id = $1::uuid AND tenant_id = $2::uuid",
            sid, tenant_id,
        )
        if not sess:
            raise HTTPException(status_code=404, detail="session_not_found")

        # 붙어 있지 않은 세션을 주도로 세우면 목표 현황에 나오지 않는다.
        linked = await conn.fetchval(
            "SELECT 1 FROM goal_task_links l JOIN goals g ON g.id = l.goal_id "
            "WHERE l.goal_id = $1::uuid AND g.tenant_id = $3::uuid "
            "  AND task_type = 'chat_session' AND task_id = $2 "
            "  AND COALESCE(link_state,'active') = 'active' LIMIT 1",
            goal_id, sid, tenant_id,
        )
        if not linked:
            raise HTTPException(
                status_code=409,
                detail="이 목표에 붙어 있지 않은 세션입니다. 먼저 담당으로 추가하세요.",
            )

        updated = await conn.fetchval(
            "UPDATE goals SET owner_session_id = $2::uuid, "
            "       owner_role_key = NULLIF($3,''), updated_at = NOW() "
            " WHERE id = $1::uuid AND tenant_id = $4::uuid RETURNING id::text",
            goal_id, sid, sess["role_key"], tenant_id,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="goal_not_found")
        from app.services.session_mission import ensure_mission
        await ensure_mission(conn, sid)

    return {"ok": True, "goal_id": updated, "lead": sess["title"],
            "role_key": sess["role_key"]}


@router.delete("/goals/{goal_id}/owners/{session_id}")
async def remove_goal_owner(
    goal_id: str, session_id: str,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """목표에서 뗀다. **세션은 지우지 않는다** — 링크만 끊는다."""
    from app.core.db_pool import get_pool

    tenant_id = _tenant_id(context)
    pool = get_pool()
    async with pool.acquire() as conn:
        await _require_tenant_goal(conn, goal_id, tenant_id)
        holding = await conn.fetchval(
            "SELECT title FROM milestones WHERE goal_id = $1::uuid "
            "  AND status IN ('in_progress','review') "
            "  AND (owner_session_id = $2::uuid "
            "       OR owner_role_key = (SELECT role_key FROM chat_sessions "
            "          WHERE id = $2::uuid AND tenant_id = $3::uuid)) "
            "  AND tenant_id = $3::uuid "
            "LIMIT 1",
            goal_id, session_id, tenant_id,
        )
        await conn.execute(
            "UPDATE goal_task_links SET link_state = 'detached', "
            "       detach_reason = 'ceo_removed', updated_at = NOW() "
            "WHERE goal_id = $1::uuid AND task_type = 'chat_session' AND task_id = $2 "
            "AND EXISTS (SELECT 1 FROM goals g WHERE g.id = goal_task_links.goal_id "
            "            AND g.tenant_id = $3::uuid)",
            goal_id, session_id, tenant_id,
        )
        await conn.execute(
            "DELETE FROM owner_pause p USING goals g "
            "WHERE p.goal_id = $1::uuid AND p.session_id = $2::uuid "
            "AND g.id = p.goal_id AND g.tenant_id = $3::uuid",
            goal_id, session_id, tenant_id,
        )
    return {
        "removed": True,
        "was_holding": holding,
        "warning": (
            f"이 담당이 맡고 있던 '{holding}' 은 담당이 없어져 지시가 "
            "나가지 않습니다." if holding else None
        ),
    }


@router.post("/goals/{goal_id}/pause")
async def pause_goal(
    goal_id: str, req: GoalPauseRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """목표의 자동 발송을 멈춘다. 이미 멈춘 목표에는 첫 시각을 보존한다."""
    from app.core.db_pool import get_pool

    if not bool(context.get("user", {}).get("is_internal_admin")):
        raise HTTPException(status_code=403, detail="internal_admin_required")

    reason = req.reason.strip()
    if not reason:
        raise HTTPException(status_code=400, detail="reason required")
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "UPDATE goals SET paused_at = COALESCE(paused_at, NOW()), "
                "paused_reason = $3, paused_by = $4, updated_at = NOW() "
                "WHERE id = $1::uuid AND tenant_id = $2::uuid "
                "RETURNING paused_at, paused_reason, paused_by",
                goal_id, _tenant_id(context), reason,
                str(context.get("user", {}).get("user_id")
                    or context.get("user", {}).get("id") or "unknown"),
            )
            if row:
                await sync_goal_grants(conn, goal_id, source="goal_pause")
    if not row:
        raise HTTPException(status_code=404, detail="goal_not_found")
    return {"goal_paused": True, "goal_paused_reason": row["paused_reason"]}


@router.delete("/goals/{goal_id}/pause")
async def resume_goal(
    goal_id: str, context: dict[str, Any] = Depends(require_tenant_member),
):
    """목표의 자동 발송 멈춤을 푼다."""
    from app.core.db_pool import get_pool

    if not bool(context.get("user", {}).get("is_internal_admin")):
        raise HTTPException(status_code=403, detail="internal_admin_required")

    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "UPDATE goals SET paused_at = NULL, paused_reason = NULL, "
                "paused_by = NULL, updated_at = NOW() "
                "WHERE id = $1::uuid AND tenant_id = $2::uuid RETURNING id",
                goal_id, _tenant_id(context),
            )
            if row:
                await sync_goal_grants(conn, goal_id, source="goal_resume")
    if not row:
        raise HTTPException(status_code=404, detail="goal_not_found")
    return {"goal_paused": False, "goal_paused_reason": None}


@router.post("/goals/{goal_id}/owners/{session_id}/pause")
async def pause_owner(
    goal_id: str, session_id: str, req: InterveneRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """이 담당에게 **새 지시를 보내지 않는다.** 진행 중 응답은 끝까지 둔다.

    끊으면 지금까지 한 것이 사라진다. 2026-09-14 배포로 두 번 끊어서
    운영인프라담당의 조사가 두 번 날아갔다. 지금 끊어야 하면
    `/chat/sessions/{id}/stop` 을 따로 부른다.
    """
    from app.core.db_pool import get_pool

    reason = (req.reason or "").strip()
    if not reason:
        # 이유 없이 멈춘 카드는 사흘 뒤에 왜 멈췄는지 아무도 모른다.
        raise HTTPException(status_code=400, detail="reason required")
    pool = get_pool()
    async with pool.acquire() as conn:
        await _require_tenant_goal(conn, goal_id, _tenant_id(context))
        if not await conn.fetchval(
            "SELECT 1 FROM chat_sessions WHERE id = $1::uuid AND tenant_id = $2::uuid",
            session_id, _tenant_id(context),
        ):
            raise HTTPException(status_code=404, detail="session_not_found")
        await conn.execute(
            "INSERT INTO owner_pause (goal_id, session_id, reason) "
            "SELECT g.id, s.id, $3 FROM goals g, chat_sessions s "
            "WHERE g.id = $1::uuid AND s.id = $2::uuid "
            "  AND g.tenant_id = $4::uuid AND s.tenant_id = $4::uuid "
            "ON CONFLICT (goal_id, session_id) DO UPDATE "
            "   SET reason = EXCLUDED.reason, paused_at = NOW()",
            goal_id, session_id, reason, _tenant_id(context),
        )
    return {"paused": True, "reason": reason}


@router.delete("/goals/{goal_id}/owners/{session_id}/pause")
async def resume_owner(
    goal_id: str, session_id: str,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """멈춤을 푼다. 밀린 지시가 있으면 다음 주기에 나간다."""
    from app.core.db_pool import get_pool

    pool = get_pool()
    async with pool.acquire() as conn:
        await _require_tenant_goal(conn, goal_id, _tenant_id(context))
        await conn.execute(
            "DELETE FROM owner_pause p USING goals g "
            "WHERE p.goal_id = $1::uuid AND p.session_id = $2::uuid "
            "AND g.id = p.goal_id AND g.tenant_id = $3::uuid",
            goal_id, session_id, _tenant_id(context),
        )
    return {"paused": False}


@router.post("/goals/{goal_id}/owners/{session_id}/restart")
async def restart_owner(
    goal_id: str, session_id: str,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """발송 기록을 지우고 처음부터 다시 지시한다.

    멈춰 있었다면 같이 푼다 — 재시작을 눌렀는데 멈춘 채로 있으면
    아무 일도 안 일어난다.
    """
    from app.core.db_pool import get_pool

    from app.services.goal_dispatch import note_record_reset

    tenant_id = _tenant_id(context)
    pool = get_pool()
    async with pool.acquire() as conn:
        await _require_tenant_goal(conn, goal_id, tenant_id)
        # `fetchval ... RETURNING 1` 은 여러 건을 지워도 한 건만 돌려줬다.
        # UPDATE 범위는 그대로 두고(조건식 동일) **지운 건 전부**를 받는다 —
        # 되돌린 마일스톤 하나하나가 로그에 남아야 추적이 된다.
        # CTE `target` 은 UPDATE 전 스냅샷이므로 옛 값이 나온다.
        reset = await conn.fetch(
            """
            WITH target AS (
                SELECT id, dispatched_at, dispatch_count
                  FROM milestones
                 WHERE goal_id = $1::uuid AND tenant_id = $3::uuid
                   AND status = 'in_progress'
                   AND (owner_session_id = $2::uuid
                        OR owner_role_key = (SELECT role_key FROM chat_sessions
                            WHERE id = $2::uuid AND tenant_id = $3::uuid))
            ), done AS (
                UPDATE milestones m
                   SET dispatched_at = NULL, dispatch_count = 0,
                       dispatch_note = NULL, dispatch_blocked_at = NULL,
                       dispatch_unblock_count = 0,
                       updated_at = NOW()
                  FROM target t
                 WHERE m.id = t.id
                RETURNING m.id
            )
            SELECT t.id::text AS milestone_id,
                   t.dispatched_at AS prev_dispatched_at,
                   t.dispatch_count AS prev_dispatch_count
              FROM target t WHERE t.id IN (SELECT id FROM done)
            """,
            goal_id, session_id, tenant_id,
        )
        await conn.execute(
            "DELETE FROM owner_pause p USING goals g "
            "WHERE p.goal_id = $1::uuid AND p.session_id = $2::uuid "
            "AND g.id = p.goal_id AND g.tenant_id = $3::uuid",
            goal_id, session_id, tenant_id,
        )

    for r in reset:
        note_record_reset(
            r["milestone_id"],
            reason=f"담당 재시작 API — goal={goal_id[:8]} session={session_id[:8]}",
            where="app/routers/goals.py:restart_owner",
            prev_dispatched_at=r["prev_dispatched_at"],
            prev_dispatch_count=r["prev_dispatch_count"],
        )
    return {"restarted": bool(reset), "resumed": True}


@router.post("/goals/halt")
async def goal_halt(
    req: InterveneRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """전체 정지를 걸거나 푼다. 실제로 막는 것은 direction_guard 다."""
    from app.services.goal_intervene import halt

    if req.on is None:
        raise HTTPException(status_code=400, detail="on required")
    if not bool(context.get("user", {}).get("is_internal_admin")):
        raise HTTPException(status_code=403, detail="internal_admin_required")
    return await halt(bool(req.on), req.reason or "")


@router.post("/goals/{goal_id}/direct")
async def goal_direct(
    goal_id: str, req: InterveneRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """대표님 지시를 담당 전원에게 동시에. 주도를 거치지 않는다."""
    from app.services.goal_intervene import direct

    if not (req.message or "").strip():
        raise HTTPException(status_code=400, detail="message required")
    result = await direct(goal_id, req.message, req.roles, tenant_id=_tenant_id(context))
    if result.get("error") == "goal_not_found":
        raise HTTPException(status_code=404, detail="goal_not_found")
    return result


@router.post("/goals/milestones/{milestone_id}/confirm")
async def confirm_milestone_api(
    milestone_id: str, req: ConfirmRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """대표님이 우측 패널에서 바로 판정한다.

    주도가 도구로 하는 것과 같은 경로를 쓴다 — 판정 규칙이 두 벌이면
    한쪽이 낡는다. **반려에는 사유가 필요하다.** 담당이 왜 반려됐는지
    모르면 같은 것을 다시 올린다.
    """
    from app.services.milestone_review import confirm

    reason = (req.reason or "").strip()
    if not req.ok and not reason:
        raise HTTPException(status_code=400, detail="reason required for rejection")

    result = await confirm(
        milestone_id, ok=req.ok, reason=reason,
        negative=req.negative, confirmer="ceo", tenant_id=_tenant_id(context),
    )
    if result.get("error"):
        status_code = 404 if result["error"] == "milestone_not_found" else 400
        raise HTTPException(status_code=status_code, detail=result["error"])

    # 판정을 담당에게 알린다. 승인이든 반려든 담당은 결과를 알아야 한다.
    try:
        from app.core.db_pool import get_pool
        from app.services import chat_service as cs

        sid = await get_pool().fetchval(
            "SELECT COALESCE(m.owner_session_id::text, s.id::text) "
            "FROM milestones m LEFT JOIN chat_sessions s ON s.role_key = m.owner_role_key "
            "WHERE m.id = $1::uuid AND m.tenant_id = $2::uuid "
            "AND (s.id IS NULL OR s.tenant_id = $2::uuid) LIMIT 1",
            milestone_id, _tenant_id(context),
        )
        if sid:
            verdict = "완료로 확정" if req.ok and not req.negative else (
                "결과가 음성으로 판정" if req.negative else "반려")
            body = (
                f"[대표님 판정] {result['milestone']} — **{verdict}**"
                + (f"\n\n{reason}" if reason else "")
                + ("\n\n다음 마일스톤으로 넘어갑니다." if req.ok and not req.negative
                   else "\n\n반려 사유를 보고 다시 진행하세요." if not req.ok
                   else "\n\n제대로 했으나 결과가 음성입니다. 주도가 다음을 다시 짭니다.")
            )
            async for _c in cs.send_message_stream(
                session_id=str(sid), content=body,
                intent_override="system_trigger", response_mode="quality",
                fact_input_is_human=True,
            ):
                pass
    except Exception as exc:
        # 통보 실패가 판정을 되돌리면 안 된다. 판정은 이미 기록됐다.
        import structlog

        structlog.get_logger(__name__).warning(
            "confirm_notify_failed", milestone=milestone_id[:8], error=str(exc)[:160]
        )

    return result


@router.post("/goals/milestones/{milestone_id}/redispatch")
async def redispatch_milestone(
    milestone_id: UUID,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """진행중 마일스톤 1건의 발송 기록만 지워 다음 주기에 다시 보내게 한다.

    담당 세션 단위인 `restart_owner` 와 달리 담당이 없는 마일스톤도 누를 수 있다.
    보낼 곳(담당 또는 주도 세션)이 없으면 아무 일도 안 일어나므로 409 로 거절한다.
    """
    from app.core.db_pool import get_pool
    from app.services.goal_dispatch import note_record_reset

    mid = str(milestone_id)
    tenant_id = _tenant_id(context)
    async with get_pool().acquire() as conn, conn.transaction():
        ms = await conn.fetchrow(
            """
            SELECT m.status, m.goal_id::text AS goal_id,
                   m.dispatched_at, m.dispatch_count,
                   (g.paused_at IS NOT NULL) AS goal_paused,
                   (m.owner_session_id IS NOT NULL
                    OR g.owner_session_id IS NOT NULL
                    OR (m.owner_role_key IS NOT NULL AND EXISTS (
                        SELECT 1 FROM chat_sessions cs
                         WHERE cs.tenant_id = $2::uuid AND cs.role_key = m.owner_role_key))
                   ) AS has_target
              FROM milestones m JOIN goals g ON g.id = m.goal_id
             WHERE m.id = $1::uuid AND m.tenant_id = $2::uuid
               FOR UPDATE OF m
            """,
            mid, tenant_id,
        )
        if not ms:
            raise HTTPException(status_code=404, detail="milestone_not_found")
        if ms["status"] != "in_progress":
            raise HTTPException(
                status_code=409,
                detail={"code": "milestone_not_in_progress",
                        "message": "진행중인 마일스톤만 다시 보낼 수 있다"},
            )
        if not ms["has_target"]:
            raise HTTPException(
                status_code=409,
                detail={"code": "no_dispatch_target",
                        "message": "담당도 주도 세션도 없어 보낼 곳이 없다"},
            )
        await conn.execute(
            "UPDATE milestones SET dispatched_at = NULL, dispatch_count = 0, "
            "dispatch_note = NULL, dispatch_blocked_at = NULL, "
            "dispatch_unblock_count = 0, updated_at = NOW() "
            "WHERE id = $1::uuid AND tenant_id = $2::uuid AND status = 'in_progress'",
            mid, tenant_id,
        )

    note_record_reset(
        mid,
        reason=f"마일스톤 다시 보내기 API — goal={str(ms['goal_id'])[:8]}",
        where="app/routers/goals.py:redispatch_milestone",
        prev_dispatched_at=ms["dispatched_at"],
        prev_dispatch_count=ms["dispatch_count"],
    )
    return {
        "milestone_id": mid, "goal_id": ms["goal_id"],
        "redispatched": True, "goal_paused": bool(ms["goal_paused"]),
    }


@router.post("/goals/milestones/{milestone_id}/rewind")
async def goal_rewind(
    milestone_id: str, req: InterveneRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """마일스톤을 되돌리고 발송 기록을 지운다 — 그래야 다시 지시가 나간다."""
    from app.services.goal_intervene import rewind

    result = await rewind(
        milestone_id, req.reason or "", tenant_id=_tenant_id(context),
    )
    if result.get("error"):
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.get("/goals/{goal_id}/status")
async def goal_status(
    goal_id: str,
    context: dict[str, Any] = Depends(require_tenant_viewer),
    include_history: bool = Query(False),
):
    from app.services.goal_manager import goal_state_machine
    await _validated_tenant_goal(goal_id, context)
    result = await goal_state_machine.get_goal_status(
        goal_id, include_history=include_history,
    )
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.post("/goals/{goal_id}/activate")
async def activate_goal(
    goal_id: str,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    from app.services.goal_manager import goal_state_machine
    tenant_id = await _validated_tenant_goal(goal_id, context, member=True)
    await _enforce_priority_rules(goal_id, tenant_id, context, new_status="active")
    result = await goal_state_machine.activate_goal(goal_id)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.post("/goals/{goal_id}/milestones")
async def add_milestone(
    goal_id: str, req: MilestoneCreateRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """Create a pending milestone without changing goal status or existing owners.

    No key creates a fresh milestone. Keys are exact, tenant/goal scoped strings;
    equal effective payloads replay the first response (including its pending status),
    changed payloads return 409. description/epics are unsupported here (422).
    The existing HTTP 200 response contract is preserved for creation and replay.
    """
    from app.core.db_pool import get_pool
    from app.services.goal_manager import goal_state_machine
    if req.description is not None or req.epics is not None:
        raise HTTPException(status_code=422, detail="milestone_description_epics_not_supported")
    tenant_id = _tenant_id(context)
    owner_session_id = str(req.owner_session_id) if req.owner_session_id else None
    owner_role_key = (req.owner_role_key or "").strip() or None
    async with get_pool().acquire() as conn:
        goal = await _require_tenant_goal_row(conn, goal_id, tenant_id)
        if owner_session_id:
            await _validate_milestone_owner_session(
                conn, goal_id, str(goal["project"] or ""), owner_session_id, tenant_id,
            )
    from app.services.milestone_idempotency import MilestoneConflict, MilestoneGoalNotFound
    try:
        result = await goal_state_machine.add_milestone(
            goal_id=goal_id,
            tenant_id=tenant_id,
            idempotency_key=req.idempotency_key,
            title=req.title,
            sequence=req.sequence,
            completion_criteria=req.completion_criteria,
            auto_advance=req.auto_advance,
            owner_session_id=owner_session_id,
            owner_role_key=owner_role_key,
        )
    except MilestoneConflict as exc:
        raise HTTPException(status_code=409, detail="idempotency_key_payload_conflict") from exc
    except MilestoneGoalNotFound as exc:
        raise HTTPException(status_code=404, detail="goal_not_found") from exc
    return result


@router.patch("/goals/{goal_id}/milestones/{milestone_id}/owner")
async def set_milestone_owner(
    goal_id: UUID, milestone_id: UUID, req: MilestoneOwnerRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """기존 마일스톤의 담당 세션을 지정한다. 같은 값이면 아무것도 쓰지 않는다."""
    from app.core.db_pool import get_pool

    gid, mid = str(goal_id), str(milestone_id)
    new_session = str(req.owner_session_id)
    tenant_id = _tenant_id(context)
    async with get_pool().acquire() as conn, conn.transaction():
        goal = await _require_tenant_goal_row(conn, gid, tenant_id)
        ms = await conn.fetchrow(
            "SELECT owner_session_id::text AS owner_session_id, owner_role_key, version "
            "FROM milestones "
            "WHERE id = $1::uuid AND goal_id = $2::uuid AND tenant_id = $3::uuid "
            "FOR UPDATE",
            mid, gid, tenant_id,
        )
        if not ms:
            raise HTTPException(status_code=404, detail="milestone_not_found")
        await _validate_milestone_owner_session(
            conn, gid, str(goal["project"] or ""), new_session, tenant_id,
        )

        old_session = ms["owner_session_id"]
        old_role = ms["owner_role_key"]
        new_role = (req.owner_role_key or "").strip() or old_role
        if old_session == new_session and (old_role or None) == (new_role or None):
            return {
                "goal_id": gid, "milestone_id": mid, "owner_session_id": new_session,
                "owner_role_key": old_role, "version": ms["version"], "changed": False,
            }

        version = await conn.fetchval(
            "UPDATE milestones SET owner_session_id = $4::uuid, owner_role_key = $5, "
            "       version = version + 1, updated_at = NOW() "
            "WHERE id = $1::uuid AND goal_id = $2::uuid AND tenant_id = $3::uuid "
            "RETURNING version",
            mid, gid, tenant_id, new_session, new_role,
        )
        from app.services.session_mission import ensure_mission
        await ensure_mission(conn, new_session)
    logger.info(
        "milestone_owner_set goal=%s milestone=%s tenant=%s actor=%s "
        "owner_session=%s->%s role=%s->%s",
        gid, mid, tenant_id, (context.get("user") or {}).get("user_id"),
        old_session, new_session, old_role, new_role,
    )
    return {
        "goal_id": gid, "milestone_id": mid, "owner_session_id": new_session,
        "owner_role_key": new_role, "version": version, "changed": True,
    }


def _checklist_http_error(exc: Any) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail())


@router.patch("/goals/{goal_id}/milestones/{milestone_id}/checklist/{step}")
async def update_milestone_checklist_item(
    goal_id: UUID, milestone_id: UUID, step: str, req: ChecklistItemUpdateRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """체크리스트 항목 1개를 근거와 함께 갱신한다 (version CAS · request_id 멱등).

    승인권자 항목을 done 으로 바꾸는 것은 사람 CEO 주체만 가능하다. 러너·서비스
    키·시스템 주체의 done 은 승인으로 인정하지 않는다.
    """
    from app.core.db_pool import get_pool
    from app.services.milestone_checklist import ChecklistError, update_checklist_item

    tenant_id = _tenant_id(context)
    actor = str((context.get("user") or {}).get("user_id") or "")
    try:
        async with get_pool().acquire() as conn:
            result = await update_checklist_item(
                conn, goal_id=str(goal_id), milestone_id=str(milestone_id),
                tenant_id=tenant_id, step=step, status=req.status,
                evidence=req.evidence, expected_version=req.expected_version,
                request_id=req.request_id, actor=actor,
                actor_is_approver=_is_ceo_principal(context),
                now_iso=datetime.now(timezone.utc).isoformat(),
            )
    except ChecklistError as exc:
        raise _checklist_http_error(exc) from exc
    logger.info(
        "milestone_checklist_item goal=%s milestone=%s step=%s tenant=%s actor=%s "
        "changed=%s status=%s version=%s",
        goal_id, milestone_id, step, tenant_id, actor, result.get("changed"),
        result.get("status"), result.get("version"),
    )
    return {"goal_id": str(goal_id), **result}


@router.post("/goals/{goal_id}/milestones/{milestone_id}/reopen-unverified")
async def reopen_unverified_milestone(
    goal_id: UUID, milestone_id: UUID, req: MilestoneCompletionCorrectionRequest,
    context: dict[str, Any] = Depends(require_tenant_admin),
):
    """체크리스트가 미충족인데 completed 인 마일스톤만 in_progress 로 정정한다.

    rewind 와 달리 발송 기록·증거·체크리스트를 지우지 않는다(비파괴).
    """
    from app.core.db_pool import get_pool
    from app.services.goal_manager import goal_state_machine
    from app.services.milestone_checklist import ChecklistError, reopen_unverified_completion

    tenant_id = _tenant_id(context)
    actor = str((context.get("user") or {}).get("user_id") or "")
    try:
        async with get_pool().acquire() as conn:
            result = await reopen_unverified_completion(
                conn, goal_id=str(goal_id), milestone_id=str(milestone_id),
                tenant_id=tenant_id, expected_version=req.expected_version,
                request_id=req.request_id, reason=req.reason, actor=actor,
            )
    except ChecklistError as exc:
        raise _checklist_http_error(exc) from exc
    if result.get("changed"):
        await goal_state_machine._update_goal_progress(str(goal_id))
        await goal_state_machine._trace(
            "milestone_completion_corrected",
            goal_id=str(goal_id),
            input_summary=f"milestone={milestone_id} request_id={req.request_id}",
            output_summary="completed -> in_progress (checklist unmet)",
            metadata={
                "milestone_id": str(milestone_id), "tenant_id": tenant_id, "actor": actor,
                "reason": req.reason, "unmet": result.get("unmet"),
                "version": result.get("version"),
            },
        )
    logger.info(
        "milestone_completion_corrected goal=%s milestone=%s tenant=%s actor=%s changed=%s",
        goal_id, milestone_id, tenant_id, actor, result.get("changed"),
    )
    return {"goal_id": str(goal_id), **result}


@router.post("/goals/{goal_id}/link-task")
async def link_task(
    goal_id: str, req: LinkTaskRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    from app.services.goal_manager import goal_state_machine
    await _validated_tenant_goal(goal_id, context, member=True)
    result = await goal_state_machine.link_task(
        goal_id=goal_id,
        milestone_id=req.milestone_id,
        task_type=req.task_type,
        task_id=req.task_id,
    )
    return result


@router.post("/goals/{goal_id}/check-completion")
async def check_completion(
    goal_id: str,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    from app.services.goal_manager import goal_state_machine
    await _validated_tenant_goal(goal_id, context, member=True)
    result = await goal_state_machine.check_goal_completion(goal_id)
    return result


@router.post("/goals/{goal_id}/advance")
async def advance_goal(
    goal_id: str,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    from app.services.goal_manager import goal_state_machine
    await _validated_tenant_goal(goal_id, context, member=True)
    result = await goal_state_machine.advance_goal(goal_id)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.post("/goals/advance")
async def advance_active_goals(
    project: Optional[str] = Query(None),
    context: dict[str, Any] = Depends(require_tenant_member),
):
    from app.services.goal_manager import goal_state_machine
    return await goal_state_machine.advance_active_goals(
        project, tenant_id=_tenant_id(context),
    )


@router.post("/goals/task-status")
async def update_task_status(
    req: TaskStatusRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    from app.services.goal_manager import goal_state_machine
    return await goal_state_machine.update_task_status_with_phase(
        task_type=req.task_type,
        task_id=req.task_id,
        status=req.status,
        phase=req.phase,
        tenant_id=_tenant_id(context),
    )


@router.post("/goals/reconcile")
async def reconcile_goal_links(
    project: Optional[str] = Query(None, description="프로젝트 코드 (미지정 시 전체)"),
    dry_run: bool = Query(True, description="true(기본)면 계획만 반환하고 DB 를 쓰지 않는다"),
    limit: int = Query(200, ge=1, le=2000, description="한 번에 수정할 최대 링크 수"),
    detach_legacy: bool = Query(
        False,
        description="프로젝트만 보고 붙은 레거시 링크까지 회수 — 운영자가 명시할 때만",
    ),
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """goal_task_links 를 pipeline_jobs 기준으로 재조정한다.

    stale / misbound / orphan / legacy_unverified 건수를 보고하고,
    dry_run=false 일 때만 limit 범위 안에서 복구한다. 행을 삭제하지 않으며,
    같은 입력으로 다시 돌리면 repaired=0 이다(멱등).
    """
    from app.services.goal_link_reconciler import reconcile

    return await reconcile(
        project,
        dry_run=dry_run,
        limit=limit,
        detach_legacy=detach_legacy,
        tenant_id=_tenant_id(context),
    )


@router.post("/goals/release-evidence")
async def reconcile_release_evidence(
    project: Optional[str] = Query(None, description="프로젝트 코드 (미지정 시 전체)"),
    dry_run: bool = Query(True, description="true(기본)면 계획만 반환하고 DB 를 쓰지 않는다"),
    limit: int = Query(200, ge=1, le=2000, description="한 번에 검사할 최대 링크 수"),
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """인증된 배포에 포함된 작업 커밋으로 goal_task_links 를 완료 승격한다.

    증거는 deploy_release_provenance(배포 시점에 Git 으로 해석한 40자 full SHA)와
    deploy_runs 인증 조건(success/completed + image_digest=standby_digest)뿐이다.
    런타임은 Git 을 쓰지 않는다 — 컨테이너에 /app/.git 이 없기 때문이다.
    마일스톤/목표 완료는 GoalStateMachine 이 판정하며, 같은 입력으로 다시 돌리면
    completed=0 이다(멱등).
    """
    from app.services.release_evidence import reconcile_release_links

    return await reconcile_release_links(
        project, dry_run=dry_run, limit=limit, tenant_id=_tenant_id(context),
    )


@router.post("/goals/triage/apply")
async def apply_goal_triage(
    req: TriageApplyRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """첫 정리 일괄 반영 (PRD goal-first-triage-execution-prd TR-1~6).

    대표님만 호출한다. keep_p0 밖의 active P0 를 P1 로 내리고 actions 를 한 트랜잭션으로 반영하며,
    반영 후 active P0 가 3개를 넘으면 전부 되돌리고 409 p0_cap_exceeded 를 돌려준다.
    """
    from app.core.db_pool import get_pool
    from app.services.goal_triage import triage_apply

    if not _is_ceo_principal(context):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "triage_ceo_only",
                "message": "목표 일괄 정리는 대표님만 할 수 있습니다.",
            },
        )
    tenant_id = _tenant_id(context)
    user_id = _tenant_identity(context)[1]
    return await triage_apply(
        get_pool(), tenant_id=tenant_id, actor=f"user:{user_id}" if user_id else "user:unknown",
        keep_p0=[str(g) for g in req.keep_p0],
        actions=[
            {"goal_id": str(a.goal_id), "action": a.action,
             "merge_into": str(a.merge_into) if a.merge_into else None, "reason": a.reason}
            for a in req.actions
        ],
        client_version=req.candidates_version, idempotency_key=idempotency_key,
    )


@router.patch("/goals/{goal_id}/order")
async def set_goal_priority_order(
    goal_id: UUID, req: GoalOrderRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """목표 한 건의 처리 순서(작을수록 먼저)를 정한다."""
    from app.core.db_pool import get_pool
    from app.services.goal_priority_order import set_goal_order

    tenant_id = _tenant_id(context)
    async with get_pool().acquire() as conn:
        if not await set_goal_order(conn, str(goal_id), tenant_id, req.priority_order):
            raise HTTPException(status_code=404, detail="goal_not_found")
    return {"goal_id": str(goal_id), "priority_order": req.priority_order}


@router.post("/goals/reorder")
async def reorder_goals_api(
    req: GoalReorderRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    """주어진 목표 순서대로 1..n 을 다시 부여한다(한 트랜잭션)."""
    from app.core.db_pool import get_pool
    from app.services.goal_priority_order import ReorderError, reorder_goals

    tenant_id = _tenant_id(context)
    async with get_pool().acquire() as conn:
        try:
            count = await reorder_goals(conn, tenant_id, [str(g) for g in req.goal_ids])
        except ReorderError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return {"reordered": count, "goal_ids": [str(g) for g in req.goal_ids]}


@router.put("/goals/{goal_id}")
async def update_goal(
    goal_id: str, req: GoalUpdateRequest,
    context: dict[str, Any] = Depends(require_tenant_member),
):
    from app.services.goal_manager import goal_state_machine
    tenant_id = await _validated_tenant_goal(goal_id, context, member=True)
    await _enforce_priority_rules(
        goal_id, tenant_id, context, new_priority=req.priority, new_status=req.status,
    )
    # goals.status 감사기록의 주체. 채팅 세션 컨텍스트가 없을 때만 쓰이며, 모르면 None 으로 둔다.
    user_id = _tenant_identity(context)[1]
    result = await goal_state_machine.update_goal(
        goal_id, tenant_id=tenant_id, actor=f"user:{user_id}" if user_id else None,
        **req.model_dump(exclude_none=True),
    )
    if "error" in result:
        detail = (
            {"error": result["error"], "message": result["message"]}
            if result.get("message") else result["error"]
        )
        raise HTTPException(status_code=400, detail=detail)
    return result
