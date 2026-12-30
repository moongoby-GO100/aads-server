"""MCP 도구 호출마다 해당 실행의 중단 여부를 다시 확인한다."""
import json
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.core import db_pool
from mcp_servers import aads_tools_bridge as bridge, plan_read_tools

pytestmark = pytest.mark.asyncio
EXECUTION = str(uuid4())
TOOLS = ("read_remote_file", "write_remote_file")


@pytest.fixture
def dispatch(monkeypatch):
    monkeypatch.setattr(bridge, "_RELAY_EXECUTION_ID", EXECUTION)
    monkeypatch.delenv("AADS_PATROL_DISPATCH_ID", raising=False)
    monkeypatch.delenv("AADS_SESSION_ID", raising=False)
    monkeypatch.delenv("AADS_RESPONSE_MODE", raising=False)
    monkeypatch.setattr(bridge, "_db_initialized", False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://test/test")
    monkeypatch.setattr(db_pool, "init_pool", AsyncMock())
    pool = MagicMock()
    conn = pool.acquire.return_value.__aenter__.return_value
    conn.fetchrow = AsyncMock(return_value=None)
    monkeypatch.setattr(db_pool, "get_pool", lambda: pool)
    execute = AsyncMock(return_value="ok")
    monkeypatch.setattr(bridge, "_call_tool_unguarded", execute)
    return conn.fetchrow, execute


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("category", ["superseded", "user_action"])
async def test_interrupted_execution_blocks_tool(dispatch, tool, category):
    lookup, execute = dispatch
    lookup.return_value = {"status": "interrupted", "interrupt_category": category}
    response = await bridge.call_tool(tool, {})
    execute.assert_not_awaited()
    assert json.loads(response[0].text) == {
        "error": "execution_superseded",
        "blocked": True,
        "message": "이 실행은 새 지시로 중단됐습니다. 도구를 더 호출하지 말고 끝내십시오.",
    }
    lookup.assert_awaited_once()
    sql, execution_id = lookup.await_args.args
    assert "FROM chat_turn_executions" in sql
    assert str(execution_id) == EXECUTION


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("status,category", [
    ("running", "superseded"), ("retrying", "user_action"), ("completed", None),
    ("interrupted", "timeout"), (None, None),
])
async def test_other_states_pass(dispatch, tool, status, category):
    lookup, execute = dispatch
    if status:
        lookup.return_value = {"status": status, "interrupt_category": category}
    assert await bridge._call_tool(tool, {}) == "ok"
    lookup.assert_awaited_once()
    execute.assert_awaited_once_with(tool, {})


@pytest.mark.parametrize("tool", TOOLS)
async def test_missing_execution_id_skips_lookup(dispatch, monkeypatch, tool):
    lookup, execute = dispatch
    monkeypatch.setattr(bridge, "_RELAY_EXECUTION_ID", "")
    assert await bridge._call_tool(tool, {}) == "ok"
    lookup.assert_not_awaited()
    execute.assert_awaited_once_with(tool, {})


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("stage", ["init", "lookup"])
async def test_lookup_failure_warns_once_and_passes(dispatch, caplog, tool, stage):
    lookup, execute = dispatch
    failing_call = db_pool.init_pool if stage == "init" else lookup
    failing_call.side_effect = RuntimeError(EXECUTION)
    assert await bridge._call_tool(tool, {}) == "ok"
    failing_call.assert_awaited_once()
    execute.assert_awaited_once_with(tool, {})
    warnings = [record.message for record in caplog.records if record.name == bridge.logger.name]
    assert len(warnings) == 1
    assert EXECUTION[:8] in warnings[0] and EXECUTION not in warnings[0]


async def test_patrol_blocked_before_forwarding(dispatch, monkeypatch):
    lookup, execute = dispatch
    lookup.return_value = {"status": "interrupted", "interrupt_category": "superseded"}
    monkeypatch.setenv("AADS_PATROL_DISPATCH_ID", str(uuid4()))
    owner = AsyncMock(return_value="ok")
    monkeypatch.setattr(bridge, "_call_patrol_owner", owner)
    result = json.loads(await bridge._call_tool("read_remote_file", {}))
    assert result["error"] == "execution_superseded"
    owner.assert_not_awaited()
    execute.assert_not_awaited()


async def test_second_call_sees_interruption(dispatch):
    lookup, execute = dispatch
    lookup.side_effect = [
        {"status": "running", "interrupt_category": None},
        {"status": "interrupted", "interrupt_category": "user_action"},
    ]
    assert await bridge._call_tool("write_remote_file", {}) == "ok"
    result = json.loads(await bridge._call_tool("write_remote_file", {}))
    assert result["error"] == "execution_superseded"
    assert lookup.await_count == 2
    execute.assert_awaited_once()


async def test_source_read_needs_no_db(dispatch, monkeypatch):
    lookup, execute = dispatch
    source = AsyncMock(return_value={"source": "ok"})
    monkeypatch.setattr(plan_read_tools, "execute", source)
    assert json.loads(await bridge._call_tool("plan_read_source", {})) == {"source": "ok"}
    db_pool.init_pool.assert_not_awaited()
    lookup.assert_not_awaited()
    execute.assert_not_awaited()
    source.assert_awaited_once()


async def test_plan_lookup_failure_still_blocks_write(dispatch, monkeypatch):
    _, execute = dispatch
    monkeypatch.setenv("AADS_SESSION_ID", str(uuid4()))
    monkeypatch.setattr(db_pool, "get_pool", MagicMock(side_effect=RuntimeError("offline")))
    result = json.loads(await bridge._call_tool("write_remote_file", {}))
    assert result["error"] == "plan_mode_blocked"
    execute.assert_not_awaited()
