"""중계(MCP 브리지) 경로의 work_item_change_set_execute — 현재 턴 execution_id 로 lease 해석.

실제 ToolExecutor._work_item_change_set_execute 와 실제 execute_change_set 의 lease 검사를 돌리고,
DB 는 chat_turn_executions 조건(세션·상태·만료)을 흉내 내는 fake conn 으로 대신한다.
"""
from __future__ import annotations

import asyncio

import pytest

from app.services import patrol_guard

pytestmark = pytest.mark.patrol_real

TENANT = "00000000-0000-0000-0000-000000000001"
CHANGE_SET = "00000000-0000-0000-0000-000000000020"
TARGET = "00000000-0000-0000-0000-000000000010"
SESSION = "00000000-0000-0000-0000-000000000003"
OTHER_SESSION = "00000000-0000-0000-0000-0000000000f3"
TURN = "00000000-0000-0000-0000-0000000000b1"
OTHER_TURN = "00000000-0000-0000-0000-0000000000b2"
GREEN = "aads-server-green"


def _turn(**kw):
    base = {"id": TURN, "session_id": SESSION, "owner_instance": GREEN, "owner_epoch": 1,
            "status": "running", "lease_ok": True, "intent": None, "content": "일반 대화"}
    base.update(kw)
    return base


class FakeConn:
    def __init__(self, turns):
        self.turns = turns
        self.resolve_calls = 0
        self.current_execution_id = OTHER_TURN
        self.current_execution_lookups = 0
        self.lease_args = None
        self.writes = []

    def transaction(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    @staticmethod
    def _alive(t):
        return t["status"] in ("running", "retrying") and t["lease_ok"]

    async def fetchrow(self, sql, *args):
        if sql in (patrol_guard._TURN, patrol_guard._SESSION_TURN):
            # 출처 조회와 변경안 lease 조회는 별개다.
            execution_id = args[0] if sql == patrol_guard._TURN else self.current_execution_id
            return next((t for t in self.turns if t["id"] == execution_id), None)
        if "FROM chat_sessions WHERE id" in sql:
            return {"tenant_id": TENANT, "user_id": "user-1"}
        if "FROM work_item_change_sets WHERE id" in sql:
            return {"tenant_id": TENANT, "state": "approved"}
        if "FROM work_item_change_sets c JOIN work_items w" in sql:
            return {"id": CHANGE_SET, "tenant_id": TENANT, "project": "AADS", "target_project": "AADS",
                    "state": "approved", "execution_key": f"chat-tool:{CHANGE_SET}", "target_id": TARGET}
        if "FROM chat_turn_executions" in sql:
            self.resolve_calls += 1
            exec_id, session_id = args
            for t in self.turns:
                if t["id"] == exec_id and t["session_id"] == session_id and self._alive(t):
                    return {"id": t["id"], "owner_instance": t["owner_instance"],
                            "owner_epoch": t["owner_epoch"]}
            return None
        raise AssertionError(f"unexpected fetchrow: {sql}")

    async def fetchval(self, sql, *args):
        if "current_execution_id" in sql:
            self.current_execution_lookups += 1
            return self.current_execution_id
        if "FROM chat_turn_executions" in sql:
            self.lease_args = args
            session_id, instance, epoch = args[:3]
            bound_id = args[3] if "id=$4" in sql else None
            return any(
                t["session_id"] == session_id and t["owner_instance"] == instance
                and t["owner_epoch"] == epoch and self._alive(t)
                and (bound_id is None or t["id"] == bound_id)
                for t in self.turns
            )
        raise AssertionError(f"unexpected fetchval: {sql}")

    async def execute(self, sql, *args):
        if sql == "SELECT set_config('lock_timeout','5s',true)":
            return "OK"
        self.writes.append(sql)
        raise AssertionError(f"unexpected execute: {sql}")


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return self.conn


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("GOAL_WORK_HIERARCHY_ENABLED", "true")
    monkeypatch.setenv("GOAL_WORKFLOW_APPROVAL_ENABLED", "true")
    from app.services import goal_work_hierarchy as gwh

    async def fake_actor(conn, *, tenant_id, user_id, actor_session_id, internal_admin=False):
        return gwh.ActorScope(
            tenant_id=tenant_id, session_id=actor_session_id, role_key="", project="AADS",
            workspace_kind="project", user_id=user_id, owner_verified=True,
        )

    monkeypatch.setattr(gwh, "resolve_actor_scope", fake_actor)
    return monkeypatch


def _bridge_run(monkeypatch, conn, execution_id):
    import importlib
    import json
    from app.core import db_pool
    from app.services import tool_executor as te
    from mcp_servers import aads_tools_bridge

    monkeypatch.setattr(db_pool, "get_pool", lambda: FakePool(conn))
    monkeypatch.setenv("AADS_SESSION_ID", SESSION)
    if execution_id is None:
        monkeypatch.delenv("AADS_EXECUTION_ID", raising=False)
    else:
        monkeypatch.setenv("AADS_EXECUTION_ID", execution_id)
    bridge = importlib.reload(aads_tools_bridge)

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(bridge, "_ensure_db", noop)
    monkeypatch.setattr(te, "resolve_bound_tenant_id", noop)
    monkeypatch.setattr(te, "_sideeffect_duplicate", lambda *args: None)
    return json.loads(asyncio.run(bridge._call_tool_unguarded(
        "work_item_change_set_execute",
        {"change_set_id": CHANGE_SET, "execution_id": OTHER_TURN, "owner_epoch": 999},
    )))


@pytest.mark.parametrize("execution_id,turns,ok", [
    (TURN, [_turn()], True),
    (TURN, [_turn(status="completed"), _turn(id=OTHER_TURN)], False),
    (None, [_turn(id=OTHER_TURN)], False),
    (TURN, [_turn(session_id=OTHER_SESSION)], False),
    (TURN, [_turn(lease_ok=False)], False),
    (TURN, [_turn(status="retrying")], True),
])
def test_actual_bridge_lease_binding(env, execution_id, turns, ok):
    conn = FakeConn(turns)
    result = _bridge_run(env, conn, execution_id)
    if ok:
        assert result.get("ok") is True, result
        assert conn.lease_args == (SESSION, GREEN, 1, TURN)
    else:
        assert result.get("error") == "execution_owner_lease_invalid", result
        assert conn.writes == []
    assert conn.current_execution_id == OTHER_TURN
    assert conn.current_execution_lookups == 0
    if execution_id is None:
        assert conn.resolve_calls == 0


@pytest.mark.parametrize("execution_id", [TURN, None])
def test_bridge_patrol_blocks_change_set_before_lease_lookup(env, execution_id):
    content = f"{patrol_guard.NOTICE_PREFIX}1건\n순찰 키 {'a' * 64}"
    conn = FakeConn([_turn(intent="system_trigger", content=content)])
    conn.current_execution_id = TURN
    result = _bridge_run(env, conn, execution_id)
    assert result["reason_code"] == "patrol_tool_not_allowed"
    assert conn.resolve_calls == 0
    assert conn.writes == []


def test_chat_context_path_unchanged(env):
    from app.core import db_pool
    from app.services import chat_service as cs, tool_executor as te
    conn = FakeConn([_turn(owner_instance=cs._EXECUTION_OWNER_INSTANCE, owner_epoch=7)])
    env.setattr(db_pool, "get_pool", lambda: FakePool(conn))
    pairs = [(te.current_chat_session_id, SESSION), (cs._current_execution_id, TURN),
             (cs._current_execution_owner_epoch, 7)]
    tokens = [(var, var.set(value)) for var, value in pairs]
    try:
        result = asyncio.run(te.ToolExecutor()._work_item_change_set_execute({"change_set_id": CHANGE_SET}))
    finally:
        for var, token in reversed(tokens):
            var.reset(token)
    assert result.get("ok") is True, result
    assert conn.resolve_calls == 0
    assert conn.lease_args == (SESSION, cs._EXECUTION_OWNER_INSTANCE, 7, TURN)


def test_relay_environment_and_mcp_candidates(monkeypatch):
    from pathlib import Path
    from scripts import claude_relay_server as relay
    assert relay._turn_env({"AADS_EXECUTION_ID": "stale"}, TURN)["AADS_EXECUTION_ID"] == TURN
    assert relay._turn_env({"AADS_EXECUTION_ID": "stale"}, None)["AADS_EXECUTION_ID"] == ""
    for cfg in (relay._build_docker_bridge_cfg(SESSION), relay._build_python_bridge_cfg(SESSION),
                {"command": "docker", "args": ["exec", "-i", "-e", "AADS_EXECUTION_ID=stale", "server", "python"]}):
        out = relay._inject_execution_into_cfg(cfg, TURN)
        assert out["env"]["AADS_EXECUTION_ID"] == TURN
        if out["command"] == "docker":
            assert "AADS_EXECUTION_ID=" + TURN in out["args"]
            assert "AADS_EXECUTION_ID=stale" not in out["args"]
    root = Path(__file__).resolve().parents[2]
    assert '-e "AADS_EXECUTION_ID=${AADS_EXECUTION_ID:-}"' in (root / "scripts/mcp-active-bridge.sh").read_text()
    assert '-e "AADS_EXECUTION_ID=${AADS_EXECUTION_ID:-}"' in (root / "scripts/claude-docker-wrapper.sh").read_text()

@pytest.mark.asyncio
@pytest.mark.parametrize("execution_id", [TURN, None])
async def test_claude_launch_receives_request_execution_id(monkeypatch, execution_id):
    import json
    from unittest.mock import AsyncMock, Mock
    from scripts import claude_relay_server as relay

    proc = Mock(pid=123, returncode=0, stderr=None)
    proc.stdin.drain = AsyncMock()
    launch = AsyncMock(return_value=proc)
    monkeypatch.setattr(relay.asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(relay, "_DIRECT_OAUTH_ENABLED", False)
    monkeypatch.setattr(relay, "_semaphore", asyncio.Semaphore(15))
    monkeypatch.setattr(relay, "_session_map", {})
    monkeypatch.setattr(relay, "_resume_failures", {})
    monkeypatch.setattr(relay, "_resolve_cli_command", lambda *_: {"mode": "test"})
    monkeypatch.setattr(relay, "_preflight_cli_command", lambda *_: {"ok": True})
    monkeypatch.setattr(relay, "_load_mcp_template", lambda *_: {"mcpServers": {}})
    monkeypatch.setattr(relay, "_resolve_aads_tools_cfg", AsyncMock(return_value=({"command": "fake"}, {}, [])))
    config = {}
    def save_config(*args, **kwargs):
        config.update(kwargs["template"])
        return None
    monkeypatch.setattr(relay, "_build_mcp_config", save_config)
    monkeypatch.setattr(relay, "_claude_argv_for_slot", lambda *a: ["fake-claude"])
    monkeypatch.setattr(relay, "_build_claude_env", lambda *a: {"AADS_EXECUTION_ID": "stale"})
    monkeypatch.setattr(relay, "_stream_prepare", AsyncMock())
    monkeypatch.setattr(relay, "_stream_write", AsyncMock())
    monkeypatch.setattr(relay, "_stream_write_eof", AsyncMock())
    monkeypatch.setattr(relay, "_save_session_map", lambda: None)

    async def lines(*args, **kwargs):
        yield json.dumps({"type": "result", "session_id": "fake-cli"}).encode()
    monkeypatch.setattr(relay, "_iter_ndjson_lines", lines)
    request = AsyncMock()
    request.json.return_value = {"model": "claude-opus-5-5", "messages_text": "test",
                                 "session_id": SESSION, "execution_id": execution_id}
    await relay.handle_stream(request)
    assert launch.call_args.kwargs["env"]["AADS_EXECUTION_ID"] == (execution_id or "")
    assert config["mcpServers"]["aads-tools"]["env"]["AADS_EXECUTION_ID"] == (execution_id or "")

@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["claude", "codex", "antigravity"])
async def test_api_relays_send_turn_context(monkeypatch, kind):
    from app.core import antigravity_account
    from app.services import chat_service, model_selector as selector
    from unittest.mock import AsyncMock

    captured = {}
    class Response:
        status_code = 200
        def json(self):
            return {"claude_model_contract": {"version": selector.CONTRACT_VERSION}, "plan_mode_supported": True}
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def aiter_lines(self):
            if False:
                yield ""

    class Client:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def get(self, *args, **kwargs): return Response()
        def stream(self, method, url, **kwargs):
            captured.update(url=url, body=kwargs["json"])
            return Response()

    monkeypatch.setattr(selector.httpx, "AsyncClient", Client)
    monkeypatch.setattr(selector, "_CODEX_MODEL_DISPLAY", {})
    monkeypatch.setattr(selector, "_ANTIGRAVITY_MODEL_DISPLAY", {})
    monkeypatch.setattr(selector, "_load_relay_shared_secret", lambda: "test")
    monkeypatch.setattr(selector, "_resolve_codex_project", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(selector, "_codex_account_order_for_project", AsyncMock(return_value=[]))
    monkeypatch.setattr(antigravity_account, "antigravity_enabled", AsyncMock(return_value=True))
    token = chat_service._current_execution_id.set(TURN)
    try:
        messages = [{"role": "user", "content": "hello"}]
        if kind == "claude":
            stream = selector._stream_cli_relay_once("claude-opus-5-5", "", messages, session_id=SESSION, activation_probe=True)
        elif kind == "codex":
            stream = selector._stream_codex_relay_once("gpt-5.5", "", messages, session_id=SESSION)
        else:
            stream = selector._stream_antigravity_relay_once("antigravity", "", messages, session_id=SESSION)
        async for _ in stream:
            pass
    finally:
        chat_service._current_execution_id.reset(token)
    assert captured["body"]["execution_id"] == TURN
    assert captured["body"]["session_id"] == SESSION
