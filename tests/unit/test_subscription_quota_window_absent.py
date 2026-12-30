"""Provider responses with an explicitly unreported five-hour quota."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.services import subscription_quota as quota

NOW = datetime(2026, 12, 30, 17, 29, tzinfo=UTC)
SAMPLED = NOW - timedelta(seconds=15)
WEEKLY_RESET = NOW + timedelta(days=3)
SHORT_RESET = NOW + timedelta(hours=2)
CODEX_KEY = "CODEX_OAUTH_MAIN"
MODELS = {"anthropic": "claude-sonnet-4-6", "codex": "gpt-5.3-codex", "antigravity": "gemini-neon"}


def anthropic(weekly=10, *, short=None, sampled=SAMPLED, **status):
    if short is None:
        short = {"used_percent": None, "reset_at": None}
    slot = {
        "slot": "2",
        "sampled_at": sampled,
        "unified_status": "allowed",
        "primary": short,
        "secondary": {"used_percent": weekly, "reset_at": WEEKLY_RESET},
        **status,
    }
    return quota.adapt_anthropic_observations(
        [{"key_name": "ANTHROPIC_AUTH_TOKEN_2", "is_active": True}],
        [slot],
        bindings={"slot2": {"bound": True, "needs_login": False}},
        now=NOW,
    )


def codex(weekly=67, *, short=None, sampled=SAMPLED, **status):
    if short is None:
        short = {"used_percent": None, "window_minutes": None, "resets_at_epoch": None}
    limit = {
        "limit_id": "codex",
        "primary": {
            "used_percent": weekly,
            "window_minutes": 10080,
            "resets_at_epoch": int(WEEKLY_RESET.timestamp()),
        },
        "secondary": short,
    }
    account = {"key_name": CODEX_KEY, "ok": True, "limits": [limit], **status}
    return quota.adapt_codex_observations(
        [{"key_name": CODEX_KEY, "is_active": True}],
        bindings={CODEX_KEY: {"account": CODEX_KEY, "bound": True, "needs_login": False}},
        relay_usage={"fetched_at": sampled.timestamp() if sampled else None, "accounts": [account]},
        now=NOW,
    )


async def reserve(observations, *, priority="normal", dry_run=False):
    provider = observations[0].provider
    source = AsyncMock()
    source.fetch.return_value = observations
    store = quota.InMemoryReservationStore()
    manager = quota.SubscriptionQuotaManager(observation_provider=source, store=store, clock=lambda: NOW)
    result = await manager.reserve_subscription(
        provider=provider, model_id=MODELS[provider], request_id="patrol", priority=priority, dry_run=dry_run
    )
    if dry_run or not result["allowed"]:
        assert store.write_count == 0
    return result


@pytest.mark.parametrize(
    "observe,account,weekly",
    [(anthropic, "anthropic:slot2", 10), (codex, "codex:CODEX_OAUTH_MAIN", 67)],
)
async def test_patrol_accepts_explicitly_unreported_window(observe, account, weekly, caplog):
    caplog.set_level("INFO", logger=quota.__name__)
    result = await reserve(observe())
    assert result["allowed"], result["reason"]
    assert result["account_ref"] == account
    assert result["used_pct"] == weekly
    assert result["reservation_id"]
    provider = account.split(":")[0]
    assert [r.getMessage() for r in caplog.records if r.name == quota.__name__] == [
        f"subscription_quota.weekly_only account={account} provider={provider} weekly_pct={weekly}"
    ]


async def test_anthropic_tracker_shape_dry_run():
    observations = anthropic(short={
        "used_percent": None, "resets_at": None, "window_minutes": 300,
        "last_reset_at": None, "reset_elapsed": False, "estimated_after_reset": False,
    })
    result = await reserve(observations, dry_run=True)
    assert result["allowed"] and result["used_pct"] == 10
    assert result["reservation_id"] is None


@pytest.mark.parametrize("observe", [anthropic, codex])
@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"state": "unknown"}, "account_state_unknown"),
        ({"auth_error": "bindings_unavailable"}, "bindings_unavailable"),
        ({"manual_disabled": True}, "account_inactive"),
        ({"needs_login": True}, "needs_login"),
        ({"binding_mismatch": True}, "account_mismatch"),
        ({"subscription_hold": True}, "subscription_hold"),
        ({"token_alive": False}, "token_dead"),
        ({"rate_limited_until": SHORT_RESET}, "provider_rate_limited"),
        ({"explicit_exhausted": True}, "exhausted"),
    ],
)
async def test_account_rejections_take_precedence(observe, changes, reason):
    result = await reserve([replace(observe()[0], **changes)], priority="p0")
    assert not result["allowed"]
    assert result["reason"] == reason


@pytest.mark.parametrize("observe", [anthropic, codex])
async def test_active_short_window_survives_observation_refresh(observe):
    prior = {"used_percent": 90, "window_minutes": 300}
    if observe is anthropic:
        prior["resets_at"] = SHORT_RESET
    else:
        prior["resets_at_epoch"] = int(SHORT_RESET.timestamp())
    first = observe(short=prior, sampled=SAMPLED - timedelta(seconds=40))
    source = AsyncMock()
    source.fetch.side_effect = [first, observe()]
    manager = quota.SubscriptionQuotaManager(
        observation_provider=source, store=quota.InMemoryReservationStore(), clock=lambda: NOW,
    )
    provider = first[0].provider
    request = {"provider": provider, "model_id": MODELS[provider], "request_id": "patrol"}
    assert (await manager.reserve_subscription(**request))["reason"] == "threshold_exceeded"
    manager.invalidate_cache(provider)
    result = await manager.reserve_subscription(**request)
    assert result["reason"] == "threshold_exceeded"
    assert result["used_pct"] == 90


@pytest.mark.parametrize("prior_used,age,reset,reason", [
    (None, 60, SHORT_RESET, "reserved"),
    (90, 60, SHORT_RESET, "threshold_exceeded"),
    (90, 301, SHORT_RESET, "observation_expired"),
    (90, 60, NOW - timedelta(seconds=5), "measurement_required_after_reset"),
])
async def test_anthropic_cold_start_checks_existing_active_window(monkeypatch, prior_used, age, reset, reason):
    from app.core import auth_provider, db_pool
    from app.services import account_primary, oauth_usage_tracker

    pool = AsyncMock()
    pool.acquire = lambda: pool
    pool.__aenter__.return_value.fetch.return_value = [
        {"key_name": "ANTHROPIC_AUTH_TOKEN_2", "is_active": True}
    ]
    pool.fetch.return_value = [] if prior_used is None else [{
        "account_slot": "2",
        "fetched_at": NOW - timedelta(seconds=age),
        "five_hour_utilization": prior_used,
        "five_hour_resets_at": reset,
    }]
    monkeypatch.setattr(db_pool, "get_pool", lambda: pool)
    monkeypatch.setattr(auth_provider, "get_oauth_key_records_async", AsyncMock(return_value=[]))
    monkeypatch.setattr(account_primary, "relay_slot_subscriptions", AsyncMock(return_value={}))
    monkeypatch.setattr(oauth_usage_tracker, "get_slot_usage_all", AsyncMock(return_value=[{
        "slot": "2",
        "sampled_at": SAMPLED.isoformat(),
        "primary": {"used_percent": None, "resets_at": None, "window_minutes": 300},
        "secondary": {"used_percent": 10, "resets_at": WEEKLY_RESET.isoformat()},
    }]))
    provider = quota.DefaultObservationProvider()
    monkeypatch.setattr(provider, "_fetch_bindings", AsyncMock(return_value={
        "slot2": {"bound": True, "needs_login": False}
    }))
    observations = await provider.fetch("anthropic", now=NOW)
    assert pool.fetch.await_args.args[1:] == (["2"], SAMPLED)
    result = await reserve(observations)
    assert result["reason"] == reason


@pytest.mark.parametrize("observe", [anthropic, codex])
async def test_log_excludes_credentials_and_addresses(observe, caplog):
    caplog.set_level("INFO", logger=quota.__name__)
    ref = f"{observe.__name__}:sk-ant-oat01-example@example.test"
    result = await reserve([replace(observe()[0], account_ref=ref)])
    assert result["allowed"]
    assert "account=redacted" in caplog.text
    assert "sk-ant-" not in caplog.text and "@example.test" not in caplog.text


@pytest.mark.parametrize("observe", [anthropic, codex])
@pytest.mark.parametrize(
    "priority,weekly,reason",
    [
        ("normal", 80, "threshold_exceeded"),
        ("normal", 81.1, "threshold_exceeded"),
        ("normal", 100, "exhausted"),
        ("important", 95, "threshold_exceeded"),
        ("p0", 100, "exhausted"),
    ],
)
async def test_weekly_thresholds(observe, priority, weekly, reason):
    result = await reserve(observe(weekly), priority=priority)
    assert not result["allowed"]
    assert result["reason"] == reason
    assert result["used_pct"] == weekly


@pytest.mark.parametrize("observe", [anthropic, codex])
@pytest.mark.parametrize("weekly", [None, True, "10", -1, 101, float("nan")])
async def test_invalid_weekly_usage_blocks(observe, weekly):
    assert not (await reserve(observe(weekly)))["allowed"]


@pytest.mark.parametrize("observe", [anthropic, codex])
@pytest.mark.parametrize("sampled", [None, NOW - timedelta(seconds=301), NOW + timedelta(seconds=1)])
async def test_fresh_observation_required(observe, sampled):
    assert not (await reserve(observe(sampled=sampled)))["allowed"]


@pytest.mark.parametrize("observe", [anthropic, codex])
async def test_stale_observation_blocks(observe):
    assert not (await reserve(observe(stale=True)))["allowed"]


@pytest.mark.parametrize("status,reason", [
    ({"unified_status": "rejected"}, "exhausted"),
    ({"token_alive": False}, "token_dead"),
    ({"last_resort": True, "enabled": False}, "last_resort_disabled"),
    ({"ok": False}, "slot_usage_unavailable"),
])
async def test_anthropic_raw_rejections(status, reason):
    assert (await reserve(anthropic(**status)))["reason"] == reason


@pytest.mark.parametrize("status", [{"ok": False}, {"error": "unavailable"}, {"parse_warning": "bad"}])
async def test_codex_unsuccessful_response_blocks(status):
    assert (await reserve(codex(**status)))["reason"] == "observation_missing"


@pytest.mark.parametrize(
    "short",
    [
        {},
        {"used_percent": None},
        {"reset_at": None},
        {"window_minutes": 300},
        {"used_percent": 5, "reset_at": None},
        {"used_percent": None, "reset_at": SHORT_RESET},
        {"used_percent": "bad", "reset_at": None},
        {"used_percent": None, "reset_at": "bad"},
        {"used_percent": None, "reset_at": None, "stale": True},
        {"used_percent": None, "reset_at": None, "disabled": True},
        {"used_percent": None, "reset_at": None, "reset_elapsed": True},
        {"used_percent": None, "reset_at": None, "last_reset_at": NOW},
        {"used_percent": None, "reset_at": None, "last_reset_at": "bad"},
        {"used_percent": None, "reset_at": None, "collected_at": SAMPLED - timedelta(seconds=1)},
    ],
)
async def test_anthropic_partial_or_invalid_window_blocks(short):
    assert not (await reserve(anthropic(short=short)))["allowed"]


@pytest.mark.parametrize(
    "short",
    [
        {},
        {"used_percent": None, "window_minutes": None},
        {"used_percent": None, "resets_at_epoch": None},
        {"window_minutes": None, "resets_at_epoch": None},
        {"used_percent": 5, "window_minutes": None, "resets_at_epoch": None},
        {"used_percent": 5, "window_minutes": 300, "resets_at_epoch": None},
        {"used_percent": None, "window_minutes": None, "resets_at_epoch": SHORT_RESET.timestamp()},
        {"used_percent": None, "window_minutes": 300, "resets_at_epoch": None},
        {"used_percent": "bad", "window_minutes": None, "resets_at_epoch": None},
        {"used_percent": None, "window_minutes": None, "resets_at_epoch": "bad"},
        {"used_percent": None, "window_minutes": "bad", "resets_at_epoch": None},
        {"used_percent": None, "window_minutes": None, "resets_at_epoch": None, "stale": True},
        {"used_percent": None, "window_minutes": None, "resets_at_epoch": None, "reset_elapsed": True},
    ],
)
async def test_codex_partial_or_invalid_window_blocks(short):
    assert not (await reserve(codex(short=short)))["allowed"]


@pytest.mark.parametrize("observe", [anthropic, codex])
async def test_weekly_reset_requires_new_measurement(observe):
    reset = NOW - timedelta(seconds=5)
    if observe is anthropic:
        observations = observe(secondary={"used_percent": 10, "reset_at": reset})
    else:
        observations = observe(limits=[{
            "limit_id": "codex",
            "primary": {"used_percent": 67, "window_minutes": 10080, "resets_at_epoch": reset.timestamp()},
            "secondary": {"used_percent": None, "window_minutes": None, "resets_at_epoch": None},
        }])
    result = await reserve(observations)
    assert not result["allowed"]
    assert result["reason"] == "measurement_required_after_reset"


@pytest.mark.parametrize("observe", [anthropic, codex])
async def test_missing_response_blocks(observe):
    observations = observe(primary=None, secondary=None) if observe is anthropic else observe(limits=[])
    assert (await reserve(observations))["reason"] == "observation_missing"


async def test_antigravity_still_requires_both_windows():
    def observation(short):
        return [quota.AccountObservation(
            provider="antigravity", account_ref="antigravity:host", observed_at=SAMPLED,
            groups={"Gemini": [quota.WindowObservation("weekly", 81.1), quota.WindowObservation("five-hour", short)]},
        )]

    assert (await reserve(observation(None)))["reason"] == "short_window_unconfirmed"
    assert (await reserve(observation(3.8)))["reason"] == "threshold_exceeded"


@pytest.mark.parametrize("value", [0, 0.0, Decimal("0.00")])
async def test_anthropic_zero_and_null_tracker_windows_are_equivalent(value, caplog):
    from app.services.oauth_usage_tracker import _effective_usage_window

    caplog.set_level("INFO", logger=quota.__name__)
    source = AsyncMock()
    source.fetch.side_effect = [anthropic(short={**_effective_usage_window(v, None, 300, now=NOW), "used_percent": v})
                                for v in (None, value, None, value)]
    manager = quota.SubscriptionQuotaManager(
        observation_provider=source, store=quota.InMemoryReservationStore(), clock=lambda: NOW,
    )
    for i in range(4):
        manager.invalidate_cache("anthropic")
        result = await manager.reserve_subscription(
            provider="anthropic", model_id=MODELS["anthropic"], request_id=f"alternating-{i}",
        )
        assert result["allowed"] and result["used_pct"] == 10
        await manager.finish_subscription(reservation_id=result["reservation_id"], outcome="cancelled")
    assert len([r for r in caplog.records if "subscription_quota.weekly_only" in r.getMessage()]) == 4


async def test_anthropic_zero_preserves_prior_short_window():
    from app.services.oauth_usage_tracker import _effective_usage_window

    source = AsyncMock()
    source.fetch.side_effect = [
        anthropic(short=_effective_usage_window(90, SHORT_RESET, 300, now=NOW),
                  sampled=SAMPLED - timedelta(seconds=40)),
        anthropic(short=_effective_usage_window(0.0, None, 300, now=NOW)),
    ]
    manager = quota.SubscriptionQuotaManager(
        observation_provider=source, store=quota.InMemoryReservationStore(), clock=lambda: NOW,
    )
    request = {"provider": "anthropic", "model_id": MODELS["anthropic"], "request_id": "prior"}
    assert (await manager.reserve_subscription(**request))["reason"] == "threshold_exceeded"
    manager.invalidate_cache("anthropic")
    result = await manager.reserve_subscription(**request)
    assert result["reason"] == "threshold_exceeded" and result["used_pct"] == 90


@pytest.mark.parametrize("changes", [
    {"reset_elapsed": True}, {"estimated_after_reset": True},
    {"last_reset_at": (SAMPLED - timedelta(seconds=1)).isoformat()},
    {"stale": True}, {"disabled": True},
    {"collected_at": SAMPLED - timedelta(seconds=1)}, {"window_minutes": 301},
    {"used_percent": 1}, {"used_percent": True}, {"used_percent": "0"},
    {"used_percent": -1}, {"used_percent": float("nan")},
])
async def test_anthropic_zero_unreported_rejects_invalid_evidence(changes):
    from app.services.oauth_usage_tracker import _effective_usage_window

    short = _effective_usage_window(0.0, None, 300, now=NOW)
    short.update(changes)
    assert not (await reserve(anthropic(short=short)))["allowed"]


async def test_anthropic_tracker_elapsed_reset_zero_is_not_unreported():
    from app.services.oauth_usage_tracker import _effective_usage_window

    short = _effective_usage_window(90, NOW - timedelta(seconds=5), 300, now=NOW)
    assert short["used_percent"] == 0.0 and short["resets_at"] is None
    assert (await reserve(anthropic(short=short)))["reason"] == "measurement_required_after_reset"
