from contextlib import asynccontextmanager
import json
import sys
from types import ModuleType
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.services import goal_signals, goal_work_hierarchy, next_step_proposals, session_auto_approve_policy as policy

TENANT, SESSION, TARGET = map(str, (uuid4(), uuid4(), uuid4()))


@pytest.mark.parametrize(("tool", "inputs"), [
    ("goal_delete", {"goal_id": TARGET}),
    ("goal_update", {"goal_id": TARGET, "status": "deleted"}),
    ("goal_update", {"goal_id": TARGET, "status": "cancelled", "delete": True}),
    ("kis_order", {"goal_id": TARGET}),
    ("send_email", {"goal_id": TARGET}),
    ("send_telegram", {"goal_id": TARGET}),
])
def test_unsafe_cards_do_not_pass_even_with_allow_all(tool, inputs):
    step = next_step_proposals._normalize({"title": "목표 완료 판정", "tool": tool, "tool_input": inputs}, 0)
    card = {"tier": "approve", "risk_level": step["risk"], "gate_source": "next_step", "action_type": "next_step",
            "approval_scope": next_step_proposals._card_policy_metadata(step)}
    assert policy.is_excluded(card, [policy.OPT_IN_V2_MARKER, policy._GOAL_STATE_OPT_IN_MARKER])


def test_only_new_grants_can_opt_in_to_verified_state():
    step = next_step_proposals._normalize({"title": "목표 조정", "tool": "goal_update",
                                           "tool_input": {"goal_id": TARGET, "priority": "P0"}}, 0)
    card = {"tier": "approve", "risk_level": step["risk"], "gate_source": "next_step", "action_type": "next_step",
            "approval_scope": next_step_proposals._card_policy_metadata(step)}
    assert policy.is_excluded(card, [policy.OPT_IN_V2_MARKER])
    assert not policy.is_excluded(card, [policy.OPT_IN_V2_MARKER, policy._GOAL_STATE_OPT_IN_MARKER])


@pytest.mark.asyncio
async def test_daily_cap_stops_before_target_verification(monkeypatch):
    chat = ModuleType("app.services.chat_service")
    chat._is_local_active_api_slot = lambda: True
    monkeypatch.setitem(sys.modules, chat.__name__, chat)
    conn = AsyncMock()
    conn.fetchval.return_value = 20
    check = AsyncMock()
    monkeypatch.setattr(policy, "_verify_goal_state", check)
    assert await policy._prepare_verified_approval(conn, TENANT, SESSION, {}, {}) is None
    assert "interval '24 hours'" in conn.fetchval.await_args.args[0]
    check.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("proofs", [[], [{"id": "own", "work_item_id": TARGET, "independent": False}]])
async def test_completion_requires_task_evidence_and_independent_confirmation(proofs):
    conn = AsyncMock()
    conn.fetch.side_effect = [[{"id": TARGET, "type": "task", "status": "completed"}], proofs, []]
    assert await policy._completion_proof(conn, TENANT, SESSION, TARGET, None, TARGET) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["queued", "running", "awaiting_approval"])
async def test_cancel_requires_terminal_linked_runners(monkeypatch, status):
    conn = AsyncMock()
    conn.fetchval.return_value = "member"
    conn.fetchrow.return_value = {"status": "active", "project": "AADS"}
    monkeypatch.setattr(goal_work_hierarchy, "resolve_actor_scope", AsyncMock(return_value=
                        goal_work_hierarchy.ActorScope(TENANT, SESSION, "lead", "AADS", "project")))
    monkeypatch.setattr(policy, "_verified_linked_jobs", AsyncMock(return_value=[{"job_id": "r", "status": status}]))
    result = await policy._verify_goal_state(conn, TENANT, SESSION, ("goals", TARGET, "status", "cancelled"))
    assert result is None


@pytest.mark.asyncio
@pytest.mark.parametrize("other_count", [goal_signals.P0_CAP - 1, goal_signals.P0_CAP])
async def test_p0_cap(monkeypatch, other_count):
    conn = AsyncMock()
    conn.fetchval.return_value = "member"
    conn.fetchrow.return_value = {"priority": "P1", "status": "active", "project": "AADS"}
    monkeypatch.setattr(goal_work_hierarchy, "resolve_actor_scope", AsyncMock(return_value=
                        goal_work_hierarchy.ActorScope(TENANT, SESSION, "lead", "AADS", "project")))
    monkeypatch.setattr(goal_signals, "active_p0_goals", AsyncMock(return_value=[{"goal_id": "g"}] * other_count))
    result = await policy._verify_goal_state(conn, TENANT, SESSION, ("goals", TARGET, "priority", "P0"))
    assert (result is None) == (other_count >= goal_signals.P0_CAP)


@pytest.mark.asyncio
async def test_failed_execution_excludes_only_category_and_posts_one_inbox_message(monkeypatch):
    @asynccontextmanager
    async def savepoint():
        yield

    conn = AsyncMock()
    conn.transaction = savepoint
    monkeypatch.setattr(policy, "_execute_verified_goal_state", AsyncMock(side_effect=RuntimeError))
    await policy._finish_verified_approval(conn, {"id": TARGET}, TENANT, SESSION, (None, None, None, "ceo-inbox"))
    circuit, notice = [call.args for call in conn.execute.await_args_list]
    assert "array_append" in circuit[0] and circuit[1:] == (TENANT, SESSION, policy.GOAL_STATE_CATEGORY)
    assert "INSERT INTO chat_messages" in notice[0] and notice[1:3] == ("ceo-inbox", TENANT)
    assert notice[-1] == f"goal-state-failed:{TARGET}"
    assert json.loads(conn.fetchrow.await_args.args[-1])["status"] == "failed"
