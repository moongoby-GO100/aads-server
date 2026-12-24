"""AADS-facing adapter around the reusable Browser Bridge service."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any, Optional

from .pc_agent_budget import begin_call_budget, current_call_budget, end_call_budget, ensure_open
from .registry import SessionRegistry
from .service import get_browser_bridge_service, headless_work_context_ttl_seconds, normalize_work_key

logger = logging.getLogger(__name__)

# 서버 Playwright(headless) 경로가 막히면(브라우저 바이너리 깨짐 등) 빨리
# 실패해야 한다. 여기서 막히면 바깥쪽 도구 타임아웃(최대 210s)을 통째로
# 태우고서야 에러가 드러난다 — AADS-BROWSER-SERVER-PATH-401-P1.
_HEADLESS_LAUNCH_TIMEOUT_SECONDS = float(
    os.getenv("AADS_BROWSER_HEADLESS_LAUNCH_TIMEOUT_SECONDS", "25")
)


def claim_bridge_session(session: Any, *, tenant_id: str = "", session_id: str = "",
                         issue: bool = False, registry: SessionRegistry | None = None) -> str:
    """Bind only freshly acquired sessions; selecting cannot manufacture ownership."""
    from app.services.browser_login_autosave import _bound_context
    from app.services.tool_executor import current_tenant_id

    tenant_id, session_id = _bound_context(str(current_tenant_id.get("") or tenant_id), session_id)
    owner = (getattr(session, "endpoint", None).metadata or {}).get("aads_input_owner")
    if owner:
        return "" if owner == [tenant_id, session_id] else "bridge_session_owner_mismatch"
    if not issue or not tenant_id or not session_id:
        return "bridge_session_owner_unverified"
    previous = session.endpoint.metadata
    session.endpoint.metadata = dict(previous or {}, aads_input_owner=[tenant_id, session_id])
    if registry is not None:
        try:
            registry.touch(session)
        except Exception:
            session.endpoint.metadata = previous
            logger.exception("bridge_session_owner_save_failed")
            return "bridge_session_owner_save_failed"
    return ""


def server_lane_scope_key(browser_work_key: str | None = None) -> str:
    """서버 레인 컨텍스트 격리 키: work_key > chat:<채팅 세션> > chat:no-session."""
    if browser_work_key:
        return browser_work_key
    try:
        from app.services.tool_executor import current_chat_session_id

        session_id = str(current_chat_session_id.get("") or "").strip().lower()
    except Exception:
        session_id = ""
    session_id = re.sub(r"[^a-z0-9._:-]", "-", session_id)[:100].strip("-._:")
    return f"chat:{session_id or 'no-session'}"


async def _server_lane_context(service: Any, browser_work_key: str | None = None) -> Any:
    scope_key = server_lane_scope_key(browser_work_key)
    await service._evict_idle_headless_work_contexts(headless_work_context_ttl_seconds())
    context = await service._headless_work_context(scope_key)
    service._mark_headless_work_context_used(scope_key)
    return context


def _float_env(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


# PC Agent 경로(lease 대기 + 명령 실행 + 재시도) 도구 1회 호출의 총 대기 상한.
# MCP 클라이언트(Codex tool_timeout_sec=120)가 먼저 끊으면 같은 stdio 연결의
# 다른 도구까지 "Transport closed" 가 된다 — 그보다 먼저 우리가 오류를 돌려준다.
PC_AGENT_BROWSER_TOTAL_TIMEOUT_SECONDS = min(
    _float_env("AADS_PC_AGENT_BROWSER_TIMEOUT_SECONDS", 90.0), 110.0
)
PC_AGENT_TIMEOUT_ERROR = "pc_agent_browser_timeout"

_PC_LANES = {"pc", "pc_agent", "local", "local_pc"}


def normalize_browser_lane(browser_lane: str | None) -> str:
    """"pc" 만 PC Agent 레인. 그 외(빈 값 포함)는 기본값 "server"."""
    return "pc" if str(browser_lane or "").strip().lower() in _PC_LANES else "server"


def pc_agent_timeout_message(stage: str = "") -> str:
    return json.dumps(
        {
            "error": PC_AGENT_TIMEOUT_ERROR,
            "limit_seconds": PC_AGENT_BROWSER_TOTAL_TIMEOUT_SECONDS,
            "stage": stage,
            "hint": (
                "PC Agent 브라우저가 제한 시간 안에 응답하지 않았습니다. 서버 Playwright 로 "
                "충분한 작업이면 browser_lane 을 생략(서버 기본)하고 다시 호출하세요. "
                "자동 전환은 하지 않았습니다."
            ),
        },
        ensure_ascii=False,
    )


async def run_with_pc_agent_deadline(awaitable: Any, stage: str = "") -> Any:
    """PC Agent 경로 awaitable 을 총 시한 안에 끝내고, 넘으면 오류 JSON 문자열을 반환."""
    # wait_for 가 task 를 만들 때 이 맥락을 복사하므로 budget 은 반드시 그 전에 건다.
    budget, token = begin_call_budget(PC_AGENT_BROWSER_TOTAL_TIMEOUT_SECONDS, stage)
    # 안쪽이 CancelledError 를 삼키고 계속 가는 경우에도 시한 시점에 플래그가 먼저 선다.
    cancel_timer = asyncio.get_running_loop().call_later(
        PC_AGENT_BROWSER_TOTAL_TIMEOUT_SECONDS, budget.cancel
    )
    try:
        return await asyncio.wait_for(awaitable, timeout=PC_AGENT_BROWSER_TOTAL_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        budget.cancel()
        logger.warning(
            "pc_agent_browser_timeout stage=%s limit=%.0fs",
            stage,
            PC_AGENT_BROWSER_TOTAL_TIMEOUT_SECONDS,
        )
        return pc_agent_timeout_message(stage)
    finally:
        budget.cancel()
        cancel_timer.cancel()
        end_call_budget(token)


async def _acquire_pc_context(
    service: Any,
    browser_session_id: str | None,
    browser_work_key: str | None,
    url: str,
    tenant_id: str = "",
) -> tuple[Any, Optional[str]]:
    budget = PC_AGENT_BROWSER_TOTAL_TIMEOUT_SECONDS

    async def _acquire() -> tuple[Any, Optional[str]]:
        session_id = browser_session_id
        if not session_id and not browser_work_key:
            return None, "pc_browser_session_or_work_key_required"
        # Check ownership before selecting a pinned session or retiring a stale one.
        registry = getattr(service, "sessions", None)
        if session_id:
            existing = registry.get(session_id) if registry is not None else None
        else:
            existing = registry.find_by_work_key(normalize_work_key(browser_work_key))
        if existing and (existing.endpoint.metadata or {}).get("aads_input_owner"):
            error = claim_bridge_session(existing, tenant_id=tenant_id)
            if error:
                return None, error
        if not session_id:
            session = await service.ensure_work_session(
                work_key=browser_work_key,
                url=url or "about:blank",
                queue_wait_timeout_seconds=min(20.0, budget / 3),
                command_timeout_seconds=max(10.0, budget / 2),
            )
            ensure_open("browser_launch")
            error = claim_bridge_session(session, tenant_id=tenant_id, issue=True, registry=registry)
            if error:
                return None, error
            session_id = session.session_id
        if not session_id:
            return None, "bridge_session_owner_unverified"
        return await service.acquire_playwright_context(session_id=session_id)

    # Recipe calls can enter here directly, outside the chat tool deadline wrapper.
    local_budget = None
    if current_call_budget() is None:
        local_budget, token = begin_call_budget(budget, "acquire")
    try:
        return await asyncio.wait_for(_acquire(), timeout=budget)
    except asyncio.TimeoutError:
        return None, pc_agent_timeout_message("acquire")
    except Exception as exc:
        return None, f"[브라우저 업무 세션 확보 실패] {exc}"
    finally:
        if local_budget is not None:
            local_budget.cancel()
            end_call_budget(token)


async def acquire_browser_context(
    browser_session_id: str | None = None,
    browser_work_key: str | None = None,
    url: str = "about:blank",
    prefer_headless: bool = False,
    browser_lane: str | None = "server",
    tenant_id: str = "",
) -> tuple[Any, Optional[str]]:
    """브라우저 컨텍스트 확보.

    라우팅 정책: 서버 Playwright(headless)가 기본이다. PC Agent 는
    (a) browser_session_id 명시, (b) browser_lane="pc" 명시일 때만 쓴다.
    browser_work_key 단독은 서버 Playwright 의 work_key 단위 컨텍스트 묶음 키다.
    """
    service = get_browser_bridge_service()
    lane = normalize_browser_lane(browser_lane)
    if browser_session_id or lane == "pc":
        return await _acquire_pc_context(service, browser_session_id, browser_work_key, url, tenant_id)
    # A URL-only capture is independent server work.  Do not let an unrelated
    # active LOCAL_AGENT/CDP session become its implicit execution target.
    if browser_work_key or prefer_headless:
        try:
            return (
                await asyncio.wait_for(
                    _server_lane_context(service, browser_work_key),
                    timeout=_HEADLESS_LAUNCH_TIMEOUT_SECONDS,
                ),
                None,
            )
        except asyncio.TimeoutError:
            return None, (
                "[브라우저 도구 사용 불가] server_playwright(headless) 초기화가 "
                f"{_HEADLESS_LAUNCH_TIMEOUT_SECONDS:.0f}s 안에 끝나지 않았습니다. "
                "PC Agent로 조용히 전환하지 않습니다 — 로컬 PC/로그인된 브라우저가 꼭 "
                "필요하면 browser_lane='pc' 를 명시하세요."
            )
        except Exception as exc:
            return None, f"[브라우저 도구 사용 불가] server_playwright(headless) 초기화 실패: {exc}"
    return await service.acquire_playwright_context(session_id=None)


def create_pairing_instructions(label: str = "CEO local Chrome", created_by: str = "") -> str:
    service = get_browser_bridge_service()
    pairing = service.create_pairing(label=label, created_by=created_by)
    register_endpoint = "/api/v1/browser-bridge/sessions/register"
    return (
        "[Browser Bridge 페어링]\n"
        f"pairing_id: {pairing.pairing_id}\n"
        f"expires_at: {pairing.expires_at.isoformat()}\n"
        "\n"
        "CEO 로컬 Chrome 또는 브릿지 에이전트에서 아래 one-time token으로 세션을 등록하세요.\n"
        f"registration_endpoint: {register_endpoint}\n"
        f"pairing_token: {pairing.token}\n"
        "\n"
        "CDP 모드는 Chrome을 127.0.0.1에만 바인딩해야 합니다.\n"
        "예: endpoint.kind=cdp, endpoint.url=http://127.0.0.1:9222"
    )
