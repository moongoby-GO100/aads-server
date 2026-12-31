"""
AADS Tools MCP Bridge — stdio transport (low-level MCP Server).
Claude Code CLI에서 MCP 서버로 실행되어 AADS의 55개 도구를 Claude에게 노출.

실행:
  - docker exec -i aads-server python3 -m mcp_servers.aads_tools_bridge
  - python3.11 -m mcp_servers.aads_tools_bridge

환경변수:
  AADS_SESSION_ID: 현재 채팅 세션 ID (도구 실행 시 전달)
  DATABASE_URL: PostgreSQL 연결 문자열
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import uuid
from pathlib import Path
from uuid import UUID

import anyio
from mcp.server import Server
from mcp.server.stdio import stdio_server
import mcp.types as types

logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
logger = logging.getLogger("aads_tools_bridge")
# 루트가 WARNING 이라 auto_record 의 skip 사유(INFO)가 브리지에서 사라진다.
logging.getLogger("app.services.work_recipe.auto_record").setLevel(logging.INFO)

# structlog가 stdout에 쓰면 MCP JSON-RPC 전송이 깨진다 — stderr로 강제 지정
import structlog
structlog.configure(
    logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
)

# 컨테이너(`/app`)와 호스트 직접 실행(`python3.11 -m ...`)을 모두 지원한다.
_REPO_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (Path("/app"), _REPO_ROOT):
    _candidate_str = str(_candidate)
    if _candidate.exists() and _candidate_str not in sys.path:
        sys.path.insert(0, _candidate_str)

from mcp_servers import session_role_policy_data as role_data  # noqa: E402

server = Server("aads-tools")

# 지연 임포트 캐시
_execute_tool = None
_tool_definitions = None
_db_initialized = False


async def _ensure_db() -> bool:
    """DB pool 초기화 (최초 1회)."""
    global _db_initialized
    if _db_initialized:
        return True
    try:
        from app.core.db_pool import init_pool
        dsn = os.getenv("DATABASE_URL", "")
        if dsn:
            # init_pool() reads DATABASE_URL from the environment.
            await init_pool()
            _db_initialized = True
            logger.info("DB pool initialized")
    except Exception as exc:
        # A failed initialization must be retried by the next DB call.
        logger.warning("DB pool init failed execution=%s error=%s",
                       _RELAY_EXECUTION_ID[:8], type(exc).__name__)
        return False
    return True


async def _heartbeat(interval: float = 30.0):
    """stderr에 주기적으로 heartbeat 출력 — 파이프 단절 조기 감지."""
    while True:
        try:
            await asyncio.sleep(interval)
            sys.stderr.write("")
            sys.stderr.flush()
        except (BrokenPipeError, OSError):
            logger.warning("Heartbeat: pipe broken detected")
            raise BrokenPipeError("heartbeat detected broken pipe")
        except asyncio.CancelledError:
            break


def _get_tool_definitions():
    """TOOL_DEFINITIONS 로드 (지연).

    Legacy ``ceo_chat_tools.TOOL_DEFINITIONS`` is not the canonical full
    catalog anymore. Merge ToolRegistry so MCP clients can discover newer
    tools such as search_crawl_match/search_searxng while preserving legacy
    aliases and schemas.
    """
    global _tool_definitions
    if _tool_definitions is None:
        from app.api.ceo_chat_tools import TOOL_DEFINITIONS
        merged: dict[str, dict] = {
            str(td.get("name")): dict(td)
            for td in TOOL_DEFINITIONS
            if isinstance(td, dict) and td.get("name")
        }
        try:
            from app.services.tool_registry import ToolRegistry

            registry = ToolRegistry()
            exclude_keys = {"input_examples", "defer_loading", "allowed_callers"}
            for name in registry.list_all():
                td = registry.get_tool(name)
                if not isinstance(td, dict) or not td.get("name"):
                    continue
                tool_type = str(td.get("type", "") or "")
                if tool_type and tool_type != "tool":
                    continue
                normalized = {k: v for k, v in td.items() if k not in exclude_keys}
                merged.setdefault(str(normalized["name"]), normalized)
        except Exception as exc:
            logger.warning("tool_registry_merge_failed: %s", exc)
        _tool_definitions = list(merged.values())
    return _tool_definitions


# MCP 도구 이름 → ToolExecutor dispatch 이름 매핑
TOOL_NAME_MAP: dict[str, str] = {
    "read_github": "read_github_file",
    "query_db": "query_database",
    "search_naver": "web_search_naver",
    "search_naver_multi": "web_search_naver",
    "search_kakao": "web_search_kakao",
    "execute_sandbox": "code_sandbox",
    "gemini_grounding_search": "gemini_search",
    "visual_qa_test": "visual_qa",
    "evaluate_alerts": "alert_evaluate",
    "send_alert_message": "alert_send",
}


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
    "session_relay_list",
    "session_relay_cancel",
}

_DB_TOOLS = {
    "query_database",
    "query_db",
    "query_project_database",
    "list_project_databases",
}
_RELAY_EXECUTION_ID = str(os.environ.get("AADS_EXECUTION_ID", "") or "").strip()
_TURN_LEASE_TOOLS = frozenset({"work_item_change_set_execute"})
_MANAGED_CARD_TOOLS = frozenset({"managed_cards_list", "managed_card_decide"})
_MCP_DB_TOOL_DEADLINE_SECONDS = float(os.getenv("AADS_MCP_DB_TOOL_DEADLINE_SECONDS", "28"))
_PATROL_OWNER_TIMEOUT_SECONDS = float(os.getenv("AADS_PATROL_TOOL_TIMEOUT_SEC", "65"))


def _load_relay_shared_secret() -> str:
    secret = (os.getenv("CLAUDE_RELAY_SHARED_SECRET") or "").strip()
    if secret:
        return secret
    candidates = [
        os.getenv("CLAUDE_RELAY_SHARED_SECRET_FILE", ""),
        "/app/scripts/claude_relay_secret.txt",
        str(_REPO_ROOT / "scripts" / "claude_relay_secret.txt"),
    ]
    for raw_path in candidates:
        if not raw_path:
            continue
        try:
            value = Path(raw_path).read_text(encoding="utf-8").strip()
            if value:
                return value
        except OSError:
            continue
    return ""


def _patrol_relay_url() -> str:
    configured = (os.getenv("CLAUDE_RELAY_URL") or "").strip()
    if configured:
        return configured.rstrip("/")
    if Path("/.dockerenv").exists():
        return "http://host.docker.internal:8199"
    return "http://127.0.0.1:8199"


async def _call_patrol_owner(name: str, params: dict, dispatch_id: str) -> str:
    """Forward a patrol tool call to the originating API dispatch via the private relay channel."""
    import httpx
    from app.services import patrol_guard

    dispatch_name = TOOL_NAME_MAP.get(name, name)
    session_id = role_data.environment_session_id()
    execution_id = str(os.getenv("AADS_EXECUTION_ID", "") or "").strip()
    secret = _load_relay_shared_secret()
    if not dispatch_id or not session_id or not execution_id or not secret:
        return patrol_guard.blocked(dispatch_name, "patrol_owner_lost")

    payload = {
        "dispatch_id": dispatch_id,
        "request_id": uuid.uuid4().hex,
        "session_id": session_id,
        "execution_id": execution_id,
        "tool": dispatch_name,
        "arguments": dict(params or {}),
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(_PATROL_OWNER_TIMEOUT_SECONDS, connect=5.0)) as client:
            resp = await client.post(
                f"{_patrol_relay_url()}/patrol-tool-call",
                json=payload,
                headers={"X-Claude-Relay-Secret": secret},
            )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and data.get("ok") is True and isinstance(data.get("result"), str):
                return data["result"]
        logger.warning("patrol_owner_forward_rejected tool=%s status=%s", dispatch_name, resp.status_code)
    except Exception as exc:  # noqa: BLE001 — fail closed without exposing secrets
        logger.warning("patrol_owner_forward_failed tool=%s error=%s", dispatch_name, type(exc).__name__)
    return patrol_guard.blocked(dispatch_name, "patrol_owner_lost")


def _bind_aads_chat_session(name: str, params: dict) -> tuple[dict, str]:
    """Bind the MCP subprocess to the AADS chat tab that launched it."""
    bound = dict(params or {})
    session_id = role_data.environment_session_id()
    if not session_id or name not in _SESSION_BOUND_TOOLS:
        return bound, session_id

    scope = str(bound.get("scope") or "").strip().lower()
    if scope in {"all", "global", "*"}:
        return bound, session_id

    supplied_session = str(bound.get("session_id") or "").strip()
    if name in {"pipeline_runner_submit", "pipeline_runner_submit_batch", "pipeline_c_start"}:
        if supplied_session and supplied_session != session_id:
            logger.warning(
                "mcp_runner_session_override: tool=%s supplied=%s current=%s",
                name,
                supplied_session[:8],
                session_id[:8],
            )
        bound["session_id"] = session_id
    elif not supplied_session:
        bound["session_id"] = session_id
    return bound, session_id


async def _session_in_plan_mode(session_id: str) -> bool:
    """이 브리지를 띄운 채팅 턴이 계획만 모드인지.

    브리지는 별도 프로세스라 메인 프로세스의 ContextVar 가 오지 않는다. 띄울 때 넘긴 환경변수가
    우선이고, 릴레이 경유처럼 환경변수가 없을 때는 세션의 현재 execution 에 저장된 모드를 본다.
    조회가 실패하면 plan 으로 본다(fail-closed) — 읽기 도구는 계속 통과하고 부작용 도구만 막힌다.
    컬럼이 아직 없는 DB 에는 plan 턴이 있을 수 없으므로 그때만 plan 이 아니다.
    """
    if str(os.getenv("AADS_RESPONSE_MODE", "") or "").strip().lower() not in {"", "quality", "fast"}:
        return True
    if not session_id:
        return False
    try:
        from app.core.db_pool import get_pool

        async with get_pool().acquire() as conn:
            mode = await conn.fetchval(
                """
                SELECT te.response_mode
                  FROM chat_sessions s
                  JOIN chat_turn_executions te ON te.id = s.current_execution_id
                 WHERE s.id = $1::uuid
                """,
                session_id,
            )
        return str(mode or "").strip().lower() not in {"", "quality", "fast"}
    except Exception as exc:
        from mcp_servers import plan_mode_guard

        if plan_mode_guard.is_missing_mode_column_error(exc):
            return False
        logger.warning(f"plan_mode_lookup_failed session={session_id[:8]}: {type(exc).__name__} -> plan(fail-closed)")
        return True


async def _execution_superseded() -> bool:
    """호출마다 이 브리지를 시작한 실행의 상태를 다시 읽는다."""
    try:
        from app.core.db_pool import get_pool

        async with get_pool().acquire() as conn:
            turn = await conn.fetchrow(
                """SELECT status, interrupt_category
                   FROM chat_turn_executions WHERE id = $1::uuid""",
                _RELAY_EXECUTION_ID,
            )
        return bool(
            turn and turn["status"] == "interrupted"
            and turn["interrupt_category"] in {"superseded", "user_action"}
        )
    except Exception as exc:
        logger.warning(
            "execution_status_lookup_failed execution=%s error=%s",
            _RELAY_EXECUTION_ID[:8], type(exc).__name__,
        )
        return False


async def _bridge_role_identity():
    """API 버전과 무관하게 호스트에서 실행과 목록에 같은 정책을 적용한다."""
    sid = role_data.environment_session_id()
    chat_turn = bool(_RELAY_EXECUTION_ID or role_data.environment_chat_turn())
    try:
        from mcp_servers import session_role_guard as policy
    except Exception as exc:
        logger.warning("session_role_policy_unavailable error=%s", type(exc).__name__)
        return None, role_data.classify(None, sid), role_data.restricted(None, sid, chat_turn=chat_turn)

    tenant_id = None
    if policy.candidate(sid):
        try:
            from app.core.db_pool import get_pool

            if await _ensure_db():
                async with get_pool().acquire() as conn:
                    tenant_id = await conn.fetchval(
                        "SELECT tenant_id::text FROM chat_sessions WHERE id = $1::uuid", str(UUID(sid)),
                    )
            else:
                logger.warning("session_role_lookup_failed reason=db_init_failed session_id=%s", sid)
        except Exception as exc:
            logger.warning("session_role_lookup_failed reason=session_lookup_failed session_id=%s error=%s", sid, type(exc).__name__)
    identity = policy.classify(tenant_id, sid)
    return policy, identity, identity.is_restricted(chat_turn=chat_turn)


async def _call_tool(name: str, params: dict) -> str:
    # 순찰 위임과 레거시 폴백에도 같은 정책을 먼저 적용한다.
    policy, role_identity, restricted = await _bridge_role_identity()
    dispatch_name = TOOL_NAME_MAP.get(name, name)
    if restricted and (policy is None or dispatch_name not in policy._ALLOWED):
        if policy is None:
            return json.dumps({
                "error": "session_role_blocked", "blocked": True, "tool": dispatch_name,
                "reason_code": "bridge_policy_unavailable", "message": role_data.BLOCK_MESSAGE,
            }, ensure_ascii=False)
        return policy.blocked(dispatch_name, params, role_identity.session_id)
    patrol_dispatch_id = str(os.getenv("AADS_PATROL_DISPATCH_ID", "") or "").strip()
    # 소스 조회는 DB 없이도 가능해야 한다. 순찰 위임 전에도 동일한 실행을 확인한다.
    if name != "plan_read_source" and (_RELAY_EXECUTION_ID or not patrol_dispatch_id):
        db_ready = await _ensure_db()
        if _RELAY_EXECUTION_ID and db_ready and await _execution_superseded():
            return json.dumps({
                "error": "execution_superseded",
                "blocked": True,
                "message": "이 실행은 새 지시로 중단됐습니다. 도구를 더 호출하지 말고 끝내십시오.",
            }, ensure_ascii=False)
    if patrol_dispatch_id:
        return await _call_patrol_owner(name, params, patrol_dispatch_id)

    from mcp_servers import plan_mode_guard

    _, session_id = _bind_aads_chat_session(name, params)
    plan_token = plan_mode_guard.set_response_mode(
        plan_mode_guard.RESPONSE_MODE_PLAN if await _session_in_plan_mode(session_id) else ""
    )
    try:
        # API 이미지에 guard가 없는 구버전도 있으므로 브리지 자체에서 차단한다.
        blocked = plan_mode_guard.check(TOOL_NAME_MAP.get(name, name), params)
        if blocked is not None:
            return blocked
        from mcp_servers import plan_read_tools
        if name in plan_read_tools.NAMES:
            try:
                result = await plan_read_tools.execute(name, params)
            except (ValueError, OSError, UnicodeError):
                # Do not return filesystem paths or raw exception content.
                return json.dumps({"error": "plan_read_denied", "message": "조회 인자 또는 파일 접근이 허용되지 않습니다."}, ensure_ascii=False)
            return json.dumps(result, ensure_ascii=False)
        if restricted:
            # 구버전 API에는 호스트 판정만으로 허용된 도구를 전달한다.
            try:
                from app.services.tool_executor import current_chat_session_id, current_tenant_id
            except ImportError:
                return await _call_tool_unguarded(name, params)

            tenant_token = current_tenant_id.set(role_identity.tenant_id or "")
            session_token = current_chat_session_id.set(role_identity.session_id)
            try:
                return await _call_tool_unguarded(name, params)
            finally:
                current_chat_session_id.reset(session_token)
                current_tenant_id.reset(tenant_token)
        return await _call_tool_unguarded(name, params)
    finally:
        plan_mode_guard.reset_response_mode(plan_token)


# 게이트 검사 불능 시에도 통과시키는 읽기 도구(허용 목록). 목록 밖은 쓰기로 취급해 차단한다.
_LEGACY_READ_TOOLS = frozenset({
    "read_remote_file", "list_remote_dir", "query_database", "query_project_database",
})


async def _legacy_fallback_live_guard(
    dispatch_name: str, name: str, params: dict, session_id: str
) -> "str | None":
    """레거시 폴백 실행 전 실매매 게이트. 막을 것이면 응답 JSON, 통과면 None.

    ToolExecutor 기본 경로(tool_executor.py)와 같이 check() 를 쓰고,
    게이트가 고장 나면(check 예외) 읽기 허용 목록 밖 도구는 fail-closed 로 막는다.
    """
    tool_input = dict(params or {})
    if session_id and not str(tool_input.get("session_id") or "").strip():
        tool_input["session_id"] = session_id
    # 실제 실행될 정규 이름(dispatch) 하나만 기준으로 한 번 판정한다.
    tool_name = dispatch_name or name
    try:
        from app.services.live_trading_guard import check as _lt_check

        blocked = await _lt_check(tool_name, tool_input)
        if blocked:
            return blocked
    except Exception as err:
        # 게이트 검사 불능: 허용 목록(읽기 도구)만 통과, 나머지는 쓰기로 보고 차단.
        if tool_name in _LEGACY_READ_TOOLS:
            logger.warning(
                "live_trading_guard 검사 불능 — legacy_fallback tool=%s error=%s result=allowed_read",
                tool_name, type(err).__name__,
            )
            return None
        # 예외 메시지·인자·SQL·명령 문자열은 로그에 남기지 않는다(비식별화).
        logger.warning(
            "live_trading_guard 검사 불능 — legacy_fallback tool=%s error=%s result=blocked",
            tool_name, type(err).__name__,
        )
        return json.dumps({
            "error": "live_trading_gate_unavailable",
            "blocked": True,
            "message": "live_trading_guard 검사 불능 — 안전을 위해 차단",
        }, ensure_ascii=False)
    return None


async def _call_tool_unguarded(name: str, params: dict) -> str:
    """도구 실행 래퍼 — ToolExecutor 우선, execute_tool 폴백.

    TOOL_NAME_MAP으로 MCP 이름 → ToolExecutor dispatch 이름 변환 후 실행.
    ToolExecutor가 unknown_tool 반환 시 execute_tool 폴백.
    """
    # MCP 이름 → ToolExecutor dispatch 이름 변환
    dispatch_name = TOOL_NAME_MAP.get(name, name)
    bound_params, session_id = _bind_aads_chat_session(name, params)

    # 1순위: ToolExecutor (dispatch 이름으로 실행)
    token = None
    relay_token = None
    tenant_token = None
    try:
        from app.services.tool_executor import ToolExecutor, current_chat_session_id, current_relay_execution_id, current_tenant_id

        if session_id:
            token = current_chat_session_id.set(session_id)
        if dispatch_name in _MANAGED_CARD_TOOLS:
            # Ignore inherited and caller-supplied tenant context at this boundary.
            tenant_token = current_tenant_id.set("")
            try:
                UUID(session_id)
                from app.services.tenant_usage_limits import resolve_tenant_id_for_session

                tenant_id = await resolve_tenant_id_for_session(session_id)
                if tenant_id:
                    current_tenant_id.set(tenant_id)
            except Exception:
                logger.warning("managed card tenant lookup failed: %s", dispatch_name)
        if dispatch_name in _TURN_LEASE_TOOLS:
            relay_token = current_relay_execution_id.set(_RELAY_EXECUTION_ID)
        executor = ToolExecutor()
        result = await executor.execute(dispatch_name, bound_params)
        result_str = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)

        # unknown_tool 반환 시 execute_tool 폴백으로 전환
        if "unknown_tool" in result_str:
            logger.info(f"ToolExecutor unknown_tool: {dispatch_name} (mcp: {name}), trying execute_tool fallback")
        else:
            return result_str
    except Exception as e1:
        logger.debug(f"ToolExecutor error for {dispatch_name} (mcp: {name}): {e1}")
    finally:
        if tenant_token is not None:
            current_tenant_id.reset(tenant_token)
        if relay_token is not None:
            current_relay_execution_id.reset(relay_token)
        if token is not None:
            try:
                current_chat_session_id.reset(token)
            except Exception:
                pass

    if dispatch_name in _MANAGED_CARD_TOOLS:
        return json.dumps({"error": "managed_card_executor_unavailable", "blocked": True})

    if dispatch_name in _TURN_LEASE_TOOLS:
        logger.warning("lease-protected tool executor unavailable: %s", dispatch_name)
        return json.dumps({"error": "work_item_change_set_execute_failed"})

    # Do not let an executor failure or an unknown tool bypass the patrol gate.
    # The legacy executor cannot prove that it preserves the same lease checks.
    try:
        from app.services import patrol_guard

        patrol = await patrol_guard.preflight(dispatch_name, chat_session_id=session_id)
        if isinstance(patrol, str):
            return patrol
        if patrol is not None:
            return patrol_guard.blocked(dispatch_name, "patrol_guard_error")
    except Exception:
        logger.warning("patrol preflight unavailable for legacy fallback: %s", dispatch_name)
        return json.dumps({"error": "patrol_blocked", "blocked": True,
                           "reason_code": "patrol_guard_error"})

    # 2순위: execute_tool (레거시 폴백 — 원래 MCP 이름으로 실행)
    # 레거시 경로는 live_trading_guard 참조가 없으므로 폴백 직전에 같은 게이트를 건다.
    # (ceo_chat_tools.execute_tool 은 다른 호출처도 있어, 브리지 폴백 한 곳만 좁게 막는다.)
    gate_blocked = await _legacy_fallback_live_guard(dispatch_name, name, bound_params, session_id)
    if gate_blocked is not None:
        return gate_blocked
    try:
        from app.api.ceo_chat_tools import execute_tool
        dsn = os.getenv("DATABASE_URL", "")
        result = await execute_tool(name, bound_params, dsn, session_id)
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
    except Exception as e2:
        logger.error(f"Tool {name} error: {e2}")
        return json.dumps({"error": str(e2), "tool": name}, ensure_ascii=False)


# 상주 도구 — 최근 7일 호출 통계 상위 10개. 합쳐서 호출의 91% 를 덮는다.
# 사람이 고른 것이 아니라 통계가 정한 것이고, 주 1회 재계산 대상이다.
# 설계: aads-docs/docs/PRD-TOOL-RESIDENT-SET-v1.0.md
#
# ── 2026-09-16 실측: 이 모드를 켜도 효과가 작다 ─────────────────────────────
#
# 도구 142개 스키마는 **76,245자**지만 모델 입력은 그만큼 늘지 않는다. CLI 가
# 전체 스키마를 프롬프트에 그대로 싣지 않기 때문이다. 옵션을 빼며 잰 차분:
#
#   MCP 없음          20,331 토큰
#   MCP 전량 142개    22,208 토큰   → 도구 전체 비용 **1,768 토큰**
#   MCP 상주  11개    20,481 토큰   → 상주 모드 절감 **1,727 토큰 (9.7%)**
#
# 즉 도구 하나당 약 13 토큰이고, 이는 이름·요약 수준이다. 처음에 글자 수를
# 3으로 나눠 "25,000 토큰" 으로 추정했는데 **14배 과대**였다. 그 추정 때문에
# 우선순위를 거꾸로 잡았다 — 실제 덩어리는 시스템 프롬프트(26,677토큰)였다.
#
# 그래서 이 모드는 기본 꺼짐이다. 9.7% 를 얻자고 "도구를 못 찾는다" 는 실패를
# 감수할 이유가 없다. 도구가 300개 이상으로 늘면 그때 다시 재고 켜라.
# 오류 사전: prompt.token_budget_estimated_by_chars
_DEFAULT_RESIDENT_TOOLS = (
    "run_remote_command",      # 57.1%
    "query_database",          #  7.6%
    "query_project_database",  #  7.1%
    "read_remote_file",        #  6.5%
    "pipeline_runner_status",  #  3.4%
    "todo_write",              #  3.1%
    "patch_remote_file",       #  2.3%
    "handover_write",          #  1.0%
    "write_remote_file",       #  0.9%
    "read_task_logs",          #  0.6%
)


def _resident_tool_names() -> set[str]:
    raw = os.getenv("AADS_TOOL_RESIDENT_LIST", "").strip()
    if raw:
        return {n.strip() for n in raw.split(",") if n.strip()}
    return set(_DEFAULT_RESIDENT_TOOLS)


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    """TOOL_DEFINITIONS → MCP Tool 리스트 변환.

    기본은 전량 노출이다. AADS_TOOL_RESIDENT_MODE=1 이면 상주 집합만 스키마를
    내보내고, 나머지는 **이름만** 한 줄로 알려준다.

    왜 이렇게 하나 — 도구 142개 스키마가 76,245자(약 25,000토큰)이고, 질문
    내용과 무관하게 매 턴 실린다. 그런데 최근 7일 41,875회 호출에서 상위 8개가
    90.1% 를 차지했고 47개는 한 번도 쓰이지 않았다.

    이름 목록을 함께 주는 이유는 모델이 "그런 도구가 있는지" 를 검색 없이 알게
    하기 위해서다. 이름만이면 2,330자로 싸다. 설명까지 붙이면 16,800자가 되어
    상주 집합(7,443자)보다 비싸지므로 넣지 않는다.

    끄는 법: AADS_TOOL_RESIDENT_MODE=0 (기본값). 기존 동작 그대로다.
    """
    from mcp_servers import plan_mode_guard, plan_read_tools

    policy, _, restricted = await _bridge_role_identity()
    if restricted and policy is None:
        return []
    defs = [*_get_tool_definitions(), *plan_read_tools.DEFINITIONS]
    if restricted:
        defs = [td for td in defs if TOOL_NAME_MAP.get(td["name"], td["name"]) in policy._ALLOWED]
    tools = []
    for td in defs:
        tools.append(types.Tool(
            name=td["name"],
            description=td.get("description", ""),
            inputSchema=td.get("input_schema", {"type": "object", "properties": {}}),
            annotations=types.ToolAnnotations(
                readOnlyHint=td["name"] in plan_read_tools.VERIFIED_READ_ONLY_TOOLS,
            ),
        ))

    if str(os.getenv("AADS_RESPONSE_MODE", "") or "").strip().lower() not in {"", "quality", "fast"}:
        from mcp_servers import plan_mode_guard

        # 계획만 모드로 띄운 브리지는 읽기 후보가 아닌 도구를 아예 내보내지 않는다(차단은 _call_tool 이 한다).
        return plan_mode_guard.filter_offered_tools(tools)

    if os.getenv("AADS_TOOL_RESIDENT_MODE", "0").strip() != "1":
        return tools

    resident = _resident_tool_names()
    kept = [t for t in tools if t.name in resident]
    deferred = sorted(t.name for t in tools if t.name not in resident)
    if not kept:
        # 상주 목록이 잘못 설정돼 하나도 안 남으면 전량으로 되돌린다.
        # 도구가 통째로 사라지는 것보다 토큰을 더 쓰는 편이 낫다.
        logger.warning("resident_mode_empty_match — 전량 노출로 폴백")
        return tools

    if deferred:
        kept.append(types.Tool(
            name="list_deferred_tools",
            description=(
                "이 세션에 스키마가 실리지 않은 도구 이름 목록. 상주 도구로 처리할 수 "
                "없으면 먼저 이 목록에서 이름을 찾고, ToolSearch 로 스키마를 불러와 "
                "호출해라. '도구가 없다' 고 답하기 전에 반드시 여기를 본다.\n"
                "사용 가능한 이름: " + ", ".join(deferred)
            ),
            inputSchema={"type": "object", "properties": {}},
        ))
    logger.info(
        "resident_mode_on: 상주 %d개 · 이름만 %d개 (전체 %d개)",
        len(kept) - (1 if deferred else 0), len(deferred), len(tools),
    )
    return kept


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[types.TextContent]:
    """도구 호출 → execute_tool 실행 → 결과 반환. 모든 예외를 잡아 MCP 연결 보호."""
    logger.info("call_tool: %s", name)
    try:
        if name in _DB_TOOLS:
            result = await asyncio.wait_for(
                _call_tool(name, arguments),
                timeout=max(0.001, _MCP_DB_TOOL_DEADLINE_SECONDS),
            )
        else:
            result = await _call_tool(name, arguments)
    except asyncio.TimeoutError:
        logger.warning(
            "call_tool DB deadline exceeded: tool=%s timeout_seconds=%.1f",
            name,
            _MCP_DB_TOOL_DEADLINE_SECONDS,
        )
        result = json.dumps(
            {
                "error": "DB MCP tool deadline exceeded before client disconnect",
                "error_code": "mcp_db_tool_deadline",
                "tool": name,
                "timeout_seconds": _MCP_DB_TOOL_DEADLINE_SECONDS,
                "hint": "쿼리 범위를 줄이거나 query_database timeout_policy를 확인하십시오.",
            },
            ensure_ascii=False,
        )
    except asyncio.CancelledError:
        logger.warning(f"call_tool CANCELLED: {name}")
        result = json.dumps({"error": "cancelled", "tool": name}, ensure_ascii=False)
    except Exception as e:
        logger.error(f"call_tool UNHANDLED: {name} error={e}")
        result = json.dumps({"error": str(e), "tool": name}, ensure_ascii=False)
    return [types.TextContent(type="text", text=result)]


async def main(stdin: anyio.AsyncFile[str], stdout: anyio.AsyncFile[str]):
    """stdio 모드로 MCP 서버 실행. 끊김 시 자동 재시작 (최대 5회)."""
    global _db_initialized
    os.environ["AADS_MCP_BRIDGE"] = "1"

    max_retries = 5
    retry_delay = 1.0

    for attempt in range(1, max_retries + 1):
        try:
            logger.warning(f"MCP server starting (attempt {attempt}/{max_retries})")
            async with stdio_server(stdin=stdin, stdout=stdout) as (read_stream, write_stream):
                heartbeat_task = asyncio.create_task(_heartbeat(30.0))
                try:
                    await server.run(
                        read_stream,
                        write_stream,
                        server.create_initialization_options(),
                    )
                finally:
                    heartbeat_task.cancel()
                    try:
                        await heartbeat_task
                    except asyncio.CancelledError:
                        pass
            logger.warning("MCP server: clean shutdown")
            break
        except (BrokenPipeError, ConnectionResetError, EOFError) as e:
            logger.warning(f"MCP server pipe broken (attempt {attempt}): {e}")
            if attempt < max_retries:
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 10.0)
                _db_initialized = False
                continue
            logger.error("MCP server: max retries exceeded, exiting")
            sys.exit(1)
        except asyncio.CancelledError:
            logger.warning("MCP server: cancelled, shutting down gracefully")
            break
        except Exception as e:
            logger.error(f"MCP server unexpected error (attempt {attempt}): {e}")
            if attempt < max_retries:
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 10.0)
                _db_initialized = False
                continue
            logger.error("MCP server: max retries exceeded, exiting")
            sys.exit(1)


def _run_stdio() -> None:
    # os.dup() creates non-inheritable descriptors for the MCP transport.
    with (
        open(os.dup(0), "r", encoding="utf-8", errors="replace") as stdin,
        open(os.dup(1), "w", encoding="utf-8") as stdout,
    ):
        # Keep inherited stdin away from the MCP client and send ordinary output to stderr.
        with open(os.devnull, "rb") as devnull:
            os.dup2(devnull.fileno(), 0)
        os.dup2(2, 1)
        asyncio.run(main(anyio.wrap_file(stdin), anyio.wrap_file(stdout)))


if __name__ == "__main__":
    _run_stdio()
