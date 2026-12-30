"""Offline patrol rate-limit persistence and relay regression coverage."""
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core import llm_key_provider
from app.services import model_selector as ms, patrol_model_routing as routing


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["anthropic", "codex"])
@pytest.mark.parametrize("seconds", [1000, None])
async def test_carryover_and_expiry(monkeypatch, kind, seconds):
    clock = [10000]
    store = {}
    calls = []
    ref = "anthropic:slot4" if kind == "anthropic" else "codex:account"
    key = "claude-key" if kind == "anthropic" else "account"
    monkeypatch.setattr(ms, "_session_project_key", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(ms, "_list_registered_models", AsyncMock(return_value=[]))
    monkeypatch.setattr(routing, "_candidates", lambda *args: [(kind, "model")])
    monkeypatch.setattr(routing, "_catalog", AsyncMock(return_value={"model"}))
    monkeypatch.setattr(ms, "_get_claude_slot_records", AsyncMock(return_value={"4": {"key_name": key}}))
    monkeypatch.setattr(routing, "_accounts", AsyncMock(side_effect=lambda *_: {ref} if store.get(key, 0) <= clock[0] else set()))
    monkeypatch.setattr(routing.quota, "resolve_model_group", lambda *_: ("group",))
    monkeypatch.setattr(routing.quota, "reserve_subscription", AsyncMock(return_value={"allowed": True, "account_ref": ref, "reservation_id": "id", "group": "group"}))
    monkeypatch.setattr(routing.quota, "finish_subscription", AsyncMock())
    async def mark(name, seconds, *, keep_longer):
        assert keep_longer
        store[name] = max(store.get(name, 0), clock[0] + seconds)
    monkeypatch.setattr(ms, "_mark_key_rate_limited", mark)
    async def dispatch(*args, **kwargs):
        calls.append(1)
        event = {"type": "error", "content": "429 rate limit"}
        if seconds is not None:
            event.update({"rate_limit_type": "seven_day", "account_retry_after": seconds} if kind == "anthropic" else {"retry_after": seconds})
        yield event
    monkeypatch.setattr(routing, "_dispatch", dispatch)
    async def run():
        return [e async for e in routing.stream_patrol("model", kind, "", [], None, "session", pinned=True)]
    await run()
    assert store[key] == clock[0] + (seconds or 1200)
    clock[0] += 900
    await run()
    assert len(calls) == 1
    clock[0] += (seconds or 1200) - 900
    await run()
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("event,write", [
    ({"content": "429", "before_send": True}, False),
    ({"error_code": "account_unavailable"}, False),
    ({"error_code": "relay_error"}, False),
    ({"error_code": "model_not_found"}, False),
    ({"content": "429", "terminal": True}, True),
    ({"content": "429", "partial": True}, True),
])
async def test_persist_only_received_quota(monkeypatch, event, write):
    calls = []
    monkeypatch.setattr(ms, "_session_project_key", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(ms, "_list_registered_models", AsyncMock(return_value=[]))
    monkeypatch.setattr(routing, "_candidates", lambda *args: [("codex", "one"), ("codex", "two")])
    monkeypatch.setattr(routing, "_catalog", AsyncMock(return_value={"one", "two"}))
    monkeypatch.setattr(routing, "_accounts", AsyncMock(return_value={"codex:key"}))
    monkeypatch.setattr(routing.quota, "resolve_model_group", lambda *_: ("group",))
    monkeypatch.setattr(routing.quota, "reserve_subscription", AsyncMock(return_value={"allowed": True, "account_ref": "codex:key", "reservation_id": "id", "group": "group"}))
    monkeypatch.setattr(routing.quota, "finish_subscription", AsyncMock())
    mark = AsyncMock()
    monkeypatch.setattr(ms, "_mark_key_rate_limited", mark)
    async def dispatch(*args, **kwargs):
        calls.append(1)
        if event.get("partial"):
            yield {"type": "delta", "content": "output"}
        yield {"type": "error", **event}
    monkeypatch.setattr(routing, "_dispatch", dispatch)
    _ = [e async for e in routing.stream_patrol("one", "codex", "", [], None, "session", pinned=True)]
    assert mark.await_count == int(write)
    if write:
        assert len(calls) == 1


@pytest.mark.asyncio
async def test_failed_write_does_not_prevent_next_candidate(monkeypatch):
    monkeypatch.setattr(ms, "_session_project_key", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(ms, "_list_registered_models", AsyncMock(return_value=[]))
    monkeypatch.setattr(routing, "_candidates", lambda *args: [("codex", "one"), ("anthropic", "two")])
    monkeypatch.setattr(routing, "_catalog", AsyncMock(return_value={"one"}))
    monkeypatch.setattr(routing, "_accounts", AsyncMock(side_effect=[{"codex:key"}, {"anthropic:slot4"}]))
    monkeypatch.setattr(routing.quota, "resolve_model_group", lambda *_: ("group",))
    async def reserve(*, allowed_accounts, **kwargs):
        return {"allowed": True, "account_ref": next(iter(allowed_accounts)), "reservation_id": "id", "group": "group"}
    monkeypatch.setattr(routing.quota, "reserve_subscription", reserve)
    monkeypatch.setattr(routing.quota, "finish_subscription", AsyncMock())
    monkeypatch.setattr(ms, "_mark_key_rate_limited", AsyncMock(side_effect=RuntimeError))
    calls = []
    async def dispatch(kind, *args, **kwargs):
        calls.append(kind)
        yield {"type": "error", "content": "429"} if kind == "codex" else {"type": "done"}
    monkeypatch.setattr(routing, "_dispatch", dispatch)
    events = [e async for e in routing.stream_patrol("one", "codex", "", [], None, "session", pinned=True)]
    assert calls == ["codex", "anthropic"] and events[-1]["type"] == "done"


@pytest.mark.asyncio
async def test_reset_text_and_default_overwrite(monkeypatch):
    monkeypatch.setattr(ms, "_get_claude_slot_records", AsyncMock(return_value={"4": {"key_name": "key"}}))
    expected = ms._parse_quota_reset_seconds("429 resets Sep 16, 3am")
    assert expected != ms._COOLDOWN_SECS
    mark = AsyncMock()
    monkeypatch.setattr(ms, "_mark_key_rate_limited", mark)
    await routing._persist_patrol_limit("anthropic", "anthropic:slot4", "AADS", {"rate_limit_type": "seven_day", "content": "429 resets Sep 16, 3am"})
    mark.assert_awaited_once_with("key", seconds=expected, keep_longer=True)
    assert ms._mark_key_rate_limited is mark


@pytest.mark.asyncio
async def test_key_update_preserves_longer_only_when_requested(monkeypatch):
    assert ms._mark_key_rate_limited is llm_key_provider.mark_key_rate_limited
    class Connection:
        until = 5000
        async def execute(self, sql, key, seconds, keep):
            assert "GREATEST" in sql and "CASE WHEN $3::bool" in sql
            self.until = max(self.until, seconds) if keep else seconds
    conn = Connection()
    class Acquire:
        async def __aenter__(self): return conn
        async def __aexit__(self, *args): pass
    class Pool:
        def acquire(self): return Acquire()
    monkeypatch.setattr(llm_key_provider, "get_pool", lambda: Pool())
    from app.services import model_registry
    monkeypatch.setattr(model_registry, "sync_model_registry", AsyncMock())
    monkeypatch.setattr(model_registry, "invalidate_registry_cache", lambda: None)
    await llm_key_provider.mark_key_rate_limited("key", 1000, keep_longer=True)
    assert conn.until == 5000
    await llm_key_provider.mark_key_rate_limited("key", 1000)
    assert conn.until == 1000


@pytest.mark.asyncio
@pytest.mark.parametrize("status,limit_type,windows,extra,expected,retry", [
    ("rejected", "five_hour", {"five_hour": (1, 7200), "overage": (1, 288000)}, "", 7200, 288000),
    ("allowed_warning", "seven_day", {"seven_day": (.8, 518400), "overage": (1, 288000)}, "", 1200, 288000),
    ("rejected", "seven_day_overage_included", {"overage": (1, 288000)}, "", None, 288000),
    ("rejected", "five_hour", {"five_hour": (1, 7200), "seven_day": (1, 180000)}, "", 180000, 180000),
    ("rejected", "seven_day", {"seven_day": (1, 518400)}, "", 518400, 518400),
    ("allowed", "seven_day", {"seven_day": (.39, 518400)}, "", 1200, None),
    ("allowed", "seven_day", {"seven_day": (.39, 518400)}, " resets in 3 days", 1200, None),
])
async def test_relay_real_error_event(monkeypatch, status, limit_type, windows, extra, expected, retry):
    now = 1000000
    info = {"status": status, "rateLimitType": limit_type, "unifiedWindows": {name: {"utilization": util, "resetsAt": now + wait} for name, (util, wait) in windows.items()}}
    frames = [{"type": "rate_limit_event", "rate_limit_info": info}, {"type": "result", "is_error": True, "result": "API Error: 429 rate limit" + extra}]
    def respond(request):
        return httpx.Response(200, json={"claude_model_contract": {"version": ms.CONTRACT_VERSION}}) if request.url.path == "/health" else httpx.Response(200, text="\n".join(map(json.dumps, frames)))
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(ms, "resolve_executable_claude_model", AsyncMock(return_value="model"))
    monkeypatch.setattr(ms, "_load_relay_shared_secret", lambda: "")
    monkeypatch.setattr(ms._time_mod, "time", lambda: now)
    from app.services import oauth_usage_tracker
    monkeypatch.setattr(oauth_usage_tracker, "record_slot_rate_limit", AsyncMock())
    monkeypatch.setattr(ms, "_log_oauth_usage", AsyncMock())
    events = [e async for e in ms._stream_cli_relay_once("model", "", [], oauth_slot="4")]
    error = next(e for e in events if e.get("type") == "error")
    assert error.get("retry_after") == retry
    monkeypatch.setattr(ms, "_get_claude_slot_records", AsyncMock(return_value={"4": {"key_name": "key"}}))
    mark = AsyncMock()
    monkeypatch.setattr(ms, "_mark_key_rate_limited", mark)
    await routing._persist_patrol_limit("anthropic", "anthropic:slot4", "AADS", error)
    if expected is None:
        mark.assert_not_awaited()
    else:
        mark.assert_awaited_once_with("key", seconds=expected, keep_longer=True)
