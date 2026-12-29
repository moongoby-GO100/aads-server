"""Offline Codex relay regression checks."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app.services import model_roles, model_selector, patrol_guard


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["write_reset", "partial_reset", "unknown_directory", "structured_code", "permanent"]
)
async def test_codex_wire_does_not_repeat_after_activity(monkeypatch, case):
    posts = []
    responses = {
        "write_reset": [
            {"type": "tool_use", "tool_name": "write_file", "tool_use_id": "offline"},
            {"type": "error", "content": "connection reset"},
        ],
        "partial_reset": [
            {"type": "assistant", "subtype": "text", "text": "partial"},
            {"type": "error", "content": "connection reset"},
        ],
        "unknown_directory": [{"type": "error", "content": "working directory does not exist"}],
        "structured_code": [{"type": "error", "content": "request denied", "error_code": "model_not_found"}],
        "permanent": [{"type": "error", "content": "model_not_found: dummy-marker"}],
    }

    def respond(request):
        if request.url.path == "/health":
            return httpx.Response(200)
        posts.append(request.url.path)
        return httpx.Response(200, text="\n".join(map(json.dumps, responses[case])))

    client = httpx.AsyncClient
    monkeypatch.setattr(model_roles, "ensure_loaded", AsyncMock())
    monkeypatch.setattr(model_roles, "_snapshot", {})
    monkeypatch.setattr(model_roles, "_snapshot_expires", float("inf"))
    monkeypatch.setattr(model_selector, "_CLAUDE_RELAY_URL", "http://relay.invalid")
    monkeypatch.setattr(model_selector, "_CODEX_RETRY_DELAYS", (0.0,))
    monkeypatch.setattr(model_selector, "_load_relay_shared_secret", lambda: "")
    monkeypatch.setattr(model_selector, "_resolve_codex_project", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(model_selector, "_codex_account_order_for_project", AsyncMock(return_value=None))
    monkeypatch.setattr(model_selector, "_byok_owner_context", AsyncMock(return_value={"exempt": True}))
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
    )
    notice = (
        patrol_guard.NOTICE_PREFIX
        + "1건\n이번 1건\n"
        + patrol_guard.scope_line({"AADS"}, act=False)
        + "\n순찰 키 "
        + "a" * 64
    )
    token = patrol_guard.bind_turn(notice, "system_trigger", "session")
    try:
        assert patrol_guard.active()
        events = [
            event
            async for event in model_selector._stream_codex_relay(
                "example",
                "test",
                [{"role": "user", "content": "offline"}],
            )
        ]
    finally:
        patrol_guard.reset_turn(token)
    assert posts == ["/codex-stream"]
    assert events[-1]["type"] == "error"
    if case in {"write_reset", "partial_reset"}:
        assert events[-1].get("terminal") is True
    elif case == "unknown_directory":
        assert events[-1].get("error_code") != "model_not_found"
    else:
        assert events[-1].get("error_code") == "model_not_found"
        assert events[-1].get("permanent") is True
        assert "dummy-marker" not in str(events)


@pytest.mark.patrol_real
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "write",
        "partial",
        "permanent",
        "next",
        "pre_exhausted",
        "runtime_exhausted",
        "second_account",
        "cancel",
        "pinned",
        "wire_terminal",
        "legacy",
        "missing_alias",
        "timeout",
        "eof",
        "terminal",
    ],
)
async def test_patrol_call_stream(monkeypatch, case):
    from app.services import model_registry, oauth_usage_tracker, slot_projects
    from app.services import subscription_quota as quota
    from app.services.intent_router import IntentResult

    ms = model_selector
    claude, codex, agy = "claude-opus-5-5", "gpt-6.3-astra", "gemini-4-neon-medium"
    calls, reserved, settled = [], [], []

    def row(provider, name, backend, active=True):
        return {
            "provider": provider,
            "model_id": name,
            "metadata": {"execution_backend": backend},
            "is_active": active,
            "is_executable": True,
            "verification_status": "verified",
            "supports_tools": True,
        }

    rows = [
        row("anthropic", claude, "claude_cli_relay"),
        row("anthropic", "claude-sonnet-5-6", "claude_cli_relay"),
        row("codex", "gpt-9-probe", "codex_cli", False),
        row("codex", codex, "codex_cli"),
        row("litellm", "old", "litellm_proxy"),
    ]
    if case in ("next", "write", "partial", "timeout", "eof", "terminal", "wire_terminal"):
        rows.append(row("antigravity", agy, "antigravity_cli"))
    if case == "missing_alias":
        rows = [rows[-1]]
    selected = rows[0]
    monkeypatch.setattr(
        ms, "_resolve_registered_model_alias", AsyncMock(return_value=(selected["model_id"], selected))
    )
    monkeypatch.setattr(ms, "_list_registered_models", AsyncMock(return_value=rows))
    monkeypatch.setattr(ms, "_get_db_key", AsyncMock(return_value=""))
    monkeypatch.setattr(ms, "_byok_owner_context", AsyncMock(return_value={"exempt": True}))
    monkeypatch.setattr(ms, "_session_project_key", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(ms, "_resolve_codex_project", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(ms, "_codex_account_order_for_project", AsyncMock(return_value=["other", "reserved"]))
    monkeypatch.setattr(ms, "_CLAUDE_CLI_ENABLED", True)
    monkeypatch.setattr(ms, "_get_claude_slot_records", AsyncMock(return_value={"4": {}, "5": {}}))
    monkeypatch.setattr(ms, "_is_slot_available", lambda _: True)
    monkeypatch.setattr(ms, "_load_relay_shared_secret", lambda: "")
    monkeypatch.setattr(ms, "_CLAUDE_RELAY_URL", "http://relay.invalid")
    monkeypatch.setattr(model_roles, "ensure_loaded", AsyncMock())
    monkeypatch.setattr(model_roles, "_snapshot", {})
    monkeypatch.setattr(model_roles, "_snapshot_expires", float("inf"))
    monkeypatch.setattr(model_roles, "role_map_list", lambda _: {claude: [codex, "unregistered", "old"]})
    monkeypatch.setattr(
        slot_projects,
        "order_slots_for_project",
        AsyncMock(return_value=["4", "5"] if case == "second_account" else ["4"]),
    )
    monkeypatch.setattr(
        oauth_usage_tracker,
        "get_exhausted_slots",
        AsyncMock(return_value={"4": "weekly"} if case == "pre_exhausted" else {}),
    )
    proxy = AsyncMock(return_value=([{"model_id": "other"}], {"status": "ok"}))
    monkeypatch.setattr(model_registry, "_fetch_litellm_models", proxy)
    monkeypatch.setattr(model_registry, "_cache_get", lambda _: None)
    monkeypatch.setattr(model_registry, "_cache_set", lambda *_: None)
    monkeypatch.setattr(
        model_registry, "_fetch_codex_models_from_relay", AsyncMock(return_value=([{"model_id": codex}], ""))
    )
    monkeypatch.setattr(
        model_registry, "_fetch_antigravity_models", AsyncMock(return_value=([{"model_id": agy}], {}))
    )

    async def reserve(*, provider, model_id, allowed_accounts, **kwargs):
        ref = "codex:reserved" if provider == "codex" else min(allowed_accounts)
        assert ref in allowed_accounts
        reserved.append((provider, model_id, ref))
        return {
            "allowed": True,
            "account_ref": ref,
            "reservation_id": str(len(reserved)),
            "group": quota.resolve_model_group(provider, model_id)[0],
        }

    async def finish(*, reservation_id, outcome):
        settled.append((reservation_id, outcome))

    async def cli(name, *args, oauth_slot, **kwargs):
        calls.append("CLI-" + oauth_slot)
        if oauth_slot == "5":
            yield {"type": "delta", "content": "ok"}
            yield {"type": "done"}
        elif case in ("timeout", "eof"):
            yield {"type": "tool_call"}
            if case == "timeout":
                raise TimeoutError
        elif case == "terminal":
            yield {"type": "error", "terminal": True}
        else:
            yield {"type": "error", "content": "You've hit your weekly limit"}

    async def gemini(name, *args, effort, **kwargs):
        calls.append((name, effort))
        yield {"type": "delta", "content": "ok"}
        yield {"type": "done"}

    async def unexpected(*args, **kwargs):
        pytest.fail("legacy fallback")
        yield {}

    def respond(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"codex_strict_account": case != "legacy"})
        body = json.loads(request.content)
        assert body["strict_account"] is True
        calls.append((request.url.path, body["model"], body["account_order"]))
        reset = {"type": "error", "content": "reset"}
        frames = {
            "wire_terminal": [{"type": "error", "terminal": True, "content": "reset"}],
            "partial": [{"type": "assistant", "subtype": "text", "text": "partial"}, reset],
            "write": [{"type": "tool_use", "tool_name": "write_file", "tool_use_id": "offline"}, reset],
        }.get(case, [{"type": "error", "error_code": "model_not_found", "content": "private-marker"}])
        return httpx.Response(200, text="\n".join(map(json.dumps, frames)))

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
    )
    monkeypatch.setattr(ms, "_stream_cli_relay_once", cli)
    monkeypatch.setattr(ms, "_stream_antigravity_relay_once", gemini)
    for attr in (
        "_iter_agent_sdk_fallback",
        "_stream_litellm",
        "_stream_litellm_openai",
        "_stream_cli_relay",
    ):
        monkeypatch.setattr(ms, attr, unexpected)
    monkeypatch.setattr(quota, "reserve_subscription", reserve)
    monkeypatch.setattr(quota, "finish_subscription", finish)
    notice = (
        patrol_guard.NOTICE_PREFIX
        + "1건\n이번 1건\n"
        + patrol_guard.scope_line({"AADS"}, act=True)
        + "\n순찰 키 "
        + "a" * 64
    )
    token = patrol_guard.bind_turn(notice, "system_trigger", "session")
    try:
        override = {"pinned": claude, "missing_alias": "litellm:old"}.get(case)
        stream = ms.call_stream(
            IntentResult(intent="cto_strategy", model=claude, use_tools=False, tool_group=""),
            "system",
            [{"role": "user", "content": "test"}],
            model_override=override,
            session_id="session",
        )
        if case == "cancel":
            assert (await anext(stream))["type"] == "model_info"
            await stream.aclose()
            assert settled == [("1", "cancelled")] and not calls
            return
        events = [e async for e in stream]
    finally:
        patrol_guard.reset_turn(token)
    post = ("/codex-stream", codex, ["reserved"])
    if case == "missing_alias":
        proxy.assert_awaited_once()
        assert calls == [] and events[-1]["error_code"] == "alias_missing"
    elif case == "legacy":
        assert calls == ["CLI-4"] and settled[-1][1] == "cancelled"
        assert events[-1]["terminal"]
        return
    elif case == "second_account":
        assert calls == ["CLI-4", "CLI-5"]
    elif case in ("pinned", "timeout", "eof", "terminal"):
        assert calls == ["CLI-4"]
    else:
        expected = [] if case == "pre_exhausted" else ["CLI-4"]
        assert calls == expected + [post] + ([(agy, "medium")] if case == "next" else [])
    assert [r for r, _ in settled] == [str(i + 1) for i in range(len(reserved))]
    if case in ("next", "second_account"):
        assert events[-1]["type"] == "done" and settled[-1][1] == "consumed"
    else:
        assert events[-1]["terminal"] and "private-marker" not in str(events)
        assert all(outcome == "uncertain" for _, outcome in settled)
        if case in ("write", "partial", "timeout", "eof", "terminal", "wire_terminal"):
            assert events[-1]["recovery_action"] == "check_result"
            assert not events[-1]["recoverable"]
        if case == "permanent":
            assert events[-1]["error_code"] == "model_not_found"
