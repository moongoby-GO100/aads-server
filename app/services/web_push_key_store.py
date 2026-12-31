"""서버 공용 웹 푸시 키의 상태와 관리자 감사 기록을 함께 관리한다."""
from __future__ import annotations

import base64
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app.core import credential_vault
from app.services import web_push_keys as keys

UNAVAILABLE = "web_push_key_store_unavailable"


class KeyErrorResponse(Exception):
    def __init__(self, status: int = 422, code: str = "invalid_request", **extra):
        super().__init__(code)
        self.status = status
        self.detail = {"code": code, **extra}


async def _record_audit(conn, *, tenant_id, actor_user_id, client_ip, action, key_id, outcome, reason):
    result = await conn.execute(
        """INSERT INTO web_push_key_audit_logs
           (tenant_id, actor_user_id, client_ip, action, key_id, outcome, reason)
           VALUES ($1,$2,$3,$4,$5,$6,$7)""",
        tenant_id, actor_user_id, client_ip, action, key_id, outcome, reason,
    )
    if result != "INSERT 0 1":
        raise KeyErrorResponse(503, UNAVAILABLE)


async def _revision(conn, *, lock: bool) -> int:
    sql = "SELECT revision FROM web_push_key_state WHERE singleton = TRUE"
    revision = await conn.fetchval(sql + (" FOR UPDATE" if lock else ""))
    if revision is None:
        raise KeyErrorResponse(503, UNAVAILABLE)
    return revision


async def record_rejection(conn, *, audit: dict, key_id: str | None, reason: str) -> None:
    async with conn.transaction():
        await _revision(conn, lock=True)
        await _record_audit(conn, **audit, key_id=key_id, outcome="rejected", reason=reason)


async def _counts(conn) -> dict:
    rows = await conn.fetch(
        """SELECT vapid_key_id, count(*) AS total FROM app_push_subscriptions
           WHERE enabled = TRUE GROUP BY vapid_key_id"""
    )
    return {row["vapid_key_id"]: row["total"] for row in rows}


def _metadata(key: keys.KeyRecord, counts: dict) -> dict:
    active = counts.get(key.key_id, 0)
    blockers = []
    if key.status == "current":
        blockers.append("is_current")
    if active:
        blockers.append("active_subscriptions")
    if counts.get(None):
        blockers.append("unknown_subscriptions")
    if key.source == "environment":
        blockers.append("environment_key")
    return {
        "key_id": key.key_id, "public_key": key.public_key, "source": key.source,
        "status": key.status, "is_leaked": key.is_leaked, "active_subscription_count": active,
        "created_at": key.created_at, "activated_at": key.activated_at,
        "can_activate": key.status == "candidate" and not key.is_leaked,
        "can_rollback": key.status == "legacy" and not key.is_leaked and key.private_key is not None,
        "can_destroy": key.status != "destroyed" and not blockers, "destroy_blockers": blockers,
    }


async def list_keys(conn) -> dict:
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        revision = await _revision(conn, lock=False)
        records = await keys.read_keys(conn)
        counts = await _counts(conn)
        await conn.fetch("SELECT 1 FROM web_push_key_audit_logs LIMIT 0")
        return {
            "revision": revision,
            "current_key_id": next((k.key_id for k in records.values() if k.status == "current"), None),
            "unknown_null_count": counts.get(None, 0),
            "keys": [_metadata(k, counts) for k in records.values()],
        }


def _new_pair() -> tuple[str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    point = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    public = base64.urlsafe_b64encode(point).decode().rstrip("=")
    raw = key.private_numbers().private_value.to_bytes(32, "big")
    private = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    if keys.public_from_private(private) != public:
        raise KeyErrorResponse(503, UNAVAILABLE)
    encrypted = credential_vault.encrypt_value(private)
    if not isinstance(encrypted, str) or not encrypted.strip() or private in encrypted:
        raise KeyErrorResponse(503, UNAVAILABLE)
    return public, encrypted


async def _create(conn, records, actor: str) -> str:
    if any(k.status == "candidate" and not k.is_leaked for k in records.values()):
        raise KeyErrorResponse(409, "candidate_exists")
    public, ciphertext = _new_pair()
    key_id = keys.key_id_for_public_key(public)
    await conn.execute(
        """INSERT INTO web_push_vapid_keys
           (key_id, public_key, source, status, encrypted_private_key, created_by)
           VALUES ($1,$2,'managed','candidate',$3,$4)""",
        key_id, public, ciphertext, actor,
    )
    return key_id


def _find(records, key_id: str) -> keys.KeyRecord:
    if key_id not in records:
        raise KeyErrorResponse(404, "key_not_found")
    return records[key_id]


def _check_activation(key: keys.KeyRecord) -> None:
    if key.status == "current":
        raise KeyErrorResponse(409, "already_current")
    if key.is_leaked:
        raise KeyErrorResponse(409, "key_leaked")
    if key.status in ("legacy", "candidate") and key.private_key:
        try:
            # 관리 키의 읽기 함수는 복호화한 키와 등록된 공개키의 일치까지 검사한다.
            private = key.private_key()
            if key.source == "managed" or keys.public_from_private(private) == key.public_key.rstrip("="):
                return
        except Exception:
            pass
    raise KeyErrorResponse(409, "key_unavailable")


async def _persist_environment(conn, key: keys.KeyRecord, actor: str):
    if not key.stored:
        await conn.execute(
            """INSERT INTO web_push_vapid_keys (key_id, public_key, source, status, created_by)
               VALUES ($1,$2,'environment','legacy',$3)""",
            key.key_id, key.public_key, actor,
        )


async def _transition(conn, records, key_id, action, body, counts, actor):
    target = _find(records, key_id)
    replacement = target
    leaking = action == "mark_leaked"
    if leaking:
        if target.is_leaked:
            raise KeyErrorResponse(409, "already_leaked")
        if target.status != "current" and "activate_key_id" in body:
            raise KeyErrorResponse()
        count = counts.get(key_id, 0)
        if body["confirm_affected_count"] != count:
            raise KeyErrorResponse(409, "count_changed", current_count=count)
        if target.status == "current":
            if "activate_key_id" not in body:
                raise KeyErrorResponse(409, "replacement_required")
            replacement = _find(records, body["activate_key_id"])
        else:
            replacement = None

    if replacement:
        _check_activation(replacement)
        for key in records.values():
            if key.status == "current":
                await _persist_environment(conn, key, actor)
        await _persist_environment(conn, replacement, actor)
        await conn.execute("UPDATE web_push_vapid_keys SET status = 'legacy' WHERE status = 'current'")
    if leaking:
        if not replacement:
            await _persist_environment(conn, target, actor)
        await conn.execute("UPDATE web_push_vapid_keys SET is_leaked = TRUE WHERE key_id = $1", key_id)
    if replacement:
        await conn.execute(
            """UPDATE web_push_vapid_keys SET status = 'current', activated_at = NOW()
               WHERE key_id = $1""", replacement.key_id,
        )


async def write_key(conn: Any, *, audit: dict, body: dict, key_id: str | None) -> dict:
    async with conn.transaction():
        revision = await _revision(conn, lock=True)
        if body["expected_revision"] != revision:
            raise KeyErrorResponse(409, "revision_conflict")
        records = await keys.read_keys(conn, lock=True)
        counts = await _counts(conn)
        actor = audit["actor_user_id"]
        action = audit["action"]
        if action == "candidate":
            key_id = await _create(conn, records, actor)
        else:
            await _transition(conn, records, key_id, action, body, counts, actor)
        updated = await keys.read_keys(conn)
        result = {"revision": revision + 1, "key": _metadata(updated[key_id], counts)}
        await conn.execute("UPDATE web_push_key_state SET revision = revision + 1 WHERE singleton = TRUE")
        await _record_audit(conn, **audit, key_id=key_id, outcome="success", reason="ok")
        return result
