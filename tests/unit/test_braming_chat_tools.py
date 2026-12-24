from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from app.services import braming_chat_tools as chat_tools
from app.services import mockup_review_tools, plan_mode_guard, tool_executor, tool_registry

CHAT_ID, TENANT_ID, TOPIC_ID, BOX_ID, BATCH_ID, OTHER_TENANT = (str(UUID(int=i)) for i in range(1, 7))
SESSION = {"id": TOPIC_ID, "title": "근태관리", "status": "active", "updated_at": "2026-12-24T01:00:00+00:00"}
URL = f"https://aads.newtalk.kr/braming?session={TOPIC_ID}"
BOX = {"id": BOX_ID, "parentId": None, "nodeType": "perspective", "label": "급여 정산", "content": "상세 설명"}


@pytest.fixture(autouse=True)
def services(monkeypatch):
    results = {
        "list_sessions": [SESSION], "get_session": SESSION, "get_node_detail": BOX,
        "get_session_graph": {"session": SESSION, "nodes": [], "edges": []},
        "create_braming_session": {"session": SESSION, "root_node": BOX},
        "archive_session": {**SESSION, "status": "archived"},
        "unarchive_session": {**SESSION, "status": "completed"},
        "create_manual_node": BOX, "update_node_content": BOX,
        "delete_node": {"deleted_ids": [BOX_ID, str(UUID(int=7))], "batch": BATCH_ID},
        "restore_batch": [BOX_ID], "synthesize_session": {"summary": "종합 요약", "node": BOX},
    }
    mocks = {name: AsyncMock(return_value=result) for name, result in results.items()}
    for name, mock in mocks.items():
        monkeypatch.setattr(chat_tools.braming, name, mock)
    monkeypatch.setattr(chat_tools, "_SYNTHESIS_TASKS", {})
    monkeypatch.delenv("AADS_DASHBOARD_BASE_URL", raising=False)
    return mocks


@pytest.fixture
def auth(monkeypatch):
    conn = AsyncMock()
    conn.fetchval.return_value = "user-1"
    conn.fetchrow.return_value = {"kind": "internal", "role": "admin", "user_email": "u@example.com", "user_role": "admin"}
    pool = Mock(acquire=Mock(return_value=AsyncMock()))
    pool.acquire.return_value.__aenter__.return_value = conn
    monkeypatch.setattr(chat_tools, "get_pool", Mock(return_value=pool))
    monkeypatch.setattr(chat_tools, "get_internal_tenant_id", AsyncMock(return_value=TENANT_ID))
    monkeypatch.setattr(chat_tools, "check_tenant_usage_limit", AsyncMock())
    session_token = tool_executor.current_chat_session_id.set(CHAT_ID)
    tenant_token = tool_executor.current_tenant_id.set(TENANT_ID)
    try:
        yield conn
    finally:
        tool_executor.current_tenant_id.reset(tenant_token)
        tool_executor.current_chat_session_id.reset(session_token)


@pytest.mark.parametrize("name", ["braming_lookup", "braming_manage"])
def test_tools_are_deferred_database_actions(name):
    assert tool_registry._DEFER_LOADING[name] is True
    assert name in tool_registry._GROUPS["action"]
    assert name in tool_executor._DATABASE_TOOLS
    properties = tool_registry._TOOLS[name]["input_schema"]["properties"]
    assert not properties.keys() & {"tenant_id", "user_id", "session_id", "is_admin", "is_internal_admin"}
    if name == "braming_manage":
        assert set(properties["action"]["enum"]) == set(chat_tools._REQUIRED)


@pytest.mark.asyncio
@pytest.mark.parametrize("name,inp", [("braming_lookup", {}), ("braming_manage", {"action": "create_topic", "title": "근태관리"})])
async def test_registered_handlers_dispatch_for_internal_admin(auth, services, name, inp):
    result = json.loads(await tool_executor.ToolExecutor().execute(name, inp))

    assert "error" not in result
    if name == "braming_lookup":
        services["list_sessions"].assert_awaited_once()
    else:
        services["create_braming_session"].assert_awaited_once_with("근태관리")
    assert auth.fetchval.await_args.args[1:] == (CHAT_ID, TENANT_ID)
    chat_tools.check_tenant_usage_limit.assert_awaited_once_with(TENANT_ID, operation=f"tool:{name}", projected_calls=1)


@pytest.mark.asyncio
async def test_mcp_bridge_uses_its_bound_chat_session(auth, services, monkeypatch):
    from mcp_servers import aads_tools_bridge

    monkeypatch.setenv("AADS_SESSION_ID", CHAT_ID)
    monkeypatch.setenv("AADS_RESPONSE_MODE", "quality")
    monkeypatch.setattr(aads_tools_bridge, "_ensure_db", AsyncMock())
    monkeypatch.setattr(aads_tools_bridge, "_session_in_plan_mode", AsyncMock(return_value=False))
    token = tool_executor.current_chat_session_id.set("")
    try:
        result = await aads_tools_bridge._call_tool("braming_lookup", {"session_id": str(UUID(int=10))})
    finally:
        tool_executor.current_chat_session_id.reset(token)

    assert json.loads(result)["items"][0]["topic_id"] == TOPIC_ID
    assert auth.fetchval.await_args.args[1:] == (CHAT_ID, TENANT_ID)
    services["list_sessions"].assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["braming_lookup", "braming_manage"])
async def test_plan_mode_blocks_tools_before_any_access(name, services):
    token = plan_mode_guard.set_response_mode("plan")
    try:
        result = json.loads(await tool_executor.ToolExecutor().execute(name, {}))
    finally:
        plan_mode_guard.reset_response_mode(token)

    assert result["blocked"] is True
    for mock in services.values():
        mock.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["session", "tenant", "user", "membership", "member", "tenant_mismatch", "external_admin", "db_error"])
@pytest.mark.parametrize("tool", ["lookup", "manage"])
async def test_tools_fail_closed_before_braming_db(auth, services, monkeypatch, reason, tool):
    session_token = None
    tenant_token = None
    if reason == "session":
        session_token = tool_executor.current_chat_session_id.set(" ")
        resolver = Mock(return_value=CHAT_ID)
        monkeypatch.setattr(chat_tools, "_resolve_bound_chat_session_id", resolver)
    elif reason == "tenant":
        monkeypatch.setattr(chat_tools, "resolve_bound_tenant_id", AsyncMock(return_value=""))
    elif reason == "user":
        auth.fetchval.return_value = None
    elif reason == "membership":
        auth.fetchrow.return_value = None
    elif reason == "member":
        auth.fetchrow.return_value = {**auth.fetchrow.return_value, "role": "member", "user_role": "member"}
    elif reason in {"tenant_mismatch", "external_admin"}:
        tenant_token = tool_executor.current_tenant_id.set(OTHER_TENANT)
        if reason == "tenant_mismatch":
            auth.fetchval.return_value = None
        else:
            monkeypatch.setattr(mockup_review_tools, "ADMIN_EMAIL", "ceo@example.com")
            auth.fetchrow.return_value = {**auth.fetchrow.return_value, "kind": "customer", "user_email": "ceo@example.com"}
    elif reason == "db_error":
        auth.fetchval.side_effect = RuntimeError("SELECT secret FROM private_table")

    try:
        result = await getattr(chat_tools, tool)({
            "action": "archive_topic", "topic_id": TOPIC_ID, "session_id": str(UUID(int=10)),
            "user_id": "ceo", "tenant_id": TENANT_ID, "is_admin": True, "is_internal_admin": True,
        })
    finally:
        if session_token is not None:
            tool_executor.current_chat_session_id.reset(session_token)
        if tenant_token is not None:
            tool_executor.current_tenant_id.reset(tenant_token)

    assert result["error"] == "forbidden"
    assert "내부 관리자" in result["message"]
    assert "SELECT" not in result["message"]
    if reason in {"tenant_mismatch", "external_admin"}:
        assert auth.fetchval.await_args.args[1:] == (CHAT_ID, OTHER_TENANT)
    if reason == "session":
        resolver.assert_not_called()
    chat_tools.check_tenant_usage_limit.assert_not_awaited()
    for mock in services.values():
        mock.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("action,inp,missing", [
    (None, {}, {"action"}), ("create_topic", {}, {"title"}),
    ("rename_topic", {"topic_id": TOPIC_ID}, {"title"}), ("archive_topic", {}, {"topic_id"}),
    ("unarchive_topic", {}, {"topic_id"}), ("add_box", {"topic_id": TOPIC_ID}, {"label"}),
    ("edit_box", {"topic_id": TOPIC_ID, "box_id": BOX_ID}, {"label", "content"}),
    ("delete_box", {"topic_id": TOPIC_ID}, {"box_id"}), ("restore_boxes", {"topic_id": TOPIC_ID}, {"batch"}),
    ("synthesize", {}, {"topic_id"}),
])
async def test_required_args_are_checked_before_database_access(auth, services, action, inp, missing):
    result = json.loads(await tool_executor.ToolExecutor().execute("braming_manage", {"action": action, **inp}))

    assert result["error"] == "invalid_input"
    assert set(result["required"]) == missing
    auth.fetchval.assert_not_awaited()
    chat_tools.check_tenant_usage_limit.assert_not_awaited()
    for mock in services.values():
        mock.assert_not_called()


@pytest.mark.asyncio
async def test_lookup_kst_filter_and_duplicate_titles(auth, services):
    another_topic = {**SESSION, "id": OTHER_TENANT, "status": "archived"}
    services["list_sessions"].return_value = [SESSION, another_topic]

    result = await chat_tools.lookup({"query": " 근태 ", "include_archived": True, "limit": 2})

    services["list_sessions"].assert_awaited_once_with(limit=2, include_archived=True, query="근태")
    assert result["items"][0] == {
        "topic_id": TOPIC_ID, "title": "근태관리", "url": URL, "status": "active", "updated_at": "2026-12-24T10:00:00+09:00",
    }
    assert result["items"][1]["topic_id"] == OTHER_TENANT
    assert result["items"][1]["title"] == result["items"][0]["title"]


@pytest.mark.asyncio
@pytest.mark.parametrize("inp,field", [({"limit": 51}, "limit"), ({"limit": True}, "limit"), ({"box_id": BOX_ID}, "topic_id")])
async def test_lookup_rejects_invalid_args_before_auth(auth, inp, field):
    assert (await chat_tools.lookup(inp))["required"] == [field]
    auth.fetchval.assert_not_called()


@pytest.mark.asyncio
async def test_lookup_archived_tree_preview_and_full_box(auth, services):
    content = "급여" * 200
    archived = {**SESSION, "status": "archived"}
    services["get_session"].return_value = archived
    services["get_session_graph"].return_value = {
        "session": archived,
        "nodes": [{"id": BOX_ID, "data": {"nodeType": "idea", "label": "급여 정산", "content": content}}],
        "edges": [{"source": BATCH_ID, "target": BOX_ID}],
    }
    services["get_node_detail"].return_value = {**BOX, "parentId": BATCH_ID, "nodeType": "idea", "content": content}

    tree = await chat_tools.lookup({"topic_id": TOPIC_ID})
    full = await chat_tools.lookup({"topic_id": TOPIC_ID, "box_id": BOX_ID})

    assert tree["status"] == full["status"] == "archived"
    assert tree["boxes"] == [{
        "box_id": BOX_ID, "parent_box_id": BATCH_ID, "box_type": "idea", "box_type_label": "아이디어",
        "label": "급여 정산", "content": content[:300], "content_truncated": True,
    }]
    assert full["box"] == {**tree["boxes"][0], "content": content, "content_truncated": False}
    services["get_node_detail"].assert_awaited_once_with(TOPIC_ID, BOX_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize("action,inp,service,args,kwargs,expected", [
    ("create_topic", {"title": "근태관리"}, "create_braming_session", ("근태관리",), {}, {"box_id": BOX_ID}),
    ("rename_topic", {"title": "급여 정산"}, "update_node_content", (TOPIC_ID, None),
     {"label": "급여 정산"}, {"title": "급여 정산", "box_id": BOX_ID}),
    ("archive_topic", {}, "archive_session", (TOPIC_ID,), {}, {"status": "archived"}),
    ("unarchive_topic", {}, "unarchive_session", (TOPIC_ID,), {}, {"status": "completed"}),
    ("add_box", {"label": "급여 정산"}, "create_manual_node", (TOPIC_ID, None, None, "급여 정산", None),
     {}, {"box_id": BOX_ID, "box_type": "perspective"}),
    ("edit_box", {"box_id": BOX_ID, "content": ""}, "update_node_content", (TOPIC_ID, BOX_ID),
     {"content": "", "label": None}, {"box_id": BOX_ID}),
    ("delete_box", {"box_id": BOX_ID}, "delete_node", (TOPIC_ID, BOX_ID), {}, {"deleted_count": 2, "batch": BATCH_ID}),
    ("restore_boxes", {"batch": BATCH_ID}, "restore_batch", (TOPIC_ID, BATCH_ID), {}, {"restored_ids": [BOX_ID]}),
    ("synthesize", {}, "synthesize_session", (TOPIC_ID,), {}, {"status": "completed", "box_id": BOX_ID, "summary": "종합 요약"}),
])
async def test_manage_actions_delegate_to_service(auth, services, action, inp, service, args, kwargs, expected):
    if action != "create_topic":
        inp = {"topic_id": TOPIC_ID, **inp}
    result = await chat_tools.manage({"action": action, **inp})

    services[service].assert_awaited_once_with(*args, **kwargs)
    assert result["topic_id"] == TOPIC_ID and result["url"] == URL
    assert result["title"] == expected.get("title", SESSION["title"])
    assert {key: result[key] for key in expected} == expected
    if action == "delete_box":
        assert "하위 상자" in result["message"] and "restore_boxes" in result["message"]


@pytest.mark.asyncio
async def test_missing_topic_and_foreign_box_are_rejected(auth, services):
    get_session = services["get_session"]
    get_session.side_effect = chat_tools.braming.BramingNotFound("브레인스토밍 세션을 찾을 수 없습니다: id")

    result = await chat_tools.manage({"action": "delete_box", "topic_id": TOPIC_ID, "box_id": BOX_ID})

    assert result["error"] == "not_found"
    services["delete_node"].assert_not_called()
    get_session.side_effect = None
    services["update_node_content"].side_effect = chat_tools.braming.BramingNotFound("브레인스토밍 노드를 찾을 수 없습니다: id")
    services["get_node_detail"].side_effect = services["update_node_content"].side_effect
    result = await chat_tools.manage({"action": "edit_box", "topic_id": TOPIC_ID, "box_id": BOX_ID, "label": "새 제목"})
    assert result["error"] == "not_found"
    services["update_node_content"].assert_awaited_once_with(TOPIC_ID, BOX_ID, label="새 제목", content=None)
    assert (await chat_tools.lookup({"topic_id": TOPIC_ID, "box_id": BOX_ID}))["error"] == "not_found"


@pytest.mark.asyncio
async def test_manage_maps_service_errors_without_leaking_internal_details(auth, services):
    inp = {"action": "archive_topic", "topic_id": TOPIC_ID}
    service = services["archive_session"]
    service.side_effect = chat_tools.braming.BramingError(409, "되살린 뒤 수정해 주세요.")
    assert await chat_tools.manage(inp) == {"error": "braming_error", "status_code": 409, "message": "되살린 뒤 수정해 주세요."}

    service.side_effect = RuntimeError("SELECT secret FROM private_table")
    result = await chat_tools.manage(inp)
    assert result["error"] == "internal_error"
    assert "SELECT" not in result["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_synthesis_timeout_shields_task_and_deduplicates(auth, services, monkeypatch, caplog, fails):
    ready = asyncio.Event()
    release = asyncio.Event()

    async def synthesize(topic_id):
        ready.set()
        await release.wait()
        if fails:
            raise RuntimeError("background failure")
        return {"summary": "종합 요약", "node": BOX}

    monkeypatch.setattr(chat_tools, "_SYNTHESIS_WAIT_SECONDS", 0.01)
    service = services["synthesize_session"]
    service.side_effect = synthesize
    inp = {"action": "synthesize", "topic_id": TOPIC_ID}

    first = await chat_tools.manage(inp)
    task = chat_tools._SYNTHESIS_TASKS[TOPIC_ID]
    try:
        assert ready.is_set() and not task.done()
        assert first["status"] == "in_progress" and "braming_lookup" in first["message"]
        assert await chat_tools.manage(inp) == first
        assert (await chat_tools.lookup({"topic_id": TOPIC_ID}))["synthesis_in_progress"] is True
        service.assert_awaited_once_with(TOPIC_ID)
    finally:
        release.set()
        await asyncio.wait({task})

    assert not task.cancelled()
    assert TOPIC_ID not in chat_tools._SYNTHESIS_TASKS
    if fails:
        assert "background failure" in caplog.text
    else:
        assert task.result()["summary"] == "종합 요약"
