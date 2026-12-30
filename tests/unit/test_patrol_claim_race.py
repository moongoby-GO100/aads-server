"""Release a blocked DB claim only after the relay caller has ended."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from tests.unit import test_patrol_owner_dispatch as t

pytestmark = [pytest.mark.patrol_real, pytest.mark.asyncio]


@pytest.mark.parametrize("mode", [
    "live", "timeout", "cancel", "close", "disconnect", "takeover", "confirm_error",
    "cancel_slow_watch", "takeover_confirm", "lease_expired", "late_watch", "cancel_final_db",
])
async def test_claim_race(monkeypatch, mode):
    db = t.Conn()
    t._setup_api_and_relay(monkeypatch, db)
    entered, release, interrupted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    fetch = db.fetchval

    async def pause(sql, *args):
        if sql == t.guard._REMAINING_LEASE and mode == "cancel_final_db":
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
            assert owner.dispatch_id not in t.relay._PATROL_DISPATCHES
        if sql != t.guard._BOOKKEEPING_CLAIM:
            return await fetch(sql, *args)
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            interrupted.set()
            raise
        result = await fetch(sql, *args)
        if mode == "takeover":
            db.owner = (t.EXECUTION, t.SESSION, t.INSTANCE, 2)
        return result

    monkeypatch.setattr(db, "fetchval", pause)
    monkeypatch.setattr(t.relay, "_PATROL_TOOL_TIMEOUT_SEC", 0.8 if mode == "timeout" else 10)
    writes = AsyncMock(return_value="done")
    monkeypatch.setattr(t.tool_executor.ToolExecutor, "_todo_write", writes)
    phases = []

    async def transport(req):
        body = json.loads(req.content)
        phase = body.get("phase")
        phases.append(phase)
        if phase == "watch" and mode == "late_watch":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise httpx.ReadTimeout("watch timeout during cleanup") from None
        if phase == "watch" and mode in ("cancel_slow_watch", "cancel_final_db"):
            await asyncio.Event().wait()  # Force the last check to detect the cancelled caller.
        if phase == "confirm" and mode == "takeover_confirm":
            db.owner = (t.EXECUTION, t.SESSION, t.INSTANCE, 2)
        if phase == "confirm" and mode == "lease_expired":
            db.alive = False
        if phase == "confirm" and mode == "confirm_error":
            raise httpx.ReadError("confirmation unavailable")
        status, data = await t._call_relay_handler(req.url.path, body, dict(req.headers))
        return httpx.Response(status, json=data)

    with t.bound():
        owner = await t.patrol_owner_dispatch.capture(t.SESSION)
        stream = t._QueueStreamResponse()
        payload = dict(dispatch_id=owner.dispatch_id, session_id=t.SESSION, execution_id=t.EXECUTION,
                       request_id="test-" + mode, tool="todo_write", arguments={"action": "create", "title": "test"})
        relay = t.relay._open_patrol_dispatch(
            {"patrol_dispatch_id": owner.dispatch_id, "execution_id": t.EXECUTION}, t.SESSION, stream,
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            caller = asyncio.create_task(t._call_relay_handler(
                "/patrol-tool-call", payload, {"X-Claude-Relay-Secret": t.RELAY_SECRET},
            ))
            try:
                event = json.loads(await asyncio.wait_for(stream._queue.get(), 2))
                reply = t.patrol_owner_dispatch.spawn_relay_tool_reply(
                    owner, client, "http://relay.local", t.RELAY_SECRET, event,
                )
                await asyncio.wait_for(entered.wait(), 2)
                if mode == "late_watch":
                    await asyncio.sleep(0)
                    assert "watch" in phases
                pending = relay.pending[payload["request_id"]]
                assert pending.claimed
                if mode == "timeout":
                    assert (await asyncio.wait_for(caller, 3))[0] == 504
                elif mode in ("cancel", "cancel_slow_watch"):
                    caller.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await caller
                elif mode in ("close", "disconnect"):
                    if mode == "close":
                        t.relay._close_patrol_dispatch(relay)
                    else:
                        pending.transport = Mock()
                        pending.transport.is_closing.return_value = True
                    assert (await asyncio.wait_for(caller, 2))[0] == 410
                if mode in ("timeout", "cancel", "close", "disconnect"):
                    await asyncio.wait_for(interrupted.wait(), 2)
                    assert owner.dispatch_id not in t.relay._PATROL_DISPATCHES
                release.set()
                await asyncio.wait_for(reply, 2)
                assert writes.await_count == int(mode in ("live", "late_watch")), (mode, writes.await_count)
                if mode in ("live", "late_watch", "takeover", "confirm_error", "takeover_confirm", "lease_expired"):
                    status, data = await asyncio.wait_for(caller, 2)
                    assert status == 200
                    if mode not in ("live", "late_watch"):
                        assert json.loads(data["result"])["reason_code"] == "patrol_owner_lost"
                if mode in ("live", "cancel_final_db", "late_watch"):
                    assert phases.count("confirm") == 2
                if mode in ("confirm_error", "cancel_slow_watch", "takeover_confirm", "lease_expired"):
                    assert phases.count("confirm") == 1
                if mode in ("timeout", "cancel", "close", "disconnect"):
                    assert db.transaction_cancelled
                assert phases.count("claim") == 1
                assert not relay.pending
            finally:
                release.set()
                caller.cancel()
                await asyncio.gather(caller, return_exceptions=True)
                await owner.aclose()
                t.relay._close_patrol_dispatch(relay)


async def test_no_transport_does_not_forward(monkeypatch):
    monkeypatch.setattr(t.relay, "_PATROL_DISPATCHES", {})
    monkeypatch.setattr(t.relay, "_PATROL_TOOL_TIMEOUT_SEC", 0.05)
    stream = t._QueueStreamResponse()
    dispatch = t.relay._open_patrol_dispatch(
        {"execution_id": "e", "patrol_dispatch_id": "d"}, "s", stream,
    )
    req = t._FakeRequest(dict(dispatch_id="d", execution_id="e", session_id="s",
                              request_id="gone", tool="todo_write", arguments={}), {}, "/patrol-tool-call")
    req.transport = None
    response = await t.relay.handle_patrol_tool_call(req)
    assert stream._queue.empty()
    assert response.status == 410 and dispatch.closed and not dispatch.pending
