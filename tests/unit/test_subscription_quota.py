"""Unit tests for app.services.subscription_quota.

Covers:
- Common contract (reserve_subscription / finish_subscription) & input validation
- Priority thresholds before/after boundaries (80% / 95% / 100% + explicit exhaustion)
- Provider rate-limit precedence
- Original-timestamp expiration (AGY 180s, Anthropic/Codex 300s) & post-reset measurement
- Single refresh-on-invalid & no per-call network/provider fetch when cached
- AGY Gemini alias/effort sharing (Neon/Helium/Hydrogen), Claude and GPT exclusion,
  and no remaining->used double conversion
- Claude slot2 100% + empty slot 0% simultaneous reception keeps exhaustion
- Codex weekly 52% with unconfirmed short-term window holds normal auto routing
- Account & provider isolation
- 24-way concurrent race for the last 1 slot (both headroom and unknown-cap)
- request_id deduplication & conflict rejection
- Settlement: cancelled immediate release, consumed/uncertain hold until newer observation, TTL expiry
- dry_run=True zero-write guarantee (both InMemory and RedisReservationStore)
- Store error fail-closed behavior
"""
from __future__ import annotations

import asyncio
import json
import secrets
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.core.agy_quota import _antigravity_usage
from app.services.subscription_quota import (
    _LUA_TRY_RESERVE,
    AccountObservation,
    DefaultObservationProvider,
    InMemoryReservationStore,
    RedisReservationStore,
    SubscriptionQuotaManager,
    WindowObservation,
    adapt_anthropic_observations,
    adapt_antigravity_observation,
    adapt_codex_observations,
    configure_default_manager,
    finish_subscription,
    reserve_subscription,
)


@pytest.fixture
def isolated_llm_keys_auth(monkeypatch: pytest.MonkeyPatch):
    """Function-scoped auth isolation for tests exercising app.api.llm_keys helpers.

    Supplies an ephemeral JWT_SECRET_KEY only when app.auth is not yet imported,
    and removes any modules imported during the test so auth state/env never leaks.
    """
    tracked_modules = ("app.api.llm_keys", "app.auth")
    preloaded = {name: sys.modules.get(name) for name in tracked_modules}
    if preloaded["app.auth"] is None:
        monkeypatch.setenv("JWT_SECRET_KEY", secrets.token_hex(32))
    try:
        yield
    finally:
        for name in tracked_modules:
            if preloaded[name] is None:
                sys.modules.pop(name, None)


class _Clock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> datetime:
        self.now = self.now + timedelta(seconds=seconds)
        return self.now


class _MockObservationProvider:
    def __init__(self, observations_by_provider: dict[str, list[AccountObservation]] | None = None) -> None:
        self.data: dict[str, list[AccountObservation]] = dict(observations_by_provider or {})
        self.sequence: dict[str, list[list[AccountObservation]]] = {}
        self.calls: list[str] = []

    async def fetch(self, provider: str, *, now: datetime) -> list[AccountObservation]:
        self.calls.append(provider)
        seq = self.sequence.get(provider)
        if seq:
            return seq.pop(0)
        return list(self.data.get(provider, []))


def _make_obs(
    *,
    provider: str,
    account_ref: str,
    group: str,
    weekly_used: float | None,
    five_hour_used: float | None,
    observed_at: datetime,
    priority: int = 1,
    state: str = "ok",
    rate_limited_until: datetime | None = None,
    explicit_exhausted: bool = False,
    stale: bool = False,
    reset_at: datetime | None = None,
    reset_elapsed: bool = False,
    estimated_after_reset: bool = False,
    last_reset_at: datetime | None = None,
) -> AccountObservation:
    windows: list[WindowObservation] = []
    if weekly_used is not None:
        windows.append(
            WindowObservation(
                period="weekly",
                used_percent=weekly_used,
                collected_at=observed_at,
                stale=stale,
                reset_at=reset_at,
                reset_elapsed=reset_elapsed,
                estimated_after_reset=estimated_after_reset,
                last_reset_at=last_reset_at,
                explicit_exhausted=explicit_exhausted or weekly_used >= 100.0,
            )
        )
    if five_hour_used is not None:
        windows.append(
            WindowObservation(
                period="five-hour",
                used_percent=five_hour_used,
                collected_at=observed_at,
                stale=stale,
                reset_at=reset_at,
                reset_elapsed=reset_elapsed,
                estimated_after_reset=estimated_after_reset,
                last_reset_at=last_reset_at,
                explicit_exhausted=explicit_exhausted or five_hour_used >= 100.0,
            )
        )
    return AccountObservation(
        provider=provider,
        account_ref=account_ref,
        priority=priority,
        state=state,
        rate_limited_until=rate_limited_until,
        explicit_exhausted=explicit_exhausted,
        groups={group: windows} if windows else {},
        observed_at=observed_at,
        source="mock",
    )


def _raw_agy_binding(
    *,
    now: datetime,
    age_seconds: float = 10.0,
    gemini_weekly_rem: float = 30.0,
    gemini_5h_rem: float = 40.0,
    cg_weekly_rem: float = 100.0,
    cg_5h_rem: float = 100.0,
    account: str = "agy-user@example.com",
    quota_account: str | None = None,
    usage_status: str = "available",
) -> dict[str, Any]:
    collected = (now - timedelta(seconds=age_seconds)).isoformat()
    return {
        "target": "antigravity:host",
        "bound": True,
        "needs_login": False,
        "account": account,
        "quota_account": quota_account if quota_account is not None else account,
        "usage_status": usage_status,
        "usage_source": "agy_cli_usage",
        "usage_collected_at": collected,
        "groups": [
            {
                "name": "Gemini",
                "models": ["gemini-3.8-flash-medium", "gemini-neon-high", "gemini-helium-low"],
                "windows": [
                    {"period": "weekly", "remaining_percent": gemini_weekly_rem},
                    {"period": "five-hour", "remaining_percent": gemini_5h_rem},
                ],
            },
            {
                "name": "Claude and GPT",
                "models": ["claude-opus-4-6-thinking", "claude-sonnet-4-6", "gpt-5.3-codex"],
                "windows": [
                    {"period": "weekly", "remaining_percent": cg_weekly_rem},
                    {"period": "five-hour", "remaining_percent": cg_5h_rem},
                ],
            },
        ],
    }


# ── 1. Common contract & input validation ────────────────────────────────────


@pytest.mark.asyncio
async def test_common_contract_module_entrypoints_and_validation():
    clock = _Clock()
    store = InMemoryReservationStore()
    provider = _MockObservationProvider(
        {
            "antigravity": [
                _make_obs(
                    provider="antigravity",
                    account_ref="antigravity:host",
                    group="Gemini",
                    weekly_used=20.0,
                    five_hour_used=15.0,
                    observed_at=clock.now,
                )
            ]
        }
    )
    mgr = SubscriptionQuotaManager(observation_provider=provider, store=store, clock=clock)
    configure_default_manager(mgr)
    try:
        res = await reserve_subscription(
            provider="antigravity",
            model_id="gemini-neon-high",
            request_id="req-contract-1",
            priority="normal",
            dry_run=False,
        )
        assert set(res.keys()) == {"allowed", "reason", "used_pct", "reservation_id", "account_ref", "group"}
        assert res["allowed"] is True
        assert res["used_pct"] == 20.0
        assert res["reservation_id"]
        assert res["account_ref"] == "antigravity:host"
        assert res["group"] == "Gemini"

        await finish_subscription(reservation_id=res["reservation_id"], outcome="cancelled")

        # Non-subscription provider blocked
        bad_provider = await reserve_subscription(
            provider="openai", model_id="gpt-5", request_id="req-bad-prov"
        )
        assert bad_provider["allowed"] is False and bad_provider["reason"] == "unsupported_provider"

        # Prefixed model_id blocked
        prefixed = await reserve_subscription(
            provider="antigravity", model_id="antigravity/gemini-neon-high", request_id="req-prefixed"
        )
        assert prefixed["allowed"] is False and prefixed["reason"] == "invalid_model_id"

        # Invalid priority blocked
        bad_prio = await reserve_subscription(
            provider="antigravity", model_id="gemini-neon-high", request_id="req-bad-prio", priority="urgent"
        )
        assert bad_prio["allowed"] is False and bad_prio["reason"] == "invalid_priority"

        # Invalid outcome raises ValueError
        with pytest.raises(ValueError):
            await finish_subscription(reservation_id="res-1", outcome="invalid")
    finally:
        configure_default_manager(None)


# ── 2. Threshold boundaries (before/after) & provider limit precedence ───────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "priority,used_pct,expected_allowed,expected_reason",
    [
        ("normal", 79.9, True, "reserved"),
        ("normal", 80.0, False, "threshold_exceeded"),
        ("important", 94.9, True, "reserved"),
        ("important", 95.0, False, "threshold_exceeded"),
        ("p0", 99.9, True, "reserved"),
        ("p0", 100.0, False, "exhausted"),
    ],
)
async def test_priority_threshold_boundaries(priority, used_pct, expected_allowed, expected_reason):
    clock = _Clock()
    store = InMemoryReservationStore()
    provider = _MockObservationProvider(
        {
            "anthropic": [
                _make_obs(
                    provider="anthropic",
                    account_ref="anthropic:slot1",
                    group="claude",
                    weekly_used=used_pct,
                    five_hour_used=10.0,
                    observed_at=clock.now,
                )
            ]
        }
    )
    mgr = SubscriptionQuotaManager(observation_provider=provider, store=store, clock=clock)
    res = await mgr.reserve_subscription(
        provider="anthropic",
        model_id="claude-sonnet-4-6",
        request_id=f"req-{priority}-{used_pct}",
        priority=priority,
    )
    assert res["allowed"] is expected_allowed
    assert res["reason"] == expected_reason
    assert res["used_pct"] == used_pct


@pytest.mark.asyncio
async def test_provider_rate_limit_and_explicit_exhaustion_override_p0():
    clock = _Clock()
    store = InMemoryReservationStore()
    # Low usage (15%) but provider rate_limited_until is in the future -> blocked even for p0
    provider = _MockObservationProvider(
        {
            "anthropic": [
                _make_obs(
                    provider="anthropic",
                    account_ref="anthropic:slot1",
                    group="claude",
                    weekly_used=15.0,
                    five_hour_used=10.0,
                    observed_at=clock.now,
                    rate_limited_until=clock.now + timedelta(minutes=5),
                )
            ]
        }
    )
    mgr = SubscriptionQuotaManager(observation_provider=provider, store=store, clock=clock)
    res = await mgr.reserve_subscription(
        provider="anthropic", model_id="claude-opus-4-6", request_id="req-rl-p0", priority="p0"
    )
    assert res["allowed"] is False
    assert res["reason"] == "provider_rate_limited"

    # Explicit exhaustion with low number -> blocked even for p0
    provider.data["anthropic"] = [
        _make_obs(
            provider="anthropic",
            account_ref="anthropic:slot1",
            group="claude",
            weekly_used=50.0,
            five_hour_used=50.0,
            observed_at=clock.now,
            explicit_exhausted=True,
        )
    ]
    mgr.invalidate_cache()
    res2 = await mgr.reserve_subscription(
        provider="anthropic", model_id="claude-opus-4-6", request_id="req-exh-p0", priority="p0"
    )
    assert res2["allowed"] is False
    assert res2["reason"] == "exhausted"


# ── 3. Expiration boundaries (180s AGY / 300s others) & post-reset ───────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider_name,model_id,group,age_ok,age_expired",
    [
        ("antigravity", "gemini-neon-high", "Gemini", 180.0, 180.1),
        ("anthropic", "claude-sonnet-4-6", "claude", 300.0, 300.1),
        ("codex", "gpt-5.3-codex", "codex", 300.0, 300.1),
    ],
)
async def test_expiration_exact_boundaries(provider_name, model_id, group, age_ok, age_expired):
    clock = _Clock()
    store = InMemoryReservationStore()
    obs_ok = _make_obs(
        provider=provider_name,
        account_ref=f"{provider_name}:acct1",
        group=group,
        weekly_used=25.0,
        five_hour_used=20.0,
        observed_at=clock.now - timedelta(seconds=age_ok),
    )
    provider = _MockObservationProvider({provider_name: [obs_ok]})
    mgr = SubscriptionQuotaManager(observation_provider=provider, store=store, clock=clock)

    res_ok = await mgr.reserve_subscription(
        provider=provider_name, model_id=model_id, request_id=f"req-ok-{provider_name}"
    )
    assert res_ok["allowed"] is True

    # Now observation is just past expiration boundary
    obs_exp = _make_obs(
        provider=provider_name,
        account_ref=f"{provider_name}:acct1",
        group=group,
        weekly_used=25.0,
        five_hour_used=20.0,
        observed_at=clock.now - timedelta(seconds=age_expired),
    )
    provider.data[provider_name] = [obs_exp]
    mgr.invalidate_cache()

    res_exp = await mgr.reserve_subscription(
        provider=provider_name, model_id=model_id, request_id=f"req-exp-{provider_name}"
    )
    assert res_exp["allowed"] is False
    assert res_exp["reason"] == "observation_expired"


@pytest.mark.asyncio
async def test_reset_requires_fresh_post_reset_measurement():
    clock = _Clock()
    store = InMemoryReservationStore()
    reset_time = clock.now - timedelta(seconds=30)
    pre_reset_obs_time = clock.now - timedelta(seconds=60)

    # Observed BEFORE reset_time, even if UI helper estimated 0%
    provider = _MockObservationProvider(
        {
            "anthropic": [
                _make_obs(
                    provider="anthropic",
                    account_ref="anthropic:slot1",
                    group="claude",
                    weekly_used=0.0,
                    five_hour_used=0.0,
                    observed_at=pre_reset_obs_time,
                    reset_at=reset_time,
                    reset_elapsed=True,
                    estimated_after_reset=True,
                    last_reset_at=reset_time,
                )
            ]
        }
    )
    mgr = SubscriptionQuotaManager(observation_provider=provider, store=store, clock=clock)
    res_blocked = await mgr.reserve_subscription(
        provider="anthropic", model_id="claude-sonnet-4-6", request_id="req-post-reset-1"
    )
    assert res_blocked["allowed"] is False
    assert res_blocked["reason"] == "measurement_required_after_reset"

    # Once a fresh measurement arrives AFTER reset_time, allow
    provider.data["anthropic"] = [
        _make_obs(
            provider="anthropic",
            account_ref="anthropic:slot1",
            group="claude",
            weekly_used=5.0,
            five_hour_used=2.0,
            observed_at=clock.now - timedelta(seconds=5),
            reset_at=clock.now + timedelta(hours=5),
        )
    ]
    mgr.invalidate_cache()
    res_ok = await mgr.reserve_subscription(
        provider="anthropic", model_id="claude-sonnet-4-6", request_id="req-post-reset-2"
    )
    assert res_ok["allowed"] is True
    assert res_ok["used_pct"] == 5.0


@pytest.mark.asyncio
async def test_no_per_call_fetch_when_cached_and_single_refresh_on_stale():
    clock = _Clock()
    store = InMemoryReservationStore()
    provider = _MockObservationProvider(
        {
            "antigravity": [
                _make_obs(
                    provider="antigravity",
                    account_ref="antigravity:host",
                    group="Gemini",
                    weekly_used=10.0,
                    five_hour_used=10.0,
                    observed_at=clock.now,
                )
            ]
        }
    )
    mgr = SubscriptionQuotaManager(
        observation_provider=provider, store=store, clock=clock, cache_ttl_seconds=60.0
    )

    # First call populates cache; second and third calls reuse cache (no extra fetch!)
    for idx in range(3):
        r = await mgr.reserve_subscription(
            provider="antigravity", model_id="gemini-neon-high", request_id=f"req-cache-{idx}"
        )
        assert r["allowed"] is True
    assert len(provider.calls) == 1

    # Advance clock past AGY 180s freshness (while still mocking stale->fresh on single refresh)
    clock.advance(200.0)
    fresh_obs = _make_obs(
        provider="antigravity",
        account_ref="antigravity:host",
        group="Gemini",
        weekly_used=12.0,
        five_hour_used=10.0,
        observed_at=clock.now,
    )
    provider.data["antigravity"] = [fresh_obs]
    # Even if cache TTL hadn't expired, stale observation triggers a single refresh and recovers
    mgr._cache["antigravity"] = (
        clock.now,
        [
            _make_obs(
                provider="antigravity",
                account_ref="antigravity:host",
                group="Gemini",
                weekly_used=10.0,
                five_hour_used=10.0,
                observed_at=clock.now - timedelta(seconds=190),
            )
        ],
    )
    r_refreshed = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-helium-medium", request_id="req-refresh-ok"
    )
    assert r_refreshed["allowed"] is True
    assert len(provider.calls) == 2


# ── 4. AGY: Gemini alias sharing, Claude & GPT exclusion, no double conversion ─


@pytest.mark.asyncio
async def test_agy_remaining_to_used_no_double_conversion():
    clock = _Clock()
    # Raw collector binding: remaining_percent=30 -> used_percent MUST be 70.0 (not 30.0)
    raw = _raw_agy_binding(now=clock.now, gemini_weekly_rem=30.0, gemini_5h_rem=55.0)
    obs_from_raw = adapt_antigravity_observation(raw, now=clock.now)
    gemini_wins = {w.period: w for w in obs_from_raw.groups["Gemini"]}
    assert gemini_wins["weekly"].used_percent == 70.0
    assert gemini_wins["five-hour"].used_percent == 45.0

    # Pre-adapted via app.core.agy_quota._antigravity_usage: passing through adapter MUST NOT double-convert!
    pre_adapted = _antigravity_usage(raw, "agy-user@example.com", "ok", relay_available=True)
    # Note: _antigravity_usage uses real wall-clock datetime.now(utc), so set collected_at close to real now
    real_now = datetime.now(UTC)
    raw_real = _raw_agy_binding(now=real_now, gemini_weekly_rem=30.0, gemini_5h_rem=55.0)
    pre_adapted = _antigravity_usage(raw_real, "agy-user@example.com", "ok", relay_available=True)
    obs_from_pre = adapt_antigravity_observation(
        {**pre_adapted, "account": "agy-user@example.com", "bound": True}, now=real_now
    )
    gemini_wins_pre = {w.period: w for w in obs_from_pre.groups["Gemini"]}
    assert gemini_wins_pre["weekly"].used_percent == 70.0
    assert gemini_wins_pre["five-hour"].used_percent == 45.0

    # Verify inconsistent remaining/used fails closed as conflict
    corrupted = {
        **pre_adapted,
        "account": "agy-user@example.com",
        "bound": True,
        "groups": [
            {
                "name": "Gemini",
                "models": ["gemini-neon-high"],
                "windows": [
                    {
                        "period": "weekly",
                        "remaining_percent": 30.0,
                        "used_percent": 30.0,  # corrupted!
                        "collected_at": real_now.isoformat(),
                        "stale": False,
                    },
                    {
                        "period": "five-hour",
                        "remaining_percent": 55.0,
                        "used_percent": 45.0,
                        "collected_at": real_now.isoformat(),
                        "stale": False,
                    },
                ],
            }
        ],
    }
    obs_corrupt = adapt_antigravity_observation(corrupted, now=real_now)
    assert obs_corrupt.conflict_error == "remaining_used_mismatch"


@pytest.mark.asyncio
async def test_agy_gemini_aliases_share_pool_and_claude_gpt_excluded():
    clock = _Clock()
    store = InMemoryReservationStore()
    raw = _raw_agy_binding(now=clock.now, gemini_weekly_rem=20.5, gemini_5h_rem=50.0)  # weekly used = 79.5%
    obs = adapt_antigravity_observation(raw, now=clock.now)
    provider = _MockObservationProvider({"antigravity": [obs]})
    mgr = SubscriptionQuotaManager(
        observation_provider=provider,
        store=store,
        clock=clock,
        unknown_reservation_weight_pct=1.0,
    )

    # First call uses Neon (high) -> takes the last 0.5% headroom below 80%
    r1 = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-agy-neon"
    )
    assert r1["allowed"] is True
    assert r1["group"] == "Gemini"
    assert r1["used_pct"] == 79.5

    # Second call uses Helium (low) and Hydrogen (medium) -> shares Gemini pool -> blocked (79.5 + 1.0 = 80.5 >= 80)
    for alias_model, rid in [
        ("gemini-helium-low", "req-agy-helium"),
        ("hydrogen-medium", "req-agy-hydrogen"),
        ("gemini-3.8-flash-medium", "req-agy-flash"),
    ]:
        r_alias = await mgr.reserve_subscription(
            provider="antigravity", model_id=alias_model, request_id=rid
        )
        assert r_alias["allowed"] is False
        assert r_alias["group"] == "Gemini"
        assert r_alias["reason"] == "threshold_exceeded"

    # AGY Claude and GPT models are ALWAYS excluded even for p0 and 0% used
    for excluded_model, rid in [
        ("claude-opus-4-6-thinking", "req-agy-claude-opus"),
        ("claude-sonnet-4-6", "req-agy-claude-sonnet"),
        ("gpt-5.3-codex", "req-agy-gpt"),
    ]:
        r_ex = await mgr.reserve_subscription(
            provider="antigravity", model_id=excluded_model, request_id=rid, priority="p0"
        )
        assert r_ex["allowed"] is False
        assert r_ex["reason"] == "agy_claude_gpt_excluded"
        assert r_ex["group"] == "Claude and GPT"


@pytest.mark.asyncio
async def test_agy_account_mismatch_blocks():
    clock = _Clock()
    store = InMemoryReservationStore()
    raw = _raw_agy_binding(now=clock.now, account="a@example.com", quota_account="other@example.com")
    obs = adapt_antigravity_observation(raw, now=clock.now)
    mgr = SubscriptionQuotaManager(
        observation_provider=_MockObservationProvider({"antigravity": [obs]}),
        store=store,
        clock=clock,
    )
    res = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-agy-mismatch"
    )
    assert res["allowed"] is False
    assert res["reason"] == "account_mismatch"


# ── 5. Claude: slot2 100% + empty slot 0% keeps exhaustion & account split ───


@pytest.mark.asyncio
async def test_claude_slot2_100_and_empty_slot_0_keeps_exhaustion(isolated_llm_keys_auth):
    clock = _Clock()
    store = InMemoryReservationStore()
    db_rows = [
        {
            "key_name": "ANTHROPIC_AUTH_TOKEN_2",
            "label": "slot2@example.com",
            "priority": 1,
            "is_active": True,
            "manual_disabled": False,
            "rate_limited_until": None,
        }
    ]
    slot_usage_rows = [
        {
            "slot": "2",
            "sampled_at": clock.now.isoformat(),
            "primary": {"used_percent": 100.0, "window_minutes": 300},
            "secondary": {"used_percent": 100.0, "window_minutes": 10080},
            "token_alive": True,
        },
        # Simultaneous blank/empty slot reporting 0% MUST NOT clear slot2 exhaustion!
        {
            "slot": "",
            "sampled_at": clock.now.isoformat(),
            "primary": {"used_percent": 0.0, "window_minutes": 300},
            "secondary": {"used_percent": 0.0, "window_minutes": 10080},
        },
    ]
    bindings = {
        "slot2": {"bound": True, "needs_login": False, "actual_account": "slot2@example.com"}
    }
    observations = adapt_anthropic_observations(
        db_rows,
        slot_usage_rows,
        bindings=bindings,
        oauth_records=[{"key_name": "ANTHROPIC_AUTH_TOKEN_2", "slot": "2"}],
        now=clock.now,
    )
    mgr = SubscriptionQuotaManager(
        observation_provider=_MockObservationProvider({"anthropic": observations}),
        store=store,
        clock=clock,
    )
    res = await mgr.reserve_subscription(
        provider="anthropic", model_id="claude-sonnet-4-6", request_id="req-claude-slot2-exh", priority="p0"
    )
    assert res["allowed"] is False
    assert res["reason"] == "exhausted"
    assert res["used_pct"] == 100.0
    assert res["account_ref"] == "anthropic:slot2"


@pytest.mark.asyncio
async def test_account_and_provider_separation():
    clock = _Clock()
    store = InMemoryReservationStore()
    # Anthropic has slot1 exhausted (100%) and slot2 healthy (25%).
    # Codex has its own separate pool (30%).
    # AGY has its own separate Gemini pool (20%).
    provider = _MockObservationProvider(
        {
            "anthropic": [
                _make_obs(
                    provider="anthropic",
                    account_ref="anthropic:slot1",
                    group="claude",
                    weekly_used=100.0,
                    five_hour_used=100.0,
                    observed_at=clock.now,
                    priority=1,
                ),
                _make_obs(
                    provider="anthropic",
                    account_ref="anthropic:slot2",
                    group="claude",
                    weekly_used=25.0,
                    five_hour_used=10.0,
                    observed_at=clock.now,
                    priority=2,
                ),
            ],
            "codex": [
                _make_obs(
                    provider="codex",
                    account_ref="codex:CODEX_OAUTH_MAIN",
                    group="codex",
                    weekly_used=30.0,
                    five_hour_used=20.0,
                    observed_at=clock.now,
                    priority=1,
                )
            ],
            "antigravity": [
                _make_obs(
                    provider="antigravity",
                    account_ref="antigravity:host",
                    group="Gemini",
                    weekly_used=20.0,
                    five_hour_used=15.0,
                    observed_at=clock.now,
                    priority=1,
                )
            ],
        }
    )
    mgr = SubscriptionQuotaManager(observation_provider=provider, store=store, clock=clock)

    r_anth = await mgr.reserve_subscription(
        provider="anthropic", model_id="claude-sonnet-4-6", request_id="req-sep-anth"
    )
    assert r_anth["allowed"] is True
    assert r_anth["account_ref"] == "anthropic:slot2"
    assert r_anth["group"] == "claude"

    r_codex = await mgr.reserve_subscription(
        provider="codex", model_id="gpt-5.3-codex", request_id="req-sep-codex"
    )
    assert r_codex["allowed"] is True
    assert r_codex["account_ref"] == "codex:CODEX_OAUTH_MAIN"
    assert r_codex["group"] == "codex"

    r_agy = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-sep-agy"
    )
    assert r_agy["allowed"] is True
    assert r_agy["account_ref"] == "antigravity:host"
    assert r_agy["group"] == "Gemini"

    # Cross-provider model mismatch blocked
    r_mismatch = await mgr.reserve_subscription(
        provider="anthropic", model_id="gpt-5.3-codex", request_id="req-sep-mismatch"
    )
    assert r_mismatch["allowed"] is False
    assert r_mismatch["reason"] == "provider_model_mismatch"


# ── 6. Codex: weekly 52% with unconfirmed short-term window holds normal ─────


@pytest.mark.asyncio
async def test_codex_weekly_52_short_window_unconfirmed_holds_normal(isolated_llm_keys_auth):
    clock = _Clock()
    store = InMemoryReservationStore()
    # A weekly SQL row alone gives no evidence of an explicitly null relay slot.
    db_rows = [
        {
            "key_name": "CODEX_OAUTH_MAIN",
            "label": "codex-main",
            "priority": 1,
            "is_active": True,
            "manual_disabled": False,
            "rate_limited_until": None,
            "used_percent": 52.0,
            "window_minutes": 10080,
            "resets_at": clock.now + timedelta(days=3),
            "snapshot_at": clock.now - timedelta(seconds=60),
            "collected_at": clock.now - timedelta(seconds=5),
        }
    ]
    bindings = {"CODEX_OAUTH_MAIN": {"key_name": "CODEX_OAUTH_MAIN", "bound": True, "needs_login": False}}
    observations = adapt_codex_observations(db_rows, bindings=bindings, now=clock.now)
    mgr = SubscriptionQuotaManager(
        observation_provider=_MockObservationProvider({"codex": observations}),
        store=store,
        clock=clock,
    )

    res = await mgr.reserve_subscription(
        provider="codex", model_id="gpt-5.3-codex", request_id="req-codex-hold", priority="normal"
    )
    assert res["allowed"] is False
    assert res["reason"] == "short_window_unconfirmed"
    assert res["used_pct"] == 52.0
    assert res["account_ref"] == "codex:CODEX_OAUTH_MAIN"
    assert store.write_count == 0

    # Once short-term (5h) window is also confirmed and fresh, normal routing is allowed
    db_rows[0]["five_hour_used_percent"] = 35.0
    db_rows[0]["five_hour_snapshot_at"] = clock.now - timedelta(seconds=30)
    db_rows[0]["five_hour_resets_at"] = clock.now + timedelta(hours=3)
    observations_full = adapt_codex_observations(db_rows, bindings=bindings, now=clock.now)
    mgr._provider.data["codex"] = observations_full  # type: ignore[attr-defined]
    mgr.invalidate_cache()

    res_ok = await mgr.reserve_subscription(
        provider="codex", model_id="gpt-5.3-codex", request_id="req-codex-ok", priority="normal"
    )
    assert res_ok["allowed"] is True
    assert res_ok["used_pct"] == 52.0


# ── 7. 24-way concurrent race for the last 1 slot ────────────────────────────


@pytest.mark.asyncio
async def test_concurrent_race_24_for_last_1_headroom_slot():
    clock = _Clock()
    store = InMemoryReservationStore()
    provider = _MockObservationProvider(
        {
            "antigravity": [
                _make_obs(
                    provider="antigravity",
                    account_ref="antigravity:host",
                    group="Gemini",
                    weekly_used=79.5,  # 0.5% headroom below 80% normal threshold -> exactly 1 slot!
                    five_hour_used=40.0,
                    observed_at=clock.now,
                )
            ]
        }
    )
    mgr = SubscriptionQuotaManager(
        observation_provider=provider,
        store=store,
        clock=clock,
        unknown_reservation_weight_pct=1.0,
        max_unknown_reservations=10,
    )

    results = await asyncio.gather(
        *[
            mgr.reserve_subscription(
                provider="antigravity",
                model_id="gemini-neon-high",
                request_id=f"req-race-headroom-{i}",
                priority="normal",
            )
            for i in range(24)
        ]
    )
    allowed = [r for r in results if r["allowed"]]
    blocked = [r for r in results if not r["allowed"]]
    assert len(allowed) == 1
    assert len(blocked) == 23
    assert allowed[0]["reservation_id"] is not None
    assert all(r["reason"] == "threshold_exceeded" for r in blocked)


@pytest.mark.asyncio
async def test_concurrent_race_24_for_last_1_unknown_concurrency_slot():
    clock = _Clock()
    store = InMemoryReservationStore()
    provider = _MockObservationProvider(
        {
            "anthropic": [
                _make_obs(
                    provider="anthropic",
                    account_ref="anthropic:slot1",
                    group="claude",
                    weekly_used=10.0,
                    five_hour_used=10.0,
                    observed_at=clock.now,
                )
            ]
        }
    )
    mgr = SubscriptionQuotaManager(
        observation_provider=provider,
        store=store,
        clock=clock,
        unknown_reservation_weight_pct=1.0,
        max_unknown_reservations=4,
    )
    # Pre-fill 3 of the 4 unknown-estimate slots so exactly 1 slot remains
    for i in range(3):
        pre = await mgr.reserve_subscription(
            provider="anthropic", model_id="claude-sonnet-4-6", request_id=f"req-prefill-{i}"
        )
        assert pre["allowed"] is True

    results = await asyncio.gather(
        *[
            mgr.reserve_subscription(
                provider="anthropic",
                model_id="claude-sonnet-4-6",
                request_id=f"req-race-cap-{i}",
                priority="normal",
            )
            for i in range(24)
        ]
    )
    allowed = [r for r in results if r["allowed"]]
    blocked = [r for r in results if not r["allowed"]]
    assert len(allowed) == 1
    assert len(blocked) == 23
    assert all(r["reason"] == "unknown_concurrency_limit" for r in blocked)


# ── 8. request_id dedup, settlement (cancel/consumed/uncertain/expiry) ───────


@pytest.mark.asyncio
async def test_request_id_dedup_and_conflict():
    clock = _Clock()
    store = InMemoryReservationStore()
    provider = _MockObservationProvider(
        {
            "antigravity": [
                _make_obs(
                    provider="antigravity",
                    account_ref="antigravity:host",
                    group="Gemini",
                    weekly_used=79.5,
                    five_hour_used=20.0,
                    observed_at=clock.now,
                )
            ]
        }
    )
    mgr = SubscriptionQuotaManager(
        observation_provider=provider,
        store=store,
        clock=clock,
        unknown_reservation_weight_pct=1.0,
    )

    first = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-dup-1", priority="normal"
    )
    assert first["allowed"] is True
    res_id = first["reservation_id"]
    assert res_id

    # Same request_id while active -> idempotently reuses reservation_id without double-charging
    dup = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-helium-low", request_id="req-dup-1", priority="normal"
    )
    assert dup["allowed"] is True
    assert dup["reason"] == "duplicate_request_reused"
    assert dup["reservation_id"] == res_id

    # Same request_id with different priority -> conflict
    conflict = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-dup-1", priority="important"
    )
    assert conflict["allowed"] is False
    assert conflict["reason"] == "request_id_conflict"

    # After finish, reusing same request_id is rejected
    await mgr.finish_subscription(reservation_id=res_id, outcome="cancelled")
    after_finish = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-dup-1", priority="normal"
    )
    assert after_finish["allowed"] is False
    assert after_finish["reason"] == "duplicate_request_already_finished"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["consumed", "uncertain"])
async def test_consumed_and_uncertain_do_not_release_before_new_observation(outcome):
    clock = _Clock()
    store = InMemoryReservationStore()
    t0 = clock.now
    provider = _MockObservationProvider(
        {
            "antigravity": [
                _make_obs(
                    provider="antigravity",
                    account_ref="antigravity:host",
                    group="Gemini",
                    weekly_used=79.5,
                    five_hour_used=30.0,
                    observed_at=t0,
                )
            ]
        }
    )
    mgr = SubscriptionQuotaManager(
        observation_provider=provider,
        store=store,
        clock=clock,
        unknown_reservation_weight_pct=1.0,
    )

    r1 = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-settle-1"
    )
    assert r1["allowed"] is True
    assert r1["reservation_id"]

    # Finish as consumed / uncertain -> MUST NOT immediately release before a newer observation!
    clock.advance(5.0)
    await mgr.finish_subscription(reservation_id=r1["reservation_id"], outcome=outcome)

    r2_before_obs = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-settle-2"
    )
    assert r2_before_obs["allowed"] is False
    assert r2_before_obs["reason"] == "threshold_exceeded"
    assert r2_before_obs["used_pct"] == 80.5

    # Now a NEW observation arrives strictly after r1's created_at (t0) -> settles r1!
    clock.advance(10.0)
    provider.data["antigravity"] = [
        _make_obs(
            provider="antigravity",
            account_ref="antigravity:host",
            group="Gemini",
            weekly_used=79.8,
            five_hour_used=30.0,
            observed_at=clock.now,
        )
    ]
    mgr.invalidate_cache()

    r3_after_obs = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-settle-3"
    )
    assert r3_after_obs["allowed"] is True
    assert r3_after_obs["used_pct"] == 79.8


@pytest.mark.asyncio
async def test_cancelled_releases_immediately_and_lease_expires():
    clock = _Clock()
    store = InMemoryReservationStore()
    provider = _MockObservationProvider(
        {
            "antigravity": [
                _make_obs(
                    provider="antigravity",
                    account_ref="antigravity:host",
                    group="Gemini",
                    weekly_used=79.5,
                    five_hour_used=30.0,
                    observed_at=clock.now,
                )
            ]
        }
    )
    mgr = SubscriptionQuotaManager(
        observation_provider=provider,
        store=store,
        clock=clock,
        unknown_reservation_weight_pct=1.0,
        reservation_ttl_seconds=60.0,
    )

    r1 = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-cancel-1"
    )
    assert r1["allowed"] is True
    await mgr.finish_subscription(reservation_id=r1["reservation_id"], outcome="cancelled")

    # Immediately available again after cancel
    r2 = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-cancel-2"
    )
    assert r2["allowed"] is True

    # Never finished -> expires after reservation_ttl_seconds (60s)
    clock.advance(61.0)
    provider.data["antigravity"] = [
        _make_obs(
            provider="antigravity",
            account_ref="antigravity:host",
            group="Gemini",
            weekly_used=79.5,
            five_hour_used=30.0,
            observed_at=clock.now,
        )
    ]
    mgr.invalidate_cache()
    r3 = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-after-expiry"
    )
    assert r3["allowed"] is True


# ── 9. dry_run zero-write & store error fail-closed ──────────────────────────


@pytest.mark.asyncio
async def test_dry_run_performs_zero_writes_and_does_not_block_real_call():
    clock = _Clock()
    store = InMemoryReservationStore()
    provider = _MockObservationProvider(
        {
            "antigravity": [
                _make_obs(
                    provider="antigravity",
                    account_ref="antigravity:host",
                    group="Gemini",
                    weekly_used=79.5,
                    five_hour_used=30.0,
                    observed_at=clock.now,
                )
            ]
        }
    )
    mgr = SubscriptionQuotaManager(observation_provider=provider, store=store, clock=clock)

    dry = await mgr.reserve_subscription(
        provider="antigravity",
        model_id="gemini-neon-high",
        request_id="req-dry-1",
        priority="normal",
        dry_run=True,
    )
    assert dry["allowed"] is True
    assert dry["reservation_id"] is None
    assert dry["used_pct"] == 79.5
    assert store.write_count == 0

    # Real call with the SAME request_id succeeds because dry_run wrote nothing
    real = await mgr.reserve_subscription(
        provider="antigravity",
        model_id="gemini-neon-high",
        request_id="req-dry-1",
        priority="normal",
        dry_run=False,
    )
    assert real["allowed"] is True
    assert real["reservation_id"] is not None
    assert store.write_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True])
async def test_store_error_fails_closed(dry_run):
    clock = _Clock()
    store = InMemoryReservationStore(fail_on={"all"})
    provider = _MockObservationProvider(
        {
            "antigravity": [
                _make_obs(
                    provider="antigravity",
                    account_ref="antigravity:host",
                    group="Gemini",
                    weekly_used=10.0,
                    five_hour_used=10.0,
                    observed_at=clock.now,
                )
            ]
        }
    )
    mgr = SubscriptionQuotaManager(observation_provider=provider, store=store, clock=clock)
    res = await mgr.reserve_subscription(
        provider="antigravity",
        model_id="gemini-neon-high",
        request_id="req-store-err",
        dry_run=dry_run,
    )
    assert res["allowed"] is False
    assert res["reason"] == "store_unavailable"
    assert res["reservation_id"] is None


@pytest.mark.asyncio
async def test_redis_store_dry_run_readonly_and_error_fail_closed():
    class _FakeRedis:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def get(self, key: str):
            self.calls.append(f"get:{key}")

        async def hgetall(self, key: str):
            self.calls.append(f"hgetall:{key}")
            return {}

        async def eval(self, script: str, numkeys: int, *args):
            self.calls.append("eval")
            return json.dumps({"ok": 1, "reused": 0, "reason": "reserved", "used_pct": 10.0, "reservation_id": "subres-lua1"})

    fake = _FakeRedis()
    clock = _Clock()
    redis_store = RedisReservationStore(redis_getter=lambda: _async_val(fake))
    provider = _MockObservationProvider(
        {
            "antigravity": [
                _make_obs(
                    provider="antigravity",
                    account_ref="antigravity:host",
                    group="Gemini",
                    weekly_used=10.0,
                    five_hour_used=10.0,
                    observed_at=clock.now,
                )
            ]
        }
    )
    mgr = SubscriptionQuotaManager(observation_provider=provider, store=redis_store, clock=clock)

    dry = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-redis-dry", dry_run=True
    )
    assert dry["allowed"] is True
    assert dry["reservation_id"] is None
    assert all(c.startswith(("get:", "hgetall:")) for c in fake.calls)
    assert "eval" not in fake.calls

    real = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-redis-real", dry_run=False
    )
    assert real["allowed"] is True
    assert real["reservation_id"] == "subres-lua1"
    assert "eval" in fake.calls

    # Failing Redis connection fails closed
    async def _broken_redis():
        raise ConnectionError("redis down")

    broken_mgr = SubscriptionQuotaManager(
        observation_provider=provider,
        store=RedisReservationStore(redis_getter=_broken_redis),
        clock=clock,
    )
    blocked = await broken_mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-redis-down"
    )
    assert blocked["allowed"] is False
    assert blocked["reason"] == "store_unavailable"


async def _async_val(val: Any) -> Any:
    return val


# ── 10. Regression tests: multi-account dedup, dry_run parity, settlement ts ──


class _IsolatedFakeRedis:
    """In-process Redis double mirroring GET/HGET/HGETALL and _LUA_TRY_RESERVE/_LUA_FINISH."""

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.calls: list[str] = []
        self.write_count: int = 0

    async def get(self, key: str) -> str | None:
        self.calls.append(f"get:{key}")
        return self.kv.get(key)

    async def hget(self, key: str, field: str) -> str | None:
        self.calls.append(f"hget:{key}:{field}")
        return self.hashes.get(key, {}).get(field)

    async def hgetall(self, key: str) -> dict[str, str]:
        self.calls.append(f"hgetall:{key}")
        return dict(self.hashes.get(key, {}))

    async def eval(self, script: str, numkeys: int, *args: Any) -> str:
        self.calls.append("eval")
        if numkeys == 3:
            return self._eval_try_reserve(*args)
        if numkeys == 1:
            return self._eval_finish(*args)
        raise AssertionError(f"unexpected numkeys={numkeys}")

    def _eval_try_reserve(self, *args: Any) -> str:
        bucket_key, req_key, res_key = args[0], args[1], args[2]
        (
            reservation_id,
            request_id,
            provider,
            account_ref,
            grp,
            priority,
            base_used_pct_s,
            threshold_s,
            observed_at_s,
            weight_pct_s,
            unknown_est_s,
            max_unknown_s,
            reservation_ttl_s,
            _dedup_ttl_s,
            now_s,
        ) = args[3:18]
        base_used_pct = float(base_used_pct_s)
        threshold = float(threshold_s)
        observed_at = float(observed_at_s)
        weight_pct = float(weight_pct_s)
        unknown_est = unknown_est_s == "1"
        max_unknown = int(max_unknown_s)
        reservation_ttl = float(reservation_ttl_s)
        now = float(now_s)

        existing_req_raw = self.kv.get(req_key)
        dedup_reused_id: str | None = None
        if existing_req_raw:
            existing_req = json.loads(existing_req_raw)
            if (
                existing_req.get("provider") != provider
                or existing_req.get("group") != grp
                or existing_req.get("priority") != priority
            ):
                return json.dumps({"ok": 0, "reason": "request_id_conflict", "used_pct": base_used_pct})
            if existing_req.get("state") == "active":
                existing_bkey = existing_req.get("bucket_key") or ""
                existing_rid = existing_req.get("reservation_id")
                existing_res_raw = self.hashes.get(existing_bkey, {}).get(existing_rid) if (existing_bkey and existing_rid) else None
                if existing_res_raw:
                    existing_res = json.loads(existing_res_raw)
                    if existing_res.get("state") == "active" and now < float(existing_res.get("expires_at") or 0.0):
                        existing_acct = existing_req.get("account_ref") or existing_res.get("account_ref") or ""
                        if existing_bkey == bucket_key and existing_acct == account_ref:
                            dedup_reused_id = existing_rid
                        else:
                            return json.dumps(
                                {
                                    "ok": 0,
                                    "reason": "duplicate_request_other_account",
                                    "used_pct": base_used_pct,
                                    "account_ref": existing_acct,
                                }
                            )
            else:
                return json.dumps({"ok": 0, "reason": "duplicate_request_already_finished", "used_pct": base_used_pct})

        bucket = self.hashes.setdefault(bucket_key, {})
        pending_pct = 0.0
        pending_unknown = 0
        for rid, raw in list(bucket.items()):
            rec = json.loads(raw)
            keep = False
            if rec.get("state") == "active":
                keep = now < float(rec.get("expires_at") or 0.0)
            elif rec.get("state") in {"consumed", "uncertain"}:
                created_at = float(rec.get("created_at") or 0.0)
                finished_at = rec.get("finished_at")
                settle_anchor = max(float(finished_at), created_at) if finished_at is not None else created_at
                if observed_at > settle_anchor:
                    keep = False
                else:
                    keep = now < float(rec.get("settle_expires_at") or 0.0)
            if keep:
                pending_pct += float(rec.get("weight_pct") or 0.0)
                if rec.get("unknown_estimate"):
                    pending_unknown += 1
            else:
                bucket.pop(rid, None)
                self.kv.pop(f"aads:subquota:res:{rid}", None)
                self.write_count += 1

        effective_used = base_used_pct + pending_pct
        if dedup_reused_id is not None:
            return json.dumps(
                {
                    "ok": 1,
                    "reused": 1,
                    "reason": "duplicate_request_reused",
                    "used_pct": effective_used,
                    "reservation_id": dedup_reused_id,
                    "account_ref": account_ref,
                }
            )
        if effective_used >= threshold:
            return json.dumps({"ok": 0, "reason": "threshold_exceeded", "used_pct": effective_used})
        if unknown_est and pending_unknown >= max_unknown:
            return json.dumps({"ok": 0, "reason": "unknown_concurrency_limit", "used_pct": effective_used})

        bucket[reservation_id] = json.dumps(
            {
                "reservation_id": reservation_id,
                "request_id": request_id,
                "provider": provider,
                "account_ref": account_ref,
                "group": grp,
                "priority": priority,
                "weight_pct": weight_pct,
                "unknown_estimate": unknown_est,
                "state": "active",
                "created_at": now,
                "expires_at": now + reservation_ttl,
            }
        )
        self.kv[req_key] = json.dumps(
            {
                "reservation_id": reservation_id,
                "bucket_key": bucket_key,
                "provider": provider,
                "account_ref": account_ref,
                "group": grp,
                "priority": priority,
                "state": "active",
            }
        )
        self.kv[res_key] = bucket_key
        self.write_count += 1
        return json.dumps(
            {
                "ok": 1,
                "reused": 0,
                "reason": "reserved",
                "used_pct": effective_used,
                "reservation_id": reservation_id,
                "account_ref": account_ref,
            }
        )

    def _eval_finish(self, *args: Any) -> str:
        res_key, reservation_id, outcome, unsettled_ttl_s, _dedup_ttl_s, now_s = args[0:6]
        unsettled_ttl = float(unsettled_ttl_s)
        now = float(now_s)
        bucket_key = self.kv.get(res_key)
        if not bucket_key:
            return "not_found"
        raw = self.hashes.get(bucket_key, {}).get(reservation_id)
        if not raw:
            self.kv.pop(res_key, None)
            return "not_found"
        rec = json.loads(raw)
        req_key = f"aads:subquota:req:{rec.get('request_id', '')}"
        if req_key in self.kv:
            req = json.loads(self.kv[req_key])
            req["state"] = outcome
            self.kv[req_key] = json.dumps(req)
        self.write_count += 1
        if outcome == "cancelled":
            self.hashes[bucket_key].pop(reservation_id, None)
            self.kv.pop(res_key, None)
            return "cancelled"
        rec["state"] = outcome
        rec["finished_at"] = now
        rec["settle_expires_at"] = now + unsettled_ttl
        self.hashes[bucket_key][reservation_id] = json.dumps(rec)
        return outcome


def _make_store(kind: str):
    if kind == "memory":
        store = InMemoryReservationStore()
        return store, store
    fake = _IsolatedFakeRedis()
    store = RedisReservationStore(redis_getter=lambda: _async_val(fake))
    return store, fake


def _make_anthropic_slot_obs(
    slot: int,
    *,
    observed_at: datetime,
    weekly_used: float = 20.0,
    five_hour_used: float = 10.0,
    priority: int | None = None,
) -> AccountObservation:
    return _make_obs(
        provider="anthropic",
        account_ref=f"anthropic:slot{slot}",
        group="claude",
        weekly_used=weekly_used,
        five_hour_used=five_hour_used,
        observed_at=observed_at,
        priority=slot if priority is None else priority,
    )


def _make_two_slot_anthropic_manager(store_kind: str, *, max_unknown_reservations: int = 1):
    clock = _Clock()
    store, tracker = _make_store(store_kind)
    provider = _MockObservationProvider(
        {
            "anthropic": [
                _make_anthropic_slot_obs(1, observed_at=clock.now),
                _make_anthropic_slot_obs(2, observed_at=clock.now),
            ]
        }
    )
    mgr = SubscriptionQuotaManager(
        observation_provider=provider,
        store=store,
        clock=clock,
        max_unknown_reservations=max_unknown_reservations,
    )
    return clock, store, tracker, provider, mgr


def _make_settlement_manager(
    store_kind: str,
    *,
    weekly_used: float = 79.5,
    five_hour_used: float = 10.0,
    unknown_reservation_weight_pct: float = 1.0,
    unsettled_ttl_seconds: float = 60.0,
):
    clock = _Clock()
    store, tracker = _make_store(store_kind)
    t0 = clock.now
    provider = _MockObservationProvider(
        {
            "anthropic": [
                _make_anthropic_slot_obs(
                    1,
                    observed_at=t0,
                    weekly_used=weekly_used,
                    five_hour_used=five_hour_used,
                )
            ]
        }
    )
    mgr = SubscriptionQuotaManager(
        observation_provider=provider,
        store=store,
        clock=clock,
        unknown_reservation_weight_pct=unknown_reservation_weight_pct,
        unsettled_ttl_seconds=unsettled_ttl_seconds,
    )
    return clock, store, tracker, provider, mgr, t0


@pytest.mark.asyncio
@pytest.mark.parametrize("store_kind", ["memory", "redis"])
async def test_multi_account_duplicate_request_reuses_original_account_only(store_kind):
    _clock, _store, tracker, _provider, mgr = _make_two_slot_anthropic_manager(store_kind)

    r1 = await mgr.reserve_subscription(provider="anthropic", model_id="claude-sonnet-4-6", request_id="one")
    assert r1["allowed"] is True
    assert r1["account_ref"] == "anthropic:slot1"
    assert r1["reservation_id"]

    r2 = await mgr.reserve_subscription(provider="anthropic", model_id="claude-sonnet-4-6", request_id="two")
    assert r2["allowed"] is True
    assert r2["account_ref"] == "anthropic:slot2"
    assert r2["reservation_id"]
    assert r2["reservation_id"] != r1["reservation_id"]

    # Re-requesting "two" MUST reuse slot2 (NOT slot1), both live and dry_run.
    r2_dup = await mgr.reserve_subscription(provider="anthropic", model_id="claude-sonnet-4-6", request_id="two")
    assert r2_dup["allowed"] is True
    assert r2_dup["reason"] == "duplicate_request_reused"
    assert r2_dup["account_ref"] == "anthropic:slot2"
    assert r2_dup["reservation_id"] == r2["reservation_id"]

    writes_before_dry = tracker.write_count
    r2_dry = await mgr.reserve_subscription(
        provider="anthropic", model_id="claude-sonnet-4-6", request_id="two", dry_run=True
    )
    assert r2_dry["allowed"] is True
    assert r2_dry["reason"] == "duplicate_request_reused"
    assert r2_dry["account_ref"] == "anthropic:slot2"
    assert r2_dry["reservation_id"] is None
    assert tracker.write_count == writes_before_dry


@pytest.mark.asyncio
@pytest.mark.parametrize("store_kind", ["memory", "redis"])
async def test_duplicate_request_blocks_when_original_account_ineligible_or_missing(store_kind):
    clock, _store, tracker, provider, mgr = _make_two_slot_anthropic_manager(store_kind)

    r1 = await mgr.reserve_subscription(provider="anthropic", model_id="claude-sonnet-4-6", request_id="one")
    r2 = await mgr.reserve_subscription(provider="anthropic", model_id="claude-sonnet-4-6", request_id="two")
    assert r1["account_ref"] == "anthropic:slot1"
    assert r2["account_ref"] == "anthropic:slot2"

    # Free slot1 so slot1 has plenty of capacity, while slot2 becomes exhausted.
    await mgr.finish_subscription(reservation_id=r1["reservation_id"], outcome="cancelled")
    provider.data["anthropic"] = [
        _make_anthropic_slot_obs(1, observed_at=clock.now, weekly_used=20.0, five_hour_used=10.0),
        _make_anthropic_slot_obs(2, observed_at=clock.now, weekly_used=100.0, five_hour_used=100.0),
    ]
    mgr.invalidate_cache()

    # Re-requesting "two" MUST block with slot2's exhaustion reason; never spill onto slot1!
    writes_before = tracker.write_count
    blocked_dry = await mgr.reserve_subscription(
        provider="anthropic", model_id="claude-sonnet-4-6", request_id="two", dry_run=True
    )
    assert blocked_dry["allowed"] is False
    assert blocked_dry["reason"] == "exhausted"
    assert blocked_dry["account_ref"] == "anthropic:slot2"
    assert blocked_dry["reservation_id"] is None
    assert tracker.write_count == writes_before

    blocked_live = await mgr.reserve_subscription(
        provider="anthropic", model_id="claude-sonnet-4-6", request_id="two", dry_run=False
    )
    assert blocked_live["allowed"] is False
    assert blocked_live["reason"] == "exhausted"
    assert blocked_live["account_ref"] == "anthropic:slot2"
    assert blocked_live["reservation_id"] is None
    assert tracker.write_count == writes_before

    # Now slot2 disappears completely from observations; still MUST block and never allocate on slot1!
    provider.data["anthropic"] = [
        _make_anthropic_slot_obs(1, observed_at=clock.now, weekly_used=20.0, five_hour_used=10.0),
    ]
    mgr.invalidate_cache()

    for dry_run in (True, False):
        missing_res = await mgr.reserve_subscription(
            provider="anthropic", model_id="claude-sonnet-4-6", request_id="two", dry_run=dry_run
        )
        assert missing_res["allowed"] is False
        assert missing_res["reason"] == "duplicate_request_account_missing"
        assert missing_res["account_ref"] == "anthropic:slot2"
        assert missing_res["reservation_id"] is None
    assert tracker.write_count == writes_before


@pytest.mark.asyncio
@pytest.mark.parametrize("store_kind", ["memory", "redis"])
async def test_dry_run_expired_and_missing_reservation_matches_live(store_kind):
    clock = _Clock()
    store, tracker = _make_store(store_kind)
    provider = _MockObservationProvider(
        {
            "antigravity": [
                _make_obs(
                    provider="antigravity",
                    account_ref="antigravity:host",
                    group="Gemini",
                    weekly_used=20.0,
                    five_hour_used=10.0,
                    observed_at=clock.now,
                )
            ]
        }
    )
    mgr = SubscriptionQuotaManager(
        observation_provider=provider,
        store=store,
        clock=clock,
        reservation_ttl_seconds=30.0,
        dedup_ttl_seconds=600.0,
    )

    first = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-exp-check"
    )
    assert first["allowed"] is True
    assert first["reservation_id"]

    # Same-group alias dry_run while active -> duplicate_request_reused, zero writes.
    writes_before = tracker.write_count
    active_dry = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-helium-low", request_id="req-exp-check", dry_run=True
    )
    assert active_dry["allowed"] is True
    assert active_dry["reason"] == "duplicate_request_reused"
    assert active_dry["account_ref"] == "antigravity:host"
    assert tracker.write_count == writes_before

    # Advance past reservation_ttl (30s) while dedup_ttl (600s) is still alive.
    clock.advance(35.0)
    provider.data["antigravity"] = [
        _make_obs(
            provider="antigravity",
            account_ref="antigravity:host",
            group="Gemini",
            weekly_used=20.0,
            five_hour_used=10.0,
            observed_at=clock.now,
        )
    ]
    mgr.invalidate_cache()

    # Expired reservation must NOT be reported as duplicate_request_reused in dry_run!
    expired_dry = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-exp-check", dry_run=True
    )
    assert expired_dry["allowed"] is True
    assert expired_dry["reason"] == "dry_run_ok"
    assert tracker.write_count == writes_before

    # Missing bucket entry while req_key still exists must also NOT report duplicate_request_reused.
    fresh_res = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-missing-bucket"
    )
    assert fresh_res["allowed"] is True
    bkey = "aads:subquota:bucket:antigravity:antigravity:host:Gemini"
    if store_kind == "memory":
        store._buckets[bkey].pop(fresh_res["reservation_id"], None)  # type: ignore[attr-defined]
    else:
        tracker.hashes[bkey].pop(fresh_res["reservation_id"], None)

    writes_after_delete = tracker.write_count
    missing_dry = await mgr.reserve_subscription(
        provider="antigravity", model_id="gemini-neon-high", request_id="req-missing-bucket", dry_run=True
    )
    assert missing_dry["allowed"] is True
    assert missing_dry["reason"] == "dry_run_ok"
    assert tracker.write_count == writes_after_delete


@pytest.mark.asyncio
@pytest.mark.parametrize("store_kind", ["memory", "redis"])
@pytest.mark.parametrize("outcome", ["consumed", "uncertain"])
async def test_settlement_requires_observation_strictly_after_finished_at(store_kind, outcome):
    clock, _store, tracker, provider, mgr, _t0 = _make_settlement_manager(store_kind)

    # t0: reserve
    r1 = await mgr.reserve_subscription(
        provider="anthropic", model_id="claude-sonnet-4-6", request_id=f"req-settle-ts-{store_kind}-{outcome}-1"
    )
    assert r1["allowed"] is True
    assert r1["reservation_id"]

    # t+5: mid-flight observation collected while request is still running
    clock.advance(5.0)
    t_plus_5 = clock.now

    # t+10: finish as consumed / uncertain
    clock.advance(5.0)
    t_plus_10 = clock.now
    await mgr.finish_subscription(reservation_id=r1["reservation_id"], outcome=outcome)

    # 1) Observation BEFORE finish (t+5) MUST NOT settle the reservation (dry_run & live)
    provider.data["anthropic"] = [
        _make_anthropic_slot_obs(1, observed_at=t_plus_5, weekly_used=79.5, five_hour_used=10.0)
    ]
    mgr.invalidate_cache()
    writes_before = tracker.write_count
    for dry_run in (True, False):
        r_before = await mgr.reserve_subscription(
            provider="anthropic",
            model_id="claude-sonnet-4-6",
            request_id=f"req-before-{dry_run}",
            dry_run=dry_run,
        )
        assert r_before["allowed"] is False
        assert r_before["reason"] == "threshold_exceeded"
        assert r_before["used_pct"] == 80.5
    assert tracker.write_count == writes_before

    # 2) Observation EQUAL TO finish (t+10) MUST STILL NOT settle the reservation
    provider.data["anthropic"] = [
        _make_anthropic_slot_obs(1, observed_at=t_plus_10, weekly_used=79.5, five_hour_used=10.0)
    ]
    mgr.invalidate_cache()
    for dry_run in (True, False):
        r_equal = await mgr.reserve_subscription(
            provider="anthropic",
            model_id="claude-sonnet-4-6",
            request_id=f"req-equal-{dry_run}",
            dry_run=dry_run,
        )
        assert r_equal["allowed"] is False
        assert r_equal["reason"] == "threshold_exceeded"
        assert r_equal["used_pct"] == 80.5

    # 3) Observation STRICTLY AFTER finish (t+11) settles the reservation
    clock.advance(1.0)
    t_plus_11 = clock.now
    provider.data["anthropic"] = [
        _make_anthropic_slot_obs(1, observed_at=t_plus_11, weekly_used=79.5, five_hour_used=10.0)
    ]
    mgr.invalidate_cache()
    r_after_dry = await mgr.reserve_subscription(
        provider="anthropic", model_id="claude-sonnet-4-6", request_id="req-after-dry", dry_run=True
    )
    assert r_after_dry["allowed"] is True
    assert r_after_dry["used_pct"] == 79.5

    r_after_live = await mgr.reserve_subscription(
        provider="anthropic", model_id="claude-sonnet-4-6", request_id="req-after-live", dry_run=False
    )
    assert r_after_live["allowed"] is True
    assert r_after_live["used_pct"] == 79.5


@pytest.mark.asyncio
@pytest.mark.parametrize("store_kind", ["memory", "redis"])
async def test_settlement_safety_ttl_and_cancel_release(store_kind):
    clock, _store, _tracker, _provider, mgr, _t0 = _make_settlement_manager(store_kind)

    # Cancelled releases immediately even with observation from t0
    rc = await mgr.reserve_subscription(provider="anthropic", model_id="claude-sonnet-4-6", request_id="req-c1")
    assert rc["allowed"] is True
    clock.advance(5.0)
    await mgr.finish_subscription(reservation_id=rc["reservation_id"], outcome="cancelled")
    rc2 = await mgr.reserve_subscription(provider="anthropic", model_id="claude-sonnet-4-6", request_id="req-c2")
    assert rc2["allowed"] is True

    # Uncertain holds until unsettled_ttl expires (60s after finish) even without a post-finish observation
    clock.advance(5.0)  # t+10
    await mgr.finish_subscription(reservation_id=rc2["reservation_id"], outcome="uncertain")

    clock.advance(59.0)  # t+69 (1s before settle_expires_at = t+70); t0 is still < 300s old
    still_held = await mgr.reserve_subscription(
        provider="anthropic", model_id="claude-sonnet-4-6", request_id="req-ttl-before"
    )
    assert still_held["allowed"] is False
    assert still_held["reason"] == "threshold_exceeded"

    clock.advance(2.0)  # t+71 (past settle_expires_at = t+70)
    released = await mgr.reserve_subscription(
        provider="anthropic", model_id="claude-sonnet-4-6", request_id="req-ttl-after"
    )
    assert released["allowed"] is True
    assert released["used_pct"] == 79.5


def test_lua_try_reserve_script_enforces_account_match_and_finished_at_settlement():
    # Static contract guard for the Lua script when a live Redis server is unavailable in unit tests.
    assert "duplicate_request_other_account" in _LUA_TRY_RESERVE
    assert "existing_bkey == bucket_key and existing_acct == account_ref" in _LUA_TRY_RESERVE
    assert "tonumber(rec.finished_at)" in _LUA_TRY_RESERVE
    assert "observed_at > settle_anchor" in _LUA_TRY_RESERVE


# ── 11. Codex SQL Decimal/period classification & DefaultObservationProvider ──


class _FakeCodexPool:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.query_count = 0

    def acquire(self):
        pool = self

        class _Ctx:
            async def __aenter__(self_ctx):
                return self_ctx

            async def __aexit__(self_ctx, exc_type, exc, tb):
                return False

            async def fetch(self_ctx, _sql: str, *_args: Any) -> list[dict[str, Any]]:
                pool.query_count += 1
                return list(pool.rows)

        return _Ctx()


def _sql_codex_row(
    key_name: str,
    *,
    now: datetime,
    priority: int = 1,
    used_percent: Any = Decimal("20"),
    window_minutes: Any = 300,
    snapshot_age_sec: float = 60.0,
    collected_age_sec: float = 5.0,
    resets_in_sec: float = 7200.0,
    label: str | None = None,
    is_active: bool = True,
    manual_disabled: bool = False,
    rate_limited_until: datetime | None = None,
) -> dict[str, Any]:
    return {
        "id": priority,
        "provider": "codex",
        "key_name": key_name,
        "label": label if label is not None else key_name.lower(),
        "priority": priority,
        "is_active": is_active,
        "manual_disabled": manual_disabled,
        "rate_limited_until": rate_limited_until,
        "used_percent": used_percent,
        "window_minutes": window_minutes,
        "resets_at": now + timedelta(seconds=resets_in_sec) if resets_in_sec is not None else None,
        "snapshot_at": now - timedelta(seconds=snapshot_age_sec) if snapshot_age_sec is not None else None,
        "collected_at": now - timedelta(seconds=collected_age_sec) if collected_age_sec is not None else None,
    }


def _relay_codex_account(
    key_name: str,
    *,
    now: datetime,
    five_hour_used: Any = 25,
    weekly_used: Any = 45,
    swapped: bool = False,
    limit_id: str = "codex",
    resets_5h_epoch: Any = None,
    resets_weekly_epoch: Any = None,
    extra_limits: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    slot_5h = {
        "used_percent": five_hour_used,
        "window_minutes": 300,
        "resets_at_epoch": int((now + timedelta(hours=3)).timestamp())
        if resets_5h_epoch is None
        else resets_5h_epoch,
    }
    slot_weekly = {
        "used_percent": weekly_used,
        "window_minutes": 10080,
        "resets_at_epoch": int((now + timedelta(days=3)).timestamp())
        if resets_weekly_epoch is None
        else resets_weekly_epoch,
    }
    primary, secondary = (slot_weekly, slot_5h) if swapped else (slot_5h, slot_weekly)
    limits = [{"limit_id": limit_id, "plan_type": "plus", "primary": primary, "secondary": secondary}]
    if extra_limits:
        limits.extend(extra_limits)
    return {"key_name": key_name, "ok": True, "raw_plan_type": "plus", "limits": limits}


def _patch_codex_io(
    monkeypatch: pytest.MonkeyPatch,
    *,
    db_rows: list[dict[str, Any]],
    bindings_payload: dict[str, Any] | Exception | None = None,
    codex_usage_payload: dict[str, Any] | Exception | None = None,
    codex_usage_delay: float = 0.0,
) -> tuple[_FakeCodexPool, list[tuple[str, str]]]:
    import app.api.llm_keys as llm_keys_mod
    import app.core.db_pool as db_pool_mod

    pool = _FakeCodexPool(db_rows)
    relay_calls: list[tuple[str, str]] = []

    async def _fake_relay_call(method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        relay_calls.append((method, path))
        if path == "/account-bindings":
            if isinstance(bindings_payload, Exception):
                raise bindings_payload
            return bindings_payload if bindings_payload is not None else {"bindings": []}
        if path == "/codex-usage":
            if codex_usage_delay > 0:
                await asyncio.sleep(codex_usage_delay)
            if isinstance(codex_usage_payload, Exception):
                raise codex_usage_payload
            return codex_usage_payload if codex_usage_payload is not None else {}
        raise AssertionError(f"unexpected relay call: {method} {path}")

    monkeypatch.setattr(db_pool_mod, "get_pool", lambda: pool)
    monkeypatch.setattr(llm_keys_mod, "_relay_call", _fake_relay_call)
    return pool, relay_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "window_minutes,used_percent,expected_reason,expected_used",
    [
        (300, Decimal("20"), "missing_required_window:weekly", 20.0),
        (Decimal("300"), Decimal("20.5"), "missing_required_window:weekly", 20.5),
        (10080, Decimal("52"), "short_window_unconfirmed", 52.0),
        (Decimal("10080"), 52.5, "short_window_unconfirmed", 52.5),
        (None, Decimal("20"), "observation_missing", None),
        (60, Decimal("20"), "observation_missing", None),
        (1440, Decimal("20"), "observation_missing", None),
        (True, Decimal("20"), "observation_missing", None),
        (300, Decimal("NaN"), "observation_missing", None),
        (300, Decimal("sNaN"), "observation_missing", None),
        (300, Decimal("Infinity"), "observation_missing", None),
        (300, Decimal("-Infinity"), "observation_missing", None),
        (300, Decimal("-0.1"), "observation_missing", None),
        (300, Decimal("100.1"), "observation_missing", None),
        (300, True, "observation_missing", None),
        (300, False, "observation_missing", None),
        (300, float("nan"), "observation_missing", None),
        (300, float("inf"), "observation_missing", None),
        (300, "20", "observation_missing", None),
    ],
)
async def test_codex_sql_decimal_and_window_period_classification_e2e(
    isolated_llm_keys_auth,
    monkeypatch: pytest.MonkeyPatch,
    window_minutes,
    used_percent,
    expected_reason,
    expected_used,
):
    clock = _Clock()
    row = _sql_codex_row(
        "CODEX_OAUTH_MAIN",
        now=clock.now,
        used_percent=used_percent,
        window_minutes=window_minutes,
    )
    _patch_codex_io(
        monkeypatch,
        db_rows=[row],
        bindings_payload={"bindings": [{"target": "codex:CODEX_OAUTH_MAIN", "key_name": "CODEX_OAUTH_MAIN", "bound": True, "needs_login": False}]},
        codex_usage_payload={"ok": True, "fetched_at": int(clock.now.timestamp()), "accounts": []},
    )
    mgr = SubscriptionQuotaManager(
        observation_provider=DefaultObservationProvider(),
        store=InMemoryReservationStore(),
        clock=clock,
    )
    res = await mgr.reserve_subscription(
        provider="codex", model_id="gpt-5.3-codex", request_id=f"req-cls-{window_minutes}-{used_percent}"
    )
    assert res["allowed"] is False
    assert res["reason"] == expected_reason
    assert res["used_pct"] == expected_used
    assert res["account_ref"] == "codex:CODEX_OAUTH_MAIN"


@pytest.mark.asyncio
async def test_codex_db_snapshot_at_original_timestamp_preserved_over_collected_at(
    isolated_llm_keys_auth, monkeypatch: pytest.MonkeyPatch
):
    clock = _Clock()
    # snapshot_at is 350s old (expired > 300s), while DB poll collected_at is 5s old.
    row = _sql_codex_row(
        "CODEX_OAUTH_MAIN",
        now=clock.now,
        used_percent=Decimal("20"),
        window_minutes=300,
        snapshot_age_sec=350.0,
        collected_age_sec=5.0,
    )
    _patch_codex_io(
        monkeypatch,
        db_rows=[row],
        bindings_payload={"bindings": [{"target": "codex:CODEX_OAUTH_MAIN", "key_name": "CODEX_OAUTH_MAIN", "bound": True, "needs_login": False}]},
        codex_usage_payload={"ok": True, "fetched_at": int(clock.now.timestamp()), "accounts": []},
    )
    mgr = SubscriptionQuotaManager(
        observation_provider=DefaultObservationProvider(),
        store=InMemoryReservationStore(),
        clock=clock,
    )
    res = await mgr.reserve_subscription(
        provider="codex", model_id="gpt-5.3-codex", request_id="req-codex-snap-exp"
    )
    assert res["allowed"] is False
    assert res["reason"] == "observation_expired"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "short_pct,reset_in_sec,reason,expected_used",
    [
        (75, 7200, "reserved", 75),
        (85, 7200, "threshold_exceeded", 85),
        (100, 7200, "exhausted", 100),
        (100, -30, "reserved", 67),
    ],
)
async def test_codex_null_relay_slot_preserves_unreset_db_usage(
    isolated_llm_keys_auth, monkeypatch, short_pct, reset_in_sec, reason, expected_used
):
    clock = _Clock()
    key = "CODEX_OAUTH_MAIN"
    row = _sql_codex_row(key, now=clock.now, used_percent=short_pct, resets_in_sec=reset_in_sec)
    account = _relay_codex_account(key, now=clock.now, weekly_used=67, swapped=True)
    account["limits"][0]["secondary"] = {
        "used_percent": None, "window_minutes": None, "resets_at_epoch": None,
    }
    _patch_codex_io(
        monkeypatch,
        db_rows=[row],
        bindings_payload={"bindings": [
            {"target": f"codex:{key}", "account": key, "bound": True, "needs_login": False}
        ]},
        codex_usage_payload={"fetched_at": int(clock.now.timestamp()), "accounts": [account]},
    )
    manager = SubscriptionQuotaManager(store=InMemoryReservationStore(), clock=clock)
    result = await manager.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id="patrol")
    assert result["reason"] == reason
    assert result["used_pct"] == expected_used


@pytest.mark.asyncio
async def test_codex_two_window_normal_swapped_single_relay_call_and_cache_ttl(
    isolated_llm_keys_auth, monkeypatch: pytest.MonkeyPatch
):
    clock = _Clock()
    fetched_dt = clock.now - timedelta(seconds=15)
    db_rows = [
        _sql_codex_row("CODEX_OAUTH_MAIN", now=clock.now, priority=1, used_percent=Decimal("20"), window_minutes=300),
        _sql_codex_row("CODEX_OAUTH_JINAH", now=clock.now, priority=2, used_percent=Decimal("10"), window_minutes=300),
    ]
    relay_payload = {
        "ok": True,
        "cached": False,
        "ttl_sec": 60,
        "fetched_at": int(fetched_dt.timestamp()),
        "accounts": [
            _relay_codex_account("CODEX_OAUTH_MAIN", now=clock.now, five_hour_used=25, weekly_used=48, swapped=False),
            _relay_codex_account("CODEX_OAUTH_JINAH", now=clock.now, five_hour_used=15, weekly_used=32, swapped=True),
        ],
    }
    pool, relay_calls = _patch_codex_io(
        monkeypatch,
        db_rows=db_rows,
        bindings_payload={
            "bindings": [
                {"target": "codex:CODEX_OAUTH_MAIN", "key_name": "CODEX_OAUTH_MAIN", "bound": True, "needs_login": False},
                {"target": "codex:CODEX_OAUTH_JINAH", "key_name": "CODEX_OAUTH_JINAH", "bound": True, "needs_login": False},
            ]
        },
        codex_usage_payload=relay_payload,
    )
    provider = DefaultObservationProvider()
    obs_list = await provider.fetch("codex", now=clock.now)
    assert [o.account_ref for o in obs_list] == ["codex:CODEX_OAUTH_MAIN", "codex:CODEX_OAUTH_JINAH"]
    assert all(o.observed_at == fetched_dt for o in obs_list)
    # Must call GET /codex-usage ONCE for all accounts (never per account).
    assert relay_calls.count(("GET", "/codex-usage")) == 1

    mgr = SubscriptionQuotaManager(
        observation_provider=provider,
        store=InMemoryReservationStore(),
        clock=clock,
        cache_ttl_seconds=30.0,
        max_unknown_reservations=1,
    )
    r1 = await mgr.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id="req-codex-main-1")
    assert r1["allowed"] is True
    assert r1["account_ref"] == "codex:CODEX_OAUTH_MAIN"
    assert r1["used_pct"] == 48.0
    assert r1["group"] == "codex"

    # Second call within cache TTL reuses cache and spills to swapped-order JINAH without extra relay calls.
    r2 = await mgr.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id="req-codex-jinah-1")
    assert r2["allowed"] is True
    assert r2["account_ref"] == "codex:CODEX_OAUTH_JINAH"
    assert r2["used_pct"] == 32.0
    assert pool.query_count == 2  # 1 direct fetch + 1 manager initial fetch
    assert relay_calls.count(("GET", "/codex-usage")) == 2


@pytest.mark.asyncio
async def test_codex_blocks_top_level_limits_other_account_and_other_limit_id(
    isolated_llm_keys_auth, monkeypatch: pytest.MonkeyPatch
):
    clock = _Clock()
    row = _sql_codex_row("CODEX_OAUTH_MAIN", now=clock.now, used_percent=Decimal("20"), window_minutes=300)
    bindings = {"bindings": [{"target": "codex:CODEX_OAUTH_MAIN", "key_name": "CODEX_OAUTH_MAIN", "bound": True, "needs_login": False}]}
    fetched_epoch = int((clock.now - timedelta(seconds=10)).timestamp())

    # 1) Only top-level representative limits (no accounts[]) -> NEVER used.
    _patch_codex_io(
        monkeypatch,
        db_rows=[row],
        bindings_payload=bindings,
        codex_usage_payload={
            "ok": True,
            "fetched_at": fetched_epoch,
            "limits": _relay_codex_account("CODEX_OAUTH_MAIN", now=clock.now)["limits"],
        },
    )
    mgr = SubscriptionQuotaManager(
        observation_provider=DefaultObservationProvider(),
        store=InMemoryReservationStore(),
        clock=clock,
    )
    r_top = await mgr.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id="req-top-only")
    assert r_top["allowed"] is False
    assert r_top["reason"] == "missing_required_window:weekly"

    # 2) Healthy data belongs to a DIFFERENT account (CODEX_OAUTH_OTHER) -> NEVER borrowed.
    _patch_codex_io(
        monkeypatch,
        db_rows=[row],
        bindings_payload=bindings,
        codex_usage_payload={
            "ok": True,
            "fetched_at": fetched_epoch,
            "accounts": [_relay_codex_account("CODEX_OAUTH_OTHER", now=clock.now, five_hour_used=5, weekly_used=5)],
        },
    )
    mgr.invalidate_cache()
    r_other_acct = await mgr.reserve_subscription(
        provider="codex", model_id="gpt-5.3-codex", request_id="req-other-acct"
    )
    assert r_other_acct["allowed"] is False
    assert r_other_acct["reason"] == "missing_required_window:weekly"

    # 3) Target account only has unverified limit_id (codex_bengalfox / _default) -> NEVER used.
    _patch_codex_io(
        monkeypatch,
        db_rows=[row],
        bindings_payload=bindings,
        codex_usage_payload={
            "ok": True,
            "fetched_at": fetched_epoch,
            "accounts": [
                _relay_codex_account(
                    "CODEX_OAUTH_MAIN",
                    now=clock.now,
                    five_hour_used=0,
                    weekly_used=0,
                    limit_id="codex_bengalfox",
                    extra_limits=[
                        {
                            "limit_id": "_default",
                            "primary": {"used_percent": 0, "window_minutes": 300},
                            "secondary": {"used_percent": 0, "window_minutes": 10080},
                        }
                    ],
                )
            ],
        },
    )
    mgr.invalidate_cache()
    r_other_lim = await mgr.reserve_subscription(
        provider="codex", model_id="gpt-5.3-codex", request_id="req-other-lim"
    )
    assert r_other_lim["allowed"] is False
    assert r_other_lim["reason"] == "missing_required_window:weekly"


@pytest.mark.asyncio
async def test_codex_per_account_exhaustion_retention_recovery_and_conflict(
    isolated_llm_keys_auth, monkeypatch: pytest.MonkeyPatch
):
    clock = _Clock()
    # DB reports CODEX_OAUTH_MAIN exhausted at T1 = now - 60s.
    db_exhausted = _sql_codex_row(
        "CODEX_OAUTH_MAIN",
        now=clock.now,
        used_percent=Decimal("100"),
        window_minutes=300,
        snapshot_age_sec=60.0,
    )
    bindings = {"bindings": [{"target": "codex:CODEX_OAUTH_MAIN", "key_name": "CODEX_OAUTH_MAIN", "bound": True, "needs_login": False}]}

    # 1) Older relay (T2 = now - 90s) and same-time relay (T2 = now - 60s) CANNOT clear exhaustion!
    for relay_age, rid in [(90.0, "req-exh-older"), (60.0, "req-exh-same")]:
        _patch_codex_io(
            monkeypatch,
            db_rows=[db_exhausted],
            bindings_payload=bindings,
            codex_usage_payload={
                "ok": True,
                "fetched_at": int((clock.now - timedelta(seconds=relay_age)).timestamp()),
                "accounts": [_relay_codex_account("CODEX_OAUTH_MAIN", now=clock.now, five_hour_used=20, weekly_used=30)],
            },
        )
        mgr = SubscriptionQuotaManager(
            observation_provider=DefaultObservationProvider(),
            store=InMemoryReservationStore(),
            clock=clock,
        )
        res = await mgr.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id=rid, priority="p0")
        assert res["allowed"] is False
        assert res["reason"] == "exhausted"

    # 2) Strictly newer verified observation (T2 = now - 10s > T1) for the SAME account clears exhaustion.
    _patch_codex_io(
        monkeypatch,
        db_rows=[db_exhausted],
        bindings_payload=bindings,
        codex_usage_payload={
            "ok": True,
            "fetched_at": int((clock.now - timedelta(seconds=10)).timestamp()),
            "accounts": [_relay_codex_account("CODEX_OAUTH_MAIN", now=clock.now, five_hour_used=20, weekly_used=30)],
        },
    )
    mgr_rec = SubscriptionQuotaManager(
        observation_provider=DefaultObservationProvider(),
        store=InMemoryReservationStore(),
        clock=clock,
    )
    res_ok = await mgr_rec.reserve_subscription(
        provider="codex", model_id="gpt-5.3-codex", request_id="req-exh-recovered"
    )
    assert res_ok["allowed"] is True
    assert res_ok["used_pct"] == 30.0
    assert res_ok["account_ref"] == "codex:CODEX_OAUTH_MAIN"

    # 3) Equal-timestamp disagreement (DB 20% vs Relay 35% at T = now - 60s) -> window_conflict.
    db_20 = _sql_codex_row(
        "CODEX_OAUTH_MAIN", now=clock.now, used_percent=Decimal("20"), window_minutes=300, snapshot_age_sec=60.0
    )
    _patch_codex_io(
        monkeypatch,
        db_rows=[db_20],
        bindings_payload=bindings,
        codex_usage_payload={
            "ok": True,
            "fetched_at": int((clock.now - timedelta(seconds=60)).timestamp()),
            "accounts": [_relay_codex_account("CODEX_OAUTH_MAIN", now=clock.now, five_hour_used=35, weekly_used=30)],
        },
    )
    mgr_conf = SubscriptionQuotaManager(
        observation_provider=DefaultObservationProvider(),
        store=InMemoryReservationStore(),
        clock=clock,
    )
    res_conf = await mgr_conf.reserve_subscription(
        provider="codex", model_id="gpt-5.3-codex", request_id="req-same-ts-conflict"
    )
    assert res_conf["allowed"] is False
    assert res_conf["reason"] == "window_conflict"

    # 4) Duplicate accounts[] entry for same key_name -> blocked conservatively.
    _patch_codex_io(
        monkeypatch,
        db_rows=[db_20],
        bindings_payload=bindings,
        codex_usage_payload={
            "ok": True,
            "fetched_at": int((clock.now - timedelta(seconds=10)).timestamp()),
            "accounts": [
                _relay_codex_account("CODEX_OAUTH_MAIN", now=clock.now, five_hour_used=20, weekly_used=30),
                _relay_codex_account("CODEX_OAUTH_MAIN", now=clock.now, five_hour_used=25, weekly_used=30),
            ],
        },
    )
    mgr_dup = SubscriptionQuotaManager(
        observation_provider=DefaultObservationProvider(),
        store=InMemoryReservationStore(),
        clock=clock,
    )
    res_dup = await mgr_dup.reserve_subscription(
        provider="codex", model_id="gpt-5.3-codex", request_id="req-dup-relay-acct"
    )
    assert res_dup["allowed"] is False
    assert res_dup["reason"] == "duplicate_codex_account_observation"


@pytest.mark.asyncio
async def test_codex_relay_cache_expiry_reset_errors_bad_time_and_unauth_blocks(
    isolated_llm_keys_auth, monkeypatch: pytest.MonkeyPatch
):
    from fastapi import HTTPException

    clock = _Clock()
    row = _sql_codex_row("CODEX_OAUTH_MAIN", now=clock.now, used_percent=Decimal("20"), window_minutes=300)
    bindings = {"bindings": [{"target": "codex:CODEX_OAUTH_MAIN", "key_name": "CODEX_OAUTH_MAIN", "bound": True, "needs_login": False}]}

    # 1) Relay cached response with old fetched_at (> 300s) MUST NOT extend freshness.
    _patch_codex_io(
        monkeypatch,
        db_rows=[row],
        bindings_payload=bindings,
        codex_usage_payload={
            "ok": True,
            "cached": True,
            "age_sec": 305.0,
            "ttl_sec": 60,
            "fetched_at": int((clock.now - timedelta(seconds=305)).timestamp()),
            "accounts": [_relay_codex_account("CODEX_OAUTH_MAIN", now=clock.now, five_hour_used=20, weekly_used=30)],
        },
    )
    mgr = SubscriptionQuotaManager(
        observation_provider=DefaultObservationProvider(),
        store=InMemoryReservationStore(),
        clock=clock,
    )
    r_stale = await mgr.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id="req-relay-stale")
    assert r_stale["allowed"] is False
    assert r_stale["reason"] == "observation_expired"

    # 2) Pre-reset observation (fetched_at <= resets_at_epoch <= now) -> measurement_required_after_reset.
    reset_epoch = int((clock.now - timedelta(seconds=20)).timestamp())
    pre_reset_fetched = int((clock.now - timedelta(seconds=40)).timestamp())
    _patch_codex_io(
        monkeypatch,
        db_rows=[row],
        bindings_payload=bindings,
        codex_usage_payload={
            "ok": True,
            "fetched_at": pre_reset_fetched,
            "accounts": [
                _relay_codex_account(
                    "CODEX_OAUTH_MAIN",
                    now=clock.now,
                    five_hour_used=20,
                    weekly_used=30,
                    resets_weekly_epoch=reset_epoch,
                )
            ],
        },
    )
    mgr.invalidate_cache()
    r_reset = await mgr.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id="req-pre-reset")
    assert r_reset["allowed"] is False
    assert r_reset["reason"] == "measurement_required_after_reset"

    # 3) Bad timestamps: missing fetched_at, future fetched_at, invalid resets_at_epoch -> blocked.
    for bad_payload, expected_reason, rid in [
        (
            {
                "ok": True,
                "accounts": [_relay_codex_account("CODEX_OAUTH_MAIN", now=clock.now, five_hour_used=20)],
            },
            "observation_timestamp_missing",
            "req-missing-ts",
        ),
        (
            {
                "ok": True,
                "fetched_at": int((clock.now + timedelta(seconds=30)).timestamp()),
                "accounts": [_relay_codex_account("CODEX_OAUTH_MAIN", now=clock.now, five_hour_used=20)],
            },
            "observation_timestamp_future",
            "req-future-ts",
        ),
        (
            {
                "ok": True,
                "fetched_at": int((clock.now - timedelta(seconds=10)).timestamp()),
                "accounts": [
                    _relay_codex_account("CODEX_OAUTH_MAIN", now=clock.now, five_hour_used=20, resets_weekly_epoch="bad")
                ],
            },
            "invalid_reset_timestamp",
            "req-bad-reset-ts",
        ),
    ]:
        _patch_codex_io(monkeypatch, db_rows=[row], bindings_payload=bindings, codex_usage_payload=bad_payload)
        mgr.invalidate_cache()
        r_bad = await mgr.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id=rid)
        assert r_bad["allowed"] is False
        assert r_bad["reason"] == expected_reason

    # 4) Relay timeout & 403 unauthenticated on /codex-usage -> fail closed.
    _patch_codex_io(
        monkeypatch,
        db_rows=[row],
        bindings_payload=bindings,
        codex_usage_payload={"ok": True, "fetched_at": int(clock.now.timestamp()), "accounts": []},
        codex_usage_delay=0.2,
    )
    mgr_timeout = SubscriptionQuotaManager(
        observation_provider=DefaultObservationProvider(codex_usage_timeout_seconds=0.03),
        store=InMemoryReservationStore(),
        clock=clock,
    )
    r_to = await mgr_timeout.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id="req-to")
    assert r_to["allowed"] is False
    assert r_to["reason"] == "missing_required_window:weekly"

    _patch_codex_io(
        monkeypatch,
        db_rows=[row],
        bindings_payload=bindings,
        codex_usage_payload=HTTPException(status_code=403, detail="invalid relay secret"),
    )
    mgr.invalidate_cache()
    r_403_usage = await mgr.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id="req-403-u")
    assert r_403_usage["allowed"] is False
    assert r_403_usage["reason"] == "missing_required_window:weekly"

    # 5) 403 unauthenticated on /account-bindings -> bindings_unavailable (and /codex-usage skipped).
    _, calls_403 = _patch_codex_io(
        monkeypatch,
        db_rows=[row],
        bindings_payload=HTTPException(status_code=403, detail="invalid relay secret"),
        codex_usage_payload={"ok": True, "fetched_at": int(clock.now.timestamp()), "accounts": []},
    )
    mgr.invalidate_cache()
    r_403_bind = await mgr.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id="req-403-b")
    assert r_403_bind["allowed"] is False
    assert r_403_bind["reason"] == "bindings_unavailable"
    assert ("GET", "/codex-usage") not in calls_403

    # 6) Binding mismatch (email label vs actual_account) & unbound -> blocked even with fresh relay.
    row_email = _sql_codex_row(
        "CODEX_OAUTH_MAIN", now=clock.now, label="owner@example.com", used_percent=Decimal("20"), window_minutes=300
    )
    healthy_relay = {
        "ok": True,
        "fetched_at": int((clock.now - timedelta(seconds=10)).timestamp()),
        "accounts": [_relay_codex_account("CODEX_OAUTH_MAIN", now=clock.now, five_hour_used=20, weekly_used=30)],
    }
    _patch_codex_io(
        monkeypatch,
        db_rows=[row_email],
        bindings_payload={
            "bindings": [
                {
                    "target": "codex:CODEX_OAUTH_MAIN",
                    "bound": True,
                    "needs_login": False,
                    "actual_account": "stranger@example.com",
                }
            ]
        },
        codex_usage_payload=healthy_relay,
    )
    mgr.invalidate_cache()
    r_mis = await mgr.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id="req-bind-mismatch")
    assert r_mis["allowed"] is False
    assert r_mis["reason"] == "account_mismatch"

    _patch_codex_io(
        monkeypatch,
        db_rows=[row],
        bindings_payload={"bindings": [{"target": "codex:CODEX_OAUTH_MAIN", "key_name": "CODEX_OAUTH_MAIN", "bound": False, "needs_login": False}]},
        codex_usage_payload=healthy_relay,
    )
    mgr.invalidate_cache()
    r_unb = await mgr.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id="req-unbound")
    assert r_unb["allowed"] is False
    assert r_unb["reason"] == "account_unbound"


@pytest.mark.asyncio
@pytest.mark.parametrize("binding", [
    {"target": "codex:CODEX_OAUTH_MAIN"},
    {"target": "codex:CODEX_OAUTH_MAIN", "bound": True, "needs_login": False},
    {"target": "codex:CODEX_OAUTH_MAIN", "bound": True, "needs_login": None, "key_name": "CODEX_OAUTH_MAIN"},
    {"target": "codex:CODEX_OAUTH_MAIN", "bound": True, "needs_login": False, "account": "OTHER"},
])
async def test_codex_unknown_binding_fails_closed(isolated_llm_keys_auth, monkeypatch, binding):
    clock = _Clock()
    _patch_codex_io(monkeypatch, db_rows=[_sql_codex_row("CODEX_OAUTH_MAIN", now=clock.now)],
                    bindings_payload={"bindings": [binding]},
                    codex_usage_payload={"fetched_at": int(clock.now.timestamp()), "accounts": [
                        _relay_codex_account("CODEX_OAUTH_MAIN", now=clock.now)]})
    mgr = SubscriptionQuotaManager(observation_provider=DefaultObservationProvider(),
                                   store=InMemoryReservationStore(), clock=clock)
    result = await mgr.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id="binding")
    assert not result["allowed"]
    assert result["reason"] in {"account_unbound", "binding_login_unknown", "binding_account_unverified"}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["mixed_limits", "reset_conflict", "duplicate_reset", "duplicate_used", "duplicate_expired"])
async def test_codex_conflicting_relay_windows_block_reservation(isolated_llm_keys_auth, monkeypatch, case):
    clock = _Clock()
    key = "CODEX_OAUTH_MAIN"
    row = _sql_codex_row(key, now=clock.now, snapshot_age_sec=10, used_percent=25)
    account = _relay_codex_account(key, now=clock.now, five_hour_used=25)
    limits = account["limits"]
    if case == "mixed_limits":
        weekly = limits[0].pop("secondary")
        limits.append({"limit_id": "codex_cli", "primary": weekly})
    elif case == "reset_conflict":
        row["resets_at"] = clock.now + timedelta(seconds=10)
    else:
        duplicate = dict(limits[0]["primary"])
        if case == "duplicate_used":
            duplicate["used_percent"] = 26
        elif case == "duplicate_expired":
            duplicate["resets_at_epoch"] = int((clock.now - timedelta(seconds=1)).timestamp())
        else:
            duplicate["resets_at_epoch"] += 10
        limits.append({"limit_id": "codex", "primary": duplicate})
    _patch_codex_io(monkeypatch, db_rows=[row],
                    bindings_payload={"bindings": [{"target": f"codex:{key}", "key_name": key,
                                                      "bound": True, "needs_login": False}]},
                    codex_usage_payload={"fetched_at": int((clock.now - timedelta(seconds=10)).timestamp()),
                                         "accounts": [account]})
    mgr = SubscriptionQuotaManager(observation_provider=DefaultObservationProvider(),
                                   store=InMemoryReservationStore(), clock=clock)
    result = await mgr.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id=case)
    assert not result["allowed"]
    assert result["reason"] in {"incomplete_codex_limit", "window_conflict"}
    if case == "reset_conflict":
        clock.advance(11)
        mgr.invalidate_cache()
        result = await mgr.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id="later")
        assert not result["allowed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["timestamp", "reset_elapsed", "stale"])
async def test_codex_duplicate_db_windows_are_all_checked(isolated_llm_keys_auth, change):
    clock = _Clock()
    row = _sql_codex_row("CODEX_OAUTH_MAIN", now=clock.now)
    base = {"period": "five-hour", "used_percent": 20, "collected_at": clock.now}
    duplicate = dict(base)
    if change == "timestamp":
        duplicate["collected_at"] -= timedelta(seconds=1)
    else:
        duplicate[change] = True
    row["windows"] = [base, duplicate, {"period": "weekly", "used_percent": 20, "collected_at": clock.now}]
    observations = adapt_codex_observations([row], bindings={"CODEX_OAUTH_MAIN": {
        "key_name": "CODEX_OAUTH_MAIN", "bound": True, "needs_login": False}}, now=clock.now)
    mgr = SubscriptionQuotaManager(observation_provider=_MockObservationProvider({"codex": observations}),
                                   store=InMemoryReservationStore(), clock=clock)
    result = await mgr.reserve_subscription(provider="codex", model_id="gpt-5.3-codex", request_id=change)
    assert result["allowed"] is False
    assert result["reason"] == "window_conflict"


@pytest.mark.asyncio
@pytest.mark.parametrize("store_kind", ["memory", "redis"])
async def test_project_account_filter_applies_to_reservation_and_reuse(store_kind):
    *_, manager = _make_two_slot_anthropic_manager(store_kind)
    args = dict(provider="anthropic", model_id="claude-sonnet-4-6", request_id="project-turn")
    result = await manager.reserve_subscription(**args, allowed_accounts=frozenset({"anthropic:slot2"}))
    assert result["allowed"] and result["account_ref"] == "anthropic:slot2"
    for allowed in (frozenset(), frozenset({"anthropic:slot1"})):
        retry = await manager.reserve_subscription(**args, allowed_accounts=allowed)
        assert not retry["allowed"]
