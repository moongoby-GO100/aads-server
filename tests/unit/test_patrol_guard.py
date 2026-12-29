"""순찰 출처, 실행 직전의 허용 목록, DB 소유권과 슬롯 차감을 함께 검증한다."""
from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID

import asyncpg
import pytest

from app.api import ceo_chat_tools
from app.core import db_pool
from app.services import chat_service
from app.services import patrol_guard as guard
from app.services import session_auto_approve_policy as policy
from app.services import stuck_work_patrol as patrol
from app.services import tool_executor as tools
from app.services.tool_registry import ToolRegistry

pytestmark = [pytest.mark.asyncio, pytest.mark.patrol_real]

TENANT = UUID(int=1)
SESSION = str(UUID(int=10))
OTHER = str(UUID(int=11))
EXEC = str(UUID(int=30))
TARGET = str(UUID(int=40))
JOB = "runner-aaaa1111"
INSTANCE = "inst-a"
DOC = "canonical_document_register"
DOC_ARGS = {"project": "AADS", "document_key": "patrol-note"}
PUSH_ONLY = "PUSH_ONLY: true\nDEPLOY_POLICY: push_only\n문서를 고치고 push 까지만"


def notice(*, act=True, projects=None):
    return "\n".join([
        patrol._bundle_header(1, 0), guard.scope_line(projects or {"AADS"}, act),
        patrol._history_marker("a" * 64, "b" * 64),
    ])


def owned(**overrides):
    return {"tenant_id": TENANT, "project": "AADS", "session_id": SESSION, **overrides}


def grant(**overrides):
    return {
        "enabled": True, "max_count": 20, "used_count": 0,
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
        "excluded_categories": [*policy.DEFAULT_EXCLUSIONS, policy.OPT_IN_V2_MARKER],
        **overrides,
    }


class Conn:
    def __init__(self):
        self.session = {"tenant_id": TENANT, "project_key": "AADS", "disabled": False}
        self.grant = grant()
        self.targets = {}
        self.lookups = []
        self.document = None
        self.instruction = PUSH_ONLY
        self.owner = (EXEC, SESSION, INSTANCE, 1)
        self.alive = True
        self.claimed = None
        self.records = 0
        self.turn = {"session_id": SESSION, "intent": "system_trigger", "content": notice()}
        self.error = None

    def acquire(self, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def fetchrow(self, sql, *args):
        if self.error:
            raise self.error
        if sql in (guard._TURN, guard._SESSION_TURN):
            assert args == (EXEC if sql == guard._TURN else SESSION,)
            return self.turn
        if sql == guard._SESSION_SCOPE:
            return self.session if args == (SESSION,) else None
        if sql == guard._DOCUMENT_TARGET:
            assert args == (TENANT, "AADS", "patrol-note")
            return self.document
        assert sql in guard._TARGETS.values()
        self.lookups.append((sql, args[0]))
        return self.targets.get(args[0])

    async def fetch(self, sql, *args):
        assert sql == policy._RECIPIENT_POLICIES
        assert list(zip(*args)) == [(TENANT, UUID(SESSION))]
        if self.grant is None:
            return []
        return [{"tenant_id": TENANT, "session_id": UUID(SESSION), **self.grant}]

    async def fetchval(self, sql, *args):
        if "SELECT te.response_mode" in sql:
            assert args == (SESSION,)
            return "quality"
        if sql.startswith("SELECT instruction FROM pipeline_jobs"):
            assert args == (JOB, str(TENANT))
            return self.instruction
        assert sql in (guard._CLAIM, guard._BOOKKEEPING_CLAIM, guard._LIVE_OWNER)
        if not self.alive or args[:4] != self.owner or self.owner[3] is None:
            return None
        if sql == guard._LIVE_OWNER:
            return 1
        if sql == guard._CLAIM:
            if self.claimed:
                return None
            self.claimed = args[4]
        else:
            if self.records >= args[4]:
                return None
            self.records += 1
        return EXEC


@pytest.fixture
def conn(monkeypatch):
    db = Conn()
    monkeypatch.setattr(db_pool, "get_pool", lambda: db)
    monkeypatch.setattr(guard, "get_flag", AsyncMock(return_value=True))
    monkeypatch.setattr(chat_service, "_EXECUTION_OWNER_INSTANCE", INSTANCE)
    for key in ("AADS_EXECUTION_ID", "AADS_SESSION_ID", "AADS_MCP_CHAT_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    return db


@contextmanager
def bound(*, content=None, intent="system_trigger", epoch=1, session=SESSION):
    pairs = [(chat_service._current_execution_id, EXEC), (chat_service._current_execution_owner_epoch, epoch),
             (tools.current_chat_session_id, session), (tools.current_tenant_id, str(TENANT))]
    tokens = [(var, var.set(value)) for var, value in pairs]
    token = guard.bind_turn(content or notice(), intent, session)
    try:
        yield
    finally:
        guard.reset_turn(token)
        for var, token in reversed(tokens):
            var.reset(token)


async def decision(tool, args):
    turn = await guard.preflight(tool)
    if isinstance(turn, guard.PatrolTurn):
        turn = await guard.authorize(turn, tool, dict(args))
    return json.loads(turn)["reason_code"] if turn else None


async def test_registry_and_unknown_tools_are_denied_before_dispatch(conn, monkeypatch):
    executor = tools.ToolExecutor()
    monkeypatch.setattr(executor, "_write_remote_file", AsyncMock(side_effect=AssertionError))
    allowed = guard.READ_ONLY_TOOLS | guard.RECORD_TOOLS | guard.CHANGE_TOOLS
    assert isinstance(guard.READ_ONLY_TOOLS, frozenset)
    assert guard.SQL_TOOLS <= guard.READ_ONLY_TOOLS
    assert not guard.READ_ONLY_TOOLS & (guard.RECORD_TOOLS | guard.CHANGE_TOOLS)
    names = set(ToolRegistry().list_all()) | executor._get_dispatch_tool_names()
    names.update({"new_unregistered_tool", "write_remote_file", "propose_next_steps", "pipeline_c_start"})
    with bound():
        for name in names - allowed:
            expected = "patrol_sql_not_readonly" if name in {"query_project_database", "query_acct_database"} else "patrol_tool_not_allowed"
            for result in (await executor._dispatch(name, {}), await ceo_chat_tools.execute_tool(name, {}, "", SESSION)):
                assert json.loads(result)["reason_code"] == expected, name
        assert json.loads(await executor.execute("new_unregistered_tool", {}))["reason_code"] == "patrol_tool_not_allowed"
    executor._write_remote_file.assert_not_awaited()
    assert conn.claimed is None and conn.records == 0


@pytest.mark.parametrize("intent", [None, "casual", "execute"])
async def test_non_patrol_turn_keeps_both_executors(conn, monkeypatch, intent):
    executor = tools.ToolExecutor()
    handler = AsyncMock(return_value="normal")
    monkeypatch.setattr(executor, "_write_remote_file", handler)
    monkeypatch.setattr(ceo_chat_tools, "tool_query_db", handler)
    conn.error = RuntimeError("origin lookup must not run")
    with bound(intent=intent):
        assert await executor._dispatch("write_remote_file", {"file_path": "x"}) == "normal"
        assert await ceo_chat_tools.execute_tool("query_db", {"sql": "SELECT 1"}, "dsn", SESSION) == "normal"
    assert handler.await_count == 2
    guard.get_flag.assert_not_awaited()


async def test_nested_turn_restores_patrol_and_report_mode(conn):
    with bound(content=notice(act=False)):
        assert await decision(DOC, DOC_ARGS) == "patrol_report_only"
        with bound(intent=None):
            assert await decision("write_remote_file", {}) is None
        assert await decision("write_remote_file", {}) == "patrol_tool_not_allowed"
        assert await decision("my_milestones", {}) is None
        assert await decision("todo_write", {"action": "list"}) is None
    assert conn.records == 1 and conn.claimed is None


async def test_legacy_and_invalid_notice_cannot_grant_changes(conn):
    for content in (notice().replace("순찰 범위 v1", "이전 알림"), notice().replace('"mode":"act"', "bad")):
        with bound(content=content):
            assert await decision(DOC, DOC_ARGS) == "patrol_report_only"
    with bound(content=notice(projects={"GO100"})):
        assert await decision(DOC, DOC_ARGS) == "patrol_target_not_owned"
    assert conn.claimed is None


async def test_flag_settings_and_lookup_failure_fail_closed_even_for_reads(conn):
    with bound():
        guard.get_flag.return_value = False
        assert await decision("health_check", {}) == "patrol_flag_off"
        guard.get_flag.return_value = True
        conn.session["disabled"] = True
        assert await decision("health_check", {}) == "patrol_session_off"
        conn.error = RuntimeError("database unavailable")
        assert await decision("health_check", {}) == "patrol_guard_error"


@pytest.mark.parametrize("override", [
    None, {"enabled": False}, {"used_count": 20}, {"expires_at": datetime(2000, 1, 1, tzinfo=UTC)},
    {"excluded_categories": []},
])
async def test_recheck_current_session_policy_before_change(conn, override):
    with bound():
        conn.grant = grant(**override) if override else None
        assert await decision(DOC, DOC_ARGS) == "patrol_policy_inactive"
    assert conn.claimed is None


async def test_change_category_cannot_be_relabelled(conn):
    conn.grant = grant(excluded_categories=[*policy.DEFAULT_EXCLUSIONS, policy.OPT_IN_V2_MARKER, "doc_draft"])
    with bound():
        assert await decision(DOC, DOC_ARGS) == "patrol_category_not_allowed"
        assert await decision("pipeline_runner_submit", {"project": "AADS", "instruction": "배포까지 진행해"}) == "patrol_category_not_allowed"
        assert await decision("pipeline_runner_submit", {"project": "AADS", "instruction": PUSH_ONLY}) is None
    assert conn.claimed == "pipeline_runner_submit"


@pytest.mark.parametrize("field, value", [
    ("GOAL_ID", TARGET), ("MILESTONE_ID", TARGET), ("WORK_ITEM_ID", TARGET), ("REWORK_OF", JOB),
])
async def test_runner_instruction_links_cannot_target_another_project(conn, field, value):
    conn.targets[value] = owned(project="GO100")
    with bound():
        args = {"project": "AADS", "instruction": f"{PUSH_ONLY}\n{field}: {value}"}
        assert await decision("pipeline_runner_submit", args) == "patrol_target_not_owned"
    assert conn.claimed is None


@pytest.mark.parametrize("target", [
    None, owned(project="GO100"), owned(project=None), owned(session_id=OTHER),
    owned(session_id=None), owned(tenant_id=UUID(int=2)),
])
@pytest.mark.parametrize("project_arg", [{}, {"project": "CEO"}, {"project": "AADS"}])
async def test_job_target_always_checked_even_without_project_or_with_ceo(conn, target, project_arg):
    conn.targets[JOB] = target
    with bound():
        args = {"job_id": JOB, "action": "approve", **project_arg}
        assert await decision("pipeline_runner_approve", args) == "patrol_target_not_owned"
    assert (guard._TARGETS["job_id"], JOB) in conn.lookups
    assert conn.claimed is None


async def test_runner_approval_requires_own_push_only_job(conn):
    conn.targets[JOB] = owned()
    args = {"job_id": JOB, "action": "approve"}
    with bound():
        conn.instruction = "병합하고 배포해"
        assert await decision("pipeline_runner_approve", args) == "patrol_category_not_allowed"
        conn.instruction = PUSH_ONLY
        assert await decision("pipeline_runner_approve", {**args, "action": "reject"}) == "patrol_category_not_allowed"
        assert await decision("pipeline_runner_approve", {**args, "project": "CEO"}) == "patrol_target_not_owned"
        assert await decision("pipeline_runner_approve", args) is None


async def test_each_id_in_multi_target_change_is_checked(conn):
    conn.grant["excluded_categories"].append("opt_in:goal_work_registration")
    conn.targets = {JOB: owned(), TARGET: owned(session_id=OTHER)}
    args = {"job_id": JOB, "work_item_id": TARGET}
    with bound():
        assert await decision("work_item_bind_job", args) == "patrol_target_not_owned"
        assert await decision("work_item_bind_job", {"job_id": JOB}) == "patrol_target_not_owned"
        conn.targets[TARGET] = owned()
        assert await decision("work_item_bind_job", args) is None
    assert conn.claimed == "work_item_bind_job"


async def test_job_binding_uses_owned_ids_once_through_ceo_executor(conn, monkeypatch):
    from app.services import goal_work_item_sync

    conn.grant["excluded_categories"].append("opt_in:goal_work_registration")
    conn.targets = {JOB: owned(), TARGET: owned()}
    bind = AsyncMock(return_value={"bound": True})
    monkeypatch.setattr(goal_work_item_sync, "bind_job", bind)
    monkeypatch.setattr(tools, "resolve_bound_tenant_id", AsyncMock(return_value=str(TENANT)))
    monkeypatch.setattr("app.services.tenant_usage_limits.check_tenant_usage_limit", AsyncMock())
    args = {"job_id": JOB, "work_item_id": TARGET}
    with bound():
        assert json.loads(await ceo_chat_tools.execute_tool("work_item_bind_job", args, "", SESSION)) == {"bound": True}
        denied = await ceo_chat_tools.execute_tool("work_item_bind_job", args, "", SESSION)
        assert json.loads(denied)["reason_code"] == "patrol_change_limit"
    bind.assert_awaited_once_with(conn, JOB, TARGET, str(TENANT), SESSION)


async def test_milestone_owner_and_verified_action(conn):
    conn.grant["excluded_categories"].append("opt_in:goal_state_verified")
    args = {"milestone_id": TARGET, "ok": True, "reason": "확인"}
    conn.targets[TARGET] = owned(project="GO100")
    with bound():
        assert await decision("confirm_milestone", args) == "patrol_target_not_owned"
        conn.targets[TARGET] = owned()
        assert await decision("confirm_milestone", {**args, "ok": False}) == "patrol_category_not_allowed"
        assert await decision("confirm_milestone", args) is None
    assert conn.claimed == "confirm_milestone"


async def test_document_owner_and_generation_checked_at_dispatch(conn, monkeypatch):
    executor = tools.ToolExecutor()
    handler = AsyncMock(return_value="registered")
    monkeypatch.setattr(executor, "_canonical_document_register", handler)
    with bound():
        conn.document = owned(session_id=OTHER, generation=7)
        result = await executor._dispatch(DOC, DOC_ARGS)
        assert json.loads(result)["reason_code"] == "patrol_target_not_owned"
        handler.assert_not_awaited()
        conn.document = owned(generation=7)
        assert await executor._dispatch(DOC, DOC_ARGS) == "registered"
    assert handler.await_args.args[0]["expected_generation"] == 7


@pytest.mark.parametrize("metadata", [
    {"policy_broadcast": True}, {"policy_broadcast": "true"}, {"policy_broadcast": False},
    {"policy_targets": []}, {"policy_targets": [OTHER]},
])
async def test_broadcast_keys_always_blocked(conn, metadata):
    with bound():
        assert await decision("handover_write", {"project": "AADS", "metadata": metadata}) == "patrol_policy_broadcast"
    assert conn.records == 0


async def test_denied_records_never_reach_handlers_through_ceo_executor(conn, monkeypatch):
    handler = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(tools.ToolExecutor, "_todo_write", handler)
    monkeypatch.setattr(tools.ToolExecutor, "_handover_write", handler)
    monkeypatch.setattr(tools, "resolve_bound_tenant_id", AsyncMock(return_value=""))
    with bound():
        result = await ceo_chat_tools.execute_tool("todo_write", {"action": "create", "session_id": OTHER}, "", SESSION)
        assert json.loads(result)["reason_code"] == "patrol_target_not_owned"
        result = await ceo_chat_tools.execute_tool("todo_write", {"action": "create"}, "", OTHER)
        assert json.loads(result)["reason_code"] == "patrol_target_not_owned"
        args = {"project": "AADS", "metadata": {"policy_broadcast": True}}
        result = await ceo_chat_tools.execute_tool("handover_write", args, "", SESSION)
        assert json.loads(result)["reason_code"] == "patrol_policy_broadcast"
    handler.assert_not_awaited()
    assert conn.records == 0


@pytest.mark.parametrize("tool, args", [
    ("todo_write", {"action": "create", "session_id": OTHER}),
    ("todo_write", {"action": "complete", "todo_id": TARGET}),
    ("handover_write", {"project": "GO100"}), ("handover_write", {"project": "CEO"}),
    ("handover_write", {}), ("handover_write", {"project": "AADS", "tenant_id": str(UUID(int=2))}),
])
async def test_records_outside_the_session_are_blocked(conn, tool, args):
    conn.targets[TARGET] = owned(session_id=OTHER)
    with bound(content=notice(act=False)):
        assert await decision(tool, args) == "patrol_target_not_owned"
    assert conn.records == 0


async def test_records_are_separate_from_the_one_change(conn):
    with bound():
        assert await decision(DOC, DOC_ARGS) is None
        for _ in range(4):
            assert await decision("todo_write", {"action": "create", "title": "내용"}) is None
        assert await decision("handover_write", {"project": "AADS"}) is None
        assert await decision("todo_write", {"action": "list"}) == "patrol_bookkeeping_limit"
        assert await decision(DOC, DOC_ARGS) == "patrol_change_limit"
    assert conn.records == 5 and conn.claimed == DOC


@pytest.mark.parametrize("epoch, instance, db_epoch, alive", [
    (None, INSTANCE, 1, True), (1, INSTANCE, None, True), (1, "other-instance", 1, True),
    (1, INSTANCE, 2, True), (1, INSTANCE, 1, False), (1, "", 1, True),
])
async def test_missing_or_stale_lease_never_charges_either_slot(conn, epoch, instance, db_epoch, alive):
    conn.owner = (EXEC, SESSION, instance, db_epoch)
    conn.alive = alive
    with bound(epoch=epoch):
        assert await decision(DOC, DOC_ARGS) == "patrol_owner_lost"
        assert await decision("todo_write", {"action": "create"}) == "patrol_owner_lost"
    assert conn.records == 0 and conn.claimed is None
    for sql in (guard._CLAIM, guard._BOOKKEEPING_CLAIM):
        assert "owner_instance = $3" in sql and "owner_epoch = $4" in sql
        assert "IS NULL OR" not in sql


async def test_unbound_relay_cannot_pass_in_an_epoch(conn, monkeypatch):
    monkeypatch.setenv("AADS_EXECUTION_ID", EXEC)
    assert await decision("todo_write", {"action": "create", "owner_epoch": 1}) == "patrol_owner_lost"
    assert await decision(DOC, DOC_ARGS) == "patrol_owner_lost"
    assert await decision("spawn_subagent", {}) == "patrol_tool_not_allowed"
    assert conn.records == 0 and conn.claimed is None


async def test_legacy_session_only_cannot_hide_a_patrol_with_tool_arguments(conn):
    result = await ceo_chat_tools.execute_tool(
        "pipeline_c_start", {"execution_id": OTHER, "session_id": OTHER}, "", SESSION,
    )
    assert json.loads(result)["reason_code"] == "patrol_tool_not_allowed"
    assert conn.claimed is None


async def test_missing_relay_origin_cannot_fall_back_to_normal_dispatch(conn, monkeypatch):
    monkeypatch.setenv("AADS_EXECUTION_ID", EXEC)
    conn.turn = None
    assert await decision("write_remote_file", {}) == "patrol_guard_error"
    conn.error = RuntimeError("database unavailable")
    assert await decision("query_db", {"sql": "SELECT 1"}) == "patrol_guard_error"


@pytest.mark.parametrize("executor_result", ["unknown", "error"])
async def test_bridge_legacy_fallback_does_not_bypass_patrol(conn, monkeypatch, executor_result):
    from mcp_servers import aads_tools_bridge as bridge

    monkeypatch.setenv("AADS_EXECUTION_ID", EXEC)
    monkeypatch.setenv("AADS_SESSION_ID", SESSION)
    monkeypatch.setattr(bridge, "_ensure_db", AsyncMock())
    legacy = AsyncMock(return_value="executed")
    monkeypatch.setattr(ceo_chat_tools, "execute_tool", legacy)
    execute = AsyncMock(return_value={"error": "unknown_tool"})
    if executor_result == "error":
        execute.side_effect = RuntimeError("executor unavailable")
    monkeypatch.setattr(tools.ToolExecutor, "execute", execute)
    result = json.loads(await bridge._call_tool_unguarded("todo_write", {"action": "create"}))
    assert result["reason_code"] == "patrol_guard_error"
    legacy.assert_not_awaited()
    assert conn.records == 0


@pytest.fixture
def bridge_path(conn, monkeypatch):
    from mcp_servers import aads_tools_bridge as bridge

    monkeypatch.setenv("AADS_EXECUTION_ID", EXEC)
    monkeypatch.setenv("AADS_SESSION_ID", SESSION)
    monkeypatch.delenv("AADS_RESPONSE_MODE", raising=False)
    monkeypatch.setattr(bridge, "_ensure_db", AsyncMock())
    monkeypatch.setattr(tools, "resolve_bound_tenant_id", AsyncMock(return_value=str(TENANT)))
    monkeypatch.setattr("app.services.tenant_usage_limits.check_tenant_usage_limit", AsyncMock())
    return bridge


async def test_bridge_unbound_and_forged_owner_are_denied(conn, bridge_path, monkeypatch):
    handler = AsyncMock(return_value="executed")
    monkeypatch.setattr(tools.ToolExecutor, "_todo_write", handler)
    for args in ({"action": "create"}, {"action": "create", "owner_epoch": 1,
                                        "execution_id": EXEC}):
        result = json.loads(await bridge_path._call_tool("todo_write", args))
        assert result["reason_code"] == "patrol_owner_lost"
    result = json.loads(await bridge_path._call_tool("todo_write", {
        "action": "create", "owner_epoch": 1, "execution_id": EXEC, "session_id": OTHER,
    }))
    assert result["reason_code"] == "patrol_target_not_owned"
    handler.assert_not_awaited()
    assert conn.records == 0


async def test_bridge_normal_conversation_reaches_handler(conn, bridge_path, monkeypatch):
    handler = AsyncMock(return_value="normal-ok")
    monkeypatch.setattr(tools.ToolExecutor, "_todo_write", handler)
    with bound(intent="casual"):
        assert await bridge_path._call_tool("todo_write", {"action": "create"}) == "normal-ok"
    handler.assert_awaited_once()
    assert conn.records == 0


async def test_bridge_bound_records_and_concurrent_changes(conn, bridge_path, monkeypatch):
    todo = AsyncMock(return_value="todo-ok")
    handover = AsyncMock(return_value="handover-ok")
    document = AsyncMock(return_value="document-ok")
    monkeypatch.setattr(tools.ToolExecutor, "_todo_write", todo)
    monkeypatch.setattr(tools.ToolExecutor, "_handover_write", handover)
    monkeypatch.setattr(tools.ToolExecutor, "_canonical_document_register", document)
    with bound():
        assert await bridge_path._call_tool("todo_write", {"action": "create"}) == "todo-ok"
        assert await bridge_path._call_tool("handover_write", {"project": "AADS"}) == "handover-ok"
        results = await asyncio.gather(*(bridge_path._call_tool(DOC, DOC_ARGS) for _ in range(2)))
    assert results.count("document-ok") == 1
    assert json.loads(next(r for r in results if r != "document-ok"))["reason_code"] == "patrol_change_limit"
    todo.assert_awaited_once()
    handover.assert_awaited_once()
    document.assert_awaited_once()


@pytest.mark.parametrize("owner_change", ["expired", "reassigned"])
async def test_bridge_stale_owner_is_denied(conn, bridge_path, monkeypatch, owner_change):
    handler = AsyncMock(return_value="executed")
    monkeypatch.setattr(tools.ToolExecutor, "_todo_write", handler)
    with bound():
        if owner_change == "expired":
            conn.alive = False
        else:
            conn.owner = (EXEC, SESSION, "other-instance", 2)
        result = json.loads(await bridge_path._call_tool("todo_write", {"action": "create"}))
    assert result["reason_code"] == "patrol_owner_lost"
    handler.assert_not_awaited()
    assert conn.records == 0


@pytest.mark.parametrize("patrol_turn", [True, False])
async def test_bridge_real_executor_unknown_result_fallback(conn, bridge_path, monkeypatch, patrol_turn):
    handler = AsyncMock(return_value=json.dumps({"error": "unknown_tool"}))
    legacy = AsyncMock(return_value="legacy-ok")
    monkeypatch.setattr(tools.ToolExecutor, "_todo_write", handler)
    monkeypatch.setattr(ceo_chat_tools, "execute_tool", legacy)
    with bound(intent="system_trigger" if patrol_turn else "casual"):
        result = await bridge_path._call_tool("todo_write", {"action": "create"})
    handler.assert_awaited_once()
    if patrol_turn:
        assert json.loads(result)["reason_code"] == "patrol_guard_error"
        legacy.assert_not_awaited()
    else:
        assert result == "legacy-ok"
        legacy.assert_awaited_once()


async def test_ceo_delegation_charges_once_and_cannot_reuse_the_slot(conn, monkeypatch):
    handler = AsyncMock(return_value="registered")
    monkeypatch.setattr(tools.ToolExecutor, "_canonical_document_register", handler)
    monkeypatch.setattr(tools, "resolve_bound_tenant_id", AsyncMock(return_value=""))
    with bound():
        assert await ceo_chat_tools.execute_tool(DOC, DOC_ARGS, "", SESSION) == "registered"
        denied = await ceo_chat_tools.execute_tool(DOC, DOC_ARGS, "", SESSION)
        assert json.loads(denied)["reason_code"] == "patrol_change_limit"
    handler.assert_awaited_once()


async def test_concurrent_change_admits_one_handler(conn, monkeypatch):
    executor = tools.ToolExecutor()
    handler = AsyncMock(return_value="registered")
    monkeypatch.setattr(executor, "_canonical_document_register", handler)
    with bound():
        results = await asyncio.gather(*(executor._dispatch(DOC, DOC_ARGS) for _ in range(2)))
    handler.assert_awaited_once()
    assert results.count("registered") == 1
    denied, = (json.loads(r) for r in results if r != "registered")
    assert denied["reason_code"] == "patrol_change_limit"


class ReadOnlyConn(Conn):
    """asyncpg 대역. 준비·커서 실행에 들어간 시점의 읽기 전용 상태를 기록한다."""

    def __init__(self):
        super().__init__()
        self.readonly = False
        self.active_transaction = False
        self.sql = []

    def is_in_transaction(self):
        return self.active_transaction

    def transaction(self, *, readonly):
        assert readonly is True
        self.readonly = self.active_transaction = True
        return self

    async def fetchval(self, sql, *args):
        assert sql == "SELECT current_setting('transaction_read_only')"
        return "on" if self.readonly else "off"

    async def execute(self, sql, *args):
        assert "statement_timeout" in sql and self.readonly

    async def cursor(self, sql, *, timeout):
        assert self.active_transaction and self.readonly
        self.sql.append(sql)
        return self

    async def fetch(self, limit, *, timeout):
        assert self.readonly and limit <= 100
        if self.sql[-1] == "SELECT aads_pipeline_job_checkpoints_prune()":
            raise asyncpg.ReadOnlySQLTransactionError("cannot execute DELETE in a read-only transaction")
        return [{"value": 1}]


@pytest.mark.parametrize("tool", ["query_database", "query_db"])
async def test_sql_is_read_only_before_preparing_and_no_legacy_fallback(conn, monkeypatch, tool):
    db = ReadOnlyConn()
    monkeypatch.setattr(db_pool, "get_pool", lambda: db)
    legacy = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(ceo_chat_tools, "tool_query_db", legacy)
    monkeypatch.setattr(tools, "_fetch_internal_db_rows_direct", legacy)
    monkeypatch.setattr(tools, "resolve_bound_tenant_id", AsyncMock(return_value=""))
    sql = "SELECT aads_pipeline_job_checkpoints_prune()"
    with bound():
        result = await ceo_chat_tools.execute_tool(tool, {"sql": sql}, "ignored", SESSION)
    assert json.loads(result)["reason_code"] == "patrol_sql_not_readonly"
    assert db.sql == [sql]
    legacy.assert_not_awaited()


async def test_sql_succeeds_in_read_only_transaction_and_rejects_existing_transaction(conn, monkeypatch):
    db = ReadOnlyConn()
    monkeypatch.setattr(db_pool, "get_pool", lambda: db)
    executor = tools.ToolExecutor()
    sql = "WITH data AS (SELECT 1) SELECT * FROM data"
    with bound():
        assert await executor._dispatch("query_database", {"sql": sql}) == [{"value": 1}]
        result = await executor._dispatch("query_db", {"sql": "SELECT 2"})
        assert json.loads(result)["reason_code"] == "patrol_sql_not_readonly"
    assert db.sql == [sql]
