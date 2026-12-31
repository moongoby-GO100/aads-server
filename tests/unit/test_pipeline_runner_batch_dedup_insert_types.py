from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api import pipeline_runner as runner


SESSION = "11111111-1111-1111-1111-111111111111"
TENANT = "22222222-2222-2222-2222-222222222222"
CONTEXT = {"tenant": {"id": TENANT}}


@pytest.mark.asyncio
async def test_batch_active_duplicate_has_typed_jsonb_parameters_and_returns_blocked(monkeypatch):
    from app.core import db_pool
    from app.services import goal_autolink, goal_failure_retry, goal_submit_gate

    statements = []

    class Conn:
        @asynccontextmanager
        async def transaction(self):
            yield

        async def fetchval(self, *_args):
            return TENANT

        async def execute(self, sql, *args):
            statements.append((sql, args))

    conn = Conn()

    @asynccontextmanager
    async def acquire():
        yield conn

    monkeypatch.setattr(db_pool, "get_pool", lambda: SimpleNamespace(acquire=acquire))
    monkeypatch.setattr(goal_submit_gate, "evaluate_submit_goal_pair", AsyncMock(return_value=SimpleNamespace(
        allowed=True, goal_id=None, milestone_id=None, warning=None, bind_source=None,
    )))
    monkeypatch.setattr(goal_autolink, "enforce_submission_binding", AsyncMock())
    monkeypatch.setattr(goal_failure_retry, "check_resubmit_cap", AsyncMock(return_value=(False, None)))
    monkeypatch.setattr(runner, "_run_batch_mockup_gate", AsyncMock())
    monkeypatch.setattr(runner, "acquire_title_locks", AsyncMock())
    monkeypatch.setattr(runner, "apply_design_gate", AsyncMock(side_effect=lambda _c, _t, instruction: (instruction, None)))
    monkeypatch.setattr(runner, "_resolve_milestone_order", AsyncMock(return_value=(0, 0, 0)))
    monkeypatch.setattr(runner, "_get_model_for_size", AsyncMock(return_value="test-model"))
    monkeypatch.setattr(runner, "_find_active_duplicate", AsyncMock(return_value={
        "job_id": "runner-existing", "status": "running", "phase": "executing",
    }))
    monkeypatch.setattr(runner, "_store_runner_effort", AsyncMock())
    monkeypatch.setattr(runner.runner_repeat_guard, "repeat_guard_enabled", lambda: False)
    monkeypatch.setattr(runner, "_enforce_owner_resolved_gate", lambda *_args, **_kwargs: None)

    req = runner.BatchSubmitRequest(
        project="AADS",
        session_id=SESSION,
        parallel_group="batch-test",
        jobs=[{"key": "one", "instruction": "TARGET_FILES: app/example.py\n수정 요청"}],
    )
    result = await runner.submit_batch(req, CONTEXT)

    dedup_insert = next(sql for sql, _args in statements if "INSERT INTO pipeline_jobs" in sql)
    assert "'existing_job_id', $15::text" in dedup_insert
    assert "'parallel_scope', $16::text" in dedup_insert
    assert result["jobs"][0]["status"] == "dedup_blocked"
    assert result["jobs"][0]["skipped"] is True
    assert "runner-existing" in result["jobs"][0]["reason"]
