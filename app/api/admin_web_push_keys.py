"""웹 푸시 서명키 관리. 내부 관리자 본인의 비밀번호를 쓰기마다 재확인한다."""
from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from ipaddress import ip_address
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api import admin_server_secrets as reauth
from app.auth import get_current_user
from app.core.db_pool import get_pool
from app.services import web_push_key_store as store

router = APIRouter(prefix="/admin/web-push-keys", tags=["admin-web-push-keys"])
User = Annotated[dict[str, Any], Depends(get_current_user)]
_ID = re.compile(r"[0-9a-f]{16}")
_COMMON = {"password", "expected_revision"}


def _tenant(user: dict) -> UUID:
    try:
        return UUID(str(user.get("tenant_id")))
    except ValueError:
        raise HTTPException(403, detail={"code": "human_admin_session_required"}) from None


def _authorized(user: dict) -> bool:
    return reauth._is_human_internal_admin(user) and bool(user.get("user_id"))


async def _read_body(request: Request, action: str) -> dict:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise store.KeyErrorResponse()
    data = bytearray()
    try:
        async for chunk in request.stream():
            if len(data) + len(chunk) > 16 * 1024:
                raise store.KeyErrorResponse()
            data.extend(chunk)
        body = json.loads(data.decode("utf-8"), object_pairs_hook=reauth._unique_fields)
    except Exception:
        raise store.KeyErrorResponse() from None
    allowed = _COMMON | {"confirm_affected_count", "activate_key_id"} if action == "mark_leaked" else _COMMON
    if not isinstance(body, dict) or body.keys() - allowed:
        raise store.KeyErrorResponse()
    password = body.get("password")
    if not isinstance(password, str) or not password.strip() or len(password) > reauth.MAX_PASSWORD_LEN:
        raise store.KeyErrorResponse()
    revision = body.get("expected_revision")
    if type(revision) is not int or revision < 1:
        raise store.KeyErrorResponse()
    if action == "mark_leaked":
        count = body.get("confirm_affected_count")
        if type(count) is not int or count < 0:
            raise store.KeyErrorResponse()
        if "activate_key_id" in body:
            replacement = body["activate_key_id"]
            if not isinstance(replacement, str) or not _ID.fullmatch(replacement):
                raise store.KeyErrorResponse()
    return body


@asynccontextmanager
async def _connection():
    try:
        async with get_pool().acquire() as conn:
            yield conn
    except store.KeyErrorResponse as exc:
        raise HTTPException(exc.status, detail=exc.detail) from None
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        raise HTTPException(503, detail={"code": store.UNAVAILABLE}) from None
    except Exception:
        raise HTTPException(503, detail={"code": store.UNAVAILABLE}) from None


@router.get("")
async def list_keys(current_user: User):
    if not _authorized(current_user):
        raise HTTPException(403, detail={"code": "human_admin_session_required"})
    _tenant(current_user)
    async with _connection() as conn:
        return await store.list_keys(conn)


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
            raise HTTPException(403, detail={"code": "human_admin_session_required"})
        async with _connection() as conn:
            body = await _read_body(request, action)
            password = body.pop("password")
            await reauth._reauthenticate(conn, dict(actor, secret_name="web_push_keys", action=action), password)
            if raw_id is not None:
                if not _ID.fullmatch(raw_id) or raw_id == password:
                    raise store.KeyErrorResponse()
                key_id = raw_id
            return await store.write_key(conn, audit=audit, body=body, key_id=key_id)
    except HTTPException as exc:
        # 변경 트랜잭션을 정리한 뒤 별도 커넥션에 거절 사유만 남긴다.
        async with _connection() as conn:
            await store.record_rejection(conn, audit=audit, key_id=key_id, reason=exc.detail["code"])
        raise exc from None


@router.post("/candidates", status_code=201)
async def create_candidate(request: Request, current_user: User):
    return await _write(request, current_user, "candidate")


@router.post("/{key_id}/activate")
async def activate(key_id: str, request: Request, current_user: User):
    return await _write(request, current_user, "activate", key_id)


@router.post("/{key_id}/mark-leaked")
async def mark_leaked(key_id: str, request: Request, current_user: User):
    return await _write(request, current_user, "mark_leaked", key_id)
