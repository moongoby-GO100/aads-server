"""모델 선택기와 채팅 설정의 기존 응답 및 저장 계약."""
from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from app.api import llm_models
from app.services.model_registry import annotate_latest


@pytest.mark.asyncio
async def test_selector_timestamps_and_full_response(monkeypatch):
    seen = datetime(2026, 12, 4, 4, 47, tzinfo=timezone.utc)
    rows = [
        {"provider": "anthropic", "model_id": "claude-fable-5-2", "is_active": True,
         "first_seen_at": seen, "last_verified_at": "2026-12-04T05:00:00+00:00",
         "metadata": {"extra": "preserved in full"}},
        {"provider": "openai", "model_id": "gpt-6", "is_active": True,
         "first_seen_at": None},
    ]
    original = deepcopy(rows)
    monkeypatch.setattr(llm_models, "list_registered_models", AsyncMock(return_value=rows))

    selector = await llm_models.list_llm_models(provider=None, active_only=False, view="selector")
    assert selector["models"][0]["first_seen_at"] == seen.isoformat()
    assert selector["models"][0]["last_verified_at"] == "2026-12-04T05:00:00+00:00"
    assert selector["models"][1]["first_seen_at"] is None
    assert selector["models"][1]["last_verified_at"] is None

    full = await llm_models.list_llm_models(provider=None, active_only=False, view="full")
    assert full == {"models": annotate_latest(original), "total": 2}
    assert rows == original


@pytest.mark.asyncio
async def test_put_preserves_preferences_for_unsubmitted_models(monkeypatch):
    class Connection:
        def __init__(self):
            self.rows = {"openai:disabled": {
                "preference_key": "openai:disabled", "provider": "openai", "model_id": "disabled",
                "display_order": 9, "is_hidden": True, "is_favorite": True, "is_pinned": False,
                "updated_at": None, "updated_by": "previous",
            }}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def acquire(self):
            return self

        def transaction(self):
            return self

        async def execute(self, sql, *args):
            assert "DELETE" not in sql.upper()
            assert "INSERT INTO chat_model_preferences" in sql
            key, provider, model_id, order, hidden, favorite, pinned = args
            self.rows[key] = {"preference_key": key, "provider": provider, "model_id": model_id,
                              "display_order": order, "is_hidden": hidden, "is_favorite": favorite,
                              "is_pinned": pinned, "updated_at": None, "updated_by": "settings_ui"}

        async def fetch(self, sql):
            return list(self.rows.values())

    conn = Connection()
    old = deepcopy(conn.rows["openai:disabled"])
    monkeypatch.setattr(llm_models, "get_pool", lambda: conn)
    monkeypatch.setattr(llm_models, "_ensure_chat_model_preferences_table", AsyncMock())
    result = await llm_models.update_chat_model_preferences([
        llm_models.ChatModelPreferenceInput(provider="openai", model_id="gpt-6", display_order=1)
    ])
    assert conn.rows["openai:disabled"] == old
    assert result["ok"] is True and result["total"] == 2
    assert old in result["preferences"]
