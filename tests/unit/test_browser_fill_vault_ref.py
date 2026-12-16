"""browser_fill Vault 참조 입력 + 비밀번호 평문 거부 + tools_called 저장 마스킹
(AADS-BROWSER-FILL-VAULT-REF-20261006-R2).

지키는 것.
  1. {{vault:password}} → 복호화 값으로 page.fill, 반환 문자열에 값 없음.
  2. Vault 항목이 없으면 vault_credential_not_found, fill 미호출.
  3. Vault 항목이 있는 origin 의 비밀번호 칸 평문은 거부, fill 미호출.
  4. Vault 항목이 없는 origin 의 비밀번호 칸 평문은 허용(첫 로그인), autosave.on_fill 호출.
  5. 아이디 칸 평문은 허용.
  6. credential_id 의 tenant 불일치는 거부.
  7. tools_called 저장 시 비밀번호 value·credential_register password 는 ***MASKED***.
"""
from __future__ import annotations

import json

import pytest

from app.core import credential_vault as cv
from app.services import agent_vault_service as svc
from app.services import browser_observation_safety as safety
from app.services import browser_login_autosave as als

TENANT = "0f9d4f2a-1111-4222-8333-444455556666"
OTHER_TENANT = "9a9a9a9a-1111-4222-8333-444455556666"
SESSION = "5090a247-47f7-4a05-9a1e-2f0b6c1d8e30"
ORIGIN = "https://shop.example.com"
CRED_ID = "11111111-2222-4333-8444-555555555555"
SECRET = "Zx9!hunter2-SECRET-pw"
USER = "moongo@example.com"


class _Page:
    def __init__(self, url=f"{ORIGIN}/login", attrs=None, fail_with=None):
        self.url = url
        self._attrs = attrs or {}
        self.fills: list[tuple[str, str]] = []
        self._fail_with = fail_with
        self.account_state = {"login": True, "mismatch": False, "account": True}

    async def eval_on_selector(self, selector, script):
        return self._attrs.get(selector, {})

    async def evaluate(self, script, expected=None):
        return self.account_state

    async def fill(self, selector, value, timeout=None):
        if self._fail_with:
            raise RuntimeError(self._fail_with.format(value=value))
        self.fills.append((selector, value))


@pytest.fixture
def env(monkeypatch):
    from app.api import ceo_chat_tools as tools

    als.clear_all()
    state = {
        "page": _Page(attrs={
            "#pw": {"type": "password", "name": "x"},
            "#id": {"type": "email", "name": "email"},
        }),
        "cred": None,
        "listed": [],
        "used": [],
        "on_fill": [],
        "by_id_calls": [],
        "for_url_calls": [],
        "e2e": None,
        "e2e_calls": [],
        "e2e_used": [],
        "real_on_fill": als.on_fill,
    }

    class _Ctx:
        pages = [state["page"]]

    async def acquire(*a, **kw):
        return _Ctx(), None

    async def for_url(**kw):
        state["for_url_calls"].append(kw)
        return state["cred"]

    async def by_id(*, tenant_id, credential_id):
        state["by_id_calls"].append((tenant_id, credential_id))
        cred = state["cred"]
        return cred if cred and cred["tenant_id"] == tenant_id and cred["id"] == credential_id else None

    async def list_active(**kw):
        return state["listed"]

    async def mark_used(**kw):
        state["used"].append(kw)
        return True

    async def on_fill(page, selector, value, **kw):
        state["on_fill"].append((selector, value, kw))

    async def e2e_get(credential_id, include_secrets=True, tenant_id=None, require_active=False):
        state["e2e_calls"].append({
            "credential_id": credential_id, "tenant_id": tenant_id,
            "require_active": require_active, "include_secrets": include_secrets,
        })
        row = state["e2e"]
        if not row or row["tenant_id"] != tenant_id or row["id"] != str(credential_id):
            return None
        if require_active and row.get("is_active") is False:
            return None
        return dict(row)

    async def e2e_used(**kw):
        state["e2e_used"].append(kw)
        return True

    monkeypatch.setattr(cv, "get_credential", e2e_get)
    monkeypatch.setattr(tools, "_mark_e2e_credential_used", e2e_used)
    monkeypatch.setattr(tools, "_acquire_pw_context", acquire)
    monkeypatch.setattr(svc, "get_agent_credential_for_url", for_url)
    monkeypatch.setattr(svc, "get_agent_credential_by_id", by_id)
    monkeypatch.setattr(svc, "list_agent_credentials", list_active)
    monkeypatch.setattr(svc, "mark_agent_credential_used", mark_used)
    monkeypatch.setattr(als, "on_fill", on_fill)
    state["tools"] = tools
    yield state
    als.clear_all()


def _cred(**over):
    base = {
        "id": CRED_ID, "tenant_id": TENANT, "origin": ORIGIN, "work_key": "wk",
        "username": USER, "password": SECRET,
    }
    base.update(over)
    return base


async def _fill(env, selector, value, **kw):
    return await env["tools"].tool_browser_fill(
        selector, value, tenant_id=kw.pop("tenant_id", TENANT),
        browser_work_key=SESSION, **kw,
    )


async def test_vault_password_ref_fills_decrypted_value_without_echo(env):
    env["cred"] = _cred()
    out = await _fill(env, "#pw", "{{vault:password}}")
    assert env["page"].fills == [("#pw", SECRET)]
    assert out == f"[입력 완료] selector=#pw source=vault credential_id={CRED_ID}"
    assert SECRET not in out
    assert env["for_url_calls"][0]["tenant_id"] == TENANT
    assert env["for_url_calls"][0]["url"] == ORIGIN
    assert env["for_url_calls"][0]["work_key"] == SESSION
    assert env["used"] and env["used"][0]["credential_id"] == CRED_ID
    assert SECRET not in json.dumps(env["used"], default=str)


async def test_vault_ref_marks_autosave_as_vault_fill(env):
    env["cred"] = _cred()
    await _fill(env, "#pw", "{{vault:password}}")
    assert len(env["on_fill"]) == 1
    _selector, value, kw = env["on_fill"][0]
    assert kw.get("from_vault") is True
    assert SECRET not in value


async def test_vault_username_ref_fills_username(env):
    env["cred"] = _cred()
    out = await _fill(env, "#id", "{{vault:username}}")
    assert env["page"].fills == [("#id", USER)]
    assert "source=vault" in out


async def test_vault_ref_without_entry_is_not_found_and_does_not_fill(env):
    env["cred"] = None
    out = await _fill(env, "#pw", "{{vault:password}}")
    assert out == f"[ERROR] vault_credential_not_found origin={ORIGIN}"
    assert env["page"].fills == []
    assert env["on_fill"] == []


async def test_vault_ref_does_not_fall_back_to_other_origin(env):
    env["page"].url = "https://other.example.org/login"
    env["cred"] = None
    out = await _fill(env, "#pw", "{{vault:password}}")
    assert "vault_credential_not_found origin=https://other.example.org" in out
    assert env["for_url_calls"][0]["url"] == "https://other.example.org"
    assert env["page"].fills == []


async def test_plaintext_password_blocked_when_vault_has_entry(env):
    env["listed"] = [{"id": CRED_ID}]
    out = await _fill(env, "#pw", SECRET)
    assert out.startswith("[ERROR] plaintext_password_blocked")
    assert '{{vault:password}}' in out
    assert SECRET not in out
    assert env["page"].fills == []
    assert env["on_fill"] == []


async def test_plaintext_password_blocked_by_selector_hint_for_pc_pages(env):
    env["listed"] = [{"id": CRED_ID}]
    for selector in ("input[type=password]", "input[name='current-password']", "#pw", "input#비밀번호"):
        env["page"]._attrs = {}
        out = await _fill(env, selector, SECRET)
        assert out.startswith("[ERROR] plaintext_password_blocked"), selector
    assert env["page"].fills == []


async def test_plaintext_password_allowed_without_vault_entry_and_autosave_called(env):
    env["listed"] = []
    out = await _fill(env, "#pw", SECRET)
    assert out == "[입력 완료] selector=#pw"
    assert env["page"].fills == [("#pw", SECRET)]
    assert len(env["on_fill"]) == 1
    selector, value, kw = env["on_fill"][0]
    assert (selector, value) == ("#pw", SECRET)
    assert not kw.get("from_vault")


async def test_plaintext_username_allowed_even_with_vault_entry(env):
    env["listed"] = [{"id": CRED_ID}]
    out = await _fill(env, "#id", USER)
    assert out == "[입력 완료] selector=#id"
    assert env["page"].fills == [("#id", USER)]


async def test_credential_id_of_other_tenant_is_rejected(env):
    env["cred"] = _cred(tenant_id=OTHER_TENANT)
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert out.startswith("[ERROR] vault_credential_not_found")
    assert env["by_id_calls"] == [(TENANT, CRED_ID)]
    assert env["for_url_calls"] == []
    assert env["page"].fills == []
    assert SECRET not in out


async def test_credential_id_scopes_to_that_entry(env):
    env["cred"] = _cred()
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert env["by_id_calls"] == [(TENANT, CRED_ID)]
    assert env["for_url_calls"] == []
    assert env["page"].fills == [("#pw", SECRET)]
    assert f"credential_id={CRED_ID}" in out


async def test_credential_id_of_other_origin_is_rejected(env):
    env["cred"] = _cred(origin="https://elsewhere.example.org")
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert out.startswith("[ERROR] vault_credential_origin_mismatch")
    assert env["page"].fills == []


async def test_invalid_credential_id_is_rejected(env):
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id="not-a-uuid")
    assert out == "[ERROR] vault_invalid_credential_id"
    assert env["page"].fills == []


async def test_missing_tenant_rejects_vault_ref(env):
    env["cred"] = _cred()
    out = await _fill(env, "#pw", "{{vault:password}}", tenant_id="")
    assert out == "[ERROR] vault_tenant_required"
    assert env["page"].fills == []


async def test_fill_exception_message_does_not_leak_secret(env):
    env["cred"] = _cred()
    env["page"]._fail_with = "boom while typing {value}"
    out = await _fill(env, "#pw", "{{vault:password}}")
    assert out.startswith("[ERROR] 입력 실패")
    assert SECRET not in out


# ── e2e_credentials 폴백 (credential_id 명시 시에만) ─────────────────

def _e2e(**over):
    base = {
        "id": CRED_ID, "tenant_id": TENANT, "login_url": f"{ORIGIN}/login", "is_active": True,
        "username": USER, "password": SECRET, "service": "shop", "vault_source": "e2e",
    }
    base.update(over)
    return base


async def test_e2e_explicit_id_fills_and_binds_work_key(env):
    env["e2e"] = _e2e()
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert env["page"].fills == [("#pw", SECRET)]
    assert out == f"[입력 완료] selector=#pw source=vault credential_id={CRED_ID}"
    assert SECRET not in out and USER not in out
    assert env["by_id_calls"] == [(TENANT, CRED_ID)]
    assert env["for_url_calls"] == []
    assert env["e2e_calls"] == [{
        "credential_id": CRED_ID, "tenant_id": TENANT, "require_active": True, "include_secrets": True,
    }]
    assert len(env["e2e_used"]) == 1
    used = env["e2e_used"][0]
    assert used["tenant_id"] == TENANT and used["credential_id"] == CRED_ID
    assert used["work_key"] == SESSION and used["field"] == "password"
    assert SECRET not in json.dumps(env["e2e_used"], default=str)
    assert env["used"] == []  # agent_vault 사용 기록은 건드리지 않는다


async def test_e2e_username_ref_fills_username(env):
    env["e2e"] = _e2e()
    out = await _fill(env, "#id", "{{vault:username}}", credential_id=CRED_ID)
    assert env["page"].fills == [("#id", USER)]
    assert USER not in out


async def test_e2e_other_tenant_is_rejected(env):
    env["e2e"] = _e2e(tenant_id=OTHER_TENANT)
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert out.startswith("[ERROR] vault_credential_not_found")
    assert env["e2e_calls"][0]["tenant_id"] == TENANT
    assert env["page"].fills == [] and env["e2e_used"] == []
    assert SECRET not in out


async def test_e2e_inactive_is_rejected(env):
    env["e2e"] = _e2e(is_active=False)
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert out.startswith("[ERROR] vault_credential_not_found")
    assert env["e2e_calls"][0]["require_active"] is True
    assert env["page"].fills == [] and env["e2e_used"] == []


async def test_e2e_origin_mismatch_is_rejected(env):
    env["e2e"] = _e2e(login_url="https://elsewhere.example.org/login")
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert out == f"[ERROR] vault_credential_origin_mismatch origin={ORIGIN}"
    assert env["page"].fills == [] and env["e2e_used"] == []
    assert SECRET not in out and USER not in out


@pytest.mark.parametrize("login_url", ["", None, "   ", "/login", "shop.example.com/login"])
async def test_e2e_empty_or_originless_login_url_is_rejected(env, login_url):
    env["e2e"] = _e2e(login_url=login_url)
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert out.startswith("[ERROR] vault_credential_origin_missing")
    assert env["page"].fills == [] and env["e2e_used"] == []


async def test_e2e_scheme_or_port_difference_is_mismatch(env):
    env["e2e"] = _e2e(login_url="http://shop.example.com/login")
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert out.startswith("[ERROR] vault_credential_origin_mismatch")
    env["e2e"] = _e2e(login_url="https://shop.example.com:8443/login")
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert out.startswith("[ERROR] vault_credential_origin_mismatch")
    assert env["page"].fills == []


async def test_e2e_requires_browser_work_key(env):
    env["e2e"] = _e2e()
    out = await env["tools"].tool_browser_fill(
        "#pw", "{{vault:password}}", tenant_id=TENANT, browser_work_key="", credential_id=CRED_ID,
    )
    assert out == "[ERROR] vault_credential_work_key_required"
    assert env["page"].fills == [] and env["e2e_used"] == []


async def test_e2e_decrypt_failure_marker_is_never_typed(env):
    env["e2e"] = _e2e(password="[복호화 실패]")
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert out == "[ERROR] vault_credential_decrypt_failed"
    assert env["page"].fills == []


async def test_e2e_agent_vault_row_returned_by_get_credential_is_not_used(env):
    env["e2e"] = _e2e(vault_source="agent_vault")
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert out.startswith("[ERROR] vault_credential_not_found")
    assert env["page"].fills == []


async def test_agent_vault_hit_does_not_consult_e2e(env):
    env["cred"] = _cred()
    env["e2e"] = _e2e()
    await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert env["e2e_calls"] == [] and env["e2e_used"] == []
    assert len(env["used"]) == 1


async def test_agent_vault_origin_mismatch_does_not_fall_back_to_e2e(env):
    env["cred"] = _cred(origin="https://elsewhere.example.org")
    env["e2e"] = _e2e()
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert out.startswith("[ERROR] vault_credential_origin_mismatch")
    assert env["e2e_calls"] == []


async def test_omitted_credential_id_never_reads_e2e(env):
    env["e2e"] = _e2e()
    env["cred"] = None
    out = await _fill(env, "#pw", "{{vault:password}}")
    assert out.startswith("[ERROR] vault_credential_not_found")
    assert env["e2e_calls"] == [] and env["e2e_used"] == []
    assert env["for_url_calls"] and env["page"].fills == []


async def test_e2e_fill_does_not_autosave_account_into_agent_vault(env, monkeypatch):
    env["e2e"] = _e2e()
    saved = []

    async def _boom(*a, **kw):
        saved.append((a, kw))
        raise AssertionError("e2e 계정이 agent_vault 로 저장됐다")

    for name in ("upsert_agent_credential", "update_agent_credential", "set_credential_verification"):
        monkeypatch.setattr(svc, name, _boom)
    monkeypatch.setattr(als, "on_fill", env["real_on_fill"])  # 실제 자동저장 경로
    monkeypatch.setattr(als, "record_fill", lambda **kw: saved.append(kw))
    monkeypatch.setattr(als, "discard_origin", lambda *a, **kw: None)

    async def _no_rows(*a, **kw):
        return None

    monkeypatch.setattr(als, "_delete_origin_rows", _no_rows)
    from app.services import vault_secure_input as vsi

    noted = []
    monkeypatch.setattr(vsi, "note_vault_fill", lambda **kw: noted.append(kw))
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert f"credential_id={CRED_ID}" in out
    assert saved == [] and noted == []


async def test_e2e_fill_marks_autosave_as_vault_fill_without_credential_id(env):
    env["e2e"] = _e2e()
    await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert len(env["on_fill"]) == 1
    _selector, _value, kw = env["on_fill"][0]
    assert kw.get("from_vault") is True
    assert "vault_credential_id" not in kw


async def test_e2e_fill_then_submission_guard_passes(env):
    env["e2e"] = _e2e()
    await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    page = env["page"]
    assert safety.has_credential_binding(page)
    err = await env["tools"]._submit_guard_error(page, "", SESSION, TENANT, "")
    assert err == ""


async def test_e2e_fill_then_account_mismatch_blocks_submission(env):
    env["e2e"] = _e2e()
    await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    page = env["page"]
    page.account_state = {"login": True, "mismatch": True, "account": False}
    err = await env["tools"]._submit_guard_error(page, "", SESSION, TENANT, "")
    assert err == "vault_account_mismatch"


async def test_e2e_fill_submission_guard_rejects_other_work_key_and_tenant(env):
    env["e2e"] = _e2e()
    await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    page = env["page"]
    # 다른 업무 키는 세션도 달라지므로 범위 불일치로 막힌다.
    err = await env["tools"]._submit_guard_error(page, "", "other-work-key", TENANT, "")
    assert err == "vault_credential_scope_mismatch"
    # 세션·tenant·lane 이 같아도 업무 키가 다르면 계정 확인 단계에서 막힌다.
    err = await safety.submission_guard(
        page, "other-work-key", tenant_id=TENANT, session_id=SESSION, lane="server",
    )
    assert err == "vault_credential_work_key_mismatch"
    err = await env["tools"]._submit_guard_error(page, "", SESSION, OTHER_TENANT, "")
    assert err == "vault_credential_scope_mismatch"


async def test_e2e_mark_used_failure_does_not_break_fill(env, monkeypatch):
    env["e2e"] = _e2e()

    async def _fail(**kw):
        raise RuntimeError(f"db down {SECRET} {USER}")

    monkeypatch.setattr(env["tools"], "_mark_e2e_credential_used", _fail)
    out = await _fill(env, "#pw", "{{vault:password}}", credential_id=CRED_ID)
    assert env["page"].fills == [("#pw", SECRET)]
    assert SECRET not in out and USER not in out


async def test_mark_e2e_credential_used_scopes_update_by_tenant_and_logs_without_secret(monkeypatch):
    from app.api import ceo_chat_tools as tools
    import app.core.db_pool as db_pool

    calls: dict = {}

    class _Conn:
        async def fetchrow(self, sql, *args):
            calls["sql"], calls["args"] = sql, args
            return {"id": args[0]}

    class _Acquire:
        async def __aenter__(self):
            return _Conn()

        async def __aexit__(self, *exc):
            return False

    class _Pool:
        def acquire(self):
            return _Acquire()

    logs: list = []

    async def _write_log(**kw):
        logs.append(kw)

    monkeypatch.setattr(db_pool, "get_pool", lambda: _Pool())
    monkeypatch.setattr(svc, "write_access_log", _write_log)
    ok = await tools._mark_e2e_credential_used(
        tenant_id=TENANT, credential_id=CRED_ID, work_key=SESSION, origin=ORIGIN, field="password",
    )
    assert ok is True
    assert "UPDATE e2e_credentials" in calls["sql"] and "tenant_id = $2" in calls["sql"]
    assert str(calls["args"][1]) == TENANT
    assert logs and logs[0]["action"] == "credential_e2e_use"
    assert logs[0]["details"]["source"] == "e2e_credentials"
    assert SECRET not in json.dumps(logs, default=str) and USER not in json.dumps(logs, default=str)


# ── 저장 시 마스킹 ──────────────────────────────────────────────────

def _stored(tool_name, tool_input):
    from app.services.chat_service import normalize_tool_events

    events = normalize_tool_events([
        {"type": "tool_use", "tool_name": tool_name, "tool_use_id": "t1", "tool_input": tool_input},
    ])
    return events[0]["tool_input"], json.dumps(events)


def test_tools_called_masks_browser_fill_password_value():
    ti, raw = _stored("browser_fill", {"selector": "input[type=password]", "value": SECRET})
    assert ti["value"] == "***MASKED***"
    assert ti["selector"] == "input[type=password]"
    assert SECRET not in raw


def test_tools_called_keeps_username_value_and_vault_refs():
    ti, _ = _stored("browser_fill", {"selector": "#email", "value": USER})
    assert ti["value"] == USER
    ti, _ = _stored("browser_fill", {"selector": "#pw", "value": "{{vault:password}}"})
    assert ti["value"] == "{{vault:password}}"


def test_tools_called_masks_credential_register_secrets():
    ti, raw = _stored("credential_register", {
        "service": "shop", "username": USER, "password": SECRET,
        "extra_fields": {"pin": "1234", "memo": "x"},
        "login_steps": [
            {"action": "fill", "selector": "#email", "value": USER},
            {"action": "fill", "selector": "input[type=password]", "value": SECRET},
        ],
    })
    assert ti["password"] == "***MASKED***"
    assert ti["extra_fields"] == {"pin": "***MASKED***", "memo": "***MASKED***"}
    assert ti["username"] == USER
    assert ti["login_steps"][0]["value"] == USER
    assert ti["login_steps"][1]["value"] == "***MASKED***"
    assert SECRET not in raw and "1234" not in raw


def test_tools_called_masks_secret_named_keys_but_not_max_tokens():
    ti, raw = _stored("some_tool", {
        "passwd": "a1", "client_secret": "s3cr3t", "access_token": "tok-abc",
        "max_tokens": 100, "query": "hello",
    })
    assert ti["passwd"] == ti["client_secret"] == ti["access_token"] == "***MASKED***"
    assert ti["max_tokens"] == 100 and ti["query"] == "hello"
    assert "tok-abc" not in raw


def test_tool_use_event_snapshot_is_masked():
    from app.services.chat_service import _tool_use_event_snapshot

    snap = _tool_use_event_snapshot({
        "tool_name": "browser_fill", "tool_use_id": "t1",
        "tool_input": {"selector": "input[name=password]", "value": SECRET},
    })
    assert snap["tool_input"]["value"] == "***MASKED***"


def test_is_password_field_hints():
    for selector in ("input[type=password]", "#pw", "input[name=user_pw]", "#loginPw", "#pwd", "input#비밀번호"):
        assert als.is_password_field(selector), selector
    for selector in ("#email", "input[name=username]", "#pwa-banner", "#flow"):
        assert not als.is_password_field(selector), selector
    assert als.is_password_field("#x", {"type": "password"})
    assert als.is_password_field("#x", {"autocomplete": "current-password"})
