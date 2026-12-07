import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.core import anthropic_client
from app.services import chat_interrupt_lifecycle as lifecycle
from app.services import chat_service as chat
from app.services import chat_embedding_service, model_selector, push_notifications
from tests.unit.test_interrupt_first_text import OLD_BODY, REPLY
from tests.unit.test_interrupt_first_text import chat_turn as chat_turn


SEPARATOR = "\n\n---\n**추가 지시 반영**\n\n"
DONE = {"type": "done", "model": "claude-sonnet", "cost": "0", "input_tokens": 1, "output_tokens": 1}


async def _payloads(stream):
    return [
        json.loads(line[6:])
        async for chunk in stream
        for line in chunk.splitlines()
        if line.startswith("data: ")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["fast", "fast_timeout", "deferred", "deferred_complete", "inline"])
async def test_interrupt_appends_to_the_existing_bubble(path, chat_turn, monkeypatch, caplog):
    session_id, message_id = str(uuid4()), str(uuid4())
    applied_at = datetime.now(timezone.utc).isoformat()
    instruction = {"message_id": message_id, "content": "승인 시각을 알려주세요"}
    event = lifecycle.applied_event(
        {"id": message_id, "state": "APPLIED", "applied_at": applied_at}, instruction["content"],
    )
    monkeypatch.setitem(chat._streaming_state, session_id, {})
    monkeypatch.setattr(chat, "_collect_queued_interrupts", AsyncMock(side_effect=[[instruction], []]))
    apply = AsyncMock(return_value=[event])
    monkeypatch.setattr(lifecycle, "apply_interrupts", apply)
    monkeypatch.setattr(chat._interrupt_attachments, "build_interrupt_attachment_payload",
                        AsyncMock(return_value=("", [])))
    monkeypatch.setattr(chat, "_resolve_session_user_id", AsyncMock(return_value=None))
    fast = AsyncMock(return_value=REPLY, side_effect=TimeoutError if path == "fast_timeout" else None)
    monkeypatch.setattr(anthropic_client, "call_llm_with_fallback", fast)
    preserve = AsyncMock(wraps=chat._save_interrupted_partial_message)
    monkeypatch.setattr(chat, "_save_interrupted_partial_message", preserve)
    calls = 0

    async def stream(**kwargs):
        nonlocal calls
        calls += 1
        if path == "inline" and calls == 1:
            yield {"type": "delta", "content": OLD_BODY}
            yield DONE
            return
        assert OLD_BODY == kwargs["messages"][-2]["content"]
        assert lifecycle.INTERRUPT_APPEND_INSTRUCTION in kwargs["messages"][-1]["content"]
        if path == "deferred_complete":
            yield {"type": "complete", "content": REPLY}
        else:
            yield {"type": "delta", "content": REPLY[:10]}
            yield {"type": "delta", "content": REPLY[10:]}
        yield DONE

    monkeypatch.setattr(model_selector, "call_stream", stream)
    if path == "inline":
        payloads = await _payloads(chat.send_message_stream(session_id=session_id, content="보고해", attachments=[]))
        saved = chat_turn.await_args.args[1]
    else:
        state = {"full_response": OLD_BODY}
        payloads = await _payloads(chat._apply_deferred_interrupts_to_state(
            session_id=session_id, state=state, messages=[], system_prompt="BASE_SYSTEM",
            intent_result=None, tools_for_api=[], model_override=None, fast_revision=path.startswith("fast"),
        ))
        saved = state["full_response"]

    appended = SEPARATOR + REPLY
    assert saved == OLD_BODY + appended
    assert "".join(p["content"] for p in payloads if p["type"] == "delta") == (
        saved if path == "inline" else appended
    )
    assert not any(p["type"] in {"stream_reset", "partial_preserved"} for p in payloads)
    assert chat._streaming_state[session_id]["interrupt_reply_boundaries"][message_id] == (applied_at, OLD_BODY, None)
    apply.assert_awaited_once_with(session_id, [instruction])
    preserve.assert_awaited_once()
    assert preserve.await_args.kwargs["continuation_reason"] == "interrupt_applied"
    assert calls == {"fast": 0, "inline": 2}.get(path, 1)
    if path.startswith("fast"):
        fast.assert_awaited_once()
        assert lifecycle.INTERRUPT_APPEND_INSTRUCTION in fast.await_args.args[0]
    if path == "fast_timeout":
        assert "deferred_interrupt_fast_revision_failed" in caplog.text
        assert "error_type=TimeoutError error=TimeoutError()" in caplog.text


@pytest.mark.asyncio
async def test_interrupt_append_skips_the_separate_partial_write(monkeypatch):
    get_pool = Mock()
    monkeypatch.setattr(chat, "get_pool", get_pool)
    assert await chat._save_interrupted_partial_message(
        str(uuid4()), OLD_BODY, reason="interrupt_fast_revision", continuation_reason="interrupt_applied",
    ) is None
    get_pool.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("preserve_realtime", [True, False])
async def test_final_save_keeps_the_prefix_before_a_new_conclusion(preserve_realtime, monkeypatch):
    content = (
        f"기존 자료는 별도로 확인하겠습니다.{SEPARATOR}**결론**\n\n{REPLY} "
        "변경된 승인 시각은 대기 중인 작업에도 적용하며, 검토가 끝난 이전 보고서는 그대로 보관합니다."
    )
    conn = AsyncMock(fetchval=AsyncMock(return_value=uuid4()))
    conn.__aenter__.return_value = conn
    conn.transaction = Mock(return_value=conn)
    monkeypatch.setattr(chat, "get_pool", lambda: Mock(acquire=Mock(return_value=conn)))
    monkeypatch.setattr(chat, "_preserve_realtime_response_enabled", lambda: preserve_realtime)
    rewrite = AsyncMock(return_value=REPLY)
    monkeypatch.setattr(chat, "_rewrite_incomplete_final_report_once", rewrite)
    monkeypatch.setattr(chat, "_generated_image_urls_for_execution", AsyncMock(return_value=[]))
    monkeypatch.setattr(chat, "_extract_artifacts", AsyncMock())
    monkeypatch.setattr(chat_embedding_service, "schedule_message_embedding", Mock())
    monkeypatch.setattr(push_notifications, "notify_chat_response_complete", AsyncMock())

    await chat._save_and_update_session(uuid4(), content)

    writes = [call.args[1] for call in conn.execute.await_args_list if "SET content = $1" in call.args[0]]
    assert writes == [content]
    rewrite.assert_not_awaited()


@pytest.mark.asyncio
async def test_llm_retry_still_resets_the_stream(chat_turn, monkeypatch):
    attempts = 0

    async def stream(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            yield {"type": "delta", "content": OLD_BODY}
            yield {"type": "error", "content": "connection reset by peer"}
            return
        yield {"type": "delta", "content": REPLY}
        yield DONE

    monkeypatch.setattr(model_selector, "call_stream", stream)
    monkeypatch.setattr(chat, "_collect_queued_interrupts", AsyncMock(return_value=[]))
    preserve = AsyncMock(return_value=None)
    monkeypatch.setattr(chat, "_save_interrupted_partial_message", preserve)
    payloads = await _payloads(chat.send_message_stream(session_id=str(uuid4()), content="보고해", attachments=[]))
    assert [p["reason"] for p in payloads if p["type"] == "stream_reset"] == ["llm_retry"]
    assert preserve.await_args.kwargs["reason"] == "llm_retry_error"
    saved = chat_turn.await_args.args[1]
    assert saved.endswith(REPLY)
    assert OLD_BODY not in saved
