#!/usr/bin/env python3
"""
Claude Code CLI Relay Server — 호스트에서 실행 (port 8199).

AADS Docker -> (httpx) -> 이 릴레이 -> claude CLI subprocess
-> NDJSON 스트리밍 응답 반환.

세션 유지: AADS session_id -> CLI session_id 매핑.
인증 모드 (env: AADS_CLAUDE_DIRECT_OAUTH):
  0 (default) = 기존 LiteLLM 프록시 경유
  1 = .env.oauth에서 토큰 읽어 Anthropic 직접 OAuth (HOME 격리)

호환: Python 3.6+ (호스트 CentOS 7)
"""
import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import signal
import re
import runpy
import shutil
import sys
import tempfile
import time
import weakref
from datetime import datetime, timezone
from pathlib import Path
from urllib import error as urllib_error
from urllib import request as urllib_request

from aiohttp import web

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("claude_relay")

PORT = int(os.getenv("CLAUDE_RELAY_PORT", "8199"))
CLAUDE_BIN = os.getenv("CLAUDE_BIN", "claude")
CODEX_BIN = os.getenv("CODEX_BIN", "codex")
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def _load_role_policy():
    """API 정책이 누락된 호스트에서도 고정 목록으로 Codex의 쓰기를 제한한다."""
    try:
        return runpy.run_path(str(_REPO_ROOT / "app/services/session_role_guard.py"))["restricted"]
    except Exception as exc:
        logger.warning("session_role_policy_unavailable error=%s", type(exc).__name__)
    try:
        from mcp_servers.session_role_policy_data import restricted

        return restricted
    except Exception as exc:
        logger.warning("session_role_data_unavailable error=%s", type(exc).__name__)
        # 두 파일을 모두 읽지 못하면 채팅 요청의 쓰기 권한을 보장할 수 없다.
        return lambda tenant_id, session_id, chat_turn=False: bool(session_id or chat_turn)


_role_restricted = _load_role_policy()
from scripts import account_login  # noqa: E402
try:
    import scripts.codex_shell_exec_audit as codex_shell_exec_audit
except ModuleNotFoundError as exc:
    if exc.name != "scripts.codex_shell_exec_audit":
        raise
    # A host relay can receive individual files ahead of a full checkout.
    codex_shell_exec_audit = None
    logger.warning("codex_shell_audit_module_unavailable")
from scripts.claude_model_contract import (  # noqa: E402
    CONTRACT_VERSION, EXACT_MODEL_IDS, ModelObservation, resolve_relay_model as resolve_model, session_key,
)
from app.core.claude_oauth_credentials import (  # noqa: E402
    SUBSCRIPTION_INACTIVE,
    SUBSCRIPTION_RECHECK_SEC,
    classify_auth_error,
    is_subscription_inactive_text,
    read_access_token,
    read_slot_auth_status,
    record_subscription_profile,
    record_slot_validation,
    redact_secret_text,
)
_CLAUDE_WRAPPER = Path(os.getenv(
    "CLAUDE_NONINTERACTIVE_WRAPPER",
    str(_REPO_ROOT / "scripts" / "claude-docker-wrapper.sh"),
))
_SLOT_CREDENTIAL_WRAPPER = Path(os.getenv(
    "CLAUDE_SLOT_CREDENTIAL_WRAPPER",
    str(_REPO_ROOT / "scripts" / "claude-slot-credentials-wrapper.sh"),
))
MCP_TEMPLATE = Path(os.getenv(
    "MCP_CONFIG_TEMPLATE",
    "/root/aads/aads-server/scripts/mcp_config_template.json",
))
_MCP_BRIDGE_MODE = (os.getenv("AADS_MCP_BRIDGE_MODE", "auto") or "auto").strip().lower()
_MCP_BRIDGE_PYTHON = (os.getenv("AADS_MCP_BRIDGE_PYTHON", "python3.11") or "python3.11").strip()
_MCP_PREFLIGHT_TIMEOUT_SEC = float(os.getenv("AADS_MCP_PREFLIGHT_TIMEOUT_SEC", "1.5"))
_MCP_PREFLIGHT_CACHE_TTL = float(os.getenv("AADS_MCP_PREFLIGHT_CACHE_TTL", "15"))
_MCP_PREFLIGHT_CACHE = {}
_CODEX_SANDBOX_MODE = (os.getenv("AADS_CODEX_SANDBOX_MODE", "danger-full-access") or "danger-full-access").strip()
_CODEX_APPROVAL_POLICY = (os.getenv("AADS_CODEX_APPROVAL_POLICY", "never") or "never").strip()
_CODEX_ADD_DIRS = tuple(
    part.strip()
    for part in (os.getenv("AADS_CODEX_ADD_DIRS", "/root/aads") or "").split(":")
    if part.strip()
)
_CODEX_PROJECT_KEYS = ("AADS", "KIS", "GO100", "SF", "NTV2", "NAS", "KAKAOBOT")
_CODEX_DEFAULT_CWD = (os.getenv("AADS_CODEX_DEFAULT_CWD", "/root/aads/aads-server") or "/root/aads/aads-server").strip()
_CODEX_CWD_MAP = {
    project_key: (
        os.getenv("AADS_CODEX_CWD_" + project_key, _CODEX_DEFAULT_CWD)
        or _CODEX_DEFAULT_CWD
    ).strip()
    for project_key in _CODEX_PROJECT_KEYS
}

# 2GB급 호스트에서 Claude/Codex 동시 실행 3개는 메모리 압박으로 137(OOM성 종료)을 유발할 수 있다.
# 운영자가 명시적으로 override하지 않으면 보수적으로 1개만 허용한다.
_MAX_CONCURRENT = int(os.getenv("CLAUDE_RELAY_MAX_CONCURRENT", "1"))
_SEMAPHORE_ACQUIRE_TIMEOUT_SEC = float(os.getenv("CLAUDE_RELAY_ACQUIRE_TIMEOUT_SEC", "20"))
_WAIT_OBSERVED_THRESHOLD_SEC = float(os.getenv("CLAUDE_RELAY_WAIT_OBSERVED_THRESHOLD_SEC", "0.05"))
_semaphore = None  # 앱 시작 시 실제 이벤트 루프에서 생성 (Python 3.6 different loop 방지)

# AADS-191: 세마포어 leak 진단/방지용 활성 lease 카운터
_ACTIVE_LEASES = {"claude": 0, "codex": 0, "antigravity": 0}
_RELAY_ACQUIRE_METRICS = {}
_RELAY_METRICS_STARTED_MONOTONIC = time.monotonic()
_RELAY_MIN_AVAILABLE_DEFAULT = {"claude": 1, "antigravity": 1}
_STDERR_READ_TIMEOUT_SEC = float(os.getenv("CLAUDE_RELAY_STDERR_READ_TIMEOUT_SEC", "3"))

# AADS-191B: lease registry — 세션별 슬롯 점유 현황 추적 (운영 가시성)
_DRAINING = False
_SUBSCRIPTION_IMAGE_PATH = "/subscription-image"
_PROCESS_STARTED_AT = time.time()
_LEASE_REGISTRY = {}  # lease_id -> {relay, session_id, started_at, proc_pid, cli_model}
_LEASE_ID_COUNTER = 0

def _next_lease_id():
    global _LEASE_ID_COUNTER
    _LEASE_ID_COUNTER += 1
    return _LEASE_ID_COUNTER


def _parse_min_available_by_relay():
    raw = os.getenv("CLAUDE_RELAY_MIN_AVAILABLE_BY_RELAY", "").strip()
    if not raw:
        return dict(_RELAY_MIN_AVAILABLE_DEFAULT)
    parsed = {}
    for item in raw.split(","):
        if not item.strip() or "=" not in item:
            continue
        name, value = item.split("=", 1)
        name = name.strip().lower()
        try:
            parsed[name] = max(0, int(value.strip()))
        except ValueError:
            logger.warning("invalid_min_available_by_relay item=%s", item)
    return parsed or dict(_RELAY_MIN_AVAILABLE_DEFAULT)


_RELAY_MIN_AVAILABLE_BY_RELAY = _parse_min_available_by_relay()


def _semaphore_available():
    try:
        return int(getattr(_semaphore, "_value", 0) or 0)
    except Exception:
        return 0


def _reserved_slots_needed_for_others(relay_name):
    needed = 0
    for reserved_relay, minimum in _RELAY_MIN_AVAILABLE_BY_RELAY.items():
        if reserved_relay == relay_name:
            continue
        active = int(_ACTIVE_LEASES.get(reserved_relay, 0) or 0)
        needed += max(0, int(minimum) - active)
    return needed


def _relay_metrics_for(relay_name):
    name = (relay_name or "unknown").strip().lower() or "unknown"
    metrics = _RELAY_ACQUIRE_METRICS.get(name)
    if metrics is None:
        metrics = {
            "attempts": 0,
            "successes": 0,
            "timeouts": 0,
            "waited_successes": 0,
            "wait_sec_total": 0.0,
            "successful_wait_sec_total": 0.0,
            "wait_sec_max": 0.0,
        }
        _RELAY_ACQUIRE_METRICS[name] = metrics
    return metrics


def _record_relay_acquire_attempt(relay_name):
    _relay_metrics_for(relay_name)["attempts"] += 1


def _record_relay_acquire_success(relay_name, waited_sec):
    metrics = _relay_metrics_for(relay_name)
    waited = max(0.0, float(waited_sec or 0.0))
    metrics["successes"] += 1
    metrics["wait_sec_total"] += waited
    metrics["wait_sec_max"] = max(float(metrics.get("wait_sec_max") or 0.0), waited)
    if waited >= _WAIT_OBSERVED_THRESHOLD_SEC:
        metrics["waited_successes"] += 1
        metrics["successful_wait_sec_total"] += waited


def _record_relay_acquire_timeout(relay_name, waited_sec):
    metrics = _relay_metrics_for(relay_name)
    waited = max(0.0, float(waited_sec or 0.0))
    metrics["timeouts"] += 1
    metrics["wait_sec_total"] += waited
    metrics["wait_sec_max"] = max(float(metrics.get("wait_sec_max") or 0.0), waited)


def _relay_acquire_metrics_payload():
    payload = {}
    for relay_name, metrics in sorted(_RELAY_ACQUIRE_METRICS.items()):
        attempts = int(metrics.get("attempts") or 0)
        successes = int(metrics.get("successes") or 0)
        timeouts = int(metrics.get("timeouts") or 0)
        waited_successes = int(metrics.get("waited_successes") or 0)
        wait_total = float(metrics.get("wait_sec_total") or 0.0)
        successful_wait_total = float(metrics.get("successful_wait_sec_total") or 0.0)
        terminal = successes + timeouts
        wait_attempts = waited_successes + timeouts
        payload[relay_name] = {
            "attempts": attempts,
            "successes": successes,
            "timeouts": timeouts,
            "success_rate": round(successes / terminal, 4) if terminal else None,
            "success_rate_pct": round(100.0 * successes / terminal, 1) if terminal else None,
            "wait_attempts": wait_attempts,
            "waited_successes": waited_successes,
            "wait_success_rate": round(waited_successes / wait_attempts, 4) if wait_attempts else None,
            "wait_success_rate_pct": round(100.0 * waited_successes / wait_attempts, 1) if wait_attempts else None,
            "avg_wait_sec": round(wait_total / terminal, 3) if terminal else None,
            "avg_success_wait_sec": round(successful_wait_total / waited_successes, 3) if waited_successes else None,
            "max_wait_sec": round(float(metrics.get("wait_sec_max") or 0.0), 3),
        }
    return payload

# AADS-191B: hard timeout — 90분 초과 시 강제 종료 (정상 작업의 99% 차지하는 30분 이하 영향 없음)
# 데이터 근거: 7일간 2834건 중 30분 이하 98.87%, 60분+ 4건 전부 interrupted(비정상)
_MAX_LEASE_SEC = float(os.getenv("CLAUDE_RELAY_MAX_LEASE_SEC", "5400"))

# AADS-191B-8B: docker exec를 coreutils timeout으로 감싸기 (OS 레벨 안전망)
# python wait_for가 실패하거나 relay가 죽어도 OS가 강제 kill
_OS_TIMEOUT_BIN = os.getenv("CLAUDE_RELAY_OS_TIMEOUT_BIN", "/usr/bin/timeout")
_OS_TIMEOUT_ENABLED = os.getenv("CLAUDE_RELAY_OS_TIMEOUT_ENABLED", "1") == "1"

# --- Direct OAuth ---
_DIRECT_OAUTH_ENABLED = os.getenv("AADS_CLAUDE_DIRECT_OAUTH", "0") == "1"
_ENV_OAUTH_FILE = Path(os.getenv("ENV_OAUTH_FILE", "/root/.genspark/.env.oauth"))
_RELAY_HOME = Path("/tmp/.claude-relay")
# 슬롯별 자격증명 HOME. 각 슬롯이 자기 .credentials.json(accessToken+refreshToken)을
# 보유하면 CLI가 만료 시 스스로 갱신·영속화하므로 토큰 수동 동기화가 불필요해진다.
_SLOT_HOME_ROOT = Path(os.getenv("CLAUDE_RELAY_SLOT_HOME_ROOT", "/root/.claude-relay-slots"))
# 래퍼가 아닌 실제 CLI. 슬롯 모드에서 래퍼 우회에 쓴다.
_REAL_CLAUDE_BIN = Path(os.getenv("CLAUDE_REAL_BIN", "/usr/bin/claude"))
_CODEX_HOME_ROOT = Path(os.getenv("CODEX_HOME_ROOT", "/root/.codex-relay"))
# 계정 단위 홈(클로드의 슬롯에 대응). 세션 홈과 층이 다르다 — 세션은 작업 격리,
# 계정 홈은 자격증명 격리다. PRD-LLM-ACCOUNT-RUNTIME-BINDING-v1.0.md 0장 참고.
_CODEX_ACCOUNTS_ROOT = Path(os.getenv("CODEX_ACCOUNTS_ROOT", "/root/.codex-accounts"))
_AADS_API_OAUTH_STATE_URL = os.getenv(
    "CLAUDE_RELAY_OAUTH_STATE_URL",
    "http://127.0.0.1:8100/api/v1/health/claude-relay/oauth-state",
)
# 토큰 조회처를 한 슬롯에 고정하면 그 슬롯이 재생성되는 동안 인증이 통째로 끊긴다.
# 2026-09-12 21:00, 배포로 8100 이 내려간 사이 릴레이가 8100 만 두드리다
# "no OAuth token available" 500 을 반환했고 Opus 응답이 전부 실패했다.
# 활성 슬롯(.active_port)을 먼저 보고, 그다음 양쪽 포트를 모두 시도한다.
_ACTIVE_PORT_FILE = Path(os.getenv(
    "CLAUDE_RELAY_ACTIVE_PORT_FILE", "/root/aads/aads-server/.active_port"))
_OAUTH_STATE_PATH = "/api/v1/health/claude-relay/oauth-state"
_OAUTH_STATE_PORTS = ("8100", "8102")
# 양쪽 다 내려가 있는 순간(배포 교체 창)을 견디기 위한 마지막 성공값 캐시.
_OAUTH_STATE_DISK_CACHE = Path(os.getenv(
    "CLAUDE_RELAY_OAUTH_CACHE_FILE", "/root/.claude-relay/oauth-state-cache.json"))
_AUTH_VALIDATION_MAX_AGE_SEC = int(os.getenv(
    "CLAUDE_AUTH_VALIDATION_MAX_AGE_SEC", "86400"))


def _oauth_state_urls():
    """조회 후보 URL. 활성 슬롯 우선, 그다음 나머지 포트."""
    urls = []
    if os.getenv("CLAUDE_RELAY_OAUTH_STATE_URL"):
        urls.append(_AADS_API_OAUTH_STATE_URL)
    active = ""
    try:
        active = _ACTIVE_PORT_FILE.read_text().strip()
    except OSError:
        active = ""
    for port in ([active] if active else []) + list(_OAUTH_STATE_PORTS):
        if not port:
            continue
        url = "http://127.0.0.1:%s%s" % (port, _OAUTH_STATE_PATH)
        if url not in urls:
            urls.append(url)
    if not urls:
        urls.append(_AADS_API_OAUTH_STATE_URL)
    return urls
_RELAY_SECRET_FILE = Path(os.getenv(
    "CLAUDE_RELAY_SHARED_SECRET_FILE",
    "/root/aads/aads-server/scripts/claude_relay_secret.txt",
))
_DB_OAUTH_CACHE_TTL = int(os.getenv("CLAUDE_RELAY_DB_OAUTH_CACHE_TTL", "30"))
_DB_OAUTH_CACHE = {"rows": None, "ts": 0}
# DB 에서 is_active=false 인 슬롯(CEO 가 설정 화면에서 끈 계정 포함). 자격증명 파일이
# 남아 있어도 자동 선택·폴백이 이 슬롯을 고르면 안 된다. oauth-state 응답의
# disabled_slots 로 받는다. 응답에 필드가 없으면(구버전 API·DB 조회 실패) 직전 목록을 유지한다.
_DB_DISABLED_SLOTS = set()
_last_429_slot = 0

_session_map = {}  # type: dict
_SESSION_MAP_FILE = Path("/tmp/claude_relay_sessions.json")


class _SemaphoreLease:
    """Acquire the global relay semaphore with a bounded wait.

    Without this, a stale long-running CLI request can keep the single relay
    slot occupied while every new chat request hangs before the CLI starts.
    """

    def __init__(self, semaphore, timeout_sec, relay_name, session_id):
        self._semaphore = semaphore
        self._timeout_sec = timeout_sec
        self._relay_name = relay_name
        self._session_id = session_id or ""
        self._acquired = False
        # AADS-191B: lease registry 식별자 + proc 정보
        self._lease_id = None
        self._proc_pid = None
        self._cli_model = None

    def attach_proc(self, pid, model=""):
        """handle_stream이 subprocess 생성 후 호출 — registry에 PID 기록."""
        self._proc_pid = pid
        self._cli_model = model
        entry = _LEASE_REGISTRY.get(self._lease_id)
        if entry is not None:
            entry["proc_pid"] = pid
            entry["cli_model"] = model

    async def __aenter__(self):
        _reject_if_draining()
        started_at = time.monotonic()
        _record_relay_acquire_attempt(self._relay_name)
        deadline = time.monotonic() + self._timeout_sec
        while True:
            _reject_if_draining()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _record_relay_acquire_timeout(self._relay_name, time.monotonic() - started_at)
                logger.error(
                    "%s_relay_busy: session=%s acquire_timeout=%.1fs active_leases=%s reserved_for_others=%s",
                    self._relay_name,
                    _short_session(self._session_id),
                    self._timeout_sec,
                    dict(_ACTIVE_LEASES),
                    _reserved_slots_needed_for_others(self._relay_name),
                )
                raise asyncio.TimeoutError()
            acquire_task = asyncio.ensure_future(self._semaphore.acquire())
            try:
                await asyncio.wait_for(asyncio.shield(acquire_task), timeout=min(1.0, remaining))
            except (TimeoutError, asyncio.CancelledError) as exc:
                # wait_for가 timeout 시 acquire_task는 shield로 살아있음.
                # 이미 acquire 성공 직후일 수 있으므로 callback에서 release 보장.
                def _release_if_acquired(task):
                    if not task.cancelled() and task.exception() is None:
                        try:
                            self._semaphore.release()
                        except Exception:
                            pass
                acquire_task.add_done_callback(_release_if_acquired)
                acquire_task.cancel()
                if isinstance(exc, asyncio.CancelledError):
                    raise
                await asyncio.sleep(0.05)
                continue
            if _DRAINING:
                self._semaphore.release()
                _reject_if_draining()
            reserved_for_others = _reserved_slots_needed_for_others(self._relay_name)
            if _semaphore_available() >= reserved_for_others:
                break
            self._semaphore.release()
            await asyncio.sleep(0.25)
        _record_relay_acquire_success(self._relay_name, time.monotonic() - started_at)
        self._acquired = True
        _ACTIVE_LEASES[self._relay_name] = _ACTIVE_LEASES.get(self._relay_name, 0) + 1
        # AADS-191B: lease registry 등록
        self._lease_id = _next_lease_id()
        _LEASE_REGISTRY[self._lease_id] = {
            "lease_id": self._lease_id,
            "relay": self._relay_name,
            "session_id": _short_session(self._session_id),
            "started_at": time.time(),
            "proc_pid": None,
            "cli_model": None,
        }
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self._acquired:
            self._semaphore.release()
            _ACTIVE_LEASES[self._relay_name] = max(0, _ACTIVE_LEASES.get(self._relay_name, 0) - 1)
            self._acquired = False
        # AADS-191B: lease registry 해제 (acquire 실패 시 self._lease_id=None이라 안전)
        if self._lease_id is not None:
            _LEASE_REGISTRY.pop(self._lease_id, None)
        return False


def _load_relay_secret():
    # 앱 쪽(app/api/ops.py, health.py, model_selector.py)은 env 를 파일보다 우선한다.
    # 릴레이만 파일 전용으로 두면 누가 env 를 설정하는 순간 양쪽 시크릿이 갈려 전 경로가 403 이 된다.
    secret = (os.getenv("CLAUDE_RELAY_SHARED_SECRET") or "").strip()
    if secret:
        return secret
    try:
        return _RELAY_SECRET_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def _read_db_oauth_rows():
    now = time.time()
    cached_rows = _DB_OAUTH_CACHE.get("rows")
    cached_ts = _DB_OAUTH_CACHE.get("ts", 0)
    if cached_rows is not None and (now - cached_ts) < _DB_OAUTH_CACHE_TTL:
        return cached_rows

    headers = {}
    secret = _load_relay_secret()
    if secret:
        headers["X-Claude-Relay-Secret"] = secret
    last_error = None
    for url in _oauth_state_urls():
        req = urllib_request.Request(url, headers=headers)
        try:
            with urllib_request.urlopen(req, timeout=3) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
            rows = payload.get("keys", []) if isinstance(payload, dict) else []
            disabled = _parse_disabled_slots(payload)
            # 활성 키가 0개여도 차단 목록이 있으면 정상 응답이다("전부 껐다").
            if isinstance(rows, list) and (rows or disabled):
                _apply_disabled_slots(disabled)
                _DB_OAUTH_CACHE["rows"] = rows
                _DB_OAUTH_CACHE["ts"] = now
                _write_oauth_state_disk_cache(rows, _DB_DISABLED_SLOTS)
                return rows
        except (urllib_error.URLError, urllib_error.HTTPError, ValueError,
                json.JSONDecodeError, OSError) as e:
            last_error = e
            continue

    # 배포 교체 창처럼 두 슬롯이 동시에 내려간 순간에도 인증이 끊기면 안 된다.
    # 마지막으로 성공한 값을 쓴다. 토큰 회전은 드물고, 잠깐 이전 토큰을 쓰는 편이
    # 인증 자체가 사라져 모든 응답이 실패하는 것보다 낫다.
    cached = _read_oauth_state_disk_cache()
    if cached is not None:
        logger.warning(
            "DB OAuth read failed on all slots (%s) — using last known good cache", last_error)
        _DB_OAUTH_CACHE["rows"] = cached
        _DB_OAUTH_CACHE["ts"] = now
        return cached

    logger.warning("DB OAuth read failed, using env fallback: %s", last_error)
    return None


def _parse_disabled_slots(payload):
    """None = 응답에 정보가 없음(구버전 API·DB 조회 실패) → 기존 차단 목록을 유지한다."""
    raw = payload.get("disabled_slots") if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        return None
    return {str(slot) for slot in raw if slot}


def _apply_disabled_slots(disabled):
    if disabled is None:
        return
    _DB_DISABLED_SLOTS.clear()
    _DB_DISABLED_SLOTS.update(disabled)


def _write_oauth_state_disk_cache(rows, disabled_slots=()):
    try:
        _OAUTH_STATE_DISK_CACHE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _OAUTH_STATE_DISK_CACHE.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "ts": time.time(), "keys": rows, "disabled_slots": sorted(disabled_slots),
        }))
        tmp.replace(_OAUTH_STATE_DISK_CACHE)
        os.chmod(str(_OAUTH_STATE_DISK_CACHE), 0o600)
    except OSError as e:
        logger.debug("oauth state cache write failed: %s", e)


def _read_oauth_state_disk_cache():
    try:
        payload = json.loads(_OAUTH_STATE_DISK_CACHE.read_text())
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    rows = payload.get("keys") if isinstance(payload, dict) else None
    disabled = _parse_disabled_slots(payload)
    if isinstance(rows, list) and (rows or disabled):
        _apply_disabled_slots(disabled)
        return rows
    return None


# 이어받기가 연달아 실패한 대화를 세어 둔다.
#
# "대화 없음" 만 매핑을 버리는 사유로 좁혔더니, 다른 이유로 이어받기가 계속
# 실패하는 대화(예: 도구 호출 중간에 끊겨 tool_result 가 빈 대화)를 영원히
# 다시 시도할 수 있게 됐다. 한 번 실패하면 다음엔 이어받기 없이 가고, 두 번
# 실패하면 매핑을 버린다. 낭비는 최대 한 번이다.
_resume_failures = {}  # type: dict
_RESUME_SKIP_AFTER = 1
_RESUME_DROP_AFTER = 2


def _is_missing_conversation_error(text):
    """CLI 가 --resume 대상 대화를 못 찾은 경우인지.

    이것만이 매핑을 버려야 하는 사유다. 예전에는 **실패이기만 하면** 매핑을
    지웠다 — 와치독이 끊었든, 클라이언트가 닫혔든, 한도에 걸렸든. 그래서 한
    번 삐끗하면 대화가 영구히 버려지고 다음 시도는 처음부터 시작했다.
    """
    lowered = str(text or "").lower()
    return "no conversation found" in lowered and "session id" in lowered


def _remember_cli_session(aads_session_id, slot, resume_model, cli_session_id):
    """CLI 세션 매핑을 남긴다.

    **시작하자마자** 남긴다. 예전에는 CLI 가 종료코드 0 으로 끝났을 때만
    저장해서, 중단된 턴은 자기 CLI 세션 id 를 알면서도 버렸다. 그러면 다음
    시도가 이어받을 수 없어 도구 작업을 통째로 다시 한다 — 2026-09-15
    08:20 #310 주도 세션에서 17분치 도구 4건이 그렇게 사라졌다.

    슬롯이 키에 들어 있으므로, 이렇게 일찍 저장해도 다른 계정이 남의 대화를
    --resume 할 위험은 없다.
    """
    if not aads_session_id or not cli_session_id:
        return
    key = _session_key(aads_session_id, slot, resume_model)
    if not key or _session_map.get(key) == cli_session_id:
        return
    _session_map[key] = cli_session_id
    _save_session_map()
    logger.info("Session mapped: key=%s -> cli=%s", key[:20], str(cli_session_id)[:8])


def _is_rate_limited_row(row):
    until = (row or {}).get("rate_limited_until")
    if not until:
        return False
    try:
        target = datetime.fromisoformat(until.replace("Z", "+00:00"))
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        return target > datetime.now(timezone.utc)
    except Exception:
        return False


# Slots beyond 1/2 are addressable only when the caller names them.  The
# tuple returned by _read_oauth_tokens stays two-slot for its other callers;
# the extras ride along here.  Slot 3 is the jinah account (2026-09-15): it
# must never be selected implicitly, because using it spends someone else's
# weekly quota.
_EXTRA_SLOT_AUTH = {}


def _read_oauth_tokens():
    token1 = token2 = ""
    current = "1"
    label1 = "slot1"
    label2 = "slot2"
    extras = {}
    db_rows = _read_db_oauth_rows()
    if db_rows is not None:
        for row in db_rows:
            slot = str(row.get("slot", "") or "")
            if slot == "1":
                token1 = row.get("value", "") or token1
                label1 = row.get("label", "") or label1
            elif slot == "2":
                token2 = row.get("value", "") or token2
                label2 = row.get("label", "") or label2
            elif slot and row.get("value"):
                extras[slot] = {
                    "token": row.get("value", ""),
                    "label": row.get("label", "") or ("slot%s" % slot),
                }
        _EXTRA_SLOT_AUTH.clear()
        _EXTRA_SLOT_AUTH.update(extras)
        ordered = [row for row in db_rows if row.get("value")]
        ordered.sort(key=lambda row: int(row.get("priority", 9999) or 9999))
        preferred = [row for row in ordered if not _is_rate_limited_row(row)]
        if preferred:
            current = str(preferred[0].get("slot", "") or current)
        elif ordered:
            current = str(ordered[0].get("slot", "") or current)
        if token1 or token2:
            return token1, token2, current, label1, label2
    try:
        text = _ENV_OAUTH_FILE.read_text()
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("#"):
                lower = line.lower()
                if "token1:" in lower:
                    label1 = line.split(":", 1)[1].strip().split("(")[0].strip() or label1
                elif "token2:" in lower:
                    label2 = line.split(":", 1)[1].strip().split("(")[0].strip() or label2
                continue
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if k == "OAUTH_TOKEN_1":
                token1 = v
            elif k == "OAUTH_TOKEN_2":
                token2 = v
            elif k == "CURRENT_OAUTH":
                current = v
    except Exception as e:
        logger.error("Failed to read %s: %s", _ENV_OAUTH_FILE, e)
    return token1, token2, current, label1, label2


def _slot_auth_status(slot, env_fallback_available=False):
    return read_slot_auth_status(
        _slot_credentials_path(slot),
        env_fallback_available=env_fallback_available,
        max_validation_age_seconds=_AUTH_VALIDATION_MAX_AGE_SEC,
    )


def _record_slot_validation_safe(slot, ok, error=""):
    try:
        record_slot_validation(_slot_credentials_path(slot), ok=ok, error=error)
    except OSError as exc:
        logger.warning("slot validation state write failed slot=%s: %s", slot, exc)


def _pick_auth(preferred_slot=None, allow_auth_recovery=False):
    """Select refresh-capable slot credentials before any fixed env token."""
    global _last_429_slot
    token1, token2, current, label1, label2 = _read_oauth_tokens()
    preferred_slot = str(preferred_slot) if preferred_slot else None
    tokens = {"1": token1, "2": token2}
    labels = {"1": label1, "2": label2}
    for extra_slot, extra in _EXTRA_SLOT_AUTH.items():
        tokens.setdefault(extra_slot, extra.get("token", ""))
        labels.setdefault(extra_slot, extra.get("label", "slot%s" % extra_slot))

    explicitly_requested = preferred_slot in tokens
    if explicitly_requested:
        first_slot = preferred_slot
    elif _last_429_slot:
        first_slot = "2" if _last_429_slot == 1 else "1"
    else:
        # `current` 는 DB priority 1순위 슬롯이다 — 설정 화면의 주계정 전환이
        # 바꾸는 바로 그 값이다. 예전에는 여기서 ("1","2") 로 좁혀, 슬롯 3·4 를
        # 주계정으로 올려도 CLI 는 계속 슬롯 1 로 돌았다. 대표님이 고른 계정이
        # 쓰이지 않은 것이므로 좁히지 않는다(2026-09-17).
        #
        # 자동 *폴백* 은 여전히 1·2 안에서만 한다. 아래 주석대로, 아무도 고르지
        # 않았는데 남의 계정으로 새는 일은 막아야 한다.
        first_slot = "1"
        if current and current != "1":
            if tokens.get(current) or _slot_credentials_path(current).exists():
                first_slot = current

    ordered_slots = [first_slot]
    # Auto-selection stays inside the two AADS slots.  An extra slot is reached
    # only by an explicit request from the caller, or by being the operator's
    # chosen primary (DB priority) — never by silent spillover.
    if not explicitly_requested:
        for fallback in ("1", "2"):
            if fallback != first_slot:
                ordered_slots.append(fallback)
    # 설정 화면에서 꺼진(DB is_active=false) 슬롯은 자격증명 파일이 있어도 고르지 않는다.
    ordered_slots = [slot for slot in ordered_slots if slot not in _DB_DISABLED_SLOTS]
    for slot in ordered_slots:
        credential_path = _slot_credentials_path(slot)
        status = _slot_auth_status(slot, env_fallback_available=bool(tokens.get(slot)))
        # 구독이 해지된 슬롯은 켜 둔 채로 건너뛴다(보류). 복구 요청
        # (allow_auth_recovery)으로도 풀지 않는다 — 토큰 문제가 아니다.
        if status.get("status") == SUBSCRIPTION_INACTIVE:
            logger.info("slot=%s skipped: subscription inactive (hold)", slot)
            continue
        terminal_auth_failure = status.get("status") in {
            "revoked", "authentication_failed",
        }
        if status.get("refresh_capable") and (
            allow_auth_recovery or not terminal_auth_failure
        ):
            return {
                "token": "",
                "slot": slot,
                "label": labels.get(slot, "slot%s" % slot),
                "source": "slot_credentials",
                "status": status,
            }
        # Fixed access tokens are an explicit fallback only when the slot file
        # is absent.  A malformed/incomplete credential must remain visible.
        if not credential_path.exists() and tokens.get(slot):
            return {
                "token": tokens[slot],
                "slot": slot,
                "label": labels.get(slot, "slot%s" % slot),
                "source": "env_fallback",
                "status": status,
            }
    return {
        "token": "",
        "slot": "0",
        "label": "none",
        "source": "none",
        "status": {},
    }


def _is_subscription_banner_event(event):
    """assistant 메시지가 구독 접근 차단 안내문 하나뿐인가."""
    blocks = (event.get("message") or {}).get("content") or []
    if not isinstance(blocks, list) or not blocks:
        return False
    return all(
        isinstance(block, dict)
        and block.get("type") == "text"
        and is_subscription_inactive_text(block.get("text"))
        for block in blocks
    )


_SUBSCRIPTION_PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
_SUBSCRIPTION_RECHECK_INTERVAL_SEC = int(os.getenv(
    "CLAUDE_SUBSCRIPTION_RECHECK_SEC", str(SUBSCRIPTION_RECHECK_SEC)))


def _fetch_oauth_profile(access_token):
    """읽기 전용 프로필 조회. CLI 를 실행하지 않고 한도도 쓰지 않는다."""
    req = urllib_request.Request(_SUBSCRIPTION_PROFILE_URL, headers={
        "Authorization": "Bearer " + access_token,
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": "aads-claude-relay/subscription-check",
    })
    with urllib_request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _recheck_slot_subscription(slot, fetch_profile=_fetch_oauth_profile):
    """슬롯 한 개의 구독 상태를 갱신한다. 실패하면 상태를 바꾸지 않는다."""
    path = _slot_credentials_path(slot)
    access_token = read_access_token(path)
    if not access_token:
        return ""
    observed_at = time.time()
    try:
        profile = fetch_profile(access_token)
    except Exception as exc:  # 토큰 값이 오류 문구에 섞이지 않게 걸러서 남긴다
        logger.warning("subscription recheck failed slot=%s: %s", slot, redact_secret_text(exc)[:160])
        return ""
    try:
        return record_subscription_profile(path, profile, observed_at=observed_at)
    except OSError as exc:
        logger.warning("subscription state write failed slot=%s: %s", slot, exc)
        return ""


async def _subscription_recheck_loop():
    """30분마다 구독 상태를 다시 본다 — 해지된 슬롯이 돌아오면 자동으로 쓴다."""
    await asyncio.sleep(10)
    loop = asyncio.get_event_loop()
    while True:
        try:
            _read_oauth_tokens()
            slots = {"1", "2"} | set(_EXTRA_SLOT_AUTH)
            for slot in sorted(slots):
                if slot in _DB_DISABLED_SLOTS or not _slot_credentials_path(slot).is_file():
                    continue
                before = _slot_auth_status(slot).get("status")
                state = await loop.run_in_executor(None, _recheck_slot_subscription, slot)
                if state:
                    after = _slot_auth_status(slot).get("status")
                    if before != after:
                        logger.warning(
                            "slot=%s subscription=%s auth_status %s -> %s",
                            slot, state, before, after,
                        )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("subscription recheck loop error: %s", redact_secret_text(exc))
        await asyncio.sleep(max(60, _SUBSCRIPTION_RECHECK_INTERVAL_SEC))


def _pick_token(preferred_slot=None):
    """Backward-compatible token tuple for switch/status helpers."""
    auth = _pick_auth(preferred_slot=preferred_slot)
    return auth["token"], auth["slot"], auth["label"]


def _ensure_relay_home():
    claude_dir = _RELAY_HOME / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    settings_file = claude_dir / "settings.json"
    if not settings_file.exists():
        settings_file.write_text("{}")
    return str(_RELAY_HOME)


def _slot_home_path(slot):
    return _SLOT_HOME_ROOT / ("slot%s" % slot)


def _slot_credentials_path(slot):
    return _slot_home_path(slot) / ".claude" / ".credentials.json"


def _ensure_slot_home(slot):
    """Return a slot HOME only for a complete access+refresh credential."""
    if not slot or str(slot) in ("0", "none", "proxy"):
        return None
    if not _slot_auth_status(slot).get("refresh_capable"):
        return None
    settings_file = _slot_home_path(slot) / ".claude" / "settings.json"
    try:
        if not settings_file.exists():
            settings_file.parent.mkdir(parents=True, exist_ok=True)
            settings_file.write_text("{}")
    except OSError as e:
        logger.warning("slot home settings init failed slot=%s: %s", slot, e)
    return str(_slot_home_path(slot))


def _claude_argv_for_slot(claude_meta, slot):
    """Use the slot persistence wrapper for a host CLI credential run.

    /usr/local/bin/claude 래퍼는 CLAUDE_CODE_OAUTH_TOKEN 이 비어 있으면
    /root/.claude/current.env 의 토큰을 주입하므로, 슬롯 자격증명 파일이
    무시된다. 호스트 모드도 별도 HOME에서 실행한 뒤 검증된 credential만
    원본 경로에 atomic replace한다.
    """
    argv = list((claude_meta or {}).get("argv", []) or [])
    if (claude_meta or {}).get("mode") == "docker_wrapper":
        return argv
    if not _ensure_slot_home(slot):
        return argv
    if argv and argv[0] == str(_CLAUDE_WRAPPER) and _REAL_CLAUDE_BIN.exists():
        argv = [str(_REAL_CLAUDE_BIN)] + argv[1:]
    return [str(_SLOT_CREDENTIAL_WRAPPER)] + argv


def _build_claude_env(token, slot=None, cli_mode=""):
    """CLI 실행 환경.

    Complete slot credentials are passed by path to the Docker/host isolation
    wrapper, which lets the CLI refresh without an env token override. A fixed
    access token is retained only for a slot whose credential file is absent.
    """
    if not _DIRECT_OAUTH_ENABLED:
        env = _strip_cli_secret_env(os.environ)
        env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = "16384"
        return env
    env = {}
    for k in ("PATH", "LANG", "LC_ALL", "TERM", "USER", "LOGNAME",
              "SHELL", "TMPDIR", "XDG_RUNTIME_DIR", "NODE_PATH",
              "NVM_DIR", "NVM_BIN", "NVM_INC"):
        if k in os.environ:
            env[k] = os.environ[k]
    slot_home = _ensure_slot_home(slot)
    auth_source = "env_token"
    if slot_home:
        # Docker/host 래퍼가 격리 HOME에 credential을 staging하고 CLI의
        # refresh 결과를 검증 후 atomic replace한다. env 토큰은 주입하지 않는다.
        env["HOME"] = slot_home
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        env["CLAUDE_OAUTH_SLOT"] = str(slot)
        env["CLAUDE_SLOT_CREDENTIALS_FILE"] = str(_slot_credentials_path(slot))
        env["CLAUDE_SLOT_CREDENTIAL_LOCK_FILE"] = str(
            _slot_credentials_path(slot).with_name(".credentials.lock")
        )
        auth_source = "slot_credentials"
    elif slot and _slot_credentials_path(slot).exists():
        # 2026-09-16: 슬롯 1/2 로 한정돼 있던 것을 자격증명 파일이 있는 모든
        # 슬롯으로 넓혔다. 슬롯3(진아) 을 추가해도 이 분기에 걸리지 않아
        # 깨진 자격증명이 낡은 env 토큰 뒤에 숨는 문제가 있었다.
        # Do not hide a malformed credential behind a potentially stale env
        # access token. _pick_auth normally excludes this slot before execution.
        env["HOME"] = _ensure_relay_home()
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        auth_source = "invalid_slot_credentials"
    else:
        env["HOME"] = _ensure_relay_home()
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    logger.info("claude_auth_source=%s slot=%s cli_mode=%s",
                auth_source,
                slot or "-", cli_mode or "-")
    env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = "16384"
    return env


def _session_key(aads_session_id, slot, model=None):
    """세션 매핑 키. 슬롯을 포함해 계정별로 CLI 세션을 따로 보관한다.

    예전에는 aads_session_id 하나만 키로 썼다. 슬롯1에서 만든 CLI 세션을 슬롯2
    토큰으로 --resume 하면 계정 불일치로 실패하므로, 폴백 전에 매핑을 통째로
    지워야 했다. 그 순간 도구 호출 이력이 사라져 이미 끝낸 작업(파일 생성,
    git commit)을 재개된 세션이 다시 수행했다 — 2026-09-12 중복 커밋의 원인.
    슬롯을 키에 넣으면 각 계정이 자기 세션을 유지하므로 폐기가 필요 없다.
    """
    return session_key(aads_session_id, slot, model)


def _session_keys_for(aads_session_id):
    """해당 대화에 속한 모든 슬롯 키(레거시 키 포함)."""
    if not aads_session_id:
        return []
    prefix = aads_session_id + "@"
    return [k for k in list(_session_map) if k == aads_session_id or k.startswith(prefix)]


def _load_session_map():
    global _session_map
    try:
        if _SESSION_MAP_FILE.exists():
            _session_map = json.loads(_SESSION_MAP_FILE.read_text())
            logger.info("Loaded %d session mappings", len(_session_map))
    except Exception as e:
        logger.warning("Failed to load session map: %s", e)
        _session_map = {}


def _save_session_map():
    try:
        _SESSION_MAP_FILE.write_text(json.dumps(_session_map))
    except Exception as e:
        logger.warning("Failed to save session map: %s", e)


def _short_session(session_id):
    return (session_id or "default")[:8]


_CLIENT_DISCONNECT_MARKERS = (
    "cannot write to closing transport",
    "connection reset by peer",
    "broken pipe",
    "transport is closing",
    "connection lost",
    "client disconnected",
)


def _is_client_disconnect_error(exc):
    text = str(exc or "").lower()
    if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
        return True
    return any(marker in text for marker in _CLIENT_DISCONNECT_MARKERS)


async def _stream_prepare(response, request):
    try:
        return await response.prepare(request)
    except Exception as exc:
        if _is_client_disconnect_error(exc):
            raise ConnectionResetError(str(exc))
        raise


_STREAM_WRITE_LOCKS = weakref.WeakKeyDictionary()
_PATROL_DISPATCHES = {}
_PATROL_TOOL_TIMEOUT_SEC = float(os.getenv("AADS_PATROL_TOOL_TIMEOUT_SEC", "60"))


class _PendingPatrolRequest:
    def __init__(self, future, deadline_at, session_id, execution_id, tool, request):
        self.future = future
        self.deadline_at = deadline_at
        self.session_id = session_id
        self.execution_id = execution_id
        self.tool = tool
        self.claimed = False
        self.caller = asyncio.current_task()
        self.transport = getattr(request, "transport", None)

    def disconnected(self):
        # aiohttp does not necessarily cancel the handler on peer disconnect.
        return (self.transport is None or self.transport.is_closing()
                or getattr(self.caller, "cancelling", lambda: False)())


class _RelayPatrolDispatch:
    def __init__(self, dispatch_id, session_id, execution_id, response, ttl_sec=None):
        self.dispatch_id = dispatch_id
        self.session_id = session_id
        self.execution_id = execution_id
        self.response = response
        self.expires_at = time.monotonic() + float(ttl_sec if ttl_sec is not None else _MAX_LEASE_SEC)
        self.closed = False
        self.pending = {}
        self.seen_request_ids = set()

    def is_alive(self):
        return (not self.closed) and time.monotonic() < self.expires_at

    def close(self):
        self.closed = True
        for request_id, entry in list(self.pending.items()):
            fut = entry.future if isinstance(entry, _PendingPatrolRequest) else entry
            if not fut.done():
                fut.set_exception(RuntimeError("patrol_dispatch_closed"))
        self.pending.clear()


def _open_patrol_dispatch(body, session_id, response):
    dispatch_id = str((body or {}).get("patrol_dispatch_id") or "").strip()
    execution_id = str((body or {}).get("execution_id") or "").strip()
    sid = str(session_id or "").strip()
    if not dispatch_id or not execution_id or not sid:
        return None
    if dispatch_id in _PATROL_DISPATCHES:
        logger.warning("patrol_dispatch_duplicate_ignored session=%s", _short_session(sid))
        return None
    dispatch = _RelayPatrolDispatch(dispatch_id, sid, execution_id, response)
    _PATROL_DISPATCHES[dispatch_id] = dispatch
    return dispatch


def _close_patrol_dispatch(dispatch):
    if dispatch is None:
        return
    if _PATROL_DISPATCHES.get(dispatch.dispatch_id) is dispatch:
        _PATROL_DISPATCHES.pop(dispatch.dispatch_id, None)
    dispatch.close()


async def _stream_write(response, payload):
    lock = _STREAM_WRITE_LOCKS.get(response)
    if lock is None:
        lock = asyncio.Lock()
        try:
            _STREAM_WRITE_LOCKS[response] = lock
        except TypeError:
            lock = None
    try:
        if lock is not None:
            async with lock:
                return await response.write(payload)
        return await response.write(payload)
    except Exception as exc:
        if _is_client_disconnect_error(exc):
            raise ConnectionResetError(str(exc))
        raise


async def _stream_write_eof(response):
    try:
        return await response.write_eof()
    except Exception as exc:
        if _is_client_disconnect_error(exc):
            raise ConnectionResetError(str(exc))
        raise


def _resolve_cli_command(kind):
    configured = (CLAUDE_BIN if kind == "claude" else CODEX_BIN).strip()
    if kind == "claude" and configured in ("", "claude") and _CLAUDE_WRAPPER.exists():
        return {
            "kind": kind,
            "mode": "docker_wrapper",
            "argv": [str(_CLAUDE_WRAPPER)],
            "resolved": str(_CLAUDE_WRAPPER),
        }

    target = configured or ("claude" if kind == "claude" else "codex")
    if os.path.sep in target or target.startswith("."):
        expanded = str(Path(target).expanduser())
        return {
            "kind": kind,
            "mode": "explicit_path",
            "argv": [expanded],
            "resolved": expanded,
        }

    resolved = shutil.which(target)
    return {
        "kind": kind,
        "mode": "path_lookup",
        "argv": [resolved or target],
        "resolved": resolved or target,
    }


def _preflight_cli_command(meta):
    cmd = (meta or {}).get("resolved") or ""
    if not cmd:
        return {"ok": False, "error_type": "missing_binary", "detail": "empty command"}

    cmd_path = Path(cmd)
    if os.path.isabs(cmd) or cmd.startswith("."):
        if not cmd_path.exists():
            return {"ok": False, "error_type": "missing_binary", "detail": cmd}
        if not os.access(cmd, os.X_OK):
            return {"ok": False, "error_type": "not_executable", "detail": cmd}
        return {"ok": True, "detail": cmd}

    resolved = shutil.which(cmd)
    if not resolved:
        return {"ok": False, "error_type": "missing_binary", "detail": cmd}
    return {"ok": True, "detail": resolved}


def _copy_server_cfg(cfg):
    return {
        "command": (cfg or {}).get("command", ""),
        "args": list((cfg or {}).get("args", []) or []),
        "cwd": (cfg or {}).get("cwd"),
        "env": dict((cfg or {}).get("env", {}) or {}),
    }


_CLI_STRIPPED_SECRET_ENV_KEYS = frozenset({
    "CLAUDE_RELAY_SHARED_SECRET",
    "CLAUDE_RELAY_SHARED_SECRET_FILE",
    "AADS_MONITOR_KEY",
    "AADS_HANDOVER_WRITE_KEY",
    "AADS_HANDOVER_WRITE_KEY_SHA256",
    "JWT_SECRET_KEY",
    "CODEX_SHELL_AUDIT_HMAC_KEY",
})

_CODEX_EXTRA_STRIPPED_ENV_KEYS = frozenset({
    "OPENAI_BASE_URL",
    "OPENAI_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_AUTH_TOKEN_2",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_OAUTH_TOKEN_2",
})


def _strip_cli_secret_env(env):
    """Strip relay shared secrets and admin/auth keys from CLI subprocess env."""
    cleaned = dict(env)
    for key in _CLI_STRIPPED_SECRET_ENV_KEYS:
        cleaned.pop(key, None)
    return cleaned


def _turn_env(env, execution_id):
    """Replace any inherited turn ID and strip relay secrets from CLI env."""
    updated = _strip_cli_secret_env(env)
    updated["AADS_EXECUTION_ID"] = str(execution_id or "").strip()
    return updated


def _resolve_active_mcp_container():
    container = (os.getenv("AADS_MCP_CONTAINER") or "").strip()
    if container:
        return container
    active_file = Path(os.getenv(
        "AADS_ACTIVE_CONTAINER_FILE",
        str(_REPO_ROOT / ".active_container"),
    ))
    try:
        text = active_file.read_text(encoding="utf-8").strip()
        if text:
            return text
    except OSError:
        pass
    return "aads-server"


def _inject_patrol_dispatch_into_cfg(cfg, dispatch_id):
    """Bind AADS_PATROL_DISPATCH_ID only for verified AADS MCP bridge paths.

    Never place shared secrets in CLI-visible MCP configs. Unrecognized paths
    are returned unchanged so they remain fail-closed (patrol_owner_lost).
    """
    value = str(dispatch_id or "").strip()
    updated = _copy_server_cfg(cfg)
    if not value:
        return updated

    cmd = str(updated.get("command", "") or "").strip()
    cmd_name = Path(cmd).name if cmd else ""
    args = list(updated.get("args", []) or [])
    env_map = _strip_cli_secret_env(updated.get("env", {}) or {})

    if cmd_name == "mcp-active-bridge.sh":
        # Expand to docker exec directly so scripts/mcp-active-bridge.sh stays untouched.
        safe_sid = str(env_map.get("AADS_SESSION_ID") or "default")
        exec_id = str(env_map.get("AADS_EXECUTION_ID") or "")
        resident_mode = str(env_map.get("AADS_TOOL_RESIDENT_MODE") or os.getenv("AADS_TOOL_RESIDENT_MODE", "0"))
        resident_list = str(env_map.get("AADS_TOOL_RESIDENT_LIST") or os.getenv("AADS_TOOL_RESIDENT_LIST", ""))
        container = _resolve_active_mcp_container()
        env_map["AADS_PATROL_DISPATCH_ID"] = value
        updated["command"] = shutil.which("docker") or "docker"
        updated["args"] = [
            "exec", "-i",
            "-e", "AADS_SESSION_ID=" + safe_sid,
            "-e", "AADS_EXECUTION_ID=" + exec_id,
            "-e", "AADS_PATROL_DISPATCH_ID=" + value,
            "-e", "AADS_TOOL_RESIDENT_MODE=" + resident_mode,
            "-e", "AADS_TOOL_RESIDENT_LIST=" + resident_list,
            container,
            "python3", "-m", "mcp_servers.aads_tools_bridge",
        ]
        updated["env"] = env_map
        return updated

    if cmd_name == "docker" and args[:1] == ["exec"] and "mcp_servers.aads_tools_bridge" in args:
        filtered = []
        i = 0
        while i < len(args):
            if args[i] in ("-e", "--env") and i + 1 < len(args) and str(args[i + 1]).split("=", 1)[0] == "AADS_PATROL_DISPATCH_ID":
                i += 2
            elif str(args[i]).startswith(("--env=AADS_PATROL_DISPATCH_ID", "-eAADS_PATROL_DISPATCH_ID")):
                i += 1
            else:
                filtered.append(args[i])
                i += 1
        insert_at = 2 if filtered[:2] == ["exec", "-i"] else 1
        filtered[insert_at:insert_at] = ["-e", "AADS_PATROL_DISPATCH_ID=" + value]
        env_map["AADS_PATROL_DISPATCH_ID"] = value
        updated["args"] = filtered
        updated["env"] = env_map
        return updated

    if cmd_name.startswith("python") and args[:2] == ["-m", "mcp_servers.aads_tools_bridge"]:
        env_map["AADS_PATROL_DISPATCH_ID"] = value
        updated["env"] = env_map
        return updated

    return updated


def _inject_execution_into_cfg(cfg, execution_id):
    updated = _copy_server_cfg(cfg)
    value = str(execution_id or "").strip()
    updated["env"]["AADS_EXECUTION_ID"] = value
    if Path(str(updated.get("command", ""))).name == "docker":
        args = updated["args"]
        filtered = []
        i = 0
        while i < len(args):
            if args[i] in ("-e", "--env") and i + 1 < len(args) and str(args[i + 1]).split("=", 1)[0] == "AADS_EXECUTION_ID":
                i += 2
            elif str(args[i]).startswith(("--env=AADS_EXECUTION_ID", "-eAADS_EXECUTION_ID")):
                i += 1
            else:
                filtered.append(args[i])
                i += 1
        if filtered and filtered[0] == "exec":
            filtered[1:1] = ["-e", "AADS_EXECUTION_ID=" + value]
        updated["args"] = filtered
    return updated


def _inject_session_into_cfg(cfg, session_id):
    safe_sid = session_id or "default"
    updated = _copy_server_cfg(cfg)
    env_map = dict(updated.get("env", {}) or {})
    env_map["AADS_SESSION_ID"] = safe_sid
    updated["env"] = env_map

    if Path(str(updated.get("command", ""))).name == "docker":
        args = list(updated.get("args", []) or [])
        new_args = []
        skip_next = False
        found_session = False
        for i, arg in enumerate(args):
            if skip_next:
                skip_next = False
                continue
            if arg == "-e" and i + 1 < len(args) and str(args[i + 1]).startswith("AADS_SESSION_ID="):
                new_args.extend(["-e", "AADS_SESSION_ID=" + safe_sid])
                skip_next = True
                found_session = True
            else:
                new_args.append(arg)
        if not found_session:
            insert_at = 1
            if new_args[:2] == ["exec", "-i"]:
                insert_at = 2
            elif new_args[:1] == ["exec"]:
                insert_at = 1
            new_args[insert_at:insert_at] = ["-e", "AADS_SESSION_ID=" + safe_sid]
        updated["args"] = new_args
    return updated


def _build_docker_bridge_cfg(session_id, base_cfg=None):
    safe_sid = session_id or "default"
    cfg = {
        "command": str(_REPO_ROOT / "scripts" / "mcp-active-bridge.sh"),
        "args": [],
        "cwd": None,
        "env": dict((base_cfg or {}).get("env", {}) or {}),
        "_path_mode": "active_docker_exec",
    }
    cfg["env"]["AADS_SESSION_ID"] = safe_sid
    return cfg


def _build_python_bridge_cfg(session_id, base_cfg=None):
    safe_sid = session_id or "default"
    env_map = dict((base_cfg or {}).get("env", {}) or {})
    existing_pythonpath = env_map.get("PYTHONPATH") or os.environ.get("PYTHONPATH", "")
    path_parts = [str(_REPO_ROOT)]
    if existing_pythonpath:
        path_parts.append(existing_pythonpath)
    env_map["PYTHONPATH"] = os.pathsep.join(
        [part for idx, part in enumerate(path_parts) if part and part not in path_parts[:idx]]
    )
    env_map["AADS_SESSION_ID"] = safe_sid
    return {
        "command": shutil.which(_MCP_BRIDGE_PYTHON) or _MCP_BRIDGE_PYTHON,
        "args": ["-m", "mcp_servers.aads_tools_bridge"],
        "cwd": str(_REPO_ROOT),
        "env": env_map,
        "_path_mode": "python3.11_direct",
    }


def _candidate_signature(cfg):
    args = []
    for arg in list((cfg or {}).get("args", []) or []):
        text = str(arg)
        if text.startswith("AADS_SESSION_ID="):
            text = "AADS_SESSION_ID=*"
        args.append(text)
    env_items = []
    for key, value in sorted(dict((cfg or {}).get("env", {}) or {}).items()):
        text = str(value)
        if key == "AADS_SESSION_ID":
            text = "*"
        env_items.append((str(key), text))
    return (
        (cfg or {}).get("command", ""),
        tuple(args),
        (cfg or {}).get("cwd") or "",
        tuple(env_items),
    )


def _candidate_mcp_cfgs(session_id, base_cfg=None):
    candidates = []
    if base_cfg and base_cfg.get("command"):
        template_cfg = _inject_session_into_cfg(base_cfg, session_id)
        template_cfg["_path_mode"] = "template"
        candidates.append(template_cfg)

    if _MCP_BRIDGE_MODE in ("auto", "docker", "docker_exec"):
        candidates.append(_build_docker_bridge_cfg(session_id, base_cfg))
    if _MCP_BRIDGE_MODE in ("auto", "direct", "python", "python3.11_direct", "python311_direct"):
        if (_REPO_ROOT / "mcp_servers" / "aads_tools_bridge.py").exists():
            candidates.append(_build_python_bridge_cfg(session_id, base_cfg))

    deduped = []
    seen = set()
    for candidate in candidates:
        signature = _candidate_signature(candidate)
        if signature in seen:
            continue
        seen.add(signature)
        deduped.append(candidate)
    return deduped


def _classify_preflight_detail(detail):
    lowered = (detail or "").lower()
    if "no such container" in lowered:
        return "docker_container_missing"
    if "cannot connect to the docker daemon" in lowered:
        return "docker_daemon_unavailable"
    if "no module named" in lowered or "modulenotfounderror" in lowered:
        return "python_module_missing"
    if "permission denied" in lowered:
        return "permission_denied"
    if "no such file or directory" in lowered:
        return "missing_binary"
    return "preflight_failed"


async def _preflight_mcp_server(name, cfg):
    signature = _candidate_signature(cfg)
    cached = _MCP_PREFLIGHT_CACHE.get(signature)
    now = time.time()
    if cached and (now - cached.get("ts", 0)) < _MCP_PREFLIGHT_CACHE_TTL:
        diag = dict(cached.get("diag", {}))
        diag["cached"] = True
        return diag

    diag = {
        "server": name,
        "path_mode": (cfg or {}).get("_path_mode", "unknown"),
        "command": (cfg or {}).get("command", ""),
        "cwd": (cfg or {}).get("cwd"),
        "ok": False,
        "cached": False,
        "error_type": "",
        "detail": "",
    }
    proc = None
    try:
        env = dict(os.environ)
        env.update(dict((cfg or {}).get("env", {}) or {}))
        proc = await asyncio.create_subprocess_exec(
            cfg.get("command", ""),
            *list(cfg.get("args", []) or []),
            # systemd supplies /dev/null as stdin. A stdio MCP server treats
            # that EOF as a clean shutdown, which is not a startup failure.
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cfg.get("cwd") or None,
            env=env,
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=_MCP_PREFLIGHT_TIMEOUT_SEC)
            stdout = (await proc.stdout.read()).decode("utf-8", errors="replace")[:500]
            stderr = (await proc.stderr.read()).decode("utf-8", errors="replace")[:500]
            detail = (stderr or stdout or ("exit=%s" % proc.returncode)).strip()
            diag.update({
                "ok": False,
                "returncode": proc.returncode,
                "stdout": stdout,
                "stderr": stderr,
                "detail": detail,
                "error_type": _classify_preflight_detail(detail),
            })
        except asyncio.TimeoutError:
            diag["ok"] = True
    except Exception as exc:
        detail = str(exc)
        diag.update({
            "ok": False,
            "detail": detail,
            "error_type": _classify_preflight_detail(detail),
        })
    finally:
        if proc and proc.returncode is None:
            # Close the protocol input first so docker exec can also reap the
            # bridge inside the container instead of leaving an orphan there.
            if proc.stdin is not None:
                proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), timeout=1)
            except asyncio.TimeoutError:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=1)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                except ProcessLookupError:
                    await proc.wait()

    _MCP_PREFLIGHT_CACHE[signature] = {"ts": time.time(), "diag": dict(diag)}
    return diag


async def _resolve_aads_tools_cfg(session_id, relay_name, base_cfg=None):
    failures = []
    for candidate in _candidate_mcp_cfgs(session_id, base_cfg):
        diag = await _preflight_mcp_server("aads-tools", candidate)
        if diag.get("ok"):
            logger.info(
                "%s_relay_preflight_ok: session=%s mcp_mode=%s command=%s",
                relay_name,
                _short_session(session_id),
                diag.get("path_mode", "unknown"),
                candidate.get("command", ""),
            )
            cleaned = {k: v for k, v in candidate.items() if not str(k).startswith("_")}
            return cleaned, diag, failures
        failures.append(diag)
        logger.warning(
            "%s_relay_preflight_fail: session=%s mcp_mode=%s error_type=%s detail=%s",
            relay_name,
            _short_session(session_id),
            diag.get("path_mode", "unknown"),
            diag.get("error_type", "preflight_failed"),
            (diag.get("detail", "") or "")[:240],
        )
    return None, None, failures


def _format_preflight_failures(failures):
    return ", ".join(
        "{0}[{1}]".format(item.get("path_mode", "unknown"), item.get("error_type", "preflight_failed"))
        for item in (failures or [])
    ) or "no candidate"


def _classify_tool_error(raw_content, session_id="", relay_name="", tool_name="", server_name=""):
    text = str(raw_content or "").strip()
    lowered = text.lower()
    if (
        "user cancelled mcp tool call" in lowered
        or "user canceled mcp tool call" in lowered
        or ('"error"' in lowered and '"cancelled"' in lowered)
    ):
        return {
            "is_error": True,
            "error_type": "session_cancelled_mcp_tool_call",
            "cancel_scope": "session",
            "raw_error": text,
            "content": "session cancelled MCP tool call "
            "(relay={0}, session={1}, server={2}, tool={3})".format(
                relay_name or "unknown",
                _short_session(session_id),
                server_name or "aads-tools",
                tool_name or "unknown",
            ),
        }
    return None


def _extract_tool_result_text(content):
    if isinstance(content, list):
        return "\n".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") in ("text", "output_text")
        ).strip()
    return str(content or "").strip()


def _replace_tool_result_content(content, next_text):
    if isinstance(content, list):
        replaced = False
        blocks = []
        for block in content:
            if isinstance(block, dict) and block.get("type") in ("text", "output_text") and not replaced:
                next_block = dict(block)
                next_block["text"] = next_text
                blocks.append(next_block)
                replaced = True
            else:
                blocks.append(block)
        if replaced:
            return blocks
        return [{"type": "text", "text": next_text}]
    return next_text


def _annotate_claude_event(event, session_id):
    evt_type = event.get("type", "")
    if evt_type != "user":
        return event
    msg = event.get("message", {}) or {}
    blocks = msg.get("content", [])
    changed = False
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        classification = _classify_tool_error(
            _extract_tool_result_text(block.get("content")),
            session_id=session_id,
            relay_name="claude",
            server_name=block.get("server", ""),
        )
        if not classification:
            continue
        block["is_error"] = True
        block["aads_error_type"] = classification["error_type"]
        block["aads_cancel_scope"] = classification["cancel_scope"]
        block["aads_raw_error"] = classification["raw_error"][:500]
        block["content"] = _replace_tool_result_content(block.get("content"), classification["content"])
        changed = True
        logger.warning(
            "claude_relay_tool_cancel: session=%s error_type=%s raw=%s",
            _short_session(session_id),
            classification["error_type"],
            classification["raw_error"][:240],
        )
    return event if not changed else event


def _build_mcp_config(session_id, template=None):
    template = template if template is not None else _load_mcp_template(session_id)
    fd, path = tempfile.mkstemp(prefix="mcp_", suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(template, f)
    return path


def _load_mcp_template(session_id, execution_id=""):
    # session_id 빈값 방지: MCP bridge가 세션 컨텍스트를 잃지 않도록 'default' 기본값 주입
    safe_sid = session_id or "default"
    if MCP_TEMPLATE.exists():
        template = json.loads(MCP_TEMPLATE.read_text())
    else:
        template = {"mcpServers": {"aads-tools": {
            "command": str(_REPO_ROOT / "scripts" / "mcp-active-bridge.sh"),
            "args": [],
        }}}
    servers = template.get("mcpServers", {})
    for name, cfg in servers.items():
        injected = _inject_session_into_cfg(cfg, safe_sid)
        if name == "aads-tools":
            injected = _inject_execution_into_cfg(injected, execution_id)
        cfg["args"] = injected.get("args", [])
        cfg["env"] = injected.get("env", {})
    return template


def _toml_basic_string(value):
    return json.dumps(value)


def _extract_text_from_content(content):
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") in ("output_text", "text"):
            parts.append(block.get("text", ""))
    return "".join(parts)


async def _iter_ndjson_lines(stream, timeout_sec, chunk_size=16384, max_line_size=4 * 1024 * 1024):
    """StreamReader에서 NDJSON 라인을 안전하게 복원한다.

    subprocess stdout에 매우 긴 단일 JSON line이 오면 readline()은 내부 limit(약 64KiB)에 걸려
    `Separator is not found, and chunk exceed the limit`를 발생시킬 수 있다.
    청크 기반으로 읽고 newline을 직접 복원해 Codex/Claude 모두 동일하게 처리한다.
    timeout_sec는 다음 stdout 청크를 기다리는 최대 무출력 시간이다.
    """
    buffer = bytearray()
    while True:
        chunk = await asyncio.wait_for(stream.read(chunk_size), timeout=timeout_sec)
        if not chunk:
            break
        buffer.extend(chunk)
        if len(buffer) > max_line_size:
            raise RuntimeError("NDJSON line exceeds max size (%d bytes)" % max_line_size)

        while True:
            newline_idx = buffer.find(b"\n")
            if newline_idx < 0:
                break
            raw = bytes(buffer[:newline_idx]).strip()
            del buffer[:newline_idx + 1]
            if raw:
                yield raw

    tail = bytes(buffer).strip()
    if tail:
        yield tail


def _parse_codex_tool_event(event, session_id="", *, shell_starts=None):
    """Codex --json 이벤트 → 표준 tool_use/tool_result 변환.

    Codex 실제 스키마 (2026-04-17 실측):
      - item.started  + item.type=='mcp_tool_call'         → tool_use
      - item.completed + item.type=='mcp_tool_call'        → tool_result
      - item.started/completed + item.type=='command_execution' → thinking
      - item.completed + item.type=='function_call'        → tool_use (구버전 호환)
      - item.completed + item.type=='function_call_output' → tool_result (구버전 호환)
    """
    evt_type = event.get("type", "")
    item = event.get("item", {}) or {}
    item_type = item.get("type", "")

    # --- MCP 도구 호출 시작 ---
    if evt_type == "item.started" and item_type == "mcp_tool_call":
        args = item.get("arguments", {})
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                pass
        return {
            "type": "tool_use",
            "tool_name": item.get("tool", "") or item.get("name", ""),
            "tool_use_id": item.get("id", "") or item.get("call_id", ""),
            "tool_input": args,
            "server": item.get("server", ""),
        }

    # --- MCP 도구 호출 완료 ---
    if evt_type == "item.completed" and item_type == "mcp_tool_call":
        result = item.get("result") or {}
        error = item.get("error")
        if error:
            content = error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)
            is_error = True
            classification = _classify_tool_error(
                content,
                session_id=session_id,
                relay_name="codex",
                tool_name=item.get("tool", "") or item.get("name", ""),
                server_name=item.get("server", ""),
            )
            if classification:
                content = classification["content"]
        else:
            content_blocks = result.get("content") if isinstance(result, dict) else None
            if isinstance(content_blocks, list):
                content = _extract_text_from_content(content_blocks)
            elif isinstance(result, str):
                content = result
            else:
                content = json.dumps(result, ensure_ascii=False) if result else ""
            is_error = False
            classification = None
        payload = {
            "type": "tool_result",
            "tool_name": item.get("tool", "") or item.get("name", ""),
            "tool_use_id": item.get("id", "") or item.get("call_id", ""),
            "content": content,
            "is_error": is_error,
        }
        if classification:
            payload["error_type"] = classification["error_type"]
            payload["cancel_scope"] = classification["cancel_scope"]
            payload["raw_error"] = classification["raw_error"][:500]
            logger.warning(
                "codex_relay_tool_cancel: session=%s tool=%s raw=%s",
                _short_session(session_id),
                payload.get("tool_name", ""),
                classification["raw_error"][:240],
            )
        return payload

    # --- shell 실행 이벤트 ---
    # Codex command_execution is already executed by Codex itself. It must not be
    # replayed as an AADS tool_use, because AADS has no "bash" chat tool and the
    # frontend/tool loop would surface unknown_tool:bash errors.
    if evt_type == "item.started" and item_type == "command_execution":
        command = item.get("input", "") or item.get("command", "")
        item_id = item.get("id")
        if shell_starts is not None and isinstance(item_id, str) and item_id:
            shell_starts[item_id] = (command, datetime.now(timezone.utc))
        return {
            "type": "thinking",
            "thinking": "[명령 실행 시작] %s" % str(command)[:240],
        }

    if evt_type == "item.completed" and item_type == "command_execution":
        output = item.get("aggregated_output", "") or ""
        exit_code = item.get("exit_code", 0)
        if shell_starts is not None and codex_shell_exec_audit is not None:
            try:
                item_id = item.get("id")
                command, started_at = None, None
                if isinstance(item_id, str) and item_id:
                    command, started_at = shell_starts.pop(item_id, (None, None))
                command = command or item.get("input") or item.get("command") or ""
                codex_shell_exec_audit.record_command_execution(
                    session_id, str(command), item.get("exit_code"), str(output),
                    started_at=started_at, finished_at=datetime.now(timezone.utc), item_id=item_id,
                )
            except Exception:
                logger.warning("codex_shell_audit_event_failed")
        status = "실패" if exit_code else "완료"
        return {
            "type": "thinking",
            "thinking": "[명령 실행 %s] exit=%s output=%s" % (status, exit_code, str(output)[:500]),
        }

    # --- 구버전 호환 (function_call / function_call_output) ---
    if evt_type == "item.completed" and item_type == "function_call":
        return {
            "type": "tool_use",
            "tool_name": item.get("name", ""),
            "tool_use_id": item.get("call_id", "") or item.get("id", ""),
            "tool_input": item.get("arguments", {}),
        }
    if evt_type == "item.completed" and item_type == "function_call_output":
        output = item.get("output")
        if not isinstance(output, str):
            output = json.dumps(output, ensure_ascii=False) if output is not None else ""
        return {
            "type": "tool_result",
            "tool_name": item.get("name", ""),
            "tool_use_id": item.get("call_id", "") or item.get("id", ""),
            "content": output,
        }

    if evt_type == "function_call_output":
        output = event.get("output")
        if not isinstance(output, str):
            output = json.dumps(output, ensure_ascii=False) if output is not None else ""
        return {
            "type": "tool_result",
            "tool_name": event.get("name", ""),
            "tool_use_id": event.get("call_id", "") or event.get("id", ""),
            "content": output,
        }

    return None


def _codex_accounts():
    """계정 홈 목록을 우선순위 순으로 돌려준다.

    상태(priority, rate_limited_until)는 codex_usage.py 가 DB 에서 내려받아
    state.json 에 써 둔다. 릴레이가 DB 나 API 에 직접 붙지 않는 이유는
    _read_db_oauth_rows() 주석과 같다 — 조회가 실패해도 인증이 끊기면 안 된다.
    """
    out = []
    state = {}
    try:
        with open(_CODEX_ACCOUNTS_ROOT / "state.json") as fh:
            state = {a.get("key_name"): a for a in (json.load(fh).get("accounts") or [])}
    except (OSError, ValueError):
        pass  # 상태가 없으면 디렉터리 순서만 보고 고른다

    now = time.time()
    for home in sorted(_CODEX_ACCOUNTS_ROOT.glob("*/auth.json")):
        key_name = home.parent.name
        meta = state.get(key_name, {})
        if meta.get("is_active") is False:
            continue
        until = meta.get("rate_limited_until_epoch")
        if until and float(until) > now:
            continue
        out.append((int(meta.get("priority", 99)), key_name, home))
    out.sort()
    return out


def _pick_codex_account(session_id, codex_dir, account_order=None):
    """세션에 계정 하나를 고정 배정한다.

    한 세션이 중간에 계정을 갈아타면 한도 추적도 로그 추적도 깨진다. 그래서
    한 번 고른 계정을 세션 홈에 적어두고 다음 턴에도 같은 것을 쓴다. 단 그
    계정이 한도에 걸렸으면 다시 고른다.
    """
    marker = codex_dir / "account.json"
    available = _codex_accounts()
    if account_order is not None:
        requested = [str(name) for name in account_order if str(name).strip()]
        rank = {name: index for index, name in enumerate(requested)}
        # API가 회사 배정에 따라 제외한 계정은 여기서 다시 후보로 살리지 않는다.
        available = [item for item in available if item[1] in rank]
        available.sort(key=lambda item: rank[item[1]])
    if not available:
        return None, "none"

    try:
        pinned = json.loads(marker.read_text()).get("key_name")
    except (OSError, ValueError):
        pinned = None
    if pinned and (not account_order or pinned == available[0][1]):
        for _, key_name, auth_path in available:
            if key_name == pinned:
                return auth_path, "pinned"

    _, key_name, auth_path = available[0]
    try:
        marker.write_text(json.dumps({"key_name": key_name, "bound_at": time.time()}))
    except OSError as exc:
        logger.warning("codex account marker 기록 실패 session=%s err=%s", session_id, exc)
    return auth_path, ("rebound" if pinned else "new")


class _ReservedAccountUnavailable(RuntimeError):
    """Do not substitute a default account for a subscription reservation."""


def _build_codex_home(session_id, mcp_cfg=None, account_order=None, sandbox_mode=None, *, strict_account=False, patrol_dispatch_id=""):
    _CODEX_HOME_ROOT.mkdir(parents=True, exist_ok=True)
    safe_session = re.sub(r"[^A-Za-z0-9_.-]+", "_", session_id or "default")
    if strict_account:
        if (not isinstance(account_order, list) or len(account_order) != 1
                or not isinstance(account_order[0], str) or not account_order[0].strip()):
            raise _ReservedAccountUnavailable()
        # A concurrent normal chat must not rebind a reserved patrol's HOME.
        hash_parts = [session_id, account_order]
        if patrol_dispatch_id:
            hash_parts.append(patrol_dispatch_id)
        safe_session = "patrol-" + hashlib.sha256(json.dumps(hash_parts).encode()).hexdigest()
    home = _CODEX_HOME_ROOT / safe_session
    codex_dir = home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)

    # auth.json 을 계정 홈에서 세션 HOME 으로 심볼릭 링크
    # → HOME 분리로 인한 401 Unauthorized 방지 (ChatGPT OAuth 공유)
    #
    # 2026-09-16 이전에는 /root/.codex/auth.json 으로 고정돼 있었다. 그래서
    # DB 에 코덱스 계정을 더 등록해도(CODEX_OAUTH_JINAH) CLI 는 계속 한 계정만
    # 봤고, 그 계정 하나가 주간 한도를 다 썼다. 계정 홈에서 고르도록 바꾼다.
    # 설계: aads-docs/docs/PRD-LLM-ACCOUNT-RUNTIME-BINDING-v1.0.md
    account_auth, how = _pick_codex_account(
        session_id, codex_dir, account_order=account_order,
    )
    if strict_account and (account_auth is None or not account_auth.is_file()
                           or account_auth.parent.name != account_order[0]):
        raise _ReservedAccountUnavailable()
    default_auth = account_auth or Path("/root/.codex/auth.json")
    if account_auth is None:
        # 계정 홈이 하나도 없으면 옛 경로로 돌아간다. 계정 관리가 덜 끝난
        # 상태에서 코덱스 호출 자체가 죽는 것이 더 나쁘다.
        how = "legacy"
    session_auth = codex_dir / "auth.json"
    if default_auth.exists():
        try:
            if session_auth.is_symlink() or session_auth.exists():
                session_auth.unlink()
            session_auth.symlink_to(default_auth)
            logger.info("codex_account_bound session=%s account=%s how=%s",
                        session_id, default_auth.parent.name, how)
        except Exception as exc:
            if strict_account:
                raise _ReservedAccountUnavailable() from exc
            logger.warning("Codex auth.json symlink 실패 session=%s err=%s", session_id, exc)
    else:
        if strict_account:
            raise _ReservedAccountUnavailable()
        logger.error("codex 자격증명 파일이 없다 path=%s session=%s", default_auth, session_id)

    mcp_cfg = mcp_cfg if mcp_cfg is not None else _load_mcp_template(session_id)
    server_cfg = (mcp_cfg.get("mcpServers", {}) or {}).get("aads-tools", {})
    command = server_cfg.get("command", "docker")
    args = server_cfg.get("args", [])

    # TOML 구조: 최상위(globals) → [projects."..."] → [mcp_servers.aads-tools]
    # 참고: https://developers.openai.com/codex/mcp
    cfg_lines = [
        # --- globals (공식 스펙: approval_policy, sandbox_mode, model_reasoning_effort) ---
        'approval_policy = ' + _toml_basic_string(_CODEX_APPROVAL_POLICY),
        'sandbox_mode = ' + _toml_basic_string(sandbox_mode or _CODEX_SANDBOX_MODE),
        'model_reasoning_effort = "high"',
        "",
    ]

    trusted_paths = []
    for candidate in ((_CODEX_DEFAULT_CWD,) + tuple(_CODEX_CWD_MAP.values()) + _CODEX_ADD_DIRS):
        candidate = str(candidate or "").strip()
        if candidate and candidate not in trusted_paths:
            trusted_paths.append(candidate)
    for trusted_path in trusted_paths:
        cfg_lines.extend([
            '[projects.' + _toml_basic_string(trusted_path) + ']',
            'trust_level = "trusted"',
            "",
        ])

    cfg_lines.extend([
        # --- [mcp_servers.aads-tools] ---
        "[mcp_servers.aads-tools]",
        "command = " + _toml_basic_string(command),
        "args = [" + ", ".join(_toml_basic_string(arg) for arg in args) + "]",
        # --- 공식 스펙: startup_timeout_sec, tool_timeout_sec ---
        "startup_timeout_sec = 30",
        "tool_timeout_sec = 120",
    ])

    cwd = server_cfg.get("cwd")
    if cwd:
        cfg_lines.append("cwd = " + _toml_basic_string(cwd))

    env_map = server_cfg.get("env", {}) or {}
    if env_map:
        cfg_lines.extend([
            "",
            "[mcp_servers.aads-tools.env]",
        ])
        for key, value in env_map.items():
            cfg_lines.append("{0} = {1}".format(key, _toml_basic_string(value)))

    config_path = codex_dir / "config.toml"
    next_config_text = "\n".join(cfg_lines) + "\n"

    current_config_text = ""
    if config_path.exists():
        try:
            current_config_text = config_path.read_text()
        except Exception as exc:
            logger.warning("Codex config.toml read 실패 session=%s err=%s", session_id, exc)

    current_hash = hashlib.sha256(current_config_text.encode("utf-8")).hexdigest()
    next_hash = hashlib.sha256(next_config_text.encode("utf-8")).hexdigest()
    if current_hash != next_hash:
        config_path.write_text(next_config_text)
        logger.info(f"[codex] config.toml refreshed for session={session_id or 'default'}")
    else:
        logger.debug(f"[codex] config.toml unchanged for session={session_id or 'default'}")

    return str(home)


# 세션 추론 강도(effort) — 실행 중인 CLI 프로세스는 바꿀 수 없다. 요청마다 새로 띄우는
# 프로세스의 인자로만 전달하고, 실제로 인자에 실었을 때만 effort_ack 로 앱에 알린다.
# claude CLI 는 잘못된 값을 경고만 하고 무시하고, codex 는 값을 검증하지 않으므로 여기서 거른다.
_CLAUDE_EFFORT_VALUES = ("low", "medium", "high", "xhigh", "max")
_CODEX_EFFORT_VALUES = ("low", "medium", "high", "xhigh")


def _normalize_effort(value, allowed):
    value = str(value or "").strip().lower()
    return value if value in allowed else ""


async def _write_effort_ack(response, effort):
    if not effort:
        return
    try:
        await _stream_write(response, json.dumps({"type": "effort_ack", "effort": effort}).encode() + b"\n")
    except Exception as exc:  # 끊김은 이후 출력 쓰기에서 다시 감지되어 정리된다
        logger.debug("effort_ack write failed: %s", str(exc)[:120])


# claude CLI 의 `--input-format stream-json` 은 줄 단위 user 메시지 envelope 만 읽는다.
# content 배열을 그대로 쓰면 CLI 가 오류도 출력도 없이 rc=0 으로 끝난다(2026-10-06 실측).
def _build_stream_json_stdin(content_blocks, system_prompt="", is_resume=False):
    blocks = list(content_blocks)
    if system_prompt and not is_resume:
        blocks.insert(0, {"type": "text", "text": "[SYSTEM PROMPT]\n" + system_prompt + "\n\n[CONVERSATION]\n"})
    envelope = {"type": "user", "message": {"role": "user", "content": blocks}}
    return json.dumps(envelope) + "\n"


def _cli_error_body(event, limit=400):
    """CLI 이벤트가 실패를 말하면 그 본문을, 아니면 None.

    result 이벤트의 실패는 `is_error` + `errors` 배열로 오고 `result` 가 비어
    있을 수 있다(Agent SDK ResultMessage.errors).
    """
    evt_type = event.get("type", "")
    if not (evt_type == "error" or event.get("error")
            or (evt_type == "result" and event.get("is_error"))):
        return None
    return redact_secret_text(json.dumps(event, ensure_ascii=False))[:limit]


def _error_item_text(item):
    if isinstance(item, dict):
        msg = item.get("message") or item.get("error") or item.get("detail")
        return str(msg) if msg else json.dumps(item, ensure_ascii=False)
    return str(item)


def _result_error_text(event):
    result = event.get("result")
    if result:
        return str(result)
    errors = event.get("errors")
    if errors:
        if not isinstance(errors, (list, tuple)):
            errors = [errors]
        return "; ".join(_error_item_text(e) for e in errors)
    return "CLI error"


def _cli_failure_detail(stderr_text, error_bodies, limit=1000):
    # 둘 다 있으면 각자 절반씩(라벨·구분 공백 포함) — 긴 stderr 가 오류 본문을 밀어내지 않게.
    both = bool(stderr_text) and bool(error_bodies)
    stderr_budget = limit // 2 if both else limit
    events_budget = limit - stderr_budget - 1 if both else limit
    parts = []
    if stderr_text:
        parts.append(("stderr=" + redact_secret_text(str(stderr_text).strip()))[:stderr_budget])
    if error_bodies:
        parts.append(("error_events=" + redact_secret_text(" | ".join(error_bodies)))[:events_budget])
    return " ".join(parts)


async def handle_stream(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)

    if not isinstance(body, dict):
        return web.json_response({"error": "JSON object required"}, status=400)
    system_prompt = body.get("system_prompt", "")
    messages_text = body.get("messages_text", "")
    content_blocks = body.get("content_blocks")
    model = body.get("model", "claude-opus")
    aads_session_id = body.get("session_id", "")
    fresh_session = body.get("fresh_session") is True
    effort = _normalize_effort(body.get("effort"), _CLAUDE_EFFORT_VALUES)

    if not messages_text and not content_blocks:
        return web.json_response({"error": "messages_text or content_blocks required"}, status=400)

    use_stream_json_input = bool(content_blocks)
    try:
        cli_model = resolve_model(model)
    except ValueError as exc:
        return web.json_response({"error": str(exc), "error_type": "unsupported_claude_model"}, status=400)
    contract_version = body.get("model_contract_version")
    if contract_version not in (None, CONTRACT_VERSION):
        return web.json_response({"error": "model_contract_version_mismatch"}, status=409)
    # Legacy clients keep their existing resume protocol during a staged rollout.
    resume_model = cli_model if contract_version == CONTRACT_VERSION else None
    observation = ModelObservation(body.get("requested_model", model), cli_model)

    # 세션 조회가 슬롯을 키에 쓰므로 토큰/슬롯 결정이 먼저다.
    auth_source = "proxy"
    force_oauth_refresh = bool(body.get("force_oauth_refresh"))
    if _DIRECT_OAUTH_ENABLED:
        requested_slot = body.get("oauth_slot")
        selected_auth = _pick_auth(
            preferred_slot=requested_slot,
            allow_auth_recovery=force_oauth_refresh,
        )
        token = selected_auth["token"]
        slot = selected_auth["slot"]
        label = selected_auth["label"]
        auth_source = selected_auth["source"]
        if auth_source == "none":
            return web.json_response({
                "error": "OAuth credentials missing or invalid",
                "error_type": "oauth_credentials_unavailable",
                "requested_slot": requested_slot or "auto",
            }, status=401)
        logger.info(
            "Direct OAuth: slot=%s label=%s source=%s (requested=%s)",
            slot, label, auth_source, requested_slot or "auto",
        )
    else:
        token, slot, label = "", "0", "proxy"

    if fresh_session and str(body.get("oauth_slot", "")) != slot:
        return web.json_response({"error": "fresh_session_slot_mismatch"}, status=409)

    _resume_key = _session_key(aads_session_id, slot, resume_model) if aads_session_id else ""
    cli_session_id = _session_map.get(_resume_key) if _resume_key and not fresh_session else None
    if cli_session_id is not None:
        _fails = _resume_failures.get(_resume_key, 0)
        if _fails >= _RESUME_DROP_AFTER:
            _session_map.pop(_resume_key, None)
            _resume_failures.pop(_resume_key, None)
            _save_session_map()
            cli_session_id = None
            logger.warning("Dropped unusable session mapping: key=%s", _resume_key[:20])
        elif _fails >= _RESUME_SKIP_AFTER:
            cli_session_id = None
            logger.info("Skipping resume once after failure: key=%s", _resume_key[:20])
    is_resume = cli_session_id is not None

    mcp_config_path = None
    patrol_dispatch = None
    try:
        async with _SemaphoreLease(
            _semaphore,
            _SEMAPHORE_ACQUIRE_TIMEOUT_SEC,
            "claude",
            aads_session_id,
        ) as _lease:
            claude_meta = _resolve_cli_command("claude")
            claude_preflight = _preflight_cli_command(claude_meta)
            if not claude_preflight.get("ok"):
                logger.error(
                    "claude_relay_preflight_failed: session=%s error_type=%s detail=%s",
                    _short_session(aads_session_id),
                    claude_preflight.get("error_type", "preflight_failed"),
                    claude_preflight.get("detail", ""),
                )
                return web.json_response({
                    "error": "claude_relay_preflight_failed",
                    "error_type": claude_preflight.get("error_type", "preflight_failed"),
                    "detail": claude_preflight.get("detail", ""),
                }, status=503)
            if (
                auth_source == "slot_credentials"
                and claude_meta.get("mode") != "docker_wrapper"
            ):
                slot_wrapper_preflight = _preflight_cli_command({
                    "resolved": str(_SLOT_CREDENTIAL_WRAPPER),
                })
                if not slot_wrapper_preflight.get("ok"):
                    return web.json_response({
                        "error": "claude_slot_wrapper_preflight_failed",
                        "error_type": slot_wrapper_preflight.get("error_type", "preflight_failed"),
                        "detail": slot_wrapper_preflight.get("detail", ""),
                    }, status=503)

            mcp_template = _load_mcp_template(aads_session_id)
            servers = mcp_template.setdefault("mcpServers", {})
            selected_cfg, mcp_diag, mcp_failures = await _resolve_aads_tools_cfg(
                aads_session_id,
                "claude",
                (servers.get("aads-tools", {}) or {}),
            )
            if not selected_cfg:
                failure_text = _format_preflight_failures(mcp_failures)
                logger.error(
                    "claude_relay_mcp_preflight_failed: session=%s failures=%s",
                    _short_session(aads_session_id),
                    failure_text,
                )
                return web.json_response({
                    "error": "relay_mcp_preflight_failed",
                    "error_type": "relay_mcp_preflight_failed",
                    "detail": failure_text,
                }, status=503)
            servers["aads-tools"] = selected_cfg
            servers["aads-tools"] = _inject_execution_into_cfg(servers["aads-tools"], body.get("execution_id"))

            response = web.StreamResponse(status=200, reason="OK", headers={
                "Content-Type": "application/x-ndjson",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            })
            try:
                await _stream_prepare(response, request)
            except ConnectionResetError:
                logger.info(
                    "CLI response prepare skipped: client already closed aads=%s",
                    aads_session_id[:8],
                )
                return response

            patrol_dispatch = _open_patrol_dispatch(body, aads_session_id, response)
            if patrol_dispatch is not None:
                servers["aads-tools"] = _inject_patrol_dispatch_into_cfg(
                    servers["aads-tools"], patrol_dispatch.dispatch_id,
                )
            mcp_config_path = _build_mcp_config(aads_session_id, template=mcp_template)

            if use_stream_json_input:
                stdin_payload = _build_stream_json_stdin(content_blocks, system_prompt, is_resume)
                prompt = None
            else:
                stdin_payload = None
                if is_resume:
                    prompt = messages_text
                else:
                    prompt = messages_text
                    if system_prompt:
                        prompt = "[SYSTEM PROMPT]\n" + system_prompt + "\n\n[CONVERSATION]\n" + messages_text

            agents_json = json.dumps({
                "researcher": {"description": "코드 탐색, DB 조회, 로그 분석, 서버 상태 확인 등 조사가 필요할 때 사용.", "prompt": "당신은 시스템 조사 전문가입니다. MCP 도구를 사용하여 요청된 정보를 정확하게 수집하고 구조화된 보고서로 반환하세요.", "model": "sonnet"},
                "developer": {"description": "코드 수정, 파일 작성, 패치 적용, git 커밋/푸시 등 개발 작업이 필요할 때 사용.", "prompt": "당신은 풀스택 개발자입니다. MCP 도구를 사용하여 요청된 코드 변경을 정확하게 수행하세요.", "model": "sonnet"},
                "qa": {"description": "테스트 실행, 변경사항 검증, 서비스 헬스체크 등 품질 검증이 필요할 때 사용.", "prompt": "당신은 QA 엔지니어입니다. MCP 도구를 사용하여 시스템 상태를 검증하세요.", "model": "sonnet"},
            })

            # ── 옵션별 토큰 비용 — 2026-09-16 실측 ────────────────────────────
            #
            # 질문 한 줄("Reply with exactly: OK")로 옵션을 하나씩 바꿔가며
            # usage(input+cache_creation+cache_read) 합을 잰 값이다.
            #
            #   CLI 맨 상태                      20,440 토큰
            #   내장도구 전부 차단               13,258   ← 아래 목록이 7,182 절감 중
            #   현행(이 cmd 그대로)              17,690
            #   현행 + TodoWrite 차단            17,690   ← **절감 0**
            #   현행 + Task·TodoWrite 차단       15,026   ← 2,664 절감
            #
            # Task 를 빼고 싶어지겠지만 **빼면 안 된다.** Agent 와 Task 는 같은
            # 기능의 두 이름이라 Task 를 막으면 --agents 서브에이전트가 통째로
            # 죽는다(실측: ListAgents 만 남고 "서브에이전트를 사용할 수 없습니다").
            # 14일간 Agent 호출 144회로 실사용 중이다.
            #
            # --agents 제거는 170 토큰뿐이라 가치가 없다.
            # 남은 13,258 은 CLI 자체 시스템 프롬프트라 우리가 손댈 수 없다.
            # 실제 덩어리는 AADS 시스템 프롬프트(26,677토큰)다 —
            # app/services/prompt_compiler.py 상단 예산표 참고.
            cmd = _claude_argv_for_slot(claude_meta, slot) + ["-p", "--output-format", "stream-json", "--verbose",
                   "--model", cli_model, "--mcp-config", mcp_config_path, "--strict-mcp-config",
                   "--allowedTools", "Agent,mcp__aads-tools__*",
                   "--disallowedTools", "Bash,Read,Edit,Write,Glob,Grep,WebFetch,WebSearch,NotebookEdit",
                   "--max-turns", "200", "--agents", agents_json]
            if use_stream_json_input:
                cmd.extend(["--input-format", "stream-json"])
            if is_resume:
                cmd.extend(["--resume", cli_session_id])
            if effort:
                cmd.extend(["--effort", effort])

            _stdin_data = stdin_payload if use_stream_json_input else prompt
            logger.info("CLI: model=%s aads=%s cli=%s resume=%s prompt_len=%d cmd_mode=%s mcp_mode=%s",
                        cli_model, aads_session_id[:8] if aads_session_id else "none",
                        cli_session_id[:8] if cli_session_id else "new", is_resume,
                        len(_stdin_data) if _stdin_data else 0,
                        claude_meta.get("mode", "unknown"),
                        (mcp_diag or {}).get("path_mode", "unknown"))

            cli_env = _turn_env(_build_claude_env(token, slot, claude_meta.get("mode", "")), body.get("execution_id"))
            if force_oauth_refresh:
                cli_env["CLAUDE_SLOT_FORCE_EXCLUSIVE_LOCK"] = "1"
            # AADS-191B-8B: coreutils timeout으로 cmd 감싸기 — OS 레벨 hard kill 안전망
            # Python wait_for가 실패해도, relay가 crash해도, 시간 초과 시 자식 프로세스가 자체 종료됨.
            if _OS_TIMEOUT_ENABLED and os.path.isfile(_OS_TIMEOUT_BIN):
                # --kill-after=10: SIGTERM 보낸 후 10초 안에 안 죽으면 SIGKILL
                # signal=TERM: 먼저 SIGTERM (정상 cleanup 기회)
                effective_cmd = [_OS_TIMEOUT_BIN, "--kill-after=10", "--signal=TERM",
                                 str(int(_MAX_LEASE_SEC))] + cmd
            else:
                effective_cmd = cmd
            proc = await asyncio.create_subprocess_exec(
                *effective_cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=cli_env)
            # AADS-191B: lease registry에 PID/모델 등록
            _lease.attach_proc(proc.pid, cli_model)

            await _write_effort_ack(response, effort)
            proc.stdin.write(_stdin_data.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
            captured_cli_session_id = None
            saw_result = False
            last_result_error = ""
            cli_error_bodies = []
            stderr_text = ""
            # 실패를 설명할 최소한의 사실. stderr 가 비어 있을 때 이것마저
            # 없으면 앱이 받는 것은 "CLI exited with code 255" 한 줄뿐이고,
            # 그 255 조차 asyncio 가 지어낸 값일 수 있다(아래 주석 참고).
            _cli_started_monotonic = time.monotonic()
            _cli_event_count = 0
            # 오류 result 이벤트는 바로 내보내지 않고 붙들어 둔다. 실패 사유는
            # stderr 에 있고 stderr 는 프로세스가 끝나야 읽을 수 있는데, 먼저
            # 내보내면 앱은 "CLI error" 라는 빈 문구만 받는다. 그러면 한도인지
            # 인증 실패인지 세션 유실인지 구분할 수 없어 폴백이 엉뚱하게 돈다.
            # 2026-09-13 bf6f097c 실측: stale resume 이 "CLI error" 로 전달돼
            # 같은 슬롯 재시도 대신 모델 강등(opus-5 → sonnet-4-6)이 일어났다.
            pending_error_event = None

            try:
                async for raw_line in _iter_ndjson_lines(proc.stdout, timeout_sec=600):
                    line_to_write = raw_line
                    try:
                        event = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    evt_type = event.get("type", "")
                    _cli_event_count += 1
                    evidence = observation.observe(event)
                    event["aads_model_contract"] = evidence
                    line_to_write = json.dumps(event).encode("utf-8")
                    if len(cli_error_bodies) < 5:
                        _err_body = _cli_error_body(event)
                        if _err_body:
                            cli_error_bodies.append(_err_body)
                    if evt_type == "result":
                        saw_result = True
                        if event.get("is_error"):
                            last_result_error = redact_secret_text(_result_error_text(event))
                            event["result"] = last_result_error
                            if (
                                auth_source == "slot_credentials"
                                and classify_auth_error(last_result_error) != "error"
                            ):
                                _record_slot_validation_safe(
                                    slot, ok=False, error=last_result_error,
                                )
                        elif auth_source == "slot_credentials":
                            _record_slot_validation_safe(slot, ok=True)
                        log = logger.error if evidence["model_mismatch"] else logger.info
                        log("claude_model_execution: session=%s evidence=%s", aads_session_id, json.dumps(evidence))
                    if evt_type == "system" and event.get("subtype") == "init":
                        captured_cli_session_id = event.get("session_id")
                        # 끝날 때까지 기다리지 않는다. 중단되면 그 id 를 영영
                        # 못 쓰고, 다음 시도가 처음부터 다시 해야 한다.
                        _remember_cli_session(
                            aads_session_id, slot, resume_model, captured_cli_session_id,
                        )
                        if _DIRECT_OAUTH_ENABLED:
                            event["claude_auth_mode"] = "direct"
                            event["oauth_slot"] = slot
                        event = _annotate_claude_event(event, aads_session_id)
                        line_to_write = json.dumps(event).encode("utf-8")
                    elif evt_type == "result":
                        if not captured_cli_session_id:
                            captured_cli_session_id = event.get("session_id")
                        # 프롬프트 캐시 지표를 남긴다.
                        #
                        # 지금까지 아무도 이 값을 읽지 않아, 캐싱이 실제로 먹는지
                        # 확인할 방법이 없었다(2026-09-14: 24시간 캐시 로그 0건).
                        # 캐싱은 _stream_anthropic(직접 API)에만 붙어 있고 이 CLI
                        # 경로는 system_prompt 를 문자열로 이어붙인다 — 캐시가
                        # 걸리는지부터 측정해야 고칠지 판단할 수 있다.
                        try:
                            _u = event.get("usage") or {}
                            if _u:
                                logger.info(
                                    "claude_usage session=%s slot=%s resume=%s "
                                    "input=%s output=%s cache_read=%s cache_write=%s",
                                    (aads_session_id or "none")[:8], slot, is_resume,
                                    _u.get("input_tokens", 0), _u.get("output_tokens", 0),
                                    _u.get("cache_read_input_tokens", 0),
                                    _u.get("cache_creation_input_tokens", 0),
                                )
                        except Exception:
                            pass
                        if _DIRECT_OAUTH_ENABLED and event.get("is_error"):
                            result_text = str(event.get("result", ""))
                            if re.search(r"429|rate.limit|overloaded|credit", result_text, re.IGNORECASE):
                                _last_429_slot = int(slot) if slot.isdigit() else 0
                                logger.warning("429/rate_limit on slot=%s", slot)
                        event = _annotate_claude_event(event, aads_session_id)
                        line_to_write = json.dumps(event).encode("utf-8")
                    elif evt_type == "user":
                        event = _annotate_claude_event(event, aads_session_id)
                        line_to_write = json.dumps(event).encode("utf-8")
                    if evt_type == "assistant" and _is_subscription_banner_event(event):
                        # 구독 차단 안내문이 답변 본문으로 새지 않게 한다.
                        # 실패 사실은 뒤따르는 result(is_error) 이벤트가 전한다.
                        logger.warning("subscription banner suppressed: slot=%s", slot)
                        continue
                    if evt_type == "result" and event.get("is_error"):
                        # 종료 후 stderr 와 합쳐서 내보낸다(아래 flush 지점).
                        pending_error_event = event
                        continue
                    await _stream_write(response, line_to_write + b"\n")
            except ConnectionResetError:
                logger.info("CLI relay client disconnected: aads=%s resume=%s", aads_session_id[:8], is_resume)
            except asyncio.TimeoutError:
                logger.error("CLI timeout (600s): aads=%s", aads_session_id[:8])
                try:
                    await _stream_write(response, json.dumps({"type": "error", "content": "CLI timeout (600s)"}).encode() + b"\n")
                except ConnectionResetError:
                    logger.info("CLI timeout write skipped: client already closed aads=%s", aads_session_id[:8])
                proc.kill()
            except Exception as e:
                safe_error = redact_secret_text(e)
                logger.error("Stream error: %s", safe_error)
                try:
                    await _stream_write(response, json.dumps({"type": "error", "content": safe_error}).encode() + b"\n")
                except ConnectionResetError:
                    logger.info("CLI stream error write skipped: client already closed aads=%s", aads_session_id[:8])
            finally:
                # AADS-191: docker exec subprocess가 SIGTERM/SIGKILL 후에도 pipe를 끊지 않아
                # stderr.read()가 영원히 block되는 leak을 방지한다.
                if proc.returncode is None:
                    try:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), timeout=5)
                    except (asyncio.TimeoutError, ProcessLookupError):
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
                if proc.stderr:
                    try:
                        stderr_bytes = await asyncio.wait_for(
                            proc.stderr.read(), timeout=_STDERR_READ_TIMEOUT_SEC
                        )
                    except asyncio.TimeoutError:
                        stderr_bytes = b""
                        logger.warning(
                            "CLI stderr_read_timeout: aads=%s — forcing pipe close to prevent slot leak",
                            aads_session_id[:8] if aads_session_id else "none",
                        )
                        try:
                            proc.kill()
                        except (ProcessLookupError, Exception):
                            pass
                    if stderr_bytes:
                        stderr_text = redact_secret_text(
                            stderr_bytes.decode("utf-8", errors="replace")
                        )
                        if proc.returncode not in (None, 0):
                            logger.warning("CLI stderr(exit=%s): %s", proc.returncode, stderr_text[:1200])
                        else:
                            logger.info("CLI stderr: %s", stderr_text[:500])
                # AADS-191: subprocess transport 강제 close로 fd leak 차단
                try:
                    transport = getattr(proc, "_transport", None)
                    if transport is not None:
                        transport.close()
                except Exception:
                    pass

            stale_resume = is_resume and (
                _is_missing_conversation_error(stderr_text)
                or _is_missing_conversation_error(last_result_error)
            )
            if stale_resume:
                # 실패를 알리기 전에 해당 resume 매핑을 지운다. 다른 요청이
                # 같은 키에 새 CLI 세션을 이미 저장했다면 그 세션을 보존한다.
                if _session_map.get(_resume_key) == cli_session_id:
                    del _session_map[_resume_key]
                    _resume_failures.pop(_resume_key, None)
                    _save_session_map()
                    logger.info(
                        "Cleared stale session: session=%s slot=%s model=%s",
                        _short_session(aads_session_id), slot, cli_model,
                    )
                if pending_error_event is None:
                    pending_error_event = {
                        "aads_model_contract": observation.observe({"type": "result"}),
                    }
                pending_error_event.update({
                    "type": "result",
                    "subtype": "error_during_execution",
                    "is_error": True,
                    "result": "No conversation found with session ID",
                    "error_type": "stale_resume",
                    "oauth_slot": slot,
                })

            # 붙들어 둔 오류 result 를 stderr 와 합쳐 내보낸다. returncode 와
            # 무관하게 반드시 흘려보내야 한다 — 여기서 빠지면 앱은 오류 이벤트를
            # 영영 받지 못하고 스트림이 조용히 끝난 것처럼 보인다.
            if pending_error_event is not None:
                _detail = (stderr_text or "").strip()
                _cur = str(pending_error_event.get("result") or "").strip()
                if not stale_resume and _detail and _detail not in _cur:
                    _merged = _detail if (not _cur or _cur == "CLI error") else "%s: %s" % (_cur, _detail)
                    pending_error_event["result"] = redact_secret_text(_merged)[:1200]
                    last_result_error = pending_error_event["result"]
                    logger.info(
                        "CLI error detail attached: aads=%s reason=%s",
                        aads_session_id[:8], pending_error_event["result"][:120],
                    )
                try:
                    await _stream_write(
                        response, json.dumps(pending_error_event).encode("utf-8") + b"\n",
                    )
                except ConnectionResetError:
                    logger.info(
                        "CLI error result write skipped: client already closed aads=%s",
                        aads_session_id[:8],
                    )
                pending_error_event = None

            if not saw_result or proc.returncode != 0 or last_result_error:
                logger.warning(
                    "CLI abnormal end: aads=%s slot=%s resume=%s rc=%s saw_result=%s events=%d "
                    "elapsed=%.1fs stream_json_input=%s result_error=%s %s",
                    aads_session_id[:8] if aads_session_id else "none", slot, is_resume,
                    proc.returncode, saw_result, _cli_event_count,
                    time.monotonic() - _cli_started_monotonic, use_stream_json_input,
                    redact_secret_text(last_result_error)[:300],
                    _cli_failure_detail(stderr_text, cli_error_bodies),
                )
            if proc.returncode != 0:
                logger.warning("CLI exited %s (slot=%s, resume=%s)", proc.returncode, slot, is_resume)
                if auth_source == "slot_credentials" and classify_auth_error(stderr_text or last_result_error) != "error":
                    _record_slot_validation_safe(
                        slot,
                        ok=False,
                        error=stderr_text or last_result_error,
                    )
                if not saw_result and not stale_resume:
                    # stderr 가 비면 종료코드만 남는데, 그 종료코드가 진짜라는
                    # 보장이 없다. 자식 프로세스를 다른 곳에서 먼저 거둬 가면
                    # asyncio 는 실제 상태 대신 **255 를 지어내** 돌려준다
                    #   asyncio: child process pid … exit status already read:
                    #            will report returncode 255
                    # 2026-09-15 하루에 62번 났고 전부 이 모양이었다. 원인을
                    # 모르는 실패에 슬롯 쿨다운을 걸고 있었다는 뜻이다.
                    #
                    # 그래서 설명할 수 있는 사실을 함께 실어 보낸다 — 얼마나
                    # 돌았나, 이벤트를 하나라도 받았나. 앱은 이것으로 "진짜
                    # 오류" 와 "출력 한 줄 없이 사라짐" 을 구분한다.
                    _elapsed = time.monotonic() - _cli_started_monotonic
                    _context = "elapsed=%.1fs events=%d stderr=%s" % (
                        _elapsed, _cli_event_count, "있음" if stderr_text else "없음",
                    )
                    if not stderr_text and _cli_event_count == 0:
                        base_failure = (
                            "cli_no_output: CLI 가 출력 한 줄 없이 종료했습니다 "
                            "(code=%s %s)" % (proc.returncode, _context)
                        )
                    else:
                        base_failure = (
                            stderr_text
                            or "CLI exited with code %s (%s)" % (proc.returncode, _context)
                        )
                    safe_failure = redact_secret_text(base_failure)[:1200]
                    failure_event = {
                        "type": "result",
                        "subtype": "error_during_execution",
                        "is_error": True,
                        "result": safe_failure,
                        "aads_model_contract": observation.observe({"type": "result"}),
                    }
                    try:
                        await _stream_write(
                            response, json.dumps(failure_event).encode("utf-8") + b"\n",
                        )
                    except ConnectionResetError:
                        logger.info(
                            "CLI failure event skipped: client already closed aads=%s",
                            aads_session_id[:8],
                        )
                _stale_key = _session_key(aads_session_id, slot, resume_model)
                if not stale_resume and is_resume and _stale_key in _session_map:
                    # 실패했지만 대화가 없어진 것은 아니다. 버리지 않는다 —
                    # 버리면 다음 시도가 이어받지 못해 같은 일을 처음부터 다시
                    # 한다. 다만 연속 실패는 세어 둔다.
                    _resume_failures[_stale_key] = _resume_failures.get(_stale_key, 0) + 1
                    logger.info(
                        "Kept session mapping after failure: key=%s rc=%s fails=%s",
                        _stale_key[:20], proc.returncode, _resume_failures[_stale_key],
                    )
                elif not stale_resume and _stale_key:
                    _resume_failures.pop(_stale_key, None)

            # init 에서 이미 남겼지만, result 이벤트로만 id 가 온 경우를 위해
            # 한 번 더 부른다(같으면 아무것도 하지 않는다).
            if not stale_resume:
                _remember_cli_session(
                    aads_session_id, slot, resume_model, captured_cli_session_id,
                )
                if proc.returncode == 0 and _resume_key:
                    _resume_failures.pop(_resume_key, None)
            try:
                await _stream_write_eof(response)
            except ConnectionResetError:
                logger.info("CLI write_eof skipped: client already closed aads=%s", aads_session_id[:8])
            return response
    except asyncio.TimeoutError:
        return web.json_response({
            "error": "claude_relay_busy",
            "error_type": "relay_semaphore_timeout",
            "detail": "No Claude relay slot became available within %.1f seconds" % _SEMAPHORE_ACQUIRE_TIMEOUT_SEC,
        }, status=503)
    finally:
        _close_patrol_dispatch(patrol_dispatch)
        if mcp_config_path:
            try:
                os.unlink(mcp_config_path)
            except OSError:
                pass


_CODEX_IDLE_TIMEOUT_SEC = float(os.getenv("AADS_CODEX_RELAY_IDLE_TIMEOUT_SEC", "300"))

_CODEX_MODEL_MAP = {
    "gpt-6.2-sol": "gpt-6.2-sol",
    "gpt-6-astra": "gpt-6-astra",
    "gpt-5.6-sol": "gpt-5.6-sol",
    "gpt-5.6-terra": "gpt-5.6-terra",
    "gpt-5.6-luna": "gpt-5.6-luna",
    "gpt-5.5": "gpt-5.5",
    "gpt-5": "gpt-5.4", "gpt-5-mini": "gpt-5.4-mini",
    "gpt-5.4": "gpt-5.4", "gpt-5.4-mini": "gpt-5.4-mini",
    "gpt-5.3-codex": "gpt-5.3-codex",
}

# `agy models` 실측(2026-11-06) 13종은 id 를 그대로 --model 로 넘긴다.
_ANTIGRAVITY_NATIVE_MODELS = (
    "gemini-4-argon-high", "gemini-4-argon-medium", "gemini-4-argon-low",
    "gemini-3.8-flash-high", "gemini-3.8-flash-medium", "gemini-3.8-flash-low",
    "claude-opus-5-5-high", "claude-opus-5-5-medium", "claude-opus-5-5-low",
    "claude-sonnet-5-5-high", "claude-sonnet-5-5-medium", "claude-sonnet-5-5-low",
    "gpt-oss-120b-medium",
)
# 2026-10-12 목록에 있었으나 2026-11-06 `agy models` 에서 사라진 id. agy 에 넘기면 모델 목록만 찍고
# 끝나므로 relay 가 retired_antigravity_model 로 명시 거절한다(다른 모델로 조용히 바꾸지 않는다).
_ANTIGRAVITY_RETIRED_MODELS = (
    "gemini-3.7-flash-high", "gemini-3.7-flash-medium", "gemini-3.7-flash-low",
    "gemini-3.6-flash-high", "gemini-3.6-flash-medium", "gemini-3.6-flash-low",
    "gemini-3.1-pro-high", "gemini-3.1-pro-low",
)
_ANTIGRAVITY_MODEL_MAP = {
    **{model_id: model_id for model_id in _ANTIGRAVITY_NATIVE_MODELS},
    "antigravity": "gemini-3.8-flash-medium",
    "antigravity-flash": "gemini-3.8-flash-medium",
    # gemini-3.1-pro-high 가 목록에서 사라져 교체(2026-11-06 실측: argon-high 11초 정답 응답).
    "antigravity-pro": "gemini-4-argon-high",
}
_ANTIGRAVITY_MAX_CONCURRENT = max(
    1,
    int(os.getenv("AGY_RELAY_MAX_CONCURRENT", os.getenv("AADS_ANTIGRAVITY_RELAY_MAX_CONCURRENT", "2"))),
)
_ANTIGRAVITY_ACQUIRE_TIMEOUT_SEC = float(
    os.getenv("AGY_RELAY_ACQUIRE_TIMEOUT_SEC", os.getenv("CLAUDE_RELAY_ACQUIRE_TIMEOUT_SEC", "90"))
)
_ANTIGRAVITY_PRINT_TIMEOUT = os.getenv("AGY_RELAY_PRINT_TIMEOUT", "4m")
_ANTIGRAVITY_HARD_TIMEOUT_SEC = float(os.getenv("AGY_RELAY_HARD_TIMEOUT_SEC", "270"))
# 텍스트 채팅(270초)과 분리한다. 도구 모드는 MCP 호출이 여러 번 이어져 270초를 넘기기 쉽고,
# 러너 모드는 파일 수정·테스트까지 하므로 codex/claude 러너처럼 길게 둔다(lease 상한 5400초보다 짧게).
_ANTIGRAVITY_TOOLS_HARD_TIMEOUT_SEC = float(os.getenv("AGY_RELAY_TOOLS_HARD_TIMEOUT_SEC", "600"))
_ANTIGRAVITY_RUNNER_HARD_TIMEOUT_SEC = float(os.getenv("AGY_RELAY_RUNNER_HARD_TIMEOUT_SEC", "3600"))
# 채팅 선택기는 아직 tool_use/tool_result 이벤트를 해석하지 않고 text 만 읽으며 호출 제한시간은 300초다.
# 세션 id 만으로 켜면 도구 이벤트가 버려지고 600초 도구 모드가 300초에 끊기므로 기본 "0" 을 유지한다.
# 채팅 선택기 후속 작업(allow_tools 전송·이벤트 변환·타임아웃 상향)에서 켠다.
_ANTIGRAVITY_TOOLS_BY_SESSION = os.getenv("AGY_RELAY_TOOLS_BY_SESSION", "0") == "1"
# 러너 작업 폴더 허용 루트. 워크트리 루트(/tmp/aads-wt-<job>) 또는 그 아래만 받는다.
_ANTIGRAVITY_WORKSPACE_PREFIX = os.getenv("AGY_RELAY_WORKSPACE_PREFIX", "/tmp/aads-wt-")
_ANTIGRAVITY_TOOL_RESULT_MAX_CHARS = 100_000
# 프롬프트는 stdin(stream-json)으로 넘기므로 argv 한도(128KiB)와 무관하다. 이 값은 폭주 방지용 안전 상한이다.
_ANTIGRAVITY_MAX_PROMPT_BYTES = int(os.getenv("ANTIGRAVITY_MAX_PROMPT_BYTES", "2000000"))
_ANTIGRAVITY_AUTH_MARKERS = ("Authentication required. Please visit", "authentication failed or timed out")
# stderr 는 모델 출력이 아니라 CLI 진단이므로 느슨하게(대소문자 무시) 분류해도 오탐 위험이 없다.
_ANTIGRAVITY_STDERR_AUTH_MARKERS = (
    "authentication required", "authentication failed", "authentication expired",
    "not logged in", "not logged into", "log back in", "to log in", "please visit",
    "accounts.google.com",
)
_ANTIGRAVITY_AUTH_ERROR = "Antigravity CLI authentication required"
_ANTIGRAVITY_URL_RE = re.compile(r"""[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s'"<>)\]]+""")
_ANTIGRAVITY_SECRET_RE = re.compile(
    r"(?i)\b(code|state|token|access_token|refresh_token|id_token|client_secret|api_key|key)=[^\s&'\"]+"
    r"|\bbearer\s+[A-Za-z0-9._~+/=-]+"
    r"|\bya29\.[A-Za-z0-9._-]+|\bAIza[A-Za-z0-9_-]{20,}|\bsk-[A-Za-z0-9_-]{16,}"
)
_antigravity_semaphore = None

_CODEX_PROJECT_HINTS = {
    "AADS": "local_workdir=/root/aads/aads-server; dashboard=/root/aads/aads-dashboard; deploy=bash /root/aads/aads-server/deploy.sh or dashboard deploy.sh as requested",
    "KIS": "remote_server=server-211; remote_workdir=/root/kis-autotrade-v4; use SSH/MCP project=KIS for commit/push/deploy",
    "GO100": "remote_server=contabo14; remote_host=5.104.86.14; remote_workdir=/root/kis-autotrade-v4; use SSH/MCP project=GO100 and separate GO100 impact from KIS impact",
    "SF": "remote_server=server-114; use SSH/MCP project=SF for code, commit, push, deploy, and service checks",
    "NTV2": "remote_server=server-114; use SSH/MCP project=NTV2 for code, commit, push, deploy, and service checks",
    "NAS": "remote_server=server-114; use SSH/native shell for NAS code, commit, push, deploy, and service checks",
    "KAKAOBOT": "use available local/remote project context; do not default to AADS when the workspace is KAKAOBOT",
}


def _normalize_codex_project(project):
    value = str(project or "AADS").strip().upper()
    if value.startswith("["):
        end_idx = value.find("]")
        if end_idx != -1:
            value = value[1:end_idx].strip()
    for project_key in _CODEX_PROJECT_KEYS:
        if project_key == value or project_key in value:
            return project_key
    return "AADS"


def _resolve_codex_cwd(project):
    project_key = _normalize_codex_project(project)
    cwd = _CODEX_CWD_MAP.get(project_key) or _CODEX_DEFAULT_CWD
    if cwd and os.path.isdir(cwd):
        return cwd
    fallback = _CODEX_DEFAULT_CWD if os.path.isdir(_CODEX_DEFAULT_CWD) else "/root"
    logger.warning(
        "codex_cwd_missing: project=%s cwd=%s fallback=%s",
        project_key,
        cwd,
        fallback,
    )
    return fallback


def _codex_image_suffix(media_type, name):
    value = (media_type or "").lower().split(";", 1)[0].strip()
    if value in ("image/jpeg", "image/jpg"):
        return ".jpg"
    if value == "image/png":
        return ".png"
    ext = Path(str(name or "")).suffix.lower()
    if ext in (".jpg", ".jpeg", ".png"):
        return ".jpg" if ext == ".jpeg" else ext
    return ext or ".png"


def _convert_image_bytes_for_codex(data):
    """Codex CLI image input is safest with PNG/JPEG. Convert other formats to PNG."""
    try:
        from io import BytesIO
        from PIL import Image

        image = Image.open(BytesIO(data))
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGBA")
        if image.mode == "RGBA":
            background = Image.new("RGB", image.size, (255, 255, 255))
            background.paste(image, mask=image.split()[-1])
            image = background
        output = BytesIO()
        image.save(output, format="PNG")
        return output.getvalue(), ".png"
    except Exception as exc:
        logger.warning("codex_image_convert_failed: %s", exc)
        return data, ".png"


def _materialize_codex_image_attachments(image_attachments, session_id):
    if not isinstance(image_attachments, list):
        return []
    safe_session = re.sub(r"[^a-zA-Z0-9_.-]+", "_", session_id or "default")[:80]
    root = Path(tempfile.gettempdir()) / "aads-codex-images" / safe_session
    root.mkdir(parents=True, exist_ok=True)
    image_paths = []
    for idx, image in enumerate(image_attachments, start=1):
        if not isinstance(image, dict):
            continue
        raw_data = str(image.get("data", "") or "").strip()
        if not raw_data:
            continue
        if "," in raw_data and raw_data.lower().startswith("data:"):
            raw_data = raw_data.split(",", 1)[1]
        try:
            data = base64.b64decode(raw_data, validate=True)
        except (binascii.Error, ValueError) as exc:
            logger.warning("codex_image_decode_failed: index=%s err=%s", idx, exc)
            continue
        suffix = _codex_image_suffix(image.get("media_type"), image.get("name"))
        if suffix not in (".png", ".jpg", ".jpeg"):
            data, suffix = _convert_image_bytes_for_codex(data)
        path = root / ("image_%02d%s" % (idx, ".jpg" if suffix == ".jpeg" else suffix))
        try:
            path.write_bytes(data)
            image_paths.append(str(path))
        except Exception as exc:
            logger.warning("codex_image_write_failed: path=%s err=%s", path, exc)
    return image_paths


def _codex_failure_code(event):
    """Extract only actionable codes. CLI messages can contain prompts and paths."""
    error = event.get("error")
    detail = error if isinstance(error, dict) else {}
    code = str(event.get("error_code") or event.get("code") or detail.get("code") or "").lower()
    text = str(detail.get("message") or error or event.get("message") or "").lower()
    for name in ("model_not_found", "unsupported_model"):
        if code == name or name in text:
            return name
    if "not supported with a chatgpt account" in text or "unsupported model" in text:
        return "unsupported_model"
    if code in {"usage_limit_reached", "rate_limit_exceeded", "insufficient_quota"} or "usage limit" in text:
        return "quota_exhausted"
    return None


def _codex_sandbox_mode(plan_mode, tenant_id, session_id, *, chat_turn=False):
    if _role_restricted(tenant_id, session_id, chat_turn=chat_turn):
        return "read-only"
    return "read-only" if plan_mode else _CODEX_SANDBOX_MODE


async def handle_codex_stream(request):
    """Codex CLI subprocess -> NDJSON pseudo-streaming. ChatGPT Plus OAuth."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    system_prompt = body.get("system_prompt", "")
    messages_text = body.get("messages_text", "")
    tool_names = body.get("tool_names", [])
    tool_schemas = body.get("tool_schemas", [])
    image_attachments = body.get("image_attachments", [])
    model = body.get("model", "gpt-5.5")
    codex_effort = _normalize_effort(body.get("effort"), _CODEX_EFFORT_VALUES)
    session_id = body.get("session_id", "")
    # 계획만 모드: Codex 자체 셸·apply_patch 가 ToolExecutor 를 거치지 않으므로 샌드박스로 막는다.
    plan_mode = body.get("plan_mode") is True
    codex_sandbox_mode = _codex_sandbox_mode(
        plan_mode, body.get("tenant_id"), session_id, chat_turn=bool(body.get("execution_id")),
    )
    account_order = body.get("account_order")
    if account_order is not None and not isinstance(account_order, list):
        return web.json_response({"error": "account_order must be a list"}, status=400)
    if not messages_text:
        return web.json_response({"error": "messages_text required"}, status=400)
    codex_model = _CODEX_MODEL_MAP.get(model)
    if not codex_model:
        normalized_model = str(model or "").strip()
        if normalized_model.startswith("gpt-"):
            codex_model = normalized_model
            logger.warning("codex_model_unmapped_passthrough: requested=%s", normalized_model)
        else:
            codex_model = "gpt-5.5"
    codex_project = _normalize_codex_project(body.get("project", "AADS"))
    prompt = messages_text
    if system_prompt:
        prompt = "[SYSTEM]\n" + system_prompt + "\n\n[USER]\n" + messages_text
    if tool_schemas:
        tool_lines = []
        for tool in tool_schemas:
            name = str(tool.get("name", "")).strip()
            if not name:
                continue
            description = str(tool.get("description", "")).strip() or "(no description)"
            params = tool.get("params", [])
            if isinstance(params, dict):
                params = list(params.keys())
            elif not isinstance(params, list):
                params = [str(params)] if params else []
            params_text = ", ".join(str(param).strip() for param in params if str(param).strip()) or "(none)"
            tool_lines.append(f"- {name}: {description}\n  params: {params_text}")
        if tool_lines:
            prompt = "[AVAILABLE_AADS_MCP_TOOLS]\n" + "\n".join(tool_lines) + "\n\n" + prompt
    elif tool_names:
        prompt = "[AVAILABLE_AADS_MCP_TOOLS]\n" + ", ".join(tool_names) + "\n\n" + prompt
    project_hint = _CODEX_PROJECT_HINTS.get(codex_project, "")
    prompt = (
        "[AADS_ACTIVE_PROJECT]\n"
        "project=" + codex_project + "\n"
        "ops_permission=commit_push_deploy_ssh_docker_allowed_when_user_requests\n"
        "rule=Use the active project for code, git, deploy, SSH, and MCP calls. Do not silently fall back to AADS unless active project is AADS.\n"
        + ("hint=" + project_hint + "\n" if project_hint else "")
        + "\n"
        + prompt
    )
    response = None
    patrol_dispatch = None
    try:
        async with _SemaphoreLease(
            _semaphore,
            _SEMAPHORE_ACQUIRE_TIMEOUT_SEC,
            "codex",
            session_id,
        ) as _lease:
            codex_meta = _resolve_cli_command("codex")
            codex_preflight = _preflight_cli_command(codex_meta)
            if not codex_preflight.get("ok"):
                logger.error(
                    "codex_relay_preflight_failed: session=%s error_type=%s detail=%s",
                    _short_session(session_id),
                    codex_preflight.get("error_type", "preflight_failed"),
                    codex_preflight.get("detail", ""),
                )
                return web.json_response({
                    "error": "codex_relay_preflight_failed",
                    "error_type": codex_preflight.get("error_type", "preflight_failed"),
                    "detail": codex_preflight.get("detail", ""),
                }, status=503)

            mcp_template = _load_mcp_template(session_id)
            servers = mcp_template.setdefault("mcpServers", {})
            selected_cfg, mcp_diag, mcp_failures = await _resolve_aads_tools_cfg(
                session_id,
                "codex",
                (servers.get("aads-tools", {}) or {}),
            )
            if not selected_cfg:
                failure_text = _format_preflight_failures(mcp_failures)
                logger.error(
                    "codex_relay_mcp_preflight_failed: session=%s failures=%s",
                    _short_session(session_id),
                    failure_text,
                )
                return web.json_response({
                    "error": "relay_mcp_preflight_failed",
                    "error_type": "relay_mcp_preflight_failed",
                    "detail": failure_text,
                }, status=503)
            servers["aads-tools"] = selected_cfg

            response = web.StreamResponse(status=200, reason="OK", headers={
                "Content-Type": "application/x-ndjson",
                "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
            try:
                await _stream_prepare(response, request)
            except ConnectionResetError:
                logger.info(
                    "Codex response prepare skipped: client already closed session=%s",
                    (session_id or "default")[:8],
                )
                return response
            servers["aads-tools"] = _inject_execution_into_cfg(servers["aads-tools"], body.get("execution_id"))
            patrol_dispatch = _open_patrol_dispatch(body, session_id, response)
            if patrol_dispatch is not None:
                servers["aads-tools"] = _inject_patrol_dispatch_into_cfg(
                    servers["aads-tools"], patrol_dispatch.dispatch_id,
                )
            strict_account = body.get("strict_account") is True
            try:
                codex_home = _build_codex_home(
                    session_id, mcp_cfg=mcp_template, account_order=account_order,
                    sandbox_mode=codex_sandbox_mode, strict_account=strict_account,
                    patrol_dispatch_id=patrol_dispatch.dispatch_id if patrol_dispatch is not None else "",
                )
            except _ReservedAccountUnavailable:
                await _stream_write(response, json.dumps({
                    "type": "error", "error_code": "account_unavailable", "before_send": True,
                }).encode() + b"\n")
                await _stream_write_eof(response)
                return response
            _codex_cwd = _resolve_codex_cwd(codex_project)
            codex_image_paths = _materialize_codex_image_attachments(image_attachments, session_id)
            cmd = list(codex_meta.get("argv", []) or []) + [
                "exec", "--json",
                "--sandbox", codex_sandbox_mode,
                "--skip-git-repo-check", "-C", _codex_cwd,
            ]
            add_dirs = () if codex_sandbox_mode == "read-only" else _CODEX_ADD_DIRS
            for add_dir in add_dirs:
                cmd.extend(["--add-dir", add_dir])
            for image_path in codex_image_paths:
                cmd.extend(["--image", image_path])
            if codex_model:
                cmd.extend(["-m", codex_model])
            if codex_effort:
                cmd.extend(["-c", f'model_reasoning_effort="{codex_effort}"'])
            # Codex reads '-' from stdin. Never put a chat transcript in argv:
            # long sessions exceed the OS per-argument limit (E2BIG).
            cmd.append("-")
            logger.info(
                "Codex: project=%s cwd=%s model=%s prompt_len=%d tools=%d images=%d cmd_mode=%s mcp_mode=%s sandbox=%s approval=%s add_dirs=%s",
                codex_project,
                _codex_cwd,
                codex_model,
                len(prompt),
                len(tool_names),
                len(codex_image_paths),
                codex_meta.get("mode", "unknown"),
                (mcp_diag or {}).get("path_mode", "unknown"),
                codex_sandbox_mode,
                _CODEX_APPROVAL_POLICY,
                ",".join(add_dirs) or "-",
            )
            proc_env = _turn_env(os.environ, body.get("execution_id"))
            # Genspark 프록시 리다이렉트 차단 — ChatGPT Plus OAuth(auth.json) 직접 사용
            for _stripped_key in _CODEX_EXTRA_STRIPPED_ENV_KEYS:
                proc_env.pop(_stripped_key, None)
            proc_env["AADS_SESSION_ID"] = session_id or "default"
            if plan_mode:
                proc_env["AADS_RESPONSE_MODE"] = "plan"
            else:
                proc_env.pop("AADS_RESPONSE_MODE", None)
            proc_env["HOME"] = codex_home
            if strict_account:
                proc_env["CODEX_HOME"] = str(Path(codex_home) / ".codex")
            proc_env.setdefault("TMPDIR", "/tmp")
            # AADS-191B-8B: OS 레벨 timeout 안전망 (Claude와 동일)
            if _OS_TIMEOUT_ENABLED and os.path.isfile(_OS_TIMEOUT_BIN):
                effective_cmd = [_OS_TIMEOUT_BIN, "--kill-after=10", "--signal=TERM",
                                 str(int(_MAX_LEASE_SEC))] + cmd
            else:
                effective_cmd = cmd
            proc = await asyncio.create_subprocess_exec(
                *effective_cmd, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=proc_env)
            # AADS-191B: lease registry에 PID/모델 등록
            _lease.attach_proc(proc.pid, codex_model or "")
            full_text = ""
            input_tokens = output_tokens = 0
            turn_completed = False
            failure_code = None
            shell_starts = {} if codex_shell_exec_audit is not None else None
            await _write_effort_ack(response, codex_effort)
            try:
                proc.stdin.write(prompt.encode("utf-8"))
                await proc.stdin.drain()
                proc.stdin.close()
                async for raw_line in _iter_ndjson_lines(proc.stdout, timeout_sec=_CODEX_IDLE_TIMEOUT_SEC):
                    try:
                        event = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    evt_type = event.get("type", "")
                    if evt_type in {"error", "turn.failed"}:
                        failure_code = _codex_failure_code(event) or failure_code
                        continue
                    tool_evt = _parse_codex_tool_event(event, session_id=session_id, shell_starts=shell_starts)
                    if tool_evt:
                        await _stream_write(response, json.dumps(tool_evt).encode() + b"\n")
                        continue
                    if evt_type == "heartbeat":
                        await _stream_write(response, b'{"type":"heartbeat"}\n')
                        continue
                    text = ""
                    if evt_type == "item.completed":
                        item = event.get("item", {}) or {}
                        # agent_message 타입만 최종 텍스트로 추출
                        # (mcp_tool_call / command_execution 등은 _parse_codex_tool_event에서 이미 tool_evt로 처리됨)
                        if item.get("type") == "agent_message":
                            text = item.get("text", "")
                            if not text:
                                text = _extract_text_from_content(item.get("content"))
                    elif evt_type == "item.streaming":
                        # Codex가 실시간 델타를 보내는 경우(긴 응답) 즉시 전달
                        item = event.get("item", {}) or {}
                        if item.get("type") == "agent_message":
                            text = item.get("delta", "") or item.get("text", "")
                    elif evt_type in {"message.delta", "message.completed"}:
                        delta = event.get("delta", {})
                        if isinstance(delta, dict):
                            text = delta.get("text", "")
                            if not text:
                                text = _extract_text_from_content(delta.get("content"))
                        elif isinstance(delta, str):
                            text = delta
                        if not text:
                            message = event.get("message", {})
                            if isinstance(message, dict):
                                text = _extract_text_from_content(message.get("content"))
                    elif evt_type in {"tool.completed", "item.created", "thread.started", "turn.started"}:
                        text = ""
                    if text:
                        if full_text and text and full_text.endswith(text):
                            text = ""
                    if text:
                        for i in range(0, len(text), 40):
                            chunk = text[i:i + 40]
                            await _stream_write(
                                response,
                                json.dumps({"type": "assistant", "subtype": "text", "text": chunk}).encode() + b"\n",
                            )
                            await asyncio.sleep(0.015)
                        full_text += text
                    elif evt_type == "turn.completed":
                        turn_completed = True
                        usage = event.get("usage", {})
                        input_tokens += usage.get("input_tokens", 0)
                        output_tokens += usage.get("output_tokens", 0)
                result = {
                    "type": "result", "result": full_text,
                    "input_tokens": input_tokens, "output_tokens": output_tokens, "model": model,
                    "turn_completed": turn_completed,
                }
                if strict_account and failure_code and not turn_completed:
                    result = {"type": "error", "error_code": failure_code, "content": failure_code}
                await _stream_write(response, json.dumps(result).encode() + b"\n")
            except ConnectionResetError:
                logger.info("Codex relay client disconnected: session=%s", (session_id or "default")[:8])
            except asyncio.TimeoutError:
                logger.error("Codex stdout idle timeout (%gs): model=%s", _CODEX_IDLE_TIMEOUT_SEC, codex_model)
                try:
                    await _stream_write(response, json.dumps({"type": "error", "content": "Codex CLI timeout"}).encode() + b"\n")
                except ConnectionResetError:
                    logger.info("Codex timeout write skipped: client already closed session=%s", (session_id or "default")[:8])
                proc.kill()
            except Exception as e:
                logger.error("Codex stream error: %s", e)
                try:
                    await _stream_write(response, json.dumps({"type": "error", "content": str(e)}).encode() + b"\n")
                except ConnectionResetError:
                    logger.info("Codex stream error write skipped: client already closed session=%s", (session_id or "default")[:8])
            finally:
                # AADS-191: Codex CLI도 동일한 pipe leak 가능성 차단
                try:
                    proc.stdin.close()
                except Exception:
                    pass
                if proc.returncode is None:
                    try:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), timeout=5)
                    except (asyncio.TimeoutError, ProcessLookupError):
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
                if proc.stderr:
                    try:
                        stderr_bytes = await asyncio.wait_for(
                            proc.stderr.read(), timeout=_STDERR_READ_TIMEOUT_SEC
                        )
                    except asyncio.TimeoutError:
                        stderr_bytes = b""
                        logger.warning(
                            "Codex stderr_read_timeout: session=%s — forcing pipe close to prevent slot leak",
                            (session_id or "default")[:8],
                        )
                        try:
                            proc.kill()
                        except (ProcessLookupError, Exception):
                            pass
                    if stderr_bytes:
                        stderr_text = stderr_bytes.decode("utf-8", errors="replace")
                        if "ERROR" in stderr_text or "Forbidden" in stderr_text or "Unauthorized" in stderr_text:
                            logger.warning("Codex stderr: %s", stderr_text[:800])
                        else:
                            logger.info("Codex stderr: %s", stderr_text[:500])
                # AADS-191: subprocess transport 강제 close로 fd leak 차단
                try:
                    transport = getattr(proc, "_transport", None)
                    if transport is not None:
                        transport.close()
                except Exception:
                    pass
                _close_patrol_dispatch(patrol_dispatch)
            try:
                await _stream_write_eof(response)
            except ConnectionResetError:
                logger.info("Codex write_eof skipped: client already closed session=%s", (session_id or "default")[:8])
            return response
    except asyncio.TimeoutError:
        return web.json_response({
            "error": "codex_relay_busy",
            "error_type": "relay_semaphore_timeout",
            "detail": "No Codex relay slot became available within %.1f seconds" % _SEMAPHORE_ACQUIRE_TIMEOUT_SEC,
        }, status=503)
    except web.HTTPServiceUnavailable:
        raise
    except Exception as e:
        if _is_client_disconnect_error(e):
            logger.info("Codex handler client disconnected: session=%s", (session_id or "default")[:8])
            return response if response is not None and response.prepared else web.Response(status=499)
        logger.error("Codex handler error: %s", e)
        if response is not None and response.prepared:
            # HTTP headers are already sent. Returning a new JSON 500 here
            # corrupts the chunked stream ("illegal chunk header" on clients).
            try:
                await _stream_write(response, json.dumps({
                    "type": "error", "error_type": "codex_relay_internal_error",
                    "content": "Codex relay internal error",
                }).encode() + b"\n")
                await _stream_write_eof(response)
            except ConnectionResetError:
                pass
            return response
        return web.json_response({"error": str(e)}, status=500)
    finally:
        _close_patrol_dispatch(patrol_dispatch)


def _antigravity_clean_env():
    """agy 자식 프로세스에는 relay 의 시크릿(OAuth 토큰·API 키)을 넘기지 않는다."""
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")}
    for key in ("HOME", "LANG", "LC_ALL", "TZ", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    env.setdefault("HOME", str(Path.home()))
    return env


def _resolve_antigravity_binary():
    configured = os.getenv("AGY_BIN", "").strip()
    if configured:
        return str(Path(configured).expanduser())
    for candidate in (shutil.which("agy"), "/usr/local/bin/agy", "/root/.local/bin/agy"):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return ""


# `agy models` 를 실제로 실행해 본 결과로 허용 목록을 넓힌다(AADS-AGY-MODEL-AUTODISCOVERY-20261111).
# 코드 고정 표(_ANTIGRAVITY_NATIVE_MODELS)에 없는 새 모델도 agy 가 목록에 올렸다면 --model 로 넘길 수 있다.
# 폐기 목록은 항상 우선한다. 캐시는 프로세스 메모리뿐이라 재시작하면 비며, 비면 고정 표만 쓴다.
_ANTIGRAVITY_MODEL_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{1,80}")
_ANTIGRAVITY_LIVE_MODELS = {}
_ANTIGRAVITY_LIVE_TTL_SEC = float(os.getenv("AGY_RELAY_LIVE_MODELS_TTL_SEC", "900"))
_ANTIGRAVITY_MODELS_TIMEOUT_SEC = float(os.getenv("AGY_RELAY_MODELS_TIMEOUT_SEC", "20"))
_CODEX_MODELS_TIMEOUT_SEC = float(os.getenv("CODEX_RELAY_MODELS_TIMEOUT_SEC", "25"))


def _parse_antigravity_models_output(text):
    """`agy models` 출력(탭 구분 "id\t표시명")에서 id 목록. 탭 없는 줄·잘못된 id 는 버린다."""
    ids = []
    for line in str(text or "").splitlines():
        if "\t" not in line:
            continue
        model_id = line.split("\t", 1)[0].strip()
        if _ANTIGRAVITY_MODEL_ID_RE.fullmatch(model_id) and model_id not in ids:
            ids.append(model_id)
    return ids


def _remember_antigravity_live_models(ids, now=None):
    stamp = time.monotonic() if now is None else now
    _ANTIGRAVITY_LIVE_MODELS.clear()
    _ANTIGRAVITY_LIVE_MODELS.update({m: stamp for m in ids})


def _antigravity_live_model(name):
    """마지막 성공 수집 목록에 포함되어 있는지 (만료 여부 무관 판정용)."""
    return name in _ANTIGRAVITY_LIVE_MODELS


def _antigravity_live_model_fresh(name):
    """캐시에 있고 TTL(기본 900초) 이내인지 (갱신 시점 판단용)."""
    stamp = _ANTIGRAVITY_LIVE_MODELS.get(name)
    return stamp is not None and (time.monotonic() - stamp) <= _ANTIGRAVITY_LIVE_TTL_SEC


def _resolve_antigravity_model(model):
    """요청 모델 → agy --model 값. 모르는 모델은 None (조용히 기본값으로 바꾸지 않는다)."""
    name = str(model or "").strip()
    mapped = _ANTIGRAVITY_MODEL_MAP.get(name)
    if mapped:
        return mapped
    if name not in _ANTIGRAVITY_RETIRED_MODELS and _antigravity_live_model(name):
        return name
    return None


def _antigravity_model_rejection(model):
    """--model 로 넘길 수 없는 요청 모델의 (error, detail). 받을 수 있으면 None."""
    name = str(model or "").strip()
    if name in _ANTIGRAVITY_RETIRED_MODELS:
        return ("retired_antigravity_model",
                "antigravity model %s is no longer in `agy models` (checked 2026-11-06)" % name[:80])
    if _resolve_antigravity_model(name) is None:
        return "unknown_antigravity_model", "unsupported antigravity model: %s" % str(model)[:80]
    return None


# 채팅 답변은 텍스트만 만든다. agy 기본 에이전트는 셸(command) 도구를 쓰려다 headless 에서
# 권한 프롬프트를 못 띄워 자동 거부되고, 그 턴은 무출력으로 끝난다(실측 2026-10-14).
# permissions.allow 를 넓히는 대신 도구 목록이 빈 커스텀 에이전트로 도구 자체를 없앤다.
_ANTIGRAVITY_TEXT_AGENT = "aads-chat-text"
_ANTIGRAVITY_TEXT_AGENT_MD = """---
name: aads-chat-text
description: Text-only chat responder without any tools
mainAgent: true
tools: []
---
# System
You answer in plain text only. You have no tools and cannot run commands or read files.
Answer directly from the conversation provided.
"""

# 채팅 도구 모드(2026-11-06 실측):
# - `tools: []` 는 agy 내장 도구(셸·파일 쓰기·브라우저)를 없애도 MCP 서버 도구는 남긴다.
#   MCP 는 `tools:` 항목이 아니다(call_mcp_tool 을 적으면 "not found in registry" 로 실행 거부).
# - MCP 설정은 전역(~/.gemini/config/mcp_config.json) 아니면 플러그인 단위다. 호스트 전역을 건드리지
#   않도록 요청마다 임시 workdir/.agents/plugins/<플러그인>/mcp_config.json 에 쓴다. 서버 이름은
#   "<플러그인>_<서버>" 로 namespacing 된다.
# - headless 는 mcp 권한 프롬프트를 못 띄워 자동 거부하므로, 호출 단위 --settings(저장 안 됨)로
#   그 플러그인 서버만 허용하고 셸은 거부한다. 전역 MCP 서버(있다면)는 허용 규칙이 없어 자동 거부된다.
# - `inheritMcp: false` 는 쓰지 않는다: 워크스페이스 플러그인 MCP 까지 끊긴다(실측: "도구가 연결되어
#   있지 않다" 응답, 빼면 health_check 정상 호출).
_ANTIGRAVITY_TOOLS_AGENT = "aads-chat-tools"
_ANTIGRAVITY_TOOLS_AGENT_MD = """---
name: aads-chat-tools
description: AADS chat responder limited to AADS MCP server tools
mainAgent: true
tools: []
---
# System
You answer the user's chat. Your only tools are the AADS MCP server tools; use them when the
request needs live data or server actions. You cannot run shell commands or edit files directly.
After using tools, answer in plain text.
"""
_ANTIGRAVITY_MCP_PLUGIN = "aads-tools"
# 러너 모드에서도 셸로 하면 안 되는 일(커밋·푸시·빌드·배포·프로세스 종료)은 러너가 대신한다.
# agy 의 deny 규칙은 명령 접두사 일치다(2026-11-06 실측: "echo x" deny 가 "echo x y" 도 막음).
_ANTIGRAVITY_RUNNER_DENIED_COMMANDS = (
    "git add", "git commit", "git push", "git worktree", "git reset", "git checkout", "git stash",
    "docker build", "docker compose", "docker restart", "docker-compose",
    "npm run build", "npm start", "next build",
    "supervisorctl", "systemctl", "service", "kill", "pkill",
)


def _write_antigravity_text_agent(workdir):
    """workdir/.agents/agents/ 에 도구 없는 채팅 에이전트 정의를 쓴다."""
    agents_dir = Path(workdir) / ".agents" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / (_ANTIGRAVITY_TEXT_AGENT + ".md")).write_text(
        _ANTIGRAVITY_TEXT_AGENT_MD, encoding="utf-8")


def _write_antigravity_tools_workspace(workdir, template):
    """도구 에이전트 + AADS MCP 플러그인을 workdir/.agents/ 아래에 쓰고 서버 이름 목록을 돌려준다.

    template 은 Claude 경로와 같은 `_load_mcp_template(session_id)` 결과(세션 id 주입 완료)다.
    """
    servers = (template or {}).get("mcpServers") or {}
    if not isinstance(servers, dict) or not servers:
        raise ValueError("MCP template has no servers")
    root = Path(workdir) / ".agents"
    agents_dir = root / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / (_ANTIGRAVITY_TOOLS_AGENT + ".md")).write_text(
        _ANTIGRAVITY_TOOLS_AGENT_MD, encoding="utf-8")
    plugin_dir = root / "plugins" / _ANTIGRAVITY_MCP_PLUGIN
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": _ANTIGRAVITY_MCP_PLUGIN}), encoding="utf-8")
    (plugin_dir / "mcp_config.json").write_text(
        json.dumps({"mcpServers": servers}), encoding="utf-8")
    return sorted(servers)


def _build_antigravity_tools_settings(server_names):
    """채팅 도구 모드 호출 단위 권한: AADS 플러그인 MCP 서버만 허용, 셸은 거부."""
    return {"permissions": {
        "allow": ["mcp(%s_%s/*)" % (_ANTIGRAVITY_MCP_PLUGIN, name) for name in server_names],
        "deny": ["command(*)"],
    }}


def _build_antigravity_runner_settings():
    """러너 모드 호출 단위 권한: 작업 폴더 안 셸 허용, 커밋·빌드·배포·kill 은 거부."""
    return {"permissions": {
        "allow": ["command(*)"],
        "deny": ["command(%s)" % prefix for prefix in _ANTIGRAVITY_RUNNER_DENIED_COMMANDS],
    }}


def _resolve_antigravity_workspace(raw):
    """러너 작업 폴더 검증. 허용 루트(/tmp/aads-wt-<이름>) 안의 실제 디렉터리면 정규 경로, 아니면 None.

    realpath 로 심볼릭 링크·`..` 를 풀어 본 뒤 판정한다.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    prefix = _ANTIGRAVITY_WORKSPACE_PREFIX
    parent = os.path.realpath(os.path.dirname(prefix))
    name_prefix = os.path.basename(prefix)
    resolved = os.path.realpath(raw.strip())
    rel = os.path.relpath(resolved, parent)
    if rel == "." or rel.startswith(".."):
        return None
    first = rel.split(os.sep, 1)[0]
    if not name_prefix or not first.startswith(name_prefix) or len(first) <= len(name_prefix):
        return None
    if not os.path.isdir(resolved):
        return None
    return resolved


def _antigravity_tools_requested(body, session_id):
    """채팅 도구 모드 여부: tools 목록 또는 allow_tools 가 명시되면 켠다. allow_tools=false 는 항상 끈다."""
    flag = body.get("allow_tools")
    if flag is False:
        return False
    if flag is True:
        return True
    tools = body.get("tools")
    if isinstance(tools, list) and tools:
        return True
    return bool(_ANTIGRAVITY_TOOLS_BY_SESSION and session_id)


def _antigravity_print_timeout(hard_timeout_sec):
    """agy 자체 제한은 relay 하드 타임아웃보다 30초 짧게 둬서 agy 가 먼저 결과를 닫게 한다."""
    return "%ds" % max(30, int(hard_timeout_sec) - 30)


def _build_antigravity_command(agy_bin, agy_model, agent=None, mode=None, settings=None,
                               print_timeout=None):
    """프롬프트는 argv 에 싣지 않는다(stdin 으로 전달).

    `-p` 는 값을 받는 플래그라 뒤에 다른 플래그를 두면 그것을 프롬프트로 먹는다.
    그래서 `-p=""` 를 반드시 맨 끝에 둔다. settings 는 이번 호출에만 쓰이고 저장되지 않는다.
    """
    cmd = [
        agy_bin,
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--model", agy_model,
        "--print-timeout", print_timeout or _ANTIGRAVITY_PRINT_TIMEOUT,
    ]
    if agent:
        cmd += ["--agent", agent]
    if mode:
        cmd += ["--mode", mode]
    if settings is not None:
        cmd += ["--settings", json.dumps(settings, separators=(",", ":"))]
    return cmd + ["--sandbox", "-p="]


def _build_antigravity_stdin_payload(prompt):
    """agy stream-json 입력: user 이벤트 NDJSON 한 줄."""
    line = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False)
    return line.encode("utf-8", errors="replace") + b"\n"


async def _antigravity_write_stdin(proc, payload):
    """payload 를 쓰고 drain 한 뒤 stdin 을 닫는다(EOF). 실패는 OSError 계열로 올린다."""
    try:
        proc.stdin.write(payload)
        await proc.stdin.drain()
    finally:
        try:
            proc.stdin.close()
            await proc.stdin.wait_closed()
        except OSError:
            pass


def _antigravity_tool_call(step):
    """tool 단계 → (이름, 입력). MCP 호출은 Claude 경로와 같은 mcp__<서버>__<도구> 이름으로 바꾼다."""
    info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
    name = str(step.get("tool_name") or info.get("name") or "")
    params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
    if name == "call_mcp_tool":
        server = str(params.get("ServerName") or "")
        plugin_prefix = _ANTIGRAVITY_MCP_PLUGIN + "_"
        if server.startswith(plugin_prefix):
            server = server[len(plugin_prefix):]
        args = params.get("Arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"raw": args}
        return "mcp__%s__%s" % (server, params.get("ToolName") or ""), args if isinstance(args, dict) else {}
    return name, params


def _antigravity_interpret_line(line_text):
    """stream-json 한 줄을 ("text", str) / ("result", dict) / ("tool_use", dict) /
    ("tool_result", dict) / ("meta", None) 로 분류한다.

    채팅 본문이 되는 것은 agent_response 단계의 text_delta 뿐이다. tool 단계는 ACTIVE 가 호출,
    DONE/ERROR 가 결과다(출력은 tool_info.output, 실패는 tool_info.error.message).
    도구 이벤트를 내보낼지는 호출자(모드)가 정한다. init·user_input·JSON 이 아닌 줄은 meta.
    """
    try:
        event = json.loads(line_text)
    except ValueError:
        return "meta", None
    if not isinstance(event, dict):
        return "meta", None
    kind = event.get("event")
    if kind == "step_update":
        step = event.get("step_update")
        if not isinstance(step, dict):
            return "meta", None
        if step.get("step_type") == "agent_response":
            delta = step.get("text_delta")
            if isinstance(delta, str) and delta:
                return "text", delta
            return "meta", None
        if step.get("step_type") == "tool":
            state = str(step.get("state") or "").upper()
            tool_id = "agy_%s_%s" % (str(step.get("conversation_id") or "")[:8], step.get("step_index"))
            name, tool_input = _antigravity_tool_call(step)
            if state == "ACTIVE":
                return "tool_use", {"id": tool_id, "name": name, "input": tool_input}
            if state in ("DONE", "ERROR"):
                info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
                error = info.get("error") if isinstance(info.get("error"), dict) else {}
                content = info.get("output")
                if not isinstance(content, str):
                    content = str(error.get("message") or "")
                return "tool_result", {
                    "tool_use_id": tool_id, "name": name, "input": tool_input,
                    "content": content[:_ANTIGRAVITY_TOOL_RESULT_MAX_CHARS],
                    "is_error": state == "ERROR" or bool(error),
                }
        return "meta", None
    if kind == "result":
        result = event.get("result")
        return "result", result if isinstance(result, dict) else {}
    return "meta", None


def _antigravity_tool_use_event(item):
    """Claude CLI stream-json 과 같은 모양의 tool_use(assistant) 이벤트."""
    return {"type": "assistant", "message": {"role": "assistant", "content": [{
        "type": "tool_use", "id": item["id"], "name": item["name"], "input": item.get("input") or {}}]}}


def _antigravity_tool_result_event(item):
    """Claude CLI stream-json 과 같은 모양의 tool_result(user) 이벤트."""
    return {"type": "user", "message": {"role": "user", "content": [{
        "type": "tool_result", "tool_use_id": item["tool_use_id"],
        "content": item.get("content") or "", "is_error": bool(item.get("is_error"))}]}}


def _antigravity_mask_sensitive(text):
    """agy 진단 문구에서 URL(쿼리 포함)과 토큰·코드 형태를 지운다."""
    masked = _ANTIGRAVITY_URL_RE.sub("[url]", str(text or ""))
    return _ANTIGRAVITY_SECRET_RE.sub("[redacted]", masked)


def _antigravity_stderr_is_auth_failure(stderr_text):
    lowered = str(stderr_text or "").lower()
    return any(marker in lowered for marker in _ANTIGRAVITY_STDERR_AUTH_MARKERS)


def _get_antigravity_semaphore():
    global _antigravity_semaphore
    if _antigravity_semaphore is None:
        _antigravity_semaphore = asyncio.Semaphore(_ANTIGRAVITY_MAX_CONCURRENT)
    return _antigravity_semaphore


def _antigravity_kill_group(proc):
    """agy 프로세스 그룹 전체를 SIGKILL. 이미 비었으면(ProcessLookupError) 조용히 넘어간다."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


def _antigravity_flatten_prompt_inputs(system_prompt, messages_text, image_attachments, session_id):
    """이미지 첨부 턴에서 list(content block)로 오는 입력을 agy 프롬프트용 문자열로 평탄화한다.

    list 를 그대로 문자열 연결하면 TypeError(500)로 죽고 서버가 Codex 로 폴백한다.
    이미지는 파일로 풀어 경로를 안내한다(tools 모드의 파일 읽기 도구로 열 수 있다).
    """
    def _to_text(value):
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            parts = []
            for block in value:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        parts.append(str(block.get("text", "")))
                else:
                    parts.append(str(block))
            return "\n".join(part for part in parts if part)
        return "" if value is None else str(value)

    system_text = _to_text(system_prompt)
    user_text = _to_text(messages_text)
    image_paths = _materialize_codex_image_attachments(image_attachments, session_id) if image_attachments else []
    if image_paths:
        user_text = (
            user_text.rstrip()
            + "\n\n[첨부 이미지 파일 경로]\n"
            + "\n".join("- " + path for path in image_paths)
            + "\n위 이미지 파일을 열어 함께 분석해 답변하세요."
        ).strip()
    return system_text, user_text


async def handle_antigravity_stream(request):
    """호스트 agy CLI 직접 실행 -> NDJSON pseudo-streaming."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    system_prompt = body.get("system_prompt", "")
    messages_text = body.get("messages_text", "")
    model = body.get("model", "antigravity")
    session_id = body.get("session_id", "")
    system_prompt, messages_text = _antigravity_flatten_prompt_inputs(
        system_prompt, messages_text, body.get("image_attachments"), session_id)
    if not messages_text:
        return web.json_response({"error": "messages_text required"}, status=400)
    await _refresh_antigravity_live_models_if_needed(model)
    rejection = _antigravity_model_rejection(model)
    if rejection:
        return web.json_response({"error": rejection[0], "detail": rejection[1]}, status=400)
    agy_model = _resolve_antigravity_model(model)
    # 모드: runner(작업 폴더 지정) > tools(채팅 MCP 도구) > text(기존 텍스트 전용).
    workspace_raw = body.get("workspace")
    runner_workspace = None
    if workspace_raw not in (None, ""):
        runner_workspace = _resolve_antigravity_workspace(workspace_raw)
        if not runner_workspace:
            return web.json_response({
                "error": "invalid_antigravity_workspace",
                "detail": "workspace must be an existing directory under %s*" % _ANTIGRAVITY_WORKSPACE_PREFIX,
            }, status=400)
        agy_mode = "runner"
    elif _antigravity_tools_requested(body, session_id):
        agy_mode = "tools"
    else:
        agy_mode = "text"
    prompt = messages_text
    if system_prompt:
        prompt = "[SYSTEM]\n" + system_prompt + "\n\n[USER]\n" + messages_text
    prompt_bytes = len(prompt.encode("utf-8"))
    if prompt_bytes > _ANTIGRAVITY_MAX_PROMPT_BYTES:
        return web.json_response({
            "error": "antigravity_prompt_too_large",
            "detail": "prompt %d bytes (%d chars) exceeds %d bytes (safety limit)" % (
                prompt_bytes, len(prompt), _ANTIGRAVITY_MAX_PROMPT_BYTES),
            "prompt_bytes": prompt_bytes,
            "limit_bytes": _ANTIGRAVITY_MAX_PROMPT_BYTES,
        }, status=413)
    sid = (session_id or "default")[:8]
    agy_sem = _get_antigravity_semaphore()
    agy_sem_held = False
    patrol_dispatch = None
    try:
        await asyncio.wait_for(agy_sem.acquire(), timeout=_ANTIGRAVITY_ACQUIRE_TIMEOUT_SEC)
        agy_sem_held = True
        async with _SemaphoreLease(
            _semaphore,
            _ANTIGRAVITY_ACQUIRE_TIMEOUT_SEC,
            "antigravity",
            session_id,
        ) as _lease:
            response = web.StreamResponse(status=200, reason="OK", headers={
                "Content-Type": "application/x-ndjson",
                "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
            try:
                await _stream_prepare(response, request)
            except ConnectionResetError:
                logger.info("Antigravity response prepare skipped: client already closed session=%s", sid)
                return response

            async def _emit_error(message):
                try:
                    await _stream_write(response, json.dumps(
                        {"type": "error", "content": message}).encode() + b"\n")
                except ConnectionResetError:
                    logger.info("Antigravity error write skipped: session=%s", sid)

            async def _finish():
                try:
                    await _stream_write_eof(response)
                except ConnectionResetError:
                    logger.info("Antigravity write_eof skipped: session=%s", sid)
                return response

            agy_bin = _resolve_antigravity_binary()
            if not agy_bin:
                logger.error("Antigravity: agy binary not found")
                await _emit_error("Antigravity CLI(agy) not installed on relay host")
                return await _finish()

            # 러너 작업 폴더는 러너 소유다 — 여기서 만들거나 지우지 않고 .agents 도 쓰지 않는다.
            owns_workdir = agy_mode != "runner"
            workdir = runner_workspace if not owns_workdir else tempfile.mkdtemp(prefix="agy-relay-")
            proc = None
            full_text = ""
            stderr_text = ""
            failed = False
            error_message = ""
            stdin_task = None
            stdin_error = None
            result_seen = False
            tool_calls = 0
            tool_errors = 0
            seen_tool_ids = set()
            patrol_dispatch = _open_patrol_dispatch(body, session_id, response)
            try:
                cmd = None
                if agy_mode == "tools":
                    try:
                        agy_template = _load_mcp_template(session_id, body.get("execution_id"))
                        if patrol_dispatch is not None and "aads-tools" in (agy_template.get("mcpServers") or {}):
                            agy_template["mcpServers"]["aads-tools"] = _inject_patrol_dispatch_into_cfg(
                                agy_template["mcpServers"]["aads-tools"], patrol_dispatch.dispatch_id,
                            )
                        server_names = _write_antigravity_tools_workspace(workdir, agy_template)
                        hard_timeout = _ANTIGRAVITY_TOOLS_HARD_TIMEOUT_SEC
                        cmd = _build_antigravity_command(
                            agy_bin, agy_model, agent=_ANTIGRAVITY_TOOLS_AGENT,
                            settings=_build_antigravity_tools_settings(server_names),
                            print_timeout=_antigravity_print_timeout(hard_timeout))
                    except Exception as exc:
                        # 조용히 바꾸지 않는다: 로그와 경고 이벤트를 남기고 텍스트 모드로 내려간다.
                        reason = _antigravity_mask_sensitive(exc)[:200]
                        logger.warning("Antigravity tools mode unavailable, falling back to text: session=%s reason=%s",
                                       sid, reason)
                        try:
                            await _stream_write(response, json.dumps({
                                "type": "system", "subtype": "warning", "code": "antigravity_tools_fallback_text",
                                "content": "Antigravity 도구 모드 설정 실패로 텍스트 전용으로 실행합니다: %s" % reason,
                            }, ensure_ascii=False).encode() + b"\n")
                        except ConnectionResetError:
                            logger.info("Antigravity fallback warning write skipped: session=%s", sid)
                        # 반쯤 쓴 플러그인이 남으면 텍스트 모드에도 MCP 가 붙는다.
                        shutil.rmtree(Path(workdir) / ".agents" / "plugins", ignore_errors=True)
                        agy_mode = "text"
                if agy_mode == "runner":
                    hard_timeout = _ANTIGRAVITY_RUNNER_HARD_TIMEOUT_SEC
                    cmd = _build_antigravity_command(
                        agy_bin, agy_model, mode="accept-edits",
                        settings=_build_antigravity_runner_settings(),
                        print_timeout=_antigravity_print_timeout(hard_timeout))
                elif agy_mode == "text":
                    hard_timeout = _ANTIGRAVITY_HARD_TIMEOUT_SEC
                    _write_antigravity_text_agent(workdir)
                    cmd = _build_antigravity_command(agy_bin, agy_model, agent=_ANTIGRAVITY_TEXT_AGENT)
                stdin_payload = _build_antigravity_stdin_payload(prompt)
                logger.info(
                    "Antigravity: model=%s agy_model=%s mode=%s prompt_len=%d session=%s",
                    model, agy_model, agy_mode, len(prompt), sid,
                )
                proc = await asyncio.create_subprocess_exec(
                    *cmd, cwd=workdir, env=_turn_env(_antigravity_clean_env(), body.get("execution_id")),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True)
                _lease.attach_proc(proc.pid, agy_model)
                # stderr 를 비우지 않으면 파이프가 차서 agy 가 멈춘다.
                stderr_task = asyncio.ensure_future(proc.stderr.read())

                # 대용량 프롬프트는 stdin 파이프가 찰 때까지 write 가 막히므로 stdout 읽기와 병행한다.
                async def _feed_stdin():
                    nonlocal stdin_error
                    try:
                        await _antigravity_write_stdin(proc, stdin_payload)
                    except OSError as exc:
                        stdin_error = exc

                stdin_task = asyncio.ensure_future(_feed_stdin())

                async def _emit_text(text):
                    for i in range(0, len(text), 40):
                        await _stream_write(response, json.dumps({
                            "type": "assistant", "subtype": "text",
                            "text": text[i:i + 40]}).encode() + b"\n")
                        await asyncio.sleep(0.015)

                async def _emit_event(event):
                    await _stream_write(response, json.dumps(event, ensure_ascii=False).encode() + b"\n")

                async def _pump():
                    nonlocal full_text, result_seen, tool_calls, tool_errors
                    async for raw_line in _iter_ndjson_lines(
                            proc.stdout, timeout_sec=hard_timeout):
                        line_text = raw_line.decode("utf-8", errors="replace").rstrip("\n")
                        if not line_text:
                            continue
                        if any(marker in line_text for marker in _ANTIGRAVITY_AUTH_MARKERS):
                            raise PermissionError(_ANTIGRAVITY_AUTH_ERROR)
                        kind, value = _antigravity_interpret_line(line_text)
                        if kind == "text":
                            await _emit_text(value)
                            full_text += value
                        elif kind in ("tool_use", "tool_result"):
                            if agy_mode == "text":
                                continue  # 텍스트 모드는 도구가 없다 — 진단 줄을 본문으로 흘리지 않는다.
                            if value.get("id", value.get("tool_use_id")) not in seen_tool_ids:
                                use = value if kind == "tool_use" else {
                                    "id": value["tool_use_id"], "name": value["name"], "input": value["input"]}
                                seen_tool_ids.add(use["id"])
                                tool_calls += 1
                                await _emit_event(_antigravity_tool_use_event(use))
                            if kind == "tool_result":
                                tool_errors += 1 if value.get("is_error") else 0
                                await _emit_event(_antigravity_tool_result_event(value))
                        elif kind == "result":
                            result_seen = True
                            denied = value.get("denied_actions")
                            if denied:
                                logger.warning("Antigravity denied actions: mode=%s session=%s denied=%s",
                                               agy_mode, sid, _antigravity_mask_sensitive(denied)[:300])
                                if agy_mode != "text":
                                    await _emit_event({
                                        "type": "system", "subtype": "warning", "code": "antigravity_denied_actions",
                                        "content": "Antigravity 권한 거부: %s" % _antigravity_mask_sensitive(denied)[:300],
                                    })
                            if str(value.get("status") or "").upper() == "ERROR":
                                detail = _antigravity_mask_sensitive(value.get("error") or "").strip()
                                raise RuntimeError(
                                    "Antigravity CLI error%s" % ((": " + detail[:160]) if detail else ""))
                            response_text = value.get("response")
                            if not full_text.strip() and isinstance(response_text, str) and response_text.strip():
                                await _emit_text(response_text)
                                full_text += response_text
                    await proc.wait()

                try:
                    await asyncio.wait_for(_pump(), timeout=hard_timeout)
                except ConnectionResetError:
                    logger.info("Antigravity relay client disconnected: session=%s", sid)
                    failed = True
                except asyncio.TimeoutError:
                    logger.error("Antigravity timeout (%.0fs): agy_model=%s mode=%s",
                                 hard_timeout, agy_model, agy_mode)
                    failed = True
                    error_message = "Antigravity CLI timeout"
                except PermissionError as exc:
                    logger.error("Antigravity auth failure: agy_model=%s", agy_model)
                    failed = True
                    error_message = str(exc)
                except Exception as exc:
                    logger.error("Antigravity stream error: %s", _antigravity_mask_sensitive(exc))
                    failed = True
                    error_message = _antigravity_mask_sensitive(exc)[:200]
                finally:
                    # 부모가 먼저 끝나도 손주가 stdout/stderr 파이프를 쥐고 살아남을 수 있다.
                    # returncode 와 무관하게 프로세스 그룹을 정리해야 stderr 읽기도 끝난다.
                    _antigravity_kill_group(proc)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5)
                    except (asyncio.TimeoutError, ProcessLookupError):
                        pass
                    if stdin_task is not None and not stdin_task.done():
                        stdin_task.cancel()
                    try:
                        await stdin_task
                    except asyncio.CancelledError:
                        pass
                    try:
                        stderr_text = (await asyncio.wait_for(
                            stderr_task, timeout=_STDERR_READ_TIMEOUT_SEC)).decode("utf-8", errors="replace")
                    except Exception:
                        stderr_task.cancel()
                    if stderr_text:
                        logger.info("Antigravity stderr: %s", _antigravity_mask_sensitive(stderr_text)[:500])
                stderr_auth = _antigravity_stderr_is_auth_failure(stderr_text)
                if failed:
                    if stderr_auth and error_message == "Antigravity CLI timeout":
                        error_message = _ANTIGRAVITY_AUTH_ERROR
                elif proc.returncode not in (0, None):
                    failed = True
                    logger.error("Antigravity exit code %s: agy_model=%s", proc.returncode, agy_model)
                    if stderr_auth:
                        error_message = _ANTIGRAVITY_AUTH_ERROR
                    else:
                        detail = _antigravity_mask_sensitive(stderr_text or full_text).strip().splitlines()
                        tail = detail[-1][:200] if detail else ""
                        error_message = "Antigravity CLI exited with code %s%s" % (
                            proc.returncode, (": " + tail) if tail else "")
                elif stdin_error is not None and not result_seen:
                    failed = True
                    logger.error("Antigravity stdin write failed: %s", type(stdin_error).__name__)
                    error_message = _ANTIGRAVITY_AUTH_ERROR if stderr_auth else (
                        "Antigravity CLI stdin write failed: %s" % type(stdin_error).__name__)
                elif not full_text.strip() and not (agy_mode == "runner" and tool_calls):
                    # 러너는 파일 수정만 하고 말이 없을 수 있다 — 판정은 러너(diff·테스트)가 한다.
                    failed = True
                    error_message = _ANTIGRAVITY_AUTH_ERROR if stderr_auth else "Antigravity CLI returned empty response"
                if error_message:
                    await _emit_error(error_message)
            except (FileNotFoundError, PermissionError, OSError) as exc:
                failed = True
                logger.error("Antigravity spawn failed: %s", _antigravity_mask_sensitive(exc))
                await _emit_error("Antigravity CLI spawn failed: %s" % _antigravity_mask_sensitive(exc)[:200])
            finally:
                _close_patrol_dispatch(patrol_dispatch)
                if proc is not None:
                    _antigravity_kill_group(proc)
                if owns_workdir:
                    # 도구 모드의 MCP 설정(.agents/plugins/*/mcp_config.json)도 이 폴더 안에 있다.
                    shutil.rmtree(workdir, ignore_errors=True)
            if not failed:
                full_text = full_text.rstrip("\n")
                result_event = {
                    "type": "result", "result": full_text,
                    "input_tokens": 0,
                    "output_tokens": len(full_text) // 4,
                    "model": model,
                }
                if agy_mode != "text":
                    result_event.update({"agy_model": agy_model, "mode": agy_mode,
                                         "tool_calls": tool_calls, "tool_errors": tool_errors})
                try:
                    await _stream_write(response, json.dumps(result_event).encode() + b"\n")
                except ConnectionResetError:
                    logger.info("Antigravity result write skipped: session=%s", sid)
            return await _finish()
    except asyncio.TimeoutError:
        return web.json_response({
            "error": "antigravity_relay_busy",
            "error_type": "relay_semaphore_timeout",
            "detail": "No Antigravity relay slot became available within %.1f seconds"
                      % _ANTIGRAVITY_ACQUIRE_TIMEOUT_SEC,
        }, status=503)
    except web.HTTPServiceUnavailable:
        raise
    except Exception as e:
        if _is_client_disconnect_error(e):
            logger.info("Antigravity handler client disconnected: session=%s", sid)
            return web.Response(status=499)
        logger.error("Antigravity handler error: %s", e)
        return web.json_response({"error": str(e)}, status=500)
    finally:
        _close_patrol_dispatch(patrol_dispatch)
        if agy_sem_held:
            agy_sem.release()


def _reject_if_draining():
    if _DRAINING:
        raise web.HTTPServiceUnavailable(
            text='{"error": "temporarily unavailable: relay draining"}',
            content_type="application/json", headers={"Retry-After": "3"},
        )


async def handle_subscription_image(request):
    # Host runtime sync may install this entry point ahead of the full checkout.
    try:
        from app.core.subscription_image import (
            IMAGE_LEASE_WAIT,
            IMAGE_PROMPT_MAX_BYTES,
            SUBSCRIPTION_IMAGE_MODELS,
            SubscriptionImageError,
        )
        from scripts import subscription_image_relay
    except ImportError as exc:
        logger.warning("subscription_image_module_unavailable module=%s", exc.name)
        return web.json_response({"error": "NOT_CONFIGURED"}, status=503)

    if request.content_length is not None and request.content_length > 8 * IMAGE_PROMPT_MAX_BYTES:
        return web.json_response({"error": "INVALID_INPUT"}, status=413)
    try:
        model_id, prompt, square = subscription_image_relay.validate_request(await request.json())
    except ValueError:
        return web.json_response({"error": "INVALID_INPUT"}, status=400)
    provider = SUBSCRIPTION_IMAGE_MODELS[model_id]
    agy_sem = _get_antigravity_semaphore() if provider == "antigravity" else None
    agy_held = False

    def is_connected():
        transport = request.transport
        return transport is not None and not transport.is_closing()

    try:
        deadline = asyncio.get_running_loop().time() + IMAGE_LEASE_WAIT
        if agy_sem is not None:
            await asyncio.wait_for(agy_sem.acquire(), timeout=IMAGE_LEASE_WAIT)
            agy_held = True
        async with _SemaphoreLease(
            _semaphore, deadline - asyncio.get_running_loop().time(), provider, "",
        ) as lease:
            if not is_connected():
                return web.Response(status=499)
            binary = CODEX_BIN if provider == "codex" else _resolve_antigravity_binary()
            data, mime, width, height = await subscription_image_relay.generate(
                model_id, binary, prompt, square, lease, is_connected,
            )
            return web.Response(body=data, content_type=mime, headers={
                "X-Image-Width": str(width), "X-Image-Height": str(height),
                "Cache-Control": "no-store",
            })
    except TimeoutError:
        return web.json_response({"error": "RELAY_BUSY"}, status=503)
    except ConnectionResetError:
        return web.Response(status=499)
    except SubscriptionImageError as exc:
        status = {
            "NOT_CONFIGURED": 503, "SUBSCRIPTION_AUTH_REQUIRED": 401,
            "SUBSCRIPTION_LIMIT": 429, "SUBSCRIPTION_TIMEOUT": 504,
        }.get(exc.code, 502)
        logger.info("subscription_image_failed provider=%s code=%s", provider, exc.code)
        return web.json_response({"error": exc.code}, status=status)
    except OSError as exc:
        logger.warning("subscription_image_io_failed provider=%s type=%s", provider, type(exc).__name__)
        return web.json_response({"error": "PROVIDER_UNAVAILABLE"}, status=502)
    finally:
        if agy_held:
            agy_sem.release()


async def handle_drain(request):
    global _DRAINING
    _DRAINING = request.path == "/admin/drain"
    return web.json_response({"draining": _DRAINING, "lease_count": len(_LEASE_REGISTRY)})


async def handle_health(request):
    # Public health checks expose liveness only; operational details need the secret.
    if not _relay_secret_ok(request):
        return web.json_response({"status": "ok", "draining": _DRAINING})
    # AADS-191: 세마포어 leak 가시성을 위해 active_leases / semaphore_value 노출
    sem_value = None
    try:
        if _semaphore is not None:
            sem_value = _semaphore._value
    except Exception:
        pass
    # 주계정 슬롯. 대시보드 계정 전환 UI 가 현재 선택을 알아야 한다.
    try:
        _, _, current_oauth, _, _ = _read_oauth_tokens()
    except Exception:
        current_oauth = ""
    health = {"status": "ok", "draining": _DRAINING,
              "process_started_at": _PROCESS_STARTED_AT, "port": PORT, "sessions": len(_session_map),
              "current_oauth": current_oauth,
              "claude_model_contract": {"version": CONTRACT_VERSION, "models": sorted(EXACT_MODEL_IDS), "source": "pattern+fallback"},
              "fresh_session_supported": True,
              "auth_mode": "direct_oauth" if _DIRECT_OAUTH_ENABLED else "litellm_proxy",
              "claude_cmd_mode": _resolve_cli_command("claude").get("mode", "unknown"),
              "codex_cmd_mode": _resolve_cli_command("codex").get("mode", "unknown"),
              "antigravity_cmd_mode": "host_direct",
              "mcp_bridge_mode": _MCP_BRIDGE_MODE,
              "max_concurrent": _MAX_CONCURRENT,
              "acquire_timeout_sec": _SEMAPHORE_ACQUIRE_TIMEOUT_SEC,
              "semaphore_available": sem_value,
              "active_leases": dict(_ACTIVE_LEASES),
              "min_available_by_relay": dict(_RELAY_MIN_AVAILABLE_BY_RELAY),
              "reserved_slots_needed": {
                  name: _reserved_slots_needed_for_others(name)
                  for name in ("claude", "codex", "antigravity")
              },
              "acquire_metrics": _relay_acquire_metrics_payload(),
              "acquire_metrics_uptime_sec": round(
                  max(0.0, time.monotonic() - _RELAY_METRICS_STARTED_MONOTONIC), 1
              ),
              "wait_observed_threshold_sec": _WAIT_OBSERVED_THRESHOLD_SEC,
              "lease_count": len(_LEASE_REGISTRY),
              "stderr_read_timeout_sec": _STDERR_READ_TIMEOUT_SEC,
              "max_lease_sec": _MAX_LEASE_SEC,
              "os_timeout_enabled": _OS_TIMEOUT_ENABLED,
              "session_role_guard_supported": os.getenv("SESSION_ROLE_GUARD_MODE") != "off",
              "plan_mode_supported": True, "codex_strict_account": True}
    if _DIRECT_OAUTH_ENABLED:
        selected_auth = _pick_auth()
        token1, token2, _current, _label1, _label2 = _read_oauth_tokens()
        env_tokens = {"1": token1, "2": token2}
        health.update({"oauth_slot": selected_auth["slot"],
                       "oauth_label": selected_auth["label"],
                       "oauth_source": selected_auth["source"],
                       "token_available": selected_auth["source"] != "none",
                       "slot_credentials": {
                           s: _slot_credentials_path(s).is_file() for s in ("1", "2")
                       },
                       "slot_auth": {
                           s: _slot_auth_status(
                               s, env_fallback_available=bool(env_tokens[s])
                           ) for s in ("1", "2")
                       }})
    return web.json_response(health)


async def handle_leases(request):
    """AADS-191B: 현재 슬롯 점유 중인 lease 목록 (운영 가시성)."""
    now = time.time()
    leases = []
    for entry in list(_LEASE_REGISTRY.values()):
        age = now - entry.get("started_at", now)
        leases.append({
            "lease_id": entry.get("lease_id"),
            "relay": entry.get("relay"),
            "session_id": entry.get("session_id"),
            "proc_pid": entry.get("proc_pid"),
            "cli_model": entry.get("cli_model"),
            "age_sec": round(age, 1),
            "stale": age > _MAX_LEASE_SEC,
        })
    return web.json_response({
        "total": len(leases),
        "max_lease_sec": _MAX_LEASE_SEC,
        "leases": leases,
    })


# AADS-193: Codex app-server JSON-RPC를 통한 rate-limit 조회
_CODEX_USAGE_CACHE = {"ts": 0, "payload": None}
_CODEX_USAGE_CACHE_TTL = int(os.getenv("CODEX_USAGE_CACHE_TTL_SEC", "60"))
_CODEX_USAGE_RPC_TIMEOUT = float(os.getenv("CODEX_USAGE_RPC_TIMEOUT_SEC", "8"))


async def _query_codex_rate_limits(account_home=None):
    """codex app-server JSON-RPC로 account/rateLimits/read 호출.

    account_home 을 주면 그 계정 홈을 CODEX_HOME 으로 지정해 **계정별로** 묻는다
    (codex_usage.live_rate_limits 와 같은 방식). 주지 않으면 예전대로 호스트
    ~/.codex/auth.json 한 계정만 본다. 응답 파싱은 방어적으로 처리하여 codex CLI
    업데이트로 스키마 변경 시에도 빈 응답으로 안전하게 fallback.
    """
    codex_meta = _resolve_cli_command("codex")
    codex_argv = list(codex_meta.get("argv") or []) or ["codex"]
    env = dict(os.environ, CODEX_HOME=str(account_home)) if account_home else None
    try:
        proc = await asyncio.create_subprocess_exec(
            *(codex_argv + ["app-server"]),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except FileNotFoundError as exc:
        return {"error": "codex_bin_not_found", "detail": str(exc)}

    async def _do_rpc():
        # 1) initialize
        proc.stdin.write((json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"clientInfo": {"name": "aads", "title": "AADS", "version": "1.0"},
                       "capabilities": {}}
        }) + "\n").encode())
        await proc.stdin.drain()
        # init 응답 대기 (notification은 무시)
        while True:
            line = await proc.stdout.readline()
            if not line:
                raise RuntimeError("codex_app_server_eof_before_init")
            try:
                msg = json.loads(line.decode(errors="replace"))
            except json.JSONDecodeError:
                continue
            if msg.get("id") == 1:
                break  # init response 받음
        # 2) notifications/initialized
        proc.stdin.write((json.dumps({
            "jsonrpc": "2.0", "method": "notifications/initialized"
        }) + "\n").encode())
        await proc.stdin.drain()
        # 3) account/rateLimits/read
        proc.stdin.write((json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}
        }) + "\n").encode())
        await proc.stdin.drain()
        # 응답 대기
        while True:
            line = await proc.stdout.readline()
            if not line:
                raise RuntimeError("codex_app_server_eof_before_response")
            try:
                msg = json.loads(line.decode(errors="replace"))
            except json.JSONDecodeError:
                continue
            if msg.get("id") == 2:
                return msg.get("result", {})

    try:
        result = await asyncio.wait_for(_do_rpc(), timeout=_CODEX_USAGE_RPC_TIMEOUT)
    except asyncio.TimeoutError:
        return {"error": "codex_rpc_timeout", "timeout_sec": _CODEX_USAGE_RPC_TIMEOUT}
    except Exception as exc:
        return {"error": "codex_rpc_failed", "detail": str(exc)[:200]}
    finally:
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=2)
        except (asyncio.TimeoutError, ProcessLookupError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    # 응답 정규화 — 변경 위험 대응 (try/except로 감싸 부분 성공 허용)
    out = {"ok": True, "raw_plan_type": None, "limits": []}
    try:
        rate = result.get("rateLimits", {})
        out["raw_plan_type"] = rate.get("planType")
        by_id = result.get("rateLimitsByLimitId") or {"_default": rate}
        for limit_id, entry in by_id.items():
            primary = entry.get("primary") or {}
            secondary = entry.get("secondary") or {}
            credits = entry.get("credits") or {}
            out["limits"].append({
                "limit_id": entry.get("limitId") or limit_id,
                "plan_type": entry.get("planType"),
                "primary": {
                    "used_percent": primary.get("usedPercent"),
                    "window_minutes": primary.get("windowDurationMins"),
                    "resets_at_epoch": primary.get("resetsAt"),
                },
                "secondary": {
                    "used_percent": secondary.get("usedPercent"),
                    "window_minutes": secondary.get("windowDurationMins"),
                    "resets_at_epoch": secondary.get("resetsAt"),
                },
                "credits": {
                    "has_credits": credits.get("hasCredits"),
                    "unlimited": credits.get("unlimited"),
                    "balance": credits.get("balance"),
                },
            })
    except Exception as parse_exc:
        out["parse_warning"] = str(parse_exc)[:200]
    return out


def _codex_primary_used_percent(payload):
    """주 한도(limit_id='codex')의 사용률. 없으면 첫 항목, 그것도 없으면 None."""
    limits = payload.get("limits") or []
    chosen = None
    for lim in limits:
        if str(lim.get("limit_id") or "").lower() in ("codex", "codex_cli", "primary"):
            chosen = lim
            break
    if chosen is None and limits:
        chosen = limits[0]
    if chosen is None:
        return None
    pct = (chosen.get("primary") or {}).get("used_percent")
    try:
        return float(pct) if pct is not None else None
    except (TypeError, ValueError):
        return None


async def _query_codex_rate_limits_all():
    """계정별로 한도를 묻고, 지금 쓸 수 있는 계정의 값을 대표로 올린다.

    예전에는 레거시 홈(/root/.codex) 하나만 봤다. 계정이 둘 이상이면 그 값으로
    codex 전체를 판단하는 것은 틀린다 — 2026-09-19 실측: CODEX_OAUTH_MAIN 100%,
    CODEX_OAUTH_JINAH 37% 인데 소비자(model_selector preflight)가 100% 를 보고
    codex 를 통째로 건너뛰어 채팅에서 Sol 을 골라도 Claude 로 우회했다.

    계정 순회는 _codex_accounts() 와 같은 우선순위이므로, 여기서 고른 계정은
    실제로 릴레이가 세션에 바인딩할 계정과 같다. `limits`/`raw_plan_type` 키는
    기존 소비자를 위해 그대로 두고 그 계정의 값을 담는다.
    """
    accounts = _codex_accounts()
    if not accounts:
        return await _query_codex_rate_limits()

    out = {"ok": True, "accounts": []}
    best = None
    fallback = None
    for _priority, key_name, auth_path in accounts:
        payload = await _query_codex_rate_limits(auth_path.parent)
        out["accounts"].append({
            "key_name": key_name,
            "used_percent": _codex_primary_used_percent(payload),
            **payload,
        })
        if payload.get("error"):
            continue
        if fallback is None:
            fallback = payload
        if best is None:
            used = _codex_primary_used_percent(payload)
            if used is None or used < 100.0:
                best = payload

    chosen = best or fallback
    if chosen is None:
        # 전부 실패했으면 옛 경로라도 답을 준다. 조회 실패로 codex 를 막지 않는다.
        return await _query_codex_rate_limits()
    out["raw_plan_type"] = chosen.get("raw_plan_type")
    out["limits"] = chosen.get("limits") or []
    return out


async def handle_codex_usage(request):
    """AADS-193: /codex-usage — shared secret 보호 + 60초 캐시."""
    if not _relay_secret_ok(request):
        return web.json_response({"error": "invalid relay secret"}, status=403)
    # 캐시 확인
    now = time.time()
    cached = _CODEX_USAGE_CACHE.get("payload")
    cache_ts = _CODEX_USAGE_CACHE.get("ts", 0)
    if cached and (now - cache_ts) < _CODEX_USAGE_CACHE_TTL:
        return web.json_response({"cached": True, "age_sec": round(now - cache_ts, 1),
                                  "ttl_sec": _CODEX_USAGE_CACHE_TTL, **cached})
    # 라이브 호출 — 계정별로 묻는다(계정 하나만 보면 나머지 한도를 잃는다).
    payload = await _query_codex_rate_limits_all()
    payload["fetched_at"] = int(now)
    _CODEX_USAGE_CACHE["payload"] = payload
    _CODEX_USAGE_CACHE["ts"] = now
    return web.json_response({"cached": False, "ttl_sec": _CODEX_USAGE_CACHE_TTL, **payload})


def _relay_secret_ok(request):
    expected = _load_relay_secret()
    return bool(expected) and hmac.compare_digest(
        request.headers.get("X-Claude-Relay-Secret", ""), expected,
    )


@web.middleware
async def relay_secret_middleware(request, handler):
    if request.path != "/health" and not _relay_secret_ok(request):
        return web.json_response({"error": "invalid relay secret"}, status=403)
    if request.path in {"/stream", "/codex-stream", "/antigravity-stream", _SUBSCRIPTION_IMAGE_PATH}:
        _reject_if_draining()
    return await handler(request)


async def _fetch_antigravity_models_text():
    """호스트에서 `agy models` 를 실행한다. 반환 (text, ids, error_code, returncode)."""
    agy_bin = _resolve_antigravity_binary()
    if not agy_bin:
        return "", [], "agy_not_found", None
    try:
        proc = await asyncio.create_subprocess_exec(
            agy_bin, "models",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=_antigravity_clean_env(), start_new_session=True,
        )
    except OSError as exc:
        return "", [], "agy_spawn_failed:" + type(exc).__name__, None
    try:
        out, _err = await asyncio.wait_for(proc.communicate(), timeout=_ANTIGRAVITY_MODELS_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        _antigravity_kill_group(proc)
        return "", [], "agy_models_timeout", None
    if proc.returncode != 0:
        return "", [], "agy_models_failed", proc.returncode
    text = out.decode("utf-8", errors="replace")
    ids = _parse_antigravity_models_output(text)
    if not ids:
        return text, [], "agy_models_empty", 0
    _remember_antigravity_live_models(ids)
    return text, ids, None, 0


_ANTIGRAVITY_REFRESH_LOCK = None
_ANTIGRAVITY_LAST_REFRESH = 0.0


async def _refresh_antigravity_live_models_if_needed(name):
    """실행 요청 전: 캐시가 만료됐거나 요청 모델이 캐시에 없으면 `agy models` 를 1회 갱신한다.

    동시 요청은 잠금으로 한 번만 갱신한다. 갱신 실패 시 마지막 성공 캐시를 그대로 둔다(판정은 호출자가).
    """
    global _ANTIGRAVITY_REFRESH_LOCK, _ANTIGRAVITY_LAST_REFRESH
    name = str(name or "").strip()
    if not name or name in _ANTIGRAVITY_MODEL_MAP or name in _ANTIGRAVITY_RETIRED_MODELS:
        return
    if _antigravity_live_model_fresh(name):
        return
    if _ANTIGRAVITY_REFRESH_LOCK is None:
        _ANTIGRAVITY_REFRESH_LOCK = asyncio.Lock()
    entered = time.monotonic()
    async with _ANTIGRAVITY_REFRESH_LOCK:
        # 기다리는 동안 다른 요청이 이미 갱신했으면 다시 하지 않는다.
        if _ANTIGRAVITY_LAST_REFRESH >= entered or _antigravity_live_model_fresh(name):
            return
        try:
            await _fetch_antigravity_models_text()
        except Exception as exc:  # 갱신 실패는 거절 사유가 아니라 낡은 캐시로 판정
            logger.warning("agy models refresh failed: %s", type(exc).__name__)
        _ANTIGRAVITY_LAST_REFRESH = time.monotonic()


async def handle_antigravity_models(request):
    """호스트의 `agy models` 출력을 그대로 돌려준다. API 컨테이너에는 agy 가 없다. 실패하면 502 — 빈 목록으로 위장하지 않는다."""
    text, ids, err, rc = await _fetch_antigravity_models_text()
    if err:
        status = 504 if err == "agy_models_timeout" else 502
        body = {"error": err.split(":")[0]}
        if ":" in err:
            body["detail"] = err.split(":", 1)[1]
        if rc:
            body["returncode"] = rc
        return web.json_response(body, status=status)
    return web.json_response({"output": text, "count": len(ids)})


async def handle_codex_models(request):
    """호스트의 `codex debug models`(카탈로그 JSON)를 그대로 돌려준다. API 컨테이너에는 codex 가 없다.

    실패하면 502/504 — 빈 목록으로 위장하지 않는다(호출자는 실패 시 codex 행을 건드리지 않는다).
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            CODEX_BIN, "debug", "models",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        return web.json_response({"error": "codex_spawn_failed", "detail": type(exc).__name__}, status=502)
    try:
        out, _err = await asyncio.wait_for(proc.communicate(), timeout=_CODEX_MODELS_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            pass
        return web.json_response({"error": "codex_models_timeout"}, status=504)
    if proc.returncode != 0:
        return web.json_response({"error": "codex_models_failed", "returncode": proc.returncode}, status=502)
    return web.json_response({"output": out.decode("utf-8", errors="replace")})


async def handle_account_login_start(request):
    """OAuth 재로그인을 시작한다 — 화면의 '재로그인' 버튼이 여기를 부른다.

    자격증명 파일을 만들 수 있는 것은 각 CLI 뿐이고 그 파일은 호스트에 있다.
    API 컨테이너에는 마운트돼 있지 않아 릴레이(호스트 프로세스)가 대신 띄운다.
    """
    if not _relay_secret_ok(request):
        return web.json_response({"error": "invalid relay secret"}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    try:
        result = await account_login.start(str(body.get("target", "")))
    except account_login.LoginError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    logger.info("account_login_start target=%s state=%s", result["target"], result["state"])
    return web.json_response(result)


async def handle_account_bindings(request):
    """계정이 런타임에 닿아 있는지 — 화면의 '로그인 필요' 배지 판정에 쓴다."""
    if not _relay_secret_ok(request):
        return web.json_response({"error": "invalid relay secret"}, status=403)
    return web.json_response({"bindings": account_login.bindings()})


async def handle_account_login_status(request):
    if not _relay_secret_ok(request):
        return web.json_response({"error": "invalid relay secret"}, status=403)
    result = account_login.get(request.match_info["login_id"])
    if not result:
        return web.json_response({"error": "unknown login_id"}, status=404)
    return web.json_response(result)


async def handle_account_login_code(request):
    """클로드는 stdin 으로 코드를 받는다. 화면에서 받은 값을 그대로 넘긴다."""
    if not _relay_secret_ok(request):
        return web.json_response({"error": "invalid relay secret"}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    try:
        result = await account_login.submit_code(
            request.match_info["login_id"], str(body.get("code", "")))
    except account_login.LoginError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response(result)


async def handle_account_login_cancel(request):
    if not _relay_secret_ok(request):
        return web.json_response({"error": "invalid relay secret"}, status=403)
    try:
        result = await account_login.cancel(request.match_info["login_id"])
    except account_login.LoginError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response(result)


async def handle_oauth_switch(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    slot = body.get("slot")
    if not slot:
        slot = {"naver": "2", "gmail": "1"}.get(body.get("primary", "").lower())
    # 2026-09-16: 1/2 한정이던 것을 자격증명이 있는 슬롯 전체로 넓혔다. slot3(진아)이
    # 생겼기 때문이다. 자격증명이 없는 슬롯으로 넘기면 그 순간부터 모든 호출이
    # 죽으므로 파일 유무를 먼저 본다. 암묵 선택 차단(위 _EXTRA_SLOT_AUTH 주석)은
    # 그대로다 — 여기는 호출자가 명시적으로 지목한 경우다.
    if not re.fullmatch(r"[0-9]{1,3}", str(slot or "")):
        return web.json_response({"error": "slot must be a number"}, status=400)
    if not _slot_credentials_path(slot).exists():
        return web.json_response(
            {"error": f"slot{slot} 자격증명이 없다 — 먼저 로그인해라"}, status=409)
    # 이 파일은 DB 가 비었을 때만 읽히는 레거시 폴백이다(_read_oauth_tokens 는
    # DB 행이 있으면 그쪽 priority 로 current 를 정하고 먼저 돌아간다). 파일이
    # 없다고 전환을 실패로 돌리면, 정작 효력이 있는 DB 경로까지 같이 막힌다 —
    # 2026-09-17 설정 화면의 주계정 전환이 그래서 500 만 내고 있었다.
    try:
        if _ENV_OAUTH_FILE.exists():
            text = _ENV_OAUTH_FILE.read_text()
            new_text = re.sub(r"CURRENT_OAUTH=\d+", "CURRENT_OAUTH=" + slot, text)
            if new_text != text:
                _ENV_OAUTH_FILE.write_text(new_text)
                logger.info("OAuth switched: CURRENT_OAUTH=%s", slot)
        else:
            logger.info("OAuth switch: %s 없음 — DB priority 기준으로만 전환한다 (slot=%s)",
                        _ENV_OAUTH_FILE, slot)
    except OSError as e:
        logger.warning("OAuth switch: 레거시 파일 갱신 실패 (%s) — 계속 진행한다", e)
    global _last_429_slot
    _last_429_slot = 0
    _DB_OAUTH_CACHE["rows"] = None
    _DB_OAUTH_CACHE["ts"] = 0
    selected_auth = _pick_auth()
    return web.json_response({
        "ok": True,
        "slot": selected_auth["slot"],
        "label": selected_auth["label"],
        "auth_source": selected_auth["source"],
        "token_available": selected_auth["source"] != "none",
    })


async def _read_json_object(request):
    try:
        body = await request.json()
    except Exception:
        return None, web.json_response({"error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return None, web.json_response({"error": "JSON object required"}, status=400)
    return body, None


async def handle_patrol_tool_call(request):
    """Forward a dispatch-bound MCP patrol tool call to its originating API stream."""
    body, err_resp = await _read_json_object(request)
    if err_resp is not None:
        return err_resp

    dispatch_id = str(body.get("dispatch_id") or "").strip()
    request_id = str(body.get("request_id") or "").strip()
    session_id = str(body.get("session_id") or "").strip()
    execution_id = str(body.get("execution_id") or "").strip()
    tool = str(body.get("tool") or "").strip()
    arguments = body.get("arguments")
    if not dispatch_id or not request_id or not tool or not isinstance(arguments, dict):
        return web.json_response({"error": "invalid_patrol_tool_request"}, status=400)

    dispatch = _PATROL_DISPATCHES.get(dispatch_id)
    if dispatch is None or not dispatch.is_alive():
        return web.json_response({"error": "patrol_dispatch_unavailable"}, status=410)
    if session_id != dispatch.session_id or execution_id != dispatch.execution_id:
        return web.json_response({"error": "patrol_dispatch_mismatch"}, status=403)
    if request_id in dispatch.seen_request_ids:
        return web.json_response({"error": "patrol_request_duplicate"}, status=409)
    dispatch.seen_request_ids.add(request_id)

    remaining_dispatch = max(0.0, dispatch.expires_at - time.monotonic())
    effective_timeout = min(max(0.001, float(_PATROL_TOOL_TIMEOUT_SEC)), remaining_dispatch)
    if effective_timeout <= 0:
        _close_patrol_dispatch(dispatch)
        return web.json_response({"error": "patrol_dispatch_unavailable"}, status=410)
    deadline_at = time.time() + effective_timeout

    loop = asyncio.get_event_loop()
    fut = loop.create_future()
    entry = _PendingPatrolRequest(fut, deadline_at, session_id, execution_id, tool, request)
    if entry.disconnected():
        _close_patrol_dispatch(dispatch)
        return web.json_response({"error": "patrol_dispatch_closed"}, status=410)
    dispatch.pending[request_id] = entry
    event = {
        "type": "patrol_tool_request",
        "dispatch_id": dispatch_id,
        "request_id": request_id,
        "session_id": session_id,
        "execution_id": execution_id,
        "tool": tool,
        "arguments": arguments,
        "expires_at": deadline_at,
    }
    try:
        await _stream_write(dispatch.response, json.dumps(event, ensure_ascii=False).encode("utf-8") + b"\n")
        result = await asyncio.wait_for(fut, timeout=max(0, deadline_at - time.time()))
    except asyncio.TimeoutError:
        _close_patrol_dispatch(dispatch)
        return web.json_response({"error": "patrol_tool_timeout"}, status=504)
    except (ConnectionResetError, RuntimeError):
        _close_patrol_dispatch(dispatch)
        return web.json_response({"error": "patrol_dispatch_closed"}, status=410)
    except asyncio.CancelledError:
        _close_patrol_dispatch(dispatch)
        raise
    finally:
        dispatch.pending.pop(request_id, None)
    return web.json_response({"ok": True, "result": result})


async def handle_patrol_tool_claim(request):
    """Verify an in-flight patrol tool request is still live and claim it once before execution."""
    body, err_resp = await _read_json_object(request)
    if err_resp is not None:
        return err_resp

    dispatch_id = str(body.get("dispatch_id") or "").strip()
    request_id = str(body.get("request_id") or "").strip()
    session_id = str(body.get("session_id") or "").strip()
    execution_id = str(body.get("execution_id") or "").strip()
    tool = str(body.get("tool") or "").strip()
    if not dispatch_id or not request_id or not session_id or not execution_id or not tool:
        return web.json_response({"error": "invalid_patrol_tool_claim"}, status=400)

    dispatch = _PATROL_DISPATCHES.get(dispatch_id)
    if dispatch is None or not dispatch.is_alive():
        return web.json_response({"error": "patrol_dispatch_unavailable"}, status=410)
    if session_id != dispatch.session_id or execution_id != dispatch.execution_id:
        return web.json_response({"error": "patrol_dispatch_mismatch"}, status=403)
    entry = dispatch.pending.get(request_id)
    if entry is None or entry.future.done():
        return web.json_response({"error": "patrol_request_not_pending"}, status=410)
    if entry.tool != tool:
        return web.json_response({"error": "patrol_request_mismatch"}, status=403)
    phase = body.get("phase", "claim")
    if phase not in ("claim", "watch", "confirm"):
        return web.json_response({"error": "invalid_patrol_phase"}, status=400)
    if phase != "claim" and not entry.claimed:
        return web.json_response({"error": "patrol_request_unclaimed"}, status=409)
    if phase == "watch":
        # Wait for disposal without propagating watcher cancellation to the caller.
        # Bound each wait so an abandoned HTTP watch cannot outlive the request.
        until = time.monotonic() + 4.0
        while not entry.future.done() and not entry.disconnected() and dispatch.is_alive():
            remaining = min(until - time.monotonic(), entry.deadline_at - time.time())
            if remaining <= 0:
                break
            await asyncio.wait([entry.future], timeout=min(remaining, 0.1))
    if entry.future.done() or dispatch.pending.get(request_id) is not entry:
        return web.json_response({"error": "patrol_request_not_pending"}, status=410)
    if time.time() >= entry.deadline_at:
        # The waiting caller owns expiry and must return 504, not a disconnect.
        return web.json_response({"error": "patrol_request_expired"}, status=410)
    if not dispatch.is_alive() or entry.disconnected():
        _close_patrol_dispatch(dispatch)
        return web.json_response({"error": "patrol_dispatch_closed"}, status=410)
    if phase == "claim":
        if entry.claimed:
            return web.json_response({"error": "patrol_request_already_claimed"}, status=409)
        entry.claimed = True
    return web.json_response({"ok": True, "phase": phase, "expires_at": entry.deadline_at})


async def handle_patrol_tool_result(request):
    """Receive an originating API's tool execution result for an in-flight patrol call."""
    body, err_resp = await _read_json_object(request)
    if err_resp is not None:
        return err_resp

    dispatch_id = str(body.get("dispatch_id") or "").strip()
    request_id = str(body.get("request_id") or "").strip()
    result = body.get("result")
    if not dispatch_id or not request_id or not isinstance(result, str):
        return web.json_response({"error": "invalid_patrol_tool_result"}, status=400)

    dispatch = _PATROL_DISPATCHES.get(dispatch_id)
    if dispatch is None or not dispatch.is_alive():
        return web.json_response({"error": "patrol_dispatch_unavailable"}, status=410)
    entry = dispatch.pending.pop(request_id, None)
    if entry is None:
        return web.json_response({"error": "patrol_request_not_pending"}, status=404)
    fut = entry.future if isinstance(entry, _PendingPatrolRequest) else entry
    if fut.done():
        return web.json_response({"error": "patrol_request_not_pending"}, status=404)
    if isinstance(entry, _PendingPatrolRequest) and time.time() >= entry.deadline_at:
        _close_patrol_dispatch(dispatch)
        return web.json_response({"error": "patrol_request_expired"}, status=410)
    fut.set_result(result)
    return web.json_response({"ok": True})


async def handle_sessions(request):
    return web.json_response(_session_map)


async def handle_reset_session(request):
    aads_sid = request.match_info.get("aads_session_id", "")
    keys = _session_keys_for(aads_sid)
    if keys:
        for k in keys:
            _session_map.pop(k, None)
        _save_session_map()
        return web.json_response({"deleted": keys})
    return web.json_response({"error": "not found"}, status=404)


async def _lease_watchdog():
    """AADS-191B: 60초마다 stale lease 감지 후 강제 종료.

    OS-level `timeout` 명령(8-B)이 이미 hard kill을 보장하지만,
    relay 내부 lease 상태도 일관성 유지 + 운영 로그 가시성을 위해 병행.
    """
    while True:
        try:
            await asyncio.sleep(60)
            now = time.time()
            for entry in list(_LEASE_REGISTRY.values()):
                age = now - entry.get("started_at", now)
                if age <= _MAX_LEASE_SEC:
                    continue
                pid = entry.get("proc_pid")
                logger.warning(
                    "lease_watchdog: stale lease_id=%s relay=%s session=%s age=%.0fs pid=%s — SIGKILL",
                    entry.get("lease_id"), entry.get("relay"),
                    entry.get("session_id"), age, pid,
                )
                if pid:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except Exception as kill_err:
                        logger.warning("lease_watchdog kill failed pid=%s: %s", pid, kill_err)
        except asyncio.CancelledError:
            logger.info("lease_watchdog cancelled — exiting")
            return
        except Exception as exc:
            logger.error("lease_watchdog loop error: %s", exc)


async def _on_startup(app):
    """앱 시작 시 실제 이벤트 루프에서 Semaphore 생성 (Python 3.6 호환)."""
    global _semaphore
    _semaphore = asyncio.Semaphore(_MAX_CONCURRENT)
    logger.info("Semaphore created: max_concurrent=%d", _MAX_CONCURRENT)
    # AADS-191B: lease watchdog 시작
    app["_lease_watchdog_task"] = asyncio.create_task(_lease_watchdog())
    app["_subscription_recheck_task"] = asyncio.create_task(_subscription_recheck_loop())
    logger.info(
        "Lease watchdog started: max_lease_sec=%.0f os_timeout=%s stderr_read_timeout=%.1f",
        _MAX_LEASE_SEC, _OS_TIMEOUT_ENABLED, _STDERR_READ_TIMEOUT_SEC,
    )


def create_app():
    if not _load_relay_secret():
        logger.error("Relay shared secret missing or empty; non-health requests denied")
    app = web.Application(middlewares=[relay_secret_middleware])
    app.on_startup.append(_on_startup)
    app.router.add_post("/admin/drain", handle_drain)
    app.router.add_post("/admin/undrain", handle_drain)
    app.router.add_post("/stream", handle_stream)
    app.router.add_post("/codex-stream", handle_codex_stream)
    app.router.add_post("/antigravity-stream", handle_antigravity_stream)
    app.router.add_post("/patrol-tool-call", handle_patrol_tool_call)
    app.router.add_post("/patrol-tool-claim", handle_patrol_tool_claim)
    app.router.add_post("/patrol-tool-result", handle_patrol_tool_result)
    app.router.add_post(_SUBSCRIPTION_IMAGE_PATH, handle_subscription_image)
    app.router.add_get("/antigravity-models", handle_antigravity_models)
    app.router.add_get("/codex-models", handle_codex_models)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/leases", handle_leases)
    app.router.add_get("/codex-usage", handle_codex_usage)
    app.router.add_post("/oauth/switch", handle_oauth_switch)
    app.router.add_get("/account-bindings", handle_account_bindings)
    app.router.add_post("/account-login", handle_account_login_start)
    app.router.add_get("/account-login/{login_id}", handle_account_login_status)
    app.router.add_post("/account-login/{login_id}/code", handle_account_login_code)
    app.router.add_delete("/account-login/{login_id}", handle_account_login_cancel)
    app.router.add_get("/sessions", handle_sessions)
    app.router.add_delete("/sessions/{aads_session_id}", handle_reset_session)
    return app


def main():
    _load_session_map()
    auth_mode = "DIRECT_OAUTH" if _DIRECT_OAUTH_ENABLED else "LITELLM_PROXY"
    logger.info("Starting Claude Relay on port %d (%d sessions) [auth=%s]", PORT, len(_session_map), auth_mode)
    if _DIRECT_OAUTH_ENABLED:
        _ensure_relay_home()
        for _s in ("1", "2"):
            _status = _slot_auth_status(_s)
            logger.info(
                "slot%s auth source=%s status=%s refresh_capable=%s",
                _s, _status["source"], _status["status"], _status["refresh_capable"],
            )
        selected_auth = _pick_auth()
        logger.info(
            "OAuth ready: slot=%s label=%s source=%s ok=%s",
            selected_auth["slot"], selected_auth["label"], selected_auth["source"],
            selected_auth["source"] != "none",
        )
    app = create_app()
    web.run_app(app, host="0.0.0.0", port=PORT, access_log=logger)


if __name__ == "__main__":
    main()
