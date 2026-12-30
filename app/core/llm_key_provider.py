from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
import time

from app.core.credential_vault import decrypt_value, encrypt_value
from app.core.db_pool import get_pool
from app.services.model_registry import normalize_provider

logger = logging.getLogger(__name__)

_CACHE_TTL_SECONDS = 300
_cache: dict[str, tuple[str, float]] = {}


def key_unavailable_reason(row) -> str | None:
    """기존 컬럼만으로 사용불가 사유를 판정한다. 운영자 비활성이 우선한다."""
    if row.get("manual_disabled", False):
        return "disabled_by_operator"
    until = row.get("rate_limited_until")
    if until is None:
        return None
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    if until >= datetime(2099, 1, 1, tzinfo=timezone.utc):
        return "relogin_required"
    if until > datetime.now(timezone.utc):
        return "rate_limited"
    return None


def _get_cached_value(key_name: str, *, allow_stale: bool = False) -> str:
    cached = _cache.get(key_name)
    if not cached:
        return ""
    value, expires_at = cached
    if allow_stale or expires_at > time.time():
        return value
    _cache.pop(key_name, None)
    return ""


def _set_cached_value(key_name: str, value: str) -> None:
    _cache[key_name] = (value, time.time() + _CACHE_TTL_SECONDS)


def invalidate_key_cache(key_name: str | None = None) -> None:
    if key_name:
        _cache.pop(key_name, None)
        return
    _cache.clear()


async def get_api_key(key_name: str, fallback_env: str = "") -> str:
    """DB에서 key_name으로 조회 → 복호화 반환. DB 실패 시 env 폴백."""
    cached = _get_cached_value(key_name)
    if cached:
        return cached

    try:
        pool = get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT encrypted_value
                FROM llm_api_keys
                WHERE key_name = $1
                  AND is_active = TRUE
                LIMIT 1
                """,
                key_name,
            )
            if row and row["encrypted_value"]:
                value = decrypt_value(row["encrypted_value"])
                _set_cached_value(key_name, value)
                try:
                    await conn.execute(
                        """
                        UPDATE llm_api_keys
                        SET last_used_at = NOW(),
                            updated_at = NOW()
                        WHERE key_name = $1
                        """,
                        key_name,
                    )
                except Exception:
                    logger.exception("llm_key_provider.get_api_key.touch_failed", extra={"key_name": key_name})
                return value
    except Exception:
        cached = _get_cached_value(key_name, allow_stale=True)
        if cached:
            logger.warning("llm_key_provider.get_api_key.cache_fallback", extra={"key_name": key_name})
            return cached
        logger.exception("llm_key_provider.get_api_key.db_failed", extra={"key_name": key_name})

    env_name = fallback_env or key_name
    return os.getenv(env_name, "")


async def get_provider_keys(provider: str) -> list[str]:
    """provider별 활성 키 목록 (priority 순). rate_limited_until 지난 것만."""
    provider = normalize_provider(provider)
    try:
        pool = get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT key_name, encrypted_value
                FROM llm_api_keys
                WHERE provider = $1
                  AND is_active = TRUE
                  AND (rate_limited_until IS NULL OR rate_limited_until <= NOW())
                ORDER BY priority ASC, id ASC
                """,
                provider,
            )
    except Exception:
        logger.exception("llm_key_provider.get_provider_keys.db_failed", extra={"provider": provider})
        return []

    values: list[str] = []
    for row in rows:
        try:
            value = decrypt_value(row["encrypted_value"])
        except Exception:
            logger.exception(
                "llm_key_provider.get_provider_keys.decrypt_failed",
                extra={"provider": provider, "key_name": row["key_name"]},
            )
            continue
        _set_cached_value(row["key_name"], value)
        values.append(value)
    return values


async def get_provider_key_records(provider: str, *, include_rate_limited: bool = True) -> list[dict]:
    """provider별 활성 키 메타데이터 목록 (priority 순)."""
    provider = normalize_provider(provider)
    try:
        pool = get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, provider, key_name, encrypted_value, label, priority, is_active,
                       rate_limited_until, last_used_at, last_verified_at, notes
                FROM llm_api_keys
                WHERE provider = $1
                  AND is_active = TRUE
                  AND (
                    $2::boolean = TRUE
                    OR rate_limited_until IS NULL
                    OR rate_limited_until <= NOW()
                  )
                ORDER BY priority ASC, id ASC
                """,
                provider,
                include_rate_limited,
            )
    except Exception:
        logger.exception("llm_key_provider.get_provider_key_records.db_failed", extra={"provider": provider})
        return []

    records: list[dict] = []
    for row in rows:
        try:
            value = decrypt_value(row["encrypted_value"])
        except Exception:
            logger.exception(
                "llm_key_provider.get_provider_key_records.decrypt_failed",
                extra={"provider": provider, "key_name": row["key_name"]},
            )
            continue
        _set_cached_value(row["key_name"], value)
        records.append(
            {
                "id": row["id"],
                "provider": normalize_provider(row["provider"]),
                "key_name": row["key_name"],
                "label": row["label"] or row["key_name"],
                "priority": row["priority"],
                "value": value,
                "prefix": value[:12] + "..." if value else "",
                "rate_limited_until": row["rate_limited_until"],
                "last_used_at": row["last_used_at"],
                "last_verified_at": row["last_verified_at"],
                "notes": row["notes"] or "",
            }
        )
    return records


async def mark_key_rate_limited(key_name: str, seconds: int = 300, *, keep_longer: bool = False):
    """rate_limited_until = NOW() + seconds 업데이트."""
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE llm_api_keys
            SET rate_limited_until = CASE WHEN $3::bool THEN
                GREATEST(COALESCE(rate_limited_until, NOW()), NOW() + ($2::int * INTERVAL '1 second'))
                ELSE NOW() + ($2::int * INTERVAL '1 second') END,
                updated_at = NOW()
            WHERE key_name = $1
            """,
            key_name,
            max(1, seconds),
            keep_longer,
        )
    invalidate_key_cache(key_name)
    try:
        from app.services.model_registry import invalidate_registry_cache, sync_model_registry

        invalidate_registry_cache()
        await sync_model_registry(triggered_by="llm_key_provider", reason=f"rate_limited:{key_name}")
    except Exception:
        logger.exception("llm_key_provider.mark_key_rate_limited.registry_sync_failed", extra={"key_name": key_name})


async def store_api_key(
    key_name: str,
    plaintext_value: str,
    provider: str,
    label: str = "",
    priority: int = 1,
):
    """키 암호화 저장 (UPSERT)."""
    encrypted_value = encrypt_value(plaintext_value)
    provider = normalize_provider(provider)
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO llm_api_keys (
                provider,
                key_name,
                encrypted_value,
                label,
                priority,
                is_active,
                rate_limited_until,
                last_verified_at,
                updated_at
            )
            VALUES ($1, $2, $3, $4, $5, TRUE, NULL, NOW(), NOW())
            ON CONFLICT (key_name)
            DO UPDATE SET
                provider = EXCLUDED.provider,
                encrypted_value = EXCLUDED.encrypted_value,
                label = EXCLUDED.label,
                priority = EXCLUDED.priority,
                is_active = NOT llm_api_keys.manual_disabled,
                rate_limited_until = NULL,
                last_verified_at = NOW(),
                updated_at = NOW()
            """,
            provider,
            key_name,
            encrypted_value,
            label,
            priority,
        )
    _set_cached_value(key_name, plaintext_value)
    try:
        from app.services.model_registry import invalidate_registry_cache, sync_model_registry

        invalidate_registry_cache()
        await sync_model_registry(triggered_by="llm_key_provider", reason=f"store:{key_name}")
    except Exception:
        logger.exception("llm_key_provider.store_api_key.registry_sync_failed", extra={"key_name": key_name})
