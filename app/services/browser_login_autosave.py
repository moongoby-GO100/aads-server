"""스마트브라우저 로그인 입력 → Agent Vault 저장 제안(승인 카드).

browser_fill 로 넣은 아이디·비밀번호를 서버 메모리 슬롯에만 잠시 들고 있다가,
제출 뒤 로그인 성공이 판정되면 "저장할까요?" 승인 카드를 올린다. CEO 가 승인하면
그때 슬롯의 비밀번호로 Vault 에 저장한다.

채운 값은 제출 전까지 프로세스 메모리 슬롯에만 있고, 승인 카드를 올리는 순간 같은
값이 browser_login_save_slots 행(credential_vault 로 암호화)으로 옮겨 적힌다. 승인·거절은
그 행을 DELETE ... RETURNING 으로 한 번만 꺼내 판정하므로, 카드가 떠 있는 동안 프로세스가
바뀌어도(blue/green 전환·재기동) 승인이 같은 값을 찾는다. 메모리 dict 는 제안 전 슬롯과
읽기 캐시일 뿐 판정 근거가 아니다.

비밀번호·아이디 원문은 DB·로그·카드 payload·tool 결과·예외 메시지 어디에도 없다.
카드에는 슬롯 참조 id 만 들어간다.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlparse, urlunparse

logger = logging.getLogger(__name__)

SLOT_TTL_SECONDS = 600
MAX_SLOTS = 200
MAX_VALUE_LEN = 2000
ACTION_TYPE = "save_browser_credential"
GATE_SOURCE = "browser_login_save"
VAULT_WORK_KEY = "aads-ceo-browser"

def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        return min(max(float(os.getenv(name, "") or default), lo), hi)
    except ValueError:
        return default


# 서버 Playwright 는 SPA 로그인 후 리다이렉트가 2초를 넘는 사이트가 있어 상한 시간까지 폴링한다.
_SETTLE_TIMEOUT_SECONDS = _env_float("AADS_VAULT_LOGIN_SETTLE_TIMEOUT_SECONDS", 9.0, 1.0, 30.0)
_SETTLE_DELAY_SECONDS = _env_float("AADS_VAULT_LOGIN_SETTLE_POLL_SECONDS", 0.4, 0.1, 2.0)
_PROBE_TIMEOUT_SECONDS = 2.0
# PC 클릭 안전 판독 전용 상한. 입력/자동저장 판독의 2초 계약은 유지한다.
_CLICK_PROBE_TIMEOUT_SECONDS = 15.0
_CLICK_PROBE_MAX_SECONDS = 8.0
_CLICK_DISPATCH_RESERVE_SECONDS = 8.0
_SUBMIT_KEYS = {"enter", "return"}

_PW_HINT = re.compile(
    r"passw|pwd|current-password|new-password|비밀번호|(?<![a-z])pw(?![a-z])", re.I,
)
_PW_CAMEL_HINT = re.compile(r"[a-z]Pw(?![a-z])")
_PW_SELECTOR_TYPE = re.compile(r"type\s*=\s*['\"]?password", re.I)
VAULT_REF_RE = re.compile(r"^\s*\{\{\s*vault\s*:\s*(password|username)\s*\}\}\s*$", re.I)
MASKED = "***MASKED***"
_SECRET_KEY_RE = re.compile(r"password|passwd|secret|(?<![a-z])token(?![a-z])", re.I)
_USER_HINT = re.compile(r"user|e-?mail|login|account|identifier|signin", re.I)

_clock = time.monotonic
_settle_clock = time.monotonic
_settle_sleep = asyncio.sleep


@dataclass
class _Slot:
    id: str
    tenant_id: str
    session_id: str
    origin: str
    login_url: str
    expires_at: float
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    request_id: str = ""
    persisted: bool = False


_slots: dict[tuple[str, str, str], _Slot] = {}


def _purge(now: Optional[float] = None) -> None:
    now = _clock() if now is None else now
    for key in [k for k, s in _slots.items() if s.expires_at <= now]:
        _slots.pop(key, None)


def _find_by_id(slot_id: str) -> Optional[_Slot]:
    _purge()
    for slot in _slots.values():
        if slot.id == slot_id:
            return slot
    return None


def origin_of(url: str) -> str:
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def host_of(origin: str) -> str:
    return urlparse(origin).netloc


def mask_username(username: str) -> str:
    text = (username or "").strip()
    if not text:
        return "***"
    local, sep, domain = text.partition("@")
    keep = 2 if len(local) > 3 else 1
    return f"{local[:keep]}***{sep}{domain}"


def parse_vault_ref(value: Any) -> str:
    """'{{vault:password}}' / '{{vault:username}}' 이면 'password' / 'username', 아니면 ''."""
    match = VAULT_REF_RE.match(value) if isinstance(value, str) else None
    return match.group(1).lower() if match else ""


def is_password_field(selector: str, attrs: Optional[dict[str, Any]] = None) -> bool:
    attrs = attrs or {}
    hay = " ".join(
        str(attrs.get(k) or "") for k in ("name", "id", "autocomplete", "placeholder")
    ) + " " + (selector or "")
    return bool(
        str(attrs.get("type") or "").lower() == "password"
        or _PW_HINT.search(hay)
        or _PW_CAMEL_HINT.search(hay)
        or _PW_SELECTOR_TYPE.search(selector or "")
    )


def classify_field(selector: str, attrs: Optional[dict[str, Any]] = None) -> str:
    """'password' | 'username' | '' — 입력한 필드가 무엇인지."""
    attrs = attrs or {}
    ftype = str(attrs.get("type") or "").lower()
    hay = " ".join(
        str(attrs.get(k) or "") for k in ("name", "id", "autocomplete", "placeholder")
    ) + " " + (selector or "")
    if is_password_field(selector, attrs):
        return "password"
    if ftype in ("hidden", "checkbox", "radio", "file", "number", "search"):
        return ""
    if ftype == "email" or _USER_HINT.search(hay):
        return "username"
    return ""


def _mask_step_values(steps: Any) -> Any:
    """login_steps 처럼 {selector, value} 를 담은 목록에서 비밀번호 칸 value 를 가린다."""
    if not isinstance(steps, list):
        return steps
    out = []
    for step in steps:
        if isinstance(step, dict) and "value" in step and not parse_vault_ref(step.get("value")):
            if is_password_field(str(step.get("selector") or "")):
                step = {**step, "value": MASKED}
        out.append(mask_secret_values(step))
    return out


def mask_secret_values(value: Any) -> Any:
    """password/passwd/secret/token 키의 값을 재귀적으로 가린다. Vault 참조 문자열은 유지."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if _SECRET_KEY_RE.search(str(key)) and item not in (None, "") and not parse_vault_ref(item):
                out[key] = MASKED
            else:
                out[key] = mask_secret_values(item)
        return out
    if isinstance(value, list):
        return [mask_secret_values(item) for item in value]
    return value


def mask_tool_input(tool_name: str, tool_input: Any) -> Any:
    """chat_messages.tools_called 에 저장하기 직전 tool_input 에서 비밀값을 가린다."""
    if not isinstance(tool_input, dict) or not tool_input:
        return tool_input
    name = str(tool_name or "")
    masked = mask_secret_values(tool_input)
    if name == "browser_fill":
        value = tool_input.get("value")
        if (
            isinstance(value, str) and value and not parse_vault_ref(value)
            and is_password_field(str(tool_input.get("selector") or ""))
        ):
            masked["value"] = MASKED
    if name.startswith("credential") or name.startswith("agent_vault"):
        extra = tool_input.get("extra_fields")
        if isinstance(extra, dict):
            masked["extra_fields"] = {k: (MASKED if v not in (None, "") else v) for k, v in extra.items()}
        elif extra:
            masked["extra_fields"] = MASKED
        if "login_steps" in tool_input:
            masked["login_steps"] = _mask_step_values(masked.get("login_steps"))
    return masked


def _slot_key(tenant_id: str, session_id: str, origin: str) -> tuple[str, str, str]:
    return (tenant_id, session_id, origin)


def record_fill(
    *,
    tenant_id: str,
    session_id: str,
    page_url: str,
    selector: str,
    value: str,
    attrs: Optional[dict[str, Any]] = None,
) -> str:
    """채운 값을 슬롯에 담는다. 담은 필드 종류('password'/'username')를 돌려준다."""
    origin = origin_of(page_url)
    if not tenant_id or not origin or not value or len(value) > MAX_VALUE_LEN:
        return ""
    kind = classify_field(selector, attrs)
    if not kind:
        return ""
    now = _clock()
    _purge(now)
    key = _slot_key(tenant_id, session_id, origin)
    slot = _slots.get(key)
    if kind == "username":
        if slot is None:
            if len(_slots) >= MAX_SLOTS:
                return ""
            slot = _Slot(
                id=secrets.token_urlsafe(12), tenant_id=tenant_id, session_id=session_id,
                origin=origin, login_url=page_url, expires_at=now + SLOT_TTL_SECONDS,
            )
            _slots[key] = slot
        slot.username = value
        return "username"
    if slot is None and len(_slots) >= MAX_SLOTS:
        return ""
    # 비밀번호가 바뀌면 새 슬롯 id 를 쓴다 — 이전 비밀번호로 올라간 카드가
    # 새 비밀번호를 저장하는 일이 없게 한다.
    _slots[key] = _Slot(
        id=secrets.token_urlsafe(12), tenant_id=tenant_id, session_id=session_id,
        origin=origin, login_url=page_url, expires_at=now + SLOT_TTL_SECONDS,
        username=slot.username if slot else "", password=value,
    )
    return "password"


def has_pending_slot(tenant_id: str, session_id: str, origin: str) -> bool:
    _purge()
    slot = _slots.get(_slot_key(tenant_id, session_id, origin))
    return bool(slot and slot.password and slot.username and not slot.request_id)


def discard(slot_id: str) -> bool:
    for key, slot in list(_slots.items()):
        if slot.id == slot_id:
            _slots.pop(key, None)
            return True
    return False


def discard_origin(tenant_id: str, session_id: str, origin: str) -> None:
    _slots.pop(_slot_key(tenant_id, session_id, origin), None)


_bg_tasks: set[asyncio.Task] = set()


async def _clear_slot_table() -> None:
    try:
        from app.core.db_pool import get_pool

        await get_pool().execute("DELETE FROM browser_login_save_slots")
    except Exception as exc:  # noqa: BLE001
        logger.debug("browser_autosave_clear_table_failed: %s", type(exc).__name__)


def clear_all() -> None:
    """테스트용. 메모리 캐시를 비우고, 테스트 환경이면 슬롯 테이블도 비운다(운영에서는 테이블을 건드리지 않는다)."""
    _slots.clear()
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return
    try:
        task = asyncio.get_running_loop().create_task(_clear_slot_table())
    except RuntimeError:
        return
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


# ── 브라우저 도구 연동 ───────────────────────────────────────────────

def _bound_context(tenant_id: str, fallback_session: str) -> tuple[str, str]:
    session_id = ""
    try:
        from app.services.tool_executor import (
            _resolve_bound_chat_session_id,
            current_tenant_id,
        )

        session_id = _resolve_bound_chat_session_id("")
        if not tenant_id:
            tenant_id = str(current_tenant_id.get("") or "")
    except Exception:  # noqa: BLE001
        pass
    return str(tenant_id or "").strip(), str(session_id or fallback_session or "").strip()


def page_origin(page: Any) -> str:
    return origin_of(str(getattr(page, "url", "") or ""))


async def _probe_attrs(page: Any, selector: str, *, nth: Optional[int] = None,
                       strict: bool = True, for_click: bool = False) -> dict[str, Any]:
    # Keep click-safety reads behind the existing probe seam so callers share one boundary.
    if for_click and callable(getattr(page, "_run_browser_command", None)):
        return await _probe_click_safety(page, selector, nth=nth, strict=strict)
    probe = getattr(page, "eval_on_selector", None)
    if not callable(probe) or callable(getattr(page, "_run_browser_command", None)):
        return {}
    try:
        result = await asyncio.wait_for(
            probe(
                selector,
                "el => ({type: el.type || '', name: el.name || '', id: el.id || '',"
                " autocomplete: el.autocomplete || '', placeholder: el.placeholder || ''})",
            ),
            timeout=_PROBE_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001
        return {}
    return result if isinstance(result, dict) else {}


_CLICK_SAFETY_PROBE_JS = r"""(function() {
  var spec = __SPEC__;
  function norm(s) { return String(s || '').replace(/\s+/g, ' ').trim(); }
  function visible(el) {
    var r = el.getBoundingClientRect(), cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none' && parseFloat(cs.opacity || '1') > 0;
  }
  function nameOf(el) {
    var t = (el.tagName || '').toLowerCase(), ty = (el.getAttribute('type') || '').toLowerCase();
    if (t === 'input' && (ty === 'button' || ty === 'submit' || ty === 'reset')) return norm(el.value);
    return norm(el.getAttribute('aria-label') || el.innerText || el.textContent || el.getAttribute('title'));
  }
  var ACT = 'a[href],button,input:not([type=hidden]),select,textarea,summary,label,[role=button],[role=link],[role=menuitem],[role=tab],[role=checkbox],[role=radio],[role=switch],[role=option],[onclick],[tabindex]:not([tabindex="-1"])';
  var matches = [];
  try {
    var tm = /^text\s*=\s*([\s\S]*)$/i.exec(spec.selector);
    if (tm) {
      var want = tm[1].trim(), exact = false, q = /^("|')([\s\S]*)\1$/.exec(want);
      if (q) { exact = true; want = q[2]; }
      want = norm(want);
      var hits = Array.prototype.slice.call(document.querySelectorAll(ACT)).filter(function(el) {
        var n = nameOf(el); return exact ? n === want : n.toLowerCase().indexOf(want.toLowerCase()) >= 0;
      });
      matches = hits.filter(function(c) { return !hits.some(function(o) { return o !== c && c.contains(o); }); });
    } else matches = Array.prototype.slice.call(document.querySelectorAll(spec.selector));
  } catch (_) { return {invalid: true}; }
  var visibleMatches = matches.filter(visible);
  if (spec.nth !== null) visibleMatches = spec.nth >= 0 && spec.nth < visibleMatches.length ? [visibleMatches[spec.nth]] : [];
  else if (spec.strict && visibleMatches.length > 1) return {count: visibleMatches.length, ambiguous: true};
  else if (visibleMatches.length > 1) visibleMatches = [visibleMatches[0]];
  if (visibleMatches.length !== 1) return {count: visibleMatches.length};
  var el = visibleMatches[0], target = el.closest && el.closest('button,input');
  // The bridge may click an inner node, but its event bubbles to the enclosing submit control.
  if (!target && (el.tagName || '').toLowerCase() === 'label' && el.control) target = el.control;
  target = target || el;
  var type = String(target.type || '').toLowerCase();
  function formHasSubmitControl(form) {
    var controls = form && form.elements ? Array.prototype.slice.call(form.elements) : [];
    return controls.some(function(control) {
      if (!visible(control)) return false;
      var tag = String(control.tagName || '').toLowerCase();
      var rawType = String(control.getAttribute('type') || '').toLowerCase();
      return (tag === 'button' && (!rawType || rawType === 'submit')) ||
        (tag === 'input' && (rawType === 'submit' || rawType === 'image'));
    });
  }
  var password = Array.prototype.slice.call(document.querySelectorAll('input[type="password"]')).some(function(p) {
    if (!visible(p)) return false;
    if (target.form) return p.form === target.form;
    if (!p.form) return true;
    return !formHasSubmitControl(p.form);
  });
  return {count: 1, selected_id: String(el.id || '').slice(0, 40),
    tag: String(target.tagName || '').toLowerCase(), type: type,
    form: !!target.form, password: password};
})()""";


async def _probe_click_safety(page: Any, selector: str, *, nth: Optional[int] = None,
                              strict: bool = True) -> dict[str, Any]:
    """PC 클릭 전용 읽기 판독. 판독 실패는 read_failed 로 알리고 복구 명령을 보내지 않는다."""
    if not callable(getattr(page, "evaluate", None)):
        return {"read_failed": True}
    try:
        from app.browser_bridge import pc_agent_budget

        remaining = pc_agent_budget.remaining_seconds()
        if remaining is not None and remaining < _CLICK_PROBE_MAX_SECONDS + _CLICK_DISPATCH_RESERVE_SECONDS:
            return {"read_failed": True}
        spec = {"selector": str(selector), "nth": nth, "strict": strict}
        expression = _CLICK_SAFETY_PROBE_JS.replace("__SPEC__", json.dumps(spec, ensure_ascii=False))
        timeout = max(_CLICK_PROBE_TIMEOUT_SECONDS, _CLICK_PROBE_MAX_SECONDS + 2.0)
        if remaining is not None:
            timeout = min(timeout, remaining - _CLICK_DISPATCH_RESERVE_SECONDS)
        command_timeout = min(_CLICK_PROBE_MAX_SECONDS, max(1.0, timeout - 1.0))
        result = await asyncio.wait_for(
            page.evaluate(expression, timeout=command_timeout * 1000, recover=False),
            timeout=timeout,
        )
    except Exception:  # noqa: BLE001
        return {"read_failed": True}
    return result if isinstance(result, dict) and result else {"read_failed": True}


async def on_fill(
    page: Any, selector: str, value: str, *, tenant_id: str = "", fallback_session: str = "",
    from_vault: bool = False, vault_credential_id: str = "", vault_field: str = "",
) -> None:
    """browser_fill 성공 직후 호출. 어떤 실패도 도구 결과에 영향을 주지 않는다.

    from_vault=True 는 "vault 자동입력" — 이미 Vault 에 있는 계정이므로 슬롯을 만들지
    않고, 이 origin 에 남은 슬롯이 있으면 버려 저장 제안 카드가 생기지 않게 한다.
    """
    try:
        tenant_id, session_id = _bound_context(tenant_id, fallback_session)
        if not tenant_id or not value:
            return
        if from_vault:
            discard_origin(tenant_id, session_id, page_origin(page))
            await _delete_origin_rows(tenant_id, session_id, page_origin(page))
            if vault_credential_id:
                from app.services import vault_secure_input

                vault_secure_input.note_vault_fill(
                    tenant_id=tenant_id, session_id=session_id, origin=page_origin(page),
                    credential_id=vault_credential_id, field=vault_field,
                    login_url=str(getattr(page, "url", "") or ""),
                )
            return
        attrs = await _probe_attrs(page, selector)
        record_fill(
            tenant_id=tenant_id, session_id=session_id,
            page_url=str(getattr(page, "url", "") or ""),
            selector=selector, value=value, attrs=attrs,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("browser_autosave_fill_failed: %s", type(exc).__name__)


def is_submit_key(key: str) -> bool:
    return (key or "").strip().lower() in _SUBMIT_KEYS


async def _wait_login_completed(page: Any, login_url: str) -> bool:
    from app.core.credential_vault import login_session_completed

    if callable(getattr(page, "_run_browser_command", None)):
        return bool(await login_session_completed(page, login_url))
    deadline = _settle_clock() + _SETTLE_TIMEOUT_SECONDS
    while True:
        if await login_session_completed(page, login_url):
            return True
        remaining = deadline - _settle_clock()
        if remaining <= 0:
            return False
        await _settle_sleep(min(_SETTLE_DELAY_SECONDS, remaining))


async def on_submit(
    page: Any, origin_before: str, *, tenant_id: str = "", fallback_session: str = "",
) -> str:
    """클릭/Enter 직후 호출. 제안 카드를 올렸으면 도구 결과에 붙일 안내 문구를 돌려준다."""
    try:
        tenant_id, session_id = _bound_context(tenant_id, fallback_session)
        if not tenant_id or not origin_before:
            return ""
        verify_note = await _verify_vault_login(page, origin_before, tenant_id, session_id)
        if not has_pending_slot(tenant_id, session_id, origin_before):
            return verify_note
        slot = _slots[_slot_key(tenant_id, session_id, origin_before)]
        if not await _wait_login_completed(page, slot.login_url):
            return verify_note
        result = await propose_save(tenant_id, session_id, origin_before)
        if result.get("status") == "proposed":
            return verify_note + " (로그인 계정을 Agent Vault 에 저장할지 승인 카드를 올렸습니다)"
        return verify_note
    except Exception as exc:  # noqa: BLE001
        logger.warning("browser_autosave_submit_failed: %s", type(exc).__name__)
    return ""


async def _verify_vault_login(page: Any, origin: str, tenant_id: str, session_id: str) -> str:
    """보안 입력으로 저장된 계정으로 로그인했다면 성공·실패를 credential 상태에 반영한다."""
    try:
        from app.services import vault_secure_input

        if not vault_secure_input.has_awaiting(tenant_id, session_id, origin):
            return ""
        return await vault_secure_input.on_submit_verify(
            page=page, origin=origin, tenant_id=tenant_id, session_id=session_id,
            wait_login_completed=_wait_login_completed,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("browser_vault_verify_failed: %s", type(exc).__name__)
        return ""


# ── 슬롯 DB 영속화 ───────────────────────────────────────────────────

def _strip_url(url: str) -> str:
    """DB 에는 query·fragment 를 뺀 URL 만 둔다 — 토큰이 섞여 있을 수 있다."""
    parsed = urlparse((url or "").strip())
    return urlunparse(parsed._replace(params="", query="", fragment=""))


async def _persist_slot(conn: Any, slot: _Slot, remaining: float) -> None:
    from app.core.credential_vault import encrypt_value

    await conn.execute(
        """
        INSERT INTO browser_login_save_slots
            (id, tenant_id, session_id, origin, login_url, username_enc, password_enc,
             request_id, expires_at)
        VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, NULL, now() + make_interval(secs => $8))
        ON CONFLICT (tenant_id, session_id, origin) DO UPDATE
           SET id = EXCLUDED.id, login_url = EXCLUDED.login_url,
               username_enc = EXCLUDED.username_enc, password_enc = EXCLUDED.password_enc,
               request_id = NULL, expires_at = EXCLUDED.expires_at, created_at = now()
        """,
        slot.id, slot.tenant_id, slot.session_id, slot.origin, _strip_url(slot.login_url),
        encrypt_value(slot.username), encrypt_value(slot.password), remaining,
    )


async def _bind_slot_to_card(conn: Any, slot_id: str, request_id: str) -> None:
    """슬롯 만료를 카드 만료와 같게 맞추고 카드 id 를 적는다."""
    await conn.execute(
        "UPDATE browser_login_save_slots s "
        "   SET expires_at = a.expires_at, request_id = a.id::text "
        "  FROM agent_permission_requests a "
        " WHERE a.id = $1::uuid AND s.id = $2",
        request_id, slot_id,
    )


async def _delete_origin_rows(tenant_id: str, session_id: str, origin: str) -> None:
    try:
        from app.core.db_pool import get_pool

        await get_pool().execute(
            "DELETE FROM browser_login_save_slots "
            " WHERE tenant_id::text = $1 AND session_id = $2 AND origin = $3",
            tenant_id, session_id, origin,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("browser_autosave_delete_rows_failed: %s", type(exc).__name__)


async def _take_slot(slot_id: str, tenant_id: str) -> tuple[str, Optional[_Slot]]:
    """슬롯을 한 번만 꺼낸다. ('ok', 슬롯) | ('gone', None) | ('expired', None) | ('mismatch', None).

    판정 근거는 DB 행이다. 아직 카드가 없어 DB 에 쓰인 적 없는 슬롯(persisted=False)만
    메모리에서 직접 꺼낸다 — 카드가 가리키는 슬롯은 항상 행이 있다.
    """
    cached = next((s for s in _slots.values() if s.id == slot_id), None)
    if cached is not None and not cached.persisted:
        if cached.tenant_id != tenant_id:
            return "mismatch", None
        discard(slot_id)
        return ("expired", None) if cached.expires_at <= _clock() else ("ok", cached)

    from app.core.credential_vault import decrypt_value
    from app.core.db_pool import get_pool

    pool = get_pool()
    row = await pool.fetchrow(
        "DELETE FROM browser_login_save_slots "
        " WHERE id = $1 AND tenant_id::text = $2 "
        "RETURNING origin, session_id, login_url, username_enc, password_enc, "
        "          (expires_at > now()) AS live",
        slot_id, tenant_id,
    )
    if row is None:
        owner = await pool.fetchval(
            "SELECT tenant_id::text FROM browser_login_save_slots WHERE id = $1", slot_id,
        )
        if owner:
            return "mismatch", None
        discard(slot_id)
        return "gone", None
    discard(slot_id)
    if not row["live"]:
        return "expired", None
    slot = _Slot(
        id=slot_id, tenant_id=tenant_id, session_id=str(row["session_id"] or ""),
        origin=str(row["origin"]), login_url=str(row["login_url"] or ""), expires_at=0.0,
        username=decrypt_value(row["username_enc"]), password=decrypt_value(row["password_enc"]),
        persisted=True,
    )
    return "ok", slot


# ── 제안 카드 ────────────────────────────────────────────────────────

def _scope_key(origin: str, username: str) -> str:
    digest = hashlib.sha256(f"{origin}\0{username}".encode("utf-8")).hexdigest()[:16]
    return f"{GATE_SOURCE}:{digest}"


def _summary(mode: str, host: str, masked: str) -> str:
    verb = "업데이트" if mode == "update" else "저장"
    return f"브라우저 로그인 계정을 Agent Vault 에 {verb}할까요? · {host} · {masked}"


async def propose_save(tenant_id: str, session_id: str, origin: str) -> dict[str, Any]:
    """로그인 성공이 판정된 슬롯으로 승인 카드를 올린다. 비밀번호는 카드에 넣지 않는다."""
    _purge()
    key = _slot_key(tenant_id, session_id, origin)
    slot = _slots.get(key)
    if not slot or not slot.password or not slot.username or slot.request_id:
        return {"status": "no_slot"}

    from app.core.db_pool import get_pool
    from app.services.agent_vault_service import find_agent_credential_by_username

    existing = await find_agent_credential_by_username(
        tenant_id=tenant_id, origin=origin, username=slot.username,
    )
    mode = "new"
    if existing:
        if hmac.compare_digest(
            str(existing.get("password") or "").encode("utf-8"),
            slot.password.encode("utf-8"),
        ):
            discard(slot.id)
            return {"status": "already_saved"}
        mode = "update"

    host = host_of(origin)
    masked = mask_username(slot.username)
    summary = _summary(mode, host, masked)
    scope = {
        "scope": "single_call", "slot_id": slot.id, "origin": origin, "host": host,
        "username_masked": masked, "mode": mode,
    }
    work_key = _scope_key(origin, slot.username)
    remaining = max(1, int(slot.expires_at - _clock()))
    pool = get_pool()
    async with pool.acquire() as conn:
        # 카드보다 슬롯 행을 먼저 쓴다 — 카드가 보이면 그 슬롯 행은 이미 있다.
        # 슬롯 행 저장이 실패해도 카드는 만든다 — 승인은 메모리 슬롯(persisted=False)으로 처리된다.
        # conn.transaction() 은 트랜잭션 밖이면 자체 BEGIN, 안이면 SAVEPOINT 라 실패가 이후 쿼리를 막지 않는다.
        try:
            async with conn.transaction():
                await _persist_slot(conn, slot, float(remaining))
            slot.persisted = True
        except Exception as exc:  # noqa: BLE001
            slot.persisted = False
            logger.warning("browser_autosave_persist_failed: %s", type(exc).__name__)
        request_id = await conn.fetchval(
            "SELECT id::text FROM agent_permission_requests "
            " WHERE tenant_id = $1::uuid AND work_key = $2 AND decision = 'pending' "
            "   AND expires_at > now() ORDER BY created_at DESC LIMIT 1",
            tenant_id, work_key,
        )
        if request_id:
            await conn.execute(
                "UPDATE agent_permission_requests "
                "   SET approval_scope = $2::jsonb, action_summary = $3, "
                "       expires_at = now() + make_interval(secs => $4), updated_at = now() "
                " WHERE id = $1::uuid",
                request_id, json.dumps(scope, ensure_ascii=False), summary, float(remaining),
            )
        else:
            request_id = await conn.fetchval(
                """
                INSERT INTO agent_permission_requests
                    (tenant_id, work_key, origin, action_type, action_summary,
                     risk_level, decision, requested_by, approval_scope,
                     max_executions, expires_at, created_at, gate_source, tier)
                VALUES ($1::uuid, $2, $3, $4, $5, 'medium', 'pending', $6, $7::jsonb,
                        1, now() + make_interval(secs => $8), now(), $9, 'approve')
                RETURNING id::text
                """,
                tenant_id, work_key, origin, ACTION_TYPE, summary, session_id,
                json.dumps(scope, ensure_ascii=False), float(remaining), GATE_SOURCE,
            )
        try:
            await _bind_slot_to_card(conn, slot.id, str(request_id))
        except Exception as exc:  # noqa: BLE001
            logger.warning("browser_autosave_bind_failed: %s", type(exc).__name__)
    slot.request_id = str(request_id)
    logger.info(
        "browser_autosave_proposed request=%s host=%s mode=%s", str(request_id)[:8], host, mode,
    )
    return {"status": "proposed", "request_id": str(request_id), "mode": mode}


async def _consume_card(request_id: str) -> None:
    from app.core.db_pool import get_pool

    await get_pool().execute(
        "UPDATE agent_permission_requests "
        "   SET approval_scope = COALESCE(approval_scope, '{}'::jsonb) || '{\"used\": 1}'::jsonb, "
        "       expires_at = now(), updated_at = now() "
        " WHERE id = $1::uuid AND decision = 'approved'",
        request_id,
    )


async def apply_decision(
    *,
    slot_id: str,
    approved: bool,
    tenant_id: str,
    decided_by: str,
    request_id: str = "",
) -> dict[str, Any]:
    """CEO 결정을 슬롯에 적용한다. 어떤 경우에도 슬롯은 이 호출로 폐기된다."""
    if not slot_id:
        return {"status": "expired" if approved else "discarded"}
    try:
        state, slot = await _take_slot(slot_id, tenant_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("browser_autosave_take_failed: %s", type(exc).__name__)
        return {"status": "error", "error": type(exc).__name__}
    if state == "mismatch":
        return {"status": "error", "error": "tenant_mismatch"}
    if slot is None:
        return {"status": "expired" if approved else "discarded"}
    origin, username, password = slot.origin, slot.username, slot.password
    host, masked = host_of(origin), mask_username(username)
    base = {"origin": origin, "host": host, "username_masked": masked}
    if not approved:
        return {"status": "discarded", **base}
    try:
        from app.services.agent_vault_service import (
            find_agent_credential_by_username,
            update_agent_credential,
            upsert_agent_credential,
        )

        metadata = {
            "source": "browser_autosave", "policy": "ask", "verification_status": "verified",
        }
        existing = await find_agent_credential_by_username(
            tenant_id=tenant_id, origin=origin, username=username,
        )
        if existing and hmac.compare_digest(
            str(existing.get("password") or "").encode("utf-8"), password.encode("utf-8"),
        ):
            return {"status": "already_saved", **base}
        if existing:
            saved = await update_agent_credential(
                tenant_id=tenant_id, user_id=decided_by, credential_id=existing["id"],
                work_key=existing["work_key"], origin=origin, label=existing["label"],
                username=username, password=password,
                metadata={**(existing.get("metadata") or {}), **metadata},
            )
            status = "updated"
        else:
            saved = await upsert_agent_credential(
                tenant_id=tenant_id, user_id=decided_by, work_key=VAULT_WORK_KEY,
                origin=origin, label=f"{host} - {username}", username=username,
                password=password, metadata=metadata,
            )
            status = "saved"
        if request_id:
            try:
                await _consume_card(request_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("browser_autosave_consume_failed: %s", type(exc).__name__)
        return {"status": status, "credential_id": (saved or {}).get("id", ""), **base}
    except Exception as exc:  # noqa: BLE001
        logger.warning("browser_autosave_save_failed: %s", type(exc).__name__)
        return {"status": "error", "error": type(exc).__name__, **base}
