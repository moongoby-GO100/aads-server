"""A model attempt must not start after its execution lease is taken over."""
import logging
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace
import uuid
from uuid import uuid4

import pytest

from app.services import chat_service as chat

pytestmark = pytest.mark.asyncio


@pytest.fixture
def lease(monkeypatch):
    execution = str(uuid4())
    pool = MagicMock()
    conn = pool.acquire.return_value.__aenter__.return_value
    conn.fetchrow = AsyncMock(return_value={
        "owner_instance": chat._EXECUTION_OWNER_INSTANCE,
        "owner_epoch": 1,
        "status": "running",
        "completed_at": None,
    })
    conn.execute = AsyncMock()
    monkeypatch.setattr(chat, "get_pool", lambda: pool)
    return execution, conn


@pytest.mark.parametrize("owner,epoch", [("another-server", 2), (None, 2)])
async def test_lost_owner_stops_model_without_writes(lease, owner, epoch):
    execution, conn = lease
    conn.fetchrow.return_value["owner_instance"] = owner or chat._EXECUTION_OWNER_INSTANCE
    conn.fetchrow.return_value["owner_epoch"] = epoch
    model = AsyncMock()
    if await chat._owns_execution_before_model_start(execution, 1):
        await model()
    model.assert_not_awaited()
    conn.execute.assert_not_awaited()


async def test_owned_execution_starts_model(lease):
    execution, _ = lease
    model = AsyncMock()
    if await chat._owns_execution_before_model_start(execution, 1):
        await model()
    model.assert_awaited_once()


async def test_lookup_failure_warns_and_starts_model(lease, caplog):
    execution, conn = lease
    conn.fetchrow.side_effect = RuntimeError("temporary database error")
    model = AsyncMock()
    with caplog.at_level(logging.WARNING):
        if await chat._owns_execution_before_model_start(execution, 1):
            await model()
    model.assert_awaited_once()
    assert "execution_model_ownership_check_failed" in caplog.text


async def test_fallback_does_not_start_after_takeover(lease):
    execution, conn = lease
    model = AsyncMock()
    if await chat._owns_execution_before_model_start(execution, 1):
        await model()
    conn.fetchrow.return_value["owner_epoch"] = 2
    if await chat._owns_execution_before_model_start(execution, 1):
        await model()
    model.assert_awaited_once()
    conn.execute.assert_not_awaited()


@pytest.mark.parametrize("status,completed", [("completed", None), ("running", "finished")])
async def test_terminal_execution_does_not_start_model(lease, status, completed):
    execution, conn = lease
    conn.fetchrow.return_value.update(status=status, completed_at=completed)
    state = {}
    assert not await chat._owns_execution_before_model_start(execution, 1, state)
    assert state["_model_start_fenced"] is True
    conn.execute.assert_not_awaited()


@pytest.mark.parametrize("row", [
    {"owner_instance": None, "owner_epoch": None, "status": None, "completed_at": None},
    None,
])
async def test_unknown_lease_warns_and_proceeds(lease, row, caplog):
    execution, conn = lease
    conn.fetchrow.return_value = row
    with caplog.at_level(logging.WARNING):
        assert await chat._owns_execution_before_model_start(execution, None)
    assert "execution_model_ownership_check_inconclusive" in caplog.text


@pytest.mark.parametrize("field,value", [
    ("owner_instance", "other"), ("status", "completed"), ("completed_at", "done"),
])
async def test_unknown_epoch_still_fences_known_loss(lease, field, value):
    execution, conn = lease
    conn.fetchrow.return_value[field] = value
    assert not await chat._owns_execution_before_model_start(execution, None)


class _TransactionCtx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=self.conn)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx


async def _run_ownership_turn(monkeypatch, scenario):
    """send_message_stream 한 턴을 돌려 모델에 전달된 system_prompt 를 돌려준다."""
    captured = {"calls": 0}
    execution_id = str(uuid4())
    initial_epoch = None if scenario in ("unknown", "missing") else 1
    row = {"owner_instance": chat._EXECUTION_OWNER_INSTANCE, "owner_epoch": 1,
           "status": "running", "completed_at": None}
    async def create(*args, **kwargs):
        if initial_epoch is not None:
            chat._execution_owner_epochs[execution_id] = initial_epoch
        return execution_id
    async def context(*args, **kwargs):
        if scenario in ("other", "same"):
            row.update(owner_epoch=2)
            if scenario == "other":
                row["owner_instance"] = "other-server"
            chat._execution_owner_epochs[execution_id] = 2
        return ([{"role": "user", "content": "q"}], "BASE_SYSTEM")
    session_id = str(uuid.uuid4())
    conn = AsyncMock()
    conn.transaction = MagicMock(return_value=_TransactionCtx())

    async def _fetchrow(query, *args):
        if "SELECT owner_instance, owner_epoch, status, completed_at" in query:
            if scenario == "error":
                raise RuntimeError("lease lookup failed")
            return None if scenario == "missing" else row
        if "FROM chat_workspaces w" in query:
            return {
                "workspace_id": uuid.uuid4(), "workspace_name": "AADS",
                "system_prompt": "BASE_SYSTEM", "workspace_settings": {},
                "role_key": "", "session_settings": {},
            }
        if "FROM chat_session_stats" in query:
            return {"cost_total": 0, "message_count": 0}
        if "SELECT settings FROM chat_users" in query:
            return {"settings": {}}
        return None

    conn.fetchrow = AsyncMock(side_effect=_fetchrow)
    conn.fetch = AsyncMock(return_value=[])
    conn.fetchval = AsyncMock(return_value=uuid.uuid4())

    async def _call_stream(*, intent_result, system_prompt, **kwargs):
        captured["calls"] += 1
        captured["system_prompt"] = system_prompt
        if scenario == "interrupt_lost":
            row["owner_epoch"] = 2
        if scenario == "fallback":
            row["owner_epoch"] = 2
            yield {"type": "error", "message": "model failed"}
            return
        yield {"type": "delta", "content": "ok"}
        yield {"type": "done", "model": intent_result.model, "cost": "0", "input_tokens": 1, "output_tokens": 1}

    save = AsyncMock(return_value={"id": uuid.uuid4()})
    finish = AsyncMock(return_value=None)
    interim = AsyncMock()
    queued = [{"content": "extra"}] if scenario in ("interrupt_owned", "interrupt_lost") else []
    collect = AsyncMock(side_effect=[queued, []])
    apply = AsyncMock(return_value=[])
    # 아래 with 에 항목을 더 넣으면 Python 3.12 컴파일러가 강제 종료된다(중첩 한도). 새 대체는 monkeypatch 로 건다.
    monkeypatch.setattr(chat, "_collect_queued_interrupts", collect)
    monkeypatch.setattr(chat._interrupt_lifecycle, "apply_interrupts", apply)
    monkeypatch.setattr(
        chat._interrupt_attachments, "build_interrupt_attachment_payload", AsyncMock(return_value=("", [])),
    )
    with (
        patch("app.services.chat_service.get_pool", return_value=_Pool(conn)),
        patch("app.services.chat_service._get_or_create_turn_execution", new=create),
        patch("app.services.chat_service._interim_save_streaming", new=interim),
        patch("app.services.chat_service.create_trace", return_value=None),
        patch("app.services.chat_service._get_last_html_artifact", new=AsyncMock(return_value=None)),
        patch(
            "app.services.context_builder.build_messages_context",
            new=context,
        ),
        patch(
            "app.services.intent_router.classify",
            new=AsyncMock(return_value=SimpleNamespace(
                intent="general", model="gpt-5.5", use_tools=False, tool_group=None,
                use_gemini_direct=True, gemini_mode=None,
            )),
        ),
        patch("app.services.model_selector._get_default_llm_model_from_db", new=AsyncMock(return_value="gpt-5.5")),
        patch("app.services.contradiction_detector.detect_contradictions", new=AsyncMock(return_value="")),
        patch("app.services.chat_embedding_service.embed_texts", new=AsyncMock(return_value=[])),
        patch("app.services.semantic_cache.SemanticCache.lookup", new=AsyncMock(return_value=None)),
        patch("app.services.output_validator.validate_response", return_value=SimpleNamespace(is_valid=True)),
        patch("app.services.response_critic.critique_response", new=AsyncMock(return_value=None)),
        patch("app.services.chat_service._save_message", new=save),
        patch("app.services.chat_service._save_and_update_session", new=finish),
        patch("app.services.model_selector.call_stream", new=_call_stream),
    ):
        _ = [
            c async for c in chat.send_message_stream(
                session_id=session_id, content="q", attachments=[],
                response_mode="fast", client_env=None,
            )
        ]
    chat._execution_owner_epochs.pop(execution_id, None)
    captured.update(collect=collect, apply=apply)
    return captured, save, finish, interim


@pytest.mark.parametrize("scenario,expected", [
    ("other", 0), ("same", 0), ("owned", 1), ("unknown", 1),
    ("missing", 1), ("error", 1), ("fallback", 1),
])
async def test_real_stream_checks_ownership(monkeypatch, caplog, scenario, expected):
    with caplog.at_level(logging.WARNING):
        captured, save, finish, interim = await _run_ownership_turn(monkeypatch, scenario)
    assert captured["calls"] == expected
    if scenario in ("other", "same"):
        finish.assert_not_awaited()
        interim.assert_not_awaited()
    if scenario == "owned":
        finish.assert_awaited_once()
        assert "ok" in str(finish.await_args)
    if scenario in ("other", "same", "fallback"):
        assert "execution_model_start_fenced" in caplog.text
    if scenario == "error":
        assert "execution_model_ownership_check_failed" in caplog.text


@pytest.mark.parametrize("owned", [False, True])
async def test_deferred_helper_checks_before_collect(monkeypatch, owned):
    collect = AsyncMock(side_effect=[[{"content": "extra"}], []])
    apply = AsyncMock(return_value=[])
    model = MagicMock()

    async def stream(**kwargs):
        model()
        yield {"type": "done"}

    monkeypatch.setattr(chat, "_owns_execution_before_model_start", AsyncMock(return_value=owned))
    monkeypatch.setattr(chat, "_collect_queued_interrupts", collect)
    monkeypatch.setattr(chat._interrupt_lifecycle, "apply_interrupts", apply)
    monkeypatch.setattr(chat._interrupt_attachments, "build_interrupt_attachment_payload", AsyncMock(return_value=("", [])))
    with patch("app.services.model_selector.call_stream", stream):
        _ = [event async for event in chat._apply_deferred_interrupts_to_state(
            session_id=str(uuid4()), state={}, messages=[], system_prompt="",
            intent_result=None, tools_for_api=[], model_override=None,
        )]
    assert apply.await_count == int(owned)
    assert model.call_count == int(owned)
    if not owned:
        collect.assert_not_awaited()


@pytest.mark.parametrize("owned", [False, True])
async def test_inline_deferred_checks_before_collect(monkeypatch, owned):
    captured, _, _, _ = await _run_ownership_turn(monkeypatch, "interrupt_owned" if owned else "interrupt_lost")
    assert captured["apply"].await_count == int(owned)
    assert captured["calls"] == 1 + int(owned)
    if not owned:
        captured["collect"].assert_not_awaited()


@pytest.mark.parametrize("lose_after_first", [False, True])
async def test_resume_fence_refunds_only_charged_attempt(monkeypatch, caplog, lose_after_first):
    session_id, execution_id = str(uuid4()), str(uuid4())
    conn = AsyncMock()
    conn.fetch.return_value = []
    conn.fetchrow.return_value = None
    conn.fetchval.return_value = 0
    calls = []

    async def stream(**kwargs):
        calls.append(kwargs)
        yield {"type": "error", "content": "codex_relay_busy"}

    claim = AsyncMock(return_value=1)
    refund = AsyncMock()
    monkeypatch.setattr(chat, "get_pool", lambda: _Pool(conn))
    monkeypatch.setattr(chat, "_is_local_active_api_slot", lambda: True)
    monkeypatch.setattr(chat, "_load_execution_response_mode", AsyncMock(return_value=None))
    monkeypatch.setattr(chat, "_wait_for_resume_slot_cooldown", AsyncMock())
    monkeypatch.setattr(chat, "_interrupt_execution_if_newer_user", AsyncMock(return_value=False))
    monkeypatch.setattr(chat, "_build_resume_vision_blocks", AsyncMock(return_value=([], "")))
    monkeypatch.setattr(chat, "_claim_resume_model_attempt", claim)
    monkeypatch.setattr(chat, "_refund_fenced_resume_attempt", refund)
    owns = AsyncMock(side_effect=[True, False] if lose_after_first else [False])
    monkeypatch.setattr(chat, "_owns_execution_before_model_start", owns)
    monkeypatch.setattr(chat._redis_stream, "reconstruct_from_stream", AsyncMock(return_value=("", False)))
    monkeypatch.setattr(chat._redis_stream, "publish_token", AsyncMock())
    monkeypatch.setattr(chat._redis_stream, "mark_stream_done", AsyncMock())
    monkeypatch.setattr(chat._heartbeat_asyncio, "sleep", AsyncMock())
    with (
        patch("app.services.model_selector.call_stream", stream),
        patch("app.services.context_builder.build_messages_context", new=AsyncMock(return_value=([], "system"))),
        patch("app.services.tool_registry.ToolRegistry.get_tools", return_value=[]),
        patch("app.services.model_selector._get_default_llm_model_from_db", new=AsyncMock(return_value="gpt-5.5")),
        caplog.at_level(logging.WARNING),
    ):
        await chat._resume_single_stream(
            session_id, None, "", "question", "AADS", execution_id=execution_id, owner_epoch=7,
        )
    # 다른 오류로 일찍 끝나도 호출 0회가 되므로, 소유권 확인에서 멈춘 것을 함께 본다.
    assert owns.await_count == 1 + int(lose_after_first)
    assert "resume_worker_fenced_out" in caplog.text and "model_start_fenced" in caplog.text
    assert len(calls) == int(lose_after_first)
    assert claim.await_count == int(lose_after_first)
    assert refund.await_count == int(lose_after_first)
