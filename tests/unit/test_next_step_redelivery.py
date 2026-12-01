"""Expired automatic proposals must not be delivered a second time."""
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import chat_service
from tests.unit.test_deferred_reaction_stale_jobs import _QueueFakes, _job, _patch


@pytest.mark.asyncio
@pytest.mark.parametrize("key, expected", [
    ("next_step:auto:session:proposal", "failed"),
    ("next_step:approval:session:proposal", "claimed"),
    ("runner_terminal:job:done", "claimed"),
])
async def test_expired_claim_respects_reaction_kind(monkeypatch, key, expected):
    class Store:
        status = "claimed"
        error = None
        attempts = 1

        def acquire(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        def transaction(self):
            return self

        async def execute(self, query, *_args):
            if "auto next_step lease expired; not redelivered" in query:
                assert "status = 'claimed' AND lease_expires_at <= NOW()" in query
                assert "dedupe_key NOT LIKE 'next_step:approval:%'" in query
                if key.startswith("next_step:") and not key.startswith("next_step:approval:"):
                    self.status = "failed"
                    self.error = "auto next_step lease expired; not redelivered"

        async def fetch(self, query, *_args):
            assert "q.dedupe_key NOT LIKE 'next_step:%'" in query
            assert "q.dedupe_key LIKE 'next_step:approval:%'" in query
            if self.status == "failed":
                return []
            self.attempts += 1
            return [{"id": str(uuid.uuid4()), "session_id": str(uuid.uuid4()),
                     "system_message": "continue", "ohvis_task_id": None,
                     "attempts": self.attempts, "runner_job_id": None, "dedupe_key": key}]

    store = Store()
    trigger = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(chat_service, "get_pool", lambda: store)
    monkeypatch.setattr(chat_service, "_is_local_active_api_slot", lambda: True)
    monkeypatch.setattr(chat_service, "_find_stale_approval_job_status", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_service, "trigger_ai_reaction", trigger)
    assert await chat_service._process_deferred_reactions_once() == (expected == "claimed")
    assert store.status == expected
    assert trigger.await_count == (expected == "claimed")
    if expected == "failed":
        assert store.error == "auto next_step lease expired; not redelivered"
        assert store.attempts == 1


@pytest.mark.asyncio
async def test_automatic_proposal_with_done_job_is_skipped(monkeypatch):
    fakes = _QueueFakes("[시스템] runner-2c6c10dd 승인", "next_step:auto:s:k",
                        [_job("runner-2c6c10dd", "done")])
    service, trigger = _patch(monkeypatch, fakes)
    assert await service._process_deferred_reactions_once() == 0
    trigger.assert_not_awaited()
    assert fakes.skipped()[0][2] == "stale_jobs: runner-2c6c10dd=done"
