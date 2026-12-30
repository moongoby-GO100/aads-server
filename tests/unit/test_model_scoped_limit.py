"""Offline regressions for model-scoped Claude limits and recovery evidence."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from app.services import model_selector as ms, oauth_usage_tracker as tracker
from app.services import patrol_model_routing as patrol, slot_projects
from app.services.intent_router import IntentResult
from app.core import llm_key_provider
from app.services import model_registry

FABLE = "claude-fable-5-1"
OPUS = "claude-opus-5-5"
LIMIT = {"type": "error", "content": "You've hit your Fable limit",
         "rate_limit_type": "seven_day_overage_included", "retry_after": 288000}


@pytest.fixture(autouse=True)
def clear_limits():
    ms._MODEL_LIMITS.clear()
    yield
    ms._MODEL_LIMITS.clear()


@pytest.fixture
def chat(monkeypatch):
    from app.core import db_pool
    from app.services import intent_router, tool_executor
    calls = []
    event = dict(LIMIT)
    monkeypatch.setattr(db_pool, "get_pool", lambda: None)
    monkeypatch.setattr(tool_executor, "resolve_bound_tenant_id", AsyncMock(return_value=None))
    monkeypatch.setattr(intent_router, "resolve_intent_temperature", AsyncMock(return_value=None))

    async def relay(model, *args, **kwargs):
        calls.append(model)
        if model == FABLE:
            yield dict(event)
        else:
            yield {"type": "done", "model": model}

    original = ms._mr.live_map_list
    monkeypatch.setattr(ms._mr, "live_map_list", lambda key: {FABLE: [FABLE, OPUS]} if key == "claude_slot_downgrade_chain" else ({} if key == "claude_samegrade_fallback" else original(key)))
    monkeypatch.setattr(ms, "_stream_cli_relay", relay)
    monkeypatch.setattr(ms, "_byok_owner_context", AsyncMock(return_value={"exempt": True}))
    monkeypatch.setattr(ms, "_get_db_key", AsyncMock(return_value=""))
    async def resolve(model, *args, **kwargs):
        return (model, {"provider": "anthropic", "is_active": True, "is_executable": True,
                        "metadata": {"execution_backend": "claude_cli_relay"}})
    monkeypatch.setattr(ms, "_resolve_registered_model_alias", resolve)
    monkeypatch.setattr(ms, "_resolve_governed_intent_model", AsyncMock(return_value=(None, "")))
    monkeypatch.setattr(ms, "get_available_model_ids", AsyncMock(return_value={FABLE, OPUS}))
    monkeypatch.setattr(ms, "_session_project_key", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(ms, "_get_claude_slot_records", AsyncMock(return_value={"2": {"priority": 1, "key_name": "slot2"}}))
    monkeypatch.setattr(ms, "_is_slot_available", lambda slot: True)
    monkeypatch.setattr(ms, "_CLAUDE_CLI_ENABLED", True)
    monkeypatch.setattr(slot_projects, "order_slots_for_project", AsyncMock(return_value=["2"]))
    monkeypatch.setattr(tracker, "get_exhausted_slots", AsyncMock(return_value={}))
    cooldown, persisted = Mock(), AsyncMock()
    monkeypatch.setattr(ms, "_mark_slot_cooldown", cooldown)
    monkeypatch.setattr(ms, "_mark_key_rate_limited", persisted)
    monkeypatch.setattr(ms, "_relay_clear_aads_session_for_oauth_fallback", AsyncMock())
    monkeypatch.setattr(ms, "_alert_no_slots_left", AsyncMock())
    async def request(model=FABLE, override=None):
        return [e async for e in ms.call_stream(
            IntentResult(intent="cto_strategy", model=model, use_tools=False, tool_group=""),
            "system", [{"role": "user", "content": "Continue"}], session_id="test", model_override=override)]
    return calls, event, cooldown, persisted, request


@pytest.mark.asyncio
async def test_chat_model_limit_and_direct_other_model(chat):
    calls, _, cooldown, persisted, request = chat
    assert (await request())[-1]["type"] == "done"
    assert calls == [FABLE, OPUS]
    calls.clear()
    assert (await request())[-1]["type"] == "done"
    assert calls == [OPUS]
    calls.clear()
    assert (await request(OPUS, OPUS))[-1]["type"] == "done"
    assert calls == [OPUS]
    cooldown.assert_not_called()
    persisted.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_type", ["five_hour", "seven_day", "overage", None])
async def test_account_limits_still_persist(chat, limit_type):
    calls, event, cooldown, persisted, request = chat
    event.update(content="429 rate limit", rate_limit_type=limit_type)
    await request()
    assert calls == [FABLE, OPUS]
    cooldown.assert_called_once()
    persisted.assert_awaited_once()
    assert not ms._MODEL_LIMITS


@pytest.mark.asyncio
async def test_explicit_model_never_switches(chat, monkeypatch):
    calls, _, _, _, request = chat
    # The legacy failure logging path must not access a database in this offline test.
    from app.core import db_pool
    monkeypatch.setattr(db_pool, "get_pool", lambda: None)
    for _ in range(2):
        calls.clear()
        assert (await request(FABLE, FABLE))[-1]["type"] == "error"
        assert calls == [FABLE]


def test_limit_expiry_is_bounded_and_scoped(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(ms._time_mod, "time", lambda: now[0])
    ms._mark_model_limited("2", FABLE, LIMIT)
    assert ms._MODEL_LIMITS[("2", FABLE)] == 4600
    assert ms._is_model_limited("2", FABLE)
    assert not ms._is_model_limited("3", FABLE)
    assert not ms._is_model_limited("2", OPUS)
    now[0] = 4600
    assert not ms._is_model_limited("2", FABLE)


@pytest.mark.asyncio
async def test_patrol_model_limit_preserves_account(monkeypatch):
    calls = []
    monkeypatch.setattr(ms, "_session_project_key", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(ms, "_list_registered_models", AsyncMock(return_value=[]))
    monkeypatch.setattr(patrol, "_candidates", lambda *a: [("anthropic", FABLE), ("anthropic", OPUS)])
    monkeypatch.setattr(patrol, "_accounts", AsyncMock(return_value={"anthropic:slot2"}))
    persisted = AsyncMock()
    monkeypatch.setattr(patrol, "_persist_patrol_limit", persisted)
    async def reserve(**kwargs):
        assert kwargs["allowed_accounts"] == frozenset({"anthropic:slot2"})
        return {"allowed": True, "reservation_id": "r", "account_ref": "anthropic:slot2",
                "group": patrol.quota.resolve_model_group("anthropic", kwargs["model_id"])[0]}
    monkeypatch.setattr(patrol.quota, "reserve_subscription", reserve)
    monkeypatch.setattr(patrol.quota, "finish_subscription", AsyncMock())
    async def dispatch(kind, name, *args, **kwargs):
        calls.append(name)
        yield dict(LIMIT) if name == FABLE else {"type": "done"}
    monkeypatch.setattr(patrol, "_dispatch", dispatch)
    async def request():
        return [e async for e in patrol.stream_patrol(FABLE, "anthropic", "test", [], None, "session", pinned=False)]
    assert (await request())[-1]["type"] == "done"
    assert calls == [FABLE, OPUS]
    calls.clear()
    assert (await request())[-1]["type"] == "done"
    assert calls == [OPUS]
    persisted.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("five,weekly,slot,count,evidence", [
    (None, 41, "2", 1, True), ({"utilization": None}, 41, "2", 1, True),
    ({"utilization": 10}, 41, "2", 1, False), (None, 100, "2", 0, False),
    (None, None, "2", 0, False), (None, 41, "", 0, False),
    ({"utilization": 100}, 41, "2", 0, False),
])
async def test_recovery_requires_evidence(monkeypatch, five, weekly, slot, count, evidence):
    fetch = AsyncMock(return_value=None)
    class Acquire:
        async def __aenter__(self):
            return type("Conn", (), {"fetchrow": fetch})()
        async def __aexit__(self, *args):
            pass
    monkeypatch.setattr(tracker, "get_pool", lambda: type("Pool", (), {"acquire": lambda self: Acquire()})())
    monkeypatch.setattr(llm_key_provider, "invalidate_key_cache", Mock())
    monkeypatch.setattr(model_registry, "invalidate_registry_cache", Mock())
    fetched = datetime.now(timezone.utc)
    await tracker._clear_recovered_oauth_limit("key", {"five_hour": five, "seven_day": {"utilization": weekly}}, fetched, slot)
    assert fetch.await_count == count
    if count:
        query, *args = fetch.await_args.args
        assert ("AND EXISTS" in query) is evidence
        assert args == (["key", fetched, slot] if evidence else ["key", fetched])
        if evidence:
            assert "AND NOT EXISTS" in query and "five_hour_utilization >= 100" in query
