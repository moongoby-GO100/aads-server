"""긴급 등록, 선점과 회신의 경계를 실제 SQL과 격리된 세션으로 확인한다."""
import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core import db_pool
from app.services import chat_service as chat
from app.services import session_mission, session_relay as relay, tool_executor, tool_registry
from tests.unit import test_session_relay_urgent_consume as receiving
from tests.unit.test_session_relay_urgent_consume import (
    ANSWER, EXEC, FLAG, GOAL, ORIGIN, ORIGINAL, RID, SCHEMA, SECOND, TARGET,
    consume,
)

pytestmark = pytest.mark.asyncio
REASON = "잘못된 주문 전송을 지금 중단하세요"
MARK = "[긴급 사유] "
run_relay = relay._run_relay
store = receiving.store


@pytest.fixture
def sender(monkeypatch):
    monkeypatch.delenv("AADS_MCP_BRIDGE", raising=False)
    monkeypatch.setattr(relay, "_hop_basis", AsyncMock(return_value=(0, "direct_turn")))
    monkeypatch.setattr(relay, "_resolve_target", AsyncMock(side_effect=lambda target, _: {
        "id": target, "title": "수신", "role_key": "담당",
    }))
    monkeypatch.setattr(session_mission, "is_mission_flag_on", AsyncMock(return_value=False))
    monkeypatch.setattr(relay, "_target_is_busy", AsyncMock(return_value=False))
    monkeypatch.setattr(relay, "_relay_pause_reason", AsyncMock(return_value=""))
    monkeypatch.setattr(relay, "_relay_goal", AsyncMock(side_effect=lambda *a, goal_id: goal_id))
    monkeypatch.setattr(relay, "_run_relay", AsyncMock())
    monkeypatch.setattr(relay, "_running", set())


@pytest.fixture
def queue(store, sender, monkeypatch):
    store.db.create_function("md5", 1, lambda value: value)
    original = store.fetchval

    async def fetchval(sql, *args):
        if "FROM pg_attribute" in sql:
            return store.has_context
        return await original(sql, *args)

    store.has_context = True
    monkeypatch.setattr(store, "fetchval", fetchval)
    return store


async def urgent(question="정정", target=TARGET, **kwargs):
    return await relay.ask(ORIGIN, target, question, urgent=True, urgent_reason=REASON, **kwargs)


@pytest.mark.parametrize("busy", [True, False])
async def test_ordinary_sql_and_receipt(queue, busy):
    relay._target_is_busy.return_value = busy
    results = []
    for kwargs in ({}, {"urgent": False, "urgent_reason": REASON}):
        queue.queries.clear()
        out = await relay.ask(ORIGIN, TARGET, "질문", MARK + REASON, **kwargs)
        await asyncio.gather(*relay._running)
        row = queue.row(out.pop("relay_id"))
        assert row["error"] is None and row["status"] == ("queued" if busy else "pending")
        results.append((out, queue.queries.copy()))
        queue.db.execute("DELETE FROM session_relay")
    assert results[0] == results[1]
    assert relay._run_relay.await_count == (0 if busy else 2)
    assert all("urgent" not in sql for sql in queue.queries)


@pytest.mark.parametrize("reason", [None, "", "   ", "가 나 다 라 마 바 사 아 자", "12345\n 6789"])
async def test_reason_required(queue, reason):
    kwargs = {} if reason is None else {"urgent_reason": reason}
    out = await relay.ask(ORIGIN, TARGET, "질문", urgent=True, **kwargs)
    assert out["sent"] is False and out["error"] == "urgent_reason_required"
    assert "10" in out["message"] and not queue.queries
    relay._run_relay.assert_not_called()


@pytest.mark.parametrize("bridge", [True, False])
async def test_idle_always_queued(queue, monkeypatch, bridge):
    monkeypatch.delenv(FLAG)
    if bridge:
        monkeypatch.setenv("AADS_MCP_BRIDGE", "1")
    monkeypatch.setattr(relay, "CONTEXT_LIMIT", 230)
    reason = "12345\r\n67890" + "가" * 250
    out = await relay.ask(ORIGIN, TARGET, "질문", "본문" * 100, urgent=True, urgent_reason=reason)
    row = queue.row(out["relay_id"])
    assert out["queued"] and out["sent"] and out["reason"] == "urgent"
    assert all(word in out["message"] for word in ("긴급", "도구", "꺼", "끝"))
    assert (row["status"], row["error"]) == ("queued", "urgent")
    assert row["context"] == (MARK + "12345 67890" + "가" * 189 + "\n" + "본문" * 100)[:230]
    relay._run_relay.assert_not_called()
    assert await consume() is None
    queue.finish()
    assert (await relay.dispatch_queued_relays())["sent"] == 1
    await asyncio.gather(*relay._running)
    assert queue.row(row["id"])["error"] is None
    assert queue.row(row["id"])["context"] == row["context"]


@pytest.mark.parametrize("paused", [True, False])
async def test_paused_or_legacy(queue, paused):
    queue.has_context = paused
    if paused:
        relay._relay_pause_reason.return_value = "점검"
    else:
        queue.db.execute("ALTER TABLE session_relay DROP COLUMN context")
    out = await urgent(goal_id=GOAL, context="공유")
    row = queue.row(out["relay_id"])
    assert row["status"] == "queued" and "긴급" in out["message"]
    if paused:
        assert out["reason"] == row["error"] == "goal_paused" and row["context"] == "공유"
    else:
        assert row["error"] is None and "context" in out["message"]
    relay._run_relay.assert_not_called()


async def test_forged_marker_is_ordinary(queue):
    relay._target_is_busy.return_value = True
    out = await relay.ask(ORIGIN, TARGET, "질문", MARK + REASON)
    assert queue.row(out["relay_id"])["error"] is None
    assert await consume() is None


async def test_quota_and_expiry(queue):
    for i in range(3):
        out = await urgent(str(i))
        assert out["reason"] == "urgent"
    queue.db.execute("UPDATE session_relay SET status='answered', error=NULL")
    denied = await urgent("초과", context="공유")
    assert denied["reason"] == "urgent_limit" and "3" in denied["message"]
    row = queue.row(denied["relay_id"])
    assert (row["status"], row["error"], row["context"]) == ("queued", None, "공유")
    for i in range(7):
        assert (await urgent(str(i), str(uuid4())))["reason"] == "urgent"
    denied = await urgent("다른 담당", str(uuid4()))
    assert denied["reason"] == "urgent_limit" and "10" in denied["message"]
    assert not queue.row(denied["relay_id"])["context"]
    queue.db.execute("UPDATE session_relay SET created_at=now()-3601")
    assert (await urgent("다시"))["reason"] == "urgent"


async def test_configurable_limits_and_direction(queue, monkeypatch):
    monkeypatch.setattr(relay, "_URGENT_PAIR_LIMIT", 1)
    monkeypatch.setattr(relay, "_URGENT_ORIGIN_LIMIT", 2)
    assert (await urgent("첫 질문"))["reason"] == "urgent"
    assert (await urgent("둘째 질문"))["reason"] == "urgent_limit"
    reverse = await relay.ask(TARGET, ORIGIN, "반대 방향", urgent=True, urgent_reason=REASON)
    assert reverse["reason"] == "urgent"
    assert (await urgent("다른 담당", str(uuid4())))["reason"] == "urgent"
    assert (await urgent("세 번째 담당", str(uuid4())))["reason"] == "urgent_limit"


async def test_promotion_at_capacity_and_retry(queue):
    relay._target_is_busy.return_value = True
    first = await relay.ask(ORIGIN, TARGET, "기존", "원문")
    queue.db.execute("UPDATE session_relay SET created_at=now()-3700")
    for i in range(4):
        await relay.ask(ORIGIN, TARGET, str(i))
    for _ in range(2):
        out = await urgent("기존", context="새 문맥")
        assert out["relay_id"] == first["relay_id"] and out["reason"] == "urgent"
    row = queue.row(first["relay_id"])
    assert row["context"] == MARK + REASON + "\n원문" and row["error"] == "urgent"
    assert (await urgent("새 질문"))["error"] == "pair_queue_full"
    for question in ("0", "1"):
        assert (await urgent(question))["reason"] == "urgent"
    assert (await urgent("2"))["reason"] == "urgent_limit"
    assert queue.db.execute("SELECT count(*) FROM session_relay").fetchone()[0] == 5
    assert (await urgent("기존"))["relay_id"] == first["relay_id"]
    queue.db.execute("UPDATE session_relay SET status='pending' WHERE id=?", (first["relay_id"],))
    assert (await urgent("기존"))["error"] == "duplicate_question"
    assert (await urgent("3"))["reason"] == "urgent_limit"


async def test_reverse_duplicate(queue):
    relay._target_is_busy.return_value = True
    out = await relay.ask(TARGET, ORIGIN, "기존")
    assert (await urgent("기존"))["error"] == "duplicate_question"
    assert queue.row(out["relay_id"])["error"] is None


async def test_tool_schema_and_forwarding(monkeypatch):
    schema = tool_registry._TOOLS["ask_session"]["input_schema"]
    props = schema["properties"]
    assert props["urgent"]["type"] == "boolean" and props["urgent"]["default"] is False
    assert props["urgent_reason"]["type"] == "string"
    def keys(value):
        if isinstance(value, dict):
            return set(value).union(*(keys(item) for item in value.values()))
        if isinstance(value, list):
            return set().union(*(keys(item) for item in value))
        return set()

    assert not keys(schema) & {"if", "then", "else", "allOf", "anyOf", "oneOf", "not", "const"}
    assert schema["required"] == ["target", "question"]
    assert all(text in props["urgent_reason"]["description"] for text in ("urgent=true", "필수", "공백 제외 10자 이상"))
    monkeypatch.setattr(tool_executor, "_resolve_bound_chat_session_id", lambda _: ORIGIN)
    ask = AsyncMock()
    monkeypatch.setattr(relay, "ask", ask)
    for value, expected in [(True, True), ("false", False), (False, False)]:
        await tool_executor.ToolExecutor()._ask_session({
            "target": TARGET, "question": "질문", "urgent": value, "urgent_reason": REASON,
        })
        assert ask.await_args.kwargs["urgent"] is expected
        assert ask.await_args.kwargs["urgent_reason"] == REASON


@pytest.mark.parametrize("reason", [None, "짧은 사유"])
async def test_mcp_bridge_invalid_urgent_reason(queue, monkeypatch, reason):
    from mcp import types
    from mcp.server.lowlevel import Server

    monkeypatch.setenv("AADS_MCP_BRIDGE", "1")
    monkeypatch.setattr(tool_executor, "_resolve_bound_chat_session_id", lambda _: ORIGIN)
    executor = tool_executor.ToolExecutor()
    ask = AsyncMock(wraps=executor._ask_session)
    server = Server("urgent-test")

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name="ask_session", inputSchema=tool_registry._TOOLS["ask_session"]["input_schema"])]

    @server.call_tool()
    async def call_tool(name, arguments):
        assert name == "ask_session"
        return await ask(arguments)

    arguments = {"target": TARGET, "question": "질문", "urgent": True}
    if reason is not None:
        arguments["urgent_reason"] = reason
    request = types.CallToolRequest(params=types.CallToolRequestParams(name="ask_session", arguments=arguments))
    response = (await server.request_handlers[types.CallToolRequest](request)).root
    assert not response.isError, response.content
    assert response.structuredContent["error"] == "urgent_reason_required"
    assert "공백 제외 10자 이상" in response.structuredContent["message"]
    assert "다시 요청" in response.structuredContent["message"]
    ask.assert_awaited_once()
    assert queue.db.execute("SELECT count(*) FROM session_relay").fetchone()[0] == 0


async def test_bridge_end_to_end(queue, monkeypatch):
    monkeypatch.setenv("AADS_MCP_BRIDGE", "1")
    monkeypatch.delenv(FLAG)
    monkeypatch.setattr(tool_executor, "_resolve_bound_chat_session_id", lambda _: ORIGIN)
    executor = tool_executor.ToolExecutor()
    for value, error in [(True, "urgent"), ("false", None)]:
        out = await executor._ask_session({
            "target": TARGET, "question": str(value), "urgent": value, "urgent_reason": REASON,
        })
        row = queue.row(out["relay_id"])
        assert (row["status"], row["error"]) == ("queued", error)
    relay._run_relay.assert_not_called()


async def test_earlier_question_resumes_after_urgent(store):
    store.queue(SECOND, error=None, age=400)
    store.queue()
    assert (await consume())[0] == RID
    store.finish(ORIGINAL + relay.urgent_reply_heading(RID) + ANSWER)
    assert (await relay.dispatch_queued_relays())["sent"] == 0
    await asyncio.gather(*relay._running)
    assert store.row()["status"] == "answered"
    assert (await relay.dispatch_queued_relays())["sent"] == 1
    await asyncio.gather(*relay._running)
    assert relay._run_relay.await_args.args[0] == SECOND


@pytest.mark.parametrize("active", [True, False])
async def test_split_replies_and_resume_queue(store, monkeypatch, active):
    store.queue(SECOND, error=None, age=400)
    store.db.execute("UPDATE session_relay SET status='pending', question='앞 질문' WHERE id=?", (SECOND,))
    store.queue()
    later = str(uuid4())
    store.queue(later, error=None, age=150)
    assert (await relay.dispatch_queued_relays())["sent"] == 0

    async def answer_stream(**kwargs):
        yield json.dumps({"execution_id": EXEC})
        assert await consume()
        store.finish(ORIGINAL + relay.urgent_reply_heading(RID) + ANSWER)

    if active:
        monkeypatch.setattr(chat, "send_message_stream", answer_stream)
        monkeypatch.setattr(chat, "_resolve_auto_reaction_model_override", AsyncMock(return_value=None))
        await run_relay(SECOND, TARGET, "앞 질문", ORIGIN, "앞 질문")
    else:
        store.db.execute("UPDATE session_relay SET target_execution_id=? WHERE id=?", (EXEC, SECOND))
        async for _ in answer_stream():
            pass
    for _ in range(3):
        await relay.reconcile_orphan_relays()
        await asyncio.gather(*relay._running)
    assert store.row(SECOND)["status"] == store.row(RID)["status"] == "answered"
    replies = {c.args[3]: c.args[1] for c in relay._deliver_answer.await_args_list}
    assert len(replies) == relay._deliver_answer.await_count == 2
    assert "원래 답변" in replies[SECOND] and ANSWER not in replies[SECOND]
    assert ANSWER in replies[RID] and "원래 답변" not in replies[RID]
    assert all(relay.urgent_reply_heading(RID).strip() not in reply for reply in replies.values())
    assert (await relay.dispatch_queued_relays())["sent"] == 1
    await asyncio.gather(*relay._running)
    assert relay._run_relay.await_args.args[0] == later
    assert (await relay.dispatch_queued_relays())["sent"] == 0


@pytest.mark.parametrize("mode", ["slow", "lost_ack", "unknown", "unreadable", "cancel"])
async def test_commit_boundary(store, monkeypatch, mode):
    store.queue()
    original = store.transaction
    read = store.fetchval
    committed = asyncio.Event()
    depth = 0

    @asynccontextmanager
    async def transaction():
        nonlocal depth
        depth += 1
        try:
            async with original():
                yield
        finally:
            depth -= 1
        if not depth:
            if mode == "unknown" and committed.is_set():
                return
            committed.set()
            if mode in ("lost_ack", "unreadable"):
                if mode == "unreadable":
                    monkeypatch.setattr(store, "fetchval", AsyncMock(side_effect=ConnectionError("no read")))
                raise ConnectionError("commit acknowledgement lost")
            if mode == "unknown":
                await asyncio.sleep(10)
            await asyncio.sleep(0.55)

    monkeypatch.setattr(store, "transaction", transaction)
    if mode == "unknown":
        real_wait = asyncio.wait

        async def short_wait(tasks, **kwargs):
            await committed.wait()
            return await real_wait(tasks, timeout=0)

        monkeypatch.setattr(relay.asyncio, "wait", short_wait)
    task = asyncio.create_task(consume())
    await asyncio.wait_for(committed.wait(), 1)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return
    result = await asyncio.wait_for(task, 3)
    if mode == "unknown":
        assert result is None
        await asyncio.gather(*relay._running, return_exceptions=True)
        assert (store.row()["status"], store.row()["error"]) == ("queued", "urgent")
        monkeypatch.setattr(relay.asyncio, "wait", real_wait)
        monkeypatch.setattr(store, "transaction", original)
        assert (await consume())[0] == RID
        assert await consume() is None
    elif mode == "unreadable":
        assert store.row()["status"] == "pending"
        assert result is None
        await asyncio.gather(*relay._running, return_exceptions=True)
        await asyncio.sleep(0)
        monkeypatch.setattr(store, "fetchval", read)
        store.finish(ORIGINAL)
        await relay.reconcile_orphan_relays()
        await asyncio.gather(*relay._running)
        relay._deliver_answer.assert_not_awaited()
        assert store.row()["status"] == "failed"
    else:
        assert store.row()["status"] == "pending"
        assert result and result[0] == RID and "긴급 질문" in result[1]


async def test_postgres_limits_and_dispatch_race(sender, monkeypatch):
    import asyncpg
    _disposable_postgres = pytest.importorskip(
        "tests.unit.test_session_auto_approve_bulk", reason="격리 PostgreSQL 보조 함수가 이 릴리스에 없음",
    )._disposable_postgres

    with _disposable_postgres() as config:
        async with asyncpg.create_pool(**config, min_size=3, max_size=8) as pool:
            monkeypatch.setattr(db_pool, "get_pool", lambda: pool)
            monkeypatch.setattr(relay, "reconcile_orphan_relays", AsyncMock(return_value={"answered": 0, "failed": 0}))
            await pool.execute(SCHEMA)
            targets = [TARGET] + [str(uuid4()) for _ in range(12)]
            for _ in range(2):
                await pool.execute("TRUNCATE session_relay")
                results = await asyncio.gather(*(urgent(str(i)) for i in range(5)))
                assert sum(r["reason"] == "urgent" for r in results) == 3
                results = await asyncio.gather(*(urgent("정정", t) for t in targets[1:]))
                assert sum(r["reason"] == "urgent" for r in results) == 7
                assert await pool.fetchval("SELECT count(*) FROM session_relay WHERE error='urgent'") == 10
                await pool.execute("TRUNCATE session_relay")
                relay._target_is_busy.return_value = True
                first = await relay.ask(ORIGIN, TARGET, "정정")
                relay._target_is_busy.return_value = False
                relay._run_relay.reset_mock()
                await asyncio.gather(urgent(), urgent(), relay.dispatch_queued_relays())
                await asyncio.gather(*relay._running)
                await relay.dispatch_queued_relays()
                await asyncio.gather(*relay._running)
                relay._run_relay.assert_awaited_once()
                assert relay._run_relay.await_args.args[0] == first["relay_id"]
                assert await pool.fetchval("SELECT count(*) FROM session_relay") == 1
