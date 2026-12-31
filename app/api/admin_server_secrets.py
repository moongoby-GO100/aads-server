"""관리자 전용 서버 런타임 비밀값 저장소 API (/api/v1/admin/server-secrets).

- 런타임 비밀값 조회·생성과 Claude 개발자 키의 별도 상태 조회·신규 보관을 제공한다.
- 쓰기는 human_session + is_internal_admin + 본인 비밀번호 재입력 검증이 모두 필요하다.
- 응답·오류·로그·감사 기록 어디에도 비밀값·암호문·비밀번호를 남기지 않는다.
"""
from __future__ import annotations

import json
import os
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from app.auth import (
    authenticate_saas_user,
    check_admin_credentials,
    get_current_user,
)
from app.core.db_pool import get_pool
from app.services.server_secret_store import (
    CLAUDE_API_KEY_STAGED,
    ServerSecretError,
    generate_server_secret,
    get_claude_api_key_status,
    get_secret_spec,
    is_claude_api_key,
    list_server_secrets,
    record_audit,
    stage_claude_api_key,
)

router = APIRouter(prefix="/admin/server-secrets", tags=["admin-server-secrets"])
_current_user = Depends(get_current_user)

DEFAULT_REAUTH_MAX_ATTEMPTS = 5
DEFAULT_REAUTH_WINDOW_SECONDS = 300
MAX_PASSWORD_LEN = 2000
MAX_CLAUDE_REQUEST_BYTES = 16 * 1024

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


def _audit_actor(request: Request, current_user: dict[str, Any]) -> dict[str, Any]:
    return {
        "actor_user_id": str(current_user.get("user_id") or ""),
        "actor_email": str(current_user.get("email") or "").strip(),
        "actor_auth_type": str(current_user.get("auth_type") or "service"),
        "client_ip": _client_ip(request),
    }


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


async def _reauthenticate(conn: Any, audit: dict[str, Any], password: Any) -> None:
    """같은 사용자의 실패 횟수 조회부터 실패 감사 커밋까지 같은 세션에서 직렬화한다."""
    actor_id = audit["actor_user_id"][:120]
    try:
        locked = await conn.fetchval(
            "SELECT pg_try_advisory_lock(hashtextextended('server-secret-reauth:' || $1::text, 0))",
            actor_id,
        )
        if not locked:
            await record_audit(conn, **audit, outcome="rejected", reason="reauth_in_progress", strict=True)
            raise HTTPException(429, detail={"code": "reauth_in_progress"}, headers={"Retry-After": "1"})
        try:
            await _reauthenticate_locked(conn, audit, password, actor_id)
        finally:
            released = await conn.fetchval(
                "SELECT pg_advisory_unlock(hashtextextended('server-secret-reauth:' || $1::text, 0))",
                actor_id,
            )
            if not released:
                raise RuntimeError("reauth_unlock_failed")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, detail={"code": "server_secret_store_unavailable"}) from None


async def _reauthenticate_locked(
    conn: Any, audit: dict[str, Any], password: Any, actor_id: str,
) -> None:
    actor_email = audit["actor_email"]
    actor_user_id = audit["actor_user_id"]
    if not isinstance(password, str) or not password.strip() or len(password) > MAX_PASSWORD_LEN:
        await record_audit(conn, **audit, strict=True, outcome="rejected", reason="password_required")
        raise HTTPException(
            status_code=422,
            detail={
                "code": "password_required",
                "message": "비밀번호를 입력해 주세요.",
            },
        )

    rate_key = f"{actor_email.lower()}|{actor_user_id}"
    retry_after = _check_rate_limit(rate_key)
    window = _reauth_window_seconds()
    failures = await conn.fetchval(
        """
        SELECT count(*) FROM server_runtime_secret_audit_logs
         WHERE actor_user_id = $1 AND reason = 'invalid_password'
           AND created_at > clock_timestamp() - $2::int * interval '1 second'
        """,
        actor_id, window,
    )
    if failures >= _reauth_max_attempts() and retry_after is None:
        retry_after = window
    if retry_after is not None:
        await record_audit(conn, **audit, strict=True, outcome="rejected", reason="too_many_attempts")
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
    try:
        password_ok = await _verify_own_password(actor_email, password)
    except Exception:  # noqa: BLE001 — 인증 예외에서 비밀번호가 유출되지 않도록 거부
        password_ok = False
    if not password_ok:
        await record_audit(conn, **audit, strict=True, outcome="rejected", reason="invalid_password")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "invalid_password",
                "message": "비밀번호가 올바르지 않습니다.",
            },
        )

    _release_attempt(rate_key)


@router.get("")
async def api_list_server_secrets(
    current_user: dict[str, Any] = _current_user,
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


@asynccontextmanager
async def _claude_connection():
    """풀 획득·반납 오류도 내부 예외 메시지 없이 처리한다."""
    try:
        async with get_pool().acquire() as conn:
            yield conn
    except HTTPException:
        raise
    except ServerSecretError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from None
    except Exception:  # noqa: BLE001 — 저장소 예외의 원문을 전달하지 않는다.
        raise HTTPException(
            status_code=503,
            detail={
                "code": "server_secret_store_unavailable",
                "message": "서버 비밀값 저장소를 사용할 수 없습니다.",
            },
        ) from None


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate_field")
    return fields


async def _read_claude_body(request: Request) -> dict[str, Any]:
    """FastAPI의 422 응답에 원본 입력이 포함되지 않게 제한된 JSON만 직접 읽는다."""
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type != "application/json":
        return {}
    data = bytearray()
    try:
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_CLAUDE_REQUEST_BYTES:
                return {}
            data.extend(chunk)
        body = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
    except Exception:  # noqa: BLE001 — 파싱 및 스트림 오류에서 원본 본문을 노출하지 않는다.
        return {}
    if not isinstance(body, dict) or body.keys() - {"api_key", "password"}:
        return {}
    return body


@router.get("/claude-api-key")
async def api_get_claude_api_key_status(
    current_user: Annotated[dict[str, Any], _current_user],
) -> dict[str, Any]:
    if not _is_human_internal_admin(current_user):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "human_admin_session_required",
                "message": "관리자 웹 세션으로만 조회할 수 있습니다.",
            },
        )
    async with _claude_connection() as conn:
        return await get_claude_api_key_status(conn)


@router.post("/claude-api-key")
async def api_stage_claude_api_key(
    request: Request,
    current_user: Annotated[dict[str, Any], _current_user],
) -> dict[str, Any]:
    actor = _audit_actor(request, current_user)
    audit = dict(actor, secret_name=CLAUDE_API_KEY_STAGED, action="stage")
    if not _is_human_internal_admin(current_user) or not actor["actor_user_id"]:
        async with _claude_connection() as conn:
            await record_audit(conn, **audit, outcome="rejected", reason="human_admin_session_required")
        raise HTTPException(
            status_code=403,
            detail={
                "code": "human_admin_session_required",
                "message": "관리자 웹 세션으로만 API 키를 보관할 수 있습니다.",
            },
        )

    # 느린 요청 본문을 읽는 동안 DB 연결을 점유하지 않는다.
    body = await _read_claude_body(request)
    async with _claude_connection() as conn:
        await _reauthenticate(conn, audit, body.get("password"))
        api_key = body.get("api_key")
        if not is_claude_api_key(api_key):
            await record_audit(conn, **audit, outcome="rejected", reason="invalid_api_key")
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_api_key", "message": "Claude 개발자 API 키 형식을 확인해 주세요."},
            )
        return await stage_claude_api_key(conn, api_key=api_key, **actor)


@router.post("/{name}/generate", status_code=status.HTTP_201_CREATED)
async def api_generate_server_secret(
    name: str,
    body: ServerSecretGenerateIn,
    request: Request,
    current_user: dict[str, Any] = _current_user,
) -> dict[str, Any]:
    actor = _audit_actor(request, current_user)
    audit = dict(actor, secret_name=name, action="generate")

    pool = get_pool()
    async with pool.acquire() as conn:
        if not _is_human_internal_admin(current_user):
            await record_audit(conn, **audit, outcome="rejected", reason="human_admin_session_required")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "human_admin_session_required",
                    "message": "관리자 웹 세션으로만 비밀값을 생성할 수 있습니다.",
                },
            )

        if get_secret_spec(name) is None:
            await record_audit(conn, **audit, outcome="rejected", reason="secret_not_found")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "code": "secret_not_found",
                    "message": "허용 목록에 없는 비밀값입니다.",
                },
            )

        await _reauthenticate(conn, audit, body.password)

        try:
            created = await generate_server_secret(conn, name=name, **actor)
        except ServerSecretError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message},
            ) from None

    return {"secret": created}
