"""Browser Bridge service and Playwright context adapter."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta
from typing import Any, Optional

from . import pc_agent_budget
from .models import BrowserBridgeSession, BrowserEndpoint, BrowserEndpointKind, PairingCreated, utcnow
from .registry import PairingManager, SessionRegistry, new_session_id
from .security import validate_bridge_endpoint
from .storage_state import StorageStateManager


class BrowserBridgeError(RuntimeError):
    def __init__(self, message: str, *, error_code: str = "", detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.error_code = str(error_code or "")
        self.detail = dict(detail or {})


logger = logging.getLogger(__name__)

LOCAL_AGENT_QUEUE_WAIT_SECONDS = 60
LOCAL_AGENT_COMMAND_TIMEOUT_SECONDS = 120
LOCAL_AGENT_NAVIGATION_TIMEOUT_SECONDS = 180
LOCAL_AGENT_SNAPSHOT_TIMEOUT_SECONDS = 180
LOCAL_AGENT_LEASE_BUFFER_SECONDS = 30
WORK_KEY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._:-]{1,119}$")
PROTECTED_WORK_KEYS = {"ntv2-sinsang-registration"}
PROTECTED_LABEL_MARKERS = ("sinsang", "신상마켓")
EXTAI_WORK_KEY_PREFIXES = ("extai-", "extai:")
# extai-* 는 PC Agent 고정 프로필을 쓴다. 같은 프로필을 Chrome 두 개가 동시에 열 수 없으므로 PC Agent 쪽
# CDP 소유권 키는 provider 와 무관한 전용 키 하나를 공유한다. "general" 은 PC Agent 가 소유자 없는 9222 를
# 무검증 채택하는 키라서 쓰지 않는다(이전 isolated Chrome 을 고정 프로필로 오인).
EXTAI_AGENT_WORK_KEY = "extai-fixed-profile"
EXTAI_BLANK_TAB_URLS = ("", "about:blank", "chrome://newtab/", "chrome://new-tab-page/")
EXTAI_PROFILE_LANE = "extai_fixed"
ISOLATED_PROFILE_LANE = "isolated"
DEFAULT_WORK_SESSION_LABELS = {
    "ntv2-sinsang-registration": "NTV2 Sinsang registration",
    "ntv2-china-sourcing-admin": "NTV2 China sourcing admin",
    "ntv2-vvic-scrape": "NTV2 VVIC scrape",
}
DEFAULT_WORK_SESSION_WINDOW_LAYOUT = {
    "window_position": {"x": 80, "y": 80},
    "window_size": {"width": 1280, "height": 900},
    "window_layout_policy": "default_work_session",
}
WORK_SESSION_WINDOW_LAYOUTS: tuple[tuple[str, dict[str, Any]], ...] = (
    (
        "yeoljeong-bank-",
        {
            "window_position": {"x": 0, "y": 0},
            "window_size": {"width": 1280, "height": 960},
            "window_layout_policy": "bank_dedicated_left",
        },
    ),
    (
        "yeoljeong-delivery-",
        {
            "window_position": {"x": 1320, "y": 0},
            "window_size": {"width": 1200, "height": 920},
            "window_layout_policy": "delivery_right",
        },
    ),
    (
        "go100-",
        {
            "window_position": {"x": 0, "y": 980},
            "window_size": {"width": 1280, "height": 900},
            "window_layout_policy": "go100_lower_left",
        },
    ),
    (
        "kis-",
        {
            "window_position": {"x": 1320, "y": 980},
            "window_size": {"width": 1200, "height": 900},
            "window_layout_policy": "kis_lower_right",
        },
    ),
    (
        "ntv2-",
        {
            "window_position": {"x": 0, "y": 80},
            "window_size": {"width": 1280, "height": 900},
            "window_layout_policy": "ntv2_left",
        },
    ),
)
LOCAL_AGENT_RECOVERABLE_ERROR_CODES = {"CDP_NOT_READY", "RUNTIME_EVALUATE_TIMEOUT", "STALE_TARGET", "COMMAND_TIMEOUT"}
LOCAL_AGENT_JS_COMMANDS = {
    "browser_click",
    "browser_fill",
    "browser_press_key",
    "browser_select_option",
    "browser_check",
    "browser_get_text",
    "browser_eval",
}
# 효과가 불확실한 외부 쓰기를 자동 재전송하지 않는다 — 복구 후 재전송이 중복 제출이 될 수 있다.
LOCAL_AGENT_NON_REPLAYABLE_COMMANDS = {"browser_click", "browser_download", "browser_press_key"}
# 대상 탭을 PC 쪽에 명시해야 하는 명령(탐색은 탭을 새로 확정하므로 제외).
LOCAL_AGENT_TARGET_PINNED_COMMANDS = LOCAL_AGENT_JS_COMMANDS | {"browser_screenshot", "browser_download", "browser_file_upload"}
LOCAL_AGENT_OBSERVE_ATTEMPTS = 3
LOCAL_AGENT_OBSERVE_RETRY_SECONDS = 0.4
LOCAL_AGENT_OBSERVE_TEXT_LIMIT = 12000
PAGE_OBSERVE_JS = r"""(function() {
  function norm(s) { return String(s || '').replace(/\s+/g, ' ').trim(); }
  function visible(el) {
    var r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    var cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none';
  }
  function labelOf(el) {
    var n = norm(el.getAttribute('aria-label'));
    if (n) return n;
    if (el.labels && el.labels.length) {
      n = norm(Array.prototype.map.call(el.labels, function(l) { return l.textContent; }).join(' '));
      if (n) return n;
    }
    var ty = (el.getAttribute('type') || '').toLowerCase();
    if (el.tagName === 'INPUT' && (ty === 'button' || ty === 'submit' || ty === 'reset')) return norm(el.value);
    return norm(el.innerText || el.textContent) || norm(el.getAttribute('title')) || norm(el.getAttribute('placeholder'));
  }
  var LIMIT = __TEXT_LIMIT__;
  var body = document.body ? String(document.body.innerText || '') : '';
  var out = {href: String(location.href || ''), title: document.title || '', ready: document.readyState || '',
             text: body.slice(0, LIMIT), text_truncated: body.length > LIMIT, controls: [], dialogs: []};
  var sel = 'button,a[href],input:not([type=hidden]),select,textarea,summary,[role=button],[role=checkbox],[role=radio],[role=switch],[role=tab],[role=menuitem],[role=option]';
  var nodes = document.querySelectorAll(sel);
  for (var i = 0; i < nodes.length && out.controls.length < 150; i++) {
    var el = nodes[i];
    if (!visible(el)) continue;
    var type = (el.getAttribute('type') || '').toLowerCase();
    var ac = (el.getAttribute('autocomplete') || '').toLowerCase();
    var secret = type === 'password' || ac === 'current-password' || ac === 'new-password';
    var c = {tag: el.tagName.toLowerCase(), role: el.getAttribute('role') || '', type: type,
             name: labelOf(el).slice(0, 60), disabled: !!(el.disabled || el.getAttribute('aria-disabled') === 'true')};
    if (secret) { c.secret = true; c.filled = String(el.value || '').length > 0; }
    if ('checked' in el && (type === 'checkbox' || type === 'radio')) c.checked = !!el.checked;
    else if (el.getAttribute('aria-checked') !== null) c.checked = el.getAttribute('aria-checked') === 'true';
    if (el.getAttribute('aria-selected') !== null) c.selected = el.getAttribute('aria-selected') === 'true';
    if (el.getAttribute('aria-expanded') !== null) c.expanded = el.getAttribute('aria-expanded') === 'true';
    if (el.tagName === 'SELECT' && el.selectedIndex >= 0 && el.options[el.selectedIndex]) {
      c.selected_option = norm(el.options[el.selectedIndex].text).slice(0, 40);
    }
    out.controls.push(c);
  }
  var dl = document.querySelectorAll('dialog[open],[role=dialog],[role=alertdialog],[aria-modal=true]');
  for (var d = 0; d < dl.length && out.dialogs.length < 10; d++) {
    if (!visible(dl[d])) continue;
    out.dialogs.push({role: dl[d].getAttribute('role') || dl[d].tagName.toLowerCase(),
      name: norm(dl[d].getAttribute('aria-label')).slice(0, 60), text: norm(dl[d].innerText).slice(0, 200)});
  }
  return JSON.stringify(out);
})()""".replace("__TEXT_LIMIT__", str(LOCAL_AGENT_OBSERVE_TEXT_LIMIT))
SIDECAR_SERVICE_ROLES = {
    "yeoljeong-finance-worker",
}
SIDECAR_QUEUE_WAIT_SECONDS = 20
SIDECAR_COMMAND_TIMEOUT_SECONDS = 90
SIDECAR_NAVIGATION_TIMEOUT_SECONDS = 150
SIDECAR_LAUNCH_TIMEOUT_SECONDS = 120
SIDECAR_SNAPSHOT_TIMEOUT_SECONDS = 90
HEADLESS_WORK_CONTEXT_MAX = max(1, int(os.getenv("AADS_BROWSER_HEADLESS_WORK_CONTEXT_MAX", "8")))

HEADLESS_WORK_CONTEXT_TTL_DEFAULT_SECONDS = 1800.0


def headless_work_context_ttl_seconds() -> float:
    """유휴 work 컨텍스트 TTL(초). 0 이하면 정리를 끈다. 호출 시점에 env 를 읽는다."""
    raw = os.getenv("AADS_BROWSER_HEADLESS_WORK_CONTEXT_TTL_SECONDS")
    if raw is None or not raw.strip():
        return HEADLESS_WORK_CONTEXT_TTL_DEFAULT_SECONDS
    try:
        return float(raw)
    except ValueError:
        return HEADLESS_WORK_CONTEXT_TTL_DEFAULT_SECONDS


def normalize_work_key(work_key: str) -> str:
    value = (work_key or "").strip().lower()
    if not value:
        raise ValueError("work_key required")
    if not WORK_KEY_PATTERN.match(value):
        raise ValueError("work_key must be 2-120 chars: lowercase letters, digits, dot, dash, underscore, colon")
    return value


_SITE_CLEAR_MULTI_PART_SUFFIXES = frozenset({
    "co.kr", "or.kr", "ne.kr", "go.kr", "re.kr", "pe.kr", "ac.kr", "co.jp", "ne.jp", "or.jp",
    "com.au", "co.uk", "org.uk", "com.cn", "com.tw", "com.hk", "co.nz", "com.br", "co.in", "com.sg",
})
_SITE_CLEAR_INTERNAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")


class SiteSessionClearRejected(ValueError):
    """작업공간 사이트 쿠키 비우기 입력이 안전 조건을 어긴 경우."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def parse_site_session_origin(origin: str) -> tuple[str, str, tuple[str, ...]]:
    """https://host 형식 origin 을 검증하고 (origin, host, 지울 쿠키 도메인 튜플)을 돌려준다.

    쿠키 도메인은 host 부터 등록 도메인까지의 상위 도메인(예: my.a-bly.com → my.a-bly.com, a-bly.com).
    """
    text = str(origin or "").strip()
    if not text:
        raise SiteSessionClearRejected("origin_required", "origin 은 필수입니다 (예: https://my.a-bly.com)")
    if "*" in text or "?" in text:
        raise SiteSessionClearRejected("wildcard_not_allowed", "와일드카드/패턴은 허용하지 않습니다")
    try:
        parsed = urllib.parse.urlparse(text)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError:
        raise SiteSessionClearRejected("origin_invalid", "origin 을 해석할 수 없습니다") from None
    if parsed.scheme != "https" or not host:
        raise SiteSessionClearRejected("origin_invalid", "origin 은 https://host 형식이어야 합니다")
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise SiteSessionClearRejected("origin_invalid", "origin 에는 경로·계정·쿼리를 넣을 수 없습니다")
    if port not in (None, 443):
        raise SiteSessionClearRejected("origin_invalid", "https 기본 포트(443)만 허용합니다")
    if (
        host == "localhost"
        or host.endswith(_SITE_CLEAR_INTERNAL_SUFFIXES)
        or host == "newtalk.kr"
        or host.endswith(".newtalk.kr")
    ):
        raise SiteSessionClearRejected("internal_domain", "내부 도메인(*.newtalk.kr, localhost 등)은 허용하지 않습니다")
    try:
        import ipaddress

        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise SiteSessionClearRejected("internal_domain", "IP 주소 origin 은 허용하지 않습니다")
    labels = host.split(".")
    if len(labels) < 2 or host in _SITE_CLEAR_MULTI_PART_SUFFIXES:
        raise SiteSessionClearRejected("origin_invalid", "등록 가능한 도메인이 아닙니다")
    keep = 3 if ".".join(labels[-2:]) in _SITE_CLEAR_MULTI_PART_SUFFIXES else 2
    domains = tuple(".".join(labels[i:]) for i in range(len(labels) - keep + 1))
    return f"https://{host}", host, domains


def is_extai_work_key(work_key: str) -> bool:
    value = (work_key or "").strip().lower()
    return value.startswith(EXTAI_WORK_KEY_PREFIXES)


def extai_url_host(url: str) -> str:
    return urllib.parse.urlparse(str(url or "")).netloc.lower()


def _extai_host_matches(tab_url: str, host: str) -> bool:
    tab_host = extai_url_host(tab_url)
    return bool(host) and (tab_host == host or tab_host.endswith(f".{host}"))


def pick_extai_tab(
    tabs: list[dict[str, Any]],
    url: str,
    sibling_hosts: set[str],
) -> tuple[dict[str, Any] | None, str]:
    """Pick the tab an extai provider may use in the shared fixed-profile Chrome.

    Order: tab already on the provider host -> blank tab -> tab of a sibling extai
    provider (takeover). Any other tab belongs to the user and is never navigated.
    """
    host = extai_url_host(url)
    pages = [t for t in tabs if isinstance(t, dict) and str(t.get("id") or "")]
    for tab in pages:
        if _extai_host_matches(str(tab.get("url") or ""), host):
            return tab, "reuse"
    for tab in pages:
        if str(tab.get("url") or "").strip().lower() in EXTAI_BLANK_TAB_URLS:
            return tab, "blank"
    for tab in pages:
        tab_host = extai_url_host(str(tab.get("url") or ""))
        if tab_host and tab_host in sibling_hosts:
            return tab, "takeover"
    return None, ""


def default_work_session_label(work_key: str) -> str:
    return DEFAULT_WORK_SESSION_LABELS.get(work_key, f"Browser work session: {work_key}")


def window_layout_for_work_key(work_key: str) -> dict[str, Any]:
    normalized = str(work_key or "").strip().lower()
    for prefix, layout in WORK_SESSION_WINDOW_LAYOUTS:
        if normalized.startswith(prefix):
            return {key: dict(value) if isinstance(value, dict) else value for key, value in layout.items()}
    return {
        key: dict(value) if isinstance(value, dict) else value
        for key, value in DEFAULT_WORK_SESSION_WINDOW_LAYOUT.items()
    }


def looks_like_protected_label(label: str) -> bool:
    normalized = (label or "").strip().lower()
    return any(marker in normalized for marker in PROTECTED_LABEL_MARKERS)


class _LocalAgentLocator:
    def __init__(self, page: "_LocalAgentPage", selector: str):
        self._page = page
        self._selector = selector

    @property
    def first(self) -> "_LocalAgentLocator":
        return self

    async def aria_snapshot(self) -> str:
        text = await self._page._run_browser_command(
            "browser_get_text",
            {"selector": self._selector if self._selector != "body" else ""},
        )
        return str(text.get("text") or "")

    async def click(self, **_: Any) -> None:
        await self._page.click(self._selector)

    async def fill(self, value: str, **_: Any) -> None:
        await self._page.fill(self._selector, value)

    async def clear(self, **_: Any) -> None:
        await self._page.fill(self._selector, "")


class _LocalAgentPage:
    """Small Playwright-like facade backed by PC Agent browser commands."""

    def __init__(self, session: BrowserBridgeSession, service: "BrowserBridgeService"):
        self._session = session
        self._service = service
        self._recovered_error_codes: set[str] = set()
        self.eval_skipped_reason = ""
        self.last_screenshot_target_id = ""
        self._sync_from_session(session)

    def _sync_from_session(self, session: BrowserBridgeSession | None = None) -> None:
        if session is not None:
            self._session = session
        metadata = dict(self._session.endpoint.metadata or {})
        self._agent_id = str(metadata.get("agent_id") or "")
        self._port = int(metadata.get("port") or 9222)
        self.url = str(metadata.get("last_url") or "about:blank")
        self._target_id = str(metadata.get("page_target_id") or "")

    def _pin_target(self, target_id: str) -> None:
        target_id = str(target_id or "").strip()
        if not target_id or target_id == self._target_id:
            return
        self._target_id = target_id
        metadata = dict(self._session.endpoint.metadata or {})
        metadata["page_target_id"] = target_id
        self._session.endpoint.metadata = metadata

    def _record_actual_url(self, url: str) -> None:
        url = str(url or "").strip()
        if not url.startswith(("http://", "https://")):
            return
        self.url = url
        metadata = dict(self._session.endpoint.metadata or {})
        metadata["last_url"] = url
        self._session.endpoint.metadata = metadata

    def _params(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(params or {})
        payload.setdefault("port", self._port)
        return payload

    async def _run_browser_command(
        self,
        command_type: str,
        params: dict[str, Any] | None = None,
        *,
        command_timeout_seconds: float = LOCAL_AGENT_COMMAND_TIMEOUT_SECONDS,
        queue_wait_timeout_seconds: float = LOCAL_AGENT_QUEUE_WAIT_SECONDS,
        recover: bool = True,
    ) -> dict[str, Any]:
        from app.services.pc_agent_manager import pc_agent_manager

        recovery_attempted = False
        requested_url = str((params or {}).get("url") or self.url or "about:blank")

        while True:
            # 상위 시한이 지난 호출 맥락이면 여기서 막는다(복구 재시도 continue 포함).
            budget_remaining = pc_agent_budget.ensure_open(command_type)
            merged = self._params(params)
            if "work_key" not in merged and hasattr(self._session, "work_key") and self._session.work_key:
                merged["work_key"] = self._session.work_key
            if not recover:
                # 이 호출은 세션을 연 적이 없다. 매니저의 타임아웃 정리가 세션을 닫지 않게 한다.
                merged["owned_work_key"] = "none:read-only-probe"
            if budget_remaining is not None:
                if command_type == "browser_eval":
                    usable = budget_remaining - pc_agent_budget.BUDGET_RESERVE_SECONDS
                    if usable < 1.0:
                        raise pc_agent_budget.PcAgentDeadlineExceeded(
                            f"pc_agent_deadline_exceeded: browser_eval not sent, remaining={budget_remaining:.1f}s"
                        )
                    queue_wait_timeout_seconds = min(float(queue_wait_timeout_seconds), max(1.0, usable / 3.0))
                    command_timeout_seconds = min(float(command_timeout_seconds), max(1.0, usable - queue_wait_timeout_seconds))
                    if "timeout_ms" in merged:
                        try:
                            merged["timeout_ms"] = int(min(float(merged["timeout_ms"]), command_timeout_seconds * 1000))
                        except (TypeError, ValueError):
                            pass
                # 서버(API 프로세스)가 late result 재사용 가능 여부를 판단할 상위 시한.
                merged["upper_deadline_seconds"] = round(max(0.0, budget_remaining), 1)
            if command_type in LOCAL_AGENT_JS_COMMANDS and requested_url and requested_url != "about:blank":
                merged.setdefault("target_url", requested_url)
            if command_type in LOCAL_AGENT_JS_COMMANDS:
                merged.setdefault("evaluate_timeout_seconds", max(1.0, min(60.0, command_timeout_seconds - 0.5)))
            if self._target_id and command_type in LOCAL_AGENT_TARGET_PINNED_COMMANDS:
                merged.setdefault("target_id", self._target_id)

            route_active_first = self._service._route_pc_agent_via_active_api_first()
            if route_active_first:
                queue_wait_timeout_seconds = min(
                    float(queue_wait_timeout_seconds),
                    self._service._sidecar_queue_wait_timeout_seconds(),
                )
                command_timeout_seconds = min(
                    float(command_timeout_seconds),
                    self._service._sidecar_command_timeout_seconds(command_type),
                )
            lease_ttl_seconds = int(command_timeout_seconds + LOCAL_AGENT_LEASE_BUFFER_SECONDS)
            if route_active_first:
                active_result = await self._service._execute_pc_agent_route_via_active_api(
                    command_type=command_type,
                    params=merged,
                    agent_id=self._agent_id,
                    job_type=f"browser_bridge_{self._session.session_id}",
                    required_capabilities=["interactive_browser"],
                    queue_wait_timeout_seconds=queue_wait_timeout_seconds,
                    lease_ttl_seconds=lease_ttl_seconds,
                    command_timeout_seconds=command_timeout_seconds,
                )
                result = active_result or {
                    "status": "error",
                    "error_code": "PC_AGENT_ROUTE_UNAVAILABLE",
                    "message": "active AADS API PC Agent route unavailable",
                }
            else:
                result = await pc_agent_manager.execute_routed_command(
                    command_type=command_type,
                    params=merged,
                    agent_id=self._agent_id,
                    job_type=f"browser_bridge_{self._session.session_id}",
                    required_capabilities=["interactive_browser"],
                    queue_if_busy=True,
                    wait_for_turn=True,
                    queue_wait_timeout_seconds=queue_wait_timeout_seconds,
                    lease_ttl_seconds=lease_ttl_seconds,
                    command_timeout_seconds=command_timeout_seconds,
                )
                if result.get("status") != "success" and (
                    str(result.get("error_code") or "") == "PC_AGENT_OFFLINE"
                    or os.path.exists("/.dockerenv")
                ):
                    active_result = await self._service._execute_pc_agent_route_via_active_api(
                        command_type=command_type,
                        params=merged,
                        agent_id=self._agent_id,
                        job_type=f"browser_bridge_{self._session.session_id}",
                        required_capabilities=["interactive_browser"],
                        queue_wait_timeout_seconds=queue_wait_timeout_seconds,
                        lease_ttl_seconds=lease_ttl_seconds,
                        command_timeout_seconds=command_timeout_seconds,
                    )
                    if active_result is not None:
                        result = active_result

            result = self._service._coerce_pc_agent_embedded_success(result)
            if result.get("status") == "success":
                command_result = result.get("result") if isinstance(result, dict) else None
                data = command_result.get("result") if isinstance(command_result, dict) else None
                if data is None and isinstance(command_result, dict):
                    data = command_result.get("data")
                if data is None and isinstance(result, dict):
                    data = result.get("data")
                if isinstance(data, dict):
                    if data.get("error"):
                        raise BrowserBridgeError(
                            str(data.get("error")),
                            error_code=str(data.get("error_code") or ""),
                            detail=data,
                        )
                    answered_by = str(data.get("target_id") or "")
                    sent_target = str(merged.get("target_id") or "")
                    if sent_target and answered_by and answered_by != sent_target:
                        raise BrowserBridgeError(
                            "PC 가 요청한 탭이 아닌 다른 탭에서 응답했습니다",
                            error_code="TARGET_MISMATCH",
                            detail={
                                "requested_target_id": sent_target,
                                "answered_target_id": answered_by,
                                "command": command_type,
                                "dispatch_state": "uncertain",
                                "retry_safe": False,
                            },
                        )
                    if answered_by:
                        self._pin_target(answered_by)
                    observed_url = ""
                    if command_type != "browser_navigate":
                        observed_url = str(data.get("href_after") or data.get("target_url") or "")
                    self._service._mark_local_agent_session_healthy(
                        self._session,
                        agent_id=self._agent_id,
                        port=self._port,
                        last_url=observed_url if observed_url.startswith("http") else (
                            requested_url if command_type == "browser_navigate" else ""
                        ),
                    )
                    if observed_url.startswith("http"):
                        self.url = observed_url
                    return data
                self._service._mark_local_agent_session_healthy(
                    self._session,
                    agent_id=self._agent_id,
                    port=self._port,
                    last_url=requested_url if command_type == "browser_navigate" else "",
                )
                return {}

            error_code, error_message, error_detail = self._service._extract_pc_agent_route_error(result)
            if command_type in LOCAL_AGENT_NON_REPLAYABLE_COMMANDS:
                error_detail = dict(error_detail or {})
                error_detail.setdefault("dispatch_state", "uncertain")
                error_detail["retry_safe"] = False
                raise BrowserBridgeError(error_message, error_code=error_code, detail=error_detail)
            if (
                recover
                and not recovery_attempted
                and self._session.work_key
                and error_code in LOCAL_AGENT_RECOVERABLE_ERROR_CODES
                and error_code not in self._recovered_error_codes
            ):
                self._recovered_error_codes.add(error_code)
                recovered = await self._service._recover_local_agent_session(
                    self._session,
                    reason=error_code,
                    agent_id=self._agent_id,
                    preferred_port=self._port,
                    requested_url=requested_url,
                )
                if recovered is not None:
                    recovery_attempted = True
                    self._sync_from_session(recovered)
                    continue
            raise BrowserBridgeError(error_message, error_code=error_code, detail=error_detail)

    @staticmethod
    def _playwright_timeout_seconds(value: Any, default_seconds: float) -> float:
        try:
            timeout_ms = float(value)
        except (TypeError, ValueError):
            return default_seconds
        if timeout_ms <= 0:
            return default_seconds
        # ``default_seconds`` is the fallback, not a hard ceiling.  Capping an
        # explicit recipe timeout at the default made slow but successful PC
        # navigations (Coupang is a real example) fail three times at 30s even
        # though the page finished loading shortly afterwards.  Honour the
        # caller up to a bounded two-minute ceiling.
        return max(1.0, min(120.0, timeout_ms / 1000.0))

    async def goto(self, url: str, **kwargs: Any) -> None:
        command_timeout_seconds = self._playwright_timeout_seconds(
            kwargs.get("timeout"),
            LOCAL_AGENT_NAVIGATION_TIMEOUT_SECONDS,
        )
        await self._run_browser_command(
            "browser_navigate",
            {"url": url},
            command_timeout_seconds=command_timeout_seconds,
        )
        # Try to capture the actual URL after potential server-side redirects
        # (e.g., AADS URL → /login). Without this, page.url always returns the
        # requested URL, so redirect detection in callers never fires.
        actual_url = url
        self.eval_skipped_reason = ""
        remaining = pc_agent_budget.remaining_seconds()
        if remaining is not None and remaining < pc_agent_budget.HREF_EVAL_ESTIMATE_SECONDS:
            # navigate 는 이미 성공했다. 남은 시간으로 eval 을 못 끝내면 보내지 않고 성공을 유지한다.
            self.eval_skipped_reason = (
                f"deadline_remaining_{max(0.0, remaining):.1f}s_below_eval_estimate_"
                f"{pc_agent_budget.HREF_EVAL_ESTIMATE_SECONDS:.0f}s"
            )
            logger.info(
                "pc_agent_goto_href_eval_skipped url=%s reason=%s",
                url,
                self.eval_skipped_reason,
            )
        else:
            try:
                href_data = await self._run_browser_command(
                    "browser_eval",
                    {"expression": "window.location.href"},
                    command_timeout_seconds=10.0,
                )
                href = str(href_data.get("value") or "").strip()
                if href.startswith("http"):
                    actual_url = href
            except pc_agent_budget.PcAgentDeadlineExceeded as exc:
                self.eval_skipped_reason = str(exc)
            except Exception:
                pass
        self.url = actual_url
        metadata = dict(self._session.endpoint.metadata or {})
        metadata["last_url"] = actual_url
        self._session.endpoint.metadata = metadata

    async def title(self) -> str:
        data = await self._run_browser_command(
            "browser_eval",
            {"expression": "document.title"},
            command_timeout_seconds=LOCAL_AGENT_SNAPSHOT_TIMEOUT_SECONDS,
        )
        return str(data.get("value") or "")

    def locator(self, selector: str) -> _LocalAgentLocator:
        return _LocalAgentLocator(self, selector)

    # Matches arrow/function expressions that must be called.
    # Distinguishes true arrow-function params ( `() =>`, `(a) =>`, `x =>` )
    # from IIFEs like `(function(){})()` or `(()=>{})()`  which start with `((`.
    _FUNC_EXPR_RE = re.compile(
        r"^(?:async\s+)?"
        r"(?:"
        r"\(\s*\)\s*=>"                        # no-arg: () =>
        r"|\(\s*[a-zA-Z_$][^)]*\)\s*=>"       # with-arg: (a, b) =>
        r"|[a-zA-Z_$][a-zA-Z0-9_$]*\s*=>"     # single-arg no-paren: x =>
        r"|function[\s(]"                       # function expression
        r")"
    )

    async def evaluate(self, expression: str, arg: Any = None, *, recover: bool = True, **kwargs: Any) -> Any:
        expr = expression.strip()
        command_timeout_seconds = self._playwright_timeout_seconds(
            kwargs.get("timeout"),
            LOCAL_AGENT_SNAPSHOT_TIMEOUT_SECONDS,
        )
        queue_wait_timeout_seconds = min(
            LOCAL_AGENT_QUEUE_WAIT_SECONDS,
            max(1.0, min(5.0, command_timeout_seconds / 3.0)),
        )
        if kwargs.get("timeout") is None and expr in {
            "window.location.href",
            "document.body ? document.body.innerHTML : ''",
            "document.title",
        }:
            command_timeout_seconds = min(command_timeout_seconds, 30.0)
        if arg is not None:
            # Keep sensitive arguments beyond the PC Agent's 200-character log preview.
            redacted_prefix = "/* browser-bridge argument redacted */" + (" " * 220)
            expr = f"{redacted_prefix}({expr})({json.dumps(arg)})"
        # Wrap no-argument arrow/function expressions as an IIFE to match
        # Playwright page.evaluate() semantics.
        elif self._FUNC_EXPR_RE.match(expr):
            expr = f"({expr})()"
        browser_params: dict[str, Any] = {
            "expression": expr,
            "timeout_ms": int(max(1.0, command_timeout_seconds) * 1000),
        }
        if kwargs.get("await_promise"):
            browser_params["await_promise"] = True
        data = await self._run_browser_command(
            "browser_eval",
            browser_params,
            command_timeout_seconds=command_timeout_seconds,
            queue_wait_timeout_seconds=queue_wait_timeout_seconds,
            recover=recover,
        )
        value = data.get("value")
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return value
        return value

    async def screenshot(self, **_: Any) -> bytes:
        data = await self._run_browser_command(
            "browser_screenshot",
            {"format": "png"},
            command_timeout_seconds=LOCAL_AGENT_SNAPSHOT_TIMEOUT_SECONDS,
        )
        encoded = str(data.get("screenshot_base64") or "")
        self.last_screenshot_target_id = str(data.get("target_id") or "")
        return base64.b64decode(encoded.encode("ascii")) if encoded else b""

    async def click(self, selector: str, **kwargs: Any) -> None:
        await self.click_detailed(selector, strict=bool(kwargs.get("strict", False)))

    async def click_detailed(
        self,
        selector: str,
        *,
        strict: bool = True,
        nth: int | None = None,
        expect: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """클릭을 한 번만 전달하고 dispatched/verified 를 구분한 PC 응답을 돌려준다.

        PC 가 클릭을 전달했지만 expect 후조건을 확인하지 못하면 BrowserBridgeError(CLICK_NOT_VERIFIED)
        이며 detail.dispatched=True 이다. 이 경우에도 재전송하지 않는다.
        """
        params: dict[str, Any] = {"selector": selector, "strict": strict}
        if nth is not None:
            params["nth"] = int(nth)
        if expect:
            params["expect"] = dict(expect)
        return await self._run_browser_command("browser_click", params)

    async def observe(self, *, attempts: int = LOCAL_AGENT_OBSERVE_ATTEMPTS) -> dict[str, Any]:
        """같은 탭의 href + 본문 + 컨트롤 상태(checked/selected/disabled/dialog)를 한 번에 읽는다.

        탐색 중 문서가 교체되면(실행 컨텍스트 소멸 등) 제한된 횟수만 다시 읽고, 끝내 못 읽으면
        SNAPSHOT_UNSTABLE 로 명시 실패한다. 본문 텍스트는 ARIA 트리가 아니다.
        """
        non_retryable = {"TARGET_MISMATCH", "TARGET_NOT_FOUND", "PC_AGENT_OFFLINE"}
        last_code = ""
        last_message = ""
        total = max(1, int(attempts))
        for attempt in range(1, total + 1):
            try:
                data = await self._run_browser_command(
                    "browser_eval",
                    {"expression": PAGE_OBSERVE_JS},
                    command_timeout_seconds=30.0,
                    queue_wait_timeout_seconds=5.0,
                )
            except BrowserBridgeError as exc:
                if exc.error_code in non_retryable:
                    raise
                last_code, last_message = exc.error_code, str(exc)
            else:
                value = data.get("value")
                if isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except ValueError:
                        value = None
                if isinstance(value, dict) and value.get("href"):
                    stable = str(value.get("ready") or "") != "loading"
                    if stable or attempt == total:
                        self._record_actual_url(str(value.get("href") or ""))
                        value["stable"] = stable
                        value["attempts"] = attempt
                        value["target_id"] = str(data.get("target_id") or self._target_id or "")
                        return value
                    last_code, last_message = "DOCUMENT_LOADING", "document.readyState=loading"
                else:
                    last_code, last_message = "OBSERVATION_UNREADABLE", "page observation was not an object"
            if attempt < total:
                await asyncio.sleep(LOCAL_AGENT_OBSERVE_RETRY_SECONDS)
        raise BrowserBridgeError(
            f"페이지 관측 실패 — 탐색 중이거나 읽을 수 없습니다 ({last_code or 'unknown'})",
            error_code="SNAPSHOT_UNSTABLE",
            detail={"attempts": total, "last_error_code": last_code, "last_error": last_message[:200]},
        )

    async def fill(self, selector: str, value: str, **_: Any) -> None:
        # Assigning el.value can update React's value tracker before input fires,
        # leaving the form state empty even though the DOM displays a password.
        # Use the native setter and return only booleans, never the secret value.
        expression = f"""(() => {{
            const el = document.querySelector({json.dumps(selector)});
            if (!el || el.disabled || el.readOnly) return {{filled: false}};
            const proto = el.tagName === 'TEXTAREA'
                ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
            if (!setter) return {{filled: false}};
            el.focus();
            const expected = {json.dumps(value)};
            setter.call(el, expected);
            el.dispatchEvent(new Event('input', {{bubbles: true}}));
            el.dispatchEvent(new Event('change', {{bubbles: true}}));
            return {{filled: el.value === expected}};
        }})()"""
        result = await self._run_browser_command("browser_eval", {"expression": expression})
        state = result.get("value")
        if isinstance(state, str):
            try:
                state = json.loads(state)
            except ValueError:
                state = None
        if not isinstance(state, dict) or state.get("filled") is not True:
            raise BrowserBridgeError("browser input did not accept value", error_code="INPUT_FILL_NOT_CONFIRMED")

    async def press_key(self, key: str, selector: str = "") -> None:
        await self._run_browser_command("browser_press_key", {"key": key, "selector": selector})

    async def select_option(self, selector: str, value: str | list[str], **_: Any) -> None:
        await self._run_browser_command("browser_select_option", {"selector": selector, "value": value})

    async def set_checked(self, selector: str, checked: bool, **_: Any) -> None:
        await self._run_browser_command("browser_check", {"selector": selector, "checked": checked})

    async def set_input_files(self, selector: str, files: str | list[str], **_: Any) -> None:
        file_paths = files if isinstance(files, list) else [files]
        await self._run_browser_command("browser_file_upload", {"selector": selector, "file_paths": file_paths})

    async def download(self, selector: str, download_dir: str = "", timeout_seconds: float = 60) -> dict[str, Any]:
        return await self._run_browser_command(
            "browser_download",
            {"selector": selector, "download_dir": download_dir, "timeout_seconds": timeout_seconds},
            command_timeout_seconds=max(float(timeout_seconds) + 15, LOCAL_AGENT_COMMAND_TIMEOUT_SECONDS),
        )

    async def wait_for_timeout(self, ms: int) -> None:
        await asyncio.sleep(max(0, ms) / 1000)

    def is_closed(self) -> bool:
        """Match Playwright's Page contract for tab-reuse callers."""
        return False

    async def close(self) -> None:
        return None


class _LocalAgentContext:
    def __init__(self, session: BrowserBridgeSession, service: "BrowserBridgeService"):
        self._session = session
        self._page = _LocalAgentPage(session, service)

    @property
    def pages(self) -> list[_LocalAgentPage]:
        return [self._page]

    async def new_page(self) -> _LocalAgentPage:
        return self._page


class BrowserBridgeService:
    """Reusable browser-session service for tools, APIs, and E2E adapters."""

    def __init__(
        self,
        pairings: PairingManager | None = None,
        sessions: SessionRegistry | None = None,
        storage_states: StorageStateManager | None = None,
    ):
        self.pairings = pairings or PairingManager()
        self.sessions = sessions or SessionRegistry()
        self.storage_states = storage_states or StorageStateManager()
        self._context_lock: Optional[asyncio.Lock] = None
        self._pw_handle: Any = None
        self._headless_browser: Any = None
        self._headless_context: Any = None
        self._headless_work_contexts: dict[str, tuple[Any, Any]] = {}
        self._headless_work_last_used: dict[str, float] = {}
        self._session_contexts: dict[str, Any] = {}
        self._session_browsers: dict[str, Any] = {}
        self._active_api_route_url_cache: str = ""

    def create_pairing(
        self,
        label: str = "CEO local Chrome",
        created_by: str = "",
        ttl_seconds: int = 600,
    ) -> PairingCreated:
        return self.pairings.create_pairing(label=label, created_by=created_by, ttl_seconds=ttl_seconds)

    def register_session(
        self,
        *,
        pairing_token: str,
        label: str,
        endpoint_kind: str,
        endpoint_url: str | None = None,
        browser_name: str = "chromium",
        storage_state: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        activate: bool = True,
        expires_hours: int | None = None,
        work_key: str = "",
        protected: bool = False,
    ) -> BrowserBridgeSession:
        normalized_work_key = normalize_work_key(work_key) if work_key else ""
        is_protected = bool(protected or normalized_work_key in PROTECTED_WORK_KEYS or looks_like_protected_label(label))
        endpoint_metadata = dict(metadata or {})
        if normalized_work_key:
            endpoint_metadata["work_key"] = normalized_work_key
            endpoint_metadata["protected"] = is_protected
        endpoint = BrowserEndpoint(
            kind=BrowserEndpointKind(endpoint_kind),
            url=endpoint_url,
            browser_name=browser_name or "chromium",
            metadata=endpoint_metadata,
        )
        validate_bridge_endpoint(endpoint.kind, endpoint.url)

        pairing = self.pairings.consume(pairing_token)
        session_id = new_session_id()
        storage_state_ref = None
        if storage_state is not None:
            storage_state_ref = self.storage_states.save(session_id, storage_state)

        expires_at = utcnow() + timedelta(hours=expires_hours) if expires_hours else None
        session = BrowserBridgeSession(
            session_id=session_id,
            label=label or pairing.label or "Browser Bridge Session",
            endpoint=endpoint,
            registered_at=utcnow(),
            pairing_id=pairing.pairing_id,
            storage_state_ref=storage_state_ref,
            created_by=pairing.created_by,
            expires_at=expires_at,
            work_key=normalized_work_key,
            protected=is_protected,
        )
        return self.sessions.register(session, activate=activate and not normalized_work_key)

    def register_trusted_session(
        self,
        *,
        label: str,
        endpoint_kind: str,
        endpoint_url: str | None = None,
        browser_name: str = "chromium",
        metadata: dict[str, Any] | None = None,
        activate: bool = False,
        expires_hours: int | None = None,
        session_id: str | None = None,
        created_by: str = "system",
        work_key: str = "",
        protected: bool = False,
    ) -> BrowserBridgeSession:
        normalized_work_key = normalize_work_key(work_key) if work_key else ""
        is_protected = bool(protected or normalized_work_key in PROTECTED_WORK_KEYS or looks_like_protected_label(label))
        endpoint_metadata = dict(metadata or {})
        if normalized_work_key:
            endpoint_metadata["work_key"] = normalized_work_key
            endpoint_metadata["protected"] = is_protected
        endpoint = BrowserEndpoint(
            kind=BrowserEndpointKind(endpoint_kind),
            url=endpoint_url,
            browser_name=browser_name or "chromium",
            metadata=endpoint_metadata,
        )
        validate_bridge_endpoint(endpoint.kind, endpoint.url)
        expires_at = utcnow() + timedelta(hours=expires_hours) if expires_hours else None
        session = BrowserBridgeSession(
            session_id=session_id or new_session_id(),
            label=label or "Browser Bridge Session",
            endpoint=endpoint,
            registered_at=utcnow(),
            created_by=created_by,
            expires_at=expires_at,
            work_key=normalized_work_key,
            protected=is_protected,
        )
        return self.sessions.register(session, activate=activate)

    async def ensure_pc_agent_cdp_session(
        self,
        *,
        agent_id: str = "",
        label: str = "PC Agent Chrome",
        url: str = "about:blank",
        preferred_port: int | None = None,
        isolated_profile: bool = True,
        isolation_id: str = "",
        activate: bool = False,
        work_key: str = "",
        protected: bool = False,
        force_recreate: bool = False,
        queue_wait_timeout_seconds: float | None = None,
        command_timeout_seconds: float | None = None,
        profile_lane: str = "",
        agent_work_key: str = "",
    ) -> BrowserBridgeSession:
        """Launch or reuse Chrome through PC Agent and register a local-agent bridge session.

        agent_work_key 는 PC Agent 쪽 CDP 소유권 키다. 비우면 work_key 와 같다.
        """
        from app.services.pc_agent_manager import pc_agent_manager

        remaining = pc_agent_budget.ensure_open("browser_launch")
        normalized_work_key = normalize_work_key(work_key) if work_key else ""
        is_protected = bool(protected or normalized_work_key in PROTECTED_WORK_KEYS or looks_like_protected_label(label))
        launch_params: dict[str, Any] = {
            "url": url or "about:blank",
            "dynamic_port": True,
            "isolated_profile": isolated_profile,
            "new_window": False,
        }
        if normalized_work_key:
            for layout_key, layout_value in window_layout_for_work_key(normalized_work_key).items():
                launch_params.setdefault(layout_key, layout_value)
        if command_timeout_seconds is not None:
            launch_params["ready_timeout_seconds"] = max(
                15.0,
                min(90.0, float(command_timeout_seconds) - 5.0),
            )
        if preferred_port:
            launch_params["preferred_port"] = int(preferred_port)
        base_isolation_id = isolation_id or normalized_work_key
        if base_isolation_id and isolated_profile:
            # Workflow sessions use one stable Chrome profile. Changing the
            # profile on recreate loses bank portal login/cookie state.
            launch_params["isolation_id"] = base_isolation_id
        shared_agent_key = str(agent_work_key or "").strip()
        if shared_agent_key and shared_agent_key == normalized_work_key:
            shared_agent_key = ""
        if shared_agent_key:
            launch_params["work_key"] = shared_agent_key
            # 공유 CDP 세션의 last_target_id 가 다른 provider 탭을 가리키므로 launch 는 탐색하지 않는다.
            # provider 탭 이동은 아래 _extai_attach_tab 이 target_id 를 명시해 수행한다.
            launch_params["url"] = "about:blank"
        elif normalized_work_key:
            launch_params["work_key"] = normalized_work_key

        # The manager consumes upper_deadline_seconds for late results. The PC
        # needs an absolute deadline that also covers time spent in the queue.
        if remaining is not None:
            launch_params["upper_deadline_seconds"] = remaining
            launch_params["deadline_epoch_seconds"] = time.time() + remaining

        if force_recreate and normalized_work_key and shared_agent_key:
            logger.info(
                "browser_bridge_force_recreate_cleanup_skipped work_key=%s agent_work_key=%s reason=shared_fixed_profile",
                normalized_work_key,
                shared_agent_key,
            )
        elif force_recreate and normalized_work_key:
            close_params = {
                "work_key": normalized_work_key,
                "close_browser": True,
                "close_tabs": True,
                "reason": "browser_bridge_force_recreate",
                "command_timeout_seconds": 10,
            }
            close_result: dict[str, Any] | None = None
            try:
                if self._route_pc_agent_via_active_api_first():
                    close_result = await self._execute_pc_agent_route_via_active_api(
                        command_type="browser_close_session",
                        params=close_params,
                        agent_id=agent_id,
                        job_type="browser_bridge_force_recreate_cleanup",
                        required_capabilities=["interactive_browser"],
                        queue_wait_timeout_seconds=10,
                        lease_ttl_seconds=30,
                        command_timeout_seconds=10,
                    )
                if close_result is None:
                    close_result = await pc_agent_manager.execute_routed_command(
                        command_type="browser_close_session",
                        params=close_params,
                        agent_id=agent_id,
                        job_type="browser_bridge_force_recreate_cleanup",
                        required_capabilities=["interactive_browser"],
                        queue_if_busy=True,
                        wait_for_turn=True,
                        queue_wait_timeout_seconds=10,
                        lease_ttl_seconds=30,
                        command_timeout_seconds=10,
                    )
                    if (
                        isinstance(close_result, dict)
                        and close_result.get("status") != "success"
                        and str(close_result.get("error_code") or "") in {"PC_AGENT_OFFLINE", "NO_CAPABLE_AGENT"}
                    ):
                        peer_close = await self._execute_pc_agent_route_via_active_api(
                            command_type="browser_close_session",
                            params=close_params,
                            agent_id=agent_id,
                            job_type="browser_bridge_force_recreate_cleanup",
                            required_capabilities=["interactive_browser"],
                            queue_wait_timeout_seconds=10,
                            lease_ttl_seconds=30,
                            command_timeout_seconds=10,
                        )
                        if peer_close is not None:
                            close_result = peer_close
                logger.info(
                    "browser_bridge_force_recreate_cleanup work_key=%s status=%s error_code=%s",
                    normalized_work_key,
                    close_result.get("status") if isinstance(close_result, dict) else "",
                    close_result.get("error_code") if isinstance(close_result, dict) else "",
                )
            except Exception as exc:
                logger.warning(
                    "browser_bridge_force_recreate_cleanup_failed work_key=%s err=%s",
                    normalized_work_key,
                    exc,
                )

        pc_agent_budget.ensure_open("browser_launch")
        if self._route_pc_agent_via_active_api_first():
            active_queue_wait = (
                float(queue_wait_timeout_seconds)
                if queue_wait_timeout_seconds is not None
                else self._sidecar_queue_wait_timeout_seconds()
            )
            active_command_timeout = (
                float(command_timeout_seconds)
                if command_timeout_seconds is not None
                else self._sidecar_command_timeout_seconds("browser_launch")
            )
            active_routed = await self._execute_pc_agent_route_via_active_api(
                command_type="browser_launch",
                params=launch_params,
                agent_id=agent_id,
                job_type="browser_bridge_launch",
                required_capabilities=["interactive_browser"],
                queue_wait_timeout_seconds=active_queue_wait,
                lease_ttl_seconds=int(active_command_timeout + LOCAL_AGENT_LEASE_BUFFER_SECONDS),
                command_timeout_seconds=active_command_timeout,
            )
            routed = active_routed or {
                "status": "error",
                "error_code": "PC_AGENT_ROUTE_UNAVAILABLE",
                "message": "active AADS API PC Agent route unavailable",
            }
        else:
            direct_queue_wait = float(queue_wait_timeout_seconds) if queue_wait_timeout_seconds is not None else 120
            direct_command_timeout = float(command_timeout_seconds) if command_timeout_seconds is not None else 180
            routed = await pc_agent_manager.execute_routed_command(
                command_type="browser_launch",
                params=launch_params,
                agent_id=agent_id,
                job_type="browser_bridge_launch",
                required_capabilities=["interactive_browser"],
                queue_if_busy=True,
                wait_for_turn=True,
                queue_wait_timeout_seconds=direct_queue_wait,
                lease_ttl_seconds=int(direct_command_timeout + LOCAL_AGENT_LEASE_BUFFER_SECONDS),
                command_timeout_seconds=direct_command_timeout,
            )
            if routed.get("status") != "success" and str(routed.get("error_code") or "") in {"PC_AGENT_OFFLINE", "NO_CAPABLE_AGENT"}:
                pc_agent_budget.ensure_open("browser_launch")
                active_routed = await self._execute_pc_agent_route_via_active_api(
                    command_type="browser_launch",
                    params=launch_params,
                    agent_id=agent_id,
                    job_type="browser_bridge_launch",
                    required_capabilities=["interactive_browser"],
                )
                if active_routed is not None:
                    routed = active_routed
        pc_agent_budget.ensure_open("browser_launch")
        routed = self._coerce_pc_agent_embedded_success(routed)
        if routed.get("status") != "success":
            launch_error_code, _launch_error_message, _launch_error_detail = self._extract_pc_agent_route_error(routed)
            if shared_agent_key and launch_error_code in {"CDP_NOT_READY", "COMMAND_TIMEOUT"}:
                # health/tabs fallback 은 포트에 떠 있는 Chrome 의 프로필을 확인하지 못한 채 세션으로 등록한다.
                # 고정 프로필 레인에서는 그 Chrome 이 이전 isolated 프로필일 수 있어 fail-closed 한다.
                raise BrowserBridgeError(
                    "extai fixed-profile Chrome did not become ready; refusing to adopt an unverified Chrome on the CDP port",
                    error_code="EXTAI_FIXED_PROFILE_UNVERIFIED",
                    detail={
                        "work_key": normalized_work_key,
                        "launch_error_code": launch_error_code,
                        "hint": "소유자 없는 Chrome 이 이미 고정 프로필을 점유 중이면 그 Chrome 창을 닫고 다시 시도",
                    },
                )
            if launch_error_code == "COMMAND_TIMEOUT":
                raise BrowserBridgeError(
                    _launch_error_message, error_code=launch_error_code, detail=_launch_error_detail,
                )
            if launch_error_code == "CDP_NOT_READY":
                health_timeout = max(10.0, min(30.0, float(command_timeout_seconds or 30.0)))
                health_params: dict[str, Any] = {
                    "work_key": normalized_work_key or launch_params.get("work_key") or "",
                    "command_timeout_seconds": health_timeout,
                }
                if preferred_port:
                    health_params["preferred_port"] = int(preferred_port)
                health_routed = await self._execute_pc_agent_route_via_active_api(
                    command_type="browser_health",
                    params=health_params,
                    agent_id=agent_id,
                    job_type="browser_bridge_health_fallback",
                    required_capabilities=["interactive_browser"],
                    queue_wait_timeout_seconds=min(10.0, float(queue_wait_timeout_seconds or 10.0)),
                    lease_ttl_seconds=int(health_timeout + LOCAL_AGENT_LEASE_BUFFER_SECONDS),
                    command_timeout_seconds=health_timeout,
                )
                if health_routed is not None:
                    health_routed = self._coerce_pc_agent_embedded_success(health_routed)
                    if health_routed.get("status") == "success" and (
                        not normalized_work_key.startswith("yeoljeong-bank-")
                        or self._route_result_matches_requested_host(health_routed, str(url or ""))
                    ):
                        routed = health_routed
                if routed.get("status") != "success" and not self._route_pc_agent_via_active_api_first():
                    health_routed = await pc_agent_manager.execute_routed_command(
                        command_type="browser_health",
                        params=health_params,
                        agent_id=agent_id,
                        job_type="browser_bridge_health_fallback",
                        required_capabilities=["interactive_browser"],
                        queue_if_busy=True,
                        wait_for_turn=True,
                        queue_wait_timeout_seconds=min(10.0, float(queue_wait_timeout_seconds or 10.0)),
                        lease_ttl_seconds=int(health_timeout + LOCAL_AGENT_LEASE_BUFFER_SECONDS),
                        command_timeout_seconds=health_timeout,
                    )
                    health_routed = self._coerce_pc_agent_embedded_success(health_routed)
                    if health_routed.get("status") == "success" and (
                        not normalized_work_key.startswith("yeoljeong-bank-")
                        or self._route_result_matches_requested_host(health_routed, str(url or ""))
                    ):
                        routed = health_routed
                if routed.get("status") != "success":
                    tabs_params: dict[str, Any] = {
                        "work_key": normalized_work_key or launch_params.get("work_key") or "",
                        "command_timeout_seconds": health_timeout,
                    }
                    if preferred_port:
                        tabs_params["preferred_port"] = int(preferred_port)
                        tabs_params["port"] = int(preferred_port)
                    tabs_routed = await self._execute_pc_agent_route_via_active_api(
                        command_type="browser_tabs",
                        params=tabs_params,
                        agent_id=agent_id,
                        job_type="browser_bridge_tabs_fallback",
                        required_capabilities=["interactive_browser"],
                        queue_wait_timeout_seconds=min(10.0, float(queue_wait_timeout_seconds or 10.0)),
                        lease_ttl_seconds=int(health_timeout + LOCAL_AGENT_LEASE_BUFFER_SECONDS),
                        command_timeout_seconds=health_timeout,
                    )
                    tabs_routed = self._coerce_pc_agent_embedded_success(tabs_routed)
                    tabs_result = tabs_routed.get("result") if isinstance(tabs_routed, dict) else None
                    tabs_data = tabs_result.get("result") if isinstance(tabs_result, dict) else None
                    tabs = tabs_data.get("tabs") if isinstance(tabs_data, dict) else None
                    requested_host = urllib.parse.urlparse(str(url or "")).netloc.lower()
                    matching_tabs = []
                    if isinstance(tabs, list) and requested_host:
                        for tab in tabs:
                            if not isinstance(tab, dict):
                                continue
                            tab_host = urllib.parse.urlparse(str(tab.get("url") or "")).netloc.lower()
                            if tab_host == requested_host or tab_host.endswith(f".{requested_host}"):
                                matching_tabs.append(tab)
                    tabs_fallback_allowed = (
                        tabs_routed.get("status") == "success"
                        and isinstance(tabs, list)
                        and (not requested_host or str(url or "").strip() == "about:blank" or bool(matching_tabs))
                    )
                    if tabs_fallback_allowed:
                        routed = {
                            "status": "success",
                            "lease": tabs_routed.get("lease") or {"agent_id": agent_id},
                            "result": {
                                "result": {
                                    "port": int(preferred_port or tabs_data.get("port") or 9222),
                                    "work_key": normalized_work_key or launch_params.get("work_key") or "",
                                    "tabs_fallback": True,
                                }
                            },
                        }
                    elif tabs_routed.get("status") == "success" and isinstance(tabs, list):
                        navigate_params: dict[str, Any] = {
                            "url": str(url or ""),
                            "work_key": normalized_work_key or launch_params.get("work_key") or "",
                            "command_timeout_seconds": health_timeout,
                        }
                        if preferred_port:
                            navigate_params["preferred_port"] = int(preferred_port)
                            navigate_params["port"] = int(preferred_port)
                        navigate_routed = await self._execute_pc_agent_route_via_active_api(
                            command_type="browser_navigate",
                            params=navigate_params,
                            agent_id=agent_id,
                            job_type="browser_bridge_navigate_fallback",
                            required_capabilities=["interactive_browser"],
                            queue_wait_timeout_seconds=min(10.0, float(queue_wait_timeout_seconds or 10.0)),
                            lease_ttl_seconds=int(health_timeout + LOCAL_AGENT_LEASE_BUFFER_SECONDS),
                            command_timeout_seconds=health_timeout,
                        )
                        navigate_routed = self._coerce_pc_agent_embedded_success(navigate_routed)
                        if navigate_routed.get("status") == "success":
                            routed = {
                                "status": "success",
                                "lease": navigate_routed.get("lease") or tabs_routed.get("lease") or {"agent_id": agent_id},
                                "result": {
                                    "result": {
                                        "port": int(preferred_port or tabs_data.get("port") or 9222),
                                        "work_key": normalized_work_key or launch_params.get("work_key") or "",
                                        "tabs_navigation_fallback": True,
                                    }
                                },
                            }
                        else:
                            routed = {
                                "status": "error",
                                "error_code": "PC_AGENT_WRONG_PORTAL_SESSION",
                                "message": "PC Agent tabs fallback did not contain the requested portal URL",
                                "detail": {
                                    "requested_url": str(url or ""),
                                    "requested_host": requested_host,
                                    "tab_count": len(tabs),
                                    "navigate_error_code": str(navigate_routed.get("error_code") or ""),
                                },
                            }
        if routed.get("status") != "success":
            error_code, error_message, error_detail = self._extract_pc_agent_route_error(routed)
            raise BrowserBridgeError(
                error_message,
                error_code=error_code,
                detail=error_detail,
            )

        lease = routed.get("lease") or {}
        selected_agent_id = str(lease.get("agent_id") or agent_id or "")
        if not selected_agent_id:
            raise BrowserBridgeError("PC Agent browser_launch did not return agent_id")
        if agent_id and selected_agent_id != agent_id:
            raise BrowserBridgeError(
                f"PC Agent route selected unexpected agent_id {selected_agent_id}",
                error_code="PC_AGENT_AGENT_MISMATCH",
                detail={
                    "requested_agent_id": agent_id,
                    "selected_agent_id": selected_agent_id,
                    "work_key": normalized_work_key,
                },
            )
        command_result = routed.get("result") or {}
        data = command_result.get("result") if isinstance(command_result, dict) else None
        if not isinstance(data, dict):
            raise BrowserBridgeError("PC Agent browser_launch returned no data")
        port = int(data.get("port") or preferred_port or 9222)
        extai_tab: dict[str, Any] = {}
        if shared_agent_key:
            reported_profile = str(data.get("user_data_dir") or "")
            if "isolated-" in reported_profile:
                raise BrowserBridgeError(
                    "extai lane got an isolated profile from PC Agent",
                    error_code="EXTAI_FIXED_PROFILE_UNVERIFIED",
                    detail={"work_key": normalized_work_key, "profile_dir": reported_profile},
                )
            extai_tab = await self._extai_attach_tab(
                work_key=normalized_work_key,
                url=str(url or ""),
                agent_id=selected_agent_id,
                port=port,
                agent_work_key=shared_agent_key,
                queue_wait_timeout_seconds=queue_wait_timeout_seconds,
                command_timeout_seconds=command_timeout_seconds,
            )
        existing = None if force_recreate else self.sessions.find_by_metadata(
            agent_id=selected_agent_id,
            port=str(port),
            endpoint_kind=BrowserEndpointKind.LOCAL_AGENT.value,
        )
        existing_is_protected = bool(
            existing and (existing.protected or existing.work_key in PROTECTED_WORK_KEYS or looks_like_protected_label(existing.label))
        )
        if existing and existing_is_protected and existing.work_key != normalized_work_key:
            existing = None
        if existing and normalized_work_key and existing.work_key and existing.work_key != normalized_work_key:
            existing = None
        metadata = {
            "agent_id": selected_agent_id,
            "port": str(port),
            "profile_dir": str(data.get("user_data_dir") or ""),
            "websocket_debugger_url": str(data.get("websocket_debugger_url") or ""),
            "endpoint_kind": BrowserEndpointKind.LOCAL_AGENT.value,
            "cdp_url": f"pc-agent://{selected_agent_id}/cdp/{port}",
            "last_url": url or "about:blank",
            "stale": False,
        }
        for layout_key in ("window_position", "window_size", "window_layout_policy"):
            value = data.get(layout_key) or launch_params.get(layout_key)
            if value:
                metadata[layout_key] = value
        if normalized_work_key:
            metadata["work_key"] = normalized_work_key
            metadata["protected"] = is_protected
        if profile_lane:
            metadata["profile_lane"] = profile_lane
        if extai_tab.get("target_id"):
            metadata["extai_target_id"] = extai_tab["target_id"]
        if existing:
            if (existing.endpoint.metadata or {}).get("aads_input_owner"):
                metadata["aads_input_owner"] = existing.endpoint.metadata["aads_input_owner"]
            existing.endpoint.metadata = metadata
            existing.label = label or existing.label
            if normalized_work_key:
                existing.work_key = normalized_work_key
                existing.protected = is_protected
                existing = self.sessions.bind_work_key(
                    existing,
                    work_key=normalized_work_key,
                    protected=is_protected,
                )
            else:
                self.sessions.touch(existing)
            if activate and not normalized_work_key:
                return self.select_session(existing.session_id)
            return existing
        return self.register_trusted_session(
            label=label,
            endpoint_kind=BrowserEndpointKind.LOCAL_AGENT.value,
            metadata=metadata,
            activate=activate and not normalized_work_key,
            created_by="pc_agent",
            work_key=normalized_work_key,
            protected=is_protected,
        )

    async def ensure_work_session(
        self,
        *,
        work_key: str,
        label: str = "",
        agent_id: str = "",
        url: str = "about:blank",
        preferred_port: int | None = None,
        force_recreate: bool = False,
        queue_wait_timeout_seconds: float | None = None,
        command_timeout_seconds: float | None = None,
    ) -> BrowserBridgeSession:
        """Return the dedicated Browser Bridge session for a business workflow.

        The active Browser Bridge session is intentionally left unchanged.
        Work sessions use isolated PC Agent Chrome profiles so login storage does
        not bleed into another workflow. The extai-* lane is the exception: it
        uses the fixed PC Agent profile so subscription logins persist.
        """
        normalized_work_key = normalize_work_key(work_key)
        is_protected = normalized_work_key in PROTECTED_WORK_KEYS or looks_like_protected_label(label)
        requested_agent_id = str(agent_id or "").strip()
        extai_lane = is_extai_work_key(normalized_work_key)
        existing = None if force_recreate else self.sessions.find_by_work_key(normalized_work_key)
        existing_agent_matches = self._work_session_agent_matches(existing, requested_agent_id) if existing else True
        lane_migration = bool(existing and extai_lane and not self._session_on_extai_fixed_lane(existing))
        if (
            existing
            and not lane_migration
            and existing_agent_matches
            and await asyncio.to_thread(self._session_reusable, existing)
            and self._work_session_url_usable(existing, url)
        ):
            existing.mark_used()
            if is_protected and not existing.protected:
                existing.protected = True
            self.sessions.touch(existing)
            logger.info(
                "browser_bridge_work_session_reused work_key=%s session_id=%s active_unchanged=true",
                normalized_work_key,
                existing.session_id,
            )
            return existing

        pc_agent_budget.ensure_open("browser_launch")
        stale_existing = self.sessions.find_by_work_key(normalized_work_key) if force_recreate else existing
        if stale_existing:
            stale_reason = (
                "agent_mismatch"
                if not existing_agent_matches
                else "force_recreate"
                if force_recreate
                else "profile_lane_migration"
                if lane_migration
                else "stale_or_expired"
            )
            logger.warning(
                "browser_bridge_work_session_recreate work_key=%s old_session_id=%s reason=%s",
                normalized_work_key,
                stale_existing.session_id,
                stale_reason,
            )
            self.sessions.retire_session(
                stale_existing.session_id,
                stale_reason=stale_reason,
                clear_work_key=True,
                clear_lease=True,
            )

        session = await self.ensure_pc_agent_cdp_session(
            agent_id=agent_id,
            label=label or default_work_session_label(normalized_work_key),
            url=url or "about:blank",
            preferred_port=preferred_port,
            isolated_profile=not extai_lane,
            isolation_id="" if extai_lane else normalized_work_key,
            activate=False,
            work_key=normalized_work_key,
            protected=is_protected,
            force_recreate=force_recreate,
            queue_wait_timeout_seconds=queue_wait_timeout_seconds,
            command_timeout_seconds=command_timeout_seconds,
            profile_lane=EXTAI_PROFILE_LANE if extai_lane else ISOLATED_PROFILE_LANE,
            agent_work_key=EXTAI_AGENT_WORK_KEY if extai_lane else "",
        )
        session.mark_used()
        self.sessions.touch(session)
        logger.info(
            "browser_bridge_work_session_ready work_key=%s session_id=%s active_unchanged=true protected=%s profile_lane=%s",
            normalized_work_key,
            session.session_id,
            is_protected,
            EXTAI_PROFILE_LANE if extai_lane else ISOLATED_PROFILE_LANE,
        )
        return session

    async def _run_extai_pc_command(
        self,
        command_type: str,
        params: dict[str, Any],
        *,
        agent_id: str,
        queue_wait_timeout_seconds: float | None = None,
        command_timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Run one PC Agent command for the extai lane and return its data dict (raises on failure)."""
        from app.services.pc_agent_manager import pc_agent_manager

        timeout = max(10.0, min(60.0, float(command_timeout_seconds or 30.0)))
        queue_wait = max(5.0, min(30.0, float(queue_wait_timeout_seconds or 10.0)))
        job_type = f"browser_bridge_extai_{command_type}"
        routed: dict[str, Any] | None = None
        if self._route_pc_agent_via_active_api_first():
            routed = await self._execute_pc_agent_route_via_active_api(
                command_type=command_type,
                params=params,
                agent_id=agent_id,
                job_type=job_type,
                required_capabilities=["interactive_browser"],
                queue_wait_timeout_seconds=queue_wait,
                lease_ttl_seconds=int(timeout + LOCAL_AGENT_LEASE_BUFFER_SECONDS),
                command_timeout_seconds=timeout,
            )
        if routed is None:
            routed = await pc_agent_manager.execute_routed_command(
                command_type=command_type,
                params=params,
                agent_id=agent_id,
                job_type=job_type,
                required_capabilities=["interactive_browser"],
                queue_if_busy=True,
                wait_for_turn=True,
                queue_wait_timeout_seconds=queue_wait,
                lease_ttl_seconds=int(timeout + LOCAL_AGENT_LEASE_BUFFER_SECONDS),
                command_timeout_seconds=timeout,
            )
        routed = self._coerce_pc_agent_embedded_success(routed)
        if routed.get("status") != "success":
            code, message, detail = self._extract_pc_agent_route_error(routed)
            raise BrowserBridgeError(message, error_code=code, detail=detail)
        result = routed.get("result")
        data = result.get("result") if isinstance(result, dict) else None
        return data if isinstance(data, dict) else {}

    def _extai_sibling_sessions(self, work_key: str, agent_id: str, port: int) -> dict[str, list[BrowserBridgeSession]]:
        """Live extai sessions of other providers sharing this PC's fixed-profile Chrome, keyed by tab host."""
        siblings: dict[str, list[BrowserBridgeSession]] = {}
        for other in self.sessions.list_sessions():
            metadata = dict(other.endpoint.metadata or {})
            other_key = str(other.work_key or "")
            if (
                other_key == work_key
                or not is_extai_work_key(other_key)
                or metadata.get("stale")
                or str(metadata.get("agent_id") or "") != agent_id
                or str(metadata.get("port") or "") != str(port)
            ):
                continue
            host = extai_url_host(str(metadata.get("last_url") or ""))
            if host:
                siblings.setdefault(host, []).append(other)
        return siblings

    async def _extai_attach_tab(
        self,
        *,
        work_key: str,
        url: str,
        agent_id: str,
        port: int,
        agent_work_key: str,
        queue_wait_timeout_seconds: float | None,
        command_timeout_seconds: float | None,
    ) -> dict[str, Any]:
        """Point one provider at its own tab of the shared Chrome, never at another live provider's tab."""
        requested = str(url or "").strip()
        if not requested or requested.lower() == "about:blank":
            return {}
        common = {"work_key": agent_work_key, "port": port}
        tabs_data = await self._run_extai_pc_command(
            "browser_tabs",
            dict(common),
            agent_id=agent_id,
            queue_wait_timeout_seconds=queue_wait_timeout_seconds,
            command_timeout_seconds=command_timeout_seconds,
        )
        tabs = tabs_data.get("tabs")
        siblings = self._extai_sibling_sessions(work_key, agent_id, port)
        tab, mode = pick_extai_tab(tabs if isinstance(tabs, list) else [], requested, set(siblings))
        if tab is None:
            raise BrowserBridgeError(
                "no free tab for this extai provider in the shared fixed-profile Chrome; open a new tab and retry",
                error_code="EXTAI_TAB_UNAVAILABLE",
                detail={"work_key": work_key, "url": requested, "tab_count": len(tabs or [])},
            )
        target_id = str(tab.get("id") or "")
        if mode != "reuse":
            await self._run_extai_pc_command(
                "browser_navigate",
                {**common, "url": requested, "target_id": target_id, "reuse_tab": False},
                agent_id=agent_id,
                queue_wait_timeout_seconds=queue_wait_timeout_seconds,
                command_timeout_seconds=command_timeout_seconds,
            )
        taken_over: list[str] = []
        if mode == "takeover":
            for victim in siblings.get(extai_url_host(str(tab.get("url") or "")), []):
                self.sessions.retire_session(
                    victim.session_id,
                    stale_reason=f"extai_tab_taken_over_by:{work_key}",
                    clear_work_key=True,
                    clear_active=False,
                    clear_lease=True,
                )
                self._session_contexts.pop(victim.session_id, None)
                self._session_browsers.pop(victim.session_id, None)
                taken_over.append(str(victim.session_id))
        logger.info(
            "browser_bridge_extai_tab work_key=%s mode=%s target_id=%s taken_over=%s",
            work_key,
            mode,
            target_id,
            ",".join(taken_over),
        )
        return {"target_id": target_id, "tab_mode": mode}

    async def _close_extai_work_session(
        self,
        session: BrowserBridgeSession,
        work_key: str,
        metadata: dict[str, Any],
        *,
        reason: str,
        close_browser: bool,
        close_tabs: bool,
        command_timeout_seconds: float,
    ) -> dict[str, Any]:
        """Retire an extai session without touching the Chrome shared by every provider and its login."""
        target_id = str(metadata.get("extai_target_id") or "")
        shared_tab = any(
            other.session_id != session.session_id
            and str((other.endpoint.metadata or {}).get("extai_target_id") or "") == target_id
            and str((other.endpoint.metadata or {}).get("agent_id") or "") == str(metadata.get("agent_id") or "")
            and not (other.endpoint.metadata or {}).get("stale")
            for other in self.sessions.list_sessions()
        )
        closed_tab = False
        tab_close_error = ""
        if close_tabs and target_id and metadata.get("port") and not shared_tab:
            try:
                data = await self._run_extai_pc_command(
                    "browser_close_tab",
                    {
                        "work_key": EXTAI_AGENT_WORK_KEY,
                        "port": int(metadata.get("port") or 0),
                        "target_id": target_id,
                        "keep_last": True,
                    },
                    agent_id=str(metadata.get("agent_id") or ""),
                    command_timeout_seconds=command_timeout_seconds,
                )
                closed_tab = bool(data.get("closed"))
            except Exception as exc:
                tab_close_error = str(exc)[:200]
                logger.warning("browser_bridge_extai_close_tab_failed work_key=%s err=%s", work_key, exc)
        self.sessions.retire_session(
            session.session_id,
            stale_reason=reason,
            clear_work_key=True,
            clear_active=False,
            clear_lease=True,
        )
        self._session_contexts.pop(session.session_id, None)
        self._session_browsers.pop(session.session_id, None)
        return {
            "status": "retired",
            "reason": "extai_shared_fixed_profile",
            "session_id": session.session_id,
            "work_key": work_key,
            "close_browser": False,
            "close_browser_skipped": bool(close_browser),
            "close_tabs": bool(close_tabs),
            "closed_tab": closed_tab,
            "tab_close_error": tab_close_error,
        }

    @staticmethod
    def _session_on_extai_fixed_lane(session: BrowserBridgeSession) -> bool:
        metadata = dict(session.endpoint.metadata or {})
        if metadata.get("profile_lane") != EXTAI_PROFILE_LANE:
            return False
        return "isolated-" not in str(metadata.get("profile_dir") or "")

    @staticmethod
    def _work_session_agent_matches(session: BrowserBridgeSession, requested_agent_id: str) -> bool:
        requested = str(requested_agent_id or "").strip()
        if not requested:
            return True
        metadata = dict(session.endpoint.metadata or {})
        existing = str(metadata.get("agent_id") or "").strip()
        return bool(existing and existing == requested)

    @staticmethod
    def _work_session_url_usable(session: BrowserBridgeSession, requested_url: str) -> bool:
        requested = str(requested_url or "").strip()
        if not requested or requested == "about:blank":
            return True
        metadata = dict(session.endpoint.metadata or {})
        last_url = str(metadata.get("last_url") or "").strip()
        if not last_url or last_url == "about:blank":
            return False
        requested_parts = urllib.parse.urlparse(requested)
        last_parts = urllib.parse.urlparse(last_url)
        if requested_parts.scheme in {"http", "https"} and requested_parts.netloc:
            if last_parts.scheme not in {"http", "https"} or not last_parts.netloc:
                return False
            return requested_parts.netloc.lower() == last_parts.netloc.lower()
        return True

    def _session_reusable(self, session: BrowserBridgeSession) -> bool:
        if session.is_expired:
            return False
        if session.endpoint.kind == BrowserEndpointKind.LOCAL_AGENT:
            metadata = dict(session.endpoint.metadata or {})
            if metadata.get("stale"):
                return False
            if not (metadata.get("agent_id") and metadata.get("port")):
                return False
            return self._local_agent_online(session)
        browser = self._session_browsers.get(session.session_id)
        if browser is not None and hasattr(browser, "is_connected"):
            try:
                return bool(browser.is_connected())
            except Exception:
                return False
        return True

    @staticmethod
    def _local_agent_online(session: BrowserBridgeSession) -> bool:
        """Do not reuse a historical CDP record after its PC Agent disconnects."""
        try:
            from app.services.pc_agent_manager import pc_agent_manager

            metadata = dict(session.endpoint.metadata or {})
            agent_id = str(metadata.get("agent_id") or "").strip()
            if not agent_id:
                return False
            if pc_agent_manager.get_agent(agent_id) is not None:
                return True
        except Exception:
            logger.warning("browser_bridge_local_agent_lookup_failed", exc_info=True)
            return False
        cls = BrowserBridgeService
        for port in cls._active_api_ports():
            for url in cls._active_api_route_urls(port):
                if cls._active_api_online_agent_id_for_route_url(
                    url, [], 2.0, expected_agent_id=agent_id,
                ):
                    return True
        return False

    def _extract_pc_agent_route_error(self, result: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
        detail = dict(result or {})
        command_result = detail.get("result") if isinstance(detail, dict) else None
        nested = command_result.get("result") if isinstance(command_result, dict) else None
        if nested is None and isinstance(detail.get("data"), dict):
            nested = detail.get("data")
        nested_detail = dict(nested or {}) if isinstance(nested, dict) else {}
        error_code = str(
            detail.get("error_code")
            or nested_detail.get("error_code")
            or ""
        ).strip()
        message = str(
            detail.get("message")
            or nested_detail.get("error")
            or nested_detail.get("message")
            or error_code
            or detail
        )
        combined_detail = dict(detail)
        if nested_detail:
            combined_detail.setdefault("command_result", nested_detail)
        return error_code, message, combined_detail

    @staticmethod
    def _coerce_pc_agent_embedded_success(result: dict[str, Any] | None) -> dict[str, Any]:
        """Accept late PC Agent successes wrapped by a route timeout response.

        route-execute can hit its HTTP/lease timeout just before the PC Agent
        posts the command result. In that case the wrapper status is error, but
        the embedded command result is already a valid success payload.
        """
        detail = dict(result or {})
        if str(detail.get("status") or "").lower() == "success":
            return detail
        command_result = detail.get("result") if isinstance(detail, dict) else None
        if not isinstance(command_result, dict):
            return detail
        if str(command_result.get("status") or "").lower() != "success":
            return detail
        coerced = dict(detail)
        coerced["status"] = "success"
        coerced["error_code"] = ""
        coerced["message"] = ""
        coerced["late_success_from_error_code"] = str(detail.get("error_code") or "")
        coerced["result"] = command_result
        return coerced

    def _mark_local_agent_session_healthy(
        self,
        session: BrowserBridgeSession,
        *,
        agent_id: str,
        port: int,
        last_url: str,
    ) -> None:
        metadata = dict(session.endpoint.metadata or {})
        metadata["agent_id"] = agent_id
        metadata["port"] = str(port)
        metadata["last_url"] = last_url or metadata.get("last_url") or "about:blank"
        metadata["stale"] = False
        metadata.pop("stale_reason", None)
        metadata["last_ok_at"] = utcnow().isoformat()
        session.endpoint.metadata = metadata
        session.mark_used()
        self.sessions.touch(session)

    @staticmethod
    def _pc_agent_offline_error_allows_online_retry(detail: dict[str, Any]) -> bool:
        """Allow active-peer retry only for generic offline routing failures.

        A configured default browser PC is a safety boundary. If the active API
        reports that the default browser PC is offline, retrying another online
        agent would open CEO/browser workflows on the wrong desktop.
        """
        message = str(detail.get("message") or "").strip().lower()
        if "default browser pc agent" in message:
            return False
        if detail.get("default_agent_id") or detail.get("default_hostname"):
            return False
        return True

    async def _recover_local_agent_session(
        self,
        session: BrowserBridgeSession,
        *,
        reason: str,
        agent_id: str,
        preferred_port: int,
        requested_url: str,
    ) -> BrowserBridgeSession | None:
        work_key = str(session.work_key or "").strip()
        if not work_key:
            return None
        self.sessions.retire_session(
            session.session_id,
            stale_reason=reason,
            clear_work_key=True,
            clear_lease=True,
        )
        self._session_contexts.pop(session.session_id, None)
        self._session_browsers.pop(session.session_id, None)
        logger.warning(
            "browser_bridge_local_agent_recover work_key=%s session_id=%s reason=%s",
            work_key,
            session.session_id,
            reason,
        )
        return await self.ensure_work_session(
            work_key=work_key,
            label=session.label,
            agent_id=agent_id,
            url=requested_url or str((session.endpoint.metadata or {}).get("last_url") or "about:blank"),
            preferred_port=preferred_port or None,
            force_recreate=True,
        )

    def work_session_status(self) -> dict[str, Any]:
        self.sessions.prune_stale_sessions()
        active = self.active_session()
        return {
            "active_session": active.session_id if active else None,
            "work_sessions": self.sessions.public_work_sessions(),
            "sessions": list(self.sessions.public_sessions()),
        }

    async def close_work_session(
        self,
        work_key: str,
        *,
        reason: str = "browser_work_session_complete",
        close_browser: bool = False,
        close_tabs: bool = True,
        command_timeout_seconds: float = 10.0,
    ) -> dict[str, Any]:
        """Release a non-protected PC Agent work session without touching active sessions."""
        normalized_work_key = normalize_work_key(work_key)
        session = self.sessions.find_by_work_key(normalized_work_key)
        if not session:
            return {"status": "skipped", "reason": "work_session_not_found", "work_key": normalized_work_key}
        if session.protected or session.work_key in PROTECTED_WORK_KEYS or looks_like_protected_label(session.label):
            return {
                "status": "skipped",
                "reason": "protected_work_session",
                "session_id": session.session_id,
                "work_key": normalized_work_key,
            }

        metadata = dict(session.endpoint.metadata or {})
        if session.endpoint.kind != BrowserEndpointKind.LOCAL_AGENT:
            self.sessions.retire_session(
                session.session_id,
                stale_reason=reason,
                clear_work_key=True,
                clear_active=False,
                clear_lease=True,
            )
            self._session_contexts.pop(session.session_id, None)
            self._session_browsers.pop(session.session_id, None)
            return {
                "status": "retired",
                "reason": "non_local_agent_session",
                "session_id": session.session_id,
                "work_key": normalized_work_key,
            }

        if is_extai_work_key(normalized_work_key) or metadata.get("profile_lane") == EXTAI_PROFILE_LANE:
            return await self._close_extai_work_session(
                session,
                normalized_work_key,
                metadata,
                reason=reason,
                close_browser=close_browser,
                close_tabs=close_tabs,
                command_timeout_seconds=command_timeout_seconds,
            )

        close_params: dict[str, Any] = {
            "work_key": normalized_work_key,
            "close_browser": bool(close_browser),
            "close_tabs": bool(close_tabs),
            "reason": reason,
            "command_timeout_seconds": max(1.0, min(10.0, float(command_timeout_seconds))),
        }
        if metadata.get("port"):
            close_params["port"] = int(metadata.get("port") or 0)
        agent_id = str(metadata.get("agent_id") or "")
        result: dict[str, Any] | None = None
        try:
            if self._route_pc_agent_via_active_api_first():
                result = await self._execute_pc_agent_route_via_active_api(
                    command_type="browser_close_session",
                    params=close_params,
                    agent_id=agent_id,
                    job_type=f"browser_bridge_close_{session.session_id}",
                    required_capabilities=["interactive_browser"],
                    queue_wait_timeout_seconds=10,
                    lease_ttl_seconds=30,
                    command_timeout_seconds=command_timeout_seconds,
                )
            if result is None:
                from app.services.pc_agent_manager import pc_agent_manager

                result = await pc_agent_manager.execute_routed_command(
                    command_type="browser_close_session",
                    params=close_params,
                    agent_id=agent_id,
                    job_type=f"browser_bridge_close_{session.session_id}",
                    required_capabilities=["interactive_browser"],
                    queue_if_busy=True,
                    wait_for_turn=True,
                    queue_wait_timeout_seconds=10,
                    lease_ttl_seconds=30,
                    command_timeout_seconds=command_timeout_seconds,
                )
        finally:
            self.sessions.retire_session(
                session.session_id,
                stale_reason=reason,
                clear_work_key=True,
                clear_active=False,
                clear_lease=True,
            )
            self._session_contexts.pop(session.session_id, None)
            self._session_browsers.pop(session.session_id, None)

        result = self._coerce_pc_agent_embedded_success(result or {})
        return {
            "status": str(result.get("status") or "unknown"),
            "result": result,
            "session_id": session.session_id,
            "work_key": normalized_work_key,
            "close_browser": bool(close_browser),
            "close_tabs": bool(close_tabs),
        }

    async def _execute_pc_agent_route_via_active_api(
        self,
        *,
        command_type: str,
        params: dict[str, Any],
        agent_id: str,
        job_type: str,
        required_capabilities: list[str],
        queue_wait_timeout_seconds: float = 60,
        lease_ttl_seconds: int = 120,
        command_timeout_seconds: float = 90,
    ) -> dict[str, Any] | None:
        """Fallback for tool processes that do not own the PC Agent websocket."""
        if str(command_type or "").startswith("browser_"):
            pc_agent_budget.ensure_open(command_type)
        active_ports = self._active_api_ports()
        if not active_ports:
            return None

        payload = {
            "command_type": command_type,
            "params": params,
            "agent_id": agent_id,
            "job_type": job_type,
            "required_capabilities": required_capabilities,
            "queue_if_busy": True,
            "wait_for_turn": True,
            "queue_wait_timeout_seconds": queue_wait_timeout_seconds,
            "lease_ttl_seconds": lease_ttl_seconds,
            "command_timeout_seconds": command_timeout_seconds,
        }
        urls: list[str] = []
        for active_port in active_ports:
            urls.extend(self._active_api_route_urls(active_port))

        deduped_urls: list[str] = []
        for url in urls:
            if url not in deduped_urls:
                deduped_urls.append(url)
        cached_url = str(getattr(self, "_active_api_route_url_cache", "") or "")
        if cached_url in deduped_urls:
            deduped_urls = [cached_url, *[url for url in deduped_urls if url != cached_url]]

        def _post() -> dict[str, Any] | None:
            request_timeout_seconds = max(
                10.0,
                min(300.0, float(queue_wait_timeout_seconds) + float(command_timeout_seconds) + 5.0),
            )
            for url in deduped_urls:
                if command_type == "browser_launch":
                    pc_agent_budget.ensure_open(command_type)
                body = json.dumps(payload).encode("utf-8")
                req = urllib.request.Request(
                    url,
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=request_timeout_seconds) as resp:
                        raw = resp.read().decode("utf-8")
                except urllib.error.HTTPError as exc:
                    try:
                        raw_error = exc.read().decode("utf-8", errors="ignore")
                        parsed_error = json.loads(raw_error)
                    except Exception:
                        logger.warning("browser_bridge_active_pc_agent_fallback_http_failed url=%s err=%s", url, exc)
                        continue
                    detail = parsed_error.get("detail") if isinstance(parsed_error, dict) else None
                    if isinstance(detail, dict):
                        error_code = str(detail.get("error_code") or "")
                        if error_code in {"PC_AGENT_OFFLINE", "NO_CAPABLE_AGENT", "AGENT_BUSY", "LEASE_EXPIRED"}:
                            fallback_agent_id = ""
                            if (
                                not agent_id
                                and error_code == "PC_AGENT_OFFLINE"
                                and self._pc_agent_offline_error_allows_online_retry(detail)
                            ):
                                fallback_agent_id = self._active_api_online_agent_id_for_route_url(
                                    url,
                                    required_capabilities,
                                    request_timeout_seconds,
                                )
                            if fallback_agent_id:
                                if command_type == "browser_launch":
                                    pc_agent_budget.ensure_open(command_type)
                                retry_payload = dict(payload)
                                retry_payload["agent_id"] = fallback_agent_id
                                retry_req = urllib.request.Request(
                                    url,
                                    data=json.dumps(retry_payload).encode("utf-8"),
                                    headers={"Content-Type": "application/json"},
                                    method="POST",
                                )
                                try:
                                    with urllib.request.urlopen(retry_req, timeout=request_timeout_seconds) as resp:
                                        retry_raw = resp.read().decode("utf-8")
                                    self._active_api_route_url_cache = url
                                    return json.loads(retry_raw)
                                except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as retry_exc:
                                    if command_type == "browser_launch" and (
                                        isinstance(retry_exc, TimeoutError)
                                        or isinstance(getattr(retry_exc, "reason", None), TimeoutError)
                                    ):
                                        return {"status": "error", "error_code": "COMMAND_TIMEOUT", "message": str(retry_exc)}
                                    logger.warning(
                                        "browser_bridge_active_pc_agent_fallback_online_agent_retry_failed "
                                        "url=%s agent_id=%s err=%s",
                                        url,
                                        fallback_agent_id,
                                        retry_exc,
                                    )
                            logger.warning(
                                "browser_bridge_active_pc_agent_fallback_route_unavailable url=%s error_code=%s",
                                url,
                                error_code,
                            )
                            continue
                        return self._coerce_pc_agent_embedded_success(detail)
                    logger.warning("browser_bridge_active_pc_agent_fallback_http_bad_detail url=%s err=%s", url, exc)
                    continue
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    if command_type == "browser_launch" and (
                        isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
                    ):
                        return {"status": "error", "error_code": "COMMAND_TIMEOUT", "message": str(exc)}
                    logger.warning("browser_bridge_active_pc_agent_fallback_failed url=%s err=%s", url, exc)
                    continue
                try:
                    parsed = self._coerce_pc_agent_embedded_success(json.loads(raw))
                    self._active_api_route_url_cache = url
                    return parsed
                except json.JSONDecodeError as exc:
                    logger.warning("browser_bridge_active_pc_agent_fallback_bad_json url=%s err=%s", url, exc)
                    continue
            return None

        return await asyncio.to_thread(_post)

    @staticmethod
    def _route_pc_agent_via_active_api_first() -> bool:
        flag = str(os.getenv("AADS_PC_AGENT_ROUTE_ACTIVE_API_FIRST") or "").strip().lower()
        if flag in {"1", "true", "yes", "on"}:
            return True
        if flag in {"0", "false", "no", "off"}:
            return False
        service_role = str(os.getenv("AADS_SERVICE_ROLE") or "").strip().lower()
        return service_role in SIDECAR_SERVICE_ROLES

    @staticmethod
    def _sidecar_queue_wait_timeout_seconds() -> float:
        try:
            return max(1.0, float(os.getenv("AADS_PC_AGENT_SIDECAR_QUEUE_WAIT_SECONDS", SIDECAR_QUEUE_WAIT_SECONDS)))
        except ValueError:
            return float(SIDECAR_QUEUE_WAIT_SECONDS)

    @staticmethod
    def _sidecar_command_timeout_seconds(command_type: str) -> float:
        env_map = {
            "browser_launch": ("AADS_PC_AGENT_SIDECAR_LAUNCH_TIMEOUT_SECONDS", SIDECAR_LAUNCH_TIMEOUT_SECONDS),
            "browser_navigate": ("AADS_PC_AGENT_SIDECAR_NAVIGATION_TIMEOUT_SECONDS", SIDECAR_NAVIGATION_TIMEOUT_SECONDS),
            "browser_download": ("AADS_PC_AGENT_SIDECAR_NAVIGATION_TIMEOUT_SECONDS", SIDECAR_NAVIGATION_TIMEOUT_SECONDS),
        }
        if command_type in LOCAL_AGENT_JS_COMMANDS or command_type in {"browser_screenshot", "browser_tabs"}:
            env_name, default = "AADS_PC_AGENT_SIDECAR_SNAPSHOT_TIMEOUT_SECONDS", SIDECAR_SNAPSHOT_TIMEOUT_SECONDS
        else:
            env_name, default = env_map.get(
                command_type,
                ("AADS_PC_AGENT_SIDECAR_COMMAND_TIMEOUT_SECONDS", SIDECAR_COMMAND_TIMEOUT_SECONDS),
            )
        try:
            return max(1.0, float(os.getenv(env_name, default)))
        except ValueError:
            return float(default)

    @classmethod
    def _active_api_online_agent_id_for_route_url(
        cls,
        route_url: str,
        required_capabilities: list[str],
        timeout_seconds: float,
        *,
        expected_agent_id: str = "",
    ) -> str:
        """Find an online browser-capable PC Agent from the active API status endpoint.

        Sidecar services do not own the websocket registry. If the active AADS API
        has an offline pinned default browser agent, route-execute can reject an
        otherwise valid browser request. In that case, retry against an explicitly
        online interactive browser agent exposed by the same API instance.
        """
        status_url = str(route_url).replace("/route-execute", "/status")
        required = {str(cap or "").strip().lower() for cap in required_capabilities if str(cap or "").strip()}
        try:
            with urllib.request.urlopen(status_url, timeout=max(0.1, min(15.0, timeout_seconds))) as resp:
                raw = resp.read().decode("utf-8")
            data = json.loads(raw)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            logger.warning("browser_bridge_active_pc_agent_status_failed url=%s err=%s", status_url, exc)
            return ""

        agents = data.get("agents") if isinstance(data, dict) else []
        if not isinstance(agents, list):
            return ""
        candidates: list[dict[str, Any]] = []
        for item in agents:
            if not isinstance(item, dict) or str(item.get("status") or "").lower() != "online":
                continue
            capabilities = {str(cap or "").strip().lower() for cap in (item.get("capabilities") or [])}
            if required and not required.issubset(capabilities):
                continue
            agent_id = str(item.get("agent_id") or "").strip()
            if expected_agent_id:
                if agent_id == expected_agent_id:
                    return agent_id
                continue
            if agent_id:
                candidates.append(item)
        candidates.sort(key=lambda item: float(item.get("heartbeat_age_seconds") or 999999))
        return str(candidates[0].get("agent_id") or "").strip() if candidates else ""

    @classmethod
    def _active_api_ports(cls) -> list[str]:
        ports: list[str] = []
        active_port = cls._active_api_port()
        for candidate in (active_port, "8100", "8102"):
            if candidate and candidate.isdigit() and candidate not in ports:
                ports.append(candidate)
        return ports

    @classmethod
    def _active_api_route_urls(cls, active_port: str) -> list[str]:
        urls: list[str] = []
        if not cls._running_in_docker():
            urls.append(f"http://127.0.0.1:{active_port}/api/v1/pc-agent/route-execute")
            urls.append("http://127.0.0.1:8080/api/v1/pc-agent/route-execute")
            return cls._dedupe_urls(urls)

        active_container = cls._active_container_name()
        if active_container:
            urls.append(f"http://{active_container}:8080/api/v1/pc-agent/route-execute")
        # In sidecar containers such as yeoljeong-finance-worker, loopback points
        # back to the sidecar itself. Try Docker service DNS before loopback.
        if active_port == "8100":
            urls.append("http://aads-server:8080/api/v1/pc-agent/route-execute")
        elif active_port == "8102":
            urls.append("http://aads-server-green:8080/api/v1/pc-agent/route-execute")
        urls.append("http://aads-server:8080/api/v1/pc-agent/route-execute")
        urls.append("http://aads-server-green:8080/api/v1/pc-agent/route-execute")
        urls.append("http://127.0.0.1:8080/api/v1/pc-agent/route-execute")
        urls.append(f"http://127.0.0.1:{active_port}/api/v1/pc-agent/route-execute")
        docker_hosts = ["host.docker.internal", *cls._docker_default_gateway_hosts(), "172.17.0.1"]
        urls.extend(f"http://{host}:{active_port}/api/v1/pc-agent/route-execute" for host in docker_hosts)
        return cls._dedupe_urls(urls)

    @staticmethod
    def _dedupe_urls(urls: list[str]) -> list[str]:
        deduped: list[str] = []
        for url in urls:
            if url not in deduped:
                deduped.append(url)
        return deduped

    @staticmethod
    def _route_result_matches_requested_host(result: dict[str, Any] | None, requested_url: str) -> bool:
        requested_host = urllib.parse.urlparse(str(requested_url or "")).netloc.lower()
        if not requested_host:
            return True
        payload = result if isinstance(result, dict) else {}
        command_result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
        data = command_result.get("result") if isinstance(command_result.get("result"), dict) else {}
        urls: list[str] = []
        page = data.get("page") if isinstance(data.get("page"), dict) else {}
        for key in ("href", "url", "last_url"):
            value = str(page.get(key) or data.get(key) or "").strip()
            if value:
                urls.append(value)
        tabs = data.get("tabs") if isinstance(data.get("tabs"), list) else []
        for tab in tabs:
            if isinstance(tab, dict) and str(tab.get("url") or "").strip():
                urls.append(str(tab.get("url") or "").strip())
        for candidate in urls:
            candidate_host = urllib.parse.urlparse(candidate).netloc.lower()
            if candidate_host == requested_host or candidate_host.endswith(f".{requested_host}"):
                return True
        return False

    @staticmethod
    def _running_in_docker() -> bool:
        if os.path.exists("/.dockerenv"):
            return True
        cgroup_paths = ("/proc/1/cgroup", "/proc/self/cgroup")
        for path in cgroup_paths:
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    content = handle.read()
            except OSError:
                continue
            if any(marker in content for marker in ("docker", "kubepods", "containerd")):
                return True
        return False

    @staticmethod
    def _docker_default_gateway_hosts() -> list[str]:
        hosts: list[str] = []
        env_host = os.getenv("AADS_DOCKER_HOST_GATEWAY", "").strip()
        if env_host:
            hosts.append(env_host)
        try:
            with open("/proc/net/route", "r", encoding="utf-8") as handle:
                for line in handle.readlines()[1:]:
                    fields = line.split()
                    if len(fields) < 3 or fields[1] != "00000000":
                        continue
                    gateway_hex = fields[2]
                    gateway = ".".join(str(byte) for byte in bytes.fromhex(gateway_hex)[::-1])
                    if gateway and gateway != "0.0.0.0":
                        hosts.append(gateway)
                    break
        except (OSError, ValueError):
            pass
        deduped: list[str] = []
        for host in hosts:
            if host not in deduped:
                deduped.append(host)
        return deduped

    @staticmethod
    def _active_api_port() -> str:
        for candidate in (
            os.getenv("AADS_ACTIVE_PORT", ""),
            "/root/aads/aads-server/.active_port",
            ".active_port",
        ):
            value = candidate.strip()
            if not value:
                continue
            if value.isdigit():
                return value
            try:
                with open(value, "r", encoding="utf-8") as fh:
                    port = fh.read().strip()
            except OSError:
                continue
            if port.isdigit():
                return port
        return ""

    @staticmethod
    def _active_container_name() -> str:
        for candidate in (
            os.getenv("AADS_ACTIVE_CONTAINER", ""),
            "/root/aads/aads-server/.active_container",
            "/app/.active_container",
            ".active_container",
        ):
            value = candidate.strip()
            if not value:
                continue
            if "/" not in value and "." not in value:
                return value
            try:
                with open(value, "r", encoding="utf-8") as fh:
                    name = fh.read().strip()
            except OSError:
                continue
            if name:
                return name
        return ""


    def select_session(self, session_id: str) -> BrowserBridgeSession:
        return self.sessions.select(session_id)

    def active_session(self) -> BrowserBridgeSession | None:
        return self.sessions.get_active()

    async def acquire_playwright_context(
        self,
        session_id: str | None = None,
    ) -> tuple[Any, Optional[str]]:
        """Return a bridge Playwright context or a headless fallback context.

        When session_id is provided, that exact Browser Bridge session is used
        and the global active session is not changed. This lets concurrent
        jobs pin themselves to different local browser sessions.
        """
        if self._context_lock is None:
            self._context_lock = asyncio.Lock()
        async with self._context_lock:
            try:
                session = self.sessions.get(session_id) if session_id else self.sessions.get_active()
                if session_id and not session:
                    raise BrowserBridgeError(f"browser bridge session not found: {session_id}")
                if session:
                    context = await self._context_for_session(session)
                    session.mark_used()
                    self.sessions.touch(session)
                    return context, None
                context = await self._headless_fallback_context()
                return context, None
            except Exception as exc:
                return None, f"[브라우저 도구 사용 불가] {exc}"

    @staticmethod
    def _resolve_playwright_browsers_path() -> str | None:
        """설치된 Playwright 브라우저 번들 경로를 탐색해 환경변수로 고정한다.

        Playwright는 업그레이드마다 chromium 빌드번호가 바뀌므로 디렉터리명을
        하드코딩하면 안 된다(과거 chromium-1208 하드코딩 → 1234 설치 시 미탐지).
        또한 HOME이 /root가 아닌 워커(예: 채팅 세션 서브프로세스)에서는 기본
        탐색 경로($HOME/.cache/ms-playwright)가 비어 있어 실행 파일을 못 찾는다.
        """
        existing = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
        if existing and os.path.isdir(existing):
            return existing

        candidates = [
            "/root/.cache/ms-playwright",
            os.path.join(os.path.expanduser("~"), ".cache", "ms-playwright"),
            "/ms-playwright",
            "/root/.cache",
        ]
        seen: set[str] = set()
        for candidate in candidates:
            if candidate in seen:
                continue
            seen.add(candidate)
            if not os.path.isdir(candidate):
                continue
            try:
                entries = os.listdir(candidate)
            except OSError:
                continue
            for entry in entries:
                if not entry.startswith(("chromium-", "chromium_headless_shell-")):
                    continue
                if os.path.isdir(os.path.join(candidate, entry)):
                    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = candidate
                    logger.info(
                        "playwright_browsers_path_resolved path=%s bundle=%s",
                        candidate,
                        entry,
                    )
                    return candidate
        logger.warning(
            "playwright_browsers_path_not_found candidates=%s", candidates
        )
        return None

    async def _ensure_playwright(self) -> Any:
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise BrowserBridgeError("playwright 패키지가 설치되지 않았습니다") from exc

        if self._pw_handle is None:
            # 반드시 드라이버 기동 전에 설정해야 한다. Node 드라이버 프로세스가
            # spawn 시점에 PLAYWRIGHT_BROWSERS_PATH를 상속받기 때문이다.
            self._resolve_playwright_browsers_path()
            self._pw_handle = await async_playwright().start()
        return self._pw_handle

    async def _headless_fallback_context(self) -> Any:
        pw = await self._ensure_playwright()

        need_init = (
            self._headless_context is None
            or self._headless_browser is None
            or not self._headless_browser.is_connected()
        )
        if need_init:
            self._headless_browser = await pw.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--memory-pressure-off",
                ],
            )
            self._headless_context = await self._headless_browser.new_context(
                viewport={"width": 1280, "height": 720},
                java_script_enabled=True,
            )
        return self._headless_context

    async def _headless_work_context(self, work_key: str) -> Any:
        """work_key 단위로 분리된 서버 Playwright 컨텍스트(재사용).

        같은 work_key 로 연속 호출하면 같은 컨텍스트(=같은 페이지)를 돌려줘서
        navigate→snapshot→click 흐름이 이어진다. PC Agent 를 거치지 않는다.
        """
        key = normalize_work_key(work_key)
        await self._headless_fallback_context()
        browser = self._headless_browser
        cached = self._headless_work_contexts.get(key)
        if cached is not None and cached[0] is browser:
            self._headless_work_contexts[key] = self._headless_work_contexts.pop(key)
            return cached[1]
        context = await browser.new_context(
            viewport={"width": 1280, "height": 720},
            java_script_enabled=True,
        )
        self._headless_work_contexts.pop(key, None)
        self._headless_work_contexts[key] = (browser, context)
        while len(self._headless_work_contexts) > HEADLESS_WORK_CONTEXT_MAX:
            _old_key, (old_browser, old_context) = next(iter(self._headless_work_contexts.items()))
            del self._headless_work_contexts[_old_key]
            if old_browser is browser:
                try:
                    await old_context.close()
                except Exception:
                    pass
        return context

    def _mark_headless_work_context_used(self, work_key: str) -> None:
        self._headless_work_last_used[normalize_work_key(work_key)] = time.monotonic()

    async def _evict_idle_headless_work_contexts(self, ttl: float | None = None) -> int:
        """ttl 초 넘게 쓰지 않은 work 컨텍스트를 닫고 캐시에서 뺀다. 닫은 개수를 반환.

        last_used 가 기록되지 않은 항목은 지금 시각으로 기록만 하고 남겨둔다
        (이 함수 도입 이전에 만들어졌거나 다른 경로로 만든 컨텍스트).
        """
        if ttl is None:
            ttl = headless_work_context_ttl_seconds()
        if ttl <= 0:
            return 0
        now = time.monotonic()
        last_used = self._headless_work_last_used
        for stale in [k for k in last_used if k not in self._headless_work_contexts]:
            del last_used[stale]
        evicted = 0
        for key in list(self._headless_work_contexts):
            seen = last_used.setdefault(key, now)
            if now - seen <= ttl:
                continue
            entry = self._headless_work_contexts.pop(key, None)
            last_used.pop(key, None)
            if entry is None:
                continue
            evicted += 1
            try:
                await entry[1].close()
            except Exception:
                pass
        if evicted:
            logger.info("headless_work_contexts_evicted count=%d ttl=%.0fs", evicted, ttl)
        return evicted

    async def clear_headless_work_site_session(self, work_key: str, origin: str) -> dict[str, Any]:
        """서버 레인 work_key 컨텍스트에서 origin 사이트의 쿠키·localStorage·sessionStorage 만 지운다.

        다른 도메인 쿠키·다른 work_key 컨텍스트는 건드리지 않고, 컨텍스트가 없으면 만들지도 않는다.
        결과에는 쿠키 값을 담지 않는다(개수·도메인 이름만).
        """
        key = normalize_work_key(work_key)
        site_origin, _host, domains = parse_site_session_origin(origin)
        result: dict[str, Any] = {
            "work_key": key,
            "origin": site_origin,
            "context_present": False,
            "cleared_cookie_count": 0,
            "cookie_domains": [],
            "storage_cleared": False,
        }
        entry = self._headless_work_contexts.get(key)
        if entry is None or not entry[0].is_connected():
            return result
        context = entry[1]
        result["context_present"] = True

        targets = []
        for cookie in await context.cookies():
            if str(cookie.get("domain") or "").lstrip(".").lower() in domains:
                targets.append(cookie)
        cleared_domains: set[str] = set()
        for cookie in targets:
            await context.clear_cookies(
                name=cookie["name"], domain=cookie["domain"], path=cookie.get("path") or "/"
            )
            cleared_domains.add(cookie["domain"])
        result["cleared_cookie_count"] = len(targets)
        result["cookie_domains"] = sorted(cleared_domains)
        result["storage_cleared"] = await self._clear_origin_web_storage(context, site_origin)
        return result

    async def _clear_origin_web_storage(self, context: Any, site_origin: str) -> bool:
        script = (
            "() => { try { localStorage.clear(); } catch (e) {} "
            "try { sessionStorage.clear(); } catch (e) {} }"
        )
        try:
            open_pages = [
                p for p in context.pages
                if not p.is_closed() and str(p.url or "").startswith(site_origin + "/")
            ]
            for page in open_pages:
                await page.evaluate(script)
            if open_pages:
                return True
            # 열린 페이지가 없으면 사이트 네트워크 요청 없이 빈 응답으로 origin 컨텍스트만 만든다.
            page = await context.new_page()
            try:
                async def _blank(route: Any) -> None:
                    if route.request.url.startswith(site_origin + "/"):
                        await route.fulfill(status=200, content_type="text/html", body="<html></html>")
                    else:
                        await route.abort()

                await page.route("**/*", _blank)
                await page.goto(site_origin + "/", wait_until="domcontentloaded", timeout=10_000)
                await page.evaluate(script)
                return True
            finally:
                await page.close()
        except Exception as exc:
            logger.warning("clear_site_storage_failed origin=%s error=%s", site_origin, type(exc).__name__)
            return False

    async def _context_for_session(self, session: BrowserBridgeSession) -> Any:
        cached = self._session_contexts.get(session.session_id)
        browser = self._session_browsers.get(session.session_id)
        if cached is not None and (browser is None or browser.is_connected()):
            return cached

        endpoint = session.endpoint
        if endpoint.kind == BrowserEndpointKind.LOCAL_AGENT:
            context = _LocalAgentContext(session, self)
            self._session_contexts[session.session_id] = context
            return context

        pw = await self._ensure_playwright()
        if endpoint.kind == BrowserEndpointKind.CDP:
            browser = await pw.chromium.connect_over_cdp(endpoint.url)
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
        elif endpoint.kind == BrowserEndpointKind.WEBSOCKET:
            browser = await pw.chromium.connect(endpoint.url)
            context = await browser.new_context()
        elif endpoint.kind == BrowserEndpointKind.STORAGE_STATE:
            storage_state = None
            if session.storage_state_ref:
                storage_state = self.storage_states.path_for_playwright(session.storage_state_ref)
            browser = await pw.chromium.launch(headless=True)
            context_kwargs = {
                "viewport": {"width": 1280, "height": 720},
                "java_script_enabled": True,
            }
            if storage_state:
                context_kwargs["storage_state"] = storage_state
            context = await browser.new_context(**context_kwargs)
        else:
            return await self._headless_fallback_context()

        self._session_browsers[session.session_id] = browser
        self._session_contexts[session.session_id] = context
        return context

    def e2e_config(self, session_id: str | None = None) -> dict[str, Any]:
        session = self.sessions.get(session_id) if session_id else self.sessions.get_active()
        if session_id and not session:
            return {
                "mode": "unavailable",
                "session_id": session_id,
                "headless_fallback": False,
                "error": f"browser bridge session not found: {session_id}",
            }
        if not session:
            return {"mode": "headless", "session_id": None, "headless_fallback": True}

        config: dict[str, Any] = {
            "mode": session.endpoint.kind.value,
            "session_id": session.session_id,
            "headless_fallback": True,
        }
        if session.endpoint.kind == BrowserEndpointKind.CDP:
            config["endpoint_url"] = session.endpoint.url
            config["cdp_url"] = session.endpoint.url
        elif session.endpoint.kind == BrowserEndpointKind.WEBSOCKET:
            config["endpoint_url"] = session.endpoint.url
            config["ws_url"] = session.endpoint.url
        elif session.endpoint.kind == BrowserEndpointKind.LOCAL_AGENT:
            metadata = dict(session.endpoint.metadata or {})
            config["agent_id"] = metadata.get("agent_id")
            config["port"] = metadata.get("port")
            config["cdp_url"] = metadata.get("cdp_url")
            config["headless_fallback"] = False
        if session.storage_state_ref:
            config["storage_state_path"] = self.storage_states.path_for_playwright(
                session.storage_state_ref
            )
        return config


_service: BrowserBridgeService | None = None


def get_browser_bridge_service() -> BrowserBridgeService:
    global _service
    if _service is None:
        _service = BrowserBridgeService()
    return _service
