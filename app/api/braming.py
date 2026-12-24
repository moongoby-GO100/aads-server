"""브레인스토밍 시각화 API."""
from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field

from app.auth import get_current_user, require_internal_admin, verify_token
from app.services.braming_service import (
    BramingError,
    archive_session,
    create_manual_node,
    create_braming_session,
    delete_node,
    expand_node,
    generate_counter,
    generate_ideas,
    generate_perspectives,
    get_node_detail,
    get_session_graph,
    list_braming_models,
    list_sessions,
    regenerate_children,
    regenerate_node,
    restore_batch,
    revert_node,
    save_node_ceo_opinion,
    set_node_pick,
    set_node_vote,
    set_session_model,
    synthesize_session,
    unarchive_session,
    update_node_content,
)

router = APIRouter(
    prefix="/api/v1/braming", tags=["braming"],
    dependencies=[Depends(require_internal_admin)],
)


class BramingSessionCreateRequest(BaseModel):
    topic: str = Field(..., min_length=1, description="브레인스토밍 주제")
    config: Optional[dict[str, Any]] = Field(default=None, description="세션 설정")


class PerspectiveGenerateRequest(BaseModel):
    topic: Optional[str] = Field(default=None, description="세션 주제를 덮어쓸 선택 값")
    additional: bool = False
    count: int = Field(default=3, ge=1, le=5)
    instruction: str | None = Field(default=None, max_length=1000)


class IdeaGenerateRequest(BaseModel):
    perspective_node_id: str = Field(..., description="아이디어 생성 대상 perspective 노드 ID")
    additional: bool = False
    count: int = Field(default=3, ge=1, le=5)
    instruction: str | None = Field(default=None, max_length=1000)


class ManualNodeCreateRequest(BaseModel):
    parent_id: str
    node_type: str
    label: str
    content: Optional[str] = None


class CounterGenerateRequest(BaseModel):
    target_node_id: str = Field(..., description="반박 생성 대상 노드 ID")


class ExpandNodeRequest(BaseModel):
    node_id: str = Field(..., description="확장 대상 노드 ID")


class NodeOpinionRequest(BaseModel):
    comment: Optional[str] = Field(default=None, description="CEO 의견. 빈 값이면 삭제")


class NodeVoteRequest(BaseModel):
    vote: Optional[Literal["up", "down"]] = Field(default=None, description="찬성(up), 반대(down), 해제(null)")


class NodeContentUpdateRequest(BaseModel):
    label: Optional[str] = Field(default=None, description="노드 제목 (변경 시)")
    content: Optional[str] = Field(default=None, description="노드 본문 (변경 시)")


class NodePickRequest(BaseModel):
    picked: bool = Field(..., description="Pick 여부")


class SessionModelRequest(BaseModel):
    model: str


class RestoreBatchRequest(BaseModel):
    batch: str


class RegenerateRequest(BaseModel):
    instruction: str | None = Field(default=None, max_length=1000)


def _service_error(error: Exception, *, value_status: int = 400) -> HTTPException:
    if isinstance(error, BramingError):
        return HTTPException(status_code=error.status_code, detail=str(error))
    status_code = value_status if isinstance(error, ValueError) else 500
    return HTTPException(status_code=status_code, detail=str(error))


def _optional_user_id(authorization: Optional[str]) -> Optional[str]:
    if not authorization or not authorization.startswith("Bearer "):
        return None
    payload = verify_token(authorization[7:])
    if not payload:
        return None
    user_id = str(payload.get("sub") or "").strip()
    return user_id or None


def _required_user_id(current_user: dict) -> str:
    user_id = str(current_user.get("user_id") or "").strip()
    if not user_id:
        raise HTTPException(status_code=401, detail="invalid user context")
    return user_id


@router.post("/sessions")
async def create_session(req: BramingSessionCreateRequest):
    try:
        return await create_braming_session(topic=req.topic, config=req.config)
    except Exception as e:
        raise _service_error(e) from e


@router.get("/sessions")
async def get_sessions(limit: int = Query(20, ge=1, le=100), include_archived: bool = False):
    try:
        return {"items": await list_sessions(limit=limit, include_archived=include_archived)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/sessions/{session_id}")
async def get_graph(session_id: str, authorization: Optional[str] = Header(default=None)):
    try:
        return await get_session_graph(
            session_id,
            current_user_id=_optional_user_id(authorization),
        )
    except Exception as e:
        raise _service_error(e, value_status=404) from e


@router.post("/sessions/{session_id}/archive")
async def archive_topic(session_id: str):
    try:
        return {"session": await archive_session(session_id)}
    except (BramingError, ValueError) as e:
        raise _service_error(e, value_status=404) from e


@router.post("/sessions/{session_id}/unarchive")
async def unarchive_topic(session_id: str):
    try:
        return {"session": await unarchive_session(session_id)}
    except (BramingError, ValueError) as e:
        raise _service_error(e, value_status=404) from e


@router.get("/sessions/{session_id}/nodes/{node_id}")
async def get_node(
    session_id: str,
    node_id: str,
    authorization: Optional[str] = Header(default=None),
):
    try:
        return {
            "node": await get_node_detail(
                session_id,
                node_id,
                current_user_id=_optional_user_id(authorization),
            ),
        }
    except Exception as e:
        raise _service_error(e, value_status=404) from e


@router.post("/sessions/{session_id}/perspectives")
async def create_perspectives(session_id: str, req: PerspectiveGenerateRequest):
    try:
        topic = (req.topic or "").strip()
        items = await generate_perspectives(
            session_id=session_id, topic=topic, additional=req.additional,
            count=req.count, instruction=req.instruction,
        )
        return {"items": items}
    except Exception as e:
        raise _service_error(e, value_status=404) from e


@router.post("/sessions/{session_id}/ideas")
async def create_ideas(session_id: str, req: IdeaGenerateRequest):
    try:
        return {"items": await generate_ideas(
            session_id, req.perspective_node_id, additional=req.additional,
            count=req.count, instruction=req.instruction,
        )}
    except Exception as e:
        raise _service_error(e) from e


@router.post("/sessions/{session_id}/nodes")
async def create_node_manually(session_id: str, req: ManualNodeCreateRequest):
    try:
        return {"node": await create_manual_node(session_id, req.parent_id, req.node_type, req.label, req.content)}
    except Exception as e:
        raise _service_error(e, value_status=404) from e


@router.post("/sessions/{session_id}/counter")
async def create_counter(session_id: str, req: CounterGenerateRequest):
    try:
        return await generate_counter(session_id, req.target_node_id)
    except Exception as e:
        raise _service_error(e) from e


@router.post("/sessions/{session_id}/expand")
async def expand_selected_node(session_id: str, req: ExpandNodeRequest):
    try:
        return {"items": await expand_node(session_id, req.node_id)}
    except Exception as e:
        raise _service_error(e) from e


@router.post("/sessions/{session_id}/synthesize")
async def synthesize(session_id: str):
    try:
        return await synthesize_session(session_id)
    except Exception as e:
        raise _service_error(e, value_status=404) from e


@router.put("/sessions/{session_id}/nodes/{node_id}/content")
async def update_content(
    session_id: str,
    node_id: str,
    req: NodeContentUpdateRequest,
):
    try:
        return {
            "node": await update_node_content(
                session_id,
                node_id,
                label=req.label,
                content=req.content,
            ),
        }
    except Exception as e:
        raise _service_error(e) from e


@router.put("/sessions/{session_id}/nodes/{node_id}/opinion")
async def update_node_opinion(
    session_id: str,
    node_id: str,
    req: NodeOpinionRequest,
    current_user: dict = Depends(get_current_user),
):
    try:
        return {
            "node": await save_node_ceo_opinion(
                session_id,
                node_id,
                req.comment,
                current_user_id=_required_user_id(current_user),
            ),
        }
    except Exception as e:
        raise _service_error(e) from e


@router.put("/sessions/{session_id}/nodes/{node_id}/vote")
async def update_node_vote(
    session_id: str,
    node_id: str,
    req: NodeVoteRequest,
    current_user: dict = Depends(get_current_user),
):
    try:
        return {
            "node": await set_node_vote(
                session_id,
                node_id,
                _required_user_id(current_user),
                req.vote,
            ),
        }
    except Exception as e:
        raise _service_error(e) from e


@router.put("/sessions/{session_id}/nodes/{node_id}/pick")
async def update_node_pick(
    session_id: str,
    node_id: str,
    req: NodePickRequest,
    current_user: dict = Depends(get_current_user),
):
    try:
        return {
            "node": await set_node_pick(
                session_id,
                node_id,
                picked=req.picked,
                current_user_id=_required_user_id(current_user),
            ),
        }
    except Exception as e:
        raise _service_error(e) from e


@router.get("/models")
async def get_models():
    try:
        return await list_braming_models()
    except Exception as e:
        raise _service_error(e) from e


@router.put("/sessions/{session_id}/model")
async def update_model(session_id: str, req: SessionModelRequest):
    try:
        return {"session": await set_session_model(session_id, req.model)}
    except Exception as e:
        raise _service_error(e, value_status=404) from e


@router.delete("/sessions/{session_id}/nodes/{node_id}")
async def remove_node(session_id: str, node_id: str):
    try:
        return await delete_node(session_id, node_id)
    except Exception as e:
        raise _service_error(e, value_status=404) from e


@router.post("/sessions/{session_id}/restore")
async def restore_nodes(session_id: str, req: RestoreBatchRequest):
    try:
        return {"restored_ids": await restore_batch(session_id, req.batch)}
    except Exception as e:
        raise _service_error(e, value_status=404) from e


@router.post("/sessions/{session_id}/nodes/{node_id}/regenerate")
async def regenerate_single(session_id: str, node_id: str, req: RegenerateRequest | None = None):
    try:
        return {"node": await regenerate_node(session_id, node_id, req.instruction if req else None)}
    except Exception as e:
        raise _service_error(e, value_status=404) from e


@router.post("/sessions/{session_id}/nodes/{node_id}/revert")
async def revert_single(session_id: str, node_id: str):
    try:
        return {"node": await revert_node(session_id, node_id)}
    except Exception as e:
        raise _service_error(e, value_status=404) from e


@router.post("/sessions/{session_id}/nodes/{node_id}/regenerate-children")
async def regenerate_node_children(session_id: str, node_id: str, req: RegenerateRequest | None = None):
    try:
        return await regenerate_children(session_id, node_id, req.instruction if req else None)
    except Exception as e:
        raise _service_error(e, value_status=404) from e
