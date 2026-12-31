"""관리감독 세션의 도구 실행 경계. 실제 DB, 릴레이, 모델, 작업 제출은 사용하지 않는다."""
from __future__ import annotations

import asyncio
import builtins
import hashlib
import runpy
import sys
import inspect
import json
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import plan_mode_guard, session_role_guard as guard, tool_executor

from tests.unit import test_runner_instruction_worktree_lint as runner_tests

runner_queue = runner_tests.queue

TENANT = "2d701a8c-9596-4757-8588-faa4f7837112"
OHVIS = "8bf0405a-1f22-4ad9-bb09-6e0fce8c6339"
BAEK = "009efbfa-d94b-4f25-b511-5d7052deaae9"
OWNER = "8ad08cc2-620c-4a70-8305-74a8d9b43c4e"
OTHER = "2d701a8c-9596-4757-8588-faa4f7837113"

BLOCKED = (
    "pipeline_runner_submit", "pipeline_runner_submit_batch", "pipeline_runner_approve",
    "pipeline_runner_resubmit", "pipeline_runner_rework", "pipeline_review_adjudicate",
    "pipeline_c_retry", "pipeline_c_start", "pipeline_c_approve", "write_remote_file",
    "patch_remote_file", "git_remote_add", "git_remote_commit", "git_remote_push",
    "git_remote_create_branch", "db_safe_write", "deploy_safe", "run_remote_command",
    "execute_sandbox", "code_sandbox", "pc_execute", "device_command", "device_execute",
    "delegate_to_agent", "delegate_to_research", "spawn_subagent", "spawn_parallel_subagents",
    "run_agent_team", "work_item_change_set_execute", "schedule_task", "skill_execute",
    "query_database", "query_db", "query_project_database", "new_unknown_tool",
    "session_relay_execute", "read_and_run", "google_sheets_update", "search_all_projects", "",
)
ALLOWED = (
    "ask_session", "session_relay_list", "session_relay_cancel", "todo_write",
    "handover_search", "handover_write", "propose_next_steps", "managed_cards_list",
    "managed_card_decide", "work_item_change_set_decide", "report_milestone_done",
    "notify_channel", "send_telegram", "send_alert_message", "health_check",
    "pipeline_runner_status", "read_task_logs", "check_task_status", "web_search",
    "read_remote_file", "list_remote_dir", "git_remote_status", "read_uploaded_file",
    "canonical_document_lookup", "search_chat_history", "semantic_code_search",
    "handover_export", "list_project_databases", "google_sheets_read", "inspect_service", "analyze_changes",
)


@pytest.fixture(autouse=True)
def clean_context(monkeypatch):
    monkeypatch.delenv("SESSION_ROLE_GUARD_MODE", raising=False)
    monkeypatch.delenv("AADS_MCP_CHAT_SESSION_ID", raising=False)
    monkeypatch.delenv("AADS_SESSION_ID", raising=False)
    monkeypatch.delenv("AADS_EXECUTION_ID", raising=False)
    monkeypatch.delenv("AADS_SDK_CHAT_TURN", raising=False)
    monkeypatch.setattr(guard, "_audit_times", OrderedDict())
    redis = SimpleNamespace(set=AsyncMock(return_value=True))
    monkeypatch.setattr("app.services.redis_stream._get_redis", AsyncMock(return_value=redis))
    sid = tool_executor.current_chat_session_id.set("")
    tenant = tool_executor.current_tenant_id.set("")
    turn = tool_executor.current_chat_turn.set(False)
    relay = tool_executor.current_relay_execution_id.set("")
    plan = plan_mode_guard.set_response_mode("")
    try:
        yield redis
    finally:
        plan_mode_guard.reset_response_mode(plan)
        tool_executor.current_relay_execution_id.reset(relay)
        tool_executor.current_chat_turn.reset(turn)
        tool_executor.current_tenant_id.reset(tenant)
        tool_executor.current_chat_session_id.reset(sid)


def bind(sid, tenant=TENANT):
    tool_executor.current_chat_session_id.set(sid)
    tool_executor.current_tenant_id.set(tenant)


@pytest.fixture(params=[OHVIS, BAEK])
def supervisor(request):
    bind(request.param)
    return request.param


def assert_blocked(raw, name):
    result = json.loads(raw)
    assert result["error"] == "session_role_blocked"
    assert result["blocked"] is True
    assert result["tool"] == name
    assert "ask_session" in result["message"] and "대기·실패" in result["message"]


def test_bound_session_resolution_context_explicit_environment_order(monkeypatch):
    monkeypatch.setenv("AADS_MCP_CHAT_SESSION_ID", "environment")
    assert tool_executor._resolve_bound_chat_session_id("explicit") == "explicit"
    tool_executor.current_chat_session_id.set("context")
    assert tool_executor._resolve_bound_chat_session_id("explicit") == "context"
    tool_executor.current_chat_session_id.set("")
    assert tool_executor._resolve_bound_chat_session_id("") == "environment"


async def test_execute_tool_guard_identity_and_patrol_session_order(monkeypatch):
    from app.api import ceo_chat_tools
    from app.services import patrol_guard

    bind(OWNER, TENANT)
    monkeypatch.setenv("AADS_MCP_CHAT_SESSION_ID", OTHER)
    bound = AsyncMock(wraps=guard.bound_identity)
    check = AsyncMock(wraps=guard.check)
    preflight = AsyncMock(return_value="patrol stopped")
    monkeypatch.setattr(guard, "bound_identity", bound)
    monkeypatch.setattr(guard, "check", check)
    monkeypatch.setattr(patrol_guard, "preflight", preflight)

    assert await ceo_chat_tools.execute_tool("run_remote_command", {}, "", " explicit ") == "patrol stopped"
    bound.assert_awaited_with("explicit")
    assert check.await_args.kwargs["identity"].session_id == OWNER
    preflight.assert_awaited_with("run_remote_command", chat_session_id="explicit")
    assert await ceo_chat_tools.execute_tool("run_remote_command", {}, "", "") == "patrol stopped"
    preflight.assert_awaited_with("run_remote_command", chat_session_id=OTHER)

    bind(OHVIS, TENANT)
    preflight.reset_mock()
    result = await ceo_chat_tools.execute_tool("run_remote_command", {}, "", OWNER)
    assert_blocked(result, "run_remote_command")
    assert check.await_args.kwargs["identity"].session_id == OHVIS
    preflight.assert_not_awaited()


def test_sdk_mcp_server_attribute_does_not_cache_execution(monkeypatch):
    from app.services import agent_sdk_service as sdk

    monkeypatch.setattr(sdk, "_SDK_AVAILABLE", True)
    monkeypatch.setattr(sdk, "_build_aads_sdk_tools", lambda identity, **kwargs: identity)
    monkeypatch.setattr(sdk, "create_sdk_mcp_server", lambda name, tools: {"identity": tools}, raising=False)
    service = sdk.AgentSDKService()
    assert service._mcp_server is None
    bind(OWNER, TENANT)
    first = service._get_mcp_server()
    bind(OHVIS, TENANT)
    second = service._get_mcp_server()
    assert first is not second
    assert first["identity"].session_id == OWNER
    assert second["identity"].session_id == OHVIS
    assert service._mcp_server is None


@pytest.mark.parametrize("name", BLOCKED)
async def test_denied_even_if_arguments_claim_another_session(supervisor, name):
    assert_blocked(await guard.check(name, {
        "session_id": OWNER, "tenant_id": OTHER, "role_key": "CEO",
        "approved": True, "direct_execution": True, "scope": "all",
    }), name)


@pytest.mark.parametrize("name", ALLOWED)
async def test_supervision_and_reads_stay_available(supervisor, name):
    from app.services.tool_registry import ToolRegistry

    assert name in ToolRegistry().list_all()
    assert await guard.check(name, {}) is None


@pytest.mark.parametrize("sid,tenant", [
    (OWNER, TENANT), (OTHER, TENANT), ("", ""), ("", TENANT), (OHVIS, ""),
    (BAEK, OTHER), (OHVIS, OTHER), (OHVIS[:8], TENANT),
])
async def test_no_role_or_user_input_based_matching(sid, tenant):
    bind(sid, tenant)
    tools = [{"name": name} for name in BLOCKED]
    if sid == OHVIS and not tenant:
        assert guard.filter_offered_tools(tools) == []
        for name in BLOCKED:
            assert_blocked(await guard.check(name, {"session_id": OWNER, "tenant_id": OTHER}), name)
        return
    assert guard.filter_offered_tools(tools) is tools
    for name in BLOCKED:
        assert await guard.check(name, {"session_id": OHVIS, "tenant_id": TENANT, "role_key": "CEO"}) is None


async def test_only_exact_off_disables_guard(supervisor, monkeypatch):
    name = "pipeline_runner_submit"
    tools = [{"name": name}]
    monkeypatch.setenv("SESSION_ROLE_GUARD_MODE", "off")
    assert await guard.check(name, {}) is None
    assert guard.filter_offered_tools(tools) is tools
    for value in ("enforce", "invalid", "", "OFF"):
        monkeypatch.setenv("SESSION_ROLE_GUARD_MODE", value)
        assert_blocked(await guard.check(name, {}), name)


def test_intersection_with_plan_and_resume(supervisor):
    from app.services import chat_service

    tools = [{"name": "handover_search"}, {"name": "ask_session"},
             {"name": "pipeline_runner_submit"}, {}, SimpleNamespace(name="todo_write")]
    assert guard.filter_offered_tools(tools) == [tools[0], tools[1], tools[4]]
    assert guard.filter_offered_tools(None) is None
    assert plan_mode_guard.filter_offered_tools(guard.filter_offered_tools(tools)) == tools[:1]
    assert guard.filter_offered_tools(plan_mode_guard.filter_offered_tools(tools)) == tools[:1]
    for stream in (chat_service.send_message_stream, chat_service._resume_single_stream):
        assert "_session_role_guard.filter_offered_tools(tools_for_api)" in inspect.getsource(stream)
    retry = inspect.getsource(chat_service.with_background_completion)
    assert "_session_role_guard.filter_offered_tools(" in retry


async def test_recovered_turn_binds_db_tenant_before_model_call(supervisor, monkeypatch):
    from app.services import chat_service as chat

    bind(OWNER, OTHER)
    pool = MagicMock()
    conn = AsyncMock()
    pool.acquire.return_value.__aenter__.return_value = conn
    conn.fetch.return_value = []
    conn.fetchrow.return_value = {"system_prompt": "summary", "tenant_id": TENANT}
    seen = []

    async def stream(*, tools, **kwargs):
        blocked = await tool_executor.ToolExecutor().execute("new_unknown_tool", {})
        seen.append((guard.current_identity(), {t["name"] for t in tools}, blocked))
        yield {"type": "delta", "content": "이전 응답을 복구했습니다."}
        yield {"type": "done", "model": "codex:gpt-6.1-sol"}

    monkeypatch.setattr(chat, "get_pool", lambda: pool)
    monkeypatch.setattr(chat, "_streaming_state", {})
    monkeypatch.setattr(chat, "_active_bg_tasks", {})
    monkeypatch.setattr(chat, "_is_local_active_api_slot", lambda: True)
    monkeypatch.setattr(chat, "_wait_for_resume_slot_cooldown", AsyncMock())
    monkeypatch.setattr(chat, "_load_execution_response_mode", AsyncMock(return_value="quality"))
    monkeypatch.setattr(chat, "_build_resume_vision_blocks", AsyncMock(return_value=([], "")))
    monkeypatch.setattr(chat, "_save_and_update_session", AsyncMock())
    monkeypatch.setattr(chat, "_cross_provider_chat_fallback_chain", lambda model: [model])
    monkeypatch.setattr(chat._mr, "_first_load_failed", True)
    monkeypatch.setattr(chat._mr, "ensure_loaded", AsyncMock())
    monkeypatch.setattr(chat._redis_stream, "reconstruct_from_stream", AsyncMock(return_value=("", False)))
    monkeypatch.setattr(chat._redis_stream, "publish_token", AsyncMock())
    monkeypatch.setattr(chat._redis_stream, "mark_stream_done", AsyncMock())
    monkeypatch.setattr("app.services.intent_router.get_model_for_override", lambda model: model)
    monkeypatch.setattr("app.services.model_selector.call_stream", stream)
    monkeypatch.setattr("app.services.context_builder.build_messages_context", AsyncMock(return_value=([], "summary")))

    await chat._resume_single_stream(supervisor, None, "", "확인", "AADS", requested_model="codex:gpt-6.1-sol")
    assert len(seen) == 1
    identity, names, blocked = seen[0]
    assert identity == (TENANT, supervisor)
    assert "ask_session" in names and "pipeline_runner_submit" not in names
    assert_blocked(blocked, "new_unknown_tool")
    assert guard.current_identity() == (OTHER, OWNER)


async def test_claude_and_legacy_stop_before_side_effects(supervisor, monkeypatch):
    from app.api import ceo_chat_tools
    from app.services import patrol_guard

    preflight = AsyncMock(side_effect=AssertionError("reached downstream gate"))
    monkeypatch.setattr(patrol_guard, "preflight", preflight)
    executor = tool_executor.ToolExecutor()
    for name in ("pipeline_runner_submit", "write_remote_file", "unknown_operation"):
        forged = {"session_id": OWNER, "tenant_id": OTHER}
        assert_blocked(await executor.execute(name, forged), name)
        assert_blocked(await executor._dispatch(name, forged), name)
        assert_blocked(await ceo_chat_tools.execute_tool(name, forged, "", OWNER), name)
    preflight.assert_not_awaited()


async def test_executor_does_not_block_delegation(supervisor, monkeypatch):
    delegated = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(tool_executor.ToolExecutor, "_ask_session", delegated)
    result = await tool_executor.ToolExecutor()._dispatch("ask_session", {"target": OWNER})
    assert result == {"ok": True}
    delegated.assert_awaited_once()


async def test_legacy_delegation_uses_existing_executor_and_respects_plan(supervisor, monkeypatch):
    from app.api.ceo_chat_tools import execute_tool

    execute = AsyncMock(return_value="delegated")
    monkeypatch.setattr(tool_executor.ToolExecutor, "execute", execute)
    args = {"target": OWNER, "question": "확인해 주세요"}
    assert await execute_tool("ask_session", args, "") == "delegated"
    plan_mode_guard.set_response_mode("plan")
    assert json.loads(await execute_tool("ask_session", args, ""))["error"] == "plan_mode_blocked"
    execute.assert_awaited_once_with("ask_session", args)


@pytest.mark.parametrize("tool", ["pipeline_runner_submit", "pipeline_runner_approve", "canonical_document_register"])
@pytest.mark.parametrize("sid", [OHVIS, BAEK])
async def test_approved_card_uses_card_origin_and_permanently_stops(sid, tool, monkeypatch):
    from app.services import approval_card_execution as cards

    bind(OWNER)
    dispatch = AsyncMock()
    monkeypatch.setattr(tool_executor.ToolExecutor, "_dispatch", dispatch)
    card = cards.DirectExecution("card", TENANT, sid, "policy:test", tool, "lease")
    with pytest.raises(cards.ToolResultError, match="ask_session") as exc:
        await cards._dispatch(card, {"session_id": OWNER, "tenant_id": OTHER})
    assert exc.value.permanent
    dispatch.assert_not_awaited()
    assert tool_executor.current_chat_session_id.get() == OWNER
    assert cards.current_direct_execution.get() is None


async def test_approved_runner_card_fails_without_retry_or_receipt(supervisor, monkeypatch):
    from app.services import approval_card_execution as cards

    scope = {
        "approval_execution": {"direct_allowed": True},
        "exec_tool": "pipeline_runner_submit",
        "exec_input": {"project": "AADS", "instruction": "PUSH_ONLY: true\nTITLE: 확인"},
    }
    pool = AsyncMock()
    pool.fetchrow.return_value = {
        "scope_json": json.dumps(scope), "requested_by": supervisor, "active": True,
        "decided_by": "policy:test",
    }
    pool.fetchval.side_effect = [1, None]  # 첫 시도, 영수증 없음
    monkeypatch.setattr(cards, "get_pool", lambda: pool)
    monkeypatch.setattr(cards, "_execution_context", AsyncMock(return_value={}))
    finish = AsyncMock(return_value=True)
    monkeypatch.setattr(cards, "_finish", finish)
    submit = AsyncMock()
    monkeypatch.setattr(tool_executor.ToolExecutor, "_pipeline_runner_submit", submit)
    bind(OWNER)
    result = await cards.execute_approved_card("card", TENANT)
    assert result["status"] == "failed" and "ask_session" in result["reason"]
    assert finish.await_args.args[-1]["status"] == "failed"
    submit.assert_not_awaited()


@pytest.fixture
def server_tenant(monkeypatch):
    pool = MagicMock()
    lookup = AsyncMock(return_value=TENANT)
    pool.acquire.return_value.__aenter__.return_value.fetchval = lookup
    monkeypatch.setattr("app.core.db_pool.get_pool", lambda: pool)
    return lookup


async def test_legacy_server_session_without_contextvar(server_tenant):
    from app.api.ceo_chat_tools import execute_tool

    result = await execute_tool("new_unknown_tool", {"session_id": OWNER, "tenant_id": OTHER}, "", OHVIS)
    assert_blocked(result, "new_unknown_tool")
    assert server_tenant.await_args.args[1] == OHVIS


async def test_mcp_env_is_server_identity(monkeypatch, server_tenant):
    from app.api.ceo_chat_tools import execute_tool
    from app.services import patrol_guard

    monkeypatch.setattr(patrol_guard, "preflight", AsyncMock(return_value="unexpected preflight"))
    monkeypatch.setenv("AADS_MCP_CHAT_SESSION_ID", OHVIS)
    name = "pipeline_runner_submit"
    forged = {"session_id": OWNER, "tenant_id": OTHER}
    assert_blocked(await execute_tool(name, forged, ""), name)
    assert_blocked(await tool_executor.ToolExecutor().execute(name, forged), name)
    server_tenant.return_value = OTHER
    assert await execute_tool(name, forged, "") == "unexpected preflight"
    bind(OWNER)
    assert await execute_tool(name, {"session_id": OHVIS}, "", OHVIS) == "unexpected preflight"


async def test_unmarked_batch_does_not_trust_tool_arguments(monkeypatch):
    submit = AsyncMock(return_value={"status": "queued"})
    monkeypatch.setattr(tool_executor.ToolExecutor, "_pipeline_runner_submit_batch", submit)
    result = await tool_executor.ToolExecutor()._dispatch(
        "pipeline_runner_submit_batch", {"session_id": OHVIS, "tenant_id": TENANT},
    )
    assert result["status"] == "queued"
    submit.assert_awaited_once()


def test_bridge_policy_matches_app():
    from mcp_servers import session_role_guard as bridge_guard
    from mcp_servers import session_role_policy_data as data

    assert bridge_guard._SUPERVISORS == guard._SUPERVISORS
    assert bridge_guard._ALLOWED == guard._ALLOWED
    assert bridge_guard._SUPERVISORS is data._SUPERVISORS is guard._SUPERVISORS
    assert bridge_guard._ALLOWED is data._ALLOWED is guard._ALLOWED


@pytest.mark.parametrize("missing_policy", [False, True])
async def test_bridge_without_api_guard(monkeypatch, server_tenant, missing_policy):
    from mcp_servers import aads_tools_bridge as bridge

    original = builtins.__import__

    def isolated_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name.startswith("app.services") or (missing_policy and name == "mcp_servers"
                                               and "session_role_guard" in (fromlist or ())):
            raise ImportError(name)
        return original(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", isolated_import)
    monkeypatch.setattr(bridge, "_ensure_db", AsyncMock(return_value=True))
    monkeypatch.setattr(bridge, "_session_in_plan_mode", AsyncMock(return_value=False))
    monkeypatch.setattr(bridge, "_RELAY_EXECUTION_ID", "")
    monkeypatch.setattr(bridge, "_get_tool_definitions", lambda: [{"name": "pipeline_runner_submit"}])
    execute = AsyncMock(return_value="ok")
    monkeypatch.setattr(bridge, "_call_tool_unguarded", execute)
    name = "pipeline_runner_submit"
    for sid in (OHVIS, BAEK):
        monkeypatch.setenv("AADS_SESSION_ID", sid)
        assert_blocked(await bridge._call_tool(name, {"session_id": OWNER}), name)
        assert name not in {t.name for t in await bridge.list_tools()}
    if not missing_policy:
        assert await bridge._call_tool("health_check", {}) == "ok"
    monkeypatch.setenv("AADS_SESSION_ID", OWNER)
    assert await bridge._call_tool(name, {"session_id": OHVIS}) == "ok"
    assert name in {t.name for t in await bridge.list_tools()}


@pytest.mark.parametrize("marker", ["relay", "execution", "turn", "binding"])
async def test_missing_session_in_chat_turn(monkeypatch, marker):
    from app.api.ceo_chat_tools import execute_tool
    from contextvars import ContextVar
    from app.services import chat_service, patrol_guard

    monkeypatch.setattr(patrol_guard, "preflight", AsyncMock(return_value="unexpected preflight"))

    if marker == "relay":
        tool_executor.current_relay_execution_id.set("turn-id")
    elif marker == "execution":
        monkeypatch.setenv("AADS_EXECUTION_ID", "turn-id")
    elif marker == "binding":
        tool_executor.current_chat_turn.set(True)
    else:
        monkeypatch.setattr(chat_service, "_current_execution_id", ContextVar("execution", default="turn-id"))
    name = "pipeline_runner_submit"
    forged = {"session_id": OWNER, "tenant_id": OTHER}
    executor = tool_executor.ToolExecutor()
    assert_blocked(await executor.execute(name, forged), name)
    assert_blocked(await executor._dispatch(name, forged), name)
    assert_blocked(await execute_tool(name, forged, ""), name)
    assert await guard.check("health_check", {}) is None
    assert guard.filter_offered_tools([{"name": name}]) == []
    monkeypatch.setenv("SESSION_ROLE_GUARD_MODE", "off")
    assert await guard.check(name, forged) is None


async def test_bridge_missing_session_with_execution(monkeypatch):
    from mcp_servers import aads_tools_bridge as bridge

    monkeypatch.setattr(bridge, "_RELAY_EXECUTION_ID", "turn-id")
    monkeypatch.setattr(bridge, "_ensure_db", AsyncMock(return_value=False))
    monkeypatch.setattr(bridge, "_call_tool_unguarded", AsyncMock(return_value="ok"))
    name = "pipeline_runner_submit"
    assert_blocked(await bridge._call_tool(name, {"session_id": OWNER}), name)


@pytest.mark.parametrize("tenant", [None, "", RuntimeError("db unavailable")])
async def test_unverified_candidate_tenant(tenant, server_tenant, monkeypatch):
    from app.api.ceo_chat_tools import execute_tool
    from app.services import patrol_guard
    from mcp_servers import aads_tools_bridge as bridge

    monkeypatch.setattr(patrol_guard, "preflight", AsyncMock(return_value="unexpected preflight"))
    if isinstance(tenant, Exception):
        server_tenant.side_effect = tenant
    else:
        server_tenant.return_value = tenant
    name = "pipeline_runner_submit"
    forged = {"session_id": OWNER, "tenant_id": OTHER}
    assert_blocked(await execute_tool(name, forged, "", OHVIS), name)
    bind(OHVIS, "")
    assert_blocked(await tool_executor.ToolExecutor().execute(name, forged), name)
    assert guard.filter_offered_tools([{"name": name}]) == []
    monkeypatch.setenv("AADS_SESSION_ID", BAEK)
    monkeypatch.setattr(bridge, "_ensure_db", AsyncMock(return_value=True))
    assert_blocked(await bridge._call_tool(name, forged), name)


@pytest.mark.parametrize("batch,code", [(False, 401), (False, 403), (True, 401), (True, 403)])
@pytest.mark.parametrize("sid", [OHVIS, BAEK, OWNER])
async def test_runner_db_fallback_inserts_only_for_owner(monkeypatch, runner_queue, batch, code, sid):
    import httpx

    bind(sid)
    runner_queue.fetchval.return_value = TENANT
    client = MagicMock()
    client.__aenter__.return_value = client
    client.post = AsyncMock(return_value=SimpleNamespace(status_code=code, text="denied"))
    monkeypatch.setattr(httpx, "AsyncClient", lambda: client)
    executor = tool_executor.ToolExecutor()
    submit = executor._pipeline_runner_submit_batch if batch else executor._pipeline_runner_submit
    job = {"instruction": "검증 보고", "key": "one"}
    payload = {"session_id": OWNER if sid != OWNER else OHVIS, **({"jobs": [job]} if batch else job)}
    result = await submit(payload)
    if sid == OWNER:
        assert client.post.await_args.kwargs["json"]["session_id"] == sid
        assert result["status"] == "queued"
        assert len(runner_tests.inserts(runner_queue)) == 1 and runner_tests.inserts(runner_queue)[0][4] == OWNER
    else:
        assert result["error"] == "session_role_blocked"
        client.post.assert_not_awaited()
        assert runner_tests.inserts(runner_queue) == []
        # HTTP 게이트를 건너뛰고 인증 실패 분기로 직접 들어와도 INSERT를 막는다.
        fallback = (executor._pipeline_runner_submit_batch_db_fallback if batch
                    else executor._pipeline_runner_submit_db_fallback)
        result = await fallback(payload, f"http_{code}")
        assert result["error"] == "session_role_blocked"
        assert runner_tests.inserts(runner_queue) == []


@pytest.mark.parametrize("sid", [OHVIS, BAEK])
async def test_mcp_uses_launching_session_and_verified_tenant(sid, monkeypatch, server_tenant):
    from mcp_servers import aads_tools_bridge as bridge

    bind(OWNER, OTHER)
    monkeypatch.setenv("AADS_SESSION_ID", sid)
    monkeypatch.delenv("AADS_PATROL_DISPATCH_ID", raising=False)
    monkeypatch.delenv("AADS_RESPONSE_MODE", raising=False)
    monkeypatch.delenv("AADS_TOOL_RESIDENT_MODE", raising=False)
    monkeypatch.setattr(bridge, "_ensure_db", AsyncMock(return_value=True))
    monkeypatch.setattr(bridge, "_RELAY_EXECUTION_ID", "")
    monkeypatch.setattr(bridge, "_session_in_plan_mode", AsyncMock(return_value=False))
    execute = AsyncMock(return_value="ok")
    forward = AsyncMock(return_value="forward")
    monkeypatch.setattr(bridge, "_call_tool_unguarded", execute)
    monkeypatch.setattr(bridge, "_call_patrol_owner", forward)
    monkeypatch.setattr(bridge, "_get_tool_definitions", lambda: [
        {"name": "ask_session"}, {"name": "pipeline_runner_submit"}, {"name": "handover_search"},
    ])
    assert "pipeline_runner_submit" not in {t.name for t in await bridge.list_tools()}
    args = {"session_id": OWNER, "tenant_id": OTHER}
    assert_blocked(await bridge._call_tool("pipeline_runner_submit", args), "pipeline_runner_submit")
    assert_blocked(await bridge._call_tool("execute_sandbox", args), "code_sandbox")
    execute.assert_not_awaited()
    assert await bridge._call_tool("ask_session", args) == "ok"
    monkeypatch.setenv("AADS_PATROL_DISPATCH_ID", "patrol")
    assert_blocked(await bridge._call_tool("run_remote_command", args), "run_remote_command")
    forward.assert_not_awaited()
    assert all(call.args[1] == sid for call in server_tenant.await_args_list)
    monkeypatch.delenv("AADS_PATROL_DISPATCH_ID")
    server_tenant.return_value = OTHER
    assert await bridge._call_tool("pipeline_runner_submit", {"tenant_id": TENANT}) == "ok"
    assert tool_executor.current_chat_session_id.get() == OWNER
    assert tool_executor.current_tenant_id.get() == OTHER


async def test_bridge_binds_nested_calls_and_restores_context(monkeypatch, server_tenant):
    from mcp_servers import aads_tools_bridge as bridge

    bind(OWNER, OTHER)
    monkeypatch.setenv("AADS_SESSION_ID", OHVIS)
    monkeypatch.delenv("AADS_PATROL_DISPATCH_ID", raising=False)
    monkeypatch.setattr(bridge, "_ensure_db", AsyncMock(return_value=True))
    monkeypatch.setattr(bridge, "_RELAY_EXECUTION_ID", "")
    monkeypatch.setattr(bridge, "_session_in_plan_mode", AsyncMock(return_value=False))

    async def nested(name, params):
        assert guard.current_identity() == (TENANT, OHVIS)
        return await tool_executor.ToolExecutor().execute("pipeline_runner_submit", params)

    monkeypatch.setattr(bridge, "_call_tool_unguarded", nested)
    assert_blocked(await bridge._call_tool("ask_session", {}), "pipeline_runner_submit")
    assert guard.current_identity() == (OTHER, OWNER)


@pytest.mark.parametrize("sid", [OHVIS, BAEK])
def test_codex_sandbox_is_independent_of_model_and_plan(sid, monkeypatch):
    from scripts import claude_relay_server as relay

    monkeypatch.setattr(relay, "_CODEX_SANDBOX_MODE", "workspace-write")
    mode = relay._codex_sandbox_mode
    assert mode(False, TENANT, sid) == "read-only"
    assert mode(False, "", sid) == "read-only"
    assert mode(False, "", "", chat_turn=True) == "read-only"
    assert mode(False, OTHER, sid) == "workspace-write"
    assert mode(False, TENANT, OWNER) == "workspace-write"
    assert mode(False, "", "") == "workspace-write"
    monkeypatch.setenv("SESSION_ROLE_GUARD_MODE", "off")
    assert mode(False, TENANT, sid) == "workspace-write"
    assert mode(True, TENANT, sid) == "read-only"


async def test_codex_launcher_forces_config_and_cli_read_only(supervisor, monkeypatch):
    from scripts import claude_relay_server as relay
    from tests.unit.test_codex_relay_large_prompt import FakeProcess, setup_relay

    setup_relay(monkeypatch)
    home = MagicMock(return_value="/tmp")
    spawn = AsyncMock(return_value=FakeProcess())
    monkeypatch.setattr(relay, "_build_codex_home", home)
    monkeypatch.setattr(relay, "_CODEX_ADD_DIRS", ("/tmp",))
    monkeypatch.setattr(relay.asyncio, "create_subprocess_exec", spawn)

    async def lines(*args, **kwargs):
        yield json.dumps({"type": "turn.completed", "usage": {}}).encode()

    monkeypatch.setattr(relay, "_iter_ndjson_lines", lines)
    request = AsyncMock()
    request.json.return_value = {
        "model": "gpt-6-astra", "messages_text": "test", "session_id": supervisor,
        "tenant_id": TENANT, "plan_mode": False,
    }
    await relay.handle_codex_stream(request)
    assert home.call_args.kwargs["sandbox_mode"] == "read-only"
    argv = spawn.await_args.args
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert "--add-dir" not in argv
    assert spawn.await_args.kwargs["env"].get("AADS_RESPONSE_MODE") != "plan"


async def test_codex_request_supplies_verified_tenant_and_rejects_old_relay(supervisor, monkeypatch):
    from app.services import model_selector as selector

    monkeypatch.setattr(selector, "_CODEX_MODEL_DISPLAY", {})
    monkeypatch.setattr(selector, "_resolve_codex_project", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(selector, "_codex_account_order_for_project", AsyncMock(return_value=None))
    monkeypatch.setattr(selector, "_load_relay_shared_secret", lambda: "test")
    client = MagicMock()
    client.__aenter__.return_value = client
    health = MagicMock(status_code=200)
    client.get = AsyncMock(return_value=health)
    monkeypatch.setattr(selector.httpx, "AsyncClient", lambda **kwargs: client)
    client.stream.return_value.__aenter__.return_value.status_code = 503
    client.stream.return_value.__aenter__.return_value.aread = AsyncMock(return_value=b"{}")

    async def request():
        return [event async for event in selector._stream_codex_relay_once(
            "gpt-5.5", "", [{"role": "user", "content": "test"}], session_id=supervisor,
        )]

    health.json.return_value = {"plan_mode_supported": True}
    events = await request()
    assert events[0]["before_send"] is True
    client.stream.assert_not_called()
    health.json.return_value["session_role_guard_supported"] = True
    await request()
    body = client.stream.call_args.kwargs["json"]
    assert (body["tenant_id"], body["session_id"]) == (TENANT, supervisor)
    assert not body.get("plan_mode")


async def test_audit_deduplicates_canonical_input_for_sixty_seconds(monkeypatch):
    bind(OHVIS)
    warn = MagicMock()
    monkeypatch.setattr(guard.logger, "warning", warn)
    clock = MagicMock(return_value=100.0)
    monkeypatch.setattr(guard, "monotonic", clock)
    name = "audit_probe"
    params = {"z": "sensitive-input", "a": 1}
    await guard.check(name, params)
    clock.return_value = 159.99
    await guard.check(name, dict(reversed(params.items())))
    warn.assert_called_once()
    logged = str(warn.call_args)
    digest = hashlib.sha256(b'{"a":1,"z":"sensitive-input"}').hexdigest()
    assert all(value in logged for value in (OHVIS, name, "tool_not_allowlisted", digest))
    assert "sensitive-input" not in logged
    await guard.check(name, {"a": 2})
    await guard.check("another_probe", params)
    bind(BAEK)
    await guard.check(name, params)
    assert warn.call_count == 4
    bind(OHVIS)
    clock.return_value = 160.0
    await guard.check(name, params)
    assert warn.call_count == 5


async def test_audit_cross_process_and_redis_failure(supervisor, clean_context, monkeypatch):
    warn = MagicMock()
    monkeypatch.setattr(guard.logger, "warning", warn)
    clean_context.set.side_effect = [True, None, ConnectionError()]
    for _ in range(3):
        guard._audit_times.clear()  # 다른 API 워커 또는 새 브리지
        assert_blocked(await guard.check("new_tool", {"text": "private"}), "new_tool")
    assert clean_context.set.await_count == 3
    calls = clean_context.set.await_args_list
    assert calls[0] == calls[1] == calls[2]
    assert calls[0].kwargs == {"nx": True, "ex": 60}
    assert "private" not in str(calls)
    assert warn.call_count == 2
    assert_blocked(await guard.check("new_tool", {"text": "private"}), "new_tool")
    assert warn.call_count == 2


@pytest.mark.parametrize("tenant,status", [
    (TENANT, guard.LookupStatus.CONFIRMED),
    (OTHER, guard.LookupStatus.OTHER_TENANT),
    (None, guard.LookupStatus.FAILED),
    (RuntimeError("offline"), guard.LookupStatus.FAILED),
])
async def test_lookup_identity_outcomes(server_tenant, tenant, status):
    if isinstance(tenant, Exception):
        server_tenant.side_effect = tenant
    else:
        server_tenant.return_value = tenant
    role = await guard.lookup_identity(OHVIS)
    assert role.status is status and role.session_id == OHVIS
    name = "pipeline_runner_submit"
    result = await guard.check(name, {}, identity=role)
    if status is guard.LookupStatus.OTHER_TENANT:
        assert result is None
    else:
        assert_blocked(result, name)
    if status is guard.LookupStatus.FAILED:
        assert role.tenant_id is None
        assert json.loads(result)["reason_code"] == "unverified_chat_identity"


@pytest.mark.parametrize("value", ["", "  "])
async def test_empty_environment_is_not_a_chat_turn(monkeypatch, value):
    from mcp_servers import aads_tools_bridge as bridge

    for key in ("AADS_SESSION_ID", "AADS_MCP_CHAT_SESSION_ID", "AADS_EXECUTION_ID", "AADS_SDK_CHAT_TURN"):
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(bridge, "_RELAY_EXECUTION_ID", "")
    monkeypatch.setattr(bridge, "_ensure_db", AsyncMock(return_value=True))
    monkeypatch.setattr(bridge, "_session_in_plan_mode", AsyncMock(return_value=False))
    monkeypatch.setattr(bridge, "_call_tool_unguarded", AsyncMock(return_value="ok"))
    assert not guard.in_chat_turn()
    for name in ("schedule_task", "pipeline_runner_submit"):
        assert await guard.check(name, {}) is None
        assert await bridge._call_tool(name, {}) == "ok"
    bind(OWNER)
    assert await guard.check("pipeline_runner_submit", {}) is None
    monkeypatch.setenv("AADS_SESSION_ID", OWNER)
    assert await bridge._call_tool("pipeline_runner_submit", {}) == "ok"


@pytest.mark.parametrize("marker", ["AADS_SDK_CHAT_TURN", "AADS_EXECUTION_ID", "AADS_MCP_CHAT_SESSION_ID"])
async def test_bridge_chat_marker_without_identity(monkeypatch, marker):
    from mcp_servers import aads_tools_bridge as bridge

    monkeypatch.setenv(marker, "1")
    monkeypatch.setattr(bridge, "_RELAY_EXECUTION_ID", "")
    execute = AsyncMock()
    monkeypatch.setattr(bridge, "_call_tool_unguarded", execute)
    name = "pipeline_runner_submit"
    assert_blocked(await bridge._call_tool(name, {"session_id": OWNER}), name)
    execute.assert_not_awaited()


@pytest.mark.parametrize("sid", ["", OWNER])
async def test_sdk_preserves_existing_binding(monkeypatch, sid):
    from app.services import agent_sdk_service as sdk

    monkeypatch.setattr(sdk, "sdk_tool", lambda *_: lambda handler: handler, raising=False)
    seen = []

    async def execute(name, args):
        seen.append(guard.current_identity())
        return "ok"

    handler = sdk._wrap_sdk_tool(SimpleNamespace(execute=execute), "health_check", "", {}, sid)
    bind(OWNER, OTHER)
    await handler({})
    assert seen == [(OTHER, OWNER)]
    assert guard.current_identity() == (OTHER, OWNER)
    assert not tool_executor.current_chat_turn.get()


async def test_sdk_runner_uses_server_session(monkeypatch):
    from app.services import agent_sdk_service as sdk

    monkeypatch.setattr(sdk, "sdk_tool", lambda *_: lambda handler: handler, raising=False)
    execute = AsyncMock(return_value="ok")
    executor = SimpleNamespace(execute=execute)
    name = "pipeline_runner_submit"
    missing = sdk._wrap_sdk_tool(executor, name, "", {}, "")
    owner = sdk._wrap_sdk_tool(executor, name, "", {}, OWNER)
    supervisor = sdk._wrap_sdk_tool(executor, name, "", {}, OHVIS)
    monkeypatch.setattr(sdk, "_active_chat_session_id", OWNER)
    bind(OWNER, OTHER)
    for handler in (missing, supervisor):
        result = await handler({"session_id": OWNER, "tenant_id": OTHER})
        assert_blocked(result["content"][0]["text"], name)
    execute.assert_not_awaited()
    monkeypatch.setattr(sdk, "_active_chat_session_id", OHVIS)
    result = await owner({"session_id": OHVIS})
    assert result["content"][0]["text"] == "ok"
    assert execute.await_args.args[1]["session_id"] == OWNER
    assert guard.current_identity() == (OTHER, OWNER)


async def test_concurrent_sdk_streams_pin_identity_after_owner_finishes(monkeypatch):
    from app.services import agent_sdk_service as sdk

    started = asyncio.Event()
    owner_done = asyncio.Event()
    results = {}
    calls = []
    name = "pipeline_runner_submit"
    build_sdk_tools = sdk._build_aads_sdk_tools

    async def execute(self, tool, args):
        calls.append((guard.current_identity(), args["session_id"]))
        return "ok"

    async def query(prompt, options):
        if prompt == OHVIS:
            started.set()
            await owner_done.wait()
            assert sdk.get_active_chat_session_id() == ""
            assert "Bash" in options.disallowed_tools
            assert options.tools == []
        else:
            assert "Bash" in options.allowed_tools
        # SDK 回调在独立任务中执行，不能依赖发起任务的 ContextVar。
        bind(OWNER, OTHER)
        tools = options.mcp_servers["aads"]
        result = await tools[name]({"session_id": BAEK})
        results[prompt] = result["content"][0]["text"]
        read = await tools["health_check"]({})
        assert read["content"][0]["text"] == "ok"
        yield object()

    def build_tools(identity):
        # 실제 SDK 등록 목록은 그대로 두고 제출 핸들러만 시험용으로 추가한다.
        tools = build_sdk_tools(identity)
        tools.append(sdk._wrap_sdk_tool(tool_executor.ToolExecutor(), name, "", {}, identity=identity))
        return tools

    monkeypatch.setitem(sys.modules, "claude_agent_sdk", SimpleNamespace(query=query))
    monkeypatch.setattr("app.core.auth_provider.is_container_env_token_disabled", AsyncMock(return_value=False))
    monkeypatch.setattr(sdk, "_SDK_AVAILABLE", True)
    monkeypatch.setattr(sdk, "AGENT_SDK_ENABLED", True)
    monkeypatch.setattr(sdk, "_BIDIRECTIONAL_ENABLED", False)
    monkeypatch.setattr(sdk, "_find_claude_child_pids", lambda: [])
    monkeypatch.setattr(sdk, "sdk_tool", lambda *_: lambda handler: handler, raising=False)
    monkeypatch.setattr(sdk, "create_sdk_mcp_server", lambda _, tools: {
        handler.__name__.removeprefix("_sdk_"): handler for handler in tools
    }, raising=False)
    monkeypatch.setattr(sdk, "_build_aads_sdk_tools", build_tools)
    monkeypatch.setattr(sdk, "ClaudeAgentOptions", SimpleNamespace)
    monkeypatch.setattr(sdk, "HookMatcher", SimpleNamespace)
    for key in ("SystemMessage", "AssistantMessage", "ResultMessage"):
        monkeypatch.setattr(sdk, key, SimpleNamespace)
    monkeypatch.setattr(tool_executor.ToolExecutor, "execute", execute)
    service = sdk.AgentSDKService()

    async def stream(sid):
        if sid == OWNER:
            await started.wait()
        bind(sid)
        async for _ in service.execute_stream(prompt=sid, chat_session_id=sid):
            pass
        if sid == OWNER:
            owner_done.set()

    await asyncio.wait_for(asyncio.gather(stream(OHVIS), stream(OWNER)), timeout=5)
    assert_blocked(results[OHVIS], name)
    assert results[OWNER] == "ok"
    assert calls == [((TENANT, OWNER), OWNER), ((TENANT, OWNER), OWNER), ((TENANT, OHVIS), OHVIS)]


@pytest.mark.parametrize("failure", [FileNotFoundError, SyntaxError])
def test_relay_import_survives_policy_load_failure(monkeypatch, failure):
    from scripts import claude_relay_server as relay

    def broken_policy(path):
        assert path.endswith("app/services/session_role_guard.py")
        raise failure("policy unavailable")

    monkeypatch.setattr(runpy, "run_path", broken_policy)
    monkeypatch.delitem(sys.modules, "scripts.claude_relay_server")
    module = runpy.run_module("scripts.claude_relay_server", run_name="isolated_relay")
    mode = module["_codex_sandbox_mode"]
    for sid in (OHVIS, BAEK):
        assert mode(False, TENANT, sid) == "read-only"
        assert mode(False, "", sid) == "read-only"
    assert mode(False, TENANT, OWNER) == module["_CODEX_SANDBOX_MODE"]
    assert relay._codex_sandbox_mode(False, TENANT, OHVIS) == "read-only"


async def test_bridge_logs_tool_name_without_arguments(monkeypatch, caplog):
    from mcp_servers import aads_tools_bridge as bridge

    monkeypatch.setattr(bridge, "_call_tool", AsyncMock(return_value="ok"))
    with caplog.at_level("INFO"):
        await bridge.call_tool("health_check", {"token": "private-test-value"})
    assert "health_check" in caplog.text
    assert "private-test-value" not in caplog.text


@pytest.mark.parametrize("failure", ["none", "policy", "both"])
def test_relay_clean_process_load_order_and_fail_closed(tmp_path, failure):
    import os
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    script = r'''
import builtins, importlib.util, os, runpy, sys
root, failure, target, ordinary = sys.argv[1:]
sys.path[:] = [p for p in sys.path if p and os.path.abspath(p) != root]
original_run_path = runpy.run_path
original_import = builtins.__import__
events = []
def load_policy(path, *args, **kwargs):
    assert sys.path[0] == root
    events.append("policy")
    if failure != "none":
        raise OSError("policy unavailable")
    return original_run_path(path, *args, **kwargs)
def import_module(name, *args, **kwargs):
    if name == "mcp_servers.session_role_policy_data" and failure == "both":
        events.append("data")
        raise OSError("data unavailable")
    return original_import(name, *args, **kwargs)
runpy.run_path = load_policy
builtins.__import__ = import_module
spec = importlib.util.spec_from_file_location("isolated_relay", os.path.join(root, "scripts/claude_relay_server.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert events[0] == "policy"
assert module._role_restricted(None, target, chat_turn=False)
assert module._role_restricted(None, ordinary, chat_turn=False) == (failure == "both")
if failure == "both":
    assert events == ["policy", "data"]
'''
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("SESSION_ROLE_GUARD_MODE", None)
    subprocess.run([sys.executable, "-c", script, str(root), failure, OHVIS, OWNER],
                   cwd=tmp_path, env=env, check=True, capture_output=True, text=True)


@pytest.mark.parametrize("chat_turn", [False, True])
@pytest.mark.parametrize("sid,blocked", [(OHVIS, True), (BAEK, True), (OWNER, False)])
async def test_failed_identity_candidate_independent_of_chat_turn(sid, blocked, chat_turn, monkeypatch):
    identity = guard.Identity(None, sid, guard.LookupStatus.FAILED)
    monkeypatch.setattr(guard, "in_chat_turn", lambda: chat_turn)
    result = await guard.check("run_remote_command", {}, identity=identity)
    if blocked:
        assert_blocked(result, "run_remote_command")
    else:
        assert result is None


@pytest.mark.parametrize("sid", [OWNER, ""])
async def test_sdk_options_without_identity_are_per_execution_and_allow_normal_use(sid, monkeypatch):
    from app.services import agent_sdk_service as sdk

    monkeypatch.setattr(sdk, "_SDK_AVAILABLE", True)
    monkeypatch.setattr(sdk, "sdk_tool", lambda *_: lambda handler: handler, raising=False)
    monkeypatch.setattr(sdk, "create_sdk_mcp_server", lambda _, tools: {
        h.__name__.removeprefix("_sdk_"): h for h in tools
    }, raising=False)
    monkeypatch.setattr(sdk, "ClaudeAgentOptions", SimpleNamespace)
    monkeypatch.setattr(sdk, "HookMatcher", SimpleNamespace)
    execute = AsyncMock(return_value="ok")
    monkeypatch.setattr(tool_executor.ToolExecutor, "execute", execute)
    service = sdk.AgentSDKService()
    bind(sid, TENANT if sid else "")
    first = service._build_options()
    second = service._build_options()
    assert first.mcp_servers["aads"] is not second.mcp_servers["aads"]
    assert "Bash" in first.allowed_tools
    result = await first.mcp_servers["aads"]["run_remote_command"]({})
    assert result["content"][0]["text"] == "ok"
    execute.assert_awaited_once()


async def test_sdk_options_without_identity_restrict_candidate(monkeypatch):
    from app.services import agent_sdk_service as sdk

    monkeypatch.setattr(sdk, "_SDK_AVAILABLE", True)
    monkeypatch.setattr(sdk, "sdk_tool", lambda *_: lambda handler: handler, raising=False)
    monkeypatch.setattr(sdk, "create_sdk_mcp_server", lambda _, tools: {
        h.__name__.removeprefix("_sdk_"): h for h in tools
    }, raising=False)
    monkeypatch.setattr(sdk, "ClaudeAgentOptions", SimpleNamespace)
    monkeypatch.setattr(sdk, "HookMatcher", SimpleNamespace)
    execute = AsyncMock(return_value="ok")
    monkeypatch.setattr(tool_executor.ToolExecutor, "execute", execute)
    bind(OHVIS, "")
    options = sdk.AgentSDKService()._build_options()
    bind(OWNER, TENANT)
    assert "Bash" in options.disallowed_tools
    result = await options.mcp_servers["aads"]["run_remote_command"]({})
    assert_blocked(result["content"][0]["text"], "run_remote_command")
    execute.assert_not_awaited()


@pytest.mark.parametrize("failure,reason", [("init", "db_init_failed"), ("lookup", "session_lookup_failed")])
async def test_bridge_db_failure_reasons_preserve_allowlist(failure, reason, monkeypatch):
    from mcp_servers import aads_tools_bridge as bridge
    from app.core import db_pool

    monkeypatch.setenv("AADS_SESSION_ID", OHVIS)
    monkeypatch.setattr(bridge, "_RELAY_EXECUTION_ID", "")
    monkeypatch.setattr(bridge, "_ensure_db", AsyncMock(return_value=failure != "init"))
    if failure == "lookup":
        monkeypatch.setattr(db_pool, "get_pool", lambda: (_ for _ in ()).throw(RuntimeError("offline")))
    monkeypatch.setattr(bridge, "_session_in_plan_mode", AsyncMock(return_value=False))
    execute = AsyncMock(return_value="ok")
    monkeypatch.setattr(bridge, "_call_tool_unguarded", execute)
    logger = MagicMock()
    monkeypatch.setattr(bridge, "logger", logger)
    assert await bridge._call_tool("health_check", {}) == "ok"
    assert_blocked(await bridge._call_tool("run_remote_command", {}), "run_remote_command")
    assert any("reason=" + reason in call.args[0] for call in logger.warning.call_args_list)
    execute.assert_awaited_once()
