"""Goal status detail serialization and its existing response contract."""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

import pytest

from app.services.goal_manager import GoalStateMachine


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *_args):
        pass


class _Conn:
    def __init__(self, goal, milestone):
        self.goal = goal
        self.milestone = milestone

    def acquire(self):
        return _Acquire(self)

    async def fetchrow(self, sql, *_args):
        for column in ("updated_at", "deadline", "priority_order", "owner_role_key",
                       "owner_session_id", "cost_limit_usd", "cost_spent_usd", "paused_by"):
            assert column in sql
        return self.goal

    async def fetch(self, sql, *_args):
        if "FROM milestones" in sql:
            for column in ("description", "owner_role_key", "owner_session_id", "due_date",
                           "dispatch_note", "updated_at"):
                assert f"m.{column}" in sql
            return [self.milestone]
        assert "FROM goal_task_links" in sql
        return []


@pytest.mark.parametrize("populated", [True, False])
def test_goal_status_detail_fields_and_existing_contract(monkeypatch, populated):
    timestamp = datetime(2026, 12, 21, 10, 30, tzinfo=timezone.utc)
    session = UUID("11111111-1111-1111-1111-111111111111")
    value = lambda item: item if populated else None
    goal = {
        "id": "goal-1", "project": "AADS", "title": "Goal", "priority": "P1",
        "status": "active", "description": "Goal description", "success_criteria": None,
        "progress": Decimal("0.5"), "created_at": value(timestamp),
        "updated_at": value(timestamp), "completed_at": value(timestamp),
        "deadline": value(timestamp), "paused_at": value(timestamp),
        "paused_reason": value("review"), "paused_by": value("ceo"),
        "priority_order": value(0), "owner_role_key": value("owner"),
        "owner_session_id": value(session), "cost_limit_usd": value(Decimal("12.50")),
        "cost_spent_usd": value(Decimal("0")),
    }
    milestone = {
        "id": "milestone-1", "title": "Milestone", "sequence_order": 1,
        "status": "pending", "auto_advance": True, "completion_criteria": "Done",
        "completion_checklist": None, "started_at": None, "completed_at": None,
        "description": value("Detail"), "owner_role_key": value("owner"),
        "owner_session_id": value(session), "due_date": value(timestamp),
        "dispatch_note": value("Dispatch"), "updated_at": value(timestamp),
    }
    conn = _Conn(goal, milestone)
    machine = GoalStateMachine()

    async def pool():
        return conn

    async def columns(_conn):
        return set()

    async def activity(_conn, _ids):
        return {"goal-1": {"activity": None, "runners": {}}}

    monkeypatch.setattr(machine, "_pool", pool)
    monkeypatch.setattr("app.services.goal_manager.link_optional_columns", columns)
    monkeypatch.setattr("app.services.goal_activity.activity_for_goals", activity)
    result = asyncio.run(machine.get_goal_status("goal-1"))

    for key in ("created_at", "updated_at", "completed_at", "deadline", "paused_at"):
        assert result[key] == value(timestamp.isoformat())
    assert result["paused_by"] == value("ceo")
    assert result["priority_order"] == value(0)
    assert result["owner_role_key"] == value("owner")
    assert result["owner_session_id"] == value(str(session))
    assert result["cost_limit_usd"] == value(12.5)
    assert result["cost_spent_usd"] == value(0.0)
    assert {key: result[key] for key in (
        "goal_id", "project", "title", "priority", "status", "goal_paused",
        "goal_paused_reason", "description", "success_criteria", "progress",
        "milestones_total", "milestones_completed", "activity",
    )} == {
        "goal_id": "goal-1", "project": "AADS", "title": "Goal", "priority": "P1",
        "status": "active", "goal_paused": populated, "goal_paused_reason": value("review"),
        "description": "Goal description", "success_criteria": "Goal description",
        "progress": 0.5, "milestones_total": 1, "milestones_completed": 0, "activity": None,
    }
    assert result["milestones"] == [{
        "id": "milestone-1", "title": "Milestone", "sequence": 1, "status": "pending",
        "current_runner": None, "auto_advance": True, "completion_criteria": "Done",
        "started_at": None, "completed_at": None, "tasks": [],
        "description": value("Detail"), "owner_role_key": value("owner"),
        "owner_session_id": value(str(session)), "due_date": value(timestamp.isoformat()),
        "dispatch_note": value("Dispatch"), "updated_at": value(timestamp.isoformat()),
    }]
