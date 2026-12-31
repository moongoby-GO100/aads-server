"""
AADS-186A: 도구 실행기 — Anthropic Tool Use API 도구 실행.
일반 도구 20초, DB 도구 125초, 장시간 도구 55초, 브라우저 도구 210초 타임아웃.
신규 워크플로우 도구: inspect_service, get_all_service_status, generate_directive
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import time as _time
import inspect
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional
from urllib.parse import unquote, urlparse, urlsplit, urlunsplit

import httpx

from app.services import patrol_guard

logger = logging.getLogger(__name__)

# AI 리뷰 diff 캡쳐 재시도 — 인프라 실패만 1회 재시도(총 2회), 대기는 고정 1초.
_REVIEW_DIFF_MAX_ATTEMPTS = 2
_REVIEW_DIFF_RETRY_DELAY_SEC = 1.0


class _DryRunRollback(Exception):
    def __init__(self, plan: list):
        self.plan = plan


class _MaxAffectedExceeded(Exception):
    def __init__(self, actual: int, limit: int):
        self.actual = actual
        self.limit = limit


class _GuardedDryRunRollback(Exception):
    """db_safe_write dry_run: 실제 실행과 같은 보호 판정을 마친 뒤 트랜잭션을 되돌린다."""

    def __init__(self, result: str, protected_count: int):
        self.result = result
        self.protected_count = protected_count


async def _execute_single_statement(conn: Any, sql: str, params: list) -> str:
    """확장 쿼리 프로토콜(prepare)로 실행한다.

    params 없는 conn.execute 는 simple query 라 여러 문장을 한 번에 돌린다.
    prepare 는 서버가 다중 문장을 거부하므로 렉서(db_write_sql_guard) 뒤의 2차 방어선이다.
    """
    stmt = await conn.prepare(sql)
    await stmt.fetch(*params)
    return stmt.get_statusmsg()


# db_safe_write 가 쓸 수 있는 DB. SF/NTV2 는 MySQL, ACCT 는 읽기전용 롤이라 허용하지 않는다.
# 미등록·미지원 값은 AADS 로 폴백하지 않고 차단한다 — 엉뚱한 DB 에 쓰는 것이 최악의 실패다.
_DB_SAFE_WRITE_PROJECTS = frozenset({"GO100"})

_DB_SAFE_WRITE_GO100_BLOCKED_MESSAGE = (
    "db_safe_write 는 contabo14(GO100/KIS) DB 에 쓰지 않습니다. "
    "14번 쓰기는 GO100 담당이 14번에서 승인 카드를 거쳐 직접 실행하십시오."
)


def _resolve_db_safe_write_project(raw: Any) -> tuple[Optional[str], Optional[str]]:
    """(resolved, error). 생략/AADS → 'AADS'. GO100/KIS 는 차단, 지원 외·접속정보 없음도 error."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "AADS", None
    name = str(raw).strip().upper()
    if name == "AADS":
        return "AADS", None
    from app.api.ceo_chat_tools_db import (
        _PROJECT_ALIAS, _get_db_type, _get_project_db_config,
    )
    resolved = _PROJECT_ALIAS.get(name, name)
    # DB_SAFE_WRITE_ALLOW_GO100=1 은 되돌리기 전용 스위치다(.env·compose 에 넣지 않는다).
    if resolved == "GO100" and os.getenv("DB_SAFE_WRITE_ALLOW_GO100") != "1":
        return None, _DB_SAFE_WRITE_GO100_BLOCKED_MESSAGE
    if resolved not in _DB_SAFE_WRITE_PROJECTS or _get_db_type(resolved) != "postgresql":
        return None, (
            f"db_safe_write 미지원 project: {raw} "
            "(지원: 생략/AADS. GO100/KIS 차단, SF/NTV2/ACCT 미지원)"
        )
    config = _get_project_db_config(resolved)
    if not config or not config.get("database"):
        return None, f"프로젝트 {resolved} DB 접속 정보 미설정"
    return resolved, None


@asynccontextmanager
async def _db_safe_write_conn(resolved: str):
    """resolved 프로젝트 DB 커넥션. AADS 는 내부 풀, 그 외는 프로젝트 풀 — 서로 폴백하지 않는다."""
    if resolved == "AADS":
        from app.core.db_pool import get_pool
        async with get_pool().acquire() as conn:
            yield conn
    else:
        from app.api.ceo_chat_tools_db import _borrow_pg_pool
        async with _borrow_pg_pool(resolved) as pool:
            async with pool.acquire() as conn:
                yield conn


def _json_default(obj: Any) -> Any:
    """Custom JSON serializer for objects not handled by default json encoder."""
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if isinstance(obj, (bytes, bytearray)):
        return f"<binary {len(obj)} bytes>"
    return str(obj)


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "no", "n", "off"}:
            return False
    return bool(value)


def _local_pid_alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, TypeError):
        return False


def _terminate_local_process_tree(pid: Any) -> Dict[str, Any]:
    """Best-effort SIGTERM for a local runner wrapper and its children."""
    try:
        root_pid = int(pid)
    except (ValueError, TypeError):
        return {"pid": pid, "terminated": False, "reason": "invalid_pid"}

    descendants: list[int] = []
    queue = [root_pid]
    while queue:
        current = queue.pop(0)
        children_path = f"/proc/{current}/task/{current}/children"
        try:
            with open(children_path, "r", encoding="utf-8") as f:
                children = [int(x) for x in f.read().split() if x.strip()]
        except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError):
            children = []
        descendants.extend(children)
        queue.extend(children)

    targets = list(dict.fromkeys(list(reversed(descendants)) + [root_pid]))
    signaled: list[int] = []
    for target in targets:
        try:
            os.kill(target, 15)
            signaled.append(target)
        except ProcessLookupError:
            continue
        except PermissionError:
            return {"pid": root_pid, "terminated": False, "reason": "permission_denied", "signaled": signaled}
    return {"pid": root_pid, "terminated": bool(signaled), "signaled": signaled}

# Pipeline Runner 등에서 현재 채팅 세션 ID를 도구에 전달하기 위한 컨텍스트 변수
current_chat_session_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_chat_session_id", default=""
)
current_tenant_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_tenant_id", default=""
)
# 세션 ID를 잃어도 채팅 턴의 출처를 판별할 수 있도록 별도 표식을 둔다.
current_chat_turn: contextvars.ContextVar[bool] = contextvars.ContextVar("current_chat_turn", default=False)


# The bridge supplies the launching turn ID; DB lease checks remain authoritative.
current_relay_execution_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_relay_execution_id", default=""
)


async def resolve_relay_turn_lease(
    conn: Any, session_id: str, execution_id: str,
) -> Optional[tuple[str, int, str]]:
    """중계 경로의 execution_id 를 살아 있는 턴 lease 로 해석한다.

    통과 조건(모두 DB 에서 확인): 행의 session_id 가 호출 세션과 같고,
    status IN ('running','retrying') 이며 lease_expires_at > now.
    통과하면 (owner_instance, owner_epoch, execution_id) 를, 아니면 None 을 돌려준다.
    None 이면 호출자는 어떤 lease 와도 맞지 않는 값으로 execute_change_set 을 불러
    execution_owner_lease_invalid 가 그대로 나게 한다(거부 유지).
    """
    try:
        exec_uuid = str(uuid.UUID(str(execution_id or "")))
        sess_uuid = str(uuid.UUID(str(session_id or "")))
    except (ValueError, AttributeError):
        return None
    row = await conn.fetchrow(
        """SELECT id::text AS id, owner_instance, owner_epoch FROM chat_turn_executions
            WHERE id=$1::uuid AND session_id=$2::uuid
              AND status IN ('running','retrying') AND lease_expires_at > clock_timestamp()""",
        exec_uuid, sess_uuid,
    )
    if not row or row["owner_instance"] is None or row["owner_epoch"] is None:
        return None
    return str(row["owner_instance"]), int(row["owner_epoch"]), str(row["id"])


_KST = timezone(timedelta(hours=9))


def _kst_iso(value: Any) -> Optional[str]:
    """DB 시각을 KST ISO 문자열로. 도구가 돌려주는 시각은 항상 한국시간이다.

    이 서버의 로컬 타임존은 Europe/Berlin 이라 그대로 내려보내면 8~9시간
    어긋난다. offset 이 없는 값이 섞여 들어온 적이 있어 naive 는 UTC 로 본다.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(_KST).isoformat()
    return str(value)


def _resolve_bound_chat_session_id(explicit_session_id: Any = "") -> str:
    """Resolve the chat session bound to the current request."""
    from app.services import session_role_guard

    session_id = str(current_chat_session_id.get("") or explicit_session_id
                     or session_role_guard.environment_session_id() or "").strip()
    if session_id:
        return session_id
    if session_role_guard.in_chat_turn():
        return ""
    try:
        from app.services.agent_sdk_service import get_active_chat_session_id

        return get_active_chat_session_id()
    except Exception:
        return ""


async def resolve_bound_tenant_id(explicit_tenant_id: Any = "", explicit_session_id: Any = "") -> str:
    tenant_id = str(current_tenant_id.get("") or "").strip()
    if not tenant_id and explicit_tenant_id:
        _explicit = str(explicit_tenant_id).strip()
        try:
            uuid.UUID(_explicit)
            tenant_id = _explicit
        except (ValueError, AttributeError):
            pass  # ACCT 등 다른 DB의 숫자 tenant_id — AADS UUID tenant_id가 아님
    if tenant_id:
        return tenant_id
    session_id = _resolve_bound_chat_session_id(explicit_session_id)
    if not session_id:
        return ""
    try:
        from app.services.tenant_usage_limits import resolve_tenant_id_for_session

        return await resolve_tenant_id_for_session(session_id) or ""
    except Exception:
        return ""


def _missing_tenant_id_result(tool_name: str) -> Dict[str, str]:
    chat_context = bool(str(current_chat_session_id.get("") or "").strip())
    tenant_context = bool(str(current_tenant_id.get("") or "").strip())
    return {
        "error": "missing_tenant_id",
        "message": f"{tool_name} requires a tenant-bound chat session",
        "hint": (
            "session_id 를 명시하거나 채팅 세션 안에서 호출하라 "
            "(호출 경로 감지: "
            f"current_chat_session_id contextvar={'있음' if chat_context else '없음'}, "
            f"current_tenant_id contextvar={'있음' if tenant_context else '없음'})"
        ),
    }


_GLOBAL_TASK_SCOPES = frozenset({"all", "global"})

LITELLM_BASE_URL = os.getenv("LITELLM_BASE_URL", "http://aads-litellm:4000")
LITELLM_API_KEY = os.getenv("LITELLM_MASTER_KEY", "")
_AADS_API_BASE = os.getenv("AADS_API_BASE", "http://localhost:8080")

_MAX_RESULT_CHARS = 25000  # ~8000 토큰 (지시서 기준 25,000 허용)


def _redact_and_truncate(result: Any) -> str:
    """도구 결과 → 구조 가림 → 직렬화 → 텍스트 가림 → (그 다음) 길이 제한.

    가림은 반드시 자르기 전에 한다. 잘림 지점에 걸린 비밀값 앞부분이 남지 않게 하기 위함이다.
    가림 자체가 실패하면 원문을 내보내지 않고 차단 문구를 반환한다.
    """
    try:
        from app.core.secret_redact import redact_tail, redact_text_counted, redact_value_counted

        n = 0
        if isinstance(result, (dict, list, tuple)):
            result, n = redact_value_counted(result)
        text = (
            result
            if isinstance(result, str)
            else json.dumps(result, ensure_ascii=False, indent=2, default=_json_default)
        )
        text, n2 = redact_text_counted(text)
        n += n2
        if len(text) > _MAX_RESULT_CHARS:
            text = redact_tail(text[:_MAX_RESULT_CHARS]) + "\n...[결과 일부 생략]"
        if n:
            text += f"\n[보안] 비밀값 {n}건을 가렸습니다"
        return text
    except Exception:
        logger.warning("tool output redaction failed", exc_info=True)
        return "[ERROR] 도구 출력 비밀값 가림 실패 — 결과를 차단했습니다"
_TOOL_TIMEOUT = 20.0  # 일반 도구 타임아웃
_DIRECT_APPROVAL_TOOL_TIMEOUT = 300.0
_DATABASE_TOOL_TIMEOUT = max(float(os.getenv("AADS_DATABASE_TOOL_TIMEOUT_SECONDS", "125")), 125.0)
_LONG_TOOL_TIMEOUT = 55.0  # MCP stdio 클라이언트 타임아웃(~60s) 이내로 응답 보장
_BROWSER_TOOL_TIMEOUT = 210.0  # Browser Bridge CDP/PC Agent 명령(최대 180s) + 여유
_BROWSER_TOOLS = frozenset({
    "smart_browser",
    "browser_connect", "browser_navigate", "browser_snapshot", "browser_screenshot",
    "browser_click", "browser_fill", "browser_press_key", "browser_select_option",
    "browser_check", "browser_upload_file", "browser_download", "browser_tab_list",
    "browser_clear_site_session", "browser_dismiss_site_popups",
    "capture_screenshot", "e2e_verify",
})
_DATABASE_TOOLS = frozenset({
    "query_database",
    "query_db",
    "query_project_database",
    "list_project_databases",
    "goal_register",
    "handover_write",
    "handover_search",
    "handover_export",
    "canonical_document_register",
    "canonical_document_lookup",
    "canonical_document_review",
    "canonical_document_approve",
    "mockup_review_submit",
    "braming_lookup",
    "braming_manage",
    "skill_find",
    "skill_load",
    "skill_execute",
})


_PC_API_RETRY_DELAY = 0.4


def _pc_api_error_reason(exc: BaseException) -> str:
    """예외를 고정 문구로만 분류한다 (str(exc) 원문은 비밀값이 섞일 수 있어 쓰지 않는다)."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.ConnectError):
        return "connect_error"
    if isinstance(exc, ValueError):
        return "invalid_json"
    return "transport_error"


def _pc_api_candidate_label(url: str, index: int) -> str:
    """후보 URL 대신 쓸 안전한 라벨 (host:port 와 고정 경로만, 파싱 실패 시 candidate-N)."""
    fallback = f"candidate-{index}"
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return fallback
    if parsed.scheme not in ("http", "https") or not host:
        return fallback
    host_port = f"{host}:{port}" if port else host
    return f"{host_port}/pc-agent/agents"


def _split_pc_api_base(base: str) -> tuple[str, tuple[str, str] | None] | None:
    """base URL 에서 userinfo·쿼리·프래그먼트를 떼어 (비밀 없는 base, auth) 로 돌려준다.

    httpx 는 요청 URL 전체를 INFO 로그에 남기므로 비밀값은 URL 에 두지 않고 auth 인자로만 넘긴다.
    파싱 불가면 None (호출부가 고정 문구만 기록한다).
    """
    try:
        parts = urlsplit(base.strip())
        host = parts.hostname
        port = parts.port
        username, password = parts.username, parts.password
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    netloc = f"[{host}]" if ":" in host else host
    if port:
        netloc = f"{netloc}:{port}"
    clean = urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))
    auth = None
    if username is not None or password is not None:
        auth = (unquote(username or ""), unquote(password or ""))
    return clean, auth


async def _fetch_pc_agent_statuses_from_api_detailed() -> tuple[list[dict[str, Any]], list[str], bool]:
    """Read the live PC-Agent registry from the API process.

    Returns ``(agents, errors, reached)``.  ``reached`` is True when at least one
    candidate answered 2xx with a valid payload, so an empty ``agents`` list means
    a confirmed zero.  ``reached`` False means every candidate failed and the
    count is unknown; ``errors`` carries one reason per failed candidate.
    Transient failures (connect/timeout/5xx) are retried once; 4xx are not.
    """
    configured = str(os.getenv("AADS_API_URL", "") or "")
    candidates: list[tuple[str, tuple[str, str] | None]] = []
    errors: list[str] = []
    for raw_index, base in enumerate(
        (
            configured,
            f"{_AADS_API_BASE.rstrip('/')}/api/v1",
            "http://127.0.0.1:8100/api/v1",
            "http://127.0.0.1:8102/api/v1",
        ),
        start=1,
    ):
        if not base:
            continue
        split = _split_pc_api_base(base)
        if split is None:
            errors.append(f"candidate-{raw_index}: invalid candidate")
            continue
        clean_base, auth = split
        normalized = clean_base if clean_base.endswith("/api/v1") else f"{clean_base}/api/v1"
        candidate = (f"{normalized}/pc-agent/agents", auth)
        if candidate not in candidates:
            candidates.append(candidate)

    reached = False
    async with httpx.AsyncClient(timeout=5.0) as client:
        for index, (url, auth) in enumerate(candidates, start=1):
            label = _pc_api_candidate_label(url, index)
            payload: Any = None
            ok = False
            for attempt in (1, 2):
                try:
                    response = await client.get(url, auth=auth)
                    response.raise_for_status()
                    payload = response.json()
                    ok = True
                    break
                except (httpx.HTTPError, ValueError, TypeError) as exc:
                    transient = isinstance(exc, httpx.TransportError) or (
                        isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500
                    )
                    if transient and attempt == 1:
                        await asyncio.sleep(_PC_API_RETRY_DELAY)
                        continue
                    errors.append(f"{label}: {_pc_api_error_reason(exc)}")
                    break
            if not ok:
                continue
            agents = payload.get("agents") if isinstance(payload, dict) else None
            if not isinstance(agents, list):
                errors.append(f"{label}: invalid payload")
                continue
            if not agents:
                reached = True
                continue
            valid = [item for item in agents if isinstance(item, dict)]
            if not valid:
                errors.append(f"{label}: invalid payload")
                continue
            return valid, errors, True
    return [], errors, reached


async def _fetch_pc_agent_statuses_from_api() -> list[dict[str, Any]]:
    """Backward-compatible wrapper returning only the agent list."""
    agents, _errors, _reached = await _fetch_pc_agent_statuses_from_api_detailed()
    return agents


_PC_ROUTE_FALLBACK_ERROR_CODES = frozenset({
    "PC_AGENT_OFFLINE",
    "NO_CAPABLE_AGENT",
    "AGENT_BUSY",
    "LEASE_EXPIRED",
})


async def _route_pc_command_via_api(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Forward a routed PC-Agent command to the API process.

    MCP bridge workers own a separate (empty) ``pc_agent_manager`` instance, so a
    locally-routed command fails with PC_AGENT_OFFLINE even while the Uvicorn
    process holds healthy WebSocket sessions.  ``/pc-agent/route-execute``
    already implements blue/green peer fallback, so use it as the cross-process
    execution path — mirroring ``_fetch_pc_agent_statuses_from_api``.
    """
    configured = str(os.getenv("AADS_API_URL", "") or "").rstrip("/")
    candidates: list[str] = []
    for base in (
        configured,
        f"{_AADS_API_BASE.rstrip('/')}/api/v1",
        "http://127.0.0.1:8100/api/v1",
        "http://127.0.0.1:8102/api/v1",
    ):
        if not base:
            continue
        normalized = base if base.endswith("/api/v1") else f"{base}/api/v1"
        url = f"{normalized}/pc-agent/route-execute"
        if url not in candidates:
            candidates.append(url)

    try:
        request_timeout = float(payload.get("command_timeout_seconds") or 120.0) + 15.0
    except (TypeError, ValueError):
        request_timeout = 135.0

    async with httpx.AsyncClient(timeout=request_timeout) as client:
        for url in candidates:
            try:
                response = await client.post(url, json=payload)
            except httpx.HTTPError:
                continue
            try:
                data = response.json()
            except ValueError:
                continue
            if response.status_code >= 400:
                detail = data.get("detail") if isinstance(data, dict) else None
                if isinstance(detail, dict):
                    if str(detail.get("error_code") or "") in _PC_ROUTE_FALLBACK_ERROR_CODES:
                        continue
                    return detail
                continue
            if isinstance(data, dict):
                return data
    return None


_LONG_TOOLS = frozenset({
    "automation_draft",
    "spawn_subagent", "spawn_parallel_subagents", "run_agent_team", "run_debate",
    "deep_research", "delegate_to_agent", "delegate_to_research",
    "run_remote_command", "write_remote_file", "patch_remote_file",
    "pc_execute", "device_command", "execute_sandbox", "visual_qa_test", "fact_check_multiple",
    "generate_image", "edit_image", "generate_video", "video_download",
    "local_model_install_test", "generate_music", "generate_three_d_asset",
    "search_all_projects", "deep_crawl", "deploy_safe",
    "search_crawl_match",
    "credential_test_login",
})

# ── 파일별 동시 수정 방지 잠금 ─────────────────────────────────────────────
# 파일 경로(project:file_path)를 키로 하는 asyncio.Lock 딕셔너리.
# 같은 파일에 대한 동시 write/patch 요청이 오면 순차 처리하고,
# 다른 파일은 독립적으로 병렬 처리된다.
_file_locks: dict[str, asyncio.Lock] = {}
_file_locks_meta_lock = asyncio.Lock()  # _file_locks 딕셔너리 자체를 보호하는 메타 잠금

_FILE_LOCK_TIMEOUT = 30.0  # 파일 잠금 최대 대기 시간 (초) — 무한 대기 방지
_EXECUTION_CACHE_MAX_ITEMS = 100
_EXECUTION_CACHEABLE_TOOLS = frozenset({
    "read_remote_file",
    "list_remote_dir",
    "query_database",
    "query_db",
    "query_project_database",
    "recall_tool_result",
})


def _timeout_for_tool(tool_name: str) -> float:
    if tool_name in _BROWSER_TOOLS:
        return _BROWSER_TOOL_TIMEOUT
    if tool_name in _DATABASE_TOOLS:
        return _DATABASE_TOOL_TIMEOUT
    if tool_name in _LONG_TOOLS:
        return _LONG_TOOL_TIMEOUT
    return _TOOL_TIMEOUT


def _bounded_db_statement_timeout() -> float:
    requested = float(os.getenv("AADS_QUERY_DATABASE_STATEMENT_TIMEOUT_SECONDS", "22"))
    # Keep enough room for JSON serialization and MCP stdio response before the
    # common 30s client-side timeout cuts the tool call.
    return max(1.0, min(requested, max(1.0, _DATABASE_TOOL_TIMEOUT - 6.0)))


def _bounded_db_acquire_timeout() -> float:
    requested = float(os.getenv("AADS_QUERY_DATABASE_ACQUIRE_TIMEOUT_SECONDS", "4"))
    return max(1.0, min(requested, max(1.0, _DATABASE_TOOL_TIMEOUT - _bounded_db_statement_timeout() - 2.0)))


async def _fetch_internal_db_rows_with_connection(conn: Any, clean_query: str, statement_timeout: float) -> list[Any]:
    async with conn.transaction():
        await conn.execute("SET LOCAL default_transaction_read_only = on")
        await conn.execute("SELECT set_config('statement_timeout', $1, true)", str(int(statement_timeout * 1000)))
        return await conn.fetch(clean_query, timeout=statement_timeout)


async def _patrol_query_database(tool: str, inp: Dict[str, Any]) -> Any:
    """순찰의 SQL은 내부 풀에서 READ ONLY로 시작한 단일 트랜잭션 안에서만 실행한다."""
    from app.core.db_pool import get_pool

    try:
        sql = inp.get("sql") or inp.get("query")
        limit = min(max(int(inp.get("limit", 20)), 1), 100)
        timeout = _bounded_db_statement_timeout()
        async with get_pool().acquire(timeout=_bounded_db_acquire_timeout()) as conn:
            if conn.is_in_transaction():
                return patrol_guard.blocked(tool, "patrol_sql_not_readonly")
            async with conn.transaction(readonly=True):
                if await conn.fetchval("SELECT current_setting('transaction_read_only')") != "on":
                    return patrol_guard.blocked(tool, "patrol_sql_not_readonly")
                await conn.execute("SELECT set_config('statement_timeout', $1, true)", str(int(timeout * 1000)))
                # 확장 프로토콜로 한 문장만 준비하고 서버 커서에서 필요한 행만 가져온다.
                cursor = await conn.cursor(sql, timeout=timeout)
                rows = await cursor.fetch(limit, timeout=timeout)
                return [dict(row) for row in rows]
    except Exception as exc:
        logger.warning("patrol_sql_rejected error=%s", type(exc).__name__)
        return patrol_guard.blocked(tool, "patrol_sql_not_readonly")


async def _fetch_internal_db_rows_direct(clean_query: str, connect_timeout: float, statement_timeout: float) -> list[Any]:
    import asyncpg
    from app.core.db_pool import _db_url

    dsn = _db_url()
    if not dsn:
        raise RuntimeError("DATABASE_URL 환경변수가 설정되지 않았습니다")
    conn = await asyncpg.connect(
        dsn=dsn,
        timeout=connect_timeout,
        command_timeout=statement_timeout,
    )
    try:
        return await _fetch_internal_db_rows_with_connection(conn, clean_query, statement_timeout)
    finally:
        await conn.close()
_TOOL_CACHE_META_PREFIX = "[tool_cache_meta cache_hit=True source=execution_scope_cache"
_PROJECT_SCOPED_TOOLS = frozenset({
    "query_project_database",
    "read_remote_file",
    "list_remote_dir",
    "write_remote_file",
    "patch_remote_file",
    "run_remote_command",
    "git_remote_add",
    "git_remote_commit",
    "git_remote_push",
    "git_remote_status",
    "git_remote_create_branch",
    "pipeline_runner_submit",
})
_PROJECT_KEYS = ("GO100", "NTV2", "KIS", "SF", "NAS", "KAKAOBOT", "AADS")

# ── 부수효과 도구 멱등성 (2026-09-12) ──────────────────────────────────────
#
# 턴이 중단되어 재개되면 CLI 세션이 새로 열리면서 도구 호출 이력이 사라진다.
# 재개된 모델은 이미 만든 파일을 또 만들고 같은 메시지로 또 커밋한다. 실제로
# settings UI 커밋이 12분 간격으로 두 번 생겼고, 그 중 한 번은 파일 일부만
# 커밋되어 저장소가 빌드 불가 상태가 되었다.
# 같은 실행(execution) 안에서 동일한 부수효과가 반복되면 막는다.
_IDEMPOTENT_TOOLS = frozenset({
    "git_remote_commit",
    "git_remote_push",
    "git_remote_create_branch",
    "write_remote_file",
    "patch_remote_file",
})
_IDEMPOTENT_TTL_SEC = int(os.getenv("AADS_TOOL_IDEMPOTENCY_TTL_SEC", "3600"))
_IDEMPOTENT_SEEN: Dict[str, float] = {}


def _sideeffect_fingerprint(tool_name: str, tool_input: Dict[str, Any]) -> str:
    """실행 범위 + 도구 + 의미 있는 인자로 지문을 만든다."""
    scope = str(current_chat_session_id.get("") or "").strip() or "no-session"
    keep = {k: v for k, v in sorted((tool_input or {}).items())
            if k not in ("tenant_id", "session_id") and v not in (None, "")}
    raw = json.dumps([scope, tool_name, keep], ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _sideeffect_duplicate(tool_name: str, tool_input: Dict[str, Any]) -> Optional[str]:
    """같은 부수효과가 이미 수행됐으면 사유를 담은 JSON, 아니면 None."""
    if tool_name not in _IDEMPOTENT_TOOLS:
        return None
    now = _time.time()
    for k, ts in list(_IDEMPOTENT_SEEN.items()):
        if now - ts > _IDEMPOTENT_TTL_SEC:
            _IDEMPOTENT_SEEN.pop(k, None)
    fp = _sideeffect_fingerprint(tool_name, tool_input)
    prev = _IDEMPOTENT_SEEN.get(fp)
    if prev is not None and now - prev <= _IDEMPOTENT_TTL_SEC:
        logger.warning(
            "tool_idempotency_block tool=%s age=%.0fs — 같은 실행에서 이미 수행됨",
            tool_name, now - prev,
        )
        return json.dumps({
            "skipped": "duplicate_side_effect",
            "tool": tool_name,
            "reason": (
                "이 작업은 같은 대화 실행에서 이미 수행되었습니다. "
                "중단 후 재개되며 반복 호출된 것으로 보입니다. "
                "결과를 확인하고 필요한 경우에만 다른 인자로 다시 호출하세요."
            ),
            "seconds_ago": round(now - prev),
        }, ensure_ascii=False)
    _IDEMPOTENT_SEEN[fp] = now
    return None


# ── tool_use_id 실행 장부 (2026-10-07, chat.relay_tool_double_exec) ──────────
#
# relay/SDK/Codex 는 도구를 자기 쪽(MCP)에서 이미 실행하고 tool_use 이벤트를 관찰용으로
# 흘려보낸다. 바깥 루프가 그것을 "실행할 도구"로 오해해 다시 실행하면 쓰기 도구가 두 번
# 돈다. 위 지문 방식은 5개 도구만 막으므로, 호출 단위 식별자(tool_use_id)로 막는다.
_EXECUTED_TOOL_USE_IDS: "OrderedDict[str, float]" = OrderedDict()
_EXECUTED_TOOL_USE_MAX = 5000


def mark_tool_use_executed(tool_use_id: str) -> None:
    """이 tool_use_id 는 이미 실행(또는 실행 소유자가 확정)됐다고 기록한다."""
    tid = str(tool_use_id or "").strip()
    if not tid:
        return
    _EXECUTED_TOOL_USE_IDS[tid] = _time.time()
    _EXECUTED_TOOL_USE_IDS.move_to_end(tid)
    while len(_EXECUTED_TOOL_USE_IDS) > _EXECUTED_TOOL_USE_MAX:
        _EXECUTED_TOOL_USE_IDS.popitem(last=False)


def is_tool_use_executed(tool_use_id: str) -> bool:
    tid = str(tool_use_id or "").strip()
    return bool(tid) and tid in _EXECUTED_TOOL_USE_IDS


_DEPLOY_SAFE_ALLOWED_MODES = frozenset({"reload", "bluegreen", "restart-single"})
_DEPLOY_SAFE_RELOAD_CMD = ["bash", "/root/aads/aads-server/scripts/reload-api.sh"]
_DEPLOY_SAFE_CONTAINER_RELOAD_CMD = ["bash", "/app/scripts/reload-api.sh"]
_DEPLOY_SAFE_BLUEGREEN_CMD = ["bash", "/root/aads/aads-server/deploy.sh", "bluegreen"]
_DEPLOY_SAFE_RESTART_BASE_CMD = [
    "docker", "compose", "-f", "/root/aads/aads-server/docker-compose.prod.yml", "restart",
]
_DEPLOY_SAFE_HEALTH_ARGS = ["curl", "-fsS", f"{_AADS_API_BASE}/api/v1/ops/health-check"]
_DEPLOY_SAFE_HEALTH_COMMAND = " ".join(shlex.quote(part) for part in _DEPLOY_SAFE_HEALTH_ARGS)
_DEPLOY_SAFE_FORBIDDEN_PATTERNS = (
    "docker compose up -d",
    "docker-compose up -d",
    "supervisorctl restart aads-api",
    "supervisorctl stop aads-api",
    "supervisorctl start aads-api",
    "supervisorctl signal",
    "supervisorctl shutdown",
    "docker stop aads-server",
    "docker kill aads-server",
    "nginx -s stop",
    "nginx -s quit",
    "--force",
)


async def _get_file_lock(lock_key: str) -> asyncio.Lock:
    """파일 경로 키에 대한 asyncio.Lock을 반환한다. 없으면 생성."""
    # 메타 잠금으로 딕셔너리 동시 생성 경쟁 방지
    async with _file_locks_meta_lock:
        if lock_key not in _file_locks:
            _file_locks[lock_key] = asyncio.Lock()
        return _file_locks[lock_key]


def _json_object(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _project_from_settings(settings: Dict[str, Any]) -> str:
    for key in ("project_key", "active_project", "project", "db_profile"):
        value = str(settings.get(key) or "").upper().strip()
        if value in _PROJECT_KEYS:
            return value
    return ""


def _project_from_workspace_name(name: str) -> str:
    upper = (name or "").upper()
    aliases = {
        "GO100": ("GO100", "백억", "빡억"),
        "NTV2": ("NTV2", "NEWTALK V2", "뉴톡"),
        "KIS": ("KIS", "자동매매"),
        "SF": ("SF", "SHORTFLOW"),
        "NAS": ("NAS", "IMAGE", "이미지"),
        "KAKAOBOT": ("KAKAOBOT", "카카오", "KAKAO"),
        "AADS": ("AADS",),
    }
    for project, tokens in aliases.items():
        if any(token in upper or token in name for token in tokens):
            return project
    return ""


def _resolve_task_scope(inp: Dict[str, Any]) -> tuple[str, str]:
    """작업 상태 조회 기본 범위를 현재 채팅 세션으로 고정한다."""
    scope = str(inp.get("scope", "") or "").strip().lower()
    if scope in _GLOBAL_TASK_SCOPES:
        return "all", ""

    session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
    if session_id:
        return "current_session", session_id
    return "all", ""


async def _infer_project_from_session(session_id: str) -> str:
    if not session_id:
        return ""
    try:
        uuid.UUID(str(session_id))
    except Exception:
        return ""

    try:
        from app.core.db_pool import get_pool

        pool = get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    w.name,
                    COALESCE(w.settings, '{}'::jsonb) AS workspace_settings,
                    COALESCE(s.settings, '{}'::jsonb) AS session_settings
                FROM chat_sessions s
                JOIN chat_workspaces w ON w.id = s.workspace_id
                WHERE s.id = $1::uuid
                """,
                session_id,
            )
    except Exception as exc:
        logger.debug("project_autofill_lookup_failed: session=%s error=%s", session_id[:8], exc)
        return ""

    if not row:
        return ""

    session_project = _project_from_settings(_json_object(row["session_settings"]))
    if session_project:
        return session_project
    workspace_project = _project_from_settings(_json_object(row["workspace_settings"]))
    if workspace_project:
        return workspace_project
    return _project_from_workspace_name(str(row["name"] or ""))


class ToolExecutor:
    """단일 도구 실행 + 타임아웃 + 결과 제한."""

    def __init__(self) -> None:
        # execution_id별 읽기 도구 결과 캐시 (executor 생명주기 = execution 생명주기)
        self._execution_cache: dict[str, OrderedDict[str, str]] = {}
        self._session_execution_ids: dict[str, str] = {}
        self._registry: Optional[Any] = None

    async def _resolve_execution_id(self, tool_input: Dict[str, Any]) -> str:
        execution_id = str(tool_input.get("execution_id", "") or "").strip()
        if execution_id:
            return execution_id

        session_id = str(tool_input.get("session_id", "") or current_chat_session_id.get("")).strip()
        if not session_id:
            return ""

        cached_execution_id = self._session_execution_ids.get(session_id, "")
        if cached_execution_id:
            return cached_execution_id

        try:
            from app.core.db_pool import get_pool

            pool = get_pool()
            async with pool.acquire() as conn:
                current_execution_id = await conn.fetchval(
                    "SELECT current_execution_id::text FROM chat_sessions WHERE id = $1::uuid",
                    session_id,
                )
        except Exception as e:
            logger.debug(
                "tool_execution_cache_scope_resolve_failed: session=%s error=%s",
                session_id[:8],
                str(e)[:160],
            )
            return ""

        resolved_execution_id = str(current_execution_id) if current_execution_id else ""
        previous_execution_id = self._session_execution_ids.get(session_id, "")
        if previous_execution_id and resolved_execution_id and previous_execution_id != resolved_execution_id:
            self.clear_execution_cache(previous_execution_id)
        if resolved_execution_id:
            self._session_execution_ids[session_id] = resolved_execution_id
        return resolved_execution_id

    def _build_execution_cache_key(
        self,
        execution_id: str,
        tool_name: str,
        tool_input: Dict[str, Any],
    ) -> str:
        serialized_args = json.dumps(
            tool_input,
            ensure_ascii=False,
            sort_keys=True,
            default=_json_default,
        )
        payload = f"{execution_id}:{tool_name}:{serialized_args}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _get_cached_tool_result(self, execution_id: str, cache_key: str) -> Optional[str]:
        cache = self._execution_cache.get(execution_id)
        if not cache or cache_key not in cache:
            return None
        cache.move_to_end(cache_key)
        return cache[cache_key]

    def _store_cached_tool_result(self, execution_id: str, cache_key: str, result_str: str) -> None:
        cache = self._execution_cache.setdefault(execution_id, OrderedDict())
        if cache_key in cache:
            cache.move_to_end(cache_key)
        cache[cache_key] = result_str
        while len(cache) > _EXECUTION_CACHE_MAX_ITEMS:
            cache.popitem(last=False)

    def _should_cache_result(self, result_str: str) -> bool:
        if not result_str:
            return False
        if result_str.lstrip().startswith("[ERROR]"):
            return False
        try:
            parsed = json.loads(result_str)
        except Exception:
            return True
        return not (isinstance(parsed, dict) and parsed.get("error"))

    def _decorate_cached_result(self, execution_id: str, tool_name: str, result_str: str) -> str:
        return (
            f"{_TOOL_CACHE_META_PREFIX} tool={tool_name} execution_id={execution_id[:8]}]\n"
            f"{result_str}"
        )

    def clear_execution_cache(self, execution_id: str) -> None:
        self._execution_cache.pop(execution_id, None)

    async def execute(self, tool_name: str, tool_input: Dict[str, Any]) -> Any:
        """Run the registered tool and format its result for the calling context."""
        from app.services.approval_card_execution import current_direct_execution

        card = current_direct_execution.get()
        direct = card is not None and card.tool == tool_name
        try:
            tool_input = dict(tool_input or {})
            if tool_name in {"managed_cards_list", "managed_card_decide"}:
                error = self._managed_card_context_error(tool_input)
                if error:
                    return json.dumps(error, ensure_ascii=False)
                if "tenant_id" in tool_input:
                    return json.dumps({"error": "unexpected_input", "blocked": True})
            # 계획만 모드: 프로젝트 포괄 승인·자동 승인보다 먼저 판정한다.
            from app.services import plan_mode_guard, session_role_guard
            _role_block = await session_role_guard.check(tool_name, tool_input)
            if _role_block:
                return _role_block
            _plan_block = plan_mode_guard.check(tool_name, tool_input)
            if _plan_block:
                return _plan_block
            patrol = await patrol_guard.preflight(tool_name)
            if isinstance(patrol, str):
                return patrol
            if patrol and not tool_input.get("session_id"):
                tool_input["session_id"] = patrol.session_id
            # Tool calls are an execution boundary.  Observations supplied to
            # an LLM carry a structural taint marker and must never be promoted
            # into a tool argument, even if a model emits a plausible call.
            from app.services.channel_router import ChannelRouter, ChannelRoutingError
            try:
                ChannelRouter().assert_no_untrusted_page_data(
                    tool_input, capability=f"llm.tool.{tool_name}"
                )
            except ChannelRoutingError as exc:
                return json.dumps({
                    "error": exc.reason_code,
                    "blocked": True,
                    "reason_code": exc.reason_code,
                }, ensure_ascii=False)
            _dup = _sideeffect_duplicate(tool_name, tool_input)
            if _dup:
                return _dup

            # 세션·테넌트는 게이트보다 **먼저** 해석한다.
            #
            # 원래는 두 게이트를 지난 뒤에 해석했다. 그래서 게이트가 승인
            # 요청을 남기려 해도 session_id·tenant_id 가 비어 있었고,
            # request_approval 이 테넌트를 못 구해 None 을 돌려줬다.
            # agent_permission_requests 가 생성 이래 0 행이고 채팅의 인라인
            # 승인 패널이 한 번도 뜨지 않은 이유가 이것이다 — 막히기만 하고
            # 승인받을 길이 없었다.
            #
            # 비용은 늘지 않는다. 아래에서 어차피 무조건 부르던 것을
            # 위로 옮긴 것뿐이다.
            # 순서가 중요하다 — **세션 먼저, 그 다음 테넌트**.
            #
            # 2026-09-15 코드리뷰 지적. 첫 수정(9b1dd7c0)은 반대로 했다.
            # 빈 session_id 로 테넌트를 물으면 None 이 돌아오고, 그 뒤에
            # 세션을 채워도 테넌트를 다시 묻지 않는다. 고치려던 증상
            # (테넌트를 못 구해 승인 요청이 None)이 그대로 남았다.
            tenant_id = ""
            # 브레인스토밍은 입력 검증 뒤 요청에 바인딩된 세션으로 권한과 사용량을 확인한다.
            if tool_name not in {"braming_lookup", "braming_manage"}:
                if not str(tool_input.get("session_id") or "").strip():
                    # 빈 인자를 주면 contextvar → SDK 활성 세션 순으로 폴백한다.
                    # MCP 경로에서는 contextvar 가 비어 있어 이 폴백이 유일한 길이다.
                    _bound_session = _resolve_bound_chat_session_id("")
                    if _bound_session:
                        tool_input["session_id"] = _bound_session
                tenant_id = await resolve_bound_tenant_id(
                    tool_input.get("tenant_id", ""),
                    tool_input.get("session_id", ""),
                )
                if tenant_id and not str(tool_input.get("tenant_id") or "").strip():
                    tool_input["tenant_id"] = tenant_id

            # 실매매 조건 변경은 CEO 승인 전까지 막는다.
            #
            # 2026-09-14 CEO 지시. **프롬프트로 막지 않는다** — 역할 지침에
            # "승인 후" 라고 적어 뒀지만 그것만으로는 안 막힌다. 같은 날
            # 하루에 에이전트가 자기 규칙을 세 번 어겼고, 그중 하나는
            # 오류 사전에 등록해 둔 항목을 다섯 번 밟은 것이다.
            #
            # AGENTS.md: "두 번 이상 어긴 규칙은 코드 차단으로 옮긴다."
            # 실매매는 돈이 걸리므로 첫 번째부터 코드로 막는다.
            #
            # 읽기·조회·백테스트는 통과한다. 정상 작업을 막으면 담당들이
            # 게이트를 우회할 길을 찾는다 — 그게 규칙이 무시되는 방식이다.
            try:
                from app.services import live_trading_guard

                if patrol:
                    # 순찰 도구가 승인 카드나 외부 알림을 부수적으로 생성하지 않게 한다.
                    tier, _, _ = await live_trading_guard.classify_execution_tier(tool_name, tool_input)
                    if tier != live_trading_guard.TIER_PASS:
                        return patrol_guard.blocked(tool_name, "patrol_category_not_allowed")
                else:
                    _lt_blocked = await live_trading_guard.check(tool_name, tool_input)
                    if _lt_blocked:
                        return _lt_blocked
            except Exception as _lt_err:
                if patrol:
                    return patrol_guard.blocked(tool_name, "patrol_guard_error")
                # 게이트가 고장 나면 **막는 쪽**으로 실패한다. 돈이 걸린
                # 경로에서 "검사 못 했으니 통과" 는 안 된다.
                from app.services.live_trading_guard import classify as _lt_classify

                try:
                    _should_block, _why = _lt_classify(tool_name, tool_input)
                except Exception:
                    _should_block, _why = False, ""
                if _should_block:
                    logger.error(
                        "live_trading_gate_error_failclosed tool=%s error=%s",
                        tool_name, str(_lt_err)[:200],
                    )
                    return json.dumps({
                        "error": "live_trading_gate_unavailable",
                        "blocked": True,
                        "message": "승인 게이트를 확인할 수 없어 실매매 변경을 막았습니다. "
                                   "CEO 에게 알리고 게이트 상태를 먼저 확인하세요.",
                    }, ensure_ascii=False)
            # 방향 게이트 — 실매매 게이트가 못 잡는 것을 잡는다.
            #
            # 실매매 게이트는 **파일 쓰기와 명령 실행**만 본다. 그래서
            # 마일스톤·목표 기준·담당 배정을 바꾸는 것은 그냥 지나간다.
            # 방향은 자유롭게 바뀌고 파일을 고치려는 순간에야 멈추는데,
            # 그때는 이미 담당 여럿이 그 방향으로 몇 시간 일한 뒤다.
            #
            # 여기는 **통과 쪽으로 실패한다.** 게이트가 고장 났다고 모든
            # 진행을 세우면 DB 가 흔들릴 때마다 전체가 선다. 실매매 게이트와
            # 반대 방향인데, 그쪽은 돈이 걸려 있고 이쪽은 진행이 걸려 있다.
            try:
                from app.services.direction_guard import check as _dir_check

                _dir_blocked = await _dir_check(tool_name, tool_input)
                if _dir_blocked:
                    return _dir_blocked
            except Exception as _dir_err:
                logger.warning(
                    "direction_gate_error tool=%s error=%s",
                    tool_name, str(_dir_err)[:200],
                )

            # GO100 운영 폴더 직접 수정 차단 (CEO 지시 2026-11-11). 통과 쪽 실패.
            try:
                from app.services.go100_prod_tree_guard import check as _go100_check

                _go100_blocked = _go100_check(tool_name, tool_input)
                if _go100_blocked:
                    return _go100_blocked
            except Exception as _go100_err:
                logger.warning(
                    "go100_prod_tree_gate_error tool=%s error=%s",
                    tool_name, str(_go100_err)[:200],
                )

            # tenant_id 는 위(게이트 앞)에서 이미 해석했다.
            # ACCT 프로젝트의 tenant_id는 정수("7" 등) — AADS UUID tenant와 다르다.
            # check_tenant_usage_limit은 AADS tenants.id(UUID)를 받으므로
            # 정수형 tenant_id는 건너뛴다.
            _is_uuid_tenant = bool(tenant_id and "-" in str(tenant_id))
            if tenant_id and _is_uuid_tenant:
                from app.services.tenant_usage_limits import TenantUsageLimitExceeded, check_tenant_usage_limit

                try:
                    await check_tenant_usage_limit(
                        tenant_id,
                        operation=f"tool:{tool_name}",
                        projected_calls=1,
                    )
                except TenantUsageLimitExceeded as e:
                    return json.dumps(
                        {
                            "error": "tenant_usage_limit_exceeded",
                            "status": e.decision.status,
                            "limit": e.decision.limit_name,
                            "message": e.decision.message,
                        },
                        ensure_ascii=False,
                    )
            if not patrol and tool_name in {"pipeline_runner_submit", "pipeline_runner_submit_batch", "pipeline_c_start"}:
                current_session = str(current_chat_session_id.get("") or "").strip()
                supplied_session = str(tool_input.get("session_id", "") or "").strip()
                if current_session:
                    tool_input["session_id"] = current_session
                    if supplied_session and supplied_session != current_session:
                        logger.warning(
                            "runner_session_override: tool=%s supplied=%s current=%s",
                            tool_name,
                            supplied_session[:8],
                            current_session[:8],
                        )
            if not patrol and tool_name in _PROJECT_SCOPED_TOOLS and not str(tool_input.get("project") or "").strip():
                session_id = str(tool_input.get("session_id", "") or current_chat_session_id.get("")).strip()
                inferred_project = await _infer_project_from_session(session_id)
                if inferred_project:
                    tool_input["project"] = inferred_project
                    logger.info(
                        "tool_project_autofilled: tool=%s session=%s project=%s",
                        tool_name,
                        session_id[:8],
                        inferred_project,
                    )

            execution_id = ""
            cache_key = ""
            if not patrol and tool_name in _EXECUTION_CACHEABLE_TOOLS:
                execution_id = await self._resolve_execution_id(tool_input)
                if execution_id:
                    cache_key = self._build_execution_cache_key(execution_id, tool_name, tool_input)
                    cached_result = self._get_cached_tool_result(execution_id, cache_key)
                    if cached_result is not None:
                        logger.info(
                            "tool_execution_cache_hit: execution_id=%s tool=%s",
                            execution_id[:8],
                            tool_name,
                        )
                        decorated_result = self._decorate_cached_result(
                            execution_id,
                            tool_name,
                            cached_result,
                        )
                        return _redact_and_truncate(decorated_result)

            _timeout = _DIRECT_APPROVAL_TOOL_TIMEOUT if direct else _timeout_for_tool(tool_name)
            with patrol_guard.bind_resolved(patrol) if patrol else nullcontext():
                result = await asyncio.wait_for(
                    self._dispatch(tool_name, tool_input),
                    timeout=_timeout,
                )
            if direct:
                return result
            result_str = _redact_and_truncate(result)
            if cache_key and execution_id and self._should_cache_result(result_str):
                self._store_cached_tool_result(execution_id, cache_key, result_str)
                logger.info(
                    "tool_execution_cache_store: execution_id=%s tool=%s cache_entries=%d",
                    execution_id[:8],
                    tool_name,
                    len(self._execution_cache.get(execution_id, {})),
                )
            return result_str
        except asyncio.TimeoutError:
            if direct:
                raise
            timeout = _timeout_for_tool(tool_name)
            logger.warning("tool_executor timeout: tool=%s timeout_seconds=%.1f", tool_name, timeout)
            return json.dumps(
                {
                    "error": "timeout",
                    "error_code": "tool_executor_timeout",
                    "tool": tool_name,
                    "timeout_seconds": timeout,
                    "hint": "도구 실행 래퍼 제한입니다. DB 도구는 DB 내부 pool/query timeout과 별도로 기록됩니다.",
                },
                ensure_ascii=False,
            )
        except Exception as e:
            if direct:
                raise
            logger.error(f"tool_executor error: tool={tool_name} error={e}")
            return json.dumps({"error": str(e), "tool": tool_name})

    async def _dispatch(self, tool_name: str, tool_input: Dict[str, Any]) -> Any:
        """도구 이름 → 실제 함수 매핑."""
        from app.services import plan_mode_guard, session_role_guard
        _role_block = await session_role_guard.check(tool_name, tool_input)
        if _role_block:
            return _role_block
        _plan_block = plan_mode_guard.check(tool_name, tool_input)
        if _plan_block:
            return _plan_block
        patrol = await patrol_guard.preflight(tool_name)
        if isinstance(patrol, str):
            return patrol
        dispatch = {
            "health_check":           self._health_check,
            "todo_write":             self._todo_write,
            "propose_next_steps":     self._propose_next_steps,
            "goal_register":          self._goal_register,
            "handover_write":         self._handover_write,
            "handover_search":        self._handover_search,
            "handover_export":        self._handover_export,
            "canonical_document_register": self._canonical_document_register,
            "canonical_document_lookup":   self._canonical_document_lookup,
            "canonical_document_review":   self._canonical_document_review,
            "canonical_document_approve":  self._canonical_document_approve,
            "managed_cards_list":          self._managed_cards_list,
            "managed_card_decide":         self._managed_card_decide,
            "skill_find":                  self._skill_find,
            "skill_load":                  self._skill_load,
            "skill_execute":               self._skill_execute,
            "mockup_review_submit":        self._mockup_review_submit,
            "braming_lookup":               self._braming_lookup,
            "braming_manage":               self._braming_manage,
            "dashboard_query":        self._dashboard_query,
            "task_history":           self._task_history,
            "server_status":          self._server_status,
            "directive_create":       self._directive_create,
            "create_design_modification_request": self._create_design_modification_request,
            "read_github_file":       self._read_github_file,
            "query_database":         self._query_database,
            # Backward-compatible alias for legacy prompts/tool-call traces.
            "query_db":               self._query_database,
            "query_project_database": self._query_project_database,
            "list_project_databases": self._list_project_databases,
            "read_remote_file":       self._read_remote_file,
            "write_remote_file":      self._write_remote_file,
            "patch_remote_file":      self._patch_remote_file,
            "run_remote_command":     self._run_remote_command,
            "deploy_safe":            self._deploy_safe,
            "db_safe_write":          self._db_safe_write,
            "notify_channel":         self._notify_channel,
            "tool_layer_audit":       self._tool_layer_audit,
            "git_remote_add":         self._git_remote_add,
            "git_remote_commit":      self._git_remote_commit,
            "git_remote_push":        self._git_remote_push,
            "git_remote_status":      self._git_remote_status,
            "git_remote_create_branch": self._git_remote_create_branch,
            "list_remote_dir":        self._list_remote_dir,
            "cost_report":            self._cost_report,
            "web_search_brave":       self._web_search,
            "web_search":             self._web_search,
            "search_searxng":         self._search_searxng,
            "search_crawl_match":     self._search_crawl_match,
            "web_search_naver":       self._web_search_naver,
            "web_search_kakao":       self._web_search_kakao,
            "web_search_google":      self._web_search_google,
            # AADS-186A 신규 워크플로우 도구
            "inspect_service":        self._inspect_service,
            "get_all_service_status": self._get_all_service_status,
            "generate_directive":     self._generate_directive,
            # AADS-186E-1 크롤링 도구
            "jina_read":              self._jina_read,
            "crawl4ai_fetch":         self._crawl4ai_fetch,
            "deep_crawl":             self._deep_crawl,
            # 하위호환: fetch_url → jina_read 내부 리다이렉트 (AADS-186E-1 제약)
            "fetch_url":              self._jina_read,
            # AADS-186E-2/186E-3: 메모리 도구
            "save_note":              self._save_note,
            "recall_notes":           self._recall_notes,
            "delete_note":            self._delete_note,
            "learn_pattern":          self._learn_pattern,
            "observe":                self._observe,
            # AADS-186E-3: 딥리서치 + 코드탐색 도구
            "deep_research":          self._deep_research,
            "code_explorer":          self._code_explorer,
            "analyze_changes":        self._analyze_changes,
            "search_all_projects":    self._search_all_projects,
            # AADS-188B: 시맨틱 코드 검색
            "semantic_code_search":   self._semantic_code_search,
            "aag_findings":           self._aag_findings,
            "aag_brief":              self._aag_brief,
            # AADS-188C Phase 2: 메타 도구 (Orchestrator)
            "check_directive_status": self._check_directive_status,
            "delegate_to_agent":      self._delegate_to_agent,
            "delegate_to_research":   self._delegate_to_research,
            # AADS-159: 브라우저 도구 (Playwright 기반)
            "browser_connect":        self._browser_connect,
            "browser_navigate":       self._browser_navigate,
            "browser_snapshot":       self._browser_snapshot,
            "browser_screenshot":     self._browser_screenshot,
            "browser_click":          self._browser_click,
            "browser_fill":           self._browser_fill,
            "browser_press_key":      self._browser_press_key,
            "browser_select_option":  self._browser_select_option,
            "browser_check":          self._browser_check,
            "browser_upload_file":    self._browser_upload_file,
            "browser_download":       self._browser_download,
            "browser_tab_list":       self._browser_tab_list,
            "browser_clear_site_session": self._browser_clear_site_session,
            "browser_dismiss_site_popups": self._browser_dismiss_site_popups,
            "smart_browser":          self._smart_browser,
            "automation_draft":       self._automation_draft,
            # AADS-190 Phase2-A: 서브에이전트
            "spawn_subagent":         self._spawn_subagent,
            "spawn_parallel_subagents": self._spawn_parallel_subagents,
            "run_agent_team":         self._run_agent_team,
            # AI-to-AI: 다관점 토론
            "run_debate":             self._run_debate,
            "ask_session":            self._ask_session,
            "session_relay_list": self._session_relay_list,
            "session_relay_cancel": self._session_relay_cancel,
            "my_milestones":          self._my_milestones,
            "report_milestone_done":  self._report_milestone_done,
            "confirm_milestone":      self._confirm_milestone,
            "work_item_bind_job":     self._work_item_bind_job,
            "work_item_review":       self._work_item_review,
            "work_item_change_set_execute": self._work_item_change_set_execute,
            "work_item_change_set_decide": self._work_item_change_set_decide,
            "work_item_change_set_create": self._work_item_change_set_create,
            "work_item_create": self._work_item_create,
            "work_item_evidence_add": self._work_item_evidence_add,
            "work_item_submit_review": self._work_item_submit_review,
            # AADS-190: 내보내기 + 스케줄러
            "export_data":            self._export_data,
            "schedule_task":          self._schedule_task,
            "unschedule_task":        self._unschedule_task,
            "list_scheduled_tasks":   self._list_scheduled_tasks,
            # Pipeline Runner (호스트 독립 실행)
            "pipeline_runner_submit":  self._pipeline_runner_submit,
            "pipeline_runner_submit_batch": self._pipeline_runner_submit_batch,
            "pipeline_runner_status":  self._pipeline_runner_status,
            "pipeline_runner_approve": self._pipeline_runner_approve,
            "pipeline_review_adjudicate": self._pipeline_review_adjudicate,
            # Pipeline Runner: 레거시 → Runner 자동 리다이렉트
            "pipeline_c_start":       self._pipeline_runner_submit,  # 자동 전환
            "pipeline_c_status":      self._pipeline_c_status,
            "pipeline_c_approve":     self._pipeline_c_approve,
            # 자동 추가 (check_tool_consistency --fix)
            "add_agenda": self._add_agenda,
            "decide_agenda": self._decide_agenda,
            "get_agenda": self._get_agenda,
            "list_agendas": self._list_agendas,
            "search_agendas": self._search_agendas,
            "update_agenda": self._update_agenda,
            # 자동 추가 (check_tool_consistency --fix)
            "credential_delete": self._credential_delete,
            "credential_list": self._credential_list,
            "credential_register": self._credential_register,
            "credential_test_login": self._credential_test_login,
            "vault_request_credential_input": self._vault_request_credential_input,
            "get_e2e_login_url": self._get_e2e_login_url,
            "google_sheets_register": self._google_sheets_register,
            "google_sheets_read": self._google_sheets_read,
            "google_sheets_update": self._google_sheets_update,
            "google_sheets_append": self._google_sheets_append,
            "google_sheets_write_records": self._google_sheets_write_records,
            "google_sheets_clear": self._google_sheets_clear,
            "google_sheets_create": self._google_sheets_create,
            # 첨부파일 재읽기
            "read_uploaded_file":     self._read_uploaded_file,
            # 작업 모니터
            "check_task_status":      self._check_task_status,
            "read_task_logs":         self._read_task_logs,
            "terminate_task":         self._terminate_task,
            "capture_screenshot":     self._capture_screenshot,
            "e2e_verify":             self._e2e_verify,
            # Memory Upgrade: F5 + F12 + C4
            "query_timeline":         self._query_timeline,
            "recall_tool_result":     self._recall_tool_result,
            "tool_metrics":           self._tool_metrics,
            "llm_response_metrics":    self._llm_response_metrics,
            "query_decision_graph":   self._query_decision_graph,
            # AADS-195 Phase 3: PC Agent 도구
            "pc_execute":             self._pc_execute,
            "pc_list_agents":         self._pc_list_agents,
            # AADS-230: 통합 디바이스 도구
            "device_command":         self._device_command,
            "device_execute":         self._device_execute,
            "device_list":            self._device_list,
            # 유령 도구 해소 (Claude+Gemini 양쪽 경로 통일)
            "generate_image":          self._generate_image,
            "edit_image":              self._edit_image,
            "generate_video":          self._generate_video,
            "video_status":            self._video_status,
            "video_download":          self._video_download,
            "local_model_queue_status": self._local_model_queue_status,
            "local_model_install_test": self._local_model_install_test,
            "generate_music":          self._generate_music,
            "generate_three_d_asset":       self._generate_three_d_asset,
            "media_job_status":        self._media_job_status,
            "send_telegram":           self._send_telegram,
            "fact_check":              self._fact_check,
            "fact_check_multiple":     self._fact_check_multiple,
            "execute_sandbox":         self._execute_sandbox,
            "search_logs":             self._search_logs,
            "send_alert_message":      self._send_alert_message,
            "evaluate_alerts":         self._evaluate_alerts,
            "visual_qa_test":          self._visual_qa_test,
            "search_naver_multi":      self._search_naver_multi,
            "gemini_grounding_search": self._gemini_grounding_search,
            "search_chat_history":     self._search_chat_history,
        }
        fn = dispatch.get(tool_name)
        if fn is None:
            return {"error": f"unknown_tool: {tool_name}"}
        if patrol:
            tool_input = dict(tool_input)
            denial = await patrol_guard.authorize(patrol, tool_name, tool_input)
            if denial:
                return denial
            if tool_name in patrol_guard.SQL_TOOLS:
                return await _patrol_query_database(tool_name, tool_input)
            if tool_name == "work_item_bind_job":
                # 레거시 실행기로 재진입하면 같은 작업이 두 번 차감된다.
                from app.api.ceo_chat_tools import _bind_work_item_job

                return await _bind_work_item_job(tool_input, patrol.session_id)
        return await self._auto_record_wrap(tool_name, fn)(tool_input)

    def _auto_record_wrap(self, tool_name: str, fn: Any) -> Any:
        """browser_* 성공 경로 자동 기록. SMART_BROWSER_AUTO_RECORD=0 이면 fn 을 그대로 돌려준다."""
        from app.services.work_recipe import auto_record

        if tool_name not in auto_record.RECORDED_TOOLS:
            return fn
        if not auto_record.is_enabled():
            logger.info("auto_record_skipped tool=%s reason=flag_off", tool_name)
            return fn

        async def _recorded(inp: Dict[str, Any]) -> Any:
            result = await fn(inp)
            try:
                session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
                if not session_id:
                    logger.warning("auto_record_skipped tool=%s reason=no_session", tool_name)
                    return result
                tenant_id = await resolve_bound_tenant_id(inp.get("tenant_id", ""), session_id)
                await asyncio.wait_for(
                    auto_record.observe(
                        tool_name, inp, result, session_id=session_id, tenant_id=tenant_id
                    ),
                    timeout=5.0,
                )
            except Exception as exc:
                logger.warning(
                    "auto_record_skipped tool=%s reason=exception err=%s", tool_name, type(exc).__name__
                )
            return result

        return _recorded

    # ── system 도구 ─────────────────────────────────────────────────────────

    async def _propose_next_steps(self, inp: Dict[str, Any]) -> Any:
        """다음 단계 제안을 승인 카드로 올린다.

        2026-09-15 CEO 지시 — "대안 다음진행사항을 승인게이트에 올려
        내가 승인한 권한 범위면 자동으로 다음단계를 실행될수 있게".

        보고서 끝에 글자로만 적던 "→ 다음 단계" 를 회장님이 체크할 수 있는
        카드로 만든다. 이미 승인 범위 안인 것은 카드 없이 `auto` 로 돌려준다.
        """
        from app.services import next_step_proposals

        session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
        if not session_id:
            return {
                "error": "missing_session_id",
                "message": "propose_next_steps 는 채팅 세션에 묶여야 합니다",
            }

        steps = inp.get("steps")
        if not isinstance(steps, list) or not steps:
            return {"error": "invalid_steps", "message": "steps 는 1건 이상의 배열이어야 합니다"}

        return await next_step_proposals.propose(
            session_id=session_id,
            steps=steps,
            context=str(inp.get("context") or "")[:400],
        )

    async def _todo_write(self, inp: Dict[str, Any]) -> Any:
        """Manage the current chat session TODO list from tool-use."""
        from app.services.chat_todo_service import (
            SystemManagedTodoStatus,
            TODO_ACTIVE_STATUSES,
            TODO_STATUS_COMPLETED,
            TODO_STATUS_FAILED,
            TODO_STATUS_IN_PROGRESS,
            TODO_STATUS_PENDING,
            TODO_STATUS_SKIPPED,
            TODO_TERMINAL_STATUSES,
            TODO_VALID_STATUSES,
            create_todo_items,
            list_todo_items,
            update_session_todo_item,
        )

        session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
        if not session_id:
            return {"error": "missing_session_id", "message": "todo_write requires a bound chat session"}

        action = str(inp.get("action") or "").strip().lower()
        status_map = {
            "start": TODO_STATUS_IN_PROGRESS,
            "complete": TODO_STATUS_COMPLETED,
            "fail": TODO_STATUS_FAILED,
            "skip": TODO_STATUS_SKIPPED,
        }
        if action not in {"list", "create", "start", "complete", "fail", "skip", "update"}:
            return {"error": "invalid_action", "allowed": ["list", "create", "start", "complete", "fail", "skip", "update"]}

        reason = str(inp.get("reason") or "")[:500]
        requested_status = str(inp.get("status") or "").strip()
        missing_evidence = (
            (action == "complete" or (action in {"update", "create"} and requested_status == TODO_STATUS_COMPLETED))
            and len(re.sub(r"\s+", "", reason)) < 10
        )
        evidence_error = {
            "error": "evidence_required",
            "message": "완료 근거(커밋 SHA·runner id·DB 조회·명령 결과)를 reason 에 적어 다시 호출하라",
        }

        async def _promote_next_if_needed() -> Optional[Dict[str, Any]]:
            active = await list_todo_items(
                session_id=session_id,
                statuses=TODO_ACTIVE_STATUSES,
                include_completed=False,
            )
            if any(item.get("status") == TODO_STATUS_IN_PROGRESS for item in active):
                return None
            pending = next((item for item in active if item.get("status") == TODO_STATUS_PENDING), None)
            if not pending:
                return None
            try:
                return await update_session_todo_item(
                    session_id=session_id,
                    todo_id=str(pending["id"]),
                    status=TODO_STATUS_IN_PROGRESS,
                    metadata={"promoted_by": "todo_write"},
                    source="assistant_tool",
                )
            except SystemManagedTodoStatus:
                return None

        async def _resolve_target() -> Optional[Dict[str, Any]]:
            todo_id = str(inp.get("todo_id") or "").strip()
            items = await list_todo_items(session_id=session_id, include_completed=True)
            if todo_id:
                return next((item for item in items if str(item.get("id")) == todo_id), None)

            title = str(inp.get("title") or "").strip()
            normalized_title = re.sub(r"\s+", " ", title).strip().lower()
            if normalized_title:
                exact = [
                    item for item in items
                    if re.sub(r"\s+", " ", str(item.get("title") or "")).strip().lower() == normalized_title
                ]
                if exact:
                    return exact[0]
                partial = [
                    item for item in items
                    if normalized_title in re.sub(r"\s+", " ", str(item.get("title") or "")).strip().lower()
                    or re.sub(r"\s+", " ", str(item.get("title") or "")).strip().lower() in normalized_title
                ]
                if partial:
                    return partial[0]

            if _coerce_bool(inp.get("current"), False) or not (todo_id or title):
                in_progress = next((item for item in items if item.get("status") == TODO_STATUS_IN_PROGRESS), None)
                if in_progress:
                    return in_progress
                return next((item for item in items if item.get("status") == TODO_STATUS_PENDING), None)
            return None

        if action == "list":
            items = await list_todo_items(session_id=session_id, include_completed=True)
            return {"session_id": session_id, "count": len(items), "items": items[:50]}

        if action == "create":
            if missing_evidence:
                return evidence_error
            titles = inp.get("titles")
            if not isinstance(titles, list):
                titles = []
            prepared_titles = [str(title).strip() for title in titles if str(title).strip()]
            single_title = str(inp.get("title") or "").strip()
            if single_title:
                prepared_titles.insert(0, single_title)
            if not prepared_titles:
                return {"error": "missing_title", "message": "create requires title or titles"}
            async def _create(conn=None):
                return await create_todo_items(
                    session_id=session_id,
                    titles=prepared_titles,
                    source="assistant_tool",
                    metadata={
                        "created_from": "todo_write",
                        "reason": reason,
                    },
                    conn=conn,
                )

            if requested_status in TODO_VALID_STATUSES:
                from app.core.db_pool import get_pool

                # Creating by title can reuse an existing TODO. Roll back the batch if that TODO rejects the status.
                try:
                    async with get_pool().acquire() as conn, conn.transaction():
                        rows = await _create(conn)
                        updated_rows = []
                        for row in rows:
                            updated = await update_session_todo_item(
                                session_id=session_id,
                                todo_id=str(row["id"]),
                                status=requested_status,
                                metadata={"status_set_by": "todo_write", "reason": reason},
                                source="assistant_tool",
                                conn=conn,
                            )
                            updated_rows.append(updated or row)
                        rows = updated_rows
                except SystemManagedTodoStatus as exc:
                    return {"error": "system_managed_status", "message": str(exc)}
            else:
                rows = await _create()
            return {"session_id": session_id, "action": action, "count": len(rows), "items": rows}

        try:
            target = await _resolve_target()
        except RuntimeError:
            # Keep input validation available when TODO lookup is unavailable.
            if missing_evidence:
                return evidence_error
            raise
        if missing_evidence and (not target or target.get("source") != "approved_card"):
            return evidence_error
        if not target:
            return {
                "error": "todo_not_found",
                "message": "No matching TODO was found for todo_id/title/current.",
                "session_id": session_id,
            }

        next_status = status_map.get(action)
        if action == "update":
            next_status = requested_status or None
            if next_status and next_status not in TODO_VALID_STATUSES:
                return {"error": "invalid_status", "allowed": sorted(TODO_VALID_STATUSES)}

        next_title = str(inp.get("title") or "").strip() or None
        if action != "update":
            next_title = None

        try:
            updated = await update_session_todo_item(
                session_id=session_id,
                todo_id=str(target["id"]),
                status=next_status,
                title=next_title,
                metadata={
                    "updated_from": "todo_write",
                    "reason": reason,
                    "action": action,
                },
                source="assistant_tool",
            )
        except SystemManagedTodoStatus as exc:
            return {"error": "system_managed_status", "message": str(exc)}
        promoted = None
        if updated and updated.get("status") in TODO_TERMINAL_STATUSES:
            promoted = await _promote_next_if_needed()
        return {
            "session_id": session_id,
            "action": action,
            "item": updated,
            "promoted_next": promoted,
        }

    async def _goal_register(self, inp: Dict[str, Any]) -> Any:
        from app.core.db_pool import get_pool
        from app.services.goal_registration import register_goal, validation_errors
        from fastapi import HTTPException

        errors = validation_errors(inp)
        if errors:
            return {"error": "invalid_goal_hierarchy", "errors": errors}
        session_id = _resolve_bound_chat_session_id()
        tenant_id = await resolve_bound_tenant_id(explicit_session_id=session_id)
        if not tenant_id or not session_id:
            return _missing_tenant_id_result("goal_register")
        try:
            async with get_pool().acquire() as conn:
                return await register_goal(
                    conn, inp, tenant_id=tenant_id, session_id=session_id,
                    owner_session_id=str(inp.get("owner_session_id") or "").strip() or None,
                    confirm_foreign_owner_session=_coerce_bool(
                        inp.get("confirm_foreign_owner_session"), False
                    ),
                )
        except HTTPException as exc:
            return {"error": exc.detail}

    async def _handover_write(self, inp: Dict[str, Any]) -> Any:
        """Create or update a tenant/project-scoped canonical handover entry."""
        from app.services.handover_store import (
            HandoverConflictError,
            upsert_handover_entry,
        )

        session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
        tenant_id = await resolve_bound_tenant_id(inp.get("tenant_id", ""), session_id)
        if not tenant_id:
            return _missing_tenant_id_result("handover_write")
        metadata = inp.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        try:
            entry, changed = await upsert_handover_entry(
                tenant_id=tenant_id,
                project_key=str(inp.get("project") or ""),
                title=str(inp.get("title") or ""),
                body=str(inp.get("body") or ""),
                entry_key=str(inp.get("entry_key") or "") or None,
                entry_type=str(inp.get("entry_type") or "note"),
                summary=str(inp.get("summary") or "") or None,
                status=str(inp.get("status") or "active"),
                priority=str(inp.get("priority") or "P2"),
                source_kind="chat_tool",
                source_session_id=session_id or None,
                source_task_id=str(inp.get("source_task_id") or "") or None,
                source_path=str(inp.get("source_path") or "") or None,
                metadata=metadata,
                changed_by=f"chat:{session_id[:8]}" if session_id else "handover_tool",
                change_summary=str(inp.get("change_summary") or "") or None,
                expected_revision=int(inp["expected_revision"]) if inp.get("expected_revision") is not None else None,
            )
        except HandoverConflictError as exc:
            return {"error": "revision_conflict", "message": str(exc)}
        except (ValueError, TypeError) as exc:
            return {"error": "invalid_input", "message": str(exc)}
        return {"entry": entry, "changed": changed}

    async def _handover_search(self, inp: Dict[str, Any]) -> Any:
        """Search the canonical handover ledger inside the current tenant."""
        from app.services.handover_store import list_handover_entries

        session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
        tenant_id = await resolve_bound_tenant_id(inp.get("tenant_id", ""), session_id)
        if not tenant_id:
            return _missing_tenant_id_result("handover_search")
        try:
            items, total = await list_handover_entries(
                tenant_id=tenant_id,
                project_key=str(inp.get("project") or "") or None,
                status=str(inp.get("status") or "") or None,
                entry_type=str(inp.get("entry_type") or "") or None,
                query=str(inp.get("query") or "") or None,
                limit=min(max(int(inp.get("limit") or 20), 1), 100),
            )
        except (ValueError, TypeError) as exc:
            return {"error": "invalid_input", "message": str(exc)}
        return {"items": items, "total": total}

    async def _handover_export(self, inp: Dict[str, Any]) -> Any:
        """Render current canonical entries as backward-compatible Markdown."""
        from app.services.handover_store import list_handover_entries, render_handover_markdown

        session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
        tenant_id = await resolve_bound_tenant_id(inp.get("tenant_id", ""), session_id)
        if not tenant_id:
            return _missing_tenant_id_result("handover_export")
        project = str(inp.get("project") or "")
        include_archived = _coerce_bool(inp.get("include_archived"), False)
        try:
            items, total = await list_handover_entries(
                tenant_id=tenant_id,
                project_key=project,
                status=None if include_archived else "active",
                limit=500,
            )
            markdown = render_handover_markdown(items, project_key=project)
        except (ValueError, TypeError) as exc:
            return {"error": "invalid_input", "message": str(exc)}
        return {"project": project.upper(), "total": total, "markdown": markdown}

    async def _canonical_document_register(self, inp: Dict[str, Any]) -> Any:
        """Register a draft canonical document revision (never approves)."""
        from app.services.canonical_document_tools import register_document

        session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
        tenant_id = await resolve_bound_tenant_id(inp.get("tenant_id", ""), session_id)
        if not tenant_id:
            return _missing_tenant_id_result("canonical_document_register")
        return await register_document(tenant_id=tenant_id, session_id=session_id, inp=inp)

    async def _canonical_document_lookup(self, inp: Dict[str, Any]) -> Any:
        """Read-only canonical document registration lookup."""
        from app.services.canonical_document_tools import lookup_documents

        session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
        tenant_id = await resolve_bound_tenant_id(inp.get("tenant_id", ""), session_id)
        if not tenant_id:
            return _missing_tenant_id_result("canonical_document_lookup")
        return await lookup_documents(tenant_id=tenant_id, inp=inp, session_id=session_id)

    async def _canonical_document_review(self, inp: Dict[str, Any]) -> Any:
        """Move the latest canonical revision draft -> review (PM / CEO-integrated sessions only)."""
        from app.services.canonical_document_tools import review_document

        session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
        tenant_id = await resolve_bound_tenant_id(inp.get("tenant_id", ""), session_id)
        if not tenant_id:
            return _missing_tenant_id_result("canonical_document_review")
        result = await review_document(tenant_id=tenant_id, session_id=session_id, inp=inp)
        if result.get("reviewed") and not result.get("error"):
            from app.services.canonical_document_tools import lookup_documents

            document = await lookup_documents(
                tenant_id=tenant_id,
                inp={"project": result["project"], "document_key": result["document_key"]},
            )
            if document.get("approval_card"):
                result["approval_card"] = document["approval_card"]
        return result

    @staticmethod
    def _managed_card_context_error(inp: dict[str, Any]) -> dict[str, Any] | None:
        session = str(current_chat_session_id.get("") or "").strip()
        tenant = str(current_tenant_id.get("") or "").strip()
        try:
            session = str(uuid.UUID(session))
            uuid.UUID(tenant)
        except (ValueError, AttributeError):
            return {"error": "managed_card_context_required", "blocked": True}
        if "session_id" in inp:
            try:
                supplied = str(uuid.UUID(str(inp["session_id"])))
            except (ValueError, TypeError, AttributeError):
                supplied = ""
            if supplied != session:
                return {"error": "managed_card_session_mismatch", "blocked": True}
        return None

    async def _managed_cards_list(self, inp: dict[str, Any]) -> Any:
        error = self._managed_card_context_error(inp)
        if error:
            return error
        if set(inp) - {"session_id", "tenant_id"}:
            return {"error": "unexpected_input", "blocked": True}
        from fastapi import HTTPException

        from app.core.db_pool import get_pool
        from app.services.approval_card_manager import list_managed_cards

        try:
            async with get_pool().acquire() as conn:
                return await list_managed_cards(conn, current_tenant_id.get(), current_chat_session_id.get())
        except HTTPException as exc:
            return {"error": exc.detail, "status_code": exc.status_code, "blocked": True}

    async def _managed_card_decide(self, inp: dict[str, Any]) -> Any:
        error = self._managed_card_context_error(inp)
        if error:
            return error
        if set(inp) - {"card_id", "decision", "reason", "session_id", "tenant_id"}:
            return {"error": "unexpected_input", "blocked": True}
        if not all(key in inp for key in ("card_id", "decision", "reason")):
            return {"error": "missing_input", "blocked": True}
        from app.core.db_pool import get_pool
        from app.services.approval_card_manager import decide_managed_card

        async with get_pool().acquire() as conn:
            return await decide_managed_card(
                conn, current_tenant_id.get(), current_chat_session_id.get(),
                inp["card_id"], inp["decision"], inp["reason"],
            )

    async def _canonical_document_approve(self, inp: Dict[str, Any]) -> Any:
        """Delegated approval: only sessions holding a human-granted delegation, cross-review passed."""
        from app.services.canonical_document_tools import approve_document_delegated

        session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
        tenant_id = await resolve_bound_tenant_id(inp.get("tenant_id", ""), session_id)
        if not tenant_id:
            return _missing_tenant_id_result("canonical_document_approve")
        return await approve_document_delegated(tenant_id=tenant_id, session_id=session_id, inp=inp)

    async def _skill_find(self, inp: Dict[str, Any]) -> Any:
        """Read-only search over registered skills."""
        from app.services.skill_chat_tools import skill_find

        session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
        tenant_id = await resolve_bound_tenant_id(inp.get("tenant_id", ""), session_id)
        return await skill_find(inp=inp, tenant_id=tenant_id or None)

    async def _skill_load(self, inp: Dict[str, Any]) -> Any:
        """Read-only load of a file skill's SKILL.md body."""
        from app.services.skill_chat_tools import skill_load

        session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
        return await skill_load(inp=inp, session_id=session_id)

    async def _skill_execute(self, inp: Dict[str, Any]) -> Any:
        """Execute an active skill; non-read tiers require the guard approval."""
        from app.services.skill_chat_tools import skill_execute

        session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
        tenant_id = await resolve_bound_tenant_id(inp.get("tenant_id", ""), session_id)
        if not tenant_id:
            return _missing_tenant_id_result("skill_execute")
        return await skill_execute(tenant_id=tenant_id, session_id=session_id, inp=inp)

    async def _mockup_review_submit(self, inp: Dict[str, Any]) -> Any:
        """Create/revise/submit/status for mockup reviews (no approve/revoke)."""
        from app.services.mockup_review_tools import run_action

        session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
        tenant_id = await resolve_bound_tenant_id(inp.get("tenant_id", ""), session_id)
        if not tenant_id:
            return _missing_tenant_id_result("mockup_review_submit")
        return await run_action(tenant_id=tenant_id, session_id=session_id, inp=inp)

    async def _braming_lookup(self, inp: Dict[str, Any]) -> Any:
        from app.services.braming_chat_tools import lookup

        return await lookup(inp)

    async def _braming_manage(self, inp: Dict[str, Any]) -> Any:
        from app.services.braming_chat_tools import manage

        return await manage(inp)

    async def _health_check(self, inp: Dict[str, Any]) -> Any:
        try:
            from app.services.chat_tools import health_check
            return await health_check("", "")
        except ImportError:
            async with httpx.AsyncClient(timeout=8.0) as c:
                r = await c.get(f"{_AADS_API_BASE}/api/v1/ops/full-health")
                return r.json() if r.status_code == 200 else {"error": f"status {r.status_code}"}

    async def _dashboard_query(self, inp: Dict[str, Any]) -> Any:
        try:
            from app.services.chat_tools import dashboard_query
            return await dashboard_query("", "")
        except ImportError:
            async with httpx.AsyncClient(timeout=8.0) as c:
                r = await c.get(f"{_AADS_API_BASE}/api/v1/ops/pipeline-status")
                return r.json() if r.status_code == 200 else {"error": f"status {r.status_code}"}

    async def _task_history(self, inp: Dict[str, Any]) -> Any:
        limit = min(inp.get("limit", 10), 50)
        project = inp.get("project", "")
        try:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as conn:
                if project:
                    rows = await conn.fetch(
                        "SELECT task_id, title, status, completed_at FROM directive_lifecycle "
                        "WHERE task_id ILIKE $1 ORDER BY completed_at DESC LIMIT $2",
                        f"{project}%", limit,
                    )
                else:
                    rows = await conn.fetch(
                        "SELECT task_id, title, status, completed_at FROM directive_lifecycle "
                        "ORDER BY completed_at DESC LIMIT $1",
                        limit,
                    )
                return [dict(r) for r in rows]
        except Exception as e:
            return {"error": str(e)}

    async def _server_status(self, inp: Dict[str, Any]) -> Any:
        try:
            from app.services.chat_tools import health_check
            return await health_check("", "")
        except Exception as e:
            return {"error": str(e)}

    # ── action 도구 ─────────────────────────────────────────────────────────

    async def _directive_create(self, inp: Dict[str, Any]) -> str:
        task_id = inp.get("task_id", "AADS-XXX")
        title = inp.get("title", "")
        priority = inp.get("priority", "P2-MEDIUM")
        size = inp.get("size", "M")
        model = inp.get("model", "sonnet")
        description = inp.get("description", "")
        depends_on = inp.get("depends_on", "none")
        return (
            f">>>DIRECTIVE_START\n"
            f"TASK_ID: {task_id}\n"
            f"TITLE: {title}\n"
            f"PRIORITY: {priority}\n"
            f"SIZE: {size}\n"
            f"MODEL: {model}\n"
            f"DEPENDS_ON: {depends_on}\n"
            f"ASSIGNEE: Claude (contabo116, /root/aads)\n"
            f"\nDESCRIPTION: {description}\n"
            f">>>DIRECTIVE_END"
        )

    async def _create_design_modification_request(self, inp: Dict[str, Any]) -> Any:
        """Create a Design Studio request card from chat/tool use."""
        project_key = str(inp.get("project_key") or "AADS").strip().upper()
        user_prompt = str(inp.get("user_prompt") or "").strip()
        if not user_prompt:
            return {"error": "user_prompt 필수"}
        if project_key not in {"AADS", "KIS", "GO100", "SF", "NTV2"}:
            return {"error": "project_key는 AADS/KIS/GO100/SF/NTV2 중 하나여야 합니다."}

        request_type = str(inp.get("request_type") or "other").strip().lower() or "other"
        allowed_request_types = {
            "spacing", "spacing_density", "visual_hierarchy", "color", "color_brand",
            "typography", "component", "component_consistency", "responsive",
            "interaction", "content_clarity", "workflow_layout", "flow", "other",
        }
        if request_type not in allowed_request_types:
            request_type = "other"

        def _list_from(value: Any) -> list[str]:
            if isinstance(value, dict):
                value = value.get("notes", list(value.values()))
            if isinstance(value, list):
                return [str(item).strip() for item in value if str(item).strip()]
            if isinstance(value, str):
                try:
                    parsed = json.loads(value)
                except json.JSONDecodeError:
                    return [line.strip() for line in value.splitlines() if line.strip()]
                return _list_from(parsed)
            return []

        from app.api.design_modifications import missing_design_scope_fields

        allowed_scope = inp.get("allowed_scope")
        if not isinstance(allowed_scope, dict):
            allowed_scope = {"notes": _list_from(allowed_scope)}
        forbidden_scope = inp.get("forbidden_scope")
        if not isinstance(forbidden_scope, dict):
            forbidden_scope = {"notes": _list_from(forbidden_scope)}
        acceptance_criteria = _list_from(inp.get("acceptance_criteria"))
        missing_fields = missing_design_scope_fields(
            allowed_scope, forbidden_scope, acceptance_criteria,
        )
        request_status = "draft" if missing_fields else "ready"

        screen_id = str(inp.get("screen_id") or "").strip()
        screen_route = str(inp.get("screen_route") or "").strip()
        build_context = _coerce_bool(inp.get("build_context"), default=True)
        session_id = str(inp.get("session_id") or current_chat_session_id.get("") or "").strip()

        try:
            from app.core.db_pool import get_pool

            pool = get_pool()
            async with pool.acquire() as conn:
                if not screen_id and screen_route:
                    screen_id = str(await conn.fetchval(
                        """
                        SELECT id::text
                        FROM design_screens
                        WHERE project_key = $1
                          AND (route = $2 OR name ILIKE $3)
                        ORDER BY updated_at DESC
                        LIMIT 1
                        """,
                        project_key,
                        screen_route,
                        f"%{screen_route}%",
                    ) or "")

                normalized_card = {
                    "source": "chat_ai_tool",
                    "chat_session_id": session_id or None,
                    "screen_route": screen_route or None,
                    "request_type": request_type,
                    "summary": user_prompt[:240],
                }
                row = await conn.fetchrow(
                    """
                    WITH inserted AS (
                        INSERT INTO design_modification_requests (
                            project_key, screen_id, user_prompt, normalized_card,
                            request_type, allowed_scope, forbidden_scope,
                            acceptance_criteria, status
                        )
                        VALUES (
                            $1, NULLIF($2, '')::uuid, $3, $4::jsonb,
                            $5, $6::jsonb, $7::jsonb,
                            $8::jsonb, $9
                        )
                        RETURNING id, project_key, screen_id, user_prompt,
                                  request_type, status, created_at
                    )
                    SELECT i.id::text AS id, i.project_key, i.screen_id::text AS screen_id,
                           i.user_prompt, i.request_type, i.status, i.created_at,
                           s.route AS screen_route, s.name AS screen_name
                    FROM inserted i
                    LEFT JOIN design_screens s ON s.id = i.screen_id
                    """,
                    project_key,
                    screen_id,
                    user_prompt,
                    json.dumps(normalized_card, ensure_ascii=False),
                    request_type,
                    json.dumps(allowed_scope, ensure_ascii=False),
                    json.dumps(forbidden_scope, ensure_ascii=False),
                    json.dumps(acceptance_criteria, ensure_ascii=False),
                    request_status,
                )
        except Exception as exc:
            return {"error": str(exc)}

        request_id = str(row["id"])
        context_pack = None
        if build_context:
            try:
                from app.services.design_context_builder import build_context_pack
                context_pack = await build_context_pack(uuid.UUID(request_id), await resolve_bound_tenant_id())
            except Exception as exc:
                context_pack = {"error": str(exc)}

        result = {
            "status": "created",
            "request": dict(row),
            "context_pack": context_pack,
            "urls": {
                "context": f"/design/modifications/{request_id}/context",
                "workbench": f"/design/modifications/{request_id}/workbench",
            },
        }
        if missing_fields:
            result["missing_fields"] = missing_fields
            result["draft_reason"] = "수정 범위와 완료 기준이 부족하여 초안으로 저장했습니다: " + ", ".join(missing_fields)
        return result

    async def _read_github_file(self, inp: Dict[str, Any]) -> Any:
        repo = (inp.get("repo") or "").strip()
        path = (inp.get("path") or "").strip()
        branch = (inp.get("branch") or "main").strip()

        if not repo or not path:
            return {"error": "repo와 path 필수 (예: repo='moongoby-GO100/aads-docs', path='HANDOVER.md')"}

        # repo가 owner/name 형식이 아니면 기본 owner 추가
        if "/" not in repo:
            repo = f"moongoby-GO100/{repo}"

        url = f"https://raw.githubusercontent.com/{repo}/{branch}/{path}"
        headers: Dict[str, str] = {}
        from app.core.llm_key_provider import get_api_key

        # 레지스트리(llm_api_keys) 우선, DB 장애 시 env 폴백.
        pat = await get_api_key("GITHUB_TOKEN", fallback_env="GITHUB_TOKEN") or os.getenv("GITHUB_PAT", "")
        if pat:
            headers["Authorization"] = f"token {pat}"

        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.get(url, headers=headers)
            if r.status_code == 404:
                return {"error": f"파일 없음: {url}", "repo": repo, "path": path}
            r.raise_for_status()
            content = r.text
            if len(content) > 25000:
                content = content[:25000] + "\n...(내용 잘림)"
            return {"repo": repo, "path": path, "branch": branch, "content": content}

    async def _query_database(self, inp: Dict[str, Any]) -> Any:
        query = inp.get("sql", "") or inp.get("query", "")
        limit = min(inp.get("limit", 20), 100)
        # SQL 안전성 검증
        clean_query = query.strip().rstrip(";").strip()
        if not clean_query.upper().startswith("SELECT"):
            return {"error": "SELECT 쿼리만 허용됩니다"}
        # 세미콜론으로 다중 쿼리 차단
        if ";" in clean_query:
            return {"error": "다중 쿼리(;) 사용 불가"}
        # 위험 키워드 차단. 컬럼명(created_at 등)의 부분 문자열 오탐을 피하기 위해 단어 경계로 검사한다.
        _DANGEROUS_SQL = {"DROP", "DELETE", "UPDATE", "INSERT", "ALTER", "TRUNCATE", "CREATE", "GRANT", "REVOKE", "EXEC"}
        upper_q = clean_query.upper()
        for kw in _DANGEROUS_SQL:
            if re.search(rf"\b{kw}\b", upper_q):
                return {"error": f"금지된 키워드: {kw}"}
        if "LIMIT" not in upper_q:
            clean_query = clean_query + f" LIMIT {limit}"
        try:
            from app.core.db_pool import get_pool
            acquire_timeout = _bounded_db_acquire_timeout()
            statement_timeout = _bounded_db_statement_timeout()
            connect_timeout = float(os.getenv("AADS_QUERY_DATABASE_DIRECT_CONNECT_TIMEOUT_SECONDS", "4"))
            try:
                pool = get_pool()
                async with pool.acquire(timeout=acquire_timeout) as conn:
                    rows = await _fetch_internal_db_rows_with_connection(conn, clean_query, statement_timeout)
                    return [dict(r) for r in rows]
            except (RuntimeError, asyncio.TimeoutError, ConnectionError) as pool_error:
                logger.warning(
                    "query_database pool path failed; trying direct read-only connection: %s",
                    pool_error.__class__.__name__,
                )
                rows = await _fetch_internal_db_rows_direct(clean_query, connect_timeout, statement_timeout)
                return [dict(r) for r in rows]
        except asyncio.TimeoutError:
            return {
                "error": "DB 연결 풀 대기 또는 쿼리 실행 시간이 초과되었습니다.",
                "error_code": "query_database_timeout",
                "timeout_policy": {
                    "tool_executor_timeout_seconds": _DATABASE_TOOL_TIMEOUT,
                    "pool_acquire_timeout_seconds": _bounded_db_acquire_timeout(),
                    "query_statement_timeout_seconds": _bounded_db_statement_timeout(),
                    "direct_connect_timeout_seconds": float(os.getenv("AADS_QUERY_DATABASE_DIRECT_CONNECT_TIMEOUT_SECONDS", "4")),
                },
                "hint": "MCP 30초 제한 전에 응답하도록 기본 DB timeout을 줄였습니다. 더 큰 조회는 기간/조건을 줄이십시오.",
            }
        except Exception as e:
            return {"error": str(e)}

    async def _query_project_database(self, inp: Dict[str, Any]) -> Any:
        """프로젝트별 원격 DB SELECT 쿼리 (KIS/GO100/SF/NTV2). Yellow 등급."""
        try:
            from app.api.ceo_chat_tools_db import query_project_database
            # 명시적 ACCT 별칭을 우선한다. 없을 때만 숫자 tenant_id를 fallback으로 쓴다.
            raw_acct_tenant = inp.get("acct_tenant_id")
            raw_tenant = inp.get("tenant_id")
            if raw_acct_tenant is not None and str(raw_acct_tenant).strip():
                acct_tenant = str(raw_acct_tenant).strip()
            else:
                acct_tenant = (
                    str(raw_tenant).strip()
                    if raw_tenant is not None and str(raw_tenant).strip().isdigit()
                    else None
                )
            return await query_project_database(
                project=inp.get("project", ""),
                query=inp.get("query", ""),
                limit=inp.get("limit", 100),
                db_name=inp.get("db_name"),
                acct_tenant_id=acct_tenant,
            )
        except Exception as e:
            return {"error": str(e)}

    async def _list_project_databases(self, inp: Dict[str, Any]) -> Any:
        """설정된 프로젝트 DB 목록 및 연결 상태."""
        try:
            from app.api.ceo_chat_tools_db import list_project_databases
            return await list_project_databases()
        except Exception as e:
            return {"error": str(e)}

    async def _read_remote_file(self, inp: Dict[str, Any]) -> Any:
        """원격 서버 파일 읽기 (SSH, 프로젝트별 서버 매핑)."""
        project = (inp.get("project") or "").upper()
        path = inp.get("path") or inp.get("file_path") or ""
        if not project or project not in ("AADS", "KIS", "GO100", "SF", "NTV2"):
            return {"error": "project 필수: AADS, KIS, GO100, SF, NTV2 중 하나"}
        if not path:
            return {"error": "path 또는 file_path 필수"}
        offset = int(inp.get("offset", 1) or 1)
        limit = int(inp.get("limit", 2000) or 2000)
        try:
            from app.api.ceo_chat_tools import tool_read_remote_file
            return await tool_read_remote_file(project, path, offset=offset, limit=limit)
        except Exception as e:
            return {"error": str(e)}

    async def _post_file_modify_hook(
        self,
        project: str,
        file_path: str,
        change_summary: str,
        repo: str = "aads-server",
        source_tool: str = "direct_edit",
    ) -> None:
        """파일 수정 후 후처리: ledger 기록 + hot-reload + CHANGELOG + AI 리뷰.

        commit/push/deploy는 여기서 하지 않는다.
        배포 전 preflight 또는 명시적 finalize 시점에만 반영한다.
        """
        import datetime
        import os
        now_kst = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9)))
        now_str_full = now_kst.strftime("%Y-%m-%d %H:%M:%S KST")
        session_id = await self._resolve_change_session_id(project)

        # 1-a) aads-server .py → Hot-Reload
        if project == "AADS" and repo == "aads-server" and file_path.endswith(".py"):
            try:
                from app.core.hot_reload_trigger import trigger_hot_reload_for_file
                await trigger_hot_reload_for_file(project, file_path)
            except Exception as _hre:
                logger.warning(f"hot_reload_trigger_skip: {_hre}")

        # 1-b) 세션별 변경 ledger 기록
        if session_id:
            try:
                from app.services.workspace_change_tracker import record_change
                await record_change(
                    session_id=session_id,
                    project=project,
                    repo=repo,
                    file_path=file_path,
                    change_summary=change_summary,
                    source_tool=source_tool,
                )
            except Exception as _lre:
                logger.warning(f"post_hook_ledger_skip: project={project} repo={repo} err={_lre}")
        else:
            logger.warning(f"post_hook_ledger_no_session: project={project} repo={repo} file={file_path}")

        # 2) CHANGELOG 기록 (레포별로 분리된 파일)
        if project == "AADS":
            try:
                _cl_name = "CHANGELOG-direct-edit.md" if repo == "aads-server" else "CHANGELOG-dashboard-direct.md"
                cl_full = f"/app/docs/{_cl_name}"
                os.makedirs(os.path.dirname(cl_full), exist_ok=True)
                entry = f"\n## [{now_str_full}] [{repo}] {file_path}\n- Chat-Direct 수정: {change_summary}\n"
                try:
                    with open(cl_full, "r", encoding="utf-8") as _f:
                        existing = _f.read()
                    new_cl = existing + entry
                except Exception:
                    new_cl = f"# AADS Chat-Direct Edit Changelog ({repo})\n{entry}"
                with open(cl_full, "w", encoding="utf-8") as _f:
                    _f.write(new_cl)
            except Exception as _cle:
                logger.warning(f"post_hook_changelog_skip: repo={repo} {_cle}")

        # 3) AI 코드 리뷰 — aads-server만 (dashboard는 finalize/deploy에서 검증)
        if project == "AADS" and repo == "aads-server":
            try:
                await self._run_ai_code_review_after_commit(
                    project=project,
                    file_path=file_path,
                    change_summary=change_summary,
                    now_str_full=now_str_full,
                )
            except Exception as _re:
                logger.warning(f"post_hook_ai_review_skip: {_re}")

        # ── GO100 프로젝트 (contabo14, /root/kis-autotrade-v4 원격 레포) ──
        # GO100은 ledger만 기록하고, commit/push/restart는 finalize/preflight에서만 수행
        if project == "GO100":
            try:
                # 3-1) CHANGELOG (AADS 컨테이너 로컬에 프로젝트별 분리 저장)
                try:
                    cl_full = "/app/docs/CHANGELOG-go100-direct.md"
                    os.makedirs(os.path.dirname(cl_full), exist_ok=True)
                    entry = f"\n## [{now_str_full}] [GO100] {file_path}\n- Chat-Direct 수정: {change_summary}\n- finalize: pending\n"
                    try:
                        with open(cl_full, "r", encoding="utf-8") as _f:
                            existing = _f.read()
                        new_cl = existing + entry
                    except Exception:
                        new_cl = f"# GO100 Chat-Direct Edit Changelog\n{entry}"
                    with open(cl_full, "w", encoding="utf-8") as _f:
                        _f.write(new_cl)
                except Exception as _cle:
                    logger.warning(f"post_hook_changelog_skip: project=GO100 {_cle}")

                # 3-2) AI 코드 리뷰 (working tree diff 기준)
                try:
                    await self._run_ai_code_review_go100(
                        file_path=file_path,
                        change_summary=change_summary,
                        now_str_full=now_str_full,
                    )
                except Exception as _re:
                    logger.warning(f"post_hook_ai_review_skip: project=GO100 {_re}")
            except Exception as _ge:
                logger.warning(f"post_hook_go100_skip: project=GO100 {_ge}")

    async def _run_ai_code_review_after_commit(
        self,
        project: str,
        file_path: str,
        change_summary: str,
        now_str_full: str,
    ) -> None:
        """working tree diff 기준 AI 코드 리뷰 실행 및 결과를 채팅 세션에 저장.

        APPROVE → 로그만 기록.
        REQUEST_CHANGES / FLAG → 채팅 세션에 경고 메시지 저장.
        리뷰 실패 시 조용히 종료 (기존 파이프라인 영향 없음).
        """
        import uuid as _uuid

        diff_text = await self._capture_review_diff(
            project=project,
            repo="aads-server",
            file_path=file_path,
        )
        if diff_text.startswith("[ERROR]"):
            logger.warning(
                "ai_review_git_diff_infra_failure: project=%s file=%s detail=%s",
                project, file_path, diff_text[:300],
            )
            logger.warning(f"ai_review_git_diff_skip: {diff_text[:300]}")
            return

        if not diff_text or not diff_text.strip():
            logger.info(f"ai_review_skip: no diff for {file_path}")
            return

        # code_reviewer 서비스로 리뷰
        from app.services.code_reviewer import review_code_diff as do_review
        job_id = f"chat-direct-{_uuid.uuid4().hex[:8]}"
        verdict_obj = await do_review(
            project=project,
            job_id=job_id,
            diff=diff_text,
            instruction=change_summary,
            files_changed=[file_path],
        )

        verdict = verdict_obj.verdict
        score = verdict_obj.score
        issues = verdict_obj.issues
        summary = verdict_obj.feedback.get("summary", "")

        logger.info(
            f"post_hook_ai_review: job_id={job_id} file={file_path} "
            f"verdict={verdict} score={score:.3f}"
        )

        # APPROVE면 종료
        if verdict == "APPROVE":
            return

        # REQUEST_CHANGES / FLAG → 채팅 세션에 경고 저장
        session_id = current_chat_session_id.get("")
        if not session_id:
            try:
                from app.services.pipeline_runner_service import _find_recent_session
                session_id = await _find_recent_session(project)
            except Exception:
                pass

        if not session_id:
            logger.warning(
                f"ai_review_warn_no_session: verdict={verdict} file={file_path}"
            )
            return

        icon = "🚨" if verdict == "FLAG" else "⚠️"
        issues_text = "\n".join(f"- {i}" for i in issues[:5]) if issues else "- (상세 없음)"
        warning_msg = (
            f"{icon} **[AI 코드 리뷰 경고] {verdict}** — `{file_path}`\n"
            f"점수: {score:.2f} / 1.00  |  시각: {now_str_full}\n\n"
            f"**요약:** {summary}\n\n"
            f"**발견된 이슈:**\n{issues_text}\n\n"
            f"> 아직 finalize(commit/push) 전 상태입니다. 필요 시 수정 후 배포 전에 finalize가 수행됩니다."
        )

        try:
            from app.core.db_pool import get_pool
            _pool = get_pool()
            async with _pool.acquire() as _conn:
                async with _conn.transaction():
                    await _conn.execute(
                        """
                        INSERT INTO chat_messages
                            (session_id, role, content, intent, cost,
                             tokens_in, tokens_out, attachments, sources, tools_called)
                        VALUES ($1::uuid, 'assistant', $2, 'ai_review_warning', 0,
                                0, 0, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb)
                        """,
                        session_id,
                        warning_msg,
                    )
                    await _conn.execute(
                        "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = NOW() WHERE id = $1::uuid",
                        session_id,
                    )
            logger.info(
                f"ai_review_warning_saved: session={session_id[:8]} verdict={verdict} file={file_path}"
            )
        except Exception as _dbe:
            logger.warning(f"ai_review_warning_db_skip: {_dbe}")

    async def _run_ai_code_review_go100(
        self,
        file_path: str,
        change_summary: str,
        now_str_full: str,
    ) -> None:
        """GO100 원격 레포 working tree diff 기준 AI 코드 리뷰.

        run_remote_command(project='GO100')은 이미 해당 워크디렉터리에서 실행되므로
        파일 경로는 상대경로 그대로 사용한다.
        """
        import uuid as _uuid
        diff_text = await self._capture_review_diff(
            project="GO100",
            repo="kis-autotrade-v4",
            file_path=file_path,
        )
        if diff_text.startswith("[ERROR]"):
            logger.warning(
                "ai_review_git_diff_infra_failure: project=%s file=%s detail=%s",
                "GO100", file_path, diff_text[:300],
            )
            logger.warning(f"ai_review_git_diff_skip: project=GO100 {diff_text[:300]}")
            return

        if not diff_text or not diff_text.strip():
            logger.info(f"ai_review_skip: no diff for GO100:{file_path}")
            return

        from app.services.code_reviewer import review_code_diff as do_review
        job_id = f"chat-direct-go100-{_uuid.uuid4().hex[:8]}"
        try:
            verdict_obj = await do_review(
                project="GO100",
                job_id=job_id,
                diff=diff_text,
                instruction=change_summary,
                files_changed=[file_path],
            )
        except Exception as _re:
            logger.warning(f"ai_review_run_skip: project=GO100 {_re}")
            return

        verdict = verdict_obj.verdict
        score = verdict_obj.score
        issues = verdict_obj.issues
        summary = verdict_obj.feedback.get("summary", "")
        logger.info(
            f"post_hook_ai_review: project=GO100 job_id={job_id} file={file_path} "
            f"verdict={verdict} score={score:.3f}"
        )
        if verdict == "APPROVE":
            return

        # REQUEST_CHANGES / FLAG → 현재 채팅 세션에 경고 저장 (AADS와 동일 포맷)
        session_id = current_chat_session_id.get("")
        if not session_id:
            try:
                from app.services.pipeline_runner_service import _find_recent_session
                session_id = await _find_recent_session("GO100")
            except Exception:
                pass
        if not session_id:
            logger.warning(
                f"ai_review_warn_no_session: project=GO100 verdict={verdict} file={file_path}"
            )
            return

        icon = "🚨" if verdict == "FLAG" else "⚠️"
        issues_text = "\n".join(f"- {i}" for i in issues[:5]) if issues else "- (상세 없음)"
        warning_msg = (
            f"{icon} **[AI 코드 리뷰 경고] {verdict}** — `{file_path}` (GO100)\n"
            f"점수: {score:.2f} / 1.00  |  시각: {now_str_full}\n\n"
            f"**요약:** {summary or '(요약 없음)'}\n\n"
            f"**발견된 이슈:**\n{issues_text}\n\n"
            f"> 아직 finalize(commit/push/restart) 전 상태입니다. 필요 시 수정 후 배포 전에 finalize가 수행됩니다."
        )
        try:
            from app.services.db import get_db_pool
            pool = await get_db_pool()
            async with pool.acquire() as _conn:
                async with _conn.transaction():
                    await _conn.execute(
                        """
                        INSERT INTO chat_messages (session_id, role, content, tokens, created_at)
                        VALUES ($1::uuid, 'assistant', $2, 0, NOW())
                        """,
                        session_id,
                        warning_msg,
                    )
                    await _conn.execute(
                        "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = NOW() WHERE id = $1::uuid",
                        session_id,
                    )
            logger.info(
                f"ai_review_warning_saved: project=GO100 session={session_id[:8]} verdict={verdict} file={file_path}"
            )
        except Exception as _dbe:
            logger.warning(f"ai_review_warning_db_skip: project=GO100 {_dbe}")

    async def _run_local_git(self, repo_dir: str, args: list[str], timeout: float = 10.0) -> str:
        """컨테이너/로컬 실행 환경에서 git 결과를 직접 수집한다."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                repo_dir,
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except FileNotFoundError:
            return "[ERROR] git 실행 파일 없음"
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            return f"[ERROR] local git timeout: repo={repo_dir}"
        except Exception as exc:
            return f"[ERROR] local git 실행 실패: {exc}"

        out = stdout.decode("utf-8", errors="replace")
        err = stderr.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            return f"[ERROR] local git exit={proc.returncode}: {err[:1000]}"
        return out

    @staticmethod
    def _remote_git_failed(result: str) -> bool:
        text = (result or "").strip()
        if not text:
            return False
        lowered = text.lower()
        return (
            text.startswith("[ERROR]")
            or "명령어 파싱 실패" in text
            or "timed out" in lowered
            or "timeout" in lowered
            or "fatal:" in lowered
            or "[stderr]" in lowered
        )

    @staticmethod
    def _strip_remote_command_wrapper(result: str) -> str:
        """run_remote_command의 실행 헤더/에코를 제거하고 실제 stdout만 남긴다."""
        lines: list[str] = []
        for line in (result or "").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("[") or stripped.startswith("$ "):
                continue
            lines.append(line)
        return "\n".join(lines).strip()

    @staticmethod
    def _aads_repo_root(repo: str) -> str:
        if repo == "aads-dashboard":
            return "/root/aads/aads-dashboard"
        return "/root/aads/aads-server"

    @staticmethod
    def _repo_relative_path(file_path: str, repo_root: str) -> str:
        rel_path = (file_path or "").strip()
        prefixes = (
            f"{repo_root.rstrip('/')}/",
            "/root/aads/aads-server/",
            "/root/aads/aads-dashboard/",
            "/app/app/",
            "/app/",
        )
        for prefix in prefixes:
            if rel_path.startswith(prefix):
                rel_path = rel_path[len(prefix):]
                break
        return rel_path

    async def _capture_review_diff(self, project: str, repo: str, file_path: str) -> str:
        """AI 리뷰용 working-tree diff 수집.

        1차는 기존 SSH 기반 run_remote_command를 사용하고, AADS 로컬 레포는 SSH/host.docker
        환경 문제가 나면 현재 실행 환경의 git으로 한 번 더 시도한다.
        """
        rel_path = self._repo_relative_path(file_path, self._aads_repo_root(repo))
        if not rel_path:
            return "[ERROR] diff 대상 파일 경로 없음"

        quoted_path = shlex.quote(rel_path)
        if project == "AADS":
            repo_root = self._aads_repo_root(repo)
            command = f"cd {shlex.quote(repo_root)} && git diff -- {quoted_path}"
        else:
            command = f"git diff -- {quoted_path}"

        # 인프라 실패(fatal/stderr/timeout/예외)만 1회 재시도한다 — 총 2회, 고정 대기.
        # 정상적으로 빈 diff(변경 없음)는 실패가 아니므로 재시도하지 않는다.
        remote_result = ""
        for attempt in range(_REVIEW_DIFF_MAX_ATTEMPTS):
            if attempt:
                await asyncio.sleep(_REVIEW_DIFF_RETRY_DELAY_SEC)
            try:
                from app.api.ceo_chat_tools import tool_run_remote_command
                diff_result = await tool_run_remote_command(project, command)
                remote_result = diff_result if isinstance(diff_result, str) else str(diff_result)
            except Exception as exc:
                remote_result = f"[ERROR] remote git diff 실행 실패: {exc}"

            if not remote_result:
                break  # 출력 자체가 없음 — 기존대로 재시도 없이 아래 분기로
            if not self._remote_git_failed(remote_result):
                return self._strip_remote_command_wrapper(remote_result)
            logger.warning(
                "ai_review_git_diff_attempt_failed: project=%s attempt=%d/%d detail=%s",
                project, attempt + 1, _REVIEW_DIFF_MAX_ATTEMPTS, remote_result[:200],
            )

        if project != "AADS":
            detail = remote_result or "remote git diff 결과 없음"
            return f"[ERROR] AI review git diff capture failed: {detail[:1000]}"

        repo_root = self._aads_repo_root(repo)
        local_candidates = [repo_root]
        if repo == "aads-server":
            local_candidates.append("/app")

        local_errors: list[str] = []
        for candidate in local_candidates:
            if not os.path.isdir(candidate):
                continue
            local_result = await self._run_local_git(candidate, ["diff", "--", rel_path])
            if local_result and not local_result.startswith("[ERROR]"):
                if remote_result:
                    logger.warning(
                        "ai_review_git_diff_remote_failed_local_ok: remote=%s",
                        remote_result[:200],
                    )
                return local_result
            if local_result:
                local_errors.append(local_result[:300])

        detail = remote_result or "; ".join(local_errors) or "git diff 결과 없음"
        return f"[ERROR] AI review git diff capture failed: {detail[:1000]}"

    async def _write_remote_file(self, inp: Dict[str, Any]) -> Any:
        """원격 서버 파일 쓰기 (SSH, 자동 백업). Yellow 등급.

        동일 파일에 대한 동시 요청은 파일별 asyncio.Lock으로 순차 처리.
        30초 내 잠금 획득 실패 시 timeout 에러 반환.
        """
        project = (inp.get("project") or "").upper()
        file_path = inp.get("file_path") or inp.get("path") or ""
        content = inp.get("content") or ""
        backup = inp.get("backup", True)
        if not project or project not in ("AADS", "KIS", "GO100", "SF", "NTV2"):
            return {"error": "project 필수: AADS, KIS, GO100, SF, NTV2 중 하나"}
        if not file_path:
            return {"error": "file_path 필수"}
        if not content:
            return {"error": "content 필수"}

        # 파일 경로 기반 잠금 키 (프로젝트+경로 조합으로 충돌 방지)
        lock_key = f"{project}:{file_path}"
        lock = await _get_file_lock(lock_key)
        try:
            # 30초 타임아웃으로 잠금 획득 시도 — 무한 대기 방지
            await asyncio.wait_for(lock.acquire(), timeout=_FILE_LOCK_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning(f"write_remote_file_lock_timeout: {lock_key}")
            return {"error": f"파일 잠금 획득 실패(30초 초과): {file_path} — 다른 세션이 수정 중일 수 있습니다"}
        try:
            from app.api.ceo_chat_tools import tool_write_remote_file
            result = await tool_write_remote_file(
                project, file_path, content, backup,
                prod_write_ticket=str(inp.get("prod_write_ticket") or ""),
            )
            # 자동 후처리: ledger 기록 + hot-reload + CHANGELOG (잠금 범위 내 포함)
            try:
                repo = self._default_repo_for_project(project, file_path)
                await self._post_file_modify_hook(
                    project,
                    file_path,
                    f"write: {file_path}",
                    repo=repo,
                    source_tool="write_remote_file",
                )
            except Exception as _phe:
                logger.warning(f"post_file_modify_hook_skip: {_phe}")
            return result
        except Exception as e:
            return {"error": str(e)}
        finally:
            # 에러 발생 여부와 무관하게 반드시 잠금 해제
            lock.release()

    async def _patch_remote_file(self, inp: Dict[str, Any]) -> Any:
        """원격 서버 파일 부분 수정 (old→new 교체). Yellow 등급.

        동일 파일에 대한 동시 요청은 파일별 asyncio.Lock으로 순차 처리.
        30초 내 잠금 획득 실패 시 timeout 에러 반환.
        """
        project = (inp.get("project") or "").upper()
        file_path = inp.get("file_path") or inp.get("path") or ""
        old_string = inp.get("old_string") or ""
        new_string = inp.get("new_string") or ""
        if not project or project not in ("AADS", "KIS", "GO100", "SF", "NTV2"):
            return {"error": "project 필수: AADS, KIS, GO100, SF, NTV2 중 하나"}
        if not file_path:
            return {"error": "file_path 필수"}
        if not old_string:
            return {"error": "old_string 필수"}

        # 파일 경로 기반 잠금 키 (write_remote_file과 동일 키 공유 — 교차 충돌도 방지)
        lock_key = f"{project}:{file_path}"
        lock = await _get_file_lock(lock_key)
        try:
            # 30초 타임아웃으로 잠금 획득 시도 — 무한 대기 방지
            await asyncio.wait_for(lock.acquire(), timeout=_FILE_LOCK_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning(f"patch_remote_file_lock_timeout: {lock_key}")
            return {"error": f"파일 잠금 획득 실패(30초 초과): {file_path} — 다른 세션이 수정 중일 수 있습니다"}
        try:
            from app.api.ceo_chat_tools import tool_patch_remote_file
            result = await tool_patch_remote_file(
                project, file_path, old_string, new_string,
                prod_write_ticket=str(inp.get("prod_write_ticket") or ""),
            )
            # 자동 후처리: ledger 기록 + hot-reload + CHANGELOG (잠금 범위 내 포함)
            try:
                summary = f"patch: {str(old_string)[:40]}→{str(new_string)[:40]}"
                repo = self._default_repo_for_project(project, file_path)
                await self._post_file_modify_hook(
                    project,
                    file_path,
                    summary,
                    repo=repo,
                    source_tool="patch_remote_file",
                )
            except Exception as _phe:
                logger.warning(f"post_file_modify_hook_skip: {_phe}")
            return result
        except Exception as e:
            return {"error": str(e)}
        finally:
            # 에러 발생 여부와 무관하게 반드시 잠금 해제
            lock.release()

    async def _git_status_snapshot(self, repo_dir: str) -> set[str]:
        """지정 레포의 변경·신규 파일 경로 집합을 반환.

        `git diff --name-only HEAD` (tracked 변경) + `git ls-files --others --exclude-standard`
        (신규 untracked) 두 명령을 조합 — 파일명만 줄당 1개로 출력되므로
        XY 상태코드 파싱(`git status --porcelain`) 과정에서 생기던 첫 글자 누락
        버그를 원천 차단한다.

        실패 시 빈 집합 반환 (Hook을 무력화시키지 않도록 best-effort).
        """
        def _collect(texts: tuple[str, str]) -> set[str]:
            files: set[str] = set()
            for text in texts:
                for line in text.splitlines():
                    _ls = line.strip()
                    if not _ls:
                        continue
                    # tool wrapper 헤더/에코/에러 라인 스킵
                    if _ls.startswith("[") or _ls.startswith("$ ") or _ls.startswith("[STDERR]"):
                        continue
                    if _ls.startswith("fatal:") or _ls.startswith("error:"):
                        continue
                    # 따옴표로 감싼 경로 처리 (공백/유니코드 파일명)
                    if _ls.startswith('"') and _ls.endswith('"'):
                        _ls = _ls[1:-1]
                    files.add(_ls)
            return files

        try:
            from app.api.ceo_chat_tools import tool_run_remote_command
            quoted_repo = shlex.quote(repo_dir)
            r1 = await tool_run_remote_command(
                "AADS", f"cd {quoted_repo} && git diff --name-only HEAD"
            )
            r2 = await tool_run_remote_command(
                "AADS", f"cd {quoted_repo} && git ls-files --others --exclude-standard"
            )
            if self._remote_git_failed(str(r1)) or self._remote_git_failed(str(r2)):
                raise RuntimeError(f"remote git status failed: {str(r1)[:120]} {str(r2)[:120]}")
            return _collect((str(r1), str(r2)))
        except Exception as _e:
            logger.warning(f"git_status_snapshot_skip: repo={repo_dir} err={_e}")
            if os.path.isdir(repo_dir):
                r1 = await self._run_local_git(repo_dir, ["diff", "--name-only", "HEAD"])
                r2 = await self._run_local_git(repo_dir, ["ls-files", "--others", "--exclude-standard"])
                if not r1.startswith("[ERROR]") and not r2.startswith("[ERROR]"):
                    logger.warning(f"git_status_snapshot_local_fallback_ok: repo={repo_dir}")
                    return _collect((r1, r2))
            return set()

    async def _git_status_snapshot_aads(self) -> set[str]:
        """[하위호환] aads-server 레포 스냅샷."""
        return await self._git_status_snapshot("/root/aads/aads-server")

    async def _git_status_snapshot_dashboard(self) -> set[str]:
        """aads-dashboard(Next.js) 레포 스냅샷."""
        return await self._git_status_snapshot("/root/aads/aads-dashboard")

    async def _git_status_snapshot_go100(self) -> set[str]:
        """GO100 원격 레포(/root/kis-autotrade-v4 on 211) 스냅샷.

        AADS 로컬과 달리 SSH 경유(`project=GO100`)로 실행되며,
        run_remote_command가 자동으로 WORKDIR로 cd하므로 cd를 생략한다.
        실패 시 빈 집합 반환.
        """
        try:
            from app.api.ceo_chat_tools import tool_run_remote_command
            r1 = await tool_run_remote_command(
                "GO100", "git diff --name-only HEAD"
            )
            r2 = await tool_run_remote_command(
                "GO100", "git ls-files --others --exclude-standard"
            )
            files: set[str] = set()
            for text in (str(r1), str(r2)):
                for line in text.splitlines():
                    _ls = line.strip()
                    if not _ls:
                        continue
                    if _ls.startswith("[") or _ls.startswith("$ ") or _ls.startswith("[STDERR]"):
                        continue
                    if _ls.startswith("fatal:") or _ls.startswith("error:"):
                        continue
                    if _ls.startswith('"') and _ls.endswith('"'):
                        _ls = _ls[1:-1]
                    files.add(_ls)
            return files
        except Exception as _e:
            logger.warning(f"git_status_snapshot_skip: project=GO100 err={_e}")
            return set()

    def _infer_aads_repo(self, file_path: str, repo_hint: str = "") -> str:
        """파일 경로에서 AADS 레포 추정."""
        if repo_hint in {"aads-server", "aads-dashboard"}:
            return repo_hint
        path = (file_path or "").strip()
        if path.startswith("src/") or path.startswith("public/"):
            return "aads-dashboard"
        dashboard_markers = (
            "/root/aads/aads-dashboard/",
            "/aads-dashboard/",
            "next.config.",
            "tailwind.config.",
            "postcss.config.",
            "package.json",
            "package-lock.json",
            "pnpm-lock.yaml",
            "tsconfig.json",
        )
        if any(marker in path for marker in dashboard_markers):
            return "aads-dashboard"
        return "aads-server"

    def _default_repo_for_project(self, project: str, file_path: str = "", repo_hint: str = "") -> str:
        if project == "AADS":
            return self._infer_aads_repo(file_path, repo_hint=repo_hint)
        if project in {"GO100", "KIS"}:
            return "kis-autotrade-v4"
        if project == "SF":
            return "shortflow"
        if project == "NTV2":
            return "newtalk-v2"
        return (repo_hint or project.lower() or "default")

    async def _resolve_change_session_id(self, project: str) -> str:
        """변경 ledger 기록용 채팅 세션 ID 확보."""
        session_id = current_chat_session_id.get("")
        if session_id:
            return session_id
        try:
            from app.services.pipeline_runner_service import _find_recent_session
            return await _find_recent_session(project) or ""
        except Exception:
            return ""

    def _looks_like_deploy_command(self, project: str, command: str) -> bool:
        """배포/재기동 전 finalize가 필요한 명령 판별."""
        cmd = (command or "").strip().lower()
        deploy_markers = (
            "deploy.sh",
            "docker compose up",
            "docker-compose up",
            "docker build",
            "kubectl rollout",
            "helm upgrade",
        )
        if any(marker in cmd for marker in deploy_markers):
            return True
        if project == "GO100" and (
            "systemctl restart go100" in cmd
            or "systemctl restart go100-frontend" in cmd
        ):
            return True
        if project == "KIS" and (
            "systemctl restart kis-v41-api" in cmd
            or "systemctl restart kis-webapp-api" in cmd
        ):
            return True
        return False

    async def _preflight_finalize_for_command(self, project: str, command: str) -> dict[str, Any]:
        """배포/재기동 전에 현재 세션의 pending 변경을 finalize."""
        session_id = current_chat_session_id.get("")
        if not session_id or not self._looks_like_deploy_command(project, command):
            return {"triggered": False, "session_id": session_id}
        try:
            from app.services.workspace_change_tracker import has_pending_changes, finalize_session_changes

            if not await has_pending_changes(session_id=session_id, project=project):
                return {"triggered": False, "session_id": session_id, "pending": 0}

            result = await finalize_session_changes(
                session_id=session_id,
                project=project,
                reason=f"preflight:{command[:120]}",
            )
            result["triggered"] = True
            return result
        except Exception as exc:
            return {
                "triggered": True,
                "ok": False,
                "session_id": session_id,
                "error": str(exc),
                "groups": [],
            }

    def _remote_command_succeeded(self, result: Any) -> bool:
        """원격 명령 결과의 명백한 실패 문자열을 best-effort로 판별."""
        if isinstance(result, dict):
            return not bool(result.get("error"))
        text = str(result or "").strip()
        if not text:
            return True
        lowered = text.lower()
        failure_markers = (
            "fatal:",
            "error:",
            "permission denied",
            "command not found",
            "no such file or directory",
            "traceback (most recent call last)",
            "[stderr] error:",
        )
        return not any(marker in lowered for marker in failure_markers)

    async def _run_remote_command(self, inp: Dict[str, Any]) -> Any:
        """원격 서버 명령 실행 (화이트리스트 기반). Yellow 등급.

        AADS 프로젝트 + 비-git 명령인 경우, 실행 전후 `git status --porcelain`으로
        파일 수정을 자동 감지하여 _post_file_modify_hook을 호출한다.
        → sed/tee/리다이렉트/cp/mv 등 모든 수정 경로가 Hook을 우회할 수 없다.
        """
        project = (inp.get("project") or "").upper()
        command = inp.get("command") or ""
        if not project or project not in ("AADS", "KIS", "GO100", "SF", "NTV2"):
            return {"error": "project 필수: AADS, KIS, GO100, SF, NTV2 중 하나"}
        if not command:
            return {"error": "command 필수"}

        # git diff 기반 Hook 활성화 조건:
        # - AADS: aads-server / aads-dashboard 레포 자동 감시
        # - GO100: /root/kis-autotrade-v4 원격 레포 감시 (contabo14)
        # - git 명령 자체는 제외 (사용자 수동 git 경로는 그대로 유지)
        # - systemctl restart go100 도 제외 (변경 감지 noise 방지)
        _cmd_stripped = command.strip()
        _is_git_cmd = _cmd_stripped.startswith("git ") or _cmd_stripped == "git"
        _is_restart_cmd = "systemctl restart go100" in _cmd_stripped
        _enable_hook_aads = (project == "AADS") and (not _is_git_cmd)
        _enable_hook_go100 = (project == "GO100") and (not _is_git_cmd) and (not _is_restart_cmd)

        preflight = await self._preflight_finalize_for_command(project, _cmd_stripped)
        if preflight.get("triggered") and not preflight.get("ok", True):
            logger.warning(f"run_cmd_preflight_finalize_failed: project={project} detail={str(preflight)[:500]}")
            return {
                "error": "preflight_finalize_failed",
                "detail": preflight,
            }
        if preflight.get("triggered") and preflight.get("ok", False):
            logger.info(f"run_cmd_preflight_finalize_ok: project={project} groups={len(preflight.get('groups', []))}")

        before_server: set[str] = set()
        before_dashboard: set[str] = set()
        before_go100: set[str] = set()
        if _enable_hook_aads:
            before_server = await self._git_status_snapshot_aads()
            before_dashboard = await self._git_status_snapshot_dashboard()
        if _enable_hook_go100:
            before_go100 = await self._git_status_snapshot_go100()

        try:
            from app.api.ceo_chat_tools import tool_run_remote_command
            result = await tool_run_remote_command(project, command)
        except Exception as e:
            return {"error": str(e)}

        # 실행 후 변경된 파일 감지 → Hook 호출 (Hook 실패는 원래 결과에 영향 없음)
        # 노이즈 필터: 민감/빌드 산출물/백업 제외 (공통)
        _skip_prefixes = (".git/", "node_modules/", ".next/", "__pycache__/", ".venv/", "venv/", "dist/", "build/")
        _skip_suffixes = (".bak_aads", ".pyc", ".pyo", ".log", ".lock")
        _skip_exact = {".active_container", ".active_port"}

        def _filter(paths: set[str]) -> list[str]:
            out: list[str] = []
            for p in sorted(paths):
                if p in _skip_exact:
                    continue
                if any(p.startswith(pre) for pre in _skip_prefixes):
                    continue
                if p.endswith(_skip_suffixes):
                    continue
                out.append(p)
            return out

        # AADS 프로젝트: aads-server / aads-dashboard 두 레포 감시 → sed/tee/리다이렉트 우회 차단
        if _enable_hook_aads:
            try:
                after_server = await self._git_status_snapshot_aads()
                after_dashboard = await self._git_status_snapshot_dashboard()

                for file_path in _filter(after_server - before_server):
                    summary = f"run_remote_command: {_cmd_stripped[:80]}"
                    logger.info(f"run_cmd_hook_fire: repo=server file={file_path} cmd={_cmd_stripped[:60]}")
                    await self._post_file_modify_hook(
                        project,
                        file_path,
                        summary,
                        repo="aads-server",
                        source_tool="run_remote_command",
                    )

                for file_path in _filter(after_dashboard - before_dashboard):
                    summary = f"run_remote_command: {_cmd_stripped[:80]}"
                    logger.info(f"run_cmd_hook_fire: repo=dashboard file={file_path} cmd={_cmd_stripped[:60]}")
                    await self._post_file_modify_hook(
                        project,
                        file_path,
                        summary,
                        repo="aads-dashboard",
                        source_tool="run_remote_command",
                    )
            except Exception as _he:
                logger.warning(f"run_cmd_hook_skip: project=AADS {_he}")

        # GO100 프로젝트: /root/kis-autotrade-v4 원격 레포 감시 → 원격 sed/tee/리다이렉트 우회 차단
        if _enable_hook_go100:
            try:
                after_go100 = await self._git_status_snapshot_go100()
                for file_path in _filter(after_go100 - before_go100):
                    summary = f"run_remote_command: {_cmd_stripped[:80]}"
                    logger.info(f"run_cmd_hook_fire: project=GO100 file={file_path} cmd={_cmd_stripped[:60]}")
                    await self._post_file_modify_hook(
                        "GO100",
                        file_path,
                        summary,
                        repo="kis-autotrade-v4",
                        source_tool="run_remote_command",
                    )
            except Exception as _he:
                logger.warning(f"run_cmd_hook_skip: project=GO100 {_he}")

        if preflight.get("triggered") and preflight.get("ok", False) and self._remote_command_succeeded(result):
            try:
                from app.services.workspace_change_tracker import mark_session_changes_deployed

                deploy_mark = await mark_session_changes_deployed(
                    session_id=preflight.get("session_id") or "",
                    project=project,
                    deploy_summary=_cmd_stripped[:120],
                )
                if deploy_mark.get("updated"):
                    logger.info(
                        "run_cmd_mark_deployed_ok: project=%s session=%s updated=%s",
                        project,
                        preflight.get("session_id"),
                        deploy_mark.get("updated"),
                    )
            except Exception as _de:
                logger.warning(f"run_cmd_mark_deployed_skip: project={project} err={_de}")

        return result

    @staticmethod
    def _deploy_safe_join_command(parts: list[str]) -> str:
        return " ".join(shlex.quote(str(part)) for part in parts)

    @staticmethod
    def _deploy_safe_block_reason(text: str) -> str:
        lowered = (text or "").lower()
        for pattern in _DEPLOY_SAFE_FORBIDDEN_PATTERNS:
            if pattern in lowered:
                return f"금지 패턴 감지: {pattern}"
        if ("docker compose up" in lowered or "docker-compose up" in lowered) and "--no-deps" not in lowered:
            return "금지 패턴 감지: --no-deps 없는 전체 up"
        return ""

    @staticmethod
    def _deploy_safe_in_container() -> bool:
        return os.path.exists("/.dockerenv")

    @staticmethod
    def _deploy_safe_host_context_available() -> bool:
        return (
            shutil.which("docker") is not None
            and os.path.exists("/root/aads/aads-server/deploy.sh")
            and os.path.exists("/root/aads/aads-server/docker-compose.prod.yml")
        )

    def _deploy_safe_resolve_command(self, mode: str, service: str) -> tuple[list[str] | None, str, str]:
        """Return command parts, description, and an optional unavailable reason."""
        in_container = self._deploy_safe_in_container()
        host_context = self._deploy_safe_host_context_available()

        if mode == "reload":
            if in_container:
                if os.path.exists("/app/scripts/reload-api.sh"):
                    return (
                        list(_DEPLOY_SAFE_CONTAINER_RELOAD_CMD),
                        "Python 코드만 변경된 경우 컨테이너 내부 API reload (0ms 다운타임)",
                        "",
                    )
                return None, "Python 코드만 변경된 경우 API reload (0ms 다운타임)", "컨테이너 내부 reload 스크립트가 없습니다"
            return list(_DEPLOY_SAFE_RELOAD_CMD), "Python 코드만 변경된 경우 API reload (0ms 다운타임)", ""

        if mode == "bluegreen":
            if in_container and not host_context:
                return None, "이미지 리빌드가 필요한 경우 bluegreen 배포 (무중단)", "bluegreen은 호스트 docker CLI와 /root/aads/aads-server/deploy.sh가 필요합니다"
            return list(_DEPLOY_SAFE_BLUEGREEN_CMD), "이미지 리빌드가 필요한 경우 bluegreen 배포 (무중단)", ""

        if in_container and not host_context:
            return None, "단일 서비스 안전 재시작", "restart-single은 호스트 docker compose 실행 컨텍스트가 필요합니다"
        return [*_DEPLOY_SAFE_RESTART_BASE_CMD, service], "단일 서비스 안전 재시작", ""

    async def _deploy_safe_run_subprocess(self, parts: list[str]) -> Dict[str, Any]:
        command = self._deploy_safe_join_command(parts)
        try:
            completed = await asyncio.to_thread(
                subprocess.run,
                parts,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                shell=False,
                check=False,
            )
        except Exception as exc:
            return {
                "ok": False,
                "command": command,
                "returncode": -1,
                "stdout": "",
                "stderr": str(exc),
            }
        return {
            "ok": completed.returncode == 0,
            "command": command,
            "returncode": completed.returncode,
            "stdout": (completed.stdout or "").strip(),
            "stderr": (completed.stderr or "").strip(),
        }

    async def _deploy_safe_spawn_subprocess(self, parts: list[str]) -> Dict[str, Any]:
        command = self._deploy_safe_join_command(parts)
        log_dir = "/root/aads/aads-server/logs"
        try:
            os.makedirs(log_dir, exist_ok=True)
            log_path = os.path.join(
                log_dir,
                f"deploy-safe-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.log",
            )
            log_file = open(log_path, "a", encoding="utf-8")
            proc = await asyncio.to_thread(
                subprocess.Popen,
                parts,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                shell=False,
                start_new_session=True,
            )
            log_file.close()
        except Exception as exc:
            return {
                "ok": False,
                "command": command,
                "pid": None,
                "log_path": "",
                "error": str(exc),
            }
        return {
            "ok": True,
            "command": command,
            "pid": proc.pid,
            "log_path": log_path,
            "status": "started",
        }

    async def _deploy_safe(self, inp: Dict[str, Any]) -> Any:
        """AADS 무중단 배포 표준 도구 (reload/bluegreen/restart-single)."""
        mode = str(inp.get("mode") or "").strip().lower()
        if mode not in _DEPLOY_SAFE_ALLOWED_MODES:
            return {"error": "mode 필수: reload, bluegreen, restart-single 중 하나"}

        dry_run_input = inp.get("dry_run", True)
        if isinstance(dry_run_input, str):
            dry_run = dry_run_input.strip().lower() not in {"false", "0", "no"}
        else:
            dry_run = True if dry_run_input is None else bool(dry_run_input)
        explicit_async_mode = "async_mode" in inp or "background" in inp
        wait_for_completion = _coerce_bool(
            inp.get("wait_for_completion", False),
            default=False,
        )
        async_mode = _coerce_bool(
            inp.get("async_mode", inp.get("background", False)),
            default=False,
        )
        if mode == "bluegreen" and not dry_run and not explicit_async_mode and not wait_for_completion:
            async_mode = True

        service = str(inp.get("service") or "").strip()
        block_reason = self._deploy_safe_block_reason(f"{mode} {service}")
        if block_reason:
            return {"error": block_reason}

        if mode == "restart-single":
            if not service:
                return {"error": "restart-single 모드에서는 service 필수"}
            if service in {"aads-server", "aads-server-green"}:
                return {"error": "AADS API 슬롯은 reload 또는 bluegreen 모드를 사용하세요"}
            if any(ch.isspace() for ch in service) or any(ch in ";|&`$()<>\\\n\r\t" for ch in service):
                return {"error": "service 값에 허용되지 않는 문자가 포함되어 있습니다"}

        command_parts, description, unavailable_reason = self._deploy_safe_resolve_command(mode, service)
        if command_parts is None:
            return {
                "mode": mode,
                "dry_run": dry_run,
                "success": False,
                "error": unavailable_reason,
                "description": description,
                "health_check_command": _DEPLOY_SAFE_HEALTH_COMMAND,
            }

        command = self._deploy_safe_join_command(command_parts)
        command_block_reason = self._deploy_safe_block_reason(command)
        if command_block_reason:
            return {"error": command_block_reason}

        base = {
            "mode": mode,
            "dry_run": dry_run,
            "async_mode": async_mode,
            "wait_for_completion": wait_for_completion,
            "command": command,
            "description": description,
            "health_check_command": _DEPLOY_SAFE_HEALTH_COMMAND,
        }

        if dry_run:
            return base

        pre_health = await self._deploy_safe_run_subprocess(list(_DEPLOY_SAFE_HEALTH_ARGS))
        if not pre_health.get("ok"):
            return {
                **base,
                "success": False,
                "error": "배포 전 health-check 실패",
                "pre_health": pre_health,
            }

        if async_mode:
            started = await self._deploy_safe_spawn_subprocess(command_parts)
            result = {
                **base,
                "success": bool(started.get("ok")),
                "status": "started" if started.get("ok") else "start_failed",
                "pre_health": pre_health,
                "deploy_result": started,
                "post_health": {
                    "ok": None,
                    "command": _DEPLOY_SAFE_HEALTH_COMMAND,
                    "returncode": None,
                    "stdout": "",
                    "stderr": "async_mode: post health must be checked by deploy status or a follow-up health_check",
                },
                "follow_up": (
                    "배포는 백그라운드에서 진행 중입니다. "
                    "deploy/status, health_check, docker ps로 완료를 재확인하세요."
                ),
            }
            if not started.get("ok"):
                result["error"] = "deploy_safe 비동기 시작 실패"
            return result

        deploy_result = await self._deploy_safe_run_subprocess(command_parts)
        post_health = {"ok": False, "command": _DEPLOY_SAFE_HEALTH_COMMAND, "returncode": -1, "stdout": "", "stderr": "not checked"}
        for attempt in range(36):
            await asyncio.sleep(5)
            post_health = await self._deploy_safe_run_subprocess(list(_DEPLOY_SAFE_HEALTH_ARGS))
            post_health["attempt"] = attempt + 1
            if post_health.get("ok"):
                break

        success = bool(deploy_result.get("ok") and post_health.get("ok"))
        result = {
            **base,
            "success": success,
            "pre_health": pre_health,
            "deploy_result": deploy_result,
            "post_health": post_health,
        }
        if not success:
            result["error"] = "deploy_safe 실행 실패"
        return result

    # ── db_safe_write ─────────────────────────────────────────────────────────

    _DB_SAFE_BLOCKED_KEYWORDS = {"DROP", "CREATE", "ALTER", "TRUNCATE", "GRANT", "REVOKE", "VACUUM", "REINDEX"}

    # 도달 불가 — 도구 등록은 아래 정의에 바인딩된다(보존 목적으로 유지)
    async def _db_safe_write(self, inp: Dict[str, Any]) -> Any:
        """안전한 DB 쓰기 — 트랜잭션 + DDL 차단 + max_affected 검증."""
        sql = (inp.get("sql") or "").strip()
        params = inp.get("params") or []
        dry_run = inp.get("dry_run", True)
        max_affected = inp.get("max_affected", 1000)

        if not sql:
            return {"error": "sql 파라미터 필수"}

        sql_upper = sql.upper().split()
        if not sql_upper:
            return {"error": "빈 SQL"}

        first_keyword = sql_upper[0]
        if first_keyword not in ("INSERT", "UPDATE", "DELETE"):
            return {"error": f"INSERT/UPDATE/DELETE만 허용 (입력: {first_keyword})"}

        for kw in self._DB_SAFE_BLOCKED_KEYWORDS:
            if kw in sql.upper():
                return {"error": f"차단된 키워드: {kw}"}

        try:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    if dry_run:
                        explain = await conn.fetch(f"EXPLAIN {sql}", *params)
                        plan = [dict(r) for r in explain]
                        raise _DryRunRollback(plan)

                    result = await conn.execute(sql, *params)
                    affected = int(result.split()[-1]) if result else 0

                    if affected > max_affected:
                        raise _MaxAffectedExceeded(affected, max_affected)

                    return {
                        "success": True,
                        "affected_rows": affected,
                        "sql": sql,
                        "dry_run": False,
                    }
        except _DryRunRollback as e:
            return {
                "success": True,
                "dry_run": True,
                "explain_plan": e.plan,
                "sql": sql,
                "message": "dry_run 완료 — 실제 실행하려면 dry_run=false",
            }
        except _MaxAffectedExceeded as e:
            return {
                "success": False,
                "error": f"max_affected 초과: {e.actual} > {e.limit} — 롤백됨",
                "sql": sql,
            }
        except Exception as e:
            return {"error": f"DB 오류: {str(e)[:200]}"}

    # ── notify_channel ───────────────────────────────────────────────────────

    _notify_dedup_cache: Dict[str, float] = {}
    _NOTIFY_DEDUP_TTL = 300.0

    async def _notify_channel(self, inp: Dict[str, Any]) -> Any:
        """다중 채널 알림 — severity 기반 라우팅 + dedup."""
        import time
        import hashlib

        message = (inp.get("message") or "").strip()
        severity = (inp.get("severity") or "info").lower()
        channel = inp.get("channel")
        dedup_key = inp.get("dedup_key")

        if not message:
            return {"error": "message 파라미터 필수"}
        if severity not in ("info", "warning", "critical"):
            return {"error": "severity는 info/warning/critical 중 하나"}

        now = time.time()
        self._notify_dedup_cache = {
            k: v for k, v in self._notify_dedup_cache.items()
            if now - v < self._NOTIFY_DEDUP_TTL
        }

        if dedup_key:
            h = hashlib.sha256(dedup_key.encode()).hexdigest()[:16]
            if h in self._notify_dedup_cache:
                return {"success": True, "deduped": True, "message": "중복 — 이미 전송됨"}
            self._notify_dedup_cache[h] = now

        sent_channels = []

        if channel:
            targets = [channel]
        elif severity == "info":
            targets = ["system"]
        elif severity == "warning":
            targets = ["telegram"]
        else:
            targets = ["telegram", "system"]

        for target in targets:
            if target == "telegram":
                try:
                    from app.services.telegram_bot import get_telegram_bot
                    bot = get_telegram_bot()
                    if bot and bot.is_ready:
                        await bot.send_message(f"[{severity.upper()}] {message}")
                        sent_channels.append("telegram")
                    else:
                        sent_channels.append("telegram:unavailable")
                except Exception as e:
                    sent_channels.append(f"telegram:error({str(e)[:50]})")
            elif target == "system":
                import logging
                _logger = logging.getLogger("notify_channel")
                _logger.info("[%s] %s", severity.upper(), message)
                sent_channels.append("system")

        return {
            "success": True,
            "severity": severity,
            "channels": sent_channels,
            "deduped": False,
        }

    async def _git_remote_add(self, inp: Dict[str, Any]) -> Any:
        """원격 서버 git add."""
        project = (inp.get("project") or "").upper()
        files = inp.get("files") or "."
        if not project or project not in ("AADS", "KIS", "GO100", "SF", "NTV2"):
            return {"error": "project 필수: AADS, KIS, GO100, SF, NTV2 중 하나"}
        try:
            from app.api.ceo_chat_tools import tool_git_remote_add
            return await tool_git_remote_add(project, files)
        except Exception as e:
            return {"error": str(e)}

    async def _git_remote_commit(self, inp: Dict[str, Any]) -> Any:
        """원격 서버 git commit."""
        project = (inp.get("project") or "").upper()
        message = inp.get("message") or ""
        if not project or project not in ("AADS", "KIS", "GO100", "SF", "NTV2"):
            return {"error": "project 필수: AADS, KIS, GO100, SF, NTV2 중 하나"}
        if not message:
            return {"error": "commit message 필수"}
        try:
            from app.api.ceo_chat_tools import tool_git_remote_commit
            return await tool_git_remote_commit(project, message)
        except Exception as e:
            return {"error": str(e)}

    async def _git_remote_push(self, inp: Dict[str, Any]) -> Any:
        """원격 서버 git push (force push 차단)."""
        project = (inp.get("project") or "").upper()
        branch = inp.get("branch") or ""
        if not project or project not in ("AADS", "KIS", "GO100", "SF", "NTV2"):
            return {"error": "project 필수: AADS, KIS, GO100, SF, NTV2 중 하나"}
        try:
            from app.api.ceo_chat_tools import tool_git_remote_push
            return await tool_git_remote_push(project, branch)
        except Exception as e:
            return {"error": str(e)}

    async def _git_remote_status(self, inp: Dict[str, Any]) -> Any:
        """원격 서버 git status."""
        project = (inp.get("project") or "").upper()
        if not project or project not in ("AADS", "KIS", "GO100", "SF", "NTV2"):
            return {"error": "project 필수: AADS, KIS, GO100, SF, NTV2 중 하나"}
        try:
            from app.api.ceo_chat_tools import tool_git_remote_status
            return await tool_git_remote_status(project)
        except Exception as e:
            return {"error": str(e)}

    async def _git_remote_create_branch(self, inp: Dict[str, Any]) -> Any:
        """원격 서버 새 브랜치 생성."""
        project = (inp.get("project") or "").upper()
        branch_name = inp.get("branch_name") or ""
        if not project or project not in ("AADS", "KIS", "GO100", "SF", "NTV2"):
            return {"error": "project 필수: AADS, KIS, GO100, SF, NTV2 중 하나"}
        if not branch_name:
            return {"error": "branch_name 필수"}
        try:
            from app.api.ceo_chat_tools import tool_git_remote_create_branch
            return await tool_git_remote_create_branch(project, branch_name)
        except Exception as e:
            return {"error": str(e)}

    async def _list_remote_dir(self, inp: Dict[str, Any]) -> Any:
        """원격 서버 디렉터리/파일 검색 (SSH)."""
        project = (inp.get("project") or "").upper()
        path = inp.get("path", "")
        keyword = inp.get("keyword", "")
        max_depth = min(int(inp.get("max_depth", 3)), 5)
        if not project or project not in ("AADS", "KIS", "GO100", "SF", "NTV2"):
            return {"error": "project 필수: AADS, KIS, GO100, SF, NTV2 중 하나"}
        try:
            from app.api.ceo_chat_tools import tool_list_remote_dir
            return await tool_list_remote_dir(project, path, keyword, max_depth)
        except Exception as e:
            return {"error": str(e)}

    async def _cost_report(self, inp: Dict[str, Any]) -> Any:
        days = inp.get("days", 7)
        if not LITELLM_API_KEY.strip():
            return {"error": "LITELLM_MASTER_KEY is not configured"}
        try:
            async with httpx.AsyncClient(timeout=8.0) as c:
                r = await c.get(
                    f"{LITELLM_BASE_URL}/api/spend/logs",
                    headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                    params={"days": days},
                )
                return r.json() if r.status_code == 200 else {"error": f"status {r.status_code}"}
        except Exception as e:
            return {"error": str(e)}

    def _is_korean(self, text: str) -> bool:
        """한국어 포함 여부 판정."""
        korean_count = sum(1 for c in text if '\uac00' <= c <= '\ud7a3' or '\u3131' <= c <= '\u318e')
        return korean_count >= len(text) * 0.1 or korean_count >= 2

    async def _web_search(self, inp: Dict[str, Any]) -> Any:
        """스마트 듀얼 검색 — 한국어: Google+Naver 동시, 영어: Google 단독."""
        query = inp.get("query", "")
        count = inp.get("count", 5)
        engine = inp.get("engine", "auto")  # auto|google|naver|kakao|all

        if not query:
            return {"error": "query 필수"}

        # 명시 지정 시 해당 엔진만
        if engine == "all":
            return await self._web_search_all(query, count)
        if engine in ("google", "naver", "kakao"):
            return await self._web_search_single(inp, engine)

        # ── SearXNG 1순위 (무료, 무제한, 70개+ 메타검색) ──
        try:
            # 쿼리 리라이팅은 _search_searxng 내부에서 자동 적용됨
            searxng_result = await self._search_searxng(inp)
            if isinstance(searxng_result, dict) and not searxng_result.get("error"):
                results = searxng_result.get("results", [])
                if results:
                    text_parts = []
                    citations = []
                    for r in results[:count]:
                        title = r.get("title", "")
                        content = r.get("content", "")
                        url = r.get("url", "")
                        text_parts.append(f"**{title}**\n{content}")
                        if url:
                            citations.append({"title": title, "url": url})
                    return {
                        "text": "\n\n".join(text_parts),
                        "citations": citations,
                        "engines_used": ["searxng"],
                        "source": "searxng",
                    }
        except Exception as e:
            logger.warning(f"SearXNG 검색 실패, 기존 엔진 폴백: {e}")

        # ── SearXNG 실패 시 기존 폴백 로직 ──
        if self._is_korean(query):
            # 한국어: Google + Naver 동시 검색
            results = await asyncio.gather(
                self._web_search_google(inp),
                self._web_search_naver(inp),
                return_exceptions=True,
            )
            merged_text = []
            merged_citations = []
            engines_ok = []
            for name, r in zip(["google", "naver"], results):
                if isinstance(r, Exception) or (isinstance(r, dict) and r.get("error")):
                    continue
                engines_ok.append(name)
                if isinstance(r, dict):
                    merged_text.append(f"【{name.upper()}】\n{r.get('text', '')}")
                    merged_citations.extend(r.get("citations", []))

            if merged_text:
                return {
                    "text": "\n\n".join(merged_text),
                    "citations": merged_citations,
                    "engines_used": engines_ok,
                }
            # 둘 다 실패 → Kakao 폴백
            try:
                result = await self._web_search_kakao(inp)
                if not result.get("error"):
                    return result
            except Exception:
                pass
            return {"error": "모든 검색 엔진 실패", "query": query}
        else:
            # 영어: Google 단독 → 실패 시 Naver 폴백
            try:
                result = await self._web_search_google(inp)
                if not result.get("error"):
                    return result
            except Exception:
                pass
            try:
                result = await self._web_search_naver(inp)
                if not result.get("error"):
                    return result
            except Exception:
                pass
            return {"error": "모든 검색 엔진 실패", "query": query}

    async def _web_search_single(self, inp: Dict[str, Any], engine: str) -> Any:
        """단일 엔진 검색."""
        try:
            if engine == "google":
                return await self._web_search_google(inp)
            elif engine == "naver":
                return await self._web_search_naver(inp)
            elif engine == "kakao":
                return await self._web_search_kakao(inp)
        except Exception as e:
            return {"error": str(e), "engine": engine}
        return {"error": f"알 수 없는 엔진: {engine}"}

    async def _rewrite_query(self, query: str) -> str:
        """검색 쿼리 리라이팅 — Haiku로 구어체→검색 키워드 변환."""
        if not os.getenv("QUERY_REWRITE_ENABLED", "true").lower() == "true":
            return query
        if not LITELLM_API_KEY.strip():
            logger.debug("query_rewrite_skipped: LITELLM_MASTER_KEY is not configured")
            return query
        # 짧은 쿼리나 이미 키워드형이면 스킵
        if len(query.strip()) < 10 or " " not in query.strip():
            return query
        try:
            async with httpx.AsyncClient(timeout=3.0) as c:
                resp = await c.post(
                    f"{LITELLM_BASE_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                    json={
                        "model": "claude-haiku-4-5",
                        "max_tokens": 100,
                        "temperature": 0,
                        "messages": [
                            {"role": "user", "content": (
                                "사용자 질문을 웹 검색에 최적화된 키워드 쿼리로 변환하세요.\n"
                                "- 핵심 키워드만 추출 (조사/어미 제거)\n"
                                "- 영문 기술용어는 영문 유지\n"
                                "- 최신 정보 필요시 연도 추가\n"
                                "- 결과: 검색 쿼리만 출력 (설명 없이)\n\n"
                                f"사용자 질문: {query}\n검색 쿼리:"
                            )}
                        ],
                    },
                )
                if resp.status_code == 200:
                    data = resp.json()
                    rewritten = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
                    if rewritten and 3 < len(rewritten) < 200:
                        logger.info(f"query_rewritten: '{query[:50]}' -> '{rewritten[:50]}'")
                        return rewritten
        except Exception as e:
            logger.debug(f"query_rewrite_skipped: {e}")
        return query

    async def _search_searxng(self, inp: Dict[str, Any]) -> Any:
        """SearXNG 메타검색 — 70개+ 엔진 동시 검색."""
        from app.services.searxng_search_service import search_searxng
        # 쿼리 리라이팅 적용
        original_query = inp.get("query", "")
        rewritten_query = await self._rewrite_query(original_query)
        return await search_searxng(
            query=rewritten_query,
            categories=inp.get("categories", "general"),
            language=inp.get("language", "ko-KR"),
            time_range=inp.get("time_range"),
            engines=inp.get("engines"),
            count=inp.get("count", 10),
        )

    async def _search_crawl_match(self, inp: Dict[str, Any]) -> Any:
        """SearXNG 검색 + 선택 크롤링 + 본문 근거 매칭 + 종합 보고서."""
        query = str(inp.get("query", "") or "").strip()
        if not query:
            return {"error": "query 필수"}

        from app.services.smart_search_service import search_crawl_match

        synthesis_model = (
            inp.get("synthesis_model")
            or inp.get("model_override")
            or inp.get("selected_model")
            or inp.get("_selected_model")
        )
        if str(synthesis_model or "").strip().lower() in {"", "auto", "mixture"}:
            synthesis_model = None

        return await search_crawl_match(
            query=query,
            max_results=inp.get("max_results"),
            crawl_limit=inp.get("crawl_limit"),
            depth=inp.get("depth"),
            synthesis_model=synthesis_model,
            synthesize=_coerce_bool(inp.get("synthesize"), default=True),
        )

    async def _web_search_all(self, query: str, count: int = 5) -> Any:
        """3개 검색 엔진 병렬 실행 → 통합 결과."""
        inp = {"query": query, "count": count}
        results = await asyncio.gather(
            self._web_search_google(inp),
            self._web_search_naver(inp),
            self._web_search_kakao(inp),
            return_exceptions=True,
        )
        merged_text = []
        merged_citations = []
        engines_ok = []
        for name, r in zip(["google", "naver", "kakao"], results):
            if isinstance(r, Exception) or (isinstance(r, dict) and r.get("error")):
                continue
            engines_ok.append(name)
            if isinstance(r, dict):
                merged_text.append(f"【{name.upper()}】\n{r.get('text', '')}")
                merged_citations.extend(r.get("citations", []))
        return {
            "text": "\n\n".join(merged_text) if merged_text else f"모든 검색 엔진 실패: {query}",
            "citations": merged_citations,
            "engines_used": engines_ok,
        }

    async def _web_search_google(self, inp: Dict[str, Any]) -> Any:
        """Gemini Google Search Grounding."""
        query = inp.get("query", "")
        from app.services.gemini_search_service import GeminiSearchService
        svc = GeminiSearchService()
        if not svc._api_key:
            return {"error": "GEMINI_API_KEY 미설정", "engine": "google"}
        result = await svc.search_grounded(query)
        if result.error:
            return {"error": result.error, "engine": "google"}
        return {"text": result.text, "citations": result.citations, "engine": "google"}

    async def _web_search_naver(self, inp: Dict[str, Any]) -> Any:
        """Naver 웹 검색."""
        query = inp.get("query", "")
        count = inp.get("count", 5)
        search_type = inp.get("search_type", "webkr")
        from app.services.naver_search_service import NaverSearchService
        svc = NaverSearchService()
        if not svc.is_available():
            return {"error": "NAVER API 키 미설정", "engine": "naver"}
        result = await svc.search(query, search_type=search_type, count=count)
        if result.error:
            return {"error": result.error, "engine": "naver"}
        return {"text": result.text, "citations": result.citations, "engine": "naver"}

    async def _web_search_kakao(self, inp: Dict[str, Any]) -> Any:
        """Kakao (Daum) 웹 검색."""
        query = inp.get("query", "")
        count = inp.get("count", 5)
        from app.services.kakao_search_service import KakaoSearchService
        svc = KakaoSearchService()
        if not svc.is_available():
            return {"error": "KAKAO API 키 미설정", "engine": "kakao"}
        result = await svc.search(query, count=count)
        if result.error:
            return {"error": result.error, "engine": "kakao"}
        return {"text": result.text, "citations": result.citations, "engine": "kakao"}

    # ── AADS-186A 신규 워크플로우 도구 ──────────────────────────────────────

    async def _inspect_service(self, inp: Dict[str, Any]) -> Any:
        """
        서비스 종합 점검: 프로세스/Docker/로그/헬스체크 수행.
        list_remote_dir + read_remote_file + health_check 조합.
        """
        project = (inp.get("project") or "").upper()
        checks_input = inp.get("checks", ["all"])
        if not project or project not in ("AADS", "KIS", "GO100", "SF", "NTV2"):
            return {"error": "project 필수: AADS, KIS, GO100, SF, NTV2 중 하나"}

        do_all = "all" in checks_input
        do_process = do_all or "process" in checks_input
        do_docker = do_all or "docker" in checks_input
        do_log_tail = do_all or "log_tail" in checks_input
        do_health = do_all or "health" in checks_input

        results: Dict[str, Any] = {"project": project, "checks_performed": []}

        try:
            from app.api.ceo_chat_tools import tool_list_remote_dir
        except ImportError:
            tool_list_remote_dir = None

        if do_process and tool_list_remote_dir:
            try:
                proc_result = await asyncio.wait_for(
                    tool_list_remote_dir(project, "", "*.py", 2),
                    timeout=8.0,
                )
                results["process_files"] = proc_result
                results["checks_performed"].append("process")
            except Exception as e:
                results["process_error"] = str(e)

        if do_docker:
            try:
                docker_result = await self._health_check({"server": "all"})
                results["docker_status"] = docker_result
                results["checks_performed"].append("docker")
            except Exception as e:
                results["docker_error"] = str(e)

        if do_log_tail and tool_list_remote_dir:
            try:
                log_result = await asyncio.wait_for(
                    tool_list_remote_dir(project, "", "*.log", 3),
                    timeout=8.0,
                )
                results["log_files"] = log_result
                results["checks_performed"].append("log_tail")
            except Exception as e:
                results["log_error"] = str(e)

        if do_health:
            try:
                health_result = await self._health_check({})
                results["health"] = health_result
                results["checks_performed"].append("health")
            except Exception as e:
                results["health_error"] = str(e)

        return results

    async def _get_all_service_status(self, inp: Dict[str, Any]) -> Any:
        """
        6개 서비스 헬스체크 병렬 수행 → 마크다운 테이블 반환.
        """
        include_details = inp.get("include_details", False)

        # 헬스체크 URL 정의
        from app.services.server_registry import get_server_host

        contabo14_host = get_server_host("contabo14")
        cafe24_host = get_server_host("cafe24_114")
        services = {
            "AADS": f"{_AADS_API_BASE}/api/v1/ops/health-check",
            "KIS":  f"http://{contabo14_host}:8082/health",
            "GO100": "https://go100.newtalk.kr/go100-api/health",
            "SF":   f"http://{cafe24_host}:7916/health",
            "NTV2": f"http://{cafe24_host}:8080/health",
            "NAS":  f"http://{cafe24_host}/health",
        }

        async def check_one(name: str, url: str) -> Dict[str, Any]:
            import time
            start = time.monotonic()
            try:
                async with httpx.AsyncClient(timeout=5.0) as c:
                    r = await c.get(url)
                    elapsed = round((time.monotonic() - start) * 1000)
                    status = "✅ UP" if r.status_code < 400 else f"⚠️ {r.status_code}"
                    result = {"service": name, "status": status, "response_ms": elapsed, "url": url}
                    if include_details:
                        try:
                            result["detail"] = r.json()
                        except Exception:
                            result["detail"] = r.text[:200]
                    return result
            except Exception as e:
                elapsed = round((time.monotonic() - start) * 1000)
                return {"service": name, "status": "❌ DOWN", "response_ms": elapsed, "url": url, "error": str(e)[:100]}

        tasks = [check_one(name, url) for name, url in services.items()]
        results = await asyncio.gather(*tasks, return_exceptions=False)

        # 마크다운 테이블 생성
        lines = ["| 서비스 | 상태 | 응답(ms) |", "|--------|------|----------|"]
        for r in results:
            lines.append(f"| {r['service']} | {r['status']} | {r.get('response_ms', '-')} |")
        table = "\n".join(lines)

        if include_details:
            return {"table": table, "details": results}
        return {"table": table, "summary": results}

    async def _generate_directive(self, inp: Dict[str, Any]) -> Any:
        """
        자연어 설명 → AADS 형식 지시서 자동 생성.
        TASK_ID 자동 채번, auto_submit=true 시 API 제출.
        """
        description = inp.get("description", "")
        priority = inp.get("priority", "P1-HIGH")
        size = inp.get("size", "M")
        project = (inp.get("project") or "AADS").upper()
        auto_submit = inp.get("auto_submit", False)

        if not description:
            return {"error": "description 필수"}

        # TASK_ID 채번: DB에서 최대 번호 조회
        task_id = f"{project}-NEW"
        try:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT task_id FROM directive_lifecycle "
                    "WHERE task_id ILIKE $1 ORDER BY created_at DESC LIMIT 1",
                    f"{project}-%",
                )
                if row:
                    last_id = row["task_id"]
                    parts = last_id.split("-")
                    if len(parts) == 2 and parts[1].isdigit():
                        next_num = int(parts[1]) + 1
                        task_id = f"{project}-{next_num}"
        except Exception as e:
            logger.warning(f"generate_directive task_id lookup failed: {e}")

        # 모델 라우팅 (size 기반)
        size_model = {"XS": "haiku", "S": "sonnet", "M": "sonnet", "L": "opus", "XL": "opus"}
        model = size_model.get(size, "sonnet")

        # 지시서 생성
        directive_block = (
            f">>>DIRECTIVE_START\n"
            f"TASK_ID: {task_id}\n"
            f"TITLE: {description[:60]}\n"
            f"PRIORITY: {priority}\n"
            f"SIZE: {size}\n"
            f"MODEL: {model}\n"
            f"ASSIGNEE: Claude (contabo116, /root/aads)\n"
            f"\nDESCRIPTION:\n{description}\n"
            f">>>DIRECTIVE_END"
        )

        result: Dict[str, Any] = {
            "task_id": task_id,
            "directive": directive_block,
            "auto_submit": auto_submit,
        }

        if auto_submit:
            try:
                async with httpx.AsyncClient(timeout=10.0) as c:
                    r = await c.post(
                        f"{_AADS_API_BASE}/api/v1/directives/submit",
                        json={
                            "task_id": task_id,
                            "content": directive_block,
                            "priority": priority,
                        },
                    )
                    result["submit_status"] = r.status_code
                    result["submit_response"] = r.json() if r.status_code < 400 else r.text[:200]
            except Exception as e:
                result["submit_error"] = str(e)

        return result

    # ── AADS-186E-1 크롤링 도구 ────────────────────────────────────────────

    async def _jina_read(self, inp: Dict[str, Any]) -> Any:
        """Jina Reader API로 URL → 마크다운 변환. 실패 시 crawl4ai 폴백."""
        url = inp.get("url", "")
        max_tokens = int(inp.get("max_tokens", 25000))
        if not url:
            return {"error": "url 필수"}
        from app.services.jina_reader_service import JinaReaderService
        jina = JinaReaderService()
        result = await jina.read_url(url, max_tokens=max_tokens)
        if result and result.content:
            return {
                "title": result.title,
                "content": result.content,
                "word_count": result.word_count,
                "source_url": result.source_url,
                "truncated": result.truncated,
            }
        # crawl4ai 폴백
        logger.info(f"jina_read fallback to crawl4ai: {url}")
        from app.services.crawl4ai_service import Crawl4AIService
        c4 = Crawl4AIService()
        c4_result = await c4.fetch_page(url)
        if c4_result and c4_result.content:
            return {
                "title": url,
                "content": c4_result.content,
                "word_count": c4_result.word_count,
                "source_url": url,
                "via": "crawl4ai_fallback",
            }
        return {"error": f"jina_read 및 crawl4ai 모두 실패: {url}"}

    async def _crawl4ai_fetch(self, inp: Dict[str, Any]) -> Any:
        """Crawl4AI Docker 서버로 JS 렌더링 포함 크롤링."""
        url = inp.get("url", "")
        js_render = bool(inp.get("js_render", True))
        if not url:
            return {"error": "url 필수"}
        from app.services.crawl4ai_service import Crawl4AIService
        c4 = Crawl4AIService()
        result = await c4.fetch_page(url, js_render=js_render)
        if result is None:
            return {"error": "crawl4ai 서버 미가용 — docker-compose.crawl4ai.yml로 배포 필요"}
        if result.error:
            return {"error": result.error, "url": url}
        return {
            "url": result.url,
            "content": result.content,
            "word_count": result.word_count,
            "js_rendered": result.js_rendered,
        }

    async def _deep_crawl(self, inp: Dict[str, Any]) -> Any:
        """검색 → 다중 크롤링 → 종합 요약 파이프라인."""
        query = inp.get("query", "")
        max_pages = min(int(inp.get("max_pages", 5)), 10)
        summarize = bool(inp.get("summarize", True))
        if not query:
            return {"error": "query 필수"}
        from app.services.deep_crawl_service import DeepCrawlService
        svc = DeepCrawlService()
        result = await svc.research_crawl(query, max_pages=max_pages, summarize=summarize)
        return {
            "query": result.query,
            "synthesis": result.synthesis,
            "citations": result.citations,
            "pages_crawled": result.pages_crawled,
            "pages_failed": result.pages_failed,
            "error": result.error,
        }

    # ── AADS-186E-2/186E-3: 메모리 도구 ─────────────────────────────────────

    async def _save_note(self, inp: Dict[str, Any]) -> Any:
        """노트 저장 — title/content 기반 (AADS-186E-3 업데이트)."""
        title = inp.get("title", "") or inp.get("summary", "")  # 하위호환
        content = inp.get("content", "")
        category = inp.get("category", "general")

        if not title:
            return {"error": "title 필수"}

        from app.services.memory_manager import get_memory_manager
        mgr = get_memory_manager()

        # content가 없으면 title을 content로 사용 (하위호환)
        if not content:
            content = title

        result = await mgr.save_note(title=title, content=content, category=category)
        return {"status": "saved", "message": result, "title": title, "category": category}

    async def _recall_notes(self, inp: Dict[str, Any]) -> Any:
        """노트 검색 — keyword 기반 (AADS-186E-3 업데이트)."""
        query = inp.get("query", "")
        limit = min(int(inp.get("limit", inp.get("count", 5))), 20)

        from app.services.memory_manager import get_memory_manager
        mgr = get_memory_manager()

        if query:
            notes = await mgr.recall_notes(query=query, limit=limit)
        else:
            notes = await mgr.get_recent_notes(limit)

        def _note_to_dict(n):
            d = {
                "session_id": n.session_id,
                "summary": n.summary,
                "key_decisions": n.key_decisions,
                "action_items": n.action_items,
                "created_at": n.created_at.isoformat() if n.created_at else None,
            }
            if n.content:
                d["content"] = n.content[:2000]
            return d

        return [_note_to_dict(n) for n in notes]

    async def _delete_note(self, inp: Dict[str, Any]) -> Any:
        """노트 삭제 — id 또는 keyword 기반."""
        note_id = int(inp.get("note_id", inp.get("id", 0)) or 0)
        keyword = (inp.get("keyword", "") or "").strip()

        if not note_id and not keyword:
            return {"error": "note_id 또는 keyword 중 하나 필수"}

        from app.services.memory_manager import get_memory_manager
        mgr = get_memory_manager()
        result = await mgr.delete_note(note_id=note_id, keyword=keyword)
        return {"status": "deleted" if "완료" in result else "not_found", "message": result}

    async def _learn_pattern(self, inp: Dict[str, Any]) -> Any:
        """패턴 학습 — ai_meta_memory UPSERT."""
        category = inp.get("category", "")
        key = inp.get("key", "")
        value = inp.get("value", {})

        if not category or not key:
            return {"error": "category, key 필수"}

        from app.services.memory_manager import get_memory_manager
        mgr = get_memory_manager()
        await mgr.learn(category, key, value)
        return {"status": "learned", "category": category, "key": key}

    async def _observe(self, inp: Dict[str, Any]) -> Any:
        """자동 관찰 기록 — ai_observations UPSERT (AADS-186E-3)."""
        category = inp.get("category", "")
        key = inp.get("key", "")
        value = inp.get("value", "")
        confidence = float(inp.get("confidence", 0.5))

        if not category or not key or not value:
            return {"error": "category, key, value 필수"}

        from app.services.memory_manager import get_memory_manager
        mgr = get_memory_manager()
        await mgr.observe(category=category, key=key, value=value, confidence=confidence)
        return {"status": "observed", "category": category, "key": key, "confidence": confidence}


    # ── AADS-186E-3: 딥리서치 + 코드탐색 도구 ────────────────────────────────

    async def _deep_research(self, inp: Dict[str, Any]) -> Any:
        """Gemini Deep Research API — 수십 개 소스 종합 보고서 (AADS-188A: Langfuse span + context/format)."""
        query = inp.get("query", "")
        if not query:
            return {"error": "query 필수"}
        context = inp.get("context")
        format_param = inp.get("format")
        format_instructions = inp.get("format_instructions")
        from app.services.deep_research_service import DeepResearchService
        svc = DeepResearchService()
        if not svc.is_available():
            return {"error": "GEMINI_API_KEY 미설정 — Deep Research 비활성"}

        # Langfuse span (AADS-188A)
        lf_span = None
        try:
            from app.core.langfuse_config import get_langfuse, is_enabled
            if is_enabled():
                lf = get_langfuse()
                if lf:
                    trace = lf.trace(name="tool_deep_research", input=query, user_id="CEO")
                    lf_span = trace.span(
                        name="deep_research_tool",
                        input={"query": query, "context": context, "format": format_param},
                    )
        except Exception:
            pass

        result = await asyncio.wait_for(
            svc.research(
                query,
                context=context,
                format=format_param,
                format_instructions=format_instructions,
            ),
            timeout=600.0,  # 10분 타임아웃
        )

        if lf_span:
            try:
                lf_span.end(
                    output=result.report[:300],
                    metadata={
                        "sources_count": len(result.citations),
                        "cost_usd": result.cost_usd,
                        "elapsed_sec": result.elapsed_sec,
                        "status": result.status,
                    },
                )
            except Exception:
                pass

        return {
            "report": result.report,
            "interaction_id": result.interaction_id,
            "citations": result.citations,
            "status": result.status,
            "cost_usd": result.cost_usd,
            "elapsed_sec": result.elapsed_sec,
        }

    async def _code_explorer(self, inp: Dict[str, Any]) -> Any:
        """함수 호출 체인 추적."""
        project = inp.get("project", "")
        entry_point = inp.get("entry_point", "")
        depth = min(int(inp.get("depth", 3)), 3)
        if not project or not entry_point:
            return {"error": "project, entry_point 필수"}
        from app.services.code_explorer_service import CodeExplorerService
        svc = CodeExplorerService()
        result = await asyncio.wait_for(
            svc.trace_function_chain(project, entry_point, depth),
            timeout=180.0,  # 3분
        )
        return {
            "project": result.project,
            "entry_point": result.entry_point,
            "diagram": result.diagram,
            "chain_depth": len(result.chain),
            "error": result.error,
        }

    async def _analyze_changes(self, inp: Dict[str, Any]) -> Any:
        """최근 Git 변경 분석 + 위험도 평가."""
        project = inp.get("project", "")
        days = min(int(inp.get("days", 7)), 30)
        if not project:
            return {"error": "project 필수"}
        from app.services.code_explorer_service import CodeExplorerService
        svc = CodeExplorerService()
        result = await asyncio.wait_for(
            svc.analyze_recent_changes(project, days),
            timeout=60.0,
        )
        return {
            "project": result.project,
            "days": result.days,
            "commits": result.commits[:10],
            "changed_files": result.changed_files[:10],
            "categories": result.categories,
            "risk_level": result.risk_level,
            "affected_services": result.affected_services,
            "summary": result.summary,
            "error": result.error,
        }

    async def _search_all_projects(self, inp: Dict[str, Any]) -> Any:
        """6개 프로젝트 코드베이스 동시 검색."""
        query = inp.get("query", "")
        if not query:
            return {"error": "query 필수"}
        from app.services.code_explorer_service import CodeExplorerService
        svc = CodeExplorerService()
        result = await asyncio.wait_for(
            svc.search_all_projects(query),
            timeout=180.0,  # 3분
        )
        return {
            "query": result.query,
            "matches": result.matches[:30],
            "duplicate_patterns": result.duplicate_patterns,
            "shared_modules": result.shared_modules,
            "projects_searched": result.projects_searched,
            "projects_failed": result.projects_failed,
            "total_matches": len(result.matches),
        }

    # ── AADS-188C Phase 2: 메타 도구 (Orchestrator) ─────────────────────────

    async def _check_directive_status(self, inp: Dict[str, Any]) -> Any:
        """
        지시사항 진행 상태 종합 확인.
        task_history + get_all_service_status 통합 메타 도구.
        """
        project = inp.get("project", "")
        limit = min(inp.get("limit", 10), 50)

        results: Dict[str, Any] = {}

        # 1) task_history 조회
        try:
            task_result = await self._task_history({"project": project, "limit": limit})
            results["task_history"] = task_result
        except Exception as e:
            results["task_history_error"] = str(e)

        # 2) 전체 서비스 상태
        try:
            status_result = await self._get_all_service_status({"include_details": False})
            results["service_status"] = status_result
        except Exception as e:
            results["service_status_error"] = str(e)

        # 3) 요약 생성
        task_count = len(task_result) if isinstance(task_result, list) else 0
        results["summary"] = (
            f"최근 작업 {task_count}건 조회 완료. "
            f"서비스 상태 확인 완료."
        )

        return results

    async def _check_task_status(self, inp: Dict[str, Any]) -> Any:
        """활성/최근 작업 목록 조회 (Pipeline B/C)."""
        try:
            from app.core.db_pool import get_pool

            scope, session_id = _resolve_task_scope(inp)
            pool = get_pool()
            async with pool.acquire() as conn:
                if scope == "current_session" and session_id:
                    pc_rows = await conn.fetch(
                        """
                        SELECT job_id AS task_id, project, instruction AS title,
                               'pipeline_c' AS pipeline, phase, status, error_detail, created_at
                        FROM pipeline_jobs
                        WHERE chat_session_id = $1
                          AND (
                              status IN ('running','awaiting_approval','queued')
                              OR updated_at > NOW() - interval '1 hour'
                          )
                        ORDER BY created_at DESC LIMIT 10
                        """,
                        session_id,
                    )
                    pb_rows = []
                    pipeline_b_included = False
                else:
                    pc_rows = await conn.fetch(
                        """
                        SELECT job_id AS task_id, project, instruction AS title,
                               'pipeline_c' AS pipeline, phase, status, error_detail, created_at
                        FROM pipeline_jobs
                        WHERE status IN ('running','awaiting_approval','queued')
                           OR updated_at > NOW() - interval '1 hour'
                        ORDER BY created_at DESC LIMIT 10
                        """
                    )
                    pb_rows = await conn.fetch(
                        """
                        SELECT task_id, project, title,
                               'pipeline_b' AS pipeline, status AS phase, status, created_at
                        FROM directive_lifecycle
                        WHERE executor = 'autonomous_executor'
                          AND (status = 'in_progress' OR completed_at > NOW() - interval '1 hour')
                        ORDER BY created_at DESC LIMIT 10
                        """
                    )
                    pipeline_b_included = True
            tasks = []
            for r in list(pc_rows) + list(pb_rows):
                phase = r["phase"] or ""
                status = r["status"] or ""
                error_detail = ""
                try:
                    error_detail = r["error_detail"] or ""
                except (KeyError, IndexError):
                    error_detail = ""
                display_status = phase if phase in {
                    "no_changes", "dedup_blocked", "blocked_dependency",
                    "build_fail", "deploy_failed", "review_failed",
                    "review_hold", "auth_unavailable", "tool_timeout",
                } else (error_detail.split(":", 1)[0] if error_detail else status)
                if display_status not in {
                    "no_changes", "dedup_blocked", "blocked_dependency",
                    "build_fail", "deploy_failed", "review_failed",
                    "review_hold", "auth_unavailable", "tool_timeout",
                }:
                    display_status = status
                if display_status == "no_changes":
                    status_group = "complete"
                elif display_status in {"dedup_blocked", "blocked_dependency"}:
                    status_group = "blocked"
                elif display_status in {"build_fail", "deploy_failed", "review_failed", "review_hold", "auth_unavailable", "tool_timeout"}:
                    status_group = "action_required"
                elif status in {"running", "claimed", "queued"}:
                    status_group = "active"
                elif status in {"done", "approved", "rejected_done"}:
                    status_group = "complete"
                else:
                    status_group = "action_required" if status == "error" else "unknown"
                tasks.append({
                    "task_id": r["task_id"],
                    "project": r["project"] or "",
                    "title": (r["title"] or "")[:150],
                    "pipeline": r["pipeline"],
                    "phase": phase,
                    "status": status,
                    "display_status": display_status,
                    "status_group": status_group,
                    "error_detail": error_detail,
                })
            # stall 감지
            from app.services.task_logger import get_stalled_tasks
            stalled = get_stalled_tasks(300)
            return {
                "tasks": tasks,
                "stalled_tasks": stalled,
                "count": len(tasks),
                "scope": scope,
                "session_id": session_id or None,
                "pipeline_b_included": pipeline_b_included,
            }
        except Exception as e:
            return {"error": str(e)}

    async def _read_task_logs(self, inp: Dict[str, Any]) -> Any:
        """특정 작업의 최근 로그 조회."""
        task_id = inp.get("task_id", "")
        if not task_id:
            return {"error": "task_id 필수"}
        last_n = min(inp.get("last_n", 30), 100)
        log_type = inp.get("log_type", "")
        try:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as conn:
                if log_type:
                    rows = await conn.fetch(
                        "SELECT log_type, content, phase, created_at FROM task_logs "
                        "WHERE task_id = $1 AND log_type = $2 ORDER BY created_at DESC LIMIT $3",
                        task_id, log_type, last_n,
                    )
                else:
                    rows = await conn.fetch(
                        "SELECT log_type, content, phase, created_at FROM task_logs "
                        "WHERE task_id = $1 ORDER BY created_at DESC LIMIT $2",
                        task_id, last_n,
                    )
            logs = [
                {"type": r["log_type"], "content": r["content"], "phase": r["phase"] or "", "at": r["created_at"].isoformat()}
                for r in reversed(rows)
            ]
            return {"task_id": task_id, "logs": logs, "count": len(logs)}
        except Exception as e:
            return {"error": str(e)}

    async def _capture_screenshot(self, inp: Dict[str, Any]) -> Any:
        """URL 스크린샷 캡처 후 이미지 URL 반환."""
        url = inp.get("url", "")
        if not url:
            return {"error": "url 필수"}
        full_page = inp.get("full_page", False)
        browser_session_id = inp.get("browser_session_id", "")
        browser_work_key = inp.get("browser_work_key", "")
        from app.api.ceo_chat_tools import tool_capture_screenshot
        return await tool_capture_screenshot(
            url,
            full_page,
            browser_session_id=browser_session_id,
            browser_work_key=browser_work_key,
            browser_lane=str(inp.get("browser_lane") or ""),
            tenant_id=str(inp.get("tenant_id") or ""),
            close_on_complete=bool(inp.get("close_on_complete", True)),
        )

    async def _e2e_verify(self, inp: Dict[str, Any]) -> Any:
        """Run the integrated screen verification pipeline and persist its evidence."""
        from app.services.e2e_verify import run_e2e_verify

        return await run_e2e_verify(
            job_id=str(inp.get("job_id") or ""),
            project=str(inp.get("project") or ""),
            url=str(inp.get("url") or ""),
            tenant_id=str(inp.get("tenant_id") or ""),
            selectors=[str(item) for item in (inp.get("selectors") or []) if str(item)],
            browser_session_id=str(inp.get("browser_session_id") or ""),
            browser_work_key=str(inp.get("browser_work_key") or ""),
            full_page=bool(inp.get("full_page", False)),
        )

    async def _terminate_task(self, inp: Dict[str, Any]) -> Any:
        """스톨된 작업을 강제 종료. AADS 로컬 러너는 PID 트리 종료, 원격 러너는 DB 표시 후 러너 자기 종료, Pipeline B는 DB 상태 변경."""
        task_id = inp.get("task_id", "")
        reason = inp.get("reason", "AI 판단에 의한 강제 종료")
        if not task_id:
            return {"error": "task_id 필수"}
        try:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as conn:
                # Pipeline Runner (pipeline_jobs)
                row = await conn.fetchrow(
                    "SELECT job_id, status, phase, project, runner_pid FROM pipeline_jobs WHERE job_id = $1",
                    task_id,
                )
                if row:
                    pid_cleanup = None
                    runner_pid = row["runner_pid"]
                    if row["project"] == "AADS" and runner_pid and _local_pid_alive(runner_pid):
                        pid_cleanup = _terminate_local_process_tree(runner_pid)
                        await conn.execute(
                            "UPDATE pipeline_jobs SET runner_pid=NULL, "
                            "review_feedback=COALESCE(review_feedback,'')||$2, updated_at=now() WHERE job_id=$1",
                            task_id, f"\n[terminate_task] stale local runner_pid={runner_pid} cleanup={pid_cleanup}",
                        )
                    if row["status"] in ("done", "error", "rejected", "rejected_done", "cancelled"):
                        result = {"task_id": task_id, "result": "already_finished", "status": row["status"]}
                        if pid_cleanup is not None:
                            result["process_cleanup"] = pid_cleanup
                        return result
                    # 원격 러너는 이 서버가 PID 를 죽일 수 없다. runner_pid 는 감사·추적용으로 보존하고,
                    # 러너가 get_job_status 폴링(≤15초)에서 status != running 을 보고 스스로 종료한다.
                    is_remote_runner = row["project"] != "AADS"
                    await conn.execute(
                        "UPDATE pipeline_jobs SET status='cancelled', phase='cancelled', error_detail=$3, "
                        + ("" if is_remote_runner else "runner_pid=NULL, ")
                        + "review_feedback=COALESCE(review_feedback,'')||$2, updated_at=now() WHERE job_id=$1",
                        task_id, f" | 강제종료: {reason}", f"terminated: {str(reason)[:200]}",
                    )
                    # 강제 종료도 durable 종료 write 다 — 목표 링크를 함께 재조정한다.
                    # (이전에는 terminate 후에도 goal_task_links 가 queued 로 남았다)
                    try:
                        from app.services.pipeline_runner_service import _reconcile_job_goal_links
                        await _reconcile_job_goal_links(task_id)
                    except Exception as _gerr:  # noqa: BLE001 — 종료 자체를 막지 않는다
                        logger.warning("terminate_goal_reconcile_failed task=%s: %s", task_id, _gerr)
                    from app.services.task_logger import emit_task_log, emit_task_completed
                    asyncio.create_task(emit_task_log(task_id, "error", f"강제 종료: {reason}", phase="terminated"))
                    asyncio.create_task(emit_task_completed(task_id, "cancelled"))
                    if is_remote_runner:
                        result = {
                            "task_id": task_id,
                            "result": "db_marked_error",
                            "pipeline": "C",
                            "project": row["project"],
                            "runner_pid": runner_pid,
                            "remote_process_killed": False,
                            "message": "DB 종료 표시 완료, 원격 러너는 다음 상태 확인(≤15초)에서 자기 종료 (DB 조회가 멈추면 조회 한도 10초만큼 늦어질 수 있음)",
                        }
                        return result
                    result = {"task_id": task_id, "result": "terminated", "pipeline": "C", "project": row["project"]}
                    if pid_cleanup is not None:
                        result["process_cleanup"] = pid_cleanup
                    return result

                # Pipeline B (directive_lifecycle) — id is INTEGER
                try:
                    _int_id = int(task_id)
                except (ValueError, TypeError):
                    _int_id = None
                row2 = None
                if _int_id is not None:
                    row2 = await conn.fetchrow(
                        "SELECT id, status, project FROM directive_lifecycle WHERE id = $1",
                        _int_id,
                    )
                if row2:
                    if row2["status"] in ("done", "error", "failed"):
                        return {"task_id": task_id, "result": "already_finished", "status": row2["status"]}
                    await conn.execute(
                        "UPDATE directive_lifecycle SET status='error', "
                        "result=COALESCE(result,'')||$2, updated_at=now() WHERE id=$1",
                        _int_id, f" | 강제종료: {reason}",
                    )
                    from app.services.task_logger import emit_task_log, emit_task_completed
                    asyncio.create_task(emit_task_log(task_id, "error", f"강제 종료: {reason}", phase="terminated"))
                    asyncio.create_task(emit_task_completed(task_id, "error"))
                    return {"task_id": task_id, "result": "terminated", "pipeline": "B", "project": row2["project"] or "AADS"}

                return {"error": f"task_id '{task_id}' not found in pipeline_jobs or directive_lifecycle"}
        except Exception as e:
            return {"error": str(e)}

    async def _query_timeline(self, inp: Dict[str, Any]) -> Any:
        """F12: 프로젝트별 시간순 이력 조회."""
        from app.api.ceo_chat_tools import tool_query_timeline
        return await tool_query_timeline(
            project=inp.get("project", ""),
            period=inp.get("period", "7d"),
            category=inp.get("category", ""),
            limit=min(int(inp.get("limit", 20) or 20), 50),
        )

    async def _recall_tool_result(self, inp: Dict[str, Any]) -> Any:
        """F5: 과거 도구 실행 결과 검색."""
        from app.api.ceo_chat_tools import tool_recall_tool_result
        return await tool_recall_tool_result(
            tool_name=inp.get("tool_name", ""),
            keyword=inp.get("keyword", ""),
            limit=min(int(inp.get("limit", 5) or 5), 20),
        )

    async def _tool_metrics(self, inp: Dict[str, Any]) -> Any:
        """도구 사용 통계 조회 (호출 수, 실패율, 지연시간)."""
        period = str(inp.get("period", "24h") or "24h").strip().lower()
        tool_name = str(inp.get("tool_name", "") or "").strip()

        interval_map = {
            "24h": timedelta(hours=24),
            "7d": timedelta(days=7),
            "30d": timedelta(days=30),
        }
        interval_value = interval_map.get(period)
        if not interval_value:
            return {"error": "period must be one of: 24h, 7d, 30d"}

        try:
            from app.core.db_pool import get_pool

            pool = get_pool()
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT
                        tool_name,
                        COUNT(*) AS total_calls,
                        COUNT(*) FILTER (WHERE success = false) AS failed_calls,
                        AVG(latency_ms) AS avg_latency_ms,
                        PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_latency_ms
                    FROM tool_results_archive
                    WHERE created_at >= NOW() - ($1::interval)
                      AND ($2::text = '' OR tool_name = $2)
                    GROUP BY tool_name
                    ORDER BY total_calls DESC, tool_name ASC
                    """,
                    interval_value,
                    tool_name,
                )
        except Exception as e:
            return {"error": str(e)}

        metrics = []
        total_calls = 0
        total_failed = 0
        for row in rows:
            calls = int(row["total_calls"] or 0)
            failed = int(row["failed_calls"] or 0)
            failure_rate_pct = round((failed * 100.0 / calls), 2) if calls > 0 else 0.0
            avg_latency_ms = round(float(row["avg_latency_ms"]), 2) if row["avg_latency_ms"] is not None else None
            p95_latency_ms = round(float(row["p95_latency_ms"]), 2) if row["p95_latency_ms"] is not None else None

            metrics.append(
                {
                    "tool_name": row["tool_name"],
                    "calls": calls,
                    "failed_calls": failed,
                    "failure_rate_pct": failure_rate_pct,
                    "avg_latency_ms": avg_latency_ms,
                    "p95_latency_ms": p95_latency_ms,
                }
            )
            total_calls += calls
            total_failed += failed

        slowest_tools_top3 = sorted(
            [item for item in metrics if item["p95_latency_ms"] is not None],
            key=lambda item: float(item["p95_latency_ms"]),
            reverse=True,
        )[:3]

        total_failure_rate_pct = round((total_failed * 100.0 / total_calls), 2) if total_calls > 0 else 0.0
        return {
            "period": period,
            "tool_name": tool_name or None,
            "summary": {
                "total_calls": total_calls,
                "failed_calls": total_failed,
                "failure_rate_pct": total_failure_rate_pct,
                "slowest_tools_top3": slowest_tools_top3,
            },
            "metrics": metrics,
        }

    async def _llm_response_metrics(self, inp: Dict[str, Any]) -> Any:
        """채팅/백그라운드 LLM/Claude·Codex CLI 응답속도 통합 조회."""
        try:
            hours = int(inp.get("hours", 24) or 24)
        except (TypeError, ValueError):
            hours = 24
        hours = max(1, min(hours, 168))
        model = str(inp.get("model", "") or "").strip()
        from app.services.llm_response_metrics import get_llm_response_metrics

        return await get_llm_response_metrics(hours=hours, model=model)

    # ── tool_layer_audit 헬퍼 ────────────────────────────────────────────────

    def _get_dispatch_tool_names(self) -> set[str]:
        try:
            source = inspect.getsource(self._dispatch)
        except Exception as e:
            logger.warning("tool_layer_audit_dispatch_source_error: %s", e)
            return set()
        pattern = r'^\s*"([^"]+)":\s*self\._[A-Za-z0-9_]+'
        return {m.group(1) for m in re.finditer(pattern, source, re.MULTILINE)}

    def _get_mcp_tool_names(self) -> set[str]:
        try:
            from app.api import ceo_chat_tools
        except Exception as e:
            logger.warning("tool_layer_audit_mcp_import_error: %s", e)
            return set()
        tool_defs = getattr(ceo_chat_tools, "CEO_CHAT_TOOLS", None)
        if not tool_defs:
            tool_defs = getattr(ceo_chat_tools, "TOOL_DEFINITIONS", [])
        names: set[str] = set()
        for item in tool_defs or []:
            name = ""
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
            elif isinstance(item, str):
                name = item.strip()
            else:
                name = str(getattr(item, "name", "") or "").strip()
            if name:
                names.add(name)
        return names

    async def _tool_layer_audit(self, inp: Dict[str, Any]) -> Any:
        """MCP/Registry/Executor 3-Layer 도구 정합성 검사."""
        fix = bool(inp.get("fix", False))
        if self._registry is None:
            from app.services.tool_registry import ToolRegistry
            self._registry = ToolRegistry()
        registry_tools = set(self._registry.get_all_tools().keys())
        executor_tools = self._get_dispatch_tool_names()
        mcp_tools = self._get_mcp_tool_names()
        registry_only = sorted(registry_tools - executor_tools)
        executor_only = sorted(executor_tools - registry_tools)
        mcp_only = sorted(mcp_tools - (registry_tools | executor_tools))
        not_in_mcp = sorted((registry_tools | executor_tools) - mcp_tools)
        all_aligned = not registry_only and not executor_only and not mcp_only
        if fix:
            logger.info("tool_layer_audit_fix_requested: registry_only=%s executor_only=%s mcp_only=%s", registry_only, executor_only, mcp_only)
        return {
            "all_aligned": all_aligned,
            "total_registry": len(registry_tools),
            "total_executor": len(executor_tools),
            "total_mcp": len(mcp_tools),
            "registry_only": registry_only,
            "executor_only": executor_only,
            "mcp_only": mcp_only,
            "not_in_mcp": not_in_mcp,
            "fix": fix,
            "fix_applied": False,
        }

    # ── db_safe_write ────────────────────────────────────────────────────────

    async def _db_safe_write(self, inp: Dict[str, Any]) -> Any:
        """DB 쓰기 안전 실행 (트랜잭션 강제, 사전/사후 카운트 검증, dry-run).

        - project 생략/AADS 는 AADS DB. GO100/KIS 는 차단(14번 쓰기는 14번에서 직접)한다.
          지원 외 project 는 차단하며 AADS 로 폴백하지 않는다. 반환에 쓴 DB(project)를 싣는다.
        - 단일 INSERT/UPDATE/DELETE 만 받는다. 다중 문장·트랜잭션 제어는 DB 연결 전에
          거부한다(P1-B, db_write_sql_guard). dry_run 도 같은 검사를 거친다.
        - saas_users/tenant_memberships/tenants 를 건드리는 쓰기는 같은 트랜잭션 안에서
          Vault 참조 로그인 경로 보호 판정을 받는다(P1-A, vault_cleanup_guard).
          위반이면 전체 롤백 — 부분 성공 없음. dry_run 은 같은 판정 후 롤백한다.
        """
        from app.services.db_write_sql_guard import (
            IndirectWriteBlocked, SqlGuardError, validate_single_write, enforce_chat_goal_registration,
        )
        from app.services.vault_cleanup_guard import (
            VaultLoginProtected, assert_target_not_view, references_login_tables,
            target_unresolved,
        )

        raw_project = inp.get("project")
        resolved_project, project_error = _resolve_db_safe_write_project(raw_project)
        if project_error:
            return {"error": project_error, "blocked": True, "project": raw_project}

        def _tag(result: Dict[str, Any]) -> Dict[str, Any]:
            result["project"] = resolved_project
            return result

        sql = str(inp.get("sql", "") or "").strip()
        params_raw = inp.get("params") or []
        dry_run = bool(inp.get("dry_run", False))
        if not sql:
            return _tag({"error": "sql 파라미터 필수"})
        sql_upper = sql.upper().strip()
        for kw in ("DROP ", "TRUNCATE ", "ALTER ", "CREATE DATABASE", "DROP DATABASE"):
            if kw in sql_upper:
                return _tag({"error": f"차단된 명령: {kw.strip()}"})
        if not any(sql_upper.startswith(k) for k in ("INSERT", "UPDATE", "DELETE")):
            try:
                validate_single_write(sql)
            except IndirectWriteBlocked as exc:
                return _tag({"error": f"SQL 차단: {exc}", "blocked": True, "dry_run": dry_run})
            except SqlGuardError:
                pass
            return _tag({"error": "INSERT/UPDATE/DELETE만 허용"})
        try:
            statement = validate_single_write(sql)
            enforce_chat_goal_registration(statement, chat_session=bool(_resolve_bound_chat_session_id()),
                                           project=resolved_project)
        except SqlGuardError as exc:
            return _tag({"error": f"SQL 차단: {exc}", "blocked": True, "dry_run": dry_run})
        if not isinstance(params_raw, list):
            return _tag({"error": "params 는 배열이어야 함", "blocked": True, "dry_run": dry_run})
        table_name = ""
        if sql_upper.startswith("INSERT"):
            parts = sql_upper.split("INTO", 1)
            if len(parts) > 1:
                table_name = parts[1].strip().split()[0].strip("(").lower()
        elif sql_upper.startswith("UPDATE"):
            table_name = sql_upper.split()[1].strip().lower()
        elif sql_upper.startswith("DELETE"):
            parts = sql_upper.split("FROM", 1)
            if len(parts) > 1:
                table_name = parts[1].strip().split()[0].lower()
        if table_name and not re.match(r'^[a-z_][a-z0-9_.]*$', table_name):
            table_name = ""
        try:
            async with _db_safe_write_conn(resolved_project) as conn:
                try:
                    await assert_target_not_view(conn, statement.target)
                except VaultLoginProtected as exc:
                    return _tag({"error": str(exc), "blocked": True, "dry_run": dry_run, "vault_guard": True})
                # 대상 테이블을 확정 못 한 쓰기는 이름 검사가 빗나갈 수 있으니 보호 검사를 강제한다.
                if references_login_tables(statement.words + statement.literals) or target_unresolved(statement.target):
                    return _tag(await self._db_safe_write_vault_guarded(
                        conn, sql, params_raw, dry_run, table_name,
                    ))
                pre_count = None
                if table_name:
                    try:
                        row = await conn.fetchrow(f'SELECT COUNT(*) AS cnt FROM "{table_name}"')
                        pre_count = int(row["cnt"]) if row else None
                    except Exception:
                        pass
                if dry_run:
                    return _tag({"dry_run": True, "sql": sql[:500], "table": table_name, "pre_count": pre_count, "message": "dry_run — 실행하지 않음"})
                async with conn.transaction():
                    from app.services.goal_status_provenance import set_goal_status_provenance
                    await set_goal_status_provenance(conn, "db_safe_write")
                    result = await _execute_single_statement(conn, sql, params_raw)
                post_count = None
                if table_name:
                    try:
                        row = await conn.fetchrow(f'SELECT COUNT(*) AS cnt FROM "{table_name}"')
                        post_count = int(row["cnt"]) if row else None
                    except Exception:
                        pass
                return _tag({
                    "success": True,
                    "result": str(result),
                    "table": table_name,
                    "pre_count": pre_count,
                    "post_count": post_count,
                    "diff": (post_count - pre_count) if pre_count is not None and post_count is not None else None,
                })
        except Exception as e:
            return _tag({"error": str(e), "sql": sql[:200]})

    async def _db_safe_write_vault_guarded(
        self, conn: Any, sql: str, params: list, dry_run: bool, table_name: str,
    ) -> Dict[str, Any]:
        """보호 테이블 쓰기: 스냅샷 → 실행 → 재조회 → 판정. 위반·실패는 전체 롤백."""
        from app.services.vault_cleanup_guard import (
            VaultGuardUnavailable, VaultLoginProtected, assert_login_preserved,
            protected_login_snapshot, reload_snapshot,
        )

        base = {"table": table_name, "dry_run": dry_run, "vault_guard": True}
        try:
            async with conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '5s'")
                from app.services.goal_status_provenance import set_goal_status_provenance
                await set_goal_status_provenance(conn, "db_safe_write")
                before = await protected_login_snapshot(conn)
                result = await _execute_single_statement(conn, sql, params)
                after = await reload_snapshot(conn, before)
                assert_login_preserved(before, after)
                if dry_run:
                    raise _GuardedDryRunRollback(str(result), len(before.users))
        except _GuardedDryRunRollback as rollback:
            return {
                **base, "success": True, "result": rollback.result,
                "vault_protected_accounts": rollback.protected_count,
                "message": "dry_run — 실제 실행과 같은 보호 판정 후 롤백됨",
            }
        except VaultGuardUnavailable as exc:
            return {**base, "success": False, "blocked": True, "error": str(exc),
                    "message": "보호 대상 확정 실패(fail closed) — 트랜잭션 롤백됨"}
        except VaultLoginProtected as exc:
            return {**base, "success": False, "blocked": True, "error": str(exc),
                    "message": "트랜잭션 전체 롤백됨"}
        except Exception as exc:
            return {**base, "success": False, "error": f"DB 오류: {str(exc)[:200]}",
                    "message": "트랜잭션 롤백됨", "sql": sql[:200]}
        return {**base, "success": True, "result": str(result),
                "vault_protected_accounts": len(before.users)}

    # ── notify_channel ───────────────────────────────────────────────────────

    async def _notify_channel(self, inp: Dict[str, Any]) -> Any:
        """다중 채널 알림 통합 (텔레그램/슬랙 + 중복방지)."""
        import time as _time
        message = str(inp.get("message", "") or "").strip()
        channel = str(inp.get("channel", "telegram") or "telegram").strip().lower()
        level = str(inp.get("level", "info") or "info").strip().lower()
        dedup_key = str(inp.get("dedup_key", "") or "").strip()
        if not message:
            return {"error": "message 파라미터 필수"}
        if channel not in ("telegram", "slack", "all"):
            return {"error": "channel은 telegram/slack/all 중 하나"}
        msg_hash = dedup_key or hashlib.sha256(f"{channel}:{message[:200]}".encode()).hexdigest()[:16]
        cache_key = f"notify_dedup:{msg_hash}"
        if not hasattr(self, '_notify_dedup_cache'):
            self._notify_dedup_cache: dict[str, float] = {}
        now = _time.time()
        self._notify_dedup_cache = {k: v for k, v in self._notify_dedup_cache.items() if now - v < 300}
        if cache_key in self._notify_dedup_cache:
            return {"skipped": True, "reason": "dedup — 5분 이내 동일 메시지", "dedup_key": msg_hash}
        prefix = {"info": "ℹ️", "warn": "⚠️", "error": "🔴", "success": "✅"}.get(level, "")
        formatted = f"{prefix} {message}" if prefix else message
        results = {}
        if channel in ("telegram", "all"):
            try:
                tg_result = await self._send_telegram({"message": formatted})
                if isinstance(tg_result, dict):
                    results["telegram"] = {"success": False, **tg_result}
                else:
                    results["telegram"] = {"success": True, "result": str(tg_result)[:200]}
            except Exception as e:
                results["telegram"] = {"success": False, "error": str(e)}
        if channel in ("slack", "all"):
            results["slack"] = {"success": False, "error": "슬랙 미구현"}
        self._notify_dedup_cache[cache_key] = now
        sent = any(r["success"] for r in results.values())
        response = {"sent": sent, "channel": channel, "level": level, "dedup_key": msg_hash, "results": results}
        reason = results.get("telegram", {}).get("reason")
        if not sent and reason:
            response["reason"] = reason
        return response

    async def _query_decision_graph(self, inp: Dict[str, Any]) -> Any:
        """C4: 결정 의존관계 그래프 탐색."""
        from app.api.ceo_chat_tools import tool_query_decision_graph
        return await tool_query_decision_graph(
            subject=inp.get("subject", ""),
            fact_id=inp.get("fact_id", ""),
            max_depth=min(int(inp.get("max_depth", 3) or 3), 3),
        )

    # ── AADS-195 Phase 3: PC Agent 도구 ──────────────────────────────────

    async def _pc_execute(self, inp: Dict[str, Any]) -> Any:
        """PC Agent에 명령 전송 및 결과 수신."""
        from app.services.pc_agent_manager import pc_agent_manager

        def _as_bool(value: Any, default: bool) -> bool:
            if isinstance(value, bool):
                return value
            if value is None:
                return default
            return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}

        agent_id = str(inp.get("agent_id", "") or "").strip()
        command_type = str(inp.get("command_type", "") or "").strip()
        params = inp.get("params", {})
        if not command_type:
            return {"error": "command_type 필수 (shell, cmd, powershell, screenshot, file_list, process_list, file_read, file_write, file_upload, file_download, kakao_send, kakao_read, system_info, app_launch)"}

        if params is None:
            params = {}
        if not isinstance(params, dict):
            return {"error": "params는 object여야 합니다."}

        route_kwargs = {
            "command_type": command_type,
            "params": params,
            "agent_id": agent_id,
            "job_type": str(inp.get("job_type", "general") or "general"),
            "required_capabilities": inp.get("required_capabilities") if isinstance(inp.get("required_capabilities"), list) else [],
            "queue_if_busy": _as_bool(inp.get("queue_if_busy", True), default=True),
            "wait_for_turn": _as_bool(inp.get("wait_for_turn", True), default=True),
            "queue_wait_timeout_seconds": float(inp.get("queue_wait_timeout_seconds", 120.0) or 120.0),
            "lease_ttl_seconds": int(inp.get("lease_ttl_seconds", 180) or 180),
            "command_timeout_seconds": float(inp.get("timeout", inp.get("command_timeout_seconds", 120.0)) or 120.0),
        }
        routed = await pc_agent_manager.execute_routed_command(**route_kwargs)
        if (
            isinstance(routed, dict)
            and routed.get("status") == "error"
            and str(routed.get("error_code") or "") in _PC_ROUTE_FALLBACK_ERROR_CODES
            and pc_agent_manager.online_agents_count() == 0
        ):
            forwarded = await _route_pc_command_via_api(route_kwargs)
            if forwarded is not None:
                return forwarded
        return routed

    async def _pc_list_agents(self, inp: Dict[str, Any]) -> Any:
        """연결된 PC Agent 목록 조회."""
        from app.services.pc_agent_manager import pc_agent_manager

        statuses = pc_agent_manager.list_agent_statuses()
        backend_source = "local"
        if not statuses:
            statuses, errors, reached = await _fetch_pc_agent_statuses_from_api_detailed()
            if statuses:
                backend_source = "api_fallback"
            elif not reached:
                logger.warning("pc_list_agents API fallback failed for all candidates: %s", errors)
                return {
                    "agents": [],
                    "count": 0,
                    "online_count": None,
                    "status": "unavailable",
                    "backend_source": "unavailable",
                    "message": "PC Agent 목록을 조회하지 못했습니다(0대 아님). 원인: "
                    + ("; ".join(errors) if errors else "알 수 없음"),
                    "errors": errors,
                }
            else:
                backend_source = "api_empty"
        if not statuses:
            return {
                "agents": [],
                "count": 0,
                "online_count": 0,
                "backend_source": backend_source,
                "message": "연결된 PC Agent가 없습니다.",
            }
        return {
            "agents": statuses,
            "count": len(statuses),
            "online_count": sum(1 for item in statuses if str(item.get("status") or "") == "online"),
            "backend_source": backend_source,
        }

    async def _device_execute(self, inp: Dict[str, Any]) -> Any:
        """통합 디바이스(PC/Android/iOS) 명령 실행."""
        from app.services.device_manager import device_manager
        from app.services.pc_agent_manager import pc_agent_manager

        def _as_bool(value: Any, default: bool) -> bool:
            if isinstance(value, bool):
                return value
            if value is None:
                return default
            return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}

        agent_id = str(inp.get("agent_id", "") or "").strip()
        command_type = str(inp.get("command_type", "") or "").strip()
        params = inp.get("params", {})
        timeout = float(inp.get("timeout", 30))
        normalized_command_type = command_type.lower().replace("-", "_")
        target_device = device_manager.get_device(agent_id) if agent_id else None
        pc_command_types = {
            "shell",
            "cmd",
            "powershell",
            "screenshot",
            "system_info",
            "process_list",
            "file_list",
            "file_read",
            "file_write",
            "file_upload",
            "file_download",
            "app_launch",
        }

        if not command_type:
            return {"error": "command_type 필수"}
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return {"error": "params는 object여야 합니다."}

        if target_device is None and normalized_command_type in pc_command_types:
            route_kwargs = {
                "command_type": command_type,
                "params": params,
                "agent_id": agent_id,
                "job_type": str(inp.get("job_type", "general") or "general"),
                "required_capabilities": inp.get("required_capabilities") if isinstance(inp.get("required_capabilities"), list) else [],
                "queue_if_busy": _as_bool(inp.get("queue_if_busy", True), default=True),
                "wait_for_turn": _as_bool(inp.get("wait_for_turn", True), default=True),
                "queue_wait_timeout_seconds": float(inp.get("queue_wait_timeout_seconds", 120.0) or 120.0),
                "lease_ttl_seconds": int(inp.get("lease_ttl_seconds", 180) or 180),
                "command_timeout_seconds": float(inp.get("command_timeout_seconds", timeout) or timeout),
            }
            pc_result = await pc_agent_manager.execute_routed_command(**route_kwargs)
            if (
                isinstance(pc_result, dict)
                and pc_result.get("status") == "error"
                and str(pc_result.get("error_code") or "") in _PC_ROUTE_FALLBACK_ERROR_CODES
                and pc_agent_manager.online_agents_count() == 0
            ):
                forwarded = await _route_pc_command_via_api(route_kwargs)
                if forwarded is not None:
                    return forwarded
            if pc_result.get("status") != "error" or pc_agent_manager.online_agents_count() > 0 or agent_id:
                return pc_result

        try:
            result = await device_manager.send_command(
                agent_id, command_type, params, timeout=timeout
            )
            return result.model_dump(mode="json")
        except Exception as e:
            return {"error": str(e)}

    async def _device_list(self, inp: Dict[str, Any]) -> Any:
        """연결된 디바이스(PC Agent + Android/iOS) 목록 조회."""
        from app.services.device_manager import device_manager
        from app.services.pc_agent_manager import pc_agent_manager

        device_type = inp.get("device_type")
        devices: list[dict] = list(device_manager.get_devices(device_type))

        # Include PC agents from pc_agent_manager when not filtering or filtering by "pc".
        # pc_agent_manager is separate from device_manager (Android/iOS SDK path).
        if not device_type or str(device_type).lower() == "pc":
            pc_statuses = pc_agent_manager.list_agent_statuses()
            if not pc_statuses:
                pc_statuses = await _fetch_pc_agent_statuses_from_api()
            known_agent_ids = {
                str(device.get("agent_id") or "")
                for device in devices
                if isinstance(device, dict)
            }
            for status in pc_statuses:
                if str(status.get("agent_id") or "") in known_agent_ids:
                    continue
                devices.append({
                    "agent_id": status["agent_id"],
                    "device_type": "pc",
                    "hostname": status.get("hostname", ""),
                    "os_info": status.get("os_info", ""),
                    "capabilities": status.get("capabilities", []),
                    "status": status.get("status", "unknown"),
                    "connected_at": status.get("connected_at"),
                    "last_seen": status.get("last_seen"),
                    "heartbeat_age_seconds": status.get("heartbeat_age_seconds"),
                })

        if not devices:
            return {"devices": [], "message": "연결된 디바이스가 없습니다."}
        return {"devices": devices, "count": len(devices)}

    async def _device_command(self, inp: Dict[str, Any]) -> Any:
        """Android 통합 device_command 실행."""
        from app.services.pc_agent_manager import pc_agent_manager

        device_id = str(inp.get("device_id", "") or "").strip()
        command = str(inp.get("command", "") or "").strip()
        args = inp.get("args", {})

        if args is None:
            args = {}
        if not isinstance(args, dict):
            return {"status": "error", "error": "args는 object여야 합니다."}

        return await pc_agent_manager.execute_device_command(
            device_id=device_id,
            command=command,
            args=args,
        )

    async def _delegate_to_agent(self, inp: Dict[str, Any]) -> Any:
        """
        복잡한 다단계 작업을 AutonomousExecutor에 위임.
        실제 실행 후 결과를 directive_lifecycle에 저장.
        """
        import asyncio
        import uuid

        task = inp.get("task", "")
        project = inp.get("project", "AADS")
        agent_model = inp.get("model", "claude-sonnet")  # AI가 작업 복잡도에 따라 선택

        if not task:
            return {"error": "task 필수 — 위임할 작업 설명을 입력하세요"}

        task_id = f"agent-{uuid.uuid4().hex[:8]}"

        # 1) directive_lifecycle에 작업 등록
        try:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO directive_lifecycle
                        (task_id, project, title, content, executor, status, priority, created_at, queued_at)
                    VALUES ($1, $2, $3, $4, 'autonomous_executor', 'in_progress', 'P2-NORMAL', NOW(), NOW())
                    """,
                    task_id, project,
                    f"[Agent] {task[:100]}",
                    task,
                )
        except Exception as e:
            logger.error(f"delegate_to_agent DB insert failed: {e}")
            return {"error": f"DB 등록 실패: {e}"}

        # 2) AutonomousExecutor로 실제 실행 (백그라운드 task)
        # ContextVar를 명시적으로 캡처 (background task 생성 전)
        _captured_session_id = current_chat_session_id.get("")
        if not _captured_session_id:
            # Pipeline Runner와 동일한 폴백: 프로젝트 워크스페이스의 최근 세션 조회
            try:
                from app.services.pipeline_runner_service import _find_recent_session
                _captured_session_id = await _find_recent_session(project)
                logger.warning(
                    f"pipeline_b_session_fallback: project={project} "
                    f"fallback_session_id={_captured_session_id[:8] if _captured_session_id else '(none)'}"
                )
            except Exception as _fb_err:
                logger.error(f"pipeline_b_session_fallback_error: project={project} err={_fb_err}")
        logger.info(f"delegate_to_agent: task_id={task_id} captured_session_id={_captured_session_id[:8] if _captured_session_id else '(empty)'}")

        async def _run_agent_task():
            import json as _json
            result_text = ""
            error_text = ""
            total_cost = 0.0  # M2: 비용 추적
            session_id = _captured_session_id  # C7: ContextVar 캡처값을 함수 최상단에서 바인딩
            # 내부 폴백: 외부 캡처가 실패했을 경우 백그라운드 task 내에서 재시도
            if not session_id:
                try:
                    from app.services.pipeline_runner_service import _find_recent_session
                    session_id = await _find_recent_session(project)
                    logger.warning(
                        f"delegate_to_agent_inner_fallback: project={project} "
                        f"session_id={session_id[:8] if session_id else '(none)'}"
                    )
                except Exception as _ifb_err:
                    logger.error(f"delegate_to_agent_inner_fallback_error: {_ifb_err}")
            try:
                from app.services.autonomous_executor import AutonomousExecutor
                from app.services.tool_registry import ToolRegistry

                _agent_max_iter = int(os.environ.get("AGENT_MAX_ITERATIONS", "60"))
                executor = AutonomousExecutor(max_iterations=_agent_max_iter, cost_limit=10.0)
                registry = ToolRegistry()
                tools = registry.get_tools("all")
                messages = [{"role": "user", "content": task}]
                system_prompt = (
                    f"당신은 AADS 자율 에이전트입니다. 프로젝트: {project}.\n"
                    f"주어진 작업을 도구를 활용하여 완료하세요. 완료 후 결과를 명확하게 요약하세요."
                )

                # 작업 시작 이벤트
                try:
                    from app.services.task_logger import emit_task_started
                    await emit_task_started(task_id, project, task[:100], "pipeline_b", session_id)
                except Exception:
                    pass

                async for sse_event in executor.execute_task(
                    task_description=task,
                    tools=tools,
                    messages=messages,
                    model=agent_model,
                    system_prompt=system_prompt,
                    task_id=task_id,
                ):
                    try:
                        data = _json.loads(sse_event.replace("data: ", "").strip())
                        if data.get("type") == "complete":
                            result_text = data.get("content", "")[:5000]
                            total_cost = data.get("total_cost", 0.0)
                        elif data.get("type") == "error":
                            error_text = data.get("content", "")
                        elif data.get("type") == "delta":
                            result_text += data.get("content", "")
                    except (_json.JSONDecodeError, AttributeError):
                        pass

                if len(result_text) > 5000:
                    result_text = result_text[-5000:]

            except Exception as e:
                error_text = str(e)
                logger.error(f"delegate_to_agent execution failed task={task_id}: {e}")

            # 3) DB 결과 업데이트
            try:
                from app.core.db_pool import get_pool
                pool = get_pool()
                async with pool.acquire() as conn:
                    if error_text:
                        await conn.execute(
                            """
                            UPDATE directive_lifecycle
                            SET status = 'failed', error_detail = $2,
                                total_cost = $4,
                                completed_at = NOW(), started_at = COALESCE(started_at, NOW())
                            WHERE task_id = $1 AND project = $3
                            """,
                            task_id, error_text[:2000], project, total_cost,
                        )
                    else:
                        await conn.execute(
                            """
                            UPDATE directive_lifecycle
                            SET status = 'completed',
                                validation_result = $2::jsonb,
                                total_cost = $4,
                                completed_at = NOW(), started_at = COALESCE(started_at, NOW())
                            WHERE task_id = $1 AND project = $3
                            """,
                            task_id,
                            _json.dumps({"result": result_text[:3000], "task_id": task_id, "cost": total_cost}, ensure_ascii=False),
                            project, total_cost,
                        )
            except Exception as db_err:
                logger.error(f"delegate_to_agent DB update failed task={task_id}: {db_err}")

            # M3: 전체 결과를 양 슬롯이 공유하는 영속 artifact 파일로 저장.
            # /tmp는 슬롯 교체·컨테이너 재생성 후 사라져 과거 채팅 링크를 깨뜨린다.
            artifact_path = ""
            artifact_url = ""
            if result_text and len(result_text) > 1500:
                try:
                    import pathlib
                    from urllib.parse import quote as _url_quote

                    artifact_dir = pathlib.Path(
                        os.getenv("AADS_AGENT_ARTIFACT_DIR", "/app/app/static/exports/agent-results")
                    )
                    artifact_dir.mkdir(parents=True, exist_ok=True)
                    artifact_file = artifact_dir / f"{task_id}.txt"
                    artifact_file.write_text(result_text, encoding="utf-8")
                    artifact_path = str(artifact_file)
                    artifact_url = (
                        "/api/v1/files/download?path="
                        f"{_url_quote(artifact_path, safe='')}&inline=1"
                    )
                    logger.info(f"delegate_to_agent artifact saved: {artifact_path} ({len(result_text)}자)")
                except Exception as art_err:
                    logger.warning(f"delegate_to_agent artifact save failed: {art_err}")

            # 4) 채팅방에 결과 보고 (캡처된 session_id 사용)
            logger.info(f"delegate_to_agent_chat_report: task_id={task_id} session_id={session_id[:8] if session_id else '(none)'} has_error={bool(error_text)}")
            try:
                if session_id:
                    from app.core.db_pool import get_pool
                    pool = get_pool()
                    status_emoji = "❌" if error_text else "✅"
                    cost_str = f" | 비용: ${total_cost:.4f}" if total_cost > 0 else ""
                    msg = (
                        f"{status_emoji} **[Agent 작업 완료]** `{task_id}`{cost_str}\n"
                        f"프로젝트: **{project}**\n"
                        f"작업: {task[:200]}\n\n"
                    )
                    if error_text:
                        msg += f"**오류:** {error_text[:500]}"
                    else:
                        msg += f"**결과:**\n{result_text[:1500]}"
                        if artifact_path:
                            msg += (
                                f"\n\n📄 전체 결과: "
                                f"[{pathlib.Path(artifact_path).name}]({artifact_url}) "
                                f"({len(result_text)}자)"
                            )

                    async with pool.acquire() as conn:
                        async with conn.transaction():
                            await conn.execute(
                                """
                                INSERT INTO chat_messages
                                    (session_id, role, content, intent, cost,
                                     tokens_in, tokens_out, attachments, sources, tools_called)
                                VALUES ($1::uuid, 'assistant', $2, 'agent_result', 0,
                                        0, 0, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb)
                                """,
                                session_id, msg,
                            )
                            await conn.execute(
                                "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = NOW() WHERE id = $1::uuid",
                                session_id,
                            )
                else:
                    # session_id 폴백도 실패 — 작업 결과는 DB에 저장됨, 채팅 보고만 누락
                    logger.error(
                        f"delegate_to_agent: no session_id for chat report. "
                        f"task_id={task_id} project={project}. "
                        f"Result saved to directive_lifecycle but chat report skipped."
                    )
                    # 프로액티브 브리핑용 알림 생성
                    from app.core.db_pool import get_pool
                    pool = get_pool()
                    async with pool.acquire() as conn:
                        await conn.execute(
                            """
                            INSERT INTO alert_history
                                (severity, category, title, message, server, project)
                            VALUES ('info', 'pipeline', $1, $2, 'aads-server', $3)
                            """,
                            f"Agent 작업 완료 — 채팅 보고 실패 ({task_id})",
                            f"task_id={task_id}, 작업: {task[:200]}. "
                            f"directive_lifecycle에 결과 저장됨. session_id를 찾지 못해 채팅 보고 누락.",
                            project,
                        )
            except Exception as chat_err:
                logger.warning(f"delegate_to_agent chat post failed: {chat_err}")

            # 5) AI 자동 반응 트리거: 작업 결과를 AI가 확인하고 조치하도록
            logger.info(f"delegate_to_agent_ai_trigger: task_id={task_id} session_id={session_id[:8] if session_id else '(none)'}")
            try:
                if session_id:
                    from app.services.chat_service import trigger_ai_reaction
                    status_word = "오류" if error_text else "완료"
                    result_summary = error_text[:300] if error_text else result_text[:500]
                    await trigger_ai_reaction(
                        session_id,
                        f"[시스템] Agent 작업 `{task_id}` (프로젝트: {project})이 {status_word}되었습니다. "
                        f"결과: {result_summary}\n\n"
                        f"위 결과를 확인하고 필요한 후속 조치가 있으면 실행해주세요."
                    )
            except Exception as trigger_err:
                logger.warning(f"delegate_to_agent ai_trigger failed: {trigger_err}")

        # 백그라운드 실행
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(_run_agent_task())
        except RuntimeError:
            logger.error("delegate_to_agent: no running event loop")
            return {"error": "이벤트 루프 없음"}

        return {
            "status": "started",
            "task_id": task_id,
            "project": project,
            "model": agent_model,
            "message": f"Agent 작업이 시작되었습니다. task_id: {task_id}, model: {agent_model}. 완료 후 채팅방에 결과가 보고됩니다.",
        }

    async def _delegate_to_research(self, inp: Dict[str, Any]) -> Any:
        """
        심층 리서치를 Deep Research 에이전트에게 위임.
        시장 분석, 기술 트렌드, 경쟁 분석 등.
        내부적으로 deep_research 도구를 호출.
        """
        query = inp.get("query", "")
        context = inp.get("context", "")
        format_type = inp.get("format", "detailed")

        if not query:
            return {"error": "query 필수 — 리서치 주제를 입력하세요"}

        # deep_research 도구로 위임
        research_input = {
            "query": query,
            "format": format_type,
        }
        if context:
            research_input["context"] = context

        try:
            result = await self._deep_research(research_input)
            result["delegated_from"] = "delegate_to_research"
            return result
        except Exception as e:
            return {
                "error": f"Deep Research 위임 실패: {e}",
                "alternative": "web_search_brave로 간단한 검색을 시도하거나, deep_crawl로 크롤링 기반 분석을 할 수 있습니다.",
            }

    # ── AADS-190 Phase2-A: 서브에이전트 ──────────────────────────────────────

    async def _spawn_subagent(self, inp: Dict[str, Any]) -> Any:
        """독립적 서브에이전트 실행 — 복잡한 작업을 분할 위임."""
        task = inp.get("task", "")
        if not task:
            return {"error": "task 필수 — 서브에이전트에게 위임할 작업 설명을 입력하세요"}

        from app.services.subagent_service import spawn_subagent
        return await spawn_subagent(
            task=task,
            model=inp.get("model", "sonnet"),
            system_prompt=inp.get("system_prompt"),
            context=inp.get("context"),
            enable_tools=inp.get("enable_tools", True),
        )

    async def _spawn_parallel_subagents(self, inp: Dict[str, Any]) -> Any:
        """여러 서브에이전트를 병렬 실행 후 결과 취합."""
        tasks = inp.get("tasks", [])
        if not tasks:
            return {"error": "tasks 필수 — [{task, model?, context?}, ...] 형태 리스트"}

        from app.services.subagent_service import spawn_parallel_subagents
        results = await spawn_parallel_subagents(
            tasks=tasks,
            max_concurrent=inp.get("max_concurrent", 5),
        )
        return {
            "total": len(results),
            "completed": sum(1 for r in results if r["status"] == "completed"),
            "results": results,
        }

    async def _run_agent_team(self, inp: Dict[str, Any]) -> Any:
        """멀티에이전트 팀 실행 — 단계별 순차, 단계 내 병렬, 발견사항 공유."""
        name = inp.get("name", "Agent Team")
        phases = inp.get("phases", [])
        if not phases:
            return {"error": "phases 필수 — [{name, tasks: [{task, role}]}] 형태"}

        from app.services.agent_orchestrator import run_agent_team
        return await run_agent_team(
            name=name,
            phases=phases,
            max_concurrent=inp.get("max_concurrent", 5),
            cost_limit_usd=inp.get("cost_limit_usd", 10.0),
        )

    async def _my_milestones(self, inp: Dict[str, Any]) -> Any:
        """이 대화가 맡은 목표·마일스톤을 돌려준다.

        왜 필요한가 — 2026-09-17 대표님 "목표 마일스톤에 접근이 안된다고
        세션들에서 보고가 오는데". 확인해 보니 세션이 쓸 수 있는 목표 관련
        도구는 `report_milestone_done` 과 `confirm_milestone` 둘뿐이었고,
        **둘 다 `milestone_id` 를 받아야 하는데 그 id 를 얻을 방법이
        없었다.** id 는 착수 지시 메시지에만 실려 왔고, 그 메시지를 놓치면
        (오늘만 릴레이 123건 중 회신 8건) 담당은 자기가 뭘 맡았는지도 모른다.

        담당은 두 가지로 붙는다 — `owner_session_id`(세션 직접)와
        `owner_role_key`(역할). 실측 138건 중 76건이 `owner_session_id` 가
        비어 있어 역할로만 걸리므로, 둘 다 봐야 한다.
        """
        from app.core.db_pool import get_pool

        sid = _resolve_bound_chat_session_id(inp.get("session_id"))
        if not sid:
            return {
                "error": "session_unresolved",
                "message": "이 도구가 어느 대화에서 불렸는지 서버가 알지 못했습니다.",
            }

        scope = str(inp.get("scope") or "mine").strip().lower()
        if scope not in ("mine", "lead", "all"):
            scope = "mine"
        include_done = bool(inp.get("include_done"))

        pool = get_pool()
        me = await pool.fetchrow(
            "SELECT id::text AS id, coalesce(role_key,'') AS role_key, coalesce(title,'') AS title "
            "FROM chat_sessions WHERE id = $1::uuid",
            sid,
        )
        if not me:
            return {"error": "session_not_found", "message": "이 대화를 찾지 못했습니다."}

        rows = await pool.fetch(
            """
            SELECT m.id::text AS milestone_id,
                   m.title,
                   m.status,
                   m.sequence_order,
                   coalesce(m.completion_criteria, '') AS completion_criteria,
                   m.due_date,
                   m.reported_at,
                   coalesce(m.review_note, '') AS review_note,
                   g.id::text AS goal_id,
                   g.title AS goal_title,
                   coalesce(g.project, '') AS project,
                   (g.owner_session_id = $1::uuid
                    OR (g.owner_role_key <> '' AND g.owner_role_key = $2)) AS i_am_lead,
                   (m.owner_session_id = $1::uuid
                    OR (coalesce(m.owner_role_key,'') <> '' AND m.owner_role_key = $2)) AS i_am_owner
              FROM milestones m
              JOIN goals g ON g.id = m.goal_id
             WHERE (
                     m.owner_session_id = $1::uuid
                  OR (coalesce(m.owner_role_key,'') <> '' AND m.owner_role_key = $2)
                  OR g.owner_session_id = $1::uuid
                  OR (coalesce(g.owner_role_key,'') <> '' AND g.owner_role_key = $2)
                   )
               AND ($3::boolean OR (
                     g.status NOT IN ('archived', 'cancelled', 'completed')
                     AND m.status NOT IN ('completed', 'archived', 'superseded',
                                          'cancelled', 'done', 'confirmed')
                   ))
             ORDER BY g.title, m.sequence_order NULLS LAST, m.created_at
             LIMIT 200
            """,
            sid, me["role_key"], include_done,
        )

        def _pick(r) -> bool:
            if scope == "mine":
                return bool(r["i_am_owner"])
            if scope == "lead":
                return bool(r["i_am_lead"])
            return True

        items = [
            {
                "milestone_id": r["milestone_id"],
                "title": r["title"],
                "status": r["status"],
                "goal": r["goal_title"],
                "goal_id": r["goal_id"],
                "project": r["project"],
                "completion_criteria": r["completion_criteria"],
                # 시각은 KST 로 내려보낸다 — 서버 로컬이 Europe/Berlin 이라
                # 그대로 두면 8~9시간 어긋난다.
                "due_date": _kst_iso(r["due_date"]),
                "reported_at": _kst_iso(r["reported_at"]),
                "review_note": r["review_note"],
                "role": "담당" if r["i_am_owner"] else ("주도" if r["i_am_lead"] else "-"),
            }
            for r in rows if _pick(r)
        ]

        return {
            "session": {"id": me["id"], "role_key": me["role_key"], "title": me["title"]},
            "scope": scope,
            "include_done": include_done,
            "count": len(items),
            "milestones": items,
            "message": (
                f"{len(items)}건입니다. 완료 신고는 report_milestone_done(milestone_id, summary, …) 입니다."
                if items else
                "맡은 마일스톤이 없습니다. 담당이 세션이 아니라 역할(owner_role_key)로 "
                "걸려 있을 수 있으니, 이 대화의 role_key 가 맞는지 확인하세요."
            ),
        }

    async def _report_milestone_done(self, inp: Dict[str, Any]) -> Any:
        """담당이 완료를 신고한다. 완료가 아니라 확인 대기가 된다."""
        from app.services.milestone_review import report_done

        evidence = {
            "summary": inp.get("summary") or "",
            "numbers": inp.get("numbers"),
            "refs": inp.get("refs") or [],
        }
        # 세션을 찾는 길은 한 벌이어야 한다(`ask_session` 과 같은 이유).
        # `session_id` 는 도구 스키마에 없으므로 `inp` 에는 절대 들어오지
        # 않는다 — 그래서 여기는 항상 빈 문자열이었고 `reported_by` 가
        # 전건 NULL 이었다. 누가 신고했는지 원장에 남지 않으면 판정도
        # 자기확인 차단도 근거를 잃는다.
        return await report_done(
            str(inp.get("milestone_id") or ""),
            evidence,
            _resolve_bound_chat_session_id(inp.get("session_id")),
        )

    async def _confirm_milestone(self, inp: Dict[str, Any]) -> Any:
        """주도가 판정한다. 자기 승인은 객관 증거와 설정을 확인한다."""
        from app.core.db_pool import get_pool
        from app.services.milestone_review import (
            confirm, lead_self_approval_enabled, lead_self_approval_evidence,
        )

        mid = str(inp.get("milestone_id") or "")
        # 빈 문자열이면 아래 자기확인 차단이 **절대 발동하지 않는다.**
        # 스키마에 session_id 가 없으므로 실제로 한 번도 발동한 적이 없었다.
        sid = _resolve_bound_chat_session_id(inp.get("session_id"))
        if not sid:
            return {
                "error": "confirming_session_required",
                "message": "판정 세션을 확인할 수 없어 판정할 수 없다",
            }
        tenant_id = None
        confirmer = "lead"
        reason = str(inp.get("reason") or "")
        if mid and sid:
            scope = await get_pool().fetchrow(
                "SELECT s.tenant_id::text AS tenant_id, "
                "s.tenant_id = m.tenant_id AS same_tenant "
                "FROM milestones m CROSS JOIN chat_sessions s "
                "WHERE m.id = $1::uuid AND s.id = $2::uuid",
                mid, sid,
            )
            if not scope:
                return {"error": "confirmation_scope_unavailable"}
            if not scope["same_tenant"]:
                return {"error": "cannot_confirm_foreign_tenant"}
            tenant_id = scope["tenant_id"]
            own = await get_pool().fetchval(
                "SELECT 1 FROM milestones m JOIN chat_sessions s ON s.id = $2::uuid "
                "WHERE m.id = $1::uuid AND (m.owner_session_id = s.id "
                "  OR m.owner_role_key = s.role_key)",
                mid, sid,
            )
            if own:
                lead = await get_pool().fetchval(
                    "SELECT g.owner_session_id::text FROM goals g "
                    "JOIN milestones m ON m.goal_id = g.id WHERE m.id = $1::uuid", mid,
                )
                allowed = lead == sid and lead_self_approval_enabled() and not inp.get("negative")
                evidence = {"ok": False, "reason": "주도·설정·음성 판정 조건 불충족"}
                if allowed and inp.get("ok"):
                    async with get_pool().acquire() as conn:
                        evidence = await lead_self_approval_evidence(conn, mid)
                    allowed = evidence["ok"]
                if not allowed:
                    return {"error": "cannot_confirm_own_milestone", "reason": evidence["reason"],
                            "message": "자기 판정 조건을 충족하지 못했다."}
                confirmer = "lead_self"
                if inp.get("ok"):
                    reason = "[주도 자기 승인] jobs=" + ",".join(evidence["jobs"]) + "\n" + reason
        return await confirm(
            mid,
            ok=bool(inp.get("ok")),
            reason=reason,
            negative=bool(inp.get("negative")),
            confirmer=confirmer,
            tenant_id=tenant_id,
            confirming_session_id=sid,
        )

    async def _work_item_bind_job(self, inp: Dict[str, Any]) -> Any:
        from app.api.ceo_chat_tools import execute_tool
        return await execute_tool("work_item_bind_job", inp, "", _resolve_bound_chat_session_id(""))

    async def _work_item_review(self, inp: Dict[str, Any]) -> Any:
        """업무 카드를 현재 세션 이름으로 인수/보완요청한다. 상태 변경은 review_item 에 위임한다."""
        from fastapi import HTTPException

        from app.core.db_pool import get_pool
        from app.core.goal_work_hierarchy_policy import (
            goal_work_hierarchy_enabled,
            workflow_approval_enabled,
        )
        from app.services.goal_work_hierarchy import resolve_actor_scope
        from app.services.goal_workflow_approval import _target, review_item

        messages = {
            "review_session_required": "검토 세션을 확인할 수 없어 처리할 수 없다",
            "item_id_required": "item_id 가 필요하다",
            "invalid_item_id": "item_id 형식이 올바르지 않다 (UUID 여야 한다)",
            "review_session_owner_required": "소유자가 확인되지 않는 세션은 검토할 수 없다",
            "work_item_review_failed": "업무 카드 검토 처리 중 오류가 발생했다 (변경 없음)",
            "invalid_decision": "decision 은 accept 또는 request_changes 여야 한다",
            "reason_required": "보완 요청에는 reason 이 필요하다",
            "goal_workflow_approval_disabled": "업무 카드 승인 기능이 꺼져 있다",
            "work_item_not_found": "업무 카드를 찾을 수 없다",
            "cannot_review_foreign_tenant": "다른 테넌트의 업무 카드는 검토할 수 없다",
            "project_scope_denied": "이 세션이 접근할 수 없는 프로젝트의 업무 카드다",
            "invalid_review_transition": "검토 대기(in_review) 상태의 카드만 인수하거나 보완 요청할 수 있다",
            "evidence_required": "증거가 없는 카드는 인수할 수 없다",
            "separation_of_duties": "자기가 담당한 카드는 직접 인수할 수 없다 — 다른 세션이 검토해야 한다",
        }

        def _fail(code: str) -> Dict[str, Any]:
            return {"error": code, "message": messages.get(code, code)}

        item_id = str(inp.get("item_id") or "").strip()
        decision = str(inp.get("decision") or "").strip()
        reason = str(inp.get("reason") or "").strip()
        # 입력 session_id 와 SDK 프로세스 전역 세션 fallback 은 쓰지 않는다 —
        # 이 실행에 바인딩된 contextvar 세션만 검토자로 인정(세션 위장·타 실행 세션 차단).
        sid = str(current_chat_session_id.get("") or "").strip()
        try:
            sid = str(uuid.UUID(sid)) if sid else ""
        except (ValueError, AttributeError):
            sid = ""
        if not sid:
            return _fail("review_session_required")
        if not item_id:
            return _fail("item_id_required")
        try:
            item_id = str(uuid.UUID(item_id))
        except (ValueError, AttributeError):
            return _fail("invalid_item_id")
        if decision not in {"accept", "request_changes"}:
            return _fail("invalid_decision")
        accept = decision == "accept"
        if not accept and not reason:
            return _fail("reason_required")
        if not goal_work_hierarchy_enabled() or not workflow_approval_enabled():
            return _fail("goal_workflow_approval_disabled")

        try:
            async with get_pool().acquire() as conn, conn.transaction():
                session = await conn.fetchrow(
                    "SELECT tenant_id::text AS tenant_id, user_id FROM chat_sessions WHERE id = $1::uuid",
                    sid,
                )
                if not session:
                    return _fail("project_scope_denied")
                session_user_id = str(session["user_id"] or "").strip()
                if not session_user_id:
                    return _fail("review_session_owner_required")
                owner = await conn.fetchrow(
                    "SELECT tenant_id::text AS tenant_id FROM work_items WHERE id = $1::uuid",
                    item_id,
                )
                if not owner:
                    return _fail("work_item_not_found")
                tenant_id = str(session["tenant_id"])
                if str(owner["tenant_id"]) != tenant_id:
                    return _fail("cannot_review_foreign_tenant")
                actor = await resolve_actor_scope(
                    conn, tenant_id=tenant_id, user_id=session_user_id,
                    actor_session_id=sid,
                )
                item = await _target(conn, tenant_id, item_id)
                if not actor.may_access(str(item["project"])):
                    return _fail("project_scope_denied")
                if item["status"] != "in_review":
                    return _fail("invalid_review_transition")
                if accept:
                    has_evidence = await conn.fetchval(
                        "SELECT EXISTS(SELECT 1 FROM work_item_evidence "
                        "WHERE work_item_id = $1::uuid AND tenant_id = $2::uuid)",
                        item_id, tenant_id,
                    )
                    if not has_evidence:
                        return _fail("evidence_required")
                row = await review_item(
                    conn, tenant_id=tenant_id, item_id=item_id, actor=actor,
                    accept=accept, reason=reason,
                )
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            return _fail(str(detail.get("code") or "work_item_review_failed"))
        except Exception as exc:
            logger.error("work_item_review failed item=%s: %s", item_id, type(exc).__name__, exc_info=True)
            return _fail("work_item_review_failed")
        return {
            "ok": True,
            "item_id": item_id,
            "decision": decision,
            "status": row.get("status") if isinstance(row, dict) else None,
            "reason": reason,
        }

    async def _work_item_change_set_execute(self, inp: Dict[str, Any]) -> Any:
        """승인된 변경안을 현재 채팅 턴의 lease 로 실행한다. 승인·해시·outbox 검증은 execute_change_set 에 위임한다."""
        from fastapi import HTTPException

        from app.core.db_pool import get_pool
        from app.core.goal_work_hierarchy_policy import (
            goal_work_hierarchy_enabled,
            workflow_approval_enabled,
        )
        from app.services.goal_work_hierarchy import resolve_actor_scope
        from app.services.goal_workflow_approval import execute_change_set

        messages = {
            "policy_decision_unverifiable": "서명된 정책 판정 행이 없어 실행할 수 없습니다. 변경안을 새로 만들어 승인받아야 합니다",
            "policy_signing_key_missing": "판정 서명 키가 설정되지 않았습니다 (GOAL_POLICY_DECISION_SIGNING_SECRET)",
            "policy_signing_key_too_short": "판정 서명 키가 32바이트 미만입니다 (GOAL_POLICY_DECISION_SIGNING_SECRET)",
            "invalid_decision_signature": "정책 판정의 서명 검증에 실패했습니다",
            "stale_approval_evidence": "승인 기록이 판정 발급 때와 다릅니다. 변경안을 새로 만들어 승인받아야 합니다",
            "stale_precondition_snapshot_hash": "승인 뒤 상위 업무·의존성·증거·검토 상태가 바뀌었습니다. 변경안을 새로 만들어 승인받아야 합니다",
            "stale_assignment": "요청자의 배정이 해제되었습니다. 배정 확인 후 변경안을 새로 만들어 승인받아야 합니다",
            "stale_assignment_epoch": "요청자의 배정이 승인 뒤 바뀌었습니다. 변경안을 새로 만들어 승인받아야 합니다",
            "kill_switch_active": "킬 스위치가 켜져 있어 실행할 수 없습니다",
            "execution_lock_unavailable": "다른 작업이 관련 행을 잠그고 있어 실행하지 못했습니다 (변경 없음). 잠시 뒤 다시 실행하세요",
            "stale_kill_switch_epoch": "승인 뒤 킬 스위치가 조작되었습니다. 변경안을 새로 만들어 승인받아야 합니다",
            "stale_deny_policy_epoch": "승인 뒤 승인 정책이 바뀌었습니다. 변경안을 새로 만들어 승인받아야 합니다",
            "execute_session_required": "실행 세션을 확인할 수 없어 처리할 수 없다",
            "change_set_id_required": "change_set_id 가 필요하다",
            "invalid_change_set_id": "change_set_id 형식이 올바르지 않다 (UUID 여야 한다)",
            "execute_session_owner_required": "소유자가 확인되지 않는 세션은 변경안을 실행할 수 없다",
            "work_item_change_set_execute_failed": "변경안 실행 중 오류가 발생했다 (변경 없음)",
            "goal_workflow_approval_disabled": "업무 카드 승인 기능이 꺼져 있다",
            "change_set_not_found": "변경안을 찾을 수 없다",
            "cannot_execute_foreign_tenant": "다른 테넌트의 변경안은 실행할 수 없다",
            "change_set_not_approved": "승인(approved) 상태의 변경안만 실행할 수 있다",
            "project_scope_denied": "이 세션이 접근할 수 없는 프로젝트의 변경안이다",
            "execution_owner_lease_invalid": "살아 있는 채팅 턴의 실행 권한(owner lease)이 없어 실행할 수 없다",
        }

        def _fail(code: str, **extra: Any) -> Dict[str, Any]:
            fallback = (
                "승인 뒤 조건이 바뀌었습니다. 변경안을 새로 만들어 승인받아야 합니다"
                if code.startswith("stale_") else code
            )
            return {"error": code, "message": messages.get(code, fallback), **extra}

        change_set_id = str(inp.get("change_set_id") or "").strip()
        # 세션은 contextvar 로 바인딩된 것만 인정한다 (work_item_review 와 같은 규칙).
        sid = str(current_chat_session_id.get("") or "").strip()
        try:
            sid = str(uuid.UUID(sid)) if sid else ""
        except (ValueError, AttributeError):
            sid = ""
        if not sid:
            return _fail("execute_session_required")
        if not change_set_id:
            return _fail("change_set_id_required")
        try:
            change_set_id = str(uuid.UUID(change_set_id))
        except (ValueError, AttributeError):
            return _fail("invalid_change_set_id")
        if not goal_work_hierarchy_enabled() or not workflow_approval_enabled():
            return _fail("goal_workflow_approval_disabled")

        from app.services.chat_service import (
            _EXECUTION_OWNER_INSTANCE,
            _current_execution_id,
            _current_execution_owner_epoch,
        )

        owner_instance = _EXECUTION_OWNER_INSTANCE
        # 턴 컨텍스트가 없으면 어떤 lease 와도 일치하지 않는 epoch 를 넘겨
        # execute_change_set 이 execution_owner_lease_invalid 를 직접 내게 한다.
        # 같은 세션·프로세스의 종료된 턴이 epoch 만 같아도 통과하지 못하도록
        # 현재 턴의 execution_id 를 lease 행(id)에 묶는다.
        epoch = _current_execution_owner_epoch.get(None)
        try:
            execution_id: Optional[str] = str(uuid.UUID(str(_current_execution_id.get(None) or "")))
        except (ValueError, AttributeError):
            execution_id = None
        owner_epoch = int(epoch) if epoch is not None and execution_id else -1
        execution_key = f"chat-tool:{change_set_id}"

        try:
            async with get_pool().acquire() as conn, conn.transaction():
                session = await conn.fetchrow(
                    "SELECT tenant_id::text AS tenant_id, user_id FROM chat_sessions WHERE id = $1::uuid",
                    sid,
                )
                if not session:
                    return _fail("project_scope_denied")
                session_user_id = str(session["user_id"] or "").strip()
                if not session_user_id:
                    return _fail("execute_session_owner_required")
                tenant_id = str(session["tenant_id"])
                if execution_id is None:
                    relay_id = current_relay_execution_id.get("")
                    if relay_id:
                        relay_lease = await resolve_relay_turn_lease(conn, sid, relay_id)
                        if relay_lease:
                            owner_instance, owner_epoch, execution_id = relay_lease
                change_set = await conn.fetchrow(
                    "SELECT tenant_id::text AS tenant_id, state FROM work_item_change_sets WHERE id = $1::uuid",
                    change_set_id,
                )
                if not change_set:
                    return _fail("change_set_not_found")
                if str(change_set["tenant_id"]) != tenant_id:
                    return _fail("cannot_execute_foreign_tenant")
                if change_set["state"] != "approved":
                    return _fail("change_set_not_approved", state=str(change_set["state"]))
                actor = await resolve_actor_scope(
                    conn, tenant_id=tenant_id, user_id=session_user_id,
                    actor_session_id=sid,
                )
                result = await execute_change_set(
                    conn, tenant_id=tenant_id, change_set_id=change_set_id,
                    execution_key=execution_key, owner_instance=owner_instance,
                    owner_epoch=owner_epoch, actor=actor, execution_id=execution_id,
                )
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            return _fail(str(detail.get("code") or "work_item_change_set_execute_failed"))
        except Exception as exc:
            logger.error(
                "work_item_change_set_execute failed change_set=%s: %s",
                change_set_id, type(exc).__name__, exc_info=True,
            )
            return _fail("work_item_change_set_execute_failed")
        return {
            "ok": True,
            "change_set_id": change_set_id,
            "state": result.get("state") if isinstance(result, dict) else None,
            "execution_key": execution_key,
        }

    @staticmethod
    def _work_item_bound_session() -> str:
        """contextvar 세션을 UUID 로 검증해 돌려준다. 없거나 형식이 틀리면 빈 문자열."""
        sid = str(current_chat_session_id.get("") or "").strip()
        try:
            return str(uuid.UUID(sid)) if sid else ""
        except (ValueError, AttributeError):
            return ""

    async def _work_item_write_actor(self, conn: Any, *, target_project: str, goal_id: Optional[str]) -> Any:
        """등록 도구 공통 권한 판정. (actor, None) 또는 (None, 오류코드) 를 돌려준다.

        허용: 호출 세션이 target_project 의 active 배정을 가졌거나 goal_id 목표의 주도 세션.
        세션은 contextvar 바인딩만 인정한다(입력으로 받지 않는다).
        """
        from app.services.goal_work_hierarchy import resolve_actor_scope

        sid = self._work_item_bound_session()
        if not sid:
            return None, "execute_session_required"
        session = await conn.fetchrow(
            "SELECT tenant_id::text AS tenant_id, user_id FROM chat_sessions WHERE id = $1::uuid", sid,
        )
        if not session:
            return None, "project_scope_denied"
        user_id = str(session["user_id"] or "").strip()
        if not user_id:
            return None, "execute_session_owner_required"
        actor = await resolve_actor_scope(
            conn, tenant_id=str(session["tenant_id"]), user_id=user_id, actor_session_id=sid,
        )
        if not actor.may_access(target_project):
            return None, "project_scope_denied"
        assigned = await conn.fetchval(
            """SELECT EXISTS(SELECT 1 FROM project_role_assignments
                 WHERE tenant_id=$1::uuid AND project=$2 AND session_id=$3::uuid AND active)""",
            actor.tenant_id, target_project, sid,
        )
        lead = bool(goal_id) and bool(await conn.fetchval(
            """SELECT EXISTS(SELECT 1 FROM goals WHERE id=$1::uuid AND tenant_id=$2::uuid
                 AND owner_session_id=$3::uuid)""",
            goal_id, actor.tenant_id, sid,
        ))
        if not (assigned or lead):
            return None, "work_item_write_not_permitted"
        return actor, None

    _WORK_ITEM_WRITE_MESSAGES = {
        "execute_session_required": "세션을 확인할 수 없어 처리할 수 없다",
        "execute_session_owner_required": "소유자가 확인되지 않는 세션은 등록할 수 없다",
        "project_scope_denied": "이 세션이 접근할 수 없는 프로젝트다",
        "work_item_write_not_permitted": "이 프로젝트의 active 배정이 없거나 해당 목표의 주도 세션이 아니라 등록할 수 없다",
        "goal_work_hierarchy_disabled": "업무 카드 기능이 꺼져 있다",
        "goal_workflow_approval_disabled": "업무 카드 승인 기능이 꺼져 있다",
        "invalid_request": "입력 형식이 올바르지 않다",
        "acceptance_criteria_required": "acceptance_criteria 는 1개 이상 필요하다",
        "work_item_not_found": "대상 업무 카드를 찾을 수 없다",
        "goal_not_found": "목표를 찾을 수 없다",
        "work_item_write_failed": "등록 중 오류가 발생했다 (변경 없음)",
    }

    def _work_item_write_fail(self, code: str, **extra: Any) -> Dict[str, Any]:
        return {"error": code, "message": self._WORK_ITEM_WRITE_MESSAGES.get(code, code), **extra}

    async def _work_item_change_set_decide(self, inp: Dict[str, Any]) -> Any:
        """현재 채팅 세션의 행위자로 승인 경로에 결정만 기록한다."""
        from dataclasses import replace
        from fastapi import HTTPException
        from app.core.db_pool import get_pool
        from app.core.goal_work_hierarchy_policy import goal_work_hierarchy_enabled, workflow_approval_enabled
        from app.services.goal_work_hierarchy import resolve_actor_scope
        from app.services.goal_workflow_approval import decide_change_set

        def fail(code: str) -> Dict[str, Any]:
            messages = {
                "self_approval_denied": "자기 변경안은 결정할 수 없습니다",
                "ceo_owner_verification_required": "CEO 경로는 대표님 승인 카드로만 결정할 수 있습니다",
                "ceo_approval_required": "CEO 승인 권한이 필요합니다",
                "project_lead_approval_required": "프로젝트 리드 승인이 필요합니다",
                "project_lead_self_assigned_denied": "요청자가 배정한 리드는 결정할 수 없습니다",
                "independent_review_required": "독립 검토자 승인이 필요합니다",
                "approval_route_not_eligible": "결정할 수 있는 승인 경로가 없습니다",
                "approval_already_decided": "이미 결정된 변경안입니다",
                "change_set_not_found": "변경안을 찾을 수 없습니다",
                "reason_required": "반려 사유가 필요합니다",
                "invalid_request": "요청 인자가 올바르지 않습니다",
            }
            return {"error": code, "message": f"{messages.get(code, '변경안 결정을 처리할 수 없습니다')} ({code})"}

        if not goal_work_hierarchy_enabled():
            return fail("goal_work_hierarchy_disabled")
        if not workflow_approval_enabled():
            return fail("goal_workflow_approval_disabled")
        try:
            change_set_id = str(uuid.UUID(str(inp.get("change_set_id") or "").strip()))
        except (ValueError, AttributeError):
            return fail("invalid_request")
        decision = inp.get("decision")
        reason = inp.get("reason", "")
        if decision not in ("approve", "reject") or not isinstance(reason, str):
            return fail("invalid_request")
        if decision == "reject" and not reason.strip():
            return fail("reason_required")
        sid = self._work_item_bound_session()
        if not sid:
            return fail("execute_session_required")
        try:
            async with get_pool().acquire() as conn, conn.transaction():
                session = await conn.fetchrow(
                    "SELECT tenant_id::text AS tenant_id, user_id FROM chat_sessions WHERE id = $1::uuid", sid,
                )
                if not session or not session["user_id"]:
                    return fail("execute_session_owner_required")
                actor = await resolve_actor_scope(
                    conn, tenant_id=str(session["tenant_id"]), user_id=str(session["user_id"]), actor_session_id=sid,
                )
                # AI 도구 경로에는 인증된 사람 로그인이 없다.
                actor = replace(actor, owner_verified=False)
                return await decide_change_set(
                    conn, tenant_id=actor.tenant_id, change_set_id=change_set_id,
                    actor=actor, approve=decision == "approve", reason=reason,
                )
        except HTTPException as exc:
            detail = exc.detail
            code = detail.get("code") if isinstance(detail, dict) else detail
            return fail(str(code or "work_item_decision_failed"))
        except Exception:
            logger.exception("work_item_change_set_decide failed change_set=%s", change_set_id)
            return fail("work_item_decision_failed")

    async def _work_item_change_set_create(self, inp: Dict[str, Any]) -> Any:
        """업무 변경안 등록. 검증·해시·멱등·승인 경로 생성은 create_change_set/route_change_set 에 위임한다."""
        from fastapi import HTTPException
        from pydantic import ValidationError

        from app.core.db_pool import get_pool
        from app.core.goal_work_hierarchy_policy import (
            goal_work_hierarchy_enabled,
            workflow_approval_enabled,
        )
        from app.routers.work_items import ChangeSetRequest
        from app.services.goal_workflow_approval import create_change_set, route_change_set

        fail = self._work_item_write_fail
        if not goal_work_hierarchy_enabled():
            return fail("goal_work_hierarchy_disabled")
        if not workflow_approval_enabled():
            return fail("goal_workflow_approval_disabled")
        target_id = str(inp.get("target_id") or "").strip()
        try:
            target_id = str(uuid.UUID(target_id))
            req = ChangeSetRequest.model_validate({k: v for k, v in inp.items() if k != "target_id"})
        except (ValueError, AttributeError, ValidationError):
            return fail("invalid_request")
        try:
            async with get_pool().acquire() as conn, conn.transaction():
                sess = self._work_item_bound_session()
                if not sess:
                    return fail("execute_session_required")
                tenant = await conn.fetchval(
                    "SELECT tenant_id::text FROM chat_sessions WHERE id = $1::uuid", sess,
                ) if sess else None
                target = await conn.fetchrow(
                    "SELECT project, goal_id::text AS goal_id FROM work_items "
                    "WHERE id = $1::uuid AND tenant_id = $2::uuid", target_id, tenant,
                ) if tenant else None
                if not target:
                    # 세션 없음/다른 테넌트/없는 카드를 구분해 알리지 않는다(존재 노출 방지).
                    return fail("execute_session_required" if not sess else "work_item_not_found")
                actor, err = await self._work_item_write_actor(
                    conn, target_project=str(target["project"]), goal_id=target["goal_id"],
                )
                if err:
                    return fail(err)
                created = await create_change_set(
                    conn, tenant_id=actor.tenant_id, actor=actor, target_id=target_id,
                    payload=req.model_dump(mode="json"),
                )
                routing = await route_change_set(
                    conn, tenant_id=actor.tenant_id, change_set_id=created["id"], actor=actor,
                )
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            return fail(str(detail.get("code") or "work_item_write_failed"))
        except Exception as exc:
            logger.error("work_item_change_set_create failed target=%s: %s", target_id, type(exc).__name__, exc_info=True)
            return fail("work_item_write_failed")
        return {
            "ok": True,
            "change_set_id": created.get("id"),
            "state": created.get("state"),
            "patch_hash": created.get("patch_hash"),
            "required_routes": routing.get("required_routes"),
            "approval_request_ids": routing.get("approval_request_ids"),
        }

    async def _work_item_create(self, inp: Dict[str, Any]) -> Any:
        """목표·마일스톤 아래 task 등록. 계층·멱등·테넌트 검증은 create_work_item 에 위임한다."""
        from fastapi import HTTPException
        from pydantic import ValidationError

        from app.core.db_pool import get_pool
        from app.core.goal_work_hierarchy_policy import goal_work_hierarchy_enabled
        from app.routers.goals import WorkItemCreateRequest
        from app.services.goal_work_hierarchy import create_work_item

        fail = self._work_item_write_fail
        if not goal_work_hierarchy_enabled():
            return fail("goal_work_hierarchy_disabled")
        try:
            goal_id = str(uuid.UUID(str(inp.get("goal_id") or "").strip()))
            req = WorkItemCreateRequest.model_validate({k: v for k, v in inp.items() if k != "goal_id"})
        except (ValueError, AttributeError, ValidationError):
            return fail("invalid_request")
        if not req.acceptance_criteria:
            return fail("acceptance_criteria_required")
        try:
            async with get_pool().acquire() as conn, conn.transaction():
                sess = self._work_item_bound_session()
                if not sess:
                    return fail("execute_session_required")
                goal = await conn.fetchrow(
                    "SELECT g.project FROM goals g JOIN chat_sessions s ON s.tenant_id = g.tenant_id "
                    "WHERE g.id = $1::uuid AND s.id = $2::uuid", goal_id, sess,
                ) if sess else None
                if not goal:
                    return fail("execute_session_required" if not sess else "goal_not_found")
                actor, err = await self._work_item_write_actor(
                    conn, target_project=str(goal["project"]), goal_id=goal_id,
                )
                if err:
                    return fail(err)
                item, created = await create_work_item(
                    conn, tenant_id=actor.tenant_id, actor=actor, goal_id=goal_id,
                    payload=req.model_dump(mode="json"),
                )
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            return fail(str(detail.get("code") or "work_item_write_failed"))
        except Exception as exc:
            logger.error("work_item_create failed goal=%s: %s", goal_id, type(exc).__name__, exc_info=True)
            return fail("work_item_write_failed")
        return {
            "ok": True,
            "work_item_id": item.get("id"),
            "type": item.get("type"),
            "status": item.get("status"),
            "idempotent_replay": not created,
        }

    async def _work_item_evidence_add(self, inp: Dict[str, Any]) -> Any:
        from app.services.goal_workflow_approval import add_evidence

        return await self._work_item_review_write(inp, add_evidence, evidence={
            "evidence_type": inp.get("evidence_type"), "criterion_key": inp.get("criterion_key"),
            "uri": inp.get("uri"), "payload": inp.get("payload"),
        })

    async def _work_item_submit_review(self, inp: Dict[str, Any]) -> Any:
        from app.services.goal_workflow_approval import submit_review

        return await self._work_item_review_write(inp, submit_review)

    async def _work_item_review_write(self, inp, operation, *, evidence=None):
        from fastapi import HTTPException

        from app.core.db_pool import get_pool
        from app.core.goal_work_hierarchy_policy import goal_work_hierarchy_enabled, workflow_approval_enabled

        fail = self._work_item_write_fail
        if not goal_work_hierarchy_enabled():
            return fail("goal_work_hierarchy_disabled")
        if not workflow_approval_enabled():
            return fail("goal_workflow_approval_disabled")
        try:
            item_id = str(uuid.UUID(str(inp.get("item_id") or "")))
        except ValueError:
            return fail("invalid_request")
        sid = self._work_item_bound_session()
        if not sid:
            return fail("execute_session_required")
        try:
            async with get_pool().acquire() as conn, conn.transaction():
                target = await conn.fetchrow(
                    """SELECT w.project,w.goal_id::text FROM work_items w JOIN chat_sessions s
                       ON s.tenant_id=w.tenant_id WHERE w.id=$1::uuid AND s.id=$2::uuid""", item_id, sid,
                )
                if not target:
                    return fail("work_item_not_found")
                actor, err = await self._work_item_write_actor(
                    conn, target_project=target["project"], goal_id=target["goal_id"],
                )
                if err:
                    return fail(err)
                result = await operation(conn, tenant_id=actor.tenant_id, actor=actor, item_id=item_id,
                                         **(evidence or {}))
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            return fail(str(detail.get("code") or "work_item_write_failed"))
        except Exception:
            logger.exception("work_item_review_write failed item=%s", item_id)
            return fail("work_item_write_failed")
        return {"ok": True, "work_item_id": item_id, **result}

    async def _session_relay_action(self, inp: Dict[str, Any], cancel: bool) -> Any:
        from app.core.db_pool import get_pool
        from app.services.session_relay_cancel import cancel_queued_relay, list_queued_relays

        session_id = _resolve_bound_chat_session_id()
        if not session_id:
            return {"error": "origin_session_missing"}
        tenant_id = await resolve_bound_tenant_id(explicit_session_id=session_id)
        if not tenant_id:
            return {"error": "tenant_id_missing"}
        async with get_pool().acquire() as conn:
            if cancel:
                return await cancel_queued_relay(conn, tenant_id, inp.get("relay_id"), session_id, inp.get("reason"))
            return {"relays": await list_queued_relays(conn, tenant_id, session_id)}

    async def _session_relay_list(self, inp: Dict[str, Any]) -> Any:
        return await self._session_relay_action(inp, False)

    async def _session_relay_cancel(self, inp: Dict[str, Any]) -> Any:
        return await self._session_relay_action(inp, True)

    async def _ask_session(self, inp: Dict[str, Any]) -> Any:
        """다른 담당에게 묻는다. 답은 나중에 이 대화로 돌아온다.

        기다리지 않는다 — 오늘 실측 응답 시간이 2분~61분이다. 물어본 쪽이
        기다리면 먼저 죽는다(`llm_first_response_timeout`).
        """
        from app.services.session_relay import ask

        # 세션을 찾는 길은 한 벌이어야 한다. 여기만 contextvar 를 직접 읽고
        # 있었고, 그래서 Agent SDK 경로(브릿지 env 가 빈 문자열)에서 원세션을
        # 잃었다 — 2026-09-15 #310 주도 세션에서 5/5 `origin_session_missing`.
        # `_resolve_bound_chat_session_id` 는 contextvar 가 비면 SDK 스트림에
        # 묶인 세션까지 본다.
        session_id = _resolve_bound_chat_session_id(inp.get("session_id"))
        return await ask(
            origin_session_id=session_id,
            target=str(inp.get("target") or ""),
            question=str(inp.get("question") or ""),
            context=str(inp.get("context") or ""),
            urgent=inp.get("urgent") is True,
            urgent_reason=inp.get("urgent_reason") if isinstance(inp.get("urgent_reason"), str) else "",
        )

    async def _run_debate(self, inp: Dict[str, Any]) -> Any:
        """다관점 토론 — 기술/비즈니스/리스크 3관점 병렬 분석 후 종합."""
        question = inp.get("question", "")
        if not question:
            return {"error": "question 필수"}

        from app.services.debate_service import run_debate
        result = await run_debate(
            question=question,
            context=inp.get("context", ""),
            perspectives=inp.get("perspectives"),
            session_id=inp.get("session_id"),
        )
        return {
            "question": result.question,
            "perspectives": [
                {"name": p.name, "analysis": p.analysis, "key_points": p.key_points}
                for p in result.perspectives
            ],
            "synthesis": result.synthesis,
            "cost_usd": result.total_cost,
            "duration_ms": result.duration_ms,
        }

    # ── AADS-190: 내보내기 + 스케줄러 도구 ───────────────────────────────────

    async def _export_data(self, inp: Dict[str, Any]) -> Any:
        """데이터를 CSV/Excel/PDF로 내보내기. 쿼리 결과 또는 직접 데이터."""
        try:
            data = inp.get("data")
            fmt = inp.get("format", "xlsx")
            title = inp.get("title")
            filename = inp.get("filename")

            # data가 없으면 project+query로 자동 조회
            if not data and inp.get("project") and inp.get("query"):
                from app.api.ceo_chat_tools_db import query_project_database
                result = await query_project_database(
                    inp["project"], inp["query"], limit=inp.get("limit", 1000)
                )
                if result.get("error"):
                    return result
                data = result.get("rows", [])

            if not data:
                return {"error": "data 또는 project+query 필수"}

            from app.api.ceo_chat_tools_export import export_data
            return await export_data(data, fmt, filename, title)
        except Exception as e:
            return {"error": str(e)}

    async def _schedule_task(self, inp: Dict[str, Any]) -> Any:
        """예약 작업 등록. Yellow 등급."""
        try:
            from app.api.ceo_chat_tools_scheduler import schedule_task
            return await schedule_task(
                name=inp.get("name", ""),
                schedule_type=inp.get("schedule_type", ""),
                action_type=inp.get("action_type", ""),
                action_config=inp.get("action_config", {}),
                schedule_config=inp.get("schedule_config"),
                report_session_id=str(inp.get("report_session_id") or inp.get("chat_session_id") or "").strip(),
                report_to_session=bool(inp.get("report_to_session", True)),
                trigger_session_reaction=bool(inp.get("trigger_session_reaction", True)),
                report_when=str(inp.get("report_when") or ""),
            )
        except Exception as e:
            return {"error": str(e)}

    async def _unschedule_task(self, inp: Dict[str, Any]) -> Any:
        """예약 작업 삭제. Yellow 등급."""
        try:
            from app.api.ceo_chat_tools_scheduler import unschedule_task
            return await unschedule_task(name=inp.get("name", ""))
        except Exception as e:
            return {"error": str(e)}

    async def _list_scheduled_tasks(self, inp: Dict[str, Any]) -> Any:
        """등록된 예약 작업 목록."""
        try:
            from app.api.ceo_chat_tools_scheduler import list_scheduled_tasks
            return await list_scheduled_tasks()
        except Exception as e:
            return {"error": str(e)}

    # ── Pipeline Runner (호스트 독립 실행) ────────────────────────────────────

    _INTERNAL_HEADERS = {"x-monitor-key": "internal-pipeline-call"}

    @staticmethod
    def _mockup_fallback_denial(instructions: Dict[str, str], reason: str) -> Optional[Dict[str, Any]]:
        """The DB fallback cannot reach the mockup approval gate, so a gated job is treated as gate_unavailable:
        denied under MOCKUP_GATE_MODE=enforce (whole batch, no partial enqueue); under shadow only an undeclared UI
        job is logged and let through -- a declared bundle cannot be verified here, so it is denied in every mode."""
        from app.services import mockup_gate_rules as rules

        rejected = []
        for key, instruction in instructions.items():
            info = rules.classify(instruction)
            if not info["applicable"]:
                continue
            if info["bundle"]["errors"]:
                decision = {"allowed": False, "reasons": [f"bundle_{e}" for e in info["bundle"]["errors"]]}
            else:
                decision = rules.unavailable_decision(info)
            if decision["allowed"]:
                logger.warning("mockup_gate_shadow phase=submit path=db_fallback key=%s reasons=%s",
                               key, decision["reasons"])
            else:
                rejected.append({"key": key, "reasons": decision["reasons"]})
        if not rejected:
            return None
        return {"error": "mockup_approval_required", "code": "mockup_approval_required", "allowed": False,
                "phase": "submit", "path": "db_fallback", "rejected": rejected, "jobs_submitted": 0,
                "fallback_reason": reason}

    async def _pipeline_runner_submit_db_fallback(self, payload: Dict[str, Any], reason: str) -> Any:
        """Fallback when the internal Pipeline Runner HTTP API is unavailable."""
        from app.services import session_role_guard

        blocked = await session_role_guard.check("pipeline_runner_submit", payload)
        if blocked:
            return json.loads(blocked)
        from contextlib import nullcontext
        import hashlib
        import uuid

        from app.core.db_pool import get_pool

        from app.api.pipeline_runner import (
            _validate_reasoning_effort,
            _with_worktree_archive_guidance,
            _worktree_instruction_warning,
            _self_verify_section_warning,
            _runner_host_warning,
        )
        from app.services import runner_repeat_guard
        from app.services.runner_title_dedup import acquire_title_locks
        _validate_reasoning_effort(payload.get("reasoning_effort"))
        project = payload.get("project", "AADS")
        instruction = payload.get("instruction", "")
        session_id = _resolve_bound_chat_session_id(payload.get("session_id", ""))
        if not instruction or not session_id:
            return {"error": "DB fallback requires instruction and session_id", "fallback_reason": reason}
        if not payload.get("_mockup_gate_checked"):
            denial = self._mockup_fallback_denial({"": instruction}, reason)
            if denial:
                return denial

        job_id = f"runner-{uuid.uuid4().hex[:8]}"
        warning = _worktree_instruction_warning(instruction, project=project, job_id=job_id)
        warning_fields = {"instruction_warning": warning} if warning else {}
        if self_verify_warning := _self_verify_section_warning(instruction):
            warning_fields["self_verify_warning"] = self_verify_warning
        if runner_host_warning := _runner_host_warning(instruction):
            warning_fields["runner_host_warning"] = runner_host_warning
        instruction_hash = hashlib.sha256(f"{project}:{instruction}".encode()).hexdigest()[:16]
        pool = get_pool()
        repeat_enabled = runner_repeat_guard.repeat_guard_enabled()
        async with pool.acquire() as conn, (conn.transaction() if repeat_enabled else nullcontext()):
            tenant_id = await conn.fetchval(
                "SELECT tenant_id::text FROM chat_sessions WHERE id = $1::uuid",
                session_id,
            )
            if not tenant_id:
                return {"error": "세션을 찾을 수 없습니다", "fallback_reason": reason}
            from fastapi import HTTPException
            from app.services.goal_submit_gate import evaluate_submit_goal_pair
            from app.services.goal_autolink import enforce_submission_binding
            pair = await evaluate_submit_goal_pair(
                instruction=instruction, goal_id=payload.get("goal_id"),
                milestone_id=payload.get("milestone_id"), tenant_id=tenant_id,
                session_id=session_id, project=project,
            )
            if not pair.allowed:
                from app.api.pipeline_runner import _raise_goal_pair_denial
                try:
                    _raise_goal_pair_denial(pair)
                except HTTPException as exc:
                    return {"status_code": exc.status_code, "detail": exc.detail}
            try:
                await enforce_submission_binding(
                    job_id=job_id, project=project, instruction=instruction,
                    goal_id=pair.goal_id, milestone_id=pair.milestone_id,
                    session_id=session_id, tenant_id=tenant_id,
                )
            except HTTPException as exc:
                return {"status_code": exc.status_code, "detail": exc.detail}
            if repeat_enabled:
                await acquire_title_locks(conn, project=project, tenant_id=tenant_id, instructions=[instruction])
                if outcome := await runner_repeat_guard.check_submission(
                    conn, tenant_id=tenant_id, project=project, instruction=instruction, session_id=session_id,
                    context={"source_execution_id": runner_repeat_guard.source_execution_id()},
                ):
                    return {**outcome, **warning_fields, "fallback_reason": reason}
            from app.services.goal_failure_retry import check_resubmit_cap, record_resubmit_override
            try:
                _, override_reason = await check_resubmit_cap(conn, tenant_id, instruction)
            except HTTPException as exc:
                return {"status_code": exc.status_code, "detail": exc.detail}
            existing = await conn.fetchrow(
                """
                SELECT job_id, status, phase
                  FROM pipeline_jobs
                 WHERE project = $1
                   AND instruction_hash = $2
                   AND tenant_id = $3::uuid
                   AND status = ANY($4::text[])
                 ORDER BY created_at DESC
                 LIMIT 1
                """,
                project,
                instruction_hash,
                tenant_id,
                [
                    "queued",
                    "claimed",
                    "running",
                    "awaiting_approval",
                    "approved",
                    "deploying",
                    "rolling_back",
                ],
            )
            if existing:
                return {
                    "job_id": existing["job_id"],
                    "status": "dedup_blocked",
                    "message": f"기존 작업을 계속 진행합니다: {existing['job_id']}",
                    "fallback_reason": reason,
                    **warning_fields,
                }
            await conn.execute(
                """
                INSERT INTO pipeline_jobs
                  (job_id, project, instruction, instruction_hash, chat_session_id,
                   status, phase, max_cycles, size, worker_model,
                   model_override_reason, parallel_group, depends_on,
                   logs, created_at, updated_at, tenant_id)
                VALUES ($1, $2, $3, $4, $5,
                        'queued', 'queued', $6, $7, $8,
                        $9, $10, $11,
                        jsonb_build_array(jsonb_build_object(
                            'ts', NOW()::text,
                            'event', 'tool_executor_db_fallback',
                            'reason', $12
                        )),
                        NOW(), NOW(), $13::uuid)
                """,
                job_id,
                project,
                _with_worktree_archive_guidance(instruction, warning),
                instruction_hash,
                session_id,
                int(payload.get("max_cycles", 3)),
                payload.get("size", "M"),
                payload.get("worker_model") or None,
                payload.get("worker_model_reason") or None,
                payload.get("parallel_group") or None,
                payload.get("depends_on") or None,
                reason,
                tenant_id,
            )
            from app.api.pipeline_runner import _store_runner_effort
            await _store_runner_effort(conn, job_id, payload.get("reasoning_effort"), session_id, instruction, tenant_id)
            await record_resubmit_override(conn, job_id, override_reason)
            from app.services.goal_binding import has_explicit_no_goal
            if has_explicit_no_goal(instruction):
                await conn.execute(
                    """
                    UPDATE pipeline_jobs
                       SET logs = COALESCE(logs, '[]'::jsonb) || jsonb_build_array(
                           jsonb_build_object(
                               'ts', NOW()::text,
                               'event', 'goal_autolink',
                               'source', 'none',
                               'reason', 'explicit_none'
                           )
                       )
                     WHERE job_id = $1 AND tenant_id = $2::uuid
                    """,
                    job_id,
                    tenant_id,
                )
            await conn.execute("SELECT pg_notify('pipeline_new_job', $1)", job_id)
        from app.services.spec_ref import check_spec_warning
        import re
        goal_match = re.search(r"(?m)^\s*GOAL_ID:\s*([0-9a-fA-F-]{36})\s*$", instruction)
        spec_warning = await check_spec_warning(
            instruction=instruction, goal_id=payload.get("goal_id") or (goal_match[1] if goal_match else None),
            tenant_id=tenant_id, project=project, job_id=job_id, pool=pool)
        return {
            "spec_warning": spec_warning,
            "job_id": job_id,
            "status": "queued",
            "message": "Pipeline Runner API 인증 실패로 DB fallback enqueue를 수행했습니다.",
            "fallback_reason": reason,
            **warning_fields,
        }

    async def _pipeline_runner_submit_batch_db_fallback(self, payload: Dict[str, Any], reason: str) -> Any:
        from app.services import runner_repeat_guard, session_role_guard

        blocked = await session_role_guard.check("pipeline_runner_submit_batch", payload)
        if blocked:
            return json.loads(blocked)

        project = payload.get("project", "AADS")
        session_id = _resolve_bound_chat_session_id(payload.get("session_id", ""))
        parallel_group = payload.get("parallel_group", "")
        max_cycles = int(payload.get("max_cycles", 3))
        key_to_job_id: Dict[str, str] = {}
        results = []
        denial = self._mockup_fallback_denial(
            {str(item.get("key", i)): item.get("instruction", "") for i, item in enumerate(payload.get("jobs", []) or [])},
            reason)
        if denial:
            return denial

        jobs = payload.get("jobs", []) or []
        repeat_enabled = runner_repeat_guard.repeat_guard_enabled()
        blocked_keys = set()
        if repeat_enabled:
            from app.api.pipeline_runner import BatchJobItem, _repeat_guard_batch_order, _validate_batch_dependency_graph

            items = [BatchJobItem.model_validate(item) for item in jobs]
            _validate_batch_dependency_graph(items)
            by_key = {item["key"]: item for item in jobs}
            jobs = [by_key[item.key] for item in _repeat_guard_batch_order(items)]

        for item in jobs:
            key = item.get("key", "")
            if item.get("depends_on_key") in blocked_keys:
                blocked_keys.add(key)
                results.append({"key": key, "status": "blocked_dependency", "blocked": True})
                continue
            depends_on = key_to_job_id.get(item.get("depends_on_key", ""))
            result = await self._pipeline_runner_submit_db_fallback(
                {
                    "project": project,
                    "instruction": item.get("instruction", ""),
                    "session_id": session_id,
                    "max_cycles": max_cycles,
                    "size": item.get("size", "M"),
                    "worker_model": item.get("worker_model", ""),
                    "worker_model_reason": item.get("worker_model_reason", ""),
                    "reasoning_effort": item.get("reasoning_effort"),
                    "parallel_group": parallel_group,
                    "depends_on": depends_on,
                    "_mockup_gate_checked": True,
                    "goal_id": item.get("goal_id"),
                },
                reason,
            )
            if result.get("blocked"):
                blocked_keys.add(key)
            elif key and result.get("job_id"):
                key_to_job_id[key] = result["job_id"]
            results.append({"key": key, **result})

        if repeat_enabled:
            request_order = {item["key"]: idx for idx, item in enumerate(payload["jobs"])}
            results.sort(key=lambda result: request_order[result["key"]])
        return {
            "status": "queued",
            "message": "Pipeline Runner API 인증 실패로 DB fallback batch enqueue를 수행했습니다.",
            "jobs": results,
            "fallback_reason": reason,
        }

    async def _pipeline_runner_submit(self, inp: Dict[str, Any]) -> Any:
        """Pipeline Runner로 작업 제출."""
        from app.services import session_role_guard
        from app.services.approval_card_execution import current_direct_execution

        blocked = await session_role_guard.check("pipeline_runner_submit", inp)
        if blocked:
            return json.loads(blocked)
        card = current_direct_execution.get()
        if card and card.tool == "pipeline_runner_submit":
            from app.api.pipeline_runner import JobSubmitRequest, submit_runner_job

            request = JobSubmitRequest.model_validate({**inp, "session_id": card.session_id})
            return (await submit_runner_job(request, card.context)).model_dump()
        # 1순위: 현재 채팅 ContextVar
        # 2순위: 도구 호출 시 명시적으로 전달된 session_id (외부 직접 호출 fallback)
        # 3순위: 채팅 표식 없는 기존 호출에서만 SDK 활성 세션을 보조로 사용
        # 다른 채팅창 오보고 방지를 위해 프로젝트 최근 활성 세션 fallback은 금지한다.
        _session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
        if not _session_id:
            return {"error": "현재 채팅 세션 컨텍스트를 찾지 못했습니다. 같은 채팅창에서 다시 요청해 주세요."}
        import httpx
        from app.services.pipeline_runner_client import (
            INTERNAL_PIPELINE_HEADERS,
            get_pipeline_runner_api_url,
        )
        from app.services.runner_repeat_guard import submission_headers
        payload = {
            "project": inp.get("project", "AADS"),
            "instruction": inp.get("instruction", ""),
            "session_id": _session_id,
            "max_cycles": int(inp.get("max_cycles", 3)),
            "size": inp.get("size", "M"),
            **({"goal_id": inp["goal_id"]} if inp.get("goal_id") else {}),
            **({"worker_model": inp["worker_model"]} if inp.get("worker_model") else {}),
            **({"worker_model_reason": inp["worker_model_reason"]} if inp.get("worker_model_reason") else {}),
            "reasoning_effort": inp.get("reasoning_effort"),
            **({"parallel_group": inp["parallel_group"]} if inp.get("parallel_group") else {}),
            **({"depends_on": inp["depends_on"]} if inp.get("depends_on") else {}),
        }
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                get_pipeline_runner_api_url("jobs"),
                headers=submission_headers(INTERNAL_PIPELINE_HEADERS, [payload["instruction"]]),
                json=payload,
                timeout=10,
            )
            if getattr(resp, "status_code", 200) in {401, 403}:
                return await self._pipeline_runner_submit_db_fallback(
                    payload,
                    f"http_{resp.status_code}: {resp.text[:200]}",
                )
            return resp.json()

    async def _pipeline_runner_submit_batch(self, inp: Dict[str, Any]) -> Any:
        """Pipeline Runner 배치 제출 — 여러 작업을 병렬 실행."""
        from app.services import session_role_guard

        blocked = await session_role_guard.check("pipeline_runner_submit_batch", inp)
        if blocked:
            return json.loads(blocked)
        _session_id = _resolve_bound_chat_session_id(inp.get("session_id", ""))
        if not _session_id:
            return {"error": "현재 채팅 세션 컨텍스트를 찾지 못했습니다. 같은 채팅창에서 다시 요청해 주세요."}
        import httpx
        from app.services.pipeline_runner_client import (
            INTERNAL_PIPELINE_HEADERS,
            get_pipeline_runner_api_url,
        )
        from app.services.runner_repeat_guard import submission_headers
        payload = {
            "project": inp.get("project", "AADS"),
            "session_id": _session_id,
            "jobs": inp.get("jobs", []),
            "parallel_group": inp.get("parallel_group", ""),
            "max_cycles": int(inp.get("max_cycles", 3)),
        }
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                get_pipeline_runner_api_url("jobs/batch"),
                headers=submission_headers(INTERNAL_PIPELINE_HEADERS, [item.get("instruction", "") for item in payload["jobs"] or ()]),
                json=payload,
                timeout=15,
            )
            if getattr(resp, "status_code", 200) in {401, 403}:
                return await self._pipeline_runner_submit_batch_db_fallback(
                    payload,
                    f"http_{resp.status_code}: {resp.text[:200]}",
                )
            return resp.json()

    async def _pipeline_runner_status(self, inp: Dict[str, Any]) -> Any:
        """Pipeline Runner 작업 상태 조회."""
        import httpx
        from app.services.pipeline_runner_client import (
            INTERNAL_PIPELINE_HEADERS,
            get_pipeline_runner_api_url,
        )
        from urllib.parse import quote
        job_id = inp.get("job_id", "")
        scope, session_id = _resolve_task_scope(inp)
        async with httpx.AsyncClient() as client:
            if job_id:
                resp = await client.get(
                    get_pipeline_runner_api_url(f"jobs/{quote(str(job_id), safe='')}"),
                    headers=INTERNAL_PIPELINE_HEADERS,
                    timeout=10,
                )
            else:
                params = {"limit": "10"}
                if inp.get("status"):
                    params["status"] = inp["status"]
                if scope == "current_session" and session_id:
                    params["session_id"] = session_id
                resp = await client.get(
                    get_pipeline_runner_api_url("jobs"),
                    headers=INTERNAL_PIPELINE_HEADERS,
                    params=params,
                    timeout=10,
                )
            return resp.json()

    async def _pipeline_runner_approve(self, inp: Dict[str, Any]) -> Any:
        """Pipeline Runner 작업 승인/거부."""
        from app.services.approval_card_execution import current_direct_execution

        card = current_direct_execution.get()
        if card and card.tool == "pipeline_runner_approve":
            from app.api.pipeline_runner import JobApproveRequest, decide_runner_job

            request = JobApproveRequest.model_validate(inp)
            return await decide_runner_job(inp["job_id"], request, card.context)
        import httpx
        from app.services.pipeline_runner_client import (
            INTERNAL_PIPELINE_HEADERS,
            get_pipeline_runner_api_url,
        )
        job_id = inp.get("job_id", "")
        action = inp.get("action", "approve")
        payload: Dict[str, Any] = {
            "action": action,
            "feedback": inp.get("feedback", ""),
            "defer_screen_evidence": bool(inp.get("defer_screen_evidence", False)),
            "defer_reason": inp.get("defer_reason", "") or "",
        }
        for key in ("expected_commit_sha", "expected_diff_sha256", "review_id"):
            if inp.get(key) is not None:
                payload[key] = inp[key]
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                get_pipeline_runner_api_url(f"jobs/{job_id}/approve"),
                headers=INTERNAL_PIPELINE_HEADERS,
                json=payload,
                timeout=10,
            )
            result = resp.json()
        # 승인하는 세션이 스탠바이 슬롯을 쥐고 있으면 알린다. 막지는 않는다.
        if action == "approve" and isinstance(result, dict):
            from app.services.standby_slot_ownership import approval_standby_warning

            warning = await approval_standby_warning(
                str(current_chat_session_id.get("") or "").strip() or None
            )
            if warning:
                result["standby_slot_warning"] = warning
        return result

    async def _pipeline_review_adjudicate(self, inp: Dict[str, Any]) -> Any:
        """Submit a hash-bound verdict from the job's originating chat session."""
        import httpx
        from app.services.pipeline_runner_client import (
            INTERNAL_PIPELINE_HEADERS,
            get_pipeline_runner_api_url,
        )

        session_id = str(current_chat_session_id.get("") or "").strip()
        if not session_id:
            return {"error": "origin_session_missing"}
        job_id = str(inp.get("job_id") or "").strip()
        if not re.fullmatch(r"runner-[0-9a-zA-Z_-]+", job_id):
            return {"error": "invalid_job_id"}
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                get_pipeline_runner_api_url(f"jobs/{job_id}/adjudicate-review"),
                headers=INTERNAL_PIPELINE_HEADERS,
                json={
                    "caller_session_id": session_id,
                    "expected_commit_sha": inp.get("expected_commit_sha", ""),
                    "expected_diff_sha256": inp.get("expected_diff_sha256", ""),
                    "verdict": inp.get("verdict", "UNKNOWN"),
                    "findings": inp.get("findings", ""),
                },
                timeout=10,
            )
            if resp.status_code >= 400:
                return {"error": "adjudication_rejected", "status_code": resp.status_code, "detail": resp.text}
            return resp.json()

    # ── Pipeline Runner: 레거시 (Runner로 자동 전환) ──────────────────────────────

    async def _pipeline_c_status(self, inp: Dict[str, Any]) -> Any:
        """Pipeline Runner 상태 조회."""
        from app.api.ceo_chat_tools import tool_pipeline_c_status
        return await tool_pipeline_c_status(job_id=inp.get("job_id", ""))

    async def _pipeline_c_approve(self, inp: Dict[str, Any]) -> Any:
        """Pipeline Runner 승인/거부."""
        from app.api.ceo_chat_tools import tool_pipeline_c_approve
        return await tool_pipeline_c_approve(
            job_id=inp.get("job_id", ""),
            approved=inp.get("approved", False),
            reason=inp.get("reason", ""),
        )

    # ── AADS-159: 브라우저 도구 (Playwright — ceo_chat_tools 래퍼) ────────────

    async def _browser_connect(self, inp: Dict[str, Any]) -> Any:
        """Browser Bridge pairing/status/session selection."""
        from app.api.ceo_chat_tools import tool_browser_connect
        return await tool_browser_connect(
            action=inp.get("action", "status"),
            session_id=inp.get("session_id", ""),
            label=inp.get("label", "CEO local Chrome"),
            agent_id=inp.get("agent_id", ""),
            url=inp.get("url", "about:blank"),
            preferred_port=inp.get("preferred_port"),
            activate=bool(inp.get("activate", False)),
            work_key=inp.get("work_key", ""),
            tenant_id=str(inp.get("tenant_id") or ""),
        )

    async def _automation_draft(self, inp: Dict[str, Any]) -> Any:
        """대화로 업무 자동화 초안을 만들고 이어 간다. 채팅 세션에 묶인 사람(user_id) 기준으로만 동작한다."""
        from app.core.db_pool import get_pool
        from app.services import automation_draft_flow as flow

        session_id = str(current_chat_session_id.get("") or "").strip()
        tenant_id = await resolve_bound_tenant_id(explicit_session_id=session_id)
        if not session_id or not tenant_id:
            return _missing_tenant_id_result("automation_draft")
        async with get_pool().acquire() as conn:
            user_id = await conn.fetchval(
                "SELECT user_id::text FROM chat_sessions WHERE id=$1::uuid AND tenant_id=$2::uuid",
                session_id, tenant_id,
            )
        if not user_id:
            return {"error": "user_required", "message": "automation_draft requires a user-bound chat session"}
        actor = flow.Actor(tenant_id=tenant_id, user=str(user_id), is_admin=False)
        action = str(inp.get("action") or "").strip().lower()
        draft_id = str(inp.get("draft_id") or "").strip()
        expected = str(inp.get("expected_state") or "")
        try:
            if action == "start":
                return await flow.start(actor, str(inp.get("text") or ""), session_id)
            if not draft_id:
                return {"error": "draft_id_required"}
            if action == "status":
                return await flow.get(actor, draft_id)
            if action == "confirm":
                return await flow.confirm_intent(actor, draft_id, expected, bool(inp.get("domain_confirmed")))
            if action == "credential":
                return await flow.choose_credential(
                    actor, draft_id, str(inp.get("credential_id") or "") or None, bool(inp.get("request_new")),
                )
            if action == "demo":
                return await flow.start_demo(actor, draft_id, expected)
            if action == "review":
                if not isinstance(inp.get("ok"), bool):
                    return {"error": "ok_required"}
                return await flow.review(actor, draft_id, inp["ok"], inp.get("reason_code"))
        except flow.FlowError as exc:
            return {"error": exc.code, "status_code": exc.status_code, **exc.extra}
        return {"error": "unknown_action", "valid_actions": ["start", "confirm", "credential", "demo", "review", "status"]}

    async def _smart_browser(self, inp: Dict[str, Any]) -> Any:
        """Session-bound entry point for approved recipes and E2E registration."""
        action = str(inp.get("action") or "").strip().lower()
        session_id = str(current_chat_session_id.get("") or "").strip()
        tenant_id = await resolve_bound_tenant_id(
            explicit_tenant_id=inp.get("tenant_id"),
            explicit_session_id=session_id,
        )
        if not session_id or not tenant_id:
            return _missing_tenant_id_result("smart_browser")

        if action == "list":
            from app.services.work_recipe.store import list_recipes

            rows = await list_recipes(tenant_id=tenant_id)
            drafts: list[Dict[str, Any]] = []
            try:
                from app.services.work_recipe.auto_record import list_pending_drafts

                drafts = await list_pending_drafts(tenant_id)
            except Exception as exc:
                logger.warning("smart_browser_list_drafts_failed err=%s", type(exc).__name__)
            return {
                "status": "ok",
                "session_id": session_id,
                "drafts": drafts,
                "drafts_note": "drafts 는 승인 대기 초안이다. run 은 approved recipes 만 실행한다.",
                "recipes": [
                    {
                        "id": str(row.get("id") or ""),
                        "name": row.get("name"),
                        "domain": row.get("domain"),
                        "version": row.get("version"),
                        "max_risk": row.get("max_risk"),
                        "enabled": row.get("enabled"),
                    }
                    for row in rows
                ],
            }

        if action == "run":
            directive = str(inp.get("directive") or "").strip()
            if not directive:
                return {"error": "directive_required"}
            from uuid import uuid4

            from app.services.channel_router import (
                ChannelRouter,
                directive_from_authenticated_context,
            )
            from app.services.work_recipe.approval import ApprovalRequired
            from app.services.work_recipe.orchestrator import RecipeConfirmation, run_directive
            from app.services.work_recipe.vault_reference import VaultReferenceError

            payload = {"directive": directive, "inputs": inp.get("inputs") or {}}
            if inp.get("auth_task_id"):
                payload["auth_task_id"] = str(inp["auth_task_id"])
            if inp.get("confirmed_draft_id"):
                payload["confirmed_draft_id"] = str(inp["confirmed_draft_id"])
            envelope = directive_from_authenticated_context(
                {
                    "tenant": {"id": tenant_id},
                    "membership": {"user_id": f"chat-session:{session_id}"},
                },
                session_id=session_id,
                correlation_id=str(uuid4()),
                payload=payload,
                capabilities=frozenset({"recipe.execute"}),
            )
            intent = ChannelRouter().route_directive(envelope, capability="recipe.execute")
            try:
                result = await run_directive(
                    directive,
                    tenant_id,
                    inputs=payload["inputs"],
                    browser_session_id=inp.get("browser_session_id"),
                    browser_work_key=inp.get("browser_work_key"),
                    triggered_by=f"chat:{session_id}",
                    action_intent=intent,
                )
            except ApprovalRequired as exc:
                return {
                    "status": "approval_required",
                    "approval_id": exc.approval_id,
                    "run_id": str(exc.run_id) if exc.run_id else None,
                    "risk": exc.risk_level,
                }
            except VaultReferenceError as exc:
                return {**exc.to_response(), "session_id": session_id}
            if result is None:
                return {"error": "matching_recipe_not_found", "session_id": session_id}
            if isinstance(result, RecipeConfirmation):
                return {"status": "confirmation_required", "session_id": session_id, **result.to_dict()}
            return {"status": "executed", "session_id": session_id, "result": result.to_dict()}

        if action == "register_e2e":
            evidence = inp.get("e2e_evidence")
            name = str(inp.get("recipe_name") or "").strip()
            domain = str(inp.get("domain") or "").strip()
            steps = inp.get("steps")
            if not name or not domain or not isinstance(steps, list) or not steps:
                return {"error": "recipe_name_domain_and_steps_required"}

            from app.services.browser_recipe_registry import (
                COUPANGEATS_LOGIN_FRAGMENTS, attest_coupangeats_live_screen,
                build_coupangeats_registration_candidate,
            )
            if name in {part["name"] for part in COUPANGEATS_LOGIN_FRAGMENTS}:
                try:
                    if domain != "store.coupangeats.com":
                        raise ValueError("coupangeats_domain_mismatch")
                    if any(not isinstance(step, dict) for step in steps):
                        raise ValueError("invalid_recipe_step")
                    observed_steps = [
                        {key: value for key, value in step.items() if key != "phase"}
                        for step in steps if step.get("phase") != "verify"
                    ]
                    observed_verify = inp.get("verify") or [
                        {key: value for key, value in step.items() if key != "phase"}
                        for step in steps if step.get("phase") == "verify"
                    ]
                    from app.services.work_recipe.schema import WorkRecipe
                    from app.services.work_recipe.orchestrator import _scoped_inputs

                    secret_names = (
                        ["vault_username", "vault_password"] if name == "coupangeats_02_vault_fill"
                        else ["vault_username", "vault_store"] if name == "coupangeats_03_login_confirm"
                        else []
                    )
                    scope_recipe = WorkRecipe.from_dict({
                        "name": name, "domain": domain,
                        "inputs": [{"name": item, "secret": True} for item in secret_names],
                        "steps": [{"action": "snapshot", "selector": "body"}],
                    })
                    values = await _scoped_inputs(scope_recipe, inp.get("inputs") or {})
                    if any(not values.get(item) for item in secret_names):
                        raise ValueError("coupangeats_scoped_vault_inputs_required")
                    evidence, trusted = await attest_coupangeats_live_screen(
                        tenant_id=tenant_id, chat_session_id=session_id,
                        fragment_name=name,
                        browser_session_id=str(inp.get("browser_session_id") or ""),
                        browser_work_key=str(inp.get("browser_work_key") or ""),
                        observed_verify=observed_verify, values=values,
                    )
                    recipe = build_coupangeats_registration_candidate(
                        fragment_name=name, observed_steps=observed_steps,
                        observed_verify=observed_verify,
                        screen_evidence=evidence, trusted_evidence=trusted,
                    )
                except ValueError as exc:
                    return {"error": str(exc)}
                from app.services.work_recipe.registration import request_registration

                registration = await request_registration(
                    recipe, tenant_id=tenant_id, requested_by=f"chat:{session_id}"
                )
                from app.services.work_recipe.approval_notifier import notify_pending_created

                await notify_pending_created(registration)
                from app.services.work_recipe.approval_card import propose_card

                card = await propose_card(registration, chat_session_id=session_id)
                return {"status": "approval_required", "session_id": session_id,
                        "registration": registration, "approval_card": card.get("status")}

            from app.services.work_recipe.draft_registration import register_generic_draft

            outcome = await register_generic_draft(tenant_id=tenant_id, session_id=session_id, inp=inp)
            if outcome.get("error"):
                return {"error": outcome["error"]}
            from app.services.work_recipe.approval_card import propose_card

            card = await propose_card(outcome["registration"], chat_session_id=session_id)
            return {
                "status": "approval_required",
                "session_id": session_id,
                "registration": outcome["registration"],
                "approval_card": card.get("status"),
            }

        if action == "register_batch":
            from app.services.work_recipe.draft_registration import register_draft_batch

            return await register_draft_batch(tenant_id=tenant_id, session_id=session_id, inp=inp)

        if action == "capture_evidence":
            from app.services.work_recipe.dom_evidence import DomEvidenceError, issue_dom_evidence

            try:
                issued = await issue_dom_evidence(
                    tenant_id=tenant_id, chat_session_id=session_id, agent=f"chat:{session_id}",
                    url=str(inp.get("url") or inp.get("domain") or ""), verify=inp.get("verify"),
                    browser_session_id=str(inp.get("browser_session_id") or ""),
                    browser_work_key=str(inp.get("browser_work_key") or ""),
                    run_id=str(inp.get("run_id") or ""), lane=str(inp.get("lane") or ""),
                )
            except (ValueError, DomEvidenceError) as exc:
                return {"error": str(exc)}
            return {"status": "evidence_issued", "session_id": session_id, "e2e_evidence": issued}

        return {"error": "unsupported_action", "allowed": ["list", "run", "register_e2e", "register_batch", "capture_evidence"]}

    async def _browser_navigate(self, inp: Dict[str, Any]) -> Any:
        """브라우저로 URL 이동."""
        url = inp.get("url", "")
        if not url:
            return {"error": "url 필수"}
        browser_session_id = inp.get("browser_session_id", "")
        browser_work_key = inp.get("browser_work_key", "")
        from app.api.ceo_chat_tools import tool_browser_navigate
        return await tool_browser_navigate(
            url,
            browser_session_id=browser_session_id,
            browser_work_key=browser_work_key,
            browser_lane=str(inp.get("browser_lane") or ""),
            tenant_id=str(inp.get("tenant_id") or ""),
        )

    async def _browser_snapshot(self, inp: Dict[str, Any]) -> Any:
        """현재 페이지 접근성 트리 추출 (텍스트 기반 UI 분석)."""
        browser_session_id = inp.get("browser_session_id", "")
        browser_work_key = inp.get("browser_work_key", "")
        from app.api.ceo_chat_tools import tool_browser_snapshot
        return await tool_browser_snapshot(
            browser_session_id=browser_session_id,
            browser_work_key=browser_work_key,
            browser_lane=str(inp.get("browser_lane") or ""),
        )

    async def _browser_screenshot(self, inp: Dict[str, Any]) -> Any:
        """현재 페이지 PNG 스크린샷 촬영."""
        browser_session_id = inp.get("browser_session_id", "")
        browser_work_key = inp.get("browser_work_key", "")
        from app.api.ceo_chat_tools import tool_browser_screenshot
        return await tool_browser_screenshot(
            browser_session_id=browser_session_id,
            browser_work_key=browser_work_key,
            browser_lane=str(inp.get("browser_lane") or ""),
        )

    async def _browser_click(self, inp: Dict[str, Any]) -> Any:
        """CSS selector로 요소 클릭."""
        selector = inp.get("selector", "")
        if not selector:
            return {"error": "selector 필수"}
        browser_session_id = inp.get("browser_session_id", "")
        browser_work_key = inp.get("browser_work_key", "")
        from app.api.ceo_chat_tools import tool_browser_click
        return await tool_browser_click(
            selector,
            browser_session_id=browser_session_id,
            browser_work_key=browser_work_key,
            browser_lane=str(inp.get("browser_lane") or ""),
            tenant_id=str(inp.get("tenant_id") or ""),
        )

    async def _browser_fill(self, inp: Dict[str, Any]) -> Any:
        """입력 필드에 텍스트 채우기."""
        selector = inp.get("selector", "")
        value = inp.get("value", "")
        if not selector:
            return {"error": "selector 필수"}
        browser_session_id = inp.get("browser_session_id", "")
        browser_work_key = inp.get("browser_work_key", "")
        from app.api.ceo_chat_tools import tool_browser_fill
        return await tool_browser_fill(
            selector,
            value,
            browser_session_id=browser_session_id,
            browser_work_key=browser_work_key,
            browser_lane=str(inp.get("browser_lane") or ""),
            tenant_id=str(inp.get("tenant_id") or ""),
            credential_id=str(inp.get("credential_id") or ""),
        )

    async def _browser_press_key(self, inp: Dict[str, Any]) -> Any:
        """브라우저 키 입력."""
        key = inp.get("key", "")
        if not key:
            return {"error": "key 필수"}
        from app.api.ceo_chat_tools import tool_browser_press_key
        return await tool_browser_press_key(
            key,
            selector=inp.get("selector", ""),
            browser_session_id=inp.get("browser_session_id", ""),
            browser_work_key=inp.get("browser_work_key", ""),
            browser_lane=str(inp.get("browser_lane") or ""),
            tenant_id=str(inp.get("tenant_id") or ""),
        )

    async def _browser_select_option(self, inp: Dict[str, Any]) -> Any:
        """select 옵션 선택."""
        selector = inp.get("selector", "")
        if not selector:
            return {"error": "selector 필수"}
        from app.api.ceo_chat_tools import tool_browser_select_option
        return await tool_browser_select_option(
            selector,
            inp.get("value", ""),
            browser_session_id=inp.get("browser_session_id", ""),
            browser_work_key=inp.get("browser_work_key", ""),
            browser_lane=str(inp.get("browser_lane") or ""),
        )

    async def _browser_check(self, inp: Dict[str, Any]) -> Any:
        """체크박스/라디오 상태 설정."""
        selector = inp.get("selector", "")
        if not selector:
            return {"error": "selector 필수"}
        from app.api.ceo_chat_tools import tool_browser_check
        return await tool_browser_check(
            selector,
            checked=bool(inp.get("checked", True)),
            browser_session_id=inp.get("browser_session_id", ""),
            browser_work_key=inp.get("browser_work_key", ""),
            browser_lane=str(inp.get("browser_lane") or ""),
        )

    async def _browser_upload_file(self, inp: Dict[str, Any]) -> Any:
        """file input에 파일 지정."""
        selector = inp.get("selector", "")
        if not selector:
            return {"error": "selector 필수"}
        from app.api.ceo_chat_tools import tool_browser_upload_file
        return await tool_browser_upload_file(
            selector,
            file_paths=inp.get("file_paths"),
            file_path=inp.get("file_path", ""),
            browser_session_id=inp.get("browser_session_id", ""),
            browser_work_key=inp.get("browser_work_key", ""),
            browser_lane=str(inp.get("browser_lane") or ""),
        )

    async def _browser_download(self, inp: Dict[str, Any]) -> Any:
        """브라우저 다운로드 실행."""
        selector = inp.get("selector", "")
        if not selector:
            return {"error": "selector 필수"}
        from app.api.ceo_chat_tools import tool_browser_download
        return await tool_browser_download(
            selector,
            download_dir=inp.get("download_dir", ""),
            timeout_seconds=float(inp.get("timeout_seconds", 60) or 60),
            browser_session_id=inp.get("browser_session_id", ""),
            browser_work_key=inp.get("browser_work_key", ""),
            browser_lane=str(inp.get("browser_lane") or ""),
        )

    async def _browser_tab_list(self, inp: Dict[str, Any]) -> Any:
        """열린 탭 목록 반환."""
        browser_session_id = inp.get("browser_session_id", "")
        browser_work_key = inp.get("browser_work_key", "")
        from app.api.ceo_chat_tools import tool_browser_tab_list
        return await tool_browser_tab_list(
            browser_session_id=browser_session_id,
            browser_work_key=browser_work_key,
            browser_lane=str(inp.get("browser_lane") or ""),
        )

    async def _browser_clear_site_session(self, inp: Dict[str, Any]) -> Any:
        """서버 레인 작업공간의 지정 사이트 로그인 기록만 비운다."""
        from app.api.ceo_chat_tools import tool_browser_clear_site_session
        return await tool_browser_clear_site_session(
            browser_work_key=str(inp.get("browser_work_key") or ""),
            origin=str(inp.get("origin") or ""),
            browser_session_id=str(inp.get("browser_session_id") or ""),
            browser_lane=str(inp.get("browser_lane") or ""),
        )

    async def _browser_dismiss_site_popups(self, inp: Dict[str, Any]) -> Any:
        """서버 레인 허용목록 사이트의 공지 팝업을 '닫기'로만 닫는다."""
        from app.api.ceo_chat_tools import tool_browser_dismiss_site_popups
        return await tool_browser_dismiss_site_popups(
            browser_work_key=str(inp.get("browser_work_key") or ""),
            max_close=inp.get("max_close"),
            browser_session_id=str(inp.get("browser_session_id") or ""),
            browser_lane=str(inp.get("browser_lane") or ""),
            tenant_id=str(inp.get("tenant_id") or ""),
        )

    async def _semantic_code_search(self, inp: Dict[str, Any]) -> Any:
        """AADS-188B: ChromaDB 벡터 기반 시맨틱 코드 검색."""
        query = inp.get("query", "")
        if not query:
            return {"error": "query 필수"}
        project = inp.get("project") or None
        top_k = min(int(inp.get("top_k", 5)), 20)

        from app.services.semantic_code_search import SemanticCodeSearch
        svc = SemanticCodeSearch()

        if not svc._is_available():
            return {
                "error": "ChromaDB 미초기화",
                "hint": "먼저 index_project를 실행하세요 (예: code_indexer.index_project('AADS'))",
            }

        try:
            results = await asyncio.wait_for(
                svc.search(query, project=project, top_k=top_k),
                timeout=30.0,
            )
        except asyncio.TimeoutError:
            return {"error": "timeout — 30초 초과"}

        return {
            "query": query,
            "project_filter": project,
            "results": results,
            "total": len(results),
        }

    async def _aag_findings(self, inp: Dict[str, Any]) -> str:
        from app.services.aag_tools import aag_findings_text

        return await aag_findings_text(
            project=str(inp.get("project") or "AADS"),
            rule=inp.get("rule"), severity=inp.get("severity"),
            path_prefix=inp.get("path_prefix"), limit=inp.get("limit", 50),
            repository_id=inp.get("repository_id"), target_ref=inp.get("target_ref"),
            governance_scope=str(inp.get("governance_scope") or "default"),
        )

    async def _aag_brief(self, inp: Dict[str, Any]) -> str:
        from app.services.aag_tools import aag_brief_text

        return await aag_brief_text(
            project=str(inp.get("project") or "AADS"),
            target=str(inp.get("target") or ""),
            repository_id=inp.get("repository_id"), target_ref=inp.get("target_ref"),
            governance_scope=str(inp.get("governance_scope") or "default"),
        )

    # ── 첨부파일 재읽기 도구 ─────────────────────────────────────────────────

    async def _read_uploaded_file(self, inp: Dict[str, Any]) -> Any:
        """워크스페이스에 업로드된 파일을 읽거나 목록 반환."""
        filename = inp.get("filename", "").strip()
        workspace_id = inp.get("workspace_id", "").strip()
        max_chars = int(inp.get("max_chars", 100000))

        import uuid as _uuid

        from app.core.db_pool import get_pool

        # 현재 채팅 세션의 첨부(chat_files)를 drive 보다 먼저 본다. 세션이 없으면(MCP 브리지 등) 기존 동작.
        session_id = str(current_chat_session_id.get("") or "").strip()
        sess_uuid = None
        if session_id:
            try:
                sess_uuid = _uuid.UUID(session_id)
            except ValueError:
                sess_uuid = None

        if filename and sess_uuid is not None:
            chat_file_result = await self._read_chat_files_fallback(filename, max_chars)
            if chat_file_result is not None:
                return chat_file_result

        file_uuid = None
        if filename:
            try:
                file_uuid = _uuid.UUID(filename)
            except ValueError:
                file_uuid = None

        session_files: list = []
        pool = get_pool()
        async with pool.acquire() as conn:
            ws_filter = _uuid.UUID(workspace_id) if workspace_id else None

            if not filename and sess_uuid is not None:
                session_files = await conn.fetch(
                    "SELECT id, original_name, mime_type, file_size, created_at "
                    "FROM chat_files WHERE session_id = $1::uuid "
                    "ORDER BY created_at DESC LIMIT 20",
                    sess_uuid,
                )

            # 파일명 검색 또는 전체 목록
            if filename:
                rows = []
                if file_uuid is not None:
                    # file_id 로 직접 조회해도 workspace_id 격리 조건은 파일명 조회와 동일하게 적용한다.
                    if ws_filter:
                        rows = await conn.fetch(
                            "SELECT id, filename, file_path, file_type, file_size, created_at "
                            "FROM chat_drive_files WHERE id = $1 AND workspace_id = $2 LIMIT 1",
                            file_uuid, ws_filter,
                        )
                    else:
                        rows = await conn.fetch(
                            "SELECT id, filename, file_path, file_type, file_size, created_at "
                            "FROM chat_drive_files WHERE id = $1 LIMIT 1",
                            file_uuid,
                        )
                if not rows and ws_filter:
                    rows = await conn.fetch(
                        "SELECT id, filename, file_path, file_type, file_size, created_at "
                        "FROM chat_drive_files WHERE workspace_id = $1 AND filename ILIKE $2 "
                        "ORDER BY created_at DESC LIMIT 10",
                        ws_filter, f"%{filename}%",
                    )
                elif not rows:
                    rows = await conn.fetch(
                        "SELECT id, filename, file_path, file_type, file_size, created_at "
                        "FROM chat_drive_files WHERE filename ILIKE $1 "
                        "ORDER BY created_at DESC LIMIT 10",
                        f"%{filename}%",
                    )
            else:
                if ws_filter:
                    rows = await conn.fetch(
                        "SELECT id, filename, file_path, file_type, file_size, created_at "
                        "FROM chat_drive_files WHERE workspace_id = $1 "
                        "ORDER BY created_at DESC LIMIT 20",
                        ws_filter,
                    )
                else:
                    rows = await conn.fetch(
                        "SELECT id, filename, file_path, file_type, file_size, created_at "
                        "FROM chat_drive_files "
                        "ORDER BY created_at DESC LIMIT 20",
                    )

        # 세션이 있으면 위에서 세션 범위 조회를 이미 했다. 세션이 없을 때만 기존 전체 조회로 내려간다.
        if not rows and filename and sess_uuid is None:
            chat_file_result = await self._read_chat_files_fallback(filename, max_chars)
            if chat_file_result is not None:
                return chat_file_result

        if session_files:
            file_list = [
                {"source": "chat_files", "file_id": str(r["id"]), "filename": r["original_name"],
                 "type": r["mime_type"], "size": r["file_size"], "created_at": str(r["created_at"])[:19],
                 "uploaded": str(r["created_at"])[:19]}
                for r in session_files
            ]
            file_list += [
                {"source": "drive", "file_id": str(r["id"]), "filename": r["filename"],
                 "type": r["file_type"], "size": r["file_size"], "created_at": str(r["created_at"])[:19],
                 "uploaded": str(r["created_at"])[:19]}
                for r in rows
            ]
            return {"status": "list", "files": file_list, "total": len(file_list),
                    "hint": "특정 파일을 읽으려면 filename에 파일명 또는 file_id를 지정하세요. "
                            "source=chat_files 는 현재 채팅에 첨부된 파일입니다."}

        if not rows:
            return {"status": "not_found", "message": f"'{filename}' 파일을 찾을 수 없습니다.", "hint": "filename을 비워서 전체 목록을 조회해 보세요."}

        # 1건이면 내용 읽기, 여러 건이면 목록 반환
        if len(rows) == 1 or (filename and len(rows) >= 1):
            target = rows[0]
            fpath = target["file_path"]
            fname = target["filename"]

            if not os.path.isfile(fpath):
                return {"status": "file_missing", "filename": fname, "path": fpath, "message": "디스크에서 파일을 찾을 수 없습니다."}

            ext = os.path.splitext(fpath)[1].lower()
            text_exts = {".txt", ".md", ".csv", ".json", ".py", ".js", ".ts", ".html", ".css",
                         ".yaml", ".yml", ".toml", ".sh", ".sql", ".log", ".xml", ".ini", ".cfg", ".conf"}
            if ext in text_exts:
                try:
                    with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                        content = f.read(max_chars)
                    return {
                        "status": "ok",
                        "filename": fname,
                        "file_size": target["file_size"],
                        "content": content,
                        "truncated": len(content) >= max_chars,
                    }
                except Exception as e:
                    return {"status": "read_error", "filename": fname, "error": str(e)}
            else:
                return {"status": "binary_file", "filename": fname, "file_type": ext, "file_size": target["file_size"],
                        "message": f"바이너리 파일({ext})은 텍스트로 읽을 수 없습니다."}

        # 여러 건 → 목록
        file_list = [
            {"source": "drive", "file_id": str(r["id"]), "filename": r["filename"],
             "type": r["file_type"], "size": r["file_size"],
             "created_at": str(r["created_at"])[:19], "uploaded": str(r["created_at"])[:19]}
            for r in rows
        ]
        return {"status": "list", "files": file_list, "total": len(file_list),
                "hint": "특정 파일을 읽으려면 filename에 정확한 이름을 지정하세요."}



    async def _read_chat_files_fallback(self, query: str, max_chars: int = 100000) -> Optional[Dict[str, Any]]:
        """chat_drive_files 에 없을 때 채팅 첨부 테이블 chat_files 에서 찾는다.

        현재 세션이 있으면 그 세션 첨부만, 없으면 전체에서 파일명 ILIKE 또는 file_id(uuid) 로 매칭한다.
        붙여넣은 이미지는 여기에만 저장된다. 못 찾으면 None.
        """
        import uuid as _uuid

        from app.core.db_pool import get_pool

        session_id = str(current_chat_session_id.get("") or "").strip()
        file_uuid = None
        try:
            file_uuid = _uuid.UUID(query)
        except (ValueError, AttributeError):
            pass
        sess_uuid = None
        if session_id:
            try:
                sess_uuid = _uuid.UUID(session_id)
            except ValueError:
                sess_uuid = None

        # 현재 세션이 있으면 다른 세션 첨부는 file_id 로도 파일명으로도 읽지 못한다.
        # 세션이 없을 때(MCP 브리지 등)만 기존의 전체 조회를 유지한다.
        if session_id and sess_uuid is None:
            return None

        cols = "id, session_id, original_name, mime_type, file_size, storage_path, created_at"
        async with get_pool().acquire() as conn:
            if file_uuid is not None:
                if sess_uuid is not None:
                    row = await conn.fetchrow(
                        f"SELECT {cols} FROM chat_files WHERE id = $1 AND session_id = $2::uuid",
                        file_uuid, sess_uuid,
                    )
                else:
                    row = await conn.fetchrow(f"SELECT {cols} FROM chat_files WHERE id = $1", file_uuid)
            elif sess_uuid is not None:
                row = await conn.fetchrow(
                    f"SELECT {cols} FROM chat_files WHERE original_name ILIKE $1 "
                    "AND session_id = $2::uuid ORDER BY created_at DESC LIMIT 1",
                    f"%{query}%", sess_uuid,
                )
            else:
                row = await conn.fetchrow(
                    f"SELECT {cols} FROM chat_files WHERE original_name ILIKE $1 "
                    "ORDER BY created_at DESC LIMIT 1",
                    f"%{query}%",
                )
        if not row:
            return None

        fpath = row["storage_path"]
        fname = row["original_name"]
        base = {
            "file_id": str(row["id"]),
            "filename": fname,
            "media_type": row["mime_type"],
            "file_size": row["file_size"],
            "path": fpath,
        }
        if not fpath or not os.path.isfile(fpath):
            return {"status": "file_missing",
                    "message": "DB 기록은 있으나 원본이 서버에 없음(재배포로 유실 가능)", **base}
        if str(row["mime_type"] or "").startswith("image/"):
            return {
                "status": "image",
                **base,
                "hint": (
                    "도구 결과로는 이미지 픽셀을 다시 볼 수 없어 메타만 반환합니다. "
                    "이미지가 첨부된 턴의 응답을 재개할 때는 자동으로 다시 첨부됩니다."
                ),
            }
        text_exts = {".txt", ".md", ".csv", ".json", ".py", ".js", ".ts", ".html", ".css",
                     ".yaml", ".yml", ".toml", ".sh", ".sql", ".log", ".xml", ".ini", ".cfg", ".conf"}
        ext = os.path.splitext(fpath)[1].lower()
        if ext in text_exts:
            with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read(max_chars)
            return {"status": "ok", "filename": fname, "file_size": row["file_size"], "content": content,
                    "truncated": len(content) >= max_chars}
        if ext in (".xlsx", ".xls"):
            def _xlsx_to_csv_text() -> tuple:
                import csv as _csv
                import io as _io

                from openpyxl import load_workbook

                wb = load_workbook(fpath, read_only=True, data_only=True)
                try:
                    out = ""
                    for sheet_name in wb.sheetnames:
                        buf = _io.StringIO()
                        writer = _csv.writer(buf)
                        for r in wb[sheet_name].iter_rows(values_only=True):
                            writer.writerow([("" if c is None else str(c)) for c in r])
                            if len(out) + buf.tell() > max_chars:
                                break
                        out += f"## Sheet: {sheet_name}\n{buf.getvalue()}\n"
                        if len(out) > max_chars:
                            return out[:max_chars], True
                    return out, False
                finally:
                    wb.close()

            try:
                content, truncated = await asyncio.to_thread(_xlsx_to_csv_text)
            except Exception as e:
                return {"status": "read_error", "filename": fname, "file_size": row["file_size"],
                        "error": f"엑셀 파싱 실패: {type(e).__name__}: {e}",
                        "message": "파일은 서버에 있으나 내용을 읽지 못했습니다(없는 파일이 아님)."}
            return {"status": "ok", "filename": fname, "file_size": row["file_size"], "content": content,
                    "truncated": truncated}
        return {"status": "binary_file", **base,
                "message": "바이너리 파일은 텍스트로 읽을 수 없습니다."}

    async def _add_agenda(self, inp: Dict[str, Any]) -> Any:
        """자동 생성 stub — ceo_chat_tools.execute_tool로 위임."""
        from app.api.ceo_chat_tools import execute_tool
        return await execute_tool("add_agenda", inp, "", "")

    async def _decide_agenda(self, inp: Dict[str, Any]) -> Any:
        """자동 생성 stub — ceo_chat_tools.execute_tool로 위임."""
        from app.api.ceo_chat_tools import execute_tool
        return await execute_tool("decide_agenda", inp, "", "")

    async def _get_agenda(self, inp: Dict[str, Any]) -> Any:
        """자동 생성 stub — ceo_chat_tools.execute_tool로 위임."""
        from app.api.ceo_chat_tools import execute_tool
        return await execute_tool("get_agenda", inp, "", "")

    async def _list_agendas(self, inp: Dict[str, Any]) -> Any:
        """자동 생성 stub — ceo_chat_tools.execute_tool로 위임."""
        from app.api.ceo_chat_tools import execute_tool
        return await execute_tool("list_agendas", inp, "", "")

    async def _search_agendas(self, inp: Dict[str, Any]) -> Any:
        """자동 생성 stub — ceo_chat_tools.execute_tool로 위임."""
        from app.api.ceo_chat_tools import execute_tool
        return await execute_tool("search_agendas", inp, "", "")

    async def _update_agenda(self, inp: Dict[str, Any]) -> Any:
        """자동 생성 stub — ceo_chat_tools.execute_tool로 위임."""
        from app.api.ceo_chat_tools import execute_tool
        return await execute_tool("update_agenda", inp, "", "")

    # ── 유령 도구 해소: 12개 핸들러 (클래스 내부) ────────────────────────────

    async def _generate_image(self, inp: Dict[str, Any]) -> Any:
        """이미지 생성."""
        from app.services.media_generation_service import media_generation_service

        return await media_generation_service.generate_image(
            inp.get("prompt", ""),
            inp.get("size", "1024x1024"),
            model_id=inp.get("model_id"),
            provider=inp.get("provider"),
            session_id=inp.get("session_id") or _resolve_bound_chat_session_id(),
            browser_work_key=inp.get("browser_work_key"),
            target_url=inp.get("target_url"),
        )

    async def _edit_image(self, inp: Dict[str, Any]) -> Any:
        """이미지 편집."""
        from app.services.media_generation_service import media_generation_service

        input_refs = {
            key: inp.get(key)
            for key in ("image_path", "image_url", "image_data", "mask_path", "input_image_path")
            if inp.get(key)
        }
        return await media_generation_service.edit_image(
            inp.get("prompt", ""),
            input_refs=input_refs,
            size=inp.get("size", "1024x1024"),
            model_id=inp.get("model_id"),
            provider=inp.get("provider"),
            session_id=inp.get("session_id") or _resolve_bound_chat_session_id(),
        )

    async def _generate_video(self, inp: Dict[str, Any]) -> Any:
        """비동기 동영상 생성 job 생성."""
        from app.services.media_generation_service import media_generation_service

        return await media_generation_service.generate_video(
            inp.get("prompt", ""),
            input_refs=inp.get("input_refs") or {},
            model_id=inp.get("model_id"),
            provider=inp.get("provider"),
            session_id=inp.get("session_id") or _resolve_bound_chat_session_id(),
        )

    async def _video_status(self, inp: Dict[str, Any]) -> Any:
        """동영상 생성 job 상태 조회."""
        from app.services.media_generation_service import media_generation_service

        return await media_generation_service.video_status(inp.get("job_id", ""))

    async def _video_download(self, inp: Dict[str, Any]) -> Any:
        """동영상 결과 저장/메타데이터 반환."""
        from app.services.media_generation_service import media_generation_service

        return await media_generation_service.video_download(
            inp.get("job_id", ""),
            output_dir=inp.get("output_dir"),
        )

    async def _local_model_queue_status(self, inp: Dict[str, Any]) -> Any:
        """CEO PC 로컬 모델 설치 큐/연결 상태 조회."""
        from app.services.local_model_manager import local_model_manager

        return await local_model_manager.queue_status(
            agent_id=inp.get("agent_id", ""),
            include_items=bool(inp.get("include_items", True)),
        )

    async def _local_model_install_test(self, inp: Dict[str, Any]) -> Any:
        """단일 로컬 모델 큐 항목 prepare/install/test."""
        from app.services.local_model_manager import local_model_manager

        return await local_model_manager.run_install_test(
            item_id=inp.get("item_id", ""),
            action=inp.get("action", "prepare"),
            agent_id=inp.get("agent_id", ""),
            allow_install=bool(inp.get("allow_install", False)),
            allow_download=bool(inp.get("allow_download", False)),
            timeout_seconds=float(inp.get("timeout_seconds", 900) or 900),
        )

    async def _generate_music(self, inp: Dict[str, Any]) -> Any:
        """local_music 비동기 job 생성."""
        from app.services.media_generation_service import media_generation_service

        return await media_generation_service.generate_music(
            inp.get("prompt", ""),
            input_refs=inp.get("input_refs") or {},
            model_id=inp.get("model_id"),
            provider=inp.get("provider") or "pc_local",
            session_id=inp.get("session_id") or _resolve_bound_chat_session_id(),
        )

    async def _generate_three_d_asset(self, inp: Dict[str, Any]) -> Any:
        """local_3d 비동기 job 생성."""
        from app.services.media_generation_service import media_generation_service

        return await media_generation_service.generate_3d(
            inp.get("prompt", ""),
            input_refs=inp.get("input_refs") or {},
            model_id=inp.get("model_id"),
            provider=inp.get("provider") or "pc_local",
            session_id=inp.get("session_id") or _resolve_bound_chat_session_id(),
        )

    async def _media_job_status(self, inp: Dict[str, Any]) -> Any:
        """공통 media_generation_jobs 상태 조회."""
        from app.services.media_generation_service import media_generation_service

        return await media_generation_service.media_status(inp.get("job_id", ""))

    async def _send_telegram(self, inp: Dict[str, Any]) -> Any:
        """텔레그램 메시지 전송."""
        from app.services.telegram_bot import get_telegram_bot
        bot = get_telegram_bot()
        if bot and bot.is_ready:
            outcome = await bot.send_message(inp.get("message", ""))
            if outcome["ok"]:
                return "텔레그램 전송 완료"
            return {"error": f"텔레그램 전송 실패({outcome['reason']}): {outcome['error']}", "reason": outcome["reason"]}
        return {"error": "텔레그램 봇 미설정", "reason": "not_configured"}

    async def _fact_check(self, inp: Dict[str, Any]) -> Any:
        """단일 팩트체크."""
        from app.services.fact_checker import FactChecker
        checker = FactChecker()
        result = await checker.check(inp.get("claim", ""))
        return result.to_dict()

    async def _fact_check_multiple(self, inp: Dict[str, Any]) -> Any:
        """다중 팩트체크."""
        from app.services.fact_checker import FactChecker
        checker = FactChecker()
        results = await checker.check_multiple(inp.get("claims", []))
        return [r.to_dict() for r in results]

    async def _execute_sandbox(self, inp: Dict[str, Any]) -> Any:
        """샌드박스 코드 실행."""
        from app.services.sandbox import execute_code
        result = await execute_code(
            inp.get("code", ""),
            inp.get("language", "python"),
            inp.get("timeout", 30),
        )
        return result

    async def _search_logs(self, inp: Dict[str, Any]) -> Any:
        """Docker 컨테이너 로그 검색."""
        from app.api.ceo_chat_tools import tool_search_logs
        return await tool_search_logs(inp.get("source", ""), inp.get("keyword"))

    async def _send_alert_message(self, inp: Dict[str, Any]) -> Any:
        """레벨 지정 알림 메시지 전송."""
        from app.services.telegram_bot import get_telegram_bot
        bot = get_telegram_bot()
        level = inp.get("level", "info")
        msg = f"[{level.upper()}] {inp.get('message', '')}"
        if bot and bot.is_ready:
            outcome = await bot.send_message(msg)
            if outcome["ok"]:
                return f"알림 발송 완료: {msg[:100]}"
            return {"error": f"텔레그램 전송 실패({outcome['reason']}): {outcome['error']}", "reason": outcome["reason"]}
        return {"error": "텔레그램 봇 미설정", "reason": "not_configured"}

    async def _evaluate_alerts(self, inp: Dict[str, Any]) -> Any:
        """알림 규칙 평가 및 발송."""
        from app.services.alert_manager import get_alert_manager
        mgr = get_alert_manager()
        alerts = await mgr.evaluate_rules()
        for alert in alerts:
            await mgr.send_alert(alert)
        return f"알림 평가 완료: {len(alerts)}건 발송"

    async def _visual_qa_test(self, inp: Dict[str, Any]) -> Any:
        """Visual QA 테스트 (현재 배치 모드만 지원)."""
        return "[INFO] Visual QA는 현재 Playwright 기반 배치 모드만 지원. capture_screenshot + read_remote_file 조합 사용 권장."

    async def _search_naver_multi(self, inp: Dict[str, Any]) -> Any:
        """네이버 다중 유형 검색."""
        from app.services.naver_search_service import NaverSearchService
        svc = NaverSearchService()
        if not svc.is_available():
            return {"error": "NAVER API 키 미설정"}
        results = await svc.multi_search(
            inp.get("query", ""),
            inp.get("types", ["webkr", "news", "blog"]),
        )
        return [
            {
                "type": r.citations[0].get("type", "unknown") if r.citations else "unknown",
                "text": r.text,
                "citations": r.citations,
            }
            for r in results
        ]

    async def _gemini_grounding_search(self, inp: Dict[str, Any]) -> Any:
        """Gemini Grounding 검색."""
        from app.services.gemini_search_service import GeminiSearchService
        svc = GeminiSearchService()
        result = await svc.search_grounded(inp.get("query", ""), inp.get("context", ""))
        return {
            "text": result.text,
            "citations": result.citations,
            "grounding_score": result.grounding_score,
        }

    async def _search_chat_history(self, inp: Dict[str, Any]) -> Any:
        """채팅 히스토리 검색."""
        from app.api.ceo_chat_tools import tool_search_chat_history
        import os
        return await tool_search_chat_history(
            query=inp.get("query", ""),
            dsn=os.environ.get("DATABASE_URL", ""),
            mode=inp.get("mode", "keyword"),
            session_id=inp.get("session_id", ""),
            date_from=inp.get("date_from", ""),
            date_to=inp.get("date_to", ""),
            role=inp.get("role", "all"),
            limit=inp.get("limit", 10),
        )


    async def _credential_delete(self, inp: Dict[str, Any]) -> Any:
        """자동 생성 stub — ceo_chat_tools.execute_tool로 위임."""
        from app.api.ceo_chat_tools import execute_tool
        return await execute_tool("credential_delete", inp, "", "")

    async def _credential_list(self, inp: Dict[str, Any]) -> Any:
        """자동 생성 stub — ceo_chat_tools.execute_tool로 위임."""
        from app.api.ceo_chat_tools import execute_tool
        return await execute_tool("credential_list", inp, "", "")

    async def _credential_register(self, inp: Dict[str, Any]) -> Any:
        """자동 생성 stub — ceo_chat_tools.execute_tool로 위임."""
        from app.api.ceo_chat_tools import execute_tool
        return await execute_tool("credential_register", inp, "", "")

    async def _vault_request_credential_input(self, inp: Dict[str, Any]) -> Any:
        """Vault 미등록 사이트의 보안 입력 요청 — ceo_chat_tools.execute_tool로 위임."""
        from app.api.ceo_chat_tools import execute_tool
        return await execute_tool("vault_request_credential_input", inp, "", "")

    async def _credential_test_login(self, inp: Dict[str, Any]) -> Any:
        """자동 생성 stub — ceo_chat_tools.execute_tool로 위임."""
        from app.api.ceo_chat_tools import execute_tool
        return await execute_tool("credential_test_login", inp, "", "")

    async def _get_e2e_login_url(self, inp: Dict[str, Any]) -> Any:
        """E2E 브라우저 자동 로그인 URL 생성."""
        from app.api.ceo_chat_tools import execute_tool
        return await execute_tool("get_e2e_login_url", inp, "", "")

    async def _google_sheets_register(self, inp: Dict[str, Any]) -> Any:
        """Register a Google Sheets service-account credential."""
        from app.api.ceo_chat_tools import execute_tool
        session_id = str(inp.get("session_id") or current_chat_session_id.get("") or "").strip()
        return await execute_tool("google_sheets_register", inp, "", session_id)

    async def _google_sheets_read(self, inp: Dict[str, Any]) -> Any:
        """Read a Google Sheets range."""
        from app.api.ceo_chat_tools import execute_tool
        session_id = str(inp.get("session_id") or current_chat_session_id.get("") or "").strip()
        return await execute_tool("google_sheets_read", inp, "", session_id)

    async def _google_sheets_update(self, inp: Dict[str, Any]) -> Any:
        """Update a Google Sheets range."""
        from app.api.ceo_chat_tools import execute_tool
        session_id = str(inp.get("session_id") or current_chat_session_id.get("") or "").strip()
        return await execute_tool("google_sheets_update", inp, "", session_id)

    async def _google_sheets_append(self, inp: Dict[str, Any]) -> Any:
        """Append rows to Google Sheets."""
        from app.api.ceo_chat_tools import execute_tool
        session_id = str(inp.get("session_id") or current_chat_session_id.get("") or "").strip()
        return await execute_tool("google_sheets_append", inp, "", session_id)

    async def _google_sheets_write_records(self, inp: Dict[str, Any]) -> Any:
        """Write records to Google Sheets."""
        from app.api.ceo_chat_tools import execute_tool
        session_id = str(inp.get("session_id") or current_chat_session_id.get("") or "").strip()
        return await execute_tool("google_sheets_write_records", inp, "", session_id)

    async def _google_sheets_clear(self, inp: Dict[str, Any]) -> Any:
        """Clear a Google Sheets range."""
        from app.api.ceo_chat_tools import execute_tool
        session_id = str(inp.get("session_id") or current_chat_session_id.get("") or "").strip()
        return await execute_tool("google_sheets_clear", inp, "", session_id)

    async def _google_sheets_create(self, inp: Dict[str, Any]) -> Any:
        """Create a Google Spreadsheet."""
        from app.api.ceo_chat_tools import execute_tool
        session_id = str(inp.get("session_id") or current_chat_session_id.get("") or "").strip()
        return await execute_tool("google_sheets_create", inp, "", session_id)

# ─── 하위 호환성 ─────────────────────────────────────────────────────────────

_INTENT_TOOL_MAP: Dict[str, list] = {
    "health_check":        ["health_check"],
    "dashboard":           ["dashboard_query"],
    "diagnosis":           ["dashboard_query", "health_check"],
    "search":              ["search_crawl_match", "search_searxng", "web_search"],
    "memory_recall":       ["read_github_file", "query_database"],
    "directive_gen":       ["directive_create", "generate_directive"],
    "execute":             ["directive_create"],
    "workspace_switch":    ["dashboard_query"],
    "qa":                  ["read_remote_file", "list_remote_dir"],
    "execution_verify":    ["read_remote_file", "list_remote_dir"],
    "task_history":        ["task_history"],
    "cost_report":         ["cost_report"],
    "system_status":       ["health_check", "dashboard_query", "get_all_service_status"],
    "url_analyze":         ["jina_read"],
    "url_read":            ["jina_read"],
    "server_file":         ["list_remote_dir", "read_remote_file"],
    # AADS-186A 신규 인텐트
    "service_inspection":  ["inspect_service"],
    "all_service_status":  ["get_all_service_status"],
    # AADS-186E-1 크롤링 인텐트
    "deep_crawl":          ["deep_crawl"],
    # AADS-186E-3 딥리서치 + 코드탐색 인텐트
    "deep_research":          ["deep_research"],
    "code_explorer":          ["code_explorer"],
    "analyze_changes":        ["analyze_changes"],
    "search_all_projects":    ["search_all_projects"],
    # AADS-188B 시맨틱 코드 검색 인텐트
    "semantic_code_search":   ["semantic_code_search"],
    # AADS-188C Phase 2: 메타 도구 인텐트
    "task_query":             ["check_directive_status"],
    "status_check":           ["check_directive_status"],
    # AADS-159: 브라우저 인텐트
    "browser":                ["smart_browser", "browser_connect", "browser_navigate", "browser_snapshot", "browser_screenshot", "browser_click", "browser_fill", "browser_press_key", "browser_select_option", "browser_check", "browser_upload_file", "browser_download", "browser_tab_list", "browser_clear_site_session", "browser_dismiss_site_popups"],
    "browser_action":         ["smart_browser", "browser_connect", "browser_navigate", "browser_snapshot", "browser_screenshot", "browser_click", "browser_fill", "browser_press_key", "browser_select_option", "browser_check", "browser_upload_file", "browser_download", "browser_tab_list", "browser_clear_site_session", "browser_dismiss_site_popups"],
    # AADS-190: 원격 쓰기/패치/실행/Git 인텐트
    "code_modify":            ["read_remote_file", "write_remote_file", "patch_remote_file", "run_remote_command"],
    "code_fix":               ["read_remote_file", "patch_remote_file", "run_remote_command"],
    "deploy":                 ["run_remote_command", "git_remote_status", "git_remote_add", "git_remote_commit", "git_remote_push"],
    "git_operation":          ["git_remote_status", "git_remote_add", "git_remote_commit", "git_remote_push", "git_remote_create_branch"],
    "remote_execute":         ["run_remote_command", "read_remote_file"],
}


async def execute_tools(intent: str, message: str, workspace_id: str) -> str:
    tool_names = _INTENT_TOOL_MAP.get(intent, [])
    if not tool_names:
        return ""
    executor = ToolExecutor()
    parts = []
    for name in tool_names:
        result = await executor.execute(name, {"message": message, "workspace_id": workspace_id})
        parts.append(f"[{name}]\n{result}")
    return "\n\n".join(parts)


def build_tool_injection(tool_result: str) -> str:
    if not tool_result:
        return ""
    return "[시스템 도구 조회 결과 — 아래 데이터를 기반으로 정확하게 답변하세요]\n\n" + tool_result


def has_tools_for_intent(intent: str) -> bool:
    return bool(_INTENT_TOOL_MAP.get(intent))
