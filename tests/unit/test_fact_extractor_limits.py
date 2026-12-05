"""Fact extraction limits and observability without a database or LLM."""
import importlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

import app.core.anthropic_client as client
import app.core.db_pool as db_pool
import app.services.fact_extractor as fe


@pytest.fixture(autouse=True)
def config(monkeypatch):
    monkeypatch.delenv("FACT_EXTRACTOR_MAX_FACTS", raising=False)
    monkeypatch.delenv("FACT_EXTRACTOR_SKIP_CATEGORIES", raising=False)
    importlib.reload(fe)
    yield
    monkeypatch.undo()
    importlib.reload(fe)


def facts(*categories):
    return [{"category": category, "subject": str(i), "detail": "detail"}
            for i, category in enumerate(categories)]


class FakeConnection:
    def __init__(self):
        self.inserts = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def execute(self, query, *args):
        self.inserts.append(args)


@pytest.mark.asyncio
async def test_save_limit_and_skipped_categories(monkeypatch):
    conn = FakeConnection()
    monkeypatch.setattr(db_pool, "get_pool", lambda: SimpleNamespace(acquire=lambda: conn))
    monkeypatch.setattr(fe, "_embed_facts", AsyncMock())
    monkeypatch.setattr(fe, "_update_knowledge_graph", AsyncMock())
    saved = await fe._save_facts(facts("file_change", "decision", "config_change", "error_resolution", "decision"), "", None, None)
    assert [item["category"] for item in saved] == ["decision", "error_resolution"]
    assert len(conn.inserts) == 2


@pytest.mark.asyncio
async def test_five_eligible_facts_save_only_two(monkeypatch):
    conn = FakeConnection()
    monkeypatch.setattr(db_pool, "get_pool", lambda: SimpleNamespace(acquire=lambda: conn))
    monkeypatch.setattr(fe, "_embed_facts", AsyncMock())
    monkeypatch.setattr(fe, "_update_knowledge_graph", AsyncMock())
    saved = await fe._save_facts(facts(*(["decision"] * 5)), "", None, None)
    assert len(saved) == len(conn.inserts) == 2
    print("호출당 최대 저장 건수: 변경 전 5 → 변경 후 2 (5건 반환, 2건 저장)")


@pytest.mark.asyncio
@pytest.mark.parametrize("skip,limit,returned,expected_categories", [
    (None, None, ["file_change", "decision", "config_change", "error_resolution", "decision"], ["decision", "error_resolution", "decision"]),
    ("", "5", ["file_change", "config_change", "timeline_event"], ["file_change", "config_change", "timeline_event"]),
    (None, "3", [], []),
])
async def test_prompt_filter_and_completion_log(monkeypatch, skip, limit, returned, expected_categories):
    if skip is not None:
        monkeypatch.setenv("FACT_EXTRACTOR_SKIP_CATEGORIES", skip)
    if limit is not None:
        monkeypatch.setenv("FACT_EXTRACTOR_MAX_FACTS", limit)
    importlib.reload(fe)
    model = AsyncMock(return_value=SimpleNamespace(content=[SimpleNamespace(text=json.dumps(facts(*returned)))]))
    monkeypatch.setattr(client, "call_llm_messages_with_fallback", model)
    save = AsyncMock(side_effect=lambda items, *args: items[:fe._MAX_FACTS_PER_TURN])
    monkeypatch.setattr(fe, "_save_facts", save)
    with capture_logs() as logs:
        saved = await fe.extract_facts("user", "a" * 50, "session-id")
    prompt = model.await_args.kwargs["messages"][0]["content"]
    assert f"최대 {limit or 2}건" in prompt
    for category in ("file_change", "config_change", "timeline_event"):
        assert (f"- {category}:" in prompt) == (skip == "")
    if expected_categories:
        assert [f["category"] for f in save.await_args.args[0]] == expected_categories
    else:
        save.assert_not_awaited()
    event = next(log for log in logs if log["event"] == "fact_extraction_complete")
    assert (event["returned_count"], event["skipped_count"], event["saved_count"]) == (
        len(returned), len(returned) - len(expected_categories), len(saved)
    )


@pytest.mark.asyncio
async def test_env_limit_override_applies_to_save(monkeypatch):
    monkeypatch.setenv("FACT_EXTRACTOR_MAX_FACTS", "3")
    importlib.reload(fe)
    conn = FakeConnection()
    monkeypatch.setattr(db_pool, "get_pool", lambda: SimpleNamespace(acquire=lambda: conn))
    monkeypatch.setattr(fe, "_embed_facts", AsyncMock())
    monkeypatch.setattr(fe, "_update_knowledge_graph", AsyncMock())
    assert len(await fe._save_facts(facts(*(["decision"] * 5)), "", None, None)) == 3
