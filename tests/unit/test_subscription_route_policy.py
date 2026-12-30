"""Subscription routing contract. All registry and account evidence is local."""

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from itertools import permutations

import pytest

from app.services import subscription_quota as quota
from app.services.subscription_route_policy import (
    Attempt,
    AttemptState,
    Candidate,
    Outcome,
    RouteRequest,
    decide_route,
)

ROUTES = {
    "codex": ("gpt", "codex_cli", "chatgpt_subscription_oauth", "codex"),
    "anthropic": ("claude", "claude_cli_relay", "claude_subscription_oauth", "claude"),
    "antigravity": ("gemini", "antigravity_cli", "google_pro_subscription_oauth", "Gemini"),
}


def candidate(provider="codex", name="first", **changes):
    family, backend, billing, group = ROUTES[provider]
    model = f"{family}-{name}"
    row = Candidate(
        provider=provider,
        model_id=model,
        execution_model_id=model,
        execution_backend=backend,
        billing_mode=billing,
        account_ref="private-account",
        quota_group=group,
        tier="work-tier",
        fallback_group="work-group",
        is_enabled=True,
        is_active=True,
        is_executable=True,
        verification_status="verified",
        retired_at=None,
        account_verified=True,
        execution_verified=True,
        capabilities={"text", "tools"},
    )
    return replace(row, **changes)


def route(*rows, **changes):
    request = RouteRequest(
        origin=rows[0].model_key,
        pinned=False,
        allowed_models={row.model_key for row in rows},
        allowed_accounts={row.account_key for row in rows},
        required_capabilities={"text", "tools"},
        candidates=rows,
    )
    return decide_route(replace(request, **changes))


@pytest.mark.parametrize(("source", "target"), tuple(permutations(ROUTES, 2)))
def test_a02_all_six_subscription_switches(source, target):
    first, peer = candidate(source), candidate(target)
    initial = route(first, peer)
    assert initial.selected == first
    switched = initial.advance("quota_exhausted", attempted=True)
    assert switched.selected == peer
    assert switched.state.exhausted_groups == {first.quota_key}
    assert switched.state.attempts == 1
    assert initial.state == AttemptState()
    assert route(first, peer).selected == first
    final = switched.advance("valid_verdict", attempted=True)
    assert final.terminal and final.state.attempts == 2
    assert final.advance("timeout", attempted=True) is final


def test_a02_admin_order_with_provider_rotation_and_origin_first():
    first = candidate()
    second = candidate(name="z")
    third = candidate(name="a")
    other = candidate("anthropic")
    last = candidate("antigravity")
    rows = (second, third, other, last, first)
    decision = route(*rows, origin=first.model_key)
    assert decision.candidates == (first, other, last, second, third)
    for expected in (first, other, last, second, third):
        assert decision.selected == expected
        decision = decision.advance("relay_error", attempted=True)
    assert decision.terminal
    assert decision.state.attempts == 5


def test_a02_disabled_row_does_not_move_its_provider_ahead():
    first = candidate()
    disabled = candidate("antigravity", name="disabled", is_enabled=False)
    second = candidate("anthropic")
    third = candidate("antigravity")
    decision = route(first, disabled, second, third)
    assert decision.candidates == (first, second, third)
    assert decision.advance("relay_error", attempted=True).selected == second


def test_a02_rotation_skips_blocked_heads_before_interleaving():
    first, second, third = map(candidate, ROUTES)
    next_codex = candidate(name="sibling")
    next_claude = replace(second, account_ref="other")
    next_gemini = candidate("antigravity", name="sibling")
    decision = route(first, next_codex, second, next_claude, third, next_gemini)
    decision = decision.advance("model_not_found", attempted=True)
    assert decision.selected == second
    decision = decision.advance("exhausted", attempted=False)
    assert decision.selected == third
    decision = decision.advance("timeout", attempted=True)
    assert decision.candidates == (next_codex, next_claude, next_gemini)


@pytest.mark.parametrize(
    "changes",
    [
        {"is_enabled": False},
        {"is_active": False},
        {"is_active": "false"},
        {"is_executable": False},
        {"verification_status": "review_required"},
        {"retired_at": "2026-12-30"},
        {"capabilities": {"text"}},
        {"account_verified": False},
        {"account_verified": "unknown"},
        {"account_ref": " "},
        {"quota_group": ""},
        {"execution_backend": "litellm_proxy"},
        {"execution_backend": "claude_cli_relay"},
        {"billing_mode": "api_key"},
        {"billing_mode": None},
        {"execution_verified": False},
        {"execution_verified": "false"},
        {"execution_model_id": None},
        {"execution_model_id": ""},
        {"execution_model_id": "gpt-other"},
        {"alias_of": "gpt-different"},
        {"model_id": "gpt-first", "execution_model_id": "gpt-first", "provider": "openai"},
        {"model_id": "codex/gpt-first", "execution_model_id": "codex/gpt-first"},
        {"model_id": "claude-first", "execution_model_id": "claude-first"},
    ],
)
def test_a03_ineligible_origin_skipped_without_spending_attempt(changes):
    first, peer = replace(candidate(), **changes), candidate("anthropic")
    decision = route(first, peer, max_attempts=1)
    assert decision.candidates == (peer,)
    assert decision.state.attempts == 0
    assert route(first, peer, pinned=True).terminal


@pytest.mark.parametrize("name", ["claude-test", "gpt-test", "unknown", "gemini/test"])
def test_a03_antigravity_excludes_non_gemini_even_with_subscription_billing(name):
    row = candidate("antigravity", model_id=name, execution_model_id=name)
    assert route(row).terminal


def test_a03_gemini_alias_and_quota_group_must_agree():
    row = candidate("antigravity", model_id="neon-high", alias_of="gemini-first")
    assert route(row).selected == row
    assert route(replace(row, quota_group="Claude and GPT")).terminal
    assert route(replace(row, model_id="claude-test")).terminal


def test_a03_intersect_work_models_accounts_and_admin_rows():
    first, other, last = candidate(), candidate("anthropic"), candidate("antigravity")
    decision = route(
        first,
        other,
        last,
        allowed_models={other.model_key, last.model_key},
        allowed_accounts={first.account_key, last.account_key},
    )
    assert decision.candidates == (last,)
    assert route(first, other, allowed_models=set()).terminal
    assert route(first, other, allowed_accounts=set()).terminal
    assert route(first, other, origin=last.model_key).terminal


def test_a03_pin_is_provider_and_model_exact_even_for_aliases():
    first = candidate()
    alias = candidate(name="alias", execution_model_id=first.model_id, alias_of=first.model_id)
    peer = candidate("anthropic")
    pinned = route(first, alias, peer, pinned=True, origin=alias.model_key)
    assert pinned.candidates == (alias,)
    assert pinned.advance("timeout", attempted=True).terminal
    assert route(first, peer, pinned=True, allowed_models={peer.model_key}).terminal


@pytest.mark.parametrize(
    "changes",
    [
        {"tier": None},
        {"fallback_group": None},
        {"tier": None, "fallback_group": None},
        {"tier": " "},
        {"fallback_group": ""},
    ],
)
def test_a04_unknown_grade_allows_only_eligible_origin(changes):
    first, peer = candidate(**changes), candidate("anthropic", **changes)
    assert route(first, peer).candidates == (first,)
    assert route(replace(first, is_active=False), peer).terminal
    assert route(first, peer).advance("relay_error", attempted=True).terminal
    assert route(candidate(), peer).candidates == (candidate(),)


def test_a04_both_grade_fields_must_match_without_downgrade_or_default():
    first = candidate(tier="custom", fallback_group="only-this")
    peer = candidate("anthropic", tier="custom", fallback_group="only-this")
    wrong_group = replace(peer, fallback_group="different")
    lower = candidate("antigravity", tier="lower", fallback_group="only-this")
    assert route(first, wrong_group, lower, peer).candidates == (first, peer)
    assert route(first, wrong_group, lower).advance("timeout", attempted=True).terminal
    conflicting = replace(first, account_ref="second", tier="other")
    assert route(first, conflicting, peer).terminal


@pytest.mark.parametrize("code", ["quota_exhausted", "exhausted", "threshold_exceeded"])
def test_a03_quota_blocks_only_exact_provider_account_group(code):
    first = candidate()
    same_group = candidate(name="sibling")
    other_account = candidate(name="sibling", account_ref="other")
    independent = candidate(name="other", quota_group="independent")
    other_provider = candidate("anthropic")
    decision = route(first, same_group, other_account, independent, other_provider)
    rejected = decision.advance(code, attempted=False)
    assert rejected.state.attempts == 0
    assert rejected.candidates == (other_provider, other_account, independent)
    assert rejected.state.exhausted_groups == {first.quota_key}
    assert (
        route(first, same_group).advance(code, attempted=False).recovery_action == "wait_for_reset"
    )


@pytest.mark.parametrize("provider", ROUTES)
@pytest.mark.parametrize("code", ["model_not_found", "permanent_denial", "unsupported_model"])
def test_a05_permanent_denial_is_local_to_backend_account_and_execution(provider, code):
    first = candidate(provider)
    alias = candidate(
        provider,
        name="alias",
        execution_model_id=first.model_id.upper(),
        alias_of=first.model_id.upper(),
    )
    other_account = replace(first, account_ref="other")
    other_alias = replace(alias, account_ref="other")
    sibling = candidate(provider, name="sibling")
    initial = route(first, alias, other_alias, other_account, sibling)
    assert first.execution_key == (first.execution_backend, first.account_ref, first.model_id)
    assert alias.execution_key == first.execution_key
    assert initial.candidates == (first, other_account, sibling)
    switched = initial.advance(code, attempted=True)
    assert switched.candidates == (other_account, sibling)
    assert not switched.state.exhausted_groups
    assert switched.advance("timeout", attempted=True).candidates == (sibling,)
    assert route(first, alias).advance(code, attempted=True).terminal
    assert route(first, other_alias).advance(code, attempted=True).selected == other_alias
    assert (
        route(first, other_account, pinned=True).advance(code, attempted=True).selected
        == other_account
    )
    assert (
        route(first, other_account, allowed_accounts={first.account_key})
        .advance(code, attempted=True)
        .terminal
    )


@pytest.mark.parametrize(
    ("provider", "code", "safe_code", "outcome"),
    [
        ("codex", "model_not_found", "model_not_found", Outcome.MODEL_NOT_FOUND),
        ("codex", "alias_missing", "alias_missing", Outcome.PERMANENT_DENIAL),
        ("anthropic", "unsupported_model", "unsupported_model", Outcome.PERMANENT_DENIAL),
        ("codex", "model_unavailable", "model_unavailable", Outcome.PERMANENT_DENIAL),
        (
            "antigravity",
            "invalid model selection",
            "agy_invalid_model_selection",
            Outcome.PERMANENT_DENIAL,
        ),
        (
            "antigravity",
            "Invalid model selection",
            "agy_invalid_model_selection",
            Outcome.PERMANENT_DENIAL,
        ),
        (
            "antigravity",
            "agy_invalid_model_selection",
            "agy_invalid_model_selection",
            Outcome.PERMANENT_DENIAL,
        ),
        ("codex", "alias_lookup_unavailable", "alias_lookup_unavailable", Outcome.TRANSIENT_ERROR),
        ("codex", "alias_lookup_failed", "alias_lookup_failed", Outcome.TRANSIENT_ERROR),
    ],
)
def test_a05_original_cause_survives_later_transient_error(provider, code, safe_code, outcome):
    first = candidate(provider)
    alias = candidate(
        provider, name="alias", execution_model_id=first.model_id, alias_of=first.model_id
    )
    peer = candidate("anthropic" if provider != "anthropic" else "codex")
    attempted = not code.startswith("alias_")
    switched = route(first, alias, peer).advance(code, attempted=attempted)
    assert switched.candidates == (peer,)
    assert switched.state.attempts == int(attempted)
    final = switched.advance("timeout", attempted=True)
    assert final.terminal
    assert [entry.outcome for entry in final.state.history] == [outcome, Outcome.TRANSIENT_ERROR]
    assert [entry.code for entry in final.state.history] == [safe_code, "timeout"]
    assert [reason.code for reason in final.reasons[:2]] == [safe_code, "timeout"]
    transient = outcome == Outcome.TRANSIENT_ERROR
    assert final.recovery_action == ("retry_later" if transient else "check_model")
    assert final.recoverable is transient


def test_a05_transient_failure_deduplicates_aliases_only_on_attempted_account():
    first = candidate()
    alias = candidate(name="alias", execution_model_id=first.model_id, alias_of=first.model_id)
    sibling = candidate(name="sibling")
    other_account = replace(first, account_ref="other")
    result = route(first, alias, other_account, sibling).advance("timeout", attempted=True)
    assert result.candidates == (other_account, sibling)
    assert not result.state.exhausted_groups


@pytest.mark.parametrize("code", ["needs_login", "token_dead", "subscription_hold"])
def test_a03_account_rejection_skips_only_that_account_without_a_call(code):
    first = candidate()
    sibling = candidate(name="sibling", quota_group="independent")
    other_account = replace(first, account_ref="other")
    peer = candidate("anthropic")
    decision = route(first, sibling, other_account, peer, max_attempts=1).advance(
        code, attempted=False
    )
    assert decision.candidates == (peer, other_account)
    assert decision.state.history[0].outcome == Outcome.ACCOUNT_UNAVAILABLE
    assert decision.reasons[0].code == code
    assert decision.state.attempts == 0
    assert decision.advance("valid_verdict", attempted=True).state.attempts == 1
    decision = route(first, sibling, other_account).advance(code, attempted=False)
    assert decision.candidates == (other_account,)
    assert not decision.state.exhausted_groups
    assert decision.state.attempts == 0
    final = route(first, sibling).advance(code, attempted=False)
    assert final.terminal and final.recovery_action == "check_account"
    assert not final.recoverable


def test_a04_temporary_rate_limit_is_distinct_from_exhaustion():
    first = candidate()
    sibling = candidate(name="sibling")
    other = replace(first, account_ref="other")
    limited = route(first, sibling, other).advance("provider_rate_limited", attempted=False)
    assert limited.candidates == (other,)
    assert not limited.state.exhausted_groups
    assert limited.state.history[0].outcome == Outcome.RATE_LIMITED
    assert limited.reasons[0].code == "provider_rate_limited"
    final = route(first, sibling).advance("provider_rate_limited", attempted=False)
    assert final.terminal and final.recoverable
    assert final.recovery_action == "retry_later"


@pytest.mark.parametrize("code", ["token_dead", "subscription_hold"])
def test_a03_quota_account_rejection_is_always_preflight(code):
    first = candidate()
    peer = candidate("anthropic")
    decision = route(first, peer, max_attempts=1).advance(code, attempted=True)
    assert decision.selected == peer
    assert decision.state.history[0].attempted is False
    assert decision.state.attempts == 0


@pytest.mark.parametrize(
    ("priority", "weekly", "five_hour", "expected"),
    [
        ("normal", 79.9, 10, "ok"),
        ("normal", 80, 10, "threshold_exceeded"),
        ("important", 10, 94.9, "ok"),
        ("important", 10, 95, "threshold_exceeded"),
        ("p0", 99.9, 10, "ok"),
        ("p0", 100, 10, "exhausted"),
        ("normal", None, 10, "missing_required_window:weekly"),
        ("normal", 10, None, "short_window_unconfirmed"),
        ("normal", None, None, "observation_missing"),
    ],
)
def test_a04_quota_window_boundaries_and_missing_evidence(priority, weekly, five_hour, expected):
    first = candidate()
    now = datetime(2026, 12, 30, tzinfo=UTC)
    windows = [
        quota.WindowObservation(period, used)
        for period, used in (("weekly", weekly), ("five-hour", five_hour))
        if used is not None
    ]
    obs = quota.AccountObservation(
        provider=first.provider,
        account_ref=first.account_ref,
        observed_at=now,
        groups={first.quota_group: windows},
    )
    evaluation = quota._evaluate_account_observation(
        obs, provider=first.provider, group=first.quota_group, priority=priority, now=now
    )
    assert evaluation.reason == expected
    initial = route(first, max_attempts=1)
    if evaluation.eligible:
        assert initial.selected == first
        return
    final = initial.advance(evaluation.reason, attempted=False)
    assert final.terminal and final.recoverable and final.state.attempts == 0
    assert final.reasons[0].code == expected
    if expected in {"threshold_exceeded", "exhausted"}:
        assert final.state.exhausted_groups == {first.quota_key}
        assert final.recovery_action == "wait_for_reset"
    else:
        assert not final.state.exhausted_groups
        assert final.recovery_action == "refresh_usage"


def test_a05_preflight_skips_are_free_and_limit_counts_only_real_calls():
    first, second, third = candidate(), candidate("anthropic"), candidate("antigravity")
    initial = route(first, second, third, max_attempts=1)
    after_skip = initial.advance("observation_expired", attempted=False)
    assert after_skip.selected == second
    assert after_skip.state.attempts == 0
    limited = after_skip.advance("timeout", attempted=True)
    assert limited.terminal and limited.reason == "attempt_limit"
    assert limited.state.attempts == 1
    assert route(first, max_attempts=0).terminal
    with pytest.raises(ValueError):
        route(first, max_attempts=-1)


@pytest.mark.parametrize(
    ("code", "action", "recoverable"),
    [
        ("quota_exhausted", "wait_for_reset", True),
        ("model_not_found", "check_model", False),
        ("permanent_denial", "check_model", False),
        ("needs_login", "check_account", False),
        ("observation_missing", "refresh_usage", True),
        ("relay_error", "retry_later", True),
    ],
)
def test_a10_exhaustion_has_safe_reason_action_and_recoverability(code, action, recoverable):
    first = candidate()
    final = route(first).advance(code, attempted=True)
    assert final.terminal and final.selected is None
    assert final.reason == "candidates_exhausted"
    assert final.recovery_action == action
    assert final.recoverable is recoverable
    assert final.reasons[0].code == code
    assert first.account_ref not in repr(final)
    assert first.model_id not in repr(final)


@pytest.mark.parametrize(
    "stop",
    [
        Outcome.WRITE,
        Outcome.PARTIAL_RESPONSE,
        Outcome.CANCELLED,
        Outcome.UNKNOWN_RESULT,
        Outcome.OWNERSHIP_LOST,
        Outcome.VALID_VERDICT,
    ],
)
@pytest.mark.parametrize("code", ["quota_exhausted", "token_dead", "subscription_hold"])
def test_a10_stop_precedes_errors_and_attempt_limit_and_is_sticky(stop, code):
    initial = route(candidate(), candidate("antigravity"), max_attempts=1)
    attempted = code == "quota_exhausted"
    final = initial.advance(code, attempted=attempted, stop=stop)
    assert final.terminal and final.reason == stop.value
    assert not final.recoverable
    assert final.state.attempts == int(attempted)
    assert final.reasons[0].code == stop.value
    assert final.advance("timeout", attempted=True) is final
    assert decide_route(initial.request, final.state) == final


@pytest.mark.parametrize(
    "code",
    [
        "private-provider-detail",
        "model_not_found: private-provider-detail",
        "invalid model selection",
        None,
    ],
)
def test_a10_unknown_error_and_unrecognized_provider_are_masked(code):
    secret = "private-provider-detail"
    first = candidate()
    invalid = replace(candidate("anthropic"), provider=secret)
    initial = route(first, invalid)
    final = initial.advance(code, attempted=True)
    assert final.terminal and final.reason == "unknown_result"
    assert final.reasons[0].code == "unknown_result"
    assert secret not in repr(initial) + repr(final) + repr(final.state.history)
    assert first.account_ref not in repr(final.state.history)


@pytest.mark.parametrize("code", ["private-provider-detail", "alias_missing", "valid_verdict"])
def test_a10_injected_history_rejects_raw_or_inconsistent_codes(code):
    with pytest.raises(ValueError, match="^invalid attempt code$"):
        Attempt(candidate(), Outcome.TRANSIENT_ERROR, True, code=code)


def test_inputs_are_snapshots_and_state_is_request_local():
    capabilities = {"text"}
    first = candidate(capabilities=capabilities)
    rows = [first]
    models = [list(first.model_key)]
    accounts = [list(first.account_key)]
    decision = route(
        first,
        candidates=rows,
        allowed_models=models,
        allowed_accounts=accounts,
        required_capabilities=capabilities,
    )
    capabilities.add("tools")
    rows.clear()
    models[0].clear()
    accounts[0].clear()
    assert decide_route(decision.request) == decision
    assert first.capabilities == {"text"}
    final = decision.advance("cancelled", attempted=False)
    assert final.state.attempts == 0
    assert decision.state.history == ()
    for item, field in [
        (first, "tier"),
        (decision.request, "pinned"),
        (final.state, "history"),
        (final.state.history[0], "attempted"),
        (final, "reason"),
        (final.reasons[0], "code"),
    ]:
        with pytest.raises(FrozenInstanceError):
            setattr(item, field, None)
    with pytest.raises(ValueError):
        decide_route(
            decision.request, AttemptState([Attempt(candidate("anthropic"), Outcome.WRITE, True)])
        )
