"""LLM API 키 관리 API — llm_api_keys 테이블 CRUD + 레지스트리 동기화."""
from __future__ import annotations

import logging
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import asyncpg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from app.auth import require_internal_admin
from app.core.claude_slots import (
    CLAUDE_SLOTS,
    KEY_NAME_TO_SLOT,
    SLOT_EXPECTED_ACCOUNTS,
    STRICT_LOGIN_SLOTS,
    key_name_for_slot,
)
from app.core.credential_vault import decrypt_value, encrypt_value
from app.core.db_pool import get_pool
from app.core.llm_key_provider import invalidate_key_cache, key_unavailable_reason
from app.services import slot_projects, subscription_slots
from app.services.model_registry import append_key_audit_log, invalidate_registry_cache, normalize_provider, sync_model_registry

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/llm-keys",
    tags=["llm-keys"],
    dependencies=[Depends(require_internal_admin)],
)


class LlmKeyCreate(BaseModel):
    provider: str
    key_name: str
    value: str
    label: str = ""
    priority: int = Field(1, ge=1)
    notes: str = ""
    is_active: bool = True

    @field_validator("provider")
    @classmethod
    def validate_provider(cls, value: str) -> str:
        normalized = normalize_provider(value)
        if not normalized:
            raise ValueError("provider is required")
        return normalized

    @field_validator("key_name")
    @classmethod
    def validate_key_name(cls, value: str) -> str:
        key_name = (value or "").strip()
        if not key_name:
            raise ValueError("key_name is required")
        return key_name

    @field_validator("value")
    @classmethod
    def validate_value(cls, value: str) -> str:
        if not (value or "").strip():
            raise ValueError("value is required")
        return value.strip()


class LlmKeyUpdate(BaseModel):
    value: str | None = None
    label: str | None = None
    priority: int | None = Field(None, ge=1)
    is_active: bool | None = None
    notes: str | None = None
    provider: str | None = None

    @field_validator("provider")
    @classmethod
    def validate_provider(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = normalize_provider(value)
        if not normalized:
            raise ValueError("provider is required")
        return normalized


class LlmKeyEnabled(BaseModel):
    enabled: bool
    reason: str | None = Field(None, max_length=500)


MANUAL_DISABLE_ACTOR = subscription_slots.ACTOR
MANUAL_DISABLED_DETAIL = (
    "Manually disabled by CEO — use POST /llm-keys/{key_id}/enabled to turn it back on"
)


def _mask(val: str) -> str:
    if len(val) <= 8:
        return "****"
    return val[:4] + "****" + val[-4:]


def _display_value(row) -> str:
    if normalize_provider(row["provider"]) in SUBSCRIPTION_PROVIDERS:
        return "****"
    try:
        return _mask(decrypt_value(row["encrypted_value"]))
    except Exception:
        return "****"


async def _validate_priority(
    conn: asyncpg.Connection,
    *,
    provider: str,
    priority: int,
    is_active: bool,
    key_id: int | None = None,
) -> None:
    if not is_active:
        return
    row = await conn.fetchrow(
        """
        SELECT id, key_name
        FROM llm_api_keys
        WHERE provider = $1
          AND priority = $2
          AND is_active = TRUE
          AND ($3::int IS NULL OR id <> $3)
        LIMIT 1
        """,
        provider,
        priority,
        key_id,
    )
    if row:
        raise HTTPException(
            status_code=409,
            detail=f"Active priority conflict: {provider} priority {priority} already used by {row['key_name']}",
        )


async def _run_registry_sync(reason: str) -> dict[str, Any] | None:
    invalidate_key_cache()
    invalidate_registry_cache()
    try:
        return await sync_model_registry(triggered_by="llm_keys_api", reason=reason)
    except Exception:
        logger.exception("llm_keys.registry_sync_failed", extra={"reason": reason})
        return {"ok": False, "error": "sync_failed"}


@router.get("")
async def list_llm_keys() -> list[dict[str, Any]]:
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, provider, key_name, encrypted_value, label, priority,
                   is_active, rate_limited_until, last_used_at, last_verified_at,
                   created_at, updated_at, notes, manual_disabled
            FROM llm_api_keys
            ORDER BY provider, priority, id
            """
        )
    result = []
    for row in rows:
        masked = _display_value(row)
        result.append(
            {
                "id": row["id"],
                "provider": normalize_provider(row["provider"]),
                "key_name": row["key_name"],
                "masked_value": masked,
                "label": row["label"],
                "priority": row["priority"],
                "is_active": row["is_active"],
                "key_unavailable_reason": key_unavailable_reason(row),
                "rate_limited_until": row["rate_limited_until"].isoformat() if row["rate_limited_until"] else None,
                "last_used_at": row["last_used_at"].isoformat() if row["last_used_at"] else None,
                "last_verified_at": row["last_verified_at"].isoformat() if row["last_verified_at"] else None,
                "created_at": row["created_at"].isoformat() if row["created_at"] else None,
                "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
                "notes": row["notes"],
            }
        )
    return result


@router.get("/codex-usage")
async def codex_usage() -> dict[str, Any]:
    """코덱스 계정별 사용량. 대시보드 '코덱스 사용량' 카드의 데이터원이다.

    ChatGPT 구독 인증이라 API 청구 대시보드가 없고 CLI 에도 usage 서브커맨드가
    없다. 사용량 원본은 호스트의 rollout 파일이고, scripts/codex_usage.py 가
    10분마다 긁어 codex_usage_snapshots 에 올린다. 여기서는 그 표만 읽는다.
    설계: aads-docs/docs/PRD-LLM-ACCOUNT-RUNTIME-BINDING-v1.0.md
    """
    from app.services.model_registry import clear_expired_rate_limits

    await clear_expired_rate_limits()
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT k.key_name, k.label, k.priority, k.is_active, k.manual_disabled, k.rate_limited_until,
                   s.used_percent, s.window_minutes, s.resets_at, s.snapshot_at,
                   s.ok_72h, s.limit_72h, s.sessions, s.collected_at
            FROM llm_api_keys k
            LEFT JOIN codex_usage_snapshots s ON s.key_name = k.key_name
            WHERE k.provider = 'codex'
            ORDER BY k.priority, k.id
            """
        )

    now = datetime.now(timezone.utc)
    accounts: list[dict[str, Any]] = []
    for row in rows:
        limited_until = row["rate_limited_until"]
        limited = bool(limited_until and limited_until > now)
        # 스냅샷이 얼마나 낡았는지는 반드시 같이 준다. 한도에 걸린 호출은 사용률을
        # 갱신해주지 않아, 숫자만 보면 남아 있는 것처럼 오해한다.
        age_hours = round((now - row["snapshot_at"]).total_seconds() / 3600, 1) if row["snapshot_at"] else None
        accounts.append(
            {
                "key_name": row["key_name"],
                "label": row["label"],
                "priority": row["priority"],
                "is_active": row["is_active"],
                "key_unavailable_reason": key_unavailable_reason(row),
                "rate_limited": limited,
                "rate_limited_until": limited_until.isoformat() if limited_until else None,
                "used_percent": float(row["used_percent"]) if row["used_percent"] is not None else None,
                "window_minutes": row["window_minutes"],
                "resets_at": row["resets_at"].isoformat() if row["resets_at"] else None,
                "snapshot_age_hours": age_hours,
                "ok_72h": row["ok_72h"] or 0,
                "limit_72h": row["limit_72h"] or 0,
                "sessions": row["sessions"] or 0,
                "collected_at": row["collected_at"].isoformat() if row["collected_at"] else None,
                "has_snapshot": row["collected_at"] is not None,
            }
        )

    usable = [a for a in accounts if a["is_active"] and not a["rate_limited"]]
    return {
        "accounts": accounts,
        "usable_count": len(usable),
        "total_count": len(accounts),
        "collected_at": max(
            (a["collected_at"] for a in accounts if a["collected_at"]), default=None
        ),
    }


async def _relay_call(method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """릴레이(호스트 프로세스)로 넘긴다.

    자격증명 파일은 호스트에 있고 이 컨테이너에는 마운트돼 있지 않다. CLI 를
    띄울 수 있는 것은 호스트에서 도는 릴레이뿐이라, 재로그인은 전부 프록시다.
    경로/시크릿 규약은 app/api/ops.py 의 codex-usage 프록시와 같게 맞춘다.
    """
    import httpx

    from app.api.ops import _CLAUDE_RELAY_URL, _load_relay_secret

    # AGY auth runs separately from in-flight relay/model calls.
    agy_login = (path == "/account-login" and (payload or {}).get("target") == "antigravity:host") or path.startswith("/account-login/agy-")
    relay_url = _CLAUDE_RELAY_URL
    if agy_login:
        from urllib.parse import urlsplit
        relay_url = f"http://{urlsplit(_CLAUDE_RELAY_URL).hostname}:8206"
    headers: dict[str, str] = {}
    secret = _load_relay_secret()
    if secret:
        headers["X-Claude-Relay-Secret"] = secret
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=2.0)) as client:
            resp = await client.request(method, f"{relay_url}{path}",
                                        headers=headers, json=payload)
    except httpx.HTTPError:
        raise HTTPException(status_code=503, detail="릴레이에 닿지 못했다") from None
    try:
        body = resp.json()
    except ValueError:
        raise HTTPException(status_code=502, detail="릴레이 응답을 읽을 수 없다") from None
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail="릴레이 요청 실패")
    return body


async def _agy_usage_binding() -> dict[str, Any] | None:
    """A separate read-only host service keeps quota polling off model leases."""
    import httpx
    from urllib.parse import urlsplit
    from app.api.ops import _CLAUDE_RELAY_URL, _load_relay_secret
    host = urlsplit(_CLAUDE_RELAY_URL).hostname
    if not host:
        return None
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(1.0, connect=.3), trust_env=False) as client:
            response = await client.get(f"http://{host}:8206/usage", headers={
                "X-Claude-Relay-Secret": _load_relay_secret()})
            response.raise_for_status()
            binding = response.json()
            if isinstance(binding, dict) and binding.get("target") == ANTIGRAVITY_BINDING_KEY:
                return binding
    except (httpx.HTTPError, ValueError):
        pass
    return None


class AccountLoginStart(BaseModel):
    # 'codex:<KEY_NAME>' 또는 'claude:<slot 번호>'
    target: str


class AccountLoginCode(BaseModel):
    code: str


# 구독 OAuth 로 붙는 provider. 이쪽은 키를 붙여넣어 등록할 수 없다 — access 토큰만
# 넣으면 약 8시간 뒤 401 로 죽는다(2026-09-15 ANTHROPIC_AUTH_TOKEN_3 사고).
# antigravity(Google 구독)는 DB 행 없이 호스트 agy 로그인만 있어 overview 가 합성한다.
SUBSCRIPTION_PROVIDERS = ("anthropic", "codex", "antigravity")
ANTIGRAVITY_BINDING_KEY = "antigravity:host"

# 드롭다운에 정식 이름으로만 노출할 provider. 별칭(claude/google/dashscope…)은 감춘다.
CANONICAL_PROVIDERS = (
    "anthropic", "codex", "openai", "gemini", "groq", "deepseek", "openrouter",
    "qwen", "kimi", "minimax", "litellm", "cerebras", "together", "mistral",
    "nvidia", "sambanova", "huggingface", "tavily", "kling",
)


def _fingerprint(value: str) -> str:
    """값 비교용 지문. 평문은 어디에도 남기지 않는다 (R-KEY)."""
    import hashlib

    return hashlib.sha256(value.encode()).hexdigest()[:12]


def _usage_windows(provider: str, row: Any, slot_row: dict[str, Any] | None) -> list[dict[str, Any]]:
    """계정의 한도 창을 창 길이와 함께 돌려준다.

    두 provider 의 창 구성이 다르다 — 코덱스는 주간(10080분) 하나, 클로드는
    5시간(300분)과 주간을 같이 쓴다. 화면이 'primary/secondary' 라는 이름으로
    추측하면 안 된다. 코덱스의 primary 는 주간이고 클로드의 primary 는 5시간이라,
    같은 이름이 다른 창을 가리킨다. 그래서 window_minutes 를 붙여 내려준다.
    """
    out: list[dict[str, Any]] = []
    if provider == "anthropic":
        for key in ("primary", "secondary"):
            win = (slot_row or {}).get(key) or {}
            if win.get("used_percent") is None:
                continue
            out.append({
                "window_minutes": win.get("window_minutes"),
                "used_percent": float(win["used_percent"]),
                "resets_at": win.get("resets_at"),
            })
        return out

    if row["used_percent"] is not None:
        window_minutes = 10080
        used_percent = float(row["used_percent"])
        resets_at = row["resets_at"]
        if resets_at and resets_at <= datetime.now(timezone.utc):
            used_percent = 0.0
            resets_at = resets_at + timedelta(minutes=window_minutes)
        out.append({
            "window_minutes": window_minutes,
            "used_percent": used_percent,
            "resets_at": resets_at.isoformat() if resets_at else None,
        })
    return out


def _account_state(row: Any, binding: dict[str, Any] | None, now: datetime) -> str:
    """행 하나의 상태를 서버가 정한다. 화면은 색만 칠한다."""
    if row["manual_disabled"] or not row["is_active"]:
        return "inactive"
    if binding is None:
        return "unknown"          # 릴레이 무응답 — 등록 정보는 살리고 상태만 비운다
    if binding.get("needs_login"):
        return "needs_login"
    limited = row["rate_limited_until"]
    if limited and limited > now:
        return "rate_limited"
    return "ok"


def _needs_login_detail(binding: dict[str, Any] | None) -> dict[str, Any]:
    """'재로그인 필요' 사유와 만료 시각. 화면이 '(토큰 만료 MM/DD HH:MM)' 으로 그린다.

    시각은 KST 로 말아 label 에 담는다 — 화면은 그대로 붙이면 된다.
    """
    binding = binding or {}
    reason = binding.get("reason") if binding.get("needs_login") else None
    expires_at = binding.get("expires_at")
    label = None
    if binding.get("needs_login"):
        label = "재로그인 필요"
        if reason == "token_expired" and expires_at:
            try:
                kst = datetime.fromisoformat(str(expires_at)).astimezone(timezone(timedelta(hours=9)))
                label += f"(토큰 만료 {kst:%m/%d %H:%M})"
            except ValueError:
                label += "(토큰 만료)"
        elif reason == "token_expired":
            label += "(토큰 만료)"
        elif reason in ("refresh_missing", "credential_missing"):
            label += "(갱신 토큰 없음)"
        elif reason == "account_mismatch":
            label += "(계정 불일치)"
    return {
        "needs_login_reason": reason,
        "credential_expires_at": expires_at,
        "refresh_failures": int(binding.get("refresh_failures") or 0),
        "needs_login_label": label,
    }


_ACCOUNT_EMAIL_RE = subscription_slots.ACCOUNT_EMAIL_RE


def _binding_account_mismatch(label: str | None, binding: dict[str, Any] | None) -> bool:
    """Whether a Claude slot is authenticated as a different labelled account.

    Labels are display text, so only an explicit full email is enforced.  Labels such
    as ``jinah-biseo(244)`` remain valid and do not become false mismatches.
    """
    if not binding:
        return False
    expected_match = _ACCOUNT_EMAIL_RE.search(str(label or ""))
    actual = str(binding.get("actual_account") or "").strip().lower()
    return bool(expected_match and actual and expected_match.group(0).lower() != actual)


def _anthropic_slot_map(records: list[dict[str, Any]]) -> dict[str, str]:
    """Build the account-to-slot map from the relay's canonical slot metadata.

    Priority is mutable (automatic/manual primary selection), while a Claude OAuth
    slot is permanently identified by ``auth_provider``.  Deriving slot numbers
    from priority therefore attaches another account's usage after every reorder.
    """
    return {
        str(record["key_name"]): f"slot{record['slot']}"
        for record in records
        if record.get("key_name") and record.get("slot")
    }


from app.core.agy_quota import _antigravity_usage as _collect_antigravity_usage


def _antigravity_usage(binding, email, state, *, relay_available):
    return _collect_antigravity_usage(binding, email, state, relay_available=relay_available)


ANTIGRAVITY_IDENTITY_SNAPSHOT = Path(__file__).resolve().parents[1] / "data" / "antigravity_identity.json"


def _antigravity_identity() -> dict[str, str] | None:
    """Read a fresh, token-free host identity projection; never infer live auth."""
    try:
        if ANTIGRAVITY_IDENTITY_SNAPSHOT.stat().st_size > 4096:
            return None
        data = json.loads(ANTIGRAVITY_IDENTITY_SNAPSHOT.read_text())
        sampled = datetime.fromisoformat(data["collected_at"])
        age = (datetime.now(timezone.utc) - sampled).total_seconds()
        account = data["account"]
        if (data.get("schema_version") != 1 or not 0 <= age <= 180
                or data.get("account_source") != "agy_credential_metadata"
                or not isinstance(account, str)
                or not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", account)):
            return None
        return {"account": account, "account_source": "agy_credential_metadata"}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _antigravity_account(bindings: dict[str, dict[str, Any]] | None) -> dict[str, Any]:
    """Google(Antigravity) 구독 계정 1건을 합성한다.

    호스트 OAuth 신원·사용량과 DB 관리 메타데이터를 합친다.
    자격증명을 키로 등록하지 않고 활성 상태와 표시 정보만 DB에서 관리한다.
    """
    binding = bindings.get(ANTIGRAVITY_BINDING_KEY) if bindings is not None else None
    # Old relay processes keep their imported metadata code until every chat
    # drains. Identity can refresh separately without interrupting those chats.
    identity = _antigravity_identity()
    if identity is not None and (not (binding or {}).get("account")
                                 or (binding or {}).get("account_source") != "agy_credential_metadata"):
        binding = {**(binding or {}), **identity, "account_verified": False}
    if binding is None:
        state = "unknown"
    elif binding.get("needs_login"):
        state = "needs_login"
    elif binding.get("bound"):
        state = "ok"
    else:
        state = "unknown"
    email = (binding or {}).get("account")
    if not isinstance(email, str) or not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", email):
        email = None
    usage = _antigravity_usage(binding, email, state, relay_available=bindings is not None)
    label = "Google 구독 (Antigravity)" + (f" · {email}" if email else "")
    return {
        "subscription_status": None, "subscription_checked_at": None, "subscription_hold": False,
        "key_name": "ANTIGRAVITY_HOST", "provider": "antigravity", "label": label,
        "priority": None, "is_active": True, "manual_disabled": False, "manual_disabled_at": None,
        "toggleable": True,
        "kind": "subscription", "masked_value": "", "slot": None,
        "state": state,
        "bound": bool(binding and binding.get("bound")),
        "needs_login": bool(binding and binding.get("needs_login")),
        **_needs_login_detail(binding),
        "binding_mismatch": False,
        "actual_account": email,
        "account_source": "agy_credential_metadata" if (binding or {}).get("account_source") == "agy_credential_metadata" else None,
        "account_verified": bool((binding or {}).get("account_verified")),
        "login_in_progress": False,
        "login_target": "antigravity:host",
        "subscription": None,
        "rate_limited_until": None, "key_unavailable_reason": None,
        "windows": [],
        "used_percent": None, "resets_at": None, "snapshot_age_hours": None,
        "ok_72h": None, "limit_72h": None, "notes": None,
        **usage,
    }


@router.post("/antigravity/registration")
async def register_antigravity_account() -> dict[str, Any]:
    """Idempotent metadata registration; OAuth credentials remain on the host."""
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('antigravity-account-registration'))")
            row = await conn.fetchrow("SELECT id FROM llm_api_keys WHERE provider='antigravity' ORDER BY id LIMIT 1")
            if row is None:
                row = await conn.fetchrow(
                    """INSERT INTO llm_api_keys(provider,key_name,encrypted_value,label,priority,is_active,notes)
                       VALUES('antigravity','ANTIGRAVITY_HOST',$1,'AGY',1,TRUE,'') RETURNING id""",
                    encrypt_value("host-managed:antigravity"),
                )
                await append_key_audit_log(conn, key_id=row["id"], provider="antigravity",
                    key_name="ANTIGRAVITY_HOST", event_type="create", actor="ceo-settings",
                    details={"kind": "host_account_metadata", "credentials_imported": False})
    return {"id": row["id"]}


@router.get("/overview")
async def llm_overview() -> dict[str, Any]:
    """설정 화면 '통합 계정 카드' 의 단일 데이터원.

    화면이 /llm-keys · /codex-usage · /account-bindings 를 따로 부르고 프론트에서
    키 이름으로 이어 붙이던 것을 서버로 옮긴다. 2026-09-16 오전, 그렇게 조인하던
    수집기가 계정을 갈아탄 세션의 이전 기록을 새 계정에 귀속시켜 멀쩡한 계정을
    껐다. 합치는 곳이 두 군데면 같은 실수가 두 번 난다.
    설계: aads-docs/docs/PRD-SETTINGS-UNIFIED-ACCOUNT-CARD-v1.0.md
    """
    from app.services.model_registry import clear_expired_rate_limits

    await clear_expired_rate_limits()
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT k.id, k.provider, k.key_name, k.encrypted_value, k.label, k.priority,
                   k.is_active, k.rate_limited_until, k.notes,
                   k.manual_disabled, k.manual_disabled_at, k.updated_at,
                   s.used_percent, s.resets_at, s.snapshot_at,
                   s.ok_72h, s.limit_72h, s.collected_at
            FROM llm_api_keys k
            LEFT JOIN codex_usage_snapshots s ON s.key_name = k.key_name
            ORDER BY k.provider, k.priority, k.id
            """
        )

    # 바인딩은 호스트의 릴레이만 안다. 실패해도 화면 전체를 죽이지 않는다.
    bindings: dict[str, dict[str, Any]] | None
    try:
        payload = await _relay_call("GET", "/account-bindings")
        bindings = {}
        for b in payload.get("bindings", []):
            target = str(b.get("target", ""))
            kind, _, name = target.partition(":")
            if kind == "codex":
                key = name
            elif kind == "antigravity":
                key = ANTIGRAVITY_BINDING_KEY
            else:
                key = f"slot{name}"
            bindings[key] = b
    except HTTPException:
        bindings = None
        logger.warning("llm_keys.overview.bindings_unavailable")

    quota_binding = await _agy_usage_binding()
    if quota_binding is not None:
        if bindings is None:
            bindings = {}
        bindings[ANTIGRAVITY_BINDING_KEY] = quota_binding

    # 클로드는 5시간 창과 주간 창을 따로 쓴다. 코덱스는 주간 하나뿐이다.
    # 슬롯별 스냅샷은 oauth_usage_tracker 가 이미 모으고 있으므로 가져다 쓴다.
    slot_usage: dict[str, dict[str, Any]] = {}
    try:
        from app.services.oauth_usage_tracker import get_slot_usage_all

        for row in await get_slot_usage_all():
            slot_usage[f"slot{row.get('slot')}"] = row
    except Exception:
        logger.warning("llm_keys.overview.slot_usage_unavailable")

    # 슬롯 번호는 priority가 아니라 auth_provider의 고정 슬롯 메타데이터로 잇는다.
    # priority는 주계정 자동 전환 때 바뀌므로 순번으로 슬롯을 만들면 계정별 사용량이
    # 서로 뒤바뀐다(예: 우선순위 1인 실제 slot3에 slot1의 100%가 표시됨).
    slot_of: dict[str, str] = {}
    try:
        from app.core.auth_provider import get_oauth_key_records_async

        slot_of = _anthropic_slot_map(
            await get_oauth_key_records_async(include_rate_limited=True)
        )
    except Exception:
        logger.warning("llm_keys.overview.anthropic_slot_map_unavailable")
    # 비활성 슬롯도 고정 이름으로 회사 배정과 연결한다.
    for row in rows:
        fixed_slot = KEY_NAME_TO_SLOT.get(row["key_name"])
        if fixed_slot:
            slot_of[row["key_name"]] = f"slot{fixed_slot}"
    assignments = await slot_projects.slot_project_map(force=True)

    # 슬롯별 구독 상태(active/canceled/free)와 마지막 확인 시각. 릴레이만 안다.
    # 못 읽으면 필드만 비운다 — 화면 전체를 죽이지 않는다.
    from app.services.account_primary import relay_slot_subscriptions

    slot_subscriptions = await relay_slot_subscriptions()

    now = datetime.now(timezone.utc)
    accounts: list[dict[str, Any]] = []
    providers: dict[str, dict[str, Any]] = {}

    for row in rows:
        provider = normalize_provider(row["provider"])
        masked = _display_value(row)

        if provider == "antigravity":
            # A legacy DB row must not import Codex snapshots as Google quota.
            account = _antigravity_account(bindings)
            account.update(id=row["id"], key_name=row["key_name"], is_active=row["is_active"],
                           label=row["label"] or account["label"], priority=row["priority"],
                           notes=row["notes"], manual_disabled=bool(row["manual_disabled"]),
                           manual_disabled_at=row["manual_disabled_at"].isoformat() if row["manual_disabled_at"] else None)
            if row["manual_disabled"] or not row["is_active"]:
                account["state"] = "inactive"
            accounts.append(account)
            continue
        if provider in SUBSCRIPTION_PROVIDERS:
            slot = slot_of.get(row["key_name"])
            assignment = slot_projects.assignment_key(
                provider, slot[4:] if provider == "anthropic" and slot else row["key_name"]
            )
            quarantined_slot = (
                provider == "anthropic"
                and bool(slot)
                and slot[4:] in STRICT_LOGIN_SLOTS
                and not row["is_active"]
                and not row["manual_disabled"]
            )
            bkey = (
                slot if provider == "anthropic"
                else ANTIGRAVITY_BINDING_KEY if provider == "antigravity"
                else row["key_name"]
            )
            binding = bindings.get(bkey) if bindings is not None else None
            binding_mismatch = provider == "anthropic" and _binding_account_mismatch(
                row["label"], binding
            )
            if binding_mismatch and binding is not None:
                # Treat a wrong-account credential as unavailable.  Keeping it
                # "bound" while showing that account's quota under another email is
                # more dangerous than asking for login again.
                binding = {**binding, "needs_login": True, "reason": "account_mismatch"}
            sub = (
                slot_subscriptions.get(slot[4:] if slot and slot.startswith("slot") else "")
                if provider == "anthropic" else None
            ) or {}
            accounts.append({
                "id": row["id"],
                "assigned_companies": sorted(assignments.get(assignment, set())),
                "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None,
                "subscription_status": sub.get("status"),
                "subscription_checked_at": sub.get("checked_at"),
                "subscription_hold": bool(sub.get("hold")),
                "key_name": row["key_name"], "provider": provider, "label": row["label"],
                "priority": row["priority"], "is_active": row["is_active"],
                "key_unavailable_reason": key_unavailable_reason(row),
                "manual_disabled": bool(row["manual_disabled"]),
                "manual_disabled_at": (
                    row["manual_disabled_at"].isoformat() if row["manual_disabled_at"] else None
                ),
                "kind": "subscription", "masked_value": masked,
                "slot": slot,
                "state": "needs_login" if quarantined_slot else _account_state(row, binding, now),
                "bound": bool(binding and binding.get("bound")),
                "needs_login": quarantined_slot or bool(binding and binding.get("needs_login")),
                **_needs_login_detail(
                    {**(binding or {}), "needs_login": True, "reason": "quarantined"}
                    if quarantined_slot and not (binding and binding.get("needs_login"))
                    else binding
                ),
                "binding_mismatch": binding_mismatch,
                "actual_account": subscription_slots.account_email(binding or {}),
                "login_in_progress": bool(binding and binding.get("login_in_progress")),
                # 릴레이 규약은 'claude:<슬롯번호>' 와 'codex:<KEY_NAME>' 이다.
                # provider 이름(anthropic)을 그대로 쓰면 resolve_target 이 거절한다.
                "login_target": (f"claude:{slot[4:]}" if provider == "anthropic" and slot else None)
                                or (f"codex:{row['key_name']}" if provider == "codex" else None),
                "subscription": (binding or {}).get("subscription"),
                "rate_limited_until": (
                    row["rate_limited_until"].isoformat()
                    if row["rate_limited_until"] and not binding_mismatch and not quarantined_slot else None
                ),
                "windows": (
                    [] if binding_mismatch
                    else _usage_windows(provider, row, slot_usage.get(slot or ""))
                ),
                "used_percent": float(row["used_percent"]) if row["used_percent"] is not None else None,
                "resets_at": row["resets_at"].isoformat() if row["resets_at"] else None,
                "snapshot_age_hours": (round((now - row["snapshot_at"]).total_seconds() / 3600, 1)
                                       if row["snapshot_at"] else None),
                "ok_72h": row["ok_72h"] or 0, "limit_72h": row["limit_72h"] or 0,
                "notes": row["notes"],
            })
        else:
            p = providers.setdefault(provider, {"provider": provider, "key_count": 0, "usable": 0, "keys": []})
            limited = bool(row["rate_limited_until"] and row["rate_limited_until"] > now)
            state = "inactive" if not row["is_active"] else ("rate_limited" if limited else "ok")
            p["key_count"] += 1
            p["usable"] += 1 if state == "ok" else 0
            p["keys"].append({
                "id": row["id"], "key_name": row["key_name"], "label": row["label"],
                "priority": row["priority"], "masked_value": masked,
                "is_active": row["is_active"],
                "key_unavailable_reason": key_unavailable_reason(row), "state": state, "notes": row["notes"],
            })

    if not any(a["provider"] == "antigravity" for a in accounts):
        accounts.append(_antigravity_account(bindings))

    def usable(kind: str) -> dict[str, int]:
        sel = [a for a in accounts if a["provider"] == kind]
        return {"usable": sum(1 for a in sel if a["state"] == "ok"), "total": len(sel)}

    collected = [row["collected_at"] for row in rows if row["collected_at"]]
    return {
        "summary": {
            "action_required": sum(1 for a in accounts if a["state"] in ("needs_login", "rate_limited")),
            "codex": usable("codex"),
            "anthropic": usable("anthropic"),
            "antigravity": usable("antigravity"),
            "subscription_total": len(accounts),
            "apikey_total": sum(p["key_count"] for p in providers.values()),
            "total": len(rows),
            "bindings_available": bindings is not None,
            "collected_at": max(collected).isoformat() if collected else None,
        },
        "accounts": accounts,
        "providers": sorted(providers.values(), key=lambda p: (-p["key_count"], p["provider"])),
    }


@router.get("/providers")
async def provider_options() -> dict[str, Any]:
    """키 추가 드롭다운 목록. 쓰는 것 먼저, 안 쓰는 정식 provider 다음."""
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT provider, count(*) AS n FROM llm_api_keys WHERE is_active "
            "GROUP BY provider ORDER BY count(*) DESC, provider"
        )
    used = [{"provider": normalize_provider(r["provider"]), "key_count": r["n"],
             "kind": "subscription" if normalize_provider(r["provider"]) in SUBSCRIPTION_PROVIDERS else "apikey"}
            for r in rows]
    used_names = {u["provider"] for u in used}
    unused = [{"provider": p, "key_count": 0,
               "kind": "subscription" if p in SUBSCRIPTION_PROVIDERS else "apikey"}
              for p in CANONICAL_PROVIDERS if p not in used_names]
    return {"used": used, "unused": unused}


@router.get("/new-key-defaults")
async def new_key_defaults(provider: str) -> dict[str, Any]:
    """provider 를 고르면 나머지를 서버가 채워준다.

    키 이름 규칙은 provider 마다 다르다 — ANTHROPIC_AUTH_TOKEN_3,
    CODEX_OAUTH_JINAH, GEMINI_API_KEY_JINAH2. 하드코딩하지 않고 그 provider 의
    기존 이름에서 공통 접두를 뽑아 다음 번호를 붙인다.
    """
    provider = normalize_provider(provider)
    if not provider:
        raise HTTPException(status_code=400, detail="provider is required")

    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT key_name, priority FROM llm_api_keys "
            "WHERE provider = $1 AND is_active ORDER BY priority, id",
            provider,
        )

    names = [r["key_name"] for r in rows]
    used_priorities = sorted({r["priority"] for r in rows})
    next_priority = next((n for n in range(1, len(used_priorities) + 2) if n not in used_priorities), 1)

    if names:
        # 공통 접두 = 기존 이름들의 최장 공통 앞부분. 끝의 구분자·숫자는 떼어낸다.
        prefix = names[0]
        for n in names[1:]:
            i = 0
            while i < min(len(prefix), len(n)) and prefix[i] == n[i]:
                i += 1
            prefix = prefix[:i]
        prefix = prefix.rstrip("_0123456789") or f"{provider.upper()}_API_KEY"
    else:
        prefix = f"{provider.upper()}_API_KEY"

    # 기존 키가 하나라도 있으면 반드시 접미를 붙인다. 접두만 쓰면 codex 처럼
    # 이름이 MAIN/JINAH 로 갈린 provider 에서 'CODEX_OAUTH' 같은 맨 이름이 나온다.
    existing = set(names)
    if not names:
        suggested = prefix
    else:
        n = 2
        while f"{prefix}_{n}" in existing:
            n += 1
        suggested = f"{prefix}_{n}"

    kind = "subscription" if provider in SUBSCRIPTION_PROVIDERS else "apikey"
    login_targets: list[dict[str, Any]] = []
    if kind == "subscription":
        try:
            payload = await _relay_call("GET", "/account-bindings")
            want = "claude" if provider == "anthropic" else "codex"
            login_targets = [
                {"target": b["target"], "account": b["account"], "needs_login": b["needs_login"]}
                for b in payload.get("bindings", [])
                if str(b.get("target", "")).startswith(want + ":")
            ]
        except HTTPException:
            login_targets = []

    return {
        "provider": provider,
        "kind": kind,
        "suggested_key_name": suggested,
        "used_priorities": used_priorities,
        "next_priority": next_priority,
        "existing_count": len(names),
        "login_targets": login_targets,
    }


class DuplicateCheck(BaseModel):
    value: str


@router.post("/check-duplicate")
async def check_duplicate(body: DuplicateCheck) -> dict[str, Any]:
    """같은 값이 이미 등록돼 있는지. 지문으로만 비교한다 (R-KEY)."""
    target = _fingerprint(body.value.strip())
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT key_name, provider, encrypted_value FROM llm_api_keys")
    for row in rows:
        try:
            if _fingerprint(decrypt_value(row["encrypted_value"])) == target:
                return {"duplicate": True, "key_name": row["key_name"],
                        "provider": normalize_provider(row["provider"])}
        except Exception:
            continue
    return {"duplicate": False}


@router.get("/subscription-slots/candidates")
async def subscription_slot_candidates(provider: str | None = None) -> dict[str, Any]:
    return await subscription_slots.candidates(get_pool(), provider)


@router.post("/subscription-slots/preflight")
async def preflight_subscription_slot(body: subscription_slots.SlotRequest) -> dict[str, Any]:
    return await subscription_slots.preflight(get_pool(), body, _relay_call)


@router.post("/subscription-slots", status_code=201)
async def create_subscription_slot(body: subscription_slots.SlotCreate) -> dict[str, Any]:
    return await subscription_slots.create(get_pool(), body, _relay_call)


@router.get("/subscription-slots/{key_id}/delete-impact")
async def subscription_slot_delete_impact(key_id: int) -> dict[str, Any]:
    return await subscription_slots.delete_impact(get_pool(), key_id, _relay_call)


@router.delete("/subscription-slots/{key_id}")
async def delete_subscription_slot(key_id: int, expected_updated_at: str | None = None) -> dict[str, Any]:
    return await subscription_slots.delete(get_pool(), key_id, _relay_call, expected_updated_at)


@router.get("/account-bindings")
async def account_bindings() -> dict[str, Any]:
    """구독 계정의 런타임 바인딩 상태. DB 등록과 별개로 파일 존재를 본다."""
    payload = await _relay_call("GET", "/account-bindings")
    fields = {"target", "kind", "account", "bound", "needs_login", "subscription", "reason",
              "expires_at", "refresh_failures", "login_in_progress", "login_id", "account_source",
              "account_verified", "actual_account", "credential_present", "usage_status",
              "usage_collected_at", "usage_note"}
    return {"bindings": [{k: v for k, v in b.items() if k in fields} for b in payload.get("bindings", [])]}


@router.post("/account-login")
async def start_account_login(body: AccountLoginStart) -> dict[str, Any]:
    """구독 계정 재로그인 시작. 화면의 '재로그인' 버튼이 부른다."""
    result = await _relay_call("POST", "/account-login", {"target": body.target})
    logger.info("llm_keys.account_login_start")
    if result.get("state") == "success":
        if not await _reconcile_successful_account_login(str(result.get("login_id") or ""), result):
            result["state"] = "verification_pending"
            result["message"] = "계정 확인 또는 DB 토큰 동기화가 끝나지 않았다. 슬롯 격리를 유지한다."
    return _public_login(result)


@router.get("/account-login/{login_id}")
async def get_account_login(login_id: str) -> dict[str, Any]:
    result = await _relay_call("GET", f"/account-login/{login_id}")
    if result.get("state") == "success":
        if not await _reconcile_successful_account_login(login_id, result):
            result["state"] = "verification_pending"
            result["message"] = "계정 확인 또는 DB 토큰 동기화가 끝나지 않았다. 슬롯 격리를 유지한다. 잠시 후 진행창을 다시 열거나 재로그인해라."
    return _public_login(result)


def _public_login(result: dict[str, Any]) -> dict[str, Any]:
    fields = {"login_id", "target", "state", "message", "url", "user_code", "expires_in", "needs_code",
              "created_at", "updated_at", "expires_at", "account", "actual_account", "kind"}
    return {key: value for key, value in result.items() if key in fields}


async def _reconcile_successful_account_login(
    login_id: str, result: dict[str, Any]
) -> bool:
    """Release a strict slot (4, 5) only after relay proof, identity and DB token all agree."""
    target = str(result.get("target") or "")
    kind, _, name = target.partition(":")
    if kind != "claude" or not name.isdigit():
        return True

    expected_account = SLOT_EXPECTED_ACCOUNTS.get(name)
    if name in CLAUDE_SLOTS and result.get("state") == "success":
        # 신규 슬롯은 아직 DB 자격증명이 없다. 기존 strict 행의 검증은 아래에서 유지한다.
        async with get_pool().acquire() as conn:
            exists = await conn.fetchrow(
                "SELECT id FROM llm_api_keys WHERE provider = 'anthropic' AND key_name = $1",
                key_name_for_slot(name),
            )
        if not exists:
            return await subscription_slots.onboarding_bound(_relay_call, target, expected_account)
    if expected_account is None:
        # Keep the established reconciliation for the other numeric Claude slots.
        # Strict slots (4, 5) need the stricter identity and credential proof below.
        from app.core.auth_provider import get_oauth_key_records_async

        records = await get_oauth_key_records_async(include_rate_limited=True)
        record = next((row for row in records if str(row.get("slot")) == name), None)
        if not record or not record.get("key_name"):
            return False
        pool = get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """UPDATE llm_api_keys
                       SET rate_limited_until = NULL, last_verified_at = NOW(), updated_at = NOW()
                       WHERE key_name = $1 AND provider = 'anthropic' AND NOT manual_disabled""",
                    record["key_name"],
                )
                await conn.execute(
                    """INSERT INTO claude_max_usage_snapshot
                       (source, account_slot, account_label, plan_type,
                        five_hour_utilization, five_hour_resets_at,
                        seven_day_utilization, seven_day_resets_at, raw_data)
                       SELECT 'account_relogin', $1, $2, NULL, NULL, NULL, NULL, NULL,
                              jsonb_build_object('login_id', $3)
                       WHERE NOT EXISTS (
                           SELECT 1 FROM claude_max_usage_snapshot
                           WHERE source = 'account_relogin' AND account_slot = $1
                             AND raw_data->>'login_id' = $3
                       )""",
                    name, record.get("label") or "", login_id,
                )
        invalidate_key_cache(record["key_name"])
        invalidate_registry_cache()
        return True

    import hashlib

    try:
        payload = await _relay_call("GET", "/account-bindings")
        binding = next((b for b in payload.get("bindings", []) if b.get("target") == target), None)
    except HTTPException:
        return False
    if not binding or not binding.get("bound") or binding.get("needs_login"):
        return False
    if str(binding.get("actual_account") or "").lower() != expected_account:
        return False

    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            record = await conn.fetchrow(
                """SELECT key_name, label, encrypted_value, oauth_expires_at
                   FROM llm_api_keys WHERE provider = 'anthropic'
                     AND key_name = $1 FOR UPDATE""",
                key_name_for_slot(name),
            )
            if not record:
                return False
            try:
                value = decrypt_value(record["encrypted_value"])
            except Exception:
                return False
            fingerprint = result.get("credential_fingerprint")
            if (not fingerprint or hashlib.sha256(value.encode()).hexdigest() != fingerprint
                    or not record["oauth_expires_at"]
                    or record["oauth_expires_at"] <= datetime.now(timezone.utc) + timedelta(minutes=5)):
                return False
            await conn.execute(
                """
                UPDATE llm_api_keys
                SET is_active = NOT manual_disabled, rate_limited_until = NULL,
                    last_verified_at = NOW(), updated_at = NOW()
                WHERE key_name = $1 AND provider = 'anthropic'
                """,
                record["key_name"],
            )
            await conn.execute(
                """
                INSERT INTO claude_max_usage_snapshot
                    (source, account_slot, account_label, plan_type,
                     five_hour_utilization, five_hour_resets_at,
                     seven_day_utilization, seven_day_resets_at, raw_data)
                SELECT 'account_relogin', $1, $2, NULL, NULL, NULL, NULL, NULL,
                       jsonb_build_object('login_id', $3)
                WHERE NOT EXISTS (
                    SELECT 1 FROM claude_max_usage_snapshot
                    WHERE source = 'account_relogin'
                      AND account_slot = $1
                      AND raw_data->>'login_id' = $3
                )
                """,
                name, record["label"] or "", login_id,
            )
    invalidate_key_cache(record["key_name"])
    invalidate_registry_cache()
    return True


@router.post("/account-login/{login_id}/code")
async def submit_account_login_code(login_id: str, body: AccountLoginCode) -> dict[str, Any]:
    """클로드 로그인은 stdin 으로 코드를 받는다 — 화면 입력값을 그대로 넘긴다."""
    return _public_login(await _relay_call("POST", f"/account-login/{login_id}/code", {"code": body.code}))


@router.delete("/account-login/{login_id}")
async def cancel_account_login(login_id: str) -> dict[str, Any]:
    return _public_login(await _relay_call("DELETE", f"/account-login/{login_id}"))


@router.post("")
async def create_llm_key(body: LlmKeyCreate) -> dict[str, Any]:
    if body.provider in SUBSCRIPTION_PROVIDERS:
        raise HTTPException(400, detail={
            "code": "subscription_field_not_editable",
            "message": "구독 계정은 로그인 후 구독 슬롯 등록 화면에서 추가하세요.",
        })
    encrypted = encrypt_value(body.value)
    pool = get_pool()
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await _validate_priority(
                    conn,
                    provider=body.provider,
                    priority=body.priority,
                    is_active=body.is_active,
                )
                row = await conn.fetchrow(
                    """
                    INSERT INTO llm_api_keys (
                        provider, key_name, encrypted_value, label, priority, notes, is_active,
                        rate_limited_until, last_verified_at, updated_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, NULL, NULL, NOW())
                    RETURNING id, provider, key_name, label, priority, is_active, created_at
                    """,
                    body.provider,
                    body.key_name,
                    encrypted,
                    body.label,
                    body.priority,
                    body.notes,
                    body.is_active,
                )
                await append_key_audit_log(
                    conn,
                    key_id=row["id"] if row else None,
                    provider=body.provider,
                    key_name=body.key_name,
                    event_type="create",
                    actor="llm_keys_api",
                    details={
                        "label": body.label,
                        "priority": body.priority,
                        "is_active": body.is_active,
                        "notes_length": len(body.notes or ""),
                    },
                )
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(status_code=409, detail="Duplicate key_name") from exc
    if not row:
        raise HTTPException(status_code=500, detail="Insert failed")
    sync_result = await _run_registry_sync(f"create:{body.key_name}")
    result = dict(row)
    if sync_result and not sync_result.get("ok", True):
        result["registry_sync"] = sync_result
    return result


@router.put("/{key_id}")
async def update_llm_key(key_id: int, body: LlmKeyUpdate) -> dict[str, Any]:
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow(
                """
                SELECT id, provider, key_name, label, priority, is_active, notes, manual_disabled
                FROM llm_api_keys
                WHERE id = $1
                FOR UPDATE
                """,
                key_id,
            )
            if not existing:
                raise HTTPException(status_code=404, detail="Key not found")

            current_provider = normalize_provider(existing["provider"])
            provider = body.provider or current_provider
            if (current_provider in SUBSCRIPTION_PROVIDERS or provider in SUBSCRIPTION_PROVIDERS) and (
                body.value is not None or provider != current_provider
            ):
                raise HTTPException(400, detail={
                    "code": "subscription_field_not_editable",
                    "message": "구독 슬롯의 제공자와 인증정보는 직접 변경할 수 없습니다.",
                })
            priority = body.priority if body.priority is not None else existing["priority"]
            is_active = body.is_active if body.is_active is not None else existing["is_active"]
            if body.is_active is True and existing["manual_disabled"]:
                raise HTTPException(status_code=409, detail=MANUAL_DISABLED_DETAIL)
            deactivating_subscription = (
                current_provider in SUBSCRIPTION_PROVIDERS
                and body.is_active is False
                and bool(existing["is_active"])
            )
            if deactivating_subscription:
                await subscription_slots.guard_delete(conn, key_id, _relay_call, legacy=True)
            await _validate_priority(
                conn,
                provider=provider,
                priority=priority,
                is_active=is_active,
                key_id=key_id,
            )

            updates: list[str] = ["updated_at=NOW()"]
            params: list[Any] = []
            idx = 1

            if body.value is not None:
                if not body.value.strip():
                    raise HTTPException(status_code=400, detail="value cannot be empty")
                updates.append(f"encrypted_value=${idx}")
                params.append(encrypt_value(body.value.strip()))
                idx += 1
                updates.append("last_verified_at=NULL")
                updates.append("rate_limited_until=NULL")
            if body.label is not None:
                updates.append(f"label=${idx}")
                params.append(body.label)
                idx += 1
            if body.priority is not None:
                updates.append(f"priority=${idx}")
                params.append(body.priority)
                idx += 1
            if body.is_active is not None:
                updates.append(f"is_active=${idx}")
                params.append(body.is_active)
                idx += 1
            if deactivating_subscription:
                updates.extend(["manual_disabled=TRUE", "manual_disabled_at=NOW()", f"manual_disabled_by=${idx}"])
                params.append(MANUAL_DISABLE_ACTOR)
                idx += 1
            if body.notes is not None:
                updates.append(f"notes=${idx}")
                params.append(body.notes)
                idx += 1
            if body.provider is not None:
                updates.append(f"provider=${idx}")
                params.append(body.provider)
                idx += 1

            params.append(key_id)
            row = await conn.fetchrow(
                f"""
                UPDATE llm_api_keys
                SET {', '.join(updates)}
                WHERE id=${idx}
                RETURNING id, provider, key_name, label, priority, is_active, updated_at
                """,
                *params,
            )
            await append_key_audit_log(
                conn,
                key_id=key_id,
                provider=provider,
                key_name=existing["key_name"],
                event_type="update",
                actor="llm_keys_api",
                details={
                    "changed_fields": sorted(body.model_dump(exclude_none=True).keys()),
                    "priority": priority,
                    "is_active": is_active,
                },
            )

    if deactivating_subscription:
        await subscription_slots.invalidate(current_provider, existing["key_name"])
    else:
        invalidate_key_cache(existing["key_name"])
    sync_result = await _run_registry_sync(f"update:{existing['key_name']}")
    result = dict(row)
    if sync_result and not sync_result.get("ok", True):
        result["registry_sync"] = sync_result
    return result


@router.post("/{key_id}/enabled")
async def set_llm_key_enabled(key_id: int, body: LlmKeyEnabled) -> dict[str, Any]:
    """CEO 수동 켜기/끄기. 끈 계정은 자동 복구(rate_limit_recovery 등)가 다시 켜지 않는다."""
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow(
                """
                SELECT id, provider, key_name, priority, is_active, manual_disabled
                FROM llm_api_keys
                WHERE id = $1
                FOR UPDATE
                """,
                key_id,
            )
            if not existing:
                raise HTTPException(status_code=404, detail="Key not found")
            provider = normalize_provider(existing["provider"])
            if body.enabled:
                await _validate_priority(
                    conn,
                    provider=provider,
                    priority=existing["priority"],
                    is_active=True,
                    key_id=key_id,
                )
                row = await conn.fetchrow(
                    """
                    UPDATE llm_api_keys
                    SET is_active = TRUE,
                        manual_disabled = FALSE,
                        manual_disabled_at = NULL,
                        manual_disabled_by = NULL,
                        rate_limited_until = NULL,
                        updated_at = NOW()
                    WHERE id = $1
                    RETURNING id, provider, key_name, is_active, manual_disabled,
                              manual_disabled_at, rate_limited_until, updated_at
                    """,
                    key_id,
                )
            else:
                row = await conn.fetchrow(
                    """
                    UPDATE llm_api_keys
                    SET is_active = FALSE,
                        manual_disabled = TRUE,
                        manual_disabled_at = NOW(),
                        manual_disabled_by = $2,
                        updated_at = NOW()
                    WHERE id = $1
                    RETURNING id, provider, key_name, is_active, manual_disabled,
                              manual_disabled_at, rate_limited_until, updated_at
                    """,
                    key_id,
                    MANUAL_DISABLE_ACTOR,
                )
            await append_key_audit_log(
                conn,
                key_id=key_id,
                provider=provider,
                key_name=existing["key_name"],
                event_type="manual_enable" if body.enabled else "manual_disable",
                actor=MANUAL_DISABLE_ACTOR,
                details={
                    "reason": body.reason,
                    "priority": existing["priority"],
                    "was_active": existing["is_active"],
                    "was_manual_disabled": existing["manual_disabled"],
                },
            )

    invalidate_key_cache(existing["key_name"])
    if provider == "anthropic":
        # llm_key_provider 캐시와 별개로 auth_provider 의 정렬 토큰 캐시가 있다.
        # 여기서 다시 만들지 않으면 끈 계정이 다음 async 조회까지 sync getter 로 새어 나간다.
        try:
            from app.core.auth_provider import refresh_oauth_token_state

            await refresh_oauth_token_state()
        except Exception as exc:
            logger.warning("manual_toggle token cache refresh failed: %s", exc)
    action = "enable" if body.enabled else "disable"
    sync_result = await _run_registry_sync(f"manual_{action}:{existing['key_name']}")
    result = dict(row)
    for field in ("manual_disabled_at", "rate_limited_until", "updated_at"):
        if result.get(field) is not None:
            result[field] = result[field].isoformat()
    if sync_result and not sync_result.get("ok", True):
        result["registry_sync"] = sync_result
    return result


@router.post("/{key_id}/activate")
async def activate_llm_key(key_id: int) -> dict[str, Any]:
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow(
                "SELECT id, provider, key_name, priority, manual_disabled FROM llm_api_keys WHERE id=$1 FOR UPDATE",
                key_id,
            )
            if not existing:
                raise HTTPException(status_code=404, detail="Key not found")
            if existing["manual_disabled"]:
                raise HTTPException(status_code=409, detail=MANUAL_DISABLED_DETAIL)
            provider = normalize_provider(existing["provider"])
            await _validate_priority(
                conn,
                provider=provider,
                priority=existing["priority"],
                is_active=True,
                key_id=key_id,
            )
            row = await conn.fetchrow(
                """
                UPDATE llm_api_keys
                SET is_active = TRUE,
                    rate_limited_until = NULL,
                    updated_at = NOW()
                WHERE id = $1
                RETURNING id, provider, key_name, is_active, updated_at
                """,
                key_id,
            )
            await append_key_audit_log(
                conn,
                key_id=key_id,
                provider=provider,
                key_name=existing["key_name"],
                event_type="activate",
                actor="llm_keys_api",
                details={"priority": existing["priority"]},
            )

    invalidate_key_cache(existing["key_name"])
    sync_result = await _run_registry_sync(f"activate:{existing['key_name']}")
    result = dict(row)
    if sync_result and not sync_result.get("ok", True):
        result["registry_sync"] = sync_result
    return result


@router.delete("/{key_id}")
async def delete_llm_key(key_id: int) -> dict[str, Any]:
    return await deactivate_llm_key(key_id, guard=subscription_slots.guard_delete)


async def deactivate_llm_key(key_id: int, *, guard=None) -> dict[str, Any]:
    """구독 행은 삭제 보호 검사를 거친 트랜잭션에서만 비활성화한다."""
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            if guard is not None:
                existing = await guard(conn, key_id, _relay_call, legacy=True)
            else:
                existing = await conn.fetchrow(
                    """SELECT id, provider, key_name FROM llm_api_keys
                       WHERE id = $1 AND lower(btrim(provider)) <> ALL($2::text[]) FOR UPDATE""",
                    key_id, [*SUBSCRIPTION_PROVIDERS, "claude"],
                )
            if not existing:
                raise HTTPException(status_code=404, detail="Key not found")
            provider = normalize_provider(existing["provider"])
            manual = provider in SUBSCRIPTION_PROVIDERS
            fields = "is_active = FALSE, updated_at = NOW()"
            params = [key_id]
            if manual:
                fields += ", manual_disabled = TRUE, manual_disabled_at = NOW(), manual_disabled_by = $2"
                params.append(MANUAL_DISABLE_ACTOR)
            row = await conn.fetchrow(
                f"""
                UPDATE llm_api_keys SET {fields}
                WHERE id = $1
                RETURNING id, provider, key_name, is_active, updated_at
                """,
                *params,
            )
            await append_key_audit_log(
                conn,
                key_id=key_id,
                provider=provider,
                key_name=existing["key_name"],
                event_type="deactivate",
                actor=MANUAL_DISABLE_ACTOR if manual else "llm_keys_api",
                details={},
            )

    if manual:
        await subscription_slots.invalidate(provider, existing["key_name"])
    else:
        invalidate_key_cache(existing["key_name"])
    sync_result = await _run_registry_sync(f"deactivate:{existing['key_name']}")
    result = dict(row)
    if sync_result and not sync_result.get("ok", True):
        result["registry_sync"] = sync_result
    return result
