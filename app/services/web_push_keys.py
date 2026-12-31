"""VAPID signer lookup for app push subscriptions."""
from __future__ import annotations

import base64
import hashlib
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal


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


async def list_signers() -> list[Signer]:
    pair = environment_keys()
    if not pair.key_id or not pair.private_key:
        return []
    return [Signer(pair.key_id, pair.public_key, "current", lambda: pair.private_key)]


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
