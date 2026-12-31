"""Offline contract checks for the managed key adapter."""

import asyncio
import json
import traceback
from dataclasses import replace
from decimal import Decimal
from types import MappingProxyType
from unittest.mock import AsyncMock

import httpx
import pytest

from app.services.managed_key_adapter import (
    MANAGED_KEY_PROVIDER_ENDPOINTS,
    OUTPUT_LIMIT_VERIFIED_PROVIDERS,
    KeyUseTicket,
    ManagedKeyAdapter,
    ManagedKeyCallError,
    ManagedKeyDenialError,
    ModelPricing,
    OpenedKeySecret,
    SettlementReceipt,
    _cost,
    estimate_reserved_cost_usd,
    to_session_error,
)

SECRET = "sk-...synthetic-only"
USAGE = {"prompt_tokens": 10, "completion_tokens": 2}
PRICING = ModelPricing(Decimal("0.4"), Decimal(4))
TICKET = KeyUseTicket("openai", Decimal("1.00000001"), Decimal(3))
ACTUAL = Decimal("0.000016000001")
ENDPOINTS = {
    "openai": "https://api.openai.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "qwen": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
    "kimi": "https://api.moonshot.ai/v1",
    "minimax": "https://api.minimax.chat/v1",
    "mistral": "https://api.mistral.ai/v1",
}
UNVERIFIED = ["groq", "openrouter", "kimi", "minimax", "mistral"]


def sse(*events, done=True):
    data = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return httpx.Response(200, content=data + ("data: [DONE]\n\n" if done else ""))


def chunk(text):
    return {"choices": [{"delta": {"content": text}}]}


def receipt(ticket, actual_cost_usd, reason):
    basis = "reserved" if actual_cost_usd is None else "actual"
    return SettlementReceipt(basis, reason, actual_cost_usd)


class Call:
    def __init__(self):
        self.authorizer = AsyncMock()
        self.authorizer.authorize_key_use.return_value = TICKET
        self.authorizer.open_key_for_call.return_value = OpenedKeySecret(SECRET)
        self.authorizer.settle_key_use.side_effect = receipt
        self.http = AsyncMock(return_value=sse({"usage": USAGE}))
        self.transport = httpx.MockTransport(self.http)
        self.text = []
        self.options = {"enabled": True, "transport": self.transport}

    async def run(self, **overrides):
        async def on_text(text):
            self.text.append(text)

        args = {
            "context": "session",
            "alias": "key",
            "model": "any-model",
            "provider": "openai",
            "purpose": "chat",
            "request_id": "request",
            "pricing": PRICING,
            "messages": [{"role": "user", "content": "안녕"}],
            "max_output_tokens": 1,
            "on_text": on_text,
        }
        return await ManagedKeyAdapter(self.authorizer, **self.options).stream(**(args | overrides))

    def assert_blocked(self):
        self.authorizer.authorize_key_use.assert_not_awaited()
        self.authorizer.open_key_for_call.assert_not_awaited()
        self.http.assert_not_awaited()

    def assert_released(self, ticket=TICKET):
        self.authorizer.release_key_use.assert_awaited_once_with(
            ticket, "pre_send_connection_error"
        )
        self.authorizer.settle_key_use.assert_not_awaited()

    def assert_settled(self, actual, reason):
        self.authorizer.settle_key_use.assert_awaited_once_with(TICKET, actual, reason)
        self.authorizer.release_key_use.assert_not_awaited()


@pytest.fixture
def call():
    return Call()


def assert_safe(error, code):
    assert error.code == str(error) == code
    assert to_session_error(error) == {"code": "key_unavailable"}
    for private in (SECRET, "private diagnostic", "private body"):
        assert private not in repr(error)
        assert private not in "".join(traceback.format_exception(error))


def test_provider_constants():
    assert isinstance(MANAGED_KEY_PROVIDER_ENDPOINTS, MappingProxyType)
    assert MANAGED_KEY_PROVIDER_ENDPOINTS == ENDPOINTS
    assert OUTPUT_LIMIT_VERIFIED_PROVIDERS == frozenset({"openai", "qwen"})
    for name, address in MANAGED_KEY_PROVIDER_ENDPOINTS.items():
        assert not any(
            word in name + address for word in ("fake", "mock", "test", "stub", "localhost")
        )


@pytest.mark.parametrize("timeout", [0, -1, 600.01, float("nan"), float("inf"), -float("inf")])
def test_invalid_timeout(timeout):
    with pytest.raises(ValueError, match="^invalid_total_timeout$"):
        ManagedKeyAdapter(AsyncMock(), total_timeout_seconds=timeout)


async def test_disabled_by_default_even_with_environment(call, monkeypatch):
    monkeypatch.setenv("AADS_MANAGED_KEY_ENABLED", "true")
    monkeypatch.setenv("MANAGED_KEY_ADAPTER_ENABLED", "1")
    call.options.pop("enabled")
    with pytest.raises(ManagedKeyDenialError, match="^key_use_disabled$"):
        await call.run()
    call.assert_blocked()


@pytest.mark.parametrize("enabled", [False, 1, "true"])
async def test_requires_explicit_true(call, enabled):
    call.options["enabled"] = enabled
    with pytest.raises(ManagedKeyDenialError, match="^key_use_disabled$"):
        await call.run()
    call.assert_blocked()


@pytest.mark.parametrize(
    "transport_type", [None, httpx.AsyncHTTPTransport, type("Subclass", (httpx.MockTransport,), {})]
)
async def test_requires_exact_mock_transport(call, transport_type):
    transport = None
    if transport_type is httpx.AsyncHTTPTransport:
        transport = transport_type()
    elif transport_type:
        transport = transport_type(call.http)
    call.options["transport"] = transport
    with pytest.raises(ManagedKeyDenialError, match="^key_use_disabled$"):
        await call.run()
    call.assert_blocked()


@pytest.mark.parametrize(
    "provider",
    ["gemini", "google", "deepseek", "anthropic", "claude", "fake", "test", "openai/other"],
)
async def test_blocked_providers(call, provider):
    call.options["allow_unverified_output_limit_providers"] = True
    with pytest.raises(ManagedKeyDenialError, match="^provider_policy_blocked$"):
        await call.run(provider=provider)
    call.assert_blocked()


@pytest.mark.parametrize("provider", UNVERIFIED)
async def test_unverified_default_denial(call, provider):
    with pytest.raises(ManagedKeyDenialError, match="^budget_unverified$"):
        await call.run(provider=provider)
    call.assert_blocked()


@pytest.mark.parametrize("provider", list(ENDPOINTS))
async def test_request_and_authorization(call, provider):
    if provider in UNVERIFIED:
        call.options["allow_unverified_output_limit_providers"] = True
    ticket = replace(TICKET, provider=provider)
    call.authorizer.authorize_key_use.return_value = ticket
    messages = [{"role": "user", "content": [{"type": "text", "text": "한글"}]}]
    result = await call.run(provider=provider, purpose="tool_helper", messages=messages)
    call.http.assert_awaited_once()
    request = call.http.await_args.args[0]
    assert request.method == "POST"
    assert str(request.url) == ENDPOINTS[provider] + "/chat/completions"
    assert request.headers["Authorization"] == f"Bearer {SECRET}"
    assert set(request.extensions["timeout"].values()) == {300.0}
    field = "max_tokens" if provider in UNVERIFIED else "max_completion_tokens"
    assert json.loads(request.content) == {
        "model": "any-model",
        "messages": messages,
        field: 1,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    call.authorizer.authorize_key_use.assert_awaited_once_with(
        context="session",
        alias="key",
        purpose="tool_helper",
        model="any-model",
        estimated_cost_usd=estimate_reserved_cost_usd(request.content, 1, PRICING),
        input_bytes=len(request.content),
        max_output_tokens=1,
        request_id="request",
    )
    call.authorizer.open_key_for_call.assert_awaited_once_with(ticket)
    call.authorizer.settle_key_use.assert_awaited_once_with(ticket, ACTUAL, "completed")
    assert result == SettlementReceipt("actual", "completed", ACTUAL)


@pytest.mark.parametrize(
    "overrides,code",
    [
        ({"context": ""}, "invalid_context"),
        ({"context": " \t "}, "invalid_context"),
        ({"purpose": "other"}, "purpose_not_allowed"),
        ({"messages": []}, "budget_unverified"),
        ({"messages": [{}]}, "budget_unverified"),
    ],
)
async def test_invalid_request(call, overrides, code):
    with pytest.raises(ManagedKeyDenialError, match=code):
        await call.run(**overrides)
    call.assert_blocked()


@pytest.mark.parametrize(
    "content",
    [
        None,
        b"text",
        {"text": "text"},
        1,
        [],
        [{"type": "image_url"}],
        [{"type": "text"}],
        [{"type": "text", "text": "text"}, {"type": "audio"}],
    ],
)
async def test_nontext_content(call, content):
    with pytest.raises(ManagedKeyDenialError, match="^budget_unverified$"):
        await call.run(messages=[{"role": "user", "content": content}])
    call.assert_blocked()


def test_cost_and_reservation_round_up_at_twelve_places():
    assert _cost(1, 17, PRICING.input_cost, PRICING.output_cost) == Decimal("0.000068400000")
    assert estimate_reserved_cost_usd(b"x", 1, PRICING) == Decimal("0.000068400000")
    fractional = ModelPricing(Decimal("0.4000001"), Decimal(4))
    assert _cost(1, 17, fractional.input_cost, fractional.output_cost) == Decimal("0.000068400001")
    assert estimate_reserved_cost_usd(b"x", 1, fractional) == Decimal("0.000068400001")
    assert _cost(1, 0, Decimal("0.00000001"), Decimal(4)) == Decimal("0.000000000001")


@pytest.mark.parametrize("limit", [None, 0, -1, True, 1.0, "1"])
async def test_invalid_limit(call, limit):
    with pytest.raises(ManagedKeyDenialError, match="^budget_unverified$"):
        await call.run(max_output_tokens=limit)
    call.assert_blocked()


@pytest.mark.parametrize(
    "rate", [Decimal("NaN"), Decimal("Infinity"), Decimal(0), Decimal(-1), 1, None]
)
@pytest.mark.parametrize("field", ["input", "output"])
async def test_invalid_rates_before_and_after_authorization(call, rate, field):
    pricing = replace(PRICING, **{f"{field}_cost": rate})
    with pytest.raises(ManagedKeyDenialError, match="^budget_unverified$"):
        await call.run(pricing=pricing)
    call.assert_blocked()
    ticket = replace(TICKET, **{f"{field}_cost_per_mtok": rate})
    call.authorizer.authorize_key_use.return_value = ticket
    with pytest.raises(ManagedKeyDenialError, match="^budget_unverified$"):
        await call.run()
    call.authorizer.open_key_for_call.assert_not_awaited()
    call.http.assert_not_awaited()
    call.assert_released(ticket)


async def test_ticket_provider_mismatch(call):
    ticket = replace(TICKET, provider="qwen")
    call.authorizer.authorize_key_use.return_value = ticket
    with pytest.raises(ManagedKeyDenialError, match="^provider_policy_blocked$"):
        await call.run()
    call.authorizer.open_key_for_call.assert_not_awaited()
    call.http.assert_not_awaited()
    call.assert_released(ticket)


@pytest.mark.parametrize(
    "code",
    [
        "grant_suspended",
        "budget_exceeded",
        "call_limit_exceeded",
        "settlement_pending",
        "grant_revoked",
        "key_version_changed",
        "duplicate_request",
        "authorization_unavailable",
        "private diagnostic " + SECRET,
    ],
)
async def test_authorizer_denials(call, code):
    call.authorizer.authorize_key_use.side_effect = ManagedKeyDenialError(code)
    with pytest.raises(ManagedKeyDenialError) as caught:
        await call.run()
    assert_safe(caught.value, "key_unavailable" if "private" in code else code)
    call.authorizer.open_key_for_call.assert_not_awaited()
    call.http.assert_not_awaited()
    call.authorizer.release_key_use.assert_not_awaited()
    call.authorizer.settle_key_use.assert_not_awaited()


async def test_authorizer_exception_is_sanitized(call):
    call.authorizer.authorize_key_use.side_effect = RuntimeError("private diagnostic " + SECRET)
    with pytest.raises(ManagedKeyDenialError) as caught:
        await call.run()
    assert_safe(caught.value, "authorization_unavailable")
    call.authorizer.open_key_for_call.assert_not_awaited()
    call.http.assert_not_awaited()


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("private diagnostic " + SECRET),
        TimeoutError(),
        ManagedKeyDenialError("grant_revoked"),
    ],
)
async def test_open_failure_releases(call, failure):
    call.authorizer.open_key_for_call.side_effect = failure
    with pytest.raises(ManagedKeyDenialError) as caught:
        await call.run()
    assert_safe(
        caught.value,
        "grant_revoked"
        if isinstance(failure, ManagedKeyDenialError)
        else "authorization_unavailable",
    )
    call.http.assert_not_awaited()
    call.assert_released()


async def test_open_deadline_releases(call, monkeypatch):
    wait_for = asyncio.wait_for
    deadlines = []

    async def short_deadline(operation, timeout):
        deadlines.append(timeout)
        return await wait_for(operation, 0.01 if timeout == 30.0 else timeout)

    async def hang(ticket):
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "wait_for", short_deadline)
    call.authorizer.open_key_for_call.side_effect = hang
    with pytest.raises(ManagedKeyDenialError, match="^authorization_unavailable$"):
        await call.run()
    assert 30.0 in deadlines
    call.http.assert_not_awaited()
    call.assert_released()


def test_secret_repr():
    assert SECRET not in repr(OpenedKeySecret(SECRET))


@pytest.mark.parametrize(
    "chunks",
    [
        ["Yes"],
        ["Thanks"],
        ["models"],
        ["100 tokens"],
        ["disk"],
        ["model", "s"],
        ["s"],
        ["sk"],
        ["sk-"],
        [SECRET[:5]],
        ["sk", "ip"],
        ["text", "s", "k"],
    ],
)
async def test_normal_text_suffix(call, chunks):
    call.http.return_value = sse(*(chunk(text) for text in chunks), {"usage": USAGE})
    result = await call.run()
    assert "".join(call.text) == "".join(chunks)
    assert result.cost_basis == "actual"
    call.assert_settled(ACTUAL, "completed")


@pytest.mark.parametrize(
    "chunks",
    [
        [SECRET[:6]],
        [SECRET[:7]],
        [SECRET[:7], SECRET[7:]],
        [SECRET],
        list(SECRET),
    ],
)
async def test_secret_echo_blocked(call, chunks):
    call.http.return_value = sse(*(chunk(text) for text in chunks), {"usage": USAGE})
    with pytest.raises(ManagedKeyCallError) as caught:
        await call.run()
    assert_safe(caught.value, "stream_interrupted")
    assert call.text == []
    call.assert_settled(None, "stream_interrupted")


async def test_null_choices_and_delta(call):
    call.http.return_value = sse(
        {"choices": [{"delta": None}, None, 123, {"delta": {"content": 1}}]},
        chunk("Yes"),
        {"choices": None, "usage": USAGE},
    )
    result = await call.run()
    assert "".join(call.text) == "Yes"
    assert result.cost_basis == "actual"
    call.assert_settled(ACTUAL, "completed")


@pytest.mark.parametrize("choices", [False, 0, "", {}, "private body"])
async def test_invalid_choices(call, choices):
    call.http.return_value = sse({"choices": choices, "usage": USAGE})
    with pytest.raises(ManagedKeyCallError, match="^stream_interrupted$"):
        await call.run()
    call.assert_settled(None, "stream_interrupted")


@pytest.mark.parametrize(
    "response",
    [
        sse(chunk("s"), {"usage": USAGE}, done=False),
        sse({"error": "private body " + SECRET}),
        httpx.Response(200, content="data: private body " + SECRET),
    ],
)
async def test_broken_stream(call, response):
    call.http.return_value = response
    with pytest.raises(ManagedKeyCallError) as caught:
        await call.run()
    assert_safe(caught.value, "stream_interrupted")
    assert not call.text
    call.assert_settled(None, "stream_interrupted")


@pytest.mark.parametrize(
    "prompt,completion",
    [(0, 0), (0, 5), (-1, 1), (1, -1), (True, 0), (1, False), (1, None), (None, 1), (1.0, 1)],
)
async def test_missing_usage(call, prompt, completion):
    usage = {"prompt_tokens": prompt, "completion_tokens": completion}
    call.http.return_value = sse({"usage": {k: v for k, v in usage.items() if v is not None}})
    result = await call.run()
    assert result.cost_basis == "reserved"
    call.assert_settled(None, "usage_missing")


async def test_no_usage_event(call):
    call.http.return_value = sse(chunk("Yes"))
    await call.run()
    call.assert_settled(None, "usage_missing")


async def test_zero_completion_is_valid(call):
    call.http.return_value = sse({"usage": {"prompt_tokens": 1, "completion_tokens": 0}})
    await call.run()
    call.assert_settled(Decimal("0.000001000001"), "completed")


@pytest.mark.parametrize("status", [300, 302, 400, 401, 408, 422, 429, 499, 500, 503])
async def test_http_error_settlement_and_header_redaction(call, status):
    response = httpx.Response(
        status,
        content="private body " + SECRET,
        headers={"location": "https://invalid.example/" + SECRET},
        extensions={"reason_phrase": b"private diagnostic"},
    )
    call.http.return_value = response
    with pytest.raises(ManagedKeyCallError) as caught:
        await call.run()
    assert_safe(caught.value, f"provider_http_{status}")
    assert "location" not in response.headers
    assert "reason_phrase" not in response.extensions
    assert call.text == []
    call.http.assert_awaited_once()
    actual = Decimal(0) if 400 <= status < 500 and status != 408 else None
    call.assert_settled(actual, f"provider_http_{status}")


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
async def test_connection_failure_releases(call, failure):
    call.http.side_effect = failure("private diagnostic " + SECRET)
    with pytest.raises(ManagedKeyCallError) as caught:
        await call.run()
    assert_safe(caught.value, "stream_interrupted")
    call.http.assert_awaited_once()
    call.assert_released()


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ProxyError,
        httpx.WriteError,
        httpx.WriteTimeout,
        httpx.ReadError,
        httpx.ReadTimeout,
    ],
)
async def test_ambiguous_failure_settles_reserved(call, failure):
    call.http.side_effect = failure("private diagnostic " + SECRET)
    with pytest.raises(ManagedKeyCallError) as caught:
        await call.run()
    assert_safe(caught.value, "stream_interrupted")
    call.http.assert_awaited_once()
    call.assert_settled(None, "stream_interrupted")


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("private diagnostic"),
        TimeoutError(SECRET),
        ManagedKeyDenialError("grant_suspended"),
    ],
)
async def test_callback_failure_after_send_settles_reserved(call, failure):
    call.http.return_value = sse(chunk("Yes"), {"usage": USAGE})
    with pytest.raises(ManagedKeyCallError) as caught:
        await call.run(on_text=AsyncMock(side_effect=failure))
    assert_safe(caught.value, "stream_interrupted")
    call.assert_settled(None, "stream_interrupted")


async def test_total_timeout(call):
    call.options["total_timeout_seconds"] = 0.05

    async def hang(request):
        await asyncio.Event().wait()

    call.http.side_effect = hang
    with pytest.raises(ManagedKeyCallError, match="^total_timeout$"):
        await call.run()
    call.assert_settled(None, "total_timeout")


async def test_repeated_cancellation_waits_for_settlement(call):
    sent, settling, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hang(request):
        sent.set()
        await asyncio.Event().wait()

    async def settle(*args):
        settling.set()
        await finish.wait()
        return receipt(*args)

    call.http.side_effect = hang
    call.authorizer.settle_key_use.side_effect = settle
    task = asyncio.create_task(call.run())
    await asyncio.wait_for(sent.wait(), 1)
    task.cancel()
    await asyncio.wait_for(settling.wait(), 1)
    for _ in range(3):
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    call.assert_settled(None, "cancelled")


async def test_generator_exit_settles_once(call):
    call.http.side_effect = GeneratorExit()
    with pytest.raises(GeneratorExit):
        await call.run()
    call.assert_settled(None, "cancelled")
