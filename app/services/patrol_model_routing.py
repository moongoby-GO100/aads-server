"""One switching boundary for authenticated patrol turns. Never replay visible work."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import uuid
from contextlib import aclosing
from decimal import Decimal, InvalidOperation

from app.services import (
    model_registry,
    model_roles,
    oauth_usage_tracker,
    patrol_guard,
    patrol_owner_dispatch,
    slot_projects,
)
from app.services import model_selector as ms
from app.services import subscription_quota as quota

_log = logging.getLogger(__name__)
# Longer than the 15-minute patrol interval when no reset is known.
_PATROL_LIMIT_FALLBACK_SECS = 1200

_BACKENDS = {"anthropic": "claude_cli_relay", "codex": "codex_cli", "antigravity": "antigravity_cli"}
_PERMANENT = {"model_not_found", "unsupported_model", "alias_missing", "model_unavailable"}
_LIMITS = {"quota_exhausted", "provider_rate_limited", "threshold_exceeded", "exhausted"}
_TIERS = {"S": 0, "A": 1, "B": 2, "C": 3}


def _failure(reasons, *, stopped=False):
    codes = [r["code"] for r in reasons]
    permanent = next((code for code in codes if code in ("model_not_found", "unsupported_model")), None)
    code = codes[-1] if stopped else permanent or codes[-1]
    if stopped:
        action, message = (
            "check_result",
            "순찰 응답이 중단됐습니다. 중복 실행을 막기 위해 멈췄습니다. 처리 기록을 먼저 확인해 주십시오.",
        )
    elif code in _PERMANENT:
        action, message = (
            "check_model",
            "사용 가능한 순찰 모델이 없습니다. 모델 등록·계정 지원 여부와 별칭을 확인해 주십시오.",
        )
    elif code in {"incomplete_codex_limit", "observation_missing", "observation_expired"}:
        action, message = (
            "refresh_usage",
            "구독 한도 관측이 누락되었거나 만료됐습니다. 주간·5시간 사용량을 갱신한 후 다시 시도해 주십시오.",
        )
    elif code in _LIMITS:
        action, message = (
            "wait_for_reset",
            "구독 한도에 걸렸고 사용 가능한 다른 후보가 없습니다. 한도 갱신 후 다시 시도해 주십시오.",
        )
    elif code in {"account_unavailable", "needs_login", "location_unsupported", "account_mismatch"}:
        action, message = (
            "check_account",
            "순찰 계정을 사용할 수 없습니다. 로그인·지역 제한과 프로젝트 배정을 확인해 주십시오.",
        )
    else:
        action, message = (
            "retry_later",
            "순찰 모델의 가용 여부를 확인하지 못했습니다. 한도 관측과 연결 상태를 확인한 뒤 다시 시도해 주십시오.",
        )
    return {
        "type": "error",
        "terminal": True,
        "stream_status": "interrupted",
        "reason": code,
        "error_code": code,
        "content": message,
        "candidate_reasons": reasons,
        "recovery_action": action,
        "recoverable": action in {"wait_for_reset", "retry_later"},
    }


def _error_code(event):
    code = ms._classify_codex_permanent_model_error(event)
    if code:
        return code
    text = str(event.get("error_code") or "") + " " + str(event.get("content") or "")
    text = text.lower()
    if any(
        s in text
        for s in (
            "weekly limit",
            "usage limit",
            "5-hour limit",
            "rate limit",
            "quota",
            "rate_limit",
            "429",
            "한도 소진",
        )
    ):
        return "quota_exhausted"
    if "location is not supported" in text or "location_not_supported" in text:
        return "location_unsupported"
    if event.get("before_send") or any(k in text for k in ("401", "403", "login", "inactive", "비활성화")):
        return "account_unavailable"
    return "relay_error"


def _rank(row):
    name = row["model_id"]
    version = tuple([-int(n) for n in re.findall(r"\d+", name)[:3]] + [0] * 3)[:3]
    return (
        not name.endswith("-medium") if row["provider"] == "antigravity" else False,
        version,
        _cost(row.get("output_cost")),
    )


def _cost(value):
    """An unknown price is never treated as free."""
    try:
        cost = Decimal(str(value))
    except InvalidOperation:
        return Decimal("Infinity")
    return cost if cost.is_finite() and cost >= 0 else Decimal("Infinity")


def _work_policy():
    """Use the server-issued patrol scope; notice keywords do not identify the work."""
    turn = patrol_guard._current.get()
    if not isinstance(turn, patrol_guard.PatrolTurn) or not turn.notice.projects:
        return None
    return "quality" if turn.notice.act else "efficiency"


def _policy_pool(pool, peers, policy):
    """Order rows with known tier and price; rows missing either follow in the existing order."""
    legacy = sorted(pool, key=_rank)
    if not policy:
        return legacy
    known = {}
    for row in model_registry.annotate_latest(legacy):
        tier = _TIERS.get(row.get("tier"))
        cost = _cost(row.get("input_cost")) + _cost(row.get("output_cost"))
        if tier is None or not cost.is_finite():
            continue
        stale = not row["is_latest"]
        # Efficiency picks the cheapest current model without dropping below tier A.
        known[row["model_id"]] = (
            (tier > _TIERS["A"], stale, cost, tier) if policy == "efficiency" else (tier, stale)
        )
    if len(known) < 2:
        return legacy
    return sorted(
        legacy,
        key=lambda row: (
            row["model_id"] not in peers,
            row["model_id"] not in known,
            known.get(row["model_id"], ()),
        ),
    )


def _candidates(rows, model, provider, pinned, tools, policy=None):
    """Keep explicit choices exact. Auto tries one verified model per pool before alternatives."""
    pools = {key: [] for key in _BACKENDS}
    first = []
    peers = model_roles.role_map_list("claude_samegrade_fallback").get(model, [])
    for row in rows:
        name, kind = row.get("model_id"), row.get("provider")
        if (
            not name
            or not row.get("is_active")
            or not row.get("is_executable")
            or row.get("verification_status") != "verified"
            or row.get("retired_at")
            or (tools and not row.get("supports_tools"))
        ):
            continue
        exact = name == model and (not provider or provider == kind)
        if pinned and not exact:
            continue
        meta = ms._coerce_metadata(row.get("metadata"))
        backend = meta.get("execution_backend")
        target = row.get("execution_model_id") or meta.get("execution_model_id") or name
        if backend == "litellm_proxy":
            # Never expand a subscription into a metered route on Auto.
            if pinned and exact and provider == kind:
                first.append(("litellm", target))
            continue
        if kind == "codex" and not name.startswith("gpt-"):
            continue
        if kind not in pools or backend != _BACKENDS[kind] or target != name:
            continue
        group, err = quota.resolve_model_group(kind, name)
        if err or not group or (kind == "antigravity" and not name.startswith("gemini-")):
            continue
        if exact:
            first.append((kind, name))
        pools[kind].append(row)
    if pinned:
        return first if len(first) == 1 else []
    ordered = []
    for kind, pool in pools.items():
        for index, row in enumerate(_policy_pool(pool, peers, policy)):
            name = row["model_id"]
            ordered.append((index, name not in peers, kind, name))
    return list(dict.fromkeys(first + [(kind, name) for _, _, kind, name in sorted(ordered)]))


async def _catalog(kind):
    key = "patrol_catalog:" + kind
    cached = model_registry._cache_get(key)
    if cached is not None:
        return cached
    if kind == "antigravity":
        rows, _ = await model_registry._fetch_antigravity_models()
    else:
        rows, _ = await model_registry._fetch_codex_models_from_relay()
    ids = {row["model_id"] for row in rows}
    if ids:
        model_registry._cache_set(key, ids)
    return ids


class _SlotsExhausted(Exception):
    pass


async def _accounts(provider, project):
    if provider == "codex":
        return {"codex:" + name for name in await ms._codex_account_order_for_project(project) or ()}
    if provider == "anthropic":
        if not ms._CLAUDE_CLI_ENABLED:
            return set()
        records = await ms._get_claude_slot_records(project=project)
        blocked = await oauth_usage_tracker.get_exhausted_slots()
        slots = await slot_projects.order_slots_for_project(list(records), project)
        available = {
            "anthropic:slot" + slot
            for slot in slots
            if slot in records
            and slot not in blocked
            and ms._is_slot_available(slot)
            and not ms._is_db_slot_rate_limited(records[slot])
        }
        if not available and any(slot in blocked for slot in slots):
            raise _SlotsExhausted
        return available
    if provider == "antigravity":
        from app.api.llm_keys import ANTIGRAVITY_BINDING_KEY

        return {ANTIGRAVITY_BINDING_KEY}
    return {"litellm"}


async def _dispatch(provider, model, ref, prompt, messages, tools, session, *, on_write_attempt=None):
    patrol_dispatch = await patrol_owner_dispatch.capture(session) if provider in _BACKENDS else None
    dispatch_token = patrol_owner_dispatch.current_dispatch.set(patrol_dispatch)
    kwargs = {"tools": tools, "session_id": session}
    args = (model, prompt, messages)
    try:
        if provider == "anthropic":
            gen = ms._stream_cli_relay_once(*args, oauth_slot=ref.removeprefix("anthropic:slot"), **kwargs)
        elif provider == "codex":
            gen = ms._stream_codex_relay_once(*args, reserved_account=ref.removeprefix("codex:"), **kwargs)
        elif provider == "antigravity":
            from app.core.agy_effort import AGY_EFFORT_LEVELS

            level = model.rsplit("-", 1)[-1]
            gen = ms._stream_antigravity_relay_once(
                *args, effort=level if level in AGY_EFFORT_LEVELS else None, **kwargs
            )
        else:
            gen = ms._stream_litellm_openai(*args, **kwargs)
        async with aclosing(gen) as stream:
            async for event in stream:
                if patrol_dispatch is not None and patrol_dispatch.write_attempted and on_write_attempt:
                    on_write_attempt()
                yield event
    finally:
        try:
            patrol_owner_dispatch.current_dispatch.reset(dispatch_token)
        except (ValueError, RuntimeError):
            patrol_owner_dispatch.current_dispatch.set(None)
        if patrol_dispatch is not None:
            if patrol_dispatch.write_attempted and on_write_attempt:
                on_write_attempt()
            await patrol_dispatch.aclose()


async def _persist_patrol_limit(kind, ref, project, event):
    try:
        limit_type = event.get("rate_limit_type")
        if kind == "anthropic" and limit_type and limit_type not in {"five_hour", "seven_day"}:
            _log.warning("patrol_model_specific_limit_not_persisted")
            return
        if kind == "anthropic":
            records = await ms._get_claude_slot_records(project=project)
            key_name = records.get(ref.removeprefix("anthropic:slot"), {}).get("key_name")
        else:
            key_name = ref.removeprefix("codex:")
        if not key_name:
            _log.warning("patrol_rate_limit_key_missing provider=%s", kind)
            return
        # For Claude, retry_after may be a model-only or non-rejected window reset.
        # Only account_retry_after is derived from rejected account windows.
        retry_field = "account_retry_after" if kind == "anthropic" else "retry_after"
        try:
            retry = float(event.get(retry_field))
            if not math.isfinite(retry) or retry <= 0:
                raise ValueError
            seconds = math.ceil(retry)
        except (TypeError, ValueError, OverflowError):
            seconds = ms._parse_quota_reset_seconds(str(event.get("content") or ""))
            if seconds == ms._COOLDOWN_SECS or seconds <= 0:
                seconds = _PATROL_LIMIT_FALLBACK_SECS
        if kind == "anthropic" and not limit_type:
            seconds = min(seconds, _PATROL_LIMIT_FALLBACK_SECS)
        await ms._mark_key_rate_limited(key_name, seconds=seconds, keep_longer=True)
    except Exception as exc:  # noqa: BLE001 - do not affect the patrol response or log error contents
        _log.warning("patrol_rate_limit_write_failed error=%s", type(exc).__name__)


async def stream_patrol(model, provider, prompt, messages, tools, session, *, pinned, contract=None):
    reasons = []
    try:
        project = await ms._session_project_key(session)
        rows = await ms._list_registered_models(active_only=True)
        candidates = _candidates(rows, model, provider, pinned, tools, _work_policy())
    except Exception as exc:  # noqa: BLE001 - isolate provider failures, log only the exception class
        _log.warning("patrol_registry_unavailable error=%s", type(exc).__name__)
        yield _failure([{"code": "registry_unavailable"}])
        return
    if not project or not candidates:
        yield _failure([{"code": "model_unavailable" if project else "account_unavailable"}])
        return

    prompt += ms._build_active_project_context(project)
    accounts = {}
    catalogs = {}
    previous = model
    turn = ms._relay_turn_execution_id() or uuid.uuid4().hex
    for kind, name in candidates:

        def record(code, kind=kind, name=name):
            reasons.append({"provider": kind, "model": name, "code": code})

        try:
            if kind in accounts and not accounts[kind]:
                continue
            if kind in {"antigravity", "codex"}:
                if kind not in catalogs:
                    catalogs[kind] = await _catalog(kind)
                if name not in catalogs[kind]:
                    if kind not in accounts:
                        record("model_unavailable" if catalogs[kind] else "registry_unavailable")
                    continue
            if kind not in accounts:
                accounts[kind] = await _accounts(kind, project)
                if not accounts[kind]:
                    record("account_unavailable")
            if kind == "litellm":
                aliases, status = await model_registry._fetch_litellm_models()
                if status.get("status") != "ok" or name not in {row["model_id"] for row in aliases}:
                    record("alias_missing")
                    continue
        except _SlotsExhausted:
            accounts[kind] = set()
            record("quota_exhausted")
            continue
        except Exception as exc:  # noqa: BLE001 - isolate provider failures, log only the exception class
            _log.warning("patrol_account_lookup_failed provider=%s error=%s", kind, type(exc).__name__)
            accounts[kind] = set()
            catalogs[kind] = set()
            record("observation_unavailable")
            continue
        # Each provider has exactly one allowed quota group here (AGY Gemini only).
        # A quota failure removes that account for every subsequent model in the pool.
        pool = accounts[kind]
        while pool:
            # A model-only limit excludes this model on that slot, not the account.
            usable = {
                item for item in pool
                if kind != "anthropic"
                or not ms._is_model_limited(item.removeprefix("anthropic:slot"), name)
            }
            if not usable:
                record("quota_exhausted")
                break
            reservation = None
            activity = stopped = model_limited = False
            outcome = "cancelled"
            code = "relay_error"
            success = None
            ref = None
            try:
                if kind == "litellm":
                    ref = "litellm"
                else:
                    result = await quota.reserve_subscription(
                        provider=kind,
                        model_id=name,
                        request_id=f"patrol:{turn}:{kind}:{name}:{len(usable)}",
                        allowed_accounts=frozenset(usable),
                    )
                    if not result["allowed"]:
                        record(result["reason"])
                        pool.clear()
                        break
                    reservation = result["reservation_id"]
                    ref = result["account_ref"]
                    if (
                        not reservation
                        or ref not in usable
                        or result["group"] != quota.resolve_model_group(kind, name)[0]
                    ):
                        record("account_mismatch")
                        if kind == "codex":
                            pool.clear()
                        break
                if contract and name != previous:
                    contract.note_switch(
                        previous,
                        name,
                        reason=reasons[-1]["code"] if reasons else "verified",
                        kind="patrol_fallback",
                    )
                previous = name
                yield {"type": "model_info", "model": name}
                system = prompt + f"\n<aads_model_identity>{kind}:{name}</aads_model_identity>"
                def _mark_write_attempt():
                    nonlocal activity
                    activity = True

                async with aclosing(_dispatch(
                    kind, name, ref, system, messages, tools, session,
                    on_write_attempt=_mark_write_attempt,
                )) as stream:
                    outcome = "uncertain"
                    async for event in stream:
                        etype = event.get("type")
                        activity |= bool(
                            etype in {"tool_use", "tool_result", "tool_call"}
                            or event.get("tool_call")
                            or (etype == "delta" and event.get("content"))
                        )
                        if etype == "done":
                            success, outcome = event, "consumed"
                            break
                        if etype in {"error", "interrupted"} or event.get("terminal"):
                            code = ("quota_exhausted" if kind == "anthropic" and ms._is_model_only_limit(event)
                                    else _error_code(event))
                            if code == "quota_exhausted" and not event.get("before_send") and kind in {"anthropic", "codex"}:
                                if kind == "anthropic" and ms._is_model_only_limit(event):
                                    ms._mark_model_limited(ref.removeprefix("anthropic:slot"), name, event)
                                    model_limited = True
                                else:
                                    await _persist_patrol_limit(kind, ref, project, event)
                            stopped = bool(event.get("terminal") or etype == "interrupted")
                            if event.get("before_send") and not activity:
                                outcome = "cancelled"
                            break
                        yield event
            except Exception as exc:  # noqa: BLE001 - isolate provider failures, log only the exception class
                _log.warning("patrol_route_failed provider=%s error=%s", kind, type(exc).__name__)
                code = "observation_unavailable" if not reservation else "relay_error"
            finally:
                if reservation:
                    try:
                        await asyncio.shield(
                            quota.finish_subscription(reservation_id=reservation, outcome=outcome)
                        )
                    except Exception as exc:  # noqa: BLE001 - do not replay a request on settlement failure
                        _log.error(
                            "patrol_quota_settlement_failed provider=%s error=%s", kind, type(exc).__name__
                        )
                        stopped = True
            if success is not None:
                yield success
                return
            record(code)
            if activity or stopped:
                yield _failure(reasons, stopped=True)
                return
            if model_limited:
                if usable - {ref}:
                    continue
                break
            if kind == "codex" and code == "account_unavailable":
                pool.clear()
                break
            if code in {"quota_exhausted", "account_unavailable", "location_unsupported"} and ref in pool:
                pool.remove(ref)
                continue
            if code not in _PERMANENT:
                pool.clear()
            break
    yield _failure(reasons or [{"code": "model_unavailable"}])
