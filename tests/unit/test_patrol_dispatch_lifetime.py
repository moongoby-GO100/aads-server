"""Regression tests for patrol dispatch lifetime, delayed write blocking, and CLI secret isolation."""
from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from scripts import claude_relay_server as r
from tests.unit import test_patrol_owner_dispatch as t
from tests.unit.test_patrol_codex_binding import Lease, Response


@pytest.fixture
def codex_request(monkeypatch, tmp_path):
    monkeypatch.setattr(r, "_PATROL_DISPATCHES", {})
    monkeypatch.setattr(r, "_CODEX_ACCOUNTS_ROOT", tmp_path / "empty")
    monkeypatch.setattr(r, "_CODEX_HOME_ROOT", tmp_path / "homes")
    monkeypatch.setattr(r, "_SemaphoreLease", Lease)
    monkeypatch.setattr(r, "_resolve_cli_command", lambda *_: {"argv": ["dummy"]})
    monkeypatch.setattr(r, "_preflight_cli_command", lambda *_: {"ok": True})
    monkeypatch.setattr(r, "_load_mcp_template", lambda *_: {"mcpServers": {}})
    monkeypatch.setattr(r, "_resolve_aads_tools_cfg", AsyncMock(return_value=({"command": "dummy"}, {}, [])))
    monkeypatch.setattr(r.web, "StreamResponse", Response)
    for attr in ("_stream_prepare", "_stream_write", "_stream_write_eof"):
        monkeypatch.setattr(r, attr, AsyncMock())
    req = AsyncMock()
    req.json.return_value = {
        "session_id": "s",
        "execution_id": "e",
        "patrol_dispatch_id": "d",
        "messages_text": "test",
        "strict_account": True,
        "account_order": ["missing"],
    }
    return req


@pytest.mark.asyncio
async def test_account_missing_unregisters_dispatch(monkeypatch, codex_request):
    monkeypatch.setattr(r.asyncio, "create_subprocess_exec", AsyncMock(side_effect=AssertionError))
    await r.handle_codex_stream(codex_request)
    r.asyncio.create_subprocess_exec.assert_not_awaited()
    assert b"account_unavailable" in r._stream_write.await_args.args[1]
    assert not r._PATROL_DISPATCHES, "account unavailable left registration behind"


@pytest.mark.asyncio
async def test_timeout_disposes_dispatch(monkeypatch):
    monkeypatch.setattr(r, "_PATROL_DISPATCHES", {})
    monkeypatch.setattr(r, "_PATROL_TOOL_TIMEOUT_SEC", 0.01)
    monkeypatch.setattr(r, "_stream_write", AsyncMock())
    disp = r._open_patrol_dispatch({"execution_id": "e", "patrol_dispatch_id": "d"}, "s", Response())
    req = AsyncMock()
    req.transport = Mock()
    req.transport.is_closing.return_value = False
    req.json.return_value = {
        "session_id": "s",
        "execution_id": "e",
        "dispatch_id": "d",
        "request_id": "r",
        "tool": "todo_write",
        "arguments": {},
    }
    response = await r.handle_patrol_tool_call(req)
    assert response.status == 504
    assert disp.closed and not r._PATROL_DISPATCHES, "timeout left registration behind"


@pytest.mark.asyncio
async def test_no_relay_secret_in_codex_environment(monkeypatch, tmp_path, codex_request):
    monkeypatch.setenv("CLAUDE_RELAY_SHARED_SECRET", "offline-test-only")
    monkeypatch.setattr(r, "_build_codex_home", lambda *a, **kw: str(tmp_path))
    monkeypatch.setattr(r, "_resolve_codex_cwd", lambda *_: str(tmp_path))
    monkeypatch.setattr(r, "_materialize_codex_image_attachments", lambda *_: [])
    observed = []

    async def capture_env(*args, **kwargs):
        observed.append("CLAUDE_RELAY_SHARED_SECRET" in kwargs["env"])
        raise RuntimeError("stopped before subprocess")

    monkeypatch.setattr(r.asyncio, "create_subprocess_exec", capture_env)
    await r.handle_codex_stream(codex_request)
    assert observed == [False]


@pytest.mark.asyncio
async def test_expired_request_cannot_start_a_write(monkeypatch):
    db = t.Conn()
    t._setup_api_and_relay(monkeypatch, db)
    monkeypatch.setattr(t.relay, "_PATROL_DISPATCHES", {})
    monkeypatch.setattr(t.relay, "_PATROL_TOOL_TIMEOUT_SEC", 0.02)
    mock_write = AsyncMock(return_value="mock-only")
    monkeypatch.setattr(t.tool_executor.ToolExecutor, "_todo_write", mock_write)
    with t.bound():
        owner = await t.patrol_owner_dispatch.capture(t.SESSION)
        stream = t._QueueStreamResponse()
        body = {
            "session_id": t.SESSION,
            "execution_id": t.EXECUTION,
            "patrol_dispatch_id": owner.dispatch_id,
        }
        dispatch = t.relay._open_patrol_dispatch(body, t.SESSION, stream)
        try:
            payload = {
                "session_id": t.SESSION,
                "execution_id": t.EXECUTION,
                "dispatch_id": owner.dispatch_id,
                "request_id": "delayed",
                "tool": "todo_write",
                "arguments": {"action": "create", "title": "test"},
            }
            status, _ = await t._call_relay_handler(
                "/patrol-tool-call", payload, {"X-Claude-Relay-Secret": t.RELAY_SECRET},
            )
            assert status == 504
            # Model a buffered event reaching the original API only after the relay timed out.
            event = json.loads(await t.asyncio.wait_for(anext(aiter(stream)), 1))
            assert event["type"] == "patrol_tool_request"
            assert mock_write.await_count == 0
            await owner.handle_request(event)
            assert mock_write.await_count == 0, "delayed event reached mock write after HTTP 504"
        finally:
            t.relay._close_patrol_dispatch(dispatch)
            await owner.aclose()
            await stream.close()


@pytest.mark.asyncio
async def test_no_relay_secret_in_claude_and_antigravity_environments(monkeypatch, tmp_path):
    for key in (
        "CLAUDE_RELAY_SHARED_SECRET",
        "CLAUDE_RELAY_SHARED_SECRET_FILE",
        "AADS_MONITOR_KEY",
        "AADS_HANDOVER_WRITE_KEY",
        "JWT_SECRET_KEY",
    ):
        monkeypatch.setenv(key, f"secret-{key}")

    monkeypatch.setattr(r, "_DIRECT_OAUTH_ENABLED", False)
    claude_proxy_env = r._turn_env(r._build_claude_env("tok", "1", "host"), "exec-1")
    for key in r._CLI_STRIPPED_SECRET_ENV_KEYS:
        assert key not in claude_proxy_env

    monkeypatch.setattr(r, "_DIRECT_OAUTH_ENABLED", True)
    monkeypatch.setattr(r, "_ensure_slot_home", lambda *_: str(tmp_path))
    claude_direct_env = r._turn_env(r._build_claude_env("tok", "1", "host"), "exec-1")
    for key in r._CLI_STRIPPED_SECRET_ENV_KEYS:
        assert key not in claude_direct_env

    agy_env = r._turn_env(r._antigravity_clean_env(), "exec-1")
    for key in r._CLI_STRIPPED_SECRET_ENV_KEYS:
        assert key not in agy_env

    cfg_with_secret = {
        "command": "python3",
        "args": ["-m", "mcp_servers.aads_tools_bridge"],
        "env": {
            "AADS_SESSION_ID": "s",
            "CLAUDE_RELAY_SHARED_SECRET": "leaked-secret",
            "AADS_MONITOR_KEY": "leaked-monitor",
        },
    }
    injected = r._inject_patrol_dispatch_into_cfg(cfg_with_secret, "disp-1")
    assert "CLAUDE_RELAY_SHARED_SECRET" not in injected["env"]
    assert "AADS_MONITOR_KEY" not in injected["env"]


@pytest.mark.asyncio
async def test_codex_cancelled_error_disposes_dispatch(monkeypatch, tmp_path, codex_request):
    monkeypatch.setattr(r, "_build_codex_home", lambda *a, **kw: str(tmp_path))
    monkeypatch.setattr(r, "_resolve_codex_cwd", lambda *_: str(tmp_path))
    monkeypatch.setattr(r, "_materialize_codex_image_attachments", lambda *_: [])
    monkeypatch.setattr(r.asyncio, "create_subprocess_exec", AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await r.handle_codex_stream(codex_request)
    assert not r._PATROL_DISPATCHES


@pytest.mark.asyncio
async def test_relay_disconnect_disposes_dispatch_and_pending(monkeypatch):
    monkeypatch.setattr(r, "_PATROL_DISPATCHES", {})
    monkeypatch.setattr(r, "_stream_write", AsyncMock(side_effect=ConnectionResetError("client gone")))
    disp = r._open_patrol_dispatch({"execution_id": "e", "patrol_dispatch_id": "d"}, "s", Response())
    req = AsyncMock()
    req.transport = Mock()
    req.transport.is_closing.return_value = False
    req.json.return_value = {
        "session_id": "s",
        "execution_id": "e",
        "dispatch_id": "d",
        "request_id": "r-disc",
        "tool": "todo_write",
        "arguments": {},
    }
    response = await r.handle_patrol_tool_call(req)
    assert response.status == 410
    assert disp.closed and not r._PATROL_DISPATCHES and not disp.pending


@pytest.mark.asyncio
async def test_live_claim_blocks_delayed_write_even_before_deadline(monkeypatch):
    db = t.Conn()
    t._setup_api_and_relay(monkeypatch, db)
    monkeypatch.setattr(t.relay, "_PATROL_DISPATCHES", {})
    monkeypatch.setattr(t.relay, "_PATROL_TOOL_TIMEOUT_SEC", 30.0)
    mock_write = AsyncMock(return_value="mock-only")
    monkeypatch.setattr(t.tool_executor.ToolExecutor, "_todo_write", mock_write)

    async def transport_handler(request: httpx.Request) -> httpx.Response:
        status, data = await t._call_relay_handler(
            request.url.path,
            json.loads(request.content.decode("utf-8")),
            dict(request.headers),
        )
        return httpx.Response(status, json=data)

    stream = t._QueueStreamResponse()
    with t.bound():
        owner = await t.patrol_owner_dispatch.capture(t.SESSION)
        dispatch = t.relay._open_patrol_dispatch(
            {"session_id": t.SESSION, "execution_id": t.EXECUTION, "patrol_dispatch_id": owner.dispatch_id},
            t.SESSION,
            stream,
        )
        try:
            call_task = asyncio.create_task(
                t._call_relay_handler(
                    "/patrol-tool-call",
                    {
                        "session_id": t.SESSION,
                        "execution_id": t.EXECUTION,
                        "dispatch_id": owner.dispatch_id,
                        "request_id": "live-closed-before-exec",
                        "tool": "todo_write",
                        "arguments": {"action": "create", "title": "should-not-run"},
                    },
                    {"X-Claude-Relay-Secret": t.RELAY_SECRET},
                ),
            )
            event = json.loads(await asyncio.wait_for(anext(aiter(stream)), 1))
            assert event["expires_at"] > time.time() + 10.0
            # Relay closes the dispatch (e.g., disconnect/cancel) BEFORE API runs the buffered event.
            t.relay._close_patrol_dispatch(dispatch)
            status, _ = await call_task
            assert status == 410

            async with httpx.AsyncClient(transport=httpx.MockTransport(transport_handler)) as client:
                task = t.patrol_owner_dispatch.spawn_relay_tool_reply(
                    owner, client, "http://relay.local", t.RELAY_SECRET, event,
                )
                await task
            assert mock_write.await_count == 0
        finally:
            t.relay._close_patrol_dispatch(dispatch)
            await owner.aclose()
            await stream.close()


@pytest.mark.asyncio
async def test_missing_invalid_expires_at_and_duplicate_claim_fail_closed(monkeypatch):
    db = t.Conn()
    t._setup_api_and_relay(monkeypatch, db)
    monkeypatch.setattr(t.relay, "_PATROL_DISPATCHES", {})
    mock_write = AsyncMock(return_value="mock-only")
    monkeypatch.setattr(t.tool_executor.ToolExecutor, "_todo_write", mock_write)

    with t.bound():
        owner = await t.patrol_owner_dispatch.capture(t.SESSION)
        try:
            for idx, bad_exp in enumerate((None, True, "9999999999", float("nan"), time.time() - 1.0)):
                payload = {
                    "dispatch_id": owner.dispatch_id,
                    "request_id": f"bad-exp-{idx}",
                    "session_id": t.SESSION,
                    "execution_id": t.EXECUTION,
                    "tool": "todo_write",
                    "arguments": {"action": "create", "title": "bad"},
                }
                if bad_exp is not None:
                    payload["expires_at"] = bad_exp
                res = json.loads(await owner.handle_request(payload))
                assert res["reason_code"] == "patrol_owner_lost"
            assert mock_write.await_count == 0

            # Duplicate /patrol-tool-claim returns 409 so the same pending request cannot be claimed twice.
            stream = t._QueueStreamResponse()
            dispatch = t.relay._open_patrol_dispatch(
                {
                    "session_id": t.SESSION,
                    "execution_id": t.EXECUTION,
                    "patrol_dispatch_id": owner.dispatch_id,
                },
                t.SESSION,
                stream,
            )
            call_task = asyncio.create_task(
                t._call_relay_handler(
                    "/patrol-tool-call",
                    {
                        "session_id": t.SESSION,
                        "execution_id": t.EXECUTION,
                        "dispatch_id": owner.dispatch_id,
                        "request_id": "claim-once",
                        "tool": "todo_write",
                        "arguments": {"action": "create", "title": "once"},
                    },
                    {"X-Claude-Relay-Secret": t.RELAY_SECRET},
                ),
            )
            await asyncio.wait_for(anext(aiter(stream)), 1)
            claim_body = {
                "dispatch_id": owner.dispatch_id,
                "request_id": "claim-once",
                "session_id": t.SESSION,
                "execution_id": t.EXECUTION,
                "tool": "todo_write",
            }
            s1, d1 = await t._call_relay_handler(
                "/patrol-tool-claim", claim_body, {"X-Claude-Relay-Secret": t.RELAY_SECRET},
            )
            s2, d2 = await t._call_relay_handler(
                "/patrol-tool-claim", claim_body, {"X-Claude-Relay-Secret": t.RELAY_SECRET},
            )
            assert s1 == 200 and d1["ok"] is True
            assert s2 == 409 and d2["error"] == "patrol_request_already_claimed"
            t.relay._close_patrol_dispatch(dispatch)
            await call_task
            await stream.close()
        finally:
            await owner.aclose()
