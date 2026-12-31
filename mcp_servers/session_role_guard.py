"""호스트 MCP에서 API 패키지 초기화 없이 적용하는 실행 정책."""

import hashlib
import json
import logging
from time import monotonic

from mcp_servers.session_role_policy_data import (
    BLOCK_MESSAGE, _ALLOWED, _SESSION_IDS, _SUPERVISORS, candidate, classify,
    environment_chat_turn, environment_session_id, restricted,
)

logger = logging.getLogger(__name__)

_audit_times = {}


def blocked(name: str, params: dict, session_id: str) -> str:
    """구버전 API에도 원문을 남기지 않고 동일 요청의 로그를 60초간 억제한다."""
    raw = json.dumps(params, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(raw.encode("utf-8", errors="backslashreplace")).hexdigest()
    now = monotonic()
    while _audit_times and now - next(iter(_audit_times.values())) >= 60:
        _audit_times.pop(next(iter(_audit_times)))
    key = session_id, name, digest
    if key not in _audit_times:
        _audit_times[key] = now
        logger.warning("session_role_blocked session_id=%s tool=%r input_hash=%s", session_id, name, digest)
    return json.dumps({
        "error": "session_role_blocked", "blocked": True, "tool": name,
        "reason_code": "tool_not_allowlisted", "message": BLOCK_MESSAGE,
    }, ensure_ascii=False)
