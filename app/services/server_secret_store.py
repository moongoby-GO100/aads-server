"""서버 런타임 비밀값 암호화 저장소 및 런타임 조회 서비스.

허용 목록(ALLOWED_SERVER_SECRETS)에 등록된 비밀값만 관리자 웹 세션에서 생성해
`server_runtime_secrets` 테이블에 Fernet 암호화하여 저장한다.
값·일부 값·길이·해시·암호문은 응답·로그·예외·감사 기록 어디에도 남기지 않는다.
"""
from __future__ import annotations

import os
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import structlog

from app.core.credential_vault import decrypt_value, encrypt_value

logger = structlog.get_logger(__name__)

GOAL_POLICY_DECISION_SIGNING_SECRET = "GOAL_POLICY_DECISION_SIGNING_SECRET"


@dataclass(frozen=True)
class ServerSecretSpec:
    name: str
    display_name: str
    min_bytes: int = 32
    generated_token_bytes: int = 32


# 허용 목록은 코드 상수로만 관리한다.
ALLOWED_SERVER_SECRETS: dict[str, ServerSecretSpec] = {
    GOAL_POLICY_DECISION_SIGNING_SECRET: ServerSecretSpec(
        name=GOAL_POLICY_DECISION_SIGNING_SECRET,
        display_name="배정 변경안 서명 키",
        min_bytes=32,
        generated_token_bytes=32,
    ),
}


class ServerSecretError(Exception):
    """비밀값 저장소 도메인 오류. 메시지에는 비밀값·암호문·비밀번호를 담지 않는다."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.message = message


def get_secret_spec(name: str) -> ServerSecretSpec | None:
    return ALLOWED_SERVER_SECRETS.get(str(name or "").strip())


def _env_has_secret(name: str) -> bool:
    return bool(os.getenv(name, ""))


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


@asynccontextmanager
async def _isolated_savepoint(conn: Any):
    """바깥 트랜잭션을 깨뜨리지 않도록 savepoint 로 격리한다."""
    tx = getattr(conn, "transaction", None)
    if callable(tx):
        async with tx():
            yield
    else:
        yield


async def record_audit(
    conn: Any,
    *,
    secret_name: str,
    action: str,
    outcome: str,
    actor_user_id: str | None = None,
    actor_email: str | None = None,
    actor_auth_type: str | None = None,
    reason: str | None = None,
    client_ip: str | None = None,
) -> None:
    """성공·거절 감사 이력을 남긴다. 값·암호문·비밀번호는 절대 받지 않는다."""
    if conn is None:
        return
    try:
        async with _isolated_savepoint(conn):
            await conn.execute(
                """
                INSERT INTO server_runtime_secret_audit_logs
                    (secret_name, action, outcome, actor_user_id, actor_email,
                     actor_auth_type, reason, client_ip)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """,
                str(secret_name or "")[:120],
                str(action or "")[:64],
                str(outcome or "")[:64],
                str(actor_user_id)[:120] if actor_user_id is not None else None,
                str(actor_email)[:254] if actor_email is not None else None,
                str(actor_auth_type)[:64] if actor_auth_type is not None else None,
                str(reason)[:120] if reason is not None else None,
                str(client_ip)[:64] if client_ip is not None else None,
            )
    except Exception as exc:  # noqa: BLE001 — 감사 기록 실패가 비밀값 노출이나 본 동작 중단을 부르지 않게 격리
        logger.warning(
            "server_runtime_secret_audit_failed",
            secret_name=str(secret_name or "")[:120],
            action=action,
            outcome=outcome,
            error_type=type(exc).__name__,
        )


async def list_server_secrets(conn: Any) -> list[dict[str, Any]]:
    """허용 목록 비밀값의 메타데이터만 반환한다. 값·길이·해시·암호문은 조회조차 하지 않는다."""
    names = list(ALLOWED_SERVER_SECRETS.keys())
    rows_by_name: dict[str, dict[str, Any]] = {}
    if conn is not None and names:
        try:
            async with _isolated_savepoint(conn):
                rows = await conn.fetch(
                    """
                    SELECT name, created_at
                      FROM server_runtime_secrets
                     WHERE name = ANY($1::text[])
                    """,
                    names,
                )
            for row in rows or []:
                rows_by_name[str(row["name"])] = dict(row)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "server_runtime_secret_list_failed",
                error_type=type(exc).__name__,
            )
            raise ServerSecretError(
                503,
                "server_secret_store_unavailable",
                "서버 비밀값 저장소를 조회할 수 없습니다.",
            ) from None

    items: list[dict[str, Any]] = []
    for spec in ALLOWED_SERVER_SECRETS.values():
        if _env_has_secret(spec.name):
            items.append(
                {
                    "name": spec.name,
                    "display_name": spec.display_name,
                    "configured": True,
                    "source": "env",
                    "created_at": None,
                }
            )
        elif spec.name in rows_by_name:
            items.append(
                {
                    "name": spec.name,
                    "display_name": spec.display_name,
                    "configured": True,
                    "source": "vault",
                    "created_at": _iso(rows_by_name[spec.name].get("created_at")),
                }
            )
        else:
            items.append(
                {
                    "name": spec.name,
                    "display_name": spec.display_name,
                    "configured": False,
                    "source": "none",
                    "created_at": None,
                }
            )
    return items


async def generate_server_secret(
    conn: Any,
    *,
    name: str,
    actor_user_id: str,
    actor_email: str,
    actor_auth_type: str,
    client_ip: str | None = None,
) -> dict[str, Any]:
    """허용 목록 비밀값을 서버 난수로 생성해 암호화 저장한다. 덮어쓰지 않는다."""
    spec = get_secret_spec(name)
    if spec is None:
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
        raise ServerSecretError(404, "secret_not_found", "허용 목록에 없는 비밀값입니다.")

    if _env_has_secret(spec.name):
        await record_audit(
            conn,
            secret_name=spec.name,
            action="generate",
            outcome="rejected",
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            actor_auth_type=actor_auth_type,
            reason="already_configured_in_env",
            client_ip=client_ip,
        )
        raise ServerSecretError(
            409,
            "secret_already_configured",
            "이미 환경변수로 설정된 비밀값입니다.",
        )

    raw_secret = secrets.token_urlsafe(max(spec.generated_token_bytes, spec.min_bytes))
    try:
        encrypted_value = encrypt_value(raw_secret)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "server_runtime_secret_encrypt_failed",
            secret_name=spec.name,
            error_type=type(exc).__name__,
        )
        await record_audit(
            conn,
            secret_name=spec.name,
            action="generate",
            outcome="rejected",
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            actor_auth_type=actor_auth_type,
            reason="encrypt_failed",
            client_ip=client_ip,
        )
        raise ServerSecretError(
            503,
            "server_secret_store_unavailable",
            "비밀값을 암호화할 수 없습니다.",
        ) from None
    finally:
        del raw_secret

    try:
        row = await conn.fetchrow(
            """
            INSERT INTO server_runtime_secrets (name, encrypted_value, created_by)
            VALUES ($1, $2, $3)
            ON CONFLICT (name) DO NOTHING
            RETURNING name, created_at
            """,
            spec.name,
            encrypted_value,
            str(actor_user_id),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "server_runtime_secret_insert_failed",
            secret_name=spec.name,
            error_type=type(exc).__name__,
        )
        await record_audit(
            conn,
            secret_name=spec.name,
            action="generate",
            outcome="rejected",
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            actor_auth_type=actor_auth_type,
            reason="storage_error",
            client_ip=client_ip,
        )
        raise ServerSecretError(
            503,
            "server_secret_store_unavailable",
            "서버 비밀값 저장소에 기록할 수 없습니다.",
        ) from None
    finally:
        del encrypted_value

    if not row:
        await record_audit(
            conn,
            secret_name=spec.name,
            action="generate",
            outcome="rejected",
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            actor_auth_type=actor_auth_type,
            reason="already_exists",
            client_ip=client_ip,
        )
        raise ServerSecretError(
            409,
            "secret_already_configured",
            "이미 저장소에 생성된 비밀값입니다.",
        )

    await record_audit(
        conn,
        secret_name=spec.name,
        action="generate",
        outcome="created",
        actor_user_id=actor_user_id,
        actor_email=actor_email,
        actor_auth_type=actor_auth_type,
        reason="generated",
        client_ip=client_ip,
    )
    logger.info(
        "server_runtime_secret_generated",
        secret_name=spec.name,
        actor_user_id=str(actor_user_id),
    )
    return {
        "name": spec.name,
        "display_name": spec.display_name,
        "configured": True,
        "source": "vault",
        "created_at": _iso(row["created_at"]),
    }


async def resolve_runtime_secret_bytes(
    conn: Any,
    name: str,
) -> tuple[bytes, str]:
    """환경변수 우선 → 암호화 저장소 순으로 비밀값을 읽는다.

    - 이미 잡고 있는 `conn` 만 사용하며 새 연결을 얻지 않는다.
    - 테이블 없음·조회 오류·복호화 실패는 savepoint 로 격리하고 `(b"", "none")` 반환.
    - '없음' 결과는 캐시하지 않는다(blue/green 무재시작 즉시 반영).
    """
    spec = get_secret_spec(name)
    if spec is None:
        return b"", "none"

    env_val = os.getenv(spec.name, "")
    if env_val:
        return env_val.encode("utf-8"), "env"

    if conn is None:
        return b"", "none"

    try:
        async with _isolated_savepoint(conn):
            row = await conn.fetchrow(
                "SELECT encrypted_value FROM server_runtime_secrets WHERE name = $1",
                spec.name,
            )
    except Exception as exc:  # noqa: BLE001 — 테이블 없음 등 조회 실패가 바깥 트랜잭션을 깨뜨리지 않음
        logger.warning(
            "server_runtime_secret_read_failed",
            secret_name=spec.name,
            error_type=type(exc).__name__,
        )
        return b"", "none"

    if not row:
        return b"", "none"

    ciphertext = row.get("encrypted_value") if isinstance(row, dict) else row["encrypted_value"]
    if not ciphertext:
        return b"", "none"

    try:
        plaintext = decrypt_value(str(ciphertext))
    except Exception as exc:  # noqa: BLE001 — 복호화 실패는 키 없음으로 처리, 값/암호문 미기록
        logger.warning(
            "server_runtime_secret_decrypt_failed",
            secret_name=spec.name,
            error_type=type(exc).__name__,
        )
        return b"", "none"

    if not plaintext:
        return b"", "none"

    return plaintext.encode("utf-8"), "vault"
