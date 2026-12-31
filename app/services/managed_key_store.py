"""테넌트별 키 보관 및 상태 전이. 키를 사용하는 경로는 제공하지 않는다."""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from app.core import credential_vault
from app.services.server_secret_store import is_claude_api_key

# 읽기와 쓰기 응답에 같은 열 목록을 쓴다. 버전 표는 조회하지 않는다.
_METADATA = """
    id, alias, kind, status, revision, current_version, expires_at, owner_label, purpose, created_at,
    CASE WHEN status = 'active' AND expires_at <= clock_timestamp()
         THEN 'expired' ELSE status END AS effective_status
"""
_KINDS = {"external": "external_registered", "internal": "internal_generated", "reference": "protected_reference"}
_INTERNAL_BYTES = {"hmac_signing_256": 32}
_KEY_LIKE = re.compile(
    r"sk-(?:ant-|proj-|admin-|[a-z0-9_-]{8,})|AIza[\w-]+|gh[pousr]_|github_pat_|"
    r"AKIA[A-Z0-9]{12,}|xox[baprs]-|Bearer\s+|-----BEGIN|[a-z0-9_+/=-]{32,}",
    re.IGNORECASE | re.ASCII,
)
_PROVIDER_FORMATS = {
    "openai": re.compile(r"sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{16,}"),
    "gemini": re.compile(r"AIza[A-Za-z0-9_-]{30,64}"),
    "deepseek": re.compile(r"sk-[A-Za-z0-9]{32}"),
}


class ManagedKeyError(Exception):
    def __init__(self, status: int = 422, code: str = "invalid_request"):
        super().__init__(code)
        self.status = status
        self.code = code


def unavailable() -> ManagedKeyError:
    return ManagedKeyError(503, "managed_key_store_unavailable")


def _label(body: dict, field: str, limit: int = 128) -> str:
    label = body.get(field)
    if (not isinstance(label, str) or not label.strip() or len(label) > limit
            or not label.isprintable() or _KEY_LIKE.search(label)):
        raise ManagedKeyError()
    value = body.get("value")
    if isinstance(value, str) and len(value) >= 16 and value in label:
        raise ManagedKeyError()
    return label.strip()


def _expiry(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ManagedKeyError()
    try:
        expiry = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if expiry.tzinfo is not None and expiry > datetime.now(timezone.utc):
            return expiry.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    raise ManagedKeyError()


def _external_valid(provider: str, value: Any) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{16,4096}", value):
        return False
    if value.lower().startswith(("sk-ant-oat", "sk-ant-admin", "sk-admin")):
        return False
    if provider in ("anthropic", "claude"):
        return is_claude_api_key(value)
    if value.lower().startswith("sk-ant-"):
        return False
    pattern = _PROVIDER_FORMATS.get(provider)
    return pattern is None or pattern.fullmatch(value) is not None


def _ciphertext(kind: str, provider: str, body: dict) -> str:
    if kind == "internal_generated":
        if "value" in body or provider not in _INTERNAL_BYTES:
            raise ManagedKeyError()
        value = secrets.token_urlsafe(_INTERNAL_BYTES[provider])
    elif kind == "external_registered":
        value = body.get("value")
        if not _external_valid(provider, value):
            raise ManagedKeyError(422, "invalid_key_value")
    else:
        raise ManagedKeyError()
    try:
        encrypted = credential_vault.encrypt_value(value)
        if isinstance(encrypted, str) and encrypted.strip() and encrypted != value:
            return encrypted
    except Exception:
        pass
    raise unavailable()


async def record_audit(conn: Any, *, tenant_id: UUID, actor_user_id: str, client_ip: str | None,
                       action: str, outcome: str, reason: str, key_id: UUID | None = None,
                       alias: str | None = None) -> None:
    result = await conn.execute(
        """INSERT INTO managed_key_audit_logs
           (tenant_id, key_id, alias, action, outcome, reason, actor_user_id, client_ip)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8)""",
        tenant_id, key_id, alias, action, outcome, reason, actor_user_id, client_ip,
    )
    if result != "INSERT 0 1":
        raise unavailable()


async def list_keys(conn: Any, tenant_id: UUID) -> list[dict]:
    rows = await conn.fetch(
        f"SELECT {_METADATA} FROM managed_keys WHERE tenant_id = $1 ORDER BY alias", tenant_id,
    )
    return [dict(row) for row in rows]


async def get_key(conn: Any, tenant_id: UUID, key_id: UUID) -> dict:
    row = await conn.fetchrow(
        f"SELECT {_METADATA} FROM managed_keys WHERE tenant_id = $1 AND id = $2", tenant_id, key_id,
    )
    if row is None:
        raise ManagedKeyError(404, "key_not_found")
    return dict(row)


async def _add_version(conn, tenant_id, key_id, version, encrypted, actor):
    result = await conn.execute(
        """INSERT INTO managed_key_versions
           (tenant_id, key_id, version, encrypted_value, state, created_by)
           VALUES ($1,$2,$3,$4,'current',$5)""",
        tenant_id, key_id, version, encrypted, actor,
    )
    if result != "INSERT 0 1":
        raise unavailable()


async def _create(conn, tenant_id, actor, action, body):
    alias = body.get("alias")
    if not isinstance(alias, str) or not re.fullmatch(r"[a-z][a-z0-9-]{2,62}", alias):
        raise ManagedKeyError()
    value = body.get("value")
    if alias.startswith(("sk-ant-", "sk-admin-", "sk-proj-")) or (
        isinstance(value, str) and len(value) >= 16 and value in alias
    ):
        raise ManagedKeyError()
    kind = _KINDS[action]
    display = _label(body, "display_name")
    owner = _label(body, "owner_label")
    purpose = _label(body, "purpose", 512)
    note = _label(body, "usage_note", 512) if body.get("usage_note") is not None else None
    expiry = _expiry(body["expires_at"]) if body.get("expires_at") is not None else None
    reference = None
    if action == "internal":
        provider = body.get("key_type")
        if provider not in _INTERNAL_BYTES:
            raise ManagedKeyError()
    elif action == "reference":
        if "value" in body:
            raise ManagedKeyError()
        reference = _label(body, "reference_label")
        provider = _label(body, "provider") if "provider" in body else "protected"
    else:
        provider = _label(body, "provider").lower()
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", provider):
            raise ManagedKeyError()
    encrypted = None if reference else _ciphertext(kind, provider, body)
    row = await conn.fetchrow(
        f"""INSERT INTO managed_keys
            (tenant_id, alias, display_name, kind, provider, purpose, owner_label, usage_note,
             reference_label, status, current_version, expires_at, created_by)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,'disabled',$10,$11,$12)
            ON CONFLICT (tenant_id, alias) DO NOTHING RETURNING {_METADATA}""",
        tenant_id, alias, display, kind, provider, purpose, owner, note,
        reference, None if reference else 1, expiry, actor,
    )
    if row is None:
        raise ManagedKeyError(409, "alias_conflict")
    if encrypted:
        await _add_version(conn, tenant_id, row["id"], 1, encrypted, actor)
    return dict(row)


async def _change(conn, tenant_id, actor, action, body, key_id):
    revision = body.get("expected_revision")
    if action != "revoke" or "expected_revision" in body:
        if type(revision) is not int or revision < 1:
            raise ManagedKeyError()
    row = await conn.fetchrow(
        """SELECT alias, kind, provider, status, revision, current_version, expires_at,
                  expires_at <= clock_timestamp() AS expired
             FROM managed_keys WHERE tenant_id = $1 AND id = $2 FOR UPDATE""",
        tenant_id, key_id,
    )
    if row is None:
        raise ManagedKeyError(404, "key_not_found")
    if row["status"] == "revoked":
        raise ManagedKeyError(409, "key_revoked")
    if revision is not None and revision != row["revision"]:
        raise ManagedKeyError(409, "revision_conflict")

    version, status, expiry = row["current_version"], row["status"], row["expires_at"]
    reason = None
    if action == "replace":
        encrypted = _ciphertext(row["kind"], row["provider"], body)
        result = await conn.execute(
            """UPDATE managed_key_versions SET state = 'retired', retired_at = clock_timestamp()
                WHERE tenant_id = $1 AND key_id = $2 AND version = $3 AND state = 'current'""",
            tenant_id, key_id, version,
        )
        if result != "UPDATE 1":
            raise unavailable()
        version += 1
        await _add_version(conn, tenant_id, key_id, version, encrypted, actor)
    elif action == "enable":
        if row["expired"]:
            raise ManagedKeyError(409, "key_expired")
        status = "active"
    elif action == "disable":
        status = "disabled"
    elif action == "expiry":
        expiry = _expiry(body.get("expires_at"))
    elif action == "revoke":
        reason = body.get("reason", "other")
        if body.get("confirm_alias") != row["alias"] or reason not in (
            "rotated_out", "leaked", "no_longer_needed", "other",
        ):
            raise ManagedKeyError()
        await conn.execute(
            """UPDATE managed_key_versions SET state = 'destroyed', encrypted_value = NULL,
                      destroyed_at = clock_timestamp()
                WHERE tenant_id = $1 AND key_id = $2 AND state <> 'destroyed'""",
            tenant_id, key_id,
        )
        status = "revoked"
    else:
        raise ManagedKeyError()
    updated = await conn.fetchrow(
        f"""UPDATE managed_keys SET status = $3, current_version = $4, expires_at = $5,
                   revoked_reason = $6, revision = revision + 1, updated_at = clock_timestamp()
              WHERE tenant_id = $1 AND id = $2 RETURNING {_METADATA}""",
        tenant_id, key_id, status, version, expiry, reason,
    )
    return dict(updated)


async def write_key(conn: Any, *, audit: dict, body: dict, key_id: UUID | None) -> dict:
    """행 잠금, 버전 변경과 성공 감사까지 한 번에 커밋한다."""
    args = (conn, audit["tenant_id"], audit["actor_user_id"], audit["action"], body)
    async with conn.transaction():
        if key_id is None:
            key = await _create(*args)
        else:
            key = await _change(*args, key_id)
        await record_audit(conn, **audit, outcome="success", reason="ok", key_id=key["id"], alias=key["alias"])
    return key
