"""_deliver_answer: 끝까지 바쁜 세션에는 강제 배달하지 않고 지연 큐에 적재한다."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app.services import chat_service as cs
from app.services import session_relay as relay

O1 = "11111111-0000-0000-0000-000000000001"
O2 = "22222222-0000-0000-0000-000000000002"


class Env:
    def __init__(self):
        self.sent = []
        self.enq = AsyncMock(return_value="d1")
        self.defer_internal = AsyncMock()
        self.handoff = AsyncMock(return_value=False)
        self.active = 0
        self.max_active = 0


@pytest.fixture
def env(monkeypatch):
    e = Env()
    monkeypatch.setattr(relay, "_DELIVER_WAIT_SEC", 0.001)
    monkeypatch.setattr(relay, "_DELIVER_WAIT_TRIES", 3)
    monkeypatch.setattr(relay, "_DELIVER_LOCKS", {})
    monkeypatch.setattr(relay, "_relay_paused", AsyncMock(return_value=False))
    monkeypatch.setattr(relay, "_target_is_busy", AsyncMock(return_value=False))
    monkeypatch.setattr(cs, "_enqueue_deferred_reaction", e.enq, raising=False)
    monkeypatch.setattr(cs, "_defer_internal_turn_if_busy", e.defer_internal, raising=False)
    monkeypatch.setattr(cs, "handoff_internal_turn_if_standby", e.handoff, raising=False)
    monkeypatch.setattr(cs, "_resolve_auto_reaction_model_override",
                        AsyncMock(return_value=None), raising=False)

    async def fake_stream(**kw):
        e.sent.append(kw)
        e.active += 1
        e.max_active = max(e.max_active, e.active)
        await asyncio.sleep(0.05)
        e.active -= 1
        yield "x"

    monkeypatch.setattr(cs, "send_message_stream", fake_stream, raising=False)
    return e


def _busy(monkeypatch):
    monkeypatch.setattr(relay, "_target_is_busy", AsyncMock(return_value=True))


@pytest.mark.asyncio
async def test_a_busy_defers(env, monkeypatch):
    _busy(monkeypatch)
    assert await relay._deliver_answer(O1, "hi", relay_id="r1") is True
    env.enq.assert_awaited_once_with(O1, "hi")
    assert env.sent == []


@pytest.mark.asyncio
async def test_b_not_busy_sends(env):
    assert await relay._deliver_answer(O1, "hi") is True
    assert len(env.sent) == 1
    env.enq.assert_not_awaited()


@pytest.mark.asyncio
async def test_c_enqueue_fail_falls_back(env, monkeypatch):
    _busy(monkeypatch)
    env.enq.side_effect = RuntimeError("boom")
    warns = []

    class _Log:
        def __getattr__(self, name):
            if name == "warning":
                return lambda ev, *a, **k: warns.append(ev)
            return lambda *a, **k: None

    monkeypatch.setattr(relay, "logger", _Log())
    assert await relay._deliver_answer(O1, "hi") is True
    assert warns.count("session_relay_defer_failed_fallback") == 1
    assert len(env.sent) == 1
    assert env.sent[0]["intent_override"] == "system_trigger"
    env.defer_internal.assert_not_awaited()


@pytest.mark.asyncio
async def test_d_same_origin_serialized(env):
    await asyncio.gather(relay._deliver_answer(O1, "a"), relay._deliver_answer(O1, "b"))
    assert len(env.sent) == 2
    assert env.max_active == 1


@pytest.mark.asyncio
async def test_e_different_origin_overlap(env):
    await asyncio.gather(relay._deliver_answer(O1, "a"), relay._deliver_answer(O2, "b"))
    assert env.max_active == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [True, False])
async def test_f_paused(env, monkeypatch, busy):
    if busy:
        _busy(monkeypatch)
    monkeypatch.setattr(relay, "_relay_paused", AsyncMock(return_value=True))
    assert await relay._deliver_answer(O1, "hi") is False
    assert env.sent == []
    env.enq.assert_not_awaited()
    env.handoff.assert_not_awaited()


@pytest.mark.asyncio
async def test_g_busy_standby_handoff_first(env, monkeypatch):
    _busy(monkeypatch)
    env.handoff.return_value = True
    assert await relay._deliver_answer(O1, "hi") is True
    env.handoff.assert_awaited_once()
    env.enq.assert_not_awaited()
    assert env.sent == []


@pytest.mark.asyncio
async def test_h_idle_standby(env):
    env.handoff.return_value = True
    assert await relay._deliver_answer(O1, "hi") is True
    env.handoff.assert_awaited_once()
    assert env.sent == []
