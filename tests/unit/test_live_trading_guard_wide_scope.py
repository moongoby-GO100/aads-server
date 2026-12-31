"""넓은 승인 범위와 사용 기록의 회귀 검사 (실 DB 사용 안 함)."""
import asyncio

from app.core import db_pool
from app.services import live_trading_guard as guard


class FakePool:
    def __init__(self, scope=None):
        self.scope = scope
        self.query = self.args = self.update = self.update_args = None

    async def fetchrow(self, query, *args):
        self.query, self.args = query, args
        if self.scope == "goal" and not args[5]:
            return None
        if self.scope:
            return {"id": "00000000-0000-0000-0000-000000000001", "scope": self.scope,
                    "used": 2, "max_executions": 100}
        return None

    async def execute(self, query, *args):
        self.update, self.update_args = query, args
        return "UPDATE 1"


def run_guard(monkeypatch, pool, risk="high"):
    async def goals(_session):
        return ["goal-1"]

    monkeypatch.setattr(db_pool, "get_pool", lambda: pool)
    monkeypatch.setattr(guard, "_active_goal_ids", goals)
    inp = {"project": "GO100", "command": "cat /tmp/example"}
    result = asyncio.run(guard.is_approved("run_remote_command", inp, "session-1", risk))
    return result, guard._target_key(inp)


def test_critical_cannot_use_goal_scope(monkeypatch):
    pool = FakePool("goal")
    result, _ = run_guard(monkeypatch, pool, "critical")
    assert result is False
    assert "OR ($6 AND approval_scope->>'scope' = 'goal'" in pool.query
    assert pool.args[5] is False
    assert pool.update is None


def test_project_requires_current_nonempty_target(monkeypatch):
    pool = FakePool("project")
    result, target = run_guard(monkeypatch, pool)
    project = pool.query.split("approval_scope->>'scope' = 'project'", 1)[1].split(")\n              )", 1)[0]
    assert "COALESCE(approval_scope->>'target', '') <> ''" in project
    assert "approval_scope->>'target' = $5" in project
    assert pool.args[4] == target
    assert result is True


def test_usage_update_records_actor_and_caps_history(monkeypatch):
    pool = FakePool("project")
    log_calls = []

    class FakeLogger:
        def info(self, message, *args):
            log_calls.append((message, args))

    monkeypatch.setattr(guard, "logger", FakeLogger())
    result, target = run_guard(monkeypatch, pool)
    assert result is True
    assert pool.update_args[1:] == ("session-1", target, "run_remote_command")
    for field in ("last_used_by", "last_used_at", "last_used_target", "last_used_tool", "used_log"):
        assert field in pool.update
    assert "ORDER BY ord DESC LIMIT 20" in pool.update
    assert len(log_calls) == 1
    message, args = log_calls[0]
    assert message.startswith("approval_used id=")
    assert args[2:5] == ("session-1", "run_remote_command", target)
    assert args[5] == 3  # FakePool returns used=2, so this is the updated count.


def test_existing_scope_conditions_unchanged(monkeypatch):
    pool = FakePool()
    run_guard(monkeypatch, pool)
    assert "work_key = $1" in pool.query
    assert "OR (approval_scope->>'scope' = 'mission'\n                     AND requested_by = $2 AND action_type = $3\n                     AND approval_scope->>'target' = $5\n                     AND COALESCE(approval_scope->>'file_fp', '') IN ('', $8))" in pool.query
    assert "OR ($6 AND approval_scope->>'scope' = 'session'\n                     AND requested_by = $2 AND action_type = $3\n                     AND COALESCE(approval_scope->>'file_fp', '') IN ('', $8))" in pool.query
