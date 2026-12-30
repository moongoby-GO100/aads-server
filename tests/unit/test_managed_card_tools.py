"""Managed-card tools use only the server's chat context and service authority."""
import json
from unittest.mock import AsyncMock

import pytest

from app.api import project_docs
from app.core import db_pool
from app.services import approval_card_manager as manager
from app.services import plan_mode_guard, subagent_service
from app.services import tool_executor as te
from app.services.tool_registry import _DEFER_LOADING, _GROUPS, ToolRegistry
from tests.unit.test_approval_card_manager import PROJECT, REASON, ManagerDB
from tests.unit.test_session_auto_approve_policy import OTHER_SESSION, SESSION, TENANT


@pytest.fixture
def context():
    tokens = [(te.current_chat_session_id, te.current_chat_session_id.set(SESSION)),
              (te.current_tenant_id, te.current_tenant_id.set(TENANT))]
    yield
    for var, token in reversed(tokens):
        var.reset(token)


@pytest.fixture
def db(monkeypatch):
    db = ManagerDB()
    monkeypatch.setattr(db_pool, "get_pool", lambda: db)
    monkeypatch.setattr(project_docs, "_notify_chat_of_approval_decision", AsyncMock(return_value={"status": "recorded"}))
    return db


async def test_list_and_decision_forward_context_and_service_results(context, db, monkeypatch):
    executor = te.ToolExecutor()
    blocked_id = db.card(session=OTHER_SESSION, action="deploy_safe", scope=PROJECT)
    original_list = manager.list_managed_cards
    original_decide = manager.decide_managed_card
    list_call = AsyncMock(side_effect=original_list)
    decide_call = AsyncMock(side_effect=original_decide)
    monkeypatch.setattr(manager, "list_managed_cards", list_call)
    monkeypatch.setattr(manager, "decide_managed_card", decide_call)
    cards = await executor._dispatch("managed_cards_list", {})
    assert [card["id"] for card in cards["decidable"]] == [db.card_id]
    assert [(card["id"], card["reason"]) for card in cards["needs_ceo"]] == [
        (blocked_id, "production_deploy")
    ]
    result = await executor._dispatch("managed_card_decide", {
        "card_id": db.card_id, "decision": "rejected", "reason": REASON,
    })
    assert result["status"] == "rejected"
    assert list_call.await_args.args == (db, TENANT, SESSION)
    assert decide_call.await_args.args == (db, TENANT, SESSION, db.card_id, "rejected", REASON)


async def test_execute_uses_context_after_generic_binding(context, db, monkeypatch):
    from app.services import direction_guard, live_trading_guard, tenant_usage_limits

    monkeypatch.setattr(live_trading_guard, "check", AsyncMock(return_value=None))
    monkeypatch.setattr(direction_guard, "check", AsyncMock(return_value=None))
    monkeypatch.setattr(tenant_usage_limits, "check_tenant_usage_limit", AsyncMock())
    result = json.loads(await te.ToolExecutor().execute("managed_cards_list", {}))
    assert result["decidable"][0]["id"] == db.card_id


@pytest.mark.parametrize("name,inp", [("managed_cards_list", {}),
    ("managed_card_decide", {"card_id": "x", "decision": "approved", "reason": REASON})])
async def test_no_context_or_spoofed_context_is_rejected(name, inp, monkeypatch):
    monkeypatch.setattr(db_pool, "get_pool", lambda: pytest.fail("must not access DB"))
    executor = te.ToolExecutor()
    assert (await executor._dispatch(name, inp))["error"] == "managed_card_context_required"
    result = json.loads(await executor.execute(name, {**inp, "session_id": SESSION, "tenant_id": TENANT}))
    assert result["error"] == "managed_card_context_required"


@pytest.mark.parametrize("name,inp", [("managed_cards_list", {}),
    ("managed_card_decide", {"card_id": "x", "decision": "approved", "reason": REASON})])
async def test_other_session_is_rejected_before_gates(context, name, inp, monkeypatch):
    monkeypatch.setattr(db_pool, "get_pool", lambda: pytest.fail("must not access DB"))
    result = json.loads(await te.ToolExecutor().execute(name, {**inp, "session_id": OTHER_SESSION}))
    assert result["error"] == "managed_card_session_mismatch"
    assert (await te.ToolExecutor()._dispatch(name, {**inp, "session_id": OTHER_SESSION}))["blocked"]


async def test_subagent_cannot_call_even_with_inherited_context(context, monkeypatch):
    monkeypatch.setattr(db_pool, "get_pool", lambda: pytest.fail("must not access DB"))
    for name in ("managed_cards_list", "managed_card_decide"):
        assert "서브에이전트 허용 목록에 없음" in await subagent_service._execute_tool(name, {})


async def test_go100_and_disabled_policy_denials_are_forwarded(context, db):
    executor = te.ToolExecutor()
    db.db.execute("UPDATE chat_workspaces SET project_key='GO100' WHERE id='requester'")
    db.db.execute("UPDATE agent_permission_requests SET approval_scope=? WHERE id=?",
                  (json.dumps({**PROJECT, "project": "GO100"}), db.card_id))
    inp = {"card_id": db.card_id, "decision": "approved", "reason": REASON}
    assert await executor._dispatch("managed_card_decide", inp) == {"status": "needs_ceo", "reason": "protected_project"}
    db.db.execute("UPDATE session_auto_approve_policies SET enabled=0")
    assert await executor._dispatch("managed_card_decide", inp) == {
        "status": "needs_ceo", "reason": "approval_card_policy_disabled_or_expired"}
    listing = await executor._dispatch("managed_cards_list", {})
    assert listing["error"] == "approval_card_policy_disabled_or_expired"
    assert db.state(db.card_id)["decision"] == "pending"


def test_registry_dispatch_and_restricted_agents():
    registry = ToolRegistry()
    dispatch = te.ToolExecutor()._get_dispatch_tool_names()
    for name in ("managed_cards_list", "managed_card_decide"):
        assert name in registry.get_all_tools() and name in dispatch
        assert name in _GROUPS["action"] and _DEFER_LOADING[name]
        assert name not in subagent_service._SUBAGENT_TOOLS
        assert plan_mode_guard.classify(name, {}) == (False, "tool_not_allowlisted")
    schema = registry.get_tool("managed_card_decide")["input_schema"]
    assert set(schema["properties"]) == {"card_id", "decision", "reason"}
    assert schema["additionalProperties"] is False
