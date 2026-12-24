"""내부 관리자 채팅에서 브레인스토밍 주제와 상자를 관리한다."""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime
from typing import Any
from uuid import UUID

from app.auth import get_internal_tenant_id
from app.core.db_pool import get_pool
from app.services import braming_service as braming
from app.services.e2e_verify import DEFAULT_DASHBOARD_BASE_URL
from app.services.mockup_review_tools import _chat_context
from app.services.tenant_usage_limits import TenantUsageLimitExceeded, check_tenant_usage_limit
from app.services.tool_executor import (
    _kst_iso,
    _resolve_bound_chat_session_id,
    current_chat_session_id,
    resolve_bound_tenant_id,
)

logger = logging.getLogger(__name__)

_SYNTHESIS_WAIT_SECONDS = 45
_SYNTHESIS_TASKS: dict[str, asyncio.Task] = {}
_CONTENT_PREVIEW_LENGTH = 300
_BOX_LABELS = {
    "topic": "주제", "perspective": "관점", "idea": "아이디어", "counter": "반박",
    "expansion": "확장", "synthesis": "종합", "ceo_pick": "CEO 채택",
}
_MANUAL_BOX_TYPES = {"perspective", "idea", "counter", "expansion"}
_REQUIRED = {
    "create_topic": ("title",),
    "rename_topic": ("topic_id", "title"),
    "archive_topic": ("topic_id",),
    "unarchive_topic": ("topic_id",),
    "add_box": ("topic_id", "label"),
    "edit_box": ("topic_id", "box_id"),
    "delete_box": ("topic_id", "box_id"),
    "restore_boxes": ("topic_id", "batch"),
    "synthesize": ("topic_id",),
}
_OPTIONAL = {"add_box": ("parent_box_id", "box_type", "content"), "edit_box": ("label", "content")}


class _InvalidInput(ValueError):
    def __init__(self, message: str, *fields: str):
        super().__init__(message)
        self.fields = list(fields)


def _uuid(value: str, field: str) -> str:
    try:
        return str(UUID(value))
    except ValueError:
        raise _InvalidInput(f"{field}에 유효한 UUID를 입력해 주세요.", field) from None


def _lookup_args(inp: dict[str, Any]) -> dict[str, Any]:
    limit = inp.get("limit", 20)
    include_archived = inp.get("include_archived", False)
    query = inp.get("query", "")
    if type(limit) is not int or not 1 <= limit <= 50:
        raise _InvalidInput("limit은 1~50 사이의 정수여야 합니다.", "limit")
    if not isinstance(include_archived, bool):
        raise _InvalidInput("include_archived에는 true 또는 false를 입력해 주세요.", "include_archived")
    if not isinstance(query, str):
        raise _InvalidInput("query에는 검색할 제목을 입력해 주세요.", "query")

    args = {"limit": limit, "include_archived": include_archived, "query": query.strip()}
    for field in ("topic_id", "box_id"):
        value = inp.get(field)
        if value is not None:
            if not isinstance(value, str):
                raise _InvalidInput(f"{field}에 유효한 UUID를 입력해 주세요.", field)
            args[field] = _uuid(value.strip(), field)
    if "box_id" in args and "topic_id" not in args:
        raise _InvalidInput("상자를 조회하려면 topic_id가 필요합니다.", "topic_id")
    return args


def _manage_args(inp: dict[str, Any]) -> dict[str, Any]:
    action = inp.get("action")
    if not isinstance(action, str) or action not in _REQUIRED:
        raise _InvalidInput("지원하는 action을 선택해 주세요.", "action")
    required = _REQUIRED[action]
    missing = [key for key in required if inp.get(key) is None or inp.get(key) == ""]
    if action == "edit_box" and inp.get("label") is None and inp.get("content") is None:
        missing.extend(("label", "content"))
    if missing:
        message = "필수 인자를 입력해 주세요."
        if "content" in missing:
            message = "상자를 수정하려면 label 또는 content를 입력해 주세요."
        raise _InvalidInput(message, *missing)

    args = {"action": action}
    for field in (*required, *_OPTIONAL.get(action, ())):
        value = inp.get(field)
        if value is None:
            continue
        if not isinstance(value, str) or (field != "content" and not value.strip()):
            raise _InvalidInput(f"{field}에 올바른 문자열을 입력해 주세요.", field)
        if field != "content":
            value = value.strip()
        if field in {"topic_id", "box_id", "parent_box_id", "batch"}:
            value = _uuid(value, field)
        if field == "box_type" and value not in _MANUAL_BOX_TYPES:
            raise _InvalidInput("추가할 수 있는 상자 유형을 선택해 주세요.", field)
        args[field] = value
    return args


async def _authorized_tenant() -> str:
    # 요청에 바인딩된 세션만 허용한다. SDK의 프로세스 전역 활성 세션은 공유된다.
    if not str(current_chat_session_id.get("") or "").strip():
        return ""
    try:
        session_id = _resolve_bound_chat_session_id()
        if not session_id:
            return ""
        tenant_id = await resolve_bound_tenant_id(explicit_session_id=session_id)
        if not tenant_id:
            return ""
        async with get_pool().acquire() as conn:
            context = await _chat_context(conn, tenant_id, session_id)
        if context and context["user"]["is_internal_admin"] is True:
            if tenant_id == await get_internal_tenant_id():
                return tenant_id
    except Exception:
        logger.exception("브레인스토밍 채팅 권한 확인 실패")
    return ""


def _topic_view(session: dict[str, Any]) -> dict[str, Any]:
    topic_id = session["id"]
    base = (os.getenv("AADS_DASHBOARD_BASE_URL") or DEFAULT_DASHBOARD_BASE_URL).rstrip("/")
    return {"topic_id": topic_id, "title": session["title"], "url": f"{base}/braming?session={topic_id}"}


def _box_view(
    box_id: str, parent_box_id: str | None, node_type: str, label: str, content: str | None,
    *, full: bool = False,
) -> dict[str, Any]:
    truncated = not full and len(content or "") > _CONTENT_PREVIEW_LENGTH
    return {
        "box_id": box_id, "parent_box_id": parent_box_id, "box_type": node_type,
        "box_type_label": _BOX_LABELS.get(node_type, node_type), "label": label,
        "content": content[:_CONTENT_PREVIEW_LENGTH] if truncated else content,
        "content_truncated": truncated,
    }


async def _lookup(args: dict[str, Any]) -> dict[str, Any]:
    topic_id = args.get("topic_id")
    if topic_id is None:
        items = []
        for session in await braming.list_sessions(**args):
            updated_at = session["updated_at"]
            items.append({
                **_topic_view(session), "status": session["status"],
                "updated_at": _kst_iso(datetime.fromisoformat(updated_at)) if updated_at else None,
            })
        return {"items": items}

    box_id = args.get("box_id")
    if box_id is not None:
        session = await braming.get_session(topic_id)
        node = await braming.get_node_detail(topic_id, box_id)
        box = _box_view(node["id"], node["parentId"], node["nodeType"], node["label"], node["content"], full=True)
        return {**_topic_view(session), "status": session["status"], "box": box}

    graph = await braming.get_session_graph(topic_id)
    parents = {edge["target"]: edge["source"] for edge in graph["edges"]}
    boxes = []
    for node in graph["nodes"]:
        data = node["data"]
        boxes.append(_box_view(node["id"], parents.get(node["id"]), data["nodeType"], data["label"], data["content"]))
    session = graph["session"]
    return {
        **_topic_view(session), "status": session["status"], "boxes": boxes,
        "synthesis_in_progress": topic_id in _SYNTHESIS_TASKS,
    }


def _finish_synthesis(topic_id: str, task: asyncio.Task) -> None:
    if _SYNTHESIS_TASKS.get(topic_id) is task:
        _SYNTHESIS_TASKS.pop(topic_id)
    if not task.cancelled():
        error = task.exception()
        if error is not None:
            logger.error("브레인스토밍 종합 실패 (topic_id=%s)", topic_id, exc_info=error)


async def _synthesize(topic_id: str) -> dict[str, Any]:
    pending = {"status": "in_progress", "message": "종합이 진행 중입니다. braming_lookup으로 확인해 주세요."}
    if topic_id in _SYNTHESIS_TASKS:
        return pending

    task = asyncio.create_task(braming.synthesize_session(topic_id))
    _SYNTHESIS_TASKS[topic_id] = task
    task.add_done_callback(lambda finished: _finish_synthesis(topic_id, finished))
    try:
        result = await asyncio.wait_for(asyncio.shield(task), timeout=_SYNTHESIS_WAIT_SECONDS)
    except TimeoutError:
        if not task.done():
            return pending
        result = task.result()
    return {"status": "completed", "box_id": result["node"]["id"], "summary": result["summary"]}


async def _manage(args: dict[str, Any]) -> dict[str, Any]:
    action = args["action"]
    if action == "create_topic":
        result = await braming.create_braming_session(args["title"])
        return {**_topic_view(result["session"]), "box_id": result["root_node"]["id"]}

    topic_id = args["topic_id"]
    if action in {"archive_topic", "unarchive_topic"}:
        set_archived = braming.archive_session if action == "archive_topic" else braming.unarchive_session
        session = await set_archived(topic_id)
        return {**_topic_view(session), "status": session["status"]}

    session = await braming.get_session(topic_id)
    topic = _topic_view(session)
    if action == "rename_topic":
        node = await braming.update_node_content(topic_id, None, label=args["title"])
        return {**topic, "title": node["label"][:200], "box_id": node["id"]}
    if action == "add_box":
        node = await braming.create_manual_node(
            topic_id, args.get("parent_box_id"), args.get("box_type"), args["label"], args.get("content"),
        )
        return {**topic, "box_id": node["id"], "box_type": node["nodeType"]}
    if action == "edit_box":
        node = await braming.update_node_content(topic_id, args["box_id"], label=args.get("label"), content=args.get("content"))
        if node["nodeType"] == "topic":
            topic["title"] = node["label"][:200]
        return {**topic, "box_id": node["id"]}
    if action == "delete_box":
        result = await braming.delete_node(topic_id, args["box_id"])
        return {
            **topic, "deleted_count": len(result["deleted_ids"]), "batch": result["batch"],
            "message": "선택한 상자와 하위 상자를 삭제했습니다. 같은 topic_id와 batch로 restore_boxes를 호출하면 되살릴 수 있습니다.",
        }
    if action == "restore_boxes":
        restored_ids = await braming.restore_batch(topic_id, args["batch"])
        return {**topic, "restored_ids": restored_ids}
    return {**topic, **await _synthesize(topic_id)}


async def _run(tool_name: str, inp: dict[str, Any]) -> dict[str, Any]:
    try:
        is_lookup = tool_name == "braming_lookup"
        args = _lookup_args(inp) if is_lookup else _manage_args(inp)
        tenant_id = await _authorized_tenant()
        if not tenant_id:
            return {"error": "forbidden", "message": "내부 관리자 채팅 세션에서만 브레인스토밍 도구를 사용할 수 있습니다."}
        await check_tenant_usage_limit(tenant_id, operation=f"tool:{tool_name}", projected_calls=1)
        return await (_lookup(args) if is_lookup else _manage(args))
    except _InvalidInput as error:
        return {"error": "invalid_input", "message": str(error), "required": error.fields}
    except TenantUsageLimitExceeded as error:
        return {
            "error": "tenant_usage_limit_exceeded", "status": error.decision.status,
            "limit": error.decision.limit_name, "message": "테넌트 사용량 한도에 도달했습니다.",
        }
    except braming.BramingError as error:
        return {"error": "braming_error", "status_code": error.status_code, "message": str(error)}
    except braming.BramingNotFound:
        return {"error": "not_found", "message": "해당 브레인스토밍 주제 또는 상자를 찾을 수 없습니다."}
    except ValueError:
        return {"error": "invalid_input", "message": "브레인스토밍 입력값을 확인해 주세요."}
    except Exception:
        logger.exception("브레인스토밍 채팅 도구 실행 실패 (tool=%s)", tool_name)
        return {"error": "internal_error", "message": "브레인스토밍 요청을 처리하지 못했습니다. 다시 시도해 주세요."}


async def lookup(inp: dict[str, Any]) -> dict[str, Any]:
    return await _run("braming_lookup", inp)


async def manage(inp: dict[str, Any]) -> dict[str, Any]:
    return await _run("braming_manage", inp)
