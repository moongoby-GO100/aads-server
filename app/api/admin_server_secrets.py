"""관리자 전용 서버 런타임 비밀값 저장소 API (/api/v1/admin/server-secrets).

- 조회(GET)와 생성(POST /{name}/generate)만 제공한다(교체·삭제 API 없음).
- 생성은 human_session + is_internal_admin + 본인 비밀번호 재입력 검증이 모두 필요하다.
- 응답·오류·로그·감사 기록 어디에도 비밀값·암호문·비밀번호를 남기지 않는다.
"""
from __future__ import annotations

import os
import time
from collections import deque
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from app.auth import (
    authenticate_saas_user,
    check_admin_credentials,
    get_current_user,
)
from app.core.db_pool import get_pool
from app.services.server_secret_store import (
    ServerSecretError,
    generate_server_secret,
    get_secret_spec,
    list_server_secrets,
    record_audit,
)

router = APIRouter(prefix="/admin/server-secrets", tags=["admin-server-secrets"])

DEFAULT_REAUTH_MAX_ATTEMPTS = 5
DEFAULT_REAUTH_WINDOW_SECONDS = 300
MAX_PASSWORD_LEN = 2000

_clock = time.monotonic
_failed_attempts: dict[str, deque[float]] = {}


class ServerSecretGenerateIn(BaseModel):
    """느슨한 모델 — 검증 실패(422)가 입력값(비밀번호)을 응답에 되돌려 주지 않게 직접 검증한다."""

    password: Any = None


def _reauth_max_attempts() -> int:
    try:
        return max(1, int(os.getenv("SERVER_SECRET_REAUTH_MAX_ATTEMPTS", str(DEFAULT_REAUTH_MAX_ATTEMPTS))))
    except ValueError:
        return DEFAULT_REAUTH_MAX_ATTEMPTS


def _reauth_window_seconds() -> int:
    try:
        return max(1, int(os.getenv("SERVER_SECRET_REAUTH_WINDOW_SECONDS", str(DEFAULT_REAUTH_WINDOW_SECONDS))))
    except ValueError:
        return DEFAULT_REAUTH_WINDOW_SECONDS


def reset_reauth_rate_limit() -> None:
    """테스트 격리용 재인증 시도 제한 초기화."""
    _failed_attempts.clear()


def _prune_attempts(key: str, now: float, window: int) -> deque[float]:
    bucket = _failed_attempts.get(key)
    if bucket is None:
        return deque()
    cutoff = now - window
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()
    if not bucket:
        _failed_attempts.pop(key, None)
    return bucket


def _check_rate_limit(key: str) -> int | None:
    now = _clock()
    window = _reauth_window_seconds()
    max_attempts = _reauth_max_attempts()
    bucket = _prune_attempts(key, now, window)
    if len(bucket) >= max_attempts:
        retry_after = max(1, int(window - (now - bucket[0])) + 1)
        return retry_after
    return None


def _reserve_attempt(key: str) -> None:
    now = _clock()
    window = _reauth_window_seconds()
    bucket = _prune_attempts(key, now, window)
    bucket.append(now)
    _failed_attempts[key] = bucket


def _release_attempt(key: str) -> None:
    bucket = _failed_attempts.get(key)
    if bucket:
        bucket.pop()
    if not bucket:
        _failed_attempts.pop(key, None)


def _is_human_internal_admin(current_user: dict[str, Any]) -> bool:
    return (
        current_user.get("auth_type") == "human_session"
        and bool(current_user.get("is_internal_admin"))
    )


def _client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for") or request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64] or None
    if request.client and request.client.host:
        return str(request.client.host)[:64]
    return None


async def _verify_own_password(email: str, password: str) -> bool:
    """토큰 본인 이메일과 재입력 비밀번호를 기존 인증 경로로 검증한다."""
    normalized_email = str(email or "").strip()
    if not normalized_email or not password:
        return False
    if check_admin_credentials(normalized_email, password):
        return True
    saas_user = await authenticate_saas_user(normalized_email, password)
    if not saas_user:
        return False
    return str(saas_user.get("email") or "").strip().lower() == normalized_email.lower()


@router.get("")
async def api_list_server_secrets(
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    if not _is_human_internal_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "human_admin_session_required",
                "message": "관리자 웹 세션으로만 조회할 수 있습니다.",
            },
        )
    pool = get_pool()
    async with pool.acquire() as conn:
        try:
            items = await list_server_secrets(conn)
        except ServerSecretError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message},
            ) from None
    return {"secrets": items}


@router.post("/{name}/generate", status_code=status.HTTP_201_CREATED)
async def api_generate_server_secret(
    name: str,
    body: ServerSecretGenerateIn,
    request: Request,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    actor_user_id = str(current_user.get("user_id") or "")
    actor_email = str(current_user.get("email") or "").strip()
    actor_auth_type = str(current_user.get("auth_type") or "service")
    client_ip = _client_ip(request)

    pool = get_pool()
    async with pool.acquire() as conn:
        if not _is_human_internal_admin(current_user):
            await record_audit(
                conn,
                secret_name=name,
                action="generate",
                outcome="rejected",
                actor_user_id=actor_user_id,
                actor_email=actor_email,
                actor_auth_type=actor_auth_type,
                reason="human_admin_session_required",
                client_ip=client_ip,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "human_admin_session_required",
                    "message": "관리자 웹 세션으로만 비밀값을 생성할 수 있습니다.",
                },
            )

        if get_secret_spec(name) is None:
            await record_audit(
                conn,
                secret_name=name,
                action="generate",
                outcome="rejected",
                actor_user_id=actor_user_id,
                actor_email=actor_email,
                actor_auth_type=actor_auth_type,
                reason="secret_not_found",
                client_ip=client_ip,
            )
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "code": "secret_not_found",
                    "message": "허용 목록에 없는 비밀값입니다.",
                },
            )

        if not isinstance(body.password, str) or not body.password.strip() or len(body.password) > MAX_PASSWORD_LEN:
            await record_audit(
                conn,
                secret_name=name,
                action="generate",
                outcome="rejected",
                actor_user_id=actor_user_id,
                actor_email=actor_email,
                actor_auth_type=actor_auth_type,
                reason="password_required",
                client_ip=client_ip,
            )
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "password_required",
                    "message": "비밀번호를 입력해 주세요.",
                },
            )

        rate_key = f"{actor_email.lower()}|{actor_user_id}"
        retry_after = _check_rate_limit(rate_key)
        if retry_after is not None:
            await record_audit(
                conn,
                secret_name=name,
                action="generate",
                outcome="rejected",
                actor_user_id=actor_user_id,
                actor_email=actor_email,
                actor_auth_type=actor_auth_type,
                reason="too_many_attempts",
                client_ip=client_ip,
            )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "code": "too_many_attempts",
                    "message": "비밀번호 재확인 시도 횟수를 초과했습니다. 잠시 후 다시 시도해 주세요.",
                },
                headers={"Retry-After": str(retry_after)},
            )

        # 검증을 기다리는 동안 들어온 동시 요청도 세도록 먼저 차감하고 성공하면 되돌린다.
        _reserve_attempt(rate_key)
        password_ok = await _verify_own_password(actor_email, body.password)
        if not password_ok:
            await record_audit(
                conn,
                secret_name=name,
                action="generate",
                outcome="rejected",
                actor_user_id=actor_user_id,
                actor_email=actor_email,
                actor_auth_type=actor_auth_type,
                reason="invalid_password",
                client_ip=client_ip,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "invalid_password",
                    "message": "비밀번호가 올바르지 않습니다.",
                },
            )

        _release_attempt(rate_key)

        try:
            created = await generate_server_secret(
                conn,
                name=name,
                actor_user_id=actor_user_id,
                actor_email=actor_email,
                actor_auth_type=actor_auth_type,
                client_ip=client_ip,
            )
        except ServerSecretError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message},
            ) from None

    return {"secret": created}
