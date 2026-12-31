"""실제 관리자 라우터를 격리한 구독 슬롯 계약 테스트."""

import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import asyncpg
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import auth
from app.api import llm_keys
from app.core import auth_provider, claude_slots
from app.services import (
    account_primary,
    model_registry,
    oauth_usage_tracker,
    redis_stream,
    slot_projects,
)
from app.services import subscription_slots as slots
from tests.unit.test_llm_account_manual_onoff import FakeDb, _load_recovery

ROOT = "/api/v1/llm-keys"
URL = ROOT + "/subscription-slots"
CLAUDE = {"provider": "anthropic", "slot": "5"}
CODEX = {"provider": "codex", "key_name": "CODEX_OAUTH_NEW"}
TOKEN = "sk-ant-oat01-fake-secret-never-return"
NOW = datetime(2026, 1, 2, tzinfo=UTC)


class DB:
    """행과 쓰기 기록을 분리해 거부 시도까지 검사한다."""

    def __init__(self):
        self.rows = {}
        self.projects = [("1", "other"), ("codex:CODEX_OAUTH_MAIN", "other")]
        self.snapshots = {"CODEX_OAUTH_MAIN", "CODEX_OAUTH_NEW"}
        self.writes = []
        self.audit = []
        self.locks = []
        self.depth = 0
        self.missing_snapshots = False

    def add(self, provider, name, priority, **overrides):
        key_id = max(self.rows, default=0) + 1
        self.rows[key_id] = {
            "id": key_id,
            "provider": provider,
            "key_name": name,
            "priority": priority,
            "label": "",
            "notes": "",
            "is_active": True,
            "manual_disabled": False,
            "manual_disabled_at": None,
            "created_at": NOW,
            "updated_at": NOW,
            "rate_limited_until": None,
            "encrypted_value": TOKEN,
            "used_percent": None,
            "resets_at": None,
            "snapshot_at": None,
            "ok_72h": 0,
            "limit_72h": 0,
            "collected_at": None,
        }
        self.rows[key_id].update(overrides)
        return key_id

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1

    async def fetch(self, sql, *args):
        if "FROM oauth_slot_projects" in sql:
            return [
                {"slot": slot, "project_key": project}
                for slot, project in self.projects
                if not args or slot == args[0]
            ]
        assert "FROM llm_api_keys" in sql
        rows = list(self.rows.values())
        if "FOR UPDATE" in sql:
            assert self.depth
            self.locks.append("rows")
        if "WHERE provider = 'anthropic'" in sql:
            rows = [row for row in rows if row["provider"] == "anthropic"]
        elif args:
            provider = args[0]
            if "SELECT provider FROM" in sql:
                provider = self.rows.get(args[0], {}).get("provider")
            rows = [row for row in rows if row["provider"] == provider]
        return sorted(rows, key=lambda row: (row["priority"], row["id"]))

    async def fetchrow(self, sql, *args):
        if "INSERT INTO llm_api_keys" in sql:
            assert self.depth and "advisory" in self.locks
            provider, name, value, label, priority, notes = args
            self.writes.append("insert")
            key_id = self.add(provider, name, priority)
            row = self.rows[key_id]
            row.update(encrypted_value=value, label=label, notes=notes)
            return {
                k: row[k]
                for k in (
                    "id",
                    "provider",
                    "key_name",
                    "label",
                    "priority",
                    "is_active",
                    "created_at",
                    "updated_at",
                )
            }
        if "UPDATE llm_api_keys" in sql:
            assert self.depth
            self.writes.append("update")
            row = self.rows[args[-1] if "WHERE id=$" in sql else args[0]]
            if "is_active = FALSE" in sql:
                row["is_active"] = False
                if "manual_disabled = TRUE" in sql:
                    row.update(
                        manual_disabled=True, manual_disabled_by=args[1], manual_disabled_at=NOW
                    )
            else:
                for field in ("label", "priority", "notes", "is_active", "manual_disabled_by"):
                    match = re.search(rf"\b{field}\s*=\s*\$(\d+)", sql)
                    if match:
                        row[field] = args[int(match.group(1)) - 1]
                if re.search(r"manual_disabled\s*=\s*TRUE", sql):
                    row.update(manual_disabled=True, manual_disabled_at=NOW)
            row["updated_at"] += timedelta(seconds=1)
            return {
                k: row[k]
                for k in (
                    "id",
                    "provider",
                    "key_name",
                    "label",
                    "priority",
                    "is_active",
                    "manual_disabled",
                    "manual_disabled_at",
                    "rate_limited_until",
                    "updated_at",
                )
            }
        if "priority = $2" in sql:
            return next(
                (
                    row
                    for row in self.rows.values()
                    if row["provider"] == args[0]
                    and row["priority"] == args[1]
                    and row["id"] != args[2]
                    and row["is_active"]
                ),
                None,
            )
        if "key_name = $1" in sql:
            return next((row for row in self.rows.values() if row["key_name"] == args[0]), None)
        return self.rows.get(args[0])

    async def execute(self, sql, *args):
        assert self.depth
        if "pg_advisory_xact_lock" in sql:
            self.locks.append("advisory")
        elif "LOCK TABLE oauth_slot_projects" in sql:
            self.locks.append("projects")
        elif "INSERT INTO llm_key_audit_logs" in sql:
            self.audit.append(args)
            self.writes.append("audit")
        elif "DELETE FROM codex_usage_snapshots" in sql:
            assert self.depth == 2
            if self.missing_snapshots:
                raise asyncpg.UndefinedTableError()
            self.snapshots.discard(args[0])
            self.writes.append("snapshot")
        elif "DELETE FROM llm_api_keys" in sql:
            assert "rows" in self.locks and "projects" in self.locks
            del self.rows[args[0]]
            self.writes.append("delete")
        else:
            pytest.fail(sql)


@pytest.fixture
def api(monkeypatch, caplog):
    db = DB()
    db.add("anthropic", claude_slots.key_name_for_slot("1"), 1, label="Main <one@example.org>")
    db.add("codex", "CODEX_OAUTH_MAIN", 1)
    db.bindings = [
        {
            "target": target,
            "bound": True,
            "needs_login": False,
            "actual_account": email,
            "access_token": TOKEN,
            "refresh_token": TOKEN,
            "encrypted_value": TOKEN,
        }
        for target, email in [
            ("claude:1", "one@example.org"),
            ("claude:5", "five@example.org"),
            ("codex:CODEX_OAUTH_MAIN", "main@example.org"),
            ("codex:CODEX_OAUTH_NEW", "new@example.org"),
        ]
    ]
    db.health = {"current_oauth": "1", "oauth_slot": "1"}
    db.login = {
        "state": "success",
        "target": "claude:5",
        "credential_fingerprint": TOKEN,
        "access_token": TOKEN,
    }
    db.leases = []
    db.redis = Mock(hgetall=AsyncMock(return_value={}))
    db.refresh = AsyncMock()
    db.invalidate = Mock()
    db.registry = Mock()
    db.role = "admin"

    async def relay(method, path, *args):
        assert method == "GET"
        if path == "/account-bindings":
            return {"bindings": db.bindings}
        if path == "/health":
            return db.health
        if path == "/leases":
            return {"leases": db.leases}
        if path == "/account-login/done":
            return db.login.copy()
        pytest.fail(path)

    async def user():
        if db.role == "anonymous":
            raise HTTPException(401)
        return {"is_internal_admin": db.role == "admin"}

    monkeypatch.setattr(llm_keys, "get_pool", lambda: db)
    monkeypatch.setattr("app.core.db_pool.get_pool", lambda: db)
    monkeypatch.setattr(llm_keys, "_relay_call", relay)
    monkeypatch.setattr(llm_keys, "_run_registry_sync", AsyncMock(return_value={"ok": True}))
    monkeypatch.setattr(slots, "encrypt_value", lambda value: f"encrypted:{value}")
    monkeypatch.setattr(slots, "invalidate_key_cache", db.invalidate)
    monkeypatch.setattr(slots, "invalidate_registry_cache", db.registry)
    monkeypatch.setattr(slot_projects, "invalidate", Mock())
    monkeypatch.setattr(auth_provider, "refresh_oauth_token_state", db.refresh)
    monkeypatch.setattr(redis_stream, "_get_redis", AsyncMock(return_value=db.redis))
    app = FastAPI()
    app.include_router(llm_keys.router, prefix="/api/v1")
    app.dependency_overrides[auth.get_current_user] = user
    with TestClient(app) as db.client:
        yield db
    assert TOKEN not in str(db.audit)
    assert TOKEN not in caplog.text


def request(api, method, path, status, **kwargs):
    response = api.client.request(method, path, **kwargs)
    assert TOKEN not in response.text
    assert response.status_code == status, response.text
    return response.json()


@pytest.mark.parametrize("role,status", [("anonymous", 401), ("member", 403)])
def test_admin_dependency(api, role, status):
    api.role = role
    for method, path in [
        ("GET", URL + "/candidates"),
        ("POST", URL + "/preflight"),
        ("POST", URL),
        ("GET", URL + "/1/delete-impact"),
        ("DELETE", URL + "/1"),
        ("PUT", ROOT + "/1"),
        ("DELETE", ROOT + "/1"),
    ]:
        request(api, method, path, status, json=CLAUDE if method in ("PUT", "POST") else None)
    assert not api.writes


def test_candidates_and_exhaustion(api):
    for slot in "234":
        api.add("anthropic", claude_slots.key_name_for_slot(slot), int(slot))
    providers = request(api, "GET", URL + "/candidates", 200)["providers"]
    assert providers["anthropic"]["empty_slots"] == [
        {"slot": "5", "key_name": "ANTHROPIC_AUTH_TOKEN_5", "login_target": "claude:5"}
    ]
    assert providers["anthropic"]["next_priority"] == 5
    assert providers["codex"]["suggested_key_name"].startswith("CODEX_OAUTH_")
    key_id = api.add("anthropic", claude_slots.key_name_for_slot("5"), 5)
    api.rows[key_id]["is_active"] = False
    result = request(api, "GET", URL + "/candidates?provider=anthropic", 200)["providers"]
    assert set(result) == {"anthropic"}
    assert result["anthropic"]["empty_slots"] == []
    assert result["anthropic"]["exhausted_reason"]
    for provider in ("antigravity", "openai"):
        error = request(api, "GET", URL + "/candidates?provider=" + provider, 400)
        assert error["detail"]["code"] == "unsupported_subscription_provider"
    assert not api.writes


@pytest.mark.parametrize("payload,target", [(CLAUDE, "claude:5"), (CODEX, "codex:CODEX_OAUTH_NEW")])
def test_create_and_recheck(api, payload, target):
    preflight = request(api, "POST", URL + "/preflight", 200, json=payload)
    assert preflight["already_bound"] and preflight["login_target"] == target
    assert preflight["priority"] == 2 and not api.writes
    api.login["target"] = target
    result = request(api, "POST", URL, 201, json={**payload, "login_id": "done", "notes": "hello"})
    row = api.rows[result["id"]]
    assert row["encrypted_value"] == f"encrypted:host-managed:{row['provider']}:{row['key_name']}"
    assert row["is_active"] and not row["manual_disabled"]
    assert result["login_target"] == target and result["updated_at"] == NOW.isoformat()
    assert api.audit[0][3:5] == ("subscription_slot_create", "ceo-settings")
    api.invalidate.assert_called_once_with(row["key_name"])
    api.registry.assert_called_once()
    assert api.refresh.await_count == int(payload == CLAUDE)
    assert request(api, "POST", URL, 409, json=payload)["detail"]["code"] == "slot_already_exists"
    assert api.writes == ["insert", "audit"]


@pytest.mark.parametrize(
    "payload,status,code",
    [
        ({"provider": "antigravity"}, 400, "unsupported_subscription_provider"),
        ({**CLAUDE, "slot": "6"}, 400, "invalid_slot"),
        ({**CODEX, "key_name": "CODEX_OAUTH_a"}, 400, "invalid_slot_key_name"),
        ({**CODEX, "key_name": "CODEX_OAUTH_" + "X" * 65}, 400, "invalid_slot_key_name"),
        ({**CLAUDE, "slot": "1"}, 409, "slot_already_exists"),
        ({**CLAUDE, "priority": 1}, 409, "priority_conflict"),
        ({**CLAUDE, "label": "CEO ONE@example.org"}, 409, "duplicate_subscription_account"),
        ({**CODEX, "label": "MAIN@example.org"}, 409, "duplicate_subscription_account"),
    ],
)
def test_validation(api, payload, status, code):
    for path in (URL + "/preflight", URL):
        assert request(api, "POST", path, status, json=payload)["detail"]["code"] == code
    assert not api.writes


@pytest.mark.parametrize("priority", [0, -1, 1.5, True, "2"])
def test_integer_priority(api, priority):
    request(api, "POST", URL, 422, json={**CLAUDE, "priority": priority})
    assert not api.writes


@pytest.mark.parametrize(
    "state", [{"bound": False}, {"needs_login": True}, {"login_in_progress": True}]
)
def test_login_required(api, state):
    api.bindings[1].update(state)
    assert request(api, "POST", URL, 409, json=CLAUDE)["detail"]["code"] == "slot_login_required"
    assert not api.writes


@pytest.mark.parametrize("state", ["cancelled", "failed"])
def test_failed_login_cannot_reuse_old_binding(api, state):
    api.login["state"] = state
    error = request(api, "POST", URL, 409, json={**CLAUDE, "login_id": "done"})
    assert error["detail"]["code"] == "slot_login_required"
    assert not api.writes


def test_generic_create_cannot_bypass_login(api):
    request(api, "POST", ROOT, 400, json={**CODEX, "value": TOKEN})
    assert not api.writes


def test_relay_failure_and_duplicate_binding(api, monkeypatch):
    api.bindings[3]["actual_account"] = "MAIN@EXAMPLE.ORG"
    assert (
        request(api, "POST", URL, 409, json=CODEX)["detail"]["code"]
        == "duplicate_subscription_account"
    )
    monkeypatch.setattr(llm_keys, "_relay_call", AsyncMock(side_effect=HTTPException(503, TOKEN)))
    assert not request(api, "POST", URL + "/preflight", 200, json=CLAUDE)["already_bound"]
    assert request(api, "POST", URL, 409, json=CLAUDE)["detail"]["code"] == "slot_login_required"
    assert not api.writes


def test_onboarding_and_binding_secrets(api):
    request(api, "GET", ROOT + "/account-bindings", 200)
    result = request(api, "GET", ROOT + "/account-login/done", 200)
    assert result["state"] == "success" and "credential_fingerprint" not in result
    assert not api.writes


@pytest.mark.parametrize("provider", ["anthropic", "codex", "antigravity"])
def test_edit_protection(api, provider):
    key_id = api.add(provider, "TEST_SLOT", 2)
    path = f"{ROOT}/{key_id}"
    for body in ({"value": TOKEN}, {"provider": "openai"}):
        assert (
            request(api, "PUT", path, 400, json=body)["detail"]["code"]
            == "subscription_field_not_editable"
        )
    assert not api.writes
    changes = {"label": "new name", "notes": "memo", "priority": 3}
    request(api, "PUT", path, 200, json=changes)
    assert all(api.rows[key_id][k] == value for k, value in changes.items())
    if provider != "antigravity":
        request(api, "PUT", path, 409, json={"priority": 1})
    assert api.writes == ["update", "audit"]


def test_overview(api, monkeypatch):
    monkeypatch.setattr(model_registry, "clear_expired_rate_limits", AsyncMock())
    monkeypatch.setattr(auth_provider, "get_oauth_key_records_async", AsyncMock(return_value=[]))
    monkeypatch.setattr(account_primary, "relay_slot_subscriptions", AsyncMock(return_value={}))
    monkeypatch.setattr(oauth_usage_tracker, "get_slot_usage_all", AsyncMock(return_value=[]))
    monkeypatch.setattr(llm_keys, "_agy_usage_binding", AsyncMock(return_value=None))
    monkeypatch.setattr(llm_keys, "_antigravity_identity", lambda: None)
    api.projects = [("1", "z"), ("1", "a"), ("codex:CODEX_OAUTH_MAIN", "b")]
    monkeypatch.setattr(slot_projects, "_cache", {"at": 0.0, "map": {}})
    accounts = request(api, "GET", ROOT + "/overview", 200)["accounts"]
    by_provider = {row["provider"]: row for row in accounts}
    assert by_provider["anthropic"]["assigned_companies"] == ["A", "Z"]
    assert by_provider["codex"]["assigned_companies"] == ["B"]
    assert (
        by_provider["anthropic"]["id"] == 1
        and by_provider["codex"]["updated_at"] == NOW.isoformat()
    )
    assert "antigravity" in by_provider


@pytest.mark.parametrize(
    "case,code",
    [
        ("primary", "slot_is_primary"),
        ("health", "slot_is_primary"),
        ("lease", "slot_in_use"),
        ("login", "slot_in_use"),
        ("reservation", "slot_in_use"),
        ("unsettled", "slot_in_use"),
        ("unverified", "slot_in_use_unverified"),
        ("assigned", "slot_assigned_to_companies"),
        ("last", "last_active_provider_account"),
    ],
)
def test_blockers_on_both_delete_routes(api, case, code):
    key_id = api.add("anthropic", claude_slots.key_name_for_slot("5"), 2)
    if case == "primary":
        api.rows[key_id]["priority"] = 0
    elif case == "health":
        api.health["oauth_slot"] = "5"
    elif case == "lease":
        api.leases = [{"relay": "claude", "stale": False}]
    elif case == "login":
        api.bindings[1]["login_in_progress"] = True
    elif case in ("reservation", "unsettled"):
        record = {
            "state": "active" if case == "reservation" else "consumed",
            "expires_at": 9e10,
            "settle_expires_at": 9e10,
        }
        api.redis.hgetall.return_value = {"r": json.dumps(record)}
    elif case == "unverified":
        api.health = {}
    elif case == "assigned":
        api.projects.extend([("5", "z"), ("5", "a")])
    elif case == "last":
        api.rows[1]["manual_disabled"] = True
    impact = request(api, "GET", f"{URL}/{key_id}/delete-impact", 200)
    assert not impact["can_delete"]
    assert code in {b["code"] for b in impact["blockers"]}
    for path in (f"{URL}/{key_id}", f"{ROOT}/{key_id}"):
        detail = request(api, "DELETE", path, 409)["detail"]
        assert detail["blockers"] == impact["blockers"]
        if case == "assigned":
            assert detail["assigned_companies"] == ["A", "Z"]
            assert detail["blockers"][0]["guidance"]
    api.redis.hgetall.assert_awaited_with("aads:subquota:bucket:anthropic:anthropic:slot5:claude")
    assert not api.writes


def test_delete_rechecks_timestamp_and_assignments(api):
    key_id = api.add("codex", CODEX["key_name"], 2)
    path = f"{URL}/{key_id}"
    impact = request(api, "GET", path + "/delete-impact", 200)
    assert impact["can_delete"]
    params = {"expected_updated_at": impact["updated_at"]}
    api.rows[key_id]["updated_at"] += timedelta(seconds=1)
    assert (
        request(api, "DELETE", path, 409, params=params)["detail"]["code"] == "slot_state_changed"
    )
    api.projects.append(("codex:CODEX_OAUTH_NEW", "test"))
    assert request(api, "DELETE", path, 409)["detail"]["assigned_companies"] == ["TEST"]
    assert not api.writes


@pytest.mark.parametrize(
    "provider,missing", [("anthropic", False), ("codex", False), ("codex", True)]
)
def test_delete_and_no_resurrection(api, provider, missing, monkeypatch):
    name = claude_slots.key_name_for_slot("5") if provider == "anthropic" else CODEX["key_name"]
    key_id = api.add(provider, name, 2)
    api.missing_snapshots = missing
    api.leases = [{"relay": "claude", "stale": True}, {"relay": "antigravity", "stale": False}]
    before = list(api.projects)
    result = request(api, "DELETE", f"{URL}/{key_id}", 200)
    assert result["deleted_id"] == key_id and key_id not in api.rows
    assert api.projects == before
    assert api.audit[0][3:5] == ("subscription_slot_delete", "ceo-settings")
    if provider == "codex" and not missing:
        assert api.snapshots == {"CODEX_OAUTH_MAIN"}
    else:
        assert "snapshot" not in api.writes
    api.invalidate.assert_called_once_with(name)
    api.registry.assert_called_once()
    slot_projects.invalidate.assert_called_once()
    assert api.refresh.await_count == int(provider == "anthropic")
    if provider == "anthropic":
        request(api, "GET", ROOT + "/account-login/done", 200)
    assert key_id not in api.rows and "insert" not in api.writes
    recovery_db = FakeDb(api.rows.values())
    asyncio.run(_load_recovery(monkeypatch, recovery_db)())
    assert key_id not in recovery_db.rows


@pytest.mark.parametrize("slot", ["1", "5"])
def test_deleted_slot_stays_blocked_but_empty_slots_can_be_registered(api, monkeypatch, slot):
    monkeypatch.setattr(auth_provider, "_LAST_KNOWN_DISABLED_SLOTS", set())
    api.rows[1].update(is_active=False, manual_disabled=True)
    api.add("anthropic", claude_slots.key_name_for_slot("2"), 2)
    api.health = {"current_oauth": "2", "oauth_slot": "2"}
    api.projects.remove(("1", "other"))

    assert asyncio.run(auth_provider.is_container_env_token_disabled()) is True
    request(api, "DELETE", f"{URL}/1", 200)
    assert 1 not in api.rows
    assert asyncio.run(auth_provider.query_disabled_anthropic_slots()) == ["1", "3", "4", "5"]
    assert asyncio.run(auth_provider.is_container_env_token_disabled()) is True

    candidates = request(api, "GET", URL + "/candidates?provider=anthropic", 200)
    empty = candidates["providers"]["anthropic"]["empty_slots"]
    assert {item["slot"] for item in empty} == {"1", "3", "4", "5"}
    target = f"claude:{slot}"
    payload = {"provider": "anthropic", "slot": slot}
    preflight = request(api, "POST", URL + "/preflight", 200, json=payload)
    assert preflight["already_bound"] and preflight["login_target"] == target
    api.login["target"] = target
    login = request(api, "GET", ROOT + "/account-login/done", 200)
    assert login["state"] == "success"
    created = request(api, "POST", URL, 201, json={**payload, "login_id": "done"})
    assert created["slot"] == slot and created["is_active"]
    assert slot not in asyncio.run(auth_provider.query_disabled_anthropic_slots())
    assert asyncio.run(auth_provider.is_container_env_token_disabled()) == (slot != "1")


def test_legacy_manual_disable_and_api_key_compatibility(api, monkeypatch):
    key_id = api.add("codex", CODEX["key_name"], 2)
    request(api, "DELETE", f"{ROOT}/{key_id}", 200)
    row = api.rows[key_id]
    assert not row["is_active"] and row["manual_disabled"]
    assert row["manual_disabled_by"] == "ceo-settings" and row["manual_disabled_at"]
    recovery_db = FakeDb(api.rows.values())
    asyncio.run(_load_recovery(monkeypatch, recovery_db)())
    assert not recovery_db.rows[key_id]["is_active"]
    other = api.add("openai", "OPENAI_API_KEY", 1)
    request(api, "DELETE", f"{ROOT}/{other}", 200)
    assert not api.rows[other]["manual_disabled"]


def test_unsupported_and_unknown_deletes(api):
    for provider in ("openai", "antigravity"):
        key_id = api.add(provider, "OTHER", 1)
        request(api, "GET", f"{URL}/{key_id}/delete-impact", 400)
        request(api, "DELETE", f"{URL}/{key_id}", 400)
    request(api, "DELETE", f"{ROOT}/{key_id}", 409)
    request(api, "GET", f"{URL}/999/delete-impact", 404)
    request(api, "DELETE", f"{URL}/999", 404)
    assert not api.writes


@pytest.mark.parametrize("provider", ["anthropic", "codex"])
@pytest.mark.parametrize("case", ["last", "assigned", "primary", "busy"])
def test_put_disable_respects_slot_blockers(api, provider, case):
    name = claude_slots.key_name_for_slot("5") if provider == "anthropic" else CODEX["key_name"]
    key_id = api.add(provider, name, 2)
    if case == "last":
        api.rows[1 if provider == "anthropic" else 2]["manual_disabled"] = True
    elif case == "assigned":
        api.projects.append(("5" if provider == "anthropic" else "codex:" + name, "test"))
    elif case == "primary":
        api.rows[key_id]["priority"] = 0
    else:
        api.leases = [{"relay": "claude" if provider == "anthropic" else "codex", "stale": False}]
    detail = request(api, "PUT", f"{ROOT}/{key_id}", 409, json={"is_active": False})["detail"]
    expected = {"last": "last_active_provider_account", "assigned": "slot_assigned_to_companies", "primary": "slot_is_primary", "busy": "slot_in_use"}[case]
    assert expected in {item["code"] for item in detail["blockers"]}
    assert "assigned_companies" in detail and not api.writes


@pytest.mark.parametrize("provider", ["anthropic", "codex"])
def test_put_disable_sets_manual_state_and_invalidates(api, monkeypatch, provider):
    name = claude_slots.key_name_for_slot("5") if provider == "anthropic" else CODEX["key_name"]
    key_id = api.add(provider, name, 2)
    invalidate = AsyncMock()
    monkeypatch.setattr(slots, "invalidate", invalidate)
    request(api, "PUT", f"{ROOT}/{key_id}", 200, json={"is_active": False})
    row = api.rows[key_id]
    assert row["is_active"] is False and row["manual_disabled"] is True
    assert row["manual_disabled_by"] == "ceo-settings" and row["manual_disabled_at"]
    invalidate.assert_awaited_once_with(provider, name)


def test_put_inactive_slot_and_regular_key_compatibility(api):
    api.rows[1].update(is_active=False, manual_disabled=True)
    request(api, "PUT", ROOT + "/1", 200, json={"label": "edited", "is_active": False})
    assert api.rows[1]["label"] == "edited" and api.rows[1]["manual_disabled"]
    key_id = api.add("openai", "OPENAI_API_KEY", 1)
    request(api, "PUT", f"{ROOT}/{key_id}", 200, json={"is_active": False})
    assert api.rows[key_id]["is_active"] is False and not api.rows[key_id]["manual_disabled"]


def test_disabled_claude_slots_keep_last_fixed_row(api, monkeypatch):
    monkeypatch.setattr(auth_provider, "_LAST_KNOWN_DISABLED_SLOTS", set())
    second = api.add("anthropic", claude_slots.key_name_for_slot("2"), 2)
    for key_id in (1, second):
        request(api, "POST", f"{ROOT}/{key_id}/enabled", 200, json={"enabled": False})
    assert asyncio.run(auth_provider.query_disabled_anthropic_slots()) == list("12345")
    assert asyncio.run(auth_provider.is_container_env_token_disabled()) is True
    request(api, "DELETE", f"{URL}/{second}", 200)
    api.projects.clear()
    api.health = {"current_oauth": "2"}
    api.writes.clear()
    impact = request(api, "GET", f"{URL}/1/delete-impact", 200)
    assert not impact["can_delete"] and not impact["is_last_active"]
    assert "last_active_provider_account" in {b["code"] for b in impact["blockers"]}
    for path in (f"{URL}/1", f"{ROOT}/1"):
        request(api, "DELETE", path, 409)
    assert not api.writes
    assert asyncio.run(auth_provider.query_disabled_anthropic_slots()) == list("12345")
    assert asyncio.run(auth_provider.is_container_env_token_disabled()) is True


def test_last_fixed_slot_protected_with_non_slot_row(api):
    api.rows[1].update(is_active=False, manual_disabled=True)
    api.add("anthropic", "ANTHROPIC_API_KEY_FALLBACK", 2, is_active=False)
    api.health = {"current_oauth": "2"}
    detail = request(api, "DELETE", f"{URL}/1", 409)["detail"]
    assert "last_active_provider_account" in {b["code"] for b in detail["blockers"]}
    assert not api.writes


def test_inactive_fixed_slot_with_empty_relay_health_is_unverified(api):
    api.rows[1].update(is_active=False, manual_disabled=True)
    key_id = api.add("anthropic", claude_slots.key_name_for_slot("2"), 2, is_active=False)
    api.health = {"current_oauth": ""}
    impact = request(api, "GET", f"{URL}/{key_id}/delete-impact", 200)
    assert "slot_in_use_unverified" in {b["code"] for b in impact["blockers"]}
    detail = request(api, "DELETE", f"{URL}/{key_id}", 409)["detail"]
    assert "slot_in_use_unverified" in {b["code"] for b in detail["blockers"]}
    assert not api.writes
