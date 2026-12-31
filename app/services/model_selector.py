"""
AADS-185: 모델 선택기 — Claude CLI Relay + LiteLLM 분기
- Claude 인텐트: Claude Code CLI 경유 (MCP 도구 브릿지, OAuth 토큰 자동 관리)
- Gemini 인텐트 (casual, greeting): LiteLLM 경유
- Gemini Direct (grounding, deep_research): gemini_search_service / gemini_research_service
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from contextlib import aclosing
from decimal import Decimal
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple, Union

import time as _time_mod
import contextvars
from datetime import datetime, timezone

_ctx_temperature: contextvars.ContextVar[float] = contextvars.ContextVar('_ctx_temperature', default=0.2)

import asyncpg  # noqa: E402
import httpx  # noqa: E402
from anthropic import AsyncAnthropic, APIStatusError, APIConnectionError, RateLimitError  # noqa: E402
from app.config import Settings  # noqa: E402
from app.core.claude_oauth_credentials import (  # noqa: E402
    classify_auth_error as _classify_claude_auth_error,
    redact_secret_text as _redact_secret_text,
)
from app.core.llm_key_provider import get_api_key as _get_db_key, get_provider_keys as _get_provider_keys  # noqa: E402
from app.services.client_env import interrupt_env_lines  # noqa: E402
from app.services.model_registry import get_executable_model_ids as _get_registry_executable_model_ids  # noqa: E402
from app.services.model_registry import list_registered_models as _list_registered_models  # noqa: E402
from app.services.model_registry import resolve_executable_claude_model  # noqa: E402
from app.services.model_registry import normalize_provider as _normalize_registry_provider  # noqa: E402
from app.services.intent_router import IntentResult  # noqa: E402
from app.services import chat_interrupt_lifecycle as _interrupt_lifecycle  # noqa: E402
from app.core.interrupt_attachments import build_interrupt_image_blocks as _build_interrupt_image_blocks  # noqa: E402
from app.services import session_effort as _session_effort  # noqa: E402
from app.services.model_switch_banner import build_switch_banner as _build_switch_banner  # noqa: E402
from app.services.model_switch_banner import classify_failure_reason as _classify_failure_reason  # noqa: E402
from scripts.claude_model_contract import (  # noqa: E402
    AADS_MODEL_IDS, CONTRACT_VERSION, ModelObservation, resolve_relay_model as resolve_model,
    runtime_alias, session_key,
)

logger = logging.getLogger(__name__)
from app.services import model_roles as _mr  # noqa: E402

settings = Settings()

_CLI_NO_RESUME_HISTORY_WINDOW = int(os.getenv("AADS_CLI_HISTORY_WINDOW", "80"))
_CLI_RESUME_CONTINUITY_WINDOW = int(os.getenv("AADS_CLI_RESUME_CONTINUITY_WINDOW", "12"))

_CODEX_PROJECT_KEYS = ("AADS", "KIS", "GO100", "SF", "NTV2", "NAS", "KAKAOBOT")
_CODEX_PROJECT_CACHE_TTL_SECONDS = 30.0
_CODEX_PROJECT_CACHE: Dict[str, tuple[str, float]] = {}
_RELAY_RETRY_INTERVAL_SECONDS = float(os.getenv("AADS_RELAY_RETRY_INTERVAL_SECONDS", "3"))
_RELAY_RETRY_MAX_RETRIES = int(os.getenv("AADS_RELAY_RETRY_MAX_RETRIES", "30"))
_PROJECT_RUNTIME_HINTS = {
    "AADS": "local_workdir=/root/aads/aads-server; dashboard=/root/aads/aads-dashboard",
    "KIS": "remote_server=server-211; remote_workdir=/root/kis-autotrade-v4",
    "GO100": "remote_server=contabo14; remote_host=5.104.86.14; remote_workdir=/root/kis-autotrade-v4; separate GO100 impact from KIS impact",
    "SF": "remote_server=server-114; use project=SF for remote tools",
    "NTV2": "remote_server=server-114; use project=NTV2 for remote tools",
    "NAS": "remote_server=server-114; use project=NAS or native SSH when remote tools do not expose NAS",
    "KAKAOBOT": "use KAKAOBOT workspace context; do not silently fall back to AADS",
}

# LiteLLM 경유: 베이스 URL 단일화( _anthropic base_url == httpx URL ). 빈 env 문자열 방지.
_LITELLM_API_KEY = os.getenv("LITELLM_MASTER_KEY", "")
_LITELLM_BASE_RESOLVED = (os.getenv("LITELLM_BASE_URL") or "").strip() or "http://aads-litellm:4000"
_LITELLM_URL = _LITELLM_BASE_RESOLVED
LITELLM_BASE_URL = _LITELLM_BASE_RESOLVED

# 환경변수화: max_tokens 최고한도 (재배포 없이 .env로 조정 가능)
_MAX_TOKENS_CLAUDE = int(os.getenv("MAX_TOKENS_CLAUDE", "32768"))
_MAX_TOKENS_CLAUDE_THINKING = int(os.getenv("MAX_TOKENS_CLAUDE_THINKING", "128000"))
_MAX_TOKENS_GEMINI = int(os.getenv("MAX_TOKENS_GEMINI", "65536"))
_MAX_TOKENS_GEMINI_THINKING = int(os.getenv("MAX_TOKENS_GEMINI_THINKING", "65536"))

class _StripAuthTransport(httpx.AsyncBaseTransport):
    """SDK 자동 Authorization 헤더 제거 — LiteLLM x-api-key만 사용."""
    def __init__(self):
        self._inner = httpx.AsyncHTTPTransport()
    async def handle_async_request(self, request):
        raw = [(k, v) for k, v in request.headers.raw if k.lower() != b"authorization"]
        request.headers = httpx.Headers(raw)
        return await self._inner.handle_async_request(request)

def _is_litellm_anthropic_client(client: Any) -> bool:
    """현재 Anthropic 클라이언트가 LiteLLM 프록시 경유 클라이언트인지 판별."""
    if getattr(client, "_is_litellm_proxy", False):
        return True
    inner = getattr(client, "_client", None)
    return isinstance(getattr(inner, "_transport", None), _StripAuthTransport)

def _get_anthropic_client() -> AsyncAnthropic:
    """LiteLLM 경유 Anthropic 클라이언트 반환."""
    client = AsyncAnthropic(
        api_key=_LITELLM_API_KEY,
        base_url=_LITELLM_URL,
        http_client=httpx.AsyncClient(
            transport=_StripAuthTransport(),
            timeout=httpx.Timeout(600.0, connect=10.0),
        ),
        max_retries=5,
    )
    client._is_litellm_proxy = True
    return client

def _quota_class_http_error(status: int, exc: BaseException) -> bool:
    """402/429/403 또는 본문·메시지에 limit(한도) 포함 시 OAuth 교대 대상."""
    if status in (402, 429, 403):
        return True
    parts = [str(exc).lower()]
    body = getattr(exc, "body", None)
    if body is not None:
        try:
            parts.append(json.dumps(body).lower() if isinstance(body, (dict, list)) else str(body).lower())
        except Exception as e:
            logger.debug("json_dumps_failed_in_quota_check: %s", e)
            parts.append(str(body).lower())
    return "limit" in " ".join(parts)


def _switch_oat_token():
    """OAuth 순서 교환 후 Anthropic 직접 클라이언트로 전환(한도 회피). 직접 클라이언트 실패 시 순서 롤백."""
    global _anthropic
    from app.core.auth_provider import create_anthropic_client, rotate_oauth_primary_fallback

    if not rotate_oauth_primary_fallback():
        logger.warning("oat_token_switch: no second OAuth token — cannot rotate")
        return False
    try:
        _anthropic = create_anthropic_client()
        logger.warning("oat_token_switch: direct Anthropic client bound to new primary OAuth")
        return True
    except Exception as ex:
        logger.warning("oat_token_switch: direct client failed %s — rolling back token order", ex)
        rotate_oauth_primary_fallback()
        _anthropic = _get_anthropic_client()
        return False


_anthropic = _get_anthropic_client()

LITELLM_API_KEY = _LITELLM_API_KEY

# Claude CLI Relay (호스트에서 실행, Docker → host.docker.internal)
_CLAUDE_RELAY_URL = os.getenv("CLAUDE_RELAY_URL", "http://host.docker.internal:8199")
_CLAUDE_CLI_ENABLED = os.getenv("CLAUDE_CLI_ENABLED", "true").lower() == "true"
# 릴레이 oauth_slot: 1=Gmail, 2=Naver. 기본은 Naver 먼저 (false 로 Gmail 우선 복귀)
_CLAUDE_RELAY_NAVER_FIRST = os.getenv("CLAUDE_RELAY_NAVER_FIRST", "false").lower() in ("1", "true", "yes")

# 슬롯 쿨다운 (429/한도 오류 시 해당 슬롯 일시 건너뜀)
_SLOT_COOLDOWN: Dict[str, float] = {}  # {slot: expire_timestamp}
_COOLDOWN_SECS = 300  # 5분

import re as _re_mod  # noqa: E402

def _parse_quota_reset_seconds(error_msg: str) -> int:
    """에러 메시지에서 쿼터 복구 시간(초)을 파싱. 못 찾으면 _COOLDOWN_SECS 반환."""
    if not error_msg:
        return _COOLDOWN_SECS
    low = error_msg.lower()
    m = _re_mod.search(r'resets?\s+in\s+(\d+)\s*(hour|hr|시간)', low)
    if m:
        return int(m.group(1)) * 3600
    m = _re_mod.search(r'resets?\s+in\s+(\d+)\s*(week|주)', low)
    if m:
        return int(m.group(1)) * 7 * 86400
    m = _re_mod.search(r'resets?\s+in\s+(\d+)\s*(minute|min|분)', low)
    if m:
        return int(m.group(1)) * 60
    m = _re_mod.search(r'resets?\s+in\s+(\d+)\s*(day|일)', low)
    if m:
        return int(m.group(1)) * 86400
    # 날짜가 붙은 패턴: "resets Sep 16, 3am (Asia/Seoul)"
    #
    # Claude 주간 한도 메시지가 이 형태다. 아래 고정시각 패턴은 "resets 3am" 만
    # 받아서 여기에 매칭되지 않았고, 결국 기본값 300초로 떨어져 소진된 계정을
    # 5분마다 다시 두드렸다. 설령 시각만 잡았더라도 오늘/내일 3시로 계산해
    # 실제 리셋(3일 뒤)과 크게 어긋난다. 날짜를 함께 읽어야 한다.
    # (2026-09-12~13 실측: "resets Sep 16, 3am" → 300초로 오판)
    m = _re_mod.search(
        r'resets?\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})'
        r'(?:\s*,)?\s*(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)',
        low,
    )
    if m:
        import datetime as _dt
        _KST = _dt.timezone(_dt.timedelta(hours=9))
        _MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
                   "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
        now_kst = _dt.datetime.now(_KST)
        month = _MONTHS[m.group(1)]
        day = int(m.group(2))
        h = int(m.group(3))
        mi = int(m.group(4)) if m.group(4) else 0
        if m.group(5) == "pm" and h != 12:
            h += 12
        elif m.group(5) == "am" and h == 12:
            h = 0
        year = now_kst.year
        try:
            target = _dt.datetime(year, month, day, h, mi, tzinfo=_KST)
        except ValueError:
            return _COOLDOWN_SECS
        # 연말에 다음 해로 넘어가는 리셋을 과거로 읽지 않는다.
        if target <= now_kst - _dt.timedelta(days=180):
            try:
                target = target.replace(year=year + 1)
            except ValueError:
                return _COOLDOWN_SECS
        return max(int((target - now_kst).total_seconds()), 60)

    # 고정시각 패턴: "resets 3am (Asia/Seoul)", "resets at 3:00 AM"
    m = _re_mod.search(r'resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)(?:\s*\(?\s*(?:asia/seoul|kst)\s*\)?)?', low)
    if m:
        import datetime as _dt
        _KST = _dt.timezone(_dt.timedelta(hours=9))
        now_kst = _dt.datetime.now(_KST)
        h = int(m.group(1))
        mi = int(m.group(2)) if m.group(2) else 0
        if m.group(3) == 'pm' and h != 12:
            h += 12
        elif m.group(3) == 'am' and h == 12:
            h = 0
        target = now_kst.replace(hour=h, minute=mi, second=0, microsecond=0)
        if target <= now_kst:
            target += _dt.timedelta(days=1)
        return max(int((target - now_kst).total_seconds()), 60)
    if "exceeded your current quota" in low or "billing details" in low:
        return 86400
    return _COOLDOWN_SECS

def _format_reset_kst(seconds: int) -> str:
    """복구까지 남은 초를 KST 시각 문자열로 변환."""
    import datetime as _dt
    reset_at = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=9))) + _dt.timedelta(seconds=seconds)
    if seconds >= 86400:
        return f"약 {seconds // 86400}일 후 ({reset_at.strftime('%m/%d %H:%M')} KST)"
    if seconds >= 3600:
        return f"약 {seconds // 3600}시간 후 ({reset_at.strftime('%H:%M')} KST)"
    return f"약 {seconds // 60}분 후 ({reset_at.strftime('%H:%M')} KST)"

def _parse_rl_reset_ms(headers=None):
    if not headers:
        return None
    ra = headers.get("retry-after") or headers.get("Retry-After")
    if ra:
        try:
            return _time_mod.time() + float(ra)
        except (ValueError, TypeError):
            pass
    rr = headers.get("x-ratelimit-reset") or headers.get("X-RateLimit-Reset")
    if rr:
        try:
            return float(rr)
        except (ValueError, TypeError):
            pass
    return None

def _mark_slot_cooldown(slot: str, headers=None, duration_override: int = None) -> None:
    """429/한도 오류 시 슬롯 쿨다운. 헤더 기반 해제 시각, 없으면 5분."""
    if duration_override:
        expire = _time_mod.time() + duration_override
    else:
        expire = _parse_rl_reset_ms(headers)
        if expire is None:
            expire = _time_mod.time() + _COOLDOWN_SECS
    _SLOT_COOLDOWN[slot] = expire
    until_str = _time_mod.strftime("%H:%M:%S", _time_mod.localtime(expire))
    logger.info("slot_cooldown_set: slot=%s until=%s", slot, until_str)

def _is_slot_available(slot: str) -> bool:
    """슬롯이 쿨다운 중이 아닌지 확인. 만료 시 자동 해제."""
    expire = _SLOT_COOLDOWN.get(slot, 0)
    if _time_mod.time() >= expire:
        _SLOT_COOLDOWN.pop(slot, None)
        return True
    return False

# 모델 전용 한도는 (슬롯, 모델)만 제한한다.
_MODEL_LIMITS: Dict[tuple, float] = {}
_MODEL_LIMIT_MAX_SECS = 3600


def _is_model_only_limit(event: Dict[str, Any]) -> bool:
    limit_type = event.get("rate_limit_type")
    return isinstance(limit_type, str) and limit_type.startswith("seven_day_")


def _mark_model_limited(slot: str, model: str, event: Dict[str, Any]) -> None:
    try:
        seconds = float(event.get("retry_after"))
    except (TypeError, ValueError):
        seconds = float(_parse_quota_reset_seconds(str(event.get("content") or "")))
    if not 0 < seconds <= _MODEL_LIMIT_MAX_SECS:
        seconds = _MODEL_LIMIT_MAX_SECS
    _MODEL_LIMITS[(str(slot), model)] = _time_mod.time() + seconds
    logger.warning("model_limit_set: slot=%s model=%s type=%s seconds=%d",
                   slot, model, event.get("rate_limit_type"), seconds)


def _is_model_limited(slot: str, model: str) -> bool:
    key = (str(slot), model)
    if _time_mod.time() < _MODEL_LIMITS.get(key, 0):
        return True
    _MODEL_LIMITS.pop(key, None)
    return False


# Agent SDK OAuth 토큰 — auth_provider 경유 (R-AUTH)
from app.core.claude_slots import CLAUDE_SLOTS as _CLAUDE_SLOTS  # noqa: E402
from app.core.auth_provider import (  # noqa: E402
    LAST_RESORT_SLOTS as _AP_LAST_RESORT_SLOTS,
    get_disabled_anthropic_slots as _ap_get_disabled_slots,
    is_container_env_token_disabled as _ap_env_token_disabled,
    get_oauth_tokens as _ap_get_tokens,
    get_oauth_key_records_async as _ap_get_key_records_async,
    get_token_labels as _ap_get_labels,
    set_token_order as _ap_set_order,
)
from app.core.llm_key_provider import mark_key_rate_limited as _mark_key_rate_limited  # noqa: E402
from app.services.oauth_usage_tracker import log_usage as _log_oauth_usage  # noqa: E402


def get_key_order() -> List[Dict[str, str]]:
    """현재 키 순서 반환 (프론트 표시용). auth_provider 위임."""
    return _ap_get_labels()


def set_key_order(primary: str) -> bool:
    """키 순서 변경. auth_provider 위임."""
    return _ap_set_order(primary)


# 알려진 릴레이 슬롯(app/core/claude_slots.py). 여기에 없는 슬롯은 주소 지정이 불가능하므로 버린다.
_KNOWN_SLOTS = _CLAUDE_SLOTS

# 최후 수단 슬롯 — 1·2 가 모두 불가능할 때만 집는다.
#
# 슬롯 3 은 진아 계정이고 AADS 것이 아니다. 쓰이면 진아 쪽 한도가 줄어든다.
# DB priority 로만 뒤에 두면 누군가 우선순위를 만지는 순간 앞으로 올라오므로,
# 순서를 코드에서 못박는다. 대표님 지시(2026-09-15): 슬롯 3 으로 등록하되
# 먼저 집히면 안 된다.
_LAST_RESORT_SLOTS = _AP_LAST_RESORT_SLOTS


# 최후 수단 슬롯이 실제로 쓰인 시각(프로세스 내 스로틀). 알림 자체가
# 요청마다 DB를 때리지 않게 한다.
_LAST_RESORT_NOTIFIED: Dict[str, float] = {}
_LAST_RESORT_NOTIFY_SECS = 3600


async def _alert_last_resort_slot(slot: str, model: str, session_id: Optional[str]) -> None:
    """남의 계정 한도를 쓰기 시작하면 대표님께 알린다.

    모르게 새는 것이 가장 나쁘다. 슬롯 3(진아 계정)은 1·2 가 모두 막혔을
    때만 잡히므로, 이 알림이 뜬다는 것은 AADS 두 계정이 동시에 불가능해졌다는
    신호이기도 하다.
    """
    now = _time_mod.time()
    if now - _LAST_RESORT_NOTIFIED.get(slot, 0.0) < _LAST_RESORT_NOTIFY_SECS:
        return
    _LAST_RESORT_NOTIFIED[slot] = now
    try:
        from app.services import ohvis_alert

        await ohvis_alert.notify(
            "진아 계정(슬롯 %s) 사용 시작" % slot,
            "AADS 슬롯 1·2 가 모두 불가능해 진아 계정으로 응답했습니다. "
            "모델=%s 세션=%s. 진아 한도가 줄어듭니다." % (model, str(session_id or "-")[:8]),
            severity=ohvis_alert.WARNING,
            category="oauth_slot",
            project="AADS",
            dedupe_minutes=60,
        )
    except Exception as exc:
        logger.warning("last_resort_alert_failed slot=%s: %s", slot, str(exc)[:120])


def _slot_sort_key(slot: str, record: Dict[str, Any]) -> Tuple[int, int, str]:
    """최후 수단 슬롯을 우선순위와 무관하게 맨 뒤로 보낸다."""
    try:
        priority = int(record.get("priority", 9999) or 9999)
    except (TypeError, ValueError):
        priority = 9999
    return (1 if slot in _LAST_RESORT_SLOTS else 0, priority, slot)


async def _slot_gate_enabled(slot: str) -> bool:
    """최후 수단 슬롯의 수동 스위치. 못 읽으면 꺼진 것으로 본다."""
    try:
        from app.services.slot_gate import is_enabled

        return await is_enabled(slot)
    except Exception as exc:
        logger.warning("slot_gate_unavailable slot=%s: %s", slot, str(exc)[:120])
        return False


async def _slot_assigned_to_project(slot: str, project: str) -> bool:
    """이 프로젝트에 이 슬롯이 배정돼 있나. 못 읽으면 배정 없음으로 본다."""
    if not project:
        return False
    try:
        from app.services.slot_projects import is_assigned

        return await is_assigned(slot, project)
    except Exception as exc:
        logger.debug("slot_assignment_lookup_failed: %s", str(exc)[:120])
        return False


async def _session_project_key(session_id: Optional[str]) -> str:
    """이 대화가 속한 프로젝트 키. 못 찾으면 빈 문자열."""
    if not session_id:
        return ""
    try:
        from app.services.slot_projects import project_of_session

        return await project_of_session(str(session_id))
    except Exception as exc:
        logger.debug("session_project_lookup_failed: %s", str(exc)[:120])
        return ""


async def _get_claude_slot_records(project: str = "") -> Dict[str, Dict[str, Any]]:
    """Anthropic DB priority를 relay slot 기준으로 재구성.

    `project` 가 주어지고 그 프로젝트에 배정된 슬롯이면, 최후 수단 스위치를
    묻지 않는다 — 배정한 것 자체가 허락이다 (2026-09-15 대표님 지시).
    """
    try:
        records = await _ap_get_key_records_async(include_rate_limited=True)
    except Exception as e:
        logger.warning("oauth_slot_records_failed: %s", e)
        records = []
    slot_records: Dict[str, Dict[str, Any]] = {}
    dropped: List[str] = []
    # DB 에서 꺼진(is_active=false, CEO 수동 끄기 포함) 슬롯. 키 조회가 실패해 env
    # 폴백 레코드가 돌아온 경우에도 꺼진 계정이 후보로 되살아나지 않게 한다.
    disabled_slots = set(await _ap_get_disabled_slots())
    # 대표님이 꺼 둔 슬롯은 "사고" 가 아니다. 충돌 경고에 섞으면 진짜 충돌이
    # 묻힌다 — 오늘 하루 고친 것의 절반이 그런 거짓 경보였다.
    gated_off: List[str] = []
    for record in records:
        slot = str(record.get("slot", "") or "")
        if slot not in _KNOWN_SLOTS:
            dropped.append("%s(slot=%r)" % (record.get("label") or record.get("key_name"), slot))
            continue
        if slot in disabled_slots:
            continue
        if (
            slot in _LAST_RESORT_SLOTS
            and not await _slot_assigned_to_project(slot, project)
            and not await _slot_gate_enabled(slot)
        ):
            # 대표님이 켜지 않은 최후 수단 슬롯은 후보에 넣지 않는다.
            # 순서만 뒤로 미루면, 1·2 가 동시에 막히는 날 아무도 켜지 않았는데
            # 남의 한도가 새어나간다.
            #
            # 다만 그 프로젝트에 **배정된** 슬롯이면 묻지 않는다. 배정이
            # 곧 허락이고, 그러지 않으면 배정해 두고도 스위치를 또 켜야 한다.
            gated_off.append("%s(slot=%s)" % (record.get("label") or record.get("key_name"), slot))
            continue
        if slot in slot_records:
            # 같은 슬롯을 두 계정이 차지하면 뒤엣것이 조용히 버려져 폴백이
            # 한 계정으로 줄어든다. 2026-09-12에 이 상태로 교차 폴백이 사라졌다.
            dropped.append("%s(slot=%s 중복)" % (record.get("label") or record.get("key_name"), slot))
            continue
        slot_records[slot] = record
    if gated_off:
        logger.info("oauth_slot_gated_off: %s (대표님이 꺼 둔 최후 수단 계정)", ", ".join(gated_off))
    if dropped and len(records) - len(gated_off) > len(slot_records):
        logger.warning(
            "oauth_slot_collision: 계정 %d개 중 %d개만 슬롯 확보 — 교차 폴백 축소. 제외=%s",
            len(records), len(slot_records), ", ".join(dropped),
        )
    return slot_records


def _is_db_slot_rate_limited(record: Optional[Dict[str, Any]]) -> bool:
    if not record:
        return False
    until = record.get("rate_limited_until")
    if not until:
        return False
    if isinstance(until, datetime):
        target = until
    else:
        try:
            target = datetime.fromisoformat(str(until).replace("Z", "+00:00"))
        except Exception:
            return False
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return target > datetime.now(timezone.utc)

# AADS session_id → CLI session_id 매핑 (대화 이어가기용)
_cli_session_map: Dict[str, str] = {}  # {"<aads_session_id>@<slot>": cli_session_id}


def _cli_session_key(session_id: Optional[str], slot: Optional[str] = None, model: Optional[str] = None) -> str:
    """릴레이의 _session_key 와 같은 규칙. 슬롯별로 CLI 세션을 구분한다."""
    return session_key(session_id, slot, model)

_SESSION_BOUND_TOOLS = {
    "pipeline_runner_submit",
    "pipeline_runner_submit_batch",
    "pipeline_c_start",
    "pipeline_runner_status",
    "check_task_status",
    "check_directive_status",
    # 담당끼리 묻는 길. 원세션을 잃으면 질문 자체가 나가지 못한다 —
    # env·contextvar 말고도 도구 입력으로 한 번 더 실어 보낸다.
    "ask_session",
}


def _bind_tool_session_input(
    tool_name: str,
    tool_input: Optional[Dict[str, Any]],
    session_id: Optional[str],
) -> Dict[str, Any]:
    """Attach the active AADS chat session before displaying/executing tools."""
    bound = dict(tool_input or {})
    active_session = str(session_id or "").strip()
    if not active_session or tool_name not in _SESSION_BOUND_TOOLS:
        return bound

    scope = str(bound.get("scope") or "").strip().lower()
    if scope in {"all", "global", "*"}:
        return bound

    supplied_session = str(bound.get("session_id") or "").strip()
    if tool_name in {"pipeline_runner_submit", "pipeline_runner_submit_batch", "pipeline_c_start"}:
        if supplied_session and supplied_session != active_session:
            logger.warning(
                "runner_session_override_before_tool_call: tool=%s supplied=%s current=%s",
                tool_name,
                supplied_session[:8],
                active_session[:8],
            )
        bound["session_id"] = active_session
    elif not supplied_session:
        bound["session_id"] = active_session

    return bound

_INTENT_POLICY_CACHE_TTL_SECONDS = 300
_INTENT_POLICY_CACHE: Dict[str, Any] = {"expires_at": 0.0, "policies": {}}
_INTENT_POLICY_MODEL_ALIASES = _mr.live_map("intent_policy_model_aliases")
_INTENT_POLICY_CLAUDE_RANK = _mr.live_value_map("intent_policy_claude_rank")
_INTENT_POLICY_RANK_MODEL = _mr.LiveMap(
    lambda: {rank: model for model, rank in _INTENT_POLICY_CLAUDE_RANK.items()}, "intent_policy_rank_model"
)
# 상한형 라우팅 섀도 전용. live 경로(_INTENT_POLICY_CLAUDE_RANK)에 claude-opus-5 를 넣으면
# 플래그와 무관하게 실서빙 강등이 양방향으로 바뀌므로, 섀도 계산에서만 rank 3 으로 취급한다.
_CEILING_SHADOW_RANK = _mr.LiveMap(
    lambda: {**_INTENT_POLICY_CLAUDE_RANK, **_mr.role_value_map("ceiling_shadow_rank_extra")}, "ceiling_shadow_rank"
)
_CEILING_LIVE_SOURCES = frozenset({"auto_reaction_default"})
_HAIKU_FALLBACK_INTENTS = {"greeting", "casual"}
_SONNET_INTENTS = {
    "search", "url_read", "browser", "task_query",
    "service_inspection", "code_explorer", "analyze_changes",
}


def _normalize_intent_policy_model(model: Any) -> str:
    model_name = str(model or "").strip()
    return _INTENT_POLICY_MODEL_ALIASES.get(model_name, model_name)


# mixture/auto 기본 모델 DB 캐시 (TTL 60초)
_LLM_DEFAULT_CACHE: Dict[str, Any] = {"expires_at": 0.0, "model": None}


async def _get_default_llm_model_from_db() -> Optional[str]:
    """DB model_routing_preferences 에서 route_key="llm", is_default=True, is_enabled=True 인
    기본 모델을 조회한다. TTL 60초 캐시 적용. 실패 시 None 반환 (폴백은 호출자에서 처리)."""
    now = _time_mod.monotonic()
    cached_expires = float(_LLM_DEFAULT_CACHE.get("expires_at") or 0.0)
    cached_model = _LLM_DEFAULT_CACHE.get("model")
    if cached_expires > now and cached_model is not None:
        return cached_model
    try:
        try:
            from app.db import get_pool  # type: ignore
        except ImportError:
            from app.core.db_pool import get_pool
        pool = get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT provider, model_id FROM model_routing_preferences "
                "WHERE route_key = 'llm' AND is_default = TRUE AND is_enabled = TRUE "
                "LIMIT 1"
            )
        if row:
            provider = (row["provider"] or "").strip().lower()
            model_id = (row["model_id"] or "").strip()
            result = model_id if provider == "anthropic" else f"{provider}:{model_id}"
            _LLM_DEFAULT_CACHE["model"] = result
            _LLM_DEFAULT_CACHE["expires_at"] = now + 60.0
            logger.info("llm_default_from_db: provider=%s model_id=%s → %s", provider, model_id, result)
            return result
    except Exception as e:
        logger.warning("llm_default_db_lookup_failed: %s", e)
    return None


# Codex 도 주간 한도를 다 쓰면 에러가 아니라 "200 + 0토큰"을 돌려준다. 그래서
# output_validator 가 사후에 "내용 없음"으로 잡을 때까지 재시도를 낭비하고, 사용자에게는
# 진행 서술만 남은 채 끝난 턴이 보인다(2026-09-12 세션 2c929b8e). 릴레이의 /codex-usage 가
# used_percent 를 정확히 알려주고 있었는데 라우팅이 이 값을 전혀 보지 않았다.
def _load_relay_shared_secret() -> str:
    """릴레이 공유 시크릿. env 우선, 없으면 마운트된 파일."""
    secret = (os.getenv("CLAUDE_RELAY_SHARED_SECRET") or "").strip()
    if secret:
        return secret
    try:
        from pathlib import Path as _Path
        return _Path(os.getenv(
            "CLAUDE_RELAY_SHARED_SECRET_FILE",
            "/app/scripts/claude_relay_secret.txt",
        )).read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def _codex_to_claude_equivalent(model: Any) -> str:
    """Codex 모델을 같은 급의 Claude 모델로 대응시킨다."""
    m = str(model or "").lower()
    if any(marker in m for marker in _mr.role_list("codex_premium_markers")):
        return _mr.role_scalar("codex_premium_claude_equivalent")
    return os.getenv("AADS_CODEX_BYPASS_MODEL", _mr.role_scalar("codex_bypass_claude_model"))


_CODEX_QUOTA_CACHE: Dict[str, Any] = {"ts": 0.0, "blocked": False, "detail": ""}
_CODEX_QUOTA_TTL_SEC = int(os.getenv("AADS_CODEX_QUOTA_TTL_SEC", "60"))


async def _codex_account_with_headroom() -> str:
    """한도가 남아 있는 다른 코덱스 계정 이름. 없으면 빈 문자열.

    판단 근거는 `codex_usage_snapshots`(계정별 수집본) + `llm_api_keys` 다.
    릴레이 `/codex-usage` 는 계정 하나만 보므로 여기서 보완한다.
    """
    try:
        from app.db import get_pool  # type: ignore
    except ImportError:
        from app.core.db_pool import get_pool

    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT k.key_name, s.used_percent
            FROM llm_api_keys k
            JOIN codex_usage_snapshots s ON s.key_name = k.key_name
            WHERE k.provider = 'codex'
              AND k.is_active
              AND (k.rate_limited_until IS NULL OR k.rate_limited_until <= NOW())
              AND COALESCE(s.used_percent, 0) < 100
              -- 한도가 남아도 자격증명이 죽었으면 쓸 수 없다. 2026-09-19 실측:
              -- CODEX_OAUTH_JINAH 는 37% 인데 access_token 이 만료돼 호출이 전부
              -- 실패했다. 한도만 보고 통과시키면 codex 로 보냈다가 빈 응답을 받는다.
              AND COALESCE(s.auth_usable, TRUE)
            ORDER BY k.priority, k.id
            LIMIT 1
            """
        )
    if not row:
        return ""
    return "%s=%s%%" % (row["key_name"], row["used_percent"])


async def _codex_account_order_for_project(project: str) -> Optional[List[str]]:
    """회사 배정을 반영한 Codex 계정 순서.

    ``None`` 은 DB 조회 실패라 릴레이의 기존 전역 순서를 유지하라는 뜻이고,
    빈 목록은 현재 사용할 수 있는 활성 계정이 없다는 뜻이다.
    """
    try:
        try:
            from app.db import get_pool  # type: ignore
        except ImportError:
            from app.core.db_pool import get_pool
        from app.services.slot_projects import order_codex_accounts_for_project

        rows = await get_pool().fetch(
            "SELECT key_name FROM llm_api_keys "
            "WHERE provider = 'codex' AND is_active "
            "AND (rate_limited_until IS NULL OR rate_limited_until <= NOW()) "
            "ORDER BY priority, id"
        )
        accounts = [str(row["key_name"]) for row in rows]
        return await order_codex_accounts_for_project(accounts, project)
    except Exception as exc:
        logger.warning("codex_company_account_order_failed: %s", str(exc)[:160])
        return None


async def _codex_quota_exhausted() -> Tuple[bool, str]:
    """Codex 주간 한도가 소진되었는가. (차단여부, 사유) 반환."""
    now = _time_mod.time()
    if now - float(_CODEX_QUOTA_CACHE.get("ts") or 0) < _CODEX_QUOTA_TTL_SEC:
        return bool(_CODEX_QUOTA_CACHE.get("blocked")), str(_CODEX_QUOTA_CACHE.get("detail") or "")

    blocked, detail = False, ""
    try:
        headers = {}
        secret = _load_relay_shared_secret()
        if secret:
            headers["X-Claude-Relay-Secret"] = secret
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
            resp = await client.get("{}/codex-usage".format(_CLAUDE_RELAY_URL), headers=headers)
        if resp.status_code == 200:
            payload = resp.json()
            limits = payload.get("limits") or []
            # 주 한도(limit_id="codex")만 본다. codex_bengalfox 가 0% 여도 주 한도가
            # 차면 CLI 가 통째로 거부한다("You've hit your usage limit"). 2026-09-12 에
            # bengalfox=0%, codex=100% 상태에서 직접 호출해 확인했다 — 별도 집계일 뿐
            # 대체 경로가 아니므로, 여유가 있다고 보아 통과시키면 안 된다.
            primary_names = ("codex", "codex_cli", "primary")
            chosen = None
            for lim in limits:
                if str(lim.get("limit_id") or "").lower() in primary_names:
                    chosen = lim
                    break
            if chosen is None and limits:
                chosen = limits[0]
            if chosen is not None:
                pct = ((chosen.get("primary") or {}).get("used_percent"))
                # 값이 없으면 막지 않는다(조회 실패로 서비스를 멈추지 않는다).
                if pct is not None and float(pct) >= 100.0:
                    blocked = True
                    detail = "%s=%s%%" % (chosen.get("limit_id") or "codex", pct)
    except Exception as e:
        logger.debug("codex quota lookup failed: %s", str(e)[:120])

    # 릴레이의 /codex-usage 는 레거시 홈(/root/.codex) 한 계정만 본다. 계정이
    # 둘 이상이면 그 값으로 codex 전체를 막는 것은 틀린다 — 2026-09-19 실측:
    # CODEX_OAUTH_MAIN 100%, CODEX_OAUTH_JINAH 37% 인데 preflight 가 codex 를
    # 통째로 건너뛰어 채팅에서 Sol 을 골라도 Claude 로 우회했다. 한도가 남은
    # 계정이 하나라도 있으면 막지 않는다(릴레이가 계정을 골라 바인딩한다).
    if blocked:
        try:
            other = await _codex_account_with_headroom()
        except Exception as e:  # 조회 실패로 서비스를 멈추지 않는다
            logger.debug("codex account headroom lookup failed: %s", str(e)[:120])
            other = ""
        if other:
            logger.info("codex_preflight_pass: %s 소진이지만 %s 에 한도 남음", detail, other)
            blocked, detail = False, ""

    _CODEX_QUOTA_CACHE.update({"ts": now, "blocked": blocked, "detail": detail})
    return blocked, detail


async def _get_codex_cli_fallback_model_from_db() -> str:
    """Return the configured Codex fallback model instead of hard-coding a runtime downgrade."""
    await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
    configured_models: list[str] = []
    try:
        try:
            from app.db import get_pool  # type: ignore
        except ImportError:
            from app.core.db_pool import get_pool
        pool = get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT provider, model_id
                FROM model_routing_preferences
                WHERE route_key = ANY($1::text[])
                  AND provider = 'codex'
                  AND is_default = TRUE
                  AND is_enabled = TRUE
                ORDER BY CASE route_key
                    WHEN 'runner_llm' THEN 1
                    WHEN 'llm' THEN 2
                    WHEN 'code_exec' THEN 3
                    ELSE 9
                  END,
                  display_order ASC
                """,
                ["runner_llm", "llm", "code_exec"],
            )
        configured_models.extend(str(row["model_id"] or "").strip() for row in rows)
    except Exception as e:
        logger.warning("codex_fallback_db_lookup_failed: %s", e)

    configured_models.append(str(await _get_default_llm_model_from_db() or "").strip())
    for configured in configured_models:
        value = configured
        if value.startswith("codex:"):
            value = value.split(":", 1)[1].strip()
        if value in _CODEX_MODELS:
            return value

    _legacy_default = _mr.role_scalar("codex_legacy_fallback_model")
    legacy_model = os.getenv("AADS_CODEX_LEGACY_FALLBACK_MODEL", _legacy_default).strip()
    return legacy_model if legacy_model in _CODEX_MODELS else _legacy_default


_AUTO_ROUTED_DB_DEFAULT_MODELS = _mr.live_set("auto_routed_db_default_models")


def invalidate_intent_policy_cache() -> None:
    _INTENT_POLICY_CACHE["policies"] = {}
    _INTENT_POLICY_CACHE["expires_at"] = 0.0


async def _load_intent_policies() -> Dict[str, Dict[str, Any]]:
    now = _time_mod.monotonic()
    cached_policies = _INTENT_POLICY_CACHE.get("policies")
    cached_expires_at = float(_INTENT_POLICY_CACHE.get("expires_at") or 0.0)
    if isinstance(cached_policies, dict) and cached_expires_at > now:
        return cached_policies

    try:
        try:
            from app.db import get_pool  # type: ignore
        except ImportError:
            from app.core.db_pool import get_pool

        pool = get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT intent, default_model, cascade_downgrade, allowed_models FROM intent_policies"
            )
    except Exception as exc:
        logger.warning("intent_policies_load_failed: %s", exc)
        _INTENT_POLICY_CACHE["policies"] = {}
        _INTENT_POLICY_CACHE["expires_at"] = now + _INTENT_POLICY_CACHE_TTL_SECONDS
        return {}

    policies: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        record = dict(row)
        intent = str(record.get("intent") or "").strip()
        if not intent:
            continue

        allowed_models: List[str] = []
        for allowed_model in record.get("allowed_models") or []:
            normalized_model = _normalize_intent_policy_model(allowed_model)
            if normalized_model and normalized_model not in allowed_models:
                allowed_models.append(normalized_model)

        policies[intent] = {
            "default_model": _normalize_intent_policy_model(record.get("default_model")),
            "cascade_downgrade": bool(record.get("cascade_downgrade")),
            "allowed_models": allowed_models,
        }

    _INTENT_POLICY_CACHE["policies"] = policies
    _INTENT_POLICY_CACHE["expires_at"] = now + _INTENT_POLICY_CACHE_TTL_SECONDS
    return policies


def _resolve_intent_policy_cascade_model(
    current_model: str,
    policy: Optional[Dict[str, Any]],
    rank_map: Optional[Dict[str, int]] = None,
) -> Optional[str]:
    if not policy:
        return None

    rank_map = _INTENT_POLICY_CLAUDE_RANK if rank_map is None else rank_map
    current_policy_model = _normalize_intent_policy_model(current_model)
    current_rank = rank_map.get(current_policy_model)
    if current_rank is None:
        return None

    allowed_models = [
        _normalize_intent_policy_model(model)
        for model in (policy.get("allowed_models") or [])
    ]
    allowed_claude_ranks = sorted(
        {
            rank_map[model]
            for model in allowed_models
            if model in rank_map
        }
    )
    if not allowed_claude_ranks:
        default_model = _normalize_intent_policy_model(policy.get("default_model"))
        default_rank = rank_map.get(default_model)
        if default_rank is not None:
            allowed_claude_ranks = [default_rank]

    if not allowed_claude_ranks:
        return None

    target_rank: Optional[int] = None
    if bool(policy.get("cascade_downgrade")):
        candidate_ranks = [rank for rank in allowed_claude_ranks if rank <= current_rank]
        if candidate_ranks:
            target_rank = min(candidate_ranks)
    elif current_rank not in allowed_claude_ranks:
        candidate_ranks = [rank for rank in allowed_claude_ranks if rank <= current_rank]
        if candidate_ranks:
            target_rank = max(candidate_ranks)

    if target_rank is None or target_rank >= current_rank:
        return None
    return _INTENT_POLICY_RANK_MODEL.get(target_rank)


def _resolve_legacy_intent_cascade_model(current_model: str, intent: str) -> Optional[str]:
    if intent in _HAIKU_FALLBACK_INTENTS and current_model in _mr.role_list("intent_cascade_haiku_sources"):
        return _mr.role_scalar("light_chat_model")
    if intent in _SONNET_INTENTS and current_model in _mr.role_list("intent_cascade_sonnet_sources"):
        return _mr.role_scalar("default_chat_model")
    return None


def _build_intent_resolution_result(
    *,
    intent: str,
    input_model: str,
    resolved_model: Optional[str],
    applied: bool,
    reason: str,
    source: str,
) -> Dict[str, Any]:
    return {
        "intent": intent,
        "input_model": input_model,
        "selected_model": resolved_model or input_model,
        "applied": bool(applied),
        "reason": reason,
        "source": source,
    }


def _summarize_intent_resolution_diff(
    legacy_result: Dict[str, Any],
    db_result: Dict[str, Any],
) -> Optional[str]:
    differences: List[str] = []
    if legacy_result.get("selected_model") != db_result.get("selected_model"):
        differences.append(
            "selected_model: "
            f"{legacy_result.get('selected_model')} -> {db_result.get('selected_model')}"
        )
    if bool(legacy_result.get("applied")) != bool(db_result.get("applied")):
        differences.append(
            "applied: "
            f"{legacy_result.get('applied')} -> {db_result.get('applied')}"
        )
    if not differences:
        return None
    return "; ".join(differences)


async def _append_governance_audit_log(
    *,
    event: str,
    mode: str,
    legacy_result: Dict[str, Any],
    db_result: Dict[str, Any],
    diff_summary: str,
    trace_id: Optional[str] = None,
) -> None:
    try:
        try:
            from app.db import get_pool  # type: ignore
        except ImportError:
            from app.core.db_pool import get_pool

        pool = get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO governance_audit_log (
                    event, mode, legacy_result, db_result, diff_summary, trace_id
                )
                VALUES ($1, $2, $3::jsonb, $4::jsonb, $5, $6)
                """,
                event,
                mode,
                json.dumps(legacy_result),
                json.dumps(db_result),
                diff_summary,
                (trace_id or "")[:64] or None,
            )
    except asyncpg.UndefinedTableError:
        logger.debug("governance_audit_log_table_missing")
    except Exception as exc:
        logger.warning("governance_audit_log_write_failed: %s", exc)


def _ceiling_shadow_candidate(
    intent: str,
    current_model: str,
    policy: Optional[Dict[str, Any]],
) -> Optional[str]:
    """섀도 랭크 맵으로 계산한 상한 후보. 강등이 없으면 None. 부작용 없음."""
    if not intent:
        return None
    return _resolve_intent_policy_cascade_model(current_model, policy, _CEILING_SHADOW_RANK)


async def _record_ceiling_shadow(
    *,
    intent: str,
    current_model: str,
    skip_reason: str,
    turn_source: str,
    session_id: Optional[str] = None,
) -> Optional[str]:
    """강등이 건너뛰어진 턴에서 상한 정책이 골랐을 모델을 기록한다. 후보를 돌려주되 모델은 바꾸지 않는다."""
    try:
        policy = (await _load_intent_policies()).get(intent)
        candidate = _ceiling_shadow_candidate(intent, current_model, policy)
        if not candidate:
            return None
        served = _build_intent_resolution_result(
            intent=intent,
            input_model=current_model,
            resolved_model=None,
            applied=False,
            reason=skip_reason,
            source=turn_source,
        )
        would = _build_intent_resolution_result(
            intent=intent,
            input_model=current_model,
            resolved_model=candidate,
            applied=True,
            reason="ceiling would_select",
            source="ceiling_shadow",
        )
        await _append_governance_audit_log(
            event="ceiling_shadow",
            mode="shadow",
            legacy_result=served,
            db_result=would,
            diff_summary=f"selected_model: {current_model} -> {candidate} (skipped: {skip_reason})",
            trace_id=session_id,
        )
        return candidate
    except Exception as exc:
        logger.warning("ceiling_shadow_record_failed: %s", exc)
        return None


_SYSTEM_TURN_FLAG = "system_turn_routing_live"
_SYSTEM_TURN_INTENTS_ENV = "SYSTEM_TURN_ROUTING_INTENTS"
# system_trigger 는 milestone_review·goals 처럼 response_mode="quality" 판정 턴이 섞여 있어 기본 목록에 없다.
_SYSTEM_TURN_INTENTS_DEFAULT = "runner_response,runner_notification"


def _system_turn_live_intents() -> frozenset:
    raw = os.getenv(_SYSTEM_TURN_INTENTS_ENV)
    if raw is None:
        raw = _SYSTEM_TURN_INTENTS_DEFAULT
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def _is_runnable_registry_row(row: Optional[Dict[str, Any]]) -> bool:
    if not row:
        return False
    return row.get("is_active") is not False and row.get("is_executable") is not False and not row.get("retired_at")


async def _plan_system_turn_route(*, route_intent: str, served_model: str) -> Dict[str, Any]:
    """시스템 발신 턴의 intent_policies 후보와 적용 가능 여부. 부작용 없음(조회만)."""
    plan: Dict[str, Any] = {
        "would_select": None, "resolved_model": None, "applicable": False,
        "executable": None, "reason": "policy_undefined",
    }
    policy = (await _load_intent_policies()).get(route_intent)
    candidate = str((policy or {}).get("default_model") or "").strip()
    if not candidate:
        return plan
    plan["would_select"] = candidate
    if _normalize_intent_policy_model(served_model) == candidate:
        plan["reason"] = "same_model"
        return plan
    provider, raw_model = _split_provider_qualified_model(candidate)
    resolved, row = await _resolve_registered_model_alias(raw_model, provider=provider)
    plan["executable"] = _is_runnable_registry_row(row)
    if not plan["executable"]:
        plan["reason"] = "candidate_not_executable"
        return plan
    cur_rank = _CEILING_SHADOW_RANK.get(_normalize_intent_policy_model(served_model))
    cand_rank = _CEILING_SHADOW_RANK.get(candidate)
    if cur_rank is not None and cand_rank is not None and cand_rank > cur_rank:
        plan["reason"] = "would_upgrade"
        return plan
    plan["resolved_model"] = resolved
    plan["applicable"] = True
    plan["reason"] = "ok"
    return plan


async def _route_system_origin_turn(
    *,
    contract: Any,
    served_model: str,
    session_id: Optional[str] = None,
) -> Optional[str]:
    """시스템 발신 턴: 섀도(항상)를 기록하고, live 플래그·대상 intent 일 때만 적용할 모델을 돌려준다."""
    try:
        memo = getattr(contract, "system_turn_route", None)
        if memo is not None:
            return memo.get("apply_model")
        route_intent = str(getattr(contract, "system_origin_intent", "") or "")
        plan = await _plan_system_turn_route(route_intent=route_intent, served_model=served_model)
        reason = plan["reason"]
        apply_model: Optional[str] = None
        if plan["applicable"]:
            if route_intent not in _system_turn_live_intents():
                reason = "intent_not_in_live_list"
            else:
                from app.core.feature_flags import get_flag

                if await get_flag(_SYSTEM_TURN_FLAG, default=False):
                    apply_model = plan["resolved_model"]
        contract.system_turn_route = {"apply_model": apply_model, "reason": reason}
        would = plan["would_select"]
        await _append_governance_audit_log(
            event="system_turn_shadow",
            mode="live" if apply_model else "shadow",
            legacy_result={
                "served": served_model, "intent": route_intent, "source": getattr(contract, "source", None),
            },
            db_result={
                "would_select": would,
                "intent": route_intent,
                "intent_override": getattr(contract, "intent_override", None),
                "response_mode": getattr(contract, "response_mode", None),
                "executable": plan["executable"],
                "applied": bool(apply_model),
                "reason": reason,
            },
            diff_summary=(
                f"selected_model: {served_model} -> {would} ({reason})" if would
                else f"policy undefined for intent={route_intent}"
            ),
            trace_id=session_id,
        )
        if apply_model:
            contract.note_switch(
                served_model, apply_model,
                reason=f"시스템 발신 턴 라우팅({route_intent})", kind="system_turn_route",
            )
        return apply_model
    except Exception as exc:
        logger.warning("system_turn_route_failed: %s", exc)
        return None


async def _resolve_governed_intent_model(
    *,
    intent: str,
    current_model: str,
    session_id: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
    from app.core.feature_flags import get_flag

    db_primary = await get_flag("intent_policies_db_primary", default=False)
    intent_policies = await _load_intent_policies()
    intent_policy = intent_policies.get(intent)

    legacy_model = _resolve_legacy_intent_cascade_model(current_model, intent)
    db_model = _resolve_intent_policy_cascade_model(current_model, intent_policy)

    legacy_reason = "legacy no change"
    if legacy_model == _mr.role_scalar("light_chat_model"):
        legacy_reason = "fallback simple intent"
    elif legacy_model == _mr.role_scalar("default_chat_model"):
        legacy_reason = "fallback medium intent"

    db_reason = "db policy missing"
    if db_model:
        db_reason = (
            "db policy cascade"
            if bool((intent_policy or {}).get("cascade_downgrade"))
            else "db policy allowed_models"
        )
    elif intent_policy:
        db_reason = "db policy no change"

    legacy_result = _build_intent_resolution_result(
        intent=intent,
        input_model=current_model,
        resolved_model=legacy_model,
        applied=bool(legacy_model),
        reason=legacy_reason,
        source="legacy",
    )
    db_result = _build_intent_resolution_result(
        intent=intent,
        input_model=current_model,
        resolved_model=db_model,
        applied=bool(db_model),
        reason=db_reason,
        source="db",
    )

    if db_primary:
        if db_model:
            return db_model, db_reason
        if intent_policy:
            return None, None
        return legacy_model, legacy_reason if legacy_model else None

    diff_summary = _summarize_intent_resolution_diff(legacy_result, db_result)
    if diff_summary:
        await _append_governance_audit_log(
            event="intent_resolve",
            mode="shadow",
            legacy_result=legacy_result,
            db_result=db_result,
            diff_summary=diff_summary,
            trace_id=session_id,
        )

    if legacy_model:
        return legacy_model, legacy_reason
    return None, None


# 릴레이가 세션을 슬롯별로 보관하면(_session_key) 폴백 시 매핑을 버릴 필요가 없다.
# 버리는 순간 도구 호출 이력이 사라져, 재개된 세션이 이미 끝낸 작업을 다시 한다
# (2026-09-12 중복 커밋). 구버전 릴레이와 함께 돌 때만 폐기로 되돌아간다.
_RELAY_PER_SLOT_SESSIONS = os.getenv("CLAUDE_RELAY_PER_SLOT_SESSIONS", "1") == "1"


async def _relay_clear_aads_session_for_oauth_fallback(session_id: Optional[str]) -> None:
    """OAuth 슬롯 전환 전 호출. 슬롯별 세션이 켜져 있으면 아무것도 하지 않는다."""
    if not session_id:
        return
    if _RELAY_PER_SLOT_SESSIONS:
        logger.debug("relay_session_kept: 슬롯별 세션 유지 session=%s", session_id[:8])
        return
    _cli_session_map.pop(session_id, None)
    if not _CLAUDE_CLI_ENABLED:
        return
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
            resp = await client.delete(
                "{}/sessions/{}".format(_CLAUDE_RELAY_URL, session_id),
                headers={"X-Claude-Relay-Secret": _load_relay_shared_secret()},
            )
            if resp.status_code not in (200, 404):
                logger.warning("relay_session_clear: HTTP %s", resp.status_code)
    except Exception as ex:
        logger.warning("relay_session_clear_failed: %s", ex)


# AADS-186E-2: Extended Thinking 전역 스위치 (기본 활성화)
_EXTENDED_THINKING_ENABLED = os.getenv("EXTENDED_THINKING_ENABLED", "true").lower() == "true"

# 모델별 비용 (per 1M tokens, USD)
_COST_MAP = _mr.live_value_map("model_cost_per_mtok")

# LiteLLM alias → Anthropic model ID
_ANTHROPIC_MODEL_ID = _mr.LiveMap(lambda: dict(AADS_MODEL_IDS, **_mr.role_map("anthropic_model_id_extra")), "anthropic_model_id")

_ANTHROPIC_THINKING_ALIASES = _mr.live_set("anthropic_thinking_aliases")


def _to_anthropic_runtime_alias(model: str) -> str:
    return runtime_alias(model)


def _is_anthropic_thinking_alias(model: str) -> bool:
    return _to_anthropic_runtime_alias(model) in _ANTHROPIC_THINKING_ALIASES


def _drop_tool_choice_for_thinking(api_kwargs: Dict[str, Any], thinking_config: Optional[Dict[str, Any]]) -> bool:
    if thinking_config and "tool_choice" in api_kwargs:
        del api_kwargs["tool_choice"]
        return True
    return False

# Gemini 모델 (LiteLLM 경유) — 대시보드 ModelSelector id와 동기화 필수 (누락 시 Claude로 폴백됨)
_GEMINI_MODELS = _mr.live_set("gemini_models")

# Gemini Thinking 모델 — reasoning_effort=low + 높은 max_tokens 필요
_GEMINI_THINKING_MODELS = _mr.live_set("gemini_thinking_models")

# Groq 모델 (LiteLLM 경유, 무료)
_GROQ_MODELS = _mr.live_set("groq_models")
# OpenAI 모델 (LiteLLM/OpenAI-compatible 경유)
_OPENAI_MODELS = _mr.live_set("openai_models")
_OPENAI_REASONING_MODELS = _mr.live_set("openai_reasoning_models")
# OpenAI 직결 경로는 LiteLLM 프록시와 달리 파라미터를 번역해 주지 않는다.
# 2026-09-19 실측: gpt-5.6-sol 채팅이 매 턴 HTTP 400 으로 죽고 "[... 실행 불가 →
# Codex CLI 전환]" 배너만 남았다. 세 제약이 동시에 걸려 있었다.
#   1) max_tokens 불가 → max_completion_tokens
#   2) tools 배열 128개 상한
#   3) temperature 커스텀값 불가 (기본 1만 허용)
#
# gpt-6.1-sol (2026-10-01 실측, api.openai.com 직결 4회 호출):
#   max_tokens          → 400 "Use 'max_completion_tokens' instead"
#   temperature=0.3     → 400 "Only the default (1) value is supported"
#   max_completion_tokens + reasoning_effort=low → 200 "pong"
#   function tools      → 400 "Function tools with reasoning_effort are not
#                         supported for gpt-6.1-sol in /v1/chat/completions.
#                         To use function tools, use /v1/responses"
#   reasoning_effort="none" → 400 (low/medium/high/xhigh 만 허용)
# gpt-6-sol 과 달리 'none' 이 없으므로 도구 턴을 Chat Completions 로 살릴 방법이
# 없다. gpt-6-astra 와 같은 처리(Responses API 필요)로 묶는다.
_OPENAI_NO_CUSTOM_SAMPLING_MODELS = _mr.live_set("openai_no_custom_sampling_models")
_OPENAI_DIRECT_MAX_TOOLS = 128
_OPENAI_RESPONSES_TOOL_REQUIRED_MODELS = _mr.live_set("openai_responses_tool_required_models")

# Codex CLI 모델 (ChatGPT Plus OAuth, relay /codex-stream 경유)
_CODEX_MODELS = _mr.live_set("codex_models")
_CODEX_MODEL_DISPLAY = _mr.live_map("codex_model_display")
_CODEX_MODEL_ALIASES = _mr.live_map("codex_model_aliases")

# Antigravity CLI 모델 (Google Pro OAuth, relay /antigravity-stream 경유 — `agy models` 실측 13종)
_ANTIGRAVITY_CLI_MODEL_LABELS = _mr.live_map("antigravity_cli_model_labels")
# 정확 일치로만 판정한다. LiteLLM 용 _GEMINI_MODELS("gemini-3.8-flash" 등 접미사 없는 id)와 겹치면 안 된다.
_ANTIGRAVITY_MODELS = _mr.live_union(_mr.live_set("antigravity_alias_models"), _ANTIGRAVITY_CLI_MODEL_LABELS)
_ANTIGRAVITY_MODEL_DISPLAY = _mr.LiveMap(
    lambda: {
        **_mr.role_map("antigravity_alias_display"),
        **{model_id: f"{label} (Antigravity CLI)" for model_id, label in _ANTIGRAVITY_CLI_MODEL_LABELS.items()},
    },
    "antigravity_model_display",
)


def _canonical_codex_model_id(model: Any) -> str:
    value = str(model or "").strip()
    return _CODEX_MODEL_ALIASES.get(value.lower(), value)

# DeepSeek 모델 (LiteLLM 경유)
_DEEPSEEK_COMPATIBILITY_ALIASES = _mr.live_map("deepseek_compat_aliases")
_DEEPSEEK_LITELLM_RUNTIME_ALIASES = _mr.live_map("deepseek_litellm_runtime_aliases")
_DEEPSEEK_MODELS = _mr.live_set("deepseek_models")


def _canonical_deepseek_model_id(model: str) -> str:
    return _DEEPSEEK_COMPATIBILITY_ALIASES.get(model, model)


def _litellm_deepseek_model_id(model: str) -> str:
    """Return the model id actually registered in LiteLLM for DeepSeek routes."""
    return _DEEPSEEK_LITELLM_RUNTIME_ALIASES.get(model, model)

# OpenRouter 모델 (LiteLLM 경유, openrouter/ prefix)
_OPENROUTER_MODELS = _mr.live_set("openrouter_models")

# Kimi 모델 (Moonshot AI, LiteLLM 경유)
_KIMI_MODELS = _mr.live_set("kimi_models")

# MiniMax 모델 (LiteLLM 경유)
_MINIMAX_MODELS = _mr.live_set("minimax_models")

_MISTRAL_MODELS = _mr.live_set("mistral_models")

# Alibaba/Qwen 모델 (LiteLLM 경유, DashScope)
_ALIBABA_MODELS = _mr.live_set("alibaba_models")

# LiteLLM OpenAI 호환 모델 (Gemini + Groq + DeepSeek + OpenRouter + Alibaba)
_LITELLM_OPENAI_MODELS = _mr.live_union(
    _GEMINI_MODELS, _GROQ_MODELS, _DEEPSEEK_MODELS, _OPENROUTER_MODELS, _ALIBABA_MODELS, _KIMI_MODELS,
    _MINIMAX_MODELS, _MISTRAL_MODELS, _OPENAI_MODELS, _CODEX_MODELS, _ANTIGRAVITY_MODELS,
)

_OPENAI_COMPATIBLE_DIRECT_PROVIDERS = {"openai", "groq", "openrouter", "qwen", "kimi", "minimax", "mistral"}
_DIRECT_PROVIDER_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "qwen": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
    "kimi": "https://api.moonshot.ai/v1",
    "minimax": "https://api.minimax.chat/v1",
    "mistral": "https://api.mistral.ai/v1",
}
_DIRECT_PROVIDER_ENV_KEYS = {
    "openai": "OPENAI_API_KEY",
    "groq": "GROQ_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "qwen": "ALIBABA_API_KEY",
    "kimi": "MOONSHOT_API_KEY",
    "minimax": "MINIMAX_API_KEY",
    "mistral": "MISTRAL_API_KEY",
}
_DIRECT_PROVIDER_BYOK_ALIASES = {
    "qwen": "dashscope",
}


async def _resolve_session_user_id(session_id: Optional[str]) -> Optional[str]:
    if not session_id:
        return None
    try:
        from app.core.db_pool import get_pool

        pool = get_pool()
        return await pool.fetchval("SELECT user_id FROM chat_sessions WHERE id = $1::uuid", str(session_id))
    except Exception as exc:
        logger.debug("model_selector_resolve_session_user_failed session=%s err=%s", str(session_id)[:8], str(exc)[:80])
        return None


async def _get_session_user_api_key(session_id: Optional[str], provider: str) -> str:
    user_id = await _resolve_session_user_id(session_id)
    if not user_id:
        return ""
    try:
        from app.core.anthropic_client import _get_user_api_key

        byok_provider = _DIRECT_PROVIDER_BYOK_ALIASES.get(provider, provider)
        return await _get_user_api_key(str(user_id), byok_provider) or ""
    except Exception as exc:
        logger.debug(
            "model_selector_byok_key_lookup_failed session=%s provider=%s err=%s",
            str(session_id)[:8],
            provider,
            str(exc)[:80],
        )
        return ""


# ── BYOK 전용 정책 (CEO 지시 2026-09-14) ────────────────────────────────
# "사용자 가입후 사용은 각 사용자의 계정것만 사용하게 제한한다."
#
# 회사 공용 계정이 새는 곳은 두 군데다 — 릴레이 슬롯(Claude/Codex CLI)과
# LiteLLM 마스터 키. 가입 사용자가 여기 붙으면 회사 한도를 대신 태운다.
# 그래서 가입 사용자는 본인 키를 등록해야 대화가 되고, 릴레이는 막는다.
#
# 예외를 둔 이유를 남긴다. 나중에 "왜 다 막지 않았나" 를 다시 묻게 된다.
#   ceo/admin        운영자가 스스로를 잠그면 되돌릴 수단이 사라진다.
#   session_id 없음  배치 평가·러너·백그라운드 추출이다. 사람 사용자가 아니다.
#   조회 실패        DB 일시 장애로 전원을 막지 않는다(fail-open).
# 환경변수 스위치를 남긴다. 잘못 잠갔을 때 재배포 없이 되돌릴 수 있어야 한다.
_BYOK_ONLY_ENFORCED = str(os.getenv("BYOK_ENFORCE_OWN_KEY", "1")).strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)
_BYOK_EXEMPT_ROLES = {"ceo", "admin", "owner", "system"}
_BYOK_GUIDE = (
    "본인 계정 키가 등록되어 있지 않아 대화를 시작할 수 없습니다.\n\n"
    "설정 → API 키에서 본인 키를 등록하면 그 계정으로 대화가 진행됩니다.\n"
    "  • Anthropic: sk-ant-api03… (API 키) 또는 sk-ant-oat01… (Claude Code setup-token)\n"
    "  • OpenAI: sk-… 를 등록한 뒤 GPT 계열 모델을 선택하십시오.\n\n"
    "회사 공용 계정은 가입 사용자에게 제공되지 않습니다."
)


async def _byok_owner_context(session_id: Optional[str]) -> Dict[str, Any]:
    """세션 사용자의 BYOK 상태. 조회가 실패하면 막지 않고 exempt 로 떨어뜨린다."""
    ctx: Dict[str, Any] = {"user_id": None, "role": "", "exempt": True, "providers": set()}
    if not _BYOK_ONLY_ENFORCED:
        return ctx
    user_id = await _resolve_session_user_id(session_id)
    if not user_id:
        return ctx
    ctx["user_id"] = str(user_id)
    try:
        from app.core.db_pool import get_pool

        pool = get_pool()
        role = await pool.fetchval(
            "SELECT lower(coalesce(role, '')) FROM saas_users WHERE id = $1", str(user_id)
        )
        rows = await pool.fetch(
            "SELECT DISTINCT lower(provider) AS provider FROM user_api_keys "
            "WHERE user_id = $1 AND is_active = TRUE",
            str(user_id),
        )
    except Exception as exc:
        logger.warning(
            "byok_owner_context_failed session=%s err=%s", str(session_id)[:8], str(exc)[:100]
        )
        return ctx
    ctx["role"] = str(role or "")
    ctx["providers"] = {str(r["provider"]) for r in rows}
    ctx["exempt"] = ctx["role"] in _BYOK_EXEMPT_ROLES
    return ctx


async def get_available_model_ids() -> set[str]:
    executable = await _get_registry_executable_model_ids()
    return executable or (_LITELLM_OPENAI_MODELS | set(_ANTHROPIC_MODEL_ID.keys()))


def _is_model_runtime_available(model: str, available_models: set[str]) -> bool:
    if model in available_models:
        return True
    canonical = _canonical_deepseek_model_id(model)
    if canonical in available_models:
        return True
    return any(_canonical_deepseek_model_id(candidate) == canonical for candidate in available_models)


async def get_display_models(active_only: bool = True) -> list[dict[str, Any]]:
    return await _list_registered_models(active_only=active_only)


def _split_provider_qualified_model(model_id: str) -> tuple[str | None, str]:
    value = str(model_id or "").strip()
    if ":" not in value:
        return None, value
    provider, raw_model = value.split(":", 1)
    provider = provider.strip().lower()
    raw_model = raw_model.strip()
    known_providers = {
        "anthropic",
        "antigravity",
        "codex",
        "deepseek",
        "gemini",
        "groq",
        "kimi",
        "litellm",
        "minimax",
        "mistral",
        "openai",
        "openrouter",
        "qwen",
    }
    if provider in known_providers and raw_model:
        return provider, raw_model
    return None, value


def _is_runnable_codex_cli_row(row: Dict[str, Any]) -> bool:
    if row.get("is_active") is False or row.get("is_executable") is False or row.get("retired_at"):
        return False
    if str(row.get("verification_status") or "").strip().lower() not in {"verified", "ok"}:
        return False
    metadata = _coerce_metadata(row.get("metadata"))
    return str(metadata.get("execution_backend") or "").strip() == "codex_cli"


async def _prefer_codex_for_openai_pinned(provider: str | None, model_id: str) -> str | None:
    """`openai:<id>` 선택을 같은 id 의 검증된 codex_cli(구독) 행으로 돌린다.

    2026-10-02: 선택창에 저장된 openai:gpt-6.1-sol 은 api.openai.com 직결이라 도구
    턴마다 400 → 재시도가 다른 모델로 넘어갔다. CEO 지시는 "CLI 모델만 사용" 이다.
    실행 가능한 codex 행이 없으면 provider 를 그대로 둔다.
    """
    if provider != "openai":
        return provider
    row = await _get_registered_model_row(model_id, provider="codex")
    if row and _is_runnable_codex_cli_row(row):
        logger.info("openai_pinned_rerouted_to_codex_cli: '%s' — verified codex_cli row preferred", model_id)
        return "codex"
    return provider


async def _get_registered_model_row(model_id: str, provider: str | None = None) -> Optional[Dict[str, Any]]:
    rows = await _list_registered_models(active_only=False)
    normalized_provider = str(provider or "").strip().lower()
    target_model = str(model_id or "").strip()

    # 같은 model_id 가 provider='codex'(구독 CLI)와 provider='openai'(종량 API)로
    # 둘 다 등록돼 있다. _fetch_registry_rows 정렬이 metadata.raw.created 있는 행을
    # 먼저 주므로 openai 행이 늘 먼저 잡혔다 — 채팅에서 Sol 을 고르면 구독이 아니라
    # api.openai.com 직결로 나갔다. 2026-09-19 실측: 그 경로는 max_tokens 를 받지
    # 않아 매 턴 400 이고("Unsupported parameter: 'max_tokens'"), 응답 앞에
    # "[gpt-5.6-sol 실행 불가 → Codex CLI 전환]" 배너가 붙었다.
    # CEO 지시는 "CLI 모델만 사용" 이므로 provider 를 명시하지 않았으면 구독 CLI 행을
    # 먼저 본다. provider 를 붙여 부른 쪽(openai:...)은 그대로 그 행을 받는다.
    # 2026-10-02: gpt-6.1-sol 이 _CODEX_MODELS 에 없어 openai 행(api.openai.com 직결)이
    # 잡혔고, 도구 턴마다 400 → "[gpt-6.1-sol 실행 불가 → Codex CLI gpt-5.6-sol 전환]"
    # 으로 강등됐다. 하드코딩 집합만 보면 새 Codex 모델마다 같은 일이 반복되므로,
    # DB 에 실행 가능한 codex_cli 행으로 검증된 모델도 구독 CLI 를 먼저 본다.
    if not normalized_provider:
        for row in rows:
            if row.get("provider") != "codex" or str(row.get("model_id") or "").strip() != target_model:
                continue
            if target_model in _CODEX_MODELS or _is_runnable_codex_cli_row(row):
                return row

    def _candidate_ids(row: Dict[str, Any]) -> set[str]:
        metadata = _coerce_metadata(row.get("metadata"))
        aliases = {
            str(row.get("model_id") or "").strip(),
            str(row.get("execution_model_id") or "").strip(),
            str(metadata.get("execution_model_id") or "").strip(),
            str(metadata.get("canonical_model") or "").strip(),
        }
        extra_aliases = metadata.get("aliases") or []
        if isinstance(extra_aliases, list):
            aliases.update(str(alias or "").strip() for alias in extra_aliases)
        accepted_aliases = metadata.get("accepted_aliases") or []
        if isinstance(accepted_aliases, list):
            aliases.update(str(alias or "").strip() for alias in accepted_aliases)
        aliases.discard("")
        if row.get("provider") == "anthropic":
            try:
                exact = resolve_model(row.get("model_id"))
            except ValueError:
                return {str(row.get("model_id") or "").strip()}
            # Stale DB metadata must not reinterpret another explicit version.
            valid_aliases = set()
            for alias in aliases:
                try:
                    if resolve_model(alias) == exact:
                        valid_aliases.add(alias)
                except ValueError:
                    continue
            return valid_aliases
        return aliases

    if normalized_provider:
        for row in rows:
            if row.get("provider") == normalized_provider and str(row.get("model_id") or "").strip() == target_model:
                return row
        for row in rows:
            if row.get("provider") != normalized_provider:
                continue
            if target_model in _candidate_ids(row):
                return row
        return None
    for row in rows:
        if str(row.get("model_id") or "").strip() == target_model:
            return row
    for row in rows:
        if target_model in _candidate_ids(row):
            return row
    return None


def _coerce_metadata(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            logger.warning("registered_model_metadata_invalid_json")
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    if value is None:
        return {}
    try:
        return dict(value)
    except (TypeError, ValueError):
        logger.warning("registered_model_metadata_invalid_type: %s", type(value).__name__)
        return {}


def _route_metadata(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    metadata = _coerce_metadata((row or {}).get("metadata"))
    backend = str(metadata.get("execution_backend") or "").strip()
    execution_model_id = str(
        (row or {}).get("execution_model_id")
        or metadata.get("execution_model_id")
        or metadata.get("canonical_model")
        or (row or {}).get("model_id")
        or ""
    ).strip()
    if execution_model_id:
        metadata["execution_model_id"] = execution_model_id
    if backend in {"openai_compatible_direct", "litellm_proxy", "pc_ollama", "codex_cli", "claude_cli_relay"}:
        return metadata
    return {}


def _registered_model_aliases(row: Optional[Dict[str, Any]]) -> list[str]:
    metadata = _coerce_metadata((row or {}).get("metadata"))
    aliases: list[str] = []
    for value in (
        (row or {}).get("model_id"),
        (row or {}).get("execution_model_id"),
        metadata.get("execution_model_id"),
        metadata.get("canonical_model"),
    ):
        alias = str(value or "").strip()
        if alias and alias not in aliases:
            aliases.append(alias)
    for value in metadata.get("aliases") or []:
        alias = str(value or "").strip()
        if alias and alias not in aliases:
            aliases.append(alias)
    for value in metadata.get("accepted_aliases") or []:
        alias = str(value or "").strip()
        if alias and alias not in aliases:
            aliases.append(alias)
    return aliases


async def _resolve_registered_model_alias(
    model_id: str,
    *,
    provider: str | None = None,
) -> tuple[str, Optional[Dict[str, Any]]]:
    target_model = str(model_id or "").strip()
    if not target_model:
        return target_model, None

    normalized_provider = _normalize_registry_provider(provider or "")
    try:
        row = await _get_registered_model_row(target_model, provider=normalized_provider)
    except Exception as exc:
        logger.debug("registered_model_alias_lookup_failed: model=%s error=%s", target_model, exc)
        row = None
    if row:
        return str(row.get("model_id") or target_model), row

    return target_model, None


async def _get_direct_provider_api_key(provider: str) -> str:
    keys = await _get_provider_keys(provider)
    if keys:
        return keys[0]
    env_name = _DIRECT_PROVIDER_ENV_KEYS.get(provider, "")
    return os.getenv(env_name, "") if env_name else ""


async def _stream_direct_openai_provider(
    display_model: str,
    provider: str,
    metadata: Dict[str, Any],
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
    *,
    allow_fallback: bool = True,
) -> AsyncGenerator[Dict[str, Any], None]:
    request_model = str(metadata.get("execution_model_id") or display_model).strip() or display_model
    base_url = str(metadata.get("execution_base_url") or _DIRECT_PROVIDER_BASE_URLS.get(provider, "")).rstrip("/")
    api_key = await _get_session_user_api_key(session_id, provider) or await _get_direct_provider_api_key(provider)
    if not base_url or not api_key:
        yield {"type": "error", "content": f"direct provider route unavailable: provider={provider} model={display_model}"}
        return
    had_error = False
    error_reason = ""
    async for event in _stream_litellm_openai(
        request_model,
        system_prompt,
        messages,
        tools,
        session_id=session_id,
        base_url=base_url,
        api_key=api_key,
        display_model=display_model,
        cost_model=display_model,
        reasoning_effort=metadata.get("reasoning_effort"),
    ):
        if event.get("type") == "error":
            if not allow_fallback:
                yield {**event, "content": f"provider={provider} model={display_model}: {event.get('content', '')}"}
                return
            had_error = True
            error_reason = _classify_failure_reason(event.get("content"))
            logger.warning(
                "direct_provider_fallback: provider=%s model=%s error=%s",
                provider,
                display_model,
                str(event.get("content") or "")[:160],
            )
            break
        yield event
    if provider == "openai" and had_error:
        fallback_model = await _get_codex_cli_fallback_model_from_db()
        yield {
            "type": "delta",
            "content": _build_switch_banner(display_model, f"Codex CLI {fallback_model}", error_reason),
        }
        async for fallback_event in _stream_codex_relay(
            fallback_model,
            system_prompt,
            messages,
            tools=tools,
            session_id=session_id,
        ):
            yield fallback_event


async def _stream_pc_ollama_provider(
    display_model: str,
    metadata: Dict[str, Any],
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Route a chat turn through the connected CEO PC's local Ollama runtime."""
    del tools, session_id
    from app.services.pc_agent_manager import pc_agent_manager

    request_model = str(
        metadata.get("canonical_model")
        or metadata.get("execution_model_id")
        or display_model
    ).strip() or display_model
    agent_id = str(metadata.get("agent_id") or "").strip()
    try:
        timeout_seconds = float(metadata.get("timeout_seconds") or 300)
    except (TypeError, ValueError):
        timeout_seconds = 300.0
    timeout_seconds = max(1.0, min(timeout_seconds, 900.0))
    try:
        max_tokens = int(metadata.get("max_tokens") or 2048)
    except (TypeError, ValueError):
        max_tokens = 2048

    # Keep OpenAI-style image blocks as Ollama ``images`` arrays. The old
    # string conversion silently discarded screenshots before PC inference.
    from app.api.pc_ollama_bridge import _normalize_messages

    clean_msgs = [m for m in messages if m.get("role") != "system"]
    ollama_messages = _normalize_messages(
        [{"role": "system", "content": system_prompt}, *clean_msgs]
    )

    result = await pc_agent_manager.execute_routed_command(
        command_type="ollama_chat",
        params={
            "model": request_model,
            "messages": ollama_messages,
            "temperature": _ctx_temperature.get(0.2),
            "max_tokens": max_tokens,
            "timeout_seconds": timeout_seconds,
            "think": bool(metadata.get("think", False)),
        },
        agent_id=agent_id,
        job_type="pc_ollama",
        required_capabilities=["pc_ollama"],
        queue_if_busy=True,
        wait_for_turn=True,
        queue_wait_timeout_seconds=min(timeout_seconds, 120.0),
        lease_ttl_seconds=int(timeout_seconds) + 30,
        command_timeout_seconds=timeout_seconds,
    )
    if result.get("status") != "success":
        detail = result.get("message") or result.get("detail") or result.get("error_code") or "pc_ollama route failed"
        yield {"type": "error", "content": f"PC Ollama {display_model} unavailable: {detail}"}
        return

    payload = (result.get("result") or {}).get("result") or {}
    content = str(payload.get("content") or "")
    raw = payload.get("raw") if isinstance(payload.get("raw"), dict) else {}
    if not content:
        yield {"type": "error", "content": "PC Ollama empty_response"}
        return
    yield {"type": "delta", "content": content}
    yield {
        "type": "done",
        "model": display_model,
        "cost": "$0",
        "input_tokens": int(raw.get("prompt_eval_count") or 0),
        "output_tokens": int(raw.get("eval_count") or 0),
    }


def _fallback_for_unavailable_model_legacy(model: str, available_models: set[str]) -> str:
    groups = [
        [candidate for candidate in _mr.role_list("legacy_unavailable_fallback_group_1") if candidate in available_models],
        [candidate for candidate in _mr.role_list("legacy_unavailable_fallback_group_2") if candidate in available_models],
        [candidate for candidate in _mr.role_list("legacy_unavailable_fallback_group_3") if candidate in available_models],
        [candidate for candidate in _mr.role_list("legacy_unavailable_fallback_group_4") if candidate in available_models],
    ]
    for candidates in groups:
        if candidates:
            return candidates[0]
    return next(iter(sorted(available_models))) if available_models else model


def _fallback_cost_distance(requested: Optional[Dict[str, Any]], candidate: Dict[str, Any]) -> float:
    if not requested:
        return 0.0

    requested_input = requested.get("input_cost")
    requested_output = requested.get("output_cost")
    candidate_input = candidate.get("input_cost")
    candidate_output = candidate.get("output_cost")
    if requested_input is None or requested_output is None or candidate_input is None or candidate_output is None:
        return 1_000_000.0
    return float(abs(requested_input - candidate_input) + abs(requested_output - candidate_output))


GLOBAL_FALLBACK_EXCLUDED_PROVIDERS = frozenset({"deepseek", "gemini", "google"})
_fallback_rows_cache: dict[str, tuple[float, list]] = {}


def invalidate_fallback_chain_cache() -> None:
    _fallback_rows_cache.clear()


async def _model_fallback_route_key(model: str) -> str:
    provider, model_id = _split_provider_qualified_model(model)
    row = await _get_registered_model_row(model_id, provider=provider)
    if row:
        provider = str(row["provider"])
        model_id = str(row["model_id"])
    return f"llm_fallback:{provider}/{model_id}" if provider else ""


async def _per_model_fallback_rows(model: str) -> list:
    import time
    from app.core.db_pool import get_pool

    key = await _model_fallback_route_key(model)
    if not key:
        return []
    cached = _fallback_rows_cache.get(key)
    if cached and time.monotonic() - cached[0] < 15:
        return cached[1]
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT pref.provider, pref.model_id,
                      models.model_id AS registry_model_id,
                      models.execution_model_id, models.metadata
               FROM model_routing_preferences pref
               LEFT JOIN llm_models models
                 ON models.provider = pref.provider AND models.model_id = pref.model_id
               WHERE pref.route_key = $1 AND pref.is_enabled = TRUE
               ORDER BY pref.display_order, pref.provider, pref.model_id""", key,
        )
    _fallback_rows_cache[key] = (time.monotonic(), rows)
    return rows


async def _configured_llm_fallback_candidates(
    model: str,
    available_models: set[str],
    *,
    excluded_providers: Optional[set[str]] = None,
) -> list[str]:
    if not available_models:
        return []
    try:
        from app.core.db_pool import get_pool

        try:
            per_model_rows = await _per_model_fallback_rows(model)
        except Exception as exc:
            logger.debug("per_model_fallback_lookup_failed: model=%s error=%s", model, exc)
            per_model_rows = []
        cached_global = _fallback_rows_cache.get("llm")
        global_rows = cached_global[1] if cached_global and _time_mod.monotonic() - cached_global[0] < 15 else None
        pool = get_pool()
        async with pool.acquire() as conn:
            rows = per_model_rows or (global_rows if global_rows is not None else await conn.fetch(
                """
                SELECT pref.provider, pref.model_id,
                       models.model_id AS registry_model_id,
                       models.execution_model_id,
                       models.metadata
                FROM model_routing_preferences AS pref
                LEFT JOIN LATERAL (
                    SELECT m.model_id, m.execution_model_id, m.metadata, m.updated_at, m.id
                    FROM llm_models AS m
                    WHERE m.provider = pref.provider
                      AND (m.model_id = pref.model_id OR m.execution_model_id = pref.model_id)
                    ORDER BY CASE WHEN m.model_id = pref.model_id THEN 0 ELSE 1 END,
                             m.updated_at DESC NULLS LAST, m.id DESC
                    LIMIT 1
                ) AS models ON TRUE
                WHERE pref.route_key = 'llm'
                  AND pref.is_enabled = TRUE
                ORDER BY pref.is_default DESC,
                         pref.display_order ASC,
                         pref.provider ASC,
                         pref.model_id ASC
                """
            ))
        if not per_model_rows and global_rows is None:
            _fallback_rows_cache["llm"] = (_time_mod.monotonic(), rows)
    except Exception as exc:
        logger.debug("configured_llm_fallback_lookup_failed: model=%s error=%s", model, exc)
        return []

    excluded_provider_set = {str(provider).strip().lower() for provider in (excluded_providers or set())}
    if per_model_rows:
        excluded_provider_set -= GLOBAL_FALLBACK_EXCLUDED_PROVIDERS
    else:
        excluded_provider_set.update(GLOBAL_FALLBACK_EXCLUDED_PROVIDERS)
    _, source_model = _split_provider_qualified_model(model)
    excluded = {str(model or "").strip(), source_model, _canonical_deepseek_model_id(source_model)}
    candidates: list[str] = []
    seen: set[str] = set()
    for row in rows:
        provider = str(row["provider"] or "").strip().lower()
        if provider in excluded_provider_set:
            continue
        pref_model = str(row["model_id"] or "").strip()
        registry_model = str(row["registry_model_id"] or "").strip()
        execution_model = str(row["execution_model_id"] or "").strip()
        metadata = _coerce_metadata(row["metadata"])
        aliases = [
            registry_model,
            pref_model,
            execution_model,
            str(metadata.get("execution_model_id") or "").strip(),
            str(metadata.get("canonical_model") or "").strip(),
        ]
        for alias_key in ("aliases", "accepted_aliases"):
            values = metadata.get(alias_key) or []
            if isinstance(values, list):
                aliases.extend(str(value or "").strip() for value in values)

        selected = ""
        for candidate in aliases:
            if not candidate:
                continue
            canonical = _canonical_deepseek_model_id(candidate)
            if candidate in excluded or canonical in excluded:
                selected = ""
                break
            if _is_model_runtime_available(candidate, available_models):
                selected = registry_model or pref_model or candidate
                break
        if not selected:
            try:
                resolved_model, _ = await _resolve_registered_model_alias(pref_model, provider=provider)
            except Exception:
                resolved_model = pref_model
            if (
                resolved_model
                and resolved_model not in excluded
                and _canonical_deepseek_model_id(resolved_model) not in excluded
                and _is_model_runtime_available(resolved_model, available_models)
            ):
                selected = resolved_model
        if provider == "anthropic":
            selected = _to_anthropic_runtime_alias(selected)
        if selected and selected not in seen:
            seen.add(selected)
            candidates.append(selected)
    return candidates


async def _fallback_for_unavailable_model(
    model: str,
    available_models: set[str],
    *,
    requested_row: Optional[Dict[str, Any]] = None,
) -> str:
    configured_candidates = await _configured_llm_fallback_candidates(model, available_models)
    if configured_candidates:
        return configured_candidates[0]

    try:
        active_rows = await _list_registered_models(active_only=True)
    except Exception as exc:
        logger.debug("registered_model_fallback_lookup_failed: model=%s error=%s", model, exc)
        return _fallback_for_unavailable_model_legacy(model, available_models)
    candidate_rows = [
        row
        for row in active_rows
        if row.get("model_id") != model and _is_model_runtime_available(str(row.get("model_id") or ""), available_models)
    ]
    if not candidate_rows:
        return _fallback_for_unavailable_model_legacy(model, available_models)

    if requested_row is None:
        _, requested_row = await _resolve_registered_model_alias(model)

    def _candidate_rank(row: Dict[str, Any]) -> tuple[int, int, int, int, float, str]:
        if requested_row:
            provider_match = int(row.get("provider") == requested_row.get("provider"))
            family_match = int(row.get("family") == requested_row.get("family"))
            category_match = int(row.get("category") == requested_row.get("category"))
            capability_match = sum(
                int(row.get(key) == requested_row.get(key))
                for key in ("supports_tools", "supports_thinking", "supports_vision", "supports_coding")
            )
            cost_distance = _fallback_cost_distance(requested_row, row)
        else:
            provider_match = 0
            family_match = 0
            category_match = 0
            capability_match = 0
            cost_distance = 1_000_000.0
        return (
            provider_match,
            family_match,
            category_match,
            capability_match,
            -cost_distance,
            str(row.get("model_id") or ""),
        )

    return str(max(candidate_rows, key=_candidate_rank).get("model_id") or model)


def _estimate_cost(model: str, in_tokens: int, out_tokens: int) -> Decimal:
    in_rate, out_rate = _COST_MAP.get(model, (3.0, 15.0))
    return Decimal(str(round(in_tokens * in_rate / 1_000_000 + out_tokens * out_rate / 1_000_000, 6)))


def _coerce_json_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def _normalize_codex_project(workspace_name: Any = "", settings_value: Any = None) -> str:
    workspace_settings = _coerce_json_dict(settings_value)
    configured_project = str(workspace_settings.get("project_key") or "").upper().strip()
    if configured_project in _CODEX_PROJECT_KEYS:
        return configured_project

    ws = str(workspace_name or "").upper().strip()
    if ws.startswith("["):
        end_idx = ws.find("]")
        if end_idx != -1:
            bracket_project = ws[1:end_idx].strip()
            if bracket_project in _CODEX_PROJECT_KEYS:
                return bracket_project

    for project_key in _CODEX_PROJECT_KEYS:
        if project_key in ws:
            return project_key
    return "AADS"


async def _resolve_codex_project(session_id: Optional[str]) -> str:
    if not session_id:
        return "AADS"

    now = _time_mod.monotonic()
    cached = _CODEX_PROJECT_CACHE.get(session_id)
    if cached and cached[1] > now:
        return cached[0]

    try:
        from app.core.db_pool import get_pool

        sid = uuid.UUID(str(session_id))
        pool = get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT w.name, w.settings
                FROM chat_sessions s
                JOIN chat_workspaces w ON w.id = s.workspace_id
                WHERE s.id = $1
                """,
                sid,
            )
        project = _normalize_codex_project(
            row["name"] if row else "",
            row["settings"] if row else None,
        )
        _CODEX_PROJECT_CACHE[session_id] = (project, now + _CODEX_PROJECT_CACHE_TTL_SECONDS)
        return project
    except (ValueError, TypeError):
        logger.debug("codex_project_resolve_invalid_session: session=%s", session_id)
    except Exception as exc:
        logger.warning("codex_project_resolve_failed: session=%s error=%s", session_id, exc)
    return "AADS"


def _build_active_project_context(project: str) -> str:
    project_key = project if project in _CODEX_PROJECT_KEYS else "AADS"
    hint = _PROJECT_RUNTIME_HINTS.get(project_key, "")
    return (
        "\n\n<aads_active_project>\n"
        f"project={project_key}\n"
        "ops_permission=commit_push_deploy_ssh_docker_allowed_when_user_requests\n"
        "rule=Use this active project for code, git, deploy, SSH, DB, and tool calls. "
        "Do not silently fall back to AADS unless project=AADS.\n"
        + (f"hint={hint}\n" if hint else "")
        + "</aads_active_project>"
    )


_CODEX_AGY_FALLBACK_MODEL = "antigravity"  # Pro relay 별칭이 수정되기 전까지 Flash만 사용한다.


def _codex_error_is_quota(text: str) -> bool:
    """고정 Codex 세션에서 전환을 허용하는 한도 표지만 판정한다."""
    return any(marker in str(text or "").lower() for marker in (
        "quota", "usage limit", "rate limit", "429", "limit reached", "=100%",
    ))


def _codex_fallback_plan(
    model: str, *, pinned: bool, configured: list[str], defaults: list[str],
    per_model: bool = False,
) -> list[str]:
    if per_model:
        return list(dict.fromkeys(candidate for candidate in configured if candidate != model))
    candidates = [_CODEX_AGY_FALLBACK_MODEL]
    if not pinned:
        candidates.extend(configured or defaults)
    if pinned or not any(
        _to_anthropic_runtime_alias(candidate) in _ANTHROPIC_MODEL_ID
        for candidate in candidates
    ):
        candidates.append(_codex_to_claude_equivalent(model))
    seen = {_to_anthropic_runtime_alias(_canonical_codex_model_id(model))}
    plan: list[str] = []
    for candidate in candidates:
        alias = _to_anthropic_runtime_alias(_canonical_codex_model_id(candidate))
        if alias not in seen:
            seen.add(alias)
            plan.append(candidate)
    return plan


async def _stream_codex_fallback_chain(
    model: str,
    reason: str,
    plan: list[str],
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    errors: list[dict[str, Any]] = []
    for candidate in plan:
        yield {
            "type": "model_fallback",
            "content": f"⚠️ {model} {reason} — {candidate}로 전환합니다.",
            "from_model": model, "to_model": candidate,
        }
        buffered = candidate == _CODEX_AGY_FALLBACK_MODEL
        events: list[dict[str, Any]] = []
        emitted = False
        done = False
        error = None
        try:
            alias = _to_anthropic_runtime_alias(candidate)
            if candidate in _ANTIGRAVITY_MODELS or buffered:
                stream = _stream_antigravity_relay(
                    candidate, system_prompt, messages, tools=tools, session_id=session_id,
                )
            elif candidate in _CODEX_MODELS:
                stream = _stream_codex_relay(
                    candidate, system_prompt, messages, tools=tools, session_id=session_id,
                )
            elif alias in _ANTHROPIC_MODEL_ID:
                stream = _stream_cli_relay(
                    alias, system_prompt, messages, tools=tools, session_id=session_id,
                )
            else:
                stream = _stream_litellm(
                    candidate, system_prompt, messages, tools=tools, session_id=session_id,
                )
            async for event in stream:
                if event.get("type") == "error":
                    error = event
                    break
                if event.get("type") in ("tool_use", "tool_result") or (
                    event.get("type") in ("delta", "text", "content") and event.get("content")
                ):
                    emitted = True
                if event.get("type") == "done":
                    done = True
                if buffered:
                    if event.get("type") in ("tool_use", "tool_result"):
                        for ev in events:
                            yield ev
                        events.clear()
                        buffered = False
                        yield event
                    else:
                        events.append(event)
                else:
                    yield event
        except Exception as exc:
            error = {"type": "error", "content": str(exc)}
        if error is None and (emitted or (done and not buffered)):
            for event in events:
                yield event
            return
        error = error or {"type": "error", "content": "empty_response"}
        stage = "agy" if buffered else "claude" if alias in _ANTHROPIC_MODEL_ID else "litellm"
        errors.append({**error, "stage": stage, "model": candidate})
        if error.get("terminal") or (emitted and not buffered):
            yield {**error, "fallback_errors": errors}
            return
    yield {"type": "_chain_failed", "errors": errors}


async def call_stream(
    intent_result: IntentResult,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    model_override: Optional[str] = None,
    session_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    retry_override: bool = False,
) -> AsyncGenerator[Dict[str, Any], None]:
    """
    인텐트 결과에 따라 LiteLLM 또는 Anthropic SDK로 SSE 스트리밍.

    retry_override: 스트림 재시도 체인이 고른 모델이다(사용자 선택이 아님).
    라우팅은 명시 모델과 같게 취급하되 로그에서 사용자 선택과 구분한다.

    Yields dict with keys:
      type: 'delta' | 'thinking' | 'tool_use' | 'tool_result' | 'done' | 'error'
      content: str (delta/error)
      thinking: str (thinking delta)
      tool_name: str
      tool_input: dict
      tool_use_id: str
      model: str
      cost: str
      input_tokens: int
      output_tokens: int
    """
    await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
    global _anthropic, _LITELLM_API_KEY, LITELLM_API_KEY

    # 모델별 릴레이와 SDK 브리지에 동일한 서버 세션을 전달한다.
    from app.services import session_role_guard

    _, bound_session = session_role_guard.current_identity()
    if bound_session:
        session_id = bound_session

    # 본인 키가 없는 가입 사용자는 여기서 멈춘다. 아래 라우팅은 전부 회사 계정을 쓴다.
    _byok_ctx = await _byok_owner_context(session_id)
    if not _byok_ctx["exempt"] and not _byok_ctx["providers"]:
        logger.info(
            "byok_policy_blocked user=%s session=%s role=%s",
            str(_byok_ctx["user_id"])[:12],
            str(session_id)[:8],
            _byok_ctx["role"],
        )
        yield {"type": "error", "content": _BYOK_GUIDE}
        return

    _db_litellm_key = await _get_db_key("LITELLM_MASTER_KEY", "LITELLM_MASTER_KEY")
    if _db_litellm_key and _db_litellm_key != _LITELLM_API_KEY:
        _LITELLM_API_KEY = _db_litellm_key
        LITELLM_API_KEY = _db_litellm_key
        _anthropic = _get_anthropic_client()

    # mixture/auto 는 chat_service 와 동일하게 "사용자 지정 모델 없음"으로 취급해야 함.
    # 그렇지 않으면 model_override or intent 가 "mixture" 문자열이 되어 unknown → claude-sonnet 고정 등 오동작.
    _effective_override = (
        model_override
        if model_override
        and str(model_override).strip() not in ("mixture", "auto", "")
        and str(model_override).strip() not in _AUTO_ROUTED_DB_DEFAULT_MODELS
        else None
    )
    model = _effective_override or intent_result.model

    _db_default_applied = False
    if not _effective_override and str(model or "").strip() in _AUTO_ROUTED_DB_DEFAULT_MODELS:
        _db_default = await _get_default_llm_model_from_db()
        if _db_default:
            logger.info(
                "auto_routed_model_db_default: intent=%s model=%s -> %s",
                getattr(intent_result, "intent", ""),
                model,
                _db_default,
            )
            model = _db_default
            _db_default_applied = True
        else:
            logger.warning("auto_routed_model_db_default_unavailable: keeping model=%s", model)

    # FIX-4: 빈 모델명 가드 — model이 None/빈문자열이면 DB 기본값 조회 후 폴백
    if not model or not str(model).strip():
        _db_default = await _get_default_llm_model_from_db()
        if _db_default:
            logger.info("empty_model_fallback: using DB default → '%s'", _db_default)
            model = _db_default
        else:
            model = _mr.role_scalar("default_chat_model")
            logger.warning("empty_model_fallback: DB lookup failed → '%s'", model)
    _qualified_provider, _qualified_model = _split_provider_qualified_model(str(model))
    _provider_pinned = bool(_qualified_provider and not _db_default_applied)
    if _qualified_provider:
        model = _qualified_model
    if not _db_default_applied:
        _qualified_provider = await _prefer_codex_for_openai_pinned(_qualified_provider, model)
    model = _canonical_codex_model_id(model)
    resolved_model, resolved_row = await _resolve_registered_model_alias(model, provider=_qualified_provider)
    if resolved_model and resolved_model != model:
        logger.info("registered_model_alias_resolved: '%s' -> '%s'", model, resolved_model)
        model = resolved_model
        _qualified_provider = str((resolved_row or {}).get("provider") or _qualified_provider or "").strip().lower() or None
    # A qualified model is an exact provider choice. Check its own registry row
    # before any governance, alias, or generic availability fallback can reroute it.
    from app.services import patrol_guard
    if _provider_pinned and not patrol_guard.active() and (
        not resolved_row
        or resolved_row.get("provider") != _qualified_provider
        or resolved_row.get("is_active") is not True
        or resolved_row.get("is_executable") is False
    ):
        yield {"type": "error", "content": f"provider={_qualified_provider} model={model}: registered route unavailable"}
        return

    try:
        from app.services.tenant_usage_limits import TenantUsageLimitExceeded, check_tenant_usage_limit
        from app.services.tool_executor import resolve_bound_tenant_id

        resolved_tenant_id = tenant_id or await resolve_bound_tenant_id(explicit_session_id=session_id or "")
        if resolved_tenant_id:
            await check_tenant_usage_limit(
                resolved_tenant_id,
                operation=f"model:{model}",
                projected_calls=1,
            )
    except TenantUsageLimitExceeded as e:
        yield {
            "type": "error",
            "content": e.decision.message,
            "code": "tenant_usage_limit_exceeded",
            "limit": e.decision.limit_name,
        }
        return
    except Exception as e:
        logger.warning("tenant_usage_preflight_failed: model=%s error=%s", model, str(e)[:120])

    if patrol_guard.active():
        from app.services.patrol_model_routing import stream_patrol

        if not _byok_ctx["exempt"]:
            yield {"type": "error", "terminal": True, "content": _BYOK_GUIDE}
            return
        contract = getattr(intent_result, "turn_model_contract", None)
        pinned = bool(_effective_override or getattr(contract, "user_pinned", False)
                      or getattr(intent_result, "model_locked", False))
        async with aclosing(stream_patrol(
            model, _qualified_provider, system_prompt, messages, tools, session_id, pinned=pinned, contract=contract,
        )) as stream:
            async for event in stream:
                yield event
        return

    # ── Dynamic Model Cascading (shadow/primary governance routing) ─────────
    _intent = getattr(intent_result, "intent", "")
    _model_locked = getattr(intent_result, "model_locked", False)
    _explicit_model_requested = bool(_effective_override) or bool(_model_locked) or _provider_pinned
    # 턴 모델 계약이 정한 요청 모델(사용자 선택·자동응답 운영 기본값·재개 원 모델)은 intent 정책이 강등하지 않는다.
    _turn_contract = getattr(intent_result, "turn_model_contract", None)
    _policy_exempt = bool(getattr(intent_result, "policy_exempt", False))
    # 고정 턴의 모델 전환은 채팅 서비스의 재시도 루프가 담당한다.
    _pinned_no_switch = bool(getattr(_turn_contract, "user_pinned", False))
    if _policy_exempt and not _explicit_model_requested:
        logger.info(
            "cascade_skip: turn contract exempt model='%s' intent='%s' source=%s",
            model, _intent, getattr(_turn_contract, "source", "?"),
        )
        _exempt_source = str(getattr(_turn_contract, "source", "") or "unknown")
        _ceiling_model = await _record_ceiling_shadow(
            intent=_intent, current_model=model, skip_reason="policy_exempt",
            turn_source=_exempt_source, session_id=session_id,
        )
        if _ceiling_model and _exempt_source in _CEILING_LIVE_SOURCES and not _pinned_no_switch:
            from app.core.feature_flags import get_flag

            if await get_flag("intent_ceiling_routing_live", default=False):
                logger.info(f"ceiling_downgrade: {_intent} → {_ceiling_model} (source={_exempt_source})")
                if _turn_contract is not None:
                    _turn_contract.note_switch(
                        model, _ceiling_model,
                        reason=f"intent 상한 라우팅({_intent})", kind="ceiling_downgrade",
                    )
                model = _ceiling_model
                resolved_model, resolved_row = await _resolve_registered_model_alias(model, provider=_qualified_provider)
                if resolved_model and resolved_model != model:
                    model = resolved_model
                _qualified_provider = str((resolved_row or {}).get("provider") or _qualified_provider or "").strip().lower() or None
    elif not _explicit_model_requested:
        _policy_model, _policy_reason = await _resolve_governed_intent_model(
            intent=_intent,
            current_model=model,
            session_id=session_id,
        )
        if _policy_model:
            logger.info(f"cascade_downgrade: {_intent} → {_policy_model} ({_policy_reason})")
            if _turn_contract is not None:
                _turn_contract.note_switch(
                    model, _policy_model,
                    reason=f"intent 정책 강등({_intent}: {_policy_reason})", kind="policy_downgrade",
                )
            model = _policy_model
            resolved_model, resolved_row = await _resolve_registered_model_alias(model, provider=_qualified_provider)
            if resolved_model and resolved_model != model:
                logger.info("registered_model_alias_resolved_after_policy: '%s' -> '%s'", model, resolved_model)
                model = resolved_model
            _qualified_provider = str((resolved_row or {}).get("provider") or _qualified_provider or "").strip().lower() or None
    else:
        if not retry_override:
            await _record_ceiling_shadow(
                intent=_intent, current_model=model,
                skip_reason="user_pinned" if (_pinned_no_switch or _effective_override or _model_locked or _provider_pinned) else "explicit_model",
                turn_source=str(getattr(_turn_contract, "source", "") or "unknown"), session_id=session_id,
            )
        if retry_override:
            logger.info(f"cascade_skip: retry_override '{model}', intent='{_intent}' — stream retry chain model, not a user choice")
        elif _model_locked:
            logger.info(f"cascade_skip: user explicitly selected '{model}', intent='{_intent}' — respecting user choice")
        elif _db_default_applied:
            logger.info(
                "cascade_skip: DB default model '%s' selected for auto-routed intent='%s'",
                model,
                _intent,
            )

    # 시스템 발신 턴(intent_override): 사용자가 모델을 고르지 않은 턴이라 정책 후보를 섀도로 남기고,
    # 플래그가 켜진 경우에만 intent_policies 기본 모델로 바꾼다.
    if (
        not retry_override
        and not _effective_override
        and not _model_locked
        and not _pinned_no_switch
        and getattr(_turn_contract, "system_origin_intent", None)
    ):
        _system_route_model = await _route_system_origin_turn(
            contract=_turn_contract, served_model=model, session_id=session_id,
        )
        if _system_route_model and _system_route_model != model:
            logger.info(
                "system_turn_route: %s → %s (intent=%s)",
                model, _system_route_model, _turn_contract.system_origin_intent,
            )
            model = _system_route_model
            resolved_model, resolved_row = await _resolve_registered_model_alias(model)
            if resolved_model and resolved_model != model:
                model = resolved_model
            _qualified_provider = str((resolved_row or {}).get("provider") or "").strip().lower() or None

    from app.services.intent_router import resolve_intent_temperature as _rit
    _ctx_temperature.set(await _rit(_intent))

    runtime_available_models = await get_available_model_ids()
    registered_row = resolved_row or await _get_registered_model_row(model, provider=_qualified_provider)
    _explicit_registered_runtime = bool(
        _explicit_model_requested
        and registered_row
        and (registered_row.get("is_active") or registered_row.get("is_executable"))
    )
    if runtime_available_models and not _provider_pinned and not _explicit_registered_runtime and not _is_model_runtime_available(model, runtime_available_models):
        fallback_model = await _fallback_for_unavailable_model(
            model,
            runtime_available_models,
            requested_row=registered_row,
        )
        logger.warning("registry_model_unavailable: '%s' -> '%s'", model, fallback_model)
        model = fallback_model
        _qualified_provider = None
        resolved_model, resolved_row = await _resolve_registered_model_alias(model)
        if resolved_model:
            model = resolved_model
        registered_row = resolved_row or await _get_registered_model_row(model)
    route_metadata = _route_metadata(registered_row)
    if (
        _provider_pinned
        and _qualified_provider in {"openai", "codex"}
        and model in _CODEX_MODELS
        and not route_metadata
    ):
        # Fill only missing backend metadata. Preserve configured proxy routes,
        # and send older Codex rows through the provider-pinned error handling.
        configured_metadata = _coerce_metadata((registered_row or {}).get("metadata"))
        if str(configured_metadata.get("execution_backend") or "").strip():
            yield {"type": "error", "content": f"provider={_qualified_provider} model={model}: unsupported execution backend"}
            return
        configured_metadata = {
            **configured_metadata,
            "execution_backend": "codex_cli" if _qualified_provider == "codex" else "openai_compatible_direct",
        }
        route_metadata = _route_metadata({**registered_row, "metadata": configured_metadata})
    model_is_known_runtime = bool(runtime_available_models) and _is_model_runtime_available(model, runtime_available_models)
    if not _provider_pinned and not registered_row and not route_metadata and not model_is_known_runtime:
        _unknown_model = model
        model = _mr.role_scalar("default_chat_model")
        logger.warning(f"unknown_model_fallback: '{_unknown_model}' → '{model}'")
        resolved_model, resolved_row = await _resolve_registered_model_alias(model)
        if resolved_model:
            model = resolved_model
        registered_row = resolved_row or await _get_registered_model_row(model)
        route_metadata = _route_metadata(registered_row)

    # 자기 모델 질문 오답 방지: 실제 라우트 id + 제조사를 시스템 프롬프트에 명시
    _maker = "Alibaba (알리바바)" if any(q in model.lower() for q in _mr.role_list("alibaba_maker_markers")) and model in _ALIBABA_MODELS else \
             "DeepSeek (딥시크)" if model.startswith("deepseek-") else \
             "Google (구글)" if "gemini" in model.lower() else \
             "Moonshot AI (문샷)" if "kimi" in model.lower() else \
             "MiniMax (미니맥스)" if "minimax" in model.lower() else \
             "Anthropic (앤트로픽)" if "claude" in model.lower() else \
             "Meta" if "llama" in model.lower() else ""
    _maker_line = f"이 모델의 **제조사**는 {_maker} 입니다. 제조사를 정확히 안내하세요.\n" if _maker else ""
    system_prompt = (
        system_prompt
        + "\n\n<aads_model_identity>\n"
        + "이 대화 턴 응답 생성에 사용 중인 **백엔드 라우트 모델 id**는 `"
        + model
        + "` 입니다.\n"
        + _maker_line
        + "사용자가 어떤 LLM/모델인지 물으면 위 id(및 이에 대응하는 공식 제품명, 제조사)로만 답하고, "
        + "임의로 다른 모델명이나 제조사(예: 설정과 다른 Gemini/Claude/Google)로 말하지 마세요.\n"
        + "</aads_model_identity>"
    )
    system_prompt += _build_active_project_context(await _resolve_codex_project(session_id))

    _registered_provider = (registered_row or {}).get("provider")
    _antigravity_cli_route = (
        _qualified_provider == "antigravity" or _registered_provider == "antigravity"
        or (not _qualified_provider and not _registered_provider and model in _ANTIGRAVITY_MODELS)
    )
    if route_metadata and not _antigravity_cli_route:
        provider = str((registered_row or {}).get("provider") or "")
        backend = str(route_metadata.get("execution_backend") or "").strip()
        if provider == "deepseek":
            backend = "litellm_proxy"
            route_metadata = {
                **route_metadata,
                "execution_backend": backend,
                "execution_model_id": _litellm_deepseek_model_id(model),
                "execution_base_url": "",
            }
        if backend == "openai_compatible_direct":
            async for event in _stream_direct_openai_provider(
                model,
                provider,
                route_metadata,
                system_prompt,
                messages,
                tools=tools,
                session_id=session_id,
                **({"allow_fallback": False} if _provider_pinned or _pinned_no_switch else {}),
            ):
                yield event
            return
        elif backend == "litellm_proxy":
            request_model = str(route_metadata.get("execution_model_id") or model).strip() or model
            async for event in _stream_litellm_openai(
                request_model,
                system_prompt,
                messages,
                tools=tools,
                session_id=session_id,
                display_model=model,
                cost_model=model,
                **({"reasoning_effort": route_metadata["reasoning_effort"]}
                   if route_metadata.get("reasoning_effort") is not None else {}),
            ):
                yield event
            return
        elif backend == "pc_ollama":
            async for event in _stream_pc_ollama_provider(
                model,
                route_metadata,
                system_prompt,
                messages,
                tools=tools,
                session_id=session_id,
            ):
                yield event
            return
        elif backend == "codex_cli":
            _cx_blocked, _cx_detail = await _codex_quota_exhausted()
            _codex_pinned = bool(_provider_pinned or _pinned_no_switch)
            _codex_switch_allowed = not _pinned_no_switch and (
                not _codex_pinned or os.getenv("AADS_CODEX_PINNED_FALLBACK", "1") != "0"
            )
            _codex_original_error: dict[str, Any] = {}
            _codex_had_error = False
            _codex_error_content = ""
            _codex_is_tool_error = False
            # Codex 는 한도 초과 시 에러가 아니라 "200 + 0토큰"으로 끝난다. 내용이 전혀
            # 없으면 성공으로 보지 말고 실패로 승격해, 아래 폴백 체계를 그대로 태운다.
            # (기존에는 output_validator 가 사후에 잡을 때까지 재시도를 낭비했다.)
            _codex_emitted_chars = 0

            async def _codex_source() -> AsyncGenerator[Dict[str, Any], None]:
                if _cx_blocked:
                    yield {"type": "error", "content": f"provider=codex model={model}: quota unavailable: {_cx_detail}"}
                    return
                async for item in _stream_codex_relay(
                    model, system_prompt, messages, tools=tools, session_id=session_id,
                ):
                    yield item

            async for event in _codex_source():
                if event.get("type") == "error":
                    if event.get("error_type") == "incomplete_stream":
                        yield event
                        return
                    _codex_had_error = True
                    _codex_original_error = dict(event)
                    _codex_error_content = event.get("content", "")
                    _err_lower = _codex_error_content.lower()
                    _codex_is_tool_error = (
                        event.get("error_category") == "tool_transport_error"
                        or any(k in _err_lower for k in (
                            "transport closed", "transport_closed", "mcp",
                            "tool_error", "tool error", "connection reset",
                        ))
                    )
                    break
                if event.get("type") in ("delta", "text", "content"):
                    _codex_emitted_chars += len(str(event.get("content") or ""))
                elif event.get("type") in ("tool_use", "tool_result"):
                    _codex_emitted_chars += 1  # 도구를 썼다면 빈 응답이 아니다
                yield event
                if event.get("type") == "done" and event.get("codex_turn_completed"):
                    return
            if not _codex_had_error and _codex_emitted_chars == 0:
                _codex_had_error = True
                _codex_error_content = (
                    "codex_empty_response: 모델이 내용을 반환하지 않았습니다 "
                    "(주간 한도 소진 시 나타나는 증상)"
                )
                logger.warning("codex_empty_response model=%s — 폴백으로 전환", model)
            if not _codex_had_error:
                return
            if _codex_original_error.get("terminal"):
                yield _codex_original_error
                return
            if _codex_is_tool_error:
                yield {**_codex_original_error, "type": "error", "content": _codex_error_content,
                       "error_category": "tool_transport_error"}
                return
            _codex_quota_failure = (
                _cx_blocked or _codex_error_content.startswith("codex_empty_response:")
                or _codex_error_is_quota(_codex_error_content)
            )
            if not _codex_switch_allowed or (_codex_pinned and not _codex_quota_failure):
                content = _codex_error_content if _cx_blocked else f"provider=codex model={model}: {_codex_error_content}"
                yield {**_codex_original_error, "type": "error", "content": content}
                return
            _CODEX_FB = _mr.live_map_list("codex_failure_fallback_chain")
            try:
                _has_model_chain = bool(await _per_model_fallback_rows(model))
            except Exception:
                _has_model_chain = False
            _configured_cfb = await _configured_llm_fallback_candidates(
                model,
                await get_available_model_ids(),
                excluded_providers=set() if _has_model_chain else {"codex", "deepseek", "gemini", "google"},
            )
            _plan = _codex_fallback_plan(
                model, pinned=_codex_pinned, configured=_configured_cfb,
                defaults=_CODEX_FB.get(model, []), per_model=_has_model_chain,
            )
            def _codex_final_error(errors: list[dict[str, Any]]) -> dict[str, Any]:
                if errors and errors[-1].get("terminal"):
                    return {**errors[-1], "fallback_errors": errors}
                content = _codex_error_content
                if _codex_pinned and not _cx_blocked:
                    content = f"provider=codex model={model}: {content}"
                suffix = "".join(f" | {item['stage']}: {item.get('content', '')}" for item in errors)
                return {**_codex_original_error, "type": "error",
                        "content": content + suffix, "fallback_errors": errors}

            _fallback_errors: list[dict[str, Any]] = []
            _chain_failed = False
            async for event in _stream_codex_fallback_chain(
                model, "한도 소진" if _cx_blocked else "장애", _plan,
                system_prompt, messages, tools=tools, session_id=session_id,
            ):
                if event.get("type") == "_chain_failed":
                    _chain_failed = True
                    _fallback_errors.extend(event["errors"])
                elif event.get("type") == "error":
                    yield _codex_final_error(event["fallback_errors"])
                    return
                else:
                    yield event
            if not _chain_failed:
                return
            if not _codex_pinned:
                _secondary_available = await get_available_model_ids()
                # CEO 지시(2026-09-11): 유료 LiteLLM 폴백 비활성화 — Groq(무료)만 허용
                _secondary_candidates = await _configured_llm_fallback_candidates(
                    model,
                    _secondary_available,
                    excluded_providers={"codex", "anthropic", "openrouter", "qwen", "alibaba", "kimi", "minimax", "openai"},
                )
                _secondary_failed = False
                async for event in _stream_codex_fallback_chain(
                    model, "장애", _secondary_candidates, system_prompt, messages,
                    tools=tools, session_id=session_id,
                ):
                    if event.get("type") == "_chain_failed":
                        _secondary_failed = True
                        _fallback_errors.extend(event["errors"])
                    elif event.get("type") == "error":
                        yield _codex_final_error(_fallback_errors + event["fallback_errors"])
                        return
                    else:
                        yield event
                if not _secondary_failed:
                    return
            yield _codex_final_error(_fallback_errors)
            return

    route_backend = str(route_metadata.get("execution_backend") or "").strip()

    # Antigravity CLI 모델 → Relay /antigravity-stream 경유 (Google Pro OAuth, 실패 시 Codex CLI 폴백)
    # 공급자 판정 후 Claude/Gemini 이름 기반 분기보다 먼저 처리한다.
    if _antigravity_cli_route:
        _had_error = False
        async for event in _stream_antigravity_relay(model, system_prompt, messages, tools=tools, session_id=session_id):
            if _pinned_no_switch or _provider_pinned:
                yield event
                continue
            if event.get("type") == "error":
                _had_error = True
                logger.warning(f"antigravity_fallback: {model} failed, falling back to configured Codex model")
                break
            yield event
        if _had_error:
            fallback_model = await _get_codex_cli_fallback_model_from_db()
            yield {"type": "delta", "content": f"\n\n[{model} (Antigravity) 오류 → Codex CLI {fallback_model} 전환]\n\n"}
            async for event in _stream_codex_as_fallback(
                model, fallback_model, system_prompt, messages, tools=tools, session_id=session_id,
            ):
                yield event
        return

    # Claude 모델 → DB priority 기반 계정 교차 폴백 (rate limit은 계정별)
    #
    # 프로젝트 배정을 먼저 본다. 배정된 슬롯을 가진 프로젝트는 그 슬롯을
    # 먼저 집고, 남의 프로젝트에 배정된 슬롯은 후보에서 빠진다
    # (2026-09-15 대표님 지시). 배정이 없으면 종전 그대로 전역 순서다.
    _project_key = await _session_project_key(session_id)
    _slot_records = await _get_claude_slot_records(project=_project_key)
    _ACCOUNT_SLOTS = [slot for slot, _record in sorted(
        _slot_records.items(),
        key=lambda item: _slot_sort_key(item[0], item[1]),
    )]
    try:
        from app.services.slot_projects import order_slots_for_project

        _ACCOUNT_SLOTS = await order_slots_for_project(_ACCOUNT_SLOTS, _project_key)
    except Exception as _sp_err:
        logger.warning("slot_project_order_failed: %s", str(_sp_err)[:120])
    if not _ACCOUNT_SLOTS:
        _off_slots = set(await _ap_get_disabled_slots())
        _ACCOUNT_SLOTS = [
            s for s in (["2", "1"] if _CLAUDE_RELAY_NAVER_FIRST else ["1", "2"])
            if s not in _off_slots
        ]
    _MODEL_DOWNGRADE = _mr.live_map_list("claude_slot_downgrade_chain")
    _SAMEGRADE_FALLBACK = _mr.live_map_list("claude_samegrade_fallback")
    _GEMINI_SAMEGRADE = _mr.live_map("gemini_samegrade_fallback")
    # CLI Relay 비활성화 환경(CLAUDE_CLI_ENABLED=false, server5 등) → LiteLLM 직접 라우팅
    if not _CLAUDE_CLI_ENABLED and (model not in _GEMINI_MODELS and model in _ANTHROPIC_MODEL_ID):
        async for event in _stream_litellm(model, system_prompt, messages, tools=tools, session_id=session_id):
            yield event
        return

    if route_backend == "claude_cli_relay" or (model not in _GEMINI_MODELS and model in _ANTHROPIC_MODEL_ID):
        _original_model = model
        _downgrade = [model] if _explicit_model_requested else _MODEL_DOWNGRADE.get(model, [model])
        _fb_seq = []  # [(model, slot), ...]

        # 사전 슬롯 선택: 주간 한도를 다 쓴 계정은 아예 시도하지 않는다.
        # 턴 중간에 계정을 갈아타면 릴레이가 CLI 세션 매핑을 버려야 하고
        # (슬롯1 세션을 슬롯2 토큰으로 --resume 할 수 없다), 그 순간 도구 호출
        # 이력이 사라져 이미 끝낸 작업을 다시 한다. 2026-09-12 에 같은 커밋이
        # 두 번 만들어진 경로가 이것이다. 소진된 슬롯을 건너뛰면 폴백 자체가
        # 줄어 세션이 살아남는다. DB의 rate_limited_until 은 429마다 300초로
        # 덮이고 복구 잡이 지워 신호가 되지 못하므로 실측 사용률을 쓴다.
        _quota_blocked: Dict[str, str] = {}
        try:
            from app.services.oauth_usage_tracker import get_exhausted_slots
            _quota_blocked = await get_exhausted_slots()
        except Exception as _qb_err:
            logger.debug("exhausted slot lookup failed: %s", str(_qb_err)[:120])
        if _quota_blocked and len(_quota_blocked) < len(_ACCOUNT_SLOTS):
            logger.info("slot_preflight_skip: %s (주간 한도 소진)", ",".join(sorted(_quota_blocked)))

        # 쿨다운 스마트 정렬: 사용 가능 슬롯 먼저, 쿨다운 슬롯 뒤로
        _avail = [
            s for s in _ACCOUNT_SLOTS
            if _is_slot_available(s) and not _is_db_slot_rate_limited(_slot_records.get(s))
            and s not in _quota_blocked
        ]
        # 전부 소진이면 원래 순서를 유지한다(막힌 슬롯이라도 시도는 해야 한다).
        _quota_exhausted = [
            s for s in _ACCOUNT_SLOTS
            if s in _quota_blocked and _is_slot_available(s)
        ]
        _db_limited = [
            s for s in _ACCOUNT_SLOTS
            if _is_slot_available(s) and _is_db_slot_rate_limited(_slot_records.get(s))
            and s not in _quota_blocked
        ]
        _cooled = [s for s in _ACCOUNT_SLOTS if not _is_slot_available(s)]
        # 여유 슬롯이 하나라도 있으면 막힌 슬롯은 후보에서 뺀다.
        #
        # 위 주석대로 "소진된 계정은 아예 시도하지 않는다"가 설계 의도인데,
        # 막힌 버킷을 뒤에 이어 붙이는 바람에 실제로는 늘 시도됐다. 복구 시각이
        # 사흘 뒤인 슬롯을 시도하면 결과는 정해져 있고, 그 계정의 주간 한도
        # 메시지가 최종 오류로 사용자에게 나간다. 2026-09-13 09:54 에 슬롯2 가
        # 낡은 resume ID 로 한 번 실패하자 슬롯1(09-16 복구)로 내려가 "weekly
        # limit · resets Sep 16" 이 채팅에 뜬 경로가 이것이다.
        #
        # 막힌 슬롯을 남기는 경우는 하나뿐이다 — 쓸 수 있는 슬롯이 아예 없을 때.
        # 그때는 시도해야 정확한 한도 메시지를 사용자에게 보여줄 수 있다.
        _smart_slots = []
        _buckets = (_avail,) if _avail else (_db_limited, _quota_exhausted, _cooled)
        for _bucket in _buckets:
            for _s in _bucket:
                if _s not in _smart_slots:
                    _smart_slots.append(_s)
        if _avail and (_db_limited or _quota_exhausted or _cooled):
            logger.info(
                "slot_blocked_skip: 여유=%s 제외=%s",
                ",".join(_avail),
                ",".join(sorted(set(_db_limited + _quota_exhausted + _cooled))),
            )

        _auth_failed_slots = set()
        # 갱신 대기(oauth_slot_busy)는 계정 문제가 아니므로 격리·쿨다운 대상이 아니다.
        # 다만 같은 요청 안에서는 다시 기다리지 않고 다른 계정으로 넘어간다.
        _busy_slots = set()
        _fail_state = {"hard": False}

        async def _stream_with_slots(_target_model: str) -> AsyncGenerator[Dict[str, Any], None]:
            for _si, _slot in enumerate(_smart_slots):
                if _slot in _auth_failed_slots or _slot in _busy_slots:
                    continue
                if _si > 0:
                    logger.info(f"fallback[{_si}/{len(_smart_slots)}]: {_target_model} slot={_slot}")

                _err = False
                _err_msg = ""
                async for event in _stream_cli_relay(_target_model, system_prompt, messages, tools=tools, session_id=session_id, oauth_slot=_slot):
                    if event.get("type") == "error":
                        if event.get("terminal"):
                            yield event
                            return
                        _err = True
                        _err_msg = event.get("content", "")
                        logger.warning(f"relay_err: {_target_model}/slot{_slot}[{_si}] — {_err_msg[:80]}")
                        if _is_request_rejected_error(_err_msg):
                            yield _request_rejected_event(_err_msg)
                            return
                        if _is_oauth_slot_busy_error(_err_msg):
                            _busy_slots.add(_slot)
                            logger.warning("oauth_slot_busy_skip: slot=%s — 쿨다운·격리 없음", _slot)
                            break
                        _fail_state["hard"] = True
                        if _is_model_only_limit(event):
                            _mark_model_limited(_slot, _target_model, event)
                        elif any(k in _err_msg.lower() for k in ("429", "rate", "limit", "overloaded", "quota")):
                            _reset_secs = _parse_quota_reset_seconds(_err_msg)
                            _mark_slot_cooldown(_slot, duration_override=_reset_secs)
                            _slot_key = _slot_records.get(_slot, {}).get("key_name")
                            if _slot_key:
                                await _mark_key_rate_limited(_slot_key, seconds=_reset_secs)
                            logger.warning("quota_reset_parsed: slot=%s seconds=%d msg=%s", _slot, _reset_secs, _err_msg[:120])
                        elif _is_cli_auth_error(_err_msg):
                            _auth_failed_slots.add(_slot)
                        break
                    yield event

                if not _err:
                    return

                await _relay_clear_aads_session_for_oauth_fallback(session_id)

                if _slot == _ACCOUNT_SLOTS[0] and not _suppresses_sdk_fallback(_err_msg):
                    _err = False
                    logger.info(f"relay_failed: SDK for {_target_model}[{_si}]")
                    async for event in _iter_agent_sdk_fallback(
                        _target_model, system_prompt, messages, session_id,
                    ):
                        if event.get("type") == "error":
                            _err = True
                            logger.warning(f"sdk_err: {_target_model}[{_si}] — {event.get('content', '')[:80]}")
                            break
                        yield event
                    if not _err:
                        return

                logger.warning(f"tier_exhausted: {_target_model}/slot{_slot}[{_si}]")

            raise RuntimeError(f"all_slots_failed: {_target_model}")

        for _dg in _downgrade:
            for _sl in _smart_slots:
                _fb_seq.append((_dg, _sl))

        # 후보가 모두 제한된 경우 정확한 안내를 위해 원래 후보를 시도한다.
        _fb_seq = [(m, s) for m, s in _fb_seq if not _is_model_limited(s, m)] or _fb_seq

        for _fi, (_fm, _fs) in enumerate(_fb_seq):
            if _fs in _auth_failed_slots or _fs in _busy_slots:
                continue
            if _fi > 0:
                logger.info(f"fallback[{_fi}/{len(_fb_seq)}]: {_fm} slot={_fs}")

            # Tier1: CLI Relay (oauth_slot으로 계정 지정)
            _err = False
            _err_msg = ""
            _yielded = 0
            async for event in _stream_cli_relay(_fm, system_prompt, messages, tools=tools, session_id=session_id, oauth_slot=_fs):
                if event.get("type") == "error":
                    if event.get("terminal"):
                        yield event
                        return
                    _err = True
                    _err_msg = event.get("content", "")
                    logger.warning(f"relay_err: {_fm}/slot{_fs}[{_fi}] — {_err_msg[:80]}")
                    if _is_request_rejected_error(_err_msg):
                        yield _request_rejected_event(_err_msg)
                        return
                    _err_lower = _err_msg.lower()
                    if _is_oauth_slot_busy_error(_err_msg):
                        _busy_slots.add(_fs)
                        logger.warning("oauth_slot_busy_skip: slot=%s — 쿨다운·격리 없음", _fs)
                        break
                    _fail_state["hard"] = True
                    # 429/한도/크레딧 오류 → 복구 시간 파싱 후 쿨다운 등록
                    if _is_model_only_limit(event):
                        _mark_model_limited(_fs, _fm, event)
                    elif any(k in _err_lower for k in ("429", "rate", "limit", "overloaded", "quota")):
                        _reset_secs = _parse_quota_reset_seconds(_err_msg)
                        _mark_slot_cooldown(_fs, duration_override=_reset_secs)
                        _slot_key = _slot_records.get(_fs, {}).get("key_name")
                        if _slot_key:
                            await _mark_key_rate_limited(_slot_key, seconds=_reset_secs)
                        logger.warning("quota_reset_parsed: slot=%s seconds=%d msg=%s", _fs, _reset_secs, _err_msg[:120])
                    # 출력 없이 사라진 건 계정 잘못이 아니다. 쿨다운을 걸면
                    # 유일한 계정을 우리 손으로 봉인한다.
                    elif _is_bare_cli_exit(_err_msg):
                        logger.warning(
                            "cli_no_output_no_cooldown: slot=%s — 같은 슬롯에서 재시도", _fs)
                    # CLI exit 반복 실패는 짧은 고정 쿨다운 적용
                    elif any(k in _err_lower for k in ("cli exited", "exit code", "exited with code")):
                        _mark_slot_cooldown(_fs, duration_override=60)
                    elif _is_cli_auth_error(_err_msg):
                        _auth_failed_slots.add(_fs)
                    break
                _yielded += 1
                yield event

            # 출력 없이 사라진 CLI 도 같은 자리에서 한 번 더 붙어 본다.
            # 종료코드가 지어낸 값일 수 있어(asyncio 255) 계정을 탓할 근거가
            # 없다. 한 번뿐이라 낭비도 한 번이다.
            if _err and _yielded == 0 and _is_bare_cli_exit(_err_msg):
                logger.info("cli_no_output_retry: slot=%s model=%s", _fs, _fm)
                _err = False
                _err_msg = ""
                async for event in _stream_cli_relay(_fm, system_prompt, messages, tools=tools, session_id=session_id, oauth_slot=_fs):
                    if event.get("type") == "error":
                        if event.get("terminal"):
                            yield event
                            return
                        _err = True
                        _err_msg = event.get("content", "")
                        logger.warning("cli_no_output_retry_failed: slot=%s — %s", _fs, _err_msg[:100])
                        # 두 번 연속이면 그때는 슬롯을 의심한다.
                        _mark_slot_cooldown(_fs, duration_override=60)
                        break
                    yield event

            if not _err:
                return

            await _relay_clear_aads_session_for_oauth_fallback(session_id)

            # Tier2: Agent SDK (첫 계정에서만 — 컨테이너 고정 토큰)
            if _fs == _ACCOUNT_SLOTS[0] and not _suppresses_sdk_fallback(_err_msg):
                _err = False
                logger.info(f"relay_failed: SDK for {_fm}[{_fi}]")
                async for event in _iter_agent_sdk_fallback(
                    _fm, system_prompt, messages, session_id,
                ):
                    if event.get("type") == "error":
                        _err = True
                        logger.warning(f"sdk_err: {_fm}[{_fi}] — {event.get('content', '')[:80]}")
                        break
                    yield event
                if not _err:
                    return

            logger.warning(f"tier_exhausted: {_fm}/slot{_fs}[{_fi}]")

        # 모든 계정을 다 써 봤다. 여기까지 왔다는 것은 **갈아탈 곳이 없었다**는
        # 뜻이다. 2026-09-15 15:11 에 실제로 그랬다 — 슬롯 1 은 주간 한도 소진,
        # 슬롯 3 은 꺼짐, 남은 슬롯 2 가 삐끗하자 턴이 3분간 조용히 죽었다.
        #
        # 조용히 죽는 것이 가장 나쁘다. 대표님께 알리고, 사용자에게도 왜
        # 멈췄는지 보여준다.
        _busy_only = bool(_busy_slots) and not _fail_state["hard"]
        await _alert_no_slots_left(
            _ACCOUNT_SLOTS, _slot_records, _quota_blocked, session_id,
            busy_slots=_busy_slots, busy_only=_busy_only,
        )

        # 갱신 잠금 대기는 제공자 장애가 아니다. 장애 기록·동급 폴백 전에 종료한다.
        if _busy_only:
            yield {"type": "delta", "content": _OAUTH_SLOT_BUSY_ONLY_NOTICE}
            yield {
                "type": "interrupted", "content": "oauth_slot_busy",
                "terminal": True, "reason": "oauth_slot_busy",
                "error_type": "oauth_slot_busy",
            }
            yield {
                "type": "error", "content": "oauth_slot_busy",
                "terminal": True, "stream_status": "interrupted",
                "reason": "oauth_slot_busy", "error_type": "oauth_slot_busy",
            }
            return

        # Tier3: LiteLLM 유료 경로 비활성화 (CEO 지시) → Codex CLI/samegrade 폴백으로 직행
        logger.info(f"litellm_direct_fallback_skipped: {_original_model} — paid route disabled, proceeding to samegrade")

        # 모든 Claude 모델×계정 실패 → 동급 외부 모델 순차 시도
        try:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as conn:
                import hashlib as _hl
                _eh = _hl.sha256(f"claude_api_fallback:model_selector:{model}".encode()).hexdigest()[:64]
                await conn.execute(
                    "INSERT INTO error_log (error_hash, error_type, source, server, message, stack_trace, created_at) VALUES ($1, $2, $3, $4, $5, $6, NOW()) ON CONFLICT (error_hash) DO UPDATE SET occurrence_count = error_log.occurrence_count + 1, last_seen = NOW()",
                    _eh, "claude_api_fallback", "model_selector.cli_relay_path", "aads-server",
                    f"Claude {model} → samegrade fallback 전환 (계정 교차 {' → '.join(f'{m}/s{s}' for m,s in _fb_seq)} 모두 실패)",
                    "",
                )
            from app.services.error_book import ingest_error_event

            await ingest_error_event(
                error_type="claude_api_fallback",
                source="model_selector.cli_relay_path",
                server="aads-server",
                message=(
                    f"Claude {model} → samegrade fallback 전환 "
                    f"(계정 교차 {' → '.join(f'{m}/s{s}' for m,s in _fb_seq)} 모두 실패)"
                ),
                project="AADS",
                error_hash=_eh,
            )
        except Exception as _log_err:
            logger.warning(f"error_log insert failed: {_log_err}")

        # 버전 붙은 모델 id 도 동급 폴백을 받게 한다.
        #
        # 표의 키는 alias(claude-opus)인데 채팅 주 모델은 claude-opus-5 로 들어온다.
        # 정확히 일치하는 키가 없어 `.get()` 이 빈 목록을 돌려줬고, 두 계정이 모두
        # 한도에 걸린 2026-09-13 12:39/13:21 KST 에는 codex 동급 폴백을 한 번도
        # 시도하지 않고 "전체 LLM 장애" 로 끝났다(실측: 해당 시각 samegrade 로그 0건).
        # alias 로 한 번 더 조회해 claude-opus-4-7 같은 후속 id 도 같이 살린다.
        _samegrade_list = [] if _explicit_model_requested else (
            _SAMEGRADE_FALLBACK.get(_original_model)
            or _SAMEGRADE_FALLBACK.get(_normalize_intent_policy_model(_original_model), [])
        )
        _samegrade_success = False
        for _sg_model in _samegrade_list:
            try:
                yield {"type": "delta", "content": f"\n\n⚠️ _Claude 일시 장애 — {_sg_model}로 전환하여 계속합니다._\n\n"}
                _sg_had_error = False
                if _sg_model in _CODEX_MODELS:
                    _sg_stream = _stream_codex_relay(_sg_model, system_prompt, messages, tools=tools, session_id=session_id)
                else:
                    _sg_stream = _stream_litellm(_sg_model, system_prompt, messages, tools=tools, session_id=session_id)
                async for event in _sg_stream:
                    if isinstance(event, dict) and event.get("type") == "error":
                        _sg_had_error = True
                        logger.warning(f"samegrade_fallback_failed: {_original_model} -> {_sg_model}: {event.get('content', '')[:120]}")
                        break
                    yield event
                if not _sg_had_error:
                    _samegrade_success = True
                    break
            except Exception as _sg_err:
                logger.warning(f"samegrade_fallback_failed model={_sg_model}: {_sg_err}")
                continue

        if (
            _normalize_intent_policy_model(_original_model) in _mr.role_list("intent_last_resort_trigger_models")
            and not _samegrade_success
            and not _pinned_no_switch
        ):
            _last_resort_model = _mr.role_scalar("default_chat_model")
            logger.warning(f"all_samegrade_failed: {_original_model} → last_resort {_last_resort_model}")
            try:
                async for event in _stream_with_slots(_last_resort_model):
                    yield event
                return
            except Exception as e:
                logger.error(f"last_resort_sonnet_failed: {e}")

        if not _samegrade_success:
            if not _pinned_no_switch:
                yield {
                    "type": "delta",
                    "content": "\n\n⚠️ _전체 LLM 장애 — 잠시 후 다시 시도해주세요._\n\n",
                }
            yield {
                "type": "interrupted",
                "content": "All LLM providers failed",
                "terminal": True,
                "reason": "provider_fallback_exhausted",
            }
            yield {
                "type": "error",
                "content": "All LLM providers failed",
                "terminal": True,
                "stream_status": "interrupted",
            }
        return

    # Gemini 모델 → LiteLLM 경유 (실패 시 동급 Claude 우선 폴백)
    if model in _GEMINI_MODELS:
        _had_error = False
        async for event in _stream_litellm(model, system_prompt, messages, tools=tools, session_id=session_id):
            if event.get("type") == "error" and not _pinned_no_switch:
                _had_error = True
                logger.warning(f"gemini_fallback: {model} failed, falling back to same-grade model")
                break
            yield event
        if _had_error:
            _fallback_model = _GEMINI_SAMEGRADE.get(model, _mr.role_scalar("default_chat_model"))
            _fallback_intent = IntentResult(
                intent=intent_result.intent,
                model=_fallback_model,
                use_tools=intent_result.use_tools,
                tool_group=intent_result.tool_group,
            )
            yield {"type": "delta", "content": f"\n\n⚠️ _{model} 장애 — {_fallback_model}로 전환하여 계속합니다._\n\n"}
            async for event in _stream_anthropic(_fallback_intent, _fallback_model, system_prompt, messages, tools, session_id=session_id):
                yield event
        return

    # Groq / DeepSeek 모델 → LiteLLM 경유 (OpenAI 호환, 실패 시 Codex CLI 폴백)
    if model in _GROQ_MODELS or model in _DEEPSEEK_MODELS:
        _had_error = False
        _request_model = _litellm_deepseek_model_id(model) if model in _DEEPSEEK_MODELS else model
        async for event in _stream_litellm_openai(
            _request_model,
            system_prompt,
            messages,
            tools=tools,
            session_id=session_id,
            display_model=model,
            cost_model=model,
        ):
            if event.get("type") == "error" and not _pinned_no_switch:
                _had_error = True
                logger.warning(f"litellm_fallback: {model} failed, falling back to configured Codex model")
                break
            yield event
        if _had_error:
            fallback_model = await _get_codex_cli_fallback_model_from_db()
            yield {"type": "delta", "content": f"\n\n[{model} 오류 → Codex CLI {fallback_model} 전환]\n\n"}
            async for event in _stream_codex_as_fallback(
                model, fallback_model, system_prompt, messages, tools=tools, session_id=session_id,
            ):
                yield event
        return

    # OpenRouter 모델 → LiteLLM 경유 (openrouter/ prefix 붙여서 전달, 실패 시 Codex CLI 폴백)
    if model in _OPENROUTER_MODELS:
        _or_model = model
        _had_error = False
        async for event in _stream_litellm_openai(_or_model, system_prompt, messages, tools=tools, session_id=session_id):
            if event.get("type") == "error" and not _pinned_no_switch:
                _had_error = True
                logger.warning(f"openrouter_fallback: {model} ({_or_model}) failed, falling back to configured Codex model")
                break
            if event.get("type") in ("done", "model_info"):
                event = {**event, "model": model}
            yield event
        if _had_error:
            fallback_model = await _get_codex_cli_fallback_model_from_db()
            yield {"type": "delta", "content": f"\n\n[{model} 오류 → Codex CLI {fallback_model} 전환]\n\n"}
            async for event in _stream_codex_as_fallback(
                model, fallback_model, system_prompt, messages, tools=tools, session_id=session_id,
            ):
                yield event
        return

    # Alibaba/Qwen 모델 → LiteLLM 경유 (DashScope, 실패 시 Codex CLI 폴백)
    if model in _ALIBABA_MODELS:
        _had_error = False
        async for event in _stream_litellm_openai(model, system_prompt, messages, tools=tools, session_id=session_id):
            if event.get("type") == "error" and not _pinned_no_switch:
                _had_error = True
                logger.warning(f"alibaba_fallback: {model} failed, falling back to configured Codex model")
                break
            if event.get("type") in ("done", "model_info"):
                event = {**event, "model": model}
            yield event
        if _had_error:
            fallback_model = await _get_codex_cli_fallback_model_from_db()
            yield {"type": "delta", "content": f"\n\n[{model} 오류 → Codex CLI {fallback_model} 전환]\n\n"}
            async for event in _stream_codex_as_fallback(
                model, fallback_model, system_prompt, messages, tools=tools, session_id=session_id,
            ):
                yield event
        return


    # Kimi / MiniMax 모델 → LiteLLM 경유 (실패 시 Codex CLI 폴백)
    if model in _KIMI_MODELS or model in _MINIMAX_MODELS:
        _had_error = False
        async for event in _stream_litellm_openai(model, system_prompt, messages, tools=tools, session_id=session_id):
            if event.get("type") == "error" and not _pinned_no_switch:
                _had_error = True
                logger.warning(f"kimi_minimax_fallback: {model} failed, falling back to configured Codex model")
                break
            if event.get("type") in ("done", "model_info"):
                event = {**event, "model": model}
            yield event
        if _had_error:
            fallback_model = await _get_codex_cli_fallback_model_from_db()
            yield {"type": "delta", "content": f"\n\n[{model} 오류 → Codex CLI {fallback_model} 전환]\n\n"}
            async for event in _stream_codex_as_fallback(
                model, fallback_model, system_prompt, messages, tools=tools, session_id=session_id,
            ):
                yield event
        return

    # Codex CLI 모델 → Relay /codex-stream 경유 (ChatGPT Plus OAuth, 실패 시 Claude Fable 폴백)
    if route_backend == "codex_cli" or model in _CODEX_MODELS:
        _had_error = False
        _cf_kind = "error"
        async for event in _stream_codex_relay(model, system_prompt, messages, tools=tools, session_id=session_id):
            if event.get("type") == "error":
                _had_error = True
                _cf_kind = _classify_claude_auth_error(event.get("content", ""))
                _cf_error_content = event.get("content", "")
                logger.warning(
                    "codex_fallback: %s failed (%s), falling back to the configured fallback model",
                    model, "Codex 인증 실패(재로그인 필요)" if _cf_kind != "error" else "error",
                )
                break
            yield event
        if _had_error and _pinned_no_switch:
            logger.warning("codex_pinned_no_switch: %s failed (%s) — user pinned, no fallback", model, _cf_kind)
            yield {"type": "error", "content": _cf_error_content}
            return
        if _had_error:
            _cf_label = "Codex 인증 실패(재로그인 필요)" if _cf_kind != "error" else f"{model} (Codex) 오류"
            yield {"type": "delta", "content": f"\n\n[{_cf_label} → Claude Fable 5.1 전환]\n\n"}
            _fallback_intent = IntentResult(
                intent=intent_result.intent,
                model=_mr.role_scalar("codex_failure_fallback_model"),
                use_tools=intent_result.use_tools,
                tool_group=intent_result.tool_group,
            )
            async for event in _stream_anthropic(_fallback_intent, _mr.role_scalar("codex_failure_fallback_model"), system_prompt, messages, tools, session_id=session_id):
                yield event
        return

    # OpenAI 모델 → LiteLLM 경유 (실패 시 Codex CLI 폴백)
    if model in _OPENAI_MODELS:
        _had_error = False
        async for event in _stream_litellm_openai(model, system_prompt, messages, tools=tools, session_id=session_id):
            if event.get("type") == "error" and not _pinned_no_switch:
                _had_error = True
                logger.warning(f"openai_fallback: {model} failed, falling back to configured Codex model")
                break
            if event.get("type") in ("done", "model_info"):
                event = {**event, "model": model}
            yield event
        if _had_error:
            fallback_model = await _get_codex_cli_fallback_model_from_db()
            yield {"type": "delta", "content": f"\n\n[{model} 오류 → Codex CLI {fallback_model} 전환]\n\n"}
            async for event in _stream_codex_as_fallback(
                model, fallback_model, system_prompt, messages, tools=tools, session_id=session_id,
            ):
                yield event
        return


def _convert_content_for_openai(content: Any) -> Any:
    """Anthropic content 블록 배열을 OpenAI/LiteLLM 포맷으로 변환."""
    if not isinstance(content, list):
        return content
    result = []
    for block in content:
        if not isinstance(block, dict):
            result.append({"type": "text", "text": str(block)})
        elif block.get("type") == "text":
            result.append({"type": "text", "text": block.get("text", "")})
        elif block.get("type") == "image":
            source = block.get("source", {})
            if source.get("type") == "base64":
                data_url = f"data:{source['media_type']};base64,{source['data']}"
                result.append({"type": "image_url", "image_url": {"url": data_url}})
    return result if len(result) != 1 or result[0].get("type") != "text" else result[0]["text"]


async def _stream_litellm(
    model: str,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """LiteLLM 프록시를 통한 스트리밍.
    Claude 모델: /v1/messages?beta=true (Anthropic 네이티브, 도구 호환성 보장)
    Gemini 모델: /chat/completions (OpenAI 호환)
    """
    _is_claude = model in _ANTHROPIC_MODEL_ID

    if _is_claude:
        async for event in _stream_litellm_anthropic(model, system_prompt, messages, tools, session_id=session_id):
            yield event
    else:
        async for event in _stream_litellm_openai(model, system_prompt, messages, tools, session_id=session_id):
            yield event


async def _stream_litellm_anthropic(
    model: str,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Claude 모델 → LiteLLM /v1/messages?beta=true (멀티턴 도구 루프 지원)."""
    current_msgs = [m for m in messages if m.get("role") != "system"]
    litellm_model = _ANTHROPIC_MODEL_ID.get(model, model)
    _display_model = litellm_model

    full_text = ""
    input_tokens = 0
    output_tokens = 0
    _MAX_RETRIES = 10
    _MAX_TOOL_TURNS = 50
    _user_anthropic_key = await _get_session_user_api_key(session_id, "anthropic")
    # BYOK 키가 OAuth 토큰(sk-ant-oat*, Claude Code setup-token)이면 x-api-key 가 아니라
    # Authorization: Bearer 로 보내야 한다. 여기서 무조건 x-api-key 를 쓰던 탓에
    # 구독 토큰을 등록한 사용자는 401 을 10회 재시도한 끝에 실패했다.
    # 2026-09-14 실측: 동일 토큰 Bearer 200 / x-api-key 401.
    if not (_user_anthropic_key or LITELLM_API_KEY).strip():
        yield {"type": "error", "content": "LITELLM_MASTER_KEY is not configured"}
        return
    _headers = {
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    if _user_anthropic_key.startswith("sk-ant-oat"):
        _headers["authorization"] = "Bearer {}".format(_user_anthropic_key)
    else:
        _headers["x-api-key"] = _user_anthropic_key or LITELLM_API_KEY
    _url = (
        "https://api.anthropic.com/v1/messages"
        if _user_anthropic_key
        else f"{LITELLM_BASE_URL}/v1/messages?beta=true"
    )
    if _user_anthropic_key:
        logger.info("model_selector_byok_anthropic_stream_enabled session=%s model=%s", str(session_id)[:8], litellm_model)

    # 사용량 한도 표시(P1). Anthropic 은 잔량 조회 API 를 주지 않으므로 응답 헤더가
    # 유일한 출처다. 성공(200)이든 429 든 그 순간 헤더를 긁어 최신 스냅샷으로 남긴다.
    # 기록 실패가 스트림을 끊지 않도록 record_snapshot 은 예외를 삼킨다.
    _rl_user_id = await _resolve_session_user_id(session_id)
    _rl_source = "byok" if _user_anthropic_key else "system"

    async def _capture_rate_limit(_resp) -> None:
        if not _rl_user_id:
            return
        try:
            from app.core.llm_rate_limit import record_snapshot

            await record_snapshot(
                user_id=_rl_user_id,
                headers=_resp.headers,
                provider="anthropic",
                key_source=_rl_source,
                model=litellm_model,
                status_code=_resp.status_code,
            )
        except Exception:
            pass

    yield {"type": "model_info", "model": _display_model}

    # Prompt Caching: system_prompt -> cache_control 블록 변환
    try:
        _cached_system = _build_system_with_cache(system_prompt)
    except Exception:
        _cached_system = system_prompt
    try:
        from app.core.cache_config import build_cached_tools as _bct
        _cached_tools = _bct(tools) if tools else tools
    except Exception:
        _cached_tools = tools

    try:
        async with httpx.AsyncClient(timeout=300.0) as client:
            for _turn in range(_MAX_TOOL_TURNS):
                req_body: Dict[str, Any] = {
                    "model": litellm_model,
                    "system": _cached_system,
                    "messages": current_msgs,
                    "max_tokens": _MAX_TOKENS_CLAUDE,
                    "stream": True,
                    "temperature": _ctx_temperature.get(0.2),
                }
                if _cached_tools:
                    req_body["tools"] = _cached_tools

                # 재시도 루프
                resp_ctx = None
                for _attempt in range(_MAX_RETRIES):
                    resp_ctx = client.stream("POST", _url, headers=_headers, json=req_body)
                    resp = await resp_ctx.__aenter__()
                    # 200 이든 429 든 헤더를 남긴다. 한도 표시가 가장 필요한
                    # 순간이 429 라서, 성공 응답만 기록하면 정작 쓸 값이 없다.
                    await _capture_rate_limit(resp)
                    if resp.status_code == 200:
                        break
                    await resp.aread()
                    await resp_ctx.__aexit__(None, None, None)
                    resp_ctx = None
                    if _attempt < _MAX_RETRIES - 1:
                        logger.warning(f"litellm_anthropic_retry: turn={_turn} attempt={_attempt+1}/{_MAX_RETRIES} status={resp.status_code}")
                        await asyncio.sleep(0.3)
                    else:
                        yield {"type": "error", "content": f"Claude API {resp.status_code} after {_MAX_RETRIES} retries"}
                        return

                if resp_ctx is None:
                    yield {"type": "error", "content": "no response"}
                    return

                # SSE 파싱
                _tool_uses = []  # 이번 턴의 도구 호출들
                _assistant_content = []  # assistant 메시지 content 블록

                try:
                    _current_tool_id = ""
                    _current_tool_name = ""
                    _current_tool_input_json = ""
                    _current_text = ""

                    async for line in resp.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        raw = line[6:].strip()
                        if not raw:
                            continue
                        try:
                            event = json.loads(raw)
                        except Exception:
                            continue

                        evt_type = event.get("type", "")

                        if evt_type == "content_block_start":
                            cb = event.get("content_block", {})
                            if cb.get("type") == "tool_use":
                                if _current_text:
                                    _assistant_content.append({"type": "text", "text": _current_text})
                                    _current_text = ""
                                _current_tool_id = cb.get("id", "")
                                _current_tool_name = cb.get("name", "")
                                _current_tool_input_json = ""

                        elif evt_type == "content_block_delta":
                            delta = event.get("delta", {})
                            if delta.get("type") == "text_delta":
                                text = delta.get("text", "")
                                if text:
                                    full_text += text
                                    _current_text += text
                                    yield {"type": "delta", "content": text}
                            elif delta.get("type") == "input_json_delta":
                                _current_tool_input_json += delta.get("partial_json", "")

                        elif evt_type == "content_block_stop":
                            if _current_tool_name:
                                _args = json.loads(_current_tool_input_json) if _current_tool_input_json else {}
                                _tool_uses.append({
                                    "id": _current_tool_id,
                                    "name": _current_tool_name,
                                    "input": _args,
                                })
                                _assistant_content.append({
                                    "type": "tool_use",
                                    "id": _current_tool_id,
                                    "name": _current_tool_name,
                                    "input": _args,
                                })
                                _current_tool_name = ""
                                _current_tool_id = ""
                                _current_tool_input_json = ""

                        elif evt_type == "message_delta":
                            usage = event.get("usage", {})
                            output_tokens += usage.get("output_tokens", 0)

                        elif evt_type == "message_start":
                            msg = event.get("message", {})
                            usage = msg.get("usage", {})
                            input_tokens += usage.get("input_tokens", 0)

                finally:
                    await resp_ctx.__aexit__(None, None, None)

                # 남은 텍스트 블록 추가
                if _current_text:
                    _assistant_content.append({"type": "text", "text": _current_text})

                # 도구 호출이 없으면 종료
                if not _tool_uses:
                    break

                # 도구 실행 + tool_results 구성
                tool_results = []
                from app.api.ceo_chat_tools import execute_tool as _exec_tool
                for tu in _tool_uses:
                    tool_input = _bind_tool_session_input(tu["name"], tu["input"], session_id)
                    yield {"type": "tool_use", "tool_name": tu["name"], "tool_use_id": tu["id"], "tool_input": tool_input, "provider_executed": True}
                    try:
                        result = await _exec_tool(tu["name"], tool_input, "", session_id or "")
                        yield {"type": "tool_result", "tool_name": tu["name"], "content": _tool_result_content(result, tu["name"])}
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": tu["id"],
                            "content": str(result)[:10000],
                        })
                    except Exception as _te:
                        logger.warning(f"tool_error: {tu['name']}: {_te}")
                        yield {"type": "delta", "content": f"\n[도구 {tu['name']} 실패: {str(_te)[:80]}]\n"}
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": tu["id"],
                            "content": f"Error: {str(_te)[:500]}",
                            "is_error": True,
                        })
                    # heartbeat (SSE 연결 유지)
                    yield {"type": "heartbeat"}

                # 다음 턴: assistant 메시지 + tool_results 추가
                current_msgs = current_msgs + [
                    {"role": "assistant", "content": _assistant_content},
                    {"role": "user", "content": tool_results},
                ]

                # CEO 인터럽트 체크 (BUG-1 FIX: LiteLLM 경로에서도 인터럽트 반영)
                if session_id:
                    from app.core.interrupt_queue import has_interrupt, pop_interrupts
                    if has_interrupt(session_id):
                        interrupts = pop_interrupts(session_id)
                        interrupt_text = "\n".join(i["content"] for i in interrupts)
                        _env_lines = interrupt_env_lines(interrupts)
                        if _env_lines:
                            interrupt_text = f"{interrupt_text}\n{_env_lines}"
                        # 인터럽트 첨부파일 → Vision content blocks
                        _intr_content: list | str = f"[CEO 추가 지시] 작업 도중 CEO가 새로운 지시를 보냈습니다. 현재까지의 작업 결과를 고려하고, 이 새 지시를 반영하여 다음 행동을 판단하세요. CEO 지시가 기존 작업과 충돌하면 CEO 지시를 우선합니다.\n\n{interrupt_text}{_interrupt_lifecycle.INTERRUPT_REPLY_INSTRUCTION}"
                        _intr_images, _intr_notice = await asyncio.to_thread(
                            _build_interrupt_image_blocks, interrupts, fmt="image_url",
                        )
                        if _intr_notice:
                            _intr_content = f"{_intr_content}\n\n{_intr_notice}"
                        if _intr_images:
                            _intr_content = [{"type": "text", "text": _intr_content}] + _intr_images
                        current_msgs.append({"role": "user", "content": _intr_content})
                        # 각 interrupt마다 개별 이벤트 yield (프론트 큐 동기화용)
                        for _applied_ev in await _interrupt_lifecycle.apply_interrupts(session_id, interrupts):
                            yield _applied_ev

    except Exception as e:
        logger.error(f"model_selector litellm_anthropic error: {e}")
        yield {"type": "error", "content": str(e)}
        return

    cost = _estimate_cost(model, input_tokens, output_tokens)
    yield {
        "type": "done",
        "model": _display_model,
        "cost": str(cost),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }


def _prepare_openai_chat_request(
    body: Dict[str, Any], model: str, *, direct: bool, requested_effort: Optional[str] = None,
) -> Dict[str, Any]:
    """Apply the documented GPT-6 Sol Chat Completions parameter rules."""
    if model != _mr.role_scalar("openai_sol_chat_model"):
        if direct and model in _OPENAI_REASONING_MODELS:
            body["max_completion_tokens"] = body.pop("max_tokens")
        return body
    effort = requested_effort if requested_effort is not None else ("none" if body.get("tools") else "low")
    if effort not in {"none", "low", "medium", "high", "xhigh", "max"}:
        raise ValueError(f"{model}: unsupported reasoning_effort={effort!r}")
    if body.get("tools") and effort != "none":
        raise ValueError(f"{model}: Chat Completions tools require reasoning_effort=none")
    body["reasoning_effort"] = effort
    if direct:
        body["max_completion_tokens"] = body.pop("max_tokens")
    if effort != "none":
        for key in ("temperature", "top_p", "top_logprobs", "logprobs"):
            body.pop(key, None)
    return body


async def _stream_litellm_openai(
    model: str,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
    *,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    display_model: Optional[str] = None,
    cost_model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Gemini 등 비-Claude 모델 → LiteLLM /chat/completions (OpenAI 호환).
    멀티턴 Agentic Loop + 병렬 도구 실행 지원 (AADS-202).
    """
    await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
    route_base_url = (base_url or LITELLM_BASE_URL).rstrip("/")
    route_api_key = api_key or LITELLM_API_KEY
    if not route_api_key.strip():
        yield {"type": "error", "content": "LITELLM_MASTER_KEY is not configured"}
        return
    route_display_model = display_model or model
    route_cost_model = cost_model or route_display_model

    clean_msgs = [m for m in messages if m.get("role") != "system"]
    clean_msgs = [
        {**m, "content": _convert_content_for_openai(m["content"])} for m in clean_msgs
    ]
    loop_msgs: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}] + clean_msgs

    full_text = ""
    thinking_text = ""
    input_tokens = 0
    output_tokens = 0

    # Thinking/reasoning 모델: reasoning_effort=low로 사고 토큰 절감 + max_tokens 확대
    is_thinking = model in _GEMINI_THINKING_MODELS or model in _OPENAI_REASONING_MODELS
    # 모델별 max_tokens 제한 (제공사 한도 초과 방지)
    _MODEL_MAX_TOKENS = _mr.live_value_map("model_max_tokens")
    _default_max = _MAX_TOKENS_GEMINI_THINKING if is_thinking else _MAX_TOKENS_GEMINI
    max_tokens = _MODEL_MAX_TOKENS.get(model, _default_max)
    extra_params: Dict[str, Any] = {}
    if is_thinking:
        extra_params["reasoning_effort"] = "low"
    # DeepSeek V4 Pro/Flash: thinking 활성 시 content가 비고 reasoning_content만 내려오는
    # 케이스가 있어 채팅 본문 안정성을 위해 기본 채팅 경로에서는 thinking을 끈다.
    if model in _mr.role_list("deepseek_thinking_disabled_models"):
        extra_params["extra_body"] = {"thinking": {"type": "disabled"}}
    # Qwen3 계열: thinking 모드 비활성화 → 도구 호출 우선 (thinking 활성 시 도구 무시됨)
    if "qwen3" in model.lower() and "thinking" not in model.lower():
        extra_params["extra_body"] = {"enable_thinking": False}

    # OAI tools 변환 (한 번만)
    _oai_tools: List[Dict[str, Any]] = []
    if tools:
        if model in _OPENAI_RESPONSES_TOOL_REQUIRED_MODELS:
            yield {
                "type": "error",
                "content": (
                    f"{model} tool calling requires the OpenAI Responses API; "
                    "the current AADS chat path is Chat Completions based."
                ),
            }
            return
        for t in tools:
            if t.get("input_schema"):
                _oai_tools.append({
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t["input_schema"],
                    }
                })

    MAX_TOOL_LOOPS = int(os.getenv("LITELLM_MAX_TOOL_LOOPS", "30"))
    MAX_TOOL_CALLS = int(os.getenv("CHAT_MAX_TOOL_CALLS", "25"))
    _consecutive_fail = 0  # 연속 도구 실패 카운터 (AADS-225-D)
    _tool_calls_made = 0

    for _loop_iter in range(MAX_TOOL_LOOPS + 1):
        # 이번 턴의 tool_calls 누적 (index → {id, name, args_buf})
        _pending: Dict[int, Dict[str, str]] = {}
        _assistant_text = ""
        _finish_reason = ""

        try:
            async with httpx.AsyncClient(timeout=300.0) as client:
                req_body: Dict[str, Any] = {
                    "model": model,
                    "messages": loop_msgs,
                    "max_tokens": max_tokens,
                    "stream": True,
                    **extra_params,
                }
                # OpenAI 직결(api.openai.com)일 때만 제약을 맞춘다. LiteLLM 프록시
                # 경유는 프록시가 번역하므로 건드리지 않는다.
                _openai_direct = "api.openai.com" in (route_base_url or "")
                if model not in _OPENAI_NO_CUSTOM_SAMPLING_MODELS:
                    req_body["temperature"] = _ctx_temperature.get(0.2)
                if _oai_tools:
                    req_body["tools"] = (
                        _oai_tools[:_OPENAI_DIRECT_MAX_TOOLS] if _openai_direct else _oai_tools
                    )
                _effort_decision = _session_effort.current_decision(session_id)
                _effort_res = None
                _requested_effort = reasoning_effort
                if _effort_decision is not None:
                    _effort_res = _session_effort.resolve_for_provider(
                        _effort_decision, path=_session_effort.PATH_OPENAI_CHAT,
                        model=display_model or model, has_tools=bool(req_body.get("tools")),
                    )
                    if _effort_res.value:
                        _requested_effort = _effort_res.value
                try:
                    req_body = _prepare_openai_chat_request(
                        req_body, display_model or model, direct=_openai_direct, requested_effort=_requested_effort,
                    )
                except ValueError as exc:
                    yield {"type": "error", "content": str(exc)}
                    return
                if _effort_decision is not None and _effort_res is not None:
                    # 요청 body 의 reasoning_effort 가 적용 증거다. 세션 강도를 못 싣는 모델이면 sent=None.
                    _effort_event = await _session_effort.record_applied(
                        _effort_decision, path=_session_effort.PATH_OPENAI_CHAT,
                        model=display_model or model, resolution=_effort_res,
                        sent=req_body.get("reasoning_effort") if _effort_res.value else None,
                    )
                    if _effort_event:
                        yield _effort_event

                async with client.stream(
                    "POST",
                    f"{route_base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {route_api_key}"},
                    json=req_body,
                ) as resp:
                    if resp.status_code != 200:
                        body = await resp.aread()
                        logger.warning(f"litellm_http_{resp.status_code}: model={route_display_model} body={body.decode()[:120]}")
                        yield {"type": "error", "content": f"LiteLLM {route_display_model} HTTP {resp.status_code}: {body.decode()[:200]}"}
                        return

                    async for line in resp.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        raw = line[6:]
                        if raw.strip() == "[DONE]":
                            break
                        try:
                            chunk = json.loads(raw)
                        except Exception:
                            continue

                        choice = chunk.get("choices", [{}])[0]
                        delta = choice.get("delta", {})
                        fr = choice.get("finish_reason")
                        if fr:
                            _finish_reason = fr

                        reasoning_text = delta.get("reasoning_content") or delta.get("reasoning") or ""
                        if isinstance(reasoning_text, dict):
                            reasoning_text = reasoning_text.get("content") or reasoning_text.get("text") or ""
                        if reasoning_text:
                            thinking_text += str(reasoning_text)
                            yield {"type": "thinking", "thinking": str(reasoning_text)}

                        # 텍스트 누적 + 스트리밍. reasoning_content는 사고 이벤트로 분리한다.
                        text = delta.get("content") or ""
                        if text:
                            _assistant_text += text
                            full_text += text
                            yield {"type": "delta", "content": text}

                        # tool_calls 누적 (인덱스 기반, 청크 분할 대응)
                        for _tc in delta.get("tool_calls", []):
                            idx = _tc.get("index", 0)
                            if idx not in _pending:
                                _pending[idx] = {"id": "", "name": "", "args_buf": ""}
                            if _tc.get("id"):
                                _pending[idx]["id"] = _tc["id"]
                            _fn = _tc.get("function", {})
                            if _fn.get("name"):
                                _pending[idx]["name"] = _fn["name"]
                            if _fn.get("arguments"):
                                _pending[idx]["args_buf"] += _fn["arguments"]

                        # 토큰 집계
                        usage = chunk.get("usage", {})
                        if usage:
                            input_tokens = usage.get("prompt_tokens", input_tokens)
                            output_tokens = usage.get("completion_tokens", output_tokens)

        except (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError) as e:
            logger.warning(f"litellm_network_error: model={route_display_model} error={e}")
            yield {"type": "error", "content": f"LiteLLM {route_display_model} network error: {str(e)[:200]}"}
            return
        except Exception as e:
            logger.error(f"model_selector litellm error: {e}")
            yield {"type": "error", "content": str(e)}
            return

        # ── Gemini 빈응답 감지: 텍스트도 tool_calls도 없으면 에러 yield (AADS-236) ──
        if not full_text.strip() and not _pending:
            logger.warning(f"litellm_empty_response: model={model} — no text delta received")
            yield {"type": "error", "content": "empty_response"}
            return

        # 도구 호출 없거나 finish_reason이 stop → 루프 종료
        if _finish_reason != "tool_calls" or not _pending:
            break

        # ── Agentic Loop: 도구 실행 후 Gemini 재호출 ──
        if _loop_iter >= MAX_TOOL_LOOPS:
            logger.warning(f"gemini_tool_loop_max_reached: model={model} loops={_loop_iter}")
            break

        # assistant 메시지 (tool_calls 포함) 추가
        _sorted_tcs = sorted(_pending.values(), key=lambda x: x["id"])
        _assistant_msg: Dict[str, Any] = {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {"name": tc["name"], "arguments": tc["args_buf"]},
                }
                for tc in _sorted_tcs
            ],
        }
        if _assistant_text:
            _assistant_msg["content"] = _assistant_text
        loop_msgs.append(_assistant_msg)

        # 병렬 도구 실행
        from app.api.ceo_chat_tools import execute_tool as _exec_tool  # noqa: PLC0415

        async def _run_one(tc: Dict[str, str]) -> Dict[str, Any]:
            try:
                _args = json.loads(tc["args_buf"]) if isinstance(tc["args_buf"], str) else tc["args_buf"]
            except Exception:
                _args = {}
            _args = _bind_tool_session_input(tc["name"], _args, session_id)
            try:
                _res = await _exec_tool(tc["name"], _args, "", session_id or "")
                return {"id": tc["id"], "name": tc["name"], "args": _args, "result": str(_res)[:4000], "ok": True}
            except Exception as _te:
                logger.warning(
                    "gemini_tool_error: session=%s tool=%s error_type=%s error=%s args=%s",
                    (session_id or "")[:8], tc["name"], type(_te).__name__,
                    str(_te)[:200], str(_args)[:100],
                )
                return {"id": tc["id"], "name": tc["name"], "args": _args, "result": f"도구 실행 오류: {str(_te)[:200]}", "ok": False}

        # 도구 실행 전 tool_use 이벤트를 먼저 전송해 프론트가 즉시 표시할 수 있게 한다.
        for tc in _sorted_tcs:
            try:
                _args = json.loads(tc["args_buf"]) if isinstance(tc["args_buf"], str) else tc["args_buf"]
            except Exception:
                _args = {}
            _args = _bind_tool_session_input(tc["name"], _args, session_id)
            yield {"type": "tool_use", "tool_name": tc["name"], "tool_use_id": tc["id"], "tool_input": _args, "provider_executed": True}

        _exec_results = await asyncio.gather(*[_run_one(tc) for tc in _sorted_tcs])
        _tool_calls_made += len(_exec_results)

        # 실행 결과만 yield + tool 메시지 추가
        for _er in _exec_results:
            yield {"type": "tool_result", "tool_name": _er["name"], "content": _er["result"]}
            loop_msgs.append({
                "role": "tool",
                "tool_call_id": _er["id"],
                "content": _er["result"],
            })

        # 연속 실패 감지 (AADS-225-D): 배치 내 전부 실패 → 카운터++, 하나라도 성공 → 리셋
        if all(not _er["ok"] for _er in _exec_results):
            _consecutive_fail += 1
            logger.warning(
                "gemini_tool_all_failed: session=%s iter=%d consecutive=%d tools=%s",
                (session_id or "")[:8], _loop_iter + 1, _consecutive_fail,
                [e["name"] for e in _exec_results],
            )
            if _consecutive_fail >= 3:
                logger.error(
                    "gemini_tool_loop_break: session=%s model=%s consecutive=3",
                    (session_id or "")[:8], model,
                )
                yield {"type": "delta", "content": "\n\n[도구 3회 연속 실패 — 루프를 중단합니다]\n"}
                break
        else:
            _consecutive_fail = 0

        if _tool_calls_made >= MAX_TOOL_CALLS:
            logger.warning(
                "litellm_tool_call_cap_reached: session=%s model=%s calls=%d cap=%d",
                (session_id or "")[:8], model, _tool_calls_made, MAX_TOOL_CALLS,
            )
            loop_msgs.append({
                "role": "user",
                "content": (
                    "[시스템] 채팅 응답의 도구 호출 상한에 도달했습니다. "
                    "추가 도구 호출 없이 지금까지 확인한 사실, 완료/미완료 항목, "
                    "다음 조치를 최종 답변으로 간결하게 정리하세요. "
                    "장기 작업은 Pipeline Runner 또는 백그라운드 작업으로 넘기라고 안내하세요."
                ),
            })
            _oai_tools = []

        logger.info(f"gemini_tool_loop: iter={_loop_iter+1} tools={[e['name'] for e in _exec_results]}")
        # loop_iter 증가 후 재호출

    # 루프 종료 후 빈 응답 체크 — Gemini가 텍스트 없이 [DONE]만 전송한 경우
    if not full_text.strip() and not _pending:
        logger.warning(f"litellm_empty_response: model={model} — no text delta received")
        yield {"type": "error", "content": "empty_response"}
        return

    cost = _estimate_cost(route_cost_model, input_tokens, output_tokens)
    yield {
        "type": "done",
        "model": route_display_model,
        "cost": str(cost),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "thinking_summary": thinking_text[:2000] if thinking_text else None,
    }


async def _stream_claude_sonnet_fallback(
    messages: List[Dict[str, Any]],
    system_prompt: str,
    tools: Optional[List[Dict[str, Any]]],
    session_id: Optional[str],
) -> AsyncGenerator[Dict[str, Any], None]:
    """Gemini/LiteLLM 실패 시 Claude Sonnet으로 폴백 스트리밍 (Tier1: CLI Relay)."""
    await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
    async for event in _stream_cli_relay(
        _mr.role_scalar("default_chat_model"), system_prompt, messages, tools=tools, session_id=session_id
    ):
        yield event


def _slot_label(slot: Optional[str]) -> str:
    """슬롯 번호를 사람이 읽는 계정 라벨로. 실패해도 빈 문자열로 넘어간다."""
    if not slot:
        return ""
    try:
        for rec in (_ap_get_labels() or []):
            if str(rec.get("slot", "")) == str(slot):
                return str(rec.get("label", "") or "")
    except Exception:
        pass
    return ""


def _relay_turn_execution_id() -> str:
    # Only the server-side turn context supplies this value, never model arguments.
    from app.services.chat_service import _current_execution_id
    return str(_current_execution_id.get(None) or "")


def _parse_relay_event(line, dispatch, client):
    if not line.strip():
        return None
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(event, dict) or _consume_patrol_tool_request(event, dispatch, client):
        return None
    return event


def _consume_patrol_tool_request(event, dispatch, client) -> bool:
    """Keep owner requests out of the model output, including when unbound."""
    if event.get("type") != "patrol_tool_request":
        return False
    if dispatch is not None and dispatch.is_alive():
        from app.services import patrol_owner_dispatch

        patrol_owner_dispatch.spawn_relay_tool_reply(
            dispatch, client, _CLAUDE_RELAY_URL, _load_relay_shared_secret(), event,
        )
    return True


def _account_limit_wait(info: Dict[str, Any], now_ts: float) -> Optional[float]:
    """거부된 계정 창(five_hour·seven_day)이 풀릴 때까지의 초. 모델 전용 창은 보지 않는다."""
    resets = [info.get("resetsAt")]
    windows = info.get("unifiedWindows")
    for name in ("five_hour", "seven_day"):
        window = windows.get(name) if isinstance(windows, dict) else None
        if not isinstance(window, dict):
            continue
        try:
            if float(window.get("utilization") or 0) >= 1:
                resets.append(window.get("resetsAt"))
        except (TypeError, ValueError):
            continue
    waits = []
    for value in resets:
        try:
            waits.append(float(value) - now_ts)
        except (TypeError, ValueError):
            continue
    return max((wait for wait in waits if 0 < wait < float("inf")), default=None)


async def _stream_cli_relay_once(
    model: str,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
    oauth_slot: Optional[str] = None,
    force_oauth_refresh: bool = False,
    activation_probe: bool = False,
    fresh_session_model: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """CLI Relay 서버(host.docker.internal:8199)를 통한 스트리밍.

    호스트 최신 CLI를 사용하므로 OAuth 인증 안정성이 높음.
    NDJSON 응답을 파싱하여 AADS SSE 이벤트로 변환.
    """
    try:
        sdk_model = resolve_model(model) if activation_probe else await resolve_executable_claude_model(model)
        if fresh_session_model is not None and sdk_model != fresh_session_model:
            raise ValueError("Claude model changed during stale resume recovery")
    except ValueError as exc:
        yield {"type": "error", "before_send": True, "content": str(exc), "error_type": "unsupported_claude_model"}
        return
    observation = ModelObservation(model, sdk_model)

    # 세션 이어가기 여부 — 이 슬롯/모델에 세션이 있을 때만 True.
    # 슬롯을 무시하면 "이어가기"라고 판단해 최신 메시지만 보내는데, 정작 그
    # 슬롯에는 세션이 없어 모델이 맥락 없이 답하게 된다.
    resume_key = _cli_session_key(session_id, oauth_slot, sdk_model)
    cached_cli_sid = _cli_session_map.get(resume_key)
    _has_resume = bool(cached_cli_sid) and fresh_session_model is None
    formatted = _format_messages_for_llm(messages, has_resume=_has_resume)

    from app.services import patrol_owner_dispatch as _patrol_owner_dispatch

    _patrol_dispatch = _patrol_owner_dispatch.current_dispatch.get()
    req_body: Dict[str, Any] = {
        "model": sdk_model,
        "requested_model": model,
        "model_contract_version": CONTRACT_VERSION,
        "system_prompt": system_prompt,
        "session_id": session_id or "",
        "execution_id": _relay_turn_execution_id(),
        "temperature": _ctx_temperature.get(0.2),
    }
    if _patrol_dispatch is not None:
        req_body["patrol_dispatch_id"] = _patrol_dispatch.dispatch_id
    if oauth_slot:
        req_body["oauth_slot"] = oauth_slot
    if force_oauth_refresh:
        req_body["force_oauth_refresh"] = True
    if fresh_session_model is not None:
        req_body["fresh_session"] = True

    # 세션 추론 강도: CLI 는 실행 중 프로세스를 바꿀 수 없다. 이번 요청이 띄우는 새 프로세스의
    # --effort 인자로만 전달하고, 릴레이가 effort_ack 로 확인해 줄 때만 적용으로 기록한다.
    _effort_decision = _session_effort.current_decision(session_id)
    _effort_res = None
    _effort_ack_pending = False
    if _effort_decision is not None:
        _effort_res = _session_effort.resolve_for_provider(
            _effort_decision, path=_session_effort.PATH_CLAUDE_CLI, model=sdk_model,
        )
        if _effort_res.value:
            req_body["effort"] = _effort_res.value
            _effort_ack_pending = True
        else:
            _effort_event = await _session_effort.record_applied(
                _effort_decision, path=_session_effort.PATH_CLAUDE_CLI, model=sdk_model,
                resolution=_effort_res, sent=None,
            )
            if _effort_event:
                yield _effort_event

    if isinstance(formatted, list):
        # 이미지 포함: content block 배열로 전달 → relay가 --input-format stream-json 사용
        req_body["content_blocks"] = formatted
        req_body["messages_text"] = ""  # 하위 호환
    else:
        req_body["messages_text"] = formatted

    yield {"type": "model_info", "model": sdk_model}

    # CLI가 에러를 텍스트로 반환하는 패턴 감지 (529, 401 등)
    _CLI_ERROR_PATTERNS = [
        "api error:", "overloaded", "529", "503",
        "authentication_failed", "401", "unauthorized",
        "rate_limit", "429", "rate limit",
        "credit", "402",
    ]

    full_text = ""
    _tool_id_to_name: Dict[str, str] = {}
    _captured_cli_sid = cached_cli_sid if _has_resume else None

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=10.0)) as client:
            # Health check first (빠른 실패)
            try:
                hc = await client.get(
                    f"{_CLAUDE_RELAY_URL}/health",
                    headers={"X-Claude-Relay-Secret": _load_relay_shared_secret()}, timeout=5.0,
                )
                if hc.status_code != 200:
                    yield {"type": "error", "before_send": True, "content": f"CLI Relay not healthy: {hc.status_code}"}
                    return
                health = hc.json()
                if (health.get("claude_model_contract") or {}).get("version") != CONTRACT_VERSION:
                    yield {"type": "error", "before_send": True, "content": "CLI Relay model_contract_version_mismatch"}
                    return
                if fresh_session_model is not None and health.get("fresh_session_supported") is not True:
                    yield {"type": "error", "before_send": True, "content": "CLI Relay fresh_session_unsupported"}
                    return
                # An old validation receipt is not an auth failure. Only skip
                # a slot with affirmative evidence that authentication is unavailable.
                slot_health = (health.get("slot_auth") or {}).get(str(oauth_slot or ""), {})
                if slot_health.get("auth_available") is False:
                    yield {
                        "type": "error",
                        "content": f"CLI Relay oauth_slot_unavailable: slot={oauth_slot}",
                        "error_type": "oauth_slot_unavailable", "before_send": True,
                    }
                    return
            except Exception as hc_err:
                yield {"type": "error", "before_send": True, "content": f"CLI Relay unreachable: {hc_err}"}
                return

            # oauth_usage_log.duration_ms — 릴레이 요청부터 result 까지의 호출 전체
            # 경과다. 이 경로는 duration 을 넘기지 않아 cli_relay 행이 전부 0 이었고
            # (2026-09-29 1,010행), opus 계열 지연 P50/P95 를 낼 수 없었다.
            _usage_t0 = _time_mod.monotonic()
            _last_rate_limit_info: Dict[str, Any] = {}
            async with client.stream(
                "POST",
                f"{_CLAUDE_RELAY_URL}/stream",
                json=req_body,
                headers={"X-Claude-Relay-Secret": _load_relay_shared_secret()},
                timeout=httpx.Timeout(600.0, connect=10.0),
            ) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    detail = _redact_secret_text(body.decode(errors="replace"))[:200]
                    yield {"type": "error", "content": f"CLI Relay {resp.status_code}: {detail}"}
                    return

                _cli_interrupt_notified = False
                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    if _consume_patrol_tool_request(event, _patrol_dispatch, client):
                        continue

                    if _effort_ack_pending and event.get("type") != "heartbeat":
                        _effort_ack_pending = False
                        if event.get("type") == "effort_ack" and event.get("effort") == req_body.get("effort"):
                            _effort_event = await _session_effort.record_applied(
                                _effort_decision, path=_session_effort.PATH_CLAUDE_CLI, model=sdk_model,
                                resolution=_effort_res, sent=str(event.get("effort")),
                            )
                        else:
                            _effort_event = await _session_effort.record_applied(
                                _effort_decision, path=_session_effort.PATH_CLAUDE_CLI, model=sdk_model,
                                resolution=_session_effort.Resolution(
                                    None, _session_effort.APPLY_UNSUPPORTED,
                                    "릴레이가 effort 인자 적용을 확인하지 않음(구버전 릴레이)",
                                ),
                                sent=None,
                            )
                        if _effort_event:
                            yield _effort_event
                    if event.get("type") == "effort_ack":
                        continue

                    # Observe provider receipts locally as well as at the relay.
                    event["aads_model_contract"] = observation.observe(event)

                    raw_type = event.get("type")
                    if raw_type == "error" or (raw_type == "result" and event.get("is_error")):
                        error_text = event.get("result") or event.get("content") or event.get("error")
                        if event.get("error_type") == "stale_resume" or _is_stale_resume_error(error_text):
                            failed_slot = event.get("oauth_slot") or oauth_slot
                            failed_key = _cli_session_key(session_id, failed_slot, sdk_model)
                            if (
                                failed_key == resume_key and _has_resume
                                and _cli_session_map.get(resume_key) == cached_cli_sid
                            ):
                                _cli_session_map.pop(resume_key)
                            yield {
                                "type": "error",
                                "content": _redact_secret_text(error_text or "No conversation found with session ID"),
                                "error_type": "stale_resume",
                                "oauth_slot": failed_slot,
                            }
                            return

                    if event.get("type") == "error":
                        yield {
                            "type": "error", "terminal": bool(event.get("terminal")),
                            "content": _redact_secret_text(
                                event.get("content") or event.get("error") or "CLI relay error"
                            ),
                        }
                        return

                    # rate_limit_event: 이 호출에 쓰인 계정의 쿼터 실측값이다.
                    # 외부 API 재조회 없이 슬롯별 사용량을 여기서 적재한다.
                    if event.get("type") == "rate_limit_event":
                        if isinstance(event.get("rate_limit_info"), dict):
                            _last_rate_limit_info = event["rate_limit_info"]
                        try:
                            from app.services.oauth_usage_tracker import record_slot_rate_limit
                            await record_slot_rate_limit(
                                str(oauth_slot or ""),
                                _slot_label(oauth_slot),
                                event.get("rate_limit_info") or {},
                            )
                        except Exception as _rl_err:
                            logger.debug("rate_limit_event capture failed: %s", str(_rl_err)[:120])

                    # result 이벤트: 이 호출이 실제로 태운 토큰이다.
                    #
                    # 릴레이 경로에는 사용량 적재가 아예 없어서 oauth_usage_log 가
                    # 2026-09-11 20:27 이후 비어 있었다. 채팅 트래픽이 SDK 경로에서
                    # CLI 릴레이로 옮겨갔는데 기록 코드는 SDK 경로에만 있었기 때문이다.
                    # 그 결과 "어느 세션의 어떤 작업이 토큰을 태웠나"를 계정 단위로
                    # 답할 수 없었다. 캐시 토큰까지 남긴다 — 도구를 반복 호출하는 턴은
                    # 입력이 출력의 20배를 넘고 그 대부분이 캐시 읽기다.
                    if event.get("type") == "result" and not event.get("is_error"):
                        try:
                            _u = event.get("usage") or {}
                            _in = int(_u.get("input_tokens") or 0)
                            _out = int(_u.get("output_tokens") or 0)
                            _cc = int(_u.get("cache_creation_input_tokens") or 0)
                            _cr = int(_u.get("cache_read_input_tokens") or 0)
                            # total_cost_usd 는 CLI 가 스스로 보고한 값이다. 없으면 0 이 아니라
                            # 미측정이다 — 출처를 붙여 적는다 (AADS-LLM-M9-COST-BASIS).
                            _cost_raw = event.get("total_cost_usd")
                            _cost = None if _cost_raw is None else float(_cost_raw)
                            # 턴 계측에도 같은 값을 넘긴다. SDK 경로에만 훅을
                            # 걸어 뒀더니 이 릴레이 경로로 온 턴은 캐시 토큰이
                            # 0 으로 남았다(2026-09-17 배포 직후 첫 표본에서
                            # 확인). 채팅은 대부분 이 경로로 온다.
                            try:
                                from app.services.turn_timing import add_cache_tokens as _add_cache
                                _add_cache(_cr, _cc)
                            except Exception:  # noqa: BLE001
                                pass
                            _used_model = event["aads_model_contract"]["actual_model"]
                            # usage/total_cost_usd cover the whole invocation,
                            # including subagents; never replace with the first model.
                            _tenant = ""
                            try:
                                from app.services.tool_executor import resolve_bound_tenant_id
                                _tenant = await resolve_bound_tenant_id(
                                    explicit_session_id=session_id or ""
                                )
                            except Exception:
                                _tenant = ""
                            _log_oauth_usage(
                                token="",
                                model=_used_model,
                                input_tokens=_in,
                                output_tokens=_out,
                                cache_creation_tokens=_cc,
                                cache_read_tokens=_cr,
                                cost_usd=_cost,
                                cost_source="relay_reported",
                                call_source="cli_relay",
                                session_id=session_id or "",
                                account_slot=str(oauth_slot or ""),
                                tenant_id=_tenant or None,
                                duration_ms=int((_time_mod.monotonic() - _usage_t0) * 1000),
                                rate_limit_info=_last_rate_limit_info or None,
                            )
                        except Exception as _usage_err:
                            logger.debug(
                                "cli_relay_usage_log_failed: %s", str(_usage_err)[:120]
                            )

                    # result 이벤트에서 is_error 체크 (CLI가 529 등으로 실패 시)
                    if event.get("type") == "result" and event.get("is_error"):
                        error_text = _redact_secret_text(event.get("result", "CLI error"))
                        logger.warning("cli_relay_result_error: %s", error_text[:100])
                        if _classify_claude_auth_error(error_text) == "subscription_inactive":
                            # 차단 문장을 그대로 올리지 않는다. 슬롯 폴백이 이 표식으로
                            # 다음 계정에 넘기고, 모두 실패했을 때만 짧은 안내가 나간다.
                            error_text = (
                                "subscription_inactive: Claude 구독이 비활성인 계정이라 "
                                "건너뜁니다 (slot=%s)" % (oauth_slot or "auto")
                            )
                        _err_evt: Dict[str, Any] = {"type": "error", "content": error_text}
                        # 가산 필드 retry_after(초): resetsAt 이 미래이거나 문장에 retry-after 가 있을 때만.
                        _wait: Optional[float] = None
                        _now_ts = _time_mod.time()
                        _rl = _last_rate_limit_info if isinstance(_last_rate_limit_info, dict) else {}
                        if _rl.get("status") == "rejected" and isinstance(_rl.get("rateLimitType"), str) and _rl["rateLimitType"]:
                            _err_evt["rate_limit_type"] = _rl["rateLimitType"]
                            # 계정 전체 제한 시간은 계정 창에서만 구한다(모델 전용 창 제외).
                            if _rl["rateLimitType"] in ("five_hour", "seven_day"):
                                _acct_wait = _account_limit_wait(_rl, _now_ts)
                                if _acct_wait is not None:
                                    _err_evt["account_retry_after"] = round(_acct_wait, 1)
                        # 창 resetsAt 은 항상 미래라서, 소진(utilization>=1)된 창만 쓴다.
                        _cands = [_rl.get("resetsAt")]
                        _wins = _rl.get("unifiedWindows")
                        for _w in (_wins.values() if isinstance(_wins, dict) else []):
                            if not isinstance(_w, dict):
                                continue
                            try:
                                _exhausted = float(_w.get("utilization") or 0) >= 1
                            except (TypeError, ValueError):
                                continue  # 이 창만 건너뜀 — 다른 값의 파싱에 영향 없음
                            if _exhausted:
                                _cands.append(_w.get("resetsAt"))
                        for _r in _cands:
                            try:
                                if _r in (None, ""):
                                    continue
                                _d = float(_r) - _now_ts
                            except (TypeError, ValueError):
                                continue
                            # 동시에 소진된 창은 가장 늦게 풀리는 쪽이 계속 차단하므로 최댓값.
                            if _d > 0 and (_wait is None or _d > _wait):
                                _wait = _d
                        # 오류 문장의 retry-after 는 위 한도 정보와 독립적으로 해석한다.
                        _m = _re_mod.search(
                            r"retry[- ]after:?\s*(\d+(?:\.\d+)?)", str(event.get("result", "")), _re_mod.I
                        )
                        if _m:
                            from app.services.model_registry import _parse_retry_after
                            _txt = _parse_retry_after(_m.group(1))
                            if _txt is not None:
                                _wait = _txt if _wait is None else max(_wait, _txt)
                        if _wait is not None:
                            _err_evt["retry_after"] = round(_wait, 1)
                        yield _err_evt
                        return

                    # _map_cli_event 재사용하여 NDJSON → AADS 이벤트 변환
                    # 추가지시(인터럽트) 감지. CLI 는 stdin 이 닫혀 있어 실행 중 주입이
                    # 불가하므로, 받았다는 사실만 즉시 알리고 실제 반영은 다음 요청에서
                    # "[CEO 추가 지시]" 문맥과 함께 전달한다. 그동안 이 경로에는 인터럽트
                    # 소비 자체가 없어 큐에 쌓인 지시가 방치되었다 — 구현은 LiteLLM
                    # 경로에만 있었고 그 경로는 비활성 상태다.
                    if session_id and not _cli_interrupt_notified:
                        try:
                            from app.core.interrupt_queue import has_interrupt
                            if has_interrupt(session_id):
                                _cli_interrupt_notified = True
                                logger.info("cli_relay_interrupt_pending session=%s", session_id[:8])
                                yield {
                                    "type": "interrupt_applied",
                                    "content": _interrupt_lifecycle.INTERRUPT_RELAY_WAIT_NOTICE,
                                    "relay_wait": True,
                                }
                        except Exception as _iq_err:
                            logger.debug("interrupt peek failed: %s", str(_iq_err)[:100])

                    mapped = _map_cli_event(event, session_id=session_id, tool_names=_tool_id_to_name)
                    if mapped is None:
                        # init 이벤트에서 session_id 캡처
                        evt_type = event.get("type", "")
                        if evt_type == "system" and event.get("subtype") == "init":
                            sid = event.get("session_id")
                            if sid:
                                _captured_cli_sid = sid
                        continue

                    for aads_evt in mapped:
                        evt_type = aads_evt.get("type", "")

                        # tool_use에서 tool_id→name 매핑 저장
                        if evt_type == "tool_use":
                            tid = aads_evt.get("tool_use_id", "")
                            tname = aads_evt.get("tool_name", "")
                            if tid and tname:
                                _tool_id_to_name[tid] = tname

                        # tool_result에 tool_name 복원
                        if evt_type == "tool_result" and not aads_evt.get("tool_name"):
                            tid = aads_evt.get("tool_use_id", "")
                            aads_evt["tool_name"] = _tool_id_to_name.get(tid, "")
                        if evt_type == "tool_result" and aads_evt.get("is_error"):
                            logger.warning(
                                "cli_relay_tool_error: session=%s tool=%s error_type=%s content=%s",
                                (session_id or "default")[:8],
                                aads_evt.get("tool_name", ""),
                                aads_evt.get("error_type", "tool_error"),
                                str(aads_evt.get("raw_error") or aads_evt.get("content", ""))[:240],
                            )

                        # delta 텍스트 누적 (에러 패턴 검사는 result.is_error로 대체)
                        if evt_type == "delta":
                            delta_text = aads_evt.get("content", "")
                            full_text += delta_text

                        # done 이벤트에서 session_id 캡처 + 표시 모델 정규화
                        if evt_type == "done":
                            result_sid = event.get("session_id")
                            if result_sid:
                                _captured_cli_sid = result_sid
                            aads_evt["actual_model"] = aads_evt.get("actual_model") or "unverified"
                            aads_evt["model"] = sdk_model
                            if resume_key and _captured_cli_sid:
                                _cli_session_map[resume_key] = _captured_cli_sid
                                logger.info("cli_relay_session_map: aads=%s -> cli=%s", session_id[:8], _captured_cli_sid[:8])

                        yield aads_evt

    except httpx.ConnectError as e:
        yield {"type": "error", "content": f"CLI Relay connect failed: {_redact_secret_text(e)}"}
        return
    except httpx.ReadTimeout:
        yield {"type": "error", "content": "CLI Relay timeout (600s)"}
        return
    except asyncio.CancelledError:
        # [2026-05-20] 상류 SSE 단절(httpcore 내부) vs 외부 task cancel 구분:
        # cancelling() > 0이면 부모가 명시적으로 cancel한 것 → 그대로 전파.
        # cancelling() == 0이면 내부 네트워크 중단 → retryable error로 변환하여
        # 상위 _stream_cli_relay 재시도 루프가 동일 모델로 이어서 응답하게 한다.
        _curr_task = asyncio.current_task()
        if _curr_task is not None and _curr_task.cancelling() > 0:
            raise
        logger.warning(
            "cli_relay_stream_cancelled (upstream disconnect): model=%s session=%s",
            model,
            (session_id or "default")[:8],
        )
        yield {"type": "error", "content": "CLI Relay stream connection aborted (upstream disconnect)"}
        return
    except Exception as e:
        safe_error = _redact_secret_text(e)
        logger.error("cli_relay_error: %s", safe_error)
        yield {"type": "error", "content": safe_error}
        return

    # 세션 매핑 저장
    if resume_key and _captured_cli_sid and _cli_session_map.get(resume_key) != _captured_cli_sid:
        _cli_session_map[resume_key] = _captured_cli_sid
        logger.info(f"cli_relay_session_map: aads={session_id[:8]} -> cli={_captured_cli_sid[:8]}")


_RELAY_RETRY_DELAYS = tuple(_RELAY_RETRY_INTERVAL_SECONDS for _ in range(_RELAY_RETRY_MAX_RETRIES))
_RELAY_RETRYABLE_ERROR_MARKERS = (
    "429",
    "rate limit",
    "rate_limit",
    "ratelimit",
    "timeout",
    "temporarily unavailable",
    "temporary failure",
    "temporarily overloaded",
    "try again later",
    "retry later",
    "relay unreachable",
    "not healthy: 5",
    "relay 500",
    "relay 502",
    "relay 503",
    "relay 504",
    "connect failed",
    "connection reset",
    "connection aborted",
    "connection closed",
    "broken pipe",
    "econnreset",
    "network is unreachable",
)
_RELAY_NON_RETRYABLE_ERROR_MARKERS = (
    "401",
    "403",
    "404",
    "cli relay unreachable",  # 헬스체크 연결 실패 → 즉시 포기, 재시도 불필요
    "preflight_failed",
    "missing_binary",
    # Capacity exhaustion is already a bounded relay wait. Retrying Codex
    # here can outlive chat_service's first-response timeout, so return the
    # error immediately and let call_stream use a cross-provider fallback.
    "codex_relay_busy",
    "relay_semaphore_timeout",
    "oauth_slot_unavailable",
    "oauth_slot_busy",
    "you've hit your limit",
    "you have hit your limit",
    "resets ",
    "current quota",
    "billing details",
    "insufficient quota",
    "unauthorized",
    "forbidden",
    "invalid api key",
    "authentication",
    "permission denied",
    "codex_auth_failed",
)
_CODEX_RETRY_DELAYS = _RELAY_RETRY_DELAYS
_CLI_RETRY_DELAYS = _RELAY_RETRY_DELAYS
_CODEX_RETRYABLE_ERROR_MARKERS = _RELAY_RETRYABLE_ERROR_MARKERS
_CODEX_NON_RETRYABLE_ERROR_MARKERS = _RELAY_NON_RETRYABLE_ERROR_MARKERS


def _is_oauth_slot_busy_error(error_content: str) -> bool:
    """같은 슬롯의 자격증명 갱신이 진행 중이라 이번 호출이 잠깐 비켜선 경우.

    인증 실패도 한도 소진도 아니다. 계정은 멀쩡하고 갱신이 끝나면 곧 쓸 수 있다.
    그래서 슬롯을 격리하지 않고 쿨다운·비활성화도 걸지 않는다.
    """
    return "oauth_slot_busy" in str(error_content or "").lower()


def _is_cli_auth_error(error_content: str) -> bool:
    if _is_oauth_slot_busy_error(error_content):
        return False
    return (
        "oauth_slot_unavailable" in str(error_content)
        or _classify_claude_auth_error(error_content) != "error"
    )


def _suppresses_sdk_fallback(error_content: str) -> bool:
    """이 오류 뒤에는 컨테이너 고정 토큰(SDK) 경로로 우회하지 않는다.

    인증 오류는 원래 우회하지 않았고, 갱신 대기(busy)도 같은 계정 문제라 같은 취급이다.
    """
    return _is_cli_auth_error(error_content) or _is_oauth_slot_busy_error(error_content)


def _oauth_slot_busy_retry_delays() -> tuple:
    raw = os.environ.get("AADS_OAUTH_SLOT_BUSY_RETRY_DELAYS", "3,6")
    delays = []
    for part in str(raw).split(","):
        try:
            value = float(part.strip())
        except ValueError:
            continue
        if value >= 0:
            delays.append(min(value, 30.0))
    return tuple(delays[:4])


_OAUTH_SLOT_BUSY_NOTICE = (
    "⏳ 계정 인증 갱신이 진행 중이라 잠시 기다립니다 "
    "(한도 소진·인증 만료가 아닌 일시 대기입니다)."
)
_OAUTH_SLOT_BUSY_ONLY_NOTICE = (
    "\n\n⚠️ _Claude 계정 인증 갱신 대기로 응답이 지연되고 있습니다 — "
    "사용 가능한 계정의 갱신이 끝난 뒤 잠시 후 다시 시도해주세요._\n\n"
)


# ── 스트림 스톨 감시 (2026-10-02, 세션 9102c970) ───────────────────────────
# 폴백 SDK 경로가 model_info 만 내고 35분간 아무 출력 없이 멈춘 채 방치됐다.
# heartbeat·model_info 는 살아 있다는 증거이지 응답이 아니므로 시계를 되돌리지 않는다.
# 기본값은 기존 관례를 따른다: 첫 출력은 첫응답 워치독(AADS_STREAM_FIRST_RESPONSE_TIMEOUT_SEC
# 180s + 큰 컨텍스트 가산 최대 210s)보다 길게 420s, 이후 무출력은 heartbeat_idle_ceiling 과 같은 600s.
# 0 이하로 두면 그 구간의 감시를 끈다.
_STREAM_STALL_FIRST_OUTPUT_SEC = float(os.getenv("AADS_STREAM_STALL_FIRST_OUTPUT_SEC", "420"))
_STREAM_STALL_IDLE_SEC = float(os.getenv("AADS_STREAM_STALL_IDLE_SEC", "600"))
_STALL_PROGRESS_EVENT_TYPES = frozenset(
    {"delta", "thinking", "tool_use", "tool_result", "done", "error", "interrupt_applied"}
)


class StreamStallError(Exception):
    """스트림이 출력 없이 멈춰 시도를 취소했다."""

    def __init__(self, label: str, phase: str, waited: float):
        self.label = label
        self.phase = phase
        self.waited = waited
        super().__init__(
            "stream_stall_timeout: %s — %s 단계에서 %d초 동안 출력 없음" % (label, phase, int(waited))
        )


def stream_stall_limits(grace: float = 0.0) -> Tuple[float, float]:
    """(첫 출력, 이후 무출력) 제한 초. 0 은 감시 끔. grace 는 바깥 감시가 안쪽보다 늦게 걸리게 하는 여유."""
    first = _STREAM_STALL_FIRST_OUTPUT_SEC
    idle = _STREAM_STALL_IDLE_SEC
    return (first + grace if first > 0 else 0.0, idle + grace if idle > 0 else 0.0)


async def iter_with_stall_timeout(
    stream: AsyncGenerator[Dict[str, Any], None],
    *,
    label: str,
    first_output_sec: Optional[float] = None,
    idle_sec: Optional[float] = None,
    as_error_event: bool = False,
) -> AsyncGenerator[Dict[str, Any], None]:
    """이벤트를 그대로 흘리되, 실제 출력이 제한 시간 동안 없으면 시도를 취소한다.

    멈추면 as_error_event 일 때 error 이벤트 하나로 끝내고(호출자의 다음 폴백 단계로 이어짐),
    아니면 StreamStallError 를 올린다.
    """
    if first_output_sec is None or idle_sec is None:
        _first, _idle = stream_stall_limits()
        first_output_sec = _first if first_output_sec is None else first_output_sec
        idle_sec = _idle if idle_sec is None else idle_sec
    loop = asyncio.get_running_loop()
    iterator = stream.__aiter__()
    last_progress = loop.time()
    seen_output = False
    pending: Optional["asyncio.Future[Dict[str, Any]]"] = None
    stall: Optional[StreamStallError] = None
    try:
        while True:
            limit = idle_sec if seen_output else first_output_sec
            remaining: Optional[float] = None
            if limit and limit > 0:
                remaining = limit - (loop.time() - last_progress)
                if remaining <= 0:
                    stall = StreamStallError(label, "첫 출력 대기" if not seen_output else "출력 이후 대기", limit)
                    break
            pending = asyncio.ensure_future(iterator.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=remaining)
            if not done:
                stall = StreamStallError(label, "첫 출력 대기" if not seen_output else "출력 이후 대기", limit or 0)
                break
            try:
                event = pending.result()
            except StopAsyncIteration:
                pending = None
                return
            pending = None
            if isinstance(event, dict) and (
                event.get("type") in _STALL_PROGRESS_EVENT_TYPES
                or (seen_output and event.get("type") == "heartbeat" and event.get("relay_progress"))
            ):
                seen_output = True
                last_progress = loop.time()
            yield event
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        aclose = getattr(iterator, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:
                pass
    if stall is not None:
        logger.error("stream_stall_timeout: label=%s phase=%s waited=%ds", label, stall.phase, int(stall.waited))
        if as_error_event:
            yield {"type": "error", "content": str(stall)}
            return
        raise stall


def _codex_auth_failure_message(kind: str, accounts: Optional[List[str]] = None) -> str:
    """Codex 인증 실패 문구. 분류명과 계정 이름만 담고 인증값·오류 원문은 담지 않는다."""
    text = "codex_auth_failed: Codex 인증 실패(재로그인 필요)"
    if kind and kind != "error":
        text += " [%s]" % kind
    if accounts:
        text += " — 대상 계정: %s" % ", ".join(accounts[:5])
    return text


async def _codex_revoked_account_names() -> List[str]:
    """스냅샷 수집기가 인증 불능으로 표시한 활성 codex 계정 이름. 조회 실패는 빈 목록."""
    try:
        try:
            from app.db import get_pool  # type: ignore
        except ImportError:
            from app.core.db_pool import get_pool
        rows = await asyncio.wait_for(
            get_pool().fetch(
                """
                SELECT k.key_name
                FROM llm_api_keys k
                JOIN codex_usage_snapshots s ON s.key_name = k.key_name
                WHERE k.provider = 'codex' AND k.is_active
                  AND (s.auth_usable IS FALSE OR s.auth_revoked_reason IS NOT NULL)
                ORDER BY k.priority, k.id
                """
            ),
            timeout=3.0,
        )
        return [str(r["key_name"]) for r in rows]
    except Exception as exc:
        logger.debug("codex_revoked_lookup_failed: %s", type(exc).__name__)
        return []


def _is_stale_resume_error(error_content: str) -> bool:
    """CLI 가 --resume 대상 세션을 못 찾은 경우인지.

    "No conversation found with session ID: ..." 는 계정 문제가 아니라 릴레이가
    들고 있던 CLI 세션 매핑이 낡아서 생긴다. 컨테이너 교체나 CLI 세션 만료로
    매핑만 남고 실제 대화가 사라지면 나온다. 이때 계정을 갈아타면 소진된 슬롯까지
    내려가 엉뚱한 한도 메시지가 사용자에게 나간다(2026-09-13 09:54 실측).
    같은 슬롯에서 --resume 없이 다시 붙는 것이 옳은 대응이다.
    """
    lowered = str(error_content or "").lower()
    return "no conversation found" in lowered and "session id" in lowered


_REQUEST_REJECTED_BODY_MARKERS = (
    "invalid json",
    "json object required",
    "request entity too large",
    "payload too large",
    "maximum request body size",
)
_REQUEST_REJECTED_USER_MESSAGE = (
    "요청이 너무 커서(첨부 이미지 등) 모델 서버가 받지 못했습니다 — "
    "이미지 수/크기를 줄여 다시 보내 주세요"
)


def _is_request_rejected_error(error_content: str) -> bool:
    """릴레이가 요청 자체를 400/413 으로 거절했는가 — 결정적 오류.

    본문이 깨졌거나 너무 크면 슬롯·모델·경로를 바꿔도 같은 요청이라 결과가 같다.
    2026-10-03 03:48Z `CLI Relay 400: invalid JSON` 뒤에 SDK 폴백이 같은 거대 본문을
    들고 202초간 무응답이었다. 그래서 재전송하지 않고 사용자에게 바로 알린다.
    """
    lowered = str(error_content or "").lower()
    status = _re_mod.search(r"cli relay (400|413)\b", lowered)
    if not status:
        return False
    if status.group(1) == "413":
        return True
    return any(marker in lowered for marker in _REQUEST_REJECTED_BODY_MARKERS)


def _request_rejected_event(error_content: str) -> Dict[str, Any]:
    code = str(error_content or "").strip()[:200]
    return {
        "type": "error",
        "content": f"{_REQUEST_REJECTED_USER_MESSAGE} [relay_request_rejected: {code}]",
        "error_type": "relay_request_rejected",
        "terminal": True,
    }


# SDK 폴백 첫 출력 상한. 일반 스톨 상한(420s)은 첫응답 워치독(180s)보다 길어
# 폴백이 멈추면 사용자 쪽 타임아웃이 먼저 터진다. 일반 상한보다 길어지지는 않는다.
# 0 이하면 이 전용 상한을 끄고 일반 상한을 따른다(None).
def _sdk_first_event_timeout_sec() -> Optional[float]:
    try:
        value = float(os.getenv("AADS_SDK_FALLBACK_FIRST_EVENT_SEC", "60"))
    except ValueError:
        value = 60.0
    if value <= 0:
        return None
    general_first = stream_stall_limits()[0]
    return min(value, general_first) if general_first > 0 else value


async def _iter_agent_sdk_fallback(
    model: str,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    session_id: Optional[str],
) -> AsyncGenerator[Dict[str, Any], None]:
    # SDK 는 계정을 지정받지 않고 컨테이너 env 토큰(슬롯 1)을 쓴다. 슬롯 1 이 꺼져
    # 있으면 슬롯 2 가 선택된 상태에서도 꺼진 계정으로 나가므로 error 로 건너뛴다.
    # 빈 스트림을 돌려주면 호출부가 성공으로 오인해 return 한다.
    if await _ap_env_token_disabled():
        logger.warning("sdk_fallback_skipped: slot1(container env token) disabled model=%s", model)
        yield {
            "type": "error",
            "content": "sdk_fallback_skipped: container env account (slot 1) is manually disabled",
        }
        return
    async for event in iter_with_stall_timeout(
        _stream_agent_sdk(model, system_prompt, messages, session_id=session_id),
        label=f"agent_sdk:{model}",
        first_output_sec=_sdk_first_event_timeout_sec(),
        as_error_event=True,
    ):
        yield event


_NO_SLOT_ALERT_AT: Dict[str, float] = {}


async def _alert_no_slots_left(
    slots, slot_records, quota_blocked, session_id, busy_slots=None, busy_only=False
) -> None:
    """쓸 계정이 하나도 남지 않았다는 사실을 알린다.

    폴백이 0개가 되는 상황은 드물지만, 드물기 때문에 아무도 대비하지 않는다.
    그러면 사용자는 "응답을 못 한다" 만 보고 이유를 알 수 없다.
    """
    now = _time_mod.time()
    # 갱신 대기 경보가 진짜 "계정 없음" 경보의 중복 억제 시간을 잡아먹지 않게 키를 나눈다.
    alert_key = "busy" if busy_only else "last"
    if now - _NO_SLOT_ALERT_AT.get(alert_key, 0.0) < 900:
        return
    _NO_SLOT_ALERT_AT[alert_key] = now

    detail = []
    for slot in slots or []:
        label = (slot_records.get(slot) or {}).get("label") or ("slot%s" % slot)
        if slot in (busy_slots or ()):
            detail.append("%s 인증 갱신 대기(일시 혼잡)" % label)
        elif slot in (quota_blocked or {}):
            detail.append("%s 주간 한도 소진" % label)
        elif not _is_slot_available(slot):
            detail.append("%s 쿨다운" % label)
        else:
            detail.append("%s 실패" % label)
    try:
        from app.services import ohvis_alert

        if busy_only:
            await ohvis_alert.notify(
                "Claude 계정 인증 갱신 대기로 응답이 지연됩니다",
                "사용 가능한 슬롯의 인증 갱신 대기로 이번 요청을 종료했습니다 — %s. "
                "세션=%s. 갱신 대기 슬롯은 격리하지 않았습니다."
                % (", ".join(detail) or "후보 없음", str(session_id or "-")[:8]),
                severity=ohvis_alert.WARNING,
                category="oauth_slot", project="AADS", dedupe_minutes=30,
            )
            return
        await ohvis_alert.notify(
            "쓸 수 있는 Claude 계정이 없습니다",
            "모든 슬롯을 시도했지만 응답하지 못했습니다 — %s. 세션=%s. "
            "슬롯 3(최후 수단)을 켜거나 한도 복구를 기다려야 합니다."
            % (", ".join(detail) or "후보 없음", str(session_id or "-")[:8]),
            severity=ohvis_alert.CRITICAL,
            category="oauth_slot", project="AADS", dedupe_minutes=30,
        )
    except Exception as exc:
        logger.warning("no_slot_alert_failed: %s", str(exc)[:120])


def _is_bare_cli_exit(error_content: str) -> bool:
    """출력 한 줄 없이 사라진 CLI 인가 — 종료코드를 믿을 수 없는 경우.

    자식 프로세스를 다른 곳에서 먼저 거둬 가면 asyncio 는 실제 종료 상태
    대신 **255 를 지어낸다.** 2026-09-15 하루에 62번 났고 전부 슬롯 2였다.
    그때마다 그 슬롯에 쿨다운을 걸었는데, 쓸 수 있는 계정이 하나뿐인 날에는
    그 쿨다운 한 번이 대화 하나를 죽인다(15:11 실제 발생).

    릴레이가 `cli_no_output:` 으로 표시해 준다. 이 경우에는 계정을 탓하지
    않고 같은 슬롯에서 한 번 더 붙어 본다.
    """
    return "cli_no_output" in str(error_content or "").lower()


def _is_relay_retryable_error(error_content: str) -> bool:
    lowered = str(error_content or "").lower()
    if not lowered:
        return False
    if any(marker in lowered for marker in _RELAY_NON_RETRYABLE_ERROR_MARKERS):
        return False
    return any(marker in lowered for marker in _RELAY_RETRYABLE_ERROR_MARKERS)


def _is_codex_retryable_error(error_content: str) -> bool:
    if _classify_codex_permanent_model_error({"content": error_content}):
        return False
    return _is_relay_retryable_error(error_content)


def _classify_codex_permanent_model_error(event: Dict[str, Any]) -> Optional[str]:
    nested = event.get("error")
    code = str(event.get("error_code") or event.get("code") or
               (nested.get("code") if isinstance(nested, dict) else "") or "").strip().lower()
    if code in {"model_not_found", "unsupported_model"}:
        return code
    content = str(event.get("content") or "").lower()
    if "model_not_found" in content or "model not found" in content:
        return "model_not_found"
    if any(marker in content for marker in ("unsupported model", "not supported with a chatgpt account", "is not supported when using codex")):
        return "unsupported_model"
    return None


def _is_cli_retryable_error(error_content: str) -> bool:
    return _is_relay_retryable_error(error_content)


def _is_tool_result_only_user_turn(messages: List[Dict[str, Any]]) -> bool:
    """마지막 메시지가 tool_result 블록만 담은 user 메시지인가.

    relay 는 도구를 자기 쪽에서 실행하므로, 이런 메시지는 사용자의 새 입력이 아니라
    바깥 루프가 되먹인 결과다. 이것을 "[CEO] [도구결과] ..." 로 평탄화해 보내면 relay 가
    새 턴을 시작해 같은 도구를 다시 호출한다.
    """
    if not messages:
        return False
    last = messages[-1]
    if not isinstance(last, dict) or last.get("role") != "user":
        return False
    content = last.get("content")
    if not isinstance(content, list) or not content:
        return False
    return all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def _tool_result_only_turn_done(model: str) -> Dict[str, Any]:
    return {
        "type": "done",
        "model": model,
        "actual_model": "unverified",
        "cost": "0",
        "input_tokens": 0,
        "output_tokens": 0,
        "skipped": "tool_result_only_turn",
    }


def _is_tool_result_only_turn_guard_hit(
    messages: List[Dict[str, Any]], session_id: Optional[str], relay_name: str
) -> bool:
    if not _is_tool_result_only_user_turn(messages):
        return False
    logger.warning(
        "relay_tool_result_only_turn_skipped relay=%s session=%s — 새 사용자 입력 없이 도구 결과만 있어 새 턴을 시작하지 않음",
        relay_name, (session_id or "default")[:8],
    )
    return True


def _build_cli_retry_messages(messages: List[Dict[str, Any]], partial_content: str) -> List[Dict[str, Any]]:
    retry_messages = [dict(message) for message in messages]
    partial = (partial_content or "").strip()
    if not partial:
        return retry_messages
    retry_messages.append(
        {
            "role": "assistant",
            "content": partial[-6000:],
        }
    )
    retry_messages.append(
        {
            "role": "user",
            "content": (
                "직전 Claude CLI 응답이 연결 문제로 중단되었습니다. "
                "위 assistant 초안의 마지막 문장 다음부터 자연스럽게 이어서 답변하고, "
                "이미 작성한 내용은 반복하지 마세요."
            ),
        }
    )
    return retry_messages


async def _stream_cli_relay(
    model: str,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
    oauth_slot: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    if _is_tool_result_only_turn_guard_hit(messages, session_id, "claude_relay"):
        yield _tool_result_only_turn_done(model)
        return

    # 릴레이 슬롯은 회사 공용 Claude 계정(slot1/slot2)이다. 가입 사용자는 오면 안 된다.
    # 본인 Anthropic 키가 있으면 막는 대신 그 키로 직결되는 경로로 돌린다 —
    # 막기만 하면 키를 등록한 사용자까지 라우팅 우연에 따라 대화가 끊긴다.
    _relay_ctx = await _byok_owner_context(session_id)
    if not _relay_ctx["exempt"]:
        if "anthropic" in _relay_ctx["providers"]:
            logger.info(
                "byok_policy_relay_redirect user=%s model=%s",
                str(_relay_ctx["user_id"])[:12],
                model,
            )
            async for _byok_event in _stream_litellm_anthropic(
                model, system_prompt, messages, tools, session_id=session_id
            ):
                yield _byok_event
            return
        yield {"type": "error", "content": _BYOK_GUIDE}
        return

    if str(oauth_slot or "") in _LAST_RESORT_SLOTS:
        await _alert_last_resort_slot(str(oauth_slot), model, session_id)

    retry_messages = messages
    partial_content = ""
    network_attempt_idx = 0
    auth_retry_used = False
    busy_attempt_idx = 0
    busy_delays = _oauth_slot_busy_retry_delays()
    emitted_output = False
    fresh_session_model = None
    retry_slot = oauth_slot
    session_prefix = (session_id or "default")[:8]

    while True:
        last_error: Optional[str] = None
        error_event: Dict[str, Any] = {}
        resolved_model = None
        relay_once_kwargs: Dict[str, Any] = {
            "tools": tools,
            "session_id": session_id,
            "oauth_slot": retry_slot,
        }
        if auth_retry_used:
            relay_once_kwargs["force_oauth_refresh"] = True
        if fresh_session_model is not None:
            relay_once_kwargs["fresh_session_model"] = fresh_session_model
        async with aclosing(_stream_cli_relay_once(model, system_prompt, retry_messages, **relay_once_kwargs)) as stream:
            async for event in stream:
                event_type = event.get("type")
                if event_type == "model_info":
                    resolved_model = event.get("model")
                elif event_type == "delta":
                    delta = event.get("content", "")
                    partial_content += delta
                    emitted_output = emitted_output or bool(delta)
                elif event_type in ("tool_use", "tool_result"):
                    emitted_output = True
                elif event_type == "error":
                    error_event = event
                    last_error = _redact_secret_text(event.get("content", "CLI relay error"))
                    break
                yield event
                if event_type == "done":
                    return

        if fresh_session_model is not None:
            last_error = last_error or "Claude CLI fresh session ended without a result"
            if not emitted_output and (
                any(k in last_error.lower() for k in ("429", "rate", "limit", "overloaded", "quota"))
                or _is_cli_auth_error(last_error)
                or _is_oauth_slot_busy_error(last_error)
            ):
                logger.warning(
                    "stale_resume_retry_fallback: session=%s slot=%s model=%s error=%s",
                    session_prefix, retry_slot, fresh_session_model, last_error[:120],
                )
                fallback_error = {"type": "error", "content": last_error, "auth_retry_used": auth_retry_used}
                if _is_oauth_slot_busy_error(last_error):
                    fallback_error["error_type"] = "oauth_slot_busy"
                yield fallback_error
                return
            logger.warning(
                "stale_resume_retry_failed: session=%s slot=%s model=%s error=%s",
                session_prefix, retry_slot, fresh_session_model, last_error[:120],
            )
            yield {
                "type": "error", "content": last_error,
                "error_type": "stale_resume_recovery_failed", "terminal": True,
            }
            return

        if not last_error:
            return

        if error_event.get("error_type") == "stale_resume" or _is_stale_resume_error(last_error):
            # Metadata is forwarded throughout the turn. Only replay if no answer
            # text or tool event from any attempt has already reached the caller.
            retry_slot = error_event.get("oauth_slot") or oauth_slot
            if emitted_output or not retry_slot or not resolved_model:
                logger.warning(
                    "stale_resume_retry_skipped: session=%s slot=%s model=%s output=%s",
                    session_prefix, retry_slot, model, emitted_output,
                )
                yield {"type": "error", "content": last_error, "error_type": "stale_resume", "terminal": True}
                return
            fresh_session_model = resolved_model
            retry_messages = messages
            logger.info(
                "stale_resume_retry: session=%s slot=%s model=%s",
                session_prefix, retry_slot, fresh_session_model,
            )
            continue

        # A refresh-capable CLI normally renews during the first call.  Some
        # versions surface the initial 401 before persisting the new token, so
        # allow exactly one immediate same-slot retry before account fallback.
        # 갱신 대기는 인증 재시도·네트워크 재시도 예산을 쓰지 않는 별도의 짧은 예산으로 기다린다.
        if _is_oauth_slot_busy_error(last_error) and busy_attempt_idx < len(busy_delays):
            busy_delay = busy_delays[busy_attempt_idx]
            busy_attempt_idx += 1
            logger.warning(
                "cli_relay_oauth_slot_busy_wait: model=%s session=%s slot=%s attempt=%s/%s",
                model, (session_id or "default")[:8], oauth_slot or "auto",
                busy_attempt_idx, len(busy_delays),
            )
            yield {
                "type": "retry_progress",
                "attempt": busy_attempt_idx,
                "max_attempts": len(busy_delays),
                "reason": "oauth_slot_busy",
                "content": _OAUTH_SLOT_BUSY_NOTICE,
            }
            await asyncio.sleep(busy_delay)
            continue

        if (
            _is_cli_auth_error(last_error) and not auth_retry_used
            and not any(
                marker in last_error
                for marker in ("oauth_slot_unavailable", "subscription_inactive")
            )
        ):
            auth_retry_used = True
            logger.warning(
                "cli_relay_oauth_refresh_retry: model=%s session=%s slot=%s",
                model, (session_id or "default")[:8], oauth_slot or "auto",
            )
            yield {
                "type": "retry_progress",
                "attempt": 1,
                "max_attempts": 1,
                "reason": "oauth_refresh",
                "content": "OAuth credential 갱신 확인 후 1회 재시도합니다.",
            }
            retry_messages = _build_cli_retry_messages(messages, partial_content)
            continue

        if (
            network_attempt_idx >= len(_CLI_RETRY_DELAYS)
            or not _is_cli_retryable_error(last_error)
        ):
            error_event = {"type": "error", "content": last_error, "auth_retry_used": auth_retry_used}
            if _is_oauth_slot_busy_error(last_error):
                error_event["error_type"] = "oauth_slot_busy"
            yield error_event
            return

        retry_delay = _CLI_RETRY_DELAYS[network_attempt_idx]
        network_attempt_idx += 1
        logger.warning(
            "cli_relay_retry_same_model: model=%s session=%s attempt=%s/%s error=%s",
            model,
            (session_id or "default")[:8],
            network_attempt_idx,
            len(_CLI_RETRY_DELAYS),
            _redact_secret_text(last_error)[:200],
        )
        yield {
            "type": "retry_progress",
            "attempt": network_attempt_idx,
            "max_attempts": len(_CLI_RETRY_DELAYS),
            "content": f"⏳ 재시도 중 ({network_attempt_idx}/{len(_CLI_RETRY_DELAYS)})...",
        }
        await asyncio.sleep(retry_delay)
        retry_messages = _build_cli_retry_messages(messages, partial_content)


def _extract_codex_prompt_and_images(
    formatted: Union[str, List[Dict[str, Any]]],
) -> tuple[str, List[Dict[str, str]]]:
    """Convert Anthropic-style content blocks into Codex prompt + image payloads."""
    if not isinstance(formatted, list):
        return str(formatted or ""), []

    text_parts: List[str] = []
    image_attachments: List[Dict[str, str]] = []
    for idx, block in enumerate(formatted, start=1):
        if not isinstance(block, dict):
            text_parts.append(str(block))
            continue
        block_type = block.get("type")
        if block_type == "text":
            text_parts.append(str(block.get("text", "")))
            continue
        if block_type != "image":
            continue
        source = block.get("source") or {}
        if not isinstance(source, dict):
            continue
        raw_data = str(source.get("data", "") or "")
        if not raw_data:
            continue
        image_attachments.append({
            "name": str(block.get("name") or "image_%d" % idx),
            "media_type": str(source.get("media_type", "") or "image/png"),
            "data": raw_data,
        })

    prompt = "\n".join(part for part in text_parts if part)
    if image_attachments:
        prompt = (
            prompt.rstrip()
            + "\n\n[첨부 이미지]\n"
            + "\n".join(
                "- image_%d: %s" % (idx, img.get("media_type", "image"))
                for idx, img in enumerate(image_attachments, start=1)
            )
            + "\n위 이미지를 함께 분석해 답변하세요."
        ).strip()
    return prompt, image_attachments


def _build_codex_retry_messages(messages: List[Dict[str, Any]], partial_content: str) -> List[Dict[str, Any]]:
    retry_messages = [dict(message) for message in messages]
    partial_tail = (partial_content or "").strip()[-1500:]
    if not partial_tail:
        return retry_messages
    retry_messages.append(
        {
            "role": "user",
            "content": (
                "직전 Codex 응답이 연결 문제로 중단되었습니다. "
                "아래 마지막 생성 부분을 반복하지 말고 바로 이어서 계속해주세요.\n\n"
                f"{partial_tail}"
            ),
        }
    )
    return retry_messages


async def _stream_codex_relay_once(
    model: str,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
    *,
    reserved_account: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Codex CLI Relay (/codex-stream) 경유 GPT 스트리밍. ChatGPT Plus OAuth."""
    formatted = _format_messages_for_llm(messages, has_resume=False)
    formatted, image_attachments = _extract_codex_prompt_and_images(formatted)
    relay_project = await _resolve_codex_project(session_id)
    account_order = await _codex_account_order_for_project(relay_project)
    if reserved_account is not None:
        if reserved_account not in (account_order or ()):
            yield {"type": "error", "error_code": "account_unavailable", "before_send": True}
            return
        account_order = [reserved_account]
    from app.services import patrol_owner_dispatch as _patrol_owner_dispatch

    _patrol_dispatch = _patrol_owner_dispatch.current_dispatch.get()
    req_body = {
        "model": model,
        "system_prompt": system_prompt,
        "messages_text": formatted,
        "session_id": session_id or "",
        "execution_id": _relay_turn_execution_id(),
        "project": relay_project,
        "tool_names": [t.get("name", "") for t in (tools or []) if t.get("name")],
        "tool_schemas": [
            {
                "name": t.get("name", ""),
                "description": t.get("description", ""),
                "params": list((t.get("input_schema", {}).get("properties", {})).keys()),
            }
            for t in (tools or [])
            if t.get("name")
        ],
    }
    if _patrol_dispatch is not None:
        req_body["patrol_dispatch_id"] = _patrol_dispatch.dispatch_id
    if account_order is not None:
        req_body["account_order"] = account_order
    if reserved_account is not None:
        req_body["strict_account"] = True
    if image_attachments:
        req_body["image_attachments"] = image_attachments
    from app.services import plan_mode_guard as _plan_mode_guard, session_role_guard

    # 호스트 릴레이는 DB에 접근하지 않는다. 인증된 릴레이 요청에 서버 문맥만 싣는다.
    role = await session_role_guard.bound_identity(session_id)
    _supervisor = role.is_restricted(chat_turn=session_role_guard.in_chat_turn())
    if _supervisor and not role.session_id:
        yield {"type": "error", "before_send": True, "content": session_role_guard.BLOCK_MESSAGE}
        return
    req_body["session_id"] = role.session_id
    if _supervisor:
        req_body["tenant_id"] = role.tenant_id or ""
    _plan_mode = _plan_mode_guard.plan_mode_active()
    if _plan_mode:
        req_body["plan_mode"] = True
    _effort_decision = _session_effort.current_decision(session_id)
    _effort_res = None
    _effort_ack_pending = False
    if _effort_decision is not None:
        _effort_res = _session_effort.resolve_for_provider(
            _effort_decision, path=_session_effort.PATH_CODEX_CLI, model=model,
        )
        if _effort_res.value:
            req_body["effort"] = _effort_res.value
            _effort_ack_pending = True
        else:
            _effort_event = await _session_effort.record_applied(
                _effort_decision, path=_session_effort.PATH_CODEX_CLI, model=model,
                resolution=_effort_res, sent=None,
            )
            if _effort_event:
                yield _effort_event
    display_model = _CODEX_MODEL_DISPLAY.get(model, model)
    # 2026-09-19 실측: 코덱스 계정 refresh_token 이 무효가 되면 CLI 가 401 만 찍고
    # 본문 없이 끝난다. 릴레이는 그래도 200 + {"result":""} 를 돌려주므로 여기서
    # done 을 내면 채팅에는 빈 말풍선만 남고 폴백도 돌지 않는다. 출력이 하나도
    # 없었으면 done 이 아니라 error 로 올려 상위 폴백(Claude)이 돌게 한다.
    _saw_output = False
    saw_tool_activity = False
    incomplete = {
        "type": "error", "error_type": "incomplete_stream", "reason": "incomplete_stream",
        "content": "응답이 중간에 끊겼습니다.", "terminal": True,
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=10.0)) as client:
            try:
                hc = await client.get(
                    f"{_CLAUDE_RELAY_URL}/health",
                    headers={"X-Claude-Relay-Secret": _load_relay_shared_secret()}, timeout=5.0,
                )
                if hc.status_code != 200:
                    yield {"type": "error", "before_send": True, "content": f"Codex Relay not healthy: {hc.status_code}"}
                    return
                if reserved_account is not None and hc.json().get("codex_strict_account") is not True:
                    yield {"type": "error", "before_send": True, "error_code": "account_unavailable"}
                    return
                if _supervisor and hc.json().get("session_role_guard_supported") is not True:
                    yield {"type": "error", "before_send": True, "content": "Codex Relay lacks supervisor read-only support"}
                    return
                if _plan_mode:
                    # plan_mode 를 모르는 옛 릴레이는 플래그를 무시하고 전체 권한으로 Codex 를 돌린다.
                    # 읽기 전용 샌드박스를 보장할 수 없으면 Codex 를 쓰지 않는다(상위 폴백이 처리).
                    try:
                        _plan_supported = bool((hc.json() or {}).get("plan_mode_supported"))
                    except Exception:
                        _plan_supported = False
                    if not _plan_supported:
                        yield {"type": "error", "before_send": True, "content": "Codex Relay does not support plan mode (read-only sandbox unavailable)"}
                        return
            except Exception as hc_err:
                yield {"type": "error", "before_send": True, "content": f"Codex Relay unreachable: {hc_err}"}
                return
            # 호출 전체 경과를 oauth_usage_log.duration_ms 에 남긴다(이전에는 항상 0).
            _usage_t0 = _time_mod.monotonic()
            async with client.stream(
                "POST", f"{_CLAUDE_RELAY_URL}/codex-stream",
                json=req_body, headers={"X-Claude-Relay-Secret": _load_relay_shared_secret()},
                timeout=httpx.Timeout(300.0, connect=10.0),
            ) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    try:
                        payload = json.loads(body)
                    except (ValueError, UnicodeError):
                        payload = None
                    code = _classify_codex_permanent_model_error(payload) if isinstance(payload, dict) else None
                    if code:
                        yield {"type": "error", "content": code, "error_code": code, "permanent": True}
                        return
                    yield {"type": "error", "content": f"Codex Relay {resp.status_code}: {body.decode()[:200]}"}
                    return
                async for line in resp.aiter_lines():
                    event = _parse_relay_event(line, _patrol_dispatch, client)
                    if event is None:
                        continue
                    evt_type = event.get("type", "")
                    if _effort_ack_pending and evt_type != "heartbeat":
                        _effort_ack_pending = False
                        if evt_type == "effort_ack" and event.get("effort") == req_body.get("effort"):
                            _effort_event = await _session_effort.record_applied(
                                _effort_decision, path=_session_effort.PATH_CODEX_CLI, model=model,
                                resolution=_effort_res, sent=str(event.get("effort")),
                            )
                        else:
                            _effort_event = await _session_effort.record_applied(
                                _effort_decision, path=_session_effort.PATH_CODEX_CLI, model=model,
                                resolution=_session_effort.Resolution(
                                    None, _session_effort.APPLY_UNSUPPORTED,
                                    "릴레이가 effort 인자 적용을 확인하지 않음(구버전 릴레이)",
                                ),
                                sent=None,
                            )
                        if _effort_event:
                            yield _effort_event
                    if evt_type == "effort_ack":
                        continue
                    if evt_type == "heartbeat":
                        yield {"type": "heartbeat", "relay_progress": True}
                    elif evt_type == "assistant" and event.get("subtype") == "text":
                        if event.get("text"):
                            _saw_output = True
                        yield {"type": "delta", "content": event.get("text", "")}
                    elif evt_type == "thinking":
                        yield {"type": "thinking", "thinking": event.get("thinking", "")}
                    elif evt_type in ("tool_use", "tool_call"):
                        saw_tool_activity = True
                        tool_name = event.get("tool_name", "")
                        if _is_internal_cli_command_tool(tool_name):
                            command = event.get("tool_input", {}).get("command", "")
                            yield {
                                "type": "thinking",
                                "thinking": "[명령 실행 관찰] %s" % str(command)[:240],
                                "tool_call": True,
                            }
                            continue
                        yield {
                            "type": "tool_use",
                            "tool_name": tool_name,
                            "tool_use_id": event.get("tool_use_id", ""),
                            "tool_input": event.get("tool_input", {}),
                            "provider_executed": True,
                        }
                    elif evt_type == "tool_result":
                        saw_tool_activity = True
                        tool_name = event.get("tool_name", "")
                        if _is_internal_cli_command_tool(tool_name):
                            status = "실패" if event.get("is_error") else "완료"
                            yield {
                                "type": "thinking",
                                "thinking": "[명령 실행 %s] %s" % (
                                    status,
                                    str(event.get("content", ""))[:500],
                                ),
                            }
                            continue
                        tool_event = {
                            "type": "tool_result",
                            "tool_name": tool_name,
                            "tool_use_id": event.get("tool_use_id", ""),
                            "content": event.get("content", ""),
                            "is_error": bool(event.get("is_error")),
                            "error_type": event.get("error_type", ""),
                            "cancel_scope": event.get("cancel_scope", ""),
                            "raw_error": event.get("raw_error", "")[:500],
                        }
                        if tool_event.get("is_error") and not tool_event.get("error_type"):
                            tool_event.update(_classify_relay_tool_result(
                                tool_event.get("content", ""),
                                session_id=session_id,
                                relay_name="codex",
                                tool_name=tool_event.get("tool_name", ""),
                                raw_error=tool_event.get("raw_error", ""),
                            ))
                        if tool_event.get("is_error"):
                            logger.warning(
                                "codex_relay_tool_error: session=%s tool=%s error_type=%s content=%s",
                                (session_id or "default")[:8],
                                tool_event.get("tool_name", ""),
                                tool_event.get("error_type", "tool_error"),
                                str(tool_event.get("raw_error") or tool_event.get("content", ""))[:240],
                            )
                        yield tool_event
                    elif evt_type == "error":
                        _model_error = _classify_codex_permanent_model_error(event)
                        if _model_error:
                            yield {"type": "error", "content": _model_error, "error_code": _model_error,
                                   "permanent": True, "terminal": bool(event.get("terminal"))}
                            return
                        _codex_err = str(event.get("content", "Codex error"))
                        _codex_auth_kind = _classify_claude_auth_error(_codex_err)
                        if _codex_auth_kind != "error":
                            logger.error(
                                "codex_auth_failed: model=%s session=%s kind=%s",
                                model, (session_id or "default")[:8], _codex_auth_kind,
                            )
                            _codex_err = _codex_auth_failure_message(_codex_auth_kind)
                        yield {"type": "error", "content": _codex_err, "terminal": bool(event.get("terminal")),
                               "before_send": event.get("before_send") is True}
                        return
                    elif evt_type == "result":
                        in_tok = event.get("input_tokens", 0)
                        out_tok = event.get("output_tokens", 0)
                        turn_completed = event.get("turn_completed")
                        result_text = str(event.get("result") or "")
                        if (
                            turn_completed is not True
                            and not (turn_completed is False and saw_tool_activity)
                            and not _saw_output
                            and not result_text.strip()
                            and not int(in_tok or 0)
                            and not int(out_tok or 0)
                        ):
                            # 릴레이는 CLI stderr 를 전달하지 않는다. 결과 이벤트에 진단 문자열이
                            # 실려 오면 그것을, 아니면 스냅샷 수집기가 표시한 인증 불능 계정을 본다.
                            _diag = " ".join(
                                str(event.get(k) or "") for k in ("error", "stderr", "detail", "error_type")
                            )
                            _empty_kind = _classify_claude_auth_error(_diag)
                            _revoked_accounts = await _codex_revoked_account_names()
                            if _empty_kind != "error" or _revoked_accounts:
                                logger.error(
                                    "codex_auth_failed: model=%s session=%s kind=%s accounts=%s (빈 결과)",
                                    model, (session_id or "default")[:8], _empty_kind,
                                    ",".join(_revoked_accounts) or "-",
                                )
                                yield {
                                    "type": "error",
                                    "content": _codex_auth_failure_message(_empty_kind, _revoked_accounts),
                                }
                                return
                            if turn_completed is False:
                                yield incomplete
                                return
                            logger.warning(
                                "codex_empty_result: model=%s session=%s — CLI 가 출력 없이 종료",
                                model, (session_id or "default")[:8],
                            )
                            yield {
                                "type": "error",
                                "content": (
                                    "codex_empty_result: Codex CLI 가 출력 없이 종료했다 "
                                    "(계정 인증 또는 구독 한도를 확인해라)"
                                ),
                            }
                            return
                        if not _saw_output and result_text:
                            yield {"type": "delta", "content": result_text}
                        if turn_completed is False:
                            yield incomplete
                            return
                        cost = _estimate_cost(model, in_tok, out_tok)
                        # Claude 와 별도 쿼터를 쓰지만, 경로별 소비 비교가 되어야
                        # 어떤 작업을 어디로 보낼지 판단할 수 있다.
                        try:
                            _log_oauth_usage(
                                token="",
                                # 표시명을 적으면 llm_models.model_id 조인이 깨져 cost_usd_catalog 가 NULL 이 된다.
                                model=_canonical_codex_model_id(model),
                                input_tokens=int(in_tok or 0),
                                output_tokens=int(out_tok or 0),
                                cost_usd=float(cost),
                                # _COST_MAP 단가표로 앱이 계산한 추정값이다. 릴레이 보고값이 아니다.
                                cost_source="catalog_estimated",
                                call_source="codex_relay",
                                session_id=session_id or "",
                                account_slot="codex",
                                duration_ms=int((_time_mod.monotonic() - _usage_t0) * 1000),
                            )
                        except Exception as _usage_err:
                            logger.debug(
                                "codex_relay_usage_log_failed: %s", str(_usage_err)[:120]
                            )
                        yield {"type": "done", "model": display_model, "cost": str(cost),
                               "input_tokens": in_tok, "output_tokens": out_tok,
                               **({"codex_turn_completed": True} if turn_completed is True else {})}
                        return
                yield incomplete
    except httpx.ConnectError as e:
        yield {"type": "error", "content": f"Codex Relay connect failed: {e}"}
    except httpx.ReadTimeout:
        yield {"type": "error", "content": "Codex Relay timeout (300s)"}
    except (httpx.RemoteProtocolError, httpx.ReadError):
        yield incomplete
    except Exception as e:
        logger.error(f"codex_relay_error: {e}")
        yield {"type": "error", "content": str(e)}


async def _stream_codex_as_fallback(
    from_model: str,
    fallback_model: str,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """1차 모델 실패 후 Codex 폴백. 실제로 답한 모델(fallback_model)을 이벤트에 기록한다."""
    yield {
        "type": "model_fallback",
        "stage": "fallback_attempt",
        "stage_label": "대체 시도",
        "content": f"⚠️ {from_model} → {fallback_model}: 대체 시도",
        "from_model": from_model,
        "to_model": fallback_model,
    }
    async for event in _stream_codex_relay(
        fallback_model, system_prompt, messages, tools=tools, session_id=session_id,
    ):
        if event.get("type") in ("done", "model_info"):
            event = {**event, "model": fallback_model, "actual_model": fallback_model}
        yield event


async def _stream_codex_relay(
    model: str,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    if _is_tool_result_only_turn_guard_hit(messages, session_id, "codex_relay"):
        yield _tool_result_only_turn_done(model)
        return

    # Codex 릴레이도 회사 공용 ChatGPT 구독 계정이다. 본인 계정으로 바꿔 줄 방법이
    # 없다 — ChatGPT 구독 OAuth 는 BYOK(API 키) 로 대체되지 않는다. 그래서 안내만 한다.
    _codex_ctx = await _byok_owner_context(session_id)
    if not _codex_ctx["exempt"]:
        yield {"type": "error", "content": _BYOK_GUIDE}
        return

    from app.services import patrol_guard

    await _mr.ensure_loaded()
    display_model = _CODEX_MODEL_DISPLAY.get(model, model)
    retry_messages = messages
    partial_content = ""
    saw_activity = False

    yield {"type": "model_info", "model": display_model}

    for attempt_idx in range(len(_CODEX_RETRY_DELAYS) + 1):
        last_error: Optional[str] = None
        async for event in _stream_codex_relay_once(
            model,
            system_prompt,
            retry_messages,
            tools=tools,
            session_id=session_id,
        ):
            event_type = event.get("type")
            if event_type == "delta":
                partial_content += event.get("content", "")
                saw_activity = saw_activity or bool(event.get("content"))
                yield event
                continue
            if event_type in ("tool_use", "tool_result", "tool_call") or event.get("tool_call"):
                saw_activity = True
            if event_type == "error":
                if patrol_guard.active() and saw_activity:
                    yield {**event, "terminal": True}
                    return
                code = _classify_codex_permanent_model_error(event)
                if code:
                    yield {"type": "error", "content": code, "error_code": code, "permanent": True}
                    return
                if event.get("error_type") == "incomplete_stream":
                    yield event
                    return
                last_error = str(event.get("content", "Codex error"))
                break
            yield event
            if event_type == "done":
                return

        if not last_error:
            return

        if attempt_idx >= len(_CODEX_RETRY_DELAYS) or not _is_codex_retryable_error(last_error):
            yield {"type": "error", "content": last_error}
            return

        retry_delay = _CODEX_RETRY_DELAYS[attempt_idx]
        logger.warning(
            "codex_retry_same_model: model=%s session=%s attempt=%s/%s error=%s",
            model,
            (session_id or "default")[:8],
            attempt_idx + 1,
            len(_CODEX_RETRY_DELAYS),
            last_error[:200],
        )
        yield {
            "type": "retry_progress",
            "attempt": attempt_idx + 1,
            "max_attempts": len(_CODEX_RETRY_DELAYS),
            "content": f"⏳ 재시도 중 ({attempt_idx + 1}/{len(_CODEX_RETRY_DELAYS)})...",
        }
        await asyncio.sleep(retry_delay)
        retry_messages = _build_codex_retry_messages(messages, partial_content)


_ANTIGRAVITY_RELAY_TIMEOUT_SEC = 630.0


async def _stream_antigravity_relay_once(
    model: str,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
    *,
    effort: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Antigravity CLI Relay (/antigravity-stream) 경유 스트리밍. Google Pro OAuth."""
    from app.core.antigravity_account import antigravity_enabled
    try:
        enabled = await antigravity_enabled()
    except Exception:
        yield {"type": "error", "before_send": True, "content": "AGY 계정 활성 상태를 확인하지 못했습니다. 다시 시도해 주세요."}
        return
    if not enabled:
        yield {"type": "error", "before_send": True, "content": "AGY 계정이 비활성화되어 있습니다. 설정에서 활성화해 주세요."}
        return
    formatted = _format_messages_for_llm(messages, has_resume=False)
    # 이미지 첨부 턴은 formatted 가 content block list 다. 그대로 보내면 릴레이가
    # str+list 연결로 500 을 내고 Codex 로 폴백하므로, Codex 와 같이 텍스트/이미지로 분리한다.
    formatted, image_attachments = _extract_codex_prompt_and_images(formatted)
    from app.services import patrol_owner_dispatch as _patrol_owner_dispatch

    _patrol_dispatch = _patrol_owner_dispatch.current_dispatch.get()
    req_body: Dict[str, Any] = {
        "model": model,
        "system_prompt": system_prompt,
        "messages_text": formatted,
        "session_id": session_id or "",
        "execution_id": _relay_turn_execution_id(),
        "allow_tools": bool(tools),
    }
    if _patrol_dispatch is not None:
        req_body["patrol_dispatch_id"] = _patrol_dispatch.dispatch_id
    if image_attachments:
        req_body["image_attachments"] = image_attachments
    display_model = _ANTIGRAVITY_MODEL_DISPLAY.get(model, model)
    _tool_id_to_name: Dict[str, str] = {}
    _timeout = httpx.Timeout(_ANTIGRAVITY_RELAY_TIMEOUT_SEC, connect=10.0)
    try:
        async with httpx.AsyncClient(timeout=_timeout) as client:
            try:
                hc = await client.get(
                    f"{_CLAUDE_RELAY_URL}/health",
                    headers={"X-Claude-Relay-Secret": _load_relay_shared_secret()}, timeout=5.0,
                )
                if hc.status_code != 200:
                    yield {"type": "error", "before_send": True, "content": f"Antigravity Relay not healthy: {hc.status_code}"}
                    return
            except Exception as hc_err:
                yield {"type": "error", "before_send": True, "content": f"Antigravity Relay unreachable: {hc_err}"}
                return
            async with client.stream(
                "POST", f"{_CLAUDE_RELAY_URL}/antigravity-stream",
                json=req_body, headers={"X-Claude-Relay-Secret": _load_relay_shared_secret()},
                timeout=_timeout,
            ) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    yield {"type": "error", "content": f"Antigravity Relay {resp.status_code}: {body.decode()[:200]}"}
                    return
                async for line in resp.aiter_lines():
                    event = _parse_relay_event(line, _patrol_dispatch, client)
                    if event is None:
                        continue
                    evt_type = event.get("type", "")
                    if evt_type == "assistant" and event.get("subtype") == "text":
                        yield {"type": "delta", "content": event.get("text", "")}
                    elif evt_type == "error":
                        yield {"type": "error", "content": event.get("content", "Antigravity error"),
                               "terminal": bool(event.get("terminal"))}
                        return
                    elif evt_type == "result":
                        in_tok = event.get("input_tokens", 0)
                        out_tok = event.get("output_tokens", 0)
                        cost = _estimate_cost(model, in_tok, out_tok)
                        actual_model = str(event.get("agy_model") or model)
                        if effort is not None and actual_model == model:
                            decision = _session_effort.current_decision(session_id)
                            note = "" if not decision or decision.requested_effort == effort else (
                                f"{decision.requested_effort} 미지원 → 지원 최근접 {effort}"
                            )
                            effort_event = await _session_effort.record_applied(
                                decision, path="antigravity_cli", model=model,
                                resolution=_session_effort.Resolution(effort, _session_effort.APPLY_CLI_NEXT_RUN, note),
                                sent=effort,
                            )
                            if effort_event:
                                yield effort_event
                        yield {"type": "done", "model": display_model, "actual_model": f"antigravity:{actual_model}", "cost": str(cost),
                               "input_tokens": in_tok, "output_tokens": out_tok}
                    elif evt_type == "system" and event.get("subtype") == "warning":
                        logger.warning(
                            "antigravity_relay_warning: session=%s code=%s content=%s",
                            (session_id or "default")[:8],
                            event.get("code", ""),
                            str(event.get("content", ""))[:240],
                        )
                    else:
                        mapped = _map_cli_event(event, session_id=session_id, tool_names=_tool_id_to_name)
                        for aads_evt in mapped or ():
                            aads_type = aads_evt.get("type", "")
                            if aads_type == "tool_use":
                                tid = aads_evt.get("tool_use_id", "")
                                tname = aads_evt.get("tool_name", "")
                                if tid and tname:
                                    _tool_id_to_name[tid] = tname
                            elif aads_type == "tool_result":
                                if not aads_evt.get("tool_name"):
                                    tid = aads_evt.get("tool_use_id", "")
                                    aads_evt["tool_name"] = _tool_id_to_name.get(tid, "")
                                if aads_evt.get("is_error"):
                                    logger.warning(
                                        "antigravity_relay_tool_error: session=%s tool=%s error_type=%s content=%s",
                                        (session_id or "default")[:8],
                                        aads_evt.get("tool_name", ""),
                                        aads_evt.get("error_type", "tool_error"),
                                        str(aads_evt.get("raw_error") or aads_evt.get("content", ""))[:240],
                                    )
                            yield aads_evt
    except httpx.ConnectError as e:
        yield {"type": "error", "content": f"Antigravity Relay connect failed: {e}"}
    except httpx.ReadTimeout:
        yield {"type": "error", "content": f"Antigravity Relay timeout ({int(_ANTIGRAVITY_RELAY_TIMEOUT_SEC)}s)"}
    except Exception as e:
        logger.error(f"antigravity_relay_error: {e}")
        yield {"type": "error", "content": str(e)}


async def _available_agy_effort_models() -> set[str]:
    return {
        str(row["model_id"]) for row in await _list_registered_models(active_only=True)
        if row.get("provider") == "antigravity" and row.get("is_executable") is True
        and not row.get("retired_at")
    }


async def _stream_antigravity_relay(
    model: str,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    from app.core.agy_effort import resolve_agy_effort

    decision = _session_effort.current_decision(session_id)
    effort = None
    if decision:
        try:
            model, effort = resolve_agy_effort(
                model, decision.requested_effort, await _available_agy_effort_models(),
            )
        except Exception:
            logger.warning("agy_effort_catalog_unavailable model=%s", model)
    display_model = _ANTIGRAVITY_MODEL_DISPLAY.get(model, model)
    yield {"type": "model_info", "model": display_model}
    kwargs = {"effort": effort} if effort is not None else {}
    async for event in _stream_antigravity_relay_once(
        model, system_prompt, messages, tools=tools, session_id=session_id, **kwargs,
    ):
        yield event


async def _stream_agent_sdk(
    model: str,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Claude Agent SDK를 통한 스트리밍 (토큰 자동 교대).

    Agent SDK → 번들 CLI → Anthropic API (OAuth 직접 인증).
    Naver 토큰 우선 → 실패 시 Gmail 토큰 폴백.
    MCP 브릿지로 55개 도구 사용. 세션 자동 관리.
    """
    sdk_model = _ANTHROPIC_MODEL_ID.get(model, model)

    # 세션 이어가기 여부에 따라 메시지 포맷 결정 (이미지 블록 보존)
    _has_resume = bool(_cli_session_map.get(session_id)) if session_id else False
    user_message: Union[str, List[Dict[str, Any]]] = _format_messages_for_llm(messages, has_resume=_has_resume)

    # Agent SDK는 CLI의 자체 OAuth 인증을 사용 (~/.claude/.credentials_account*.json)
    # API 키를 env로 전달하지 않음 — CLI가 OAuth 토큰을 자동 관리
    _RETRYABLE_PATTERNS = [
        "rate_limit", "429", "rate limit",
        "overloaded", "529", "503",
        "credit", "402",
        "exit code 1",
        "server_error", "500", "internal",
        "timeout", "connection",
    ]

    yield {"type": "model_info", "model": sdk_model}

    _MAX_RETRIES = 3
    _last_error = ""
    for _attempt in range(_MAX_RETRIES):
        error_msg = ""
        async for evt in _run_agent_sdk_with_key(
            "", sdk_model, system_prompt, user_message, session_id,
        ):
            if evt.get("type") == "error":
                error_msg = evt.get("content", "")
                break
            yield evt

        if not error_msg:
            return  # 성공

        _last_error = error_msg
        is_retryable = any(p in error_msg.lower() for p in _RETRYABLE_PATTERNS)

        if not is_retryable:
            logger.error(f"agent_sdk_fatal: attempt={_attempt+1} error={error_msg[:100]}")
            yield {"type": "error", "content": error_msg}
            return

        logger.warning(f"agent_sdk_retry: attempt={_attempt+1}/{_MAX_RETRIES} error={error_msg[:80]}")
        yield {"type": "heartbeat"}

        if _attempt < _MAX_RETRIES - 1:
            await asyncio.sleep(min(2 ** _attempt, 4))

    yield {"type": "error", "content": f"Agent SDK failed after {_MAX_RETRIES} attempts: {_last_error[:100]}"}


async def _run_agent_sdk_with_key(
    api_key: str,
    sdk_model: str,
    system_prompt: str,
    user_message: Union[str, List[Dict[str, Any]]],
    session_id: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """단일 API 키로 Agent SDK 실행. 세션 이어가기(--resume) 지원.

    user_message가 list이면 content block 배열 (이미지 포함) → SDK prompt에 그대로 전달.
    """
    await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
    from claude_agent_sdk import query as sdk_query, ClaudeAgentOptions

    # MCP config: 컨테이너 내부에서 직접 브릿지 실행
    if not session_id:
        logger.warning("agent_sdk_mcp_session_missing: 브릿지가 세션 없이 뜬다 — 세션 도구가 실패한다")
    from app.services import plan_mode_guard as _plan_mode_guard

    _bridge_env = {"AADS_SESSION_ID": session_id or "", "AADS_SDK_CHAT_TURN": "1"}
    if _plan_mode_guard.plan_mode_active():
        _bridge_env["AADS_RESPONSE_MODE"] = _plan_mode_guard.RESPONSE_MODE_PLAN
    _mcp_cfg = json.dumps({
        "mcpServers": {
            "aads-tools": {
                "command": "python",
                "args": ["-m", "mcp_servers.aads_tools_bridge"],
                "cwd": "/app",
                # 빈 문자열이 나가면 브릿지가 세션을 잃고, 세션에 묶인 도구가
                # 조용히 실패한다(`origin_session_missing`). 비면 로그로 남긴다 —
                # 조용한 실패를 다음 사람이 또 추적하지 않도록.
                "env": _bridge_env,
            }
        }
    })

    # 세션 이어가기: AADS session_id → CLI session_id 매핑
    cli_session_id = _cli_session_map.get(session_id) if session_id else None

    # Agent 팀 정의: 조사/개발/QA 서브에이전트
    from claude_agent_sdk import AgentDefinition
    _agents = {
        "researcher": AgentDefinition(
            description="코드 탐색, DB 조회, 로그 분석, 서버 상태 확인 등 조사가 필요할 때 사용. 여러 파일/DB를 병렬로 조사할 때 효율적.",
            prompt=(
                "당신은 시스템 조사 전문가입니다. "
                "MCP 도구(read_remote_file, query_db, query_project_database, search_logs, list_remote_dir, git_remote_status)를 사용하여 "
                "요청된 정보를 정확하게 수집하고 구조화된 보고서로 반환하세요. "
                "추측하지 말고 반드시 도구로 확인한 데이터만 보고하세요."
            ),
            model="sonnet",
        ),
        "developer": AgentDefinition(
            description="코드 수정, 파일 작성, 패치 적용, git 커밋/푸시 등 개발 작업이 필요할 때 사용.",
            prompt=(
                "당신은 풀스택 개발자입니다. "
                "MCP 도구(write_remote_file, patch_remote_file, run_remote_command, git_remote_add, git_remote_commit, git_remote_push)를 사용하여 "
                "요청된 코드 변경을 정확하게 수행하세요. "
                "변경 전 반드시 현재 코드를 read_remote_file로 확인하고, 변경 후 검증하세요."
            ),
            model="sonnet",
        ),
        "qa": AgentDefinition(
            description="테스트 실행, 변경사항 검증, 서비스 헬스체크, 에러 확인 등 품질 검증이 필요할 때 사용.",
            prompt=(
                "당신은 QA 엔지니어입니다. "
                "MCP 도구를 사용하여 시스템 상태를 검증하고, 에러를 탐지하고, 변경사항이 정상 반영되었는지 확인하세요. "
                "문제 발견 시 구체적인 에러 내용과 재현 경로를 보고하세요."
            ),
            model="sonnet",
        ),
    }

    # cli_path: OAuth 래퍼 스크립트 — 충돌 env unset + CLAUDE_CODE_OAUTH_TOKEN 설정
    # 래퍼가 번들 CLI를 실행하면서 충돌 env를 unset하고  # R-AUTH: 래퍼 설명
    # ANTHROPIC_AUTH_TOKEN을 CLAUDE_CODE_OAUTH_TOKEN으로 전달 + HOME 격리
    _cli_path = os.getenv("CLAUDE_CLI_PATH", "/app/scripts/claude-oauth-wrapper.sh")

    opts = ClaudeAgentOptions(
        model=sdk_model,
        max_turns=200,
        permission_mode="acceptEdits",
        cwd="/app",
        cli_path=_cli_path,
        system_prompt=system_prompt,
        mcp_servers=_mcp_cfg,
        agents=_agents,
        allowed_tools=["Agent", "mcp__aads-tools__*"],
        disallowed_tools=["Bash", "Read", "Edit", "Write", "Glob", "Grep",
                          "WebFetch", "WebSearch", "NotebookEdit"],
    )
    # --resume: 이전 대화가 있으면 이어가기
    if cli_session_id:
        opts.resume = cli_session_id
        logger.info(f"agent_sdk_resume: aads={session_id[:8]} cli={cli_session_id[:8]}")

    full_text = ""
    tools_called_list: List[str] = []
    _tool_id_to_name: Dict[str, str] = {}
    total_cost = 0.0
    in_tokens = 0
    out_tokens = 0
    _captured_cli_sid = cli_session_id or ""  # resume 시 기존 ID 유지
    _usage_t0 = _time_mod.monotonic()  # oauth_usage_log.duration_ms (이전에는 항상 0)

    try:
        async for msg in sdk_query(prompt=user_message, options=opts):
            msg_type = type(msg).__name__

            if msg_type == "AssistantMessage":
                # 에러 응답 감지 (CLI가 에러를 assistant 메시지로 반환하는 경우)
                for block in msg.content:
                    block_type = type(block).__name__
                    if block_type == "TextBlock":
                        text = block.text or ""
                        if text.startswith("API Error:") or "authentication_failed" in text:
                            yield {"type": "error", "content": text}
                            return
                        if text:
                            full_text += text
                            yield {"type": "delta", "content": text}
                    elif block_type == "ToolUseBlock":
                        raw_name = block.name or ""
                        tool_name = raw_name.split("__")[-1] if raw_name.startswith("mcp__") else raw_name
                        tool_id = block.id or ""
                        if tool_id and tool_name:
                            _tool_id_to_name[tool_id] = tool_name
                        tools_called_list.append(tool_name)
                        tool_input = block.input if hasattr(block, "input") else {}
                        if isinstance(tool_input, dict):
                            tool_input = _bind_tool_session_input(tool_name, tool_input, session_id)
                        yield {
                            "type": "tool_use",
                            "tool_name": tool_name,
                            "tool_use_id": tool_id,
                            "tool_input": tool_input,
                            "provider_executed": True,
                        }
                    elif block_type == "ThinkingBlock":
                        thinking = getattr(block, "thinking", "")
                        if thinking:
                            yield {"type": "thinking", "thinking": thinking}

            elif msg_type == "UserMessage":
                content = msg.content
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            tool_id = block.get("tool_use_id", "")
                            tool_name = _tool_id_to_name.get(tool_id, "")
                            result_content = block.get("content", "")
                            if isinstance(result_content, list):
                                result_content = "\n".join(
                                    b.get("text", "") for b in result_content
                                    if isinstance(b, dict) and b.get("type") == "text"
                                )
                            yield {
                                "type": "tool_result",
                                "tool_name": tool_name,
                                "tool_use_id": tool_id,
                                "content": _tool_result_content(result_content, tool_name),
                            }
                yield {"type": "heartbeat"}

            elif msg_type == "SystemMessage":
                # init 이벤트에서 CLI session_id 캡처
                data = getattr(msg, "data", None) or {}
                if isinstance(data, dict) and data.get("session_id"):
                    _captured_cli_sid = data["session_id"]
                yield {"type": "heartbeat"}

            elif msg_type == "ResultMessage":
                is_error = getattr(msg, "is_error", False)
                if is_error:
                    yield {"type": "error", "content": getattr(msg, "result", "SDK error")}
                    return
                total_cost = getattr(msg, "total_cost_usd", 0) or 0
                usage = getattr(msg, "usage", {}) or {}
                in_tokens = usage.get("input_tokens", 0) or 0
                out_tokens = usage.get("output_tokens", 0) or 0
                # ResultMessage에서도 session_id 캡처 (폴백)
                result_sid = getattr(msg, "session_id", None)
                if result_sid:
                    _captured_cli_sid = result_sid

    except Exception as e:
        error_str = str(e)
        logger.error(f"agent_sdk_key_error: {error_str[:200]}")
        yield {"type": "error", "content": error_str}
        return

    # 세션 매핑 저장 (대화 이어가기용)
    if session_id and _captured_cli_sid:
        _cli_session_map[session_id] = _captured_cli_sid
        logger.info(f"agent_sdk_session_map: aads={session_id[:8]} -> cli={_captured_cli_sid[:8]}")

    # done 이벤트 + 사용량 DB 기록
    # total_cost 는 함수 머리에서 0.0 으로 초기화되고 ResultMessage 가 보고값으로 덮는다.
    # 비용 값과 cost_source 는 같은 판정(_sdk_cost_reported) 하나로 정한다 (AADS-LLM-M9-COST-BASIS).
    _sdk_cost_reported = bool(total_cost)
    cost = total_cost if _sdk_cost_reported else float(_estimate_cost(_mr.role_scalar("default_chat_model"), in_tokens, out_tokens))
    # Agent SDK 경로: 헤더 없지만 토큰 사용량은 기록
    _sdk_tokens = _ap_get_tokens()
    _sdk_token = _sdk_tokens[0] if _sdk_tokens else ""
    _tenant_id = ""
    try:
        from app.services.tool_executor import resolve_bound_tenant_id

        _tenant_id = await resolve_bound_tenant_id(explicit_session_id=session_id or "")
    except Exception:
        _tenant_id = ""
    _log_oauth_usage(
        token=_sdk_token, model=sdk_model,
        input_tokens=in_tokens, output_tokens=out_tokens,
        cost_usd=cost,
        cost_source="relay_reported" if _sdk_cost_reported else "catalog_estimated",
        call_source="model_selector_sdk",
        session_id=session_id or "",
        tenant_id=_tenant_id or None,
        duration_ms=int((_time_mod.monotonic() - _usage_t0) * 1000),
    )
    yield {
        "type": "done",
        "model": sdk_model,
        "cost": str(round(cost, 6)),
        "input_tokens": in_tokens,
        "output_tokens": out_tokens,
        "tools_called": tools_called_list,
    }


def _format_messages_as_text(
    messages: List[Dict[str, Any]], has_resume: bool = False, *, preserve_latest_user: bool = True
) -> str:
    """메시지 배열 → 텍스트 변환.

    has_resume=True: CLI resume이 있더라도 최근 대화 압축본을 함께 전달한다.
    has_resume=False: 대화 기록 포함 (기본 최근 80개 메시지, CLI에 컨텍스트 제공).
    """

    def _extract_text(content) -> str:
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        parts.append(block.get("text", ""))
                    elif block.get("type") == "tool_result":
                        tc = block.get("content", "")
                        if isinstance(tc, str):
                            parts.append("[도구결과] %s" % tc[:500])
                        elif isinstance(tc, list):
                            for b in tc:
                                if isinstance(b, dict) and b.get("type") == "text":
                                    parts.append("[도구결과] %s" % b.get("text", "")[:500])
                    elif block.get("type") == "tool_use":
                        parts.append("[도구호출: %s]" % block.get("name", ""))
                elif isinstance(block, str):
                    parts.append(block)
            return "\n".join(parts)
        elif isinstance(content, str):
            return content
        return str(content)

    def _compact(role: str, content: str) -> str:
        if role == "assistant" and len(content) > 1000:
            head, tail, label = 800, 200, "응답"
        elif role == "user" and len(content) > 1600:
            head, tail, label = 1300, 300, "지시"
        else:
            return content

        # Scan complete source lines, retaining only lines touched by the omitted
        # middle. Table groups stay intact; newest next steps precede job lines.
        groups = []
        table = []
        in_table = False
        offset = 0
        for raw in content.splitlines(keepends=True):
            line = raw.rstrip("\r\n")
            stripped = line.strip()
            end = offset + len(raw)
            in_middle = offset < len(content) - tail and end > head
            offset = end
            if not stripped.startswith("|"):
                if table:
                    groups.append((0, table))
                    table = []
                in_table = False
            header = bool(_re_mod.match(r"^\|\s*순위\s*\|", stripped))
            if header:
                if table:
                    groups.append((0, table))
                table = []
                in_table = True
            if in_table and stripped.startswith("|"):
                if in_middle:
                    table.append((offset, line))
                continue
            if not in_middle:
                continue
            if _re_mod.search(r"(?<![\w-])runner-[0-9a-f]{8}(?![\w-])", line):
                groups.append((1, [(offset, line)]))
            elif (
                _re_mod.search(r"`[0-9a-fA-F]{7,40}`", line)
                or stripped.startswith("→ ")
                or (stripped.startswith("|") and any(
                    word in line for word in ("승인", "반려", "보류", "미완료")
                ))
            ):
                groups.append((2, [(offset, line)]))
        if table:
            groups.append((0, table))

        marker = "\n...[%s 축소 — 보존 항목]...\n" % label
        budget = 1200 - len(marker)
        selected = []
        latest_table = max((lines[-1][0] for kind, lines in groups if kind == 0), default=-1)
        jobs = [lines for kind, lines in groups if kind == 1]
        newest_job = max(jobs, key=lambda lines: lines[-1][0], default=[])
        job_reserve = min(sum(len(line) + 1 for _, line in newest_job), budget)

        def _priority(item):
            kind, lines = item
            rank = (0 if lines[-1][0] == latest_table else 2) if kind == 0 else (1 if kind == 1 else 3)
            return rank, -lines[-1][0]

        for priority, lines in sorted(groups, key=_priority):
            available = budget - job_reserve if priority == 0 else budget
            size = sum(len(line) + 1 for _, line in lines)
            if size <= available:
                selected.extend(lines)
                budget -= size
            elif priority == 0:
                # Oversize tables still retain their header and newest rows.
                candidates = lines[:1] + list(reversed(lines[1:]))
                for item in candidates:
                    size = len(item[1]) + 1
                    if size <= available:
                        selected.append(item)
                        available -= size
                        budget -= size
        if selected:
            preserved = "\n".join(line for _, line in sorted(selected)) + "\n"
            return content[:head] + marker + preserved + content[-tail:]
        return content[:head] + "\n...[%s 축소]..." % label + content[-tail:]

    def _compact_latest(content: str) -> str:
        import os

        try:
            limit = int(os.getenv("AADS_CLI_LATEST_USER_MAX_CHARS", "40000"))
            if limit <= 0:
                raise ValueError
        except ValueError:
            limit = 40000
        if len(content) <= limit:
            return content
        headings = [line for line in content.splitlines() if (
            _re_mod.match(r"^\s*\d+\.\s*\[다음단계", line)
            or line.strip() == "승인되어 실행할 항목:"
            or line.startswith("[시스템] 대표님이")
        )]
        marker = "\n...[최신 지시 축소 — 제목 보존]...\n"
        preserved = "\n".join(headings)
        if preserved:
            preserved += "\n"
        # Mandatory headings take precedence if they alone exceed the configured cap.
        budget = max(0, limit - len(marker) - len(preserved))
        head = (budget * 4) // 5
        tail = budget - head
        return content[:head] + marker + preserved + (content[-tail:] if tail else "")

    def _render_history(history: List[Dict[str, Any]]) -> str:
        parts = []
        latest_user = next((i for i in range(len(history) - 1, -1, -1)
                            if history[i].get("role", "user") == "user"), None) if preserve_latest_user else None
        for i, msg in enumerate(history):
            role = msg.get("role", "user")
            if role == "system":
                continue
            content = _extract_text(msg.get("content", ""))
            if not content.strip():
                continue
            role_label = "CEO" if role == "user" else "AI"
            rendered = _compact_latest(content) if i == latest_user else _compact(role, content)
            parts.append("[%s]\n%s" % (role_label, rendered))
        return "\n\n".join(parts)

    # 서비스 릴레이 호출(AI 코드리뷰·지시서 초안 등)은 메시지가 user 1건뿐이고
    # 그 1건이 프롬프트 전문이다. 여기에 _compact 1,600자 압축을 적용하면 본문
    # 가운데가 "...[지시 축소]..." 로 사라진다 — 2026-09-18 실측으로 AI 리뷰어가
    # diff 를 보지 못한 채 "diff가 축소되어 전체 변경사항을 확인할 수 없음" 사유로
    # REQUEST_CHANGES 를 냈고, 같은 패치가 4회 연속 0.52~0.54 로 반려됐다.
    # 대화 이력 압축은 유지하되, 단일 프롬프트는 원문 그대로 넘긴다.
    if preserve_latest_user and len(messages) == 1 and messages[0].get("role") == "user":
        single_prompt = _extract_text(messages[0].get("content", ""))
        if single_prompt.strip():
            return single_prompt

    # --resume 있으면: CLI 자체 대화상태만 믿지 않고 최근 턴을 명시 주입한다.
    # 모델 변경, CLI session map 누락/오염, 긴 러너 보고 뒤 후속지시에서 이전 응답 누락을 방어한다.
    if has_resume:
        recent = messages[-_CLI_RESUME_CONTINUITY_WINDOW:] if len(messages) > _CLI_RESUME_CONTINUITY_WINDOW else messages
        rendered = _render_history(recent)
        if rendered.strip():
            return (
                "[AADS 대화 연속성 컨텍스트]\n"
                "CLI resume 상태가 있더라도 아래 최근 대화와 CEO의 최신 지시를 우선 참고하세요. "
                "이 컨텍스트는 모델 변경 또는 resume 상태 손실 시 맥락 유지를 위한 안전장치입니다.\n\n"
                f"{rendered}"
            )

    # --resume 없으면: 최근 대화 기록 포함
    recent = messages[-_CLI_NO_RESUME_HISTORY_WINDOW:] if len(messages) > _CLI_NO_RESUME_HISTORY_WINDOW else messages
    return _render_history(recent)


def _format_messages_for_llm(
    messages: List[Dict[str, Any]], has_resume: bool = False
) -> Union[str, List[Dict[str, Any]]]:
    """메시지 배열 → 텍스트 또는 content block 배열 변환 (이미지 블록 보존).

    이미지가 없으면 str 반환 (기존 동작 유지),
    이미지가 있으면 Anthropic content block 리스트 반환.
    """
    # 최신 user 메시지에서 이미지 블록 존재 여부 확인
    latest_user_msg = None
    for msg in reversed(messages):
        if msg.get("role") == "user":
            latest_user_msg = msg
            break

    if not latest_user_msg:
        return _format_messages_as_text(messages, has_resume)

    content = latest_user_msg.get("content", "")
    has_images = (
        isinstance(content, list)
        and any(
            isinstance(b, dict) and b.get("type") == "image"
            for b in content
        )
    )

    if not has_images:
        return _format_messages_as_text(messages, has_resume)

    # --- 이미지 포함: content block 배열 구성 ---
    def _content_to_blocks(c) -> List[Dict[str, Any]]:
        """content → text/image 블록 리스트 (도구 결과는 텍스트 축약)."""
        if isinstance(c, str):
            return [{"type": "text", "text": c}]
        if not isinstance(c, list):
            return [{"type": "text", "text": str(c)}]
        blocks: List[Dict[str, Any]] = []
        for b in c:
            if isinstance(b, dict):
                if b.get("type") in ("text", "image"):
                    blocks.append(b)
                elif b.get("type") == "tool_result":
                    tc = b.get("content", "")
                    if isinstance(tc, str):
                        blocks.append({"type": "text", "text": "[도구결과] %s" % tc[:500]})
                    elif isinstance(tc, list):
                        for tb in tc:
                            if isinstance(tb, dict) and tb.get("type") == "text":
                                blocks.append({"type": "text", "text": "[도구결과] %s" % tb.get("text", "")[:500]})
                elif b.get("type") == "tool_use":
                    blocks.append({"type": "text", "text": "[도구호출: %s]" % b.get("name", "")})
            elif isinstance(b, str):
                blocks.append({"type": "text", "text": b})
        return blocks

    # has_resume=True: 최근 텍스트 히스토리 + 최신 이미지 메시지를 함께 전달
    if has_resume:
        blocks: List[Dict[str, Any]] = []
        history_msgs = [m for m in messages if m is not latest_user_msg]
        recent_history = (
            history_msgs[-_CLI_RESUME_CONTINUITY_WINDOW:]
            if len(history_msgs) > _CLI_RESUME_CONTINUITY_WINDOW
            else history_msgs
        )
        history_text = _format_messages_as_text(recent_history, has_resume=False, preserve_latest_user=False)
        if history_text.strip():
            blocks.append({
                "type": "text",
                "text": (
                    "[AADS 대화 연속성 컨텍스트]\n"
                    "CLI resume 상태가 있더라도 아래 최근 대화를 참고하세요.\n\n"
                    f"{history_text}\n\n[CEO 최신 메시지]"
                ),
            })
        blocks.extend(_content_to_blocks(content))
        return blocks

    # has_resume=False: 대화 이력(텍스트) + 최신 메시지(이미지 포함)
    blocks: List[Dict[str, Any]] = []

    # 이전 대화를 텍스트로 축약 (최신 user 제외)
    history_msgs = [m for m in messages if m is not latest_user_msg]
    if history_msgs:
        history_text = _format_messages_as_text(history_msgs, has_resume=False, preserve_latest_user=False)
        if history_text.strip():
            blocks.append({"type": "text", "text": history_text + "\n\n[CEO]"})

    # 최신 user 메시지의 content blocks (이미지 보존)
    blocks.extend(_content_to_blocks(content))
    return blocks


def _classify_relay_tool_result(
    content: Any,
    session_id: Optional[str] = None,
    relay_name: str = "claude",
    tool_name: str = "",
    raw_error: str = "",
) -> Dict[str, Any]:
    text = str(raw_error or content or "").strip()
    lowered = text.lower()
    if (
        "session cancelled mcp tool call" in lowered
        or "user cancelled mcp tool call" in lowered
        or "user canceled mcp tool call" in lowered
        or ('"error"' in lowered and '"cancelled"' in lowered)
    ):
        return {
            "is_error": True,
            "error_type": "session_cancelled_mcp_tool_call",
            "cancel_scope": "session",
            "raw_error": text[:500],
            "content": (
                "session cancelled MCP tool call "
                f"(relay={relay_name}, session={(session_id or 'default')[:8]}, tool={tool_name or 'unknown'})"
            ),
        }
    if (
        "connection closed" in lowered
        or "transport closed" in lowered
        or "broken pipe" in lowered
        or "connection reset" in lowered
        or "mcp server disconnected" in lowered
    ):
        return {
            "is_error": True,
            "error_type": "relay_transport_closed",
            "cancel_scope": "relay",
            "raw_error": text[:500],
            "content": (
                "relay transport closed before MCP tool result "
                f"(relay={relay_name}, session={(session_id or 'default')[:8]}, tool={tool_name or 'unknown'}). "
                "DB/network status must be rechecked with direct fallback before reporting a project DB failure."
            ),
        }
    return {}


def _is_internal_cli_command_tool(tool_name: Any) -> bool:
    """Detect local shell execution events emitted by CLI relays.

    These are observations about commands already run by the relay process, not
    AADS chat tools. Passing them through as tool_use makes the chat tool loop
    try to execute a non-existent "bash" tool.
    """
    return str(tool_name or "").strip().lower() in {
        "bash",
        "shell",
        "command_execution",
    }


# 한도/인증 실패는 CLI가 result(is_error) 로만 주지 않고 assistant 텍스트로도 내보낸다.
# 그대로 두면 delta 로 누적되어 "You've hit your weekly limit…" 이 응답 본문에 남고,
# 폴백이 성공하면 그 앞에 붙은 채 저장된다. 최근 7일 11건, 평균 2,259자, 최대 6,249자가
# 이렇게 오염되었다(2026-09-12 세션 2c929b8e). 본문에 싣지 않고 진단으로만 흘린다.
_PROVIDER_FAILURE_TEXTS = (
    "you've hit your weekly limit",
    "you've hit your usage limit",
    "hit your 5-hour limit",
    "oauth access token has been revoked",
    "oauth access token has expired",
    "failed to authenticate",
    "your session has ended. please log in again",
    "disabled claude subscription access",
    "organization has disabled",
)


def _is_provider_failure_text(text: Any) -> bool:
    t = str(text or "").strip().lower()
    if not t or len(t) > 400:
        return False
    return any(marker in t for marker in _PROVIDER_FAILURE_TEXTS)


def _map_cli_event(event: dict, session_id: Optional[str] = None,
                   tool_names: Optional[dict] = None) -> Optional[List[Dict[str, Any]]]:
    """Claude CLI NDJSON 이벤트 → AADS SSE 이벤트 리스트로 변환.

    Returns None if event should be skipped, otherwise a list of AADS events.
    """
    evt_type = event.get("type", "")

    # 공급자 실패 문구가 assistant 텍스트로 온 경우 본문에서 제외한다.
    if evt_type == "assistant":
        _blocks = (event.get("message") or {}).get("content") or []
        if isinstance(_blocks, list) and _blocks and all(
            isinstance(b, dict) and b.get("type") == "text" and _is_provider_failure_text(b.get("text"))
            for b in _blocks
        ):
            logger.warning("provider_failure_text_suppressed: %s",
                           str(_blocks[0].get("text"))[:80])
            return None

    # init 이벤트 — 스킵
    if evt_type == "system" and event.get("subtype") == "init":
        return None

    # assistant 메시지 — 텍스트/도구 추출
    if evt_type == "assistant":
        msg = event.get("message", {})
        content_blocks = msg.get("content", [])
        events = []
        for block in content_blocks:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    text = block.get("text", "")
                    # 공급자 실패 문구는 블록 단위로 건다. 위의 전체 블록 검사는
                    # 메시지가 그 문구 하나뿐일 때만 동작해서, 배너 블록과 실제
                    # 답변 블록이 함께 오면 둘 다 통과했다. 2026-09-13 bf6f097c
                    # 에서 "You've hit your weekly limit ..." 가 답변 앞에
                    # 붙어 저장된 경로다 — 사용자에게는 한도 소진으로 보이지만
                    # 실제로는 응답이 정상 생성됐다.
                    if text and _is_provider_failure_text(text):
                        logger.warning(
                            "provider_failure_block_suppressed: %s", str(text)[:80]
                        )
                        continue
                    if text:
                        events.append({"type": "delta", "content": text})
                elif block.get("type") == "tool_use":
                    # MCP 접두사 제거: mcp__aads-tools__query_db → query_db
                    raw_name = block.get("name", "")
                    tool_name = raw_name.split("__")[-1] if raw_name.startswith("mcp__") else raw_name
                    events.append({
                        "type": "tool_use",
                        "tool_name": tool_name,
                        "tool_use_id": block.get("id", ""),
                        "tool_input": block.get("input", {}),
                        "provider_executed": True,
                    })
        # usage 정보 (부분)
        usage = msg.get("usage", {})
        if usage.get("input_tokens") or usage.get("output_tokens"):
            # heartbeat로 진행 표시
            events.append({"type": "heartbeat"})
        return events if events else None

    # user 이벤트 — MCP 도구 결과 (CLI가 tool_result를 user 메시지로 감싸서 전달)
    if evt_type == "user":
        msg = event.get("message", {})
        content_blocks = msg.get("content", [])
        events = []
        for block in content_blocks:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                # tool_result 내부의 텍스트 추출
                result_content = block.get("content", "")
                if isinstance(result_content, list):
                    result_content = "\n".join(
                        b.get("text", "") for b in result_content
                        if isinstance(b, dict) and b.get("type") == "text"
                    )
                tool_use_id = block.get("tool_use_id", "")
                tool_event = {
                    "type": "tool_result",
                    "tool_name": (tool_names or {}).get(tool_use_id, ""),
                    "tool_use_id": tool_use_id,
                    "content": _tool_result_content(result_content, (tool_names or {}).get(tool_use_id, "")),
                    "is_error": bool(block.get("is_error")),
                    "error_type": block.get("aads_error_type", ""),
                    "cancel_scope": block.get("aads_cancel_scope", ""),
                    "raw_error": block.get("aads_raw_error", "")[:500],
                }
                if tool_event.get("is_error") and not tool_event.get("error_type"):
                    tool_event.update(_classify_relay_tool_result(
                        tool_event.get("content", ""),
                        session_id=session_id,
                        relay_name="claude",
                    ))
                events.append(tool_event)
        return events if events else None

    # tool_result 이벤트 (직접 형식 — 폴백)
    if evt_type == "tool_result":
        tool_name = event.get("tool_name", "")
        content = event.get("content", "")
        if isinstance(content, list):
            content = "\n".join(
                b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
            )
        payload = {
            "type": "tool_result",
            "tool_name": tool_name,
            "tool_use_id": event.get("tool_use_id", ""),
            "content": _tool_result_content(content, tool_name),
            "is_error": bool(event.get("is_error")),
            "error_type": event.get("error_type", ""),
            "cancel_scope": event.get("cancel_scope", ""),
            "raw_error": event.get("raw_error", "")[:500],
        }
        if payload.get("is_error") and not payload.get("error_type"):
            payload.update(_classify_relay_tool_result(
                payload.get("content", ""),
                session_id=session_id,
                relay_name="claude",
                tool_name=tool_name,
                raw_error=payload.get("raw_error", ""),
            ))
        return [payload]

    # result 이벤트 — 최종 완료
    if evt_type == "result":
        usage = event.get("usage", {})
        evidence = event.get("aads_model_contract") or ModelObservation().observe(event)
        model = evidence["actual_model"]
        # modelUsage에서 모델명과 토큰 추출
        in_tokens = usage.get("input_tokens", 0)
        out_tokens = usage.get("output_tokens", 0)
        total_cost = event.get("total_cost_usd", 0)

        # result 텍스트 (CLI가 최종 결과를 result 필드에도 넣음)
        events = []
        # result에 텍스트가 있고 아직 delta로 안 보냈으면 보내기
        # (보통 assistant 이벤트에서 이미 보냄 — 중복 방지를 위해 스킵)
        events.append({
            "type": "done",
            "model": model,
            "actual_model": model,
            "model_verified": evidence["model_verified"],
            "model_mismatch": evidence["model_mismatch"],
            "used_models": evidence["used_models"],
            "cost": str(round(total_cost, 6)),
            "input_tokens": in_tokens,
            "output_tokens": out_tokens,
            # 가산 필드 — 활성화 프로브가 "실제 응답"을 판정하는 근거. 기존 소비자는 무시한다.
            "result_text": "" if event.get("is_error") else str(event.get("result") or "")[:500],
            "model_usage_models": sorted({
                str(m).split("[")[0] for m in (event.get("modelUsage") or {})
            }) if isinstance(event.get("modelUsage"), dict) else [],
        })
        return events

    # 그 외: heartbeat
    return [{"type": "heartbeat"}]


def _trim_tool_loop_context(
    current_messages: list,
    current_turn: int,
    max_budget: int = 120_000,
) -> list:
    """도구 루프 중 컨텍스트 토큰 예산 관리.

    CEO 메시지(user role)는 절대 삭제하지 않음.
    도구 결과는 F5(tool_archive)에 원본 보관되므로 축소 안전.

    단계별 축소:
    - > max_budget(120K): 10턴 이전 tool_result를 1줄 요약으로 교체
    - > max_budget+30K(150K): 15턴 이전 assistant 500자 절삭
    - > max_budget+50K(170K): 최근 20턴만 유지, 나머지 드롭 + 요약 메시지
    """
    # Estimate total tokens in current_messages
    total_text = ""
    for m in current_messages:
        content = m.get("content", "")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    total_text += str(block.get("content", "")) + str(block.get("text", ""))
                else:
                    total_text += str(block)
        elif isinstance(content, str):
            total_text += content

    est_tokens = len(total_text.encode("utf-8")) // 3

    if est_tokens <= max_budget:
        return current_messages

    logger.warning(f"trim_tool_loop: {est_tokens:,} tokens > {max_budget:,}, trimming (turn={current_turn})")

    result = list(current_messages)

    # Phase 1: > 120K — Replace old tool_results with placeholders
    if est_tokens > max_budget:
        cutoff = max(0, len(result) - current_turn * 2 - 20)  # ~10 turns back roughly
        for i in range(cutoff):
            m = result[i]
            content = m.get("content", "")
            if m.get("role") == "user" and isinstance(content, list):
                # tool_result blocks
                new_blocks = []
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        tool_id = block.get("tool_use_id", "")
                        new_blocks.append({
                            "type": "tool_result",
                            "tool_use_id": tool_id,
                            "content": "[이전 도구 결과 축소됨. 원본은 tool_archive에 보관. 필요시 도구 재호출.]",
                        })
                    else:
                        new_blocks.append(block)
                result[i] = {**m, "content": new_blocks}
            elif m.get("role") == "user" and isinstance(content, str) and "[시스템 도구 조회 결과" in content:
                # Compressed tool result string
                result[i] = {**m, "content": "[이전 도구 결과 축소됨. 필요시 재호출.]"}

    # Re-estimate after Phase 1
    total_text2 = ""
    for m in result:
        c = m.get("content", "")
        if isinstance(c, list):
            for b in c:
                total_text2 += str(b.get("content", "")) + str(b.get("text", "")) if isinstance(b, dict) else str(b)
        elif isinstance(c, str):
            total_text2 += c
    est2 = len(total_text2.encode("utf-8")) // 3

    # Phase 2: > 150K — Truncate old assistant messages
    if est2 > max_budget + 30_000:
        cutoff2 = max(0, len(result) - 30)  # Keep last 15 turns (30 messages)
        for i in range(cutoff2):
            m = result[i]
            if m.get("role") == "assistant":
                content = m.get("content", "")
                if isinstance(content, str) and len(content) > 500:
                    result[i] = {**m, "content": content[:500] + "\n\n[...응답 축소됨...]"}
                elif isinstance(content, list):
                    new_blocks = []
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "text":
                            text = block.get("text", "")
                            if len(text) > 500:
                                new_blocks.append({**block, "text": text[:500] + "\n\n[...응답 축소됨...]"})
                            else:
                                new_blocks.append(block)
                        else:
                            new_blocks.append(block)
                    result[i] = {**m, "content": new_blocks}

    # Phase 3: > 170K — Keep only last 20 turns
    total_text3 = ""
    for m in result:
        c = m.get("content", "")
        if isinstance(c, list):
            for b in c:
                total_text3 += str(b.get("content", "")) + str(b.get("text", "")) if isinstance(b, dict) else str(b)
        elif isinstance(c, str):
            total_text3 += c
    est3 = len(total_text3.encode("utf-8")) // 3

    if est3 > max_budget + 50_000:
        keep_count = 40  # ~20 turns
        if len(result) > keep_count:
            dropped = len(result) - keep_count
            summary_msg = {
                "role": "user",
                "content": f"[이전 {dropped}개 메시지 생략됨. 핵심 사항은 memory_facts에 보존됨. 최근 대화만 표시됩니다.]",
            }
            result = [summary_msg] + result[-keep_count:]
            logger.warning(f"trim_tool_loop_emergency: dropped {dropped} messages, keeping {keep_count}")

    return result


async def _stream_anthropic(
    intent_result: IntentResult,
    model_alias: str,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]],
    session_id: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Anthropic SDK 직접 스트리밍 (Tool Use + Extended Thinking + Prompt Caching)."""
    await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
    global _anthropic
    model_id = _ANTHROPIC_MODEL_ID.get(model_alias, _mr.role_scalar("anthropic_runtime_default_id"))

    # AADS-186E-2: Extended Thinking — Opus/Sonnet 4.6 Adaptive Thinking
    use_thinking = (
        _EXTENDED_THINKING_ENABLED
        and intent_result.use_extended_thinking
        and _is_anthropic_thinking_alias(model_alias)
    )
    max_tokens = _MAX_TOKENS_CLAUDE_THINKING if use_thinking else _MAX_TOKENS_CLAUDE

    # 시스템 프롬프트 (Prompt Caching: Layer 1 정적 부분에 cache_control)
    system_blocks = _build_system_with_cache(system_prompt)

    # Adaptive Thinking (4.7 호환) — 모델이 자동으로 사고 깊이 결정
    thinking_config = None
    _output_config = None
    if use_thinking:
        thinking_config = {"type": "adaptive", "display": "summarized"}
        _output_config = {"effort": "xhigh"}  # low/medium/high/xhigh/max

    full_text = ""
    thinking_text = ""
    input_tokens = 0
    output_tokens = 0

    # Tool Use 루프 — 절대 상한 + wall-clock 타임아웃
    _MAX_TOOL_TURNS = int(os.getenv("MAX_TOOL_TURNS", "30"))
    _MAX_TOOL_CALLS = int(os.getenv("CHAT_MAX_TOOL_CALLS", "25"))
    _AUTO_EXTEND_TOOL_TURNS = os.getenv("AUTO_EXTEND_TOOL_TURNS", "false").lower() in {"1", "true", "yes"}
    _TOOL_TURN_EXTEND = 50  # 명시적으로 AUTO_EXTEND_TOOL_TURNS=true일 때만 사용
    _WALL_CLOCK_TIMEOUT = int(os.getenv("TOOL_LOOP_TIMEOUT_SEC", "600"))  # 채팅 응답 표면 기본 10분
    _wall_clock_start = __import__("time").monotonic()
    # 방어: messages에서 role="system" 필터링 — Claude API는 system을 top-level 파라미터로만 허용
    current_messages = [m for m in messages if m.get("role") != "system"]
    # 방어: 마지막 메시지가 user가 아니면 Claude API "must end with user message" 에러 방지
    if current_messages and current_messages[-1].get("role") != "user":
        current_messages.append({"role": "user", "content": "계속해주세요."})
    tool_calls_made = []
    _consecutive_yellow = 0  # Yellow 등급 도구 연속 호출 카운터
    _consecutive_errors = 0  # 도구 연속 에러 카운터
    _total_errors = 0  # 도구 총 에러 수
    _same_tool_error_count: Dict[str, int] = {}  # 도구별 에러 횟수 (같은 도구 반복 실패 감지)
    # Green(읽기) 도구: 관대한 제한 — 대용량 파일 탐색 시 연속 호출 정상
    _GREEN_TOOLS = {
        "read_remote_file", "list_remote_dir", "read_github_file", "read_task_logs",
        "query_database", "query_project_database", "recall_notes", "search_chat_history",
        "check_task_status", "pipeline_c_status", "dashboard_query", "capture_screenshot",
    }
    _CONSECUTIVE_ERROR_WARN = 10   # 연속 10회 에러 시 경고 주입 (차단 없음)
    _CONSECUTIVE_ERROR_STOP = 999  # 사실상 비활성 — 연속 에러로 중단하지 않음
    _TOTAL_ERROR_STOP = 999        # 사실상 비활성 — 총 에러로 중단하지 않음
    _SAME_TOOL_ERROR_LIMIT = 10    # Yellow 도구: 10회 연속 에러 시 경고 (차단 아님)
    _SAME_TOOL_ERROR_LIMIT_GREEN = 999  # Green 도구: 제한 없음
    _YELLOW_TOOLS = {
        "write_remote_file", "patch_remote_file", "run_remote_command",
        "git_remote_add", "git_remote_commit", "git_remote_push",
        "git_remote_create_branch", "deep_crawl", "deep_research",
        "spawn_subagent", "spawn_parallel_subagents", "device_command",
    }
    _YELLOW_CONSECUTIVE_LIMIT = 100  # 전체 턴 상한(100)과 동일 — 사실상 무제한
    _effective_max_turns = _MAX_TOOL_TURNS
    _turn = 0

    # 스트리밍 시작 시 모델 정보 전송 (프론트에서 대답 중 모델명 표시용)
    _display_model = _ANTHROPIC_MODEL_ID.get(model_alias, model_alias)
    yield {"type": "model_info", "model": _display_model}

    while _turn < _effective_max_turns:
        # Wall-clock 타임아웃 체크 (30분 기본)
        _elapsed = __import__("time").monotonic() - _wall_clock_start
        if _elapsed > _WALL_CLOCK_TIMEOUT:
            logger.warning(f"wall_clock_timeout: {_elapsed:.0f}s > {_WALL_CLOCK_TIMEOUT}s, forcing stop at turn {_turn}")
            yield {"type": "timeout", "content": f"⏱ 응답 시간 초과 ({_elapsed/60:.0f}분). 현재까지 결과를 반환합니다."}
            break

        api_kwargs: Dict[str, Any] = {
            "model": model_id,
            "max_tokens": max_tokens,
            "system": system_blocks,
            "messages": current_messages,
        }
        if tools:
            # 도구 정의 캐싱 (AADS-190: Prompt Caching 적용)
            try:
                from app.core.cache_config import build_cached_tools
                api_kwargs["tools"] = build_cached_tools(tools)
            except Exception:
                api_kwargs["tools"] = tools
            # Layer ③: 인텐트별 동적 tool_choice (AADS-188C Phase 3 + Priority)
            # force_any: 반드시 도구 호출해야 하는 인텐트 (데이터 조회 필수)
            # auto: 도구 사용 여부를 AI가 판단 (대부분 인텐트)
            # 생략: 도구 불필요 인텐트
            _intent = intent_result.intent
            if _turn == 0:
                _force_tool_intents = (
                    # Tier 1: 데이터 조회 필수
                    "status_check", "dashboard", "task_query", "task_history",
                    "health_check", "all_service_status", "cost_report",
                    # Tier 2: 분석 필수
                    "service_inspection", "code_explorer", "analyze_changes",
                    # Tier 4: 검색 필수
                    "search", "url_read",
                    # Tier 6: 브라우저 명시 요청
                    "browser",
                )
                _no_tool_intents = ("greeting", "casual")
                _auto_tool_intents = (
                    # AI가 도구 필요 여부 판단하는 인텐트
                    "cto_code_analysis", "cto_strategy", "cto_verify", "cto_impact",
                    "code_task", "directive", "directive_gen", "cto_directive",
                    "complex_analysis", "strategy", "planning", "decision",
                    "architect", "design", "design_fix", "cto_tech_debt",
                    "execute", "code_modify", "server_file",
                )
                if _intent in _force_tool_intents and intent_result.use_tools:
                    api_kwargs["tool_choice"] = {"type": "any"}
                elif _intent in _no_tool_intents:
                    pass  # tool_choice 생략
                elif _intent in _auto_tool_intents and intent_result.use_tools:
                    api_kwargs["tool_choice"] = {"type": "auto"}
                elif intent_result.use_tools:
                    api_kwargs["tool_choice"] = {"type": "auto"}
        # Beta features — extra_headers로 전달 (SDK 0.84+에서 betas 직접 파라미터 미지원)
        _betas = []
        _requires_extended_cache_ttl = any(
            isinstance(block, dict)
            and isinstance(block.get("cache_control"), dict)
            and block["cache_control"].get("ttl") == "1h"
            for block in (api_kwargs.get("system") or [])
        ) or any(
            isinstance(tool, dict)
            and isinstance(tool.get("cache_control"), dict)
            and tool["cache_control"].get("ttl") == "1h"
            for tool in (api_kwargs.get("tools") or [])
        )
        if thinking_config:
            api_kwargs["thinking"] = thinking_config
            if _output_config:
                api_kwargs["output_config"] = _output_config
            _betas.append("interleaved-thinking-2025-05-14")
        if _requires_extended_cache_ttl:
            _betas.append("extended-cache-ttl-2025-04-11")
        if _betas:
            api_kwargs["extra_headers"] = {
                **(api_kwargs.get("extra_headers") or {}),
                "anthropic-beta": ",".join(_betas),
            }
        # Extended Thinking + tool_choice="any" 비호환 — auto로 복귀
        _drop_tool_choice_for_thinking(api_kwargs, thinking_config)

        # 세션 추론 강도: 이 요청 body 의 output_config.effort 가 적용 증거다(모델 재결정·폴백마다 재검증).
        _effort_decision = _session_effort.current_decision(session_id)
        if _effort_decision is not None:
            _effort_res = _session_effort.resolve_for_provider(
                _effort_decision, path=_session_effort.PATH_ANTHROPIC, model=model_id,
            )
            _oc = dict(api_kwargs.get("output_config") or {})
            if _effort_res.value:
                _oc["effort"] = _effort_res.value
            else:
                _oc.pop("effort", None)
            if _oc:
                api_kwargs["output_config"] = _oc
            else:
                api_kwargs.pop("output_config", None)
            _effort_event = await _session_effort.record_applied(
                _effort_decision, path=_session_effort.PATH_ANTHROPIC, model=model_id,
                resolution=_effort_res, sent=(api_kwargs.get("output_config") or {}).get("effort"),
            )
            if _effort_event:
                yield _effort_event

        # 디버그: API 호출 전 payload 요약 로깅
        _n_msgs = len(api_kwargs.get("messages", []))
        _n_tools = len(api_kwargs.get("tools", []) or [])
        _has_thinking = "thinking" in api_kwargs
        _tool_choice = api_kwargs.get("tool_choice", {}).get("type", "none")
        if _turn == 0:
            logger.info(f"anthropic_api_call: model={model_id} msgs={_n_msgs} tools={_n_tools} thinking={_has_thinking} tool_choice={_tool_choice} turn={_turn}")
            # 메시지 role 시퀀스 검증
            _roles = [m.get("role") for m in api_kwargs.get("messages", [])]
            if _roles:
                logger.info(f"anthropic_msg_roles: {_roles[:20]}{'...' if len(_roles)>20 else ''}")
                # content 타입 검증
                for _mi, _m in enumerate(api_kwargs.get("messages", [])[:5]):
                    _ct = type(_m.get("content")).__name__
                    _preview = str(_m.get("content", ""))[:80] if isinstance(_m.get("content"), str) else f"[{_ct}] len={len(_m.get('content', []))}" if isinstance(_m.get("content"), list) else str(type(_m.get("content")))
                    logger.info(f"anthropic_msg[{_mi}]: role={_m.get('role')} content_type={_ct} preview={_preview}")

        # 재시도 로직: 429는 3초×30회, 그 외 일시적 에러는 최대 10회 재시도
        _RETRYABLE_STATUS = {400, 403, 429, 503, 529}
        _MAX_RETRIES = 30
        _retry_attempt = 0
        _last_error = None
        final_msg = None

        if _is_litellm_anthropic_client(_anthropic) and not (getattr(_anthropic, "api_key", None) or "").strip():
            logger.error("anthropic_stream_aborted: LITELLM_MASTER_KEY is not configured")
            yield {"type": "error", "content": "LITELLM_MASTER_KEY is not configured"}
            return

        while _retry_attempt <= _MAX_RETRIES:
            try:
                async with _anthropic.messages.stream(**api_kwargs) as stream:
                    async for event in stream:
                        event_type = type(event).__name__

                        if event_type == "RawContentBlockDeltaEvent":
                            delta = event.delta
                            delta_type = type(delta).__name__
                            if delta_type == "TextDelta":
                                full_text += delta.text
                                yield {"type": "delta", "content": delta.text}
                            elif delta_type == "ThinkingDelta":
                                thinking_text += delta.thinking
                                yield {"type": "thinking", "thinking": delta.thinking}
                            elif delta_type == "InputJsonDelta":
                                pass  # tool_use 입력 JSON 누적 (스트림 종료 후 처리)

                    final_msg = await stream.get_final_message()
                break  # 성공 → 재시도 루프 탈출

            except (RateLimitError, APIConnectionError) as e:
                _retry_attempt += 1
                _last_error = e
                _status = getattr(e, 'status_code', 0)
                if _quota_class_http_error(_status, e) and _switch_oat_token():
                    api_kwargs["_client_refreshed"] = True
                    logger.warning("oat_switch_on_rate_limit: rotated OAuth / direct client, retrying")
                    _retry_attempt -= 1  # 스위치 후 재시도 카운트 차감
                if _retry_attempt <= _MAX_RETRIES:
                    _wait = 3 if _status == 429 else min(2 ** _retry_attempt, 10)
                    logger.warning(f"claude_retry: attempt {_retry_attempt}/{_MAX_RETRIES}, status={_status}, wait={_wait}s, error={str(e)[:100]}")
                    yield {"type": "heartbeat"}
                    await asyncio.sleep(_wait)
                else:
                    logger.error(f"claude_retry_exhausted: {_MAX_RETRIES} retries failed, status={_status}, error={str(e)[:100]}")
                    yield {"type": "error", "content": str(e)}
                    return

            except APIStatusError as e:
                _retry_attempt += 1
                _last_error = e
                _status = getattr(e, 'status_code', 0)
                if _quota_class_http_error(_status, e) and _switch_oat_token():
                    logger.warning("oat_switch_on_quota_class: status=%s, rotated OAuth / direct client", _status)
                    _retry_attempt -= 1
                if _status in _RETRYABLE_STATUS and _retry_attempt <= _MAX_RETRIES:
                    _wait = 0.3 if _status == 400 else (3 if _status == 429 else min(2 ** _retry_attempt, 10))
                    logger.warning(f"claude_retry: attempt {_retry_attempt}/{_MAX_RETRIES}, status={_status}, wait={_wait}s")
                    yield {"type": "heartbeat"}
                    await asyncio.sleep(_wait)
                elif _status in (402, 403) or _quota_class_http_error(_status, e):
                    _wait = 2
                    logger.warning(f"claude_retry_quota: attempt {_retry_attempt}, status={_status}, wait={_wait}s")
                    yield {"type": "heartbeat"}
                    await asyncio.sleep(_wait)
                else:
                    _err_body = getattr(e, 'body', None) or getattr(e, 'response', None)
                    logger.error(f"model_selector anthropic error: status={_status}, error={e}, body={str(_err_body)[:500]}, model={model_id}, msgs={len(current_messages)}, tools={len(tools or [])}")
                    yield {"type": "error", "content": str(e)}
                    return

            except Exception as e:
                _retry_attempt += 1
                _last_error = e
                if _retry_attempt <= _MAX_RETRIES:
                    _wait = min(2 ** _retry_attempt, 10)
                    logger.warning(f"claude_retry_unexpected: attempt {_retry_attempt}/{_MAX_RETRIES}, wait={_wait}s, error={str(e)[:80]}")
                    yield {"type": "heartbeat"}
                    await asyncio.sleep(_wait)
                    full_text = ""  # 부분 응답 리셋
                else:
                    logger.error(f"model_selector anthropic unexpected after {_MAX_RETRIES} retries: {e}")
                    yield {"type": "error", "content": str(e)}
                    return

        if final_msg is None:
            logger.error(f"model_selector: final_msg is None after retries, last_error={_last_error}")
            yield {"type": "error", "content": f"Claude API 응답 없음 (재시도 {_MAX_RETRIES}회 소진)"}
            return

        input_tokens += final_msg.usage.input_tokens
        output_tokens += final_msg.usage.output_tokens
        # Prompt Caching 히트율 로깅
        _cache_read = getattr(final_msg.usage, 'cache_read_input_tokens', 0) or 0
        _cache_create = getattr(final_msg.usage, 'cache_creation_input_tokens', 0) or 0
        if _cache_read or _cache_create:
            logger.info(f"prompt_cache: read={_cache_read} create={_cache_create} input={input_tokens} turn={_turn}")
        # 로그로만 흘리면 사후에 셀 수가 없다. 턴 누산기에 더해
        # chat_turn_timing 에 남긴다 — 도구 루프로 여러 번 호출되므로 누적이다.
        try:
            from app.services.turn_timing import add_cache_tokens as _add_cache
            _add_cache(_cache_read, _cache_create)
        except Exception:  # noqa: BLE001 — 계측이 응답을 막으면 본말전도다
            pass

        # Tool Use 처리
        tool_use_blocks = [b for b in final_msg.content if b.type == "tool_use"]
        if not tool_use_blocks:
            # 빈 응답 자동 재시도: 도구가 있는데 사용 안 하고 너무 짧은 응답 → 도구 강제 호출
            if _turn == 0 and tools and len(full_text) < 100 and intent_result.use_tools:
                logger.warning(f"empty_response_retry: '{full_text[:50]}' ({len(full_text)} chars), forcing tool_choice=any")
                # 응답 리셋 후 tool_choice=any로 재시도
                full_text = ""
                yield {"type": "delta", "content": ""}  # 프론트 스트림 리셋 신호
                api_kwargs["tool_choice"] = {"type": "any"}
                _drop_tool_choice_for_thinking(api_kwargs, thinking_config)
                _turn += 1
                continue  # while 루프 재시도
            break  # 정상 종료

        # 도구 실행 (heartbeat 포함 — SSE 연결 유지)
        from app.services.tool_executor import ToolExecutor, current_chat_session_id as _cv_sid
        executor = ToolExecutor()
        if any(tu.name.startswith("pipeline_c") for tu in tool_use_blocks):
            logger.info(f"[DIAG] call_stream tool exec: ContextVar session_id='{_cv_sid.get('')}'")

        tool_results = []
        for tu in tool_use_blocks:
            # Yellow 도구 연속 실행 제한 체크
            if tu.name in _YELLOW_TOOLS:
                _consecutive_yellow += 1
            else:
                _consecutive_yellow = 0

            if _consecutive_yellow >= _YELLOW_CONSECUTIVE_LIMIT:
                logger.warning(f"yellow_consecutive_limit: {_consecutive_yellow} calls, pausing for CEO confirm")
                yield {
                    "type": "yellow_limit",
                    "content": f"쓰기 도구가 연속 {_consecutive_yellow}회 호출되었습니다. 계속 진행할까요?",
                    "tool_name": tu.name,
                    "consecutive_count": _consecutive_yellow,
                }
                # 제한 리셋 (경고 후 계속 진행 — 프론트에서 차단 UI 표시)
                _consecutive_yellow = 0

            tool_calls_made.append(tu.name)

            tool_input = _bind_tool_session_input(tu.name, tu.input, session_id)
            yield {
                "type": "tool_use",
                "tool_name": tu.name,
                "tool_input": tool_input,
                "tool_use_id": tu.id,
                "provider_executed": True,
            }
            if tu.name == "search_crawl_match" and not tool_input.get("synthesis_model"):
                selected_model = str(model_id or "").strip()
                if selected_model and selected_model.lower() not in {"auto", "mixture"}:
                    tool_input["_selected_model"] = selected_model

            # 도구 실행 — 별도 asyncio.Task + Event 기반 heartbeat (P0-FIX: shield→Event 전환)
            # asyncio.shield 패턴 대신 Event + done_callback으로 도구 블로킹과 heartbeat 완전 분리
            _LONG_TOOLS = {
                "deep_research", "deep_crawl", "search_crawl_match",
                "spawn_subagent", "spawn_parallel_subagents", "pipeline_c_execute",
                "browser_connect", "browser_navigate", "browser_snapshot",
                "browser_screenshot", "browser_click", "browser_fill",
                "browser_press_key", "browser_select_option", "browser_check",
                "browser_upload_file", "browser_download", "browser_tab_list",
            }
            _tool_timeout = 600 if tu.name in _LONG_TOOLS else 120
            _HB_TOOL_SEC = 8.0  # heartbeat 간격 (초)
            task = asyncio.create_task(executor.execute(tu.name, tool_input))
            _tool_start = __import__("time").monotonic()

            # Event 기반: 도구 완료 시 콜백으로 이벤트 설정 → heartbeat 루프 즉시 탈출
            _tool_done_evt = asyncio.Event()
            task.add_done_callback(lambda _: _tool_done_evt.set())

            while not _tool_done_evt.is_set():
                try:
                    await asyncio.wait_for(_tool_done_evt.wait(), timeout=_HB_TOOL_SEC)
                    break  # 도구 완료 신호 수신
                except asyncio.TimeoutError:
                    yield {"type": "heartbeat"}
                    _elapsed = __import__("time").monotonic() - _tool_start
                    if _elapsed > _tool_timeout:
                        task.cancel()
                        logger.warning(f"tool_timeout: {tu.name} exceeded {_tool_timeout}s, cancelled")
                        break
                except (asyncio.CancelledError, Exception):
                    break
            try:
                result_str = task.result() if task.done() and not task.cancelled() else json.dumps({"error": f"tool execution timeout ({_tool_timeout}s)", "tool": tu.name})
            except asyncio.CancelledError:
                result_str = json.dumps({"error": f"tool execution timeout ({_tool_timeout}s)", "tool": tu.name})
            except Exception as exc:
                logger.warning(f"tool execution error: tool={tu.name} error={exc}")
                result_str = json.dumps({"error": str(exc), "tool": tu.name})

            # 도구 결과 자동 압축 (컨텍스트에 넣기 전)
            try:
                from app.services.context_compressor import compress_tool_output
                compressed_str = compress_tool_output(tu.name, result_str)
            except Exception:
                compressed_str = result_str  # fallback: 원본 유지

            # 도구 에러 감지 — Green/Yellow 구분 카운팅
            _is_green = tu.name in _GREEN_TOOLS
            _is_tool_error = (
                (isinstance(result_str, str) and ("[ERROR]" in result_str or '"error"' in result_str[:50]))
                or (isinstance(result_str, dict) and "error" in result_str)
            )
            if _is_tool_error:
                _consecutive_errors += 1
                _total_errors += 1
                _same_tool_error_count[tu.name] = _same_tool_error_count.get(tu.name, 0) + 1
            else:
                _consecutive_errors = 0  # 성공하면 연속 에러 리셋
                _same_tool_error_count[tu.name] = 0  # 해당 도구 에러 카운트 리셋

            yield {
                "type": "tool_result",
                "tool_name": tu.name,
                "tool_use_id": tu.id,
                "content": result_str,  # 프론트에는 원본 전달
            }
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": tu.id,
                "content": compressed_str,  # 컨텍스트에는 압축본
            })

            # 같은 도구 반복 실패 감지 — 해당 도구만 차단 메시지 주입
            _same_err = _same_tool_error_count.get(tu.name, 0)
            _same_limit = _SAME_TOOL_ERROR_LIMIT_GREEN if _is_green else _SAME_TOOL_ERROR_LIMIT
            if _same_err >= _same_limit and _same_err % _same_limit == 0:
                # 경고만 주입 (차단하지 않음) — AI가 참고하여 전략 변경 유도
                tool_results[-1]["content"] = (
                    compressed_str + f"\n\n⚠️ {tu.name}이 {_same_err}회 연속 실패 중. "
                    "다른 파라미터나 다른 접근법도 검토해보세요."
                )
                logger.warning(f"same_tool_error_warn: {tu.name}={_same_err}, turn={_turn}")

            # 연속 에러 경고/중단 (Green 도구는 관대, Yellow 도구는 엄격)
            _eff_stop = _CONSECUTIVE_ERROR_STOP if not _is_green else _CONSECUTIVE_ERROR_STOP * 2
            _eff_warn = _CONSECUTIVE_ERROR_WARN if not _is_green else _CONSECUTIVE_ERROR_WARN * 2

            if _consecutive_errors >= _eff_stop or _total_errors >= _TOTAL_ERROR_STOP:
                _err_msg = (
                    f"⚠️ 도구 호출이 연속 {_consecutive_errors}회 실패했습니다 (총 {_total_errors}회). "
                    "다른 접근 방식을 시도하거나, 현재까지의 결과를 정리하여 응답하세요. "
                    "동일한 도구를 같은 방식으로 반복 호출하지 마세요."
                )
                # L-08: 중복 tool_use_id 방지 — 기존 결과 교체
                tool_results[-1]["content"] = _err_msg
                tool_results[-1]["is_error"] = True
                logger.warning(f"error_circuit_breaker: consecutive={_consecutive_errors}, total={_total_errors}, tool={tu.name}, turn={_turn}")
                break  # 이 턴의 남은 도구 실행 스킵
            elif _consecutive_errors >= _eff_warn:
                # 경고 주입 — AI가 다른 방식을 시도하도록 유도
                tool_results[-1]["content"] = (
                    compressed_str + f"\n\n⚠️ 연속 {_consecutive_errors}회 도구 에러. "
                    "같은 방식 재시도 금지. 다른 도구나 다른 파라미터를 시도하세요."
                )
            # F5: Tool Result Archive — 도구 결과 전문 보관 (백그라운드)
            try:
                from app.services.tool_archive import archive_tool_result as _archive
                _f5_sid = _cv_sid.get("") if _cv_sid else ""
                if _f5_sid:
                    from app.core.db_pool import get_pool as _get_pool_f5
                    _f5_pool = _get_pool_f5()
                    async with _f5_pool.acquire() as _f5c:
                        _f5_mid = await _f5c.fetchval(
                            "SELECT id::text FROM chat_messages WHERE session_id = $1::uuid AND role = 'user' ORDER BY created_at DESC LIMIT 1",
                            _f5_sid,
                        )
                    if _f5_mid:
                        asyncio.create_task(_archive(_f5_mid, tu.id, tu.name, dict(tu.input), result_str))
            except Exception:
                pass

        # 메시지에 AI 응답 + 도구 결과 추가
        # L-07 fix: SDK ContentBlock → API 허용 필드만 추출 (parsed_output 등 제거)
        _serialized = []
        for _blk in (final_msg.content if isinstance(final_msg.content, list) else [final_msg.content]):
            _blk_type = getattr(_blk, "type", None) or (isinstance(_blk, dict) and _blk.get("type")) or ""
            if _blk_type == "text":
                _serialized.append({"type": "text", "text": getattr(_blk, "text", "") or (_blk.get("text", "") if isinstance(_blk, dict) else str(_blk))})
            elif _blk_type == "tool_use":
                _serialized.append({
                    "type": "tool_use",
                    "id": getattr(_blk, "id", "") or (_blk.get("id", "") if isinstance(_blk, dict) else ""),
                    "name": getattr(_blk, "name", "") or (_blk.get("name", "") if isinstance(_blk, dict) else ""),
                    "input": getattr(_blk, "input", {}) or (_blk.get("input", {}) if isinstance(_blk, dict) else {}),
                })
            elif isinstance(_blk, dict):
                # 알 수 없는 타입은 허용 필드만 전달
                _clean = {k: v for k, v in _blk.items() if k in ("type", "text", "id", "name", "input", "content")}
                _serialized.append(_clean if _clean else {"type": "text", "text": str(_blk)})
            else:
                _serialized.append({"type": "text", "text": str(_blk)})
        current_messages = current_messages + [
            {"role": "assistant", "content": _serialized},
            {"role": "user", "content": tool_results},
        ]

        if len(tool_calls_made) >= _MAX_TOOL_CALLS and tools:
            logger.warning(
                "anthropic_tool_call_cap_reached: session=%s model=%s calls=%d cap=%d",
                (session_id or "")[:8], model_id, len(tool_calls_made), _MAX_TOOL_CALLS,
            )
            current_messages.append({
                "role": "user",
                "content": (
                    "[시스템] 채팅 응답의 도구 호출 상한에 도달했습니다. "
                    "추가 도구 호출 없이 지금까지 확인한 사실, 완료/미완료 항목, "
                    "다음 조치를 최종 답변으로 간결하게 정리하세요. "
                    "장기 작업은 Pipeline Runner 또는 백그라운드 작업으로 넘기라고 안내하세요."
                ),
            })
            tools = None

        # Layer A: 도구 루프 토큰 예산 관리 (120K)
        current_messages = _trim_tool_loop_context(current_messages, _turn)

        # api_kwargs에 업데이트된 messages 반영 (참조가 끊어지므로 명시적 갱신)
        api_kwargs["messages"] = current_messages

        # CEO 인터럽트 체크: 도구 실행 완료 후, 다음 API 호출 전
        if session_id:
            from app.core.interrupt_queue import has_interrupt, pop_interrupts
            if has_interrupt(session_id):
                interrupts = pop_interrupts(session_id)
                interrupt_text = "\n".join(i["content"] for i in interrupts)
                _env_lines = interrupt_env_lines(interrupts)
                if _env_lines:
                    interrupt_text = f"{interrupt_text}\n{_env_lines}"
                # 인터럽트 첨부파일 → Claude Vision content blocks
                _intr_content: list | str = f"[CEO 추가 지시] 작업 도중 CEO가 새로운 지시를 보냈습니다. 현재까지의 작업 결과를 고려하고, 이 새 지시를 반영하여 다음 행동을 판단하세요. CEO 지시가 기존 작업과 충돌하면 CEO 지시를 우선합니다.\n\n{interrupt_text}{_interrupt_lifecycle.INTERRUPT_REPLY_INSTRUCTION}"
                _intr_images, _intr_notice = await asyncio.to_thread(
                    _build_interrupt_image_blocks, interrupts,
                )
                if _intr_notice:
                    _intr_content = f"{_intr_content}\n\n{_intr_notice}"
                if _intr_images:
                    _intr_content = [{"type": "text", "text": _intr_content}] + _intr_images
                current_messages.append({"role": "user", "content": _intr_content})
                # 각 interrupt마다 개별 이벤트 yield (프론트 큐 동기화용)
                for _applied_ev in await _interrupt_lifecycle.apply_interrupts(session_id, interrupts):
                    yield _applied_ev

        _turn += 1

        # 도구 턴 한도 도달 시 기본은 자동 연장하지 않고 최종 응답으로 닫는다.
        if _turn >= _effective_max_turns and tool_use_blocks:
            if _AUTO_EXTEND_TOOL_TURNS:
                logger.warning(f"tool_turn_limit: {_turn}/{_effective_max_turns} turns used, extending by {_TOOL_TURN_EXTEND}")
                _effective_max_turns += _TOOL_TURN_EXTEND
                yield {
                    "type": "tool_turn_limit",
                    "content": f"도구 호출이 {_turn}회에 도달했습니다. {_TOOL_TURN_EXTEND}턴 자동 연장합니다.",
                    "current_turn": _turn,
                    "extended_to": _effective_max_turns,
                }
            else:
                logger.warning(f"tool_turn_limit_stop: {_turn}/{_effective_max_turns} turns used, forcing final answer")
                current_messages.append({
                    "role": "user",
                    "content": (
                        "[시스템] 도구 턴 한도에 도달했습니다. 추가 도구 호출 없이 "
                        "현재까지 확인한 내용을 최종 답변으로 정리하세요."
                    ),
                })
                tools = None

    cost = _estimate_cost(model_alias, input_tokens, output_tokens)
    # 프론트 표시용: alias(claude-opus) → 사용자 표시명(claude-opus-5)
    _display_model = _ANTHROPIC_MODEL_ID.get(model_alias, model_alias)
    if use_thinking:
        logger.info(f"anthropic_thinking_result: model={model_id} thinking_len={len(thinking_text)} turns={_turn}")
    if use_thinking:
        logger.info(f"anthropic_thinking_result: model={model_id} thinking_len={len(thinking_text)} turns={_turn}")
    yield {
        "type": "done",
        "model": _display_model,
        "cost": str(cost),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "thinking_summary": thinking_text[:2000] if thinking_text else None,
        "tools_called": tool_calls_made,
    }


def _build_system_with_cache(system_prompt: str) -> List[Dict[str, Any]]:
    """
    시스템 프롬프트를 3-breakpoint로 분리하여 cache_control 적용.
    BP1: 정적 (role/rules) — 매 턴 동일, 캐시 효과 최대
    BP2: 준동적 (session/corrections) — 세션 내 안정적
    BP3: 동적 (preload/rag) — 매 턴 변경, 캐시 없음
    """
    _CC = {"type": "ephemeral"}
    blocks = []

    # BP1: 정적 파트 분리
    sep1 = "\n\n## 현재 상태"
    sep1_alt = "\n\n## 워크스페이스 추가 지시"
    idx1 = -1
    for sep in (sep1, sep1_alt):
        if sep in system_prompt:
            idx1 = system_prompt.index(sep)
            break

    if idx1 < 0:
        # 분리 불가 — 단일 블록
        return [{"type": "text", "text": system_prompt}]

    static_part = system_prompt[:idx1]
    rest = system_prompt[idx1:]

    blocks.append({"type": "text", "text": static_part, "cache_control": _CC})

    # BP2: 준동적 파트 분리 (<workspace_preload> 이전)
    sep2 = "<workspace_preload>"
    if sep2 in rest:
        idx2 = rest.index(sep2)
        semi_dynamic = rest[:idx2]
        dynamic = rest[idx2:]
        blocks.append({"type": "text", "text": semi_dynamic, "cache_control": _CC})
        blocks.append({"type": "text", "text": dynamic})
    else:
        # workspace_preload 없으면 2블록으로
        blocks.append({"type": "text", "text": rest})

    return blocks


def _tool_result_content(content, tool_name: str) -> str:
    """Canonical lookup and review get the bounded structured transport budget."""
    text = str(content)
    if tool_name not in {"canonical_document_lookup", "canonical_document_review"}:
        return text[:3000]
    if len(text) > 32000:
        # Preserve complete cards when a multi-document summary exceeds transport.
        from app.services.canonical_document_tools import validated_approval_cards
        try:
            result = json.loads(text)
            cards = ([result["approval_card"]] if result.get("approval_card") else
                     [d["approval_card"] for d in result.get("documents", []) if d.get("approval_card")])
            return json.dumps({"documents": [{"approval_card": c} for c in
                              validated_approval_cards(cards)]}, ensure_ascii=False)
        except (ValueError, TypeError, KeyError, AttributeError):
            pass
    return text[:32000]
