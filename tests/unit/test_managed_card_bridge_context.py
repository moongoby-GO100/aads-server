"""The MCP bridge binds managed cards to the server-launched chat session."""
import json
from unittest.mock import AsyncMock

import pytest

from app.api import project_docs
from app.core import db_pool
from app.services import direction_guard, live_trading_guard, tenant_usage_limits
from app.services import tool_executor as te
from mcp_servers import aads_tools_bridge as bridge
from tests.unit.test_approval_card_manager import ManagerDB, REASON
from tests.unit.test_session_auto_approve_policy import OTHER_SESSION, OTHER_TENANT, SESSION, TENANT


@pytest.fixture
def setup_bridge(monkeypatch):
    db = ManagerDB()
    monkeypatch.setenv("AADS_SESSION_ID", SESSION)
    monkeypatch.setattr(bridge, "_ensure_db", AsyncMock())
    monkeypatch.setattr(db_pool, "get_pool", lambda: db)
    monkeypatch.setattr(tenant_usage_limits, "get_pool", lambda: db)
    monkeypatch.setattr(tenant_usage_limits, "check_tenant_usage_limit", AsyncMock())
    monkeypatch.setattr(live_trading_guard, "check", AsyncMock(return_value=None))
    monkeypatch.setattr(direction_guard, "check", AsyncMock(return_value=None))
    monkeypatch.setattr(project_docs, "_notify_chat_of_approval_decision", AsyncMock(return_value={"status": "recorded"}))
    return db


@pytest.mark.parametrize("name", ["managed_cards_list", "managed_card_decide"])
async def test_bridge_managed_card_success(name, setup_bridge):
    db = setup_bridge
    params = {} if name == "managed_cards_list" else {
        "card_id": db.card_id, "decision": "rejected", "reason": REASON,
    }
    token = te.current_tenant_id.set(OTHER_TENANT)
    try:
        result = json.loads(await bridge._call_tool_unguarded(name, params))
        if name == "managed_cards_list":
            assert result["decidable"][0]["id"] == db.card_id
        else:
            assert result["status"] == "rejected"
            assert db.state(db.card_id)["decision"] == "rejected"
        assert te.current_tenant_id.get() == OTHER_TENANT
    finally:
        te.current_tenant_id.reset(token)


@pytest.mark.parametrize("name", ["managed_cards_list", "managed_card_decide"])
@pytest.mark.parametrize("extra,error", [
    ({"session_id": OTHER_SESSION}, "managed_card_session_mismatch"),
    ({"tenant_id": OTHER_TENANT}, "unexpected_input"),
])
async def test_spoofed_input_rejected(name, extra, error, setup_bridge):
    params = {} if name == "managed_cards_list" else {
        "card_id": setup_bridge.card_id, "decision": "rejected", "reason": REASON,
    }
    token = te.current_tenant_id.set(OTHER_TENANT)
    try:
        result = json.loads(await bridge._call_tool_unguarded(name, {**params, **extra}))
        assert result["error"] == error
        assert te.current_tenant_id.get() == OTHER_TENANT
        assert setup_bridge.state(setup_bridge.card_id)["decision"] == "pending"
    finally:
        te.current_tenant_id.reset(token)


@pytest.mark.parametrize("name", ["managed_cards_list", "managed_card_decide"])
@pytest.mark.parametrize("case", ["missing", "invalid", "unknown", "lookup_error"])
async def test_missing_or_failed_session_lookup_fails_closed(name, case, setup_bridge, monkeypatch):
    if case == "missing":
        monkeypatch.delenv("AADS_SESSION_ID")
    elif case == "invalid":
        monkeypatch.setenv("AADS_SESSION_ID", "invalid")
    elif case == "unknown":
        monkeypatch.setenv("AADS_SESSION_ID", "00000000-0000-0000-0000-000000000099")
    else:
        monkeypatch.setattr(tenant_usage_limits, "resolve_tenant_id_for_session", AsyncMock(side_effect=RuntimeError()))
    params = {"session_id": SESSION, "tenant_id": TENANT}
    if name == "managed_card_decide":
        params.update(card_id=setup_bridge.card_id, decision="rejected", reason=REASON)
    token = te.current_tenant_id.set(TENANT)
    try:
        result = json.loads(await bridge._call_tool_unguarded(name, params))
        assert result["error"] == "managed_card_context_required"
        assert te.current_tenant_id.get() == TENANT
        assert setup_bridge.state(setup_bridge.card_id)["decision"] == "pending"
    finally:
        te.current_tenant_id.reset(token)


@pytest.mark.parametrize("name", ["managed_cards_list", "managed_card_decide"])
@pytest.mark.parametrize("outcome", ["exception", "unknown_tool"])
async def test_executor_failure_never_uses_legacy(name, outcome, setup_bridge, monkeypatch):
    from app.api import ceo_chat_tools

    legacy = AsyncMock()
    monkeypatch.setattr(ceo_chat_tools, "execute_tool", legacy)
    execute = AsyncMock(side_effect=RuntimeError("failure")) if outcome == "exception" else AsyncMock(return_value='{"error":"unknown_tool"}')
    monkeypatch.setattr(te.ToolExecutor, "execute", execute)
    token = te.current_tenant_id.set(OTHER_TENANT)
    try:
        result = json.loads(await bridge._call_tool_unguarded(name, {}))
        assert result["error"] == "managed_card_executor_unavailable"
        legacy.assert_not_awaited()
        assert te.current_tenant_id.get() == OTHER_TENANT
    finally:
        te.current_tenant_id.reset(token)


async def test_other_tool_does_not_bind_tenant(setup_bridge, monkeypatch):
    seen = []

    async def execute(self, name, params):
        seen.append(te.current_tenant_id.get())
        return '{"ok": true}'

    lookup = AsyncMock()
    monkeypatch.setattr(tenant_usage_limits, "resolve_tenant_id_for_session", lookup)
    monkeypatch.setattr(te.ToolExecutor, "execute", execute)
    token = te.current_tenant_id.set(OTHER_TENANT)
    try:
        assert json.loads(await bridge._call_tool_unguarded("unrelated_tool", {}))["ok"]
        assert seen == [OTHER_TENANT]
        assert te.current_tenant_id.get() == OTHER_TENANT
        lookup.assert_not_awaited()
    finally:
        te.current_tenant_id.reset(token)
