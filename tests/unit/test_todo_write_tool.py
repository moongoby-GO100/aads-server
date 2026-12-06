from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest


def test_todo_write_is_eager_core_tool():
    from app.services.tool_registry import ToolRegistry

    registry = ToolRegistry()

    assert "todo_write" in {tool["name"] for tool in registry.get_eager_tools()}
    assert "todo_write" in {tool["name"] for tool in registry.get_tools("all")}
    assert "todo_write" in {tool["name"] for tool in registry.get_tools_for_intent("code_modify")}


@pytest.mark.asyncio
async def test_todo_write_requires_bound_session():
    from app.services.tool_executor import ToolExecutor

    raw = await ToolExecutor().execute("todo_write", {"action": "list"})
    result = json.loads(raw)

    assert result["error"] == "missing_session_id"


@pytest.mark.asyncio
async def test_todo_write_completes_current_item_and_promotes_next():
    from app.services import chat_todo_service as todo_svc
    from app.services.tool_executor import ToolExecutor, current_chat_session_id

    session_id = str(uuid.uuid4())
    first_id = uuid.uuid4()
    second_id = uuid.uuid4()
    first = {
        "id": first_id,
        "session_id": uuid.UUID(session_id),
        "title": "첫 작업",
        "status": todo_svc.TODO_STATUS_IN_PROGRESS,
        "sort_order": 0,
        "source": "user_turn",
        "metadata": {},
    }
    second = {
        "id": second_id,
        "session_id": uuid.UUID(session_id),
        "title": "다음 작업",
        "status": todo_svc.TODO_STATUS_PENDING,
        "sort_order": 1,
        "source": "user_turn",
        "metadata": {},
    }
    completed = {**first, "status": todo_svc.TODO_STATUS_COMPLETED}
    promoted = {**second, "status": todo_svc.TODO_STATUS_IN_PROGRESS}

    list_items = AsyncMock(side_effect=[
        [first, second],
        [second],
    ])
    update_item = AsyncMock(side_effect=[completed, promoted])
    token = current_chat_session_id.set(session_id)
    try:
        with (
            patch("app.services.chat_todo_service.list_todo_items", list_items),
            patch("app.services.chat_todo_service.update_session_todo_item", update_item),
        ):
            result = await ToolExecutor()._todo_write({"action": "complete", "current": True, "reason": "커밋 abc1234 테스트 통과"})
    finally:
        current_chat_session_id.reset(token)

    assert result["item"]["status"] == todo_svc.TODO_STATUS_COMPLETED
    assert result["promoted_next"]["id"] == second_id
    assert update_item.await_args_list[0].kwargs["todo_id"] == str(first_id)
    assert update_item.await_args_list[1].kwargs["todo_id"] == str(second_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"action": "complete"},
    {"action": "complete", "reason": "123456789"},
    {"action": "complete", "reason": "12345 6789"},
    {"action": "update", "status": "completed"},
    {"action": "create", "status": "completed", "title": "작업"},
])
async def test_todo_write_rejects_missing_completion_evidence(payload):
    from app.services.tool_executor import ToolExecutor, current_chat_session_id

    update = AsyncMock()
    create = AsyncMock()
    token = current_chat_session_id.set(str(uuid.uuid4()))
    try:
        with (patch("app.services.chat_todo_service.update_session_todo_item", update),
              patch("app.services.chat_todo_service.create_todo_items", create)):
            result = await ToolExecutor()._todo_write(payload)
    finally:
        current_chat_session_id.reset(token)
    assert result == {"error": "evidence_required", "message": "완료 근거(커밋 SHA·runner id·DB 조회·명령 결과)를 reason 에 적어 다시 호출하라"}
    update.assert_not_awaited()
    create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload,status", [
    ({"action": "complete", "reason": "1234567890"}, "completed"),
    ({"action": "update", "status": "completed", "reason": "1234567890"}, "completed"),
    ({"action": "skip", "reason": "사유"}, "skipped"),
])
async def test_todo_write_allows_valid_evidence_and_short_skip_reason(payload, status):
    from app.services.tool_executor import ToolExecutor, current_chat_session_id

    item = {"id": str(uuid.uuid4()), "title": "작업", "status": "in_progress"}
    update = AsyncMock(return_value={**item, "status": status})
    token = current_chat_session_id.set(str(uuid.uuid4()))
    try:
        with (patch("app.services.chat_todo_service.list_todo_items", AsyncMock(side_effect=[[item], []])),
              patch("app.services.chat_todo_service.update_session_todo_item", update)):
            result = await ToolExecutor()._todo_write(payload)
    finally:
        current_chat_session_id.reset(token)
    assert result["item"]["status"] == status
    assert update.await_args.kwargs["metadata"]["reason"] == payload["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action,reason,job_status,offset,same_tenant", [
    ("complete", "실행 완료를 직접 확인했습니다", None, 1, True),
    ("complete", "", None, 1, True),
    ("complete", "runner-0123abcd", None, 1, True),
    ("complete", "runner-0123abcd", "review_failed", 1, True),
    ("complete", "runner-0123abcd", "done", -1, True),
    ("complete", "runner-0123abcd", "done", 0, True),
    ("complete", "runner-0123abcd", "done", 1, False),
    ("skip", "수동으로 건너뜀", None, 1, True),
])
async def test_todo_write_reports_blocked_approved_card_without_writing(
    monkeypatch, action, reason, job_status, offset, same_tenant,
):
    from app.services import chat_todo_service as todo_svc
    from app.services.tool_executor import ToolExecutor, current_chat_session_id

    session_id = uuid.uuid4()
    decided_at = datetime.now(timezone.utc)
    created_at = decided_at + timedelta(seconds=offset)
    item = {"id": uuid.uuid4(), "session_id": session_id, "title": "승인 카드",
            "source": "approved_card", "status": "in_progress",
            "metadata": {"audit": [], "decided_at": decided_at.isoformat()}}

    @asynccontextmanager
    async def connection():
        yield conn

    async def fetch(sql, sid, ids, prefixes, approval_time):
        assert 's.tenant_id = j.tenant_id' in sql and 'j.created_at > $4' in sql
        assert (sid, ids, prefixes, approval_time) == (session_id, ["runner-0123abcd"], [], decided_at)
        if job_status and same_tenant and created_at > approval_time:
            return [{"job_id": "runner-0123abcd", "status": job_status,
                     "phase": job_status, "commit_hash": None}]
        return []

    conn = AsyncMock()
    conn.fetchrow.return_value = item
    conn.fetch.side_effect = fetch
    conn.acquire = connection
    conn.transaction = connection
    monkeypatch.setattr(todo_svc, "get_pool", lambda: conn)
    monkeypatch.setattr(todo_svc, "list_todo_items", AsyncMock(return_value=[item]))
    token = current_chat_session_id.set(str(session_id))
    try:
        result = json.loads(await ToolExecutor().execute("todo_write", {"action": action, "reason": reason}))
    finally:
        current_chat_session_id.reset(token)

    assert result["error"] == "system_managed_status"
    assert "승인 카드" in result["message"] and "reason" in result["message"]
    assert item["status"] == "in_progress" and item["metadata"]["audit"] == []
    assert all(call.args[0].lstrip().startswith("SELECT") for call in conn.fetchrow.await_args_list)
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_todo_write_cannot_complete_another_sessions_approved_card(monkeypatch):
    from app.services import chat_todo_service as todo_svc
    from app.services.tool_executor import ToolExecutor, current_chat_session_id

    todo_id = uuid.uuid4()
    session_id = uuid.uuid4()
    foreign_item = {"id": todo_id, "session_id": uuid.uuid4(), "source": "approved_card", "status": "pending"}
    conn = AsyncMock()

    @asynccontextmanager
    async def acquire():
        yield conn

    conn.acquire = acquire
    conn.transaction = acquire
    conn.fetchrow.return_value = None
    monkeypatch.setattr(todo_svc, "get_pool", lambda: conn)
    monkeypatch.setattr(todo_svc, "list_todo_items", AsyncMock(return_value=[foreign_item]))
    token = current_chat_session_id.set(str(session_id))
    try:
        result = await ToolExecutor()._todo_write(
            {"action": "complete", "todo_id": str(todo_id), "reason": "runner-0123abcd"},
        )
    finally:
        current_chat_session_id.reset(token)

    assert result["item"] is None
    conn.fetchrow.assert_awaited_once()
    sql, *args = conn.fetchrow.await_args.args
    assert "session_id = $2" in sql and args == [todo_id, session_id]
    conn.fetch.assert_not_awaited()
    conn.execute.assert_not_awaited()
