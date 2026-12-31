from unittest.mock import AsyncMock

import pytest

from app.api import pipeline_runner as runner


class Conn:
    def __init__(self, parent, logs=None):
        self.parent = parent
        self.row = {"job_id": "runner-child", "depends_on": "runner-parent", "logs": logs or []}
        self.calls = []

    async def fetch(self, *_args):
        return [self.row]

    async def fetchrow(self, sql, *args):
        if sql.lstrip().startswith("SELECT"):
            return self.parent
        self.calls.append((sql, args))
        return {"job_id": "runner-child"}

    async def fetchval(self, *_args):
        return None

    async def execute(self, sql, *args):
        self.calls.append((sql, args))


@pytest.fixture(autouse=True)
def _no_goal_reconcile(monkeypatch):
    from app.services import pipeline_runner_service
    monkeypatch.setattr(pipeline_runner_service, "_reconcile_job_goal_links", AsyncMock(), raising=False)


def _parent(status, phase, error):
    return {"status": status, "phase": phase, "error_detail": error}


@pytest.mark.asyncio
@pytest.mark.parametrize("phase,error", [("cancelled", None), ("dedup_blocked", "duplicate"), (None, None)])
async def test_withdrawn_parent_releases_explicit_child(phase, error):
    conn = Conn(_parent("cancelled", phase, error))
    assert await runner.promote_next_queued(conn, "AADS") == "runner-child"
    sql = " ".join(call[0] for call in conn.calls)
    assert "depends_on = NULL" in sql and "status = 'cancelled'" not in sql
    assert "pipeline_new_job" in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("status,phase,error", [
    ("error", "error", "build_fail"), ("rejected", "rejected", None), ("rejected_done", "rejected_done", None),
    ("cancelled", "blocked_dependency", "blocked_dependency: parent x is error"),
    ("cancelled", "no_changes", "no_changes: nothing"),
])
async def test_failed_parent_still_cancels_explicit_child(status, phase, error):
    conn = Conn(_parent(status, phase, error))
    assert await runner.promote_next_queued(conn, "AADS") is None
    sql = " ".join(call[0] for call in conn.calls)
    assert "phase = 'blocked_dependency'" in sql and "depends_on = NULL" not in sql


@pytest.mark.asyncio
async def test_auto_dependency_keeps_requeue_path():
    conn = Conn(_parent("cancelled", "cancelled", None), logs=[{"event": "file_conflict_auto_dependency"}])
    assert await runner.promote_next_queued(conn, "AADS") == "runner-child"
    assert "file_conflict_dependency_requeued" in " ".join(call[0] for call in conn.calls)
