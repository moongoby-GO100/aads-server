"""VAPID signer lookup for app push subscriptions."""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

import asyncpg
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app.core import credential_vault
from app.core.db_pool import get_pool

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Signer:
    key_id: str
    public_key: str
    status: Literal["current", "legacy"]
    private_key: Callable[[], str] = field(repr=False, compare=False)


@dataclass(frozen=True)
class EnvironmentKeys:
    public_key: str = ""
    private_key: str = field(default="", repr=False)
    key_id: str | None = None


def key_id_for_public_key(public_key: str) -> str:
    # Uncompressed P-256 point, with optional base64url padding.
    if not isinstance(public_key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{87}=?", public_key):
        raise ValueError("invalid_application_server_key")
    encoded = public_key.rstrip("=") + "="
    raw = base64.urlsafe_b64decode(encoded)
    if len(raw) != 65 or raw[0] != 4 or base64.urlsafe_b64encode(raw).decode() != encoded:
        raise ValueError("invalid_application_server_key")
    return hashlib.sha256(raw).hexdigest()[:16]


def environment_keys() -> EnvironmentKeys:
    """Read both values from one prefix for the synchronous compatibility helpers."""
    for prefix in ("OHVIS_WEB_PUSH_VAPID", "AADS_WEB_PUSH_VAPID"):
        public = os.getenv(f"{prefix}_PUBLIC_KEY", "").strip()
        private = os.getenv(f"{prefix}_PRIVATE_KEY", "").strip()
        if public or private:
            try:
                key_id = key_id_for_public_key(public)
            except ValueError:
                return EnvironmentKeys(private_key=private)
            return EnvironmentKeys(public, private, key_id)
    return EnvironmentKeys()


def public_from_private(private_key: str) -> str:
    raw = base64.urlsafe_b64decode(private_key.rstrip("=") + "=")
    if len(raw) != 32:
        raise ValueError("invalid_private_key")
    key = ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1())
    point = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(point).decode().rstrip("=")


def _private_reader(ciphertext: str, public_key: str) -> Callable[[], str]:
    def read() -> str:
        try:
            private = credential_vault.decrypt_value(ciphertext)
            if public_from_private(private) == public_key.rstrip("="):
                return private
        except Exception:
            pass
        raise ValueError("key_unavailable")

    return read


@dataclass(frozen=True)
class KeyRecord:
    key_id: str
    public_key: str
    source: str
    status: str
    is_leaked: bool
    created_at: datetime | None
    activated_at: datetime | None
    private_key: Callable[[], str] | None = field(repr=False)
    stored: bool = True


def _records(rows, pair: EnvironmentKeys) -> dict[str, KeyRecord]:
    records = {}
    current = next((row for row in rows if row["status"] == "current"), None)
    for row in rows:
        private = None
        if not row["is_leaked"] and row["status"] != "destroyed":
            if row["source"] == "environment":
                if row["key_id"] == pair.key_id and pair.private_key:
                    private = lambda: pair.private_key
            elif row["encrypted_private_key"] and credential_vault.vault_enabled():
                private = _private_reader(row["encrypted_private_key"], row["public_key"])
        status = row["status"]
        if not current and row["source"] == "environment" and row["key_id"] == pair.key_id:
            if status == "legacy" and not row["is_leaked"]:
                status = "current"
        record = KeyRecord(
            row["key_id"], row["public_key"], row["source"], status, row["is_leaked"],
            row["created_at"], row["activated_at"], private,
        )
        records[record.key_id] = record
    if pair.key_id and pair.key_id not in records:
        records[pair.key_id] = KeyRecord(
            pair.key_id, pair.public_key, "environment", "legacy" if current else "current",
            False, None, None, (lambda: pair.private_key) if pair.private_key and (
                not current or current["source"] == "managed"
            ) else None, stored=False,
        )
    return records


async def read_keys(conn, *, lock: bool = False) -> dict[str, KeyRecord]:
    sql = """SELECT key_id, public_key, source, status, is_leaked, created_at, activated_at,
                    encrypted_private_key
               FROM web_push_vapid_keys ORDER BY key_id"""
    rows = await conn.fetch(sql + (" FOR UPDATE" if lock else ""))
    return _records(rows, environment_keys())


async def list_signers() -> list[Signer]:
    try:
        async with get_pool().acquire() as conn:
            try:
                records = await read_keys(conn)
            except asyncpg.UndefinedTableError:
                records = _records([], environment_keys())
    except Exception as exc:
        logger.warning("web_push_key_lookup_failed: %s", type(exc).__name__)
        return []
    has_current = any(record.status == "current" and record.stored for record in records.values())
    return [
        Signer(record.key_id, record.public_key, record.status, record.private_key)
        for record in records.values()
        if record.private_key is not None and (
            record.status == "current" or (record.status == "legacy" and has_current)
        )
    ]


async def current_signer() -> Signer | None:
    return next((s for s in await list_signers() if s.status == "current"), None)


async def signer_by_id(key_id: str) -> Signer | None:
    return next((s for s in await list_signers() if s.key_id == key_id), None)


async def current_public_key_info() -> dict[str, bool | str | None]:
    signer = await current_signer()
    if signer:
        return {"configured": True, "public_key": signer.public_key, "key_id": signer.key_id}
    pair = environment_keys()
    return {"configured": False, "public_key": pair.public_key, "key_id": pair.key_id}
