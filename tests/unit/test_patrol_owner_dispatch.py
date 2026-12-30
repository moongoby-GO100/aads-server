"""End-to-end tests for per-dispatch patrol owner tool execution across 3 providers."""
from __future__ import annotations

import asyncio
import contextvars
import json
import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx
import pytest

from app.core import antigravity_account, db_pool
from app.services import (
    chat_service,
    model_roles,
    model_selector,
    patrol_model_routing,
    patrol_owner_dispatch,
    subscription_quota,
    tenant_usage_limits,
    tool_executor,
)
from app.services import (
    patrol_guard as guard,
)
from mcp_servers import aads_tools_bridge as bridge
from scripts import claude_relay_server as relay
from tests.unit.test_patrol_guard import INSTANCE, TENANT, bound
from tests.unit.test_patrol_guard import Conn as GuardConn

SESSION = str(UUID(int=10))
OTHER_SESSION = str(UUID(int=11))
OTHER_TENANT = str(UUID(int=2))
EXECUTION = str(UUID(int=30))
OTHER_EXECUTION = str(UUID(int=31))
RELAY_SECRET = "test-patrol-relay-secret-value"


class Conn(GuardConn):
    @asynccontextmanager
    async def transaction(self):
        try:
            yield
        except asyncio.CancelledError:
            self.transaction_cancelled = True
            raise

    async def fetchval(self, sql, *args):
        if sql == guard._REMAINING_LEASE:
            if await super().fetchval(guard._LIVE_OWNER, *args):
                return 30.0
            return None
        return await super().fetchval(sql, *args)


class _QueueStreamResponse(httpx.AsyncByteStream):
    """In-memory StreamResponse backing an async httpx byte stream."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def write(self, data: bytes) -> None:
        await self._queue.put(data)

    async def close(self) -> None:
        await self._queue.put(None)

    async def __aiter__(self):
        while True:
            chunk = await self._queue.get()
            if chunk is None:
                break
            yield chunk

    async def aclose(self) -> None:
        await self.close()


class _FakeRequest:
    def __init__(self, body: dict, headers: dict[str, str], path: str) -> None:
        self.transport = Mock()
        self.transport.is_closing.return_value = False
        self._body = body
        self.headers = httpx.Headers(headers)
        self.path = path

    async def json(self):
        return self._body


async def _call_relay_handler(path: str, body: dict, headers: dict[str, str]):
    req = _FakeRequest(body, headers, path)
    handler = {
        "/patrol-tool-call": relay.handle_patrol_tool_call,
        "/patrol-tool-claim": relay.handle_patrol_tool_claim,
        "/patrol-tool-result": relay.handle_patrol_tool_result,
    }[path]
    resp = await relay.relay_secret_middleware(req, handler)
    return resp.status, json.loads(resp.text)


def _setup_api_and_relay(monkeypatch, db: Conn):
    monkeypatch.setattr(db_pool, "get_pool", lambda: db)
    monkeypatch.setattr(guard, "get_flag", AsyncMock(return_value=True))
    monkeypatch.setattr(chat_service, "_EXECUTION_OWNER_INSTANCE", INSTANCE)
    monkeypatch.setattr(tool_executor, "resolve_bound_tenant_id", AsyncMock(return_value=str(TENANT)))
    monkeypatch.setattr(tenant_usage_limits, "check_tenant_usage_limit", AsyncMock())
    monkeypatch.setattr(model_roles, "_snapshot", {})
    monkeypatch.setattr(model_roles, "_snapshot_expires", float("inf"))
    monkeypatch.setattr(model_selector, "_resolve_codex_project", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(model_selector, "_codex_account_order_for_project", AsyncMock(return_value=["account1"]))
    monkeypatch.setattr(model_selector, "_load_relay_shared_secret", lambda: RELAY_SECRET)
    monkeypatch.setattr(antigravity_account, "antigravity_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(relay, "_load_relay_secret", lambda: RELAY_SECRET)
    monkeypatch.setattr(bridge, "_load_relay_shared_secret", lambda: RELAY_SECRET)
    monkeypatch.setattr(bridge, "_patrol_relay_url", lambda: "http://relay.local")
    monkeypatch.setattr(bridge, "_ensure_db", AsyncMock())
    monkeypatch.setattr(bridge, "_session_in_plan_mode", AsyncMock(return_value=False))
    monkeypatch.setenv("CLAUDE_RELAY_URL", "http://relay.local")


@pytest.mark.patrol_real
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,model,ref,path,done_event",
    [
        ("anthropic", "claude-test-1", "anthropic:slot1", "/stream", {"type": "result", "result": "ok"}),
        ("codex", "gpt-5", "codex:account1", "/codex-stream", {"type": "result", "result": "ok"}),
        ("antigravity", "gemini-3-pro", "antigravity", "/antigravity-stream", {"type": "result", "result": "ok"}),
    ],
)
async def test_three_providers_end_to_end_owner_dispatch(
    monkeypatch, provider, model, ref, path, done_event,
):
    db = Conn()
    _setup_api_and_relay(monkeypatch, db)
    monkeypatch.setattr(model_selector, "resolve_executable_claude_model", AsyncMock(return_value=model))
    todo = AsyncMock(return_value="ok-todo")
    handover = AsyncMock(return_value="ok-handover")
    document = AsyncMock(return_value="ok-doc")
    monkeypatch.setattr(tool_executor.ToolExecutor, "_todo_write", todo)
    monkeypatch.setattr(tool_executor.ToolExecutor, "_handover_write", handover)
    monkeypatch.setattr(tool_executor.ToolExecutor, "_canonical_document_register", document)

    observed_bridge_results: dict[str, object] = {}
    captured_posts: list[tuple[str, dict]] = []
    driver_tasks: list[asyncio.Task] = []

    async def _run_isolated_mcp(dispatch_id: str, session_id: str, execution_id: str, stream_resp: _QueueStreamResponse):
        # Simulate a separate MCP bridge process with an empty ContextVar context.
        monkeypatch.setenv("AADS_SESSION_ID", session_id)
        monkeypatch.setenv("AADS_EXECUTION_ID", execution_id)
        monkeypatch.setenv("AADS_PATROL_DISPATCH_ID", dispatch_id)
        try:
            assert chat_service._current_execution_owner_epoch.get() is None
            assert guard._current.get() is guard._LOOKUP
            observed_bridge_results["todo"] = await bridge._call_tool(
                "todo_write", {"action": "create", "title": "patrol-todo", "owner_epoch": 99},
            )
            observed_bridge_results["handover"] = await bridge._call_tool(
                "handover_write", {"project": "AADS", "content": "patrol-handover"},
            )
            observed_bridge_results["docs"] = await asyncio.gather(
                bridge._call_tool("canonical_document_register", {"project": "AADS", "document_key": "patrol-note"}),
                bridge._call_tool("canonical_document_register", {"project": "AADS", "document_key": "patrol-note"}),
            )
        finally:
            monkeypatch.delenv("AADS_PATROL_DISPATCH_ID", raising=False)
            await stream_resp.write(json.dumps(done_event).encode("utf-8") + b"\n")
            await stream_resp.close()

    async def transport_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={
                "codex_strict_account": True,
                "claude_model_contract": {"version": model_selector.CONTRACT_VERSION},
            })
        headers = dict(request.headers)
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path in {"/patrol-tool-call", "/patrol-tool-claim", "/patrol-tool-result"}:
            status, data = await _call_relay_handler(request.url.path, body, headers)
            return httpx.Response(status, json=data)
        if request.url.path == path:
            assert headers.get("x-claude-relay-secret") == RELAY_SECRET
            captured_posts.append((request.url.path, body))
            stream_resp = _QueueStreamResponse()
            relay_dispatch = relay._open_patrol_dispatch(body, body["session_id"], stream_resp)
            assert relay_dispatch is not None

            async def _driver():
                try:
                    await contextvars.Context().run(
                        asyncio.create_task,
                        _run_isolated_mcp(
                            relay_dispatch.dispatch_id,
                            body["session_id"],
                            body["execution_id"],
                            stream_resp,
                        ),
                    )
                finally:
                    relay._close_patrol_dispatch(relay_dispatch)

            driver_tasks.append(asyncio.create_task(_driver()))
            return httpx.Response(200, stream=stream_resp)
        raise AssertionError(f"unexpected path: {request.url.path}")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(transport_handler), **kw),
    )

    with bound():
        events = [
            event
            async for event in patrol_model_routing._dispatch(
                provider, model, ref, "test", [{"role": "user", "content": "test"}],
                [{"name": "todo_write"}], SESSION,
            )
        ]

    assert captured_posts and captured_posts[0][0] == path
    assert any(ev.get("type") == "done" for ev in events), events
    assert observed_bridge_results["todo"] == "ok-todo"
    assert observed_bridge_results["handover"] == "ok-handover"
    doc_results = observed_bridge_results["docs"]
    assert isinstance(doc_results, list) and doc_results.count("ok-doc") == 1
    blocked_doc = json.loads(next(r for r in doc_results if r != "ok-doc"))
    assert blocked_doc["reason_code"] == "patrol_change_limit"
    assert db.records == 2
    assert db.claimed == "canonical_document_register"
    todo.assert_awaited_once()
    handover.assert_awaited_once()
    document.assert_awaited_once()
    if driver_tasks:
        await asyncio.gather(*driver_tasks)
    assert not relay._PATROL_DISPATCHES


@pytest.mark.patrol_real
@pytest.mark.asyncio
async def test_patrol_owner_dispatch_blocks_forgery_mismatch_expiry_takeover_replay_cancel(monkeypatch):
    db = Conn()
    _setup_api_and_relay(monkeypatch, db)
    todo = AsyncMock(return_value="ok-todo")
    monkeypatch.setattr(tool_executor.ToolExecutor, "_todo_write", todo)

    with bound():
        dispatch_a = await patrol_owner_dispatch.capture(SESSION)
        dispatch_b = await patrol_owner_dispatch.capture(SESSION)
        assert dispatch_a is not None and dispatch_b is not None
        assert dispatch_a.dispatch_id != dispatch_b.dispatch_id

        stream_a = _QueueStreamResponse()
        relay_a = relay._open_patrol_dispatch(
            {"patrol_dispatch_id": dispatch_a.dispatch_id, "execution_id": EXECUTION},
            SESSION,
            stream_a,
        )
        assert relay_a is not None

        async def _pump_api_stream():
            async for chunk in stream_a:
                event = json.loads(chunk.decode("utf-8"))
                if event.get("type") == "patrol_tool_request":
                    result = await dispatch_a.handle_request(event)
                    await _call_relay_handler(
                        "/patrol-tool-result",
                        {
                            "dispatch_id": dispatch_a.dispatch_id,
                            "request_id": event["request_id"],
                            "result": result,
                        },
                        {"X-Claude-Relay-Secret": RELAY_SECRET},
                    )

        pump_task = asyncio.create_task(_pump_api_stream())

        async def transport_handler(request: httpx.Request) -> httpx.Response:
            status, data = await _call_relay_handler(
                request.url.path,
                json.loads(request.content.decode("utf-8")),
                dict(request.headers),
            )
            return httpx.Response(status, json=data)

        real_client = httpx.AsyncClient
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kw: real_client(transport=httpx.MockTransport(transport_handler), **kw),
        )

        try:
            # 1. Forged dispatch_id -> blocked
            monkeypatch.setenv("AADS_SESSION_ID", SESSION)
            monkeypatch.setenv("AADS_EXECUTION_ID", EXECUTION)
            monkeypatch.setenv("AADS_PATROL_DISPATCH_ID", "forged-dispatch-id")
            res = json.loads(await contextvars.Context().run(
                asyncio.create_task, bridge._call_tool("todo_write", {"action": "create"}),
            ))
            assert res["reason_code"] == "patrol_owner_lost"

            # 2. Forged relay secret -> 403 at relay -> bridge fails closed
            monkeypatch.setenv("AADS_PATROL_DISPATCH_ID", dispatch_a.dispatch_id)
            monkeypatch.setattr(bridge, "_load_relay_shared_secret", lambda: "wrong-secret")
            res = json.loads(await contextvars.Context().run(
                asyncio.create_task, bridge._call_tool("todo_write", {"action": "create"}),
            ))
            assert res["reason_code"] == "patrol_owner_lost"
            monkeypatch.setattr(bridge, "_load_relay_shared_secret", lambda: RELAY_SECRET)

            # 3. Wrong tenant_id in args -> patrol_target_not_owned
            res = json.loads(await contextvars.Context().run(
                asyncio.create_task,
                bridge._call_tool("todo_write", {"action": "create", "tenant_id": OTHER_TENANT}),
            ))
            assert res["reason_code"] == "patrol_target_not_owned"

            # 4. Wrong session_id in args -> patrol_target_not_owned
            res = json.loads(await contextvars.Context().run(
                asyncio.create_task,
                bridge._call_tool("todo_write", {"action": "create", "session_id": OTHER_SESSION}),
            ))
            assert res["reason_code"] == "patrol_target_not_owned"

            # 5. Wrong session_id / execution_id in bridge env -> rejected at relay
            monkeypatch.setenv("AADS_SESSION_ID", OTHER_SESSION)
            res = json.loads(await contextvars.Context().run(
                asyncio.create_task, bridge._call_tool("todo_write", {"action": "create"}),
            ))
            assert res["reason_code"] == "patrol_owner_lost"
            monkeypatch.setenv("AADS_SESSION_ID", SESSION)
            monkeypatch.setenv("AADS_EXECUTION_ID", OTHER_EXECUTION)
            res = json.loads(await contextvars.Context().run(
                asyncio.create_task, bridge._call_tool("todo_write", {"action": "create"}),
            ))
            assert res["reason_code"] == "patrol_owner_lost"
            monkeypatch.setenv("AADS_EXECUTION_ID", EXECUTION)

            # 6. Cross-dispatch (dispatch_b's ID sent to dispatch_a) -> blocked
            res = json.loads(await dispatch_a.handle_request({
                "dispatch_id": dispatch_b.dispatch_id,
                "request_id": "cross-1",
                "session_id": SESSION,
                "execution_id": EXECUTION,
                "tool": "todo_write",
                "arguments": {"action": "create"},
            }))
            assert res["reason_code"] == "patrol_owner_lost"

            # 7. Replay (duplicate request_id) -> first succeeds, second blocked on both relay & API
            first_status, first_body = await _call_relay_handler(
                "/patrol-tool-call",
                {
                    "dispatch_id": dispatch_a.dispatch_id,
                    "request_id": "req-replay-1",
                    "session_id": SESSION,
                    "execution_id": EXECUTION,
                    "tool": "todo_write",
                    "arguments": {"action": "create"},
                },
                {"X-Claude-Relay-Secret": RELAY_SECRET},
            )
            assert first_status == 200 and first_body["result"] == "ok-todo"
            dup_status, _ = await _call_relay_handler(
                "/patrol-tool-call",
                {
                    "dispatch_id": dispatch_a.dispatch_id,
                    "request_id": "req-replay-1",
                    "session_id": SESSION,
                    "execution_id": EXECUTION,
                    "tool": "todo_write",
                    "arguments": {"action": "create"},
                },
                {"X-Claude-Relay-Secret": RELAY_SECRET},
            )
            assert dup_status == 409
            api_dup = json.loads(await dispatch_a.handle_request({
                "dispatch_id": dispatch_a.dispatch_id,
                "request_id": "req-replay-1",
                "session_id": SESSION,
                "execution_id": EXECUTION,
                "tool": "todo_write",
                "arguments": {"action": "create"},
            }))
            assert api_dup["reason_code"] == "patrol_owner_lost"

            # 8. Expired DB lease -> patrol_owner_lost
            db.alive = False
            res = json.loads(await contextvars.Context().run(
                asyncio.create_task, bridge._call_tool("todo_write", {"action": "create"}),
            ))
            assert res["reason_code"] == "patrol_owner_lost"
            db.alive = True

            # 9. Same-execution takeover (DB owner_epoch bumped 1 -> 2, no DB epoch re-read!)
            db.owner = (EXECUTION, SESSION, INSTANCE, 2)
            res = json.loads(await contextvars.Context().run(
                asyncio.create_task, bridge._call_tool("todo_write", {"action": "create"}),
            ))
            assert res["reason_code"] == "patrol_owner_lost"
            db.owner = (EXECUTION, SESSION, INSTANCE, 1)

            # 10. Expired dispatch TTL -> patrol_owner_lost
            dispatch_a.expires_at = time.monotonic() - 1.0
            res = json.loads(await contextvars.Context().run(
                asyncio.create_task, bridge._call_tool("todo_write", {"action": "create"}),
            ))
            assert res["reason_code"] == "patrol_owner_lost"
            dispatch_a.expires_at = time.monotonic() + 60.0

            # 11. After cancel / close -> blocked immediately
            await dispatch_a.aclose()
            res = json.loads(await dispatch_a.handle_request({
                "dispatch_id": dispatch_a.dispatch_id,
                "request_id": "after-close-1",
                "session_id": SESSION,
                "execution_id": EXECUTION,
                "tool": "todo_write",
                "arguments": {"action": "create"},
            }))
            assert res["reason_code"] == "patrol_owner_lost"
        finally:
            monkeypatch.delenv("AADS_PATROL_DISPATCH_ID", raising=False)
            relay._close_patrol_dispatch(relay_a)
            await stream_a.close()
            await pump_task
            await dispatch_a.aclose()
            await dispatch_b.aclose()

    todo.assert_awaited_once()
    assert db.records == 1


@pytest.mark.patrol_real
@pytest.mark.asyncio
async def test_write_attempt_then_comm_failure_never_falls_back_to_next_candidate(monkeypatch):
    db = Conn()
    _setup_api_and_relay(monkeypatch, db)
    todo = AsyncMock(return_value="ok-todo")
    monkeypatch.setattr(tool_executor.ToolExecutor, "_todo_write", todo)

    models = [
        {
            "model_id": "claude-test-1",
            "provider": "anthropic",
            "is_active": True,
            "is_executable": True,
            "verification_status": "verified",
            "retired_at": None,
            "supports_tools": True,
            "metadata": {"execution_backend": "claude_cli_relay"},
            "execution_model_id": "claude-test-1",
        },
        {
            "model_id": "gemini-3-pro",
            "provider": "antigravity",
            "is_active": True,
            "is_executable": True,
            "verification_status": "verified",
            "retired_at": None,
            "supports_tools": True,
            "metadata": {"execution_backend": "antigravity_cli"},
            "execution_model_id": "gemini-3-pro",
        },
    ]
    monkeypatch.setattr(model_selector, "_session_project_key", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(model_selector, "_list_registered_models", AsyncMock(return_value=models))
    monkeypatch.setattr(model_selector, "_build_active_project_context", lambda project: "")
    monkeypatch.setattr(patrol_model_routing, "_accounts", AsyncMock(side_effect=[{"anthropic:slot1"}, {"antigravity"}]))
    monkeypatch.setattr(patrol_model_routing, "_catalog", AsyncMock(return_value={"gemini-3-pro"}))
    monkeypatch.setattr(subscription_quota, "resolve_model_group", lambda kind, name: (kind, None))
    monkeypatch.setattr(
        subscription_quota,
        "reserve_subscription",
        AsyncMock(side_effect=lambda **kw: {
            "allowed": True,
            "reservation_id": "res-1",
            "account_ref": next(iter(kw["allowed_accounts"])),
            "group": kw["provider"],
        }),
    )
    finished = []
    monkeypatch.setattr(
        subscription_quota,
        "finish_subscription",
        AsyncMock(side_effect=lambda **kw: finished.append(kw)),
    )

    second_candidate = AsyncMock()
    monkeypatch.setattr(model_selector, "_stream_antigravity_relay_once", second_candidate)

    async def failing_claude_stream(*args, **kwargs):
        dispatch = patrol_owner_dispatch.current_dispatch.get()
        assert dispatch is not None
        res = await dispatch.handle_request({
            "dispatch_id": dispatch.dispatch_id,
            "request_id": "write-before-drop",
            "session_id": SESSION,
            "execution_id": EXECUTION,
            "tool": "todo_write",
            "arguments": {"action": "create", "title": "committed-before-drop"},
            "expires_at": time.time() + 30.0,
        })
        assert res == "ok-todo"
        raise httpx.ReadError("connection reset after write")
        yield  # pragma: no cover

    monkeypatch.setattr(model_selector, "_stream_cli_relay_once", failing_claude_stream)

    with bound():
        events = [
            ev
            async for ev in patrol_model_routing.stream_patrol(
                "claude-test-1", "anthropic", "sys", [{"role": "user", "content": "hi"}],
                [{"name": "todo_write"}], SESSION, pinned=False,
            )
        ]

    terminal = events[-1]
    assert terminal["type"] == "error" and terminal["terminal"] is True
    assert terminal["recovery_action"] == "check_result"
    second_candidate.assert_not_called()
    assert finished == [{"reservation_id": "res-1", "outcome": "uncertain"}]
    todo.assert_awaited_once()


@pytest.mark.patrol_real
@pytest.mark.asyncio
async def test_cli_mcp_paths_verified_and_unauthenticated_path_stays_blocked(monkeypatch, tmp_path):
    monkeypatch.setattr(relay, "_load_relay_secret", lambda: RELAY_SECRET)
    monkeypatch.setenv("AADS_MCP_CONTAINER", "aads-server-blue")

    # 1. mcp-active-bridge.sh -> expanded to docker exec with AADS_PATROL_DISPATCH_ID, no secret
    active_cfg = relay._inject_execution_into_cfg(
        relay._inject_session_into_cfg(
            {"command": "/root/aads/aads-server/scripts/mcp-active-bridge.sh", "args": [], "env": {}},
            SESSION,
        ),
        EXECUTION,
    )
    bound_active = relay._inject_patrol_dispatch_into_cfg(active_cfg, "disp-123")
    assert bound_active["command"].endswith("docker")
    assert "AADS_PATROL_DISPATCH_ID=disp-123" in bound_active["args"]
    assert "aads-server-blue" in bound_active["args"]
    assert "mcp_servers.aads_tools_bridge" in bound_active["args"]
    assert RELAY_SECRET not in json.dumps(bound_active)

    # 2. python3.11 direct -> env gets AADS_PATROL_DISPATCH_ID, no secret
    py_cfg = relay._build_python_bridge_cfg(SESSION)
    bound_py = relay._inject_patrol_dispatch_into_cfg(py_cfg, "disp-456")
    assert bound_py["env"]["AADS_PATROL_DISPATCH_ID"] == "disp-456"
    assert RELAY_SECRET not in json.dumps(bound_py)

    # 3. Unrecognized / unauthenticated MCP path -> dispatch ID NOT injected
    unknown_cfg = {"command": "/usr/local/bin/unverified-mcp", "args": [], "env": {"AADS_SESSION_ID": SESSION}}
    bound_unknown = relay._inject_patrol_dispatch_into_cfg(unknown_cfg, "disp-789")
    assert "AADS_PATROL_DISPATCH_ID" not in bound_unknown["env"]
    assert "disp-789" not in json.dumps(bound_unknown)

    # 4. Codex strict_account HOME isolated per dispatch ID and never contains shared secret
    accounts_root = tmp_path / "codex-accounts"
    acct_dir = accounts_root / "account1"
    acct_dir.mkdir(parents=True)
    (acct_dir / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(relay, "_CODEX_ACCOUNTS_ROOT", accounts_root)
    monkeypatch.setattr(relay, "_CODEX_HOME_ROOT", tmp_path / "codex-homes")
    home_1 = relay._build_codex_home(
        SESSION, mcp_cfg={"mcpServers": {"aads-tools": bound_active}},
        account_order=["account1"], strict_account=True, patrol_dispatch_id="disp-1",
    )
    home_2 = relay._build_codex_home(
        SESSION, mcp_cfg={"mcpServers": {"aads-tools": bound_active}},
        account_order=["account1"], strict_account=True, patrol_dispatch_id="disp-2",
    )
    assert home_1 != home_2
    config_text = (tmp_path / "codex-homes" / home_1.split("/")[-1] / ".codex" / "config.toml").read_text()
    assert "AADS_PATROL_DISPATCH_ID" in config_text
    assert RELAY_SECRET not in config_text
