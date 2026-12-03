"""OAuth reset recovery through the imported production module."""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock
import json

import httpx
import pytest
from app.services import oauth_usage_tracker as tracker
from app.core import auth_provider, llm_key_provider
from app.services import model_registry


@pytest.fixture
def setup(monkeypatch):
    now = datetime.now(timezone.utc)
    state = {"limited": True, "updated_at": now - timedelta(minutes=2), "saved": []}

    class Conn:
        async def execute(self, query, *args):
            state["saved"].append(args)

        async def fetchrow(self, query, key, fetched):
            if state["limited"] and state["updated_at"] is not None and state["updated_at"] < fetched:
                state["limited"] = False
                return {"key_name": key}
            return None

    class Acquire:
        async def __aenter__(self):
            return Conn()

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr(tracker, "get_pool", lambda: type("Pool", (), {"acquire": lambda self: Acquire()})())
    monkeypatch.setattr(llm_key_provider, "invalidate_key_cache", Mock())
    monkeypatch.setattr(model_registry, "invalidate_registry_cache", Mock())
    tracker._ACCOUNT_USAGE_ATTEMPTS.clear()
    tracker._CLAUDE_AI_USAGE_CACHE.clear()
    monkeypatch.setenv("CLAUDE_SESSION_KEY", "test-cookie")
    monkeypatch.setenv("CLAUDE_ORG_ID", "test-org")
    monkeypatch.delenv("CLAUDE_SESSION_ACCOUNT_SLOT", raising=False)
    monkeypatch.setattr(auth_provider, "get_oauth_key_records_async", AsyncMock(return_value=[
        {"slot": "1", "key_name": "test-key", "value": "test-token"},
    ]))
    return state


def usage(weekly=20):
    return {"five_hour": {"utilization": 10, "resets_at": None},
            "seven_day": {"utilization": weekly, "resets_at": None},
            "seven_day_sonnet": {"utilization": 12}, "extra_field": [1, 2]}


def response(monkeypatch, status=200, data=None):
    get = AsyncMock(return_value=httpx.Response(status, json=data or usage()))
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    return get


@pytest.mark.asyncio
async def test_a_success_saves_account_slot(setup, monkeypatch):
    response(monkeypatch)
    await tracker.collect_account_oauth_usage()
    assert setup["saved"][0][7] == "1"
    assert json.loads(setup["saved"][0][6]) == usage()


@pytest.mark.asyncio
async def test_b_cookie_slot_unknown(setup, monkeypatch):
    response(monkeypatch)
    await tracker.fetch_claude_ai_usage(prefer_db=False)
    assert setup["saved"][0][7] == ""
    assert json.loads(setup["saved"][0][6]) == usage()


@pytest.mark.asyncio
async def test_c_fresh_snapshot_clears_and_invalidates(setup):
    assert await tracker._clear_recovered_oauth_limit("test-key", usage(), datetime.now(timezone.utc))
    assert not setup["limited"]
    llm_key_provider.invalidate_key_cache.assert_called_once_with("test-key")
    model_registry.invalidate_registry_cache.assert_called_once()


@pytest.mark.asyncio
async def test_d_weekly_exhausted_stays(setup):
    assert not await tracker._clear_recovered_oauth_limit("test-key", usage(100), datetime.now(timezone.utc))
    assert setup["limited"]


@pytest.mark.asyncio
async def test_e_stale_snapshot_stays(setup):
    assert not await tracker._clear_recovered_oauth_limit("test-key", usage(), datetime.now(timezone.utc) - timedelta(minutes=31))
    assert setup["limited"]


@pytest.mark.asyncio
async def test_f_newer_429_stays(setup):
    fetched = datetime.now(timezone.utc)
    setup["updated_at"] = fetched + timedelta(seconds=1)
    assert not await tracker._clear_recovered_oauth_limit("test-key", usage(), fetched)
    assert setup["limited"]


@pytest.mark.asyncio
async def test_g_failed_fetch_never_clears_and_is_cached(setup, monkeypatch):
    get = response(monkeypatch, 429)
    clear = AsyncMock()
    monkeypatch.setattr(tracker, "_clear_recovered_oauth_limit", clear)
    await tracker.collect_account_oauth_usage()
    await tracker.collect_account_oauth_usage()
    clear.assert_not_called()
    assert get.await_count == 1


@pytest.mark.asyncio
async def test_h_cookie_return_fields_preserved(setup, monkeypatch):
    response(monkeypatch)
    result = await tracker.fetch_claude_ai_usage(prefer_db=False)
    assert result["source"] == "claude_ai_api"
    assert result["fetched_at"]
    for key, value in usage().items():
        assert result[key] == value


@pytest.mark.asyncio
async def test_unknown_limit_timestamp_stays(setup):
    setup["updated_at"] = None
    assert not await tracker._clear_recovered_oauth_limit("test-key", usage(), datetime.now(timezone.utc))


@pytest.mark.asyncio
async def test_failed_save_never_clears(setup, monkeypatch):
    response(monkeypatch)
    monkeypatch.setattr(tracker, "_save_claude_max_snapshot", AsyncMock(return_value=False))
    clear = AsyncMock()
    monkeypatch.setattr(tracker, "_clear_recovered_oauth_limit", clear)
    await tracker.collect_account_oauth_usage()
    clear.assert_not_called()


@pytest.mark.asyncio
async def test_cookie_explicit_slot(setup, monkeypatch):
    response(monkeypatch)
    monkeypatch.setenv("CLAUDE_SESSION_ACCOUNT_SLOT", "2")
    await tracker.fetch_claude_ai_usage(prefer_db=False)
    assert setup["saved"][0][7] == "2"


@pytest.mark.asyncio
async def test_fetch_exception_cached_without_clear(setup, monkeypatch, caplog):
    get = AsyncMock(side_effect=httpx.ConnectTimeout("test"))
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    clear = AsyncMock()
    monkeypatch.setattr(tracker, "_clear_recovered_oauth_limit", clear)
    await tracker.collect_account_oauth_usage()
    await tracker.collect_account_oauth_usage()
    clear.assert_not_called()
    assert get.await_count == 1
    assert "ConnectTimeout" in caplog.text


@pytest.mark.asyncio
async def test_clear_sql_failure_keeps_saved_collection(setup, monkeypatch, caplog):
    response(monkeypatch)
    original = tracker.get_pool

    class Broken:
        def acquire(self):
            raise RuntimeError("test")

    async def save(*args, **kwargs):
        saved = await real_save(*args, **kwargs)
        monkeypatch.setattr(tracker, "get_pool", lambda: Broken())
        return saved

    real_save = tracker._save_claude_max_snapshot
    monkeypatch.setattr(tracker, "_save_claude_max_snapshot", save)
    await tracker.collect_account_oauth_usage()
    assert len(setup["saved"]) == 1
    assert "oauth_limit_clear_failed type=RuntimeError" in caplog.text
    assert setup["limited"]
    monkeypatch.setattr(tracker, "get_pool", original)
