from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
import uuid

import pytest
from fastapi import Response

from app.services import chat_cleanup_service, chat_service
from app.routers import chat as chat_router
from app.core import interrupt_queue
from app.services.chat_interrupt_lifecycle import INTERRUPT_APPEND_SEPARATOR


def test_fast_recovery_model_override_is_removed():
    """Interrupted recovery must retain its selected peer model instead of forcing a fast model."""
    with open(chat_service.__file__, encoding="utf-8") as source_file:
        source = source_file.read()

    assert "AADS_FAST_RECOVERY_MODELS" not in source
    assert "resume_fast_recovery_model" not in source
    assert "_select_fast_recovery_model" not in source


def test_stale_placeholder_defaults_match_chat_recovery_contract(monkeypatch):
    monkeypatch.delenv("STALE_PLACEHOLDER_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("STALE_CLEANUP_INTERVAL_SEC", raising=False)

    # 2026-09-14 에 90 → 900 으로 올라갔다. 이 서버 채팅 턴은 실측 2~61분이라
    # 90초 기본값은 정상적으로 긴 턴을 멈춘 응답으로 오인해 죽였다.
    # `.env` 가 빠져도 안전하도록 **기본값 자체**를 올린 것이므로, 이 테스트가
    # 지켜야 하는 것은 "90" 이 아니라 "환경변수 없이도 900" 이다.
    assert chat_service.get_stale_placeholder_timeout_sec() == 900
    assert chat_service.get_stale_cleanup_interval_sec() == 30


class _AcquireCtx:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _Pool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return _AcquireCtx(self._conn)


class _TransactionCtx:
    async def __aenter__(self):
        return None

    async def __aexit__(self, exc_type, exc, tb):
        return False


@pytest.fixture
def mock_chat_background_models(monkeypatch):
    from app.services import fact_extractor, self_evaluator

    monkeypatch.setattr(fact_extractor, "extract_facts", AsyncMock())
    monkeypatch.setattr(self_evaluator, "evaluate_response", AsyncMock())
    monkeypatch.setattr(self_evaluator, "auto_reflexion_loop", AsyncMock())


@pytest.mark.asyncio
async def test_get_last_html_artifact():
    session_id = str(uuid.uuid4())
    artifact_id = uuid.uuid4()
    message_id = uuid.uuid4()
    created_at = datetime.now(timezone.utc)

    empty_conn = AsyncMock()
    empty_conn.fetchrow = AsyncMock(return_value=None)
    with patch("app.services.chat_service.get_pool", return_value=_Pool(empty_conn)):
        assert await chat_service._get_last_html_artifact(session_id) is None

    row_conn = AsyncMock()
    row_conn.fetchrow = AsyncMock(return_value={
        "id": artifact_id,
        "title": "Landing Page",
        "content": "<html>preview</html>",
        "message_id": message_id,
        "created_at": created_at,
    })
    with patch("app.services.chat_service.get_pool", return_value=_Pool(row_conn)):
        result = await chat_service._get_last_html_artifact(session_id)

    assert result == {
        "id": artifact_id,
        "title": "Landing Page",
        "content": "<html>preview</html>",
        "message_id": message_id,
        "created_at": created_at,
    }


def test_edit_intent_detection():
    assert chat_service._is_html_edit_intent("이 부분 파란색으로 바꿔")
    assert chat_service._is_html_edit_intent("make the button bigger")
    assert not chat_service._is_html_edit_intent("이 HTML의 구조를 설명해줘")
    assert not chat_service._is_html_edit_intent("")


def test_runner_fast_path_prompt_block_instructs_batch_background_work():
    prompt = chat_service._runner_fast_path_prompt_block()

    assert "pipeline_runner_submit_batch" in prompt
    assert "60초 이상" in prompt
    assert "parallel_group" in prompt
    assert "depends_on_key" in prompt
    assert "XS 또는 S" in prompt
    assert "채팅 응답을 완료" in prompt


def test_normalize_pipeline_runner_intent_keeps_ceo_report_visible():
    content = "즉시 수집 실행을 다시 실측하겠습니다. DB 반영 건수와 차단 원인을 보고합니다."

    assert chat_service._normalize_final_assistant_intent("pipeline_runner", content) == "execute"


def test_normalize_pipeline_runner_intent_keeps_runner_notifications_hidden():
    content = "🔔 **[CEO 승인 요청]** `runner-12345678` 프로젝트: AADS"

    assert chat_service._normalize_final_assistant_intent("pipeline_runner", content) == "pipeline_runner"


def test_normalize_pipeline_runner_intent_keeps_long_report_with_runner_id_visible():
    content = (
        "원인 분석 결과입니다. 실제 응답 버블은 DB에 저장됐지만 숨김 처리됐습니다. "
        "관련 작업 runner-12345678 상태와 Pipeline Runner 로그를 근거로 조치했습니다."
    )

    assert chat_service._normalize_final_assistant_intent("pipeline_runner", content) == "execute"


def test_fast_response_mode_skips_completion_contract():
    assert chat_service._should_enforce_completion_contract("fast") is False
    assert chat_service._should_enforce_completion_contract("quality") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("classified_model", "model_override"),
    [
        ("qwen-turbo", None),
        ("auto-default-llm", "auto-default-llm"),
    ],
)
async def test_send_message_stream_applies_db_default_over_auto_routed_models(
    classified_model, model_override, mock_chat_background_models,
):
    captured = {}
    preload_id, rag_id = uuid.uuid4(), uuid.uuid4()
    session_id = str(uuid.uuid4())
    execution_id = uuid.uuid4()
    conn = AsyncMock()
    conn.transaction = Mock(return_value=_TransactionCtx())

    async def _mock_fetchrow(query, *args):
        if "FROM chat_messages WHERE idempotency_key" in query:
            return None
        if "WHERE session_id = $1 AND role = 'user' AND content = $2" in query:
            return None
        if "FROM chat_workspaces w" in query:
            return {
                "workspace_id": uuid.uuid4(),
                "workspace_name": "AADS",
                "system_prompt": "BASE_SYSTEM",
                "workspace_settings": {},
                "role_key": "",
                "session_settings": {},
            }
        if "FROM chat_session_stats" in query:
            return {"cost_total": 0, "message_count": 0}
        if "SELECT settings FROM chat_users" in query:
            return {"settings": {}}
        return None

    conn.fetchrow = AsyncMock(side_effect=_mock_fetchrow)
    conn.fetch = AsyncMock(return_value=[])
    conn.fetchval = AsyncMock(return_value=execution_id)

    async def _build_context(*, fact_hits_out, **kwargs):
        fact_hits_out.update(prompt_inject={preload_id}, semantic_search={rag_id})
        return [{"role": "user", "content": "응답 테스트"}], "BASE_SYSTEM"

    async def _mock_call_stream(*, intent_result, **kwargs):
        captured["model"] = intent_result.model
        log_fact.assert_called_once_with({preload_id}, 'prompt_inject', count=False)
        mark_fact.assert_called_once_with({rag_id}, 'semantic_search')
        assert "BASE_SYSTEM" in kwargs['system_prompt']
        yield {"type": "delta", "content": "라우팅 정상"}
        yield {"type": "done", "model": intent_result.model, "cost": "0", "input_tokens": 1, "output_tokens": 2}

    saved = AsyncMock(return_value=None)

    with (
        patch("app.services.chat_service.get_pool", return_value=_Pool(conn)),
        patch("app.services.chat_service.create_trace", return_value=None),
        patch("app.services.chat_service._get_last_html_artifact", new=AsyncMock(return_value=None)),
        patch("app.services.context_builder.build_messages_context", new=_build_context),
        patch("app.core.memory_recall.mark_referenced") as mark_fact,
        patch("app.core.memory_recall.record_fact_recall") as log_fact,
        patch(
            "app.services.intent_router.classify",
            new=AsyncMock(return_value=SimpleNamespace(
                intent="general",
                model=classified_model,
                use_tools=False,
                tool_group=None,
                use_gemini_direct=True,
                gemini_mode=None,
            )),
        ),
        patch("app.services.model_selector._get_default_llm_model_from_db", new=AsyncMock(return_value="gpt-5.5")),
        patch("app.services.contradiction_detector.detect_contradictions", new=AsyncMock(return_value="")),
        patch("app.services.chat_embedding_service.embed_texts", new=AsyncMock(return_value=[])),
        patch("app.services.semantic_cache.SemanticCache.lookup", new=AsyncMock(return_value=None)),
        patch("app.services.output_validator.validate_response", return_value=SimpleNamespace(is_valid=True)),
        patch("app.services.response_critic.critique_response", new=AsyncMock(return_value=None)),
        patch("app.services.chat_service._save_message", new=AsyncMock(return_value={"id": uuid.uuid4()})),
        patch("app.services.chat_service._save_and_update_session", new=saved),
        patch("app.services.model_selector.call_stream", new=_mock_call_stream),
    ):
        chunks = [
            chunk
            async for chunk in chat_service.send_message_stream(
                session_id=session_id,
                content="응답 테스트",
                attachments=[],
                model_override=model_override,
                response_mode="fast",
            )
        ]

    assert captured["model"] == "gpt-5.5"
    assert any('"type": "delta"' in chunk for chunk in chunks)
    assert saved.await_args.args[1] == "라우팅 정상"
    assert saved.await_args.kwargs["model_used"] == "gpt-5.5"


def test_dedupe_recovery_like_messages_keeps_longest_recovery_message():
    shared_prefix = "partial prefix answer " * 3
    messages = [
        {"id": "u1", "role": "user", "content": "질문", "model_used": None},
        {"id": "a1", "role": "assistant", "content": f"{shared_prefix}A", "model_used": "recovered"},
        {"id": "a2", "role": "assistant", "content": f"{shared_prefix}A with more detail", "model_used": "recovered_from_redis"},
        {"id": "a3", "role": "assistant", "content": "최종 정상 응답", "model_used": "gpt-5.4"},
    ]

    deduped = chat_service._dedupe_recovery_like_messages(messages)

    assert [message["id"] for message in deduped] == ["u1", "a2", "a3"]


def test_normalize_tool_events_accepts_legacy_names_and_codex_events():
    events = chat_service.normalize_tool_events([
        "web_search",
        {"type": "tool_use", "tool_name": "run_remote_command", "tool_input": {"command": "pwd"}},
        {"type": "tool_result", "tool_name": "run_remote_command", "content": "ok"},
        {"type": "thinking", "thinking": "checking"},
    ])

    assert events == [
        {"type": "tool_use", "tool_name": "web_search", "tool_use_id": "", "tool_input": {}},
        {"type": "tool_use", "tool_name": "run_remote_command", "tool_use_id": "", "tool_input": {"command": "pwd"}},
        {"type": "tool_result", "tool_name": "run_remote_command", "tool_use_id": "", "content": "ok"},
        {"type": "thinking", "content": "checking"},
    ]


def test_normalize_tool_events_preserves_call_timestamps_for_latency():
    """at 이 보존돼야 llmops_tool_calls.latency_ms 를 계산할 수 있다.

    2026-09-17: 계측 복구 배포 이후에도 이 경로를 탄 trace 만 latency 가 NULL 이었다.
    원인은 정규화가 tool_use/tool_result 의 at(호출·수신 시각)을 떨어뜨린 것이다.
    """
    events = chat_service.normalize_tool_events([
        {"type": "tool_use", "tool_name": "query_database", "tool_use_id": "t1", "at": 1000.0},
        {"type": "tool_result", "tool_name": "query_database", "tool_use_id": "t1", "content": "ok", "at": 1002.5},
    ])

    assert events[0]["at"] == 1000.0
    assert events[1]["at"] == 1002.5
    assert events[1]["tool_use_id"] == "t1"


def test_actionable_quoted_instruction_is_promoted_from_missed_reply_complaint():
    content = (
        "내가 지시한 지시내용에 응답이 없는데\n"
        '"뉴스매매 데일리 이거 비활성화 하라고했는데 내가 직접 화면에서 '
        '비활성화 할건데 화면 확인하고 내가 비활성화 할수 있게 조치하고 보고해" '
        "이렇게 마지막 채팅창 대화버블에 남아있는데 왜 응답을 못하는거지?"
    )

    promoted = chat_service._promote_actionable_quoted_instruction(content)

    assert "[응답 누락 지적에서 추출한 현재 실행 지시]" in promoted
    assert "뉴스매매 데일리 이거 비활성화" in promoted
    assert "실제 처리해야 할 CEO 지시" in promoted


def test_actionable_quoted_instruction_does_not_promote_plain_quotes():
    content = '그가 "뉴스매매 데일리"라고 말했는데 의미가 뭐야?'

    assert chat_service._promote_actionable_quoted_instruction(content) == content


@pytest.mark.parametrize("header", [
    "📨 **담당의 답이 도착했습니다**",
    "[시스템] 다음 단계 승인 알림",
    "[담당에게 — 팀(1234abcd)의 질문]",
])
@pytest.mark.parametrize("intent", [None, "system_trigger"])
def test_automatic_quote_promotion_is_skipped(header, intent):
    original = f'{header}\n응답이 없어서 "환경변수만 보고 감사를 끄는 스위치"를 두지 않습니다'
    content = f'[이전 추가 지시] 확인해줘\n\n{original}'
    assert chat_service._promote_turn_quoted_instruction(content, original, intent, False, []) == content


def test_human_automatic_path_still_promotes_quote():
    original = '[시스템] 응답이 없어서 "화면을 확인하고 조치해줘"'
    assert "[응답 누락 지적에서 추출한 현재 실행 지시]" in chat_service._promote_turn_quoted_instruction(
        original, original, "system_trigger", True, []
    )
    assert chat_service._promote_turn_quoted_instruction(original, original, None, True, [1]) == original


@pytest.mark.parametrize("ending", ["를 두지 않습니다", "를 넣지 않는다", "를 쓰지 않도록", " 하지 마세요", " 하지 말 것", " 금지", " 안 됩니다", " 안 된다"])
def test_forbidden_quote_is_not_promoted_or_used_as_line_fallback(ending):
    content = f'응답이 없는데 "환경변수만 보고 감사를 끄는 스위치"{ending}'
    assert chat_service._promote_actionable_quoted_instruction(content) == content


def test_forbidden_quote_does_not_hide_next_instruction():
    content = '응답이 없는데 "환경변수만 보고 감사를 끄는 스위치"를 두지 않습니다. "화면을 확인하고 조치해줘"'
    assert chat_service._extract_actionable_quoted_instruction(content) == "화면을 확인하고 조치해줘"


@pytest.mark.parametrize("ending", ["를 처리하지 않았어", "가 반영되지 않았는데"])
def test_past_complaint_still_promotes_quote(ending):
    content = f'응답이 없는데 "화면을 확인하고 조치해줘"{ending}'
    assert chat_service._extract_actionable_quoted_instruction(content) == "화면을 확인하고 조치해줘"


def test_visible_message_filter_allows_hidden_streaming_placeholder_when_requested():
    active_filter = chat_service._visible_message_filter(is_active=True, include_streaming=True)
    inactive_filter = chat_service._visible_message_filter(is_active=False, include_streaming=True)

    assert "is_hidden = FALSE" in active_filter
    assert "OR intent = 'streaming_placeholder'" in active_filter
    assert "is_hidden = FALSE" in inactive_filter
    assert "OR intent = 'streaming_placeholder'" in inactive_filter
    assert "intent IN ('runner_response', 'interrupted_partial', '_archived_partial')" in active_filter
    assert "quality_details->>'final_message_id'" in active_filter
    assert "> 200" not in active_filter
    assert "btrim(" in active_filter
    assert "AND intent IS DISTINCT FROM 'streaming_placeholder'" not in active_filter


def test_visible_message_filter_keeps_runner_ai_followup_visible():
    live_filter = chat_service._visible_message_filter(is_active=True, include_streaming=True)
    history_filter = chat_service._visible_message_filter(is_active=False, include_streaming=False)

    # The internal system_trigger row is persisted as hidden, but the AI response
    # produced from it must remain visible in the owning chat.  Excluding
    # runner_response here would silently undo the runner-notification contract.
    assert "intent IS DISTINCT FROM 'runner_response'" not in live_filter
    assert "intent IS DISTINCT FROM 'runner_response'" not in history_filter
    assert "intent IS DISTINCT FROM 'auto_reaction'" not in live_filter


def test_visible_message_filter_hides_streaming_placeholder_by_default_for_active_session():
    default_filter = chat_service._visible_message_filter(is_active=True, include_streaming=False)

    # 숨김 조건은 남아 있되, 러너 진행만 예외로 열어 준다(2026-09-17).
    # 예외 없이 `AND is_hidden = FALSE` 이던 것이 러너 메시지 525건을
    # 화면에서 통째로 지워, 러너가 32분을 일해도 대화가 조용했다.
    assert "is_hidden = FALSE" in default_filter
    assert "'pipeline_runner'" in default_filter
    assert "AND intent IS DISTINCT FROM 'streaming_placeholder'" in default_filter


def test_auto_message_exclude_filter_only_checks_runner_markers_near_head():
    assert "intent IS DISTINCT FROM 'pipeline_runner'" not in chat_service._AUTO_MESSAGE_EXCLUDE_FILTER
    assert "left(ltrim(COALESCE(content, '')), 240) LIKE '%[Pipeline Runner]%'" in chat_service._AUTO_MESSAGE_EXCLUDE_FILTER
    assert "content LIKE '%[Pipeline Runner]%'" not in chat_service._AUTO_MESSAGE_EXCLUDE_FILTER


def test_history_filter_excludes_hidden_runner_notifications():
    history_filter = chat_service._history_exclusion_sql()

    assert "'pipeline_c'" in history_filter
    assert "'runner_notification'" in history_filter
    assert "'ai_review_warning'" in history_filter


@pytest.mark.asyncio
async def test_list_messages_minimal_is_read_only_and_selects_light_fields():
    session_id = str(uuid.uuid4())
    tenant_id = str(uuid.uuid4())
    created_at = datetime.now(timezone.utc)
    message_id = uuid.uuid4()

    conn = AsyncMock()
    conn.fetchval = AsyncMock(return_value=None)
    conn.fetch = AsyncMock(return_value=[
        {
            "id": message_id,
            "role": "assistant",
            "content": "요약된 응답",
            "created_at": created_at,
            "status": "completed",
        }
    ])
    conn.execute = AsyncMock()

    with patch("app.services.chat_service.get_pool", return_value=_Pool(conn)):
        result = await chat_service.list_messages(
            session_id,
            limit=5,
            sort="desc",
            fields="minimal",
            read_only=True,
            tenant_id=tenant_id,
        )

    query = " ".join(conn.fetch.await_args.args[0].split())
    assert "SELECT id, session_id, role, LEFT(content, 200) AS content" in query
    assert "tenant_id = $4" in query
    assert "AS has_tools" in query
    assert "AS tool_count" in query
    assert "AS tool_names" in query
    assert "SELECT *" not in query
    assert "thinking_summary" not in query
    assert "embedding" not in query
    conn.execute.assert_not_awaited()
    assert result == [
        {
            "id": message_id,
            "role": "assistant",
            "content": "요약된 응답",
            "created_at": created_at,
            "status": "completed",
        }
    ]


@pytest.mark.asyncio
async def test_list_messages_render_keeps_content_and_omits_heavy_detail_fields():
    session_id = str(uuid.uuid4())
    tenant_id = str(uuid.uuid4())
    created_at = datetime.now(timezone.utc)
    message_id = uuid.uuid4()
    content = "완성된 보고서 본문" * 100

    conn = AsyncMock()
    conn.fetchval = AsyncMock(return_value=None)
    conn.fetch = AsyncMock(return_value=[{
        "id": message_id,
        "session_id": uuid.UUID(session_id),
        "execution_id": None,
        "role": "assistant",
        "content": content,
        "intent": None,
        "model_used": "test-model",
        "created_at": created_at,
        "tools_called": [],
        "has_tools": True,
        "tool_count": 3,
        "tool_names": ["query_database"],
        "status": "completed",
    }])
    conn.execute = AsyncMock()

    with patch("app.services.chat_service.get_pool", return_value=_Pool(conn)):
        result = await chat_service.list_messages(
            session_id,
            limit=5,
            sort="desc",
            fields="render",
            tenant_id=tenant_id,
        )

    query = " ".join(conn.fetch.await_args.args[0].split())
    assert "role, content, model_used" in query
    assert "'[]'::jsonb AS tools_called" in query
    assert "AS has_tools" in query
    assert "AS tool_count" in query
    assert "AS tool_names" in query
    assert "thinking_summary" not in query
    assert "CASE WHEN quality_details IS NULL THEN NULL" in query
    assert "jsonb_strip_nulls(jsonb_build_object(" in query
    assert "embedding" not in query
    assert result[0]["content"] == content
    assert result[0]["has_tools"] is True
    assert result[0]["tool_count"] == 3


@pytest.mark.asyncio
async def test_repair_completed_execution_message_flags_clears_interrupted_badge():
    message_id = uuid.uuid4()
    execution_id = uuid.uuid4()
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[
        {
            "id": message_id,
            "execution_id": execution_id,
            "assistant_message_id": message_id,
            "final_model": "gpt-5.5",
            "content_len": 47,
            "created_at": datetime.now(timezone.utc),
        }
    ])
    conn.execute = AsyncMock()
    messages = [
        {
            "id": str(message_id),
            "role": "assistant",
            "execution_id": str(execution_id),
            "intent": "interrupted_partial",
            "model_used": "interrupted",
            "content": "최종 보고입니다.\n\n_(응답이 중단되어 여기까지 보존되었습니다.)_",
        }
    ]

    result = await chat_service._repair_completed_execution_message_flags(
        conn,
        messages,
        "unit",
    )

    assert result[0]["intent"] is None
    assert result[0]["model_used"] == "gpt-5.5"
    assert "응답이 중단" not in result[0]["content"]
    assert conn.execute.await_count == 2


@pytest.mark.asyncio
async def test_repair_completed_execution_message_flags_archives_duplicate_terminal_bubbles():
    execution_id = uuid.uuid4()
    placeholder_id = uuid.uuid4()
    interrupted_id = uuid.uuid4()
    created_at = datetime.now(timezone.utc)
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[
        {
            "id": placeholder_id,
            "execution_id": execution_id,
            "assistant_message_id": None,
            "final_model": "gpt-5.5",
            "content_len": 120,
            "created_at": created_at,
        },
        {
            "id": interrupted_id,
            "execution_id": execution_id,
            "assistant_message_id": None,
            "final_model": "gpt-5.5",
            "content_len": 220,
            "created_at": created_at + timedelta(seconds=1),
        },
    ])
    conn.execute = AsyncMock(return_value="UPDATE 1")
    messages = [
        {
            "id": str(placeholder_id),
            "role": "assistant",
            "execution_id": str(execution_id),
            "intent": "streaming_placeholder",
            "model_used": "streaming",
            "content": "짧은 부분 응답\n\n⏳ _생성 중..._",
        },
        {
            "id": str(interrupted_id),
            "role": "assistant",
            "execution_id": str(execution_id),
            "intent": "interrupted_partial",
            "model_used": "interrupted",
            "content": "더 긴 최종 응답입니다.\n\n_(이전 지시 응답은 여기까지 보존되고, 최신 지시를 이어서 처리합니다.)_",
        },
    ]

    result = await chat_service._repair_completed_execution_message_flags(
        conn,
        messages,
        "unit",
    )

    assert len(result) == 1
    assert result[0]["id"] == str(interrupted_id)
    assert result[0]["intent"] is None
    assert result[0]["model_used"] == "gpt-5.5"
    assert "이전 지시 응답" not in result[0]["content"]
    assert conn.execute.await_count == 2


@pytest.mark.asyncio
async def test_archive_interrupted_siblings_for_completed_execution_only_hides_same_execution_partials():
    execution_id = uuid.uuid4()
    final_message_id = uuid.uuid4()
    conn = AsyncMock()
    conn.execute = AsyncMock(return_value="UPDATE 2")

    result = await chat_service._archive_interrupted_siblings_for_completed_execution(
        conn,
        execution_id,
        final_message_id,
        reason="unit_completed",
    )

    assert result == 2
    sql = " ".join(conn.execute.await_args.args[0].split())
    assert "WHERE execution_id = $1" in sql
    assert "AND id <> $2" in sql
    assert "intent IN ('streaming_placeholder', 'interrupted_partial', 'interruption_notice')" in sql
    assert "quality_details" in sql
    assert conn.execute.await_args.args[1] == execution_id
    assert conn.execute.await_args.args[2] == final_message_id


@pytest.mark.asyncio
async def test_get_message_full_normalizes_tools_for_hydrate():
    message_id = uuid.uuid4()
    session_id = uuid.uuid4()
    tenant_id = str(uuid.uuid4())
    created_at = datetime.now(timezone.utc)

    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={
        "id": message_id,
        "session_id": session_id,
        "role": "assistant",
        "content": "full answer",
        "tools_called": ["web_search"],
        "created_at": created_at,
    })

    with patch("app.services.chat_service.get_pool", return_value=_Pool(conn)):
        result = await chat_service.get_message(str(message_id), tenant_id=tenant_id)

    query = " ".join(conn.fetchrow.await_args.args[0].split())
    assert "WHERE id = $1 AND tenant_id = $2" in query

    assert result["content"] == "full answer"
    assert result["tools_called"] == [
        {"type": "tool_use", "tool_name": "web_search", "tool_use_id": "", "tool_input": {}}
    ]
    assert result["has_tools"] is True
    assert result["tool_count"] == 1
    assert result["tool_names"] == ["web_search"]


def test_message_response_headers_include_timing_size_and_row_count():
    response = Response()
    payload = [{"id": str(uuid.uuid4()), "role": "user", "content": "hi"}]

    chat_router._set_message_response_headers(response, 0.0, payload)

    assert response.headers["X-Response-Time"].endswith("ms")
    assert int(response.headers["X-Payload-Bytes"]) > 0
    assert response.headers["X-Row-Count"] == "1"


@pytest.mark.asyncio
async def test_streaming_status_revisions_match_visible_message_filter():
    session_id = uuid.uuid4()
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={
        "message_count": 1,
        "message_changed_at": datetime.now(timezone.utc),
        "placeholder_count": 0,
        "placeholder_changed_at": None,
        "artifact_count": 0,
        "artifact_changed_at": None,
        "last_message_id": str(uuid.uuid4()),
    })

    with patch("app.routers.chat._chat_messages_has_edited_at", AsyncMock(return_value=False)):
        result = await chat_router._get_streaming_status_revisions(session_id, conn)

    sql = " ".join(conn.fetchrow.await_args.args[0].split())
    assert result["last_message_id"]
    assert "COALESCE(m.is_hidden, FALSE) = FALSE" in sql
    assert "m.intent IS DISTINCT FROM '_deleted_duplicate'" in sql
    assert "left(ltrim(COALESCE(content, '')), 240) LIKE '%[Pipeline Runner]%'" in sql


@pytest.mark.asyncio
async def test_streaming_status_recovered_signal_uses_visible_message_filter():
    session_id = uuid.uuid4()
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(side_effect=[
        None,  # execution row
        None,  # active placeholder row
        None,  # recovered row
        None,  # interrupted row
        {
            "message_count": 0,
            "message_changed_at": None,
            "placeholder_count": 0,
            "placeholder_changed_at": None,
            "artifact_count": 0,
            "artifact_changed_at": None,
            "last_message_id": None,
        },
    ])
    conn.fetchval = AsyncMock(return_value=False)
    conn.execute = AsyncMock()

    with (
        patch("app.routers.chat.svc.get_session", AsyncMock(return_value={"id": str(session_id)})),
        patch("app.routers.chat._tenant_id", return_value=str(uuid.uuid4())),
        patch("app.core.db_pool.get_pool", return_value=_Pool(conn)),
        patch("app.routers.chat._chat_messages_has_edited_at", AsyncMock(return_value=False)),
    ):
        result = await chat_router.get_streaming_status(session_id)

    recovered_sql = " ".join(conn.fetchrow.await_args_list[2].args[0].split())
    assert result["is_streaming"] is False
    assert result["just_completed"] is False
    assert "COALESCE(is_hidden, FALSE) = FALSE" in recovered_sql
    assert "intent IS DISTINCT FROM '_deleted_duplicate'" in recovered_sql
    assert "left(ltrim(COALESCE(content, '')), 240) LIKE '%[Pipeline Runner]%'" in recovered_sql


def test_streaming_progress_markers_are_not_meaningful_partial_content():
    progress_only = (
        "⚠️ _GPT-5.5 (Codex CLI) 연결이 일시 중단되어 자동 재시도합니다._\n\n"
        "⏳ _AI가 응답을 생성 중입니다... (도구 0회 호출 중)_"
    )

    assert not chat_service._has_meaningful_partial_content(progress_only)
    assert chat_service._has_meaningful_partial_content("원인 분석 보고입니다.\n\n⏳ _생성 중..._")


def test_strip_resume_fail_markers_removes_interruption_marker():
    content = (
        "부분 응답\n\n"
        "⚠️ _서버 재시작 후 이어서 생성에 실패했습니다. 다시 질문해주세요._\n\n"
        "_(이전 응답은 중단 처리되었습니다. 최신 지시를 우선 처리합니다.)_"
    )

    assert chat_service._strip_resume_fail_markers(content) == "부분 응답"


def test_terminal_interrupt_marker_completes_memory_stream_once():
    session_id = str(uuid.uuid4())
    chat_service._streaming_state[session_id] = {
        "content": "부분 응답\n\n_(이전 응답은 중단 처리되었습니다. 최신 지시를 우선 처리합니다.)_",
        "started_at": chat_service._bg_time.monotonic(),
        "completed": False,
        "execution_id": str(uuid.uuid4()),
    }
    try:
        status = chat_service.get_streaming_status(session_id)
        assert status["is_streaming"] is False
        assert status["just_completed"] is True
        assert chat_service._streaming_state[session_id]["completed"] is True

        chat_service._streaming_state[session_id]["_completed_delivered_at"] = (
            chat_service._bg_time.monotonic() - 61
        )
        chat_service.get_streaming_status(session_id)
        assert session_id not in chat_service._streaming_state
    finally:
        chat_service._streaming_state.pop(session_id, None)
        chat_service._active_bg_tasks.pop(session_id, None)


def test_completed_memory_stream_without_done_event_does_not_emit_completion_signal():
    session_id = str(uuid.uuid4())
    chat_service._streaming_state[session_id] = {
        "content": "부분 응답",
        "started_at": chat_service._bg_time.monotonic(),
        "completed": True,
        "execution_id": str(uuid.uuid4()),
        "saw_done_event": False,
    }
    try:
        status = chat_service.get_streaming_status(session_id)
        assert status["is_streaming"] is False
        assert status["just_completed"] is False
        assert status["completion_token"] is None
    finally:
        chat_service._streaming_state.pop(session_id, None)
        chat_service._active_bg_tasks.pop(session_id, None)


@pytest.mark.asyncio
async def test_begin_streaming_turn_state_clears_previous_completion_in_place():
    session_id = str(uuid.uuid4())
    previous_execution_id = str(uuid.uuid4())
    stale_state = {
        "content": "이전 답변",
        "completed": True,
        "execution_id": previous_execution_id,
        "_completed_delivered_at": chat_service._bg_time.monotonic(),
    }
    chat_service._streaming_state[session_id] = stale_state

    try:
        fresh_state = chat_service._begin_streaming_turn_state(session_id)

        assert fresh_state is stale_state
        assert fresh_state["content"] == ""
        assert fresh_state["completed"] is False
        assert fresh_state["execution_id"] is None
        assert "_completed_delivered_at" not in fresh_state
        assert chat_service.get_streaming_status(session_id)["just_completed"] is False

        new_execution_id = str(uuid.uuid4())
        bound_state = chat_service._bind_streaming_turn_execution(
            session_id,
            new_execution_id,
        )
        assert bound_state is stale_state
        assert bound_state["execution_id"] == new_execution_id
        assert bound_state["completed"] is False
    finally:
        chat_service._streaming_state.pop(session_id, None)


@pytest.mark.asyncio
async def test_stop_session_streaming_clears_stale_interrupt_stream_flag():
    session_id = str(uuid.uuid4())
    interrupt_queue.set_streaming(session_id, True)
    interrupt_queue.push_interrupt(session_id, "다시 실행해")

    try:
        result = await chat_service.stop_session_streaming(session_id)

        assert result["stopped"] is False
        assert interrupt_queue.is_streaming(session_id) is False
        assert [item["content"] for item in interrupt_queue.pop_pending_interrupts(session_id)] == ["다시 실행해"]
    finally:
        interrupt_queue.set_streaming(session_id, False)
        interrupt_queue.pop_interrupts(session_id)
        interrupt_queue.pop_pending_interrupts(session_id)
        chat_service._streaming_state.pop(session_id, None)
        chat_service._active_bg_tasks.pop(session_id, None)


@pytest.mark.asyncio
async def test_cleanup_stale_streaming_placeholders_promotes_message_and_interrupts_execution():
    session_id = str(uuid.uuid4())
    execution_id = str(uuid.uuid4())
    message_id = uuid.uuid4()
    conn = AsyncMock()
    async def fetch(query, *_args):
        if "-- continuation:source" in query:
            return [{"id": execution_id, "content": "부분 응답입니다.", "tools_called": None}]
        return [{
            "id": message_id,
            "session_id": session_id,
            "execution_id": execution_id,
            "content": "부분 응답입니다.\n\n⏳ _생성 중..._",
        }]

    conn.fetch.side_effect = fetch
    conn.fetchval = AsyncMock(return_value=None)
    conn.execute = AsyncMock(return_value="UPDATE 1")
    chat_service._streaming_state[session_id] = {
        "content": "",
        "completed": True,
        "started_at": chat_service._bg_time.monotonic(),
    }

    try:
        with patch("app.services.chat_service.get_pool", return_value=_Pool(conn)):
            result = await chat_service.cleanup_stale_streaming_placeholders(timeout_sec=600)

        executed_sql = [" ".join(call.args[0].split()) for call in conn.execute.await_args_list]
        assert result["cleaned"] == 1
        assert result["promoted"] == 1
        assert any("intent = 'interrupted_partial'" in sql for sql in executed_sql)
        assert any("UPDATE chat_turn_executions" in sql and "status = 'interrupted'" in sql for sql in executed_sql)
        assert any("UPDATE chat_sessions" in sql and "current_execution_id = NULL" in sql for sql in executed_sql)
        assert any("-- continuation:store" in sql for sql in executed_sql)
        assert chat_service._streaming_state[session_id]["completed"] is True
        assert "부분 응답입니다." in chat_service._streaming_state[session_id]["content"]
    finally:
        chat_service._streaming_state.pop(session_id, None)
        chat_service._active_bg_tasks.pop(session_id, None)


@pytest.mark.asyncio
async def test_cleanup_stale_streaming_placeholders_skips_live_session():
    session_id = str(uuid.uuid4())
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[
        {
            "id": uuid.uuid4(),
            "session_id": session_id,
            "execution_id": None,
            "content": "아직 실행 중",
        }
    ])
    conn.fetchval = AsyncMock()
    conn.execute = AsyncMock()
    chat_service._active_bg_tasks[session_id] = SimpleNamespace(done=lambda: False)

    try:
        with patch("app.services.chat_service.get_pool", return_value=_Pool(conn)):
            result = await chat_service.cleanup_stale_streaming_placeholders(timeout_sec=600)

        assert result["cleaned"] == 0
        assert result["skipped_active"] == 1
        assert conn.fetchval.await_count == 1
        conn.execute.assert_not_awaited()
    finally:
        chat_service._active_bg_tasks.pop(session_id, None)
        chat_service._streaming_state.pop(session_id, None)


@pytest.mark.asyncio
async def test_stale_content_safety_net_excludes_live_database_executions():
    conn = AsyncMock()
    stale_content_query = None

    async def fetch_rows(sql, *args):
        nonlocal stale_content_query
        if "m.created_at < NOW() - INTERVAL '60 seconds'" in sql:
            stale_content_query = sql
        return []

    conn.fetch = AsyncMock(side_effect=fetch_rows)
    conn.fetchval = AsyncMock(return_value=0)
    conn.execute = AsyncMock(return_value="UPDATE 0")

    with (
        patch("app.services.chat_service._is_local_active_api_slot", return_value=True),
        patch("app.services.chat_service.get_pool", return_value=_Pool(conn)),
    ):
        await chat_service.cleanup_stale_streaming_placeholders(timeout_sec=600)

    assert stale_content_query is not None
    normalized = " ".join(stale_content_query.split())
    assert "NOT EXISTS" in normalized
    assert "te_live.status IN ('running', 'retrying')" in normalized
    assert "te_live.completed_at IS NULL" in normalized


@pytest.mark.asyncio
async def test_hard_age_cleanup_uses_parameterized_error_message():
    execution_id = uuid.uuid4()
    session_id = uuid.uuid4()
    conn = AsyncMock()

    async def fetch_rows(sql, *args):
        if "te.created_at < NOW() - ($1::int * INTERVAL '1 second')" in sql:
            return [{"id": execution_id, "session_id": session_id}]
        return []

    conn.fetch = AsyncMock(side_effect=fetch_rows)
    conn.fetchval = AsyncMock(return_value=0)
    conn.execute = AsyncMock(return_value="UPDATE 1")

    with (
        patch("app.services.chat_service._is_local_active_api_slot", return_value=True),
        patch("app.services.chat_service.get_pool", return_value=_Pool(conn)),
    ):
        await chat_service.cleanup_stale_streaming_placeholders(timeout_sec=600)

    hard_age_calls = [
        call
        for call in conn.execute.await_args_list
        if "interrupt_category = 'watchdog_timeout'" in call.args[0]
        and "error_message" in call.args[0]
        and len(call.args) == 3
    ]
    assert len(hard_age_calls) == 1
    hard_age_sql, hard_age_execution_id, hard_age_reason = hard_age_calls[0].args
    assert "error_message = $2" in hard_age_sql
    assert "error_message = f'" not in hard_age_sql
    assert hard_age_execution_id == execution_id
    assert hard_age_reason == f"force_interrupted_hard_age_{chat_service._HARD_AGE_MAX_SECONDS}s"


@pytest.mark.asyncio
async def test_cleanup_overlong_running_executions_closes_live_task():
    session_id = str(uuid.uuid4())
    execution_id = str(uuid.uuid4())
    message_id = str(uuid.uuid4())
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[
        {
            "execution_id": execution_id,
            "session_id": session_id,
            "assistant_message_id": message_id,
            "partial_content": "오래 걸린 부분 응답",
            "actual_model": None,
            "requested_model": None,
            "age_seconds": 3600,
        }
    ])
    cancelled = {"called": False, "msg": None}
    task = SimpleNamespace(
        done=lambda: False,
        cancel=lambda msg=None: cancelled.update({"called": True, "msg": msg}),
    )
    chat_service._active_bg_tasks[session_id] = task
    chat_service._streaming_state[session_id] = {
        "content": "메모리의 오래 걸린 부분 응답",
        "completed": False,
        "started_at": chat_service._bg_time.monotonic() - 3600,
    }

    try:
        with patch("app.services.chat_service.get_pool", return_value=_Pool(conn)), patch(
            "app.services.chat_service._mark_execution_interrupted", new_callable=AsyncMock
        ) as mark_interrupted:
            result = await chat_service.cleanup_overlong_running_executions(timeout_sec=2700)

        assert result["closed"] == 1
        assert result["cancelled_active"] == 1
        assert cancelled == {"called": True, "msg": "active_stream_hard_timeout"}
        assert session_id not in chat_service._active_bg_tasks
        assert session_id not in chat_service._streaming_state
        mark_interrupted.assert_awaited_once()
        args, kwargs = mark_interrupted.await_args
        assert args[1] == session_id
        assert args[2] == execution_id
        assert args[3].startswith("active_stream_hard_timeout_after_2700s")
        assert "age=3600s" in args[3]
        assert "timeout=2700s" in args[3]
        assert "content_len=16" in args[3]
        assert kwargs["partial_content"] == "메모리의 오래 걸린 부분 응답"
        assert kwargs["placeholder_id"] == message_id
    finally:
        chat_service._active_bg_tasks.pop(session_id, None)
        chat_service._streaming_state.pop(session_id, None)


@pytest.mark.asyncio
async def test_cleanup_overlong_running_executions_defers_recent_meaningful_partial():
    session_id = str(uuid.uuid4())
    execution_id = str(uuid.uuid4())
    message_id = str(uuid.uuid4())
    conn = AsyncMock()
    conn.fetch = AsyncMock(side_effect=[
        [
            {
                "execution_id": execution_id,
                "session_id": session_id,
                "assistant_message_id": message_id,
                "partial_content": "충분히 긴 부분 응답입니다. " * 80,
                "actual_model": None,
                "requested_model": None,
                "age_seconds": 3127,
                "idle_seconds": 301,
            }
        ],
        [],
    ])
    task = SimpleNamespace(
        done=lambda: False,
        cancel=Mock(),
    )
    chat_service._active_bg_tasks[session_id] = task
    chat_service._streaming_state[session_id] = {
        "content": "충분히 긴 부분 응답입니다. " * 80,
        "completed": False,
        "started_at": chat_service._bg_time.monotonic() - 3127,
        "last_event_at": chat_service._bg_time.monotonic() - 301,
    }

    try:
        with patch("app.services.chat_service.get_pool", return_value=_Pool(conn)), patch(
            "app.services.chat_service._mark_execution_interrupted", new_callable=AsyncMock
        ) as mark_interrupted:
            result = await chat_service.cleanup_overlong_running_executions(timeout_sec=1500)

        assert result["closed"] == 0
        assert result["cancelled_active"] == 0
        task.cancel.assert_not_called()
        assert session_id in chat_service._active_bg_tasks
        assert session_id in chat_service._streaming_state
        mark_interrupted.assert_not_awaited()
    finally:
        chat_service._active_bg_tasks.pop(session_id, None)
        chat_service._streaming_state.pop(session_id, None)


def test_incomplete_progress_tail_is_not_completion_candidate():
    assert chat_service._looks_like_incomplete_progress_tail(
        "핵심 파일을 즉시 읽고 수정합니다. MCP 도구를 로드합니다."
    )
    assert chat_service._looks_like_incomplete_progress_tail(
        "프론트 페이지가 어느 API를 호출하는지 확인한 뒤 같은 API를 직접 호출하겠습니다."
    )
    assert chat_service._looks_like_incomplete_progress_tail(
        "운영 라우터와 DB 후보를 대조한 뒤 결과를 보고하겠습니다."
    )
    assert chat_service._looks_like_incomplete_progress_tail(
        "빌드 로그가 새 출력 없이 계속 진행 중입니다. 이전 로컬 빌드도 tra"
    )


def test_producer_interruption_reason_preserves_missing_done_subreason():
    state = {
        "content": "부분 응답",
        "started_at": chat_service._bg_time.monotonic() - 120,
        "last_event_at": chat_service._bg_time.monotonic() - 30,
        "tool_count": 2,
        "last_tool": "run_remote_command",
        "saw_done_event": False,
        "client_gone": False,
    }

    reason = chat_service._producer_interruption_diagnostic_reason(state)
    details = chat_service._parse_interrupt_diagnostic_reason(reason)

    assert reason.startswith("background_producer_incomplete_exit:missing_done_event")
    assert "tool_count=2" in reason
    assert "last_tool=run_remote_command" in reason
    assert details["interruption_reason_group"] == "background_producer_incomplete_exit"
    assert details["interruption_subreason"] == "missing_done_event"
    assert details["interrupted_tool_count"] == 2
    assert details["interrupted_client_gone"] is False


def test_producer_interruption_reason_preserves_client_gone_subreason():
    state = {
        "_producer_incomplete_exit": "client_gone_auto_cancel",
        "content": "브라우저 연결이 끊긴 뒤 보존된 부분 응답",
        "started_at": chat_service._bg_time.monotonic() - 80,
        "last_event_at": chat_service._bg_time.monotonic() - 70,
        "client_gone": True,
        "saw_done_event": False,
    }

    reason = chat_service._producer_interruption_diagnostic_reason(state)
    details = chat_service._parse_interrupt_diagnostic_reason(reason)

    assert reason.startswith("background_producer_incomplete_exit:client_gone_auto_cancel")
    assert "client_gone=True" in reason
    assert details["interruption_subreason"] == "client_gone_auto_cancel"
    assert details["interrupted_client_gone"] is True
    assert chat_service._looks_like_incomplete_progress_tail(
        "DB 상태를 추가 확인하겠습니다."
    )
    assert chat_service._looks_like_incomplete_progress_tail(
        "응답 일부\n\n⏳ 생성 중..."
    )


def test_resume_done_guard_rejects_graceful_stream_exit_without_done():
    with pytest.raises(RuntimeError, match="resume_stream_missing_done_event"):
        chat_service._require_resume_done_event(False)

    assert chat_service._require_resume_done_event(True) is None


def test_resume_retryable_accepts_incomplete_chunked_read():
    err = RuntimeError("peer closed connection without sending complete message body (incomplete chunked read)")

    assert chat_service._is_resume_retryable(err)
    assert chat_service._classify_interruption_reason(str(err)) == "connection_error"


def test_cross_provider_chat_fallback_chain_uses_claude_and_codex_peers():
    assert chat_service._cross_provider_chat_fallback_chain("claude-fable-5-1")[:3] == [
        "claude-fable-5-1",
        "gpt-6-astra",
        "gpt-5.6-sol",
    ]
    assert chat_service._cross_provider_chat_fallback_chain("gpt-6-astra")[:3] == [
        "gpt-6-astra",
        "claude-fable-5-1",
        "claude-opus-5-5",
    ]
    assert not any(
        "gemini" in model or "deepseek" in model
        for model in chat_service._cross_provider_chat_fallback_chain("qwen-turbo")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["weekly_limit", "quota_429", "first_timeout", "empty", "exhausted", "user_action", "superseded", "auth"],
)
async def test_pinned_chat_stream_retries_and_switches_only_on_provider_failure(failure, mock_chat_background_models):
    from app.services.model_selector import StreamStallError

    original = "claude-opus-5-5"
    codex = "codex:gpt-6.2-astra"
    agy = "antigravity:claude-opus-5-5-high"
    session_id = str(uuid.uuid4())
    execution_id = uuid.uuid4()
    conn = AsyncMock()
    conn.transaction = Mock(return_value=_TransactionCtx())

    async def fetchrow(query, *args):
        if "FROM chat_workspaces w" in query:
            return {
                "workspace_id": uuid.uuid4(), "workspace_name": "AADS", "system_prompt": "BASE_SYSTEM",
                "workspace_settings": {}, "role_key": "", "session_settings": {},
            }
        if "FROM chat_session_stats" in query:
            return {"cost_total": 0, "message_count": 0}
        if "SELECT settings FROM chat_users" in query:
            return {"settings": {}}
        return None

    conn.fetchrow.side_effect = fetchrow
    conn.fetch.return_value = []
    conn.fetchval.return_value = execution_id
    calls = []

    async def stream(*, model_override, **kwargs):
        calls.append((model_override, kwargs.get("retry_override", False)))
        if failure in {"user_action", "superseded"}:
            yield {"type": "interrupted", "reason": failure, "content": "429"}
        elif failure == "auth":
            yield {"type": "error", "content": "401 unauthorized"}
        elif failure == "exhausted" or model_override == codex:
            yield {"type": "done", "model": model_override, "cost": "0"}
        elif model_override == agy:
            yield {"type": "delta", "content": "재시도 후 동급 모델이 답변을 완료했습니다."}
            yield {"type": "done", "model": model_override, "cost": "0"}
        elif failure == "first_timeout":
            raise StreamStallError(model_override, "첫 출력 대기", 10)
        elif failure == "empty":
            yield {"type": "done", "model": original, "cost": "0"}
        elif failure == "quota_429":
            yield {"type": "error", "content": "429 usage limit"}
        else:
            yield {
                "type": "interrupted", "terminal": True, "reason": "provider_fallback_exhausted",
                "content": "You've hit your weekly limit",
            }

    saved = AsyncMock()
    switch = AsyncMock()
    with (
        patch("app.services.chat_service.get_pool", return_value=_Pool(conn)),
        patch("app.services.chat_service.create_trace", return_value=None),
        patch("app.services.chat_service._get_last_html_artifact", new=AsyncMock(return_value=None)),
        patch("app.services.context_builder.build_messages_context",
              new=AsyncMock(return_value=([{"role": "user", "content": "보고해"}], "BASE_SYSTEM"))),
        patch("app.services.intent_router.classify", new=AsyncMock(return_value=SimpleNamespace(
            intent="general", model=original, use_tools=False, tool_group=None, use_gemini_direct=False,
        ))),
        patch("app.services.contradiction_detector.detect_contradictions", new=AsyncMock(return_value="")),
        patch("app.services.chat_embedding_service.embed_texts", new=AsyncMock(return_value=[])),
        patch("app.services.output_validator.validate_response", return_value=SimpleNamespace(is_valid=True)),
        patch("app.services.response_critic.critique_response", new=AsyncMock(return_value=None)),
        patch("app.services.chat_service._save_message", new=AsyncMock(return_value={"id": uuid.uuid4()})),
        patch("app.services.chat_service._save_and_update_session", new=saved),
        patch("app.services.chat_service._pinned_same_tier_fallback_models", new=AsyncMock(return_value=[codex, agy])),
        patch("app.services.chat_service._persist_retry_model_switch", new=switch),
        patch("app.services.chat_service._mark_execution_interrupted", new=AsyncMock()),
        patch("app.services.chat_service._generation_heartbeat", new=AsyncMock()),
        patch("app.services.chat_service._heartbeat_asyncio.sleep", new=AsyncMock()),
        patch("app.services.model_selector.call_stream", new=stream),
    ):
        events = [
            json.loads(chunk.removeprefix("data: ").strip())
            async for chunk in chat_service.send_message_stream(
                session_id=session_id, content="보고해", attachments=[], model_override=original,
            )
            if chunk.startswith("data: {")
        ]

    errors = [event for event in events if event["type"] == "error"]
    if failure in {"user_action", "superseded", "auth"}:
        assert calls == [(original, False)]
        assert [error["reason"] for error in errors] == ["pinned_model_failed" if failure == "auth" else failure]
        assert "폴백이 모두 실패했습니다" not in errors[0]["content"]
        switch.assert_not_awaited()
        saved.assert_not_awaited()
        return

    assert calls == [(original, False)] * 3 + [(codex, True), (agy, True)]
    assert [call.args[2] for call in switch.await_args_list] == [codex, agy]
    chain = switch.await_args.args[1]
    assert [(entry["from"], entry["to"]) for entry in chain] == [(original, codex), (codex, agy)]
    if failure == "exhausted":
        assert len(errors) == 1
        assert "같은 모델 재시도와 동급 모델(codex·agy) 폴백이 모두 실패했습니다" in errors[0]["content"]
        saved.assert_not_awaited()
    else:
        assert errors == []
        assert [event["model"] for event in events if event["type"] == "done"] == [agy]
        saved.assert_awaited_once()
        assert saved.await_args.kwargs["fallback_info"] == chain
        assert saved.await_args.args[1].lstrip().startswith(f"[{original} 응답 실패")
        assert f"→ {agy}로 응답" in saved.await_args.args[1]


@pytest.mark.asyncio
async def test_pinned_resume_preserves_provider_and_tracks_fallbacks(monkeypatch):
    original = "codex:gpt-6.2-sol"
    codex = "codex:gpt-6.1-sol"
    agy = "antigravity:claude-sonnet-5-5-high"
    session_id, execution_id = str(uuid.uuid4()), str(uuid.uuid4())
    conn = AsyncMock()
    conn.fetch.return_value = []
    conn.fetchrow.return_value = None

    async def execution_value(query, *_args):
        if "um.model_used" in query:
            return original
        if "fallback_chain" in query:
            return "[]"
        return 0

    conn.fetchval.side_effect = execution_value
    called_models = []

    async def stream(*, model_override, **_kwargs):
        called_models.append(model_override)
        if model_override == agy:
            yield {"type": "delta", "content": "복구 응답입니다."}
            yield {"type": "done", "model": agy}
        else:
            yield {"type": "interrupted", "terminal": True, "reason": "provider_fallback_exhausted"}

    claim = AsyncMock(return_value=1)
    save = AsyncMock()
    publish = AsyncMock()
    monkeypatch.setattr(chat_service, "get_pool", lambda: _Pool(conn))
    monkeypatch.setattr(chat_service, "_is_local_active_api_slot", lambda: True)
    monkeypatch.setattr(chat_service, "_load_execution_response_mode", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_service, "_wait_for_resume_slot_cooldown", AsyncMock())
    monkeypatch.setattr(chat_service, "_interrupt_execution_if_newer_user", AsyncMock(return_value=False))
    monkeypatch.setattr(chat_service, "_build_resume_vision_blocks", AsyncMock(return_value=([], "")))
    monkeypatch.setattr(chat_service, "_pinned_same_tier_fallback_models", AsyncMock(return_value=[codex, agy]))
    monkeypatch.setattr(chat_service, "_claim_resume_model_attempt", claim)
    monkeypatch.setattr(chat_service, "_save_and_update_session", save)
    monkeypatch.setattr(chat_service._redis_stream, "reconstruct_from_stream", AsyncMock(return_value=("", False)))
    monkeypatch.setattr(chat_service._redis_stream, "publish_token", publish)
    monkeypatch.setattr(chat_service._redis_stream, "mark_stream_done", AsyncMock())
    monkeypatch.setattr(chat_service._heartbeat_asyncio, "sleep", AsyncMock())

    with (
        patch("app.services.model_selector.call_stream", stream),
        patch("app.services.context_builder.build_messages_context", new=AsyncMock(return_value=([], "system"))),
        patch("app.services.tool_registry.ToolRegistry.get_tools", return_value=[]),
    ):
        await chat_service._resume_single_stream(
            session_id, None, "이전 응답. ", "보고해", "AADS", execution_id=execution_id,
            requested_model=original, resume_model_override="claude-sonnet", owner_epoch=7,
        )

    assert called_models == [original] * 3 + [codex, agy]
    assert claim.await_count == len(called_models)
    save.assert_awaited_once()
    assert save.await_args.kwargs["requested_model"] == original
    assert save.await_args.kwargs["model_used"] == agy
    assert save.await_args.kwargs["expected_owner_epoch"] == 7
    assert [entry["to"] for entry in save.await_args.kwargs["fallback_info"]] == [codex, agy]
    assert save.await_args.args[1].lstrip().startswith(f"[{original} 응답 실패")
    assert f"→ {agy}로 응답" in json.loads(publish.await_args.args[1].removeprefix("data: "))["content"]


def test_active_stream_hard_timeout_is_auto_resumable():
    assert chat_service._should_auto_resume_interrupted_reason(
        "active_stream_hard_timeout_after_2700s age=2826s idle=68s content_len=4092"
    )


def test_stranded_auto_retry_markers_are_auto_resumable():
    assert chat_service._should_auto_resume_interrupted_reason(
        "recovery_auto_retry_scheduled"
    )
    assert chat_service._should_auto_resume_interrupted_reason(
        "interrupted_auto_retry_scheduled:background_producer_incomplete_exit:missing_done_event"
    )


def test_final_report_tail_is_completion_candidate():
    assert not chat_service._looks_like_incomplete_progress_tail(
        "수행 내역: 완료판정 가드를 적용했습니다.\n"
        "검증: pytest 통과.\n"
        "미완료: 브라우저 E2E는 미실행입니다."
    )


@pytest.mark.asyncio
async def test_rewrite_incomplete_final_report_once_accepts_complete_rewrite():
    session_id = uuid.uuid4()
    execution_id = uuid.uuid4()
    incomplete = "핵심 파일을 확인하고 DB 상태를 추가 조회하겠습니다."
    rewritten = (
        "수행 내역: 핵심 파일 확인과 DB 상태 점검을 진행했습니다.\n"
        "검증: 단위 테스트는 아직 실행하지 않았습니다.\n"
        "미완료/주의: 배포는 수행하지 않았습니다.\n"
        "다음 단계: 테스트 실행 후 배포 여부를 판단하면 됩니다."
    )

    with patch(
        "app.core.anthropic_client.call_llm_with_fallback",
        new=AsyncMock(return_value=rewritten),
    ):
        result = await chat_service._rewrite_incomplete_final_report_once(
            incomplete,
            session_id=session_id,
            execution_id=execution_id,
            raw_messages=[{"role": "user", "content": "원인 파악하고 보고해"}],
            tools_called=[{"name": "run_remote_command"}],
        )

    assert result == rewritten
    assert not chat_service._looks_like_incomplete_progress_tail(result)


@pytest.mark.asyncio
async def test_rewrite_incomplete_final_report_once_keeps_original_when_rewrite_still_incomplete():
    session_id = uuid.uuid4()
    execution_id = uuid.uuid4()
    incomplete = "핵심 파일을 확인하고 DB 상태를 추가 조회하겠습니다."

    with patch(
        "app.core.anthropic_client.call_llm_with_fallback",
        new=AsyncMock(return_value="이제 추가 로그를 확인하겠습니다."),
    ):
        result = await chat_service._rewrite_incomplete_final_report_once(
            incomplete,
            session_id=session_id,
            execution_id=execution_id,
            raw_messages=[],
            tools_called=[],
        )

    assert result == incomplete
    assert chat_service._looks_like_incomplete_progress_tail(result)


@pytest.mark.asyncio
async def test_save_and_update_session_preserves_realtime_response_by_default(monkeypatch):
    monkeypatch.delenv("AADS_PRESERVE_REALTIME_RESPONSE", raising=False)
    session_id = uuid.uuid4()
    execution_id = uuid.uuid4()
    placeholder_id = uuid.uuid4()
    realtime_text = "실시간 응답 원문입니다. 원하시는 방향을 알려주시면 즉시 수정 후 반영하겠습니다."
    conn = AsyncMock()
    conn.transaction = lambda: _TransactionCtx()
    conn.fetchrow = AsyncMock(return_value={
        "status": "running", "completed_at": None,
        "owner_instance": chat_service._EXECUTION_OWNER_INSTANCE,
        "owner_epoch": 1, "generation_id": None,
    })
    conn.fetchval = AsyncMock(return_value=placeholder_id)
    conn.execute = AsyncMock()

    with (
        patch("app.services.chat_service.get_pool", return_value=_Pool(conn)),
        patch(
            "app.services.chat_service._rewrite_incomplete_final_report_once",
            new=AsyncMock(),
        ) as rewrite,
        patch(
            "app.services.chat_service._apply_todo_completion_gate",
            new=AsyncMock(return_value=(realtime_text, {"all_completed": True})),
        ),
        patch("app.services.chat_service._execution_has_newer_user_message", new=AsyncMock(return_value=False)),
        patch("app.services.chat_service._archive_interrupted_siblings_for_completed_execution", new=AsyncMock()),
        patch("app.services.chat_service._mark_execution_interrupted", new=AsyncMock()) as mark_interrupted,
        patch("app.services.chat_service._extract_artifacts", new=AsyncMock()),
    ):
        await chat_service._save_and_update_session(
            session_id,
            realtime_text,
            execution_id=execution_id,
            raw_messages=[{"role": "user", "content": "보고해"}],
            model_used="antigravity-flash",
            tools_called=[],
            expected_owner_epoch=1,
        )

    rewrite.assert_not_awaited()
    mark_interrupted.assert_not_awaited()
    promoted = [
        call for call in conn.execute.await_args_list
        if "UPDATE chat_messages" in call.args[0] and "SET content = $1" in call.args[0]
    ]
    assert promoted
    assert promoted[0].args[1] == realtime_text


def test_normalize_glued_paragraph_breaks_and_separate_pre_tool_narration(monkeypatch):
    monkeypatch.delenv("AADS_PRESERVE_REALTIME_RESPONSE", raising=False)
    raw = (
        "권장안을 기준으로 범위를 분리하겠습니다."
        "원장에는 해당 마일스톤이 없어 점검을 진행합니다."
        "✅ **담당 지정과 업무 재배정을 완료했습니다.**\n\n"
        "| 항목 | 내용 |\n| --- | --- |\n| 담당 | 인프라관리자 | " + ("상세 설명 " * 15)
    )
    body, merged_thinking = chat_service._separate_pre_tool_narration(raw, "기존 사고 요약")
    assert body.startswith("✅ **담당 지정과 업무 재배정을 완료했습니다.**")
    assert merged_thinking is not None
    assert "[진행 경과]" in merged_thinking
    assert "권장안을 기준으로 범위를 분리하겠습니다." in merged_thinking
    assert "기존 사고 요약" in merged_thinking


@pytest.mark.asyncio
async def test_recommendation_with_reason_detection_and_synthesis():
    report_without_rec = (
        "### 1. 서버 점검 결과\n\n"
        "| 항목 | 상태 | 비고 |\n| --- | --- | --- |\n"
        "| aads-server | healthy | 정상 응답 확인 [DB 조회] |\n"
        "| disk_usage | 78% | 로그 정리 필요 [서버 실측] |\n"
        "현재 디스크 사용량이 임계치에 근접해 있어 정리가 필요한 상태입니다."
    )
    assert chat_service._requires_recommendation_with_reason("점검해서 보고해", "report", report_without_rec) is True
    assert chat_service._has_recommendation_with_reason(report_without_rec) is False

    synthesized_block = (
        "### 💡 권장안 및 사유\n"
        "- **권장안**: 7일 이상 경과한 임시 로그를 즉시 정리하고 디스크 가드 주기를 단축합니다.\n"
        "- **권장 사유**: 서비스 재시작 없이 안전하게 여유 공간을 확보하여 배포 중단 리스크를 예방할 수 있습니다."
    )
    with patch(
        "app.core.anthropic_client.call_llm_with_fallback",
        new=AsyncMock(return_value=synthesized_block),
    ):
        result = await chat_service._synthesize_missing_recommendation_block(
            "점검해서 보고해",
            report_without_rec,
            intent="report",
        )
    assert "**권장안**" in result
    assert "**권장 사유**" in result
    assert chat_service._has_recommendation_with_reason(f"{report_without_rec}\n\n{result}") is True


@pytest.mark.asyncio
async def test_save_and_update_session_rewrites_incomplete_tail_before_final_save_guard(monkeypatch):
    monkeypatch.setenv("AADS_PRESERVE_REALTIME_RESPONSE", "false")
    session_id = uuid.uuid4()
    execution_id = uuid.uuid4()
    placeholder_id = uuid.uuid4()
    incomplete = "핵심 파일을 확인하고 DB 상태를 추가 조회하겠습니다."
    rewritten = (
        "수행 내역: 핵심 파일 확인과 DB 상태 점검을 진행했습니다.\n"
        "검증: 단위 테스트는 이 테스트에서 저장 경로까지 확인했습니다.\n"
        "미완료/주의: 배포는 수행하지 않았습니다."
    )
    conn = AsyncMock()
    conn.transaction = lambda: _TransactionCtx()
    conn.fetchrow = AsyncMock(return_value={
        "status": "running", "completed_at": None,
        "owner_instance": chat_service._EXECUTION_OWNER_INSTANCE,
        "owner_epoch": 1, "generation_id": None,
    })
    conn.fetchval = AsyncMock(return_value=placeholder_id)
    conn.execute = AsyncMock()

    with (
        patch("app.services.chat_service.get_pool", return_value=_Pool(conn)),
        patch(
            "app.services.chat_service._rewrite_incomplete_final_report_once",
            new=AsyncMock(return_value=rewritten),
        ) as rewrite,
        patch(
            "app.services.chat_service._apply_todo_completion_gate",
            new=AsyncMock(return_value=(rewritten, {"all_completed": True})),
        ),
        patch("app.services.chat_service._execution_has_newer_user_message", new=AsyncMock(return_value=False)),
        patch("app.services.chat_service._archive_interrupted_siblings_for_completed_execution", new=AsyncMock()),
        patch("app.services.chat_service._mark_execution_interrupted", new=AsyncMock()) as mark_interrupted,
        patch("app.services.chat_service._extract_artifacts", new=AsyncMock()),
    ):
        await chat_service._save_and_update_session(
            session_id,
            incomplete,
            execution_id=execution_id,
            raw_messages=[{"role": "user", "content": "원인 파악하고 보고해"}],
            model_used="gpt-5.5",
            tools_called=[{"name": "run_remote_command"}],
            expected_owner_epoch=1,
        )

    rewrite.assert_awaited_once()
    mark_interrupted.assert_not_awaited()
    promoted = [
        call for call in conn.execute.await_args_list
        if "UPDATE chat_messages" in call.args[0] and "SET content = $1" in call.args[0]
    ]
    assert promoted
    assert promoted[0].args[1] == rewritten


@pytest.mark.asyncio
async def test_save_and_update_session_preserves_interrupted_partial_when_rewrite_fails(monkeypatch):
    monkeypatch.setenv("AADS_PRESERVE_REALTIME_RESPONSE", "false")
    session_id = uuid.uuid4()
    execution_id = uuid.uuid4()
    placeholder_id = uuid.uuid4()
    incomplete = "핵심 파일을 확인하고 DB 상태를 추가 조회하겠습니다."
    conn = AsyncMock()
    conn.transaction = lambda: _TransactionCtx()
    conn.fetchrow = AsyncMock(return_value={
        "status": "running", "completed_at": None,
        "owner_instance": chat_service._EXECUTION_OWNER_INSTANCE,
        "owner_epoch": 1, "generation_id": None,
    })
    conn.fetchval = AsyncMock(return_value=placeholder_id)
    conn.execute = AsyncMock()

    with (
        patch("app.services.chat_service.get_pool", return_value=_Pool(conn)),
        patch(
            "app.services.chat_service._rewrite_incomplete_final_report_once",
            new=AsyncMock(return_value=incomplete),
        ),
        patch(
            "app.services.chat_service._apply_todo_completion_gate",
            new=AsyncMock(return_value=(incomplete, {"all_completed": True})),
        ),
        patch("app.services.chat_service._execution_has_newer_user_message", new=AsyncMock(return_value=False)),
        patch("app.services.chat_service._mark_execution_interrupted", new=AsyncMock()) as mark_interrupted,
        patch("app.services.chat_service._extract_artifacts", new=AsyncMock()),
    ):
        await chat_service._save_and_update_session(
            session_id,
            incomplete,
            execution_id=execution_id,
            raw_messages=[{"role": "user", "content": "원인 파악하고 보고해"}],
            model_used="gpt-5.5",
            tools_called=[{"name": "run_remote_command"}],
            expected_owner_epoch=1,
        )

    mark_interrupted.assert_awaited_once()
    assert mark_interrupted.await_args.args[3] == "completion_guard_incomplete_progress_tail:final_save"
    assert mark_interrupted.await_args.kwargs["partial_content"] == incomplete
    assert str(mark_interrupted.await_args.kwargs["placeholder_id"]) == str(placeholder_id)


@pytest.mark.asyncio
async def test_save_and_update_session_saves_completed_when_todo_gate_missing():
    """A final response that was already generated/streamed must not be re-classified
    as interrupted/retrying just because the TODO completion gate heuristic missed a match
    (regression for the todo_completion_gate_missing retry loop)."""
    session_id = uuid.uuid4()
    execution_id = uuid.uuid4()
    placeholder_id = uuid.uuid4()
    final_answer = (
        "수행 내역: 원인을 파악하고 코드를 수정했습니다.\n"
        "검증 결과: 단위 테스트를 통과했습니다.\n"
        "남은 리스크: 없습니다."
    )
    conn = AsyncMock()
    conn.transaction = lambda: _TransactionCtx()
    conn.fetchrow = AsyncMock(return_value={
        "status": "running", "completed_at": None,
        "owner_instance": chat_service._EXECUTION_OWNER_INSTANCE,
        "owner_epoch": 1, "generation_id": None,
    })
    conn.fetchval = AsyncMock(return_value=placeholder_id)
    conn.execute = AsyncMock()

    with (
        patch("app.services.chat_service.get_pool", return_value=_Pool(conn)),
        patch(
            "app.services.chat_service._rewrite_incomplete_final_report_once",
            new=AsyncMock(return_value=final_answer),
        ),
        patch(
            "app.services.chat_service._apply_todo_completion_gate",
            new=AsyncMock(return_value=(
                final_answer,
                {"all_completed": False, "missing_titles": ["chat_service 통합"]},
            )),
        ),
        patch("app.services.chat_service._execution_has_newer_user_message", new=AsyncMock(return_value=False)),
        patch("app.services.chat_service._archive_interrupted_siblings_for_completed_execution", new=AsyncMock()),
        patch("app.services.chat_service._mark_execution_interrupted", new=AsyncMock()) as mark_interrupted,
        patch("app.services.chat_service._extract_artifacts", new=AsyncMock()),
    ):
        await chat_service._save_and_update_session(
            session_id,
            final_answer,
            execution_id=execution_id,
            raw_messages=[{"role": "user", "content": "원인 파악하고 수정해"}],
            model_used="gpt-5.5",
            tools_called=[{"name": "run_remote_command"}],
            expected_owner_epoch=1,
        )

    mark_interrupted.assert_not_awaited()

    completed_updates = [
        call for call in conn.execute.await_args_list
        if "UPDATE chat_turn_executions" in call.args[0] and "status = 'completed'" in call.args[0]
    ]
    assert completed_updates

    todo_gate_quality_updates = [
        call for call in conn.execute.await_args_list
        if "UPDATE chat_messages" in call.args[0] and "quality_details" in call.args[0]
        and call.args[1] == placeholder_id
        and "todo_completion_gate_missing" in call.args[2]
    ]
    assert todo_gate_quality_updates


@pytest.mark.asyncio
async def test_mark_execution_interrupted_records_quality_details():
    session_id = str(uuid.uuid4())
    execution_id = str(uuid.uuid4())
    placeholder_id = str(uuid.uuid4())
    conn = AsyncMock()
    conn.execute = AsyncMock()

    with patch(
        "app.services.chat_service._schedule_interrupted_auto_resume",
        new=AsyncMock(return_value=False),
    ):
        await chat_service._mark_execution_interrupted(
            conn,
            session_id,
            execution_id,
            "completion_guard_incomplete_progress_tail:final_save",
            partial_content="DB를 추가 확인합니다.\n\n⏳ _생성 중..._",
            placeholder_id=placeholder_id,
        )

    message_quality_update = next(
        call for call in conn.execute.await_args_list
        if "UPDATE chat_messages" in call.args[0] and "quality_details" in call.args[0]
    )
    details = json.loads(message_quality_update.args[2])
    assert details["interruption_reason_group"] == "completion_guard_incomplete_progress_tail"
    assert details["interrupted_partial_len"] == len("DB를 추가 확인합니다.")
    assert details["interrupted_has_placeholder"] is True

    execution_update = next(
        call for call in conn.execute.await_args_list
        if "UPDATE chat_turn_executions" in call.args[0]
    )
    assert "quality_details" not in execution_update.args[0]


@pytest.mark.asyncio
async def test_mark_execution_interrupted_creates_visible_diagnostic_notice_without_partial():
    session_id = str(uuid.uuid4())
    execution_id = str(uuid.uuid4())
    message_id = uuid.uuid4()
    conn = AsyncMock()
    conn.fetchval = AsyncMock(side_effect=[
        uuid.UUID(execution_id),  # atomic execution terminal claim
        None,  # no placeholder found
        None,  # no started_at measurement
        None,  # no existing interrupted assistant message
        message_id,  # inserted interruption notice
    ])
    conn.execute = AsyncMock()

    await chat_service._mark_execution_interrupted(
        conn,
        session_id,
        execution_id,
        "completion_guard_incomplete_progress_tail:final_save content_len=0 last_tool=browser_screenshot",
        partial_content="",
    )

    insert_calls = [
        call for call in conn.fetchval.await_args_list
        if "INSERT INTO chat_messages" in call.args[0]
    ]
    inserted_notice = insert_calls[0].args[3]
    assert "응답 생성이 중단되어 최종 보고를 완료하지 못했습니다" in inserted_notice
    assert "보존된 부분 응답: 0자" in inserted_notice
    assert "브라우저 E2E" in inserted_notice
    assert "화면 확인이 필수인 작업" in inserted_notice


@pytest.mark.asyncio
async def test_mark_execution_interrupted_skips_stale_same_owner_epoch():
    session_id = str(uuid.uuid4())
    execution_id = str(uuid.uuid4())

    class FakeAsyncpgConn:
        __module__ = "asyncpg.connection"

        def __init__(self):
            self.execute = AsyncMock()
            self.fetchval = AsyncMock()

        async def fetchrow(self, query, *args):
            return {
                "status": "running",
                "owner_instance": chat_service._EXECUTION_OWNER_INSTANCE,
                "owner_epoch": 3,
                "completed_at": None,
                "lease_valid": True,
            }

    conn = FakeAsyncpgConn()

    await chat_service._mark_execution_interrupted(
        conn,
        session_id,
        execution_id,
        "resume_single_stream_error: resume_stream_missing_done_event",
        partial_content="부분 응답입니다.",
        expected_owner_epoch=2,
    )

    conn.execute.assert_not_awaited()
    conn.fetchval.assert_not_awaited()


@pytest.mark.asyncio
async def test_claim_execution_lease_does_not_steal_valid_self_owned_lease():
    execution_id = uuid.uuid4()
    captured = {}

    class FakeConn:
        async def fetchrow(self, query, *args):
            captured["query"] = " ".join(query.split())
            captured["args"] = args
            return None

    await chat_service._claim_execution_lease(FakeConn(), execution_id, status="retrying")

    assert "OR owner_instance = $2" not in captured["query"]


@pytest.mark.asyncio
async def test_delete_streaming_placeholder_marks_final_missing_as_interrupted_partial():
    session_id = str(uuid.uuid4())
    execution_id = str(uuid.uuid4())
    placeholder_id = uuid.uuid4()
    placeholder_created_at = datetime.now(timezone.utc)
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={
        "id": placeholder_id,
        "content": "부분 응답입니다.\n\n⏳ _생성 중..._",
        "created_at": placeholder_created_at,
    })
    conn.fetchval = AsyncMock(side_effect=[
        None,  # live execution
        placeholder_created_at - timedelta(seconds=2),  # last user before placeholder
        0,  # final assistant exists
        0,  # duplicate recovered exists
    ])
    conn.execute = AsyncMock()

    with patch("app.services.chat_service.get_pool", return_value=_Pool(conn)):
        await chat_service._delete_streaming_placeholder(session_id, execution_id)

    executed_sql = [" ".join(call.args[0].split()) for call in conn.execute.await_args_list]
    assert any("intent = 'interrupted_partial'" in sql for sql in executed_sql)
    assert any("UPDATE chat_turn_executions" in sql and "status = 'interrupted'" in sql for sql in executed_sql)
    assert not any("intent = NULL, model_used = 'interrupted'" in sql for sql in executed_sql)


@pytest.mark.asyncio
async def test_save_interrupted_partial_binds_missing_execution_to_active_execution():
    session_id = str(uuid.uuid4())
    execution_id = uuid.uuid4()
    placeholder_id = uuid.uuid4()
    created_at = datetime.now(timezone.utc)
    conn = AsyncMock()
    conn.fetchval = AsyncMock(side_effect=[
        execution_id,  # _resolve_stream_execution_binding: current/recent running execution
        placeholder_id,  # _resolve_stream_execution_binding: placeholder for execution
    ])
    conn.fetchrow = AsyncMock(return_value={
        "id": placeholder_id,
        "created_at_text": created_at.isoformat(),
    })
    conn.execute = AsyncMock()

    with patch("app.services.chat_service.get_pool", return_value=_Pool(conn)):
        result = await chat_service._save_interrupted_partial_message(
            session_id,
            "부분 응답입니다.",
            reason="background_producer_incomplete_exit",
        )

    assert result is not None
    assert result["execution_id"] == str(execution_id)
    executed_sql = [" ".join(call.args[0].split()) for call in conn.execute.await_args_list]
    assert any("UPDATE chat_turn_executions" in sql for sql in executed_sql)


@pytest.mark.asyncio
async def test_save_interrupted_partial_blocks_orphan_insert_without_execution():
    session_id = str(uuid.uuid4())
    conn = AsyncMock()
    conn.fetchval = AsyncMock(side_effect=[
        None,  # active execution
        None,  # session placeholder
        None,  # orphan placeholder to mark
    ])
    conn.fetchrow = AsyncMock()
    conn.execute = AsyncMock()

    with patch("app.services.chat_service.get_pool", return_value=_Pool(conn)):
        result = await chat_service._save_interrupted_partial_message(
            session_id,
            "실행 연결이 없는 부분 응답입니다.",
            reason="background_producer_incomplete_exit",
        )

    assert result is None
    executed_sql = [" ".join(call.args[0].split()) for call in conn.fetchrow.await_args_list]
    assert not any("INSERT INTO chat_messages" in sql and "interrupted_partial" in sql for sql in executed_sql)


@pytest.mark.asyncio
async def test_save_interrupted_partial_updates_existing_execution_message():
    session_id = str(uuid.uuid4())
    execution_id = uuid.uuid4()
    message_id = uuid.uuid4()
    created_at = datetime.now(timezone.utc)
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(side_effect=[
        None,  # no same-content interrupted message
        {"id": message_id, "created_at_text": created_at.isoformat()},
        {"id": message_id, "created_at_text": created_at.isoformat()},
    ])
    conn.execute = AsyncMock()

    with (
        patch("app.services.chat_service.get_pool", return_value=_Pool(conn)),
        patch(
            "app.services.chat_service._resolve_stream_execution_binding",
            new=AsyncMock(return_value=(execution_id, None)),
        ),
    ):
        result = await chat_service._save_interrupted_partial_message(
            session_id,
            "부분 응답입니다.",
            reason="completion_contract_unresolved",
            execution_id=str(execution_id),
        )

    assert result is not None
    assert result["id"] == str(message_id)
    fetch_sql = [" ".join(call.args[0].split()) for call in conn.fetchrow.await_args_list]
    assert any("UPDATE chat_messages" in sql and "intent = 'interrupted_partial'" in sql for sql in fetch_sql)
    assert not any("INSERT INTO chat_messages" in sql for sql in fetch_sql)
    conn.execute.assert_not_called()


@pytest.mark.asyncio
async def test_cleanup_deleted_duplicate_messages_dry_run_does_not_delete():
    session_id = uuid.uuid4()
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[
        {"id": uuid.uuid4(), "session_id": session_id},
    ])
    conn.fetchval = AsyncMock(return_value=12)
    conn.execute = AsyncMock()

    with patch("app.services.chat_cleanup_service.get_pool", return_value=_Pool(conn)):
        result = await chat_cleanup_service.cleanup_deleted_duplicate_messages(
            retention_days=7,
            batch_size=100,
            dry_run=True,
        )

    assert result["eligible"] == 12
    assert result["deleted"] == 0
    assert result["sessions_touched"] == 1
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_cleanup_deleted_duplicate_messages_deletes_and_recounts_sessions():
    session_id = uuid.uuid4()
    message_id = uuid.uuid4()
    conn = AsyncMock()
    conn.fetch = AsyncMock(side_effect=[
        [{"id": message_id, "session_id": session_id}],
        [{"session_id": session_id}],
    ])
    conn.fetchval = AsyncMock(return_value=1)
    conn.execute = AsyncMock()

    with patch("app.services.chat_cleanup_service.get_pool", return_value=_Pool(conn)):
        result = await chat_cleanup_service.cleanup_deleted_duplicate_messages(
            retention_days=7,
            batch_size=100,
        )

    executed_sql = [" ".join(call.args[0].split()) for call in conn.execute.await_args_list]
    assert result["deleted"] == 1
    assert result["sessions_touched"] == 1
    assert any("UPDATE chat_sessions" in sql and "message_count" in sql for sql in executed_sql)


@pytest.mark.asyncio
async def test_newer_user_message_supersedes_running_execution():
    execution_user_id = str(uuid.uuid4())
    latest_user_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={
        "execution_user_id": execution_user_id,
        "execution_user_created_at": now,
        "latest_user_id": latest_user_id,
        "latest_user_created_at": now + timedelta(seconds=1),
    })

    assert await chat_service._execution_has_newer_user_message(
        conn,
        str(uuid.uuid4()),
        str(uuid.uuid4()),
    )


@pytest.mark.asyncio
async def test_additional_instruction_message_does_not_supersede_execution():
    execution_user_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={
        "execution_user_id": execution_user_id,
        "execution_user_created_at": now,
        "latest_user_id": execution_user_id,
        "latest_user_created_at": now,
    })

    assert not await chat_service._execution_has_newer_user_message(
        conn,
        str(uuid.uuid4()),
        str(uuid.uuid4()),
    )
    query = conn.fetchrow.await_args.args[0]
    # 접두 문자열이 아니라 intent 로 가린다. 접두는 계속 늘어난다 — 2026-09-16
    # 하루에만 '[추가 지시]', '[추가 지시 · 12:26 KST]', '[CEO 지시 · …]',
    # '[CEO 승인 · …]' 네 가지가 나왔고, 뒤 셋이 패턴을 빠져나가 진행 중인 턴
    # 45건을 밀어냈다. intent 는 접수 시점에 찍히므로 접두가 무엇이든 안 샌다.
    assert "COALESCE(intent, '') NOT IN (" in query
    for intent in (
        "system_trigger",
        "queued_interrupt",
        "interrupt_completed",
        "recovered_interrupt",
        "interrupt_expired",
    ):
        assert f"'{intent}'" in query


@pytest.mark.asyncio
async def test_interrupt_execution_for_newer_user_marks_terminal_and_clears_current():
    session_id = str(uuid.uuid4())
    execution_id = str(uuid.uuid4())
    placeholder_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={
        "execution_user_id": str(uuid.uuid4()),
        "execution_user_created_at": now,
        "latest_user_id": str(uuid.uuid4()),
        "latest_user_created_at": now + timedelta(seconds=1),
    })
    conn.fetchval = AsyncMock(return_value=placeholder_id)
    conn.execute = AsyncMock()

    assert await chat_service._interrupt_execution_if_newer_user(
        conn,
        session_id,
        execution_id,
        partial_content="",
        placeholder_id=str(placeholder_id),
    )

    executed_sql = [" ".join(call.args[0].split()) for call in conn.execute.await_args_list]
    executed_sql.extend(" ".join(call.args[0].split()) for call in conn.fetchval.await_args_list)
    assert any(sql.startswith("DELETE FROM chat_messages WHERE id = $1") for sql in executed_sql)
    assert any("UPDATE chat_turn_executions" in sql and "status = 'interrupted'" in sql for sql in executed_sql)
    assert any("UPDATE chat_sessions" in sql and "current_execution_id = NULL" in sql for sql in executed_sql)


@pytest.mark.asyncio
async def test_html_context_injection(mock_chat_background_models):
    captured = {}
    session_id = str(uuid.uuid4())
    artifact_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    conn = AsyncMock()
    conn.transaction = Mock(return_value=_TransactionCtx())

    async def _mock_fetchrow(query, *args):
        if "FROM chat_messages WHERE idempotency_key" in query:
            return None
        if "WHERE session_id = $1 AND role = 'user' AND content = $2" in query:
            return None
        if "FROM chat_workspaces w" in query:
            return {
                "workspace_id": uuid.uuid4(),
                "workspace_name": "AADS",
                "system_prompt": "BASE_SYSTEM",
                "workspace_settings": {},
                "role_key": "",
                "session_settings": {},
            }
        if "FROM chat_session_stats" in query:
            return {"cost_total": 0, "message_count": 0}
        if "SELECT settings FROM chat_users" in query:
            return {"settings": {}}
        return None

    conn.fetchrow = AsyncMock(side_effect=_mock_fetchrow)
    conn.fetch = AsyncMock(return_value=[])
    conn.fetchval = AsyncMock(return_value=uuid.uuid4())

    async def _mock_call_stream(*, system_prompt, **kwargs):
        captured["system_prompt"] = system_prompt
        yield {"type": "error", "content": "stop"}

    with (
        patch("app.services.chat_service.get_pool", return_value=_Pool(conn)),
        patch("app.services.chat_service.create_trace", return_value=None),
        patch(
            "app.services.chat_service._get_last_html_artifact",
            new=AsyncMock(return_value={
                "id": artifact_id,
                "title": "Preview",
                "content": "<html><body><button>Old</button></body></html>",
                "message_id": uuid.uuid4(),
                "created_at": now - timedelta(hours=1),
            }),
        ),
        patch(
            "app.services.context_builder.build_messages_context",
            new=AsyncMock(return_value=([{"role": "user", "content": "버튼 크기 키워"}], "BASE_SYSTEM")),
        ),
        patch(
            "app.services.intent_router.classify",
            new=AsyncMock(return_value=SimpleNamespace(
                intent="general",
                model="claude-sonnet",
                use_tools=False,
                tool_group=None,
                use_gemini_direct=False,
                gemini_mode=None,
            )),
        ),
        patch(
            "app.services.contradiction_detector.detect_contradictions",
            new=AsyncMock(return_value=""),
        ),
        patch(
            "app.services.chat_embedding_service.embed_texts",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "app.services.semantic_cache.SemanticCache.lookup",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.services.chat_service._save_message",
            new=AsyncMock(return_value={"id": uuid.uuid4()}),
        ),
        patch(
            "app.services.chat_service._save_and_update_session",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.services.model_selector.call_stream",
            new=_mock_call_stream,
        ),
    ):
        chunks = []
        async for chunk in chat_service.send_message_stream(
            session_id=session_id,
            content="버튼 크기 키워",
            attachments=[],
        ):
            chunks.append(chunk)

    assert any('"html_context_used": true' in chunk for chunk in chunks)
    assert "[현재 작업 중인 HTML 아티팩트" in captured["system_prompt"]
    assert "```html" in captured["system_prompt"]
    assert "<button>Old</button>" in captured["system_prompt"]


@pytest.mark.asyncio
async def test_multistep_request_injects_todo_prompt_block(mock_chat_background_models):
    captured = {}
    session_id = str(uuid.uuid4())
    execution_id = uuid.uuid4()
    conn = AsyncMock()
    conn.transaction = Mock(return_value=_TransactionCtx())

    async def _mock_fetchrow(query, *args):
        if "FROM chat_messages WHERE idempotency_key" in query:
            return None
        if "WHERE session_id = $1 AND role = 'user' AND content = $2" in query:
            return None
        if "FROM chat_workspaces w" in query:
            return {
                "workspace_id": uuid.uuid4(),
                "workspace_name": "AADS",
                "system_prompt": "BASE_SYSTEM",
                "workspace_settings": {},
                "role_key": "",
                "session_settings": {},
            }
        if "FROM chat_session_stats" in query:
            return {"cost_total": 0, "message_count": 0}
        if "SELECT settings FROM chat_users" in query:
            return {"settings": {}}
        return None

    conn.fetchrow = AsyncMock(side_effect=_mock_fetchrow)
    conn.fetch = AsyncMock(return_value=[])
    conn.fetchval = AsyncMock(return_value=execution_id)

    async def _mock_call_stream(*, system_prompt, **kwargs):
        captured["system_prompt"] = system_prompt
        yield {"type": "error", "content": "stop"}

    with (
        patch("app.services.chat_service.get_pool", return_value=_Pool(conn)),
        patch("app.services.chat_service.create_trace", return_value=None),
        patch("app.services.chat_service._get_last_html_artifact", new=AsyncMock(return_value=None)),
        patch(
            "app.services.context_builder.build_messages_context",
            new=AsyncMock(return_value=([{"role": "user", "content": "1. migration 추가 2. chat_service 통합"}], "BASE_SYSTEM")),
        ),
        patch(
            "app.services.intent_router.classify",
            new=AsyncMock(return_value=SimpleNamespace(
                intent="code_modify",
                model="claude-sonnet",
                use_tools=True,
                tool_group="all",
                use_gemini_direct=False,
                gemini_mode=None,
            )),
        ),
        patch("app.services.contradiction_detector.detect_contradictions", new=AsyncMock(return_value="")),
        patch("app.services.chat_embedding_service.embed_texts", new=AsyncMock(return_value=[])),
        patch("app.services.semantic_cache.SemanticCache.lookup", new=AsyncMock(return_value=None)),
        patch("app.services.chat_service._save_message", new=AsyncMock(return_value={"id": uuid.uuid4()})),
        patch("app.services.chat_service._save_and_update_session", new=AsyncMock(return_value=None)),
        patch("app.services.chat_todo_service.should_create_todos", return_value=True),
        patch("app.services.chat_todo_service.extract_todo_titles", return_value=["migration 추가", "chat_service 통합"]),
        patch(
            "app.services.chat_todo_service.create_todo_items",
            new=AsyncMock(return_value=[
                {"id": uuid.uuid4(), "title": "migration 추가"},
                {"id": uuid.uuid4(), "title": "chat_service 통합"},
            ]),
        ) as mocked_create,
        patch("app.services.model_selector.call_stream", new=_mock_call_stream),
    ):
        chunks = []
        async for chunk in chat_service.send_message_stream(
            session_id=session_id,
            content="1. migration 추가 2. chat_service 통합",
            attachments=[],
        ):
            chunks.append(chunk)

    mocked_create.assert_awaited_once()
    assert "[세션 TODO 운영 규칙]" in captured["system_prompt"]
    assert "migration 추가" in captured["system_prompt"]
    assert "chat_service 통합" in captured["system_prompt"]


@pytest.mark.asyncio
async def test_prepare_turn_todo_context_fails_open_when_schema_missing():
    with (
        patch("app.services.chat_todo_service.should_create_todos", return_value=True),
        patch("app.services.chat_todo_service.extract_todo_titles", return_value=["migration 추가"]),
        patch(
            "app.services.chat_todo_service.create_todo_items",
            new=AsyncMock(side_effect=chat_service.asyncpg.UndefinedTableError("chat_todo_items missing")),
        ),
    ):
        result = await chat_service._prepare_turn_todo_context(
            session_id=str(uuid.uuid4()),
            content="migration 추가",
            intent="code_modify",
            use_tools=True,
            execution_id=str(uuid.uuid4()),
            message_id=str(uuid.uuid4()),
            intent_override=None,
        )

    assert result is None


@pytest.mark.asyncio
async def test_todo_completion_gate_appends_missing_note():
    session_id = str(uuid.uuid4())
    first_id = uuid.uuid4()
    second_id = uuid.uuid4()
    token = chat_service._current_todo_context.set({
        "session_id": session_id,
        "execution_id": str(uuid.uuid4()),
        "resume_session_scope": False,
    })
    try:
        with (
            patch(
                "app.services.chat_todo_service.list_todo_items",
                new=AsyncMock(return_value=[
                    {"id": first_id, "title": "migration 추가", "metadata": {}},
                    {"id": second_id, "title": "chat_service 통합", "metadata": {}},
                ]),
            ),
            patch(
                "app.services.chat_todo_service.evaluate_todo_completion",
                return_value={
                    "completed_ids": [],
                    "missing_items": [{"id": second_id, "title": "chat_service 통합", "metadata": {}}],
                    "missing_titles": ["chat_service 통합"],
                    "all_completed": False,
                    "has_failure_signal": False,
                },
            ),
            patch("app.services.chat_todo_service.mark_complete", new=AsyncMock()),
            patch("app.services.chat_todo_service.update_todo_item", new=AsyncMock()) as mocked_update,
        ):
            content, gate = await chat_service._apply_todo_completion_gate(
                session_id=uuid.UUID(session_id),
                content="migration 추가 완료했습니다.",
                tools_called=[],
            )
    finally:
        chat_service._current_todo_context.reset(token)

    assert gate["missing_titles"] == ["chat_service 통합"]
    assert "[세션 TODO 점검]" in content
    assert "chat_service 통합" in content
    mocked_update.assert_awaited()


@pytest.mark.asyncio
async def test_deferred_interrupt_rewrites_no_tool_stream_before_save(mock_chat_background_models):
    session_id = str(uuid.uuid4())
    execution_id = uuid.uuid4()
    conn = AsyncMock()
    conn.transaction = Mock(return_value=_TransactionCtx())

    async def _mock_fetchrow(query, *args):
        if "model_used = 'interrupted'" in query and "content = $2" in query:
            return None
        if "INSERT INTO chat_messages" in query and "RETURNING id, created_at::text AS created_at_text" in query:
            return {"id": uuid.uuid4(), "created_at_text": datetime.now(timezone.utc).isoformat()}
        if "FROM chat_messages WHERE idempotency_key" in query:
            return None
        if "WHERE session_id = $1 AND role = 'user' AND content = $2" in query:
            return None
        if "FROM chat_workspaces w" in query:
            return {
                "workspace_id": uuid.uuid4(),
                "workspace_name": "AADS",
                "system_prompt": "BASE_SYSTEM",
                "workspace_settings": {},
                "role_key": "",
                "session_settings": {},
            }
        if "FROM chat_session_stats" in query:
            return {"cost_total": 0, "message_count": 0}
        if "SELECT settings FROM chat_users" in query:
            return {"settings": {}}
        return None

    conn.fetchrow = AsyncMock(side_effect=_mock_fetchrow)
    conn.fetch = AsyncMock(return_value=[])
    conn.fetchval = AsyncMock(return_value=execution_id)

    call_count = 0

    async def _mock_call_stream(*, session_id: str = "", **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            yield {"type": "delta", "content": "초안 답변"}
            interrupt_queue.push_interrupt(session_id, "표 형태로 다시 정리해")
            yield {"type": "done", "model": "claude-sonnet", "cost": "0.01", "input_tokens": 1, "output_tokens": 2}
        else:
            assert any(
                message["role"] == "user" and "표 형태로 다시 정리해" in str(message["content"])
                for message in kwargs["messages"]
            )
            yield {"type": "delta", "content": "수정본 답변"}
            yield {"type": "done", "model": "claude-sonnet", "cost": "0.02", "input_tokens": 3, "output_tokens": 4}

    saved = AsyncMock(return_value=None)
    try:
        with (
            patch("app.services.chat_service.get_pool", return_value=_Pool(conn)),
            patch("app.services.chat_service.create_trace", return_value=None),
            patch("app.services.chat_service._get_last_html_artifact", new=AsyncMock(return_value=None)),
            patch(
                "app.services.context_builder.build_messages_context",
                new=AsyncMock(return_value=([{"role": "user", "content": "보고해"}], "BASE_SYSTEM")),
            ),
            patch(
                "app.services.intent_router.classify",
                new=AsyncMock(return_value=SimpleNamespace(
                    intent="general",
                    model="claude-sonnet",
                    use_tools=False,
                    tool_group=None,
                    use_gemini_direct=False,
                    gemini_mode=None,
                )),
            ),
            patch("app.services.contradiction_detector.detect_contradictions", new=AsyncMock(return_value="")),
            patch("app.services.chat_embedding_service.embed_texts", new=AsyncMock(return_value=[])),
            patch("app.services.semantic_cache.SemanticCache.lookup", new=AsyncMock(return_value=None)),
            patch("app.services.output_validator.validate_response", return_value=SimpleNamespace(is_valid=True)),
            patch("app.services.response_critic.critique_response", new=AsyncMock(return_value=None)),
            patch("app.services.chat_service._save_message", new=AsyncMock(return_value={"id": uuid.uuid4()})),
            patch("app.services.chat_service._save_and_update_session", new=saved),
            patch("app.services.model_selector.call_stream", new=_mock_call_stream),
        ):
            chunks = []
            async for chunk in chat_service.send_message_stream(
                session_id=session_id,
                content="보고해",
                attachments=[],
            ):
                chunks.append(chunk)
    finally:
        interrupt_queue.pop_interrupts(session_id)
        interrupt_queue.pop_pending_interrupts(session_id)

    assert call_count == 2
    assert any("interrupt_applied" in chunk for chunk in chunks)
    # a4e6b5c0 이후 추가 지시는 기존 버블에 이어 붙인다 — stream_reset 으로 지우고 다시 쓰지 않는다.
    assert not any("stream_reset" in chunk for chunk in chunks)
    assert saved.await_args.args[1] == "초안 답변" + INTERRUPT_APPEND_SEPARATOR + "수정본 답변"


@pytest.mark.asyncio
async def test_collect_queued_interrupts_recovers_db_saved_interrupt_without_memory_queue():
    session_id = str(uuid.uuid4())
    interrupt_id = uuid.uuid4()
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[
        {
            "id": interrupt_id,
            "content": "[추가 지시] 검증 결과를 표로 다시 보고해",
            "attachments": [{"type": "text", "name": "note.txt"}],
            "client_env": None,
        }
    ])
    conn.execute = AsyncMock()

    try:
        with patch("app.services.chat_service.get_pool", return_value=_Pool(conn)):
            recovered = await chat_service._collect_queued_interrupts(session_id)
    finally:
        interrupt_queue.pop_interrupts(session_id)
        interrupt_queue.pop_pending_interrupts(session_id)

    assert recovered == [
        {
            "content": "검증 결과를 표로 다시 보고해",
            "attachments": [{"type": "text", "name": "note.txt"}],
            "message_id": str(interrupt_id),
        }
    ]
    # 세 번 실행된다. ①② 는 sweep_stale_interrupts 의 3구간 분류 —
    # 24시간을 넘긴 것은 interrupt_expired, 30분~24시간은
    # interrupt_needs_confirm(대표님 확인 대기). ③ 은 이번에 먹은 것을
    # interrupt_applied 로 표시한다.
    #
    # 가운데 구간이 필요한 이유: 2026-09-17 실측으로 23시간 묵은
    # '[CEO 승인 · 배포 지시]' 가 대기 중이었다. 자동으로 얹으면 사고이고,
    # 조용히 버리면 대표님 지시가 사라진다.
    statements = [call.args[0] for call in conn.execute.await_args_list]
    assert len(statements) == 3
    assert any("interrupt_expired" in sql for sql in statements)
    assert any("interrupt_needs_confirm" in sql for sql in statements)
    assert any("interrupt_applied" in sql for sql in statements)


def test_keyword_fallback_routes_only_explicit_discussion_queries():
    from app.services.intent_router import _keyword_fallback, is_explicit_debate_request

    result = _keyword_fallback("이 안건 다관점 토론해봐")

    assert result.intent == "discussion"
    assert is_explicit_debate_request("이 안건 다관점 토론해봐")

    comparison = _keyword_fallback("이 안건 장단점 비교해봐")
    assert comparison.intent == "cto_strategy"
    assert not is_explicit_debate_request("인텐트 문제 조치해. 다관점 토론은 명시 지시 때만")
    meta_request = _keyword_fallback("다관점 토론은 내가 정확하게 지시 할때 진행되게 조치해")
    assert meta_request.intent == "code_modify"


def test_broad_tool_group_excludes_run_debate():
    from app.services.tool_registry import ToolRegistry

    tools = ToolRegistry().get_tools("all")
    assert "run_debate" not in {tool["name"] for tool in tools}


@pytest.mark.asyncio
async def test_discussion_endpoint_proxies_structured_result():
    session_id = uuid.uuid4()
    payload = {
        "question": "다관점 토론해봐",
        "message": "## 종합 결론\n\n추천안",
        "synthesis": "추천안",
        "perspectives": [{"name": "기술", "analysis": "구현 가능", "key_points": ["속도"]}],
        "cost_usd": 1.23,
        "duration_ms": 4567,
        "debate_id": "debate-1234",
    }

    with (
        patch("app.routers.chat.svc.get_session", new=AsyncMock(return_value={"id": str(session_id)})),
        patch("app.routers.chat.svc.run_discussion", new=AsyncMock(return_value=payload)) as mocked_run,
    ):
        result = await chat_router.run_discussion(
            session_id,
            chat_router.DiscussionRequest(
                content="다관점 토론해봐",
                context="배경",
                perspectives=[{"name": "기술"}],
            ),
            context={"tenant": {"id": str(uuid.uuid4())}},
        )

    assert result == payload
    mocked_run.assert_awaited_once_with(
        str(session_id),
        "다관점 토론해봐",
        context="배경",
        perspectives=[{"name": "기술"}],
    )


@pytest.mark.asyncio
async def test_send_message_stream_discussion_branch_uses_orchestrator(mock_chat_background_models):
    session_id = str(uuid.uuid4())
    execution_id = uuid.uuid4()
    conn = AsyncMock()
    conn.transaction = Mock(return_value=_TransactionCtx())

    async def _mock_fetchrow(query, *args):
        if "FROM chat_messages WHERE idempotency_key" in query:
            return None
        if "WHERE session_id = $1 AND role = 'user' AND content = $2" in query:
            return None
        if "FROM chat_workspaces w" in query:
            return {
                "workspace_id": uuid.uuid4(),
                "workspace_name": "AADS",
                "system_prompt": "BASE_SYSTEM",
                "workspace_settings": {},
                "role_key": "",
                "session_settings": {},
            }
        if "SELECT settings FROM chat_users" in query:
            return {"settings": {}}
        return None

    conn.fetchrow = AsyncMock(side_effect=_mock_fetchrow)
    conn.fetch = AsyncMock(return_value=[])
    conn.fetchval = AsyncMock(return_value=execution_id)

    orchestrated = {
        "question": "다관점 토론해봐",
        "message": "## 종합 결론\n\n추천안",
        "synthesis": "추천안",
        "perspectives": [{"name": "기술", "analysis": "구현 가능", "key_points": ["속도"]}],
        "cost_usd": 1.5,
        "duration_ms": 3200,
        "debate_id": "debate-5678",
        "tools_called": [{"type": "tool_use", "tool_name": "run_debate", "tool_use_id": "debate-5678", "tool_input": {}}],
    }
    saved = AsyncMock(return_value=None)

    async def _build_context(*, fact_hits_out, **kwargs):
        fact_hits_out['semantic_search'] = {uuid.uuid4()}
        return [{"role": "user", "content": "다관점 토론해봐"}], "BASE_SYSTEM"

    with (
        patch("app.services.chat_service.get_pool", return_value=_Pool(conn)),
        patch("app.services.chat_service.create_trace", return_value=None),
        patch("app.services.chat_service.get_html_edit_context_state", new=AsyncMock(return_value={"html_context_used": False})),
        patch("app.services.context_builder.build_messages_context", new=_build_context),
        patch("app.core.memory_recall.mark_referenced") as mark_fact,
        patch(
            "app.services.intent_router.classify",
            new=AsyncMock(return_value=SimpleNamespace(
                intent="discussion",
                model="claude-opus",
                use_tools=False,
                tool_group="",
                use_gemini_direct=False,
                gemini_mode="",
                naver_type="",
            )),
        ),
        patch("app.services.contradiction_detector.detect_contradictions", new=AsyncMock(return_value="")),
        patch("app.services.chat_embedding_service.embed_texts", new=AsyncMock(return_value=[])),
        patch("app.services.semantic_cache.SemanticCache.lookup", new=AsyncMock(return_value=None)),
        patch("app.services.chat_service._save_message", new=AsyncMock(return_value={"id": uuid.uuid4()})),
        patch("app.services.chat_service._save_and_update_session", new=saved),
        patch("app.services.chat_service._execute_discussion_orchestrator", new=AsyncMock(return_value=orchestrated)) as mocked_orchestrator,
    ):
        chunks = []
        async for chunk in chat_service.send_message_stream(
            session_id=session_id,
            content="다관점 토론해봐",
            attachments=[],
        ):
            chunks.append(chunk)

    mocked_orchestrator.assert_awaited_once()
    mark_fact.assert_not_called()
    assert any('"type": "thinking"' in chunk for chunk in chunks)
    assert any('"type": "delta"' in chunk for chunk in chunks)
    assert any('"debate_id": "debate-5678"' in chunk for chunk in chunks)
    assert saved.await_args.args[1] == "## 종합 결론\n\n추천안"


def test_strip_internal_continuation_context_removes_continue_scaffold():
    content = (
        "이어서 진행해\n\n"
        "[이전 응답이 중단되었습니다. 아래 부분까지 생성되었으니 이어서 작성해주세요]\n"
        "이전 assistant 본문\n"
        "[위 내용에 이어서 자연스럽게 계속 작성하세요. 중복 없이 이어서.]"
    )

    assert chat_service._strip_internal_continuation_context(content) == "이어서 진행해"


def test_strip_internal_continuation_context_preserves_visible_instruction_before_reply_quote():
    content = (
        "[이전 추가 지시] 관리자 메뉴 반영해\n\n"
        "[CEO가 지정한 이전 AI 응답 (reply_to)]\n"
        "이전 assistant 본문\n\n"
        "[CEO 추가 지시]\n"
        "관리자 메뉴 확인해"
    )

    assert (
        chat_service._strip_internal_continuation_context(content)
        == "[이전 추가 지시] 관리자 메뉴 반영해"
    )


def test_strip_internal_continuation_context_extracts_instruction_from_reply_quote_wrapper():
    content = (
        "[CEO가 지정한 이전 AI 응답 (reply_to)]\n"
        "이전 assistant 본문\n\n"
        "[CEO 추가 지시]\n"
        "이어서 진행해"
    )

    assert chat_service._strip_internal_continuation_context(content) == "이어서 진행해"


def test_strip_internal_continuation_context_defaults_reply_only_to_continue_instruction():
    content = (
        "[CEO가 지정한 이전 AI 응답 (reply_to)]\n"
        "이전 assistant 본문만 저장된 오래된 오염 메시지"
    )

    assert chat_service._strip_internal_continuation_context(content) == "이어서 진행해"


def test_strip_internal_continuation_context_removes_nested_scaffolds():
    content = (
        "[CEO가 지정한 이전 AI 응답 (reply_to)]\n"
        "이전 assistant 본문\n\n"
        "[CEO 추가 지시]\n"
        "이어서 진행해\n\n"
        "[이전 응답이 중단되었습니다. 아래 부분까지 생성되었으니 이어서 작성해주세요]\n"
        "[CEO가 지정한 이전 AI 응답 (reply_to)]\n"
        "중첩된 assistant 본문\n\n"
        "[CEO 추가 지시]\n"
        "중첩 지시"
    )

    assert chat_service._strip_internal_continuation_context(content) == "이어서 진행해"


# ---------------------------------------------------------------------------
# 추가 지시 회수 (2026-09-17)
#
# 회수·만료·취소 세 쿼리가 서로 다른 기준을 쓰면 화면 버튼이 듣지 않는다.
# 실측: `content LIKE '[추가 지시%'` 때문에 대기 16건 중 11건(69%)이
# 회수도 만료도 못 받고 23시간 남아 있었고, 그중 7건이 대표님 지시였다.
# ---------------------------------------------------------------------------


def test_interrupt_queries_select_by_intent_not_by_prefix():
    """접두 문자열로 고르면 새 접두가 나올 때마다 샌다."""
    service = Path(chat_service.__file__).read_text(encoding="utf-8")
    router = Path("app/routers/chat.py").read_text(encoding="utf-8")

    fetch = service.split("async def _fetch_persisted_interrupts", 1)[1].split(
        "\nasync def ", 1
    )[0]
    sweep = service.split("async def sweep_stale_interrupts", 1)[1].split(
        "\nasync def ", 1
    )[0]
    cancel = router.split("async def cancel_queued_interrupts", 1)[1].split(
        "\n@router.", 1
    )[0]

    def _code_only(block: str) -> str:
        """주석을 걷어낸다. 옛 조건을 '왜 틀렸나'로 인용한 주석이 있어,
        그대로 검사하면 설명 문장이 실제 쿼리로 오인된다."""
        lines = []
        for line in block.splitlines():
            stripped = line.strip()
            if stripped.startswith("#") or stripped.startswith("--"):
                continue
            lines.append(line)
        return "\n".join(lines)

    for name, block in (("fetch", fetch), ("sweep", sweep), ("cancel", cancel)):
        code = _code_only(block)
        assert "LIKE '[추가 지시" not in code, name
        assert "intent" in code, name


def test_stale_interrupts_are_held_for_confirmation_not_silently_dropped():
    """30분~24시간 구간은 버리지도, 자동으로 얹지도 않는다."""
    service = Path(chat_service.__file__).read_text(encoding="utf-8")
    sweep = service.split("async def sweep_stale_interrupts", 1)[1].split(
        "\nasync def ", 1
    )[0]

    assert "interrupt_needs_confirm" in sweep
    assert "interrupt_expired" in sweep
    assert "INTERRUPT_CONFIRM_WINDOW" in sweep
    assert "INTERRUPT_RECOVERY_WINDOW" in sweep
    # 24시간 창이 30분 창보다 넓어야 구간이 성립한다.
    assert chat_service.INTERRUPT_CONFIRM_WINDOW > chat_service.INTERRUPT_RECOVERY_WINDOW


def test_user_confirmed_interrupt_bypasses_the_auto_recovery_window():
    """사람이 보고 고른 것을 나이로 다시 막지 않는다."""
    service = Path(chat_service.__file__).read_text(encoding="utf-8")
    fetch = service.split("async def _fetch_persisted_interrupts", 1)[1].split(
        "\nasync def ", 1
    )[0]

    assert "interrupt_confirmed" in fetch
    assert "m.intent = 'interrupt_confirmed'" in fetch


def test_retract_stops_execution_and_soft_deletes_and_clears_relay():
    """회수는 삭제와 다르다 — 넷을 함께 해야 회수다."""
    service = Path(chat_service.__file__).read_text(encoding="utf-8")
    retract = service.split("async def retract_user_message", 1)[1].split(
        "\nasync def ", 1
    )[0]

    # ① 진행 중인 실행을 멈춘다. 멈추지 않으면 지운 뒤에도 도구를 더 실행한다.
    assert "SET status = 'cancelled'" in retract
    assert "retracted_by_user" in retract
    # ② 하드 삭제가 아니라 소프트 삭제. 무엇을 회수했는지 남아야 한다.
    assert "deleted_at = NOW()" in retract
    assert "DELETE FROM chat_messages" not in retract
    # ③ 딸린 대기 추가지시도 함께 무른다.
    assert "interrupt_cancelled" in retract
    # ④ 모델의 기억은 DB 밖(CLI resume)에도 있다.
    assert "_relay_clear_aads_session_for_oauth_fallback" in retract
    # 이미 실행된 도구는 되돌지 않는다 — 숨기지 말고 돌려준다.
    assert "tools_already_run" in retract


def test_retract_does_not_hide_the_whole_session():
    """회수는 그 지시의 답변만 내린다.

    실행 연결이 없을 때 `created_at > 원본` 만으로 잡으면 이후 모든 답변이
    내려간다 — 회수가 아니라 대화 파괴다. 실행으로 묶인 것, 없으면 바로
    다음 답변 한 건. 두 경로만 허용한다.
    """
    service = Path(chat_service.__file__).read_text(encoding="utf-8")
    retract = service.split("async def retract_user_message", 1)[1].split(
        "\nasync def ", 1
    )[0]
    hide_stmt = retract.split("SET deleted_at = NOW()", 1)[1].split('"""', 1)[0]

    # 세션을 벗어나지 않는다.
    assert "session_id = $2" in hide_stmt
    # 열린 범위 조건(created_at > …)으로 답변을 쓸어담지 않는다.
    assert "created_at >" not in hide_stmt
    # 다음 답변 한 건은 LIMIT 1 로 미리 고른다.
    assert "ORDER BY created_at ASC LIMIT 1" in retract


def test_sweep_statements_use_every_parameter_they_are_given():
    """문장이 안 쓰는 인자를 넘기면 asyncpg 가 타입을 못 정한다.

    2026-09-17 운영 로그: 두 쿼리에 같은 인자 목록을 넘겼더니 만료 쿼리가
    $1 을 참조하지 않아 `could not determine data type of parameter $1` 로
    5분마다 실패했다. 배치는 조용히 죽어 있었고 대기 지시는 그대로였다.

    각 문장의 자리표시자가 $1 부터 빈틈없이 이어지는지 본다.
    """
    import re as _re

    service = Path(chat_service.__file__).read_text(encoding="utf-8")
    sweep = service.split("async def sweep_stale_interrupts", 1)[1].split(
        "\nasync def ", 1
    )[0]

    statements = _re.findall(r'"""(.*?)"""', sweep, _re.S)
    sql_statements = [s for s in statements if "UPDATE chat_messages" in s]
    assert len(sql_statements) == 2, "만료/확인대기 두 문장이 있어야 한다"

    for sql in sql_statements:
        indexes = {int(n) for n in _re.findall(r"\$(\d+)", sql)}
        assert indexes, "자리표시자가 없다"
        assert indexes == set(range(1, max(indexes) + 1)), (
            f"자리표시자가 끊겼다: {sorted(indexes)} — 안 쓰는 인자를 넘기고 있다"
        )


def test_runner_progress_reaches_the_chat_in_both_fetch_modes():
    """러너 진행이 화면에 닿아야 한다.

    2026-09-17 실측: 최근 7일 러너 메시지 525건(21개 세션)이 숨김률 100%
    였고, 그래서 러너에 넘긴 턴은 화면이 완전히 조용했다. 세션 9fa305c5 에서
    대표님이 08:14 에 지시한 뒤 32분간 보인 것은 본인 메시지 하나뿐이었다.

    이력 조회에서도 같이 내려보내야 한다 — 진행 중일 때만 보이고 다시 열면
    사라지면 "아까 있던 것이 없어졌다" 가 된다.
    """
    live = chat_service._visible_message_filter(True, True)
    history = chat_service._visible_message_filter(False, False)

    for mode, predicate in (("live", live), ("history", history)):
        assert "'pipeline_runner'" in predicate, mode
        assert "'runner_notification'" in predicate, mode
        # 리뷰 결과가 빠지면 "왜 오래 걸리나" 가 여전히 안 보인다 —
        # 2026-09-17 세션 9fa305c5 의 20분 침묵이 REQUEST_CHANGES 2회였다.
        assert "'ai_review_warning'" in predicate, mode
    # 본문 문자열이 아니라 intent 로 고른다. 같은 날 추가지시 회수에서 접두
    # 판정 때문에 대표님 지시 7건을 놓쳤다.
    assert "[Pipeline Runner]" not in live
    assert "[Pipeline Runner]" not in history


def test_runner_writer_records_its_intent():
    """러너가 직접 INSERT 하므로 거기서 intent 를 찍어야 한다.

    이 INSERT 가 intent 를 비워 두면 화면은 본문 문자열로만 러너를 알아볼 수
    있고, 그러면 다시 접두 판정으로 돌아간다.
    """
    runner = Path("scripts/pipeline-runner.sh").read_text(encoding="utf-8")
    post = runner.split("post_to_chat() {", 1)[1].split("\n}", 1)[0]

    assert "INSERT INTO chat_messages" in post
    assert "'pipeline_runner'" in post
    assert "intent" in post


def test_message_revision_counts_runner_progress():
    """갱신 감지가 러너 진행을 세야 화면이 다시 가져온다.

    조회 필터만 열고 이 카운터를 그대로 두면, 클라이언트는 바뀐 줄을 모르고
    진행 중에는 여전히 조용하다(2026-09-17).
    """
    router = Path("app/routers/chat.py").read_text(encoding="utf-8")
    block = router.split("async def _get_streaming_status_revisions", 1)[1].split(
        "\nasync def ", 1
    )[0]

    assert "_runner_progress_intent_list_sql" in block
    assert "runner_progress_predicate" in block


@pytest.mark.parametrize(("text", "used_tools", "empty"), [
    (" \n\t", False, True),
    (" r e v 3 ", True, True),
    ("확인", False, False),
    ("1234567890 1234567890", True, False),
])
def test_empty_final_answer_whitespace_and_tool_count(text, used_tools, empty):
    assert chat_service._is_empty_final_answer(text, used_tools) is empty


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "tool_count", "terminal_event", "reason"), [
    pytest.param("부분 응답입니다.", 1, "patrol", "relay_error", marks=pytest.mark.patrol_real),
    ("", 0, "done", "empty_final_answer"),
    ("rev3", 11, "done", "empty_final_answer"),
    ("여기까지 생성한 조사 결과를 보존합니다.", 0, "error", "incomplete_stream"),
    ("완료 이벤트 없이 생성된 본문입니다.", 0, None, "incomplete_stream"),
])
async def test_chat_stream_does_not_complete_failed_answer(
    monkeypatch, mock_chat_background_models, body, tool_count, terminal_event, reason,
):
    session_id = str(uuid.uuid4())
    execution_id = uuid.uuid4()
    conn = AsyncMock()
    conn.transaction = Mock(return_value=_TransactionCtx())
    conn.fetch = AsyncMock(return_value=[])
    conn.fetchval = AsyncMock(return_value=execution_id)

    async def fetchrow(query, *_args):
        if "FROM chat_workspaces w" in query:
            return {
                "workspace_id": uuid.uuid4(), "workspace_name": "AADS",
                "system_prompt": "", "workspace_settings": {}, "role_key": "", "session_settings": {},
            }
        if "FROM chat_session_stats" in query:
            return {"cost_total": 0, "message_count": 0}
        if "SELECT settings FROM chat_users" in query:
            return {"settings": {}}
        return None

    patrol = terminal_event == "patrol"
    requests = []
    if patrol:
        from app.services import patrol_guard
        notice = (patrol_guard.NOTICE_PREFIX + "1건\n이번 1건\n"
                  + patrol_guard.scope_line({"AADS"}, act=True) + "\n순찰 키 " + "a" * 64)
        monkeypatch.setattr(chat_service, "_resolve_auto_reaction_model_override",
                            AsyncMock(return_value="codex:gpt-6.3-astra"))
        monkeypatch.setattr(chat_service, "_defer_automatic_input_for_protected_turn", AsyncMock(return_value=False))

    async def model_stream(**_kwargs):
        requests.append(_kwargs)
        if patrol:
            assert patrol_guard.active()
            contract = _kwargs["intent_result"].turn_model_contract
            assert not contract.user_pinned and contract.requested_model == "codex:gpt-6.3-astra"
        for _ in range(tool_count):
            yield {"type": "tool_use", "tool_name": "read"}
        if body:
            yield {"type": "delta", "content": body}
        if patrol:
            from app.services.patrol_model_routing import _failure
            yield _failure([{"code": "relay_error"}], stopped=True)
        elif terminal_event == "error":
            yield {"type": "error", "error_type": reason, "terminal": True}
        elif terminal_event == "done":
            yield {"type": "done", "model": "gpt-6.2-sol", "codex_turn_completed": True}

    conn.fetchrow.side_effect = fetchrow
    mark_interrupted = AsyncMock()
    save_final = AsyncMock()
    monkeypatch.setattr(chat_service, "_mark_execution_interrupted", mark_interrupted)
    monkeypatch.setattr(chat_service, "_save_and_update_session", save_final)
    with (
        patch("app.services.chat_service.get_pool", return_value=_Pool(conn)),
        patch("app.services.chat_service.create_trace", return_value=None),
        patch("app.services.chat_service._get_last_html_artifact", new=AsyncMock(return_value=None)),
        patch(
            "app.services.context_builder.build_messages_context",
            new=AsyncMock(return_value=([{"role": "user", "content": "요청"}], "SYSTEM")),
        ),
        patch("app.services.intent_router.classify", new=AsyncMock(return_value=SimpleNamespace(
            intent="general", model="gpt-6.2-sol", use_tools=False, tool_group=None,
            use_gemini_direct=False, gemini_mode=None,
        ))),
        patch("app.services.contradiction_detector.detect_contradictions", new=AsyncMock(return_value="")),
        patch("app.services.chat_embedding_service.embed_texts", new=AsyncMock(return_value=[])),
        patch("app.services.semantic_cache.SemanticCache.lookup", new=AsyncMock(return_value=None)),
        patch("app.services.chat_service._save_message", new=AsyncMock(return_value={"id": uuid.uuid4()})),
        patch("app.services.model_selector.call_stream", new=model_stream),
    ):
        chunks = [
            chunk async for chunk in chat_service.send_message_stream(
                session_id, notice if patrol else "요청", model_override=None if patrol else "codex:gpt-6.2-sol",
                intent_override="system_trigger" if patrol else None,
            )
        ]

    events = [json.loads(chunk.split("data: ", 1)[1]) for chunk in chunks if chunk.startswith("data: {")]
    assert not any(event["type"] == "done" for event in events)
    failure = next(event for event in events if event.get("reason") == reason)
    assert failure["stream_status"] == "interrupted"
    if patrol:
        assert len(requests) == 1
        assert failure["error_code"] == "relay_error" and failure["recoverable"] is False
        assert failure["candidate_reasons"] == [{"code": "relay_error"}]
        assert failure["recovery_action"] == "check_result"
        assert failure["content"] in mark_interrupted.await_args.kwargs["failure_notice"]
        assert mark_interrupted.await_args.args[3] == "terminal_provider:relay_error"
    else:
        assert "다시 요청" in failure["content"]
        assert mark_interrupted.await_args.args[3] == reason
    mark_interrupted.assert_awaited()
    assert mark_interrupted.await_args.kwargs["partial_content"] == body
    save_final.assert_not_awaited()
