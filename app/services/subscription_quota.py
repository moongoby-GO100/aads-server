"""Account-attributed subscription quota observation and shared atomic reservation.

Provides the common contract for 오비스(Ohvis) subscription routing across
``antigravity``, ``codex``, and ``anthropic`` (subscription-only):

    await reserve_subscription(
        provider=...,
        model_id=...,
        request_id=...,
        priority="normal",
        dry_run=False,
    )
    await finish_subscription(
        reservation_id=...,
        outcome="consumed" | "cancelled" | "uncertain",
    )

Design invariants:
- Fail closed on missing, expired, mismatched, conflicting, auth-failed, or
  store-error states (after at most one observation refresh).
- Original-timestamp freshness: AGY > 180s (or stale), others > 300s.
- Require a fresh post-reset measurement after any window reset.
- Antigravity requires both windows. Anthropic and Codex may use weekly usage
  alone when the same fresh observation explicitly reports a missing five-hour
  window (including Anthropic zero without a reset). Missing or partial data blocks allocation. An active measured
  five-hour window still counts until reset.
- AGY Gemini (including Neon/Helium/Hydrogen aliases and all reasoning effort
  suffixes) shares one pool; AGY ``Claude and GPT`` is excluded until
  authority/quality is proven; external subscriptions remain strictly isolated.
- Never double-convert ``remaining_percent`` to ``used_percent``.
- Never release ``consumed`` or ``uncertain`` reservations before a newer
  observation arrives (prevents over-allocation between polls).
- ``dry_run=True`` performs zero writes to the shared store.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, Protocol

from app.core.agy_quota import _antigravity_groups, _antigravity_usage
from app.core.claude_slots import KEY_NAME_TO_SLOT, STRICT_LOGIN_SLOTS

logger = logging.getLogger(__name__)

# ── Public constants ──────────────────────────────────────────────────────────

SUBSCRIPTION_PROVIDERS = frozenset({"antigravity", "codex", "anthropic"})
VALID_PRIORITIES = frozenset({"normal", "important", "p0"})
VALID_OUTCOMES = frozenset({"consumed", "cancelled", "uncertain"})

PRIORITY_THRESHOLDS: dict[str, float] = {
    "normal": 80.0,
    "important": 95.0,
    "p0": 100.0,
}

AGY_MAX_AGE_SECONDS = 180.0
DEFAULT_MAX_AGE_SECONDS = 300.0

DEFAULT_RESERVATION_TTL_SECONDS = 300.0
DEFAULT_UNSETTLED_TTL_SECONDS = 360.0
DEFAULT_REQUEST_DEDUP_TTL_SECONDS = 600.0
DEFAULT_UNKNOWN_RESERVATION_WEIGHT_PCT = 1.0
DEFAULT_MAX_UNKNOWN_RESERVATIONS = 4
DEFAULT_OBSERVATION_CACHE_TTL_SECONDS = 30.0
DEFAULT_CODEX_USAGE_TIMEOUT_SECONDS = 5.0

REQUIRED_WINDOW_PERIODS: tuple[Literal["weekly", "five-hour"], ...] = ("weekly", "five-hour")
_CODEX_VERIFIED_LIMIT_IDS = frozenset({"codex", "codex_cli", "primary"})
_CODEX_WINDOW_MINUTES_TO_PERIOD: dict[int, Literal["weekly", "five-hour"]] = {
    300: "five-hour",
    10080: "weekly",
}

# AGY Gemini alias / family matching (Neon, Helium, Hydrogen, Carbon, Argon, Gemini)
_AGY_EFFORT_SUFFIX_RE = r"(?:-(?:minimal|low|medium|high|xhigh))?"
_AGY_GEMINI_MODEL_RE = re.compile(
    rf"^(?:gemini(?:-[a-z0-9._]+)*|(?:neon|helium|hydrogen|carbon|argon)(?:-[a-z0-9._]+)*|antigravity(?:-(?:pro|flash))?){_AGY_EFFORT_SUFFIX_RE}$",
    re.IGNORECASE,
)
_AGY_CLAUDE_GPT_MODEL_RE = re.compile(
    r"^(?:claude(?:-[a-z0-9._]+)*|gpt(?:-[a-z0-9._]+)*|chatgpt(?:-[a-z0-9._]+)*|codex(?:-[a-z0-9._]+)*|o[134](?:-[a-z0-9._]+)*)$",
    re.IGNORECASE,
)
_ANTHROPIC_MODEL_RE = re.compile(r"^claude(?:-[a-z0-9._]+)+$", re.IGNORECASE)
_CODEX_MODEL_RE = re.compile(
    r"^(?:gpt(?:-[a-z0-9._]+)+|codex(?:-[a-z0-9._]+)*|o[134](?:-[a-z0-9._]+)*)$",
    re.IGNORECASE,
)

# ── Data models ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class WindowObservation:
    period: Literal["weekly", "five-hour"]
    used_percent: float | None
    remaining_percent: float | None = None
    reset_at: datetime | None = None
    collected_at: datetime | None = None
    stale: bool = False
    disabled: bool = False
    reset_elapsed: bool = False
    estimated_after_reset: bool = False
    last_reset_at: datetime | None = None
    explicit_exhausted: bool = False
    # Set only by the provider adapters, before parsing can turn bad data into None.
    unreported: bool = False


@dataclass(frozen=True)
class AccountObservation:
    provider: str
    account_ref: str
    priority: int = 1
    state: str = "ok"
    is_active: bool = True
    manual_disabled: bool = False
    needs_login: bool = False
    binding_mismatch: bool = False
    subscription_hold: bool = False
    token_alive: bool | None = None
    rate_limited_until: datetime | None = None
    explicit_exhausted: bool = False
    auth_error: str | None = None
    conflict_error: str | None = None
    groups: dict[str, list[WindowObservation]] = field(default_factory=dict)
    group_models: dict[str, list[str]] = field(default_factory=dict)
    observed_at: datetime | None = None
    source: str = ""
    previous_short: WindowObservation | None = None


@dataclass(frozen=True)
class _CandidateEvaluation:
    eligible: bool
    reason: str
    account_ref: str | None
    group: str | None
    used_pct: float | None
    observed_at: datetime | None = None
    # Higher severity block reasons are preferred when summarizing all-failed accounts.
    severity: int = 0
    weekly_only: bool = False


# ── Helpers ───────────────────────────────────────────────────────────────────


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _valid_percent(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        fval = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(fval) or not (0.0 <= fval <= 100.0):
        return None
    return fval


def _parse_epoch_dt(value: Any) -> datetime | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        fval = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(fval) or fval <= 0.0:
        return None
    try:
        return datetime.fromtimestamp(fval, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _codex_window_period(window_minutes: Any) -> Literal["weekly", "five-hour"] | None:
    if window_minutes is None or isinstance(window_minutes, bool):
        return None
    if isinstance(window_minutes, int):
        return _CODEX_WINDOW_MINUTES_TO_PERIOD.get(window_minutes)
    if isinstance(window_minutes, (float, Decimal)):
        try:
            fval = float(window_minutes)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(fval) or not fval.is_integer():
            return None
        return _CODEX_WINDOW_MINUTES_TO_PERIOD.get(int(fval))
    return None


def _result(
    *,
    allowed: bool,
    reason: str,
    used_pct: float | None = None,
    reservation_id: str | None = None,
    account_ref: str | None = None,
    group: str | None = None,
) -> dict[str, Any]:
    return {
        "allowed": bool(allowed),
        "reason": str(reason),
        "used_pct": round(float(used_pct), 4) if used_pct is not None else None,
        "reservation_id": reservation_id,
        "account_ref": account_ref,
        "group": group,
    }


def resolve_model_group(
    provider: str,
    model_id: str,
    observed_group_models: dict[str, list[str]] | None = None,
) -> tuple[str | None, str | None]:
    """Resolve ``(group, block_reason)`` for an unprefixed registered model ID."""
    if not isinstance(model_id, str):
        return None, "invalid_model_id"
    cleaned = model_id.strip()
    if not cleaned or cleaned != model_id or "/" in cleaned or ":" in cleaned or " " in cleaned:
        return None, "invalid_model_id"
    lowered = cleaned.lower()

    if provider == "antigravity":
        in_gemini = False
        in_claude_gpt = False
        if observed_group_models:
            gemini_models = {m.strip().lower() for m in observed_group_models.get("Gemini", []) if isinstance(m, str)}
            cg_models = {
                m.strip().lower() for m in observed_group_models.get("Claude and GPT", []) if isinstance(m, str)
            }
            in_gemini = lowered in gemini_models
            in_claude_gpt = lowered in cg_models
            if in_gemini and in_claude_gpt:
                return None, "model_group_conflict"

        is_claude_gpt = in_claude_gpt or bool(_AGY_CLAUDE_GPT_MODEL_RE.match(lowered))
        is_gemini = in_gemini or bool(_AGY_GEMINI_MODEL_RE.match(lowered))
        if is_claude_gpt and is_gemini:
            return None, "model_group_conflict"
        if is_claude_gpt:
            return "Claude and GPT", "agy_claude_gpt_excluded"
        if is_gemini:
            return "Gemini", None
        return None, "unknown_model_group"

    if provider == "anthropic":
        if _ANTHROPIC_MODEL_RE.match(lowered):
            return "claude", None
        if _AGY_GEMINI_MODEL_RE.match(lowered) or _CODEX_MODEL_RE.match(lowered):
            return None, "provider_model_mismatch"
        return None, "unknown_model_group"

    if provider == "codex":
        if _CODEX_MODEL_RE.match(lowered):
            return "codex", None
        if _ANTHROPIC_MODEL_RE.match(lowered) or _AGY_GEMINI_MODEL_RE.match(lowered):
            return None, "provider_model_mismatch"
        return None, "unknown_model_group"

    return None, "unsupported_provider"


# ── Observation adapters (reusing agy_quota & llm_keys matching) ──────────────


def _is_pre_adapted_agy_groups(groups: Any) -> bool:
    if not isinstance(groups, list) or not groups:
        return False
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("windows"), list):
            return False
        for window in group["windows"]:
            if not isinstance(window, dict):
                return False
            if "used_percent" in window and "collected_at" in window and "stale" in window:
                return True
    return False


def adapt_antigravity_observation(
    binding: dict[str, Any] | None,
    *,
    email: str | None = None,
    state: str | None = None,
    relay_available: bool = True,
    now: datetime | None = None,
    account_ref: str = "antigravity:host",
    is_active: bool = True,
    manual_disabled: bool = False,
    priority: int = 1,
) -> AccountObservation:
    """Adapt an Antigravity observation reusing ``app.core.agy_quota``.

    Accepts either raw collector bindings (``remaining_percent`` only) or
    already-adapted ``_antigravity_usage`` / ``_antigravity_groups`` payloads,
    strictly avoiding double ``remaining -> used`` conversion.
    """
    eff_now = now or _utc_now()
    if not isinstance(binding, dict) or not binding:
        return AccountObservation(
            provider="antigravity",
            account_ref=account_ref,
            priority=priority,
            state="unknown" if state is None else state,
            is_active=is_active,
            manual_disabled=manual_disabled,
            auth_error="binding_missing",
            source="agy_cli_usage",
        )

    eff_email = email if email is not None else (
        binding.get("actual_account") or binding.get("account") or binding.get("quota_account")
    )
    if not isinstance(eff_email, str) or not eff_email.strip():
        eff_email = None
    else:
        eff_email = eff_email.strip()

    needs_login = bool(binding.get("needs_login")) or binding.get("runtime_auth_status") == "login_required"
    binding_mismatch = bool(binding.get("binding_mismatch"))
    quota_account = binding.get("quota_account")
    if (
        eff_email
        and isinstance(quota_account, str)
        and quota_account.strip()
        and quota_account.strip().casefold() != eff_email.casefold()
    ):
        binding_mismatch = True

    if state is not None:
        eff_state = state
    elif manual_disabled or not is_active:
        eff_state = "inactive"
    elif needs_login:
        eff_state = "needs_login"
    elif binding.get("state") in {"ok", "inactive", "needs_login", "rate_limited", "unknown"}:
        eff_state = str(binding["state"])
    elif binding.get("bound") is True or binding.get("usage_status") == "available":
        eff_state = "ok"
    else:
        eff_state = "unknown"

    auth_error: str | None = None
    if not relay_available:
        auth_error = "relay_unavailable"
    elif binding.get("runtime_auth_status") == "unknown":
        auth_error = "runtime_auth_unknown"
    elif binding.get("usage_status") in {"collection_failed", "unsupported", "not_measured", "unknown", "login_required"}:
        auth_error = f"usage_{binding.get('usage_status')}"

    conflict_error: str | None = None
    adapted_groups: list[dict[str, Any]] = []
    raw_groups = binding.get("groups")

    if raw_groups is not None and _is_pre_adapted_agy_groups(raw_groups):
        # Already converted by _antigravity_groups: NEVER subtract from 100 again!
        if binding.get("usage_status") == "stale":
            auth_error = auth_error or "observation_expired"
        for grp in raw_groups:
            if not isinstance(grp, dict) or not isinstance(grp.get("name"), str):
                conflict_error = "invalid_agy_group"
                break
            adapted_groups.append(grp)
    elif raw_groups is not None:
        # Raw collector binding: pass through app.core.agy_quota._antigravity_groups ONCE.
        # Pass now=eff_now so unit tests with deterministic clocks work cleanly.
        adapted_groups = _antigravity_groups(
            dict(binding, usage_status="collection_failed") if not relay_available else binding,
            eff_email,
            eff_state,
            now=eff_now,
        )
        if not adapted_groups and auth_error is None and not binding_mismatch and not needs_login:
            # _antigravity_groups returns [] on invalid/future/unattributed/mismatch data.
            if binding.get("usage_source") != "agy_cli_usage":
                auth_error = "unattributed_usage_source"
            else:
                auth_error = "invalid_agy_observation"
    else:
        # Legacy scalar windows fallback via _antigravity_usage
        usage = _antigravity_usage(binding, eff_email, eff_state, relay_available=relay_available)
        if usage.get("usage_status") != "available" and auth_error is None:
            auth_error = f"usage_{usage.get('usage_status')}"
        adapted_groups = list(usage.get("groups") or [])

    parsed_groups: dict[str, list[WindowObservation]] = {}
    group_models: dict[str, list[str]] = {}
    observed_times: list[datetime] = []

    for grp in adapted_groups:
        gname = grp.get("name")
        if not isinstance(gname, str) or gname not in {"Gemini", "Claude and GPT"}:
            conflict_error = "unknown_agy_group"
            continue
        models = grp.get("models")
        if isinstance(models, list):
            group_models[gname] = [m for m in models if isinstance(m, str) and m.strip()]

        win_list: list[WindowObservation] = []
        for win in grp.get("windows") or []:
            if not isinstance(win, dict):
                conflict_error = "invalid_window"
                continue
            period = win.get("period")
            if period not in {"weekly", "five-hour"}:
                conflict_error = "invalid_window_period"
                continue
            win_account = win.get("account")
            if (
                eff_email
                and isinstance(win_account, str)
                and win_account.strip()
                and win_account.strip().casefold() != eff_email.casefold()
            ):
                binding_mismatch = True

            collected_at = _parse_dt(win.get("collected_at") or binding.get("usage_collected_at"))
            if collected_at is not None:
                observed_times.append(collected_at)
            reset_at = _parse_dt(win.get("reset_at"))
            used_pct = _valid_percent(win.get("used_percent"))
            rem_pct = _valid_percent(win.get("remaining_percent"))
            disabled = bool(win.get("disabled"))
            stale = bool(win.get("stale")) or binding.get("usage_status") == "stale"

            # Guard against inconsistent pre-adapted values (double-conversion corruption).
            if used_pct is not None and rem_pct is not None:
                if abs((100.0 - rem_pct) - used_pct) > 0.2:
                    conflict_error = "remaining_used_mismatch"
            elif used_pct is None and rem_pct is not None and not stale and not disabled:
                used_pct = round(100.0 - rem_pct, 4)

            explicit_exhausted = (rem_pct == 0.0) or (used_pct is not None and used_pct >= 100.0)
            win_list.append(
                WindowObservation(
                    period=period,
                    used_percent=used_pct,
                    remaining_percent=rem_pct,
                    reset_at=reset_at,
                    collected_at=collected_at,
                    stale=stale,
                    disabled=disabled,
                    explicit_exhausted=explicit_exhausted,
                )
            )
        parsed_groups[gname] = win_list

    obs_at = min(observed_times) if observed_times else _parse_dt(binding.get("usage_collected_at"))
    return AccountObservation(
        provider="antigravity",
        account_ref=account_ref,
        priority=priority,
        state=eff_state,
        is_active=is_active,
        manual_disabled=manual_disabled,
        needs_login=needs_login,
        binding_mismatch=binding_mismatch,
        auth_error=auth_error,
        conflict_error=conflict_error,
        groups=parsed_groups,
        group_models=group_models,
        observed_at=obs_at,
        source="agy_cli_usage",
    )


def _llm_keys_helpers():
    """Lazy import of existing matching helpers from app.api.llm_keys."""
    from app.api.llm_keys import _account_state, _anthropic_slot_map, _binding_account_mismatch

    return _account_state, _anthropic_slot_map, _binding_account_mismatch


def _anthropic_short_unreported(win: dict[str, Any]) -> bool:
    # The tracker uses 300 minutes and may store an unreported window as zero.
    return (
        "used_percent" in win
        and (
            win["used_percent"] is None
            or (_valid_percent(win["used_percent"]) == 0.0 and win.get("last_reset_at") is None)
        )
        and ("reset_at" in win or "resets_at" in win)
        and win.get("reset_at") is None
        and win.get("resets_at") is None
        and win.get("resets_at_epoch") is None
        and win.get("remaining_percent") is None
        and win.get("window_minutes") in (None, 300)
    )


def adapt_anthropic_observations(
    db_rows: list[dict[str, Any]],
    slot_usage_rows: list[dict[str, Any]],
    *,
    bindings: dict[str, dict[str, Any]] | None = None,
    oauth_records: list[dict[str, Any]] | None = None,
    slot_of: dict[str, str] | None = None,
    slot_subscriptions: dict[str, dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> list[AccountObservation]:
    """Adapt Claude subscription accounts & slot snapshots reusing llm_keys helpers.

    Guarantees:
    - Blank/empty ``slot`` observations (e.g., ``slot=""`` reporting 0%) are
      strictly ignored and can never overwrite or substitute for a real slot
      (e.g., slot2 at 100% stays exhausted).
    - Conflicting rows for the same slot preserve exhaustion (fail closed).
    """
    eff_now = now or _utc_now()
    _account_state, _anthropic_slot_map, _binding_account_mismatch = _llm_keys_helpers()

    resolved_slot_of: dict[str, str] = {}
    if oauth_records:
        resolved_slot_of.update(_anthropic_slot_map(oauth_records))
    if slot_of:
        resolved_slot_of.update(slot_of)
    for row in db_rows:
        key_name = str(row.get("key_name") or "")
        mapped = KEY_NAME_TO_SLOT.get(key_name)
        if mapped and key_name not in resolved_slot_of:
            resolved_slot_of[key_name] = f"slot{mapped}"

    # Group valid non-empty slot usage rows by canonical "slot<N>".
    # Empty/blank/unattributed slots are rejected and NEVER merged into real slots.
    usage_by_slot: dict[str, list[dict[str, Any]]] = {}
    for srow in slot_usage_rows or []:
        if not isinstance(srow, dict):
            continue
        raw_slot = srow.get("slot")
        if raw_slot is None:
            raw_slot = srow.get("account_slot")
        slot_str = str(raw_slot or "").strip()
        if not slot_str:
            # Explicitly ignore empty slot observations (e.g., blank slot 0%).
            continue
        slot_key = slot_str if slot_str.startswith("slot") else f"slot{slot_str}"
        usage_by_slot.setdefault(slot_key, []).append(srow)

    results: list[AccountObservation] = []
    for row in sorted(db_rows, key=lambda r: (int(r.get("priority") or 999), str(r.get("key_name") or ""))):
        key_name = str(row.get("key_name") or "").strip()
        slot_key = resolved_slot_of.get(key_name)
        slot_num = slot_key[4:] if slot_key and slot_key.startswith("slot") else ""
        account_ref = f"anthropic:{slot_key}" if slot_key else (f"anthropic:{key_name}" if key_name else "")

        binding = bindings.get(slot_key) if (bindings is not None and slot_key) else None
        binding_mismatch = bool(binding and binding.get("binding_mismatch")) or _binding_account_mismatch(
            row.get("label"), binding
        )
        if binding_mismatch and binding is not None:
            binding = {**binding, "needs_login": True, "reason": "account_mismatch"}

        quarantined_slot = (
            bool(slot_num)
            and slot_num in STRICT_LOGIN_SLOTS
            and not row.get("is_active")
            and not row.get("manual_disabled")
        )
        row_for_state = {
            "manual_disabled": bool(row.get("manual_disabled")),
            "is_active": bool(row.get("is_active", True)),
            "rate_limited_until": _parse_dt(row.get("rate_limited_until")),
        }
        state = "needs_login" if quarantined_slot else _account_state(row_for_state, binding, eff_now)
        sub = (slot_subscriptions or {}).get(slot_num) or {}

        auth_error: str | None = None
        if not slot_key:
            auth_error = "unmapped_anthropic_slot"
        elif bindings is None:
            auth_error = "bindings_unavailable"
        elif binding and binding.get("bound") is False:
            auth_error = "account_unbound"

        slot_rows = usage_by_slot.get(slot_key or "", []) if not binding_mismatch else []
        windows: list[WindowObservation] = []
        conflict_error: str | None = None
        explicit_exhausted = False
        token_alive: bool | None = None
        observed_times: list[datetime] = []

        if len(slot_rows) > 1:
            # Multiple conflicting rows for the same slot: preserve exhaustion if any row is exhausted.
            conflict_error = "duplicate_slot_observation"

        for srow in slot_rows:
            if "token_alive" in srow and srow["token_alive"] is not None:
                token_alive = bool(srow["token_alive"]) if token_alive is None else (token_alive and bool(srow["token_alive"]))
            if srow.get("last_resort") and srow.get("enabled") is False:
                auth_error = auth_error or "last_resort_disabled"
            if srow.get("error") or srow.get("ok") is False:
                auth_error = auth_error or "slot_usage_unavailable"
            raw_sampled = srow.get("sampled_at", srow.get("fetched_at"))
            sampled_at = _parse_dt(raw_sampled)
            if raw_sampled is not None and sampled_at is None:
                conflict_error = conflict_error or "invalid_anthropic_window"
            if sampled_at is not None:
                observed_times.append(sampled_at)

            if str(srow.get("unified_status") or "").lower() == "rejected":
                explicit_exhausted = True

            for key_name_win, period in (("primary", "five-hour"), ("secondary", "weekly")):
                win = srow.get(key_name_win)
                if not isinstance(win, dict):
                    continue
                used_pct = _valid_percent(win.get("used_percent"))
                if used_pct is not None and used_pct >= 100.0:
                    explicit_exhausted = True
                raw_reset = win.get("resets_at")
                if raw_reset is None:
                    raw_reset = win.get("reset_at")
                reset_at = _parse_dt(raw_reset)
                last_reset_at = _parse_dt(win.get("last_reset_at"))
                collected_at = _parse_dt(win["collected_at"]) if "collected_at" in win else sampled_at
                if (win.get("last_reset_at") is not None and last_reset_at is None) or (
                    "collected_at" in win and collected_at is None
                ):
                    conflict_error = conflict_error or "invalid_anthropic_window"
                unreported = (
                    period == "five-hour"
                    and _anthropic_short_unreported(win)
                    and collected_at is not None
                    and (sampled_at is None or collected_at == sampled_at)
                )
                if reset_at is None and (raw_reset is not None or period == "five-hour"):
                    used_pct = None
                if win.get("window_minutes") is not None and _codex_window_period(win["window_minutes"]) != period:
                    used_pct = None
                windows.append(
                    WindowObservation(
                        period=period,
                        used_percent=used_pct,
                        reset_at=reset_at,
                        collected_at=collected_at,
                        stale=bool(srow.get("stale") or win.get("stale")),
                        disabled=bool(win.get("disabled")),
                        reset_elapsed=bool(win.get("reset_elapsed")),
                        estimated_after_reset=bool(win.get("estimated_after_reset")),
                        last_reset_at=last_reset_at,
                        explicit_exhausted=bool(win.get("explicit_exhausted"))
                        or (used_pct is not None and used_pct >= 100.0),
                        unreported=unreported,
                    )
                )

        results.append(
            AccountObservation(
                provider="anthropic",
                account_ref=account_ref,
                priority=int(row.get("priority") or 999),
                state=state,
                is_active=bool(row.get("is_active", True)),
                manual_disabled=bool(row.get("manual_disabled")),
                needs_login=quarantined_slot or bool(binding and binding.get("needs_login")),
                binding_mismatch=binding_mismatch,
                subscription_hold=bool(sub.get("hold")),
                token_alive=token_alive,
                rate_limited_until=_parse_dt(row.get("rate_limited_until")),
                explicit_exhausted=explicit_exhausted,
                auth_error=auth_error,
                conflict_error=conflict_error,
                groups={"claude": windows} if windows else {},
                observed_at=min(observed_times) if observed_times else None,
                source="claude_max_usage_snapshot",
            )
        )
    return results


@dataclass
class _RelayCodexAccountData:
    windows_by_period: dict[str, list[WindowObservation]] = field(
        default_factory=lambda: {"weekly": [], "five-hour": []}
    )
    windows_by_limit: dict[str, dict[str, list[WindowObservation]]] = field(default_factory=dict)
    unknown_exhausted_ts: list[datetime | None] = field(default_factory=list)
    conflict_error: str | None = None
    entry_count: int = 0


def _is_valid_subscription_window(win: WindowObservation, *, now: datetime) -> bool:
    if win.collected_at is None or win.collected_at.tzinfo is None:
        return False
    age = (now - win.collected_at).total_seconds()
    if age < 0 or age > DEFAULT_MAX_AGE_SECONDS:
        return False
    if win.stale or win.disabled or win.reset_elapsed or win.estimated_after_reset:
        return False
    if win.last_reset_at is not None and win.collected_at <= win.last_reset_at:
        return False
    if win.reset_at is not None and win.reset_at <= now and win.collected_at <= win.reset_at:
        return False
    return _valid_percent(win.used_percent) is not None


def _extract_codex_relay_observations(
    relay_usage: dict[str, Any] | None,
) -> dict[str, _RelayCodexAccountData]:
    """Extract per-account Codex windows strictly from authenticated GET /codex-usage.

    Rules:
    - Never use top-level representative ``limits``; require ``accounts[]`` list.
    - Match strictly by exact non-empty ``accounts[].key_name``.
    - Use only verified Codex ``limit_id`` buckets (never fall back to ``limits[0]``
      or other-model buckets such as ``codex_bengalfox``).
    - Classify measured windows by ``window_minutes`` (300 / 10080). Only a
      fully null companion to a weekly window can mark the five-hour quota unreported.
    - Preserve original ``fetched_at`` epoch and ``resets_at_epoch`` without extending.
    """
    if not isinstance(relay_usage, dict):
        return {}
    if relay_usage.get("error") or relay_usage.get("ok") is False:
        return {}
    accounts = relay_usage.get("accounts")
    if not isinstance(accounts, list):
        return {}

    top_fetched_at = _parse_epoch_dt(relay_usage.get("fetched_at"))
    by_key: dict[str, _RelayCodexAccountData] = {}

    for acct in accounts:
        if not isinstance(acct, dict):
            continue
        key_name = acct.get("key_name")
        if not isinstance(key_name, str) or not key_name or key_name != key_name.strip():
            continue
        data = by_key.setdefault(key_name, _RelayCodexAccountData())
        data.entry_count += 1
        if data.entry_count > 1:
            data.conflict_error = data.conflict_error or "duplicate_codex_account_observation"
        if acct.get("error") or acct.get("ok") is False or acct.get("parse_warning"):
            continue

        acct_fetched_at = _parse_epoch_dt(acct["fetched_at"]) if "fetched_at" in acct else top_fetched_at
        limits = acct.get("limits")
        if not isinstance(limits, list):
            continue

        for lim in limits:
            if not isinstance(lim, dict):
                continue
            raw_limit_id = lim.get("limit_id")
            if not isinstance(raw_limit_id, str) or raw_limit_id.strip().lower() not in _CODEX_VERIFIED_LIMIT_IDS:
                continue
            limit_id = raw_limit_id.strip().lower()
            limit_windows = data.windows_by_limit.setdefault(limit_id, {"weekly": [], "five-hour": []})
            for slot_name, other_name in (("primary", "secondary"), ("secondary", "primary")):
                slot = lim.get(slot_name)
                if not isinstance(slot, dict) or not slot:
                    continue
                period = _codex_window_period(slot.get("window_minutes"))
                used_pct = _valid_percent(slot.get("used_percent"))
                other = lim.get(other_name)
                unreported = (
                    isinstance(other, dict)
                    and _codex_window_period(other.get("window_minutes")) == "weekly"
                    and all(
                        key in slot and slot[key] is None
                        for key in ("used_percent", "window_minutes", "resets_at_epoch")
                    )
                    and slot.get("reset_at") is None
                    and slot.get("resets_at") is None
                    and slot.get("remaining_percent") is None
                )
                if unreported:
                    period = "five-hour"
                raw_reset_epoch = slot.get("resets_at_epoch")
                if raw_reset_epoch is not None:
                    reset_at = _parse_epoch_dt(raw_reset_epoch)
                    if reset_at is None:
                        data.conflict_error = data.conflict_error or "invalid_reset_timestamp"
                else:
                    raw_reset = slot.get("resets_at")
                    if raw_reset is None:
                        raw_reset = slot.get("reset_at")
                    reset_at = _parse_dt(raw_reset)
                    if raw_reset is not None and reset_at is None:
                        data.conflict_error = data.conflict_error or "invalid_reset_timestamp"

                if period is None:
                    if used_pct is not None and used_pct >= 100.0:
                        data.unknown_exhausted_ts.append(acct_fetched_at)
                    continue
                last_reset_at = _parse_dt(slot.get("last_reset_at"))
                if slot.get("last_reset_at") is not None and last_reset_at is None:
                    data.conflict_error = data.conflict_error or "invalid_reset_timestamp"
                if not unreported and (used_pct is None or (period == "five-hour" and reset_at is None)):
                    data.conflict_error = data.conflict_error or "invalid_codex_window"
                    continue
                window = WindowObservation(
                    period=period,
                    used_percent=used_pct,
                    reset_at=reset_at,
                    collected_at=acct_fetched_at,
                    stale=bool(
                        relay_usage.get("stale") or acct.get("stale") or lim.get("stale") or slot.get("stale")
                    ),
                    disabled=bool(slot.get("disabled")),
                    reset_elapsed=bool(slot.get("reset_elapsed")),
                    estimated_after_reset=bool(slot.get("estimated_after_reset")),
                    last_reset_at=last_reset_at,
                    explicit_exhausted=bool(slot.get("explicit_exhausted")) or used_pct == 100.0,
                    unreported=unreported,
                )
                data.windows_by_period[period].append(window)
                limit_windows[period].append(window)

    return by_key


def _reconcile_codex_period_windows(
    db_list: list[WindowObservation],
    relay_list: list[WindowObservation],
    *,
    now: datetime,
) -> list[WindowObservation]:
    """Reconcile DB and relay windows for the same Codex account and same period.

    - Within-source duplicates or equal-timestamp disagreements are preserved so
      evaluation fails closed on conflict/exhaustion.
    - A strictly newer, verified, valid observation from the same account and
      period supersedes an older one (including clearing prior exhaustion only
      when verified newer data proves recovery).
    - Invalid/future/missing-timestamp observations never supersede valid data
      and are placed first so evaluation blocks conservatively.
    """
    if not db_list:
        return list(relay_list)
    if not relay_list:
        return list(db_list)
    if len(db_list) > 1 or len(relay_list) > 1:
        return [*db_list, *relay_list]

    db_win = db_list[0]
    relay_win = relay_list[0]
    t_db = db_win.collected_at
    t_relay = relay_win.collected_at
    if relay_win.unreported:
        # A null relay slot cannot supersede a measured quota still in effect.
        if (
            t_db is not None
            and t_relay is not None
            and db_win.reset_at is not None
            and t_db < db_win.reset_at < t_relay
        ):
            return [relay_win]
        return [db_win]
    db_valid = _is_valid_subscription_window(db_win, now=now)
    relay_valid = _is_valid_subscription_window(relay_win, now=now)

    if t_db is not None and t_relay is not None:
        if t_relay > t_db and relay_valid:
            return [relay_win]
        if t_db > t_relay and db_valid:
            return [db_win]
        if (
            t_db == t_relay
            and db_valid
            and relay_valid
            and db_win.used_percent == relay_win.used_percent
            and db_win.explicit_exhausted == relay_win.explicit_exhausted
            and db_win.reset_at == relay_win.reset_at
        ):
            return [relay_win if relay_win.reset_at is not None else db_win]

    if not relay_valid:
        return [relay_win, db_win]
    return [db_win, relay_win]


def adapt_codex_observations(
    db_rows: list[dict[str, Any]],
    *,
    bindings: dict[str, dict[str, Any]] | None = None,
    relay_usage: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> list[AccountObservation]:
    """Adapt Codex subscription accounts & snapshots reusing llm_keys state logic.

    - Classifies SQL ``window_minutes`` strictly (300 -> ``five-hour``, 10080 ->
      ``weekly``); unknown/NULL/missing periods are never guessed as ``weekly``.
    - Uses ``snapshot_at`` as the original DB observation timestamp (never DB
      ``collected_at`` poll time).
    - Optionally supplements per-account ``five-hour``/``weekly`` windows from
      authenticated relay ``GET /codex-usage`` matched by exact ``key_name`` and
      verified Codex ``limit_id`` only.
    - Groups observations strictly within the same account; duplicate/conflicting
      or exhausted observations fail closed conservatively.
    """
    eff_now = now or _utc_now()
    _account_state, _, _binding_account_mismatch = _llm_keys_helpers()
    relay_by_key = _extract_codex_relay_observations(relay_usage)

    grouped_rows: list[tuple[str, list[dict[str, Any]]]] = []
    by_key_index: dict[str, int] = {}
    for row in db_rows:
        raw_key = row.get("key_name")
        key_name = raw_key.strip() if isinstance(raw_key, str) else ""
        if not key_name:
            grouped_rows.append(("", [row]))
            continue
        idx = by_key_index.get(key_name)
        if idx is None:
            by_key_index[key_name] = len(grouped_rows)
            grouped_rows.append((key_name, [row]))
        else:
            grouped_rows[idx][1].append(row)

    grouped_rows.sort(
        key=lambda item: (
            min(int(r.get("priority") or 999) for r in item[1]),
            item[0],
        )
    )

    results: list[AccountObservation] = []
    for key_name, acct_rows in grouped_rows:
        account_ref = f"codex:{key_name}" if key_name else ""
        binding = bindings.get(key_name) if (bindings is not None and key_name) else None

        is_active = all(bool(r.get("is_active", True)) for r in acct_rows)
        manual_disabled = any(bool(r.get("manual_disabled")) for r in acct_rows)
        priority = min(int(r.get("priority") or 999) for r in acct_rows)
        rate_limits = [dt for dt in (_parse_dt(r.get("rate_limited_until")) for r in acct_rows) if dt is not None]
        rate_limited_until = max(rate_limits) if rate_limits else None

        binding_mismatch = bool(binding and binding.get("binding_mismatch")) or any(
            _binding_account_mismatch(r.get("label"), binding) for r in acct_rows
        )
        effective_binding = (
            {**binding, "needs_login": True, "reason": "account_mismatch"}
            if (binding_mismatch and binding is not None)
            else binding
        )

        row_for_state = {
            "manual_disabled": manual_disabled,
            "is_active": is_active,
            "rate_limited_until": rate_limited_until,
        }
        state = _account_state(row_for_state, effective_binding, eff_now)

        auth_error: str | None = None
        if bindings is None:
            auth_error = "bindings_unavailable"
        elif not isinstance(effective_binding, dict) or effective_binding.get("bound") is not True:
            auth_error = "account_unbound"
        elif effective_binding.get("needs_login") is not False:
            auth_error = "binding_login_unknown"
        elif not any(effective_binding.get(field) == key_name for field in ("key_name", "account")) or any(
            effective_binding.get(field) is not None and effective_binding.get(field) != key_name
            for field in ("key_name", "account")
        ):
            auth_error = "binding_account_unverified"

        db_windows_by_period: dict[str, list[WindowObservation]] = {"weekly": [], "five-hour": []}
        unknown_exhausted_ts: list[datetime | None] = []
        row_explicit_exhausted = False
        invalid_db_window = False
        fallback_snapshot_times: list[datetime] = []

        for row in acct_rows:
            snapshot_at = _parse_dt(row.get("snapshot_at"))
            if snapshot_at is not None:
                fallback_snapshot_times.append(snapshot_at)
            if row.get("explicit_exhausted"):
                row_explicit_exhausted = True

            if isinstance(row.get("windows"), list):
                for win in row["windows"]:
                    if not isinstance(win, dict):
                        continue
                    raw_period = win.get("period")
                    period: Literal["weekly", "five-hour"] | None = (
                        raw_period
                        if raw_period in {"weekly", "five-hour"}
                        else _codex_window_period(win.get("window_minutes"))
                    )
                    used_pct = _valid_percent(win.get("used_percent"))
                    ts = _parse_dt(win.get("collected_at") or win.get("snapshot_at")) or snapshot_at
                    if period is None:
                        if used_pct is not None and used_pct >= 100.0:
                            unknown_exhausted_ts.append(ts)
                        continue
                    if used_pct is None:
                        invalid_db_window = True
                        continue
                    db_windows_by_period[period].append(
                        WindowObservation(
                            period=period,
                            used_percent=used_pct,
                            reset_at=_parse_dt(win.get("resets_at") or win.get("reset_at")),
                            collected_at=ts,
                            stale=bool(win.get("stale")),
                            reset_elapsed=bool(win.get("reset_elapsed")),
                            estimated_after_reset=bool(win.get("estimated_after_reset")),
                            last_reset_at=_parse_dt(win.get("last_reset_at")),
                            explicit_exhausted=bool(win.get("explicit_exhausted")) or (used_pct >= 100.0),
                        )
                    )
            else:
                primary_used = _valid_percent(row.get("used_percent"))
                if primary_used is not None:
                    primary_period = _codex_window_period(row.get("window_minutes"))
                    if primary_period is not None:
                        db_windows_by_period[primary_period].append(
                            WindowObservation(
                                period=primary_period,
                                used_percent=primary_used,
                                reset_at=_parse_dt(row.get("resets_at")),
                                collected_at=snapshot_at,
                                explicit_exhausted=primary_used >= 100.0,
                            )
                        )
                    elif primary_used >= 100.0:
                        unknown_exhausted_ts.append(snapshot_at)

                five_h_used = _valid_percent(row.get("five_hour_used_percent"))
                if five_h_used is not None:
                    five_h_ts = _parse_dt(row.get("five_hour_snapshot_at")) or snapshot_at
                    db_windows_by_period["five-hour"].append(
                        WindowObservation(
                            period="five-hour",
                            used_percent=five_h_used,
                            reset_at=_parse_dt(row.get("five_hour_resets_at")),
                            collected_at=five_h_ts,
                            explicit_exhausted=five_h_used >= 100.0,
                        )
                    )

        relay_data = relay_by_key.get(key_name) if (key_name and not binding_mismatch) else None
        conflict_error = relay_data.conflict_error if relay_data is not None else None
        if invalid_db_window:
            conflict_error = conflict_error or "invalid_codex_window"
        if relay_data is not None and any(
            not all(periods[period] for period in REQUIRED_WINDOW_PERIODS)
            for periods in relay_data.windows_by_limit.values()
        ):
            conflict_error = conflict_error or "incomplete_codex_limit"
        if relay_data is not None and relay_data.unknown_exhausted_ts:
            unknown_exhausted_ts.extend(relay_data.unknown_exhausted_ts)

        reconciled_by_period: dict[str, list[WindowObservation]] = {}
        windows: list[WindowObservation] = []
        observed_times: list[datetime] = []
        relay_contributed = False

        for period in REQUIRED_WINDOW_PERIODS:
            relay_list = relay_data.windows_by_period[period] if relay_data is not None else []
            if relay_list:
                relay_contributed = True
            merged = _reconcile_codex_period_windows(
                db_windows_by_period[period],
                relay_list,
                now=eff_now,
            )
            reconciled_by_period[period] = merged
            for win in merged:
                windows.append(win)
                if win.collected_at is not None:
                    observed_times.append(win.collected_at)

        # Conservative exhaustion preservation: unknown-period exhaustion stays active
        # unless BOTH required periods have verified strictly newer observations.
        unresolved_unknown_exhaustion = False
        if unknown_exhausted_ts:
            if any(ts is None for ts in unknown_exhausted_ts):
                unresolved_unknown_exhaustion = True
            else:
                latest_unknown_ts = max(ts for ts in unknown_exhausted_ts if ts is not None)
                both_newer_and_valid = all(
                    len(reconciled_by_period[p]) == 1
                    and _is_valid_subscription_window(reconciled_by_period[p][0], now=eff_now)
                    and reconciled_by_period[p][0].collected_at is not None
                    and reconciled_by_period[p][0].collected_at > latest_unknown_ts
                    for p in REQUIRED_WINDOW_PERIODS
                )
                unresolved_unknown_exhaustion = not both_newer_and_valid

        explicit_exhausted = row_explicit_exhausted or unresolved_unknown_exhaustion
        source = (
            "codex_usage_snapshots+relay_codex_usage"
            if relay_contributed
            else "codex_usage_snapshots"
        )
        obs_at = (
            None
            if any(w.collected_at is None for w in windows)
            else (
                min(observed_times)
                if observed_times
                else (min(fallback_snapshot_times) if fallback_snapshot_times else None)
            )
        )

        results.append(
            AccountObservation(
                provider="codex",
                account_ref=account_ref,
                priority=priority,
                state=state,
                is_active=is_active,
                manual_disabled=manual_disabled,
                needs_login=bool(effective_binding and effective_binding.get("needs_login")),
                binding_mismatch=binding_mismatch,
                rate_limited_until=rate_limited_until,
                explicit_exhausted=explicit_exhausted,
                auth_error=auth_error,
                conflict_error=conflict_error,
                groups={"codex": windows} if windows else {},
                observed_at=obs_at,
                source=source,
            )
        )
    return results


# ── Observation provider protocol & real read path ────────────────────────────


class ObservationProvider(Protocol):
    async def fetch(self, provider: str, *, now: datetime) -> list[AccountObservation]:
        """Fetch current account-attributed observations for ``provider``."""
        ...


class DefaultObservationProvider:
    """Real read path reusing existing DB tables, oauth_usage_tracker, and relay metadata.

    Never makes LLM calls. Called only on cache miss or refresh-on-invalid.
    """

    def __init__(
        self,
        *,
        codex_usage_timeout_seconds: float = DEFAULT_CODEX_USAGE_TIMEOUT_SECONDS,
    ) -> None:
        self._codex_usage_timeout = float(codex_usage_timeout_seconds)

    async def fetch(self, provider: str, *, now: datetime) -> list[AccountObservation]:
        if provider == "antigravity":
            return await self._fetch_antigravity(now=now)
        if provider == "anthropic":
            return await self._fetch_anthropic(now=now)
        if provider == "codex":
            return await self._fetch_codex(now=now)
        return []

    async def _fetch_bindings(self) -> dict[str, dict[str, Any]] | None:
        from app.api.llm_keys import ANTIGRAVITY_BINDING_KEY, _relay_call

        try:
            payload = await _relay_call("GET", "/account-bindings")
            bindings: dict[str, dict[str, Any]] = {}
            for b in payload.get("bindings", []):
                target = str(b.get("target", ""))
                kind, _, name = target.partition(":")
                if kind == "codex":
                    key = name
                elif kind == "antigravity":
                    key = ANTIGRAVITY_BINDING_KEY
                else:
                    key = f"slot{name}"
                if kind in {"codex", "antigravity"} and key in bindings:
                    bindings[key] = {"bound": False, "reason": "duplicate_binding"}
                else:
                    bindings[key] = b
            return bindings
        except Exception as exc:  # noqa: BLE001 — fail closed when relay bindings fail
            logger.warning("subscription_quota.bindings_unavailable: %s", exc)
            return None

    async def _fetch_codex_usage(self) -> dict[str, Any] | None:
        from app.api.llm_keys import _relay_call

        try:
            payload = await asyncio.wait_for(
                _relay_call("GET", "/codex-usage"),
                timeout=self._codex_usage_timeout,
            )
        except TimeoutError:
            logger.warning(
                "subscription_quota.codex_usage_timeout timeout=%.2fs",
                self._codex_usage_timeout,
            )
            return None
        except Exception as exc:  # noqa: BLE001 — fail closed when relay codex-usage fails
            logger.warning("subscription_quota.codex_usage_unavailable: %s", exc)
            return None
        if not isinstance(payload, dict):
            return None
        return payload

    async def _fetch_antigravity(self, *, now: datetime) -> list[AccountObservation]:
        from app.api.llm_keys import (
            ANTIGRAVITY_BINDING_KEY,
            _agy_usage_binding,
        )
        from app.core.db_pool import get_pool

        bindings = await self._fetch_bindings()
        quota_binding = await _agy_usage_binding()
        live = (bindings or {}).get(ANTIGRAVITY_BINDING_KEY)
        if (not live or live.get("target") != ANTIGRAVITY_BINDING_KEY
                or live.get("bound") is not True or live.get("needs_login") is not False
                or not quota_binding or quota_binding.get("account_verified") is not True
                or not live.get("account")
                or live["account"].casefold() != str(quota_binding.get("account") or "").casefold()):
            return []
        binding = quota_binding

        is_active = True
        manual_disabled = False
        priority = 1
        try:
            pool = get_pool()
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT key_name, priority, is_active, manual_disabled
                    FROM llm_api_keys
                    WHERE provider = 'antigravity'
                    ORDER BY priority, id
                    LIMIT 1
                    """
                )
            if row:
                is_active = bool(row["is_active"])
                manual_disabled = bool(row["manual_disabled"])
                priority = int(row["priority"] or 1)
        except Exception as exc:  # noqa: BLE001 — DB metadata optional for host AGY account
            logger.warning("subscription_quota.agy_db_row_unavailable: %s", exc)

        return [
            adapt_antigravity_observation(
                binding,
                relay_available=bindings is not None,
                now=now,
                account_ref=ANTIGRAVITY_BINDING_KEY,
                is_active=is_active,
                manual_disabled=manual_disabled,
                priority=priority,
            )
        ]

    async def _fetch_anthropic(self, *, now: datetime) -> list[AccountObservation]:
        from app.core.auth_provider import get_oauth_key_records_async
        from app.core.db_pool import get_pool
        from app.services.account_primary import relay_slot_subscriptions
        from app.services.oauth_usage_tracker import get_slot_usage_all

        pool = get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, provider, key_name, label, priority,
                       is_active, rate_limited_until, manual_disabled
                FROM llm_api_keys
                WHERE provider = 'anthropic'
                ORDER BY priority, id
                """
            )
        db_rows = [dict(r) for r in rows]
        bindings = await self._fetch_bindings()
        try:
            slot_usage_rows = await get_slot_usage_all()
        except Exception as exc:  # noqa: BLE001 — fail closed via empty usage rows
            logger.warning("subscription_quota.anthropic_slot_usage_unavailable: %s", exc)
            slot_usage_rows = []
        try:
            oauth_records = await get_oauth_key_records_async(include_rate_limited=True)
        except Exception as exc:  # noqa: BLE001 — fallback to static KEY_NAME_TO_SLOT
            logger.warning("subscription_quota.anthropic_oauth_records_unavailable: %s", exc)
            oauth_records = []
        try:
            slot_subscriptions = await relay_slot_subscriptions()
        except Exception as exc:  # noqa: BLE001 — keep subscription_hold default False
            logger.warning("subscription_quota.anthropic_slot_subscriptions_unavailable: %s", exc)
            slot_subscriptions = {}

        observations = adapt_anthropic_observations(
            db_rows,
            slot_usage_rows,
            bindings=bindings,
            oauth_records=oauth_records,
            slot_subscriptions=slot_subscriptions,
            now=now,
        )
        # get_slot_usage_all returns only the newest row per slot. On a cold
        # start an earlier, still active five-hour measurement can be hidden.
        samples = {
            obs.account_ref.removeprefix("anthropic:slot"): obs.observed_at
            for obs in observations
            if obs.observed_at is not None
            and 0 <= (now - obs.observed_at).total_seconds() <= DEFAULT_MAX_AGE_SECONDS
            and any(win.unreported and not win.stale for win in obs.groups.get("claude", []))
        }
        if not samples:
            return observations
        prior_rows = await pool.fetch(
            """
            SELECT DISTINCT ON (account_slot) account_slot, fetched_at,
                   five_hour_utilization, five_hour_resets_at
            FROM claude_max_usage_snapshot
            WHERE account_slot = ANY($1::text[])
              AND five_hour_utilization IS NOT NULL AND five_hour_resets_at >= $2
            ORDER BY account_slot, fetched_at DESC
            """,
            list(samples), min(samples.values()),
        )
        previous = {
            f"anthropic:slot{row['account_slot']}": WindowObservation(
                period="five-hour",
                used_percent=_valid_percent(row["five_hour_utilization"]),
                collected_at=_parse_dt(row["fetched_at"]),
                reset_at=_parse_dt(row["five_hour_resets_at"]),
            )
            for row in prior_rows
        }
        return [replace(obs, previous_short=previous.get(obs.account_ref)) for obs in observations]

    async def _fetch_codex(self, *, now: datetime) -> list[AccountObservation]:
        from app.core.db_pool import get_pool

        pool = get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT k.id, k.provider, k.key_name, k.label, k.priority,
                       k.is_active, k.rate_limited_until, k.manual_disabled,
                       s.used_percent, s.window_minutes, s.resets_at, s.snapshot_at, s.collected_at
                FROM llm_api_keys k
                LEFT JOIN codex_usage_snapshots s ON s.key_name = k.key_name
                WHERE k.provider = 'codex'
                ORDER BY k.priority, k.id
                """
            )
        db_rows = [dict(r) for r in rows]
        bindings = await self._fetch_bindings()
        relay_usage = (
            await self._fetch_codex_usage()
            if (db_rows and bindings is not None)
            else None
        )
        return adapt_codex_observations(
            db_rows,
            bindings=bindings,
            relay_usage=relay_usage,
            now=now,
        )


# ── Shared reservation store protocol & implementations ───────────────────────


class ReservationStoreError(RuntimeError):
    """Raised when the shared reservation store cannot complete an operation."""


@dataclass(frozen=True)
class StoreReserveResult:
    allowed: bool
    reason: str
    used_pct: float
    reservation_id: str | None = None
    reused: bool = False
    account_ref: str | None = None


@dataclass(frozen=True)
class ReserveRequest:
    provider: str
    account_ref: str
    group: str
    request_id: str
    priority: str
    base_used_pct: float
    threshold: float
    observed_at: float
    unknown_estimate: bool
    max_unknown: int
    now: float
    weight_pct: float = DEFAULT_UNKNOWN_RESERVATION_WEIGHT_PCT
    reservation_ttl: float = DEFAULT_RESERVATION_TTL_SECONDS
    dedup_ttl: float = DEFAULT_REQUEST_DEDUP_TTL_SECONDS


class ReservationStore(Protocol):
    async def peek(self, req: ReserveRequest) -> StoreReserveResult:
        """Read-only check for ``dry_run=True``; MUST NOT write to the store."""
        ...

    async def try_reserve(self, req: ReserveRequest) -> StoreReserveResult:
        """Atomically validate, reconcile, deduplicate, and reserve capacity."""
        ...

    async def finish(
        self,
        *,
        reservation_id: str,
        outcome: str,
        unsettled_ttl: float,
        dedup_ttl: float,
        now: float,
    ) -> str:
        """Settle or transition a reservation (``cancelled`` releases immediately;
        ``consumed``/``uncertain`` remain pending until a newer observation)."""
        ...


def _bucket_key(provider: str, account_ref: str, group: str) -> str:
    return f"aads:subquota:bucket:{provider}:{account_ref}:{group}"


def _req_key(request_id: str) -> str:
    return f"aads:subquota:req:{request_id}"


def _res_key(reservation_id: str) -> str:
    return f"aads:subquota:res:{reservation_id}"


def _settlement_anchor_ts(rec: dict[str, Any]) -> float:
    created_at = float(rec.get("created_at") or 0.0)
    finished_at = rec.get("finished_at")
    if finished_at is not None:
        return max(float(finished_at), created_at)
    return created_at


def _is_record_active_or_unsettled(rec: dict[str, Any], *, observed_at: float, now: float) -> bool:
    state = rec.get("state")
    if state == "active":
        return now < float(rec.get("expires_at") or 0.0)
    if state in {"consumed", "uncertain"}:
        # Settle once a newer original observation arrives strictly after finish/settlement,
        # or on safety TTL expiry.
        if observed_at > _settlement_anchor_ts(rec):
            return False
        return now < float(rec.get("settle_expires_at") or 0.0)
    return False


def _evaluate_peek_result(
    req: ReserveRequest,
    records: Iterable[dict[str, Any]],
    *,
    dedup_reused: bool,
) -> StoreReserveResult:
    pending_pct = 0.0
    pending_unknown = 0
    for rec in records:
        if _is_record_active_or_unsettled(rec, observed_at=req.observed_at, now=req.now):
            pending_pct += float(rec.get("weight_pct") or 0.0)
            if rec.get("unknown_estimate"):
                pending_unknown += 1

    effective_used = req.base_used_pct + pending_pct
    if dedup_reused:
        return StoreReserveResult(
            allowed=True,
            reason="duplicate_request_reused",
            used_pct=effective_used,
            reservation_id=None,
            reused=True,
            account_ref=req.account_ref,
        )
    if effective_used >= req.threshold:
        return StoreReserveResult(allowed=False, reason="threshold_exceeded", used_pct=effective_used)
    if req.unknown_estimate and pending_unknown >= req.max_unknown:
        return StoreReserveResult(allowed=False, reason="unknown_concurrency_limit", used_pct=effective_used)
    return StoreReserveResult(allowed=True, reason="dry_run_ok", used_pct=effective_used, reservation_id=None)


class InMemoryReservationStore:
    """Isolated async-safe in-memory reservation store for unit testing.

    Mirrors the exact atomic semantics of ``RedisReservationStore`` and exposes
    ``write_count`` so tests can assert ``dry_run=True`` performs zero writes.
    """

    def __init__(self, *, fail_on: set[str] | None = None) -> None:
        self._lock = asyncio.Lock()
        self._buckets: dict[str, dict[str, dict[str, Any]]] = {}
        self._requests: dict[str, dict[str, Any]] = {}
        self._res_index: dict[str, str] = {}
        self.fail_on: set[str] = set(fail_on or ())
        self.write_count: int = 0

    def _maybe_fail(self, op: str) -> None:
        if op in self.fail_on or "all" in self.fail_on:
            raise ReservationStoreError(f"injected_store_error:{op}")

    def _check_request_dedup_readonly(
        self,
        *,
        request_id: str,
        provider: str,
        account_ref: str,
        target_bkey: str,
        group: str,
        priority: str,
        now: float,
    ) -> tuple[str | None, dict[str, Any] | None]:
        req = self._requests.get(request_id)
        if not req:
            return None, None
        if now >= float(req.get("expires_at") or 0.0):
            return None, None
        state = req.get("state")
        if (
            req.get("provider") != provider
            or req.get("group") != group
            or req.get("priority") != priority
        ):
            return "request_id_conflict", req
        if state == "active":
            bkey = str(req.get("bucket_key") or "")
            rid = str(req.get("reservation_id") or "")
            rec = self._buckets.get(bkey, {}).get(rid) if (bkey and rid) else None
            if rec and rec.get("state") == "active" and now < float(rec.get("expires_at") or 0.0):
                existing_acct = str(req.get("account_ref") or rec.get("account_ref") or "")
                if bkey == target_bkey and existing_acct == account_ref:
                    return "duplicate_request_reused", req
                return "duplicate_request_other_account", req
            return None, None
        return "duplicate_request_already_finished", req

    def _reject_or_dedup(
        self, req: ReserveRequest, target_bkey: str
    ) -> tuple[StoreReserveResult | None, str | None, dict[str, Any] | None]:
        dedup_status, existing = self._check_request_dedup_readonly(
            request_id=req.request_id,
            provider=req.provider,
            account_ref=req.account_ref,
            target_bkey=target_bkey,
            group=req.group,
            priority=req.priority,
            now=req.now,
        )
        if dedup_status in {"request_id_conflict", "duplicate_request_already_finished"}:
            return StoreReserveResult(allowed=False, reason=dedup_status, used_pct=req.base_used_pct), dedup_status, existing
        if dedup_status == "duplicate_request_other_account" and existing is not None:
            existing_acct = str(existing.get("account_ref") or "") or None
            return (
                StoreReserveResult(
                    allowed=False,
                    reason="duplicate_request_other_account",
                    used_pct=req.base_used_pct,
                    account_ref=existing_acct,
                ),
                dedup_status,
                existing,
            )
        return None, dedup_status, existing

    async def peek(self, req: ReserveRequest) -> StoreReserveResult:
        self._maybe_fail("peek")
        async with self._lock:
            bkey = _bucket_key(req.provider, req.account_ref, req.group)
            early, dedup_status, existing = self._reject_or_dedup(req, bkey)
            if early is not None:
                return early

            return _evaluate_peek_result(
                req,
                self._buckets.get(bkey, {}).values(),
                dedup_reused=(dedup_status == "duplicate_request_reused" and existing is not None),
            )

    async def try_reserve(self, req: ReserveRequest) -> StoreReserveResult:
        self._maybe_fail("try_reserve")
        async with self._lock:
            bkey = _bucket_key(req.provider, req.account_ref, req.group)
            early, dedup_status, existing = self._reject_or_dedup(req, bkey)
            if early is not None:
                return early

            bucket = self._buckets.setdefault(bkey, {})

            # Reconcile expired active leases & settled consumed/uncertain entries.
            stale_ids = [
                rid
                for rid, rec in bucket.items()
                if not _is_record_active_or_unsettled(rec, observed_at=req.observed_at, now=req.now)
            ]
            for rid in stale_ids:
                bucket.pop(rid, None)
                self._res_index.pop(rid, None)
                self.write_count += 1

            pending_pct = 0.0
            pending_unknown = 0
            for rec in bucket.values():
                pending_pct += float(rec.get("weight_pct") or 0.0)
                if rec.get("unknown_estimate"):
                    pending_unknown += 1

            effective_used = req.base_used_pct + pending_pct
            if dedup_status == "duplicate_request_reused" and existing is not None:
                return StoreReserveResult(
                    allowed=True,
                    reason="duplicate_request_reused",
                    used_pct=effective_used,
                    reservation_id=str(existing["reservation_id"]),
                    reused=True,
                    account_ref=req.account_ref,
                )

            if effective_used >= req.threshold:
                return StoreReserveResult(allowed=False, reason="threshold_exceeded", used_pct=effective_used)
            if req.unknown_estimate and pending_unknown >= req.max_unknown:
                return StoreReserveResult(allowed=False, reason="unknown_concurrency_limit", used_pct=effective_used)

            reservation_id = f"subres-{uuid.uuid4().hex[:16]}"
            bucket[reservation_id] = {
                "reservation_id": reservation_id,
                "request_id": req.request_id,
                "provider": req.provider,
                "account_ref": req.account_ref,
                "group": req.group,
                "priority": req.priority,
                "weight_pct": float(req.weight_pct),
                "unknown_estimate": bool(req.unknown_estimate),
                "state": "active",
                "created_at": req.now,
                "expires_at": req.now + req.reservation_ttl,
                "finished_at": None,
                "settle_expires_at": None,
            }
            self._requests[req.request_id] = {
                "reservation_id": reservation_id,
                "bucket_key": bkey,
                "provider": req.provider,
                "account_ref": req.account_ref,
                "group": req.group,
                "priority": req.priority,
                "state": "active",
                "expires_at": req.now + max(req.reservation_ttl, req.dedup_ttl),
            }
            self._res_index[reservation_id] = bkey
            self.write_count += 1
            return StoreReserveResult(
                allowed=True,
                reason="reserved",
                used_pct=effective_used,
                reservation_id=reservation_id,
                reused=False,
            )

    async def finish(
        self,
        *,
        reservation_id: str,
        outcome: str,
        unsettled_ttl: float,
        dedup_ttl: float,
        now: float,
    ) -> str:
        self._maybe_fail("finish")
        async with self._lock:
            bkey = self._res_index.get(reservation_id)
            if not bkey:
                return "not_found"
            bucket = self._buckets.get(bkey)
            if not bucket or reservation_id not in bucket:
                self._res_index.pop(reservation_id, None)
                return "not_found"
            rec = bucket[reservation_id]
            req_id = rec.get("request_id")
            if req_id and req_id in self._requests:
                self._requests[req_id]["state"] = outcome
                self._requests[req_id]["expires_at"] = now + max(unsettled_ttl, dedup_ttl)

            self.write_count += 1
            if outcome == "cancelled":
                bucket.pop(reservation_id, None)
                self._res_index.pop(reservation_id, None)
                return "cancelled"

            # consumed / uncertain: keep pending until newer observation arrives or TTL expires.
            rec["state"] = outcome
            rec["finished_at"] = now
            rec["settle_expires_at"] = now + unsettled_ttl
            return outcome


# Atomic Lua scripts for multi-process Redis coordination
_LUA_TRY_RESERVE = """
local bucket_key = KEYS[1]
local req_key = KEYS[2]
local res_key = KEYS[3]

local reservation_id = ARGV[1]
local request_id = ARGV[2]
local provider = ARGV[3]
local account_ref = ARGV[4]
local grp = ARGV[5]
local priority = ARGV[6]
local base_used_pct = tonumber(ARGV[7])
local threshold = tonumber(ARGV[8])
local observed_at = tonumber(ARGV[9])
local weight_pct = tonumber(ARGV[10])
local unknown_est = ARGV[11] == "1"
local max_unknown = tonumber(ARGV[12])
local reservation_ttl = tonumber(ARGV[13])
local dedup_ttl = tonumber(ARGV[14])
local now = tonumber(ARGV[15])

local existing_req_raw = redis.call("GET", req_key)
local dedup_reused_id = nil
if existing_req_raw then
    local existing_req = cjson.decode(existing_req_raw)
    if existing_req.provider ~= provider or existing_req.group ~= grp or existing_req.priority ~= priority then
        return cjson.encode({ok = 0, reason = "request_id_conflict", used_pct = base_used_pct})
    end
    if existing_req.state == "active" then
        local existing_bkey = existing_req.bucket_key or ""
        local existing_rid = existing_req.reservation_id
        local existing_res_raw = nil
        if existing_bkey ~= "" and existing_rid then
            existing_res_raw = redis.call("HGET", existing_bkey, existing_rid)
        end
        if existing_res_raw then
            local existing_res = cjson.decode(existing_res_raw)
            if existing_res.state == "active" and now < (tonumber(existing_res.expires_at) or 0) then
                local existing_acct = existing_req.account_ref or existing_res.account_ref or ""
                if existing_bkey == bucket_key and existing_acct == account_ref then
                    dedup_reused_id = existing_rid
                else
                    return cjson.encode({
                        ok = 0,
                        reason = "duplicate_request_other_account",
                        used_pct = base_used_pct,
                        account_ref = existing_acct,
                    })
                end
            end
        end
    else
        return cjson.encode({ok = 0, reason = "duplicate_request_already_finished", used_pct = base_used_pct})
    end
end

local entries = redis.call("HGETALL", bucket_key)
local pending_pct = 0.0
local pending_unknown = 0
for i = 1, #entries, 2 do
    local rid = entries[i]
    local rec = cjson.decode(entries[i + 1])
    local keep = false
    if rec.state == "active" then
        keep = now < (tonumber(rec.expires_at) or 0)
    elseif rec.state == "consumed" or rec.state == "uncertain" then
        local created_at = tonumber(rec.created_at) or 0
        local finished_at = tonumber(rec.finished_at)
        local settle_anchor = created_at
        if finished_at ~= nil and finished_at > settle_anchor then
            settle_anchor = finished_at
        end
        if observed_at > settle_anchor then
            keep = false
        else
            keep = now < (tonumber(rec.settle_expires_at) or 0)
        end
    end
    if keep then
        pending_pct = pending_pct + (tonumber(rec.weight_pct) or 0.0)
        if rec.unknown_estimate then
            pending_unknown = pending_unknown + 1
        end
    else
        redis.call("HDEL", bucket_key, rid)
        redis.call("DEL", "aads:subquota:res:" .. rid)
    end
end

local effective_used = base_used_pct + pending_pct
if dedup_reused_id ~= nil then
    return cjson.encode({ok = 1, reused = 1, reason = "duplicate_request_reused", used_pct = effective_used, reservation_id = dedup_reused_id, account_ref = account_ref})
end
if effective_used >= threshold then
    return cjson.encode({ok = 0, reason = "threshold_exceeded", used_pct = effective_used})
end
if unknown_est and pending_unknown >= max_unknown then
    return cjson.encode({ok = 0, reason = "unknown_concurrency_limit", used_pct = effective_used})
end

local rec_payload = cjson.encode({
    reservation_id = reservation_id,
    request_id = request_id,
    provider = provider,
    account_ref = account_ref,
    group = grp,
    priority = priority,
    weight_pct = weight_pct,
    unknown_estimate = unknown_est,
    state = "active",
    created_at = now,
    expires_at = now + reservation_ttl,
})
local req_payload = cjson.encode({
    reservation_id = reservation_id,
    bucket_key = bucket_key,
    provider = provider,
    account_ref = account_ref,
    group = grp,
    priority = priority,
    state = "active",
})
local ttl_int = math.max(math.ceil(reservation_ttl), math.ceil(dedup_ttl), 60)
redis.call("HSET", bucket_key, reservation_id, rec_payload)
redis.call("EXPIRE", bucket_key, ttl_int + 300)
redis.call("SET", req_key, req_payload, "EX", ttl_int)
redis.call("SET", res_key, bucket_key, "EX", ttl_int + 300)
return cjson.encode({ok = 1, reused = 0, reason = "reserved", used_pct = effective_used, reservation_id = reservation_id, account_ref = account_ref})
"""

_LUA_FINISH = """
local res_key = KEYS[1]
local reservation_id = ARGV[1]
local outcome = ARGV[2]
local unsettled_ttl = tonumber(ARGV[3])
local dedup_ttl = tonumber(ARGV[4])
local now = tonumber(ARGV[5])

local bucket_key = redis.call("GET", res_key)
if not bucket_key then
    return "not_found"
end
local raw = redis.call("HGET", bucket_key, reservation_id)
if not raw then
    redis.call("DEL", res_key)
    return "not_found"
end
local rec = cjson.decode(raw)
local req_key = "aads:subquota:req:" .. tostring(rec.request_id or "")
local req_raw = redis.call("GET", req_key)
local ttl_int = math.max(math.ceil(unsettled_ttl), math.ceil(dedup_ttl), 60)
if req_raw then
    local req = cjson.decode(req_raw)
    req.state = outcome
    redis.call("SET", req_key, cjson.encode(req), "EX", ttl_int)
end
if outcome == "cancelled" then
    redis.call("HDEL", bucket_key, reservation_id)
    redis.call("DEL", res_key)
    return "cancelled"
end
rec.state = outcome
rec.finished_at = now
rec.settle_expires_at = now + unsettled_ttl
redis.call("HSET", bucket_key, reservation_id, cjson.encode(rec))
redis.call("EXPIRE", bucket_key, ttl_int + 300)
redis.call("EXPIRE", res_key, ttl_int + 300)
return outcome
"""


class RedisReservationStore:
    """Shared cross-process Redis reservation store using atomic Lua scripts."""

    def __init__(self, redis_getter: Callable[[], Awaitable[Any]] | None = None) -> None:
        self._redis_getter = redis_getter

    async def _client(self) -> Any:
        try:
            if self._redis_getter is not None:
                client = await self._redis_getter()
            else:
                from app.services.redis_stream import _get_redis

                client = await _get_redis()
            if client is None:
                raise ReservationStoreError("redis_client_none")
            return client
        except ReservationStoreError:
            raise
        except Exception as exc:
            raise ReservationStoreError(f"redis_connect_failed:{type(exc).__name__}") from exc

    async def peek(self, req: ReserveRequest) -> StoreReserveResult:
        """Pure read-only Redis check (GET + HGET + HGETALL only; zero writes)."""
        try:
            client = await self._client()
            bkey = _bucket_key(req.provider, req.account_ref, req.group)
            rkey = _req_key(req.request_id)
            req_raw = await client.get(rkey)
            dedup_reused = False
            if req_raw:
                existing = json.loads(req_raw)
                if (
                    existing.get("provider") != req.provider
                    or existing.get("group") != req.group
                    or existing.get("priority") != req.priority
                ):
                    return StoreReserveResult(allowed=False, reason="request_id_conflict", used_pct=req.base_used_pct)
                if existing.get("state") != "active":
                    return StoreReserveResult(
                        allowed=False, reason="duplicate_request_already_finished", used_pct=req.base_used_pct
                    )
                existing_bkey = str(existing.get("bucket_key") or "")
                existing_rid = str(existing.get("reservation_id") or "")
                existing_res_raw = (
                    await client.hget(existing_bkey, existing_rid)
                    if existing_bkey and existing_rid
                    else None
                )
                if existing_res_raw:
                    existing_res = json.loads(existing_res_raw)
                    if existing_res.get("state") == "active" and req.now < float(existing_res.get("expires_at") or 0.0):
                        existing_acct = str(existing.get("account_ref") or existing_res.get("account_ref") or "")
                        if existing_bkey == bkey and existing_acct == req.account_ref:
                            dedup_reused = True
                        else:
                            return StoreReserveResult(
                                allowed=False,
                                reason="duplicate_request_other_account",
                                used_pct=req.base_used_pct,
                                account_ref=existing_acct or None,
                            )

            raw_entries = await client.hgetall(bkey) or {}
            return _evaluate_peek_result(
                req,
                (json.loads(raw) for raw in raw_entries.values()),
                dedup_reused=dedup_reused,
            )
        except ReservationStoreError:
            raise
        except Exception as exc:
            raise ReservationStoreError(f"redis_peek_failed:{type(exc).__name__}") from exc

    async def try_reserve(self, req: ReserveRequest) -> StoreReserveResult:
        try:
            client = await self._client()
            reservation_id = f"subres-{uuid.uuid4().hex[:16]}"
            bkey = _bucket_key(req.provider, req.account_ref, req.group)
            rkey = _req_key(req.request_id)
            resk = _res_key(reservation_id)
            raw_reply = await client.eval(
                _LUA_TRY_RESERVE,
                3,
                bkey,
                rkey,
                resk,
                reservation_id,
                req.request_id,
                req.provider,
                req.account_ref,
                req.group,
                req.priority,
                str(req.base_used_pct),
                str(req.threshold),
                str(req.observed_at),
                str(req.weight_pct),
                "1" if req.unknown_estimate else "0",
                str(req.max_unknown),
                str(req.reservation_ttl),
                str(req.dedup_ttl),
                str(req.now),
            )
            data = json.loads(raw_reply)
            return StoreReserveResult(
                allowed=bool(data.get("ok")),
                reason=str(data.get("reason") or "unknown"),
                used_pct=float(data.get("used_pct", req.base_used_pct)),
                reservation_id=data.get("reservation_id"),
                reused=bool(data.get("reused")),
                account_ref=data.get("account_ref") or None,
            )
        except ReservationStoreError:
            raise
        except Exception as exc:
            raise ReservationStoreError(f"redis_reserve_failed:{type(exc).__name__}") from exc

    async def finish(
        self,
        *,
        reservation_id: str,
        outcome: str,
        unsettled_ttl: float,
        dedup_ttl: float,
        now: float,
    ) -> str:
        try:
            client = await self._client()
            resk = _res_key(reservation_id)
            reply = await client.eval(
                _LUA_FINISH,
                1,
                resk,
                reservation_id,
                outcome,
                str(unsettled_ttl),
                str(dedup_ttl),
                str(now),
            )
            return str(reply or "not_found")
        except ReservationStoreError:
            raise
        except Exception as exc:
            raise ReservationStoreError(f"redis_finish_failed:{type(exc).__name__}") from exc


# ── Quota evaluation & manager ────────────────────────────────────────────────


def _max_age_for_provider(provider: str) -> float:
    return AGY_MAX_AGE_SECONDS if provider == "antigravity" else DEFAULT_MAX_AGE_SECONDS


def _evaluate_account_observation(
    obs: AccountObservation,
    *,
    provider: str,
    group: str,
    priority: str,
    now: datetime,
    previous_short: WindowObservation | None = None,
) -> _CandidateEvaluation:
    """Validate a single account's observation against freshness, reset, auth, and window rules."""
    if not obs.account_ref or not obs.account_ref.strip():
        return _CandidateEvaluation(False, "unknown_account", None, group, None, severity=20)
    if obs.conflict_error and not obs.explicit_exhausted:
        return _CandidateEvaluation(False, obs.conflict_error, obs.account_ref, group, None, severity=40)
    if obs.binding_mismatch:
        return _CandidateEvaluation(False, "account_mismatch", obs.account_ref, group, None, severity=45)
    if obs.manual_disabled or not obs.is_active:
        return _CandidateEvaluation(False, "account_inactive", obs.account_ref, group, None, severity=10)
    if obs.needs_login or obs.state == "needs_login":
        return _CandidateEvaluation(False, "needs_login", obs.account_ref, group, None, severity=45)
    if obs.subscription_hold:
        return _CandidateEvaluation(False, "subscription_hold", obs.account_ref, group, None, severity=50)
    if obs.token_alive is False:
        return _CandidateEvaluation(False, "token_dead", obs.account_ref, group, None, severity=45)

    # Provider rate limit takes precedence over everything else.
    if obs.state == "rate_limited" or (obs.rate_limited_until is not None and obs.rate_limited_until > now):
        return _CandidateEvaluation(False, "provider_rate_limited", obs.account_ref, group, None, severity=80)

    if obs.explicit_exhausted:
        return _CandidateEvaluation(False, "exhausted", obs.account_ref, group, 100.0, severity=90)

    if obs.auth_error:
        return _CandidateEvaluation(False, obs.auth_error, obs.account_ref, group, None, severity=35)
    if obs.state != "ok":
        return _CandidateEvaluation(False, f"account_state_{obs.state}", obs.account_ref, group, None, severity=35)

    raw_windows = obs.groups.get(group)
    if not raw_windows:
        return _CandidateEvaluation(False, "observation_missing", obs.account_ref, group, None, severity=30)

    by_period: dict[str, list[WindowObservation]] = {"weekly": [], "five-hour": []}
    for win in raw_windows:
        if win.period in by_period:
            by_period[win.period].append(win)

    max_age = _max_age_for_provider(provider)
    period_used: dict[str, float] = {}
    period_ts: dict[str, datetime] = {}
    any_exhausted = False
    exhausted_pct = 100.0

    # First pass: detect explicit exhaustion or conflicting duplicate windows.
    for period in REQUIRED_WINDOW_PERIODS:
        entries = by_period[period]
        if len(entries) > 1:
            for duplicate in entries:
                ts = duplicate.collected_at or obs.observed_at
                if ts is None or ts.tzinfo is None:
                    return _CandidateEvaluation(False, "observation_timestamp_missing", obs.account_ref, group, None, severity=45)
                if ts > now:
                    return _CandidateEvaluation(False, "observation_timestamp_future", obs.account_ref, group, None, severity=45)
            # Conflicting measurements for the same period: if any is exhausted, keep exhausted.
            if any(
                w.explicit_exhausted
                or (w.remaining_percent == 0.0)
                or (w.used_percent is not None and w.used_percent >= 100.0)
                for w in entries
            ):
                return _CandidateEvaluation(False, "exhausted", obs.account_ref, group, 100.0, severity=90)
            if any(w != entries[0] for w in entries[1:]):
                return _CandidateEvaluation(False, "window_conflict", obs.account_ref, group, None, severity=40)

        for win in entries:
            if (
                win.explicit_exhausted
                or win.remaining_percent == 0.0
                or (win.used_percent is not None and win.used_percent >= 100.0)
            ):
                any_exhausted = True

    if any_exhausted:
        # Still verify whether the exhausted observation is stale/reset-elapsed?
        # Wait: if reset elapsed without new measurement, we still block (measurement_required_after_reset).
        # If fresh and exhausted (including AGY weekly 100% + disabled 5h), block as exhausted!
        for period in REQUIRED_WINDOW_PERIODS:
            for win in by_period[period]:
                ts = win.collected_at or obs.observed_at
                if win.reset_elapsed or win.estimated_after_reset:
                    return _CandidateEvaluation(
                        False, "measurement_required_after_reset", obs.account_ref, group, None, severity=55
                    )
                if win.reset_at is not None and ts is not None and win.reset_at <= now and ts <= win.reset_at:
                    return _CandidateEvaluation(
                        False, "measurement_required_after_reset", obs.account_ref, group, None, severity=55
                    )
                if ts is not None:
                    age = (now - ts).total_seconds()
                    if age < 0 or age > max_age or win.stale:
                        return _CandidateEvaluation(
                            False, "observation_expired", obs.account_ref, group, None, severity=50
                        )
        return _CandidateEvaluation(False, "exhausted", obs.account_ref, group, exhausted_pct, severity=90)

    # Validate freshness and resets before considering a provider-reported absence.
    missing_periods: list[str] = []
    weekly_only = False
    for period in REQUIRED_WINDOW_PERIODS:
        entries = by_period[period]
        if not entries:
            missing_periods.append(period)
            continue
        win = entries[0]
        ts = win.collected_at or obs.observed_at
        if ts is None or ts.tzinfo is None:
            return _CandidateEvaluation(False, "observation_timestamp_missing", obs.account_ref, group, None, severity=45)
        age = (now - ts).total_seconds()
        if age < 0:
            return _CandidateEvaluation(False, "observation_timestamp_future", obs.account_ref, group, None, severity=45)
        if win.stale or age > max_age:
            return _CandidateEvaluation(False, "observation_expired", obs.account_ref, group, None, severity=50)
        if win.reset_elapsed or win.estimated_after_reset:
            return _CandidateEvaluation(
                False, "measurement_required_after_reset", obs.account_ref, group, None, severity=55
            )
        if win.last_reset_at is not None and ts <= win.last_reset_at:
            return _CandidateEvaluation(
                False, "measurement_required_after_reset", obs.account_ref, group, None, severity=55
            )
        if win.reset_at is not None and win.reset_at <= now and ts <= win.reset_at:
            return _CandidateEvaluation(
                False, "measurement_required_after_reset", obs.account_ref, group, None, severity=55
            )

        used = _valid_percent(win.used_percent)
        if used is None:
            if (
                period == "five-hour"
                and provider in {"anthropic", "codex"}
                and obs.provider == provider
                and win.unreported
                and not win.disabled
                and win.used_percent is None
                and win.remaining_percent is None
                and win.reset_at is None
                and ts == period_ts.get("weekly")
                and (obs.observed_at is None or ts == obs.observed_at)
            ):
                stored = obs.previous_short
                if stored is not None and (
                    previous_short is None or (
                        stored.collected_at is not None and stored.collected_at > previous_short.collected_at
                    )
                ):
                    previous_short = stored
                if previous_short is None or (
                    previous_short.reset_at is not None and previous_short.reset_at < ts
                ):
                    weekly_only = True
                    continue
                # The last measurement is still in effect. Keep its original
                # timestamp for freshness and settlement, even after cache refresh.
                prior_ts = previous_short.collected_at
                if previous_short.reset_at is not None and previous_short.reset_at <= now:
                    return _CandidateEvaluation(
                        False, "measurement_required_after_reset", obs.account_ref, group, None, severity=55
                    )
                if not _is_valid_subscription_window(previous_short, now=now):
                    return _CandidateEvaluation(
                        False, "observation_expired", obs.account_ref, group, None, severity=50
                    )
                assert prior_ts is not None and previous_short.used_percent is not None
                period_used[period] = previous_short.used_percent
                period_ts[period] = prior_ts
                continue
            missing_periods.append(period)
            continue
        period_used[period] = used
        period_ts[period] = ts

    if missing_periods:
        known_used = max(period_used.values()) if period_used else None
        if "five-hour" in missing_periods and "weekly" in period_used:
            return _CandidateEvaluation(
                False, "short_window_unconfirmed", obs.account_ref, group, known_used, severity=60
            )
        return _CandidateEvaluation(
            False, f"missing_required_window:{missing_periods[0]}", obs.account_ref, group, known_used, severity=55
        )

    base_used = max(period_used.values())
    threshold = PRIORITY_THRESHOLDS[priority]
    if base_used >= 100.0:
        return _CandidateEvaluation(False, "exhausted", obs.account_ref, group, base_used, severity=90)
    if base_used >= threshold:
        return _CandidateEvaluation(False, "threshold_exceeded", obs.account_ref, group, base_used, severity=70)

    return _CandidateEvaluation(
        eligible=True,
        reason="ok",
        account_ref=obs.account_ref,
        group=group,
        used_pct=base_used,
        observed_at=min(period_ts.values()),
        severity=0,
        weekly_only=weekly_only,
    )


class SubscriptionQuotaManager:
    """Coordinates cached observations, single refresh-on-invalid, and shared atomic reservations."""

    def __init__(
        self,
        *,
        observation_provider: ObservationProvider | None = None,
        store: ReservationStore | None = None,
        clock: Callable[[], datetime] | None = None,
        cache_ttl_seconds: float = DEFAULT_OBSERVATION_CACHE_TTL_SECONDS,
        reservation_ttl_seconds: float = DEFAULT_RESERVATION_TTL_SECONDS,
        unsettled_ttl_seconds: float = DEFAULT_UNSETTLED_TTL_SECONDS,
        dedup_ttl_seconds: float = DEFAULT_REQUEST_DEDUP_TTL_SECONDS,
        unknown_reservation_weight_pct: float = DEFAULT_UNKNOWN_RESERVATION_WEIGHT_PCT,
        max_unknown_reservations: int = DEFAULT_MAX_UNKNOWN_RESERVATIONS,
    ) -> None:
        self._provider: ObservationProvider = observation_provider or DefaultObservationProvider()
        self._store: ReservationStore = store or RedisReservationStore()
        self._clock: Callable[[], datetime] = clock or _utc_now
        self._cache_ttl = float(cache_ttl_seconds)
        self._reservation_ttl = float(reservation_ttl_seconds)
        self._unsettled_ttl = float(unsettled_ttl_seconds)
        self._dedup_ttl = float(dedup_ttl_seconds)
        self._unknown_weight_pct = float(unknown_reservation_weight_pct)
        self._max_unknown = int(max_unknown_reservations)
        self._cache: dict[str, tuple[datetime, list[AccountObservation]]] = {}
        self._refresh_locks: dict[str, asyncio.Lock] = {}
        self._short_windows: dict[tuple[str, str], WindowObservation] = {}

    def invalidate_cache(self, provider: str | None = None) -> None:
        if provider is None:
            self._cache.clear()
        else:
            self._cache.pop(provider, None)

    def _remember_short_windows(self, observations: list[AccountObservation], *, now: datetime) -> None:
        """Keep measured short quotas across refreshes until a post-reset sample arrives."""
        for obs in observations:
            group = {"anthropic": "claude", "codex": "codex"}.get(obs.provider)
            if group is None or obs.conflict_error:
                continue
            short = [win for win in obs.groups.get(group, []) if win.period == "five-hour"]
            if len(short) != 1:
                continue
            win = short[0]
            key = (obs.provider, obs.account_ref)
            previous = self._short_windows.get(key)
            if (
                previous and previous.reset_at and win.collected_at
                and previous.reset_at < win.collected_at <= now
            ):
                self._short_windows.pop(key)
            if (
                win.reset_at is not None
                and _is_valid_subscription_window(win, now=now)
                and (previous is None or win.collected_at > previous.collected_at)
            ):
                self._short_windows[key] = win

    async def _get_observations(
        self, provider: str, *, now: datetime, force_refresh: bool = False
    ) -> tuple[list[AccountObservation], bool]:
        """Return ``(observations, was_refreshed)``. Avoids per-call network/DB queries when cached."""
        cached = self._cache.get(provider)
        if not force_refresh and cached is not None:
            cached_at, obs_list = cached
            if 0.0 <= (now - cached_at).total_seconds() <= self._cache_ttl:
                return obs_list, False

        lock = self._refresh_locks.setdefault(provider, asyncio.Lock())
        async with lock:
            # Re-check inside lock to avoid thundering herd on concurrent misses.
            if not force_refresh:
                cached = self._cache.get(provider)
                if cached is not None:
                    cached_at, obs_list = cached
                    if 0.0 <= (now - cached_at).total_seconds() <= self._cache_ttl:
                        return obs_list, False
            try:
                obs_list = await self._provider.fetch(provider, now=now)
            except Exception as exc:  # noqa: BLE001 — fail closed on provider fetch error
                logger.warning("subscription_quota.fetch_failed provider=%s err=%s", provider, exc)
                obs_list = []
            self._remember_short_windows(obs_list, now=now)
            self._cache[provider] = (now, obs_list)
            return obs_list, True

    def _evaluate_candidates(
        self,
        observations: list[AccountObservation],
        *,
        provider: str,
        model_id: str,
        priority: str,
        now: datetime,
        allowed_accounts: frozenset[str] | None = None,
    ) -> tuple[str | None, str | None, list[_CandidateEvaluation], list[_CandidateEvaluation]]:
        if allowed_accounts is not None:
            observations = [obs for obs in observations if obs.account_ref in allowed_accounts]
        # Merge observed group models (relevant for AGY) to detect group conflicts.
        merged_group_models: dict[str, list[str]] = {}
        for obs in observations:
            for gname, models in obs.group_models.items():
                merged_group_models.setdefault(gname, []).extend(models)

        group, group_err = resolve_model_group(provider, model_id, merged_group_models or None)
        if group_err is not None or group is None:
            return group, group_err or "unknown_model_group", [], []

        eligible: list[_CandidateEvaluation] = []
        rejected: list[_CandidateEvaluation] = []
        for obs in sorted(observations, key=lambda o: (o.priority, o.account_ref)):
            ev = _evaluate_account_observation(
                obs, provider=provider, group=group, priority=priority, now=now,
                previous_short=self._short_windows.get((provider, obs.account_ref)),
            )
            if ev.eligible:
                eligible.append(ev)
            else:
                rejected.append(ev)
        return group, None, eligible, rejected

    async def reserve_subscription(
        self,
        *,
        provider: str,
        model_id: str,
        request_id: str,
        priority: str = "normal",
        dry_run: bool = False,
        allowed_accounts: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        if provider not in SUBSCRIPTION_PROVIDERS:
            return _result(allowed=False, reason="unsupported_provider")
        if priority not in VALID_PRIORITIES:
            return _result(allowed=False, reason="invalid_priority")
        if not isinstance(request_id, str) or not request_id.strip():
            return _result(allowed=False, reason="invalid_request_id")

        # Fast static check before touching observations or store (e.g. AGY Claude and GPT excluded).
        static_group, static_err = resolve_model_group(provider, model_id)
        if static_err is not None:
            return _result(allowed=False, reason=static_err, group=static_group)

        now = self._clock()
        observations, refreshed = await self._get_observations(provider, now=now, force_refresh=False)
        group, group_err, eligible, rejected = self._evaluate_candidates(
            observations, provider=provider, model_id=model_id, priority=priority, now=now, allowed_accounts=allowed_accounts
        )

        # If cache yielded no eligible account (missing/stale/mismatch/exhausted/etc.),
        # trigger at most ONE refresh and re-evaluate before blocking.
        if not eligible and group_err is None and not refreshed:
            now = self._clock()
            observations, _ = await self._get_observations(provider, now=now, force_refresh=True)
            group, group_err, eligible, rejected = self._evaluate_candidates(
                observations, provider=provider, model_id=model_id, priority=priority, now=now, allowed_accounts=allowed_accounts
            )

        if group_err is not None or group is None:
            return _result(allowed=False, reason=group_err or "unknown_model_group", group=group)

        if not eligible:
            if not rejected:
                return _result(allowed=False, reason="observation_missing", group=group)
            best_failure = max(rejected, key=lambda r: r.severity)
            return _result(
                allowed=False,
                reason=best_failure.reason,
                used_pct=best_failure.used_pct,
                account_ref=best_failure.account_ref,
                group=group,
            )

        # Pre-reservation re-check & atomic shared store reservation.
        threshold = PRIORITY_THRESHOLDS[priority]
        last_store_block: StoreReserveResult | None = None
        last_account_ref: str | None = None
        eligible_by_ref = {c.account_ref: c for c in eligible if c.account_ref}
        rejected_by_ref = {r.account_ref: r for r in rejected if r.account_ref}
        pinned_account_ref: str | None = None
        candidates_to_try: list[_CandidateEvaluation] = list(eligible)
        idx = 0

        while idx < len(candidates_to_try):
            candidate = candidates_to_try[idx]
            idx += 1
            # Re-check freshness right before reserving ("예약 전 재검사").
            reserve_now = self._clock()
            if candidate.observed_at is None:
                continue
            age = (reserve_now - candidate.observed_at).total_seconds()
            if age < 0 or age > _max_age_for_provider(provider):
                return _result(
                    allowed=False,
                    reason="observation_expired",
                    account_ref=candidate.account_ref,
                    group=group,
                )

            assert candidate.account_ref is not None
            assert candidate.used_pct is not None
            now_ts = reserve_now.timestamp()
            obs_ts = candidate.observed_at.timestamp()

            req = ReserveRequest(
                provider=provider,
                account_ref=candidate.account_ref,
                group=group,
                request_id=request_id,
                priority=priority,
                base_used_pct=candidate.used_pct,
                threshold=threshold,
                observed_at=obs_ts,
                unknown_estimate=True,
                max_unknown=self._max_unknown,
                now=now_ts,
                weight_pct=self._unknown_weight_pct,
                reservation_ttl=self._reservation_ttl,
                dedup_ttl=self._dedup_ttl,
            )
            try:
                store_res = await (self._store.peek(req) if dry_run else self._store.try_reserve(req))
            except ReservationStoreError as exc:
                logger.warning(
                    "subscription_quota.store_error provider=%s account=%s err=%s",
                    provider,
                    candidate.account_ref,
                    exc,
                )
                return _result(
                    allowed=False,
                    reason="store_unavailable",
                    used_pct=candidate.used_pct,
                    account_ref=candidate.account_ref,
                    group=group,
                )

            if store_res.allowed:
                if candidate.weekly_only and not dry_run and not store_res.reused:
                    account_ref = candidate.account_ref
                    if not re.fullmatch(r"anthropic:slot[0-9]+|codex:[a-zA-Z0-9_]+", account_ref):
                        account_ref = "redacted"
                    logger.info(
                        "subscription_quota.weekly_only account=%s provider=%s weekly_pct=%g",
                        account_ref,
                        provider,
                        candidate.used_pct,
                    )
                return _result(
                    allowed=True,
                    reason=store_res.reason,
                    used_pct=store_res.used_pct,
                    reservation_id=None if dry_run else store_res.reservation_id,
                    account_ref=candidate.account_ref,
                    group=group,
                )

            if store_res.reason == "duplicate_request_other_account":
                orig_ref = store_res.account_ref
                if orig_ref and orig_ref in eligible_by_ref and pinned_account_ref is None:
                    # Active duplicate request must only reuse its original account & bucket.
                    pinned_account_ref = orig_ref
                    candidates_to_try = [eligible_by_ref[orig_ref]]
                    idx = 0
                    continue
                if orig_ref and orig_ref in rejected_by_ref:
                    orig_rej = rejected_by_ref[orig_ref]
                    return _result(
                        allowed=False,
                        reason=orig_rej.reason,
                        used_pct=orig_rej.used_pct,
                        account_ref=orig_ref,
                        group=group,
                    )
                return _result(
                    allowed=False,
                    reason="duplicate_request_account_missing",
                    used_pct=None,
                    account_ref=orig_ref,
                    group=group,
                )

            # Request ID conflicts / already-finished cannot be retried on another account.
            if store_res.reason in {"request_id_conflict", "duplicate_request_already_finished"}:
                return _result(
                    allowed=False,
                    reason=store_res.reason,
                    used_pct=store_res.used_pct,
                    account_ref=candidate.account_ref,
                    group=group,
                )

            # Never spill a pinned duplicate request onto a different account.
            if pinned_account_ref is not None:
                return _result(
                    allowed=False,
                    reason=store_res.reason,
                    used_pct=store_res.used_pct,
                    account_ref=candidate.account_ref,
                    group=group,
                )

            last_store_block = store_res
            last_account_ref = candidate.account_ref

        if last_store_block is not None:
            return _result(
                allowed=False,
                reason=last_store_block.reason,
                used_pct=last_store_block.used_pct,
                account_ref=last_account_ref,
                group=group,
            )
        return _result(allowed=False, reason="observation_expired", group=group)

    async def finish_subscription(self, *, reservation_id: str, outcome: str) -> None:
        if outcome not in VALID_OUTCOMES:
            raise ValueError(f"invalid outcome: {outcome!r}")
        if not isinstance(reservation_id, str) or not reservation_id.strip():
            return
        now_ts = self._clock().timestamp()
        try:
            await self._store.finish(
                reservation_id=reservation_id,
                outcome=outcome,
                unsettled_ttl=self._unsettled_ttl,
                dedup_ttl=self._dedup_ttl,
                now=now_ts,
            )
        except ReservationStoreError as exc:
            logger.warning(
                "subscription_quota.finish_store_error reservation_id=%s outcome=%s err=%s",
                reservation_id,
                outcome,
                exc,
            )


# ── Module-level common contract ──────────────────────────────────────────────

_DEFAULT_MANAGER: SubscriptionQuotaManager | None = None


def get_default_manager() -> SubscriptionQuotaManager:
    global _DEFAULT_MANAGER
    if _DEFAULT_MANAGER is None:
        _DEFAULT_MANAGER = SubscriptionQuotaManager()
    return _DEFAULT_MANAGER


def configure_default_manager(manager: SubscriptionQuotaManager | None) -> None:
    """Replace or reset the module-level manager (primarily for tests/integration)."""
    global _DEFAULT_MANAGER
    _DEFAULT_MANAGER = manager


async def reserve_subscription(
    *,
    provider: str,
    model_id: str,
    request_id: str,
    priority: str = "normal",
    dry_run: bool = False,
    allowed_accounts: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Common contract: evaluate account quota and atomically reserve capacity."""
    return await get_default_manager().reserve_subscription(
        provider=provider,
        model_id=model_id,
        request_id=request_id,
        priority=priority,
        dry_run=dry_run,
        allowed_accounts=allowed_accounts,
    )


async def finish_subscription(*, reservation_id: str, outcome: str) -> None:
    """Common contract: settle or release a subscription quota reservation."""
    await get_default_manager().finish_subscription(
        reservation_id=reservation_id,
        outcome=outcome,
    )
