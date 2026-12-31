"""호스트 로그인으로 확인한 구독 슬롯의 등록과 삭제 보호."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime

import asyncpg
from fastapi import HTTPException
from pydantic import BaseModel, Field

from app.core.claude_slots import (
    CLAUDE_SLOTS,
    KEY_NAME_TO_SLOT,
    SLOT_EXPECTED_ACCOUNTS,
    key_name_for_slot,
)
from app.core.credential_vault import encrypt_value
from app.core.llm_key_provider import invalidate_key_cache
from app.services import slot_projects, subscription_quota
from app.services.model_registry import (
    append_key_audit_log,
    invalidate_registry_cache,
    normalize_provider,
)

logger = logging.getLogger(__name__)
PROVIDERS = ("anthropic", "codex")
ACTOR = "ceo-settings"
ACCOUNT_EMAIL_RE = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.IGNORECASE)
CODEX_PREFIX = "CODEX_OAUTH_"
_COLUMNS = "id, provider, key_name, label, priority, is_active, manual_disabled, updated_at"


class SlotRequest(BaseModel):
    provider: str
    slot: str | None = None
    key_name: str | None = None
    label: str = Field("", max_length=100)
    priority: int | None = Field(None, strict=True, ge=1, le=2147483647)
    notes: str = ""


class SlotCreate(SlotRequest):
    login_id: str | None = None


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message})


def _supported(provider: str) -> None:
    if provider not in PROVIDERS:
        raise _error(400, "unsupported_subscription_provider", "Claude와 Codex 구독만 지원합니다.")


def _active(row) -> bool:
    return bool(row["is_active"] and not row["manual_disabled"])


def _priorities(rows) -> tuple[list[int], int]:
    used = sorted({row["priority"] for row in rows if _active(row) and row["priority"]})
    return used, next(n for n in range(1, len(used) + 2) if n not in used)


def _claude_slot(slot: str) -> dict:
    return {"slot": slot, "key_name": key_name_for_slot(slot), "login_target": f"claude:{slot}"}


def _target(provider: str, key_name: str) -> str:
    if provider == "anthropic":
        return f"claude:{KEY_NAME_TO_SLOT.get(key_name, '')}"
    if provider == "antigravity":
        return "antigravity:host"
    return f"codex:{key_name}"


async def _provider_rows(conn, provider: str, *, lock: bool = False):
    sql = f"SELECT {_COLUMNS} FROM llm_api_keys WHERE provider = $1 ORDER BY priority, id"
    return await conn.fetch(sql + (" FOR UPDATE" if lock else ""), provider)


async def candidates(pool, provider: str | None) -> dict:
    if provider is not None:
        _supported(provider)
    result = {}
    async with pool.acquire() as conn:
        for name in (provider,) if provider else PROVIDERS:
            rows = await _provider_rows(conn, name)
            used, priority = _priorities(rows)
            names = {row["key_name"] for row in rows}
            entry = result[name] = {
                "supported": True,
                "next_priority": priority,
                "used_priorities": used,
                "exhausted_reason": None,
            }
            if name == "anthropic":
                empty = [_claude_slot(s) for s in CLAUDE_SLOTS if key_name_for_slot(s) not in names]
                entry.update(
                    fixed_slots=True,
                    max_slots=len(CLAUDE_SLOTS),
                    empty_slots=empty,
                    occupied_slots=[s for s in CLAUDE_SLOTS if key_name_for_slot(s) in names],
                )
                if not empty:
                    entry["exhausted_reason"] = "Claude 구독 슬롯이 모두 등록되어 있습니다."
            else:
                suffix = next(
                    n for n in range(1, len(names) + 2) if f"{CODEX_PREFIX}{n}" not in names
                )
                entry.update(
                    fixed_slots=False,
                    max_slots=None,
                    prefix=CODEX_PREFIX,
                    suggested_key_name=f"{CODEX_PREFIX}{suffix}",
                    existing_key_names=sorted(names),
                )
    return {"providers": result}


async def _bindings(relay) -> dict:
    payload = await relay("GET", "/account-bindings")
    bindings = payload["bindings"]
    if not isinstance(bindings, list):
        raise TypeError("Invalid bindings")
    return {item["target"]: item for item in bindings}


def account_email(binding: dict) -> str | None:
    value = str(binding.get("actual_account") or "").strip()
    return value if ACCOUNT_EMAIL_RE.fullmatch(value) else None


def _bound(binding: dict) -> bool:
    return (
        binding.get("bound") is True
        and binding.get("needs_login") is False
        and not binding.get("login_in_progress")
    )


async def onboarding_bound(relay, target: str, expected: str | None) -> bool:
    try:
        binding = (await _bindings(relay)).get(target, {})
    except Exception:  # noqa: BLE001 - 릴레이 장애 시 로그인 확인을 보류한다.
        return False
    return _bound(binding) and (not expected or (account_email(binding) or "").lower() == expected)


async def _login_succeeded(relay, login_id: str, target: str) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", login_id):
        return False
    try:
        result = await relay("GET", f"/account-login/{login_id}")
        return result.get("state") == "success" and result.get("target") == target
    except Exception:  # noqa: BLE001 - 취소되거나 만료된 세션은 등록할 수 없다.
        return False


async def _validate(conn, body: SlotRequest, relay, *, creating: bool) -> dict:
    provider = body.provider
    _supported(provider)
    if provider == "anthropic":
        if body.slot not in CLAUDE_SLOTS:
            raise _error(400, "invalid_slot", "Claude 슬롯 번호를 확인하세요.")
        slot = body.slot
        key_name = key_name_for_slot(slot)
    else:
        slot = None
        key_name = body.key_name
        if not re.fullmatch(r"CODEX_OAUTH_[A-Z0-9_]{1,64}", key_name or ""):
            raise _error(400, "invalid_slot_key_name", "Codex 슬롯 이름을 확인하세요.")

    rows = await _provider_rows(conn, provider, lock=creating)
    if any(row["key_name"] == key_name for row in rows):
        raise _error(409, "slot_already_exists", "이미 등록된 구독 슬롯입니다.")
    used, next_priority = _priorities(rows)
    if body.priority in used:
        raise _error(409, "priority_conflict", "활성 계정이 이미 사용하는 우선순위입니다.")

    target = _target(provider, key_name)
    try:
        bindings = await _bindings(relay)
    except Exception:  # noqa: BLE001 - 바인딩 조회 실패는 미로그인으로 처리한다.
        bindings = {}
    binding = bindings.get(target, {})
    account = account_email(binding)
    bound = _bound(binding)
    emails = {email.lower() for email in ACCOUNT_EMAIL_RE.findall(body.label)}
    if creating and account:
        emails.add(account.lower())
    for row in rows:
        existing = {email.lower() for email in ACCOUNT_EMAIL_RE.findall(row["label"] or "")}
        other = account_email(bindings.get(_target(provider, row["key_name"]), {}))
        if other:
            existing.add(other.lower())
        if emails & existing:
            raise _error(
                409,
                "duplicate_subscription_account",
                "같은 구독 계정이 이미 다른 슬롯에 등록되어 있습니다.",
            )

    expected = SLOT_EXPECTED_ACCOUNTS.get(slot)
    if creating:
        verified = bound and (not expected or (account or "").lower() == expected)
        if verified and body.login_id is not None:
            verified = await _login_succeeded(relay, body.login_id, target)
        if not verified:
            raise _error(
                409,
                "slot_login_required",
                "구독 계정 로그인을 완료한 뒤 슬롯을 등록할 수 있습니다.",
            )
    return {
        "ok": True,
        "provider": provider,
        "slot": slot,
        "key_name": key_name,
        "login_target": target,
        "priority": body.priority or next_priority,
        "already_bound": bound,
        "bound_account": account,
    }


async def preflight(pool, body: SlotRequest, relay) -> dict:
    async with pool.acquire() as conn:
        return await _validate(conn, body, relay, creating=False)


async def invalidate(provider: str, key_name: str) -> None:
    invalidate_key_cache(key_name)
    invalidate_registry_cache()
    slot_projects.invalidate()
    subscription_quota.get_default_manager().invalidate_cache(provider)
    if provider == "anthropic":
        from app.core.auth_provider import refresh_oauth_token_state

        try:
            await refresh_oauth_token_state()
        except Exception:  # noqa: BLE001 - 커밋 이후 캐시 갱신 실패를 등록 실패로 바꾸지 않는다.
            logger.warning("subscription_slots.oauth_refresh_failed")


async def create(pool, body: SlotCreate, relay) -> dict:
    _supported(body.provider)
    async with pool.acquire() as conn, conn.transaction():
        # 빈 provider에도 첫 등록부터 동일한 잠금을 사용한다.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))", f"subscription_slots:{body.provider}"
        )
        checked = await _validate(conn, body, relay, creating=True)
        key_name = checked["key_name"]
        try:
            row = await conn.fetchrow(
                """INSERT INTO llm_api_keys
                   (provider, key_name, encrypted_value, label, priority, notes, is_active, manual_disabled)
                   VALUES ($1, $2, $3, $4, $5, $6, TRUE, FALSE)
                   RETURNING id, provider, key_name, label, priority, is_active, created_at, updated_at""",
                body.provider,
                key_name,
                encrypt_value(f"host-managed:{body.provider}:{key_name}"),
                body.label,
                checked["priority"],
                body.notes,
            )
        except asyncpg.UniqueViolationError:
            raise _error(409, "slot_already_exists", "이미 등록된 구독 슬롯입니다.") from None
        await append_key_audit_log(
            conn,
            key_id=row["id"],
            provider=body.provider,
            key_name=key_name,
            event_type="subscription_slot_create",
            actor=ACTOR,
        )
    await invalidate(body.provider, key_name)
    result = dict(row)
    for field in ("created_at", "updated_at"):
        result[field] = row[field].isoformat() if row[field] else None
    return {**result, "slot": checked["slot"], "login_target": checked["login_target"]}


async def _has_reservation(provider: str, key_name: str, slot: str | None) -> bool:
    from app.services.redis_stream import _get_redis

    redis = await _get_redis()
    group = {"anthropic": "claude", "codex": "codex", "antigravity": "Gemini"}[provider]
    ref = _target(provider, key_name)
    if provider == "anthropic":
        ref = f"anthropic:slot{slot}" if slot else f"anthropic:{key_name}"
    entries = await redis.hgetall(subscription_quota._bucket_key(provider, ref, group))
    now = datetime.now(UTC).timestamp()
    # 최신 관측으로 정산됐다는 증거가 없으면 안전 TTL까지 예약을 보호한다.
    return any(
        subscription_quota._is_record_active_or_unsettled(json.loads(raw), observed_at=0, now=now)
        for raw in entries.values()
    )


async def _runtime_state(
    relay, provider: str, key_name: str, active: bool
) -> tuple[bool, bool, bool]:
    """릴레이 주계정, 사용 중, 확인 실패를 각각 반환한다."""
    slot = KEY_NAME_TO_SLOT.get(key_name) if provider == "anthropic" else None
    primary = busy = unverified = False
    try:
        binding = (await _bindings(relay)).get(_target(provider, key_name), {})
        busy = bool(binding.get("login_in_progress"))
        if provider == "anthropic":
            health = await relay("GET", "/health")
            current = {str(health.get(field) or "") for field in ("current_oauth", "oauth_slot")}
            primary = bool(slot and current.intersection({slot, f"slot{slot}", key_name}))
            unverified = (not slot and active) or (bool(slot) and current == {""})
        if active:
            leases = (await relay("GET", "/leases"))["leases"]
            names = {provider, "claude"} if provider == "anthropic" else {provider}
            for lease in leases:
                if (lease.get("relay") or lease.get("provider")) in names:
                    busy |= lease.get("stale") is False
                    unverified |= not isinstance(lease.get("stale"), bool)
    except Exception:  # noqa: BLE001 - 릴레이 상태를 확인할 수 없으면 삭제를 차단한다.
        unverified = True
    try:
        busy |= await _has_reservation(provider, key_name, slot)
    except Exception:  # noqa: BLE001 - 예약 조회 실패도 사용 중으로 보호한다.
        unverified = True
    return primary, busy, unverified


async def _impact(conn, row, rows, relay) -> dict:
    provider, key_name = normalize_provider(row["provider"]), row["key_name"]
    slot = KEY_NAME_TO_SLOT.get(key_name) if provider == "anthropic" else None
    active = _active(row)
    # usage_view의 priority, id 순서를 잠근 행에서 읽는다. usage_view 자체는
    # 만료 제한을 UPDATE하므로 읽기 전용 영향 조회와 삭제 거부 시에는 호출하지 않는다.
    enabled = [r["id"] for r in rows if _active(r)]
    primary, busy, unverified = await _runtime_state(relay, provider, key_name, active)
    primary |= bool(enabled and enabled[0] == row["id"])
    last_active = active and len(enabled) == 1
    claude_slot_rows = [r for r in rows if r["key_name"] in KEY_NAME_TO_SLOT] if provider == "anthropic" else []
    last_claude_slot = provider == "anthropic" and slot is not None and len(claude_slot_rows) == 1
    companies = []
    if provider in PROVIDERS:
        assignment = slot_projects.assignment_key(provider, slot or key_name)
        projects = await conn.fetch(
            "SELECT project_key FROM oauth_slot_projects WHERE slot = $1", assignment
        )
        companies = sorted({r["project_key"].upper() for r in projects})

    blockers = []
    if primary:
        blockers.append(
            {
                "code": "slot_is_primary",
                "message": "현재 주계정입니다.",
                "guidance": "다른 계정을 주계정으로 전환하세요.",
            }
        )
    if busy:
        blockers.append(
            {
                "code": "slot_in_use",
                "message": "로그인 또는 실행 중인 작업이나 미정산 예약이 있습니다.",
                "guidance": "작업과 예약 정산이 끝난 뒤 다시 확인하세요.",
            }
        )
    if unverified:
        blockers.append(
            {
                "code": "slot_in_use_unverified",
                "message": "슬롯 사용 상태를 확인할 수 없습니다.",
                "guidance": "릴레이와 예약 서비스 상태를 확인하세요.",
            }
        )
    if companies:
        blockers.append(
            {
                "code": "slot_assigned_to_companies",
                "message": "회사에 배정된 슬롯입니다.",
                "guidance": "회사별 계정 설정에서 배정을 해제하세요.",
            }
        )
    if last_active or last_claude_slot:
        blockers.append(
            {
                "code": "last_active_provider_account",
                "message": "마지막 활성 계정입니다." if last_active else "마지막 남은 Claude 구독 슬롯입니다.",
                "guidance": "같은 제공자의 다른 계정을 활성화하세요." if last_active else "다른 Claude 슬롯을 먼저 등록한 뒤 삭제하세요.",
            }
        )
    updated = row["updated_at"]
    return {
        "id": row["id"],
        "provider": provider,
        "key_name": key_name,
        "slot": slot,
        "label": row["label"],
        "is_active": row["is_active"],
        "manual_disabled": row["manual_disabled"],
        "is_primary": primary,
        "in_use": busy or unverified,
        "assigned_companies": companies,
        "is_last_active": last_active,
        "can_delete": not blockers,
        "blockers": blockers,
        "updated_at": updated.isoformat() if updated else None,
        "impact_summary": " ".join(b["message"] for b in blockers)
        or "구독 슬롯 등록을 삭제할 수 있습니다.",
    }


async def _load(conn, key_id: int, *, lock: bool, legacy: bool = False):
    sql = f"""SELECT {_COLUMNS} FROM llm_api_keys
              WHERE provider = (SELECT provider FROM llm_api_keys WHERE id = $1)
              ORDER BY priority, id"""
    rows = await conn.fetch(sql + (" FOR UPDATE" if lock else ""), key_id)
    row = next((r for r in rows if r["id"] == key_id), None)
    if not row:
        raise _error(404, "slot_not_found", "등록된 슬롯을 찾을 수 없습니다.")
    if not legacy:
        _supported(row["provider"])
    return row, rows


async def delete_impact(pool, key_id: int, relay) -> dict:
    async with pool.acquire() as conn:
        row, rows = await _load(conn, key_id, lock=False)
        return await _impact(conn, row, rows, relay)


async def guard_delete(
    conn, key_id: int, relay, expected_updated_at: str | None = None, *, legacy=False
):
    row, rows = await _load(conn, key_id, lock=True, legacy=legacy)
    provider = normalize_provider(row["provider"])
    if provider not in subscription_quota.SUBSCRIPTION_PROVIDERS:
        return row
    updated = row["updated_at"]
    if expected_updated_at is not None:
        try:
            matches = datetime.fromisoformat(expected_updated_at) == updated
        except ValueError:
            matches = False
        if not matches:
            raise _error(
                409,
                "slot_state_changed",
                "슬롯 상태가 변경되었습니다. 삭제 영향을 다시 확인하세요.",
            )
    if provider in PROVIDERS:
        # 빈 배정 목록도 확정 시점까지 보호한다. 행 잠금만으로는 신규 배정을 막을 수 없다.
        await conn.execute("LOCK TABLE oauth_slot_projects IN SHARE MODE")
    impact = await _impact(conn, row, rows, relay)
    if impact["blockers"]:
        first = impact["blockers"][0]
        raise HTTPException(
            409,
            detail={
                "code": first["code"],
                "message": first["message"],
                "blockers": impact["blockers"],
                "assigned_companies": impact["assigned_companies"],
            },
        )
    return row


async def delete(pool, key_id: int, relay, expected_updated_at: str | None) -> dict:
    async with pool.acquire() as conn, conn.transaction():
        row = await guard_delete(conn, key_id, relay, expected_updated_at)
        provider, key_name = row["provider"], row["key_name"]
        await append_key_audit_log(
            conn,
            key_id=key_id,
            provider=provider,
            key_name=key_name,
            event_type="subscription_slot_delete",
            actor=ACTOR,
        )
        if provider == "codex":
            try:
                # PostgreSQL에서 누락된 선택 테이블은 savepoint 안에서만 롤백한다.
                async with conn.transaction():
                    await conn.execute(
                        "DELETE FROM codex_usage_snapshots WHERE key_name = $1", key_name
                    )
            except asyncpg.UndefinedTableError:
                pass
        await conn.execute("DELETE FROM llm_api_keys WHERE id = $1", key_id)
    await invalidate(provider, key_name)
    return {
        "ok": True,
        "deleted_id": key_id,
        "provider": provider,
        "key_name": key_name,
        "slot": KEY_NAME_TO_SLOT.get(key_name) if provider == "anthropic" else None,
    }
