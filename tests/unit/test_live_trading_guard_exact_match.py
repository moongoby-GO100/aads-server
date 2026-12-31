"""승인 카드 발급, 조회, 소비를 실제 게이트 함수로 검증한다."""
import hashlib
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from app.core import db_pool
from app.services import live_trading_guard as guard
from app.services import next_step_proposals, session_auto_approve_policy

SESSION = "session-1234"
REMOTE = "run_remote_command"
PREFIX = "task " + "가" * 400


class CardPool:
    def __init__(self):
        self.pending = {}
        self.lookup = None
        self.update = None
        self.status = "UPDATE 1"

    @asynccontextmanager
    async def acquire(self):
        yield self

    async def fetchval(self, sql, *args):
        if sql.startswith("SELECT id::text"):
            return self.pending.get(args[0])
        assert "INSERT INTO agent_permission_requests" in sql
        card_id = str(len(self.pending) + 1)
        self.pending[args[1]] = card_id
        self.summary, self.scope = args[3], args[5]
        return card_id

    async def fetchrow(self, sql, *args):
        self.lookup = args[0]
        return {"id": "card", "used": 0, "max_executions": 1, "scope": "single"}

    async def execute(self, sql, *args):
        self.update = " ".join(sql.split())
        return self.status


@pytest.fixture
def pool(monkeypatch):
    db = CardPool()
    monkeypatch.setattr(db_pool, "get_pool", lambda: db)
    monkeypatch.setattr(guard, "_active_goal_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(next_step_proposals, "_current_bubble_id", AsyncMock(return_value=None))
    monkeypatch.setattr(session_auto_approve_policy, "try_apply_policy", AsyncMock())
    return db


async def issue(tool, inputs):
    return await guard.request_approval(tool, inputs, "검토", session_id=SESSION, tenant_id="tenant")


@pytest.mark.parametrize(("tool", "base", "change"), [
    (REMOTE, {"command": PREFIX + " --dry-run"}, {"command": PREFIX + " --execute"}),
    (REMOTE, {"command": PREFIX, "project": "AADS"}, {"project": "GO100"}),
    (REMOTE, {"command": "echo 'abc'"}, {"command": 'echo "abc"'}),
    (REMOTE, {"command": "echo abc"}, {"command": "echo  abc"}),
    (REMOTE, {"command": "echo abc"}, {"command": "echo ABC"}),
    (REMOTE, {"command": "echo abc", "extra": 1}, {"extra": 2}),
    ("patch_remote_file", {"path": "a.py", "old_string": "a", "new_string": "b"}, {"new_string": "c"}),
    ("patch_remote_file", {"path": "a.py", "old_string": "a", "new_string": "b"}, {"old_string": "c"}),
    ("write_remote_file", {"path": "a.py", "content": "a"}, {"content": "b"}),
])
async def test_distinct_inputs_get_distinct_pending_cards(pool, tool, base, change):
    first = await issue(tool, base)
    second = await issue(tool, {**base, **change})
    assert first and second and first != second
    assert len(pool.pending) == 2


async def test_order_and_executor_ids_do_not_change_key(pool):
    inputs = {"command": PREFIX, "extra": {"z": 1, "a": 2}, "session_id": "s1", "tenant_id": "t1"}
    reordered = {"tenant_id": "t2", "extra": {"a": 2, "z": 1}, "command": PREFIX, "session_id": "s2"}
    assert await issue(REMOTE, inputs) == await issue(REMOTE, reordered)
    assert len(pool.pending) == 1
    assert await guard.is_approved(REMOTE, reordered, SESSION)
    assert pool.lookup == next(iter(pool.pending))
    assert len(pool.lookup.rsplit(":", 1)[1]) == 64


@pytest.mark.parametrize("value", [object(), {1, 2}, float("nan"), {1: "x"}, ("a",), "\ud800"])
async def test_ambiguous_inputs_fail_closed(pool, value):
    inputs = {"command": "echo abc", "extra": value}
    assert await issue(REMOTE, inputs) is None
    assert await guard.is_approved(REMOTE, inputs, SESSION) is False
    assert not pool.pending and pool.lookup is None


def test_raw_target_uses_full_text():
    assert guard._target_key({"command": PREFIX + "a"}) != guard._target_key({"command": PREFIX + "b"})


@pytest.mark.parametrize(("status", "expected"), [("UPDATE 0", False), ("UPDATE 1", True), ("UPDATE 2", False)])
async def test_consume_requires_exactly_one_row(pool, status, expected):
    pool.status = status
    assert await guard.is_approved(REMOTE, {"command": "echo abc"}, SESSION) is expected
    where = pool.update.split("WHERE id", 1)[1]
    assert "decision = 'approved'" in where
    assert "expires_at > clock_timestamp()" in where
    assert "COALESCE((approval_scope->>'used')::int, 0) < max_executions" in where


@pytest.fixture
def gates(monkeypatch):
    monkeypatch.setattr(guard, "_ENABLED", True)
    monkeypatch.setattr(guard, "approval_relax_enabled", lambda: False)
    approved = AsyncMock(return_value=False)
    goal = AsyncMock(return_value=None)
    request = AsyncMock(return_value="pending")
    monkeypatch.setattr(guard, "is_approved", approved)
    monkeypatch.setattr(guard, "goal_policy_allows", goal)
    monkeypatch.setattr(guard, "request_approval", request)
    return approved, goal, request


@pytest.mark.parametrize("suffix", ["'private", '"private', "private\\"])
async def test_invalid_command_stops_before_all_approval_paths(gates, suffix):
    command = "rm live_trading.py " + suffix
    result = json.loads(await guard.check(REMOTE, {"command": command, "session_id": SESSION}))
    assert result["error"] == "command_parse_failed" and result["blocked"] is True
    assert "private" not in result["message"]
    for gate in gates:
        gate.assert_not_called()


@pytest.mark.parametrize("allow", ["approval", "goal", "pending"])
async def test_valid_command_follows_approval_flow(gates, allow):
    approved, goal, request = gates
    approved.return_value = allow == "approval"
    goal.return_value = "goal" if allow == "goal" else None
    result = await guard.check(REMOTE, {"command": "rm 'live_trading.py'", "session_id": SESSION})
    approved.assert_awaited_once()
    assert goal.await_count == int(allow != "approval")
    assert request.await_count == int(allow == "pending")
    if allow == "pending":
        assert json.loads(result)["request_id"] == "pending"
    else:
        assert result is None


def confirmation(inputs):
    payload = json.dumps(inputs, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()[:12]


async def test_scheduled_card_keeps_schedule_key_and_shows_input_confirmation(pool):
    inputs = {"command": PREFIX, "project": "AADS"}
    scope = {"job_id": "job", "command_sha256": hashlib.sha256(PREFIX.encode()).hexdigest()}
    await guard.request_approval(
        REMOTE, inputs, "예약", session_id=SESSION, tenant_id="tenant", scheduled_scope=scope,
    )
    binding = json.dumps(scope, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(f"{SESSION}:{REMOTE}:{binding}".encode()).hexdigest()
    assert list(pool.pending) == ["schedule:" + digest]
    assert pool.summary.endswith(f"확인값 {confirmation(inputs)})")


@pytest.mark.parametrize("size", [399, 400, 401, 520])
async def test_card_truncation_boundary(pool, size):
    command = ("가" * 400 + "비공개" * 40)[:size]
    inputs = {"command": command}
    await issue(REMOTE, inputs)
    expected = "[실매매] 검토\n" + command[:400]
    if size > 400:
        expected += f"\n… (전체 {size}자 중 앞 400자만 표시, 확인값 {confirmation(inputs)})"
    assert pool.summary == expected
    assert "비공개" not in pool.scope


@pytest.mark.parametrize(("tool", "change"), [
    ("patch_remote_file", {"old_string": "private-old", "new_string": "private-new"}),
    ("write_remote_file", {"content": "private-body"}),
])
async def test_card_marks_hidden_edits_without_storing_them(pool, tool, change):
    inputs = {"file_path": "a.py", **change}
    await issue(tool, inputs)
    assert pool.summary.endswith(f"\n변경 내용은 표시되지 않음, 확인값 {confirmation(inputs)}")
    assert "private" not in pool.summary + pool.scope
