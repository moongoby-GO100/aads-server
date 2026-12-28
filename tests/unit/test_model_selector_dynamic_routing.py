from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import time
from unittest.mock import AsyncMock, Mock

import pytest
import httpx

from app.services import model_selector
from app.services.intent_router import IntentResult, get_model_for_override


@pytest.mark.asyncio
@pytest.mark.parametrize("selected,providers,available,expected", [
    ("gpt-6-sol", ("openai", "codex"), {"gpt-6-sol"}, "codex"),
    ("codex:gpt-6-sol", ("openai", "codex"), set(), "codex"),
    ("openai:gpt-6-sol", ("openai", "codex"), set(), "openai"),
    ("openai:gpt-6-sol", ("openai",), {"other"}, "openai"),
    ("gpt-6-sol", ("openai",), {"gpt-6-sol"}, "openai"),
    ("openai:gpt-6-sol", ("codex",), {"gpt-6-sol"}, None),
    ("openai:gpt-6-sol", ("codex",), set(), None),
])
async def test_sol_provider_choice_survives_runtime_and_registry_fallback(
    monkeypatch, selected, providers, available, expected,
):
    calls = []
    rows = [
        {"provider": provider, "model_id": "gpt-6-sol", "is_active": True,
         "metadata": {"execution_backend": "codex_cli" if provider == "codex" else "openai_compatible_direct"}}
        for provider in providers
    ]

    async def registered(active_only=False):
        return rows

    async def models():
        return available

    async def key(*_args, **_kwargs):
        return ""

    async def codex(model, *_args, **_kwargs):
        calls.append(("codex", model))
        yield {"type": "delta", "content": "ok"}
        yield {"type": "done", "model": model}

    async def direct(model, provider, *_args, **_kwargs):
        calls.append((provider, model))
        yield {"type": "done", "model": model}

    monkeypatch.setattr(model_selector, "_get_db_key", key)
    monkeypatch.setattr(model_selector, "_list_registered_models", registered)
    monkeypatch.setattr(model_selector, "get_available_model_ids", models)
    monkeypatch.setattr(model_selector, "_stream_codex_relay", codex)
    monkeypatch.setattr(model_selector, "_stream_direct_openai_provider", direct)
    events = [event async for event in model_selector.call_stream(
        IntentResult(intent="code_modify", model=selected, use_tools=False, tool_group=""),
        "system", [{"role": "user", "content": "hello"}], model_override=selected,
    )]
    assert calls == ([(expected, "gpt-6-sol")] if expected else [])
    assert events[-1]["type"] == ("done" if expected else "error")
    if not expected:
        assert "provider=openai model=gpt-6-sol" in events[-1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [set(), {"gpt-6-sol"}])
async def test_inactive_openai_sol_never_uses_active_codex(monkeypatch, available):
    async def registered(active_only=False):
        return [
            {"provider": "codex", "model_id": "gpt-6-sol", "is_active": True},
            {"provider": "openai", "model_id": "gpt-6-sol", "is_active": False},
        ]

    monkeypatch.setattr(model_selector, "_list_registered_models", registered)
    async def models():
        return available
    monkeypatch.setattr(model_selector, "get_available_model_ids", models)
    events = [event async for event in model_selector.call_stream(
        IntentResult(intent="code_modify", model="openai:gpt-6-sol", use_tools=False, tool_group=""),
        "system", [{"role": "user", "content": "hello"}], model_override="openai:gpt-6-sol",
    )]
    assert events == [{"type": "error", "content": "provider=openai model=gpt-6-sol: registered route unavailable"}]


@pytest.mark.asyncio
async def test_explicit_openai_sol_upstream_error_keeps_prefix_without_banner(monkeypatch):
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(400, text="bad request")

    client = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(model_selector.httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))

    async def no_user_key(*_args):
        return ""

    async def api_key(*_args):
        return "test-key"

    monkeypatch.setattr(model_selector, "_get_session_user_api_key", no_user_key)
    monkeypatch.setattr(model_selector, "_get_direct_provider_api_key", api_key)
    events = [event async for event in model_selector._stream_direct_openai_provider(
        "gpt-6-sol", "openai", {}, "system", [{"role": "user", "content": "hello"}],
        allow_fallback=False,
    )]
    assert requests[0]["reasoning_effort"] == "low"
    assert requests[0]["max_completion_tokens"] > 0
    assert "max_tokens" not in requests[0]
    assert all(key not in requests[0] for key in ("temperature", "top_p", "top_logprobs", "logprobs"))
    assert events == [{"type": "error", "content": "provider=openai model=gpt-6-sol: LiteLLM gpt-6-sol HTTP 400: bad request"}]


@pytest.mark.asyncio
async def test_unqualified_openai_error_keeps_codex_banner(monkeypatch):
    async def no_user_key(*_args):
        return ""

    async def api_key(*_args):
        return "test-key"

    async def upstream(*_args, **_kwargs):
        yield {"type": "error", "content": "upstream failed"}

    async def fallback_model():
        return "gpt-5.5"

    async def codex(*_args, **_kwargs):
        yield {"type": "done", "model": "gpt-5.5"}

    monkeypatch.setattr(model_selector, "_get_session_user_api_key", no_user_key)
    monkeypatch.setattr(model_selector, "_get_direct_provider_api_key", api_key)
    monkeypatch.setattr(model_selector, "_stream_litellm_openai", upstream)
    monkeypatch.setattr(model_selector, "_get_codex_cli_fallback_model_from_db", fallback_model)
    monkeypatch.setattr(model_selector, "_stream_codex_relay", codex)
    events = [event async for event in model_selector._stream_direct_openai_provider(
        "gpt-6-sol", "openai", {}, "system", [{"role": "user", "content": "hello"}],
    )]
    assert events[0]["content"].strip() == "[gpt-6-sol 응답 실패(요청 오류) → Codex CLI gpt-5.5로 응답]"
    assert "실행 불가" not in events[0]["content"]
    assert events[-1]["type"] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_model", ["gpt-6-sol", "sol-proxy-alias"])
async def test_sol_direct_tools_use_none_effort(monkeypatch, execution_model):
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')

    client = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(model_selector.httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))
    events = [event async for event in model_selector._stream_litellm_openai(
        execution_model, "system", [{"role": "user", "content": "hello"}],
        tools=[{"name": "ping", "input_schema": {"type": "object"}}],
        base_url="https://api.openai.com/v1", api_key="test-key",
        display_model="gpt-6-sol",
    )]
    assert requests[0]["reasoning_effort"] == "none"
    assert requests[0]["max_completion_tokens"] > 0
    assert requests[0]["tools"][0]["function"]["name"] == "ping"
    assert requests[0]["model"] == execution_model
    assert events[-1]["type"] == "done"


@pytest.mark.asyncio
async def test_gpt61_sol_direct_body_matches_openai_contract(monkeypatch):
    """2026-10-01 실측: max_tokens·temperature 를 보내면 둘 다 400 이다."""
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')

    client = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(model_selector.httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))
    events = [event async for event in model_selector._stream_litellm_openai(
        "gpt-6.1-sol", "system", [{"role": "user", "content": "hello"}],
        base_url="https://api.openai.com/v1", api_key="test-key",
        display_model="gpt-6.1-sol",
    )]
    assert "max_tokens" not in requests[0]
    assert requests[0]["max_completion_tokens"] > 0
    assert "temperature" not in requests[0]
    assert requests[0]["reasoning_effort"] == "low"
    assert events[-1]["type"] == "done"


@pytest.mark.asyncio
async def test_gpt61_sol_tool_turn_fails_before_http(monkeypatch):
    """도구 턴은 Chat Completions 로 살릴 수 없다 — HTTP 전에 끊는다."""
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, text='data: [DONE]\n\n')

    client = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(model_selector.httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))
    events = [event async for event in model_selector._stream_litellm_openai(
        "gpt-6.1-sol", "system", [{"role": "user", "content": "hello"}],
        tools=[{"name": "ping", "input_schema": {"type": "object"}}],
        base_url="https://api.openai.com/v1", api_key="test-key",
        display_model="gpt-6.1-sol",
    )]
    assert requests == []
    assert events[-1]["type"] == "error"
    assert "Responses API" in events[-1]["content"]


def test_sol_reasoning_tools_are_rejected_before_http():
    body = {"model": "gpt-6-sol", "max_tokens": 100, "tools": [{"type": "function"}]}
    with pytest.raises(ValueError, match="reasoning_effort=none"):
        model_selector._prepare_openai_chat_request(body, "gpt-6-sol", direct=True, requested_effort="high")


@pytest.mark.asyncio
@pytest.mark.parametrize("tools,effort,expected", [
    ([], "high", "high"),
    ([{"name": "ping", "input_schema": {"type": "object"}}], None, "none"),
])
async def test_sol_proxy_alias_builds_valid_http_body(monkeypatch, tools, effort, expected):
    captured = []

    async def registered(active_only=False):
        return [{"provider": "openai", "model_id": "gpt-6-sol", "is_active": True,
                 "metadata": {"execution_backend": "litellm_proxy", "execution_model_id": "sol-alias",
                              "reasoning_effort": effort}}]

    def respond(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(model_selector.httpx, "AsyncClient", lambda **kwargs: real_client(transport=transport, **kwargs))
    monkeypatch.setattr(model_selector, "_list_registered_models", registered)
    monkeypatch.setattr(model_selector, "LITELLM_API_KEY", "test-fake-litellm-key")
    events = [event async for event in model_selector.call_stream(
        IntentResult(intent="code_modify", model="openai:gpt-6-sol", use_tools=bool(tools), tool_group=""),
        "system", [{"role": "user", "content": "hello"}], tools=tools, model_override="openai:gpt-6-sol",
    )]
    assert len(captured) == 1
    assert captured[0]["model"] == "sol-alias"
    assert captured[0]["reasoning_effort"] == expected
    if tools:
        assert captured[0]["tools"][0]["function"]["name"] == "ping"
    else:
        assert all(k not in captured[0] for k in ("temperature", "top_p", "logprobs", "top_logprobs"))
    assert events[-1]["type"] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", [None, "unsupported_backend"])
async def test_explicit_openai_sol_with_older_registry_row_uses_api_route(monkeypatch, backend):
    calls = []

    async def registered(active_only=False):
        return [{"provider": "openai", "model_id": "gpt-6-sol", "is_active": True,
                 "execution_model_id": "gpt-6-sol-snapshot",
                 "metadata": {"execution_backend": backend, "execution_model_id": "old-snapshot",
                              "execution_base_url": "https://configured.invalid/v1", "reasoning_effort": "high"}}]

    async def models():
        return set()

    async def direct(model, provider, metadata, *_args, **_kwargs):
        calls.append((model, provider, metadata["execution_backend"]))
        assert metadata["execution_model_id"] == "gpt-6-sol-snapshot"
        assert metadata["execution_base_url"] == "https://configured.invalid/v1"
        assert metadata["reasoning_effort"] == "high"
        yield {"type": "done", "model": model}

    monkeypatch.setattr(model_selector, "_list_registered_models", registered)
    monkeypatch.setattr(model_selector, "get_available_model_ids", models)
    monkeypatch.setattr(model_selector, "_stream_direct_openai_provider", direct)
    events = [event async for event in model_selector.call_stream(
        IntentResult(intent="code_modify", model="openai:gpt-6-sol", use_tools=False, tool_group=""),
        "system", [{"role": "user", "content": "hello"}], model_override="openai:gpt-6-sol",
    )]
    if backend:
        assert calls == []
        assert events == [{"type": "error", "content": "provider=openai model=gpt-6-sol: unsupported execution backend"}]
    else:
        assert calls == [("gpt-6-sol", "openai", "openai_compatible_direct")]
        assert events[-1]["type"] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [{}, {"execution_backend": "codex_cli"}])
@pytest.mark.parametrize("fallback", ["0", "1"])
async def test_explicit_codex_sol_quota_error_stays_on_codex(monkeypatch, metadata, fallback):
    monkeypatch.setenv("AADS_CODEX_PINNED_FALLBACK", fallback)

    async def agy(*args, **kwargs):
        yield {"type": "delta", "content": "agy"}

    monkeypatch.setattr(model_selector, "_stream_antigravity_relay", agy)
    async def registered(active_only=False):
        return [{"provider": "codex", "model_id": "gpt-6-sol", "is_active": True,
                 "metadata": metadata}]

    async def quota():
        return True, "exhausted"

    monkeypatch.setattr(model_selector, "_list_registered_models", registered)
    monkeypatch.setattr(model_selector, "_codex_quota_exhausted", quota)
    events = [event async for event in model_selector.call_stream(
        IntentResult(intent="code_modify", model="codex:gpt-6-sol", use_tools=False, tool_group=""),
        "system", [{"role": "user", "content": "hello"}], model_override="codex:gpt-6-sol",
    )]
    if fallback == "0":
        assert events == [{"type": "error", "content": "provider=codex model=gpt-6-sol: quota unavailable: exhausted"}]
    else:
        assert events[0]["type"] == "model_fallback"
        assert events[0]["to_model"] == "antigravity"
        assert events[-1] == {"type": "delta", "content": "agy"}


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,backend,outcome", [
    ("codex", "", "error"),
    ("codex", "", "success"),
    ("openai", "litellm_proxy", "error"),
    ("openai", "litellm_proxy", "success"),
])
@pytest.mark.parametrize("fallback", ["0", "1"])
async def test_pinned_sol_preserves_configured_backend_and_errors(monkeypatch, provider, backend, outcome, fallback):
    monkeypatch.setenv("AADS_CODEX_PINNED_FALLBACK", fallback)
    calls = []

    async def registered(active_only=False):
        return [{"provider": provider, "model_id": "gpt-6-sol", "is_active": True,
                 "metadata": {"execution_backend": backend}}]

    async def stream(model, *_args, **_kwargs):
        calls.append(model)
        if outcome == "error":
            yield {"type": "error", "content": "upstream unavailable"}
        else:
            yield {"type": "delta", "content": "ok"}
            yield {"type": "done", "model": model}

    async def forbidden(*_args, **_kwargs):
        pytest.fail("pinned request switched its configured provider/backend")
        yield {}

    monkeypatch.setattr(model_selector, "_list_registered_models", registered)
    monkeypatch.setattr(model_selector, "_stream_codex_relay", stream if provider == "codex" else forbidden)
    monkeypatch.setattr(model_selector, "_stream_litellm_openai", stream if backend == "litellm_proxy" else forbidden)
    monkeypatch.setattr(model_selector, "_stream_direct_openai_provider", forbidden)
    monkeypatch.setattr(model_selector, "_stream_cli_relay", forbidden)
    selected = f"{provider}:gpt-6-sol"
    events = [event async for event in model_selector.call_stream(
        IntentResult(intent="code_modify", model=selected, use_tools=False, tool_group=""),
        "system", [{"role": "user", "content": "hello"}], model_override=selected,
    )]
    assert calls == ["gpt-6-sol"]
    assert events[-1]["type"] == ("error" if outcome == "error" else "done")
    if outcome == "error":
        assert "upstream unavailable" in events[-1]["content"]


@pytest.fixture(autouse=True)
def _codex_quota_headroom(monkeypatch):
    """codex 한도 preflight 를 '여유 있음'으로 고정한다.

    이 파일의 라우팅 테스트는 릴레이 `/codex-usage` 에 실제로 붙고 있었다.
    2026-09-19 주계정(CODEX_OAUTH_MAIN)이 100% 가 되자 codex 라우팅 테스트
    3개가 코드 변경 없이 깨졌다 — 테스트가 운영 계정의 잔여 한도에 의존하면
    게이트가 무작위로 붉어진다. 한도 판정 자체는 _codex_quota_exhausted 전용
    테스트에서 보고, 여기서는 캐시를 채워 네트워크 호출을 없앤다.
    """
    monkeypatch.setattr(
        model_selector,
        "_CODEX_QUOTA_CACHE",
        {"ts": time.time(), "blocked": False, "detail": ""},
        raising=False,
    )


def test_anthropic_registry_model_ids_are_normalized_to_runtime_aliases():
    assert model_selector._to_anthropic_runtime_alias("claude-opus-5-5") == "claude-opus"
    assert model_selector._to_anthropic_runtime_alias("claude-opus-5") == "claude-opus-5"
    assert model_selector._to_anthropic_runtime_alias("claude-opus-4-8") == "claude-opus-4-8"
    assert model_selector._to_anthropic_runtime_alias("claude-sonnet-4-6") == "claude-sonnet-4-6"
    assert model_selector._to_anthropic_runtime_alias("claude-haiku-4-5-20251001") == "claude-haiku"
    assert model_selector._to_anthropic_runtime_alias("claude-fable-5") == "claude-fable-5"
    assert model_selector._to_anthropic_runtime_alias("claude-fable-5-1") == "claude-fable-5-1"
    assert model_selector._to_anthropic_runtime_alias("claude-fable-5.1") == "claude-fable-5-1"
    assert model_selector._to_anthropic_runtime_alias("claude-fable-latest") == "claude-fable-5-1"
    assert model_selector._to_anthropic_runtime_alias("gpt-5.5") == "gpt-5.5"


def test_fable_5_1_uses_thinking_guard_and_drops_tool_choice():
    api_kwargs = {"tool_choice": {"type": "any"}}

    assert model_selector._is_anthropic_thinking_alias("claude-fable-5-1")
    assert model_selector._drop_tool_choice_for_thinking(
        api_kwargs,
        {"type": "adaptive", "display": "summarized"},
    )
    assert "tool_choice" not in api_kwargs


def test_fable_5_1_override_aliases_are_canonicalized():
    assert get_model_for_override("claude-fable-5-1") == "claude-fable-5-1"
    assert get_model_for_override("claude-fable-5.1") == "claude-fable-5-1"
    assert get_model_for_override("claude-fable-latest") == "claude-fable-5-1"
    assert get_model_for_override("anthropic:claude-fable-5-1") == "claude-fable-5-1"


def test_gpt_6_astra_is_registered_with_openai_runtime_guards():
    assert "gpt-6-astra" in model_selector._OPENAI_MODELS
    assert "gpt-6-astra" in model_selector._CODEX_MODELS
    assert model_selector._canonical_codex_model_id("codex:gpt-6-astra") == "gpt-6-astra"
    assert model_selector._CODEX_MODEL_DISPLAY["gpt-6-astra"] == "GPT-6 Astra (Codex CLI)"
    assert "gpt-6-astra" in model_selector._OPENAI_REASONING_MODELS
    assert "gpt-6-astra" in model_selector._OPENAI_NO_CUSTOM_SAMPLING_MODELS
    assert "gpt-6-astra" in model_selector._OPENAI_RESPONSES_TOOL_REQUIRED_MODELS
    assert model_selector._COST_MAP["gpt-6-astra"] == (10.0, 50.0)


def test_fable_5_1_can_cascade_down_to_allowed_claude_rank():
    assert (
        model_selector._resolve_intent_policy_cascade_model(
            "claude-fable-5-1",
            {"cascade_downgrade": True, "allowed_models": ["claude-opus"]},
        )
        == "claude-opus"
    )
    assert (
        model_selector._resolve_legacy_intent_cascade_model("claude-fable-5-1", "search")
        == "claude-sonnet"
    )


@pytest.mark.asyncio
async def test_db_primary_policy_no_change_blocks_legacy_fable_downgrade(monkeypatch):
    async def _db_primary_enabled(_flag_key: str, default: bool = False):
        return True

    async def _fake_policies():
        return {
            "casual": {
                "default_model": "codex:gpt-5.5",
                "cascade_downgrade": False,
                "allowed_models": ["claude-fable-5-1", "claude-sonnet", "claude-haiku"],
            },
            "search": {
                "default_model": "claude-sonnet",
                "cascade_downgrade": False,
                "allowed_models": ["claude-fable-5-1", "claude-sonnet"],
            },
        }

    monkeypatch.setattr(model_selector, "_load_intent_policies", _fake_policies)
    monkeypatch.setattr("app.core.feature_flags.get_flag", _db_primary_enabled)

    assert await model_selector._resolve_governed_intent_model(
        intent="casual",
        current_model="claude-fable-5-1",
    ) == (None, None)
    assert await model_selector._resolve_governed_intent_model(
        intent="search",
        current_model="claude-fable-5-1",
    ) == (None, None)


def test_cli_result_without_primary_receipt_does_not_infer_actual_model():
    events = model_selector._map_cli_event(
        {
            "type": "result",
            "usage": {"input_tokens": 1, "output_tokens": 2},
            "modelUsage": {
                "claude-opus-4-6[1m]": {
                    "inputTokens": 3,
                    "outputTokens": 5,
                    "costUSD": 0.123456,
                }
            },
        }
    )

    assert events == [
        {
            "type": "done",
            "model": "unverified",
            "actual_model": "unverified",
            "model_verified": False,
            "model_mismatch": False,
            "used_models": ["claude-opus-4-6"],
            "cost": "0",
            "input_tokens": 1,
            "output_tokens": 2,
            "result_text": "",
            "model_usage_models": ["claude-opus-4-6"],
        }
    ]


async def _collect_claude_route(monkeypatch, *, intent: str, model: str, use_tools: bool, tool_group: str):
    routed_models = []

    async def _fake_get_db_key(*_args, **_kwargs):
        return ""

    async def _fake_available_models():
        return {"claude-haiku", "claude-sonnet", "claude-opus"}

    async def _fake_registry_row(_model_id: str, provider=None):
        return None

    async def _fake_claude_slots(project: str = ""):
        return {}

    async def _fake_cli_stream(target_model, system_prompt, messages, tools=None, session_id=None, oauth_slot=None):
        routed_models.append(target_model)
        assert system_prompt
        assert messages[-1]["role"] == "user"
        yield {"type": "done", "model": target_model, "cost": "0", "input_tokens": 1, "output_tokens": 1}

    monkeypatch.setattr(model_selector, "_get_db_key", _fake_get_db_key)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _fake_available_models)
    monkeypatch.setattr(model_selector, "_get_registered_model_row", _fake_registry_row)
    monkeypatch.setattr(model_selector, "_get_claude_slot_records", _fake_claude_slots)
    monkeypatch.setattr(model_selector, "_stream_cli_relay", _fake_cli_stream)

    events = [
        event
        async for event in model_selector.call_stream(
            IntentResult(intent=intent, model=model, use_tools=use_tools, tool_group=tool_group),
            "system prompt",
            [{"role": "user", "content": "라우팅 확인"}],
        )
    ]

    return routed_models, events


@pytest.mark.asyncio
async def test_explicit_fable_5_1_does_not_silently_downgrade_to_opus(monkeypatch):
    routed_models: list[str] = []

    async def _fake_get_db_key(*_args, **_kwargs):
        return ""

    async def _fake_available_models():
        return {"claude-fable-5-1", "claude-opus", "claude-sonnet"}

    async def _fake_registry_row(model_id: str, provider=None):
        if model_id in {"claude-fable-5-1", "claude-fable-5.1", "claude-fable-latest"}:
            return {
                "provider": "anthropic",
                "model_id": "claude-fable-5-1",
                "is_active": True,
                "is_executable": True,
                "metadata": {"execution_backend": "claude_cli_relay"},
                "execution_model_id": "claude-fable-5-1",
            }
        return None

    async def _fake_claude_slots(project: str = ""):
        return {}

    async def _fake_cli_stream(target_model, *_args, **_kwargs):
        routed_models.append(target_model)
        yield {"type": "error", "content": "forced test failure"}

    async def _fake_agent_sdk(target_model, *_args, **_kwargs):
        routed_models.append(target_model)
        yield {"type": "error", "content": "forced sdk failure"}

    async def _fake_litellm(target_model, *_args, **_kwargs):
        routed_models.append(target_model)
        yield {"type": "error", "content": "forced litellm failure"}

    monkeypatch.setattr(model_selector, "_get_db_key", _fake_get_db_key)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _fake_available_models)
    monkeypatch.setattr(model_selector, "_get_registered_model_row", _fake_registry_row)
    monkeypatch.setattr(model_selector, "_get_claude_slot_records", _fake_claude_slots)
    monkeypatch.setattr(model_selector, "_stream_cli_relay", _fake_cli_stream)
    monkeypatch.setattr(model_selector, "_stream_agent_sdk", _fake_agent_sdk)
    monkeypatch.setattr(model_selector, "_stream_litellm", _fake_litellm)

    events = [
        event
        async for event in model_selector.call_stream(
            IntentResult(intent="cto_strategy", model="claude-opus", use_tools=True, tool_group="all"),
            "system prompt",
            [{"role": "user", "content": "명시 선택 모델 확인"}],
            model_override="claude-fable-5.1",
        )
    ]

    assert "claude-fable-5-1" in routed_models
    assert "claude-opus" not in routed_models
    assert events[-1]["type"] == "error"


@pytest.mark.asyncio
async def test_call_stream_routes_dynamic_qwen_model_to_direct_provider(monkeypatch):
    calls: list[tuple[str, str, str]] = []

    async def _fake_get_db_key(*_args, **_kwargs):
        return ""

    async def _fake_available_models():
        return {"qwen3.6-plus"}

    async def _fake_registry_row(model_id: str, provider=None):
        assert model_id == "qwen3.6-plus"
        return {
            "provider": "qwen",
            "model_id": model_id,
            "metadata": {
                "execution_backend": "openai_compatible_direct",
                "execution_model_id": "qwen3.6-plus",
                "execution_base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
            },
        }

    async def _fake_direct_stream(display_model, provider, metadata, system_prompt, messages, tools=None, session_id=None):
        calls.append((display_model, provider, metadata.get("execution_model_id")))
        assert system_prompt
        assert messages[-1]["role"] == "user"
        assert session_id is None
        yield {"type": "done", "model": display_model, "cost": "0", "input_tokens": 1, "output_tokens": 1}

    async def _unexpected_stream(*_args, **_kwargs):
        raise AssertionError("LiteLLM fallback path should not run for dynamic qwen models")
        yield

    async def _fake_claude_slots(project: str = ""):
        return {}

    monkeypatch.setattr(model_selector, "_get_db_key", _fake_get_db_key)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _fake_available_models)
    monkeypatch.setattr(model_selector, "_get_registered_model_row", _fake_registry_row)
    monkeypatch.setattr(model_selector, "_get_claude_slot_records", _fake_claude_slots)
    monkeypatch.setattr(model_selector, "_stream_direct_openai_provider", _fake_direct_stream)
    monkeypatch.setattr(model_selector, "_stream_litellm_openai", _unexpected_stream)
    monkeypatch.setattr(model_selector, "_stream_litellm", _unexpected_stream)

    events = [
        event
        async for event in model_selector.call_stream(
            IntentResult(intent="casual", model="qwen3.6-plus", use_tools=False, tool_group=""),
            "system prompt",
            [{"role": "user", "content": "신규 모델 테스트"}],
            model_override="qwen3.6-plus",
        )
    ]

    assert calls == [("qwen3.6-plus", "qwen", "qwen3.6-plus")]
    assert events[-1]["type"] == "done"
    assert events[-1]["model"] == "qwen3.6-plus"


@pytest.mark.asyncio
async def test_call_stream_uses_db_default_for_legacy_auto_qwen(monkeypatch):
    captured = {}

    async def _fake_get_db_key(*_args, **_kwargs):
        return ""

    async def _fake_default_model():
        return "codex:gpt-5.5"

    async def _fake_available_models():
        return {"gpt-5.5"}

    async def _fake_registry_row(_model_id: str, provider=None):
        return None

    async def _fake_claude_slots(project: str = ""):
        return {}

    async def _fake_codex_stream(model, system_prompt, messages, tools=None, session_id=None):
        captured["model"] = model
        captured["system_prompt"] = system_prompt
        yield {"type": "done", "model": model, "cost": "0", "input_tokens": 1, "output_tokens": 1}

    async def _unexpected_litellm(*_args, **_kwargs):
        raise AssertionError("legacy auto qwen should be replaced by the DB llm default")
        yield

    monkeypatch.setattr(model_selector, "_get_db_key", _fake_get_db_key)
    monkeypatch.setattr(model_selector, "_get_default_llm_model_from_db", _fake_default_model)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _fake_available_models)
    monkeypatch.setattr(model_selector, "_get_registered_model_row", _fake_registry_row)
    monkeypatch.setattr(model_selector, "_get_claude_slot_records", _fake_claude_slots)
    monkeypatch.setattr(model_selector, "_stream_codex_relay", _fake_codex_stream)
    monkeypatch.setattr(model_selector, "_stream_litellm_openai", _unexpected_litellm)
    monkeypatch.setattr(model_selector, "_stream_litellm", _unexpected_litellm)

    events = [
        event
        async for event in model_selector.call_stream(
            IntentResult(intent="casual", model="qwen-turbo", use_tools=False, tool_group=""),
            "system prompt",
            [{"role": "user", "content": "응답 테스트"}],
        )
    ]

    assert captured["model"] == "gpt-5.5"
    assert "`gpt-5.5`" in captured["system_prompt"]
    assert events[-1]["type"] == "done"
    assert events[-1]["model"] == "gpt-5.5"


@pytest.mark.asyncio
async def test_call_stream_uses_db_default_for_auto_default_sentinel(monkeypatch):
    captured = {}

    async def _fake_get_db_key(*_args, **_kwargs):
        return ""

    async def _fake_default_model():
        return "codex:gpt-5.5"

    async def _fake_available_models():
        return {"gpt-5.5", "claude-haiku"}

    async def _fake_registry_row(_model_id: str, provider=None):
        return None

    async def _fake_claude_slots(project: str = ""):
        return {}

    async def _fake_codex_stream(model, system_prompt, messages, tools=None, session_id=None):
        captured["model"] = model
        yield {"type": "done", "model": model, "cost": "0", "input_tokens": 1, "output_tokens": 1}

    async def _unexpected_claude_stream(*_args, **_kwargs):
        raise AssertionError("auto-default-llm must use the DB llm default without casual downgrade")
        yield

    monkeypatch.setattr(model_selector, "_get_db_key", _fake_get_db_key)
    monkeypatch.setattr(model_selector, "_get_default_llm_model_from_db", _fake_default_model)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _fake_available_models)
    monkeypatch.setattr(model_selector, "_get_registered_model_row", _fake_registry_row)
    monkeypatch.setattr(model_selector, "_get_claude_slot_records", _fake_claude_slots)
    monkeypatch.setattr(model_selector, "_stream_codex_relay", _fake_codex_stream)
    monkeypatch.setattr(model_selector, "_stream_cli_relay", _unexpected_claude_stream)

    events = [
        event
        async for event in model_selector.call_stream(
            IntentResult(intent="casual", model="auto-default-llm", use_tools=False, tool_group=""),
            "system prompt",
            [{"role": "user", "content": "응답 테스트"}],
        )
    ]

    assert captured["model"] == "gpt-5.5"
    assert events[-1]["type"] == "done"
    assert events[-1]["model"] == "gpt-5.5"


@pytest.mark.asyncio
async def test_call_stream_executes_deepseek_compatibility_alias_as_canonical(monkeypatch):
    captured = {}

    async def _fake_get_db_key(*_args, **_kwargs):
        return ""

    async def _fake_available_models():
        return {"deepseek-v4-pro"}

    async def _fake_registry_row(_model_id: str, provider=None):
        return None

    async def _fake_litellm_openai(
        model,
        system_prompt,
        messages,
        tools=None,
        session_id=None,
        *,
        base_url=None,
        api_key=None,
        display_model=None,
        cost_model=None,
    ):
        captured["request_model"] = model
        captured["display_model"] = display_model
        captured["cost_model"] = cost_model
        assert system_prompt
        assert messages[-1]["role"] == "user"
        yield {"type": "done", "model": display_model, "cost": "0", "input_tokens": 1, "output_tokens": 1}

    monkeypatch.setattr(model_selector, "_get_db_key", _fake_get_db_key)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _fake_available_models)
    monkeypatch.setattr(model_selector, "_get_registered_model_row", _fake_registry_row)
    monkeypatch.setattr(model_selector, "_stream_litellm_openai", _fake_litellm_openai)

    events = [
        event
        async for event in model_selector.call_stream(
            IntentResult(intent="research", model="deepseek-reasoner", use_tools=False, tool_group=""),
            "system prompt",
            [{"role": "user", "content": "DeepSeek alias routing"}],
            model_override="deepseek-reasoner",
        )
    ]

    assert captured == {
        "request_model": "deepseek-v4-pro",
        "display_model": "deepseek-reasoner",
        "cost_model": "deepseek-reasoner",
    }
    assert events[-1]["model"] == "deepseek-reasoner"


@pytest.mark.asyncio
async def test_call_stream_executes_deepseek_v4_display_model_with_litellm_runtime_alias(monkeypatch):
    captured = {}

    async def _fake_get_db_key(*_args, **_kwargs):
        return ""

    async def _fake_available_models():
        return {"deepseek-v4-pro"}

    async def _fake_registry_row(model_id: str, provider=None):
        return {
            "provider": "deepseek",
            "model_id": model_id,
            "execution_model_id": "deepseek-v4-pro",
            "metadata": {
                "execution_backend": "litellm_proxy",
                "execution_model_id": "deepseek-v4-pro",
            },
        }

    async def _fake_litellm_openai(
        model,
        system_prompt,
        messages,
        tools=None,
        session_id=None,
        *,
        base_url=None,
        api_key=None,
        display_model=None,
        cost_model=None,
    ):
        captured["request_model"] = model
        captured["display_model"] = display_model
        captured["cost_model"] = cost_model
        yield {"type": "done", "model": display_model, "cost": "0", "input_tokens": 1, "output_tokens": 1}

    monkeypatch.setattr(model_selector, "_get_db_key", _fake_get_db_key)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _fake_available_models)
    monkeypatch.setattr(model_selector, "_get_registered_model_row", _fake_registry_row)
    monkeypatch.setattr(model_selector, "_stream_litellm_openai", _fake_litellm_openai)

    events = [
        event
        async for event in model_selector.call_stream(
            IntentResult(intent="research", model="deepseek-v4-pro", use_tools=False, tool_group=""),
            "system prompt",
            [{"role": "user", "content": "DeepSeek V4 routing"}],
            model_override="deepseek-v4-pro",
        )
    ]

    assert captured == {
        "request_model": "deepseek-v4-pro",
        "display_model": "deepseek-v4-pro",
        "cost_model": "deepseek-v4-pro",
    }
    assert events[-1]["model"] == "deepseek-v4-pro"


@pytest.mark.asyncio
async def test_gemini_route_forwards_session_id_and_active_project(monkeypatch):
    captured = {}

    async def _fake_get_db_key(*_args, **_kwargs):
        return ""

    async def _fake_available_models():
        return {"gemini-2.5-flash"}

    async def _fake_registry_row(_model_id: str, provider=None):
        return None

    async def _fake_resolve_project(_session_id):
        return "NTV2"

    async def _fake_litellm(model, system_prompt, messages, tools=None, session_id=None):
        captured["model"] = model
        captured["system_prompt"] = system_prompt
        captured["session_id"] = session_id
        yield {"type": "done", "model": model, "cost": "0", "input_tokens": 1, "output_tokens": 1}

    monkeypatch.setattr(model_selector, "_get_db_key", _fake_get_db_key)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _fake_available_models)
    monkeypatch.setattr(model_selector, "_get_registered_model_row", _fake_registry_row)
    monkeypatch.setattr(model_selector, "_resolve_codex_project", _fake_resolve_project)
    monkeypatch.setattr(model_selector, "_stream_litellm", _fake_litellm)

    events = [
        event
        async for event in model_selector.call_stream(
            IntentResult(intent="code_modify", model="gemini-2.5-flash", use_tools=True, tool_group="all"),
            "system prompt",
            [{"role": "user", "content": "NTV2 배포 상태 확인"}],
            tools=[{"name": "run_remote_command", "input_schema": {"type": "object", "properties": {}}}],
            model_override="gemini-2.5-flash",
            session_id="session-ntv2",
        )
    ]

    assert captured["model"] == "gemini-2.5-flash"
    assert captured["session_id"] == "session-ntv2"
    assert "project=NTV2" in captured["system_prompt"]
    assert "commit_push_deploy_ssh_docker_allowed_when_user_requests" in captured["system_prompt"]
    assert events[-1]["type"] == "done"


@pytest.mark.asyncio
async def test_dashboard_intent_no_longer_downgrades_to_haiku(monkeypatch):
    routed_models, events = await _collect_claude_route(
        monkeypatch,
        intent="dashboard",
        model="claude-sonnet",
        use_tools=True,
        tool_group="all",
    )

    assert routed_models == ["claude-sonnet"]
    assert events[-1]["model"] == "claude-sonnet"


@pytest.mark.asyncio
async def test_casual_intent_still_downgrades_to_haiku_when_not_db_default(monkeypatch):
    routed_models, events = await _collect_claude_route(
        monkeypatch,
        intent="casual",
        model="claude-sonnet",
        use_tools=False,
        tool_group="",
    )

    assert routed_models == ["claude-haiku"]
    assert events[-1]["model"] == "claude-haiku"


async def _collect_db_default_claude_route(
    monkeypatch,
    *,
    intent: str,
    db_default_model: str,
    model_override: str | None = None,
):
    """DB 기본 모델(mixture/auto 진입)로 들어온 턴의 최종 라우팅을 수집한다."""
    routed_models: list[str] = []

    async def _fake_get_db_key(*_args, **_kwargs):
        return ""

    async def _fake_default_model():
        return db_default_model

    async def _fake_available_models():
        return {"claude-haiku", "claude-sonnet", "claude-opus"}

    async def _fake_registry_row(_model_id: str, provider=None):
        return None

    async def _fake_claude_slots(project: str = ""):
        return {}

    async def _fake_cli_stream(target_model, system_prompt, messages, tools=None, session_id=None, oauth_slot=None):
        routed_models.append(target_model)
        yield {"type": "done", "model": target_model, "cost": "0", "input_tokens": 1, "output_tokens": 1}

    monkeypatch.setattr(model_selector, "_get_db_key", _fake_get_db_key)
    monkeypatch.setattr(model_selector, "_get_default_llm_model_from_db", _fake_default_model)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _fake_available_models)
    monkeypatch.setattr(model_selector, "_get_registered_model_row", _fake_registry_row)
    monkeypatch.setattr(model_selector, "_get_claude_slot_records", _fake_claude_slots)
    monkeypatch.setattr(model_selector, "_stream_cli_relay", _fake_cli_stream)

    events = [
        event
        async for event in model_selector.call_stream(
            IntentResult(intent=intent, model="auto-default-llm", use_tools=False, tool_group=""),
            "system prompt",
            [{"role": "user", "content": "라우팅 확인"}],
            model_override=model_override,
        )
    ]

    return routed_models, events


@pytest.mark.asyncio
async def test_db_default_claude_still_applies_intent_policy(monkeypatch):
    """DB 기본값으로 정해진 Claude 모델에도 인텐트 정책이 적용돼야 한다.

    2026-09-19 실측: 게이트가 `not _explicit_model_requested and not _db_default_applied`
    였던 동안, mixture(자동) 진입 턴이 전부 정책을 건너뛰고 DB 기본 모델로 실행됐다
    (2일 전수 status_check 219턴·casual 133턴). 명시 지정만 정책을 이겨야 한다.
    """
    routed_models, events = await _collect_db_default_claude_route(
        monkeypatch,
        intent="casual",
        db_default_model="claude-opus",
    )

    assert routed_models == ["claude-haiku"]
    assert events[-1]["model"] == "claude-haiku"


@pytest.mark.asyncio
async def test_explicit_override_still_skips_intent_policy(monkeypatch):
    """사용자가 모델을 직접 고른 턴은 인텐트 정책이 덮지 않는다 (CEO 명시 선택 우선)."""
    routed_models, events = await _collect_db_default_claude_route(
        monkeypatch,
        intent="casual",
        db_default_model="claude-opus",
        model_override="claude-opus",
    )

    assert routed_models == ["claude-opus"]
    assert events[-1]["model"] == "claude-opus"


def test_route_metadata_accepts_json_string():
    metadata = model_selector._route_metadata(
        {
            "metadata": json.dumps(
                {
                    "execution_backend": "openai_compatible_direct",
                    "execution_model_id": "qwen3.6-plus",
                    "execution_base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
                }
            )
        }
    )

    assert metadata["execution_backend"] == "openai_compatible_direct"
    assert metadata["execution_model_id"] == "qwen3.6-plus"


def test_route_metadata_accepts_pc_ollama_backend():
    metadata = model_selector._route_metadata(
        {
            "metadata": {
                "execution_backend": "pc_ollama",
                "execution_model_id": "gemma4:e4b",
            }
        }
    )

    assert metadata["execution_backend"] == "pc_ollama"
    assert metadata["execution_model_id"] == "gemma4:e4b"


@pytest.mark.asyncio
async def test_call_stream_routes_pc_ollama_backend(monkeypatch):
    calls: list[tuple[str, str]] = []

    async def _fake_get_db_key(*_args, **_kwargs):
        return ""

    async def _fake_available_models():
        return {"gemma4:e4b"}

    async def _fake_registry_row(model_id: str, provider=None):
        assert model_id == "gemma4:e4b"
        return {
            "provider": "pc_ollama",
            "model_id": model_id,
            "metadata": {
                "execution_backend": "pc_ollama",
                "execution_model_id": "gemma4:e4b",
                "timeout_seconds": 120,
            },
        }

    async def _fake_pc_ollama_stream(display_model, metadata, system_prompt, messages, tools=None, session_id=None):
        calls.append((display_model, metadata.get("execution_model_id")))
        assert system_prompt
        assert messages[-1]["role"] == "user"
        assert session_id == "session-pc"
        yield {"type": "delta", "content": "ok"}
        yield {"type": "done", "model": display_model, "cost": "$0", "input_tokens": 1, "output_tokens": 1}

    async def _unexpected_stream(*_args, **_kwargs):
        raise AssertionError("non-PC route should not run")
        yield

    monkeypatch.setattr(model_selector, "_get_db_key", _fake_get_db_key)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _fake_available_models)
    monkeypatch.setattr(model_selector, "_get_registered_model_row", _fake_registry_row)
    monkeypatch.setattr(model_selector, "_stream_pc_ollama_provider", _fake_pc_ollama_stream)
    monkeypatch.setattr(model_selector, "_stream_litellm_openai", _unexpected_stream)
    monkeypatch.setattr(model_selector, "_stream_litellm", _unexpected_stream)

    events = [
        event
        async for event in model_selector.call_stream(
            IntentResult(intent="casual", model="gemma4:e4b", use_tools=False, tool_group=""),
            "system prompt",
            [{"role": "user", "content": "로컬 모델 테스트"}],
            model_override="gemma4:e4b",
            session_id="session-pc",
        )
    ]

    assert calls == [("gemma4:e4b", "gemma4:e4b")]
    assert events[-1]["type"] == "done"
    assert events[-1]["model"] == "gemma4:e4b"


@pytest.mark.asyncio
async def test_resolve_registered_model_alias_uses_registry_metadata(monkeypatch):
    async def _fake_registered_models(active_only=False):
        assert active_only is False
        return [
            {
                "provider": "anthropic",
                "model_id": "claude-sonnet",
                "metadata": {
                    "accepted_aliases": [
                        "claude-sonnet-4-6",
                        "claude-3-5-sonnet-20241022",
                    ]
                },
            }
        ]

    monkeypatch.setattr(model_selector, "_list_registered_models", _fake_registered_models)

    resolved_model, resolved_row = await model_selector._resolve_registered_model_alias("claude-sonnet-4-6")

    assert resolved_model == "claude-sonnet-4-6"
    assert resolved_row is None  # The current Sonnet template must not capture an explicit older version.


@pytest.mark.asyncio
async def test_resolve_registered_model_alias_uses_execution_model_id(monkeypatch):
    async def _fake_registered_models(active_only=False):
        assert active_only is False
        return [
            {
                "provider": "anthropic",
                "model_id": "claude-sonnet",
                "execution_model_id": "claude-sonnet-4-6",
                "metadata": {
                    "execution_backend": "claude_cli_relay",
                    "execution_model_id": "claude-sonnet-4-6",
                },
            }
        ]

    monkeypatch.setattr(model_selector, "_list_registered_models", _fake_registered_models)

    resolved_model, resolved_row = await model_selector._resolve_registered_model_alias("claude-sonnet-4-6")

    assert resolved_model == "claude-sonnet-4-6"
    assert resolved_row is None  # Stale execution metadata cannot remap an explicit version.


@pytest.mark.asyncio
async def test_registered_model_lookup_prefers_exact_model_id_before_alias(monkeypatch):
    async def _fake_registered_models(active_only=False):
        assert active_only is False
        return [
            {
                "provider": "deepseek",
                "model_id": "deepseek-reasoner",
                "execution_model_id": "deepseek-reasoner",
                "metadata": {
                    "canonical_model": "deepseek-v4-pro",
                    "execution_model_id": "deepseek-reasoner",
                },
            },
            {
                "provider": "deepseek",
                "model_id": "deepseek-v4-pro",
                "execution_model_id": "deepseek-v4-pro",
                "metadata": {"execution_model_id": "deepseek-v4-pro"},
            },
        ]

    monkeypatch.setattr(model_selector, "_list_registered_models", _fake_registered_models)

    row = await model_selector._get_registered_model_row("deepseek-v4-pro", provider="deepseek")

    assert row["model_id"] == "deepseek-v4-pro"


@pytest.mark.asyncio
async def test_registry_fallback_prefers_same_provider_and_family(monkeypatch):
    rows = [
        {
            "provider": "anthropic",
            "model_id": "claude-opus",
            "family": "claude",
            "category": "coding",
            "supports_tools": True,
            "supports_thinking": False,
            "supports_vision": False,
            "supports_coding": True,
            "input_cost": 5,
            "output_cost": 25,
            "is_active": False,
            "metadata": {},
        },
        {
            "provider": "anthropic",
            "model_id": "claude-sonnet",
            "family": "claude",
            "category": "coding",
            "supports_tools": True,
            "supports_thinking": False,
            "supports_vision": False,
            "supports_coding": True,
            "input_cost": 3,
            "output_cost": 15,
            "is_active": True,
            "metadata": {},
        },
        {
            "provider": "openai",
            "model_id": "gpt-5.4",
            "family": "gpt",
            "category": "coding",
            "supports_tools": True,
            "supports_thinking": False,
            "supports_vision": False,
            "supports_coding": True,
            "input_cost": 2.5,
            "output_cost": 15,
            "is_active": True,
            "metadata": {},
        },
    ]

    async def _fake_registered_models(active_only=False):
        return [row for row in rows if not active_only or row["is_active"]]

    monkeypatch.setattr(model_selector, "_list_registered_models", _fake_registered_models)

    fallback = await model_selector._fallback_for_unavailable_model(
        "claude-opus",
        {"claude-sonnet", "gpt-5.4"},
        requested_row=rows[0],
    )

    assert fallback == "claude-sonnet"


@pytest.mark.asyncio
async def test_call_stream_routes_registry_codex_backend_without_static_allowlist(monkeypatch):
    captured = {}

    async def _fake_get_db_key(*_args, **_kwargs):
        return ""

    async def _fake_available_models():
        return {"gpt-5.5-preview"}

    async def _fake_registered_models(active_only=False):
        return [
            {
                "provider": "codex",
                "model_id": "gpt-5.5-preview",
                "execution_model_id": "gpt-5.5-preview",
                "is_active": True,
                "metadata": {
                    "execution_backend": "codex_cli",
                    "execution_model_id": "gpt-5.5-preview",
                },
            }
        ]

    async def _fake_codex_stream(model, system_prompt, messages, tools=None, session_id=None):
        captured["model"] = model
        captured["system_prompt"] = system_prompt
        captured["session_id"] = session_id
        # 내용 없이 done 만 내면 call_stream 이 codex_empty_response 로 승격해
        # 폴백을 태운다(주간 한도 소진 때 나타나는 증상). 여기서 보려는 것은
        # 라우팅이므로 정상 응답과 같게 delta 를 한 번 낸다.
        yield {"type": "delta", "content": "ok"}
        yield {"type": "done", "model": model, "cost": "0", "input_tokens": 1, "output_tokens": 1}

    monkeypatch.setattr(model_selector, "_get_db_key", _fake_get_db_key)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _fake_available_models)
    monkeypatch.setattr(model_selector, "_list_registered_models", _fake_registered_models)
    monkeypatch.setattr(model_selector, "_stream_codex_relay", _fake_codex_stream)

    events = [
        event
        async for event in model_selector.call_stream(
            IntentResult(intent="code_modify", model="gpt-5.5-preview", use_tools=True, tool_group="all"),
            "system prompt",
            [{"role": "user", "content": "codex registry routing"}],
            model_override="gpt-5.5-preview",
            session_id="session-codex-registry",
        )
    ]

    assert captured["model"] == "gpt-5.5-preview"
    assert captured["session_id"] == "session-codex-registry"
    assert events[-1]["type"] == "done"
    assert events[-1]["model"] == "gpt-5.5-preview"


@pytest.mark.asyncio
async def test_call_stream_falls_back_immediately_when_gpt_56_relay_is_busy(monkeypatch):
    calls = []

    async def _fake_get_db_key(*_args, **_kwargs):
        return ""

    async def _fake_available_models():
        return {"gpt-5.6-sol", "claude-fable-5-1", "claude-opus"}

    async def _fake_registered_models(active_only=False):
        return [
            {
                "provider": "codex",
                "model_id": "gpt-5.6-sol",
                "execution_model_id": "gpt-5.6-sol",
                "is_active": True,
                "metadata": {
                    "execution_backend": "codex_cli",
                    "execution_model_id": "gpt-5.6-sol",
                },
            }
        ]

    async def _fake_codex_stream(model, system_prompt, messages, tools=None, session_id=None):
        calls.append(("codex", model))
        yield {"type": "error", "content": "codex_relay_busy: relay_semaphore_timeout"}

    async def _fake_cli_stream(model, system_prompt, messages, tools=None, session_id=None, oauth_slot=None):
        calls.append(("claude", model))
        yield {
            "type": "done",
            "model": model,
            "cost": "0",
            "input_tokens": 1,
            "output_tokens": 1,
        }

    monkeypatch.setattr(model_selector, "_get_db_key", _fake_get_db_key)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _fake_available_models)
    monkeypatch.setattr(model_selector, "_list_registered_models", _fake_registered_models)
    monkeypatch.setattr(model_selector, "_stream_codex_relay", _fake_codex_stream)
    # Gemini/DeepSeek 금지는 LiteLLM 경로에 적용하며 AGY CLI는 별도다.
    monkeypatch.setattr(model_selector, "_stream_antigravity_relay", lambda *a, **k: _agy_failure())
    monkeypatch.setattr(model_selector, "_stream_cli_relay", _fake_cli_stream)

    events = [
        event
        async for event in model_selector.call_stream(
            IntentResult(intent="code_modify", model="gpt-5.6-sol", use_tools=True, tool_group="all"),
            "system prompt",
            [{"role": "user", "content": "relay busy fallback"}],
            model_override="gpt-5.6-sol",
            session_id="session-codex-busy",
        )
    ]

    assert calls == [("codex", "gpt-5.6-sol"), ("claude", "claude-fable-5-1")]
    assert any("claude-fable-5-1" in event.get("content", "") for event in events)
    assert events[-1]["type"] == "done"
    assert events[-1]["model"] == "claude-fable-5-1"


@pytest.mark.asyncio
async def test_call_stream_stops_before_gemini_deepseek_when_gpt_56_and_claude_fail(monkeypatch):
    calls = []

    async def _fake_get_db_key(*_args, **_kwargs):
        return ""

    async def _fake_available_models():
        return {
            "gpt-5.6-sol",
            "claude-fable-5-1",
            "claude-opus",
            "gemini-3.1-pro-preview",
            "deepseek-v4-flash",
        }

    async def _fake_registered_models(active_only=False):
        return [
            {
                "provider": "codex",
                "model_id": "gpt-5.6-sol",
                "execution_model_id": "gpt-5.6-sol",
                "is_active": True,
                "metadata": {
                    "execution_backend": "codex_cli",
                    "execution_model_id": "gpt-5.6-sol",
                },
            }
        ]

    async def _fake_codex_stream(model, system_prompt, messages, tools=None, session_id=None):
        calls.append(("codex", model))
        yield {"type": "error", "content": "codex_relay_busy: relay_semaphore_timeout"}

    async def _fake_cli_stream(model, system_prompt, messages, tools=None, session_id=None, oauth_slot=None):
        calls.append(("claude", model))
        yield {"type": "error", "content": "no OAuth token available"}

    async def _fake_litellm_stream(model, system_prompt, messages, tools=None, session_id=None):
        calls.append(("litellm", model))
        yield {"type": "delta", "content": "fallback ok"}
        yield {
            "type": "done",
            "model": model,
            "cost": "0",
            "input_tokens": 1,
            "output_tokens": 1,
        }

    monkeypatch.setattr(model_selector, "_get_db_key", _fake_get_db_key)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _fake_available_models)
    monkeypatch.setattr(model_selector, "_list_registered_models", _fake_registered_models)
    monkeypatch.setattr(model_selector, "_stream_codex_relay", _fake_codex_stream)
    # Gemini/DeepSeek 금지는 LiteLLM 경로에 적용하며 AGY CLI는 별도다.
    monkeypatch.setattr(model_selector, "_stream_antigravity_relay", lambda *a, **k: _agy_failure())
    monkeypatch.setattr(model_selector, "_stream_cli_relay", _fake_cli_stream)
    monkeypatch.setattr(model_selector, "_stream_litellm", _fake_litellm_stream)

    events = [
        event
        async for event in model_selector.call_stream(
            IntentResult(intent="code_modify", model="gpt-5.6-sol", use_tools=True, tool_group="all"),
            "system prompt",
            [{"role": "user", "content": "all-provider fallback"}],
            model_override="gpt-5.6-sol",
            session_id="session-codex-all-fallbacks",
        )
    ]

    assert calls == [
        ("codex", "gpt-5.6-sol"),
        ("claude", "claude-fable-5-1"),
        ("claude", "claude-opus"),
    ]
    assert ("litellm", "gemini-3.1-pro-preview") not in calls
    assert ("litellm", "deepseek-v4-flash") not in calls
    assert events[-1]["type"] == "error"


@pytest.mark.asyncio
async def test_call_stream_routes_registry_claude_backend_without_static_allowlist(monkeypatch):
    captured = {}

    async def _fake_get_db_key(*_args, **_kwargs):
        return ""

    async def _fake_available_models():
        return {"claude-sonnet-next"}

    async def _fake_registered_models(active_only=False):
        return [
            {
                "provider": "anthropic",
                "model_id": "claude-sonnet-next",
                "execution_model_id": "claude-sonnet-next",
                "is_active": True,
                "metadata": {
                    "execution_backend": "claude_cli_relay",
                    "execution_model_id": "claude-sonnet-next",
                },
            }
        ]

    async def _fake_claude_slots(project: str = ""):
        return {}

    async def _fake_cli_stream(target_model, system_prompt, messages, tools=None, session_id=None, oauth_slot=None):
        captured["model"] = target_model
        captured["session_id"] = session_id
        yield {"type": "done", "model": target_model, "cost": "0", "input_tokens": 1, "output_tokens": 1}

    monkeypatch.setattr(model_selector, "_get_db_key", _fake_get_db_key)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _fake_available_models)
    monkeypatch.setattr(model_selector, "_list_registered_models", _fake_registered_models)
    monkeypatch.setattr(model_selector, "_get_claude_slot_records", _fake_claude_slots)
    monkeypatch.setattr(model_selector, "_stream_cli_relay", _fake_cli_stream)

    events = [
        event
        async for event in model_selector.call_stream(
            IntentResult(intent="code_modify", model="claude-sonnet-next", use_tools=True, tool_group="all"),
            "system prompt",
            [{"role": "user", "content": "claude registry routing"}],
            model_override="claude-sonnet-next",
            session_id="session-claude-registry",
        )
    ]

    assert captured["model"] == "claude-sonnet-next"
    assert captured["session_id"] == "session-claude-registry"
    assert events[-1]["type"] == "done"
    assert events[-1]["model"] == "claude-sonnet-next"


def test_is_codex_retryable_error_distinguishes_transient_and_auth_errors():
    assert model_selector._is_codex_retryable_error("Codex Relay timeout (300s)")
    assert model_selector._is_codex_retryable_error("Codex Relay not healthy: 503")
    assert model_selector._is_codex_retryable_error("Codex Relay 429: rate limit, please retry later")
    assert not model_selector._is_codex_retryable_error("Codex Relay 401: unauthorized")
    assert not model_selector._is_codex_retryable_error("relay_mcp_preflight_failed: preflight_failed")
    assert not model_selector._is_codex_retryable_error("missing_binary: codex command not found")
    assert not model_selector._is_codex_retryable_error("codex_relay_busy: relay_semaphore_timeout")
    assert not model_selector._is_codex_retryable_error("You've hit your limit · resets 3am")
    assert not model_selector._is_codex_retryable_error("You exceeded your current quota, please check your plan and billing details.")


def test_relay_retry_policy_defaults_to_three_seconds_thirty_retries():
    assert len(model_selector._CODEX_RETRY_DELAYS) == 30
    assert set(model_selector._CODEX_RETRY_DELAYS) == {3.0}
    assert len(model_selector._CLI_RETRY_DELAYS) == 30
    assert set(model_selector._CLI_RETRY_DELAYS) == {3.0}


def test_parse_quota_reset_seconds_handles_codex_cli_fixed_kst_time():
    seconds = model_selector._parse_quota_reset_seconds("You've hit your limit · resets 3am (Asia/Seoul)")

    kst = timezone(timedelta(hours=9))
    now_kst = datetime.now(kst)
    expected_target = now_kst.replace(hour=3, minute=0, second=0, microsecond=0)
    if expected_target <= now_kst:
        expected_target += timedelta(days=1)
    expected_seconds = max(int((expected_target - now_kst).total_seconds()), 60)

    assert abs(seconds - expected_seconds) <= 2


@pytest.mark.asyncio
async def test_stream_codex_relay_retries_same_model_before_returning_done(monkeypatch):
    attempts = []

    async def _fake_stream_once(model, system_prompt, messages, tools=None, session_id=None):
        attempts.append(messages)
        if len(attempts) == 1:
            yield {"type": "delta", "content": "초안 일부"}
            yield {"type": "error", "content": "Codex Relay timeout (300s)"}
            return
        yield {"type": "delta", "content": " 이어서 마무리"}
        yield {"type": "done", "model": "GPT-5.4 (Codex CLI)", "cost": "0", "input_tokens": 1, "output_tokens": 1}

    monkeypatch.setattr(model_selector, "_stream_codex_relay_once", _fake_stream_once)
    monkeypatch.setattr(model_selector, "_CODEX_RETRY_DELAYS", (0.0,))

    events = [
        event
        async for event in model_selector._stream_codex_relay(
            "gpt-5.4",
            "system prompt",
            [{"role": "user", "content": "계속 진행해"}],
            session_id="session-1",
        )
    ]

    assert events[0]["type"] == "model_info"
    retry_events = [event for event in events if event.get("type") == "retry_progress"]
    assert retry_events
    assert retry_events[0]["attempt"] == 1
    assert retry_events[0]["max_attempts"] == 1
    assert events[-1]["type"] == "done"
    assert len(attempts) == 2
    assert attempts[1][-1]["role"] == "user"
    assert "직전 Codex 응답이 연결 문제로 중단되었습니다" in attempts[1][-1]["content"]


@pytest.mark.asyncio
async def test_stream_cli_relay_retries_same_model_before_returning_done(monkeypatch):
    attempts = []

    async def _fake_stream_once(model, system_prompt, messages, tools=None, session_id=None, oauth_slot=None):
        attempts.append(messages)
        if len(attempts) == 1:
            yield {"type": "delta", "content": "Claude 초안 일부"}
            yield {"type": "error", "content": "CLI Relay timeout (600s)"}
            return
        yield {"type": "delta", "content": " 이어서 마무리"}
        yield {"type": "done", "model": "claude-sonnet", "cost": "0", "input_tokens": 1, "output_tokens": 1}

    monkeypatch.setattr(model_selector, "_stream_cli_relay_once", _fake_stream_once)
    monkeypatch.setattr(model_selector, "_CLI_RETRY_DELAYS", (0.0,))

    events = [
        event
        async for event in model_selector._stream_cli_relay(
            "claude-sonnet",
            "system prompt",
            [{"role": "user", "content": "계속 진행해"}],
            session_id="session-1",
        )
    ]

    retry_events = [event for event in events if event.get("type") == "retry_progress"]
    assert retry_events
    assert retry_events[0]["attempt"] == 1
    assert retry_events[0]["max_attempts"] == 1
    assert events[-1]["type"] == "done"
    assert len(attempts) == 2
    assert attempts[1][-1]["role"] == "user"
    assert "직전 Claude CLI 응답이 연결 문제로 중단되었습니다" in attempts[1][-1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("visible_event", "fresh_succeeds"),
    [(None, True), (None, False), ("delta", False), ("tool_use", False), ("tool_result", False)],
)
async def test_claude_stale_resume_keeps_slot_and_model_or_stops(monkeypatch, visible_event, fresh_succeeds):
    from app.services import oauth_usage_tracker, slot_projects
    from scripts.claude_model_contract import CONTRACT_VERSION, session_key

    ms = model_selector
    model = "claude-opus-5-5"
    session = "stale-session"
    stale_key = session_key(session, "4", model)
    other_key = session_key(session, "1", model)
    sessions = {stale_key: "stale-cli", other_key: "slot1-cli"}
    requests = []
    first_events = [
        {"type": "system", "subtype": "init", "session_id": "stale-cli"},
        {"type": "rate_limit_event", "rate_limit_info": {}},
    ]
    if visible_event == "delta":
        first_events.append({"type": "assistant", "message": {"content": [{"type": "text", "text": "partial"}]}})
    elif visible_event == "tool_use":
        first_events.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "1"}]}})
    elif visible_event == "tool_result":
        first_events.append({"type": "tool_result", "content": "already executed"})
    stale = {"type": "result", "is_error": True, "result": "No conversation found with session ID"}
    if not visible_event:
        stale.update(error_type="stale_resume", oauth_slot="4")
    first_events.append(stale)

    def handle(request):
        if request.url.path.endswith("/health"):
            return httpx.Response(200, json={
                "claude_model_contract": {"version": CONTRACT_VERSION},
                "fresh_session_supported": True,
            })
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            events = first_events
        else:
            assert len(requests) == 2
            assert stale_key not in sessions
            events = (
                [
                    {"type": "assistant", "message": {"content": [{"type": "text", "text": "recovered"}]}},
                    {"type": "result", "session_id": "fresh-cli"},
                ] if fresh_succeeds
                else [{"type": "error", "content": "CLI Relay timeout (600s)"}]
            )
        return httpx.Response(200, text="\n".join(json.dumps(event) for event in events))

    client_class = httpx.AsyncClient
    monkeypatch.setattr(ms.httpx, "AsyncClient", lambda **kw: client_class(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(ms, "_cli_session_map", sessions)
    monkeypatch.setattr(ms, "_CLAUDE_CLI_ENABLED", True)
    monkeypatch.setattr(ms, "_byok_owner_context", AsyncMock(return_value={"exempt": True}))
    monkeypatch.setattr(ms, "_get_db_key", AsyncMock(return_value=""))
    monkeypatch.setattr(ms, "_resolve_registered_model_alias", AsyncMock(return_value=(model, {
        "provider": "anthropic", "is_active": True, "is_executable": True,
        "metadata": {"execution_backend": "claude_cli_relay"},
    })))
    monkeypatch.setattr(ms, "resolve_executable_claude_model", AsyncMock(return_value=model))
    monkeypatch.setattr(ms, "get_available_model_ids", AsyncMock(return_value={model}))
    monkeypatch.setattr(ms, "_record_ceiling_shadow", AsyncMock())
    monkeypatch.setattr(ms, "_session_project_key", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(ms, "_get_claude_slot_records", AsyncMock(return_value={
        "4": {"priority": 1}, "1": {"priority": 2},
    }))
    monkeypatch.setattr(ms, "_is_slot_available", lambda slot: True)
    monkeypatch.setattr(slot_projects, "order_slots_for_project", AsyncMock(return_value=["4", "1"]))
    monkeypatch.setattr(oauth_usage_tracker, "get_exhausted_slots", AsyncMock(return_value={"1": "weekly"}))
    monkeypatch.setattr(oauth_usage_tracker, "record_slot_rate_limit", AsyncMock())
    monkeypatch.setattr(ms, "_log_oauth_usage", lambda **kw: None)
    sdk = AsyncMock(side_effect=AssertionError("Agent SDK must not run for stale resume"))
    monkeypatch.setattr(ms, "_iter_agent_sdk_fallback", sdk)

    result = [
        event async for event in ms.call_stream(
            IntentResult(intent="cto_strategy", model=model, use_tools=True, tool_group="all"),
            "system", [{"role": "user", "content": "Earlier"}, {"role": "user", "content": "Continue"}],
            model_override=model, session_id=session,
        )
    ]

    sdk.assert_not_called()
    assert any(event["type"] == "model_info" for event in result)
    assert any(event["type"] == "heartbeat" for event in result)
    assert sessions[other_key] == "slot1-cli"
    assert len(requests) == (1 if visible_event else 2)
    assert all((req["session_id"], req["oauth_slot"], req["model"]) == (session, "4", model) for req in requests)
    assert "fresh_session" not in requests[0]
    assert "AADS 대화 연속성 컨텍스트" in requests[0]["messages_text"]
    if not visible_event:
        assert requests[1]["fresh_session"] is True
        assert "AADS 대화 연속성 컨텍스트" not in requests[1]["messages_text"]
        assert "Earlier" in requests[1]["messages_text"]
    if fresh_succeeds:
        assert [event["content"] for event in result if event["type"] == "delta"] == ["recovered"]
        assert result[-1]["type"] == "done"
        assert sessions[stale_key] == "fresh-cli"
    else:
        assert result[-1]["type"] == "error"
        assert result[-1]["terminal"] is True
        assert result[-1]["error_type"] == ("stale_resume" if visible_event else "stale_resume_recovery_failed")
        assert stale_key not in sessions
    if visible_event:
        assert sum(event["type"] == visible_event for event in result) == 1


@pytest.mark.asyncio
async def test_stale_resume_fresh_weekly_limit_falls_back_samegrade(monkeypatch):
    from app.services import oauth_usage_tracker, slot_projects

    ms = model_selector
    model = "claude-opus-5-5"
    weekly_limit = "You've hit your weekly limit · resets Dec 24, 12am (Asia/Seoul)"
    attempts = []
    fallback_calls = []

    async def relay_once(target, system, messages, **kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            yield {"type": "model_info", "model": model}
            yield {"type": "error", "content": "No conversation found with session ID", "error_type": "stale_resume", "oauth_slot": "4"}
        else:
            yield {"type": "error", "content": weekly_limit}

    async def sdk_failure(*args, **kwargs):
        yield {"type": "error", "content": "SDK unavailable"}

    async def samegrade(target, system, messages, **kwargs):
        fallback_calls.append(target)
        yield {"type": "delta", "content": "fallback response"}
        yield {"type": "done", "model": target}

    original_map = ms._mr.live_map_list
    monkeypatch.setattr(ms._mr, "live_map_list", lambda key: {model: ["test-external"]} if key == "claude_samegrade_fallback" else ({} if key == "claude_slot_downgrade_chain" else original_map(key)))
    monkeypatch.setattr(ms, "_stream_cli_relay_once", relay_once)
    monkeypatch.setattr(ms, "_iter_agent_sdk_fallback", sdk_failure)
    monkeypatch.setattr(ms, "_stream_litellm", samegrade)
    monkeypatch.setattr(ms, "_byok_owner_context", AsyncMock(return_value={"exempt": True}))
    monkeypatch.setattr(ms, "_get_db_key", AsyncMock(return_value=""))
    monkeypatch.setattr(ms, "_resolve_registered_model_alias", AsyncMock(return_value=(model, {
        "provider": "anthropic", "is_active": True, "is_executable": True,
        "metadata": {"execution_backend": "claude_cli_relay"},
    })))
    monkeypatch.setattr(ms, "_resolve_governed_intent_model", AsyncMock(return_value=(None, "")))
    monkeypatch.setattr(ms, "get_available_model_ids", AsyncMock(return_value={model}))
    monkeypatch.setattr(ms, "_session_project_key", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(ms, "_get_claude_slot_records", AsyncMock(return_value={"4": {"priority": 1, "key_name": "slot4"}}))
    monkeypatch.setattr(ms, "_is_slot_available", lambda slot: True)
    monkeypatch.setattr(ms, "_CLAUDE_CLI_ENABLED", True)
    monkeypatch.setattr(slot_projects, "order_slots_for_project", AsyncMock(return_value=["4"]))
    monkeypatch.setattr(oauth_usage_tracker, "get_exhausted_slots", AsyncMock(return_value={}))
    cooldown = Mock()
    monkeypatch.setattr(ms, "_mark_slot_cooldown", cooldown)
    rate_limit = AsyncMock()
    monkeypatch.setattr(ms, "_mark_key_rate_limited", rate_limit)
    monkeypatch.setattr(ms, "_relay_clear_aads_session_for_oauth_fallback", AsyncMock())
    monkeypatch.setattr(ms, "_alert_no_slots_left", AsyncMock())

    events = [event async for event in ms.call_stream(
        IntentResult(intent="cto_strategy", model=model, use_tools=False, tool_group=""),
        "system", [{"role": "user", "content": "Continue"}], session_id="stale-session",
    )]

    assert len(attempts) == 2
    assert attempts[1]["fresh_session_model"] == model
    cooldown.assert_called_once()
    assert cooldown.call_args.args == ("4",)
    rate_limit.assert_awaited_once()
    assert rate_limit.await_args.args == ("slot4",)
    assert rate_limit.await_args.kwargs["seconds"] == cooldown.call_args.kwargs["duration_override"]
    assert fallback_calls == ["test-external"]
    assert any(event.get("content") == "fallback response" for event in events)
    assert events[-1]["type"] == "done"
    assert not any(event.get("terminal") for event in events)


@pytest.mark.asyncio
async def test_stale_resume_fresh_limit_after_output_stays_terminal(monkeypatch):
    ms = model_selector
    attempts = []

    async def relay_once(model, system, messages, **kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            yield {"type": "model_info", "model": model}
            yield {"type": "error", "content": "No conversation found with session ID", "error_type": "stale_resume", "oauth_slot": "4"}
        else:
            yield {"type": "delta", "content": "partial"}
            yield {"type": "error", "content": "You've hit your weekly limit"}

    monkeypatch.setattr(ms, "_stream_cli_relay_once", relay_once)
    monkeypatch.setattr(ms, "_byok_owner_context", AsyncMock(return_value={"exempt": True}))
    events = [event async for event in ms._stream_cli_relay(
        "claude-opus-5-5", "system", [{"role": "user", "content": "Continue"}],
        session_id="stale-session", oauth_slot="4",
    )]

    assert len(attempts) == 2
    assert [event["content"] for event in events if event["type"] == "delta"] == ["partial"]
    assert events[-1]["error_type"] == "stale_resume_recovery_failed"
    assert events[-1]["terminal"] is True


async def _agy_failure():
    yield {"type": "error", "content": "AGY unavailable"}


@pytest.mark.asyncio
@pytest.mark.parametrize("include_result", [True, False])
async def test_codex_relay_preserves_partial_on_missing_turn_completed(monkeypatch, include_result):
    partial = "여기까지 생성된 본문"
    wire_events = [{"type": "assistant", "subtype": "text", "text": partial}]
    if include_result:
        wire_events.append({"type": "result", "result": partial, "turn_completed": False})

    def relay_response(request):
        if request.url.path == "/health":
            return httpx.Response(200)
        return httpx.Response(200, text="\n".join(json.dumps(event) for event in wire_events))

    real_client = httpx.AsyncClient
    monkeypatch.setattr(model_selector, "_CLAUDE_RELAY_URL", "http://relay")
    monkeypatch.setattr(model_selector, "_load_relay_shared_secret", lambda: "")
    monkeypatch.setattr(model_selector, "_resolve_codex_project", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(model_selector, "_codex_account_order_for_project", AsyncMock(return_value=None))
    monkeypatch.setattr(model_selector, "_byok_owner_context", AsyncMock(return_value={"exempt": True}))
    monkeypatch.setattr(
        model_selector.httpx, "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(relay_response), **kwargs),
    )

    events = [event async for event in model_selector._stream_codex_relay(
        "gpt-6.2-sol", "", [{"role": "user", "content": "요청"}],
    )]

    assert [event["type"] for event in events] == ["model_info", "delta", "error"]
    assert events[1]["content"] == partial
    assert events[-1]["reason"] == "incomplete_stream"
    assert events[-1]["terminal"] is True
