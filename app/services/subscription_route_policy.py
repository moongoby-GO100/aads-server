"""Pure subscription routing for one work request.

The caller supplies a registry snapshot in administrator order and the effective
work/role allowlists. Keep the same request and carry the returned state through
each preflight rejection or call. Only dispatch the selected candidate.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
from enum import StrEnum

from app.services.subscription_quota import resolve_model_group

ModelKey = tuple[str, str]
AccountKey = tuple[str, str]
QuotaKey = tuple[str, str, str]
ExecutionKey = tuple[str, str, str]

_ROUTES = {
    "codex": ("codex_cli", "chatgpt_subscription_oauth"),
    "anthropic": ("claude_cli_relay", "claude_subscription_oauth"),
    "antigravity": ("antigravity_cli", "google_pro_subscription_oauth"),
}


@dataclass(frozen=True, slots=True, kw_only=True)
class Candidate:
    provider: str
    model_id: str
    execution_model_id: str
    execution_backend: str
    billing_mode: str
    account_ref: str = field(repr=False)
    # The verified bucket from the account snapshot. A provider can partition
    # its subscription by model, even when the models share a family.
    quota_group: str
    tier: str | None
    fallback_group: str | None
    is_enabled: bool
    is_active: bool
    is_executable: bool
    verification_status: str
    retired_at: str | None
    account_verified: bool
    execution_verified: bool
    capabilities: frozenset[str]
    alias_of: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "capabilities", frozenset(self.capabilities))

    @property
    def model_key(self) -> ModelKey:
        return self.provider, self.model_id

    @property
    def account_key(self) -> AccountKey:
        return self.provider, self.account_ref

    @property
    def execution_name(self) -> str:
        if not isinstance(self.execution_model_id, str):
            return ""
        return self.execution_model_id.strip().lower()

    @property
    def execution_key(self) -> ExecutionKey:
        return self.execution_backend, self.account_ref, self.execution_name

    @property
    def grade(self) -> tuple[str, str] | None:
        if not self.tier or not self.tier.strip():
            return None
        if not self.fallback_group or not self.fallback_group.strip():
            return None
        return self.tier, self.fallback_group

    @property
    def quota_key(self) -> QuotaKey:
        return self.provider, self.account_ref, self.quota_group


@dataclass(frozen=True, slots=True, kw_only=True)
class RouteRequest:
    origin: ModelKey
    pinned: bool
    allowed_models: frozenset[ModelKey]
    allowed_accounts: frozenset[AccountKey] = field(repr=False)
    required_capabilities: frozenset[str]
    candidates: tuple[Candidate, ...]
    max_attempts: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "origin", tuple(self.origin))
        object.__setattr__(self, "allowed_models", frozenset(map(tuple, self.allowed_models)))
        object.__setattr__(self, "allowed_accounts", frozenset(map(tuple, self.allowed_accounts)))
        object.__setattr__(self, "required_capabilities", frozenset(self.required_capabilities))
        object.__setattr__(self, "candidates", tuple(self.candidates))
        if self.max_attempts is not None and (
            type(self.max_attempts) is not int or self.max_attempts < 0
        ):
            raise ValueError("max_attempts must be a nonnegative integer")


class Outcome(StrEnum):
    QUOTA_EXHAUSTED = "quota_exhausted"
    RATE_LIMITED = "rate_limited"
    MODEL_NOT_FOUND = "model_not_found"
    PERMANENT_DENIAL = "permanent_denial"
    ACCOUNT_UNAVAILABLE = "account_unavailable"
    OBSERVATION_UNAVAILABLE = "observation_unavailable"
    TRANSIENT_ERROR = "transient_error"
    WRITE = "write"
    PARTIAL_RESPONSE = "partial_response"
    CANCELLED = "cancelled"
    UNKNOWN_RESULT = "unknown_result"
    OWNERSHIP_LOST = "ownership_lost"
    VALID_VERDICT = "valid_verdict"


_STOP = {
    Outcome.WRITE: "check_result",
    Outcome.PARTIAL_RESPONSE: "check_result",
    Outcome.CANCELLED: "none",
    Outcome.UNKNOWN_RESULT: "check_result",
    Outcome.OWNERSHIP_LOST: "check_owner",
    Outcome.VALID_VERDICT: "none",
}
_PERMANENT = {Outcome.MODEL_NOT_FOUND, Outcome.PERMANENT_DENIAL}
_ACCOUNT_PREFLIGHT = {"token_dead", "subscription_hold"}
_AGY_SELECTION_ERRORS = {"invalid model selection", "invalid_model_selection"}
_ERROR_CODES = {
    **{outcome.value: outcome for outcome in Outcome},
    "exhausted": Outcome.QUOTA_EXHAUSTED,
    "threshold_exceeded": Outcome.QUOTA_EXHAUSTED,
    "provider_rate_limited": Outcome.RATE_LIMITED,
    "unsupported_model": Outcome.PERMANENT_DENIAL,
    "alias_missing": Outcome.PERMANENT_DENIAL,
    "model_unavailable": Outcome.PERMANENT_DENIAL,
    "agy_invalid_model_selection": Outcome.PERMANENT_DENIAL,
    "alias_lookup_unavailable": Outcome.TRANSIENT_ERROR,
    "alias_lookup_failed": Outcome.TRANSIENT_ERROR,
    "account_mismatch": Outcome.ACCOUNT_UNAVAILABLE,
    "needs_login": Outcome.ACCOUNT_UNAVAILABLE,
    "token_dead": Outcome.ACCOUNT_UNAVAILABLE,
    "subscription_hold": Outcome.ACCOUNT_UNAVAILABLE,
    "account_inactive": Outcome.ACCOUNT_UNAVAILABLE,
    "location_unsupported": Outcome.ACCOUNT_UNAVAILABLE,
    "observation_missing": Outcome.OBSERVATION_UNAVAILABLE,
    "missing_required_window:weekly": Outcome.OBSERVATION_UNAVAILABLE,
    "missing_required_window:five-hour": Outcome.OBSERVATION_UNAVAILABLE,
    "short_window_unconfirmed": Outcome.OBSERVATION_UNAVAILABLE,
    "observation_expired": Outcome.OBSERVATION_UNAVAILABLE,
    "incomplete_codex_limit": Outcome.OBSERVATION_UNAVAILABLE,
    "measurement_required_after_reset": Outcome.OBSERVATION_UNAVAILABLE,
    "relay_error": Outcome.TRANSIENT_ERROR,
    "timeout": Outcome.TRANSIENT_ERROR,
}


@dataclass(frozen=True, slots=True)
class Attempt:
    candidate: Candidate = field(repr=False)
    outcome: Outcome
    attempted: bool
    code: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.outcome, Outcome) or not isinstance(self.attempted, bool):
            raise TypeError("invalid attempt")
        code = self.outcome.value if self.code is None else self.code
        if not isinstance(code, str) or _ERROR_CODES.get(code) != self.outcome:
            raise ValueError("invalid attempt code")
        object.__setattr__(self, "code", code)
        if code in _ACCOUNT_PREFLIGHT:
            object.__setattr__(self, "attempted", False)


@dataclass(frozen=True, slots=True)
class AttemptState:
    history: tuple[Attempt, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "history", tuple(self.history))

    @property
    def attempts(self) -> int:
        return sum(entry.attempted for entry in self.history)

    @property
    def exhausted_groups(self) -> frozenset[QuotaKey]:
        return frozenset(
            entry.candidate.quota_key
            for entry in self.history
            if entry.outcome == Outcome.QUOTA_EXHAUSTED
        )


@dataclass(frozen=True, slots=True)
class Reason:
    """Safe diagnostic. Never include account references, model names or raw errors."""

    provider: str
    code: str

    def __post_init__(self) -> None:
        if self.provider not in _ROUTES:
            object.__setattr__(self, "provider", "unknown")


@dataclass(frozen=True, slots=True)
class RouteDecision:
    request: RouteRequest = field(repr=False)
    state: AttemptState = field(repr=False)
    candidates: tuple[Candidate, ...] = field(repr=False)
    reasons: tuple[Reason, ...]
    reason: str
    recovery_action: str
    recoverable: bool

    @property
    def selected(self) -> Candidate | None:
        return self.candidates[0] if self.candidates else None

    @property
    def terminal(self) -> bool:
        return not self.candidates

    def advance(self, code: str, *, attempted: bool, stop: Outcome | None = None) -> RouteDecision:
        """Record one outcome. Stop signals take precedence over any error code.

        Pass stop alongside an error when work was visible, ownership changed
        or the result is uncertain. Unknown codes also stop conservatively.
        """
        if self.terminal:
            return self
        if stop is not None and (not isinstance(stop, Outcome) or stop not in _STOP):
            raise ValueError("invalid stop signal")
        candidate = self.candidates[0]
        if stop is not None:
            code = stop.value
        elif not isinstance(code, str):
            code = Outcome.UNKNOWN_RESULT.value
        elif candidate.provider == "antigravity" and code.lower() in _AGY_SELECTION_ERRORS:
            code = "agy_invalid_model_selection"
        elif code not in _ERROR_CODES:
            code = Outcome.UNKNOWN_RESULT.value
        entry = Attempt(candidate, _ERROR_CODES[code], attempted, code)
        return decide_route(self.request, replace(self.state, history=(*self.state.history, entry)))


def _eligibility(request: RouteRequest, row: Candidate) -> str | None:
    if row.model_key not in request.allowed_models or row.is_enabled is not True:
        return "not_allowed"
    if (
        row.is_active is not True
        or row.is_executable is not True
        or row.verification_status != "verified"
        or row.retired_at is not None
    ):
        return "model_unavailable"
    if not request.required_capabilities <= row.capabilities:
        return "capability_missing"
    if (
        not row.account_ref
        or row.account_ref.strip() != row.account_ref
        or row.account_key not in request.allowed_accounts
        or row.account_verified is not True
    ):
        return "account_unavailable"
    if _ROUTES.get(row.provider) != (row.execution_backend, row.billing_mode):
        return "unsupported_route"
    if not row.quota_group or row.quota_group.strip() != row.quota_group:
        return "unknown_quota_group"
    if row.execution_verified is not True or not row.execution_name:
        return "execution_unverified"
    canonical = row.alias_of if row.alias_of is not None else row.model_id
    if canonical != row.execution_model_id:
        return "alias_mismatch"
    group, error = resolve_model_group(row.provider, row.execution_model_id)
    if error or not group:
        return "unsupported_model"
    if row.provider == "antigravity" and (group != "Gemini" or row.quota_group != group):
        return "unsupported_model"
    if row.model_id != row.execution_model_id:
        alias_group, error = resolve_model_group(row.provider, row.model_id)
        if error or alias_group != group:
            return "alias_mismatch"
    return None


def _ordered(
    rows: list[Candidate], providers: list[str], previous: str | None
) -> tuple[Candidate, ...]:
    """Rotate a stable provider order, preserving administrator order within each pool."""
    pools: dict[str, deque[Candidate]] = {}
    for row in rows:
        pools.setdefault(row.provider, deque()).append(row)
    if previous in providers:
        start = providers.index(previous) + 1
        providers = providers[start:] + providers[:start]
    providers = [provider for provider in providers if provider in pools]
    ordered = []
    while providers:
        for provider in providers:
            ordered.append(pools[provider].popleft())
        providers = [provider for provider in providers if pools[provider]]
    return tuple(ordered)


def _exhausted(request: RouteRequest, state: AttemptState, reasons: list[Reason]) -> RouteDecision:
    outcomes = {entry.outcome for entry in state.history}
    if outcomes & _PERMANENT:
        action = "check_model"
    elif Outcome.QUOTA_EXHAUSTED in outcomes:
        action = "wait_for_reset"
    elif Outcome.OBSERVATION_UNAVAILABLE in outcomes:
        action = "refresh_usage"
    elif outcomes & {Outcome.RATE_LIMITED, Outcome.TRANSIENT_ERROR}:
        action = "retry_later"
    elif Outcome.ACCOUNT_UNAVAILABLE in outcomes or any(
        reason.code == "account_unavailable" for reason in reasons
    ):
        action = "check_account"
    else:
        action = "check_model" if request.pinned else "check_policy"
    recoverable = action in {"wait_for_reset", "refresh_usage", "retry_later"}
    return RouteDecision(
        request, state, (), tuple(reasons), "candidates_exhausted", action, recoverable
    )


def decide_route(request: RouteRequest, state: AttemptState | None = None) -> RouteDecision:
    """Choose the next eligible execution without reserving quota or spending an attempt."""
    state = state or AttemptState()
    reasons = []
    for entry in state.history:
        if entry.candidate not in request.candidates:
            raise ValueError("attempt outside request")
        reasons.append(Reason(entry.candidate.provider, entry.code))
        if entry.outcome in _STOP:
            return RouteDecision(
                request, state, (), tuple(reasons), entry.outcome.value, _STOP[entry.outcome], False
            )
    if request.max_attempts is not None and state.attempts >= request.max_attempts:
        return RouteDecision(
            request, state, (), tuple(reasons), "attempt_limit", "check_attempt_limit", False
        )

    origins = [row for row in request.candidates if row.model_key == request.origin]
    if not origins:
        return _exhausted(request, state, [*reasons, Reason("unknown", "origin_missing")])
    grade = origins[0].grade
    if any(
        row.grade != grade or row.execution_name != origins[0].execution_name for row in origins
    ):
        return _exhausted(request, state, [*reasons, Reason("unknown", "origin_conflict")])

    blocked = {
        entry.candidate.quota_key: entry.outcome.value
        for entry in state.history
        if entry.outcome in {Outcome.QUOTA_EXHAUSTED, Outcome.RATE_LIMITED}
    }
    unavailable_accounts = {
        entry.candidate.account_key
        for entry in state.history
        if entry.outcome == Outcome.ACCOUNT_UNAVAILABLE
    }
    # Rejections and aliases share the same backend/account/execution scope.
    seen = {
        entry.candidate.execution_key: (
            entry.code if entry.outcome in _PERMANENT else "duplicate_execution"
        )
        for entry in state.history
    }
    eligible = []
    for row in request.candidates:
        code = _eligibility(request, row)
        if not code and row.model_key != request.origin:
            if request.pinned:
                code = "pinned"
            elif grade is None or row.grade != grade:
                code = "grade_mismatch"
        if code:
            reasons.append(Reason(row.provider, code))
            continue
        eligible.append(row)

    eligible.sort(key=lambda row: row.model_key != request.origin)
    previous = state.history[-1].candidate.provider if state.history else None
    providers = list(dict.fromkeys(row.provider for row in eligible))
    remaining = []
    for row in eligible:
        if row.quota_key in blocked:
            reasons.append(Reason(row.provider, blocked[row.quota_key]))
        elif row.account_key in unavailable_accounts:
            reasons.append(Reason(row.provider, "account_unavailable"))
        elif row.execution_key in seen:
            reasons.append(Reason(row.provider, seen[row.execution_key]))
        else:
            remaining.append(row)
            seen[row.execution_key] = "duplicate_execution"
    if not remaining:
        return _exhausted(request, state, reasons)
    ordered = _ordered(remaining, providers, previous)
    return RouteDecision(request, state, ordered, tuple(reasons), "ready", "none", False)
