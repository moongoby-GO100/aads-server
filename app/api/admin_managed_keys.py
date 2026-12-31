"""관리자 키 보관 API. 등록은 발급처 검증 또는 사용 허가를 의미하지 않는다."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from ipaddress import ip_address
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api import admin_server_secrets as reauth
from app.auth import get_current_user
from app.core.db_pool import get_pool
from app.services import managed_key_store as store

router = APIRouter(prefix="/admin/managed-keys", tags=["admin-managed-keys"])
User = Annotated[dict[str, Any], Depends(get_current_user)]
_CREATE_FIELDS = {"alias", "display_name", "purpose", "owner_label", "usage_note", "expires_at"}
_FIELDS = {
    "external": _CREATE_FIELDS | {"provider", "value"},
    "internal": _CREATE_FIELDS | {"key_type"},
    "reference": _CREATE_FIELDS | {"provider", "reference_label"},
    "replace": {"expected_revision", "value"},
    "disable": {"expected_revision"},
    "enable": {"expected_revision"},
    "expiry": {"expected_revision", "expires_at"},
    "revoke": {"expected_revision", "confirm_alias", "reason"},
}


def _tenant(user: dict) -> UUID:
    try:
        return UUID(str(user.get("tenant_id")))
    except ValueError:
        raise HTTPException(403, detail={"code": "human_admin_session_required"}) from None


def _authorized(user: dict) -> bool:
    return reauth._is_human_internal_admin(user) and bool(user.get("user_id"))


def _key_id(raw: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError:
        raise store.ManagedKeyError() from None


async def _read_body(request: Request, action: str) -> dict:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise store.ManagedKeyError()
    data = bytearray()
    try:
        async for chunk in request.stream():
            if len(data) + len(chunk) > 16 * 1024:
                raise store.ManagedKeyError()
            data.extend(chunk)
        body = json.loads(data.decode("utf-8"), object_pairs_hook=reauth._unique_fields)
    except Exception:
        raise store.ManagedKeyError() from None
    if (not isinstance(body, dict) or body.keys() - _FIELDS[action] - {"password"}
            or any(isinstance(v, (dict, list, float)) for v in body.values())):
        raise store.ManagedKeyError()
    return body


@asynccontextmanager
async def _connection():
    try:
        async with get_pool().acquire() as conn:
            yield conn
    except store.ManagedKeyError as exc:
        raise HTTPException(exc.status, detail={"code": exc.code}) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, detail={"code": "managed_key_store_unavailable"}) from None


@router.get("")
async def list_keys(current_user: User):
    if not _authorized(current_user):
        raise HTTPException(403, detail={"code": "human_admin_session_required"})
    tenant = _tenant(current_user)
    async with _connection() as conn:
        return {"keys": await store.list_keys(conn, tenant)}


@router.get("/{id}")
async def get_key(id: str, current_user: User):
    if not _authorized(current_user):
        raise HTTPException(403, detail={"code": "human_admin_session_required"})
    tenant = _tenant(current_user)
    async with _connection() as conn:
        return {"key": await store.get_key(conn, tenant, _key_id(id))}


async def _write(request: Request, user: dict, action: str, raw_id: str | None = None):
    tenant = _tenant(user)
    actor = reauth._audit_actor(request, user)
    try:
        actor["client_ip"] = str(ip_address(actor["client_ip"]))
    except ValueError:
        actor["client_ip"] = None
    audit = dict(tenant_id=tenant, actor_user_id=actor["actor_user_id"], client_ip=actor["client_ip"], action=action)
    key_id = None
    try:
        if not _authorized(user):
            raise store.ManagedKeyError(403, "human_admin_session_required")
        body = await _read_body(request, action)
        async with _connection() as conn:
            password = body.pop("password", None)
            await reauth._reauthenticate(conn, dict(actor, secret_name="managed_keys", action=action), password)
            # 비밀번호는 저장 계층에 넘기지 않는다. 메타데이터에 복사된 경우도 거절한다.
            for field in ("alias", "display_name", "owner_label", "purpose", "usage_note", "reference_label", "provider"):
                text = body.get(field)
                if isinstance(text, str) and (password == text.strip() or (len(password) >= 6 and password in text)):
                    raise store.ManagedKeyError()
            if raw_id is not None:
                key_id = _key_id(raw_id)
            key = await store.write_key(conn, audit=audit, body=body, key_id=key_id)
    except (store.ManagedKeyError, HTTPException) as exc:
        if isinstance(exc, store.ManagedKeyError):
            error = HTTPException(exc.status, detail={"code": exc.code})
        elif exc.status_code == 503:
            error = HTTPException(503, detail={"code": "managed_key_store_unavailable"})
        else:
            error = exc
        # 실패한 트랜잭션과 커넥션을 정리한 뒤 거절 감사만 별도 커밋한다.
        async with _connection() as conn:
            await store.record_audit(conn, **audit, key_id=key_id, outcome="rejected", reason=error.detail["code"])
        raise error from None
    result = {"key": key}
    if action == "revoke" and key["kind"] == "external_registered":
        result["issuer_revocation_required"] = True
    return result


@router.post("/external", status_code=201)
async def register_external(request: Request, current_user: User):
    return await _write(request, current_user, "external")


@router.post("/internal", status_code=201)
async def generate_internal(request: Request, current_user: User):
    return await _write(request, current_user, "internal")


@router.post("/reference", status_code=201)
async def register_reference(request: Request, current_user: User):
    return await _write(request, current_user, "reference")


@router.post("/{id}/replace")
async def replace_key(id: str, request: Request, current_user: User):
    return await _write(request, current_user, "replace", id)


@router.post("/{id}/disable")
async def disable_key(id: str, request: Request, current_user: User):
    return await _write(request, current_user, "disable", id)


@router.post("/{id}/enable")
async def enable_key(id: str, request: Request, current_user: User):
    return await _write(request, current_user, "enable", id)


@router.post("/{id}/expiry")
async def set_expiry(id: str, request: Request, current_user: User):
    return await _write(request, current_user, "expiry", id)


@router.post("/{id}/revoke")
async def revoke_key(id: str, request: Request, current_user: User):
    return await _write(request, current_user, "revoke", id)
