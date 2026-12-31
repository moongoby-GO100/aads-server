"""관리감독 세션의 실행 정책. 호스트 릴레이가 로드하므로 최상위는 Python 3.6 표준 라이브러리만 쓴다."""

import asyncio
import hashlib
import json
import logging
import sys
from collections import OrderedDict
from threading import Lock
from time import monotonic
from typing import Any, Optional, Tuple

from mcp_servers.session_role_policy_data import (
    BLOCK_MESSAGE, COORDINATION_TOOLS, RELAY_TOOLS, Identity, LookupStatus,
    _ALLOWED, _SESSION_IDS, _SUPERVISORS, _uuid, candidate, classify, is_supervisor, restricted,
    environment_chat_turn, environment_session_id,
)

logger = logging.getLogger(__name__)


def in_chat_turn() -> bool:
    from app.services.tool_executor import current_chat_turn, current_relay_execution_id

    chat = sys.modules.get("app.services.chat_service")
    return bool(
        current_chat_turn.get() or current_relay_execution_id.get()
        or (chat and chat._current_execution_id.get()) or environment_chat_turn()
    )


def current_identity() -> Tuple[str, str]:
    from app.services.tool_executor import current_chat_session_id, current_tenant_id

    sid = str(current_chat_session_id.get() or "").strip()
    if sid:
        return current_tenant_id.get(), sid
    return "", environment_session_id()


async def lookup_identity(session_id: str) -> Identity:
    """후보 세션의 DB 소속 확인 결과를 명시적으로 반환한다."""
    try:
        from app.core.db_pool import get_pool

        async with get_pool().acquire() as conn:
            tenant_id = await conn.fetchval(
                "SELECT tenant_id::text FROM chat_sessions WHERE id = $1::uuid", _uuid(session_id),
            )
    except Exception as exc:
        logger.warning("session_role_lookup_failed session_id=%s error=%s", session_id, type(exc).__name__)
        return Identity(None, session_id, LookupStatus.FAILED)
    return classify(tenant_id, session_id)


async def identity_for_session(session_id: str, tenant_id: str = "") -> Identity:
    """고정된 세션에 대해서만 조회한다. 다른 턴의 테넌트는 상속하지 않는다."""
    if candidate(session_id) and not _uuid(tenant_id):
        return await lookup_identity(session_id)
    return classify(tenant_id, session_id)


async def bound_identity(server_session_id: str = "") -> Identity:
    """도구 인자를 받지 않는다. 현재 턴이 없을 때만 서버가 전달한 세션을 쓴다."""
    from app.services.tool_executor import current_chat_session_id, current_tenant_id

    sid = str(current_chat_session_id.get() or "").strip()
    if sid:
        return await identity_for_session(sid, current_tenant_id.get())
    return await identity_for_session(str(server_session_id or "").strip() or environment_session_id())


def filter_offered_tools(tools: Any, *, identity: Optional[Identity] = None) -> Any:
    role = identity or classify(*current_identity())
    if not tools or not role.is_restricted(chat_turn=in_chat_turn()):
        return tools
    return [
        tool for tool in tools
        if (tool.get("name") if isinstance(tool, dict) else getattr(tool, "name", None)) in _ALLOWED
    ]


# 입력 원문은 보관하지 않는다. 단조 시각 순서로 만료된 항목만 제거한다.
_audit_times = OrderedDict()
_audit_lock = Lock()


async def _audit(sid: str, tool: str, params: Any, reason: str) -> None:
    try:
        raw = json.dumps(params, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError, RecursionError):
        raw = repr(params)
    digest = hashlib.sha256(raw.encode("utf-8", errors="backslashreplace")).hexdigest()
    key = sid, tool, digest
    with _audit_lock:
        now = monotonic()
        while _audit_times and now - next(iter(_audit_times.values())) >= 60:
            _audit_times.popitem(last=False)
        if key in _audit_times:
            return
        _audit_times[key] = now
    # API 워커·MCP 프로세스가 바뀌어도 60초 동안 한 번만 기록한다.
    # Redis가 응답하지 않으면 위의 프로세스 내 중복 억제만 적용한다.
    try:
        from app.services.redis_stream import _get_redis

        redis = await _get_redis()
        audit_key = hashlib.sha256(json.dumps(key).encode()).hexdigest()
        if not await asyncio.wait_for(
            redis.set("session-role:audit:" + audit_key, "1", nx=True, ex=60), timeout=0.25,
        ):
            # 다른 워커가 먼저 기록했다. 그 워커의 만료 시점보다 길게 억제하지 않는다.
            with _audit_lock:
                _audit_times.pop(key, None)
            return
    except Exception:
        pass
    logger.warning(
        "session_role_blocked session_id=%s tool=%r reason=%s input_hash=%s",
        sid, tool, reason, digest,
    )


async def check(tool_name: str, params: Any, *, identity: Optional[Identity] = None) -> Optional[str]:
    """허용하면 None, 차단하면 기존 실행기와 승인 카드가 인식하는 JSON을 반환한다."""
    role = identity or await bound_identity()
    if not role.is_restricted(chat_turn=in_chat_turn()):
        return None
    if isinstance(tool_name, str) and tool_name in _ALLOWED:
        return None
    name = str(tool_name or "")
    reason = "tool_not_allowlisted" if role.status is LookupStatus.CONFIRMED else "unverified_chat_identity"
    await _audit(_uuid(role.session_id), name, params, reason)
    return json.dumps({
        "error": "session_role_blocked", "blocked": True, "tool": name,
        "reason_code": reason, "message": BLOCK_MESSAGE,
    }, ensure_ascii=False)
