"""Managed key v1.4 contract exercised exclusively through an injected MockTransport."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_UP, Decimal
from types import MappingProxyType
from typing import Protocol, TypeAlias

import httpx

MANAGED_KEY_PROVIDER_ENDPOINTS: Mapping[str, str] = MappingProxyType(
    {
        "openai": "https://api.openai.com/v1",
        "groq": "https://api.groq.com/openai/v1",
        "openrouter": "https://openrouter.ai/api/v1",
        "qwen": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "kimi": "https://api.moonshot.ai/v1",
        "minimax": "https://api.minimax.chat/v1",
        "mistral": "https://api.mistral.ai/v1",
    }
)
OUTPUT_LIMIT_VERIFIED_PROVIDERS: frozenset[str] = frozenset({"openai", "qwen"})
_USD_QUANT = Decimal("0.000000000001")
_MIN_TRUNCATED_SECRET_PREFIX = 6
_SAFE_DENIAL_CODES = frozenset(
    {
        "key_use_disabled",
        "provider_policy_blocked",
        "budget_unverified",
        "purpose_not_allowed",
        "invalid_context",
        "grant_suspended",
        "budget_exceeded",
        "call_limit_exceeded",
        "settlement_pending",
        "grant_revoked",
        "key_version_changed",
        "duplicate_request",
        "authorization_unavailable",
        "key_unavailable",
    }
)

ManagedKeyExecutionContext: TypeAlias = str
TextCallback: TypeAlias = Callable[[str], Awaitable[None]]


@dataclass(frozen=True)
class ModelPricing:
    """Verified rates from managed_key_prices in USD per million tokens."""

    input_cost: Decimal
    output_cost: Decimal


@dataclass(frozen=True)
class KeyUseTicket:
    provider: str
    input_cost_per_mtok: Decimal
    output_cost_per_mtok: Decimal


@dataclass(frozen=True)
class OpenedKeySecret:
    secret: str = field(repr=False)


@dataclass(frozen=True)
class SettlementReceipt:
    cost_basis: str
    reason: str
    actual_cost_usd: Decimal | None


class ManagedKeyAuthorizer(Protocol):
    async def authorize_key_use(
        self,
        context: ManagedKeyExecutionContext,
        alias: str,
        model: str,
        purpose: str,
        estimated_cost_usd: Decimal,
        input_bytes: int,
        max_output_tokens: int,
        request_id: str,
    ) -> KeyUseTicket: ...

    async def open_key_for_call(self, ticket: KeyUseTicket) -> OpenedKeySecret: ...

    async def settle_key_use(
        self,
        ticket: KeyUseTicket,
        actual_cost_usd: Decimal | None,
        reason: str,
    ) -> SettlementReceipt: ...

    async def release_key_use(self, ticket: KeyUseTicket, reason: str) -> None: ...


class ManagedKeyCallError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class ManagedKeyDenialError(ManagedKeyCallError):
    def __init__(self, code: str):
        super().__init__(code if code in _SAFE_DENIAL_CODES else "key_unavailable")


def to_session_error(error: BaseException) -> dict[str, str]:
    return {"code": "key_unavailable"}


def _cost(
    input_count: int, output_count: int, input_rate: Decimal, output_rate: Decimal
) -> Decimal:
    total = Decimal(input_count) * input_rate + Decimal(output_count) * output_rate
    return (total / Decimal(1_000_000)).quantize(_USD_QUANT, rounding=ROUND_UP)


def _validate_rates(*rates: Decimal) -> None:
    if not all(isinstance(rate, Decimal) and rate.is_finite() and rate > 0 for rate in rates):
        raise ManagedKeyDenialError("budget_unverified")


def estimate_reserved_cost_usd(
    body_bytes: bytes,
    max_output_tokens: int | None,
    pricing: ModelPricing,
) -> Decimal:
    if type(max_output_tokens) is not int or max_output_tokens <= 0:
        raise ManagedKeyDenialError("budget_unverified")
    _validate_rates(pricing.input_cost, pricing.output_cost)
    return _cost(len(body_bytes), max_output_tokens + 16, pricing.input_cost, pricing.output_cost)


def _request_body(
    provider: str,
    model: str,
    messages: Sequence[dict],
    max_output_tokens: int,
) -> bytes:
    if not messages:
        raise ManagedKeyDenialError("budget_unverified")
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            continue
        if (
            not isinstance(content, list)
            or not content
            or not all(
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
                for block in content
            )
        ):
            raise ManagedKeyDenialError("budget_unverified")
    limit = "max_completion_tokens" if provider in OUTPUT_LIMIT_VERIFIED_PROVIDERS else "max_tokens"
    payload = {
        "model": model,
        "messages": messages,
        limit: max_output_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    try:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    except (TypeError, ValueError):
        raise ManagedKeyDenialError("budget_unverified") from None


def _actual_cost(usage: object, ticket: KeyUseTicket) -> Decimal | None:
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    if type(prompt) is not int or prompt <= 0 or type(completion) is not int or completion < 0:
        return None
    return _cost(prompt, completion, ticket.input_cost_per_mtok, ticket.output_cost_per_mtok)


async def _read_stream(response: httpx.Response, secret: str, on_text: TextCallback) -> object:
    pending = ""
    usage = None
    async for line in response.aiter_lines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            if len(pending) >= min(_MIN_TRUNCATED_SECRET_PREFIX, len(secret)):
                raise ManagedKeyCallError("stream_interrupted")
            if pending:
                await on_text(pending)
            return usage

        event = json.loads(data)
        if not isinstance(event, dict) or event.get("error") is not None:
            raise ManagedKeyCallError("stream_interrupted")
        if event.get("usage") is not None:
            usage = event["usage"]
        choices = event.get("choices")
        if choices is None:
            continue
        if not isinstance(choices, list):
            raise ManagedKeyCallError("stream_interrupted")
        for choice in choices:
            delta = choice.get("delta") if isinstance(choice, dict) else None
            content = delta.get("content") if isinstance(delta, dict) else None
            if not isinstance(content, str):
                continue
            pending += content
            if secret in pending:
                raise ManagedKeyCallError("stream_interrupted")
            # Retain only the longest suffix that could start a secret in the next chunk.
            keep = min(len(pending), len(secret) - 1)
            while keep and not secret.startswith(pending[-keep:]):
                keep -= 1
            end = len(pending) - keep
            if end:
                await on_text(pending[:end])
                pending = pending[end:]
    raise ManagedKeyCallError("stream_interrupted")


@dataclass
class _Reservation:
    authorizer: ManagedKeyAuthorizer
    ticket: KeyUseTicket
    release: bool = True

    async def finish(
        self, actual_cost_usd: Decimal | None, reason: str
    ) -> SettlementReceipt | None:
        if self.release:
            operation = self.authorizer.release_key_use(self.ticket, "pre_send_connection_error")
        else:
            operation = self.authorizer.settle_key_use(self.ticket, actual_cost_usd, reason)
        task = asyncio.create_task(operation)
        cancelled = False
        while True:
            try:
                receipt = await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                if task.cancelled():
                    raise
                cancelled = True
            except Exception:  # noqa: BLE001 - authorizer diagnostics are private
                if cancelled:
                    raise asyncio.CancelledError from None
                raise ManagedKeyCallError("settlement_pending") from None
        if cancelled:
            raise asyncio.CancelledError
        return receipt


class _ProviderTransport(httpx.AsyncBaseTransport):
    def __init__(self, transport: httpx.MockTransport, reservation: _Reservation):
        self._transport = transport
        self._reservation = reservation

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self._reservation.release = False
        try:
            response = await self._transport.handle_async_request(request)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            self._reservation.release = True
            raise
        response.extensions.pop("reason_phrase", None)
        response.headers.pop("location", None)
        return response


class ManagedKeyAdapter:
    def __init__(
        self,
        authorizer: ManagedKeyAuthorizer,
        *,
        enabled: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        total_timeout_seconds: float = 600.0,
        allow_unverified_output_limit_providers: bool = False,
    ):
        if not 0 < total_timeout_seconds <= 600.0:
            raise ValueError("invalid_total_timeout")
        self._authorizer = authorizer
        self._enabled = enabled
        self._transport = transport
        self._total_timeout_seconds = total_timeout_seconds
        self._allow_unverified = allow_unverified_output_limit_providers

    async def stream(
        self,
        *,
        context: ManagedKeyExecutionContext,
        alias: str,
        provider: str,
        model: str,
        purpose: str,
        messages: Sequence[dict],
        max_output_tokens: int,
        pricing: ModelPricing,
        request_id: str,
        on_text: TextCallback,
    ) -> SettlementReceipt:
        if self._enabled is not True or type(self._transport) is not httpx.MockTransport:
            raise ManagedKeyDenialError("key_use_disabled")
        if provider not in MANAGED_KEY_PROVIDER_ENDPOINTS:
            raise ManagedKeyDenialError("provider_policy_blocked")
        if provider not in OUTPUT_LIMIT_VERIFIED_PROVIDERS and self._allow_unverified is not True:
            raise ManagedKeyDenialError("budget_unverified")
        if purpose not in {"chat", "tool_helper"}:
            raise ManagedKeyDenialError("purpose_not_allowed")
        if not isinstance(context, str) or not context.strip():
            raise ManagedKeyDenialError("invalid_context")

        body = _request_body(provider, model, messages, max_output_tokens)
        estimate = estimate_reserved_cost_usd(body, max_output_tokens, pricing)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._total_timeout_seconds
        try:
            ticket = await asyncio.wait_for(
                self._authorizer.authorize_key_use(
                    context=context,
                    alias=alias,
                    model=model,
                    purpose=purpose,
                    estimated_cost_usd=estimate,
                    input_bytes=len(body),
                    max_output_tokens=max_output_tokens,
                    request_id=request_id,
                ),
                self._total_timeout_seconds,
            )
        except ManagedKeyDenialError as error:
            raise ManagedKeyDenialError(error.code) from None
        except Exception:  # noqa: BLE001 - authorizer diagnostics are private
            raise ManagedKeyDenialError("authorization_unavailable") from None

        reservation = _Reservation(self._authorizer, ticket)
        try:
            actual, reason = await asyncio.wait_for(
                self._call(reservation, provider, body, on_text),
                deadline - loop.time(),
            )
        except (asyncio.CancelledError, GeneratorExit):
            reservation.release = False
            await reservation.finish(None, "cancelled")
            raise
        except TimeoutError:
            await reservation.finish(None, "total_timeout")
            raise ManagedKeyCallError("total_timeout") from None
        except ManagedKeyDenialError as error:
            await reservation.finish(None, "pre_send_connection_error")
            raise ManagedKeyDenialError(error.code) from None
        except Exception:  # noqa: BLE001 - redact transport, parser and callback failures
            await reservation.finish(None, "stream_interrupted")
            raise ManagedKeyCallError("stream_interrupted") from None

        receipt = await reservation.finish(actual, reason)
        if reason.startswith("provider_http_"):
            raise ManagedKeyCallError(reason)
        return receipt

    async def _call(
        self,
        reservation: _Reservation,
        provider: str,
        body: bytes,
        on_text: TextCallback,
    ) -> tuple[Decimal | None, str]:
        ticket = reservation.ticket
        if ticket.provider != provider:
            raise ManagedKeyDenialError("provider_policy_blocked")
        _validate_rates(ticket.input_cost_per_mtok, ticket.output_cost_per_mtok)
        try:
            opened = await asyncio.wait_for(self._authorizer.open_key_for_call(ticket), 30.0)
            secret = opened.secret
            if not isinstance(secret, str) or not secret.strip():
                raise ManagedKeyDenialError("key_unavailable")
        except ManagedKeyDenialError:
            raise
        except Exception:  # noqa: BLE001 - authorizer diagnostics are private
            raise ManagedKeyDenialError("authorization_unavailable") from None

        url = MANAGED_KEY_PROVIDER_ENDPOINTS[provider] + "/chat/completions"
        headers = {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}
        try:
            async with (
                httpx.AsyncClient(
                    follow_redirects=False,
                    trust_env=False,
                    timeout=httpx.Timeout(300.0),
                    transport=_ProviderTransport(self._transport, reservation),
                ) as client,
                client.stream("POST", url, headers=headers, content=body) as response,
            ):
                status = response.status_code
                if status != 200:
                    actual = Decimal(0) if 400 <= status < 500 and status != 408 else None
                    return actual, f"provider_http_{status}"
                usage = await _read_stream(response, secret, on_text)
        except (TimeoutError, ManagedKeyDenialError):
            # Provider and callback errors cannot impersonate a deadline or a denial.
            raise ManagedKeyCallError("stream_interrupted") from None
        actual = _actual_cost(usage, ticket)
        return actual, "completed" if actual is not None else "usage_missing"
