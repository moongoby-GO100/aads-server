"""Regression tests for actionable memory consolidation failures."""

from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_consolidation_error_logs_exception_type_stage_and_nonempty_detail(monkeypatch):
    from app.core import memory_gc

    events = []

    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    class Connection:
        def transaction(self):
            return Transaction()

        async def execute(self, query, *_args):
            if "ALTER TABLE tool_results_archive" in query:
                return "ALTER TABLE"
            raise RuntimeError()

    class Acquire:
        async def __aenter__(self):
            return Connection()

        async def __aexit__(self, *_exc):
            return False

    pool = SimpleNamespace(acquire=lambda: Acquire())
    monkeypatch.setattr(
        memory_gc,
        "logger",
        SimpleNamespace(error=lambda event, **fields: events.append((event, fields))),
    )

    result = await memory_gc.consolidate_memory_facts(pool)

    assert result["boosted"] == 0
    assert len(events) == 1
    event, fields = events[0]
    assert event == "memory_consolidation_error"
    assert fields["stage"] == "referenced_fact_boost"
    assert fields["error_type"] == "RuntimeError"
    assert fields["error"]

