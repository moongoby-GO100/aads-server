"""A separate MCP context cannot acquire patrol ownership from relay identifiers."""
import json
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.core import db_pool
from app.services import patrol_guard as guard
from app.services import tool_executor
from mcp_servers import aads_tools_bridge as bridge


SESSION = str(UUID(int=10))
OTHER = str(UUID(int=11))
EXECUTION = str(UUID(int=30))


class RelayDB:
    def acquire(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def fetchrow(self, sql, *args):
        if sql == guard._TURN:
            return {"session_id": SESSION, "intent": "system_trigger", "content": (
                guard.NOTICE_PREFIX + "1\n순찰 키 " + "a" * 64 + "\n"
                + guard.scope_line({"AADS"}, True)
            )}
        if sql == guard._SESSION_SCOPE:
            return {"tenant_id": UUID(int=1), "project_key": "AADS", "disabled": False}
        raise AssertionError("unexpected query")


@pytest.mark.patrol_real
@pytest.mark.asyncio
@pytest.mark.parametrize("session", [SESSION, OTHER])
async def test_separate_bridge_cannot_claim_relay_owner(monkeypatch, session):
    monkeypatch.setenv("AADS_SESSION_ID", session)
    monkeypatch.setenv("AADS_EXECUTION_ID", EXECUTION)
    monkeypatch.setattr(db_pool, "get_pool", lambda: RelayDB())
    monkeypatch.setattr(guard, "get_flag", AsyncMock(return_value=True))
    monkeypatch.setattr(bridge, "_ensure_db", AsyncMock())
    monkeypatch.setattr(bridge, "_session_in_plan_mode", AsyncMock(return_value=False))
    handler = AsyncMock(return_value="unexpected")
    monkeypatch.setattr(tool_executor.ToolExecutor, "_todo_write", handler)

    result = json.loads(await bridge._call_tool("todo_write", {"action": "create", "title": "test"}))

    assert result["reason_code"] == ("patrol_owner_lost" if session == SESSION else "patrol_guard_error")
    handler.assert_not_awaited()


@pytest.mark.patrol_real
@pytest.mark.asyncio
@pytest.mark.parametrize("provider,model,ref,path", [
    ("anthropic", "claude-test-1", "anthropic:slot1", "/stream"),
    ("codex", "gpt-5", "codex:account1", "/codex-stream"),
    ("antigravity", "gemini-3-pro", "antigravity", "/antigravity-stream"),
])
async def test_wire_to_separate_bridge_loses_owner(monkeypatch, tmp_path, provider, model, ref, path):
    import asyncio
    import contextvars
    import httpx
    from app.core import antigravity_account
    from app.services import chat_service, model_roles, model_selector, patrol_model_routing
    from scripts import claude_relay_server
    from tests.unit.test_patrol_guard import Conn, INSTANCE, TENANT, bound

    db = Conn()
    monkeypatch.setattr(db_pool, "get_pool", lambda: db)
    monkeypatch.setattr(guard, "get_flag", AsyncMock(return_value=True))
    monkeypatch.setattr(chat_service, "_EXECUTION_OWNER_INSTANCE", INSTANCE)
    monkeypatch.setattr(bridge, "_ensure_db", AsyncMock())
    monkeypatch.setattr(bridge, "_session_in_plan_mode", AsyncMock(return_value=False))
    monkeypatch.setattr(tool_executor, "resolve_bound_tenant_id", AsyncMock(return_value=str(TENANT)))
    from app.services import tenant_usage_limits
    monkeypatch.setattr(tenant_usage_limits, "check_tenant_usage_limit", AsyncMock())
    handlers = [AsyncMock(return_value="ok"), AsyncMock(return_value="ok")]
    monkeypatch.setattr(tool_executor.ToolExecutor, "_todo_write", handlers[0])
    monkeypatch.setattr(tool_executor.ToolExecutor, "_handover_write", handlers[1])
    monkeypatch.setattr(model_roles, "_snapshot", {})
    monkeypatch.setattr(model_roles, "_snapshot_expires", float("inf"))
    monkeypatch.setattr(model_selector, "resolve_executable_claude_model", AsyncMock(return_value=model))
    monkeypatch.setattr(model_selector, "_resolve_codex_project", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(model_selector, "_codex_account_order_for_project", AsyncMock(return_value=["account1"]))
    monkeypatch.setattr(model_selector, "_load_relay_shared_secret", lambda: "")
    monkeypatch.setattr(antigravity_account, "antigravity_enabled", AsyncMock(return_value=True))
    template = tmp_path / "mcp.json"
    template.write_text(json.dumps({"mcpServers": {"aads-tools": {"command": "bridge", "args": [], "env": {}}}}))
    monkeypatch.setattr(claude_relay_server, "MCP_TEMPLATE", template)
    posts = []

    def respond(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"codex_strict_account": True,
                                             "claude_model_contract": {"version": model_selector.CONTRACT_VERSION}})
        posts.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, text='{"type":"result","result":"ok"}\n')

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    with bound():
        events = [event async for event in patrol_model_routing._dispatch(
            provider, model, ref, "test", [{"role": "user", "content": "test"}],
            [{"name": "todo_write"}], SESSION,
        )]
        assert posts, events
        actual_path, body = posts[0]
        assert actual_path == path
        assert (body["session_id"], body["execution_id"]) == (SESSION, EXECUTION)
        env = claude_relay_server._load_mcp_template(body["session_id"], body["execution_id"])["mcpServers"]["aads-tools"]["env"]
        for key, value in env.items():
            monkeypatch.setenv(key, value)

        async def isolated():
            assert chat_service._current_execution_owner_epoch.get() is None
            results = []
            for name, args in [
                ("todo_write", {"action": "create", "title": "x", "owner_epoch": 1}),
                ("handover_write", {"project": "AADS", "content": "x", "owner_epoch": 1}),
                ("todo_write", {"action": "create", "session_id": OTHER}),
                ("todo_write", {"action": "create", "tenant_id": str(UUID(int=2))}),
            ]:
                results.append(json.loads(await bridge._call_tool(name, args))["reason_code"])
            return results

        results = await contextvars.Context().run(asyncio.create_task, isolated())
    assert results == ["patrol_owner_lost", "patrol_owner_lost", "patrol_target_not_owned", "patrol_target_not_owned"]
    assert db.records == 0 and db.claimed is None
    for handler in handlers:
        handler.assert_not_awaited()


@pytest.mark.patrol_real
@pytest.mark.asyncio
async def test_original_api_binding_controls_records_and_mutation(monkeypatch):
    import asyncio
    from app.services import chat_service, tenant_usage_limits
    from tests.unit.test_patrol_guard import Conn, INSTANCE, TENANT, bound

    db = Conn()
    monkeypatch.setattr(db_pool, "get_pool", lambda: db)
    monkeypatch.setattr(guard, "get_flag", AsyncMock(return_value=True))
    monkeypatch.setattr(chat_service, "_EXECUTION_OWNER_INSTANCE", INSTANCE)
    monkeypatch.setattr(tool_executor, "resolve_bound_tenant_id", AsyncMock(return_value=str(TENANT)))
    monkeypatch.setattr(tenant_usage_limits, "check_tenant_usage_limit", AsyncMock())
    for key in ("AADS_EXECUTION_ID", "AADS_SESSION_ID", "AADS_MCP_CHAT_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    todo, handover, document = (AsyncMock(return_value="ok") for _ in range(3))
    executor = tool_executor.ToolExecutor()
    monkeypatch.setattr(executor, "_todo_write", todo)
    monkeypatch.setattr(executor, "_handover_write", handover)
    monkeypatch.setattr(executor, "_canonical_document_register", document)
    with bound():
        assert await executor.execute("todo_write", {"action": "create", "title": "x"}) == "ok"
        assert await executor.execute("handover_write", {"project": "AADS", "content": "x"}) == "ok"
        results = await asyncio.gather(*(executor.execute("canonical_document_register", {
            "project": "AADS", "document_key": "patrol-note",
        }) for _ in range(2)))
        assert results.count("ok") == 1
        assert json.loads(next(r for r in results if r != "ok"))["reason_code"] == "patrol_change_limit"
        db.alive = False
        assert json.loads(await executor.execute("todo_write", {"action": "create"}))["reason_code"] == "patrol_owner_lost"
        db.alive = True
        db.owner = (EXECUTION, SESSION, INSTANCE, 2)
        assert json.loads(await executor.execute("handover_write", {"project": "AADS"}))["reason_code"] == "patrol_owner_lost"
    assert db.records == 2
    todo.assert_awaited_once()
    handover.assert_awaited_once()
    document.assert_awaited_once()
