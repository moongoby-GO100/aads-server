"""자동 입력의 임대 보호와 기존 사람 지시 보호를 실제 스트림 진입점에서 검증한다."""
import json
from unittest.mock import AsyncMock

import pytest

from tests.unit import test_ceo_instruction_guard as guard
from tests.unit.test_ceo_instruction_guard import ExecutionCreated, OLD, NEW, RUNNER, SID, send

pytestmark = pytest.mark.asyncio
harness = guard.harness


@pytest.fixture
def admission_harness(harness):
    db, ns = harness
    db.interrupts = []
    return db, ns


@pytest.mark.parametrize("intent", ["system_trigger", "auto_reaction"])
async def test_live_automatic_turn_defers_once(admission_harness, intent):
    db, ns = admission_harness
    db.turn["lease_live"] = True
    db.fetchrow = AsyncMock(wraps=db.fetchrow)
    before = db.turn.copy()
    chunks = await send(ns, RUNNER, intent)
    sql, session_id = db.fetchrow.await_args.args
    assert "te.lease_expires_at > NOW()" in sql and session_id == SID
    assert db.current == OLD and db.status == "running"
    assert db.turn == before and db.writes == []
    assert db.queue == [RUNNER]
    assert json.loads(chunks[0][6:])["type"] == "deferred"
    ns["_mr"].ensure_loaded.assert_not_awaited()


@pytest.mark.parametrize("lease_live", [False, None], ids=["expired", "missing"])
async def test_expired_or_absent_lease_allows_automatic_input(admission_harness, lease_live):
    db, ns = admission_harness
    db.turn["lease_live"] = lease_live
    await send(ns, RUNNER)
    assert db.current == NEW and db.status == "interrupted"
    assert db.queue == []


async def test_human_can_replace_live_automatic_turn(admission_harness):
    db, ns = admission_harness
    db.turn["lease_live"] = True
    await send(ns, "새 지시", None)
    assert db.current == NEW and db.status == "interrupted"
    assert db.queue == []


@pytest.mark.parametrize("lease_live", [True, False, None])
async def test_human_turn_remains_protected(admission_harness, lease_live):
    db, ns = admission_harness
    db.turn.update(intent=None, content="대표님 지시", lease_live=lease_live)
    await send(ns, RUNNER)
    assert db.current == OLD and db.status == "running"
    assert db.queue == [RUNNER] and db.writes == []


async def test_claimed_input_waits_without_duplicate_then_proceeds(admission_harness):
    db, ns = admission_harness
    db.turn["lease_live"] = True
    db.queue.append(RUNNER)
    ns["_resolve_auto_reaction_model_override"] = AsyncMock(return_value=None)
    ns["with_background_completion"] = lambda stream, sid: stream
    consume = ns["_consume_internal_reaction_stream"]
    with pytest.raises(ns["_AutoReactionDeferred"]):
        await consume(str(SID), RUNNER, already_queued=True)
    assert db.queue == [RUNNER] and db.writes == []
    ns["_resolve_auto_reaction_model_override"].assert_not_awaited()
    db.status = "completed"
    with pytest.raises(ExecutionCreated):
        await consume(str(SID), RUNNER, already_queued=True)
    assert db.current == NEW and db.queue == [RUNNER]
