import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.services import chat_interrupt_lifecycle as lifecycle
from app.services import chat_service as chat
from app.services import model_selector


OLD_BODY = "기존 작업에 대한 상세한 초안입니다."
REPLY = "승인 시각은 오늘 오후 2시이며 새 기준은 다음 보고부터 적용합니다."
ETA = "추가 지시 반영: 새 기준 우선.\n\n⏳ 확인 후 답변: 약 2분"


@pytest.fixture
def chat_turn(monkeypatch):
    from app.services import (
        chat_embedding_service, context_builder, contradiction_detector, fact_extractor,
        intent_router, output_validator, response_critic, self_evaluator, semantic_cache,
    )

    async def fetchrow(sql, *_):
        if "INSERT INTO chat_messages" in sql:
            return {"id": uuid4(), "created_at_text": datetime.now(timezone.utc).isoformat()}
        if "FROM chat_workspaces w" in sql:
            return dict(workspace_id=uuid4(), workspace_name="AADS", system_prompt="BASE_SYSTEM",
                        workspace_settings={}, role_key="", session_settings={})
        return None

    conn = AsyncMock(fetchrow=AsyncMock(side_effect=fetchrow), fetch=AsyncMock(return_value=[]),
                     fetchval=AsyncMock(return_value=uuid4()))
    monkeypatch.setattr(chat, "get_pool", lambda: Mock(acquire=Mock(return_value=conn)))
    conn.__aenter__.return_value = conn
    conn.transaction = Mock(return_value=conn)
    monkeypatch.setattr(chat, "create_trace", Mock(return_value=None))
    monkeypatch.setattr(chat, "_get_last_html_artifact", AsyncMock(return_value=None))
    monkeypatch.setattr(context_builder, "build_messages_context", AsyncMock(return_value=(
        [{"role": "user", "content": "보고해"}], "BASE_SYSTEM",
    )))
    monkeypatch.setattr(intent_router, "classify", AsyncMock(return_value=SimpleNamespace(
        intent="general", model="claude-sonnet", use_tools=False, tool_group=None,
        use_gemini_direct=False, gemini_mode=None,
    )))
    monkeypatch.setattr(contradiction_detector, "detect_contradictions", AsyncMock(return_value=""))
    monkeypatch.setattr(chat_embedding_service, "embed_texts", AsyncMock(return_value=[]))
    monkeypatch.setattr(semantic_cache.SemanticCache, "lookup", AsyncMock(return_value=None))
    monkeypatch.setattr(output_validator, "validate_response", Mock(return_value=SimpleNamespace(is_valid=True)))
    monkeypatch.setattr(response_critic, "critique_response", AsyncMock(return_value=None))
    monkeypatch.setattr(fact_extractor, "extract_facts", AsyncMock())
    monkeypatch.setattr(self_evaluator, "evaluate_response", AsyncMock())
    monkeypatch.setattr(self_evaluator, "auto_reflexion_loop", AsyncMock())
    monkeypatch.setattr(chat, "_save_message", AsyncMock(return_value={"id": uuid4()}))
    save = AsyncMock()
    monkeypatch.setattr(chat, "_save_and_update_session", save)
    return save


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["inline", "deferred", "deferred_helper"])
@pytest.mark.parametrize("first", ["tool_use", "delta"])
async def test_first_text_precedes_tool_without_duplicate_ack(path, first, chat_turn, monkeypatch, caplog):
    session_id = str(uuid4())
    event = lifecycle.applied_event({"id": str(uuid4()), "state": "APPLIED",
                                     "applied_at": datetime.now(timezone.utc).isoformat()}, "승인 시각을 알려주세요")
    queued = [{"content": event["content"]}] if path != "inline" else []
    monkeypatch.setattr(chat, "_collect_queued_interrupts", AsyncMock(side_effect=[queued, []]))
    monkeypatch.setattr(lifecycle, "apply_interrupts", AsyncMock(return_value=[event]))
    monkeypatch.setattr(chat, "_save_interrupted_partial_message", AsyncMock(return_value=None))
    monkeypatch.setattr(chat._interrupt_attachments, "build_interrupt_attachment_payload",
                        AsyncMock(return_value=("", [])))
    order = []
    execute_tool = AsyncMock(side_effect=lambda: order.append("execute_tool"))
    done = {"type": "done", "model": "claude-sonnet", "cost": "0", "input_tokens": 1, "output_tokens": 1}
    call_count = 0

    async def stream(**kwargs):
        nonlocal call_count
        call_count += 1
        if path == "inline":
            yield {"type": "delta", "content": OLD_BODY}
            yield event
        elif path == "deferred" and call_count == 1:
            yield {"type": "delta", "content": OLD_BODY}
            yield done
            return
        else:
            assert lifecycle.INTERRUPT_REPLY_INSTRUCTION in kwargs["messages"][-1]["content"]
        if first == "delta":
            separator = "\n\n" if path == "inline" else ""
            yield {"type": "delta", "content": separator + REPLY}
        yield {"type": "tool_use", "tool_name": "check", "tool_use_id": "tool-1", "tool_input": {}}
        await execute_tool()
        if first == "tool_use" and path == "deferred_helper":
            # Exercise the saved ACK followed by an ETA in the same bubble.
            yield {"type": "delta", "content": ETA}
        yield done

    monkeypatch.setattr(model_selector, "call_stream", stream)
    if path == "deferred_helper":
        state = {"full_response": OLD_BODY}
        events = chat._apply_deferred_interrupts_to_state(
            session_id=session_id, state=state, messages=[], system_prompt="BASE_SYSTEM",
            intent_result=None, tools_for_api=[], model_override=None,
        )
    else:
        events = chat.send_message_stream(session_id=session_id, content="보고해", attachments=[])
    shown = OLD_BODY if path == "deferred_helper" else ""
    with caplog.at_level(logging.INFO, logger=chat.__name__):
        async for chunk in events:
            data = next((line[6:] for line in chunk.splitlines() if line.startswith("data: ")), None)
            if data is None:
                continue
            payload = json.loads(data)
            if payload["type"] == "stream_reset":
                assert payload["reason"] != "interrupt_applied"
                shown = ""
            elif payload["type"] == "delta":
                delta = payload["content"]
                text = delta.removeprefix(lifecycle.INTERRUPT_APPEND_SEPARATOR).strip()
                if text.startswith(lifecycle.INTERRUPT_SERVER_ACK_PREFIX):
                    order.append("ack_sse")
                elif text == REPLY:
                    order.append("reply_sse")
                shown += delta
            elif payload["type"] == "tool_use":
                order.append("tool_use_sse")

    saved = state["full_response"] if path == "deferred_helper" else chat_turn.await_args.args[1]
    assert saved.strip() == shown.strip()
    execute_tool.assert_awaited_once()
    assert sum("interrupt_first_text_ms" in line for line in caplog.messages) == 1
    if first == "tool_use":
        assert order == ["ack_sse", "tool_use_sse", "execute_tool"]
        assert saved.count(lifecycle.INTERRUPT_SERVER_ACK_PREFIX) == 1
        assert not chat._has_interrupt_reply_body(saved.strip(), OLD_BODY, None, set())
    else:
        assert order == ["reply_sse", "tool_use_sse", "execute_tool"]
        assert lifecycle.INTERRUPT_SERVER_ACK_PREFIX not in saved


@pytest.mark.asyncio
async def test_relay_wait_notice_does_not_trigger_ack_when_copy_changes(caplog):
    async def source():
        yield {"type": "interrupt_applied", "content": "새 릴레이 안내", "relay_wait": True}
        yield {"type": "tool_use", "tool_name": "check"}

    with caplog.at_level(logging.INFO, logger=chat.__name__):
        events = [event async for event in chat._interrupt_first_text_stream(source(), "session")]
    assert [event["type"] for event in events] == ["interrupt_applied", "tool_use"]
    assert "interrupt_first_text_ms" not in caplog.text


def test_server_ack_alone_is_not_a_reply():
    ack = f"{lifecycle.INTERRUPT_SERVER_ACK_PREFIX} — 새 기준"
    assert not chat._has_interrupt_reply_body(ack, "", None, set())
